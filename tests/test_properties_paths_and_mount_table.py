"""Property tests distilled from the bug history of mount-table parsing, path normalisation and unmounting
(`remote_fleet.mount` plus the mount-table sweeps in `remote_fleet.mac_integration`)."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
import random
import subprocess
import sys
from typing import Any, Dict, List, Set
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import FleetWorld, HermeticTestCase, completed, nfc, nfd, rand_label, rand_word  # noqa: E402

from remote_fleet import mac_integration as mi_mod  # noqa: E402
from remote_fleet import mount as mount_mod  # noqa: E402
from remote_fleet.config import MachineConfig  # noqa: E402
from remote_fleet.mount import (  # noqa: E402
    is_mounted,
    normalize_mount_path,
    parse_macos_mount_output,
    safe_lexical_resolve,
    unmount_sshfs,
)

MACOS_NFS_OPTION_STRINGS = (
    "nfs, nodev, nosuid, mounted by danlinyu",
    "nfs, nodev, nosuid, mounted by tester",
    "nfs",
    "nfs, asynchronous, nodev, nosuid, mounted by me",
    "nfs, nodev, nosuid, soft, mounted by me",
)


def _name(rng: random.Random) -> str:
    return rng.choice(
        [
            rand_word(rng),
            rand_word(rng).capitalize() + " " + rand_word(rng),
            "X10 Pro",
            "Disk (2)",
            "a (b",
            "c) d",
            "Turn on Me",
            "(" + rand_word(rng),
            rand_word(rng) + ")",
            "données",
            nfd("Études é"),
            "数据",
            "Größe",
            "a.b-c_d",
        ]
    )


def _mount_point(rng: random.Random) -> str:
    return "/" + "/".join(_name(rng) for _ in range(rng.randint(1, 5)))


class MountTableParserProperties(HermeticTestCase):
    def test_mount_table_parser_round_trips_any_mount_point(self) -> None:
        """2d214f3 + 6841617: `/sbin/mount` lines were parsed with a non-greedy path and `[^)]*` options, so a
        mount point containing `(` (or the external SSD's `X10 Pro` style names) came back truncated and the
        live mount under it was not recognised. Rendering a table and parsing it back is the identity."""
        rng = random.Random(0x6841617)
        devices = ("/dev/disk3s1s1", "127.0.0.1:/", "localhost:/", "map auto_home", "devfs", "//u@nas/Share Name")
        options = ("nfs", "apfs", "local", "nodev", "nosuid", "journaled", "read-only", "mounted by danlinyu", "automounted", "nobrowse", "smbfs", "soft")
        for i in range(400):
            table: Dict[str, str] = {}
            for _ in range(rng.randint(0, 8)):
                table[_mount_point(rng)] = ", ".join(rng.sample(options, rng.randint(0, 5)))
            lines: List[str] = []
            for mount_point, opts in table.items():
                lines.append(f"{rng.choice(devices)} on {mount_point} ({opts})" + rng.choice(["", " ", "\t"]))
                if rng.random() < 0.3:
                    lines.append(rng.choice(["", "   ", "mount: some warning", "garbage without the shape"]))
            raw = "\n".join(lines) + rng.choice(["", "\n"])
            with self.case(i=i, raw=raw):
                self.assertEqual(parse_macos_mount_output(raw), table)

    def test_normalize_mount_path_is_idempotent_and_blind_to_unicode_form_and_redundant_slashes(self) -> None:
        """cb04cdb: mount-table keys were compared as raw strings, so a mount whose name macOS reported in a
        different Unicode normal form (or with `//`, `/./`) was not recognised as live and got torn down."""
        rng = random.Random(0xCB04CDB)
        seen: Dict[str, str] = {}
        for i in range(400):
            parts = [_name(rng) for _ in range(rng.randint(1, 5))]
            canonical = nfc("/" + "/".join(parts))
            variant = ""
            for part in parts:
                variant += rng.choice(["/", "//", "/./", "/.//"]) + rng.choice([nfc, nfd])(part)
            variant = "/" + variant.lstrip("/") + rng.choice(["", "/", "/."])
            with self.case(i=i, canonical=canonical, variant=variant):
                normalized = normalize_mount_path(variant)
                self.assertEqual(normalized, canonical)
                self.assertEqual(normalize_mount_path(normalized), normalized)
                self.assertEqual(normalize_mount_path(nfd(variant)), normalize_mount_path(nfc(variant)))
                self.assertEqual(seen.setdefault(normalized, canonical), canonical)
        self.assertGreater(len(seen), 300)  # distinct folders stay distinct

    def test_is_mounted_is_decided_by_the_kernel_mount_table_alone(self) -> None:
        """2d214f3 + cb04cdb: `os.path.ismount` stats the path and blocks forever on a wedged NFS mount, and the
        first table-based replacement missed keys that differed in Unicode form. On macOS the answer comes only
        from the mount table, matched after normalisation; near misses (parent, child, sibling) are not mounts."""
        rng = random.Random(0x2D214F3)
        base = self.sandbox / "RemoteComputers"
        self.patch("platform.system", return_value="Darwin")
        self.patch("os.path.ismount", side_effect=AssertionError("is_mounted touched the mountpoint itself"))
        for i in range(300):
            mounts = [nfc(str(base) + _mount_point(rng)) for _ in range(rng.randint(1, 5))]
            table = {rng.choice([nfc, nfd])(mp): "nfs, nodev, nosuid, mounted by me" for mp in mounts}
            table["/"] = "apfs, local"
            target = rng.choice(mounts)
            spelled = rng.choice([nfc, nfd])(target).replace("/", rng.choice(["/", "//"]), 1)
            near = [target + rand_word(rng, 1, 2), target + "/" + rand_word(rng), os.path.dirname(target)]
            with self.case(i=i, table=sorted(table), target=target, spelled=spelled), mock.patch.object(
                mount_mod, "get_macos_mount_table", return_value=table
            ):
                self.assertTrue(is_mounted(Path(spelled)))
                self.assertTrue(is_mounted(Path(target + "/")))
                for miss in near:
                    if nfc(miss) not in mounts:
                        self.assertFalse(is_mounted(Path(miss)), miss)

    def test_safe_lexical_resolve_resolves_parent_symlinks_but_never_follows_the_leaf(self) -> None:
        """2d214f3: `Path.resolve()` lstat()s and follows the mountpoint itself, which hangs on a wedged hard NFS
        mount. `safe_lexical_resolve` resolves the PARENT (so `~/RemoteComputers -> /Volumes/X10 Pro/...` and
        `/var -> /private/var` still collapse) and keeps the leaf exactly as named."""
        rng = random.Random(0x5AFE)
        real_parent = self.sandbox / "volume" / "RemoteComputers" / "pc"
        real_parent.mkdir(parents=True)
        elsewhere = self.sandbox / "elsewhere"
        elsewhere.mkdir()
        link = self.sandbox / "link"
        link.symlink_to(self.sandbox / "volume" / "RemoteComputers")
        unresolved_sandbox = Path(self._tmp.name)  # e.g. /var/folders/... (a symlink to /private/var/...) on macOS
        for i in range(200):
            leaf = _name(rng).replace("/", "-") + f"-{i}"
            kind = rng.choice(["missing", "dir", "symlink-to-dir", "dangling-symlink", "self-loop"])
            leaf_path = real_parent / leaf
            if kind == "dir":
                leaf_path.mkdir()
            elif kind == "symlink-to-dir":
                leaf_path.symlink_to(elsewhere)
            elif kind == "dangling-symlink":
                leaf_path.symlink_to(self.sandbox / "nowhere")
            elif kind == "self-loop":
                leaf_path.symlink_to(leaf_path)
            spellings = [
                link / "pc" / leaf,
                Path(str(link) + "//pc/./" + leaf),
                link / "pc" / "sub" / ".." / leaf,
                unresolved_sandbox / "link" / "pc" / leaf,
                real_parent / leaf,
            ]
            for spelled in spellings:
                with self.case(i=i, kind=kind, spelled=str(spelled)):
                    resolved = safe_lexical_resolve(spelled)
                    self.assertEqual(resolved, real_parent / leaf)
                    self.assertEqual(safe_lexical_resolve(resolved), resolved)
        self.assertEqual(safe_lexical_resolve(Path("/")), Path("/"))
        self.assertEqual(safe_lexical_resolve(Path("~/RemoteComputers/pc")), self.home / "RemoteComputers" / "pc")


class UnmountProperties(HermeticTestCase):
    BEHAVIOURS = ("fail", "work", "lie", "timeout", "oserror", "work-but-exit-1")

    def test_unmount_reports_success_only_when_the_mount_is_gone_and_falls_through_to_the_next_tool(self) -> None:
        """dbd5f5c + 2d214f3 + f71393d + 8c471a9: `unmount_sshfs` trusted the first command's exit status
        (reporting success while Finder still held the mount), left stacked mounts behind, and once stopped at a
        failed `diskutil` without ever trying `umount -f`. It tells the truth about the final state, starts with
        the DiskArbitration-friendly `diskutil unmount force`, and keeps going down the list when a tool fails."""
        rng = random.Random(0xF71393D)
        world = FleetWorld(self)
        self.tools.update({"fusermount": "/fake/bin/fusermount", "fusermount3": "/fake/bin/fusermount3"})
        target = self.sandbox / "RemoteComputers" / "pc" / "C"
        state = {"layers": 0}
        commands: List[List[str]] = []
        script: Dict[str, str] = {}

        def key_of(argv: List[str], system: str) -> str:
            base = argv[0] if argv[0] == "/sbin/umount" else os.path.basename(argv[0])
            return "umount -f" if (system == "Linux" and base == "umount" and "-f" in argv) else base

        for i in range(500):
            system = "Darwin" if i % 4 else "Linux"
            world.platform_system.return_value = system
            keys = ("diskutil", "/sbin/umount", "umount") if system == "Darwin" else ("umount", "fusermount", "fusermount3", "umount -f")
            script.clear()
            script.update({key: rng.choice(self.BEHAVIOURS) for key in keys})
            state["layers"] = initial_layers = rng.randint(0, 4)
            del commands[:]

            def fake_run(cmd: List[str], **kw: Any) -> Any:
                argv = [str(c) for c in cmd]
                commands.append(argv)
                self.assertEqual(argv[-1], str(target), "unmount command aimed at another path")
                behaviour = script[key_of(argv, system)]
                if behaviour == "timeout":
                    raise subprocess.TimeoutExpired(argv, 8)
                if behaviour == "oserror":
                    raise OSError("exec format error")
                if behaviour in ("work", "work-but-exit-1") and state["layers"] > 0:
                    state["layers"] -= 1
                return completed(argv, 0 if behaviour in ("work", "lie") else 1, "", "")

            self.allow("subprocess.run", fake_run)
            table_patch = mock.patch.object(
                mount_mod,
                "get_macos_mount_table",
                side_effect=lambda: (
                    None if system == "Linux" else ({str(target): "nfs"} if state["layers"] else {"/": "apfs"})
                ),
            )
            ismount_patch = mock.patch("os.path.ismount", side_effect=lambda p: state["layers"] > 0)
            with self.case(i=i, system=system, script=dict(script), layers=initial_layers), table_patch, ismount_patch:
                result = unmount_sshfs(target)
                self.assertEqual(bool(result.get("ok")), state["layers"] == 0, f"{result} but layers={state['layers']}")
                if initial_layers == 0:
                    self.assertEqual(commands, [], "nothing is mounted, so nothing may be run")
                    self.assertFalse(result.get("unmounted"))
                    continue
                first = commands[0]
                if system == "Darwin":
                    self.assertEqual([os.path.basename(first[0])] + first[1:3], ["diskutil", "unmount", "force"])
                    if script["diskutil"] in ("fail", "timeout", "oserror"):
                        self.assertGreaterEqual(len(commands), 2, "a failed diskutil must fall through")
                        self.assertEqual(commands[1][:2], ["/sbin/umount", "-f"])
                else:
                    self.assertEqual(os.path.basename(first[0]), "umount")
                    self.assertNotIn("-f", first, "the gentle unmount comes first on Linux")
                honest = all(b in ("fail", "timeout", "oserror", "work") for b in script.values())
                if honest and "work" in script.values() and initial_layers <= 3:
                    self.assertTrue(result.get("ok"), "a working tool further down the list was never reached")
                    self.assertTrue(result.get("unmounted"))


class MountTableSweepProperties(HermeticTestCase):
    """`mount_all_machines` (login/launchd tick) and `unmount_all_machines` walk the kernel mount table."""

    def _populate(self, world: FleetWorld, rng: random.Random) -> Dict[str, Any]:
        root = world.root
        facts: Dict[str, Any] = {"managed": [], "orphans": [], "foreign": [], "live_pids": [], "symlinks": []}
        for machine_id, names in (("pc", "CDEFGH"), ("spark01", ("Home", "raid", "data")), ("spark03", ("Home",))):
            for name in rng.sample(list(names), rng.randint(1, min(3, len(names)))):
                roll = rng.random()
                if roll < 0.6:  # a healthy managed mount; its option string never says "soft" on real macOS
                    mp = world.add_mount(machine_id, name, host="192.168.68.70", remote=f"{name}:/")
                    world.mounted[str(mp)] = rng.choice(MACOS_NFS_OPTION_STRINGS)
                    facts["managed"].append(str(mp))
                    facts["live_pids"].append(max(world.procs))
                elif roll < 0.8:  # daemon died, mount still attached
                    mp = world.add_mount(machine_id, name, host="192.168.68.70", remote=f"{name}:/", alive=False)
                    world.mounted[str(mp)] = rng.choice(MACOS_NFS_OPTION_STRINGS)
                    facts["orphans"].append(str(mp))
                else:  # legacy hard `rclone nfsmount` without any daemon record
                    mp = root / machine_id / name
                    mp.mkdir(parents=True, exist_ok=True)
                    world.mounted[str(mp)] = rng.choice(MACOS_NFS_OPTION_STRINGS)
                    facts["orphans"].append(str(mp))
        (root / "pc").mkdir(exist_ok=True)
        home_link = root / "pc" / "Home"
        home_link.symlink_to("C/Users/danli")
        facts["symlinks"].append(str(home_link))
        for label, opts in (("usb", "apfs, local, nodev, nosuid, journaled"), ("share", "smbfs, nodev, nosuid, mounted by me")):
            if rng.random() < 0.5:
                mp = root / "other" / label
                mp.mkdir(parents=True, exist_ok=True)
                world.mounted[str(mp)] = opts
                facts["foreign"].append(str(mp))
        outside = self.sandbox / "ElsewhereComputers" / "nas"
        outside.mkdir(parents=True, exist_ok=True)
        world.mounted[str(outside)] = "nfs, nodev, nosuid, mounted by me"
        lookalike = Path(str(root) + "-old") / "pc" / "C"
        lookalike.mkdir(parents=True, exist_ok=True)
        world.mounted[str(lookalike)] = "nfs, nodev, nosuid, mounted by me"
        facts["outside"] = [str(outside), str(lookalike)]

        facts["leaked_daemon"] = world.new_pid()
        world.procs[facts["leaked_daemon"]] = (
            f"/fake/bin/rclone serve nfs :sftp:/D:/ --nfs-cache-dir {world.home}/.cache/remote-fleet/nfs-handles/pc-D"
        )
        facts["unrelated"] = [world.new_pid(), world.new_pid()]
        world.procs[facts["unrelated"][0]] = "/usr/local/bin/rclone serve nfs gdrive: --nfs-cache-dir /tmp/other-cache"
        world.procs[facts["unrelated"][1]] = "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"
        return facts

    def test_login_tick_never_unmounts_a_mount_backed_by_a_live_daemon(self) -> None:
        """cb04cdb + 6841617: the catastrophic all-disconnect bug. `_cleanup_legacy_nfsmounts` kept only mounts
        whose `/sbin/mount` options contained `soft`, but macOS never prints NFS options there, so every login
        tick unmounted every healthy drive. Ownership is decided by live daemon records alone: unowned NFS mounts
        under the root go (deepest first), everything else stays, and no process is signalled while an unowned
        mount is still attached."""
        rng = random.Random(0xCB04)
        machines = [
            MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", os="windows"),
            MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local", os="linux"),
            MachineConfig(id="spark03", name="Spark 03", lan_host="spark03.local", os="linux"),
        ]
        world = FleetWorld(self, machines)
        world.install_fake_mount_root()
        raw_link = self.sandbox / "RemoteComputersLink"
        raw_link.symlink_to(world.root)
        for i in range(60):
            world.reset()
            facts = self._populate(world, rng)
            stuck: Set[str] = set()
            if facts["orphans"] and rng.random() < 0.3:
                stuck.add(rng.choice(facts["orphans"]))
            world.unmount_hook = lambda tool, target: 1 if target in stuck else world._unmount_ok(tool, target)
            world.mount_plan = lambda m: {"ok": True, "machine_id": m.id, "already_mounted": True}
            base_dir = rng.choice([world.root, raw_link])
            with self.case(i=i, facts=facts, stuck=sorted(stuck), base_dir=str(base_dir)):
                summary = mi_mod.mount_all_machines(world.config, world.transport, base_dir=base_dir, from_launchd=True)
                self.assertNotIn("error", summary)
                for mp in facts["managed"] + facts["foreign"] + facts["outside"]:
                    self.assertIn(mp, world.mounted, "a mount that is not an orphan was unmounted")
                self.assertEqual(sorted(world.unmounted()), sorted(set(facts["orphans"]) - stuck))
                attempted = [e[1] for e in world.of("unmount")]
                self.assertEqual(set(attempted), set(facts["orphans"]))
                first_seen = [mp for n, mp in enumerate(attempted) if mp not in attempted[:n]]
                self.assertEqual(first_seen, sorted(first_seen, key=len, reverse=True), "deepest paths first")
                for pid in facts["live_pids"] + facts["unrelated"]:
                    self.assertIn(pid, world.procs, "a live daemon or an unrelated process was signalled")
                if stuck:
                    self.assertEqual(world.kills(), [], "no process may be killed while an orphan mount is attached")
                else:
                    self.assertEqual(world.kills(), [facts["leaked_daemon"]])
                self.assertEqual(world.of("ssh") + world.of("sftp") + world.of("rclone-lsf"), [])

    def test_unmount_all_detaches_everything_under_the_root_before_stopping_any_daemon(self) -> None:
        """dbd5f5c + 6232723 + cb04cdb + ce04ae0: `unmount-all` skipped nested per-drive mounts, tried to unmount
        symlinks, raced a concurrent `mount-all`, matched the root by raw string (missing a symlinked
        `~/RemoteComputers`), and could SIGTERM a recycled PID. Everything under the root is unmounted under the
        `mount-all` lock, then (and only then) recorded daemons that still are `rclone serve nfs` are stopped."""
        rng = random.Random(0x6232723)
        world = FleetWorld(self)
        raw_link = self.sandbox / "RemoteComputersLink"
        raw_link.symlink_to(world.root)
        lock_path = self.home / ".cache" / "remote-fleet" / "mount-all.lock"
        for i in range(60):
            world.reset()
            facts = self._populate(world, rng)
            recycled = None
            if facts["live_pids"] and rng.random() < 0.5:  # after a reboot the recorded PID is Finder's now
                recycled = rng.choice(facts["live_pids"])
                world.procs[recycled] = "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"
            lock_seen: List[bool] = []

            def unmount(tool: str, target: str) -> int:
                with open(str(lock_path), "a") as probe:
                    try:
                        fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                        lock_seen.append(False)
                    except OSError:
                        lock_seen.append(True)
                return world._unmount_ok(tool, target)

            world.unmount_hook = unmount
            under_root = facts["managed"] + facts["orphans"] + facts["foreign"]
            base_dir = rng.choice([world.root, raw_link])
            with self.case(i=i, facts=facts, recycled=recycled, base_dir=str(base_dir)):
                mi_mod.unmount_all_machines(base_dir)
                self.assertEqual(sorted(world.unmounted()), sorted(under_root))
                self.assertEqual(sorted(world.mounted), sorted(facts["outside"]))
                self.assertTrue(lock_seen and all(lock_seen), "unmounting must happen under mount-all.lock")
                self.assertEqual(list(world.daemons.glob("*.json")), [])
                expected_killed = set(facts["live_pids"]) - {recycled} | {facts["leaked_daemon"]}
                self.assertEqual(set(world.kills()), expected_killed)
                for pid in facts["unrelated"] + ([recycled] if recycled else []):
                    self.assertIn(pid, world.procs)
                if world.kills():
                    self.assertLess(max(world.index_of("unmount")), min(world.index_of("kill")), "unmount BEFORE kill")
                for link in facts["symlinks"]:
                    self.assertTrue(os.path.islink(link), "convenience symlinks are not mount points")


if __name__ == "__main__":
    unittest.main()
