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
from remote_fleet.transport import EndpointStatus, FleetTransport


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


class VpnTunnelCacheTests(unittest.TestCase):
    """The VPN check must not spawn `ifconfig` on every 4-second tick."""

    def setUp(self) -> None:
        from remote_fleet import mac_integration as mi

        mi._VPN_TUNNEL_CACHE.update(ts=0.0, ifaces=None, val=False)

    tearDown = setUp

    def test_scan_only_reruns_when_interfaces_change_or_after_ttl(self) -> None:
        from remote_fleet import mac_integration as mi

        ifaces = {"names": [(1, "lo0"), (4, "en0"), (9, "utun0")]}
        scans: list[int] = []
        vpn = {"up": False}

        def fake_scan() -> bool:
            scans.append(1)
            return vpn["up"]

        with (
            patch("remote_fleet.mac_integration.socket.if_nameindex", side_effect=lambda: list(ifaces["names"])),
            patch("remote_fleet.mac_integration._scan_vpn_tunnel", side_effect=fake_scan),
        ):
            for _tick in range(500):  # ~33 minutes of 4-second ticks
                self.assertFalse(mi._has_active_vpn_tunnel())
            self.assertEqual(len(scans), 1)

            # Cisco connects: a new utun interface appears -> re-scanned on the very next tick
            vpn["up"] = True
            ifaces["names"].append((14, "utun5"))
            self.assertTrue(mi._has_active_vpn_tunnel())
            self.assertTrue(mi._has_active_vpn_tunnel())
            self.assertEqual(len(scans), 2)

            # Cisco disconnects: the interface goes away -> re-scanned immediately
            vpn["up"] = False
            ifaces["names"].pop()
            self.assertFalse(mi._has_active_vpn_tunnel())
            self.assertEqual(len(scans), 3)

            # Safety net: even with an unchanged interface list the answer is refreshed after the TTL
            vpn["up"] = True
            mi._VPN_TUNNEL_CACHE["ts"] = time.monotonic() - mi.VPN_TUNNEL_RECHECK_SEC - 1.0
            self.assertTrue(mi._has_active_vpn_tunnel())
            self.assertEqual(len(scans), 4)

            # Wake from sleep invalidates the cache outright
            mi._invalidate_vpn_tunnel_cache()
            mi._has_active_vpn_tunnel()
            self.assertEqual(len(scans), 5)

    def test_unlistable_interfaces_fall_back_to_scanning(self) -> None:
        from remote_fleet import mac_integration as mi

        scans: list[int] = []
        with (
            patch("remote_fleet.mac_integration.socket.if_nameindex", side_effect=OSError("nope")),
            patch("remote_fleet.mac_integration._scan_vpn_tunnel", side_effect=lambda: scans.append(1) or True),
        ):
            self.assertTrue(mi._has_active_vpn_tunnel())
            self.assertTrue(mi._has_active_vpn_tunnel())
        self.assertEqual(len(scans), 2)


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
    """`hawk` (tags: hpc, slurm, vpn) auto-connects when the campus VPN is up, is never port-probed while
    mounted or while the VPN is down, and respects a manual unmount."""

    def _world(self, tmp: str, machine: MachineConfig):  # type: ignore[no-untyped-def]
        from remote_fleet.mac_integration import DAEMON_SCHEMA_VERSION, reconcile_mounts_once
        from remote_fleet.mount import parse_macos_mount_output

        tmp_path = Path(tmp).resolve()
        fake_home = tmp_path / "home"
        daemons = fake_home / ".cache" / "remote-fleet" / "daemons"
        daemons.mkdir(parents=True)
        root = tmp_path / "RemoteComputers"
        container = root / machine.id
        container.mkdir(parents=True)
        cfg = FleetConfig(machines=[machine])
        tr = FleetTransport(cfg)
        w = {
            "mounted": set(), "vpn": False, "reach": False, "mount_ok": True,
            "probed": [], "mount_calls": [], "logs": [], "states": {}, "daemons": daemons,
        }

        def table() -> dict[str, str]:
            lines = ["/dev/disk3s1s1 on / (apfs, local)"]
            lines += [f"127.0.0.1:/ on {mp} (nfs, nodev, nosuid, mounted by me)" for mp in sorted(w["mounted"])]
            return parse_macos_mount_output("\n".join(lines))

        def fake_mount_root(t: FleetTransport, m: MachineConfig, base_d: Path, **kw: object) -> dict[str, object]:
            w["mount_calls"].append(m.id)
            if not w["mount_ok"]:
                return {"ok": False, "machine_id": m.id, "error": "SSH auth failed"}
            mp = container / "Home"
            mp.mkdir(parents=True, exist_ok=True)
            w["mounted"].add(str(mp))
            (daemons / f"{m.id}-Home.json").write_text(
                json.dumps({"schema": DAEMON_SCHEMA_VERSION, "pid": 41001, "port": 51001, "host": m.lan_host,
                            "machine_id": m.id, "mount_point": str(mp)}),
                encoding="utf-8",
            )
            return {"ok": True, "machine_id": m.id, "mount_point": str(base_d / m.id)}

        def fake_unmount(path: Path) -> dict[str, object]:
            w["mounted"].discard(str(path.resolve()))
            return {"ok": True, "unmounted": True, "local_path": str(path)}

        def ep_for(m: MachineConfig) -> EndpointStatus:
            return EndpointStatus(machine_id=m.id, transport="lan" if w["reach"] else "unreachable",
                                  host=m.lan_host, port=22, reachable=w["reach"])

        def fake_fast_probe_all(ms: list[MachineConfig], **kw: object) -> dict[str, EndpointStatus]:
            w["probed"].extend(m.id for m in ms)
            return {m.id: ep_for(m) for m in ms}

        patches = [
            _EnvGuard(REMOTE_FLEET_CONFIG_DIR=str(tmp_path / "cfg"), REMOTE_FLEET_SELF="mac-mini"),
            patch("remote_fleet.mac_integration.Path.home", return_value=fake_home),
            patch("remote_fleet.mac_integration.platform.system", return_value="Darwin"),
            patch("remote_fleet.mac_integration._daemons_dir", return_value=daemons),
            patch("remote_fleet.mac_integration.get_macos_mount_table", side_effect=table),
            patch("remote_fleet.mac_integration.is_mounted", side_effect=lambda p: str(p.resolve()) in w["mounted"]),
            patch("remote_fleet.mac_integration.unmount_sshfs", side_effect=fake_unmount),
            patch("remote_fleet.mac_integration._safe_kill_rclone_daemon_pid", return_value=None),
            patch("remote_fleet.mac_integration.os.kill", return_value=None),
            patch("remote_fleet.mac_integration._probe_mount_health", return_value="healthy"),
            patch("remote_fleet.mac_integration.mount_single_machine_root", side_effect=fake_mount_root),
            patch("remote_fleet.mac_integration._refresh_finder_paths", return_value=None),
            patch("remote_fleet.mac_integration.cleanup_remote_fleet_cache", return_value={"removed_count": 0}),
            patch("remote_fleet.mac_integration.time.sleep", return_value=None),
            patch("remote_fleet.mac_integration._has_active_vpn_tunnel", side_effect=lambda: w["vpn"]),
            patch.object(tr, "fast_probe_all_endpoints", side_effect=fake_fast_probe_all),
            patch.object(tr, "resolve_endpoint", side_effect=lambda m, **kw: ep_for(m)),
        ]

        def tick(now: float, **kw: object) -> dict[str, object]:
            return reconcile_mounts_once(cfg, tr, root, root, w["states"], now_mono=now, log_fn=w["logs"].append, **kw)

        def user_unmounts_by_hand() -> None:
            w["mounted"].clear()
            for mf in daemons.glob(f"{machine.id}-*.json"):
                mf.unlink()

        return w, patches, tick, user_unmounts_by_hand

    @staticmethod
    def _hawk(**extra: object) -> MachineConfig:
        return MachineConfig(id="hawk", name="Montclair Hawk (Slurm)", lan_host="hawk.csam.montclair.edu",
                             user="yud", os="linux", tags=["hpc", "slurm", "vpn"], **extra)  # type: ignore[arg-type]

    def test_hawk_lifecycle(self) -> None:
        from contextlib import ExitStack

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            w, patches, tick, user_unmounts_by_hand = self._world(tmp, self._hawk())
            for p in patches:
                stack.enter_context(p)

            # 1. VPN down: hawk is never probed and never mounted.
            for i in range(30):
                self.assertEqual(tick(100.0 + 4.0 * i)["actions"], [])
            self.assertEqual(w["probed"], [])
            self.assertEqual(w["mount_calls"], [])

            # 2. VPN connects: probed once and mounted automatically on the next tick.
            w["vpn"] = True
            w["reach"] = True
            t_up = tick(300.0)
            self.assertEqual(t_up["actions"][0]["action"], "mounted_online")
            self.assertEqual(w["probed"], ["hawk"])
            self.assertEqual(w["mount_calls"], ["hawk"])
            self.assertTrue(any("mounted automatically" in line for line in w["logs"]))

            # 3. Steady state while mounted over the VPN: ZERO port-22 probes (no `[preauth]` noise on the
            #    cluster's sshd, nothing for fail2ban to count) and no further mount attempts.
            w["probed"].clear()
            for i in range(500):
                self.assertEqual(tick(304.0 + 4.0 * i)["actions"], [])
            self.assertEqual(w["probed"], [])
            self.assertEqual(w["mount_calls"], ["hawk"])

            # 4. ...except right after wake-from-sleep, when its health is verified for real.
            tick(2400.0, force_health_check=True)
            self.assertEqual(w["probed"], ["hawk"])
            w["probed"].clear()

            # 5. The user unmounts hawk by hand: the watcher stays out of the way for this VPN session.
            user_unmounts_by_hand()
            for i in range(60):
                tick(2404.0 + 4.0 * i)
            self.assertEqual(w["mount_calls"], ["hawk"])
            self.assertEqual(w["probed"], [])

            # 6. VPN disconnects and later reconnects: a new VPN session auto-connects again.
            w["vpn"] = False
            w["reach"] = False
            tick(3000.0)
            w["vpn"] = True
            w["reach"] = True
            self.assertEqual(tick(3100.0)["actions"][0]["action"], "mounted_online")
            self.assertEqual(w["mount_calls"], ["hawk", "hawk"])

            # 7. VPN drops while mounted: probed for real, three misses, clean detach, then silence.
            w["vpn"] = False
            w["reach"] = False
            self.assertTrue(tick(3104.0)["needs_fast_recheck"])
            self.assertTrue(tick(3105.0)["needs_fast_recheck"])
            self.assertEqual(tick(3106.0)["actions"][0]["action"], "detached_offline")
            self.assertEqual(len(w["mounted"]), 0)
            w["probed"].clear()
            for i in range(30):
                self.assertEqual(tick(3110.0 + 4.0 * i)["actions"], [])
            self.assertEqual(w["probed"], [])

            # 8. VPN up but the mount keeps failing: one quick retry, then at most one attempt per 10 minutes.
            w["vpn"] = True
            w["reach"] = True
            w["mount_ok"] = False
            calls_before = len(w["mount_calls"])
            fails = []
            for i in range(400):  # ~27 minutes of ticks
                res = tick(4000.0 + 4.0 * i)
                fails += [a for a in res["actions"] if a["action"] == "mount_failed"]
            self.assertEqual([f["retry_in_sec"] for f in fails][:2], [15.0, 600.0])
            self.assertLessEqual(len(w["mount_calls"]) - calls_before, 4)

    def test_explicit_opt_in_only_host_is_never_auto_mounted(self) -> None:
        from contextlib import ExitStack

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            w, patches, tick, _unmount = self._world(tmp, self._hawk(opt_in_only=True))
            for p in patches:
                stack.enter_context(p)
            w["vpn"] = True
            w["reach"] = True
            for i in range(50):
                self.assertEqual(tick(100.0 + 4.0 * i)["actions"], [])
            self.assertEqual(w["probed"], [])
            self.assertEqual(w["mount_calls"], [])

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
        self.assertEqual(run_for(spark), ["/home/user", "/data", "/raid"])
        self.assertEqual(run_for(self._hawk()), ["/home/user"])


if __name__ == "__main__":
    unittest.main()
