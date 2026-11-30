"""Property tests distilled from the bug history of the MCP server (`RemoteFleetMCPServer.call_tool`) and of
the `fleet mount-all` command's exit status."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import random
import sys
from typing import Any, Dict, List, Optional
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import FleetWorld, HermeticTestCase, rand_case, rand_label, rand_lan_ip, rand_word  # noqa: E402

from remote_fleet import cli as cli_mod  # noqa: E402
from remote_fleet import mcp_server as mcp_mod  # noqa: E402
from remote_fleet.config import ActiveProjectState, FleetConfig, MachineConfig, format_wsl_path, parse_wsl_path  # noqa: E402
from remote_fleet.mcp_server import RemoteFleetMCPServer  # noqa: E402


def payload(result: Dict[str, Any]) -> Any:
    text = result["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


class McpWorkingDirectoryProperties(HermeticTestCase):
    def test_run_command_and_start_job_resolve_the_working_directory_the_same_way(self) -> None:
        """ce04ae0 + acd21c9: `fleet_start_job` passed a relative `cwd` through raw (the job started in the wrong
        folder) while `fleet_run_command` joined it; a bare drive (`C:`) was treated as relative; and under a
        WSL project an absolute Linux path was sent to Windows. Both tools resolve `cwd` identically: empty means
        the project, absolute forms are kept (inside the project's WSL distro when there is one), and relative
        forms are joined to the project with exactly one separator."""
        rng = random.Random(0xCE04)
        machine = MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", os="windows")
        server = RemoteFleetMCPServer(FleetConfig(machines=[machine], fleet_mount_dir=str(self.sandbox / "Fleet")))
        seen: Dict[str, str] = {}
        server.transport.run_command = lambda m, command, cwd, **kw: seen.update(run=cwd) or {"ok": True}  # type: ignore[assignment]
        server.transport.run_worker_op = lambda m, req, **kw: seen.update(job=req["cwd"]) or {"ok": True}  # type: ignore[assignment]
        bases = ("/home/danlinyu/proj", "/home/danlinyu/proj/", "~/projects/app", "C:/Users/danli/repo", "D:\\data\\run\\", "wsl://Ubuntu/home/danli/proj", "wsl://Ubuntu-24.04/srv/x/", "~")
        for i in range(600):
            base = rng.choice(bases)
            name = rng.choice([rand_word(rng), "my dir", "a.b", "数据"])
            kind = rng.choice(["empty", "relative", "nested", "posix-abs", "home", "drive", "bare-drive", "unc", "wsl"])
            raw = {
                "empty": rng.choice(["", "   "]),
                "relative": name,
                "nested": f"{name}/{rand_word(rng)}",
                "posix-abs": "/" + name + "/" + rand_word(rng),
                "home": rng.choice(["~", "~/" + name]),
                "drive": rng.choice("CDY") + rng.choice([":/", ":\\"]) + name,
                "bare-drive": rng.choice("cDY") + ":",
                "unc": "\\\\nas\\share\\" + name,
                "wsl": "wsl://Debian/opt/" + name,
            }[kind]
            typed = rng.choice(["", " "]) + raw + rng.choice(["", " "])
            server.session_project = ActiveProjectState(machine_id="pc", remote_path=base)
            seen.clear()
            with self.case(i=i, base=base, cwd=typed, kind=kind):
                self.assertFalse(server.call_tool("fleet_run_command", {"command": "true", "cwd": typed})["isError"])
                self.assertFalse(server.call_tool("fleet_start_job", {"command": "true", "cwd": typed})["isError"])
                self.assertEqual(seen["run"], seen["job"], "the two tools disagree about the working directory")
                resolved = seen["run"]
                base_wsl = parse_wsl_path(base)
                if kind == "empty":
                    self.assertEqual(resolved, base)
                elif kind in ("drive", "bare-drive", "unc", "wsl"):
                    self.assertEqual(resolved, raw)
                elif kind in ("posix-abs", "home"):
                    self.assertEqual(resolved, format_wsl_path(base_wsl[0], raw) if base_wsl else raw)
                else:
                    self.assertEqual(resolved, base.rstrip("/\\") + "/" + raw)
                if base_wsl and kind in ("relative", "nested", "posix-abs", "home"):
                    parsed = parse_wsl_path(resolved)
                    assert parsed is not None, resolved
                    self.assertEqual(parsed[0], base_wsl[0], "left the project's WSL distro")

    def test_a_local_mirror_override_expands_the_home_directory(self) -> None:
        """ce04ae0: `fleet_sync_project(local_path="~/x")` built the path without expanding `~`, creating a
        literal `~` folder in the server's working directory."""
        rng = random.Random(0x7E)
        machine = MachineConfig(id="spark01", name="Spark", lan_host="spark01.local", os="linux")
        server = RemoteFleetMCPServer(FleetConfig(machines=[machine], fleet_mount_dir=str(self.sandbox / "Fleet")))
        server.session_project = ActiveProjectState(machine_id="spark01", remote_path="/home/danlinyu/proj")
        captured: List[Path] = []

        def fake_sync(transport: Any, m: MachineConfig, remote_path: str, local_dir: Path, **kw: Any) -> Dict[str, Any]:
            captured.append(Path(local_dir))
            return {"ok": True}

        self.patch_attr(mcp_mod, "sync_workspace", fake_sync)
        for i in range(200):
            sub = "/".join(rng.choice([rand_word(rng), "My Mirror", "数据"]) for _ in range(rng.randint(1, 3)))
            absolute = str(self.sandbox / "mirrors" / sub)
            for local_path, expected in (("~/" + sub, self.home / sub), ("~", self.home), (absolute, Path(absolute)), ("", self.sandbox / "Fleet" / "spark01" / "proj")):
                del captured[:]
                with self.case(i=i, local_path=local_path):
                    result = server.call_tool("fleet_sync_project", {"direction": rng.choice(["pull", "push"]), "local_path": local_path})
                    self.assertFalse(result["isError"])
                    self.assertEqual(captured, [expected])
                    self.assertNotIn("~", captured[0].parts)


class McpConfigReloadProperties(HermeticTestCase):
    @staticmethod
    def _fleet(rng: random.Random) -> FleetConfig:
        ids = rng.sample(["pc", "spark01", "spark03", "spark04", "hawk", "nas", "laptop"], rng.randint(1, 5))
        return FleetConfig(machines=[MachineConfig(id=i, name=i.upper(), lan_host=rand_lan_ip(rng)) for i in ids])

    def test_a_long_lived_server_always_answers_from_the_fleet_json_on_disk(self) -> None:
        """ce04ae0: an MCP server started before `fleet bootstrap` kept serving the machine list it had loaded
        at start-up (the default `spark-1..3` template) for the lifetime of the harness. Every tool call and
        resource read reflects the file as it is now; a server given an explicit config never re-reads it."""
        rng = random.Random(0x4E10AD)
        path = self.cfg_dir / "fleet.json"
        self.cfg_dir.mkdir(parents=True)
        first = self._fleet(rng)
        path.write_text(json.dumps(first.to_dict()), encoding="utf-8")
        os.utime(str(path), (1_000_000, 1_000_000))
        managed = RemoteFleetMCPServer()
        pinned = RemoteFleetMCPServer(FleetConfig(machines=list(first.machines)))
        stamp = 1_000_000
        for i in range(40):
            fleet = self._fleet(rng)
            path.write_text(json.dumps(fleet.to_dict()), encoding="utf-8")
            stamp += rng.choice([1, 2, 60, 86400])
            os.utime(str(path), (stamp, stamp))
            want = [m.id for m in fleet.machines]
            with self.case(i=i, want=want):
                listed = payload(managed.call_tool("fleet_list_machines", {"probe": False}))
                self.assertEqual([m["id"] for m in listed["machines"]], want)
                resource = managed.handle_request({"jsonrpc": "2.0", "id": i, "method": "resources/read", "params": {"uri": "fleet://machines"}})
                assert resource is not None
                self.assertEqual([m["id"] for m in json.loads(resource["result"]["contents"][0]["text"])["machines"]], want)
                browse = managed.call_tool("fleet_browse_folders", {"machine": "no-such-" + rand_label(rng)})
                self.assertTrue(browse["isError"])
                for machine_id in want:
                    self.assertIn(machine_id, payload(browse))
                same = payload(pinned.call_tool("fleet_list_machines", {"probe": False}))
                self.assertEqual([m["id"] for m in same["machines"]], [m.id for m in first.machines])


class McpSlurmProperties(HermeticTestCase):
    def test_start_job_on_a_slurm_machine_is_an_error_that_contacts_nobody(self) -> None:
        """a748de1: through MCP, `fleet_start_job` on the cluster login node must come back as a tool error that
        names the scheduler, without a probe or an SSH session; reading files there keeps working."""
        rng = random.Random(0x51A)
        world = FleetWorld(self)
        for i in range(60):
            tags = rng.sample(["hpc", "vpn", "gpu"], rng.randint(0, 2)) + [rng.choice(["", " "]) + rand_case(rng, "slurm")]
            rng.shuffle(tags)
            cluster = MachineConfig(id="hawk", name="Hawk", lan_host="hawk.csam.montclair.edu", user="yud", os="linux", tags=tags)
            home_box = MachineConfig(id="spark01", name="Spark", lan_host=rand_lan_ip(rng), os="linux", tags=["gpu"])
            world.reset([cluster, home_box])
            world.set_machine_up(cluster)
            world.set_machine_up(home_box)
            world.worker_responder = lambda host, req: {"ok": True, "op": req["op"], "path": "/x"}
            server = RemoteFleetMCPServer(world.config)
            server.transport = world.transport
            with self.case(i=i, tags=tags):
                refused = server.call_tool("fleet_start_job", {"machine": "hawk", "command": "python train.py", "cwd": "~/proj"})
                self.assertTrue(refused["isError"])
                self.assertEqual(payload(refused)["error_code"], "scheduler_required")
                self.assertEqual(world.events, [])
                self.assertFalse(server.call_tool("fleet_read_file", {"machine": "hawk", "path": "~/proj/a.txt"})["isError"])
                self.assertFalse(server.call_tool("fleet_start_job", {"machine": "spark01", "command": "python train.py"})["isError"])
                self.assertEqual(len(world.of("ssh")), 2)


class MountAllCommandProperties(HermeticTestCase):
    def test_mount_all_exit_status_and_report_follow_the_summary(self) -> None:
        """ce04ae0 + 90ced36: `fleet mount-all --json` exited 0 even when the mount root could not be created,
        every Windows machine was reported with a "+ Home shortcut" whether or not one exists, and drives that
        failed were not mentioned. The exit status is 1 exactly for a summary-level error; a locked or waiting
        non-interactive run is silent success; the text report mirrors the result."""
        rng = random.Random(0xC11)
        for name in ("install_macos_login_item_app", "uninstall_macos_launch_agent", "stop_mount_watcher", "is_mount_watcher_running", "_trigger_login_app_first_run"):
            self.patch_attr(cli_mod, name, mock.Mock(side_effect=AssertionError(f"{name} must not run in this test")))
        self.patch_attr(cli_mod, "load_fleet_config", lambda include_tailscale=True: (FleetConfig(machines=[]), None))
        for i in range(300):
            kind = rng.choice(["results", "results", "error", "locked", "waiting"])
            summary: Dict[str, Any] = {"base_dir": "/Users/x/RemoteComputers", "results": []}
            failed = [f"{ch}: mount_nfs timed out" for ch in rng.sample("DEFGH", rng.randint(0, 3))]
            home_created = rng.random() < 0.5
            if kind == "results":
                summary["results"] = [
                    {"ok": True, "machine_id": "pc", "mount_point": "/Users/x/RemoteComputers/pc", "drives": ["C:/", "D:/"], "home_created": home_created, "failed_drives": failed},
                    {"ok": True, "machine_id": "spark01", "mount_point": "/Users/x/RemoteComputers/spark01", "sample_entries": ["Home"], "already_mounted": rng.random() < 0.5, "engine": "rclone-serve-nfs-soft"},
                    {"ok": False, "machine_id": "spark03", "offline": True, "error": "Unreachable"},
                    {"ok": False, "machine_id": "spark04", "error": "SSH auth failed"},
                ][: rng.randint(0, 4)]
                summary["sidebar_repaired"] = False
            elif kind == "error":
                summary["error"] = "Cannot access /Volumes/X10 Pro/RemoteComputers: [Errno 13] Permission denied"
            elif kind == "locked":
                summary["skipped_locked"] = True
            else:
                summary["waiting_for_volume"] = "/Volumes/X10 Pro"
            as_json = rng.random() < 0.5
            # Interactive text mode would go on to install the login item; that path is out of scope here.
            from_launchd, from_login_app = rng.choice([(True, False), (False, True)] + ([(False, False)] if as_json else []))
            args = argparse.Namespace(dir=None, json=as_json, from_launchd=from_launchd, from_login_app=from_login_app)
            self.patch_attr(cli_mod, "mount_all_machines", lambda *a, **kw: summary)
            out = io.StringIO()
            with self.case(i=i, kind=kind, as_json=as_json, from_launchd=from_launchd, from_login_app=from_login_app):
                with contextlib.redirect_stdout(out):
                    status = cli_mod.cmd_mount_all(args)
                text = out.getvalue()
                non_interactive = from_launchd or from_login_app
                self.assertEqual(status, 1 if kind == "error" else 0)
                if kind == "locked" or (kind == "waiting" and non_interactive):
                    self.assertEqual(text, "", "a skipped background run must stay silent")
                elif as_json:
                    self.assertEqual(json.loads(text), summary)
                elif kind == "results":
                    pc_reported = any(r["machine_id"] == "pc" for r in summary["results"])
                    self.assertEqual("Home shortcut" in text, pc_reported and home_created)
                    self.assertEqual(text.count("failed drive"), len(failed) if pc_reported else 0)
                elif kind == "error":
                    self.assertIn(summary["error"], text)


if __name__ == "__main__":
    unittest.main()
