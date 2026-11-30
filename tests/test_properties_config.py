"""Property tests distilled from the bug history of `remote_fleet.config`.

Each test states the general rule a past fix established and checks it over generated inputs
(`random.Random(<fixed seed>)`, or the whole domain where it is small). See `tests/_hermetic.py` for the sandbox.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import (  # noqa: E402
    HermeticTestCase,
    completed,
    rand_case,
    rand_cgnat_ip,
    rand_ipv4,
    rand_label,
    rand_lan_ip,
    rand_word,
    reset_module_caches,
)

from remote_fleet import config as cfg_mod  # noqa: E402
from remote_fleet.config import (  # noqa: E402
    FleetConfig,
    MachineConfig,
    TailscaleNodeInfo,
    detect_mounted_machine_path,
    find_workspace_marker,
    format_wsl_path,
    get_local_host_identifiers,
    is_local_tailscale_running,
    is_self_machine,
    is_tailscale_only_host,
    load_active_project,
    merge_tailscale_into_config,
    parse_wsl_path,
    query_tailscale_nodes,
    resolve_windows_wsl_drive_alias,
    save_mounts_registry,
)

REAL_FIND_TAILSCALE_BINARY = cfg_mod.find_tailscale_binary


class TailscaleHostClassificationProperties(HermeticTestCase):
    def test_tailscale_only_host_is_exactly_cgnat_or_ts_net(self) -> None:
        """9ae967f: Tailscale-only addresses were treated like LAN hosts, so a Mac without Tailscale was sent
        to unroutable 100.x.y.z peers. `is_tailscale_only_host` is true exactly for 100.64.0.0/10 and `*.ts.net`."""
        rng = random.Random(0x9AE967F)
        cgnat = ipaddress.ip_network("100.64.0.0/10")
        for first in range(256):  # exhaustive over the two octets that decide membership
            for second in range(256):
                host = f"{first}.{second}.{rng.randint(0, 255)}.{rng.randint(0, 255)}"
                expected = ipaddress.ip_address(host) in cgnat
                if is_tailscale_only_host(host) != expected:
                    self.fail(f"is_tailscale_only_host({host!r}) != {expected}")

        for i in range(300):
            name = ".".join(rand_label(rng) for _ in range(rng.randint(1, 3)))
            magic = rand_case(rng, f"{name}.ts.net") + rng.choice(["", ".", " ", ".  "])
            with self.case(i=i, host=magic):
                self.assertTrue(is_tailscale_only_host(magic))
            other = name + rng.choice(["", ".local", ".ts.network", ".tsnet", ".example.com", ".ts.net.example.org"])
            with self.case(i=i, host=other):
                self.assertFalse(is_tailscale_only_host(other))
            malformed = rng.choice(
                [
                    f"100.{rng.randint(64, 127)}.{rng.randint(0, 255)}",
                    f"100.{rng.randint(64, 127)}.1.2.{rng.randint(0, 255)}",
                    f"100.{rng.randint(64, 127)}.x.{rng.randint(0, 255)}",
                    f"h100.{rng.randint(64, 127)}.1.2",
                ]
            )
            with self.case(i=i, host=malformed):
                self.assertFalse(is_tailscale_only_host(malformed))
        for empty in ("", "   ", ".", None):
            self.assertFalse(is_tailscale_only_host(empty))  # type: ignore[arg-type]


class MachineConfigProperties(HermeticTestCase):
    @staticmethod
    def _messy_machine_dict(rng: random.Random) -> Dict[str, Any]:
        def pad(text: str) -> str:
            return rng.choice(["", " ", "\t"]) + text + rng.choice(["", " ", "\n"])

        data: Dict[str, Any] = {"id": pad(rand_label(rng))}
        if rng.random() < 0.7:
            data["name"] = rng.choice([None, "", pad(rand_word(rng, 1, 10) + " " + rand_word(rng))])
        if rng.random() < 0.8:
            data["lan_host"] = rng.choice([None, pad(rand_label(rng) + ".local"), rand_lan_ip(rng)])
        if rng.random() < 0.6:
            data["tailscale_host"] = rng.choice([None, "", pad(rand_cgnat_ip(rng)), rand_label(rng) + ".tail1.ts.net"])
        if rng.random() < 0.5:
            data["user"] = rng.choice([None, "", pad(rand_label(rng))])
        if rng.random() < 0.6:
            data["port"] = rng.choice([None, 0, 22, "22", 2222, "2200", rng.randint(1, 65535)])
        if rng.random() < 0.7:
            data["os"] = rng.choice([None, "", "auto", "Linux", " WINDOWS ", "macOS", "windows"])
        if rng.random() < 0.5:
            data["default_roots"] = rng.choice([None, [], ["~/projects"], ["/data", "~"]])
        if rng.random() < 0.6:
            data["tags"] = rng.choice([None, [], ["gpu", "spark"], ["HPC", " Slurm "], ["vpn"]])
        if rng.random() < 0.3:
            data["ssh_identity_file"] = rng.choice([None, "", pad("~/.ssh/id_work")])
        if rng.random() < 0.3:
            data["ssh_extra_args"] = rng.choice([None, [], ["-o", "ProxyJump=gw"]])
        if rng.random() < 0.4:
            data["hostnames"] = rng.choice([None, [], [rand_label(rng), rand_cgnat_ip(rng)]])
        if rng.random() < 0.3:
            data["description"] = rng.choice([None, "", pad("a box")])
        if rng.random() < 0.6:
            letter = rng.choice("abcdefgxyzXYZ")
            data["wsl_drives"] = rng.choice(
                [
                    None,
                    {},
                    "not-a-mapping",
                    {pad(letter + rng.choice(["", ":", ":/", ":\\"])): pad("Ubuntu")},
                    {letter: "wsl://Debian/home/u", "": "ignored", "Q": "   "},
                ]
            )
        if rng.random() < 0.6:
            data["opt_in_only"] = rng.choice([True, False, 1, 0, None])
        return data

    def test_machine_config_dict_round_trip_is_a_fixed_point(self) -> None:
        """8c471a9 / acd21c9: fields added to `fleet.json` (`opt_in_only`, `wsl_drives`) must survive a
        load -> save -> load cycle unchanged, whatever shape the hand-edited JSON had."""
        rng = random.Random(0x8C471A9)
        for i in range(400):
            raw = self._messy_machine_dict(rng)
            with self.case(i=i, raw=raw):
                first = MachineConfig.from_dict(raw)
                saved = json.loads(json.dumps(first.to_dict()))
                again = MachineConfig.from_dict(saved)
                self.assertEqual(first, again)
                self.assertEqual(again.to_dict(), first.to_dict())
                self.assertEqual("opt_in_only" in saved, first.opt_in_only)
                self.assertEqual(first.id, first.id.strip())
                self.assertEqual(first.os, first.os.strip().lower())
                self.assertIsInstance(first.port, int)
                self.assertGreater(first.port, 0)
                for letter, spec in first.wsl_drives.items():
                    self.assertTrue(letter and letter == letter.strip().upper(), letter)
                    self.assertFalse(letter.endswith((":", "/", "\\")), letter)
                    self.assertTrue(spec and spec == spec.strip(), spec)

        for i in range(60):
            fleet = FleetConfig(
                machines=[MachineConfig.from_dict(self._messy_machine_dict(rng)) for _ in range(rng.randint(0, 5))],
                prefer_lan=rng.random() < 0.5,
                lan_probe_timeout_ms=rng.randint(100, 2000),
                ssh_connect_timeout_sec=rng.randint(1, 30),
                auto_discover_tailscale=rng.random() < 0.5,
                include_unlisted_tailscale_peers=rng.random() < 0.5,
                fleet_mount_dir=rng.choice(["~/Fleet", "/tmp/x", "~/Work Fleet"]),
            )
            with self.case(i=i, fleet=fleet.to_dict()):
                self.assertEqual(FleetConfig.from_dict(json.loads(json.dumps(fleet.to_dict()))), fleet)

    def test_opt_in_mount_iff_flag_or_vpn_slurm_hpc_tag(self) -> None:
        """8c471a9: VPN-only cluster login nodes (`hawk`) were probed and mounted like home machines. A machine
        is opt-in exactly when `opt_in_only` is set or one of its tags IS `vpn`/`slurm`/`hpc` (any case/spacing)."""
        rng = random.Random(0x0B7)
        gated = ("vpn", "slurm", "hpc")
        neutral = ("gpu", "spark", "linux", "vpn-gateway", "hpcx", "slurmctl", "my vpn", "desktop", "")
        for i in range(500):
            tags: List[Any] = []
            for _ in range(rng.randint(0, 4)):
                word = rng.choice(gated + neutral) if rng.random() < 0.5 else rng.choice(neutral)
                tags.append(rng.choice(["", " ", "\t"]) + rand_case(rng, word) + rng.choice(["", " "]))
            if rng.random() < 0.1:
                tags.append(None)
            flag = rng.random() < 0.2
            expected = flag or any(str(t).strip().lower() in gated for t in tags if t)
            machine = MachineConfig(id="m", name="M", tags=tags, opt_in_only=flag)
            with self.case(i=i, tags=tags, opt_in_only=flag):
                self.assertEqual(machine.is_opt_in_mount(), expected)


class SelfDetectionProperties(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("REMOTE_FLEET_SELF", None)  # restored by the base class' environment patch

    def test_self_detection_never_reduces_an_ip_literal_to_its_first_octet(self) -> None:
        """a748de1: `100.85.241.120`.split('.')[0] == '100' made every Tailscale peer share one bogus label,
        so peers could be mistaken for this computer. An IP literal only ever matches as the whole address."""
        rng = random.Random(0xA748DE1)
        for i in range(400):
            ip = rng.choice([rand_cgnat_ip(rng), rand_lan_ip(rng), rand_ipv4(rng)])
            other_ip = rand_lan_ip(rng)
            v6 = f"fd7a:115c:a1e0::{rng.randint(1, 0xFFFF):x}"
            mapped = f"::ffff:{rand_lan_ip(rng)}"
            peer = MachineConfig(
                id="peer-" + rand_label(rng),
                name="Peer",
                lan_host=rng.choice(["", "peerhost-" + rand_label(rng) + ".local", other_ip]),
                tailscale_host=rng.choice([ip, v6, mapped]),
                hostnames=[rng.choice([ip, other_ip, v6])],
            )
            fragments = sorted(
                {
                    ip.split(".")[0],
                    other_ip.split(".")[0],
                    mapped.split(".")[0],
                    ".".join(ip.split(".")[:2]),
                    "this-mac-" + rand_label(rng),
                }
            )
            with self.case(i=i, peer=peer.to_dict(), local_ids=fragments):
                with mock.patch.object(cfg_mod, "get_local_host_identifiers", return_value=fragments):
                    self.assertFalse(is_self_machine(peer, None))
                # ...while the full address (or a real host label) still identifies this computer.
                with mock.patch.object(cfg_mod, "get_local_host_identifiers", return_value=[peer.tailscale_host]):
                    self.assertTrue(is_self_machine(peer, None))
                ts_self = TailscaleNodeInfo("me", "me.tail1.ts.net", [peer.hostnames[0]], "macos", True, True)
                with mock.patch.object(cfg_mod, "get_local_host_identifiers", return_value=[]):
                    self.assertTrue(is_self_machine(peer, ts_self))

        for i in range(100):
            label = "box" + rand_label(rng)
            named = MachineConfig(
                id="id-" + rand_label(rng),
                name="Named",
                lan_host=rng.choice([f"{label}.local", ""]),
                tailscale_host=f"{label}.tail{rng.randint(1, 999)}.ts.net",
            )
            with self.case(i=i, machine=named.to_dict(), label=label):
                with mock.patch.object(cfg_mod, "get_local_host_identifiers", return_value=[label]):
                    self.assertTrue(is_self_machine(named, None))

    def test_local_identifiers_drop_reverse_dns_artifacts_and_are_computed_once(self) -> None:
        """a748de1: every `is_self_machine` call spawned `scutil` and did forward + reverse DNS (12 processes and
        27 lookups per 4 s watcher tick), and macOS' `getfqdn()` artifact `1.0.0.127.in-addr.arpa` leaked in as
        the identifier `1`. Identifiers are clean, and are gathered once however often they are consulted."""
        rng = random.Random(0x5E1F)
        self.tools["scutil"] = "/usr/sbin/scutil"
        self.patch("platform.system", return_value="Darwin")
        for i in range(40):
            short = "Mac-" + rand_label(rng).capitalize()
            hostname = rng.choice([f"{short}.local", f"{short}.lan.example.com.", short, rand_lan_ip(rng)])
            fqdn = rng.choice(
                [
                    "1.0.0.127.in-addr.arpa",
                    f"{rng.randint(1, 254)}.68.168.192.in-addr.arpa.",
                    "1.0.0.0.0.0.0.0.ip6.arpa",
                    f"{short}.local.",
                    hostname,
                ]
            )
            scutil_name = "Scutil-" + rand_label(rng).capitalize()
            addresses = [rand_lan_ip(rng), "127.0.0.1", "::1", f"fe80::{rng.randint(1, 0xFFFF):x}%en0"]
            spawned: List[List[str]] = []
            lookups: List[str] = []

            def fake_run(cmd: List[str], **kw: Any) -> Any:
                spawned.append(list(cmd))
                return completed(cmd, 0, scutil_name + "\n")

            def fake_getaddrinfo(host: str, *a: Any, **kw: Any) -> List[Any]:
                lookups.append(host)
                return [(2, 1, 6, "", (addr, 0)) for addr in addresses]

            self.allow("subprocess.run", fake_run)
            self.allow("socket.getaddrinfo", fake_getaddrinfo)
            self.allow("socket.getfqdn", lambda *a: fqdn)
            machines = [
                MachineConfig(id="a", name="A", lan_host=f"{short}.local"),
                MachineConfig(id="b", name="B", lan_host="other-" + rand_label(rng) + ".local", tailscale_host=rand_cgnat_ip(rng)),
                MachineConfig(id="c", name="C", lan_host=rand_lan_ip(rng), tailscale_host=rand_cgnat_ip(rng)),
            ]
            with self.case(i=i, hostname=hostname, fqdn=fqdn, addresses=addresses):
                with mock.patch("socket.gethostname", return_value=hostname), mock.patch(
                    "platform.node", return_value=hostname
                ):
                    ids = get_local_host_identifiers(max_cache_age_sec=0)  # force one fresh collection
                    for _tick in range(100):
                        for machine in machines:
                            is_self_machine(machine, None)
                        get_local_host_identifiers()
                self.assertEqual(len(spawned), 1, "scutil must run once, not once per machine per tick")
                self.assertEqual(len(lookups), 1, "local addresses must be resolved once")
                for ident in ids:
                    self.assertEqual(ident, ident.strip().lower().rstrip("."), ids)
                    self.assertFalse(ident.endswith(".arpa"), ids)
                    self.assertNotIn(ident, ("localhost", "127.0.0.1", "::1", ""), ids)
                self.assertNotIn("1", ids)
                self.assertIn(scutil_name.lower(), ids)
                self.assertIn(addresses[0], ids)
                clean_host = hostname.lower().rstrip(".")
                try:
                    ipaddress.ip_address(clean_host)
                    self.assertIn(clean_host, ids)
                    self.assertNotIn(clean_host.split(".")[0], ids, "an IP hostname must not yield its first octet")
                except ValueError:
                    self.assertIn(clean_host.split(".")[0], ids)

    def test_explicit_self_override_decides_alone(self) -> None:
        """8dc097f: with `REMOTE_FLEET_SELF` set, only the machine of that id/name is local, without any
        hostname or address guessing (this is also what keeps the other property tests off the real hostname)."""
        rng = random.Random(7)
        for i in range(200):
            me = "self-" + rand_label(rng)
            other = MachineConfig(
                id="other-" + rand_label(rng), name="Other", lan_host=rng.choice(["localhost", "127.0.0.1", "x.local"])
            )
            mine = MachineConfig(id=rand_case(rng, me), name="Whatever", lan_host=rand_lan_ip(rng))
            by_name = MachineConfig(id="id-" + rand_label(rng), name=rand_case(rng, me), lan_host=rand_lan_ip(rng))
            with self.case(i=i, me=me), mock.patch.dict(os.environ, {"REMOTE_FLEET_SELF": f" {me.upper()} "}):
                self.assertFalse(is_self_machine(other, None))
                self.assertTrue(is_self_machine(mine, None))
                self.assertTrue(is_self_machine(by_name, None))


class TailscaleBinaryProperties(HermeticTestCase):
    """`find_tailscale_binary` / the `~/.local/bin/tailscale` shim on macOS."""

    DAEMON_SCENARIOS = ("exact-name", "by-pattern", "absent", "pgrep-timeout", "pgrep-oserror", "no-pgrep")

    def _install_pgrep(self, scenario: str) -> bool:
        """Simulate `pgrep` for the Tailscale app / network extension; return whether the daemon is active."""
        self.tools.pop("pgrep", None)
        if scenario != "no-pgrep":
            self.tools["pgrep"] = "/fake/bin/pgrep"

        def fake_run(cmd: List[str], **kw: Any) -> Any:
            self.assertEqual(os.path.basename(cmd[0]), "pgrep", f"only pgrep may be spawned, got {cmd!r}")
            if scenario == "pgrep-timeout":
                raise subprocess.TimeoutExpired(cmd, 1.5)
            if scenario == "pgrep-oserror":
                raise OSError("pgrep is not executable")
            if scenario == "exact-name":
                return completed(cmd, 0, b"123\n")
            if scenario == "by-pattern":
                return completed(cmd, 0 if "-f" in cmd else 1, b"456\n" if "-f" in cmd else b"")
            return completed(cmd, 1, b"")

        self.allow("subprocess.run", fake_run)
        return scenario in ("exact-name", "by-pattern")

    def _sandbox_only_exists(self) -> None:
        """Hard-coded candidates such as `/opt/homebrew/bin/tailscale` must not be answered by the real disk."""
        real_exists = os.path.exists
        root = str(self.sandbox)
        self.patch_attr(os.path, "exists", lambda p: str(p).startswith(root) and real_exists(p))

    def test_find_tailscale_binary_never_runs_the_app_through_a_symlink_or_while_it_is_not_running(self) -> None:
        """8c471a9 + a748de1: `Tailscale.app`'s binary crashes when exec'd as a CLI while the app is not running,
        and on EVERY call when exec'd through a symlink (`~/.local/bin/tailscale -> Tailscale.app/...`). The
        watcher re-ran it every tick. The app binary is returned only by its real path and only while the app runs."""
        self._sandbox_only_exists()
        which_kinds = ("none", "symlink-to-app", "wrapper-script", "standalone", "symlink-to-standalone", "dangling")
        n = 0
        for which_kind in which_kinds:  # exhaustive: 6 x 2 x 6 layouts
            for app_exists in (True, False):
                for scenario in self.DAEMON_SCENARIOS:
                    n += 1
                    base = self.sandbox / f"layout{n}"
                    app_bin = base / "Applications" / "Tailscale.app" / "Contents" / "MacOS" / "Tailscale"
                    if app_exists:
                        app_bin.parent.mkdir(parents=True)
                        app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                    bin_dir = base / "bin"
                    bin_dir.mkdir(parents=True)
                    cli = bin_dir / "tailscale"
                    standalone = base / "opt" / "tailscale-real"
                    standalone.parent.mkdir(parents=True)
                    standalone.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                    if which_kind == "symlink-to-app":
                        cli.symlink_to(app_bin)
                    elif which_kind == "wrapper-script":
                        cli.write_text(f'#!/bin/sh\nexec "{app_bin}" "$@"\n', encoding="utf-8")
                    elif which_kind == "standalone":
                        cli.write_bytes(standalone.read_bytes())
                    elif which_kind == "symlink-to-standalone":
                        cli.symlink_to(standalone)
                    elif which_kind == "dangling":
                        cli.symlink_to(base / "gone")
                    self.tools.pop("tailscale", None)
                    if which_kind != "none":
                        self.tools["tailscale"] = str(cli)
                    daemon_active = self._install_pgrep(scenario)
                    with self.case(which=which_kind, app_exists=app_exists, daemon=scenario), mock.patch.object(
                        cfg_mod, "MACOS_TAILSCALE_APP_BIN", str(app_bin)
                    ):
                        found = REAL_FIND_TAILSCALE_BINARY()
                        if which_kind in ("standalone", "symlink-to-standalone"):
                            self.assertEqual(found, str(cli), "a genuine standalone CLI is used as found")
                        elif app_exists and daemon_active:
                            self.assertEqual(found, str(app_bin))
                        else:
                            self.assertIsNone(found)
                        if found is not None and ".app/Contents/MacOS/" in os.path.realpath(found):
                            self.assertTrue(daemon_active, "app binary handed out while Tailscale is not running")
                            self.assertFalse(os.path.islink(found), "app binary handed out through a symlink")
                            self.assertEqual(found, os.path.realpath(found))

    def test_cli_shim_replaces_the_crashing_symlink_and_never_touches_a_real_cli(self) -> None:
        """a748de1: bootstrap created `~/.local/bin/tailscale` as a symlink into `Tailscale.app` (crashes on every
        call). It becomes a wrapper script that execs the real path; anything that is not ours is left alone."""
        self._sandbox_only_exists()
        kinds = ("absent", "symlink-to-app", "symlink-to-real-cli", "real-cli", "unrelated-script", "old-wrapper", "current-shim")
        n = 0
        for kind in kinds:  # exhaustive
            for create_if_missing in (True, False):
                for system in ("Darwin", "Linux"):
                    for app_exists in (True, False):
                        n += 1
                        base = self.sandbox / f"shim{n}"
                        app_bin = base / "Tailscale.app" / "Contents" / "MacOS" / "Tailscale"
                        app_bin.parent.mkdir(parents=True)
                        app_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                        bin_dir = base / "bin"
                        bin_dir.mkdir()
                        shim = bin_dir / "tailscale"
                        real_cli = base / "homebrew-tailscale"
                        real_cli.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 9000)
                        with mock.patch.object(cfg_mod, "MACOS_TAILSCALE_APP_BIN", str(app_bin)), mock.patch(
                            "platform.system", return_value="Darwin"
                        ):
                            if kind == "symlink-to-app":
                                shim.symlink_to(app_bin)
                            elif kind == "symlink-to-real-cli":
                                shim.symlink_to(real_cli)
                            elif kind == "real-cli":
                                shim.write_bytes(real_cli.read_bytes())
                            elif kind == "unrelated-script":
                                shim.write_text("#!/bin/sh\nexec /usr/bin/true\n", encoding="utf-8")
                            elif kind == "old-wrapper":
                                shim.write_text(f'#!/bin/sh\n# old\nexec "{app_bin}" "$@"\n', encoding="utf-8")
                            elif kind == "current-shim":
                                self.assertEqual(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir), shim)
                        if not app_exists:
                            app_bin.unlink()

                        def snapshot() -> Any:
                            if shim.is_symlink():
                                return ("link", os.readlink(str(shim)))
                            return ("file", shim.read_bytes()) if shim.exists() else ("absent",)

                        before = snapshot()
                        with self.case(kind=kind, create=create_if_missing, system=system, app=app_exists), mock.patch.object(
                            cfg_mod, "MACOS_TAILSCALE_APP_BIN", str(app_bin)
                        ), mock.patch("platform.system", return_value=system):
                            result = cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir, create_if_missing=create_if_missing)
                            after = snapshot()
                            if system != "Darwin" or not app_exists:
                                self.assertIsNone(result)
                                self.assertEqual(after, before, "nothing to do off macOS / without Tailscale.app")
                                continue
                            if kind in ("symlink-to-real-cli", "real-cli", "unrelated-script"):
                                self.assertIsNone(result)
                                self.assertEqual(after, before, "a file that is not ours was modified")
                                continue
                            if kind == "absent" and not create_if_missing:
                                self.assertIsNone(result)
                                self.assertEqual(after, ("absent",))
                                continue
                            self.assertEqual(result, shim)
                            self.assertFalse(shim.is_symlink(), "the crashing symlink must not survive")
                            self.assertTrue(os.access(str(shim), os.X_OK))
                            self.assertIn(f'exec "{app_bin}" "$@"', shim.read_text(encoding="utf-8"))
                            # idempotent
                            self.assertEqual(cfg_mod.ensure_macos_tailscale_cli_shim(bin_dir, create_if_missing=create_if_missing), shim)
                            self.assertEqual(snapshot(), after)


class TailscaleCliProperties(HermeticTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.tailscale_bin = "/fake/bin/tailscale"
        self.runs: List[List[str]] = []
        self.clock = {"now": 5000.0}
        self.patch_attr(time, "monotonic", lambda: self.clock["now"])

    def _cli(self, rc: int, stdout: str = "", delay: float = 0.0) -> None:
        real_sleep = time.sleep

        def fake_run(cmd: List[str], **kw: Any) -> Any:
            self.runs.append(list(cmd))
            if delay:
                real_sleep(delay)
            return completed(cmd, rc, stdout, "")

        self.allow("subprocess.run", fake_run)

    def test_a_cli_killed_by_any_signal_is_not_executed_again_inside_the_backoff_window(self) -> None:
        """a748de1: a Tailscale CLI that crashed (negative return code) was re-exec'd every ~30 s from several
        threads, flooding ReportCrash until the Mac became unresponsive. One crash now silences it for 15 minutes;
        an ordinary non-zero exit does not."""
        backoff = float(getattr(cfg_mod, "TAILSCALE_CRASH_BACKOFF_SEC", 900.0))
        rng = random.Random(15)
        for signum in range(1, 32):  # exhaustive over signal numbers
            reset_module_caches()
            self.runs.clear()
            self.clock["now"] += 10_000.0
            crashed_at = self.clock["now"]
            self._cli(-signum)
            with self.case(signal=signum):
                self.assertFalse(is_local_tailscale_running(max_cache_age_sec=0))
                self.assertEqual(len(self.runs), 1)
                for _ in range(20):
                    self.clock["now"] = crashed_at + rng.uniform(0.0, backoff - 1.0)
                    self.assertFalse(is_local_tailscale_running(max_cache_age_sec=0))
                    self.assertEqual(query_tailscale_nodes(), [])
                self.assertEqual(len(self.runs), 1, "crashing CLI was executed again inside the backoff window")
                self.clock["now"] = crashed_at + backoff + 1.0
                is_local_tailscale_running(max_cache_age_sec=0)
                self.assertEqual(len(self.runs), 2, "after the window the CLI may be tried again")

        for rc in (1, 2, 126, 127, 255):  # ordinary failures are not crashes
            reset_module_caches()
            self.runs.clear()
            self._cli(rc)
            with self.case(rc=rc):
                for expected_runs in range(1, 6):
                    self.assertFalse(is_local_tailscale_running(max_cache_age_sec=0))
                    self.assertEqual(len(self.runs), expected_runs)

    def test_tailscale_running_answer_is_cached_whatever_it_is_and_shared_between_threads(self) -> None:
        """8c471a9 + a748de1: `tailscale status --json` was spawned on every probe of every machine; N parallel
        probe threads launched N of them. The answer (also a negative one) is reused for 30 s and refreshed once."""
        outcomes = [
            (0, json.dumps({"BackendState": "Running"}), True),
            (0, json.dumps({"BackendState": "Stopped"}), False),
            (0, json.dumps({"BackendState": "NeedsLogin"}), False),
            (0, "this is not json", False),
            (0, "", False),
            (0, "[1, 2]", False),
            (1, "", False),
        ]
        for rc, stdout, expected in outcomes:  # exhaustive over the kinds of CLI answers
            reset_module_caches()
            self.runs.clear()
            self.clock["now"] += 1000.0
            start = self.clock["now"]
            self._cli(rc, stdout)
            with self.case(rc=rc, stdout=stdout):
                for step in range(60):
                    self.clock["now"] = start + step * 0.49  # stays inside the 30 s window
                    self.assertEqual(is_local_tailscale_running(), expected)
                self.assertEqual(len(self.runs), 1)
                self.clock["now"] = start + 31.0
                self.assertEqual(is_local_tailscale_running(), expected)
                self.assertEqual(len(self.runs), 2, "the cached answer must expire")

        for threads_n in (2, 4, 8, 16):
            reset_module_caches()
            self.runs.clear()
            self._cli(0, json.dumps({"BackendState": "Running"}), delay=0.02)
            results: List[bool] = []
            threads = [threading.Thread(target=lambda: results.append(is_local_tailscale_running())) for _ in range(threads_n)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            with self.case(threads=threads_n):
                self.assertEqual(results, [True] * threads_n)
                self.assertEqual(len(self.runs), 1)

    def test_tailscale_peers_are_only_reported_while_the_backend_is_running(self) -> None:
        """9ae967f: peers were parsed (and their 100.x addresses used) while Tailscale was installed but stopped
        or logged out. Peers exist only for `BackendState == "Running"`."""
        rng = random.Random(3)
        states: List[Optional[str]] = ["Running", "Stopped", "NeedsLogin", "NeedsMachineAuth", "Starting", "NoState", None]
        states += [rand_word(rng, 3, 9).capitalize() for _ in range(20)] + ["running", "RUNNING", " Running"]
        for state in states:
            reset_module_caches()
            payload: Dict[str, Any] = {
                "Self": {"HostName": "me", "DNSName": "me.tail1.ts.net.", "TailscaleIPs": [rand_cgnat_ip(rng)], "OS": "macOS"},
                "Peer": {
                    f"k{j}": {"HostName": f"peer{j}", "DNSName": f"peer{j}.tail1.ts.net.", "TailscaleIPs": [rand_cgnat_ip(rng)], "OS": "linux", "Online": True}
                    for j in range(rng.randint(1, 4))
                },
            }
            if state is not None:
                payload["BackendState"] = state
            self._cli(0, json.dumps(payload))
            with self.case(state=state):
                nodes = query_tailscale_nodes()
                if state in ("Running", None):
                    self.assertEqual(len(nodes), 1 + len(payload["Peer"]))
                else:
                    self.assertEqual(nodes, [])
                self.assertEqual(is_local_tailscale_running(max_cache_age_sec=0), state == "Running")

    def test_merge_upgrades_a_dotless_tailscale_host_and_keeps_a_configured_address(self) -> None:
        """188e9c7: a configured bare Tailscale name (`spark01`) was only replaced when it equalled the machine
        id, so MagicDNS never took over. Any host without a dot is upgraded; a full name or IP is the user's choice."""
        rng = random.Random(0x188E9C7)
        for i in range(300):
            short = "node" + rand_label(rng)
            machine_id = rng.choice([short, "id-" + rand_label(rng)])
            configured = rng.choice(["", short, "alias" + rand_label(rng), rand_cgnat_ip(rng), f"{short}.tail9.ts.net"])
            dns_name = rng.choice([f"{short}.tail{rng.randint(1, 99)}.ts.net", ""])
            ips = [rand_cgnat_ip(rng)] if rng.random() < 0.8 else []
            include_unlisted = rng.random() < 0.5
            stranger = "stranger" + rand_label(rng)
            cfg = FleetConfig(
                machines=[MachineConfig(id=machine_id, name="M", tailscale_host=configured, hostnames=[short], os="auto")],
                include_unlisted_tailscale_peers=include_unlisted,
            )
            nodes = [
                TailscaleNodeInfo(short, dns_name, list(ips), "linux", True, False),
                TailscaleNodeInfo(stranger, f"{stranger}.tail1.ts.net", [rand_cgnat_ip(rng)], "windows", True, False),
            ]
            with self.case(i=i, configured=configured, dns_name=dns_name, ips=ips, include_unlisted=include_unlisted):
                merged, _self_node = merge_tailscale_into_config(cfg, nodes)
                machine = merged.get_machine(machine_id)
                assert machine is not None
                if "." in configured:
                    self.assertEqual(machine.tailscale_host, configured)
                else:
                    self.assertEqual(machine.tailscale_host, dns_name or (ips[0] if ips else short))
                self.assertEqual(machine.os, "linux")
                self.assertEqual(merged.get_machine(stranger) is not None, include_unlisted)
                self.assertEqual(len(merged.machines), 2 if include_unlisted else 1)


class WslPathProperties(HermeticTestCase):
    @staticmethod
    def _component(rng: random.Random) -> str:
        return rng.choice(
            [rand_word(rng), rand_word(rng) + " " + rand_word(rng), "." + rand_word(rng), rand_word(rng) + ".txt", "données", "数据"]
        )

    def _linux_path(self, rng: random.Random) -> str:
        kind = rng.randrange(4)
        parts = "/".join(self._component(rng) for _ in range(rng.randint(1, 4)))
        if kind == 0:
            return "/"
        if kind == 1:
            return "~"
        if kind == 2:
            return "~/" + parts
        return "/" + parts

    @staticmethod
    def _distro(rng: random.Random) -> str:
        return rng.choice(["Ubuntu", "Ubuntu-24.04", "Debian", "kali-linux", "My Distro", "default", "openSUSE-Leap-15.6"])

    def test_wsl_uri_round_trip_and_unc_equivalence(self) -> None:
        """acd21c9: paths inside a Windows PC's WSL distro (`wsl://<distro>/...`, `\\\\wsl.localhost\\<distro>\\...`,
        `\\\\wsl$\\...`) must name the same `(distro, linux path)` however they are spelled, or file operations and
        commands land on the Windows side instead of inside WSL."""
        rng = random.Random(0xACD21C9)
        for i in range(500):
            distro, path = self._distro(rng), self._linux_path(rng)
            uri = format_wsl_path(distro, path)
            with self.case(i=i, distro=distro, path=path, uri=uri):
                self.assertEqual(parse_wsl_path(uri), (distro, path))
                self.assertEqual(parse_wsl_path(rand_case(rng, "wsl://") + uri[len("wsl://") :]), (distro, path))
                if path.startswith("/"):
                    for prefix in ("\\\\wsl.localhost\\", "\\\\wsl$\\", "//wsl.localhost/", "\\\\WSL.LocalHost\\"):
                        tail = "" if path == "/" else path
                        unc = prefix + distro + (tail.replace("/", "\\") if "\\" in prefix else tail)
                        self.assertEqual(parse_wsl_path(unc), (distro, path), unc)
                    # redundant separators, backslashes and a trailing slash do not change the target
                    messy = "wsl://" + distro + "".join(
                        rng.choice(["/", "//", "\\", "/\\/"]) + seg for seg in path.split("/") if seg
                    ) + rng.choice(["", "/", "\\"])
                    if path == "/":
                        messy = "wsl://" + distro + rng.choice(["/", "//", "\\"])
                    self.assertEqual(parse_wsl_path(messy), (distro, path), messy)

        for i in range(200):
            plain = rng.choice(
                [
                    "/" + "/".join(self._component(rng) for _ in range(rng.randint(0, 3))),
                    "~/" + self._component(rng),
                    f"{rng.choice('CDY')}:/" + self._component(rng),
                    f"{rng.choice('CDY')}:\\" + self._component(rng),
                    "\\\\fileserver\\share\\" + self._component(rng),
                    "wsl:/Ubuntu/home",
                    "wsl://",
                    "wsl:///home",
                    "\\\\wsl.localhost\\",
                    "",
                    "   ",
                    self._component(rng),
                ]
            )
            with self.case(i=i, path=plain):
                self.assertIsNone(parse_wsl_path(plain))

    def test_windows_drive_letter_mapped_to_wsl_resolves_into_the_distro(self) -> None:
        """acd21c9: a Windows drive letter that is really a WSL mapping (`Y:` -> `\\\\wsl.localhost\\Ubuntu`) must
        resolve to `(distro, linux path)` for every spelling of the mapping and of the path; other letters do not."""
        rng = random.Random(0xD21)
        for i in range(400):
            distro = rng.choice(["Ubuntu", "Ubuntu-24.04", "Debian", "kali-linux"])
            root = rng.choice(["/", "/home/" + rand_word(rng), "/srv/" + rand_word(rng) + "/" + rand_word(rng)])
            letter = rng.choice("DEFGHXYZ")
            spec = rng.choice(
                [
                    f"wsl://{distro}{root}",
                    f"\\\\wsl.localhost\\{distro}" + ("" if root == "/" else root.replace("/", "\\")),
                    f"\\\\wsl$\\{distro}" + ("" if root == "/" else root.replace("/", "\\")),
                    f"{distro}:{root}",
                    f"{distro}{root}" if root != "/" else distro,
                ]
            )
            key = rng.choice([letter, letter.lower(), letter + ":", letter.lower() + ":\\", f" {letter}:/ "])
            drives = {key: spec}
            sub_parts = [rand_word(rng) for _ in range(rng.randint(0, 3))]
            sep = rng.choice(["/", "\\"])
            typed_letter = rng.choice([letter, letter.lower()])
            raw = typed_letter + ":" + (sep + sep.join(sub_parts) if sub_parts else rng.choice(["", sep]))
            expected_path = (root.rstrip("/") + "/" + "/".join(sub_parts)) if sub_parts else root
            with self.case(i=i, drives=drives, raw=raw):
                self.assertEqual(resolve_windows_wsl_drive_alias("pc", raw, wsl_drives=drives), (distro, expected_path))
                self.assertEqual(resolve_windows_wsl_drive_alias("pc", "  " + raw, wsl_drives=drives), (distro, expected_path))
                other = rng.choice([c for c in "CDEFGHXYZ" if c != letter])
                self.assertIsNone(resolve_windows_wsl_drive_alias("pc", other + raw[1:], wsl_drives=drives))
                self.assertIsNone(resolve_windows_wsl_drive_alias("pc", typed_letter + ":" + rand_word(rng), wsl_drives=drives))
                self.assertIsNone(resolve_windows_wsl_drive_alias("pc", "/".join(sub_parts) or "relative", wsl_drives=drives))
                self.assertIsNone(resolve_windows_wsl_drive_alias("pc", raw, wsl_drives={}))


class MountedFolderMappingProperties(HermeticTestCase):
    def test_a_folder_under_remotecomputers_maps_through_its_most_specific_mount(self) -> None:
        """dbd5f5c + 555f647 + ce04ae0: a working directory under `~/RemoteComputers` was mapped through whichever
        registry entry came first (a parent could win over the nested drive), drive roots lost their slash (`C:`),
        `/` roots doubled it, the permanent container entry swallowed unmounted children, and registry keys
        written through a symlinked root never matched. The longest mount prefix wins and joins with one slash."""
        rng = random.Random(0xDBD5F5C)
        for i in range(60):
            real_root = self.sandbox / f"vol{i}" / "RemoteComputers"
            real_root.mkdir(parents=True)
            link_root = self.sandbox / f"link{i}"
            link_root.symlink_to(real_root)
            via_link = rng.random() < 0.5
            key_root = link_root if via_link else real_root

            user = rand_label(rng)
            win_home = f"C:/Users/{user}"
            posix_home = f"/home/{user}"
            letters = rng.sample("CDEFGHIJKL", rng.randint(1, 5))
            wsl_letter = rng.choice("XYZ")
            entries: List[Any] = [
                (key_root / "pc", {"machine_id": "pc", "remote_root": win_home, "container_only": "1"}, None),
                (key_root / "spark", {"machine_id": "spark", "remote_root": posix_home, "container_only": "1"}, None),
                (key_root / "spark" / "Home", {"machine_id": "spark", "remote_root": posix_home}, posix_home),
                (key_root / "spark" / "data", {"machine_id": "spark", "remote_root": "/data"}, "/data"),
                (key_root / "spark" / "rootfs", {"machine_id": "spark", "remote_root": "/"}, ""),
                (
                    key_root / "pc" / wsl_letter,
                    {"machine_id": "pc", "remote_root": "wsl://Ubuntu/", "wsl_distro": "Ubuntu"},
                    "wsl://Ubuntu",
                ),
            ]
            for letter in letters:
                entries.append((key_root / "pc" / letter, {"machine_id": "pc", "remote_root": f"{letter}:/"}, f"{letter}:"))
            # An old-style direct mount with another mount nested inside it: the nested one must win.
            entries.append((key_root / "nas", {"machine_id": "nas", "remote_root": "/export"}, "/export"))
            entries.append((key_root / "nas" / "media", {"machine_id": "nas", "remote_root": "/mnt/media"}, "/mnt/media"))
            shuffled = list(entries)
            rng.shuffle(shuffled)  # the answer must not depend on registry order
            save_mounts_registry({str(path): info for path, info, _prefix in shuffled})

            for _ in range(12):
                path, info, prefix = rng.choice(entries)
                rel = [rng.choice([rand_word(rng), "My Folder", "数据", "a.b"]) for _ in range(rng.randint(0, 3))]
                # The harness may be started through the symlink or through the real path.
                walk_root = rng.choice([link_root, real_root])
                cwd = walk_root.joinpath(*path.relative_to(key_root).parts, *rel)
                with self.case(i=i, via_link=via_link, mount=str(path), info=info, rel=rel, cwd=str(cwd)):
                    state = detect_mounted_machine_path(cwd)
                    if prefix is None:  # the permanent container folder itself
                        if rel:
                            if rel[0] in letters or rel[0] in ("Home", "data", "rootfs", wsl_letter):
                                continue  # happens to be a real nested mount
                            self.assertIsNone(state, "a container entry must never claim an unmounted child")
                        else:
                            assert state is not None
                            self.assertEqual((state.machine_id, state.remote_path), (info["machine_id"], info["remote_root"]))
                        continue
                    assert state is not None
                    self.assertEqual(state.machine_id, info["machine_id"])
                    if rel:
                        self.assertEqual(state.remote_path, prefix + "/" + "/".join(rel))
                    else:
                        self.assertEqual(state.remote_path, info["remote_root"])
                    self.assertNotIn("//", state.remote_path.replace("wsl://", "", 1))
                    self.assertEqual(load_active_project(cwd).remote_path, state.remote_path)  # type: ignore[union-attr]

    def test_an_unresolvable_working_directory_yields_no_project_instead_of_a_crash(self) -> None:
        """ce04ae0: `Path.cwd().resolve()` raised when the harness was started in a deleted folder or on a dead
        mount, crashing project detection. Every lookup answers "no project" instead."""
        errors = [
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
            PermissionError(errno.EACCES, "Permission denied"),
            OSError(errno.ESTALE, "Stale NFS file handle"),
            OSError(errno.ETIMEDOUT, "Operation timed out"),
            OSError(errno.EIO, "Input/output error"),
        ]
        save_mounts_registry({str(self.sandbox / "rc" / "pc" / "C"): {"machine_id": "pc", "remote_root": "C:/"}})
        for exc in errors:  # exhaustive over the failure kinds seen in the field
            with self.case(error=repr(exc)), mock.patch.object(Path, "cwd", side_effect=exc):
                self.assertIsNone(find_workspace_marker())
                self.assertIsNone(detect_mounted_machine_path())
                self.assertIsNone(load_active_project())


if __name__ == "__main__":
    unittest.main()
