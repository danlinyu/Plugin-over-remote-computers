"""A small simulated world that drives the REAL `reconcile_mounts_once` for bounded model checking.

Nothing here touches the live machine: every path lives under a caller-supplied temp dir, `Path.home()` is
patched to a fake home, and any real `subprocess.run/Popen`, `socket.create_connection/getaddrinfo` or
signalling `os.kill` is recorded as an "unmocked" call (and raises) so a leak fails the test loudly.

What is real and what is simulated
----------------------------------
REAL (executed unmodified): `reconcile_mounts_once`, `unmount_machine_mounts`, `_get_machine_daemon_metas`,
`_machine_has_active_mounts`, `_try_acquire_mount_lock` (a real `flock` on a temp `mount-all.lock`),
`_cleanup_unmounted_empty_dir`, `is_mounted`, `normalize_mount_path`, `safe_lexical_resolve`, the
`mounts.json` registry helpers, and all daemon-metadata file I/O.

SIMULATED (the adversarial environment): the kernel mount table, `unmount_sshfs`, the daemon processes
(`os.kill(pid, 0)`, `_safe_kill_rclone_daemon_pid`), `_probe_mount_health`, `mount_single_machine_root`,
TCP probing (`FleetTransport.fast_probe_all_endpoints` / `resolve_endpoint`), the VPN tunnel check, Finder
refresh, cache cleanup and `time.sleep`.

Underscore-prefixed `remote_fleet` names patched here (all in `remote_fleet.mac_integration`):
`_daemons_dir`, `_safe_kill_rclone_daemon_pid`, `_probe_mount_health`, `_refresh_finder_paths`,
`_has_active_vpn_tunnel`.
"""

from __future__ import annotations

from contextlib import ExitStack
import errno
import fcntl
import json
import os
import pathlib
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple
import unicodedata
from unittest.mock import patch

from remote_fleet import mac_integration as mi
from remote_fleet.config import FleetConfig, MachineConfig, get_mounts_registry_path
from remote_fleet.mount import normalize_mount_path
from remote_fleet.transport import EndpointStatus, FleetTransport


TICK_SEC = 4.0  # `watch_fleet_mounts` default interval
FAST_TICK_SEC = 1.2  # its cadence after `needs_fast_recheck`
OFFLINE_THRESHOLD = 3
MIN_BACKOFF_SEC = 15.0
MAX_BACKOFF_SEC = 600.0
MOUNT_MODES = ("ok", "fail", "partial", "perm", "ok_ts", "raise", "stale_session")


# --------------------------------------------------------------------------------------------------------
# Machine presets
# --------------------------------------------------------------------------------------------------------
def make_pc() -> Tuple[MachineConfig, List[str]]:
    """A Windows LAN PC: SSD `C`, parked HDD `D`, WSL distro on `Y`."""
    return (
        MachineConfig(
            id="pc", name="Home PC", lan_host="192.168.68.70", tailscale_host="100.93.148.108", user="u",
            os="windows",
        ),
        ["C", "D", "Y"],
    )


def make_spark() -> Tuple[MachineConfig, List[str]]:
    return (
        MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local", user="u", os="linux",
                      tags=["linux", "gpu", "spark"]),
        ["Home"],
    )


def make_hawk(opt_in_only: bool = False, machine_id: str = "hawk") -> Tuple[MachineConfig, List[str]]:
    """A VPN-gated Slurm login node."""
    return (
        MachineConfig(id=machine_id, name=f"{machine_id} (Slurm)", lan_host=f"{machine_id}.example.edu", user="u",
                      os="linux", tags=["hpc", "slurm", "vpn"], opt_in_only=opt_in_only),
        ["Home"],
    )


class FsSpy:
    """Records every path handed to `stat` / `lstat` / `readlink` while active (the calls that can block
    for the full NFS timeout on a wedged mount point). Works on Python 3.9 (pathlib keeps its own references
    to `os.stat` / `os.lstat` there) and on 3.12."""

    def __init__(self) -> None:
        self.touched: List[Tuple[str, str]] = []
        self._stack: Optional[ExitStack] = None

    def _wrap(self, name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def spy(path: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                self.touched.append((name, os.fsdecode(os.fspath(path))))
            except TypeError:  # a file descriptor
                pass
            return real(path, *args, **kwargs)

        return spy

    def __enter__(self) -> "FsSpy":
        stack = ExitStack()
        self._stack = stack
        for name in ("stat", "lstat", "readlink"):
            stack.enter_context(patch.object(os, name, new=self._wrap(name, getattr(os, name))))
        accessor = getattr(pathlib, "_NormalAccessor", None)
        if accessor is not None:  # Python <= 3.10
            for name in ("stat", "lstat"):
                real = getattr(pathlib._normal_accessor, name)  # type: ignore[attr-defined]
                stack.enter_context(patch.object(accessor, name, new=staticmethod(self._wrap(name, real))))
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._stack is not None
        self._stack.close()

    def paths(self) -> Set[str]:
        return {p for _name, p in self.touched}


class Violation:
    """One broken invariant on one tick.

    `msg` and `ctx` are stable (no measured numbers) and together identify the kind of failure; `detail`
    carries the numbers of this particular occurrence."""

    __slots__ = ("inv", "machine", "msg", "ctx", "detail")

    def __init__(self, inv: str, machine: str, msg: str, ctx: Optional[Dict[str, Any]] = None, detail: str = "") -> None:
        self.inv = inv
        self.machine = machine
        self.msg = msg
        self.ctx = ctx or {}
        self.detail = detail

    @property
    def sig(self) -> Tuple[Any, ...]:
        return (self.inv, self.machine, self.msg, tuple(sorted(self.ctx.items())))

    def __repr__(self) -> str:
        extra = f" {self.ctx}" if self.ctx else ""
        more = f" ({self.detail})" if self.detail else ""
        return f"[{self.inv}] {self.machine}: {self.msg}{extra}{more}"


class Snap:
    """A full snapshot of world + watcher + monitor state; `key` is its time-translation-invariant hash key."""

    __slots__ = ("env", "mounted", "dead", "stale", "states", "now", "fast", "first", "metas", "children",
                 "registry", "mon", "key", "wkey")


# --------------------------------------------------------------------------------------------------------
# The world
# --------------------------------------------------------------------------------------------------------
class SimWorld:
    """Simulated Mac + fleet. Use as a context manager; all patches are undone on exit."""

    def __init__(
        self,
        tmp: str,
        machines: Sequence[Tuple[MachineConfig, List[str]]],
        root_name: str = "X10 Pro/RemoteComputers",
        nfd_table: bool = False,
    ) -> None:
        base = Path(tmp).resolve()
        self.base = base
        self.home = base / "home"
        self.cache = self.home / ".cache" / "remote-fleet"
        self.daemons = self.cache / "daemons"
        self.daemons.mkdir(parents=True)
        self.cfg_dir = base / "cfg"
        self.cfg_dir.mkdir()
        self.root = base.joinpath(*root_name.split("/"))
        self.nfd_table = nfd_table

        self.ids: List[str] = [m.id for m, _d in machines]
        self.machine: Dict[str, MachineConfig] = {m.id: m for m, _d in machines}
        self.drives: Dict[str, List[str]] = {m.id: list(d) for m, d in machines}
        self.container: Dict[str, Path] = {}
        self.inode: Dict[str, int] = {}
        self.pid_of: Dict[str, int] = {}
        self.stem_of_pid: Dict[int, Tuple[str, str]] = {}
        self._by_norm: Dict[str, Tuple[str, str]] = {}
        self._mp: Dict[Tuple[str, str], str] = {}
        next_pid = 40001
        for mid in self.ids:
            cdir = self.root / mid
            cdir.mkdir(parents=True)
            (cdir / ".metadata_never_index").touch()
            self.container[mid] = cdir
            self.inode[mid] = cdir.stat().st_ino
            for drv in self.drives[mid]:
                stem = f"{mid}-{drv}"
                self.pid_of[stem] = next_pid
                self.stem_of_pid[next_pid] = (mid, drv)
                next_pid += 1
                mp = str(cdir / drv)
                self._mp[(mid, drv)] = mp
                self._by_norm[normalize_mount_path(mp)] = (mid, drv)

        self._registry_path = str(self.cfg_dir / "mounts.json")
        self.cfg = FleetConfig(machines=[m for m, _d in machines])
        self.tr = FleetTransport(self.cfg)

        # ---- environment (adversary-controlled) ----
        self.up: Dict[str, bool] = {mid: True for mid in self.ids}
        self.vpn = False
        self.mode = "ok"
        self.mode_override: Dict[str, str] = {}  # scripted traces only: a per-machine mount outcome
        self.tick_kwargs: Dict[str, Any] = {}  # scripted traces only: extra `reconcile_mounts_once` arguments
        self.adv_lock = False
        self.umount_fail = False
        self.umount_fail_drives: Set[Tuple[str, str]] = set()  # scripted traces only: per-drive wedges
        # ---- simulated kernel / processes ----
        self.mounted: Dict[str, Set[str]] = {mid: set() for mid in self.ids}
        self.dead: Set[str] = set()  # stems whose daemon process is gone
        self.stale: Set[str] = set()  # machine ids whose mounts no longer answer
        # ---- the watcher's own memory ----
        self.states: Dict[str, Dict[str, Any]] = {}
        self.now = 1000.0
        self.fast = False
        self.first = True
        # ---- per-tick observation ----
        self.fx: List[Tuple[Any, ...]] = []
        self.unmocked: List[str] = []
        self.logs: List[str] = []
        self.mon = Monitor(self)

        self._stack: Optional[ExitStack] = None
        self._adv_fd = -1
        self._probe_fd = -1
        self._disk_metas: Dict[str, str] = {}
        self._disk_children: Dict[str, Tuple[Tuple[str, str, str], ...]] = {}
        self._disk_registry: Optional[str] = None
        self._host_cache: Dict[str, str] = {}

    # ---------------------------------------------------------------- context management
    def __enter__(self) -> "SimWorld":
        stack = ExitStack()
        self._stack = stack
        stack.enter_context(patch.dict(os.environ, {
            "REMOTE_FLEET_CONFIG_DIR": str(self.cfg_dir),
            "REMOTE_FLEET_SELF": "sim-mac",
        }))
        for name in ("REMOTE_FLEET_CONFIG", "REMOTE_FLEET_SKIP_TCP_PROBE", "REMOTE_FLEET_SSH_BIN",
                     "REMOTE_FLEET_TAILSCALE_BIN"):
            os.environ.pop(name, None)
        p = stack.enter_context
        home = self.home
        daemons = self.daemons
        # Plain functions (not MagicMocks): a model-checking run makes hundreds of thousands of calls
        p(patch("remote_fleet.mac_integration.Path.home", new=classmethod(lambda cls: home)))
        p(patch("remote_fleet.mac_integration.platform.system", new=lambda: "Darwin"))
        p(patch("remote_fleet.mac_integration._daemons_dir", new=lambda: daemons))
        p(patch("remote_fleet.mac_integration.get_macos_mount_table", new=self.table))
        p(patch("remote_fleet.mount.get_macos_mount_table", new=self.table))
        p(patch("remote_fleet.mac_integration.unmount_sshfs", new=self._fake_unmount))
        p(patch("remote_fleet.mac_integration._safe_kill_rclone_daemon_pid", new=self._fake_kill_daemon))
        p(patch("remote_fleet.mac_integration._probe_mount_health", new=self._fake_health))
        p(patch("remote_fleet.mac_integration.mount_single_machine_root", new=self._fake_mount))
        p(patch("remote_fleet.mac_integration._refresh_finder_paths", new=self._fake_finder))
        p(patch("remote_fleet.mac_integration.cleanup_remote_fleet_cache", new=self._fake_cleanup))
        p(patch("remote_fleet.mac_integration._has_active_vpn_tunnel", new=lambda: self.vpn))
        p(patch.object(self.tr, "fast_probe_all_endpoints", new=self._fake_probe_all))
        p(patch.object(self.tr, "resolve_endpoint", new=self._fake_resolve))
        # Anything below must never really happen
        p(patch("os.kill", new=self._fake_os_kill))
        p(patch("time.sleep", new=self._fake_sleep))
        p(patch("subprocess.run", new=self._boom("subprocess.run")))
        p(patch("subprocess.Popen", new=self._boom("subprocess.Popen")))
        p(patch("socket.create_connection", new=self._boom("socket.create_connection")))
        p(patch("socket.getaddrinfo", new=self._boom("socket.getaddrinfo")))

        self.cache.mkdir(parents=True, exist_ok=True)
        lock_path = str(self.cache / "mount-all.lock")
        self._adv_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        self._probe_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        stack.callback(self._close_fds)
        # A real mount always records the permanent container entry; start from that steady state
        reg = {str(self.container[mid]): {"machine_id": mid, "remote_root": "~", "container_only": "1"}
               for mid in self.ids}
        assert str(get_mounts_registry_path()) == self._registry_path
        self._write_registry_text(json.dumps(reg, indent=2, sort_keys=True) + "\n")
        self._scan_disk()
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._stack is not None
        self._stack.close()
        self._stack = None

    def _close_fds(self) -> None:
        for fd in (self._adv_fd, self._probe_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._adv_fd = self._probe_fd = -1

    def _boom(self, what: str) -> Callable[..., Any]:
        def _raise(*args: Any, **kwargs: Any) -> Any:
            self.unmocked.append(f"{what}{args[:1]!r}")
            raise AssertionError(f"unmocked {what} {args[:1]!r}")

        return _raise

    # ---------------------------------------------------------------- lock
    def _lock_free(self) -> bool:
        """True iff nobody holds `mount-all.lock` right now (probed through an independent descriptor)."""
        try:
            fcntl.flock(self._probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(self._probe_fd, fcntl.LOCK_UN)
        return True

    def watcher_holds_lock(self) -> bool:
        return (not self.adv_lock) and (not self._lock_free())

    def set_adv_lock(self, held: bool) -> None:
        if held and not self.adv_lock:
            fcntl.flock(self._adv_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif not held and self.adv_lock:
            fcntl.flock(self._adv_fd, fcntl.LOCK_UN)
        self.adv_lock = held

    # ---------------------------------------------------------------- simulated OS surface
    def reach(self, mid: str) -> bool:
        m = self.machine[mid]
        if m.is_opt_in_mount():
            return self.vpn and self.up[mid]
        return self.up[mid]

    def _ep(self, m: MachineConfig) -> EndpointStatus:
        ok = self.reach(m.id)
        return EndpointStatus(machine_id=m.id, transport="lan" if ok else "unreachable", host=m.lan_host,
                              port=m.port, reachable=ok, latency_ms=1.0 if ok else None,
                              error="" if ok else "timed out")

    def table(self) -> Dict[str, str]:
        out: Dict[str, str] = {"/": "apfs, sealed, local, read-only, journaled"}
        for mid in self.ids:
            for drv in self.mounted[mid]:
                mp = self._mp[(mid, drv)]
                if self.nfd_table:
                    mp = unicodedata.normalize("NFD", mp)
                out[mp] = "nfs, nodev, nosuid, mounted by sim"
        return out

    def _fake_probe_all(self, ms: List[MachineConfig], **kw: Any) -> Dict[str, EndpointStatus]:
        for m in ms:
            self.fx.append(("probe", m.id))
        return {m.id: self._ep(m) for m in ms}

    def _fake_resolve(self, m: MachineConfig, **kw: Any) -> EndpointStatus:
        self.fx.append(("resolve", m.id))
        return self._ep(m)

    def _fake_unmount(self, path: Path) -> Dict[str, Any]:
        hit = self._by_norm.get(normalize_mount_path(str(path)))
        lock_ok = self.watcher_holds_lock()
        if hit is None or hit[1] not in self.mounted[hit[0]]:
            self.fx.append(("unmount_noop", hit[0] if hit else "?", str(path), lock_ok))
            return {"ok": True, "unmounted": False, "message": "not mounted"}
        mid, drv = hit
        if self.umount_fail or hit in self.umount_fail_drives:
            self.fx.append(("unmount", mid, drv, lock_ok, False))
            return {"ok": False, "error": f"Failed to unmount {path}"}
        self.mounted[mid].discard(drv)
        if not self.mounted[mid]:
            self.stale.discard(mid)
        self.fx.append(("unmount", mid, drv, lock_ok, True))
        return {"ok": True, "unmounted": True, "local_path": str(path)}

    def _fake_kill_daemon(self, pid: int) -> None:
        hit = self.stem_of_pid.get(int(pid))
        lock_ok = self.watcher_holds_lock()
        if hit is None:
            self.fx.append(("kill_unknown", "?", int(pid), lock_ok))
            return
        mid, drv = hit
        self.fx.append(("kill", mid, drv, drv in self.mounted[mid], lock_ok))
        self.dead.add(f"{mid}-{drv}")

    def _fake_os_kill(self, pid: int, sig: int) -> None:
        if sig != 0:
            self.unmocked.append(f"os.kill({pid}, {sig})")
            raise AssertionError(f"unmocked os.kill({pid}, {sig})")
        hit = self.stem_of_pid.get(int(pid))
        if hit is None or f"{hit[0]}-{hit[1]}" in self.dead:
            raise ProcessLookupError(errno.ESRCH, "No such process")

    def _fake_health(self, mount_point: Path, log_stem: str, **kw: Any) -> str:
        hit = self._by_norm.get(normalize_mount_path(str(mount_point)))
        mid = hit[0] if hit else "?"
        if hit is None or hit[1] not in self.mounted[mid]:
            verdict = "gone"
        elif mid in self.stale:
            verdict = "unresponsive"
        elif log_stem in self.dead:
            verdict = "dead_daemon"
        else:
            verdict = "healthy"
        self.fx.append(("health", mid, log_stem, verdict))
        return verdict

    def _fake_finder(self, paths: List[Path]) -> None:
        self.fx.append(("finder", "*", len(paths)))

    def _fake_cleanup(self, *a: Any, **kw: Any) -> Dict[str, Any]:
        self.fx.append(("cleanup", "*", self.watcher_holds_lock()))
        return {"removed_count": 0}

    def _fake_sleep(self, sec: float) -> None:
        self.fx.append(("sleep", "*", float(sec)))

    def _meta_text(self, mid: str, drv: str, host: str) -> str:
        return json.dumps({
            "schema": mi.DAEMON_SCHEMA_VERSION, "pid": self.pid_of[f"{mid}-{drv}"], "port": 51000,
            "host": host, "machine_id": mid, "mount_point": self._mp[(mid, drv)],
        }, sort_keys=True)

    def attach(self, mid: str, drv: str, host: str) -> None:
        """Simulate one fresh, healthy `rclone serve nfs` + NFS mount (what a successful mount leaves behind)."""
        stem = f"{mid}-{drv}"
        os.makedirs(self._mp[(mid, drv)], exist_ok=True)
        self.mounted[mid].add(drv)
        self.dead.discard(stem)
        with open(self.daemons / f"{stem}.json", "w", encoding="utf-8") as fp:
            fp.write(self._meta_text(mid, drv, host))

    def _record_registry(self, mid: str, drvs: List[str]) -> None:
        try:
            with open(self._registry_path, "r", encoding="utf-8") as fp:
                reg = json.loads(fp.read())
        except (OSError, ValueError):
            reg = {}
        cdir = str(self.container[mid])
        reg.setdefault(cdir, {"machine_id": mid, "remote_root": "~", "container_only": "1"})
        for drv in drvs:
            reg[self._mp[(mid, drv)]] = {"machine_id": mid, "remote_root": f"{drv}:/"}
        self._write_registry_text(json.dumps(reg, indent=2, sort_keys=True) + "\n")

    def _write_registry_text(self, text: Optional[str]) -> None:
        if text is None:
            try:
                os.unlink(self._registry_path)
            except OSError:
                pass
            return
        with open(self._registry_path, "w", encoding="utf-8") as fp:
            fp.write(text)

    def do_mount(self, mid: str, mode: str) -> Dict[str, Any]:
        """What a real `mount_single_machine_root` would leave behind and return for mount outcome `mode`."""
        m = self.machine[mid]
        if mode == "raise":
            raise OSError(errno.ENOSPC, "No space left on device")
        if not self.reach(mid):
            return {"ok": False, "offline": True, "machine_id": mid, "error": "Unreachable (timed out)"}
        if mode == "fail":
            return {"ok": False, "machine_id": mid, "error": f"SFTP connection failed on {m.lan_host}"}
        if mode == "perm":
            return {"ok": False, "machine_id": mid, "permission_denied": True,
                    "error": f"Cannot access {self.container[mid]}: [Errno 1] Operation not permitted"}
        if mode == "stale_session":
            return {"ok": False, "machine_id": mid, "error": "No user exists for uid 501"}
        all_drives = self.drives[mid]
        want = all_drives if mode in ("ok", "ok_ts") else all_drives[:1]
        host = m.tailscale_host if (mode == "ok_ts" and m.tailscale_host) else m.lan_host
        done: List[str] = []
        failed: List[str] = []
        live = self._disk_metas_live()
        for drv in all_drives:
            stem = f"{mid}-{drv}"
            attached = drv in self.mounted[mid]
            healthy = attached and stem not in self.dead and mid not in self.stale and stem in live
            if healthy:
                done.append(drv)
                continue
            if drv not in want:
                if not attached:
                    failed.append(drv)
                continue
            if attached and self.umount_fail:
                # a wedged dead mount cannot be torn down, so it cannot be replaced either
                failed.append(drv)
                continue
            self.attach(mid, drv, host)
            done.append(drv)
        if not failed and set(done) >= self.mounted[mid]:
            self.stale.discard(mid)
        if not done:
            return {"ok": False, "machine_id": mid, "error": "; ".join(f"{d}: timed out" for d in failed)}
        self._record_registry(mid, done)
        res: Dict[str, Any] = {"ok": True, "machine_id": mid, "mount_point": str(self.container[mid])}
        if m.os == "windows":
            link = self.container[mid] / "Home"
            if "C" in done and not os.path.lexists(str(link)):
                os.symlink("C/Users/u", str(link))
            res["drives"] = [f"{d}:/" for d in done if d != "Y"]
            if "Y" in done:
                res["wsl_mounts"] = [{"mount_name": "Y", "distro": "Ubuntu"}]
        if failed:
            res["failed_drives"] = [f"{d}: timed out" for d in failed]
        return res

    def _disk_metas_live(self) -> Set[str]:
        return {name[:-5] for name in os.listdir(self.daemons) if name.endswith(".json")}

    def _fake_mount(self, transport: FleetTransport, m: MachineConfig, base_dir: Path, **kw: Any) -> Dict[str, Any]:
        lock_ok = self.watcher_holds_lock()
        entry: List[Any] = ["mount", m.id, lock_ok, None, bool(self.mounted[m.id])]
        self.fx.append(entry)  # type: ignore[arg-type]
        res = self.do_mount(m.id, self.mode_override.get(m.id, self.mode))
        entry[3] = bool(res.get("ok"))
        return res

    # ---------------------------------------------------------------- environment events
    def enabled(self, ev: str) -> bool:
        """Is `ev` a real change in the current state? (A disabled event would just be a plain `tick`.)"""
        kind, _, arg = ev.partition(":")
        if kind in ("tick", "t60", "t700", "wake", "lock", "wedge", "vpn", "flip"):
            return True
        if kind == "mode":
            return self.mode != arg
        if kind in ("unmount", "eject", "stale"):
            return bool(self.mounted[arg]) and not (kind == "stale" and arg in self.stale)
        if kind == "ejectone":
            return len(self.mounted[arg]) >= 2 and self.drives[arg][-1] in self.mounted[arg]
        if kind == "die":
            stem = f"{arg}-{self.drives[arg][0]}"
            return self.drives[arg][0] in self.mounted[arg] and stem not in self.dead and stem in self._disk_metas
        if kind == "handmount":
            return not self.mounted[arg] and self.reach(arg) and not any(
                s.startswith(arg + "-") for s in self._disk_metas)
        raise ValueError(f"unknown event {ev!r}")

    def apply(self, ev: str) -> Tuple[float, bool]:
        """Apply environment event `ev`; returns `(dt, force_health_check)` for the tick that follows it."""
        kind, _, arg = ev.partition(":")
        dt = FAST_TICK_SEC if self.fast else TICK_SEC
        force = False
        if kind == "tick":
            pass
        elif kind == "t60":
            dt = 60.0
        elif kind == "t700":
            dt = 700.0
        elif kind == "wake":
            force = True
        elif kind == "lock":
            self.set_adv_lock(not self.adv_lock)
        elif kind == "wedge":
            self.umount_fail = not self.umount_fail
        elif kind == "vpn":
            self.vpn = not self.vpn
        elif kind == "flip":
            self.up[arg] = not self.up[arg]
        elif kind == "mode":
            self.mode = arg
        elif kind == "unmount":
            # The user unmounts by hand (`fleet unmount-all`-style): mounts AND daemon records vanish
            self.mounted[arg].clear()
            self.stale.discard(arg)
            for drv in self.drives[arg]:
                try:
                    os.unlink(self.daemons / f"{arg}-{drv}.json")
                except OSError:
                    pass
            self.mon.note_manual_unmount(arg)
        elif kind == "eject":
            # Finder "Eject": mounts vanish, the daemons and their records stay behind
            self.mounted[arg].clear()
            self.stale.discard(arg)
            self.mon.note_manual_unmount(arg)
        elif kind == "ejectone":
            self.mounted[arg].discard(self.drives[arg][-1])
            self.mon.m[arg]["ejected"] = True
        elif kind == "die":
            self.dead.add(f"{arg}-{self.drives[arg][0]}")
        elif kind == "stale":
            self.stale.add(arg)
        elif kind == "handmount":
            for drv in self.drives[arg]:
                self.attach(arg, drv, self.machine[arg].lan_host)
            self._record_registry(arg, self.drives[arg])
            self.mon.note_manual_mount(arg)
        else:
            raise ValueError(f"unknown event {ev!r}")
        if kind in ("unmount", "handmount"):
            self._scan_disk()
        return dt, force

    # ---------------------------------------------------------------- one watcher tick
    def step(self, ev: str) -> Tuple[Optional[Dict[str, Any]], List[Violation]]:
        """Environment event `ev`, then one REAL watcher tick, then every safety invariant."""
        dt, force = self.apply(ev)
        return self.run_tick(dt, force, ev)

    def run_tick(self, dt: float, force: bool, ev: str = "tick") -> Tuple[Optional[Dict[str, Any]], List[Violation]]:
        self.now += dt
        force = force or self.first
        self.first = False
        self.fx = []
        pre = self.mon.observe_pre(force)
        stamp = self._fs_stamp()
        res: Optional[Dict[str, Any]] = None
        raised: Optional[BaseException] = None
        try:
            res = mi.reconcile_mounts_once(
                self.cfg, self.tr, self.root, self.root, self.states,
                now_mono=self.now, force_health_check=force, log_fn=self.logs.append, **self.tick_kwargs,
            )
        except Exception as exc:  # the invariant "a tick never raises" is judged by the monitor
            raised = exc
        # Re-read the file system only when something could have changed it (directory mtimes move whenever
        # an entry is added or removed, so even an unexpected change is noticed).
        if raised is not None or self._fs_stamp() != stamp or any(e[0] in ("mount", "unmount", "kill") for e in self.fx):
            self._scan_disk()
        viol = self.mon.check(pre, ev, force, res, raised)
        self.fast = bool(res and res.get("needs_fast_recheck"))
        del self.logs[:]
        return res, viol

    # ---------------------------------------------------------------- snapshot / restore
    def _fs_stamp(self) -> Tuple[Any, ...]:
        out: List[Any] = [os.stat(self.daemons).st_mtime_ns]
        for mid in self.ids:
            try:
                out.append(os.stat(self.container[mid]).st_mtime_ns)
            except OSError:
                out.append(None)
        try:
            st = os.stat(self._registry_path)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
        return tuple(out)

    def _scan_disk(self) -> None:
        metas: Dict[str, str] = {}
        for name in os.listdir(self.daemons):
            if name.endswith(".json"):
                with open(self.daemons / name, "r", encoding="utf-8") as fp:
                    metas[name[:-5]] = fp.read()
        self._disk_metas = metas
        children: Dict[str, Tuple[Tuple[str, str, str], ...]] = {}
        for mid in self.ids:
            rows: List[Tuple[str, str, str]] = []
            try:
                with os.scandir(self.container[mid]) as it:
                    for ent in it:
                        if ent.is_symlink():
                            rows.append((ent.name, "l", os.readlink(ent.path)))
                        elif ent.is_dir(follow_symlinks=False):
                            rows.append((ent.name, "d", ""))
                        else:
                            rows.append((ent.name, "f", ""))
            except OSError:
                rows.append(("<container missing>", "!", ""))
            children[mid] = tuple(sorted(rows))
        self._disk_children = children
        try:
            with open(self._registry_path, "r", encoding="utf-8") as fp:
                self._disk_registry = fp.read()
        except OSError:
            self._disk_registry = None

    def _meta_host(self, text: str) -> str:
        host = self._host_cache.get(text)
        if host is None:
            try:
                host = str(json.loads(text).get("host") or "")
            except ValueError:
                host = "<corrupt>"
            self._host_cache[text] = host
        return host

    def snapshot(self) -> Snap:
        s = Snap()
        s.env = (tuple(self.up[mid] for mid in self.ids), self.vpn, self.mode, self.adv_lock, self.umount_fail)
        s.mounted = tuple(frozenset(self.mounted[mid]) for mid in self.ids)
        s.dead = frozenset(self.dead)
        s.stale = frozenset(self.stale)
        s.states = {k: dict(v) for k, v in self.states.items()}
        s.now = self.now
        s.fast = self.fast
        s.first = self.first
        s.metas = dict(self._disk_metas)
        s.children = dict(self._disk_children)
        s.registry = self._disk_registry
        s.mon = self.mon.snapshot()
        s.wkey = self._key(s)
        s.key = (s.wkey, self.mon.key(s.mon, s.now))
        return s

    def _rel(self, value: Any, now: float) -> float:
        try:
            x = float(value or 0.0)
        except (TypeError, ValueError):
            x = 0.0
        return round(x - now, 3) if x > now else 0.0

    def _key(self, s: Snap) -> Tuple[Any, ...]:
        """Canonical state: absolute time is erased (only time-to-deadline matters to the watcher) and the
        never-read `last_host` field plus unbounded-but-irrelevant counters are normalised away."""
        per: List[Any] = []
        for idx, mid in enumerate(self.ids):
            st = s.states.get(mid)
            if st is None:
                wk: Any = None
            else:
                wk = (
                    min(int(st.get("fail_count") or 0), OFFLINE_THRESHOLD + 1),
                    min(int(st.get("consecutive_mount_errors") or 0), 5),
                    float(st.get("retry_backoff_sec") or 0.0),
                    self._rel(st.get("next_retry_at"), s.now),
                    self._rel(st.get("partial_retry_at"), s.now),
                    int(st.get("partial_retries_left") or 0),
                    float(st.get("partial_retry_delay") or 0.0),
                    str(st.get("last_status")),
                    bool(st.get("opt_in_hold")),
                    self._rel(st.get("next_vpn_probe_at"), s.now),
                )
            metas = tuple(sorted(
                (stem, self._meta_host(text), stem in s.dead)
                for stem, text in s.metas.items() if stem.startswith(mid + "-")
            ))
            per.append((tuple(sorted(s.mounted[idx])), metas, mid in s.stale, wk))
        return (s.env, s.fast, s.first, tuple(per))

    def restore(self, s: Snap) -> None:
        ups, self.vpn, self.mode, adv, self.umount_fail = s.env
        self.up = {mid: ups[i] for i, mid in enumerate(self.ids)}
        self.set_adv_lock(adv)
        self.mounted = {mid: set(s.mounted[i]) for i, mid in enumerate(self.ids)}
        self.dead = set(s.dead)
        self.stale = set(s.stale)
        self.states = {k: dict(v) for k, v in s.states.items()}
        self.now = s.now
        self.fast = s.fast
        self.first = s.first
        self.mon.restore(s.mon)
        # --- file system: apply only the differences ---
        for stem in list(self._disk_metas):
            if stem not in s.metas:
                os.unlink(self.daemons / f"{stem}.json")
        for stem, text in s.metas.items():
            if self._disk_metas.get(stem) != text:
                with open(self.daemons / f"{stem}.json", "w", encoding="utf-8") as fp:
                    fp.write(text)
        self._disk_metas = dict(s.metas)
        for mid in self.ids:
            have = self._disk_children.get(mid, ())
            want = s.children[mid]
            if have == want:
                continue
            cdir = self.container[mid]
            want_set = set(want)
            for name, kind, target in have:
                if (name, kind, target) in want_set:
                    continue
                path = cdir / name
                if kind == "d":
                    os.rmdir(path)
                elif kind != "!":
                    os.unlink(path)
            have_set = set(have)
            for name, kind, target in want:
                if (name, kind, target) in have_set:
                    continue
                path = cdir / name
                if kind == "d":
                    os.mkdir(path)
                elif kind == "l":
                    os.symlink(target, path)
                elif kind == "f":
                    open(path, "w").close()
        self._disk_children = dict(s.children)
        if self._disk_registry != s.registry:
            self._write_registry_text(s.registry)
            self._disk_registry = s.registry

    # ---------------------------------------------------------------- convenience for scripted traces
    def premount(self, mid: str) -> None:
        """Start a trace with `mid` already mounted (a previous watcher run or `fleet mount-all` did it)."""
        for drv in self.drives[mid]:
            self.attach(mid, drv, self.machine[mid].lan_host)
        self._record_registry(mid, self.drives[mid])
        self._scan_disk()

    def replay(self, events: Sequence[str]) -> List[Tuple[str, Optional[Dict[str, Any]], List[Violation]]]:
        out: List[Tuple[str, Optional[Dict[str, Any]], List[Violation]]] = []
        for ev in events:
            self._scan_disk()
            res, viol = self.step(ev if self.enabled(ev) else "tick")
            out.append((ev, res, viol))
        return out

    def actions(self, res: Optional[Dict[str, Any]]) -> List[str]:
        return [f"{a.get('machine_id')}:{a.get('action')}" for a in ((res or {}).get("actions") or [])]


# --------------------------------------------------------------------------------------------------------
# Safety monitors (the invariants, stated independently of the watcher's own bookkeeping)
# --------------------------------------------------------------------------------------------------------
class Monitor:
    """Watches every tick from the outside and reports broken invariants.

    It keeps its OWN minimal memory (consecutive missed probes, the backoff the watcher promised, whether
    the user unmounted an opt-in host during the current VPN session, ...) so that a stale or mis-reset
    field inside the watcher shows up as a disagreement instead of being trusted.
    """


    def __init__(self, world: SimWorld) -> None:
        self.w = world
        self.m: Dict[str, Dict[str, Any]] = {mid: self._fresh() for mid in world.ids}

    @staticmethod
    def _fresh() -> Dict[str, Any]:
        return {
            "miss": 0,  # consecutive ticks on which a mounted machine was probed and did not answer
            "manual": False,  # opt-in host: user unmounted it by hand during the current VPN session
            "delay": 0.0,  # retry delay promised after the latest failed attempt (0 = no failure pending)
            "not_before": 0.0,  # absolute time before which no mount attempt may happen
            "offl": 0,  # ticks seen unreachable AND unmounted since that failure
            "followups": 0,  # partial follow-up attempts since the last (re)connect
            "last_followup": -1e18,  # time of the latest follow-up attempt
            "bad": False,  # the watcher itself saw the mount unhealthy and has not repaired it yet
            "eject_seen_locked": False,  # context: a manual eject was first seen while the lock was busy
            "status_at_unmount": "",  # context: what the watcher believed when the user unmounted by hand
            "seen": False,  # the watcher has run at least one tick with this machine mounted
            "partial": False,  # the latest mount left some drives out
            "ejected": False,  # the user ejected a single drive in Finder (their choice; not re-mounted)
            "reset_seen": False,  # context: mounted+reachable tick since the failure (watcher wipes its backoff)
        }

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        return {mid: dict(v) for mid, v in self.m.items()}

    def restore(self, snap: Dict[str, Dict[str, Any]]) -> None:
        self.m = {mid: dict(v) for mid, v in snap.items()}

    def key(self, snap: Dict[str, Dict[str, Any]], now: float) -> Tuple[Any, ...]:
        out: List[Any] = []
        for mid in self.w.ids:
            v = snap[mid]
            nb = float(v["not_before"])
            out.append((min(v["miss"], OFFLINE_THRESHOLD + 1), v["manual"], v["delay"],
                        round(nb - now, 3) if nb > now else 0.0, min(v["offl"], 2), min(v["followups"], 4),
                        v["bad"], v["eject_seen_locked"], v["status_at_unmount"], v["seen"], v["partial"],
                        v["ejected"], v["reset_seen"]))
        return tuple(out)

    # ---- hooks called by environment events ----
    def note_manual_unmount(self, mid: str) -> None:
        v = self.m[mid]
        if self.w.machine[mid].is_opt_in_mount():
            # Only a mount the watcher has already seen can be "manually unmounted" from its point of view
            v["manual"] = bool(v["seen"])
            v["eject_seen_locked"] = False
            st = self.w.states.get(mid) or {}
            v["status_at_unmount"] = str(st.get("last_status")) if v["seen"] else ""
        v["bad"] = False
        v["partial"] = False
        v["ejected"] = False
        v["seen"] = False

    def note_manual_mount(self, mid: str) -> None:
        v = self.m[mid]
        v["manual"] = False
        v["delay"] = 0.0
        v["not_before"] = 0.0
        v["offl"] = 0
        v["followups"] = 0
        v["bad"] = False
        v["partial"] = False
        v["ejected"] = False
        v["seen"] = False

    # ---- per tick ----
    def observe_pre(self, force: bool) -> Dict[str, Any]:
        w = self.w
        pre: Dict[str, Any] = {"force": force, "vpn": w.vpn, "lock": w.adv_lock, "now": w.now, "m": {}}
        for mid in w.ids:
            stems = [s for s in w._disk_metas if s.startswith(mid + "-")]
            st = w.states.get(mid) or {}
            lan = w.machine[mid].lan_host
            pre["m"][mid] = {
                "mounts": frozenset(w.mounted[mid]),
                "metas": frozenset(stems),
                "reach": w.reach(mid),
                "dead": any(s in w.dead for s in stems),
                "host_ok": all(w._meta_host(w._disk_metas[s]) == lan for s in stems),
                "status": st.get("last_status"),
                "fail_count": int(st.get("fail_count") or 0),
                "partial_left": int(st.get("partial_retries_left") or 0),
                "stale": mid in w.stale,
            }
        if w.adv_lock:
            pre["disk"] = (dict(w._disk_metas), dict(w._disk_children), w._disk_registry)
        pre["mounted_all"] = {mid: frozenset(w.mounted[mid]) for mid in w.ids}
        return pre

    def check(
        self,
        pre: Dict[str, Any],
        ev: str,
        force: bool,
        res: Optional[Dict[str, Any]],
        raised: Optional[BaseException],
    ) -> List[Violation]:
        w = self.w
        now = w.now
        out: List[Violation] = []
        V = out.append

        # I0: nothing real was touched
        if w.unmocked:
            V(Violation("I0", "*", "unmocked real call", detail=str(w.unmocked)))
            del w.unmocked[:]

        # I9: a tick never raises and always returns the three documented keys
        if raised is not None:
            V(Violation("I9", "*", "tick raised", {"mode": w.mode}, f"{type(raised).__name__}: {raised}"))
        elif not isinstance(res, dict) or not (
            isinstance(res.get("ok"), bool) and isinstance(res.get("actions"), list)
            and isinstance(res.get("needs_fast_recheck"), bool)
        ):
            V(Violation("I9", "*", "malformed tick result", detail=repr(res)))
        actions = list((res or {}).get("actions") or [])
        aborted = raised is not None or bool((res or {}).get("stale_session"))

        mutated = False
        expected_fast = False
        table_norm = {normalize_mount_path(k) for k in w.table()}
        try:
            reg = json.loads(w._disk_registry or "{}")
        except ValueError:
            reg = {}
        for mid in w.ids:
            p = pre["m"][mid]
            v = self.m[mid]
            cfg = w.machine[mid]
            optin = cfg.is_opt_in_mount()
            fxm = [e for e in w.fx if e[1] == mid]
            probed = any(e[0] == "probe" for e in fxm)
            resolved = [e for e in fxm if e[0] == "resolve"]
            mounts = [e for e in fxm if e[0] == "mount"]
            unmounts = [e for e in fxm if e[0] == "unmount"]
            kills = [e for e in fxm if e[0] == "kill"]
            healths = [e for e in fxm if e[0] == "health"]
            acts = [a for a in actions if a.get("machine_id") == mid]
            had_mounts = bool(p["mounts"])
            had_metas = bool(p["metas"])
            miss_before = v["miss"]
            if mounts or unmounts or kills:
                mutated = True

            # I6: every mutation happens while THIS process holds mount-all.lock
            if any(not e[2] for e in mounts) or any(not e[3] for e in unmounts) or any(not e[4] for e in kills):
                V(Violation("I6", mid, "mount/unmount/daemon-kill without holding mount-all.lock", {"lock_busy": pre["lock"]}))

            # I1: a daemon is never killed while its mount is still attached
            for e in kills:
                if e[3]:
                    V(Violation("I1", mid, "daemon killed while its mount is still attached", detail=str(e[2])))

            # I2: the permanent container survives and is never mounted over
            cdir = w.container[mid]
            try:
                same_inode = os.stat(cdir).st_ino == w.inode[mid]
            except OSError:
                same_inode = False
            if not same_inode:
                V(Violation("I2", mid, "container directory was removed or replaced"))
            if normalize_mount_path(str(cdir)) in table_norm:
                V(Violation("I2", mid, "container directory itself is a mount point"))
            centry = reg.get(str(cdir))
            if not (isinstance(centry, dict) and centry.get("container_only") == "1"):
                V(Violation("I2", mid, "container_only registry entry was lost"))
            names = {row[0] for row in w._disk_children[mid]}
            if ".metadata_never_index" not in names:
                V(Violation("I2", mid, "Spotlight marker inside the container was deleted"))
            if any(drv not in names for drv in w.mounted[mid]):
                V(Violation("I2", mid, "directory of a still-mounted drive was removed"))

            # I7a: an unmounted opt-in host is never probed or mounted while the VPN is down
            if optin and not pre["vpn"] and not had_mounts and not had_metas and (probed or resolved or mounts):
                V(Violation("I7a", mid, "VPN down and unmounted, yet probed/mounted"))
            # I7b: ...and never port-probed while mounted with the VPN up (bar wake ticks / after a miss)
            if optin and pre["vpn"] and had_mounts and not force and miss_before == 0 and probed:
                V(Violation("I7b", mid, "port-probed while mounted over an active VPN",
                            {"watcher_fail_count_stale": p["fail_count"] > 0}))
            if resolved and not mounts and not aborted:
                V(Violation("I7b", mid, "endpoint re-resolved (a real port probe) without a mount attempt"))
            # I7e: a mounted opt-in host IS probed once the VPN is gone (otherwise it could never detach)
            if optin and not pre["vpn"] and had_mounts and not probed:
                V(Violation("I7e", mid, "VPN down and mounted, but not probed"))
            if not optin and not probed:
                V(Violation("I7e", mid, "ordinary machine was not probed this tick"))

            # I3 / I10: offline detach only after 3 consecutive missed probes, and then promptly
            missed = had_mounts and probed and not p["reach"]
            c = miss_before + 1 if missed else 0
            detached = any(a.get("action") == "detached_offline" for a in acts)
            if (detached or (missed and unmounts)) and c < OFFLINE_THRESHOLD:
                V(Violation("I3", mid, "detached as offline before 3 consecutive missed probes", detail=f"after {c}"))
            if detached and p["reach"]:
                V(Violation("I3", mid, "detached as offline although the machine answered"))
            if c >= OFFLINE_THRESHOLD and not pre["lock"] and not unmounts and not aborted:
                V(Violation("I3", mid, "3+ consecutive missed probes but no detach attempt", detail=f"{c} misses"))
            if missed and (c < OFFLINE_THRESHOLD or pre["lock"]):
                expected_fast = True
            v["miss"] = 0 if (unmounts or not missed) else c

            # I5: unreachable + unmounted => silence
            if not p["reach"] and not had_mounts and not had_metas and (mounts or unmounts or kills or acts or healths):
                V(Violation("I5", mid, "unreachable and unmounted, yet acted", detail=f"{[e[0] for e in fxm]} {acts}"))

            # I7c / I7d: respect a manual unmount for the rest of the VPN session; never auto-mount opt_in_only
            if optin and v["manual"] and pre["vpn"] and mounts:
                V(Violation("I7c", mid, "re-mounted during the same VPN session after a manual unmount", {
                    "eject_seen_while_lock_busy": v["eject_seen_locked"],
                    "watcher_status_at_unmount": v["status_at_unmount"],
                }))
                v["manual"] = False  # resync: the host is mounted again
            if cfg.opt_in_only and not had_mounts and mounts:
                V(Violation("I7d", mid, "opt_in_only host was auto-mounted", {
                    "eject_seen_while_lock_busy": v["eject_seen_locked"],
                }))
            if optin and v["manual"] and not had_mounts and had_metas and pre["lock"]:
                v["eject_seen_locked"] = True
            if optin and not pre["vpn"]:
                v["manual"] = False  # that VPN session is over

            # I4: backoff
            if len(mounts) > 1:
                V(Violation("I4", mid, "more than one mount attempt in one tick", detail=str(len(mounts))))
            for e in mounts:
                ok = bool(e[3])
                kind = "connect" if not had_mounts else ("repair" if unmounts else "followup")
                if kind == "followup":
                    v["followups"] += 1
                    # three quick follow-ups, then (drives still missing) at most one per PARTIAL_SLOW_RETRY_SEC
                    if v["followups"] > 3 and now - v["last_followup"] < mi.PARTIAL_SLOW_RETRY_SEC - 1e-6:
                        V(Violation("I4", mid, "partial follow-ups closer than the slow interval after the first 3",
                                    detail=f"{now - v['last_followup']:.0f}s"))
                    v["last_followup"] = now
                else:
                    if now < v["not_before"] - 1e-6:
                        V(Violation("I4", mid, "mount attempt before the promised retry time", {
                            "kind": kind, "after_2_offline_ticks": v["offl"] >= 2,
                            "mounted_and_reachable_since_failure": bool(v["reset_seen"] or had_mounts),
                        }, f"{v['not_before'] - now:.1f}s early"))
                    v["reset_seen"] = False
                    if ok:
                        v["delay"] = 0.0
                        v["not_before"] = 0.0
                        v["followups"] = 0
                    elif w.mode != "stale_session":  # (the watcher exits on a dead GUI session: nothing scheduled)
                        st = w.states.get(mid) or {}
                        promise = float(st.get("next_retry_at") or 0.0) - now
                        if not (MIN_BACKOFF_SEC - 1e-6 <= promise <= MAX_BACKOFF_SEC + 1e-6):
                            V(Violation("I4", mid, "retry delay outside [15s, 600s] after a failed attempt",
                                        {"kind": kind}, f"{promise:.1f}s"))
                        if promise < v["delay"] - 1e-6:
                            V(Violation("I4", mid, "retry delay shrank without a success", {
                                "kind": kind, "after_2_offline_ticks": v["offl"] >= 2,
                                "mounted_and_reachable_since_failure": bool(had_mounts),
                            }, f"{v['delay']:.0f}s -> {promise:.0f}s"))
                        v["delay"] = promise
                        v["not_before"] = now + promise
                    v["offl"] = 0
            if v["delay"] > 0 and not mounts:
                if not p["reach"] and not had_mounts:
                    v["offl"] += 1
                if p["reach"] and had_mounts:
                    v["reset_seen"] = True

            # I11: steady state is silent (no health probe, no SSH, no unmount)
            calm = (
                had_mounts and p["reach"] and not force and miss_before == 0
                and p["metas"] == frozenset(f"{mid}-{d}" for d in p["mounts"]) and not p["dead"] and p["host_ok"]
                and p["partial_left"] == 0 and p["status"] == "mounted"
            )
            if calm and (healths or mounts or unmounts or kills or acts or resolved):
                V(Violation("I11", mid, "steady state was not silent", detail=f"{[e[0] for e in fxm]} {acts}"))

            # bookkeeping for the liveness checks
            if any(e[3] != "healthy" for e in healths) or (had_mounts and p["dead"] and p["reach"] and probed):
                v["bad"] = True
            if any(bool(e[3]) for e in mounts) or not w.mounted[mid]:
                v["bad"] = False
            if mounts:
                v["partial"] = True  # (cleared just below unless some drives are still missing)
            if not w.mounted[mid] or set(w.mounted[mid]) == set(w.drives[mid]):
                v["partial"] = False
                v["ejected"] = False
            if v["ejected"]:
                v["partial"] = False
            v["seen"] = bool(w.mounted[mid])

        for e in w.fx:
            if e[0] == "cleanup":
                mutated = True
                if not e[2]:
                    V(Violation("I6", "*", "cache cleanup without holding mount-all.lock"))
            elif e[0] == "kill_unknown":
                V(Violation("I1", "*", "signalled a pid the simulation never created", detail=str(e[2])))

        # I6: while another process holds the lock a tick mutates nothing
        if pre["lock"]:
            disk_now = (w._disk_metas, w._disk_children, w._disk_registry)
            if mutated or disk_now != pre.get("disk") or {mid: frozenset(w.mounted[mid]) for mid in w.ids} != pre["mounted_all"]:
                V(Violation("I6", "*", "mounts/daemons/registry changed while another process held mount-all.lock"))

        # I10: needs_fast_recheck <=> a mounted machine missed a probe and is not yet detached
        if isinstance(res, dict) and not aborted:
            if bool(res.get("needs_fast_recheck")) != expected_fast:
                V(Violation("I10", "*", "needs_fast_recheck disagrees with the missed-probe state",
                            detail=f"got {res.get('needs_fast_recheck')}, expected {expected_fast}"))

        # I13: a tick never sleeps longer than one reconnect settle per machine
        slept = sum(e[2] for e in w.fx if e[0] == "sleep")
        if slept > 2.5 * len(w.ids) + 1e-6:
            V(Violation("I13", "*", "tick slept too long", detail=f"{slept:.1f}s"))
        return out


# --------------------------------------------------------------------------------------------------------
# Bounded exhaustive exploration
# --------------------------------------------------------------------------------------------------------
class Finding:
    """All occurrences of one kind of violation; `trace` is a shortest event sequence that produces it."""

    __slots__ = ("label", "count", "trace", "root", "example")

    def __init__(self, label: Any, trace: List[str], root: str, example: Violation) -> None:
        self.label = label
        self.count = 1
        self.trace = trace
        self.root = root
        self.example = example

    def __repr__(self) -> str:
        return f"{self.example!r}\n      root={self.root} trace={self.trace} (seen {self.count}x)"


def _no_known(_v: Violation) -> Optional[str]:
    return None


class Report:
    def __init__(self, known: Callable[[Violation], Optional[str]] = _no_known) -> None:
        self.known = known
        self.states = 0
        self.transitions = 0
        self.per_depth: List[int] = []
        self.findings: Dict[Any, Finding] = {}
        self.closure_runs = 0
        self.closure_ticks = 0

    def add(self, viol: Violation, trace: List[str], root: str) -> None:
        label = self.known(viol)
        key: Any = ("known", label) if label else viol.sig
        f = self.findings.get(key)
        if f is None:
            self.findings[key] = Finding(label, trace, root, viol)
        else:
            f.count += 1
            if len(trace) < len(f.trace):
                f.trace, f.root, f.example = trace, root, viol

    def unknown(self) -> List[Finding]:
        return [f for f in self.findings.values() if f.label is None]

    def known_hits(self) -> Dict[str, Finding]:
        return {str(f.label): f for f in self.findings.values() if f.label is not None}

    def summary(self) -> str:
        return (f"{self.states} distinct states, {self.transitions} transitions, frontier sizes {self.per_depth}, "
                f"{self.closure_runs} liveness runs ({self.closure_ticks} ticks)")


def explore(
    world: SimWorld,
    roots: Dict[str, Snap],
    alphabet: Sequence[str],
    depth: int,
    known: Callable[[Violation], Optional[str]] = _no_known,
    liveness: Any = True,
) -> Report:
    """Breadth-first search over ALL event sequences of length <= `depth` from every root, merging states
    with equal canonical keys. Because the search is breadth-first, the trace stored with each finding is a
    shortest one. Liveness closures then run from every distinct state reached (`liveness=True`) or only
    from the states at the final depth (`liveness="leaves"`)."""
    rep = Report(known)
    parent: Dict[Tuple[Any, ...], Tuple[Optional[Tuple[Any, ...]], str]] = {}
    frontier: List[Snap] = []
    for name, snap in roots.items():
        if snap.key not in parent:
            parent[snap.key] = (None, name)
            frontier.append(snap)
    everything: List[Snap] = list(frontier)

    def trace_of(key: Tuple[Any, ...]) -> Tuple[str, List[str]]:
        evs: List[str] = []
        cur: Optional[Tuple[Any, ...]] = key
        root_name = "?"
        while cur is not None:
            prev, label = parent[cur]
            if prev is None:
                root_name = label
            else:
                evs.append(label)
            cur = prev
        evs.reverse()
        return root_name, evs

    rep.per_depth.append(len(frontier))
    for _level in range(depth):
        nxt: List[Snap] = []
        for snap in frontier:
            root_name, prefix = trace_of(snap.key)
            for ev in alphabet:
                world.restore(snap)
                if not world.enabled(ev):
                    continue
                _res, viol = world.step(ev)
                rep.transitions += 1
                for v in viol:
                    rep.add(v, prefix + [ev], root_name)
                post = world.snapshot()
                if post.key not in parent:
                    parent[post.key] = (snap.key, ev)
                    nxt.append(post)
        frontier = nxt
        everything.extend(nxt)
        rep.per_depth.append(len(nxt))
    rep.states = len(parent)

    if liveness:
        memo: Dict[str, Dict[Tuple[Any, ...], float]] = {"benign": {}, "down": {}, "const": {}}
        for snap in (frontier if liveness == "leaves" else everything):
            root_name, prefix = trace_of(snap.key)
            for kind in ("benign", "down", "const"):
                for v in closure(world, snap, kind, memo[kind], rep):
                    rep.add(v, prefix + [f"<{kind}>"], root_name)
    return rep


def _pending_deadlines(world: SimWorld) -> List[float]:
    out: List[float] = []
    now = world.now
    for st in world.states.values():
        for field in ("next_retry_at", "partial_retry_at", "next_vpn_probe_at"):
            try:
                x = float(st.get(field) or 0.0)
            except (TypeError, ValueError):
                x = 0.0
            if x > now:
                out.append(x - now)
    for v in world.mon.m.values():
        if v["not_before"] > now:
            out.append(v["not_before"] - now)
    return out


def closure(
    world: SimWorld,
    snap: Snap,
    kind: str,
    memo: Dict[Tuple[Any, ...], float],
    rep: Optional[Report] = None,
    max_ticks: int = 60,
) -> List[Violation]:
    """Freeze the environment and let the watcher run until its state repeats, then judge the cycle.

    kind == "benign": everything reachable, VPN up, mounts succeed, lock free, unmounts work.
    kind == "down":   everything unreachable, VPN down, lock free, unmounts work.
    kind == "const":  the environment stays exactly as it is.

    The canonical state contains everything the watcher and the monitors can depend on, so a repeated state
    proves the behaviour in between repeats forever. Idle stretches are skipped by jumping straight to the
    next pending deadline: the watcher only ever compares `now` against stored deadlines, so the ticks in
    between would be identical to the idle tick just seen.

    `memo` maps already-judged states to the seconds they still needed to reach "everything mounted".
    """
    w = world
    w.restore(snap)
    if kind == "benign":
        for mid in w.ids:
            w.up[mid] = True
        w.vpn = True
        w.mode = "ok"
        w.set_adv_lock(False)
        w.umount_fail = False
    elif kind == "down":
        for mid in w.ids:
            w.up[mid] = False
        w.vpn = False
        w.set_adv_lock(False)
        w.umount_fail = False
    start = w.snapshot()
    if start.key in memo:
        return []
    if rep is not None:
        rep.closure_runs += 1
    out: List[Violation] = []
    seen: Dict[Tuple[Any, ...], int] = {start.wkey: 0}  # world + watcher only: the monitor is just an observer
    path: List[Tuple[Any, ...]] = [start.key]
    times: List[float] = [0.0]
    log: List[Dict[str, Any]] = []

    def all_mounted() -> bool:
        return all(
            set(w.mounted[mid]) == set(w.drives[mid]) or w.machine[mid].opt_in_only or w.mon.m[mid]["manual"]
            or w.mon.m[mid]["partial"] or w.mon.m[mid]["ejected"] or bool((w.states.get(mid) or {}).get("opt_in_hold"))
            for mid in w.ids
        )

    elapsed = 0.0
    goal_at: Optional[float] = 0.0 if all_mounted() else None
    idle = False
    cycle_from: Optional[int] = None
    tail_remaining: Optional[float] = None
    for _i in range(max_ticks):
        dt = FAST_TICK_SEC if w.fast else TICK_SEC
        if idle:
            pend = _pending_deadlines(w)
            if pend:
                dt = max(dt, min(pend))
        res, viol = w.run_tick(dt, False)
        if rep is not None:
            rep.closure_ticks += 1
        elapsed += dt
        out.extend(viol)
        fx = w.fx
        entry = {
            "mounts": [(e[1], bool(e[3])) for e in fx if e[0] == "mount"],
            "unmount_ok": [e[1] for e in fx if e[0] == "unmount" and e[4]],
            "unmount_try": [e[1] for e in fx if e[0] == "unmount"],
            "health": [e[1] for e in fx if e[0] == "health"],
            "actions": w.actions(res),
        }
        log.append(entry)
        idle = not (entry["mounts"] or entry["unmount_try"] or entry["health"] or entry["actions"])
        if goal_at is None and all_mounted():
            goal_at = elapsed
        cur = w.snapshot()
        if cur.key in memo:
            tail_remaining = memo[cur.key]
            path.append(cur.key)
            times.append(elapsed)
            break
        if cur.wkey in seen:
            cycle_from = seen[cur.wkey]
            break
        seen[cur.wkey] = len(path)
        path.append(cur.key)
        times.append(elapsed)
    else:
        out.append(Violation("L0", "*", f"{kind} closure: no repeated state", detail=f"within {max_ticks} ticks"))

    if cycle_from is not None:
        cycle = log[cycle_from:]
        cycle_time = elapsed - times[cycle_from]
        flap = [mid for e in cycle for mid in e["unmount_ok"]]
        succ = [a for e in cycle for a in e["actions"] if a.endswith(":mounted_online") or a.endswith(":remounted")]
        if flap and succ:
            out.append(Violation("L3", flap[0], "endless unmount/remount cycle with no environment change",
                                 {"closure": kind, "mount_lands_on": w.mode},
                                 f"period {cycle_time:.1f}s over {len(cycle)} tick(s)"))
        attempts = [mid for e in cycle for mid, _ok in e["mounts"]]
        for mid in sorted(set(attempts)):
            every = cycle_time / attempts.count(mid)
            if every < MIN_BACKOFF_SEC - 1e-6:
                out.append(Violation("L4", mid, "endless mount attempts faster than the minimum backoff",
                                     {"closure": kind, "unmount_wedged": w.umount_fail, "mode": w.mode,
                                      "flapping": bool(flap and succ)}, f"every {every:.1f}s"))
        for mid in sorted({mid for e in cycle for mid in e["health"]}):
            if mid not in attempts:
                out.append(Violation("L5", mid, "mount health-probed forever in steady state", {"closure": kind},
                                     f"period {cycle_time:.1f}s"))
        quiet = not attempts and not any(e["unmount_try"] for e in cycle)
        if kind == "benign":
            for mid in w.ids:
                cfg = w.machine[mid]
                st = w.states.get(mid) or {}
                mv = w.mon.m[mid]
                if not cfg.opt_in_only and not mv["manual"] and (not w.mounted[mid] or not quiet):
                    out.append(Violation("L1", mid, "benign environment, yet the machine never gets (stably) mounted",
                                         {"watcher_status": str(st.get("last_status")),
                                          "watcher_hold": bool(st.get("opt_in_hold"))}))
                if mv["partial"]:
                    out.append(Violation("L7", mid, "benign environment, yet drives that failed at connect time are never mounted",
                                         detail=f"only {sorted(w.mounted[mid])}"))
                if mv["bad"]:
                    out.append(Violation("L6", mid, "watcher saw the mount unhealthy but never repaired it"))
                orphans = {s for s in w._disk_metas if s.startswith(mid + "-")} - {f"{mid}-{d}" for d in w.mounted[mid]}
                if orphans:
                    out.append(Violation("L9", mid, "daemon left running forever for a drive that is no longer mounted",
                                         {"user_ejected_one_drive": bool(mv["ejected"])}, str(sorted(orphans))))
        elif kind == "down":
            for mid in w.ids:
                if w.mounted[mid]:
                    out.append(Violation("L2", mid, "everything down, yet mounts stay attached"))
                if any(s.startswith(mid + "-") for s in w._disk_metas):
                    out.append(Violation("L2", mid, "everything down, yet daemon records are left behind"))
            if any(e["mounts"] for e in log):
                out.append(Violation("L2", "*", "a mount was attempted while everything was down"))
            if not quiet or any(e["actions"] or e["health"] for e in cycle):
                out.append(Violation("L2", "*", "everything down, yet the watcher does not go quiet"))
        else:
            for mid in w.ids:
                if w.mounted[mid] and not w.reach(mid) and not w.adv_lock and not w.umount_fail:
                    out.append(Violation("L8", mid, "unreachable forever, yet never detached",
                                         {"vpn_up": w.vpn, "opt_in": w.machine[mid].is_opt_in_mount()}))
    # --- bounded time ---
    if kind == "benign" and not any(v.inv.startswith("L") for v in out):
        total: Optional[float] = goal_at
        if total is None and tail_remaining is not None:
            total = elapsed + tail_remaining
        if total is None:
            out.append(Violation("L1", "*", "benign environment, yet 'everything mounted' is never reached"))
        elif total > MAX_BACKOFF_SEC + 60.0:
            out.append(Violation("L1", "*", "benign environment, but mounting took longer than the longest backoff",
                                 detail=f"{total:.0f}s"))
        for key, t in zip(path, times):
            memo.setdefault(key, max(0.0, (total or 0.0) - t))
    elif kind == "down" and not any(v.inv.startswith("L") for v in out):
        detach_at = [i for i, e in enumerate(log) if e["unmount_try"]]
        if detach_at and max(detach_at) >= OFFLINE_THRESHOLD:
            out.append(Violation("L2", "*", "everything down, but the detach took more than 3 ticks",
                                 detail=f"tick {max(detach_at) + 1}"))
        for key in path:
            memo.setdefault(key, 0.0)
    else:
        for key in path:
            memo.setdefault(key, 0.0)
    return out


def shrink(
    make_world: Callable[[], Any],
    setup: Callable[[SimWorld], None],
    trace: Sequence[str],
    bad: Callable[[List[Tuple[str, Optional[Dict[str, Any]], List[Violation]]]], bool],
) -> List[str]:
    """Delta-debugging: drop single events, then pairs of events (a `lock` ... `lock` bracket only goes away
    as a pair), for as long as `bad` still holds on the replay. Breadth-first search already returns
    shortest traces; this is for traces found some other way (a closure, a bug report, a log)."""
    cur = list(trace)

    def still_bad(cand: List[str]) -> bool:
        if not cand:
            return False
        with make_world() as w:
            setup(w)
            return bad(w.replay(cand))

    changed = True
    while changed:
        changed = False
        for i in range(len(cur)):
            cand = cur[:i] + cur[i + 1:]
            if still_bad(cand):
                cur, changed = cand, True
                break
        if changed:
            continue
        for i in range(len(cur)):
            for j in range(i + 1, len(cur)):
                cand = cur[:i] + cur[i + 1:j] + cur[j + 1:]
                if still_bad(cand):
                    cur, changed = cand, True
                    break
            if changed:
                break
    return cur
