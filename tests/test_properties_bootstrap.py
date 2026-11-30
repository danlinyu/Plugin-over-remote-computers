"""Property tests distilled from the bug history of the one-time setup wizard (`remote_fleet.bootstrap`):
Home-LAN discovery and the Tailscale installer helpers. The LAN is simulated: name resolution, TCP ports,
reverse DNS and the `ssh ... hostname` identification probe are all fakes."""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
import random
import re
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import FakeSocket, HermeticTestCase, completed, is_ipv4_literal, rand_word  # noqa: E402

from remote_fleet import bootstrap as boot_mod  # noqa: E402
from remote_fleet.bootstrap import (  # noqa: E402
    ensure_macos_tailscale_connected,
    probe_home_lan_candidates,
    resolve_latest_macos_tailscale_pkg_url,
)

CGNAT = ipaddress.ip_network("100.64.0.0/10")
SPARKS = ("spark01", "spark03", "spark04")


class FakeLan:
    """A /24 home network: which names resolve, which (ip, port) pairs accept TCP, and how hosts identify."""

    def __init__(self, case: HermeticTestCase) -> None:
        self.dns: Dict[str, str] = {}
        self.open: Set[Tuple[str, int]] = set()
        self.rdns: Dict[str, str] = {}
        self.ssh_names: Dict[str, Any] = {}
        self.lookups: List[str] = []
        self.connects: List[Tuple[str, int]] = []
        self.ssh_runs: List[str] = []
        case.allow("socket.gethostbyname", self.gethostbyname)
        case.allow("socket.create_connection", self.create_connection)
        case.allow("socket.gethostbyaddr", self.gethostbyaddr)
        case.allow("socket.socket.sendto", self.no_udp)  # NetBIOS name query: nobody answers
        case.allow("subprocess.run", self.run)

    def gethostbyname(self, host: str) -> str:
        self.lookups.append(host)
        if is_ipv4_literal(host):
            return host
        if host in self.dns:
            return self.dns[host]
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    def create_connection(self, address: Tuple[str, int], timeout: Any = None, **kw: Any) -> FakeSocket:
        self.connects.append((str(address[0]), int(address[1])))
        if (str(address[0]), int(address[1])) in self.open:
            return FakeSocket(str(address[0]), int(address[1]))
        raise socket.timeout("timed out")

    def gethostbyaddr(self, ip: str) -> Tuple[str, List[str], List[str]]:
        if ip in self.rdns:
            return self.rdns[ip], [], [ip]
        raise socket.herror(1, "Unknown host")

    @staticmethod
    def no_udp(*args: Any, **kwargs: Any) -> int:
        raise OSError(65, "No route to host")

    def run(self, cmd: List[str], **kwargs: Any) -> Any:
        argv = [str(c) for c in cmd]
        assert os.path.basename(argv[0]) == "ssh" and argv[-1] == "hostname", argv
        ip = argv[-2].split("@")[-1]
        self.ssh_runs.append(ip)
        outcome = self.ssh_names.get(ip, completed(argv, 255, "", "Permission denied"))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if not isinstance(outcome, str) else completed(argv, 0, outcome + "\n", "")

    def touched(self) -> Set[str]:
        return set(self.lookups) | {ip for ip, _port in self.connects}


class LanDiscoveryProperties(HermeticTestCase):
    def test_lan_discovery_survives_any_device_and_never_reaches_for_tailscale_without_it(self) -> None:
        """9ae967f + 132f679 + a713e10: the Home-LAN scan crashed with `TimeoutExpired` on one device that accepts
        port 22 but never answers (192.168.68.100); it probed the PC's 100.x Tailscale address on a Mac without
        Tailscale; a PC that merely resolved counted as "alive"; and the whole /24 was scanned although
        everything had been found. For any network: no crash, machines are only reported where a port really
        answered, no Tailscale address is touched without Tailscale, and no scan runs once nothing is missing."""
        rng = random.Random(0xA713)
        prefix = "192.168.68"
        self.patch_attr(boot_mod, "_get_local_private_ipv4", lambda: f"{prefix}.50")
        for i in range(40):
            lan = FakeLan(self)
            tailscale_running = rng.random() < 0.4
            found_by_name: Dict[str, str] = {}
            for n, slot in enumerate(SPARKS):
                if rng.random() < 0.7:
                    ip = f"{prefix}.{60 + n}"
                    lan.dns[f"{slot}.local"] = ip
                    lan.open.add((ip, 22))
                    found_by_name[slot] = ip
            pc_state = rng.choice(["ssh", "no-ssh", "resolves-only", "absent"])
            pc_ip = f"{prefix}.70"
            if pc_state == "ssh":
                lan.open.add((pc_ip, 22))
            elif pc_state == "no-ssh":
                lan.open.add((pc_ip, rng.choice([445, 3389, 135])))
            elif pc_state == "resolves-only":
                lan.dns["danlin-hud.local"] = f"{prefix}.71"
            strangers: Dict[str, Any] = {}
            for last in rng.sample(range(100, 250), rng.randint(0, 6)):
                ip = f"{prefix}.{last}"
                lan.open.add((ip, 22))
                strangers[ip] = rng.choice(
                    [
                        subprocess.TimeoutExpired(["ssh"], 4),
                        OSError("ssh: exec failed"),
                        completed(["ssh"], 255, "", "Permission denied (publickey)"),
                        "printer-" + rand_word(rng),
                        "nas",
                    ]
                )
            lan.ssh_names.update(strangers)
            late_spark: Optional[str] = None
            missing = [s for s in SPARKS if s not in found_by_name]
            if missing and rng.random() < 0.6:  # a Spark that only shows up in the subnet scan
                late_spark = rng.choice(missing)
                ip = f"{prefix}.{90 + SPARKS.index(late_spark)}"
                lan.open.add((ip, 22))
                lan.ssh_names[ip] = late_spark.upper() + "\r"
            with self.case(i=i, found_by_name=found_by_name, pc_state=pc_state, strangers={k: repr(v) for k, v in strangers.items()},
                           late_spark=late_spark, tailscale_running=tailscale_running):
                found, pc_no_ssh = probe_home_lan_candidates(ssh_user="danlinyu", tailscale_running=tailscale_running)
                for slot, (_name, ip) in found.items():
                    self.assertIn((ip, 22), lan.open, f"{slot} reported at an address that never answered SSH")
                for slot, ip in found_by_name.items():
                    self.assertEqual(found[slot][1], ip)
                if late_spark:
                    self.assertEqual(found[late_spark][1], f"{prefix}.{90 + SPARKS.index(late_spark)}")
                self.assertEqual("pc" in found, pc_state == "ssh")
                if pc_state == "no-ssh":
                    self.assertEqual(pc_no_ssh, (pc_ip, pc_ip))
                elif pc_state in ("resolves-only", "absent"):
                    self.assertIsNone(pc_no_ssh, "a PC that only resolves is not alive")
                if not tailscale_running:
                    for target in lan.touched():
                        self.assertFalse(is_ipv4_literal(target) and ipaddress.ip_address(target) in CGNAT, f"touched {target}")
                scanned = any(ip == f"{prefix}.200" for ip, _port in lan.connects)
                nothing_missing = not missing and pc_state in ("ssh", "no-ssh")
                self.assertEqual(scanned, not nothing_missing, "the /24 scan runs exactly when something is missing")
                if nothing_missing:
                    self.assertEqual(lan.ssh_runs, [])


class TailscaleInstallerProperties(HermeticTestCase):
    def test_the_newest_tailscale_package_is_chosen_numerically_and_a_valid_url_always_comes_back(self) -> None:
        """132f679 + a713e10: the installer took the FIRST package name on the index page (an old one), and a
        blocked or hung download of the index crashed the wizard. The result is always a well-formed package URL:
        the numerically newest version on the page, or the built-in fallback."""
        rng = random.Random(0x7A11)
        shape = re.compile(r"^https://pkgs\.tailscale\.com/stable/Tailscale-(\d+(?:\.\d+)+)-macos\.pkg$")
        for i in range(300):
            versions = [f"1.{rng.randint(0, 120)}.{rng.randint(0, 20)}" for _ in range(rng.randint(0, 8))]
            page = "<html>" + "".join(
                rng.choice(['<a href="Tailscale-{v}-macos.pkg">', "Tailscale-{v}-macos.pkg ", "<li>Tailscale-{v}-macos.pkg.sha256</li>"]).format(v=v)
                for v in versions
            ) + "Tailscale-latest-macos.pkg tailscale-setup-1.999.0.exe</html>"
            outcome = rng.choice(["page", "page", "page", "http-error", "timeout", "no-curl", "empty"])

            def fake_run(cmd: List[str], **kw: Any) -> Any:
                self.assertEqual(os.path.basename(cmd[0]), "curl")
                self.assertIn("timeout", kw)
                if outcome == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 15)
                if outcome == "no-curl":
                    raise FileNotFoundError(2, "curl")
                if outcome == "http-error":
                    return completed(cmd, 22, "", "curl: (22) The requested URL returned error: 403")
                return completed(cmd, 0, "" if outcome == "empty" else page, "")

            self.allow("subprocess.run", fake_run)
            with self.case(i=i, versions=versions, outcome=outcome):
                url = resolve_latest_macos_tailscale_pkg_url()
                match = shape.match(url)
                assert match is not None, url
                if outcome == "page" and versions:
                    newest = max(versions, key=lambda v: tuple(int(p) for p in v.split(".")))
                    self.assertEqual(tuple(int(p) for p in match.group(1).split(".")), tuple(int(p) for p in newest.split(".")))

    def test_checking_tailscale_never_brings_it_up(self) -> None:
        """9ae967f: the wizard ran `tailscale up` whenever Tailscale was installed but not connected, forcing a
        VPN login (and blocking) on Macs meant to stay LAN-only. The check only ever asks for `status`."""
        states = ["Running", "Stopped", "NeedsLogin", "Starting", "NoState", ""]
        failures: List[Any] = [None, subprocess.TimeoutExpired(["tailscale"], 3), OSError("boom"), "not json", 1]
        self.patch_attr(boot_mod, "find_tailscale_binary", lambda: "/fake/bin/tailscale")
        for state in states:  # exhaustive: 6 x 5 x 2
            for failure in failures:
                for quiet in (True, False):
                    calls: List[List[str]] = []

                    def fake_run(cmd: List[str], **kw: Any) -> Any:
                        calls.append(list(cmd))
                        if isinstance(failure, BaseException):
                            raise failure
                        if failure == "not json":
                            return completed(cmd, 0, "<html>", "")
                        return completed(cmd, failure or 0, json.dumps({"BackendState": state}), "")

                    self.allow("subprocess.run", fake_run)
                    with self.case(state=state, failure=repr(failure), quiet=quiet), contextlib.redirect_stdout(io.StringIO()):
                        connected = ensure_macos_tailscale_connected(quiet_if_missing=quiet)
                        self.assertEqual(connected, state == "Running" and failure is None)
                        self.assertEqual(calls, [["/fake/bin/tailscale", "status", "--json"]])


if __name__ == "__main__":
    unittest.main()
