"""Invariants of endpoint probing, the Slurm guard and the Tailscale CLI guard.

`FleetTransport._tcp_probe` is replaced by an oracle (a set of answering hosts), so no packet is ever sent.
The prober's only memory between calls is `_last_good_candidate` (plus the hostname->address cache, which the
oracle leaves empty), so exploring every (memory state, answering subset) pair until no new memory state
appears covers probe sequences of ANY length.

Underscore-prefixed `remote_fleet` names used:
`transport.FleetTransport._tcp_probe`, `._tcp_probe_sticky`, `._addr_cache`, `._last_good_candidate`,
`._exec_worker_on_endpoint`, `transport._run_local_worker`, `transport._PROBE_THREAD_STATE`,
`config._TAILSCALE_CLI_STATE`, `config._TAILSCALE_RUNNING_CACHE`, `config._is_macos_tailscale_daemon_active`.
"""

from __future__ import annotations

from contextlib import ExitStack
import itertools
import json
import os
from pathlib import Path
import subprocess as sp
import tempfile
import time
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple
import unittest
from unittest.mock import patch

from remote_fleet import config as cfg_mod
from remote_fleet import transport as tr_mod
from remote_fleet.config import FleetConfig, MachineConfig, is_tailscale_only_host
from remote_fleet.transport import EndpointStatus, FleetTransport


def _candidates(m: MachineConfig, prefer_lan: bool) -> List[Tuple[str, str]]:
    """The documented candidate order (independent re-statement of the spec, not a copy of the code)."""
    lan = [("lan", m.lan_host)] if m.lan_host else []
    if m.lan_host and all(p.isdigit() for p in m.lan_host.split(".")) and m.id == "pc":
        lan += [("lan", "danlin-hud"), ("lan", "danlin-hud.local")]
    ts = [("tailscale", m.tailscale_host)] if m.tailscale_host else []
    if m.lan_host and m.lan_host == m.tailscale_host:  # one address: it is listed once, under the preferred kind
        return lan if prefer_lan else ts
    return lan + ts if prefer_lan else ts + lan


SHAPES = {
    "windows pc: stale-prone LAN IP + mDNS aliases + Tailscale IP": MachineConfig(
        id="pc", name="Home PC", lan_host="192.168.68.70", tailscale_host="100.93.148.108", os="windows"),
    "spark: .local name + MagicDNS name": MachineConfig(
        id="spark01", name="Spark 01", lan_host="spark01.local", tailscale_host="spark01.tail1234.ts.net"),
    "LAN only": MachineConfig(id="nas", name="NAS", lan_host="nas.local"),
    "Tailscale only": MachineConfig(id="far", name="Far", tailscale_host="100.100.1.2"),
    "same host for both": MachineConfig(id="one", name="One", lan_host="one.example.edu", tailscale_host="one.example.edu"),
    "Tailscale address configured as the LAN host": MachineConfig(id="odd", name="Odd", lan_host="100.70.1.1", tailscale_host="odd.example.edu"),
}


class FastProbeEndpointTests(unittest.TestCase):
    def _explore(self, m: MachineConfig, prefer_lan: bool, ts_running: bool) -> int:
        cands = _candidates(m, prefer_lan)
        hosts = [h for _t, h in cands]
        usable = [c for c in cands if ts_running or not is_tailscale_only_host(c[1])]
        tr = FleetTransport(FleetConfig(machines=[m], prefer_lan=prefer_lan))
        answering: Set[str] = set()
        probed: List[str] = []

        def oracle(host: str, port: int, timeout_s: float) -> Tuple[bool, Optional[float], str]:
            probed.append(host)
            return (True, 1.0, "") if host in answering else (False, None, "timed out")

        checked = 0
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"REMOTE_FLEET_SELF": "sim-mac"}))
            os.environ.pop("REMOTE_FLEET_SKIP_TCP_PROBE", None)
            stack.enter_context(patch("remote_fleet.transport.is_local_tailscale_running", new=lambda *a, **k: ts_running))
            stack.enter_context(patch.object(tr, "_tcp_probe", new=oracle))
            stack.enter_context(patch("socket.create_connection", side_effect=AssertionError("unmocked socket")))
            seen: Set[Optional[Tuple[str, str]]] = {None}
            todo: List[Optional[Tuple[str, str]]] = [None]
            # also start from every memory a previous configuration could have left behind
            for c in cands + [("lan", "gone.local"), ("tailscale", "100.64.9.9")]:
                seen.add(c)
                todo.append(c)
            while todo:
                memory = todo.pop()
                for n in range(len(hosts) + 1):
                    for subset in itertools.combinations(hosts, n):
                        answering.clear()
                        answering.update(subset)
                        del probed[:]
                        tr._last_good_candidate.clear()
                        if memory is not None:
                            tr._last_good_candidate[m.id] = memory
                        ep = tr.fast_probe_endpoint(m, lan_timeout=0.3, ts_timeout=0.3)
                        checked += 1
                        ctx = (m.id, prefer_lan, ts_running, memory, subset)
                        live = [c for c in usable if c[1] in answering]
                        # reachable iff some usable candidate answers - whatever was remembered
                        self.assertEqual(ep.reachable, bool(live), ctx)
                        if not live:
                            self.assertEqual(ep.transport, "unreachable", ctx)
                            self.assertTrue(ep.error, ctx)
                        else:
                            self.assertIn((ep.transport, ep.host), live, ctx)
                            self.assertEqual((ep.port, ep.error), (m.port, ""), ctx)
                            if prefer_lan and any(t == "lan" for t, _h in live):
                                self.assertEqual(ep.transport, "lan", ctx)  # any answering LAN candidate beats Tailscale
                        # a Tailscale-only address is never even probed while Tailscale is not running
                        if not ts_running:
                            self.assertEqual([h for h in probed if is_tailscale_only_host(h)], [], ctx)
                        self.assertLessEqual(set(probed), set(hosts), ctx)
                        after = tr._last_good_candidate.get(m.id)
                        if after is not None and after[0] == "lan" and usable:  # (only a LAN memory is ever a shortcut)
                            self.assertIn(after, cands, ctx)
                        if ep.reachable and (ep.transport, ep.host) != memory:
                            self.assertEqual(after, (ep.transport, ep.host), ctx)
                        if after not in seen:
                            seen.add(after)
                            todo.append(after)
        return checked

    def test_all_answering_subsets_from_every_memory_state(self) -> None:
        """Exhaustive: 6 machine shapes x prefer_lan x Tailscale running x every remembered candidate
        (including stale ones) x every subset of answering candidates, closed under the prober's memory."""
        total = 0
        for label, m in SHAPES.items():
            for prefer_lan in (True, False):
                for ts_running in (True, False):
                    with self.subTest(shape=label, prefer_lan=prefer_lan, ts_running=ts_running):
                        total += self._explore(m, prefer_lan, ts_running)
        # per shape and setting: (1 empty + every candidate + 2 stale memories) x 2^candidates probes
        self.assertEqual(total, 4 * (7 * 16 + 5 * 4 + 4 * 2 + 4 * 2 + 4 * 2 + 5 * 4))

    def test_steady_state_costs_one_probe_and_a_dead_shortcut_costs_no_reachability(self) -> None:
        m = SHAPES["windows pc: stale-prone LAN IP + mDNS aliases + Tailscale IP"]
        tr = FleetTransport(FleetConfig(machines=[m]))
        answering = {"danlin-hud.local"}
        probed: List[str] = []

        def oracle(host: str, port: int, timeout_s: float) -> Tuple[bool, Optional[float], str]:
            probed.append(host)
            return (host in answering), 1.0, "timed out"

        with patch.dict(os.environ, {"REMOTE_FLEET_SELF": "sim-mac"}), \
                patch("remote_fleet.transport.is_local_tailscale_running", new=lambda *a, **k: True), \
                patch.object(tr, "_tcp_probe", new=oracle):
            self.assertEqual(tr.fast_probe_endpoint(m).host, "danlin-hud.local")
            del probed[:]
            for _ in range(10):
                self.assertEqual(tr.fast_probe_endpoint(m).host, "danlin-hud.local")
            self.assertEqual(probed, ["danlin-hud.local"] * 10)
            answering.clear()
            answering.add("192.168.68.70")  # the alias dies, the primary is back
            self.assertEqual(tr.fast_probe_endpoint(m).host, "192.168.68.70")
            answering.clear()
            self.assertFalse(tr.fast_probe_endpoint(m).reachable)
            self.assertIn(tr._last_good_candidate.get("pc"), (None, ("lan", "192.168.68.70")))
            self.assertFalse(tr.fast_probe_endpoint(m).reachable, "a remembered candidate must not fake reachability")


class StickyProbeTests(unittest.TestCase):
    def test_every_cache_state_against_every_answer_pattern(self) -> None:
        """Exhaustive: {no entry, fresh, expired} x cached address answers? x hostname answers? x
        {no peer address, same address, moved address} = 36 cases."""
        host, port, old_ip, new_ip = "Spark01.local", 22, "192.168.68.67", "192.168.68.99"
        for cache_state, addr_ok, name_ok, peer in itertools.product(
            ("none", "fresh", "expired"), (False, True), (False, True), (None, old_ip, new_ip)
        ):
            with self.subTest(cache=cache_state, addr_ok=addr_ok, name_ok=name_ok, peer=peer):
                tr = FleetTransport(FleetConfig(machines=[]))
                key = (host.lower(), port)
                stamp = time.monotonic() - (1.0 if cache_state == "fresh" else tr.addr_cache_ttl_sec + 1.0)
                if cache_state != "none":
                    tr._addr_cache[key] = (stamp, old_ip)
                probed: List[str] = []

                def oracle(h: str, p: int, timeout_s: float) -> Tuple[bool, Optional[float], str]:
                    probed.append(h)
                    if h == host:
                        if name_ok and peer is not None:
                            tr_mod._PROBE_THREAD_STATE.peer_ip = peer
                        return name_ok, 2.0, "" if name_ok else "timed out"
                    return addr_ok, 1.0, "" if addr_ok else "refused"

                with patch.object(tr, "_tcp_probe", new=oracle):
                    ok, _lat, _err = tr._tcp_probe_sticky(host, port, 0.75)
                shortcut = cache_state == "fresh" and addr_ok
                # never "reachable" unless the remembered address or the name itself answered
                self.assertEqual(ok, shortcut or name_ok)
                if shortcut:
                    self.assertEqual(probed, [old_ip], "steady state must not resolve the name again")
                    self.assertEqual(tr._addr_cache[key], (stamp, old_ip), "a hit must not extend the entry's life")
                else:
                    self.assertEqual(probed, ([old_ip] if cache_state == "fresh" else []) + [host])
                    if name_ok and peer is not None:
                        self.assertEqual(tr._addr_cache[key][1], peer)
                        self.assertGreater(tr._addr_cache[key][0], stamp)
                    else:
                        self.assertNotIn(key, tr._addr_cache, "a dead or expired entry must be dropped")

    def test_ip_literals_bypass_the_cache(self) -> None:
        tr = FleetTransport(FleetConfig(machines=[]))
        probed: List[str] = []
        with patch.object(tr, "_tcp_probe", new=lambda h, p, t: (probed.append(h) or True, 1.0, "")):
            for literal in ("192.168.68.70", "100.93.148.108", "fe80::1%en0", "::1"):
                self.assertTrue(tr._tcp_probe_sticky(literal, 22, 0.5)[0])
        self.assertEqual(probed, ["192.168.68.70", "100.93.148.108", "fe80::1%en0", "::1"])
        self.assertEqual(tr._addr_cache, {})


class SlurmStartJobGuardTests(unittest.TestCase):
    EXTRAS: Dict[str, Any] = {
        "command": "python train.py", "cwd": "wsl://Ubuntu/home/u", "job_id": "wsl__Ubuntu__job-1-abc",
        "wsl_distro": "Ubuntu", "base_dir": "Y:/proj", "path": "\\\\wsl.localhost\\Ubuntu\\home\\u",
        "env": {"A": "1"}, "detach": True, "timeout_sec": 5,
    }
    OTHER_OPS = ["ping", "browse_folders", "inspect_project", "list_files", "read_file", "write_file", "edit_file",
                 "search_files", "machine_metrics", "job_status", "job_logs", "stop_job", "list_jobs",
                 "START_JOB", "start_job ", " start_job", "startjob", "start-job", "", None]

    def test_start_job_never_reaches_a_slurm_host_for_any_request_shape(self) -> None:
        """Exhaustive: all 512 subsets of 9 extra request keys x 5 tag spellings x 3 OS values (7,680 requests),
        plus the full request when the Slurm machine is this very computer (local execution path)."""
        keys = list(self.EXTRAS)
        boom = AssertionError("start_job reached the cluster login node")
        count = 0
        for tags in (["slurm"], ["Slurm"], [" SLURM\n"], ["hpc", "slurm", "vpn"], ["gpu", "slurm-x", "sLuRm"]):
            for os_name in ("linux", "windows", "auto"):
                m = MachineConfig(id="hawk", name="Hawk", lan_host="hawk.example.edu", os=os_name, tags=tags,
                                  wsl_drives={"Y": "Ubuntu"})
                tr = FleetTransport(FleetConfig(machines=[m]))
                for self_id in ("sim-mac", "hawk"):
                    with patch.dict(os.environ, {"REMOTE_FLEET_SELF": self_id}), \
                            patch.object(tr, "resolve_endpoint", side_effect=boom), \
                            patch.object(tr, "_exec_worker_on_endpoint", side_effect=boom), \
                            patch.object(tr, "_tcp_probe", side_effect=boom), \
                            patch("remote_fleet.transport._run_local_worker", side_effect=boom), \
                            patch("remote_fleet.transport.subprocess.run", side_effect=boom):
                        for n in range(len(keys) + 1):
                            for subset in (itertools.combinations(keys, n) if self_id == "sim-mac" else [tuple(keys)]):
                                req = {"op": "start_job", **{k: self.EXTRAS[k] for k in subset}}
                                res = tr.run_worker_op(m, req)
                                self.assertEqual((res["ok"], res["error_code"]), (False, "scheduler_required"))
                                self.assertNotIn("endpoint", res)
                                count += 1
        self.assertEqual(count, 5 * 3 * (512 + len(keys) + 1))

    def test_every_other_op_and_every_other_machine_is_unaffected(self) -> None:
        slurm = MachineConfig(id="hawk", name="Hawk", lan_host="hawk.example.edu", tags=["hpc", "slurm", "vpn"])
        plain = [MachineConfig(id="spark01", name="Spark", lan_host="spark01.local", tags=t)
                 for t in ([], ["hpc"], ["vpn"], ["slurmx"], ["gpu", "linux"])]
        for m in [slurm] + plain:
            tr = FleetTransport(FleetConfig(machines=[m]))
            ep = EndpointStatus(m.id, "lan", m.lan_host, 22, True, 1.0)
            ops = self.OTHER_OPS + ([] if m is slurm else ["start_job"])
            for op in ops:
                req = {"op": op, "path": "x.txt", "command": "true"}
                sent: List[Any] = []

                def fake_exec(machine: MachineConfig, endpoint: EndpointStatus, request: Dict[str, Any], timeout_sec: int) -> Dict[str, Any]:
                    sent.append((machine.id, endpoint.host, request, timeout_sec))
                    return {"ok": True, "echo": request.get("op")}

                with patch.object(tr, "resolve_endpoint", return_value=ep), \
                        patch.object(tr, "_exec_worker_on_endpoint", side_effect=fake_exec):
                    res = tr.run_worker_op(m, req, timeout_sec=17)
                self.assertEqual(res, {"ok": True, "echo": op}, (m.id, m.tags, op))
                self.assertEqual(sent, [(m.id, m.lan_host, req, 17)])
                self.assertIs(sent[0][2], req, "the request must be passed through untouched")


class TailscaleCliGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg_mod._TAILSCALE_CLI_STATE["crash_until"] = 0.0
        cfg_mod._TAILSCALE_RUNNING_CACHE.update(ts=0.0, val=False)

    tearDown = setUp

    def test_never_returns_a_symlink_into_an_app_bundle(self) -> None:
        """Exhaustive: 8 kinds of `tailscale` found on PATH x app installed? x app running? (32 layouts)."""
        hidden = {"/usr/local/bin/tailscale", "/opt/homebrew/bin/tailscale", r"C:\Program Files\Tailscale\tailscale.exe",
                  "/Applications/Tailscale.app/Contents/MacOS/Tailscale"}
        real_exists = os.path.exists
        kinds = ("none", "standalone", "link->standalone", "link->app", "link->link->app", "wrapper", "link->wrapper", "dangling")
        for kind, installed, running in itertools.product(kinds, (True, False), (True, False)):
            with self.subTest(kind=kind, installed=installed, running=running), tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw).resolve()
                app_bin = tmp / "Tailscale.app" / "Contents" / "MacOS" / "Tailscale"
                app_bin.parent.mkdir(parents=True)
                if installed or kind in ("link->app", "link->link->app"):
                    app_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                bin_dir = tmp / "bin"
                bin_dir.mkdir()
                standalone = tmp / "homebrew" / "tailscale"
                standalone.parent.mkdir()
                standalone.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                wrapper = tmp / "wrapper.sh"
                wrapper.write_text(f'#!/bin/sh\nexec "{app_bin}" "$@"\n', encoding="utf-8")
                found: Optional[Path] = bin_dir / "tailscale"
                if kind == "none":
                    found = None
                elif kind == "standalone":
                    found = standalone
                elif kind == "link->standalone":
                    os.symlink(str(standalone), str(found))
                elif kind == "link->app":
                    os.symlink(str(app_bin), str(found))
                elif kind == "link->link->app":
                    os.symlink(str(app_bin), str(bin_dir / "ts2"))
                    os.symlink(str(bin_dir / "ts2"), str(found))
                elif kind == "wrapper":
                    found = wrapper
                elif kind == "link->wrapper":
                    os.symlink(str(wrapper), str(found))
                else:
                    os.symlink(str(tmp / "missing"), str(found))
                env = {k: v for k, v in os.environ.items() if k != "REMOTE_FLEET_TAILSCALE_BIN"}
                with patch.dict(os.environ, env, clear=True), \
                        patch("remote_fleet.config.shutil.which", new=lambda name: str(found) if found else None), \
                        patch("remote_fleet.config.MACOS_TAILSCALE_APP_BIN", str(app_bin)), \
                        patch("remote_fleet.config._is_macos_tailscale_daemon_active", new=lambda: running), \
                        patch("remote_fleet.config.os.path.exists", new=lambda p: False if p in hidden else real_exists(p)), \
                        patch("remote_fleet.config.subprocess.run", side_effect=AssertionError("executed something")):
                    got = cfg_mod.find_tailscale_binary()
                if got is not None:
                    real = os.path.realpath(got)
                    in_bundle = ".app/Contents/MacOS/" in real
                    self.assertTrue(real_exists(got))
                    self.assertFalse(os.path.islink(got) and in_bundle, f"symlink into the app bundle returned: {got}")
                    if in_bundle:
                        self.assertTrue(running, "the app binary must not be exec'd while the app is not running")
                        self.assertEqual(got, real)
                if kind in ("standalone", "link->standalone"):
                    self.assertEqual(got, str(found))
                elif kind in ("link->app", "link->link->app"):
                    self.assertEqual(got, str(app_bin) if running else None)
                elif kind in ("wrapper", "link->wrapper", "none", "dangling"):
                    self.assertEqual(got, str(app_bin) if (installed and running) else None)

    def test_a_crashing_cli_is_never_run_again_inside_the_backoff_window(self) -> None:
        """Exhaustive: all 625 sequences of 4 outcomes from {Running, exit 1, SIGTRAP, SIGSEGV, timeout},
        each driven by 12 calls spread over ~35 simulated minutes."""
        outcomes = ("running", 1, -5, -11, "timeout")
        gaps = (1.0, 30.0, 400.0, 600.0, 2.0, 899.0)
        clock = [0.0]
        real_monotonic = time.monotonic
        for seq in itertools.product(outcomes, repeat=4):
            cfg_mod._TAILSCALE_CLI_STATE["crash_until"] = 0.0
            clock[0] = 5000.0
            runs: List[Tuple[float, Any]] = []

            def fake_run(cmd: List[str], **kw: Any) -> "sp.CompletedProcess[str]":
                outcome = seq[len(runs) % len(seq)]
                runs.append((clock[0], outcome))
                if outcome == "timeout":
                    raise sp.TimeoutExpired(cmd, 1.5)
                if outcome == "running":
                    return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"BackendState": "Running"}), stderr="")
                return sp.CompletedProcess(cmd, outcome, stdout="", stderr="Fatal error")

            env = {k: v for k, v in os.environ.items() if k != "REMOTE_FLEET_TAILSCALE_BIN"}
            with patch.dict(os.environ, env, clear=True), \
                    patch("remote_fleet.config.find_tailscale_binary", new=lambda: "/fake/tailscale"), \
                    patch("remote_fleet.config.subprocess.run", new=fake_run), \
                    patch("remote_fleet.config.time.monotonic", new=lambda: clock[0]):
                for i in range(12):
                    before = len(runs)
                    crash_times = [t for t, o in runs if isinstance(o, int) and o < 0]
                    inside = bool(crash_times) and clock[0] < crash_times[-1] + cfg_mod.TAILSCALE_CRASH_BACKOFF_SEC
                    state = cfg_mod.is_local_tailscale_running(max_cache_age_sec=0)
                    nodes = cfg_mod.query_tailscale_nodes()
                    new = runs[before:]
                    if inside:
                        self.assertEqual(new, [], (seq, i))
                        self.assertEqual((state, nodes), (False, []), (seq, i))
                    else:
                        self.assertGreaterEqual(len(new), 1, (seq, i))  # the breaker closes again afterwards
                    clock[0] += gaps[i % len(gaps)]
            self.assertIs(time.monotonic, real_monotonic)
            # the one property, stated directly on the log of real executions
            for idx, (t_crash, outcome) in enumerate(runs):
                if isinstance(outcome, int) and outcome < 0:
                    later = [t for t, _o in runs[idx + 1:]]
                    self.assertTrue(all(t >= t_crash + cfg_mod.TAILSCALE_CRASH_BACKOFF_SEC for t in later), (seq, runs))


if __name__ == "__main__":
    unittest.main()
