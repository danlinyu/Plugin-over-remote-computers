"""Regression tests for the background-load incidents found on the Mac Mini on 2026-11-30:

- the Tailscale CLI crashing on every call because it was exec'd through a symlink into `Tailscale.app`;
- `is_self_machine` spawning `scutil` and doing forward + reverse DNS for every machine on every watcher tick;
- `.local` names being re-resolved over mDNS on every tick;
- the on-disk NFS handle cache growing without bound;
- VPN-gated cluster login nodes (`hawk`): gentle auto-connect that costs nothing while the VPN is down.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess as sp
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from remote_fleet import config as cfg_mod
from remote_fleet.config import FleetConfig, MachineConfig
from remote_fleet.transport import (
    EndpointStatus,
    FleetTransport,
    route_interface_for_host,
    route_uses_vpn_tunnel,
)


class _EnvGuard:
    """Temporarily set/unset environment variables."""

    def __init__(self, **values: str | None) -> None:
        self._values = values
        self._old: dict[str, str | None] = {}

    def __enter__(self) -> "_EnvGuard":
        for key, val in self._values.items():
            self._old[key] = os.environ.get(key)
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        return self

    def __exit__(self, *exc: object) -> None:
        for key, val in self._old.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


class TailscaleCliGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg_mod._TAILSCALE_CLI_STATE["crash_until"] = 0.0
        cfg_mod._TAILSCALE_RUNNING_CACHE.update(ts=0.0, val=False)

    tearDown = setUp

    def test_symlink_into_app_bundle_is_never_executed_directly(self) -> None:
        """`~/.local/bin/tailscale -> Tailscale.app/Contents/MacOS/Tailscale` aborts with
        `The current bundleIdentifier is unknown to the registry` on EVERY call, so the real path must be used."""
        with tempfile.TemporaryDirectory() as tmp, _EnvGuard(REMOTE_FLEET_TAILSCALE_BIN=None):
            tmp_path = Path(tmp)
            app_bin = tmp_path / "Tailscale.app" / "Contents" / "MacOS" / "Tailscale"
            app_bin.parent.mkdir(parents=True)
            app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            link = tmp_path / "bin" / "tailscale"
            link.parent.mkdir()
            link.symlink_to(app_bin)

            self.assertEqual(cfg_mod._macos_tailscale_app_binary_for(str(link)), os.path.realpath(str(app_bin)))

            with (
                patch("remote_fleet.config.shutil.which", return_value=str(link)),
                patch("remote_fleet.config._is_macos_tailscale_daemon_active", return_value=True),
            ):
                found = cfg_mod.find_tailscale_binary()
            self.assertEqual(found, os.path.realpath(str(app_bin)))
            self.assertFalse(os.path.islink(str(found)))

            # ...and the app binary is still withheld while Tailscale is not running at all
            with (
                patch("remote_fleet.config.shutil.which", return_value=str(link)),
                patch("remote_fleet.config._is_macos_tailscale_daemon_active", return_value=False),
            ):
                self.assertIsNone(cfg_mod.find_tailscale_binary())

    def test_wrapper_script_and_standalone_cli_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _EnvGuard(REMOTE_FLEET_TAILSCALE_BIN=None):
            tmp_path = Path(tmp)
            wrapper = tmp_path / "tailscale-wrapper"
            wrapper.write_text(
                '#!/bin/sh\nexec "/Applications/Tailscale.app/Contents/MacOS/Tailscale" "$@"\n', encoding="utf-8"
            )
            self.assertEqual(cfg_mod._macos_tailscale_app_binary_for(str(wrapper)), cfg_mod.MACOS_TAILSCALE_APP_BIN)

            standalone = tmp_path / "tailscale"
            standalone.write_bytes(b"\x7fELF" + b"\x00" * 8192)
            self.assertIsNone(cfg_mod._macos_tailscale_app_binary_for(str(standalone)))
            with patch("remote_fleet.config.shutil.which", return_value=str(standalone)):
                self.assertEqual(cfg_mod.find_tailscale_binary(), str(standalone))

    def test_shim_replaces_crashing_symlink_but_never_a_real_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_bin = tmp_path / "Tailscale.app" / "Contents" / "MacOS" / "Tailscale"
            app_bin.parent.mkdir(parents=True)
            app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            shim = bin_dir / "tailscale"

            with (
                patch("remote_fleet.config.platform.system", return_value="Darwin"),
                patch("remote_fleet.config.MACOS_TAILSCALE_APP_BIN", str(app_bin)),
            ):
                # Nothing there and creation not requested -> leave the folder alone
                self.assertIsNone(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir, create_if_missing=False))
                self.assertFalse(shim.exists())

                # The crashing symlink is replaced by a wrapper script that execs the REAL path
                shim.symlink_to(app_bin)
                self.assertEqual(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir, create_if_missing=False), shim)
                self.assertFalse(shim.is_symlink())
                self.assertTrue(os.access(shim, os.X_OK))
                self.assertIn(f'exec "{app_bin}" "$@"', shim.read_text(encoding="utf-8"))
                # Idempotent
                before = shim.read_text(encoding="utf-8")
                self.assertEqual(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir), shim)
                self.assertEqual(shim.read_text(encoding="utf-8"), before)

                # A genuine standalone CLI (or a symlink to one) is never overwritten
                shim.unlink()
                real_cli = tmp_path / "homebrew-tailscale"
                real_cli.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                shim.symlink_to(real_cli)
                self.assertIsNone(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir))
                self.assertTrue(shim.is_symlink())
                shim.unlink()
                shim.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                self.assertIsNone(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir))
                self.assertEqual(shim.stat().st_size, 9004)

    def test_crashing_cli_trips_circuit_breaker(self) -> None:
        """A CLI killed by a signal (rc < 0) must not be exec'd again and again by the watcher."""
        runs: list[list[str]] = []

        def fake_run(cmd: list[str], **kw: object) -> sp.CompletedProcess[str]:
            runs.append(list(cmd))
            return sp.CompletedProcess(cmd, -5, stdout="", stderr="Fatal error")

        with (
            _EnvGuard(REMOTE_FLEET_TAILSCALE_BIN=None),
            patch("remote_fleet.config.find_tailscale_binary", return_value="/fake/tailscale"),
            patch("remote_fleet.config.subprocess.run", side_effect=fake_run),
        ):
            self.assertFalse(cfg_mod.is_local_tailscale_running(max_cache_age_sec=0))
            self.assertEqual(len(runs), 1)
            for _ in range(20):
                self.assertFalse(cfg_mod.is_local_tailscale_running(max_cache_age_sec=0))
                self.assertEqual(cfg_mod.query_tailscale_nodes(), [])
            self.assertEqual(len(runs), 1, "crashing Tailscale CLI was executed again inside the backoff window")

            # After the backoff window the CLI may be tried again
            cfg_mod._TAILSCALE_CLI_STATE["crash_until"] = time.monotonic() - 1.0
            cfg_mod.is_local_tailscale_running(max_cache_age_sec=0)
            self.assertEqual(len(runs), 2)

    def test_parallel_probe_threads_share_one_status_call(self) -> None:
        runs: list[int] = []

        def fake_run(cmd: list[str], **kw: object) -> sp.CompletedProcess[str]:
            runs.append(1)
            time.sleep(0.05)
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps({"BackendState": "Running"}), stderr="")

        results: list[bool] = []
        with (
            _EnvGuard(REMOTE_FLEET_TAILSCALE_BIN=None),
            patch("remote_fleet.config.find_tailscale_binary", return_value="/fake/tailscale"),
            patch("remote_fleet.config.subprocess.run", side_effect=fake_run),
        ):
            threads = [
                threading.Thread(target=lambda: results.append(cfg_mod.is_local_tailscale_running()))
                for _ in range(8)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertEqual(results, [True] * 8)
        self.assertEqual(len(runs), 1)


class LocalIdentityCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg_mod._LOCAL_IDS_CACHE.update(ts=0.0, ids=None)

    tearDown = setUp

    def test_self_detection_does_not_spawn_scutil_or_resolve_dns_per_call(self) -> None:
        spawns: list[list[str]] = []
        lookups: list[str] = []

        def fake_run(cmd: list[str], **kw: object) -> sp.CompletedProcess[str]:
            spawns.append(list(cmd))
            return sp.CompletedProcess(cmd, 0, stdout="Danlins-Mac-Mini\n", stderr="")

        def fake_getaddrinfo(host: str, *a: object, **kw: object) -> list[tuple[object, ...]]:
            lookups.append(host)
            return [(2, 1, 6, "", ("192.168.68.55", 0))]

        machines = [
            MachineConfig(id="mac-mini", name="Mac Mini", lan_host="Danlins-Mac-Mini.local"),
            MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local", tailscale_host="100.85.241.120"),
            MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", tailscale_host="100.93.148.108"),
        ]
        with (
            _EnvGuard(REMOTE_FLEET_SELF=None),
            patch("remote_fleet.config.platform.system", return_value="Darwin"),
            patch("remote_fleet.config.shutil.which", return_value="/usr/sbin/scutil"),
            patch("remote_fleet.config.subprocess.run", side_effect=fake_run),
            patch("remote_fleet.config.socket.gethostname", return_value="Danlins-Mac-Mini.local"),
            patch("remote_fleet.config.platform.node", return_value="Danlins-Mac-Mini.local"),
            # macOS really does hand back this reverse-DNS artifact
            patch("remote_fleet.config.socket.getfqdn", return_value="1.0.0.127.in-addr.arpa"),
            patch("remote_fleet.config.socket.getaddrinfo", side_effect=fake_getaddrinfo),
        ):
            for _tick in range(50):
                flags = [cfg_mod.is_self_machine(m, None) for m in machines]
                self.assertEqual(flags, [True, False, False])
            ids = cfg_mod.get_local_host_identifiers()

        self.assertEqual(len(spawns), 1, "scutil must run once, not once per machine per tick")
        self.assertEqual(len(lookups), 1)
        self.assertIn("danlins-mac-mini", ids)
        self.assertIn("192.168.68.55", ids)
        self.assertNotIn("1", ids)
        self.assertFalse(any(x.endswith(".arpa") for x in ids))

    def test_ip_literals_are_not_reduced_to_their_first_octet(self) -> None:
        peer = MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local", tailscale_host="100.85.241.120")
        with (
            _EnvGuard(REMOTE_FLEET_SELF=None),
            patch("remote_fleet.config.get_local_host_identifiers", return_value=["100", "mac-mini"]),
        ):
            self.assertFalse(cfg_mod.is_self_machine(peer, None))


class StickyProbeTests(unittest.TestCase):
    def test_steady_state_probe_skips_name_resolution(self) -> None:
        tr = FleetTransport(FleetConfig(machines=[]))
        tr._addr_cache[("spark01.local", 22)] = (time.monotonic(), "192.168.68.67")
        seen: list[str] = []

        def fake_probe(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            return True, 1.0, ""

        with patch.object(tr, "_tcp_probe", side_effect=fake_probe):
            for _ in range(5):
                self.assertTrue(tr._tcp_probe_sticky("spark01.local", 22, 0.75)[0])
        self.assertEqual(seen, ["192.168.68.67"] * 5)

    def test_falls_back_to_hostname_when_cached_address_stops_answering(self) -> None:
        tr = FleetTransport(FleetConfig(machines=[]))
        tr._addr_cache[("danlin-hud.local", 22)] = (time.monotonic(), "192.168.68.60")
        seen: list[str] = []

        def fake_probe(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            return (host == "danlin-hud.local"), 2.0, ""

        with patch.object(tr, "_tcp_probe", side_effect=fake_probe):
            ok, _lat, _err = tr._tcp_probe_sticky("danlin-hud.local", 22, 0.75)
        self.assertTrue(ok)
        self.assertEqual(seen, ["192.168.68.60", "danlin-hud.local"])
        self.assertNotIn(("danlin-hud.local", 22), tr._addr_cache)

    def test_expired_entry_forces_fresh_resolution_and_ip_literals_bypass_cache(self) -> None:
        tr = FleetTransport(FleetConfig(machines=[]))
        tr._addr_cache[("spark03.local", 22)] = (time.monotonic() - tr.addr_cache_ttl_sec - 1.0, "192.168.68.80")
        seen: list[str] = []

        def fake_probe(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            return True, 1.0, ""

        with patch.object(tr, "_tcp_probe", side_effect=fake_probe):
            tr._tcp_probe_sticky("spark03.local", 22, 0.75)
            tr._tcp_probe_sticky("100.93.148.108", 22, 1.1)
        self.assertEqual(seen, ["spark03.local", "100.93.148.108"])
        self.assertEqual(tr._addr_cache, {})

    def test_real_loopback_connection_records_peer_address(self) -> None:
        import socket

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = int(srv.getsockname()[1])
        try:
            tr = FleetTransport(FleetConfig(machines=[]))
            ok, _lat, err = tr._tcp_probe_sticky("localhost", port, 1.0)
            self.assertTrue(ok, err)
            self.assertEqual(tr._addr_cache[("localhost", port)][1], "127.0.0.1")
            # Second probe must connect straight to the remembered address (a numeric literal needs no DNS)
            real_getaddrinfo = socket.getaddrinfo
            resolved: list[str] = []

            def spy_getaddrinfo(host: str, *a: object, **kw: object) -> object:
                resolved.append(host)
                return real_getaddrinfo(host, *a, **kw)

            with patch("remote_fleet.transport.socket.getaddrinfo", side_effect=spy_getaddrinfo):
                self.assertTrue(tr._tcp_probe_sticky("localhost", port, 1.0)[0])
            self.assertEqual(resolved, ["127.0.0.1"])
        finally:
            srv.close()


class StaleMachineAddressTests(unittest.TestCase):
    """The PC's configured LAN IP went stale after a DHCP move; only its mDNS alias still answers."""

    def _pc_transport(self) -> tuple[MachineConfig, FleetTransport]:
        pc = MachineConfig(
            id="pc",
            name="Home PC (danlin-hud)",
            lan_host="192.168.68.70",
            tailscale_host="100.93.148.108",
            user="danli",
            os="windows",
        )
        return pc, FleetTransport(FleetConfig(machines=[pc], prefer_lan=True))

    def test_dead_primary_is_not_retried_on_every_tick(self) -> None:
        pc, tr = self._pc_transport()
        seen: list[str] = []

        def alias_only(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            return (host == "danlin-hud.local"), 2.0, "timed out"

        with (
            _EnvGuard(REMOTE_FLEET_SELF="mac-mini"),
            patch("remote_fleet.transport.is_local_tailscale_running", return_value=True),
            patch.object(tr, "_tcp_probe", side_effect=alias_only),
        ):
            first = tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6)
            self.assertEqual((first.transport, first.host), ("lan", "danlin-hud.local"))
            self.assertIn("192.168.68.70", seen)

            seen.clear()
            for _ in range(5):
                again = tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6)
                self.assertEqual((again.transport, again.host, again.reachable), ("lan", "danlin-hud.local", True))
            self.assertEqual(seen, ["danlin-hud.local"] * 5)

    def test_falls_back_to_full_probe_when_the_remembered_alias_dies(self) -> None:
        pc, tr = self._pc_transport()
        tr._last_good_candidate["pc"] = ("lan", "danlin-hud.local")
        seen: list[str] = []

        def primary_only(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            return (host == "192.168.68.70"), 1.0, "refused"

        with (
            _EnvGuard(REMOTE_FLEET_SELF="mac-mini"),
            patch("remote_fleet.transport.is_local_tailscale_running", return_value=True),
            patch.object(tr, "_tcp_probe", side_effect=primary_only),
        ):
            ep = tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6)
        self.assertEqual((ep.transport, ep.host), ("lan", "192.168.68.70"))
        self.assertEqual(seen[:2], ["danlin-hud.local", "192.168.68.70"])
        self.assertEqual(tr._last_good_candidate["pc"], ("lan", "192.168.68.70"))

    def test_a_tailscale_fallback_is_never_made_sticky_over_lan(self) -> None:
        pc, tr = self._pc_transport()
        phase = {"lan_back": False}
        seen: list[str] = []

        def probe(host: str, port: int, timeout_s: float) -> tuple[bool, float | None, str]:
            seen.append(host)
            if host == "100.93.148.108":
                return True, 30.0, ""
            return (phase["lan_back"] and host == "192.168.68.70"), 1.0, "timed out"

        with (
            _EnvGuard(REMOTE_FLEET_SELF="mac-mini"),
            patch("remote_fleet.transport.is_local_tailscale_running", return_value=True),
            patch.object(tr, "_tcp_probe", side_effect=probe),
        ):
            self.assertEqual(tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6).transport, "tailscale")
            phase["lan_back"] = True
            seen.clear()
            back = tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6)
        self.assertEqual((back.transport, back.host), ("lan", "192.168.68.70"))
        self.assertEqual(seen, ["192.168.68.70"])

    def test_fast_probe_cache_entries_expire_for_resolve_endpoint(self) -> None:
        """`fast_probe_endpoint` used to stamp the endpoint cache with wall-clock time while `resolve_endpoint`
        aged it with the monotonic clock, so such an entry never expired."""
        pc, tr = self._pc_transport()
        with (
            _EnvGuard(REMOTE_FLEET_SELF="mac-mini"),
            patch("remote_fleet.transport.is_local_tailscale_running", return_value=True),
            patch.object(tr, "_tcp_probe", return_value=(True, 1.0, "")),
        ):
            tr.fast_probe_endpoint(pc, lan_timeout=0.5, ts_timeout=0.6)
        cached_at, _ep = tr._endpoint_cache["pc"]
        self.assertLess(abs(time.monotonic() - cached_at), 5.0)


class RouteDetectionTests(unittest.TestCase):
    _EN = "   route to: 130.68.3.101\ndestination: default\n    gateway: 192.168.68.1\n  interface: en1\n"
    _UTUN = "   route to: 130.68.3.101\ndestination: 130.68.0.0\n  interface: utun5\n"

    def _run_with(self, stdout: str, rc: int = 0) -> bool | None:
        with (
            patch("remote_fleet.transport.platform.system", return_value="Darwin"),
            patch("remote_fleet.transport.os.path.exists", return_value=True),
            patch("remote_fleet.transport._bounded_resolve_ipv4", return_value="130.68.3.101"),
            patch(
                "remote_fleet.transport.subprocess.run",
                return_value=sp.CompletedProcess(["route"], rc, stdout=stdout, stderr=""),
            ),
        ):
            return route_uses_vpn_tunnel("hawk.csam.montclair.edu")

    def test_tunnel_and_plain_interfaces(self) -> None:
        self.assertIs(self._run_with(self._EN), False)
        self.assertIs(self._run_with(self._UTUN), True)
        self.assertIsNone(self._run_with("", rc=1))

    def test_unresolvable_host_is_unknown(self) -> None:
        with patch("remote_fleet.transport._bounded_resolve_ipv4", return_value=None):
            self.assertIsNone(route_interface_for_host("no-such-host.invalid"))
            self.assertIsNone(route_uses_vpn_tunnel("no-such-host.invalid"))


class NfsHandleCacheTests(unittest.TestCase):
    def test_reset_empties_cache_without_blocking(self) -> None:
        from remote_fleet.mac_integration import _reset_nfs_handle_cache

        with tempfile.TemporaryDirectory() as tmp:
            handles = Path(tmp) / "nfs-handles"
            stem_dir = handles / "spark04-Home"
            (stem_dir / "b1" / "a0").mkdir(parents=True)
            for i in range(25):
                (stem_dir / "b1" / "a0" / f"h{i}").write_text("/home/danlinyu/x", encoding="utf-8")
            other = handles / "pc-C"
            other.mkdir()
            (other / "keep").write_text("live", encoding="utf-8")

            _reset_nfs_handle_cache(stem_dir)
            self.assertFalse(stem_dir.exists(), "old handle cache must be moved aside immediately")
            self.assertTrue((other / "keep").is_file(), "other mounts' caches must be untouched")

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and any(p.name.startswith(".trash-") for p in handles.iterdir()):
                time.sleep(0.05)
            self.assertEqual(sorted(p.name for p in handles.iterdir()), ["pc-C"])

    def test_reset_refuses_paths_outside_the_handle_cache(self) -> None:
        from remote_fleet.mac_integration import _reset_nfs_handle_cache

        with tempfile.TemporaryDirectory() as tmp:
            precious = Path(tmp) / "Documents" / "thesis"
            precious.mkdir(parents=True)
            (precious / "chapter1.tex").write_text("irreplaceable", encoding="utf-8")
            _reset_nfs_handle_cache(precious)
            self.assertTrue((precious / "chapter1.tex").is_file())

    def test_external_volume_check_reuses_the_supplied_mount_table(self) -> None:
        from remote_fleet.mac_integration import _external_volume_not_ready

        root = Path("/Volumes/X10 Pro/MovedFromInternal/Projects/RemoteComputers")
        with (
            patch("remote_fleet.mac_integration.platform.system", return_value="Darwin"),
            patch("remote_fleet.mac_integration.is_mounted", side_effect=AssertionError("spawned /sbin/mount again")),
        ):
            self.assertIsNone(_external_volume_not_ready(root, mount_table={"/": "apfs", "/Volumes/X10 Pro": "apfs"}))
            self.assertEqual(
                _external_volume_not_ready(root, mount_table={"/": "apfs"}), Path("/Volumes/X10 Pro")
            )


class OptInAutoConnectTests(unittest.TestCase):
    """`hawk` (tags: hpc, slurm, vpn) auto-connects when the Montclair VPN is up and is free while it is down."""

    def test_hawk_lifecycle(self) -> None:
        from remote_fleet.mac_integration import (
            DAEMON_SCHEMA_VERSION,
            OPT_IN_CHECK_INTERVAL_SEC,
            OPT_IN_RETRY_BACKOFF_MIN_SEC,
            reconcile_mounts_once,
        )
        from remote_fleet.mount import parse_macos_mount_output

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            fake_home = tmp_path / "home"
            daemons = fake_home / ".cache" / "remote-fleet" / "daemons"
            daemons.mkdir(parents=True)
            root = tmp_path / "RemoteComputers"
            hawk_dir = root / "hawk"
            hawk_dir.mkdir(parents=True)

            hawk = MachineConfig(
                id="hawk",
                name="Montclair Hawk (Slurm)",
                lan_host="hawk.csam.montclair.edu",
                user="yud",
                os="linux",
                tags=["hpc", "slurm", "vpn"],
            )
            cfg = FleetConfig(machines=[hawk])
            tr = FleetTransport(cfg)

            mounted_set: set[str] = set()
            vpn = {"up": False, "checks": 0}
            reach = {"up": False}
            mount_ok = {"val": True}
            probed: list[str] = []
            mount_calls: list[str] = []
            logs: list[str] = []

            def fake_route(host: str, **kw: object) -> bool:
                vpn["checks"] += 1
                return vpn["up"]

            def table() -> dict[str, str]:
                lines = ["/dev/disk3s1s1 on / (apfs, local)"]
                lines += [f"127.0.0.1:/ on {mp} (nfs, nodev, nosuid, mounted by danlinyu)" for mp in sorted(mounted_set)]
                return parse_macos_mount_output("\n".join(lines))

            def fake_mount_root(t: FleetTransport, m: MachineConfig, base_d: Path, **kw: object) -> dict[str, object]:
                mount_calls.append(m.id)
                if not mount_ok["val"]:
                    return {"ok": False, "machine_id": m.id, "error": "SSH auth failed on hawk"}
                mp = hawk_dir / "Home"
                mp.mkdir(parents=True, exist_ok=True)
                mounted_set.add(str(mp))
                (daemons / "hawk-Home.json").write_text(
                    json.dumps(
                        {
                            "schema": DAEMON_SCHEMA_VERSION,
                            "pid": 41001,
                            "port": 51001,
                            "host": m.lan_host,
                            "machine_id": "hawk",
                            "mount_point": str(mp),
                        }
                    ),
                    encoding="utf-8",
                )
                return {"ok": True, "machine_id": m.id, "mount_point": str(base_d / m.id)}

            def fake_unmount(path: Path) -> dict[str, object]:
                mounted_set.discard(str(path.resolve()))
                return {"ok": True, "unmounted": True, "local_path": str(path)}

            def fake_fast_probe_all(ms: list[MachineConfig], **kw: object) -> dict[str, EndpointStatus]:
                probed.extend(m.id for m in ms)
                return {
                    m.id: EndpointStatus(
                        machine_id=m.id,
                        transport="lan" if reach["up"] else "unreachable",
                        host=m.lan_host,
                        port=22,
                        reachable=reach["up"],
                    )
                    for m in ms
                }

            def user_unmounts_by_hand() -> None:
                mounted_set.clear()
                for mf in daemons.glob("hawk-*.json"):
                    mf.unlink()

            states: dict[str, dict[str, object]] = {}

            def tick(now: float) -> dict[str, object]:
                return reconcile_mounts_once(cfg, tr, root, root, states, now_mono=now, log_fn=logs.append)

            with (
                _EnvGuard(REMOTE_FLEET_CONFIG_DIR=str(tmp_path / "cfg"), REMOTE_FLEET_SELF="mac-mini"),
                patch("remote_fleet.mac_integration.Path.home", return_value=fake_home),
                patch("remote_fleet.mac_integration.platform.system", return_value="Darwin"),
                patch("remote_fleet.mac_integration._daemons_dir", return_value=daemons),
                patch("remote_fleet.mac_integration.get_macos_mount_table", side_effect=table),
                patch("remote_fleet.mac_integration.is_mounted", side_effect=lambda p: str(p.resolve()) in mounted_set),
                patch("remote_fleet.mac_integration.unmount_sshfs", side_effect=fake_unmount),
                patch("remote_fleet.mac_integration._safe_kill_rclone_daemon_pid", return_value=None),
                patch("remote_fleet.mac_integration.os.kill", return_value=None),
                patch("remote_fleet.mac_integration._probe_mount_health", return_value="healthy"),
                patch("remote_fleet.mac_integration.mount_single_machine_root", side_effect=fake_mount_root),
                patch("remote_fleet.mac_integration._refresh_finder_paths", return_value=None),
                patch("remote_fleet.mac_integration.cleanup_remote_fleet_cache", return_value={"removed_count": 0}),
                patch("remote_fleet.mac_integration.time.sleep", return_value=None),
                patch("remote_fleet.mac_integration.route_uses_vpn_tunnel", side_effect=fake_route),
                patch.object(tr, "fast_probe_all_endpoints", side_effect=fake_fast_probe_all),
                patch.object(tr, "resolve_endpoint", side_effect=lambda m, **kw: EndpointStatus(
                    machine_id=m.id, transport="lan", host=m.lan_host, port=22, reachable=reach["up"]
                )),
            ):
                # 1. VPN down: nothing is sent to the cluster, and even the local route check runs once a minute,
                #    not on every 4-second tick.
                for i in range(15):
                    self.assertEqual(tick(100.0 + 4.0 * i)["actions"], [])
                self.assertEqual(probed, [])
                self.assertEqual(mount_calls, [])
                self.assertEqual(vpn["checks"], 1)
                tick(100.0 + OPT_IN_CHECK_INTERVAL_SEC + 1.0)
                self.assertEqual(vpn["checks"], 2)
                self.assertEqual(probed, [])

                # 2. VPN connects: within one check interval hawk is probed once and mounted automatically.
                vpn["up"] = True
                reach["up"] = True
                t_up = tick(300.0)
                self.assertEqual(t_up["actions"][0]["action"], "mounted_online")
                self.assertEqual(mount_calls, ["hawk"])
                self.assertEqual(len(mounted_set), 1)
                self.assertTrue(any("mounted automatically" in line for line in logs))

                # 3. Steady state while mounted: no further mount attempts.
                for i in range(5):
                    self.assertEqual(tick(304.0 + 4.0 * i)["actions"], [])
                self.assertEqual(mount_calls, ["hawk"])

                # 4. The user unmounts hawk by hand (Unmount Hawk.command): the watcher stays out of the way
                #    for the rest of this VPN session instead of remounting it a minute later.
                user_unmounts_by_hand()
                for i in range(40):
                    tick(330.0 + 4.0 * i)
                self.assertEqual(mount_calls, ["hawk"])

                # 5. VPN disconnects, later reconnects: a new VPN session auto-connects again.
                vpn["up"] = False
                reach["up"] = False
                tick(600.0)
                vpn["up"] = True
                reach["up"] = True
                t_again = tick(700.0)
                self.assertEqual(t_again["actions"][0]["action"], "mounted_online")
                self.assertEqual(mount_calls, ["hawk", "hawk"])

                # 6. VPN drops while mounted: three missed probes, then a clean detach, then silence.
                vpn["up"] = False
                reach["up"] = False
                self.assertTrue(tick(704.0)["needs_fast_recheck"])
                self.assertTrue(tick(705.0)["needs_fast_recheck"])
                t_det = tick(706.0)
                self.assertEqual(t_det["actions"][0]["action"], "detached_offline")
                self.assertEqual(len(mounted_set), 0)
                probed.clear()
                for i in range(30):
                    self.assertEqual(tick(710.0 + 4.0 * i)["actions"], [])
                self.assertEqual(probed, [])

                # 7. VPN up but the mount keeps failing: retries back off 2 min, 4 min, ... (never a retry storm).
                vpn["up"] = True
                reach["up"] = True
                mount_ok["val"] = False
                calls_before = len(mount_calls)
                t_fail = tick(1000.0)
                self.assertEqual(t_fail["actions"][0]["action"], "mount_failed")
                self.assertEqual(t_fail["actions"][0]["retry_in_sec"], OPT_IN_RETRY_BACKOFF_MIN_SEC)
                for i in range(1, 29):
                    tick(1000.0 + 4.0 * i)  # 112 seconds of ticks inside the backoff window
                self.assertEqual(len(mount_calls), calls_before + 1)
                t_fail2 = None
                for i in range(40):
                    res = tick(1121.0 + 4.0 * i)
                    if res["actions"]:
                        t_fail2 = res
                        break
                assert t_fail2 is not None
                self.assertEqual(t_fail2["actions"][0]["retry_in_sec"], OPT_IN_RETRY_BACKOFF_MIN_SEC * 2)
                self.assertEqual(len(mount_calls), calls_before + 2)

    def test_cluster_hosts_mount_home_only_never_shared_cluster_filesystems(self) -> None:
        """A Spark's `/raid` is the user's own drive; a cluster's `/data` is a filesystem shared by everyone,
        and `Unmount Hawk.command` only knows about `Home`."""
        from remote_fleet.mac_integration import _mount_posix_container

        ping = {"ok": True, "os": "linux", "home": "/home/user", "extra_roots": ["/data", "/raid"]}

        def run_for(machine: MachineConfig) -> list[str]:
            mounted_targets: list[str] = []

            def fake_mount_dir(**kwargs: object) -> dict[str, object]:
                mounted_targets.append(str(kwargs["remote_target"]))
                mp = kwargs["mount_point"]
                assert isinstance(mp, Path)
                mp.mkdir(parents=True, exist_ok=True)
                return {"ok": True, "visible_count": 1, "engine": "rclone-serve-nfs-soft"}

            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp).resolve()
                with (
                    _EnvGuard(REMOTE_FLEET_CONFIG_DIR=str(tmp_path / "cfg")),
                    patch("remote_fleet.mac_integration.is_mounted", return_value=False),
                    patch("remote_fleet.mac_integration._mount_sftp_directory", side_effect=fake_mount_dir),
                ):
                    res = _mount_posix_container(
                        machine, {"host": "h"}, "h", ping, tmp_path / "RemoteComputers" / machine.id
                    )
                self.assertTrue(res["ok"], res)
            return mounted_targets

        spark = MachineConfig(id="spark01", name="Spark 01", os="linux", tags=["linux", "gpu", "spark"])
        hawk = MachineConfig(id="hawk", name="Hawk", os="linux", tags=["hpc", "slurm", "vpn"])
        self.assertEqual(run_for(spark), ["/home/user", "/data", "/raid"])
        self.assertEqual(run_for(hawk), ["/home/user"])

    def test_opt_in_only_machine_is_never_auto_probed(self) -> None:
        from remote_fleet.mac_integration import _opt_in_auto_connect_due

        manual = MachineConfig(id="cluster", name="Manual cluster", lan_host="login.example.edu", opt_in_only=True)
        with patch("remote_fleet.mac_integration.route_uses_vpn_tunnel", side_effect=AssertionError("checked")):
            for now in (0.0, 100.0, 10_000.0):
                self.assertFalse(_opt_in_auto_connect_due(manual, {}, now))

    def test_unknown_route_never_probes_and_never_clears_a_manual_hold(self) -> None:
        from remote_fleet.mac_integration import _opt_in_auto_connect_due

        hawk = MachineConfig(id="hawk", name="Hawk", lan_host="hawk.csam.montclair.edu", tags=["vpn", "slurm"])
        states: dict[str, dict[str, object]] = {"hawk": {"last_status": "mounted"}}
        with patch("remote_fleet.mac_integration.route_uses_vpn_tunnel", return_value=None):
            self.assertFalse(_opt_in_auto_connect_due(hawk, states, 100.0))
        self.assertTrue(states["hawk"]["opt_in_hold"])
        self.assertEqual(states["hawk"]["last_status"], "manual_detach")


if __name__ == "__main__":
    unittest.main()
