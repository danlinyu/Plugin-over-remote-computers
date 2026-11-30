"""Property tests distilled from the bug history of `remote_fleet.transport.FleetTransport`:
endpoint probing (LAN first, Tailscale fallback, DHCP drift), SSH command construction, and remote execution.

Everything is observed at the operating-system boundary simulated by `FleetWorld`: which hosts a TCP
connection was attempted to, and which `ssh` command lines were spawned with which stdin."""

from __future__ import annotations

import base64
import itertools
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import (  # noqa: E402
    FleetWorld,
    HermeticTestCase,
    completed,
    rand_case,
    rand_cgnat_ip,
    rand_label,
    rand_lan_ip,
    rand_word,
)

from remote_fleet.config import MachineConfig, format_wsl_path, is_tailscale_only_host  # noqa: E402
from remote_fleet.transport import EndpointStatus, FleetTransport  # noqa: E402

IDEMPOTENT_OPS = (
    "ping",
    "machine_metrics",
    "browse_folders",
    "list_files",
    "read_file",
    "search_files",
    "list_jobs",
    "job_status",
    "job_logs",
)
MUTATING_OPS = ("write_file", "edit_file", "start_job", "stop_job", "frobnicate")


def decode_powershell(remote_command: str) -> str:
    prefix = "powershell -NoProfile -NonInteractive -EncodedCommand "
    assert remote_command.startswith(prefix), remote_command[:80]
    payload = remote_command[len(prefix) :]
    assert re.match(r"^[A-Za-z0-9+/=]+$", payload), "the Windows command must be one quote-free base64 token"
    return base64.b64decode(payload).decode("utf-16-le")


def ssh_target_host(argv: List[str]) -> str:
    return argv[-2].split("@")[-1]


class EndpointProbeProperties(HermeticTestCase):
    def test_tailscale_only_addresses_are_never_probed_without_local_tailscale(self) -> None:
        """9ae967f: on a Mac without Tailscale every probe still tried the peer's unroutable 100.x / *.ts.net
        address (and reported that address when nothing answered). Without a running local Tailscale such
        candidates are skipped entirely, a reachable LAN host is preferred, an unreachable machine is reported
        by its LAN name, and mDNS `.local` names get a probe long enough for a cold Bonjour lookup."""
        rng = random.Random(0x9AE)
        world = FleetWorld(self)
        for i in range(250):
            world.reset()
            name = "box" + rand_label(rng)
            lan = rng.choice(["", f"{name}.local", rand_lan_ip(rng)])
            ts = rng.choice(["", rand_cgnat_ip(rng), f"{name}.tail{rng.randint(1, 99)}.ts.net", f"{name}.vpn.example.com"])
            machine = MachineConfig(id=name, name=name.upper(), lan_host=lan, tailscale_host=ts, port=rng.choice([22, 2222]))
            prefer_lan = rng.random() < 0.7
            tailscale_running = rng.random() < 0.5
            lan_up, ts_up = rng.random() < 0.5, rng.random() < 0.6
            world.reset([machine], prefer_lan=prefer_lan)
            if tailscale_running:
                world.enable_tailscale()
            if lan and lan_up:
                world.set_up(lan, ip=rand_lan_ip(rng))
            if ts and ts_up:
                world.set_up(ts)
            ts_usable = bool(ts) and ts_up and (tailscale_running or not is_tailscale_only_host(ts))
            lan_usable = bool(lan) and lan_up
            for probe_name in ("resolve_endpoint", "fast_probe_endpoint"):
                del world.events[:]
                transport = FleetTransport(world.config)
                with self.case(i=i, probe=probe_name, machine=machine.to_dict(), prefer_lan=prefer_lan,
                               tailscale_running=tailscale_running, lan_up=lan_up, ts_up=ts_up):
                    ep = getattr(transport, probe_name)(machine)
                    if not tailscale_running:
                        for host in world.connects():
                            self.assertFalse(is_tailscale_only_host(host), f"probed {host} without Tailscale")
                    self.assertEqual(ep.reachable, lan_usable or ts_usable)
                    self.assertEqual(ep.port, machine.port)
                    if ep.reachable:
                        want_lan = lan_usable and (prefer_lan or not ts_usable)
                        self.assertEqual((ep.transport, ep.host), ("lan", lan) if want_lan else ("tailscale", ts))
                    else:
                        self.assertEqual(ep.transport, "unreachable")
                        self.assertEqual(ep.host, lan or ts or machine.id)
                    if probe_name == "resolve_endpoint":
                        for event in world.of("connect"):
                            if str(event[1]).lower().endswith(".local"):
                                self.assertGreaterEqual(event[3], 1.25, "mDNS names need a Bonjour-sized timeout")

    def test_dhcp_drift_falls_back_to_the_mdns_alias_without_retrying_the_dead_address_every_tick(self) -> None:
        """7617c8b + a748de1: the PC's configured LAN IP went stale after a DHCP move. First the machine was
        reported unreachable although `danlin-hud.local` answered; then the watcher burned the dead address'
        full timeout on EVERY 4 s tick. The alias is found, remembered as long as it answers (one connection
        attempt per tick), dropped when it dies, and a Tailscale fallback never shadows the LAN address."""
        rng = random.Random(0x7617C8B)
        world = FleetWorld(self)
        for i in range(60):
            stale_ip, new_ip, ts_ip = rand_lan_ip(rng), rand_lan_ip(rng), rand_cgnat_ip(rng)
            pc = MachineConfig(id="pc", name="Home PC (danlin-hud)", lan_host=stale_ip, tailscale_host=ts_ip, os="windows")
            world.reset([pc])
            world.enable_tailscale()
            transport = world.transport
            with self.case(i=i, stale_ip=stale_ip, new_ip=new_ip, ts_ip=ts_ip):
                world.set_up("danlin-hud.local", ip=new_ip)
                ep = transport.resolve_endpoint(pc, force_refresh=True)
                self.assertEqual((ep.reachable, ep.transport, ep.host), (True, "lan", "danlin-hud.local"))

                first = transport.fast_probe_endpoint(pc)
                self.assertEqual((first.transport, first.host), ("lan", "danlin-hud.local"))
                self.assertIn(stale_ip, world.connects())
                for _tick in range(rng.randint(3, 8)):
                    del world.events[:]
                    again = transport.fast_probe_endpoint(pc)
                    self.assertEqual((again.reachable, again.transport, again.host), (True, "lan", "danlin-hud.local"))
                    self.assertEqual(len(world.connects()), 1, world.connects())
                    self.assertNotIn(stale_ip, world.connects())
                    self.assertNotIn(ts_ip, world.connects())

                # The alias dies and the configured address answers again: full sequence, new favourite.
                world.set_down("danlin-hud.local")
                world.set_up(stale_ip)
                back = transport.fast_probe_endpoint(pc)
                self.assertEqual((back.transport, back.host), ("lan", stale_ip))
                del world.events[:]
                self.assertEqual(transport.fast_probe_endpoint(pc).host, stale_ip)
                self.assertEqual(world.connects(), [stale_ip])

                # Only Tailscale answers, then the LAN returns: the very next probe is LAN again, in one attempt.
                world.set_down(stale_ip)
                world.set_up(ts_ip)
                self.assertEqual(transport.fast_probe_endpoint(pc).transport, "tailscale")
                self.assertEqual(transport.fast_probe_endpoint(pc).transport, "tailscale")
                world.set_up(stale_ip)
                del world.events[:]
                returned = transport.fast_probe_endpoint(pc)
                self.assertEqual((returned.transport, returned.host), ("lan", stale_ip))
                self.assertEqual(world.connects(), [stale_ip])

    def test_cached_endpoints_expire_on_the_same_clock_they_were_stamped_with(self) -> None:
        """a748de1: `fast_probe_endpoint` stamped the endpoint cache with wall-clock time while `resolve_endpoint`
        aged it with the monotonic clock, so such entries never expired and a machine that had moved or died
        kept its old endpoint. A cached endpoint is reused strictly inside the TTL and re-probed after it."""
        rng = random.Random(0xC10C)
        world = FleetWorld(self)
        clock = {"mono": 0.0, "wall": 0.0}
        self.patch_attr(time, "monotonic", lambda: clock["mono"])
        self.patch_attr(time, "time", lambda: clock["wall"])
        for i in range(200):
            ip = rand_lan_ip(rng)
            machine = MachineConfig(id="m" + rand_label(rng), name="M", lan_host=ip)
            world.reset([machine])
            world.set_up(ip)
            transport = world.transport
            ttl = float(transport.endpoint_cache_ttl_sec)
            clock["mono"] = rng.uniform(0.0, 5_000_000.0)
            clock["wall"] = rng.choice([1.7e9, 0.0, clock["mono"] + rng.uniform(-1e6, 1e6)])
            dt = rng.choice([rng.uniform(0.0, ttl * 0.98), rng.uniform(ttl * 1.02, ttl * 4.0)])
            stamp_with = rng.choice(["fast_probe_endpoint", "resolve_endpoint"])
            with self.case(i=i, clock=dict(clock), dt=dt, ttl=ttl, stamp_with=stamp_with):
                self.assertTrue(getattr(transport, stamp_with)(machine).reachable)
                clock["mono"] += dt
                clock["wall"] += dt
                del world.events[:]
                self.assertTrue(transport.resolve_endpoint(machine).reachable)
                if dt < ttl:
                    self.assertEqual(world.connects(), [], "inside the TTL the cached endpoint is reused")
                else:
                    self.assertEqual(world.connects(), [ip], "after the TTL the machine is probed again")

    def test_a_hostname_that_keeps_answering_is_not_resolved_again_until_it_moves_or_ages_out(self) -> None:
        """a748de1: the watcher resolved `spark01.local` over mDNS (A + AAAA) for every machine on every tick.
        While a host answers, probes go straight to the address that answered last; the name is only looked up
        again when that address stops answering or after the address TTL. IP literals are never rewritten."""
        rng = random.Random(0xADD2)
        world = FleetWorld(self)
        clock = {"mono": 1000.0}
        self.patch_attr(time, "monotonic", lambda: clock["mono"])
        for i in range(80):
            host = "spark" + rand_label(rng) + ".local"
            first_ip, second_ip, literal = rand_lan_ip(rng), rand_lan_ip(rng), rand_lan_ip(rng)
            named = MachineConfig(id="n" + rand_label(rng), name="Named", lan_host=rand_case(rng, host))
            numbered = MachineConfig(id="l" + rand_label(rng), name="Literal", lan_host=literal)
            world.reset([named, numbered])
            world.set_up(host, ip=first_ip)
            world.set_up(literal)
            transport = world.transport
            addr_ttl = float(transport.addr_cache_ttl_sec)
            with self.case(i=i, host=named.lan_host, first_ip=first_ip, second_ip=second_ip):
                self.assertTrue(transport.fast_probe_endpoint(named).reachable)
                self.assertEqual([h.lower() for h in world.connects()], [host])
                for _tick in range(rng.randint(2, 10)):
                    clock["mono"] += 4.0
                    del world.events[:]
                    ep = transport.fast_probe_endpoint(named)
                    self.assertEqual((ep.reachable, ep.host), (True, named.lan_host))
                    self.assertEqual(world.connects(), [first_ip], "steady state must not resolve the name")
                    self.assertTrue(transport.fast_probe_endpoint(numbered).reachable)
                    self.assertEqual(world.connects(), [first_ip, literal])

                # DHCP move: the remembered address is dead, the name now answers elsewhere.
                world.set_down(host)
                world.set_up(host, ip=second_ip)
                world.up.discard(first_ip)
                del world.events[:]
                self.assertTrue(transport.fast_probe_endpoint(named).reachable)
                self.assertEqual([h.lower() for h in world.connects()], [first_ip, host])
                del world.events[:]
                self.assertTrue(transport.fast_probe_endpoint(named).reachable)
                self.assertEqual(world.connects(), [second_ip])

                # Old entries age out even while they keep answering.
                clock["mono"] += addr_ttl + 1.0
                del world.events[:]
                self.assertTrue(transport.fast_probe_endpoint(named).reachable)
                self.assertEqual([h.lower() for h in world.connects()], [host])


class SshArgumentProperties(HermeticTestCase):
    def test_ssh_arguments_for_every_machine_shape(self) -> None:
        """6841617 + 8c471a9: Windows OpenSSH hangs on a ControlMaster mux slave's stdin EOF (10 s per call), and
        after a cold boot (ssh-agent not loaded yet) no `-i` was passed unless `ssh_identity_file` was configured,
        so only `C` + `Home` mounted. Windows never multiplexes; a default key in `~/.ssh` is always offered."""
        self.tools["ssh"] = "/fake/bin/ssh"
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir()
        key_names = ("id_ed25519", "id_ecdsa", "id_rsa")
        custom = ssh_dir / "custom key"
        n = 0
        for present in itertools.product((False, True), repeat=3):  # exhaustive over every combination below
            for name, here in zip(key_names, present):
                path = ssh_dir / name
                if here:
                    path.write_text("KEY", encoding="utf-8")
                elif path.exists():
                    path.unlink()
            for os_name, mux, identity, port, user, wrapper in itertools.product(
                ("windows", "linux", "macos", "auto"), (True, False), ("", "~/.ssh/custom key"), (22, 2222), ("", "danli"), (False, True)
            ):
                n += 1
                host = f"host{n}.local"
                machine = MachineConfig(id="m", name="M", lan_host=host, os=os_name, ssh_identity_file=identity, port=port, user=user)
                env = {"REMOTE_FLEET_SSH_BIN": "/opt/wrapper/ssh"} if wrapper else {}
                with self.case(present=present, os=os_name, mux=mux, identity=identity, port=port, user=user, wrapper=wrapper):
                    with mock.patch.dict(os.environ, env):
                        args = FleetTransport(world_config()).build_ssh_args(machine, host, use_control_master=mux)
                    self.assertEqual(args[0], "/opt/wrapper/ssh" if wrapper else "/fake/bin/ssh")
                    self.assertEqual(args[-1], f"{user}@{host}" if user else host)
                    self.assertIn("BatchMode=yes", args)
                    self.assertIn("ServerAliveInterval=5", args)
                    if os_name == "windows":
                        self.assertNotIn("ControlMaster=auto", args)
                    if not wrapper:
                        if os_name != "windows" and mux:
                            self.assertIn("ControlMaster=auto", args)
                        else:
                            self.assertIn("ControlMaster=no", args)
                            self.assertIn("ControlPath=none", args)
                    identities = [args[k + 1] for k, a in enumerate(args[:-1]) if a == "-i"]
                    if identity:
                        self.assertEqual(identities, [str(custom)])
                    elif wrapper or not any(present):
                        self.assertEqual(identities, [])
                    else:
                        first_key = next(name for name, here in zip(key_names, present) if here)
                        self.assertEqual(identities, [str(ssh_dir / first_key)])
                    ports = [args[k + 1] for k, a in enumerate(args[:-1]) if a == "-p"]
                    self.assertEqual(ports, [] if port == 22 else [str(port)])


def world_config() -> Any:
    from remote_fleet.config import FleetConfig

    return FleetConfig(machines=[])


class RemoteExecutionProperties(HermeticTestCase):
    def _lan_ts_machine(self, rng: random.Random, world: FleetWorld, os_name: str = "linux", **extra: Any) -> MachineConfig:
        machine = MachineConfig(
            id="m" + rand_label(rng),
            name="Machine",
            lan_host=rand_lan_ip(rng),
            tailscale_host=rand_cgnat_ip(rng),
            user=rng.choice(["", "danlinyu"]),
            os=os_name,
            **extra,
        )
        world.reset([machine])
        world.set_up(machine.lan_host)
        world.set_up(machine.tailscale_host)
        return machine

    def test_only_idempotent_operations_fail_over_from_lan_to_tailscale(self) -> None:
        """6841617 + ce04ae0: when LAN port 22 answered but SSH failed there was first no Tailscale retry at all,
        then EVERY failed operation was retried, which could execute a write or start a job twice. Read-only
        operations are retried over Tailscale (only if Tailscale is usable); mutating ones run at most once."""
        rng = random.Random(0xCE04AE0)
        world = FleetWorld(self)
        requests: List[Tuple[Dict[str, Any], bool]] = [({"op": op, "path": "x", "job_id": "job-1"}, True) for op in IDEMPOTENT_OPS]
        requests += [({"op": op, "path": "x", "content": "c", "command": "true", "job_id": "job-1"}, False) for op in MUTATING_OPS]
        requests += [({"op": "inspect_project", "path": "~/p", "create_if_missing": False}, True)]
        requests += [({"op": "inspect_project", "path": "~/p"}, True)]
        requests += [({"op": "inspect_project", "path": "~/p", "create_if_missing": True}, False)]
        for req, idempotent in requests:  # exhaustive over the worker operations
            for tailscale_running in (True, False):
                machine = self._lan_ts_machine(rng, world)
                if tailscale_running:
                    world.enable_tailscale()

                def ssh(argv: List[str], kwargs: Dict[str, Any]) -> Any:
                    if ssh_target_host(argv) == machine.lan_host:
                        return completed(argv, 255, "", "kex_exchange_identification: read: Connection reset by peer")
                    return completed(argv, 0, json.dumps({"ok": True, "via": "tailscale"}) + "\n", "")

                world.ssh_hook = ssh
                with self.case(req=req, tailscale_running=tailscale_running):
                    result = world.transport.run_worker_op(machine, dict(req))
                    hosts = [ssh_target_host(e[1]) for e in world.of("ssh")]
                    if idempotent and tailscale_running:
                        self.assertEqual(hosts, [machine.lan_host, machine.tailscale_host])
                        self.assertTrue(result["ok"])
                        self.assertEqual(result["endpoint"]["transport"], "tailscale")
                        self.assertEqual(world.transport.resolve_endpoint(machine).transport, "tailscale")
                    else:
                        self.assertEqual(hosts, [machine.lan_host], "a mutating operation must never run twice")
                        self.assertFalse(result["ok"])
                    if not tailscale_running:
                        self.assertNotIn(machine.tailscale_host, world.connects())

    def test_detached_jobs_are_refused_on_slurm_login_nodes_before_any_contact(self) -> None:
        """a748de1: `start_job` launched detached compute on the cluster's shared LOGIN node. For any machine tagged
        `slurm` it is refused without a single packet; every other operation, and every other machine, still works."""
        rng = random.Random(0x51)
        world = FleetWorld(self)
        other_tags = ("hpc", "vpn", "gpu", "slurm-partition", "not slurm", "slurmctld")
        for i in range(150):
            is_slurm = rng.random() < 0.6
            tags = rng.sample(other_tags, rng.randint(0, 3))
            if is_slurm:
                tags.insert(rng.randint(0, len(tags)), rng.choice(["", " "]) + rand_case(rng, "slurm") + rng.choice(["", " "]))
            machine = self._lan_ts_machine(rng, world, tags=tags)
            world.worker_responder = lambda host, req: {"ok": True, "op": req.get("op")}
            job = {"op": "start_job", "command": "python train.py", "cwd": "~"}
            with self.case(i=i, tags=tags):
                result = world.transport.run_worker_op(machine, dict(job))
                if is_slurm:
                    self.assertFalse(result["ok"])
                    self.assertEqual(result.get("error_code"), "scheduler_required")
                    self.assertEqual(world.events, [], "the login node must not even be probed")
                else:
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(len(world.of("ssh")), 1)
                del world.events[:]
                for op in ("read_file", "list_files", "job_status"):
                    self.assertTrue(world.transport.run_worker_op(machine, {"op": op, "path": "x", "job_id": "j"})["ok"])
                self.assertEqual(len(world.of("ssh")), 3)

    def test_a_failing_or_hanging_ssh_never_raises(self) -> None:
        """a713e10 + ce04ae0: an `ssh` that timed out (or could not be executed) raised `TimeoutExpired`/`OSError`
        straight through the CLI and MCP server. Every remote call returns an error result instead."""
        rng = random.Random(0xA713E10)
        world = FleetWorld(self)
        failures: List[Any] = [
            subprocess.TimeoutExpired(["ssh"], 20),
            FileNotFoundError(2, "No such file or directory: 'ssh'"),
            PermissionError(13, "Permission denied"),
            OSError(24, "Too many open files"),
            completed(["ssh"], 255, "", "Connection closed"),
            completed(["ssh"], 0, "this is not JSON\n", ""),
            completed(["ssh"], 0, "", ""),
            completed(["ssh"], 1, "partial output", ""),
        ]
        for os_name in ("linux", "macos", "windows", "auto"):  # exhaustive: 4 x 8 x 4
            for failure in failures:
                for call in ("ping", "read_file", "start_job", "run_command"):
                    machine = self._lan_ts_machine(rng, world, os_name=os_name)
                    world.ssh_hook = lambda argv, kwargs: failure
                    with self.case(os=os_name, failure=repr(failure), call=call):
                        if call == "run_command":
                            result = world.transport.run_command(machine, "make test", cwd="~/proj", timeout_sec=5)
                            if not isinstance(failure, subprocess.CompletedProcess):
                                self.assertEqual(result["exit_code"], -1)
                                self.assertTrue(result["stderr"])
                            self.assertEqual(result["ok"], isinstance(failure, subprocess.CompletedProcess) and failure.returncode == 0)
                        else:
                            result = world.transport.run_worker_op(machine, {"op": call, "path": "a.txt", "command": "x"}, timeout_sec=5)
                            self.assertFalse(result["ok"])
                            self.assertTrue(result["error"])
                        self.assertEqual(result["endpoint"]["machine_id"], machine.id)
                        self.assertGreaterEqual(len(world.of("ssh")), 1)

    def test_windows_commands_are_quote_free_watchdog_guarded_and_never_wait_for_stdin_eof(self) -> None:
        """64863da + 6841617 + ce04ae0: Windows remote commands were mangled by cmd.exe quoting, the worker waited
        for a stdin EOF that Win32-OpenSSH never delivers, `ping` spun up every parked HDD (`Test-Path`), a failed
        `cd` still ran the command, and hung PowerShell children lived forever. Every Windows command is one
        base64 token whose script reads ONE line, self-destructs after timeout+5 s, and stops after a failed cd."""
        rng = random.Random(0x64863DA)
        world = FleetWorld(self)
        tricky = ("it's", 'say "hi"', "a b", "C:\\Program Files\\App", "$HOME", "x;y", "100%", "ünï", "a'b'c")
        for i in range(120):
            machine = self._lan_ts_machine(rng, world, os_name="windows")
            world.worker_responder = lambda host, req: {"ok": True}
            timeout = rng.randint(1, 600)
            watchdog_ms = max(5, timeout + 5) * 1000
            with self.case(i=i, timeout=timeout, call="ping"):
                world.transport.run_worker_op(machine, {"op": "ping"}, timeout_sec=timeout)
                _kind, argv, sent_input, stdin = world.of("ssh")[-1]
                script = decode_powershell(argv[-1])
                self.assertIn("DriveInfo", script)
                for banned in ("ReadToEnd", "Test-Path", "IsReady", "Get-PSDrive", "ReadLine"):
                    self.assertNotIn(banned, script)
                self.assertIs(stdin, subprocess.DEVNULL)
                self.assertIsNone(sent_input)
                self.assertIn(f".AddArgument({watchdog_ms})", script)
                self.assertIn("ControlMaster=no", argv)

            req = {"op": "read_file", "path": rng.choice(tricky) + ".txt", "base_dir": "C:/Users/" + rng.choice(tricky)}
            with self.case(i=i, timeout=timeout, call="worker", req=req):
                world.transport.run_worker_op(machine, dict(req), timeout_sec=timeout)
                _kind, argv, sent_input, _stdin = world.of("ssh")[-1]
                script = decode_powershell(argv[-1])
                self.assertIn("[Console]::In.ReadLine()", script)
                self.assertNotIn("ReadToEnd", script)
                self.assertIn("WindowsApps", script, "the Microsoft Store python stub must be skipped")
                self.assertIn(f".AddArgument({watchdog_ms})", script)
                self.assertTrue(sent_input.endswith("\n") and sent_input.count("\n") == 1, "one line, newline-terminated")
                self.assertEqual(json.loads(sent_input)["req"], req)

            cwd = rng.choice(["", "~", "~/" + rng.choice(tricky), "~\\" + rng.choice(tricky), "D:\\" + rng.choice(tricky), "C:/" + rng.choice(tricky)])
            env = {rng.choice(["GOOD", "_ok1", "PATH_X"]): rng.choice(tricky), rng.choice(["BAD-KEY", "1BAD", "A B", "X;calc", ""]): "evil"}
            command = rng.choice(["python train.py", "git status", "Write-Output 'done'"])
            with self.case(i=i, timeout=timeout, call="run_command", cwd=cwd, env=env):
                world.transport.run_command(machine, command, cwd=cwd, timeout_sec=timeout, env=env)
                _kind, argv, _sent, stdin = world.of("ssh")[-1]
                self.assertIs(stdin, subprocess.DEVNULL)
                lines = decode_powershell(argv[-1]).split("\n")
                if cwd in ("", "~"):
                    cd_line = "Set-Location -LiteralPath $HOME"
                elif cwd[:2] in ("~/", "~\\"):
                    cd_line = "Set-Location -LiteralPath (Join-Path $HOME '" + cwd[2:].replace("'", "''") + "')"
                else:
                    cd_line = "Set-Location -LiteralPath '" + cwd.replace("'", "''") + "'"
                self.assertIn(cd_line, lines)
                cd_at, cmd_at = lines.index(cd_line), lines.index(command)
                self.assertTrue(lines[cd_at + 1].startswith("if (-not $?) {") and "exit 1" in lines[cd_at + 1])
                self.assertLess(cd_at + 1, cmd_at, "the command must come after the failed-cd guard")
                self.assertEqual(lines[-1], "exit $__rc")
                self.assertIn(f".AddArgument({watchdog_ms})", lines[0])
                for key, value in env.items():
                    assignment = f"$env:{key} = '" + value.replace("'", "''") + "'"
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                        self.assertIn(assignment, lines)
                    else:
                        self.assertFalse(any("evil" in line for line in lines), "an invalid variable name was exported")

    def test_posix_commands_carry_a_remote_watchdog_and_survive_any_working_directory(self) -> None:
        """ce04ae0: remote POSIX commands had no watchdog (they outlived the local timeout forever) and `ssh`
        inherited the caller's stdin. The command line embeds `timeout -k 5 <t+5>`, and the working directory and
        environment reach the remote shell as exactly the strings that were asked for."""
        rng = random.Random(0xC0FFEE)
        world = FleetWorld(self)
        alphabet = "ab c'\"$`;&|()<>*?!#~\\é-_/."
        for i in range(250):
            machine = self._lan_ts_machine(rng, world, os_name=rng.choice(["linux", "macos"]))
            timeout = rng.randint(1, 900)
            cwd = rng.choice(["", "~", "~/" + rand_word(rng, 1, 12, alphabet), "/" + rand_word(rng, 1, 12, alphabet), rand_word(rng, 1, 8, alphabet)])
            good_key, bad_key = rng.choice(["CUDA_VISIBLE_DEVICES", "_x", "A1"]), rng.choice(["BAD-KEY", "1X", "A B", "X;rm"])
            env = {good_key: rand_word(rng, 0, 10, alphabet), bad_key: "evil"}
            world.ssh_hook = lambda argv, kwargs: completed(argv, 0, "out", "")
            with self.case(i=i, timeout=timeout, cwd=cwd, env=env):
                result = world.transport.run_command(machine, "make test", cwd=cwd, timeout_sec=timeout, env=env)
                self.assertTrue(result["ok"])
                _kind, argv, _sent, stdin = world.of("ssh")[-1]
                self.assertIs(stdin, subprocess.DEVNULL)
                remote = argv[-1]
                self.assertIn(f"timeout -k 5 {max(5, timeout + 5)} ", remote)
                outer = shlex.split(remote)
                inner = outer[outer.index("-c") + 1]
                self.assertTrue(inner.endswith(";"))
                tokens = shlex.split(inner[:-1])
                self.assertEqual(tokens[tokens.index("cd") + 1], cwd if cwd not in ("", "~") else "~")
                self.assertIn(f"{good_key}={env[good_key]};", tokens)
                self.assertFalse(any("evil" in tok for tok in tokens), "an invalid variable name was exported")
                self.assertEqual(tokens[-3:], ["make", "test;", "}"])

    def test_wsl_paths_run_inside_the_distro_and_default_never_gets_a_distro_flag(self) -> None:
        """acd21c9 + bc79ee8: work under `wsl://<distro>/...` (or a drive letter mapped to WSL) must execute inside
        that distro, and the pseudo-distro `default` was passed as `-d 'default'`, which is not a distro at all."""
        rng = random.Random(0xBC79EE8)
        world = FleetWorld(self)
        for i in range(150):
            distro = rng.choice(["Ubuntu", "Ubuntu-24.04", "Debian", "O'Brien", "My Distro", rand_case(rng, "default")])
            linux_path = "/" + "/".join(rand_word(rng) for _ in range(rng.randint(1, 3)))
            via_drive = rng.random() < 0.3 and distro.lower() != "default"
            machine = self._lan_ts_machine(rng, world, os_name="windows", wsl_drives={"Y": distro} if via_drive else {})
            cwd = ("Y:" + linux_path) if via_drive else format_wsl_path(distro, linux_path)
            world.worker_responder = lambda host, req: {"ok": True, "root": req.get("base_dir"), "items": []}
            timeout = rng.randint(1, 300)
            with self.case(i=i, distro=distro, cwd=cwd):
                result = world.transport.run_command(machine, "nvidia-smi", cwd=cwd, timeout_sec=timeout)
                self.assertEqual((result["cwd"], result["wsl_distro"]), (format_wsl_path(distro, linux_path), distro))
                script = decode_powershell(world.of("ssh")[-1][1][-1])
                launcher = next(line for line in script.split("\n") if "wsl.exe" in line)
                if distro.lower() == "default":
                    self.assertIn("wsl.exe' -e /bin/sh -c ", launcher)
                else:
                    self.assertIn("wsl.exe' -d '" + distro.replace("'", "''") + "' -e /bin/sh -c ", launcher)
                encoded = re.search(r"printf %s ([A-Za-z0-9+/=]+) \| base64 -d", launcher)
                assert encoded is not None, launcher
                posix_script = base64.b64decode(encoded.group(1)).decode("utf-8")
                self.assertIn(f"timeout -k 5 {max(5, timeout + 5)} ", posix_script)
                self.assertIn(f"cd {shlex.quote(linux_path)} && ", posix_script)

                listing = world.transport.run_worker_op(machine, {"op": "list_files", "base_dir": cwd, "path": ""})
                sent = json.loads(world.of("ssh")[-1][2])["req"]
                self.assertEqual(sent["base_dir"], linux_path, "the worker inside WSL must see a plain Linux path")
                self.assertEqual((listing["root"], listing["wsl_distro"]), (format_wsl_path(distro, linux_path), distro))


if __name__ == "__main__":
    unittest.main()
