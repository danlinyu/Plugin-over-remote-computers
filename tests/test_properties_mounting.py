"""Property tests distilled from the bug history of the mount path itself (`mount_single_machine_root`,
`mount_all_machines`, the login LaunchAgent) in `remote_fleet.mac_integration`.

The REAL mount code runs here, against `FleetWorld`: `rclone lsf` preflights, the `rclone serve nfs` daemon,
`/sbin/mount -t nfs`, `sftp` drive discovery and `ssh` are simulated, and the properties are stated over the
command lines the code produced and the state it left behind."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import random
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import FleetWorld, HermeticTestCase, completed, rand_label, rand_lan_ip, rand_word  # noqa: E402

from remote_fleet import mac_integration as mi_mod  # noqa: E402
from remote_fleet.config import MachineConfig, load_mounts_registry, save_mounts_registry  # noqa: E402
from remote_fleet.transport import FleetTransport  # noqa: E402
from remote_fleet.mac_integration import (  # noqa: E402
    DAEMON_SCHEMA_VERSION,
    install_macos_launch_agent,
    mount_all_machines,
    mount_single_machine_root,
    uninstall_macos_launch_agent,
    unmount_machine_mounts,
)

DRIVE_LETTERS = "CDEFGHIJKLMNOPQRSTUVWXYZ"
HAWK_HOST = "hawk.csam.montclair.edu"


def flag(argv: Sequence[str], name: str) -> Optional[str]:
    return argv[argv.index(name) + 1] if name in argv else None


def posix_responder(home: str, extra_roots: Sequence[str] = ()) -> Any:
    def respond(host: str, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if req.get("op") == "ping":
            return {"ok": True, "hostname": "remote", "os": "linux", "home": home, "drives": [], "extra_roots": list(extra_roots)}
        return None

    return respond


def sftp_batch_output(home: str, drives: Sequence[str]) -> str:
    """What `sftp -b -` prints for `pwd` + (`cd /X:/`, `pwd`) x C..Z on a PC that has `drives`."""
    current = "/" + home
    lines = [f"Remote working directory: {current}"]
    for ch in DRIVE_LETTERS:
        if ch in drives:
            current = f"/{ch}:/"
        lines.append(f"Remote working directory: {current}")
    return "\n".join(lines) + "\n"


def lsf_letter(argv: Sequence[str]) -> Optional[str]:
    match = re.match(r"^:sftp:/?([A-Za-z]):/?$", argv[2])
    return match.group(1).upper() if match else None


def mounts_of(world: FleetWorld, machine_id: str) -> List[str]:
    prefix = str(world.root / machine_id) + os.sep
    return sorted(mp[len(prefix) :] for mp in world.mounted if mp.startswith(prefix))


class PosixMountProperties(HermeticTestCase):
    def _set_default_key(self, present: bool) -> None:
        key = self.home / ".ssh" / "id_ed25519"
        key.parent.mkdir(exist_ok=True)
        if present:
            key.write_text("KEY", encoding="utf-8")
        elif key.exists():
            key.unlink()

    def test_every_mount_is_preflighted_soft_bounded_and_leaves_nothing_behind_when_it_fails(self) -> None:
        """132f679 + 2d214f3 + 6232723 + acd21c9 + 64e603d + 9578f33 + 8c471a9 + a748de1 (one property per clause):
        a mount is only started after a successful `rclone lsf` preflight; the daemon is `rclone serve nfs` on
        IPv4 loopback with a bounded VFS cache, a short SFTP idle timeout, and neither `--max-connections`
        (VFS deadlock) nor `--attr-timeout` (unsupported: every mount failed); the kernel mount is a SOFT NFSv3
        mount of `127.0.0.1:/` with `deadtimeout=0` and never `nobrowse`; it starts from an empty NFS handle
        cache; a Slurm login node is reached only through `ssh` with strict host-key checking and mounts `Home`
        only; and a failed mount leaves no daemon, no record and no empty folder, while the machine's container
        folder itself is never deleted and never becomes a mount point."""
        rng = random.Random(0x132F679)
        world = FleetWorld(self)
        cache = self.home / ".cache" / "remote-fleet"
        for i in range(60):
            is_cluster = rng.random() < 0.35
            user = rand_label(rng)
            if is_cluster:
                machine = MachineConfig(id="hawk", name="Hawk", lan_host=HAWK_HOST, user=user, os="linux", tags=rng.choice([["hpc", "slurm", "vpn"], ["Slurm"]]))
            else:
                machine = MachineConfig(id="spark0" + str(rng.randint(1, 4)), name="Spark", lan_host=rand_lan_ip(rng), user=user, os="linux", tags=["gpu"])
            world.reset([machine])
            world.set_machine_up(machine)
            self._set_default_key(rng.random() < 0.6)
            home = f"/home/{user}"
            extra_roots = rng.sample(["/data", "/raid", "/mnt/My Disk", home + "/inside-home", "/scratch"], rng.randint(0, 3))
            world.worker_responder = posix_responder(home, extra_roots)
            outcome = rng.choice(["ok", "ok", "ok", "preflight-fails", "daemon-dies", "mount-fails", "not-permitted"])
            if outcome == "preflight-fails":
                world.rclone_lsf_hook = lambda argv: (1, "", "Failed to create file system: couldn't connect SSH")
            elif outcome == "daemon-dies":
                world.rclone_serve_hook = lambda argv: False
            elif outcome == "mount-fails":
                world.nfs_mount_hook = lambda mp, opts: (1, "mount_nfs: can't mount / from 127.0.0.1: Connection refused")
            elif outcome == "not-permitted":
                world.nfs_mount_hook = lambda mp, opts: (1, "mount_nfs: /x: Operation not permitted")
            stem = f"{machine.id}-Home"
            old_handles = cache / "nfs-handles" / stem / "b1"
            old_handles.mkdir(parents=True)
            for n in range(rng.randint(1, 20)):
                (old_handles / f"h{n}").write_text("/home/x", encoding="utf-8")
            other_stem = cache / "nfs-handles" / "pc-C"
            other_stem.mkdir(parents=True)
            (other_stem / "live-handle").write_text("live", encoding="utf-8")
            container = world.root / machine.id

            with self.case(i=i, machine=machine.to_dict(), outcome=outcome, extra_roots=extra_roots):
                result = mount_single_machine_root(world.transport, machine, world.root)
                lsfs, serves, nfs = world.of("rclone-lsf"), world.of("rclone-serve"), world.of("nfs-mount")
                self.assertTrue(container.is_dir(), "the container folder must exist whatever happened")
                self.assertNotIn(str(container), world.mounted, "the container itself must never be a mount point")
                self.assertTrue(lsfs, "no preflight")
                if serves:
                    self.assertLess(world.index_of("rclone-lsf")[0], world.index_of("rclone-serve")[0], "serve before preflight")

                for argv in [e[1] for e in lsfs + serves]:
                    if is_cluster:
                        self.assertIn("StrictHostKeyChecking=yes", flag(argv, "--sftp-ssh") or "", "cluster host key not verified")
                        self.assertNotIn("--sftp-key-file", argv, "rclone's own SSH client does not verify host keys")
                    self.assertNotIn("accept-new" if is_cluster else "StrictHostKeyChecking=yes", " ".join(argv))
                for _kind, argv, _pid in serves:
                    self.assertEqual(argv[1:3], ["serve", "nfs"])
                    self.assertRegex(flag(argv, "--addr") or "", r"^127\.0\.0\.1:\d+$")
                    self.assertEqual(flag(argv, "--vfs-cache-max-size"), "256M")
                    self.assertEqual(flag(argv, "--vfs-cache-max-age"), "15m")
                    self.assertEqual(flag(argv, "--sftp-idle-timeout"), "5m")
                    self.assertEqual(flag(argv, "--nfs-cache-type"), "disk")
                    self.assertNotIn("--max-connections", argv)
                    self.assertNotIn("--attr-timeout", argv)
                for (_kind, mount_point, opts, source, _rc), (_k, serve_argv, _pid) in zip(nfs, serves):
                    port = (flag(serve_argv, "--addr") or "").rsplit(":", 1)[1]
                    options = opts.split(",")
                    self.assertEqual(source, "127.0.0.1:/")
                    for needed in ("vers=3", "proto=tcp", "soft", "intr", "deadtimeout=0", "nolocks", "locallocks", f"port={port}", f"mountport={port}"):
                        self.assertIn(needed, options)
                    for banned in ("nobrowse", "hard"):
                        self.assertNotIn(banned, options)
                    self.assertTrue(mount_point.startswith(str(container) + os.sep))

                if serves:
                    self.assertFalse(old_handles.exists(), "the previous mount's NFS handles must not be reused")
                self.assertEqual((other_stem / "live-handle").read_text(encoding="utf-8"), "live")
                if outcome == "ok":
                    slugs = [] if is_cluster else [
                        re.sub(r"[^A-Za-z0-9._-]+", "-", root.strip("/")).strip("-") for root in extra_roots if not root.startswith(home + "/")
                    ]
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(mounts_of(world, machine.id), sorted(["Home"] + slugs))
                    self.assertLess(world.index_of("rclone-serve")[0], world.index_of("nfs-mount")[0])
                    meta = json.loads((world.daemons / f"{stem}.json").read_text(encoding="utf-8"))
                    self.assertEqual((meta["schema"], meta["pid"], meta["host"]), (DAEMON_SCHEMA_VERSION, serves[0][2], machine.lan_host))
                    self.assertEqual(meta["mount_point"], str(container / "Home"))
                    registry = load_mounts_registry()
                    self.assertEqual(registry[str(container / "Home")]["remote_root"], home)
                    self.assertEqual(registry[str(container)].get("container_only"), "1")
                    self.assertEqual([e[1] for e in world.of("bg-rm")][0].startswith(str(cache / "nfs-handles" / f".trash-{stem}-")), True)
                else:
                    self.assertFalse(result["ok"])
                    self.assertTrue(result["error"])
                    self.assertEqual(mounts_of(world, machine.id), [])
                    self.assertEqual(list(world.daemons.glob("*.json")), [], "a failed mount left a daemon record")
                    self.assertEqual([pid for _k, _argv, pid in serves if pid in world.procs], [], "a failed mount leaked its daemon")
                    self.assertEqual(bool(result.get("permission_denied")), outcome == "not-permitted")
                    if outcome == "preflight-fails":
                        self.assertEqual(serves + nfs, [], "mounting was attempted without a working preflight")
                    if outcome == "daemon-dies":
                        self.assertEqual(nfs, [], "tried to mount although the NFS daemon never came up")
                    if outcome != "not-permitted":
                        self.assertFalse((container / "Home").exists(), "a dead empty folder was left for Finder")

    def test_any_sequence_of_mounts_failures_and_detaches_keeps_the_container_and_never_remounts_a_healthy_mount(self) -> None:
        """555f647 + 132f679 + 2d214f3 + f71393d: the Finder-favourited `~/RemoteComputers/<id>` used to be the
        mount point (and was deleted when the machine was off), a mounted-but-dead folder was reported as fine,
        the daemon was killed before unmounting, and an unreachable machine kept its dead mounts. Across random
        operation sequences the container keeps its inode, a healthy mount is left alone, a stale one is
        replaced (unmount, then kill, then serve), and "offline" always ends with nothing attached."""
        rng = random.Random(0x555)
        world = FleetWorld(self)
        ops = ("mount", "mount", "mount-stale", "preflight-fails", "auth-fails", "offline", "detach")
        for i in range(25):
            machine = MachineConfig(id="spark01", name="Spark 01", lan_host=rand_lan_ip(rng), user="danlinyu", os="linux")
            world.reset([machine])
            container = world.root / machine.id
            inode: Optional[int] = None
            history: List[str] = []
            for _step in range(8):
                op = rng.choice(ops)
                history.append(op)
                world.set_machine_up(machine, op != "offline")
                world.worker_responder = None if op == "auth-fails" else posix_responder("/home/danlinyu")
                world.rclone_lsf_hook = (lambda argv: (1, "", "ssh: handshake failed")) if op == "preflight-fails" else world._lsf_default
                was_mounted = mounts_of(world, machine.id)
                old_pids = set(world.procs)
                stale = op == "mount-stale" and bool(was_mounted)
                world.stale_mounts = {str(container / "Home")} if stale else set()
                world.transport = FleetTransport(world.config)  # every `fleet mount-all` run starts with a cold endpoint cache
                del world.events[:]
                with self.case(i=i, history=history):
                    if op == "detach":
                        result = unmount_machine_mounts(machine.id, container)
                        self.assertTrue(result["ok"])
                    else:
                        result = mount_single_machine_root(world.transport, machine, world.root)
                    if container.exists():
                        inode = inode or container.stat().st_ino
                        self.assertEqual(container.stat().st_ino, inode, "the container folder was replaced")
                    self.assertTrue(container.is_dir() or op == "detach")
                    self.assertNotIn(str(container), world.mounted)
                    if world.kills() and world.of("unmount"):
                        self.assertLess(max(world.index_of("unmount")), min(world.index_of("kill")), "unmount BEFORE kill")

                    if op in ("offline", "detach"):
                        self.assertEqual(mounts_of(world, machine.id), [])
                        self.assertEqual(list(world.daemons.glob("*.json")), [])
                        self.assertEqual(set(world.procs) & old_pids, set(), "a daemon outlived its mount")
                    if op == "offline":
                        self.assertEqual((result["ok"], result.get("offline")), (False, True))
                        self.assertEqual(bool(result.get("detached_offline")), bool(was_mounted))
                        self.assertEqual(world.of("ssh") + world.of("rclone-lsf"), [], "an offline machine was contacted")
                    elif op in ("mount", "mount-stale"):
                        self.assertTrue(result["ok"], result)
                        self.assertEqual(mounts_of(world, machine.id), ["Home"])
                        if was_mounted and not stale:
                            self.assertTrue(result.get("already_mounted"))
                            self.assertEqual(world.of("rclone-serve") + world.of("nfs-mount") + world.of("unmount") + world.of("kill"), [])
                        else:
                            self.assertEqual(len(world.of("rclone-serve")), 1)
                            if stale:
                                self.assertEqual(set(world.kills()), old_pids)
                                self.assertLess(world.index_of("kill")[0], world.index_of("rclone-serve")[0])
                    elif op in ("preflight-fails", "auth-fails") and not was_mounted:
                        self.assertFalse(result["ok"])
                        self.assertEqual(mounts_of(world, machine.id), [])


class WindowsMountProperties(HermeticTestCase):
    def _pc(self, rng: random.Random, world: FleetWorld, host: Optional[str] = None) -> MachineConfig:
        machine = MachineConfig(id="pc", name="Home PC", lan_host=host or rand_lan_ip(rng), user="danli", os="windows")
        world.reset([machine])
        world.set_machine_up(machine)
        key = self.home / ".ssh" / "id_ed25519"
        key.parent.mkdir(exist_ok=True)
        key.write_text("KEY", encoding="utf-8")
        return machine

    @staticmethod
    def _wsl_ssh(distro: str, letter: str) -> Any:
        def ssh(argv: List[str], kwargs: Dict[str, Any]) -> Any:
            remote = argv[-1]
            if "reg.exe query" in remote:
                text = f"\r\nHKEY_CURRENT_USER\\Network\\{letter}\r\n    RemotePath    REG_SZ    \\\\wsl.localhost\\{distro}\r\n"
                return completed(argv, 0, text.encode("utf-8"), b"")
            if remote.endswith("wsl.exe -l -v"):
                text = f"  NAME      STATE           VERSION\r\n* {distro}    Running         2\r\n"
                return completed(argv, 0, text.encode("utf-16-le"), b"")
            if " -e ls -1 " in remote:
                return completed(argv, 0, b"/usr/lib/openssh/sftp-server\n", b"")
            return completed(argv, 255, b"", b"unexpected")

        return ssh

    def test_all_windows_drives_mount_from_one_sftp_session_without_powershell(self) -> None:
        """90ced36 + dbd5f5c + 2d214f3 + acd21c9 + 8c471a9 + bc79ee8: drive discovery spawned (and leaked)
        `powershell.exe`, each of ten drives ran its own SSH preflights (tripping sshd's MaxStartups), a drive
        root could "verify" through the empty path and silently mount the home folder instead, a letter mapped
        to WSL was also mounted as a plain drive, and after a DHCP move strict host keys broke discovery.
        Every discovered drive is mounted under its letter from one `sftp` session and one preflight."""
        rng = random.Random(0x90C)
        world = FleetWorld(self)
        for i in range(30):
            host = rng.choice([rand_lan_ip(rng), "danlin-hud.local", "danlin-hud", "pc.example.org", "203.0.113.7"])
            machine = self._pc(rng, world, host)
            drives = ["C"] + sorted(rng.sample(DRIVE_LETTERS[1:-2], rng.randint(0, 6)))
            with_wsl = rng.random() < 0.5
            wsl_letter = rng.choice("YZ")
            if with_wsl and rng.random() < 0.5:
                drives.append(wsl_letter)  # Windows also lists the mapped WSL drive as a drive
            world.sftp_hook = lambda argv, kw: completed(argv, 0, sftp_batch_output("C:/Users/danli", drives), "")
            if with_wsl:
                world.ssh_hook = self._wsl_ssh("Ubuntu", wsl_letter)
                world.rclone_lsf_hook = lambda argv: (0, "", "")
            plain = [d for d in drives if not (with_wsl and d == wsl_letter)]
            container = world.root / "pc"
            with self.case(i=i, host=host, drives=drives, with_wsl=with_wsl, wsl_letter=wsl_letter):
                result = mount_single_machine_root(world.transport, machine, world.root)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["drives"], [f"{d}:/" for d in plain])
                self.assertEqual(mounts_of(world, "pc"), sorted(plain + ([wsl_letter] if with_wsl else [])))
                self.assertNotIn("failed_drives", result)

                spawned = [e[1] for e in world.events if e[0] in ("ssh", "sftp", "rclone-lsf", "rclone-serve")]
                self.assertFalse([argv for argv in spawned if "powershell" in " ".join(argv).lower()], "PowerShell was spawned")
                (sftp_argv,) = [e[1] for e in world.of("sftp")]
                self.assertEqual(sftp_argv[1:4], ["-F", "/dev/null", "-4"])
                self.assertIn("IdentitiesOnly=yes", sftp_argv)
                # bc79ee8 turned host-key checking OFF for private addresses to dodge a known_hosts collision;
                # 3196ebb reverted that: verification stays on, keyed by the machine's configured primary host.
                self.assertIn("StrictHostKeyChecking=accept-new", sftp_argv)
                self.assertNotIn("StrictHostKeyChecking=no", sftp_argv)
                self.assertFalse([a for a in sftp_argv if a.startswith("UserKnownHostsFile")], sftp_argv)
                aliases = [a.split("=", 1)[1] for a in sftp_argv if a.startswith("HostKeyAlias=")]
                self.assertEqual(aliases, [] if host.lower() == machine.lan_host.lower() else [machine.lan_host])

                drive_preflights = [e[1] for e in world.of("rclone-lsf") if lsf_letter(e[1])]
                self.assertEqual([lsf_letter(a) for a in drive_preflights], ["C"], "one preflight, reused for every other drive")
                self.assertNotIn(":sftp:", [e[1][2] for e in world.of("rclone-lsf")], "a drive root must never verify via the home folder")
                served: Dict[str, List[str]] = {}
                for _kind, argv, _pid in world.of("rclone-serve"):
                    served[argv[3]] = argv
                self.assertEqual(sorted(k for k in served if lsf_letter(["", "", k])), sorted(f":sftp:/{d}:/" for d in plain))
                for d in plain:
                    self.assertEqual(flag(served[f":sftp:/{d}:/"], "--dir-cache-time"), "5m" if d == "C" else "15m")
                    self.assertIn("--sftp-skip-links", served[f":sftp:/{d}:/"])
                if with_wsl:
                    wsl_serves = [argv for argv in served.values() if "--sftp-server-command" in argv]
                    self.assertEqual([argv[3] for argv in wsl_serves], [":sftp:/"])
                    self.assertEqual(flag(wsl_serves[0], "--sftp-server-command"), "C:\\Windows\\System32\\wsl.exe -d Ubuntu -e /usr/lib/openssh/sftp-server")
                    self.assertEqual(os.readlink(str(container / "WSL")), wsl_letter)
                self.assertEqual(os.readlink(str(container / "Home")), "C/Users/danli")
                self.assertGreaterEqual(world.sleeps.count(0.4), len(plain) - 1, "new SFTP sessions must be spaced out")
                entry = load_mounts_registry()[str(container)]
                self.assertEqual(entry.get("known_drives"), ",".join(plain))
                if with_wsl:
                    self.assertEqual([w["mount_name"] for w in json.loads(entry["known_wsl"])], [wsl_letter])

    def test_a_transient_drive_failure_is_retried_once_and_a_permission_error_stops_everything(self) -> None:
        """90ced36 + dbd5f5c + acd21c9: a drive whose first mount attempt failed (HDD spin-up, sshd hiccup) stayed
        missing; a macOS permission refusal (TCC on an external volume) was retried drive after drive; and a
        drive that cannot be listed "verified" through the empty path, silently mounting the home folder under
        its letter. A drive that fails once is mounted by the end of the same call; after the first "Operation
        not permitted" nothing further is attempted; an unreadable drive is reported, never substituted."""
        rng = random.Random(0x17)
        world = FleetWorld(self)
        for i in range(36):
            machine = self._pc(rng, world)
            drives = ["C"] + sorted(rng.sample(DRIVE_LETTERS[1:-2], rng.randint(1, 6)))
            world.sftp_hook = lambda argv, kw: completed(argv, 0, sftp_batch_output("C:/Users/danli", drives), "")
            container = world.root / "pc"
            attempts: Dict[str, int] = {}
            scenario = ("transient", "permission", "unreadable")[i % 3]
            flaky = set(rng.sample(drives, rng.randint(1, len(drives)))) if scenario == "transient" else set()
            denied = rng.choice(drives) if scenario == "permission" else None
            unreadable = rng.choice(drives[1:]) if scenario == "unreadable" else None

            def nfs_mount(mount_point: str, opts: str) -> Tuple[int, str]:
                letter = os.path.basename(mount_point)
                attempts[letter] = attempts.get(letter, 0) + 1
                if letter == denied:
                    return 1, f"mount_nfs: {mount_point}: Operation not permitted"
                if letter in flaky and attempts[letter] == 1:
                    return 1, "mount_nfs: can't mount / from 127.0.0.1: RPC timed out"
                return 0, ""

            world.nfs_mount_hook = nfs_mount
            # The unreadable drive: its daemon dies at once and no spelling of its root can be listed,
            # while the empty path (the user's home folder) would list just fine.
            world.rclone_serve_hook = lambda argv: lsf_letter(["", "", argv[3]]) != unreadable
            world.rclone_lsf_hook = lambda argv: (
                (1, "", "directory not found") if (unreadable and lsf_letter(argv) == unreadable) else world._lsf_default(argv)
            )
            with self.case(i=i, drives=drives, scenario=scenario, flaky=sorted(flaky), denied=denied, unreadable=unreadable):
                result = mount_single_machine_root(world.transport, machine, world.root)
                if scenario == "transient":
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(mounts_of(world, "pc"), drives)
                    self.assertNotIn("failed_drives", result)
                    self.assertEqual(attempts, {d: (2 if d in flaky else 1) for d in drives})
                elif scenario == "permission":
                    before = drives[: drives.index(denied)]
                    self.assertEqual(mounts_of(world, "pc"), before)
                    self.assertEqual(sorted(attempts), sorted(before + [denied]), "drives were attempted after the refusal")
                    self.assertEqual(attempts[denied], 1, "a permission refusal must not be retried")
                    if before:
                        self.assertTrue(result["ok"])
                        self.assertTrue(any(err.startswith(f"{denied}:") for err in result["failed_drives"]))
                    else:
                        self.assertEqual((result["ok"], result.get("permission_denied")), (False, True))
                else:
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(mounts_of(world, "pc"), [d for d in drives if d != unreadable])
                    self.assertTrue(any(err.startswith(f"{unreadable}:") for err in result["failed_drives"]))
                    remotes = [e[1][2] for e in world.of("rclone-lsf")] + [e[1][3] for e in world.of("rclone-serve")]
                    self.assertNotIn(":sftp:", remotes, "the home folder was offered in place of an unreadable drive")
                recorded = {json.loads(meta.read_text(encoding="utf-8"))["pid"] for meta in world.daemons.glob("*.json")}
                self.assertEqual(set(world.procs), recorded, "a daemon without a mount record was left running")
                self.assertTrue(container.is_dir())

    def test_drive_discovery_degrades_to_what_was_printed_remembered_or_can_be_scanned(self) -> None:
        """6841617 + 8c471a9 + bc79ee8: when the one-shot `sftp` discovery failed, only `C:` (+ `Home`) came back
        after a reboot. Drives printed before a hung session timed out are used; otherwise the drive letters
        remembered from the last good mount (they survive a detach); otherwise `D:`..`Z:` are scanned one by one,
        where a hanging letter must not hide the others."""
        rng = random.Random(0xBC7)
        world = FleetWorld(self)
        for i in range(30):
            machine = self._pc(rng, world)
            drives = ["C"] + sorted(rng.sample(DRIVE_LETTERS[1:-2], rng.randint(1, 6)))
            container = world.root / "pc"
            scenario = rng.choice(["partial-output", "remembered", "scan"])
            hanging = set(rng.sample([d for d in DRIVE_LETTERS if d not in drives], 2))

            def lsf(argv: List[str]) -> Any:
                letter = lsf_letter(argv)
                if "--sftp-server-command" in argv or letter is None:
                    return 1, "", "no such path"
                if letter in hanging:
                    return subprocess.TimeoutExpired(argv, 4)
                return (0, "", "") if letter in drives else (1, "", "directory not found")

            world.rclone_lsf_hook = lsf
            with self.case(i=i, scenario=scenario, drives=drives, hanging=sorted(hanging)):
                if scenario == "partial-output":
                    seen = drives[: rng.randint(1, len(drives))]
                    full = sftp_batch_output("C:/Users/danli", seen)
                    partial = "\n".join(full.splitlines()[: 2 + DRIVE_LETTERS.index(seen[-1])]) + "\n"
                    output: Any = rng.choice([partial, partial.encode("utf-8")])
                    world.sftp_hook = lambda argv, kw: subprocess.TimeoutExpired(argv, 8, output=output)
                    result = mount_single_machine_root(world.transport, machine, world.root)
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(mounts_of(world, "pc"), seen)
                    continue
                asleep: Optional[str] = None
                if scenario == "remembered":
                    world.sftp_hook = lambda argv, kw: completed(argv, 0, sftp_batch_output("C:/Users/danli", drives), "")
                    self.assertEqual(mount_single_machine_root(world.transport, machine, world.root)["drives"], [f"{d}:/" for d in drives])
                    self.assertTrue(unmount_machine_mounts("pc", container)["ok"])
                    self.assertEqual(mounts_of(world, "pc"), [])
                    del world.events[:]
                    if rng.random() < 0.5:  # one remembered drive does not come up on this boot
                        asleep = rng.choice(drives[1:])
                        world.nfs_mount_hook = lambda mp, opts: (1, "mount_nfs: RPC timed out") if os.path.basename(mp) == asleep else (0, "")
                world.sftp_hook = lambda argv, kw: completed(argv, 255, "", "Connection closed by remote host")
                result = mount_single_machine_root(world.transport, machine, world.root)
                self.assertTrue(result["ok"], result)
                self.assertEqual(mounts_of(world, "pc"), [d for d in drives if d != asleep])
                if scenario == "remembered":
                    remembered = load_mounts_registry()[str(container)]["known_drives"]
                    self.assertEqual(remembered, ",".join(drives), "a fallback boot must not forget drives")
                scanned = sorted({lsf_letter(e[1]) for e in world.of("rclone-lsf") if "--contimeout" in e[1]})
                if scenario == "remembered":
                    self.assertEqual(scanned, [], "remembered drives make a full D..Z scan unnecessary")
                    self.assertTrue(result.get("sftp_fallback"))
                else:
                    self.assertEqual(scanned, list(DRIVE_LETTERS[1:]))
                self.assertFalse([e for e in world.of("ssh") if "powershell" in " ".join(e[1]).lower()])


class LoginTickProperties(HermeticTestCase):
    def test_a_login_tick_leaves_healthy_mounts_alone_and_opens_no_ssh_session(self) -> None:
        """cb04cdb + 7617c8b: on the non-interactive login/launchd tick a failed TCP probe (Local Network
        permission, Wi-Fi not up yet) or stale duplicate registry keys made healthy machines look incomplete, so
        they were re-probed over SSH or reported as failed. While every recorded mount of a machine is live and
        answers its health probe, the tick does nothing to it, reachable or not."""
        rng = random.Random(0x7EC)
        world = FleetWorld(self)
        raw_link = self.sandbox / "RemoteComputersLink"
        raw_link.symlink_to(world.root)
        for i in range(40):
            pc = MachineConfig(id="pc", name="PC", lan_host=rand_lan_ip(rng), user="danli", os="windows")
            spark = MachineConfig(id="spark01", name="Spark", lan_host="spark01.local", user="danlinyu", os="linux")
            cluster = MachineConfig(id="hawk", name="Hawk", lan_host=HAWK_HOST, user="yud", os="linux", tags=["hpc", "slurm", "vpn"])
            machines = [pc, spark, cluster]
            rng.shuffle(machines)
            world.reset(machines)
            layout = {"pc": ["C"] + rng.sample(list("DEFY"), rng.randint(0, 3)), "spark01": ["Home"] + rng.sample(["raid", "data"], rng.randint(0, 2))}
            registry: Dict[str, Dict[str, str]] = {}
            for machine in (pc, spark):
                world.add_container_registry(machine.id, "C:/Users/danli" if machine.id == "pc" else "/home/danlinyu")
                for name in layout[machine.id]:
                    world.add_mount(machine.id, name, host=machine.lan_host, remote=f"{name}:/" if machine.id == "pc" else f"/{name}")
                world.set_machine_up(machine, rng.random() < 0.5)
            registry = load_mounts_registry()
            for key in list(registry):  # the same mounts, also recorded through the pre-symlink path
                if rng.random() < 0.5:
                    registry[key.replace(str(world.root), str(raw_link), 1)] = dict(registry[key])
            save_mounts_registry(registry)
            mounted_before = dict(world.mounted)
            procs_before = dict(world.procs)
            with self.case(i=i, layout=layout, up=sorted(world.up)):
                summary = mount_all_machines(world.config, world.transport, base_dir=rng.choice([world.root, raw_link]), from_launchd=True)
                by_id = {r["machine_id"]: r for r in summary["results"]}
                self.assertEqual(sorted(by_id), ["pc", "spark01"], "an unmounted VPN host is skipped while the VPN is down")
                for result in by_id.values():
                    self.assertTrue(result["ok"] and result.get("already_mounted"), result)
                self.assertEqual(world.mounted, mounted_before)
                self.assertEqual(world.procs, procs_before)
                for kind in ("unmount", "kill", "ssh", "sftp", "rclone-lsf", "rclone-serve", "nfs-mount", "osascript", "killall"):
                    self.assertEqual(world.of(kind), [], f"a healthy login tick must not run {kind}")

    def test_the_login_agent_is_one_shot_survives_its_own_exit_and_is_not_reloaded_needlessly(self) -> None:
        """d3518dd + 7617c8b + cb04cdb + 90ced36: without `AbandonProcessGroup` launchd killed the freshly started
        rclone daemons when `mount-all` exited; the agent imported the package from an external SSD that is not
        mounted yet at login; every install booted the running agent out and back in; and a `StartInterval`
        polled the fleet forever. The plist is run-at-load only, carries an internal mirror on PYTHONPATH, keeps
        the mount root as given (not symlink-resolved), and is only (re)loaded when it changed or is not loaded."""
        world = FleetWorld(self)
        link = self.sandbox / "RC link"
        link.symlink_to(world.root)
        plist_path = self.home / "Library" / "LaunchAgents" / "com.remote-fleet.automount.plist"
        loaded = {"yes": False}
        world.launchctl_hook = lambda argv: (0 if loaded["yes"] else 113) if argv[1] == "print" else 0
        n = 0
        for prior in ("absent", "same", "different"):  # exhaustive: 3 x 2 x 2
            for is_loaded in (False, True):
                for base_dir in (world.root, link):
                    n += 1
                    if plist_path.exists():
                        plist_path.unlink()
                    if prior == "same":
                        install_macos_launch_agent(home_dir=self.home, base_dir=base_dir, python_executable="/usr/bin/python3")
                    elif prior == "different":
                        install_macos_launch_agent(home_dir=self.home, base_dir=self.sandbox / f"elsewhere{n}", python_executable="/usr/bin/python3")
                    loaded["yes"] = is_loaded
                    del world.events[:]
                    with self.case(prior=prior, is_loaded=is_loaded, base_dir=str(base_dir)):
                        written = install_macos_launch_agent(base_dir=base_dir, python_executable="/usr/bin/python3")
                        self.assertEqual(written, plist_path)
                        plist = plistlib.loads(plist_path.read_bytes())
                        self.assertNotIn("StartInterval", plist)
                        self.assertNotIn("KeepAlive", plist)
                        self.assertIs(plist["RunAtLoad"], True)
                        self.assertIs(plist["AbandonProcessGroup"], True)
                        args = plist["ProgramArguments"]
                        self.assertIn("--from-launchd", args)
                        self.assertEqual(args[args.index("--dir") + 1], str(base_dir), "the mount root must stay as the user gave it")
                        mirror = self.home / ".local" / "share" / "remote-fleet" / "src"
                        self.assertIn(str(mirror), plist["EnvironmentVariables"]["PYTHONPATH"].split(":"))
                        self.assertTrue((mirror / "remote_fleet" / "mac_integration.py").is_file())
                        verbs = [e[1][1] for e in world.of("launchctl")]
                        if prior == "same" and is_loaded:
                            self.assertEqual(verbs, ["print"], "an unchanged, loaded agent must not be bounced")
                        else:
                            self.assertEqual(verbs, ["print", "bootout", "bootstrap"])
        self.assertTrue(uninstall_macos_launch_agent(home_dir=self.home))
        self.assertFalse(uninstall_macos_launch_agent(home_dir=self.home))
        self.assertFalse(plist_path.exists())


if __name__ == "__main__":
    unittest.main()
