"""Property tests distilled from the bug history of the embedded remote worker (`REMOTE_WORKER_SOURCE`).

The worker is loaded exactly the way a remote host runs it (`exec(code, ns); ns["handle"](req)`), inside the
hermetic sandbox: its `Path.home()` is the sandbox, and any process it tries to spawn or signal is faked."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
from typing import Any, Callable, Dict, List, Set, Tuple
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import HermeticTestCase, completed, rand_word  # noqa: E402

from remote_fleet import transport as tr_mod  # noqa: E402


class WorkerTestCase(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        namespace: Dict[str, Any] = {}
        exec(tr_mod.REMOTE_WORKER_SOURCE, namespace)  # the wire protocol: this is what `ssh` pipes to python
        self.handle: Callable[[Dict[str, Any]], Dict[str, Any]] = namespace["handle"]
        self.project = self.sandbox / "project"
        self.project.mkdir()

    def op(self, name: str, **req: Any) -> Dict[str, Any]:
        req.setdefault("base_dir", str(self.project))
        return self.handle(dict(req, op=name))


class WorkerEditProperties(WorkerTestCase):
    VOCABULARY = ("alpha", "beta", "x = 1", "    return x", "", "données = 2", "# 数据", "alpha beta alpha")

    def test_edit_replaces_exactly_what_was_asked_or_nothing(self) -> None:
        """ce04ae0: an empty `old_text` "matched" between every character and rewrote the whole file. An edit
        either replaces the one unambiguous occurrence (or all of them on request) or leaves the file untouched."""
        rng = random.Random(0xED17)
        target = self.project / "src" / "module.py"
        target.parent.mkdir()
        for i in range(400):
            content = "\n".join(rng.choice(self.VOCABULARY) for _ in range(rng.randint(0, 8))) + rng.choice(["", "\n"])
            roll = rng.random()
            if roll < 0.15:
                old = ""
            elif roll < 0.3:
                old = "ZZZ-not-there"
            elif content and roll < 0.75:
                start = rng.randrange(len(content))
                old = content[start : start + rng.randint(1, 12)]
            else:
                old = rng.choice([w for w in self.VOCABULARY if w])
            new = rng.choice(["", "REPLACED", old + old, "ß\nmulti\nline", "x"])
            replace_all = rng.random() < 0.4
            target.write_bytes(content.encode("utf-8"))
            with self.case(i=i, content=content, old=old, new=new, replace_all=replace_all):
                result = self.op("edit_file", path="src/module.py", old_text=old, new_text=new, replace_all=replace_all)
                after = target.read_bytes().decode("utf-8")
                count = content.count(old) if old else 0
                if not old or count == 0 or (count > 1 and not replace_all):
                    self.assertFalse(result["ok"])
                    self.assertEqual(after, content, "a refused edit must not touch the file")
                elif replace_all:
                    self.assertTrue(result["ok"])
                    self.assertEqual(after, content.replace(old, new))
                    self.assertEqual(result["replacements"], count)
                else:
                    self.assertTrue(result["ok"])
                    self.assertEqual(after, content.replace(old, new, 1))
                    self.assertEqual(result["replacements"], 1)
        self.assertEqual(tr_mod._run_local_worker({"op": "edit_file", "base_dir": str(self.project), "path": "src/module.py", "old_text": "", "new_text": "x"})["ok"], False)

    def test_edit_preserves_bytes_outside_the_replaced_text(self) -> None:
        """Was a NEW bug (not in the bug history; found while generalising ce04ae0's `edit_file` fix). Minimal
        counterexample: a file holding b"a\\r\\nb\\r\\n", edit `old_text="a"` -> `new_text="x"` on a POSIX host
        leaves b"x\\nb\\n": `read_text`/`write_text` translate newlines, so one "surgical" edit silently rewrites
        every CRLF (or lone CR) line ending in the file. It matters because the fleet edits Windows-authored
        files on Sparks/WSL, and `git diff` then shows the whole file as changed."""
        rng = random.Random(0xC71F)
        target = self.project / "notes.txt"
        for i in range(50):
            eol = rng.choice(["\r\n", "\r"])
            body = eol.join(["first line", "second line", "third"][: rng.randint(1, 3)]) + eol
            target.write_bytes(body.encode("utf-8"))
            with self.case(i=i, body=body):
                self.assertTrue(self.op("edit_file", path="notes.txt", old_text="first", new_text="1st")["ok"])
                self.assertEqual(target.read_bytes(), body.replace("first", "1st").encode("utf-8"))


    def test_multi_line_edit_of_a_crlf_file_given_lf_text_keeps_crlf(self) -> None:
        """An agent sends `\n`-separated text for a Windows (CRLF) file: it still matches, and the replacement
        is written with CRLF so the file keeps one line-ending style."""
        target = self.project / "win.txt"
        rng = random.Random(0xC12F)
        for i in range(30):
            lines = [f"line {k} {'x' * rng.randint(0, 5)}" for k in range(rng.randint(3, 6))]
            body = "\r\n".join(lines) + "\r\n"
            target.write_bytes(body.encode("utf-8"))
            a = rng.randint(0, len(lines) - 2)
            old_text = "\n".join(lines[a:a + 2])
            new_text = "first\nsecond\nthird"
            with self.case(i=i, body=body, old_text=old_text):
                res = self.op("edit_file", path="win.txt", old_text=old_text, new_text=new_text)
                self.assertTrue(res["ok"], res)
                expected = body.replace("\r\n".join(lines[a:a + 2]), "first\r\nsecond\r\nthird", 1)
                self.assertEqual(target.read_bytes(), expected.encode("utf-8"))
                self.assertNotIn(b"\n", target.read_bytes().replace(b"\r\n", b""))

class WorkerTraversalProperties(WorkerTestCase):
    def _build_tree(self, rng: random.Random, root: Path, outside: Path) -> Tuple[Set[str], Dict[str, int]]:
        """Random real tree plus symlinks (loops, escapes). Returns (expected listing, needle lines per real file)."""
        listing: Set[str] = set()
        needles: Dict[str, int] = {}
        outside.mkdir(parents=True)
        (outside / "secret.txt").write_text("needle in a file outside the project\n", encoding="utf-8")
        (outside / "more").mkdir()
        (outside / "more" / "deep.txt").write_text("needle\nneedle\n", encoding="utf-8")
        dirs = [root]
        root.mkdir(parents=True)
        for n in range(rng.randint(2, 7)):
            parent = rng.choice(dirs)
            child = parent / f"dir{n}"
            child.mkdir()
            dirs.append(child)
            listing.add(str(child.relative_to(root)) + "/")
        for n in range(rng.randint(2, 10)):
            parent = rng.choice(dirs)
            lines = [rng.choice(["needle here", "nothing", "another needle", ""]) for _ in range(rng.randint(0, 5))]
            real_file = parent / f"file{n}.txt"
            real_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rel = str(real_file.relative_to(root))
            listing.add(rel)
            hits = sum(1 for line in lines if "needle" in line)
            if hits:
                needles[rel] = hits
        for n, parent in enumerate(rng.sample(dirs, min(len(dirs), rng.randint(1, 3)))):
            (parent / f"loop{n}").symlink_to(root, target_is_directory=True)  # cycle back to the root
            (parent / f"up{n}").symlink_to("..", target_is_directory=True)
            (parent / f"escape{n}").symlink_to(outside, target_is_directory=True)
            (parent / f"alias{n}.txt").symlink_to(outside / "secret.txt")
            (parent / f"dangling{n}").symlink_to(root / "does-not-exist")
        return listing, needles

    def test_listing_and_searching_never_follow_symlinks(self) -> None:
        """ce04ae0: `list_files` and the Python `search_files` fallback followed symlinked directories, so a
        link cycle never terminated and a link out of the project leaked foreign files into the results. Both
        walk only the real tree."""
        rng = random.Random(0x511F)
        for i in range(40):
            root = self.sandbox / f"tree{i}" / "project"
            listing, needles = self._build_tree(rng, root, self.sandbox / f"tree{i}" / "outside")
            with self.case(i=i, listing=sorted(listing)):
                listed = self.op("list_files", base_dir=str(root), path="", max_depth=50, max_entries=100000)
                self.assertTrue(listed["ok"])
                self.assertFalse(listed["truncated"])
                self.assertEqual(sorted(item["path"] for item in listed["items"]), sorted(listing))

                found = self.op("search_files", base_dir=str(root), path="", query="needle", max_results=100000)
                self.assertEqual(found["engine"], "python")
                per_file: Dict[str, int] = {}
                for match in found["matches"]:
                    per_file[match["file"]] = per_file.get(match["file"], 0) + 1
                self.assertEqual(per_file, needles)

    def test_one_unreadable_entry_never_fails_a_whole_listing(self) -> None:
        """ce04ae0: a single entry that raised `OSError` (permission denied, dead mount) aborted `browse_folders`,
        `inspect_project` and `list_files` for the whole folder. The readable entries are still reported."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root can read everything")
        rng = random.Random(0x0E)
        for i in range(25):
            root = self.sandbox / f"perm{i}"
            root.mkdir()
            names = [f"d{n}-{rand_word(rng, 1, 4)}" for n in range(rng.randint(2, 6))]
            locked = set(rng.sample(names, rng.randint(1, len(names) - 1)))
            for name in names:
                (root / name).mkdir()
                (root / name / "inner.txt").write_text("x\n", encoding="utf-8")
            (root / "top.txt").write_text("x\n", encoding="utf-8")
            for name in locked:
                (root / name).chmod(0)
                self.addCleanup((root / name).chmod, 0o700)
            with self.case(i=i, names=names, locked=sorted(locked)):
                browsed = self.op("browse_folders", path=str(root))
                self.assertTrue(browsed["ok"], browsed)
                self.assertEqual(sorted(d["name"] for d in browsed["directories"]), sorted(names))
                self.assertEqual(browsed["file_count"], 1)

                inspected = self.op("inspect_project", path=str(root))
                self.assertTrue(inspected["ok"], inspected)
                self.assertEqual(sorted(inspected["entries"]), sorted([n + "/" for n in names] + ["top.txt"]))

                listed = self.op("list_files", base_dir=str(root), path="", max_depth=5)
                self.assertTrue(listed["ok"], listed)
                paths = {item["path"] for item in listed["items"]}
                self.assertEqual({p for p in paths if "/" not in p.rstrip("/")}, {n + "/" for n in names} | {"top.txt"})
                self.assertEqual({p for p in paths if p.endswith("inner.txt")}, {f"{n}/inner.txt" for n in names if n not in locked})


class WorkerExternalToolProperties(WorkerTestCase):
    def test_ripgrep_output_is_parsed_for_posix_and_windows_paths(self) -> None:
        """ce04ae0: ripgrep lines were split on the first colons, so `C:\\repo\\app.py:42:text` lost its drive
        letter and every Windows match was reported at line 1. `path:line:text` parses for both path styles and
        colons inside the matched text are kept."""
        rng = random.Random(0x26)
        self.tools["rg"] = "/fake/bin/rg"
        texts = ("cfg = {'a': 'b'}", "url = http://host:80/p", "12:34:56 started", "", "x", "a:b:c:d", "  indented: yes  ")
        for i in range(200):
            expected: List[Dict[str, Any]] = []
            lines: List[str] = []
            for _ in range(rng.randint(0, 12)):
                line_no = rng.randint(1, 99999)
                text = rng.choice(texts) + rng.choice(["", "y" * rng.randint(0, 400)])
                if rng.random() < 0.5:
                    rel = "/".join(rand_word(rng) for _ in range(rng.randint(1, 3))) + ".py"
                    shown, rel_out = f"{self.project}/{rel}", rel
                else:
                    shown = rng.choice("CDY") + ":\\" + "\\".join(rand_word(rng) for _ in range(rng.randint(1, 3))) + ".py"
                    rel_out = shown
                lines.append(f"{shown}:{line_no}:{text}")
                expected.append({"file": rel_out, "line": line_no, "text": text[:300]})
            max_results = rng.choice([1, 5, 100])
            self.allow("subprocess.run", lambda cmd, **kw: completed(cmd, 0, "\n".join(lines) + "\n", ""))
            with self.case(i=i, lines=lines, max_results=max_results):
                found = self.op("search_files", path="", query="x", max_results=max_results)
                self.assertEqual(found["engine"], "ripgrep")
                self.assertEqual(found["matches"], expected[:max_results])

    def test_a_missing_or_hanging_helper_tool_never_fails_the_operation(self) -> None:
        """a713e10 + ce04ae0: `git`, `nvidia-smi` and `rg` were run without a guarded timeout (`git init` without
        any timeout), so one hung helper raised out of the worker. The operation still answers."""
        (self.project / ".git").mkdir()
        (self.project / "a.txt").write_text("needle\n", encoding="utf-8")
        failures: List[Any] = [subprocess.TimeoutExpired(["tool"], 3), OSError(8, "Exec format error"), completed(["tool"], 1, "", "boom")]
        for tool in ("git", "nvidia-smi", "rg"):  # exhaustive: 3 tools x 3 failures
            for failure in failures:
                self.tools.clear()
                self.tools[tool] = f"/fake/bin/{tool}"
                spawned: List[List[str]] = []

                def fake_run(cmd: List[str], **kw: Any) -> Any:
                    spawned.append(list(cmd))
                    self.assertIn("timeout", kw, f"{cmd[0]} was started without a timeout")
                    if isinstance(failure, BaseException):
                        raise failure
                    return failure

                self.allow("subprocess.run", fake_run)
                with self.case(tool=tool, failure=repr(failure)):
                    inspected = self.op("inspect_project", path=str(self.project), init_git=True)
                    self.assertTrue(inspected["ok"], inspected)
                    self.assertTrue(inspected["is_git_repo"])
                    fresh = self.sandbox / f"fresh-{tool}-{len(spawned)}-{failures.index(failure)}"
                    created = self.op("inspect_project", path=str(fresh), create_if_missing=True, init_git=True)
                    self.assertTrue(created["ok"] and created["created"], created)
                    self.assertTrue(self.op("machine_metrics")["ok"])
                    found = self.op("search_files", path="", query="needle")
                    self.assertTrue(found["ok"], found)
                    if tool == "rg" and isinstance(failure, BaseException):
                        self.assertEqual((found["engine"], len(found["matches"])), ("python", 1))
                    self.assertTrue(spawned, "the scenario must actually exercise the helper")


class WorkerJobProperties(WorkerTestCase):
    def _job(self, job_id: str, pid: int, done: bool = False) -> None:
        jobs_root = self.home / ".cache" / "remote-fleet" / "jobs"
        shutil.rmtree(str(jobs_root), ignore_errors=True)  # `list_jobs` only reports the newest 30
        job_dir = jobs_root / job_id
        job_dir.mkdir(parents=True)
        (job_dir / "meta.json").write_text(json.dumps({"job_id": job_id, "pid": pid, "command": "train", "cwd": "/"}), encoding="utf-8")
        (job_dir / "output.log").write_text("line 1\nline 2\n", encoding="utf-8")
        if done:
            (job_dir / "done.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")

    def test_looking_at_a_job_never_signals_anything_but_the_job_itself_with_signal_zero(self) -> None:
        """ce04ae0: liveness was checked with a bare `os.kill(pid, 0)`: for a recorded pid <= 0 that addresses a
        whole process GROUP (and on Windows `os.kill` terminates the process). Status queries only ever probe a
        positive pid with signal 0; finished jobs and nonsense pids are simply "not running"."""
        rng = random.Random(0x91D)
        alive: Set[int] = set()
        signals: List[Tuple[str, int, int]] = []

        def fake_kill(pid: int, sig: int) -> None:
            signals.append(("kill", pid, sig))
            if pid not in alive:
                raise ProcessLookupError(3, "No such process")

        def fake_killpg(pid: int, sig: int) -> None:
            signals.append(("killpg", pid, sig))

        self.allow("os.kill", fake_kill)
        self.allow("os.killpg", fake_killpg)
        for i in range(120):
            job_id = f"job-{i}"
            pid = rng.choice([0, -1, -rng.randint(2, 99999), rng.randint(2, 99999)])
            running = pid > 0 and rng.random() < 0.5
            done = rng.random() < 0.3
            alive.clear()
            if running:
                alive.add(pid)
            self._job(job_id, pid, done=done)
            del signals[:]
            with self.case(i=i, pid=pid, running=running, done=done):
                status = self.op("job_status", job_id=job_id)
                logs = self.op("job_logs", job_id=job_id, tail_lines=1)
                listed = next(job for job in self.op("list_jobs")["jobs"] if job["job_id"] == job_id)
                for answer in (status, logs, listed):
                    self.assertEqual(answer["running"], running and not done)
                self.assertEqual(logs["log_tail"], "line 2")
                for kind, signalled_pid, sig in signals:
                    self.assertEqual((kind, sig), ("kill", 0), "a status query sent a real signal")
                    self.assertGreater(signalled_pid, 0, "pid <= 0 addresses a process group")
                if pid <= 0 or done:
                    self.assertEqual([s for s in signals if s[1] == pid], [])

                del signals[:]
                stopped = self.op("stop_job", job_id=job_id)
                self.assertEqual(stopped["was_running"], running and not done)
                real = [s for s in signals if s[2] != 0]
                self.assertEqual(len(real), 1 if (running and not done) else 0, real)
                self.assertTrue(all(s[1] == pid for s in real))

    def test_detached_jobs_never_inherit_stdin_and_run_the_exact_command(self) -> None:
        """ce04ae0: detached jobs inherited the SSH session's stdin and could block on it or swallow input.
        Launcher and job both get `/dev/null`, and the command reaches the shell character for character."""
        rng = random.Random(0x10B)
        launched: List[Tuple[List[str], Dict[str, Any]]] = []

        class Child:
            pid = 4242

        def fake_popen(argv: List[str], **kwargs: Any) -> Child:
            launched.append((list(argv), kwargs))
            return Child()

        self.allow("subprocess.Popen", fake_popen)
        alphabet = "ab '\"\\$`;&|\n\t{}#é"
        for i in range(150):
            command = "python " + rand_word(rng, 1, 30, alphabet)
            low_priority = rng.random() < 0.5
            del launched[:]
            with self.case(i=i, command=command, low_priority=low_priority):
                started = self.op("start_job", command=command, cwd=str(self.project), low_priority=low_priority)
                self.assertTrue(started["ok"], started)
                (argv, kwargs), = launched
                self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
                self.assertTrue(kwargs.get("start_new_session") or kwargs.get("creationflags"))
                runner = Path(argv[1]).read_text(encoding="utf-8")
                assigned = {
                    node.targets[0].id: ast.literal_eval(node.value)
                    for node in ast.parse(runner).body
                    if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                }
                self.assertEqual(assigned["cmd"], ("nice -n 10 " if low_priority else "") + command)
                self.assertEqual(assigned["cwd"], str(self.project))
                self.assertIn("stdin=subprocess.DEVNULL", runner)
                self.assertEqual(json.loads((Path(argv[1]).parent / "meta.json").read_text(encoding="utf-8"))["command"], command)


if __name__ == "__main__":
    unittest.main()
