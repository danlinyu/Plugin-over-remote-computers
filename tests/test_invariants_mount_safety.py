"""Safety invariants of the destructive helpers around the watcher: detach order, daemon killing, NFS
handle-cache deletion, cache cleanup and lock discipline. Exhaustive over small finite domains.

Everything runs inside a temp dir with a fake home; real `subprocess`, sockets and signals are replaced.
Counterexamples on current code are pinned as `expectedFailure` tests (ids M1..M5).

Underscore-prefixed `remote_fleet.mac_integration` names used directly: `_teardown_mount_and_daemon`,
`_safe_kill_rclone_daemon_pid`, `_reset_nfs_handle_cache`, `_remove_tree_in_background`
(plus those patched by `tests/_simworld.py`).
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, redirect_stdout
import fcntl
import io
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess as sp
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import _simworld as S  # noqa: E402
from remote_fleet import cli  # noqa: E402
from remote_fleet import mac_integration as mi  # noqa: E402
from remote_fleet.config import MachineConfig  # noqa: E402


def nas() -> Tuple[MachineConfig, List[str]]:
    """A second machine whose id starts with `pc-`: `daemons/pc-*.json` globs match its records too."""
    return MachineConfig(id="pc-nas", name="NAS", lan_host="nas.local", user="u", os="linux"), ["Home"]


def pc2() -> Tuple[MachineConfig, List[str]]:
    return MachineConfig(id="pc2", name="PC 2", lan_host="192.168.68.71", user="u", os="windows"), ["C"]


@contextmanager
def world(*makers: Any) -> Iterator[S.SimWorld]:
    with tempfile.TemporaryDirectory() as tmp:
        with S.SimWorld(tmp, [mk() for mk in makers]) as w:
            yield w


def tree(root: Path) -> Dict[str, Tuple[str, Any]]:
    """Every entry below `root` (symlinks not followed) with its kind and content."""
    out: Dict[str, Tuple[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, str(root))
            if os.path.islink(full):
                out[rel] = ("l", os.readlink(full))
            elif os.path.isdir(full):
                out[rel] = ("d", None)
            else:
                with open(full, "rb") as fp:
                    out[rel] = ("f", fp.read())
    return out


class UnmountMachineMountsTests(unittest.TestCase):
    """`unmount_machine_mounts` for every combination of drives that refuse to unmount and drives the user
    already ejected (3 drives: 8 x 8 = 64 cases), next to two machines with look-alike ids."""

    def test_detach_is_safe_for_every_combination_of_failing_and_ejected_drives(self) -> None:
        drives = ["C", "D", "Y"]
        subsets = [set(c) for n in range(4) for c in itertools.combinations(drives, n)]
        with world(S.make_pc, nas, pc2) as w:
            for mid in w.ids:
                w.premount(mid)
            # things inside the container that are not ours to remove
            notes = w.container["pc"] / "MyNotes"
            notes.mkdir()
            (notes / "keep.txt").write_text("user data", encoding="utf-8")
            os.symlink("C/Users/u", str(w.container["pc"] / "Home"))
            w._scan_disk()
            base = w.snapshot()
            for fail, ejected in itertools.product(subsets, subsets):
                with self.subTest(fail=sorted(fail), ejected=sorted(ejected)):
                    w.restore(base)
                    w.umount_fail_drives = {("pc", d) for d in fail}
                    for d in ejected:
                        w.mounted["pc"].discard(d)
                    attached_before = set(w.mounted["pc"])
                    still = attached_before & fail
                    w.fx = []
                    res = mi.unmount_machine_mounts("pc", w.container["pc"])
                    w._scan_disk()

                    self.assertEqual(w.unmocked, [])
                    self.assertEqual(w.mounted["pc"], still)
                    kinds = [e[0] for e in w.fx]
                    kills = [e for e in w.fx if e[0] == "kill"]
                    # unmount strictly before any kill; never kill a daemon whose mount is still attached
                    if kills and "unmount" in kinds:
                        self.assertLess(max(i for i, k in enumerate(kinds) if k == "unmount"), kinds.index("kill"))
                    self.assertFalse(any(e[3] for e in kills), kills)
                    self.assertEqual({e[2] for e in kills}, set(drives) - still)
                    # look-alike machines are never touched
                    self.assertEqual({e[1] for e in w.fx}, {"pc"} if w.fx else set())
                    self.assertEqual(w.mounted["pc-nas"], {"Home"})
                    self.assertEqual(w.mounted["pc2"], {"C"})
                    self.assertEqual(set(w._disk_metas), {f"pc-{d}" for d in still} | {"pc-nas-Home", "pc2-C"})
                    # registry: container entries are permanent; child entries follow the mounts
                    reg = json.loads(w._disk_registry or "{}")
                    for mid in w.ids:
                        self.assertEqual(reg[str(w.container[mid])].get("container_only"), "1")
                    pc_children = {k for k, v in reg.items() if v.get("machine_id") == "pc" and not v.get("container_only")}
                    # (a drive the user ejected is already unmounted, so its stale entry is pruned as well)
                    self.assertEqual(pc_children, {w._mp[("pc", d)] for d in still})
                    self.assertIn(w._mp[("pc-nas", "Home")], reg)
                    self.assertIn(w._mp[("pc2", "C")], reg)
                    # container: same inode, marker and user data intact, still-mounted drive dirs kept
                    self.assertEqual(os.stat(w.container["pc"]).st_ino, w.inode["pc"])
                    names = {row[0] for row in w._disk_children["pc"]}
                    self.assertIn(".metadata_never_index", names)
                    self.assertEqual((notes / "keep.txt").read_text(encoding="utf-8"), "user data")
                    self.assertLessEqual(still, names)
                    self.assertEqual(names & set(drives), still, "empty dirs of detached drives must go")
                    # result
                    self.assertEqual(res["ok"], not still)
                    self.assertEqual(sorted(res["still_mounted"]), sorted(w._mp[("pc", d)] for d in still))
                    self.assertEqual(sorted(res["unmounted"]), sorted(w._mp[("pc", d)] for d in attached_before - still))
                    self.assertEqual(res["stopped_daemons"], len(kills))
            w.umount_fail_drives = set()

    def test_second_call_finishes_the_job_and_a_third_is_a_no_op(self) -> None:
        with world(S.make_pc) as w:
            w.premount("pc")
            w.umount_fail_drives = {("pc", "D")}
            self.assertFalse(mi.unmount_machine_mounts("pc", w.container["pc"])["ok"])
            w.umount_fail_drives = set()
            w.fx = []
            self.assertTrue(mi.unmount_machine_mounts("pc", w.container["pc"])["ok"])
            self.assertEqual([e[:3] for e in w.fx], [("unmount", "pc", "D"), ("kill", "pc", "D")])
            w.fx = []
            res = mi.unmount_machine_mounts("pc", w.container["pc"])
            self.assertEqual((res["ok"], res["unmounted"], res["stopped_daemons"], w.fx), (True, [], 0, []))

    @unittest.expectedFailure
    def test_M1_detach_never_stats_a_mount_point_that_refused_to_unmount(self) -> None:
        """Invariant: nothing on the watcher's thread calls stat/lstat on a mount point that is still attached
        (`safe_lexical_resolve` and `is_mounted` exist precisely so that a wedged NFS mount cannot block it).
        Counterexample: pc's D: refuses to unmount -> the clean-up loop at the end of `unmount_machine_mounts`
        runs `child.is_symlink()` and `child.is_dir()` on `<container>/D` BEFORE asking `is_mounted(child)`.
        Consequence: with a dead server each of those stats can block for the NFS soft timeout (timeo=150,
        retrans=2: tens of seconds) while the watcher holds `mount-all.lock`.
        Fix: skip children whose normalized path is in `still_mounted_norms` before touching them."""
        with world(S.make_pc) as w:
            w.premount("pc")
            w.umount_fail_drives = {("pc", "D")}
            with S.FsSpy() as spy:
                res = mi.unmount_machine_mounts("pc", w.container["pc"])
            self.assertEqual(res["still_mounted"], [w._mp[("pc", "D")]])
            self.assertNotIn(w._mp[("pc", "D")], spy.paths())


class TeardownTests(unittest.TestCase):
    def test_teardown_unmounts_then_stops_the_daemon(self) -> None:
        with world(S.make_spark) as w:
            w.premount("spark01")
            mi._teardown_mount_and_daemon(Path(w._mp[("spark01", "Home")]), "spark01-Home")
            self.assertEqual([e[0] for e in w.fx], ["unmount", "kill"])
            self.assertFalse(w.fx[1][3], "daemon killed while its mount was attached")
            self.assertFalse((w.daemons / "spark01-Home.json").exists())

    @unittest.expectedFailure
    def test_M2_teardown_never_kills_the_daemon_of_a_mount_that_refused_to_unmount(self) -> None:
        """Invariant I1 ("Unmount FIRST ... never kill before unmount!", as the docstring says).
        Counterexample: `unmount_sshfs` fails (wedged mount) -> `_teardown_mount_and_daemon` kills the rclone
        daemon and deletes its record anyway. `unmount_machine_mounts` gets this right; this helper, used on
        every (re)mount of a single drive, does not.
        Consequence: the kernel keeps an NFS mount whose server is gone ("Server connections interrupted",
        Finder beach-balls), nothing remembers the mount any more, and the next mount is stacked on top.
        Fix: return early when `is_mounted(mount_point)` is still true after the unmount attempt."""
        with world(S.make_spark) as w:
            w.premount("spark01")
            w.umount_fail = True
            mi._teardown_mount_and_daemon(Path(w._mp[("spark01", "Home")]), "spark01-Home")
            self.assertEqual([e for e in w.fx if e[0] == "kill" and e[3]], [])
            self.assertTrue((w.daemons / "spark01-Home.json").exists())


class SafeKillTests(unittest.TestCase):
    """`_safe_kill_rclone_daemon_pid` against every `ps` outcome in a small domain."""

    RCLONE = [
        "/opt/homebrew/bin/rclone serve nfs :sftp:/home/u --addr 127.0.0.1:51001",
        "RCLONE SERVE NFS :sftp:/C:/",
        "rclone  serve nfs --nfs-cache-dir /Users/u/.cache/remote-fleet/nfs-handles/pc-C",
    ]
    OTHER = [
        "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
        "rclone mount :sftp:/home/u /Volumes/x",
        "rclone nfsmount :sftp:/home/u /Volumes/x",
        "rclone serve sftp /tmp",
        "/usr/sbin/nfsd serve nfs",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ]

    def _kill(self, pid: int, ps: Any) -> List[Tuple[int, int]]:
        sent: List[Tuple[int, int]] = []

        def fake_run(cmd: List[str], **kw: Any) -> "sp.CompletedProcess[str]":
            self.assertEqual(cmd[1:], ["-p", str(pid), "-o", "command="])
            if isinstance(ps, BaseException):
                raise ps
            return sp.CompletedProcess(cmd, ps[0], stdout=ps[1], stderr="")

        def fake_kill(p: int, sig: int) -> None:
            sent.append((p, sig))
            raise ProcessLookupError("gone")  # must be swallowed

        with patch("remote_fleet.mac_integration.subprocess.run", new=fake_run), \
                patch("remote_fleet.mac_integration.os.kill", new=fake_kill):
            mi._safe_kill_rclone_daemon_pid(pid)
        return sent

    def test_signals_exactly_the_pids_that_ps_identifies_as_rclone_serve_nfs(self) -> None:
        for pid in (-7, 0, os.getpid(), 4242, 99999):
            for cmdline in self.RCLONE + self.OTHER:
                for decorate in (lambda s: s, lambda s: s + "\n", lambda s: "  " + s.upper() + "  \n"):
                    with self.subTest(pid=pid, cmdline=cmdline):
                        sent = self._kill(pid, (0, decorate(cmdline)))
                        want = pid > 0 and pid != os.getpid() and cmdline in self.RCLONE
                        self.assertEqual(sent, [(pid, signal.SIGTERM)] if want else [])

    def test_never_signals_invalid_pids_or_itself_whatever_ps_says(self) -> None:
        outcomes: List[Any] = [(0, self.RCLONE[0]), (0, ""), (1, ""), sp.TimeoutExpired("ps", 2), OSError("no ps")]
        for pid in (-1, 0, os.getpid()):
            for ps in outcomes:
                self.assertEqual(self._kill(pid, ps), [])

    @unittest.expectedFailure
    def test_M3_never_signals_a_pid_it_could_not_verify(self) -> None:
        """Invariant: SIGTERM only goes to a pid that `ps` positively identified as `rclone ... serve nfs`
        (the docstring promises "we never send SIGTERM to a non-rclone process").
        Counterexample: `ps` times out (2 s limit - typical right after login or wake, exactly when stale
        records with recycled pids are swept), raises OSError, or prints nothing -> the function falls
        through and signals the pid unverified.
        Consequence: after a reboot a recorded pid may belong to Finder, the Dock or an editor; it gets
        SIGTERM. (`_is_matching_pid_alive`, used for the watcher's own pid, already fails closed.)
        Fix: return without signalling unless `ps` succeeded and matched; orphans are swept later by
        `_kill_orphan_rclone_serve_daemons`, which matches on the command line."""
        for ps in (sp.TimeoutExpired("ps", 2), OSError("cannot fork"), (0, ""), (0, "   \n")):
            with self.subTest(ps=repr(ps)):
                self.assertEqual(self._kill(4242, ps), [])


class NfsHandleCacheTests(unittest.TestCase):
    """`_reset_nfs_handle_cache` may only ever delete `<...>/nfs-handles/<stem>` itself."""

    def _run(self, tmp: Path, target: Path) -> Tuple[List[str], Dict[str, Tuple[str, Any]]]:
        deleted: List[str] = []
        real_rmtree = shutil.rmtree

        def fake_run(cmd: List[str], **kw: Any) -> "sp.CompletedProcess[str]":
            # ["/bin/sh", "-c", '"$@" >/dev/null 2>&1 &', "rf-bg-rm", <prio wrapper...>, "/bin/rm", "-rf", doomed]
            self.assertEqual(cmd[:2], ["/bin/sh", "-c"])
            self.assertEqual(cmd[-3:-1], ["/bin/rm", "-rf"])
            doomed = cmd[-1]
            deleted.append(doomed)
            if os.path.islink(doomed) or not os.path.isdir(doomed):
                if os.path.lexists(doomed):
                    os.unlink(doomed)
            else:
                real_rmtree(doomed)  # like `rm -rf`: never follows symlinks inside
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("remote_fleet.mac_integration.subprocess.run", new=fake_run), \
                patch("remote_fleet.mac_integration.shutil.rmtree", new=lambda p, **kw: deleted.append(str(p))):
            mi._reset_nfs_handle_cache(target)
        return deleted, tree(tmp)

    def _layout(self, tmp: Path) -> Path:
        handles = tmp / "cache" / "nfs-handles"
        for stem in ("pc-C", "spark01-Home", " odd name ", "-rf", "caf\u00e9", "line\nbreak", ".trash-old-12345678"):
            (handles / stem / "b1").mkdir(parents=True)
            (handles / stem / "b1" / "h0").write_text("/some/remote/path", encoding="utf-8")
        (handles / "empty").mkdir()
        (handles / "plainfile").write_text("x", encoding="utf-8")
        docs = tmp / "Documents" / "thesis"
        docs.mkdir(parents=True)
        (docs / "chapter1.tex").write_text("irreplaceable", encoding="utf-8")
        (tmp / "cache" / "vfs-cache" / "pc-C").mkdir(parents=True)
        (tmp / "cache" / "vfs-cache" / "pc-C" / "dirty").write_text("unsynced write", encoding="utf-8")
        os.symlink(str(docs), str(handles / "link-to-docs"))  # a stem that is a symlink to user data
        os.symlink(str(docs), str(handles / "pc-C" / "b1" / "inner-link"))  # a symlink INSIDE a cache
        (tmp / "elsewhere").mkdir()
        os.symlink(str(handles), str(tmp / "elsewhere" / "nfs-handles"))  # the cache dir reached via a symlink
        (tmp / "nfs-handles").mkdir()  # an unrelated dir that merely has the magic name
        (tmp / "nfs-handles" / "projects").mkdir()
        (tmp / "nfs-handles" / "projects" / "paper.md").write_text("mine", encoding="utf-8")
        return handles

    def test_only_the_named_stem_inside_nfs_handles_is_ever_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve() / "work"
            tmp.mkdir()
            golden = Path(raw).resolve() / "golden"
            handles = self._layout(tmp)
            pristine = tree(tmp)
            shutil.copytree(str(tmp), str(golden), symlinks=True)

            def restore() -> None:
                shutil.rmtree(str(tmp))
                shutil.copytree(str(golden), str(tmp), symlinks=True)

            stems = ["pc-C", "spark01-Home", " odd name ", "-rf", "caf\u00e9", "line\nbreak", ".trash-old-12345678"]
            for stem in stems:
                with self.subTest(stem=stem):
                    deleted, after = self._run(tmp, handles / stem)
                    self.assertEqual(len(deleted), 1)
                    doomed = Path(deleted[0])
                    self.assertEqual(doomed.parent, handles)
                    self.assertTrue(doomed.name.startswith(f".trash-{stem}-"), doomed.name)
                    prefix = os.path.join("cache", "nfs-handles", stem)
                    expected = {k: v for k, v in pristine.items() if k != prefix and not k.startswith(prefix + os.sep)}
                    self.assertEqual(after, expected, "something outside the named stem changed")
                    restore()

            refused = [
                handles / "empty",  # nothing to delete
                handles / "plainfile",
                handles / "missing",
                handles / "link-to-docs",  # symlinked stem: never follow
                handles,  # the cache root itself
                handles / "..",  # == cache/
                handles / "pc-C" / "..",  # == nfs-handles/
                handles / ".." / "vfs-cache" / "pc-C",
                handles / "pc-C" / "b1",  # too deep
                tmp / "Documents" / "thesis",
                tmp / "Documents",
                tmp / "cache" / "vfs-cache" / "pc-C",
                tmp,
                Path("/"),
                Path("nfs-handles"),
            ]
            for target in refused:
                with self.subTest(refused=str(target)):
                    deleted, after = self._run(tmp, target)
                    self.assertEqual(deleted, [])
                    self.assertEqual(after, pristine)

            # lexically inside some `nfs-handles` directory: allowed, and still confined to that one entry
            for target, gone in (
                (tmp / "elsewhere" / "nfs-handles" / "spark01-Home", os.path.join("cache", "nfs-handles", "spark01-Home")),
                (tmp / "nfs-handles" / "projects", os.path.join("nfs-handles", "projects")),
            ):
                with self.subTest(lexical=str(target)):
                    deleted, after = self._run(tmp, target)
                    self.assertEqual(len(deleted), 1)
                    expected = {k: v for k, v in pristine.items() if k != gone and not k.startswith(gone + os.sep)}
                    self.assertEqual(after, expected)
                    restore()

    @unittest.expectedFailure
    def test_M4_background_delete_helper_refuses_paths_that_are_not_cache_trash(self) -> None:
        """Hardening invariant: `_remove_tree_in_background` can never delete anything but a `.trash-*` entry
        directly inside an `nfs-handles` directory.
        Counterexample: called with any other path it happily launches `rm -rf <path>` (or `shutil.rmtree`).
        Not reachable today - its single caller `_reset_nfs_handle_cache` guards the path - but the helper
        is one careless call away from `rm -rf ~/RemoteComputers` during the planned refactor.
        Fix: assert `doomed.name.startswith(".trash-") and doomed.parent.name == "nfs-handles"` inside it."""
        requested: List[str] = []

        def fake_run(cmd: List[str], **kw: Any) -> "sp.CompletedProcess[str]":
            requested.append(cmd[-1])
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as raw:
            precious = Path(raw).resolve() / "Documents" / "thesis"
            precious.mkdir(parents=True)
            with patch("remote_fleet.mac_integration.subprocess.run", new=fake_run), \
                    patch("remote_fleet.mac_integration.shutil.rmtree", new=lambda p, **kw: requested.append(str(p))):
                mi._remove_tree_in_background(precious)
                mi._remove_tree_in_background(Path(raw).resolve())
        self.assertEqual(requested, [])


class CacheCleanupTests(unittest.TestCase):
    """`cleanup_remote_fleet_cache(home_dir=<temp>)` for every assignment of 5 daemon states to 3 mounts
    (125 layouts): live mounts keep everything, dry runs delete nothing, a second run finds nothing."""

    STEMS = ("pc-C", "spark01-Home", "ws-pc-my.project")
    STATES = ("live", "dead", "recycled", "corrupt", "none")
    PID = {"pc-C": 41001, "spark01-Home": 41002, "ws-pc-my.project": 41003}

    def _build(self, home: Path, layout: Dict[str, str]) -> None:
        cache = home / ".cache" / "remote-fleet"
        (cache / "daemons").mkdir(parents=True)
        for stem, state in layout.items():
            (cache / "nfs-handles" / stem).mkdir(parents=True)
            (cache / "nfs-handles" / stem / "h").write_text("handle", encoding="utf-8")
            (cache / "vfs-cache" / stem / "vfs").mkdir(parents=True)
            (cache / "vfs-cache" / stem / "vfs" / "dirty.bin").write_text("unsynced", encoding="utf-8")
            (cache / f"rclone-{stem}.log").write_text("log", encoding="utf-8")
            if state == "corrupt":
                (cache / "daemons" / f"{stem}.json").write_text('{"pid": 41', encoding="utf-8")
            elif state != "none":
                (cache / "daemons" / f"{stem}.json").write_text(
                    json.dumps({"schema": 5, "pid": self.PID[stem], "mount_point": f"/x/{stem}"}), encoding="utf-8")
        (cache / "nfs-handles" / ".trash-old-0123abcd").mkdir()
        for name in ("watcher.log", "watcher.pid", "mount-all.lock", "repair-sidebar-v1", "repair_sidebar_v1.swift",
                     "automount.log", "automount.err.log", "login-app-launch.log"):
            (cache / name).write_text(name, encoding="utf-8")
        legacy = home / ".cache" / "rclone" / "serve-nfs-handle-cache"
        legacy.mkdir(parents=True)
        (legacy / "old").write_text("x", encoding="utf-8")
        (home / ".cache" / "rclone" / "bisync").mkdir()
        for rel in ("Documents/thesis.tex", ".config/remote-fleet/fleet.json", ".config/remote-fleet/mounts.json",
                    "Fleet/pc/proj/.remote-fleet.json", ".ssh/id_ed25519", "RemoteComputers/pc/.metadata_never_index",
                    ".local/share/remote-fleet/src/remote_fleet/__init__.py"):
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(rel, encoding="utf-8")

    def _patches(self, layout: Dict[str, str]) -> ExitStack:
        alive = {self.PID[s] for s, st in layout.items() if st in ("live", "recycled")}
        cmdline = {self.PID[s]: ("rclone serve nfs :sftp:/" if st == "live" else "/usr/bin/vim notes.txt")
                   for s, st in layout.items()}

        def fake_kill(pid: int, sig: int) -> None:
            if sig != 0:
                raise AssertionError(f"unmocked os.kill({pid}, {sig})")
            if pid not in alive:
                raise ProcessLookupError("gone")

        def fake_run(cmd: List[str], **kw: Any) -> "sp.CompletedProcess[str]":
            exe = os.path.basename(cmd[0])
            if exe == "ps":
                return sp.CompletedProcess(cmd, 0, stdout=cmdline[int(cmd[2])] + "\n", stderr="")
            if exe == "pgrep":
                return sp.CompletedProcess(cmd, 1, stdout="", stderr="")
            raise AssertionError(f"unmocked subprocess.run({cmd!r})")

        stack = ExitStack()
        stack.enter_context(patch("remote_fleet.mac_integration.os.kill", new=fake_kill))
        stack.enter_context(patch("remote_fleet.mac_integration.subprocess.run", new=fake_run))
        stack.enter_context(patch("subprocess.Popen", new=fake_run))
        return stack

    def test_live_mounts_keep_everything_dry_run_deletes_nothing_and_cleanup_is_idempotent(self) -> None:
        for states in itertools.product(self.STATES, repeat=len(self.STEMS)):
            layout = dict(zip(self.STEMS, states))
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as raw, self._patches(layout):
                home = Path(raw).resolve() / "home"
                self._build(home, layout)
                before = tree(home)

                dry = mi.cleanup_remote_fleet_cache(home_dir=home, dry_run=True)
                self.assertEqual(tree(home), before, "dry_run changed the disk")

                real = mi.cleanup_remote_fleet_cache(home_dir=home)
                after = tree(home)
                live = sorted(s for s, st in layout.items() if st == "live")
                self.assertEqual(real["live_mounts"], live)
                self.assertEqual(sorted(r["path"] for r in dry["removed"]), sorted(r["path"] for r in real["removed"]))
                self.assertEqual(dry["freed_bytes"], real["freed_bytes"])
                cache = os.path.join(".cache", "remote-fleet")
                for stem, state in layout.items():
                    owned = [
                        os.path.join(cache, "nfs-handles", stem, "h"),
                        os.path.join(cache, "vfs-cache", stem, "vfs", "dirty.bin"),
                        os.path.join(cache, f"rclone-{stem}.log"),
                    ]
                    record = os.path.join(cache, "daemons", f"{stem}.json")
                    if state == "live":
                        for rel in owned + [record]:
                            self.assertEqual(after.get(rel), before[rel], f"live mount lost {rel}")
                    else:
                        for rel in owned + [record]:
                            self.assertNotIn(rel, after, f"stale {rel} survived")
                # nothing outside the two cache locations it owns is ever touched
                legacy = os.path.join(".cache", "rclone", "serve-nfs-handle-cache")
                for rel, val in before.items():
                    if not (rel.startswith(cache + os.sep) or rel == legacy or rel.startswith(legacy + os.sep)):
                        self.assertEqual(after.get(rel), val, f"{rel} is not ours to touch")
                for keep in ("watcher.log", "watcher.pid", "mount-all.lock", "repair-sidebar-v1"):
                    self.assertIn(os.path.join(cache, keep), after)

                again = mi.cleanup_remote_fleet_cache(home_dir=home)
                self.assertEqual((again["removed_count"], again["freed_bytes"]), (0, 0))
                self.assertEqual(tree(home), after)


class LockDisciplineOutsideTheWatcherTests(unittest.TestCase):
    @unittest.expectedFailure
    def test_M5_fleet_clean_holds_the_mount_lock_while_deleting_caches(self) -> None:
        """Invariant I6 outside the watcher. `reconcile_mounts_once` takes `mount-all.lock` around
        `cleanup_remote_fleet_cache()` because (its own comment) cleanup "deletes caches of non-live mounts
        and must never race a manual `fleet mount-all` that is in the middle of starting a daemon".
        Counterexample: `fleet clean` (`cli.cmd_clean`) calls the same cleanup with no lock at all.
        Consequence: run while the watcher or `fleet mount-all` is between "rclone started" and "daemon
        record written", it deletes that mount's NFS-handle dir, VFS write cache and log under the running
        daemon; the fresh mount fails or loses buffered writes.
        Fix: take the lock (blocking) in `cmd_clean`, or skip the non-live sweep when it is busy."""
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw).resolve() / "home"
            (home / ".cache" / "remote-fleet").mkdir(parents=True)
            lock_path = home / ".cache" / "remote-fleet" / "mount-all.lock"
            held: List[bool] = []

            def probe(*a: Any, **kw: Any) -> Dict[str, Any]:
                fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fd, fcntl.LOCK_UN)
                        held.append(False)
                    except OSError:
                        held.append(True)
                finally:
                    os.close(fd)
                return {"ok": True, "dry_run": True, "removed": [], "removed_count": 0, "freed_bytes": 0,
                        "live_mounts": [], "storage_usage": []}

            with patch("remote_fleet.mac_integration.Path.home", new=classmethod(lambda cls: home)), \
                    patch("remote_fleet.cli.cleanup_remote_fleet_cache", new=probe), redirect_stdout(io.StringIO()):
                cli.cmd_clean(argparse.Namespace(dry_run=True, json=True))
            self.assertEqual(held, [True], "cleanup ran without holding mount-all.lock")


if __name__ == "__main__":
    unittest.main()
