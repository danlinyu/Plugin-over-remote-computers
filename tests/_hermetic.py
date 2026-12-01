"""Hermetic sandbox shared by the `test_properties_*` modules.

These property tests run on a LIVE machine (a real watcher is running and real network drives are mounted),
so nothing in them may reach the real system. Two layers enforce that:

`HermeticTestCase`
    * every test gets its own temp sandbox; `HOME`, `Path.home()` and `REMOTE_FLEET_CONFIG_DIR` point into it,
      and `REMOTE_FLEET_SELF` names a machine that is in no generated fleet;
    * `subprocess.run/Popen/call/check_*`, `os.system`, `os.kill/killpg`, `socket.create_connection`,
      `socket.getaddrinfo/gethostbyname/gethostbyaddr/getfqdn` and raw `socket.socket.connect/send*` raise
      `AssertionError("unmocked ...")` unless the test installs a fake with `allow(...)`. Production code often swallows exceptions, so every blocked
      call is also recorded and fails the test at teardown;
    * `shutil.which` answers "not installed" unless the test lists a tool in `self.tools`;
    * `Path.unlink/rmdir/rename/mkdir/...` and `shutil.rmtree` refuse any path outside the sandbox;
    * module-level caches of `remote_fleet` (`_*_CACHE` / `_*_STATE` dicts) are reset before and after.

`FleetWorld`
    a small simulated operating system (mount table, process table, TCP reachability, VPN interfaces, and the
    command-line tools the package shells out to: `diskutil`, `umount`, `mount -t nfs`, `rclone`, `ssh`,
    `sftp`, `ps`, `pgrep`, `pkill`, `ifconfig`, `osascript`). Properties are then asserted on what the code
    under test DID to that world (`world.events`), which keeps them independent of private helpers.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
import traceback
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple
import unicodedata
import unittest
from unittest import mock

from remote_fleet import config as cfg_mod
from remote_fleet import mac_integration as mi_mod
from remote_fleet import mount as mount_mod
from remote_fleet import transport as tr_mod
from remote_fleet.config import FleetConfig, MachineConfig
from remote_fleet.transport import FleetTransport


SELF_ID = "hermetic-self"

# Module-level caches (`_LOCAL_IDS_CACHE`, `_TAILSCALE_CLI_STATE`, `_VPN_TUNNEL_CACHE`, ...) are found by naming
# pattern rather than imported by name, so a refactor may rename or drop any of them.
_CACHE_NAME = re.compile(r"^_[A-Z0-9_]*(CACHE|STATE)$")
_PRISTINE_CACHES: List[Tuple[Dict[Any, Any], Dict[Any, Any]]] = []
for _mod in (cfg_mod, tr_mod, mount_mod, mi_mod):
    for _name, _value in list(vars(_mod).items()):
        if _CACHE_NAME.match(_name) and isinstance(_value, dict):
            _PRISTINE_CACHES.append((_value, copy.deepcopy(_value)))


def reset_module_caches() -> None:
    for live, pristine in _PRISTINE_CACHES:
        live.clear()
        live.update(copy.deepcopy(pristine))


_GUARDED_CALLS: Tuple[Tuple[Any, str], ...] = (
    (subprocess, "run"),
    (subprocess, "Popen"),
    (subprocess, "call"),
    (subprocess, "check_call"),
    (subprocess, "check_output"),
    (os, "system"),
    (os, "kill"),
    (os, "killpg"),
    (socket, "create_connection"),
    (socket, "getaddrinfo"),
    (socket, "gethostbyname"),
    (socket, "gethostbyaddr"),
    (socket, "getfqdn"),
    # raw sockets too (UDP NetBIOS queries, routing lookups); `bind` on loopback stays allowed
    (socket.socket, "connect"),
    (socket.socket, "connect_ex"),
    (socket.socket, "sendto"),
    (socket.socket, "send"),
    (socket.socket, "sendall"),
)

_GUARDED_PATH_METHODS = (
    "unlink",
    "rmdir",
    "rename",
    "replace",
    "mkdir",
    "touch",
    "write_text",
    "write_bytes",
    "symlink_to",
    "chmod",
)


def _short(args: Sequence[Any]) -> str:
    text = repr(args[0]) if args else ""
    return text if len(text) <= 160 else text[:157] + "..."


class HermeticTestCase(unittest.TestCase):
    """Base class: see the module docstring."""

    maxDiff = None

    def setUp(self) -> None:
        super().setUp()
        self.leaks: List[str] = []
        self._handlers: Dict[str, Callable[..., Any]] = {}
        self.tools: Dict[str, str] = {}
        self.tailscale_bin: Optional[str] = None

        self._tmp = tempfile.TemporaryDirectory(prefix="rf-prop-")
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self._assert_no_leaks)
        self.sandbox = Path(self._tmp.name).resolve()
        self._allowed_roots = tuple({str(self.sandbox), os.path.abspath(self._tmp.name)})
        self.home = self.sandbox / "home"
        self.home.mkdir()
        self.cfg_dir = self.sandbox / "cfg"

        reset_module_caches()
        self.addCleanup(reset_module_caches)

        env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "REMOTE_FLEET_CONFIG_DIR": str(self.cfg_dir), "REMOTE_FLEET_SELF": SELF_ID},
        )
        env.start()
        self.addCleanup(env.stop)
        for key in (
            "REMOTE_FLEET_CONFIG",
            "REMOTE_FLEET_MACHINE",
            "REMOTE_FLEET_PATH",
            "REMOTE_FLEET_SSH_BIN",
            "REMOTE_FLEET_TAILSCALE_BIN",
            "REMOTE_FLEET_SKIP_TCP_PROBE",
        ):
            os.environ.pop(key, None)
        self.patch_attr(Path, "home", classmethod(lambda cls: self.home))
        # Project detection walks up from the working directory; keep it away from the real checkout and home.
        self.cwd = self.sandbox / "cwd"
        self.cwd.mkdir()
        self.patch_attr(Path, "cwd", classmethod(lambda cls: self.cwd))

        for module, attr in _GUARDED_CALLS:
            if hasattr(module, attr):
                self._install_call_guard(module, attr)
        self.patch_attr(shutil, "which", lambda name, *a, **kw: self.tools.get(os.path.basename(str(name))))
        for method in _GUARDED_PATH_METHODS:
            self._install_path_guard(method)
        real_rmtree = shutil.rmtree

        def guarded_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
            self._check_inside_sandbox(path, "shutil.rmtree")
            return real_rmtree(path, *args, **kwargs)

        self.patch_attr(shutil, "rmtree", guarded_rmtree)

        # "Is Tailscale installed on this computer?" must never be answered from the real machine.
        self.patch_attr(cfg_mod, "find_tailscale_binary", lambda: self.tailscale_bin)

    # ------------------------------------------------------------------ plumbing
    def patch_attr(self, target: Any, attr: str, new: Any) -> Any:
        patcher = mock.patch.object(target, attr, new)
        patcher.start()
        self.addCleanup(patcher.stop)
        return patcher

    def patch(self, dotted: str, **kwargs: Any) -> Any:
        patcher = mock.patch(dotted, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def allow(self, name: str, handler: Optional[Callable[..., Any]]) -> None:
        """Install (or with None: remove) the fake behind a guarded call, e.g. `allow("subprocess.run", fn)`."""
        if handler is None:
            self._handlers.pop(name, None)
        else:
            self._handlers[name] = handler

    def _blocked(self, what: str) -> Any:
        self.leaks.append(what)
        raise AssertionError(f"unmocked {what}")

    def _install_call_guard(self, module: Any, attr: str) -> None:
        owner = "socket.socket" if module is socket.socket else module.__name__
        key = f"{owner}.{attr}"

        def guard(*args: Any, **kwargs: Any) -> Any:
            handler = self._handlers.get(key)
            if handler is None:
                return self._blocked(f"{key}({_short(args[1:] if module is socket.socket else args)})")
            return handler(*args, **kwargs)

        self.patch_attr(module, attr, guard)

    def _check_inside_sandbox(self, path: Any, what: str) -> None:
        absolute = os.path.abspath(os.fspath(path))
        if not any(absolute == root or absolute.startswith(root + os.sep) for root in self._allowed_roots):
            self._blocked(f"{what} outside the test sandbox: {absolute}")

    def _install_path_guard(self, method: str) -> None:
        real = getattr(Path, method)
        case = self

        def guarded(path_self: Path, *args: Any, **kwargs: Any) -> Any:
            case._check_inside_sandbox(path_self, f"Path.{method}")
            return real(path_self, *args, **kwargs)

        self.patch_attr(Path, method, guarded)

    def _assert_no_leaks(self) -> None:
        self.assertEqual(self.leaks, [], "the code under test reached for the real system")

    @contextlib.contextmanager
    def case(self, **inputs: Any) -> Iterator[None]:
        """Run one generated case; any failure is re-raised with the generated input attached."""
        try:
            yield
        except AssertionError as exc:
            frame = traceback.extract_tb(exc.__traceback__)[1:2]
            where = f" (line {frame[0].lineno}: {frame[0].line})" if frame else ""
            raise AssertionError(f"{exc}{where}\n  failing input: {inputs!r}") from None
        except Exception as exc:  # noqa: BLE001 - a crash is a property violation too
            raise AssertionError(f"{type(exc).__name__}: {exc}\n  failing input: {inputs!r}") from exc


# ---------------------------------------------------------------------- generators
LETTERS = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"


def rand_word(rng: random.Random, low: int = 1, high: int = 8, alphabet: str = LETTERS) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))


def rand_label(rng: random.Random) -> str:
    return rng.choice(LETTERS) + rand_word(rng, 0, 6, LETTERS + DIGITS + "-").rstrip("-")


def rand_ipv4(rng: random.Random) -> str:
    return ".".join(str(rng.randint(0, 255)) for _ in range(4))


def rand_lan_ip(rng: random.Random) -> str:
    kind = rng.randrange(3)
    if kind == 0:
        return f"192.168.{rng.randint(0, 255)}.{rng.randint(2, 254)}"
    if kind == 1:
        return f"10.{rng.randint(0, 255)}.{rng.randint(0, 255)}.{rng.randint(2, 254)}"
    return f"172.{rng.randint(16, 31)}.{rng.randint(0, 255)}.{rng.randint(2, 254)}"


def rand_cgnat_ip(rng: random.Random) -> str:
    return f"100.{rng.randint(64, 127)}.{rng.randint(0, 255)}.{rng.randint(1, 254)}"


def rand_case(rng: random.Random, text: str) -> str:
    return "".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in text)


def is_ipv4_literal(text: str) -> bool:
    return bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}$", text))


# ---------------------------------------------------------------------- simulated OS
NFS_OPTS = "nfs, nodev, nosuid, mounted by tester"
_SYSTEM_TOOL_PATHS = {"/sbin/mount", "/sbin/umount", "/bin/ps", "/sbin/ifconfig", "/usr/bin/pgrep", "/bin/rm"}


class FakeSocket:
    family = socket.AF_INET

    def __init__(self, peer_ip: str, port: int) -> None:
        self._peer = (peer_ip, port)

    def getpeername(self) -> Tuple[str, int]:
        return self._peer

    def close(self) -> None:
        return None

    def __enter__(self) -> "FakeSocket":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class FakeProc:
    """Stands in for the `subprocess.Popen` handle of an `rclone serve nfs` daemon."""

    def __init__(self, world: "FleetWorld", pid: int, argv: List[str]) -> None:
        self.world = world
        self.pid = pid
        self.args = argv
        self.returncode: Optional[int] = None

    def poll(self) -> Optional[int]:
        return None if self.pid in self.world.procs else 1

    def terminate(self) -> None:
        self.world.events.append(("terminate", self.pid))
        self.world.procs.pop(self.pid, None)

    kill = terminate

    def wait(self, timeout: Optional[float] = None) -> int:
        return 0


def completed(argv: Sequence[str], rc: int = 0, stdout: Any = "", stderr: Any = "") -> "subprocess.CompletedProcess[Any]":
    return subprocess.CompletedProcess(list(argv), rc, stdout=stdout, stderr=stderr)


class FleetWorld:
    """The simulated computer the code under test runs on. See the module docstring."""

    TOOLS = ("rclone", "ssh", "sftp", "ps", "pgrep", "pkill", "diskutil", "umount", "osascript", "ifconfig", "launchctl")

    def __init__(
        self,
        case: HermeticTestCase,
        machines: Sequence[MachineConfig] = (),
        prefer_lan: bool = True,
        system: str = "Darwin",
    ) -> None:
        self.case = case
        self.home = case.home
        self.root = case.sandbox / "RemoteComputers"
        self.root.mkdir(exist_ok=True)
        self.daemons = self.home / ".cache" / "remote-fleet" / "daemons"
        self.daemons.mkdir(parents=True, exist_ok=True)
        self.config = FleetConfig(machines=list(machines), prefer_lan=prefer_lan)
        self.transport = FleetTransport(self.config)
        self.states: Dict[str, Dict[str, Any]] = {}
        self.logs: List[str] = []

        self.events: List[Tuple[Any, ...]] = []
        self.sleeps: List[float] = []
        self.mounted: Dict[str, str] = {}
        self.procs: Dict[int, str] = {}
        self.up: Set[str] = set()
        self.dns: Dict[str, str] = {}
        self.listening: Set[int] = set()
        self.vpn = False
        self.tailscale_state: Optional[str] = None
        self.stale_mounts: Set[str] = set()
        self.table_reads = 0
        self._next_pid = 40000

        self.reset_hooks()

        for tool in self.TOOLS:
            case.tools.setdefault(tool, f"/fake/bin/{tool}")
        case.allow("subprocess.run", self._run)
        case.allow("subprocess.Popen", self._popen)
        case.allow("os.kill", self._kill)
        case.allow("socket.create_connection", self._connect)
        # Watcher pings (`transport._icmp_echo`): nobody answers unless a test says so, which keeps the TCP
        # probe in charge exactly as before pings existed.
        self.ping_answers: Set[str] = set()
        case.patch("remote_fleet.transport._icmp_echo", side_effect=self._ping)
        self.platform_system = case.patch("platform.system", return_value=system)
        real_exists = os.path.exists
        case.patch_attr(os.path, "exists", lambda p: True if str(p) in _SYSTEM_TOOL_PATHS else real_exists(p))
        case.patch_attr(time, "sleep", lambda sec=0.0: self.sleeps.append(float(sec)))
        case.patch_attr(socket, "if_nameindex", self._if_nameindex)
        real_lstat = os.lstat

        def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
            text = os.fspath(path)
            if isinstance(text, str) and os.path.basename(text).startswith(".fleet-probe-"):
                self.events.append(("health-probe", os.path.dirname(text)))
                if os.path.dirname(text) in self.stale_mounts:
                    raise OSError(errno.ESTALE, "Stale NFS file handle")
            return real_lstat(path, *args, **kwargs)

        case.patch_attr(os, "lstat", lstat)
        case.patch_attr(mount_mod, "get_macos_mount_table", self.mount_table)
        case.patch_attr(mi_mod, "get_macos_mount_table", self.mount_table)
        # The real one would sweep `/tmp/rf-ssh-*` (live SSH control sockets) when called without `home_dir`.
        case.patch_attr(mi_mod, "cleanup_remote_fleet_cache", self._cleanup_cache_recorder)

    # ------------------------------------------------------------------ setup helpers
    def reset_hooks(self) -> None:
        """Behaviour hooks a test may replace; `reset()` restores these defaults."""
        self.unmount_hook: Callable[[str, str], int] = self._unmount_ok
        self.nfs_mount_hook: Callable[[str, str], Tuple[int, str]] = lambda mp, opts: (0, "")
        self.rclone_lsf_hook: Callable[[List[str]], Any] = self._lsf_default
        self.rclone_serve_hook: Callable[[List[str]], bool] = lambda argv: True
        self.ssh_hook: Callable[[List[str], Dict[str, Any]], Any] = self._ssh_default
        self.sftp_hook: Callable[[List[str], Dict[str, Any]], Any] = lambda argv, kw: completed(argv, 255, "", "refused")
        self.launchctl_hook: Callable[[List[str]], int] = lambda argv: 0
        self.worker_responder: Optional[Callable[[str, Dict[str, Any]], Optional[Dict[str, Any]]]] = None
        self.mount_plan: Callable[[MachineConfig], Dict[str, Any]] = self.default_mount_plan

    def reset(self, machines: Optional[Sequence[MachineConfig]] = None, prefer_lan: Optional[bool] = None) -> None:
        """Start the next generated case from an empty world (same sandbox, same patches)."""
        for bucket in (self.events, self.sleeps, self.logs):
            del bucket[:]
        for table in (self.mounted, self.procs, self.dns, self.states):
            table.clear()
        for group in (self.up, self.listening, self.stale_mounts):
            group.clear()
        self.vpn = False
        self.table_reads = 0
        self.tailscale_state = None
        self.case.tailscale_bin = None
        cache_root = self.home / ".cache" / "remote-fleet"
        for doomed in (self.root, cache_root):
            shutil.rmtree(str(doomed), ignore_errors=True)
        self.root.mkdir(parents=True)
        self.daemons.mkdir(parents=True)
        cfg_mod.save_mounts_registry({})
        if machines is not None:
            self.config.machines = list(machines)
        if prefer_lan is not None:
            self.config.prefer_lan = prefer_lan
        self.transport = FleetTransport(self.config)
        self.reset_hooks()
        reset_module_caches()

    def new_pid(self) -> int:
        self._next_pid += 1
        return self._next_pid

    def set_up(self, host: str, ip: Optional[str] = None) -> None:
        """Make `host` accept TCP connections (and, for a name, resolve to `ip`)."""
        self.up.add(host.lower())
        if ip:
            self.dns[host.lower()] = ip
            self.up.add(ip)

    def set_down(self, host: str) -> None:
        self.up.discard(host.lower())
        ip = self.dns.get(host.lower())
        if ip:
            self.up.discard(ip)

    def set_machine_up(self, machine: MachineConfig, up: bool = True) -> None:
        for host in (machine.lan_host, machine.tailscale_host):
            if host:
                (self.set_up if up else self.set_down)(host)

    def enable_tailscale(self, state: str = "Running") -> None:
        self.case.tailscale_bin = "/fake/bin/tailscale"
        self.tailscale_state = state

    def mount_dir(self, machine_id: str, name: str) -> Path:
        return self.root / machine_id / name

    def add_mount(
        self,
        machine_id: str,
        name: str,
        host: str = "",
        remote: str = "",
        schema: Any = None,
        pid: Optional[int] = None,
        alive: bool = True,
        registry: bool = True,
        extra_registry: Optional[Dict[str, str]] = None,
    ) -> Path:
        """Record a live managed mount: mount-table entry + `rclone serve nfs` process + daemon meta file."""
        mp = self.mount_dir(machine_id, name)
        mp.mkdir(parents=True, exist_ok=True)
        self.mounted[str(mp)] = NFS_OPTS
        pid = pid if pid is not None else self.new_pid()
        stem = f"{machine_id}-{name}"
        if alive:
            self.procs[pid] = (
                f"/fake/bin/rclone serve nfs :sftp:{remote} --addr 127.0.0.1:{50000 + pid % 10000} "
                f"--nfs-cache-dir {self.home}/.cache/remote-fleet/nfs-handles/{stem}"
            )
        meta: Dict[str, Any] = {
            "pid": pid,
            "port": 50000 + pid % 10000,
            "host": host,
            "machine_id": machine_id,
            "mount_point": str(mp),
        }
        if schema != "missing":
            meta["schema"] = mi_mod.DAEMON_SCHEMA_VERSION if schema is None else schema
        (self.daemons / f"{stem}.json").write_text(json.dumps(meta), encoding="utf-8")
        if registry:
            reg = cfg_mod.load_mounts_registry()
            entry = {"machine_id": machine_id, "remote_root": remote}
            entry.update(extra_registry or {})
            reg[str(mp)] = entry
            cfg_mod.save_mounts_registry(reg)
        return mp

    def add_container_registry(self, machine_id: str, remote_root: str, **extra: str) -> None:
        reg = cfg_mod.load_mounts_registry()
        entry = {"machine_id": machine_id, "remote_root": remote_root, "container_only": "1"}
        entry.update(extra)
        reg[str(self.root / machine_id)] = entry
        cfg_mod.save_mounts_registry(reg)

    def user_ejects(self, machine_id: str, keep_daemons: bool = False) -> None:
        """The user unmounts a machine by hand (Finder eject / `umount`)."""
        prefix = str(self.root / machine_id) + os.sep
        for mp in [m for m in self.mounted if m.startswith(prefix)]:
            del self.mounted[mp]
        if not keep_daemons:
            for meta_file in self.daemons.glob(f"{machine_id}-*.json"):
                try:
                    pid = int(json.loads(meta_file.read_text(encoding="utf-8")).get("pid") or 0)
                except ValueError:
                    pid = 0
                self.procs.pop(pid, None)
                meta_file.unlink()

    def default_mount_plan(self, machine: MachineConfig) -> Dict[str, Any]:
        host = machine.lan_host or machine.tailscale_host or machine.id
        out: Dict[str, Any] = {"ok": True, "machine_id": machine.id, "mount_point": str(self.root / machine.id)}
        if machine.os == "windows":
            self.add_mount(machine.id, "C", host=host, remote="C:/")
            self.add_mount(machine.id, "D", host=host, remote="D:/")
            self.add_mount(machine.id, "Y", host=host, remote="wsl://Ubuntu/", extra_registry={"wsl_distro": "Ubuntu"})
            out["drives"] = ["C:/", "D:/"]
            out["wsl_mounts"] = [{"mount_name": "Y", "distro": "Ubuntu"}]
        else:
            self.add_mount(machine.id, "Home", host=host, remote="/home/user")
        return out

    def install_fake_mount_root(self, plan: Optional[Callable[[MachineConfig], Dict[str, Any]]] = None) -> None:
        """Replace `mount_single_machine_root` (as seen by the watcher) with `plan`; calls are logged as events."""
        if plan is not None:
            self.mount_plan = plan

        def fake(transport: FleetTransport, machine: MachineConfig, base_dir: Path, **kw: Any) -> Dict[str, Any]:
            self.events.append(("mount-root", machine.id))
            return self.mount_plan(machine)

        self.case.patch_attr(mi_mod, "mount_single_machine_root", fake)

    def tick(self, now: float, **kwargs: Any) -> Dict[str, Any]:
        return mi_mod.reconcile_mounts_once(
            self.config,
            self.transport,
            self.root,
            self.root,
            self.states,
            now_mono=now,
            log_fn=self.logs.append,
            **kwargs,
        )

    # ------------------------------------------------------------------ queries
    def of(self, kind: str) -> List[Tuple[Any, ...]]:
        return [e for e in self.events if e[0] == kind]

    def index_of(self, kind: str) -> List[int]:
        return [i for i, e in enumerate(self.events) if e[0] == kind]

    def connects(self) -> List[str]:
        """Hosts a TCP connection was attempted to (port 22 probes), excluding loopback NFS readiness checks."""
        return [e[1] for e in self.events if e[0] == "connect" and e[1] != "127.0.0.1"]

    def kills(self) -> List[int]:
        return [e[1] for e in self.events if e[0] == "kill"]

    def unmounted(self) -> List[str]:
        return [e[1] for e in self.events if e[0] == "unmount" and e[3] == 0]

    def mount_table(self) -> Dict[str, str]:
        self.table_reads += 1
        table = {"/": "apfs, local, journaled"}
        table.update(self.mounted)
        return table

    # ------------------------------------------------------------------ fakes
    def _cleanup_cache_recorder(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.events.append(("cache-cleanup",))
        return {"ok": True, "removed_count": 0, "freed_bytes": 0, "removed": []}

    def _if_nameindex(self) -> List[Tuple[int, str]]:
        names = [(1, "lo0"), (4, "en0"), (9, "utun0"), (10, "utun2")]
        return names + [(14, "utun4")] if self.vpn else names

    def ifconfig_text(self) -> str:
        text = (
            "lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384\n"
            "\tinet 127.0.0.1 netmask 0xff000000\n"
            "en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n"
            "\tinet 192.168.68.55 netmask 0xffffff00 broadcast 192.168.68.255\n"
            "utun0: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1380\n"
            "\tinet6 fe80::1%utun0 prefixlen 64 scopeid 0x9\n"
            "utun2: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280\n"
            "\tinet 100.100.12.34 --> 100.100.12.34 netmask 0xffffffff\n"
        )
        if self.vpn:
            text += (
                "utun4: flags=80d1<UP,POINTOPOINT,RUNNING,NOARP,MULTICAST> mtu 1406\n"
                "\tinet 10.242.18.45 --> 10.242.18.45 netmask 0xfffffc00\n"
            )
        return text

    def _connect(self, address: Tuple[str, int], timeout: Any = None, *args: Any, **kwargs: Any) -> FakeSocket:
        host, port = str(address[0]), int(address[1])
        self.events.append(("connect", host, port, timeout))
        if host == "127.0.0.1":
            if port in self.listening:
                return FakeSocket(host, port)
            raise ConnectionRefusedError(61, "Connection refused")
        if host.lower() in self.up:
            return FakeSocket(self.dns.get(host.lower(), host if is_ipv4_literal(host) else "192.0.2.10"), port)
        raise socket.timeout("timed out")

    def _ping(self, ip: str, timeout_sec: Any = None) -> Tuple[bool, Optional[float]]:
        self.events.append(("ping", str(ip)))
        return (True, 1.0) if str(ip) in self.ping_answers else (False, None)

    def _kill(self, pid: int, sig: int) -> None:
        if sig == 0:
            if pid not in self.procs:
                raise ProcessLookupError(3, "No such process")
            return None
        if pid not in self.procs:
            self.events.append(("kill-miss", pid, int(sig)))  # signal to a PID that no longer exists
            raise ProcessLookupError(3, "No such process")
        self.events.append(("kill", pid, int(sig)))
        del self.procs[pid]
        return None

    def _unmount_ok(self, tool: str, target: str) -> int:
        wanted = mount_mod.normalize_mount_path(target)
        for mp in list(self.mounted):
            if mount_mod.normalize_mount_path(mp) == wanted:
                del self.mounted[mp]
                self.stale_mounts.discard(mp)  # whatever is mounted there next is a new mount
                return 0
        return 1

    def _lsf_default(self, argv: List[str]) -> Tuple[int, str, str]:
        if "--sftp-server-command" in argv:
            return 1, "", "wsl.exe: not found"
        return 0, "", ""

    def _ssh_default(self, argv: List[str], kwargs: Dict[str, Any]) -> Any:
        """Answer remote worker requests (`run_worker_op`) through `worker_responder`; refuse everything else."""
        raw = kwargs.get("input")
        if self.worker_responder is not None and isinstance(raw, str) and raw.strip():
            try:
                req = json.loads(raw)["req"]
            except (ValueError, KeyError, TypeError):
                req = None
            if isinstance(req, dict):
                answer = self.worker_responder(argv[-2], req)
                if answer is not None:
                    return completed(argv, 0, json.dumps(answer) + "\n", "")
        return completed(argv, 255, "", "ssh: connect to host port 22: Connection refused")

    def _popen(self, argv: Sequence[Any], **kwargs: Any) -> FakeProc:
        args = [str(a) for a in argv]
        if os.path.basename(args[0]) != "rclone" or args[1:3] != ["serve", "nfs"]:
            self.case._blocked(f"subprocess.Popen({args[:4]!r})")
        pid = self.new_pid()
        self.events.append(("rclone-serve", args, pid))
        if self.rclone_serve_hook(args):
            self.procs[pid] = " ".join(args)
            if "--addr" in args:
                self.listening.add(int(args[args.index("--addr") + 1].rsplit(":", 1)[1]))
        return FakeProc(self, pid, args)

    def _run(self, cmd: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, (str, bytes)):
            return self.case._blocked(f"subprocess.run(shell command {cmd!r})")
        argv = [str(c) for c in cmd]
        tool = os.path.basename(argv[0])
        if tool == "ps":
            self.events.append(("ps", argv))
            if "-p" in argv:
                pid = int(argv[argv.index("-p") + 1])
                if pid in self.procs:
                    return completed(argv, 0, self.procs[pid] + "\n")
                return completed(argv, 1, "")
            return completed(argv, 0, "".join(f"{pid} {cmdline}\n" for pid, cmdline in sorted(self.procs.items())))
        if tool in ("pgrep", "pkill"):
            self.events.append((tool, argv))
            pattern = argv[-1]
            hits = [pid for pid, cmdline in sorted(self.procs.items()) if "-f" in argv and re.search(pattern, cmdline)]
            if tool == "pkill":
                for pid in hits:
                    self.events.append(("kill", pid, 15))
                    del self.procs[pid]
            return completed(argv, 0 if hits else 1, "".join(f"{pid}\n" for pid in hits))
        if tool in ("osascript", "killall"):
            self.events.append((tool, argv))
            return completed(argv, 0)
        if tool == "ifconfig":
            self.events.append(("ifconfig",))
            return completed(argv, 0, self.ifconfig_text())
        if tool == "tailscale":
            self.events.append(("tailscale", argv))
            if self.tailscale_state is None:
                return completed(argv, 1, "", "not running")
            return completed(argv, 0, json.dumps({"BackendState": self.tailscale_state}))
        if tool == "launchctl":
            self.events.append(("launchctl", argv))
            return completed(argv, self.launchctl_hook(argv))
        if tool == "diskutil" or tool == "umount":
            target = argv[-1]
            rc = self.unmount_hook(tool, target)
            self.events.append(("unmount", target, tool, rc))
            return completed(argv, rc, "", "" if rc == 0 else "Unmount failed")
        if tool == "mount" and "-t" in argv:
            mount_point, opts = argv[-1], argv[argv.index("-o") + 1]
            rc, err = self.nfs_mount_hook(mount_point, opts)
            self.events.append(("nfs-mount", mount_point, opts, argv[-2], rc))
            if rc == 0:
                self.mounted[mount_point] = NFS_OPTS
            return completed(argv, rc, "", err)
        if tool == "rclone":
            if argv[1] == "lsf":
                self.events.append(("rclone-lsf", argv))
                outcome = self.rclone_lsf_hook(argv)
                if isinstance(outcome, BaseException):
                    raise outcome
                rc, out, err = outcome
                return completed(argv, rc, out, err)
            self.events.append(("rclone", argv))
            return completed(argv, 0, "")
        if tool == "sftp":
            self.events.append(("sftp", argv))
            outcome = self.sftp_hook(argv, kwargs)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if tool == "ssh":
            self.events.append(("ssh", argv, kwargs.get("input"), kwargs.get("stdin")))
            outcome = self.ssh_hook(argv, kwargs)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if tool == "sh" and "rf-bg-rm" in argv:
            doomed = argv[-1]
            self.events.append(("bg-rm", doomed))
            shutil.rmtree(doomed, ignore_errors=True)  # guarded: only ever inside the sandbox
            return completed(argv, 0)
        return self.case._blocked(f"subprocess.run({argv[:4]!r})")


def nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)
