"""Invariants of the pure helpers: Tailscale address classification, mount-path normalisation, the
`/sbin/mount` parser, WSL path forms, config round trips, alias lookup and self detection.

Exhaustive over a finite domain where one exists, otherwise seeded-random (the seed and case count are in
each test). Nothing here touches the real home directory or any real mount.

Underscore-prefixed `remote_fleet` names used: `mac_integration._is_slurm_machine`.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import os
from pathlib import Path
import random
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple
import unicodedata
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import _simworld as S  # noqa: E402
from remote_fleet import config as cfg_mod  # noqa: E402
from remote_fleet import mount as mount_mod  # noqa: E402
from remote_fleet.config import (  # noqa: E402
    FleetConfig,
    MachineConfig,
    TailscaleNodeInfo,
    default_home_fleet_config,
    format_wsl_path,
    is_self_machine,
    is_tailscale_only_host,
    parse_wsl_path,
    resolve_windows_wsl_drive_alias,
    save_mounts_registry,
)
from remote_fleet.mac_integration import _is_slurm_machine  # noqa: E402
from remote_fleet.mount import (  # noqa: E402
    is_mounted,
    normalize_mount_path,
    parse_macos_mount_output,
    safe_lexical_resolve,
)

NAME_PIECES = ["X10 Pro", "RemoteComputers", "pc", "C", "My (old) Disk", "(2)", "caf\u00e9", "cafe\u0301", "\u65e5\u672c\u8a9e",
               "turn on", "on", "x  y", "close)paren", "open(paren", "a,b", "Macintosh HD - Data", "\u00c5ngstro\u0308m"]


def random_mount_point(rng: random.Random, prefix: str = "") -> str:
    return prefix + "".join("/" + rng.choice(NAME_PIECES) for _ in range(rng.randint(1, 4)))


class TailscaleOnlyHostTests(unittest.TestCase):
    def test_every_first_and_second_octet(self) -> None:
        """Exhaustive: all 65,536 (first, second) octet pairs x 3 host parts."""
        net = ipaddress.ip_network("100.64.0.0/10")
        for a in range(256):
            for b in range(256):
                want = a == 100 and 64 <= b <= 127
                for tail in ("0.1", "255.255", "7.200"):
                    host = f"{a}.{b}.{tail}"
                    if is_tailscale_only_host(host) != want:
                        self.fail(f"{host}: expected {want}")
                if a in (99, 100, 101):
                    self.assertEqual(ipaddress.ip_address(f"{a}.{b}.3.4") in net, want)
                    self.assertEqual(is_tailscale_only_host(f"  {a}.{b}.3.4. "), want, "whitespace / trailing dot")

    def test_names_and_malformed_strings(self) -> None:
        for host in ("pc.tail1234.ts.net", "PC.Tail1234.TS.NET", "pc.tail1234.ts.net.", "  a.b.ts.net  ", "x.ts.net"):
            self.assertTrue(is_tailscale_only_host(host), host)
        for host in ("", "   ", ".", "ts.net", "xts.net", "pc.ts.net.evil.com", "pc.ts.netx", "pc.local", "pc",
                     "100.64.0", "100.64", "100", "100.64.0.1.2", "100.64.0.x", "100.64..1", "100.64.0.1:22",
                     "[100.64.0.1]", "100.64.0.1/10", "-100.64.0.1", "0x64.64.0.1", "fe80::1%en0", "::ffff:100.64.0.1",
                     "192.168.68.70", "10.64.0.1", "hawk.example.edu"):
            self.assertFalse(is_tailscale_only_host(host), host)
        self.assertFalse(is_tailscale_only_host(None))  # type: ignore[arg-type]


class MountPathTests(unittest.TestCase):
    def test_normalize_mount_path_is_idempotent_and_merges_nfc_with_nfd(self) -> None:
        """Seeded random, 2,000 paths (seed 20261130)."""
        rng = random.Random(20261130)
        for _ in range(2000):
            mp = random_mount_point(rng, rng.choice(["", "/Volumes", "/private/tmp/x", "/Users/u/Remote Computers"]))
            cut = mp.rfind("/")  # (not the leading slash: POSIX keeps a leading "//" distinct from "/")
            noisy = mp[:cut] + rng.choice(["/", "//", "/./"]) + mp[cut + 1:] if cut > 0 else mp
            noisy += rng.choice(["", "/", "/.", "//"])
            for form in (mp, noisy, unicodedata.normalize("NFD", mp), unicodedata.normalize("NFC", noisy)):
                once = normalize_mount_path(form)
                self.assertEqual(normalize_mount_path(once), once)
                self.assertEqual(once, unicodedata.normalize("NFC", once))
            self.assertEqual(normalize_mount_path(unicodedata.normalize("NFD", mp)),
                             normalize_mount_path(unicodedata.normalize("NFC", mp)))
            self.assertEqual(normalize_mount_path(noisy), normalize_mount_path(mp))

    def test_safe_lexical_resolve_resolves_parents_but_never_touches_the_leaf(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw).resolve()
            real = tmp / "Ext SSD" / "Remote Computers"
            (real / "pc" / "C").mkdir(parents=True)
            (tmp / "elsewhere").mkdir()
            os.symlink(str(tmp / "Ext SSD"), str(tmp / "link"))  # like ~/RemoteComputers -> /Volumes/X10 Pro/...
            os.symlink(str(tmp / "elsewhere"), str(real / "pc" / "Home"))  # leaf is itself a symlink
            os.symlink(str(tmp / "nowhere"), str(real / "pc" / "dangling"))
            cases = {
                tmp / "link" / "Remote Computers" / "pc" / "C": real / "pc" / "C",
                tmp / "link" / "Remote Computers" / "pc" / "Home": real / "pc" / "Home",  # NOT followed
                tmp / "link" / "Remote Computers" / "pc" / "dangling": real / "pc" / "dangling",
                tmp / "link" / "Remote Computers" / "pc" / "missing": real / "pc" / "missing",
                tmp / "link" / "Remote Computers" / "pc" / "C" / ".." / "D": real / "pc" / "D",
                real / "pc" / "C": real / "pc" / "C",
            }
            for given, want in cases.items():
                with self.subTest(given=str(given)):
                    with S.FsSpy() as spy:
                        got = safe_lexical_resolve(given)
                    self.assertEqual(got, want)
                    leaf_forms = {str(want), os.path.abspath(str(given))}
                    self.assertEqual(leaf_forms & spy.paths(), set(), "the leaf itself was stat'ed / readlink'ed")
                    self.assertEqual(safe_lexical_resolve(got), got, "not idempotent")
            self.assertEqual(safe_lexical_resolve(Path("/")), Path("/"))
            with patch.dict(os.environ, {"HOME": str(tmp / "link")}):
                self.assertEqual(safe_lexical_resolve(Path("~/Remote Computers/pc")), real / "pc")

    def test_mount_table_parser_round_trips_awkward_mount_points(self) -> None:
        """Seeded random, 600 tables of 1-6 lines (seed 7): spaces, parentheses, commas, ' on ', NFC and NFD."""
        rng = random.Random(7)
        devices = ["/dev/disk3s1s1", "127.0.0.1:/", "localhost:/Fleet-pc-C", "map auto_home", "devfs",
                   "//u@nas._smb._tcp.local/Media Share", "/dev/disk5s1"]
        options = ["apfs, sealed, local, read-only, journaled", "nfs, nodev, nosuid, mounted by me",
                   "autofs, automounted, nobrowse", "smbfs, nodev, nosuid, mounted by u", "apfs, local, nodev", ""]
        for _ in range(600):
            want: Dict[str, str] = {}
            lines: List[str] = []
            for _n in range(rng.randint(1, 6)):
                mp = random_mount_point(rng, rng.choice(["", "/Volumes", "/Users/u/RemoteComputers"]))
                opts = rng.choice(options)
                want[mp] = opts
                lines.append(f"{rng.choice(devices)} on {mp} ({opts})" + rng.choice(["", " ", "\r"]))
            got = parse_macos_mount_output("\n".join(lines) + rng.choice(["", "\n", "\n\n"]))
            self.assertEqual(got, want, lines)
        real = (
            "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
            "devfs on /dev (devfs, local, nobrowse)\n"
            "map auto_home on /System/Volumes/Data/home (autofs, automounted, nobrowse)\n"
            "/dev/disk5s1 on /Volumes/X10 Pro (apfs, local, nodev, nosuid, journaled, noowners)\n"
            "127.0.0.1:/ on /Volumes/X10 Pro/MovedFromInternal/Projects/RemoteComputers/pc/C (nfs, nodev, nosuid, mounted by u)\n"
        )
        self.assertEqual(sorted(parse_macos_mount_output(real)), [
            "/", "/System/Volumes/Data/home", "/Volumes/X10 Pro",
            "/Volumes/X10 Pro/MovedFromInternal/Projects/RemoteComputers/pc/C", "/dev",
        ])
        self.assertEqual(parse_macos_mount_output("garbage\n\nno parens on /x\n"), {})

    @unittest.expectedFailure
    def test_P1_mount_table_parser_with_a_device_name_containing_on(self) -> None:
        """Invariant: every `/sbin/mount` line parses to its real mount point.
        Counterexample: the DEVICE contains ' on ' (an SMB share called "Photos on NAS"):
        `//u@nas/Photos on NAS on /Volumes/Photos on NAS (smbfs, ...)` parses to the mount point
        "NAS on /Volumes/Photos on NAS" because the regex splits at the first ' on '.
        Consequence: `is_mounted("/Volumes/Photos on NAS")` is False; a mount root placed on such a volume
        makes the watcher report `waiting_for_volume` forever. (Local disks, rclone's `127.0.0.1:/` and
        autofs never have ' on ' in the device, so this is rare.)
        Fix: anchor the mount point at the first ' on /': `^.+?\\s+on\\s+(/.*)\\s+\\(([^()]*)\\)\\s*$`."""
        line = "//u@nas._smb._tcp.local/Photos on NAS on /Volumes/Photos on NAS (smbfs, nodev, nosuid, mounted by u)"
        self.assertEqual(list(parse_macos_mount_output(line)), ["/Volumes/Photos on NAS"])

    def test_is_mounted_agrees_with_the_mount_table(self) -> None:
        """Seeded random, 300 tables x ~10 queries each (seed 11); the table is injected, nothing real is read."""
        rng = random.Random(11)
        with tempfile.TemporaryDirectory() as raw:
            prefix = str(Path(raw).resolve())
            for _ in range(300):
                table = {random_mount_point(rng, prefix): "nfs, nodev, nosuid" for _n in range(rng.randint(0, 4))}
                table["/"] = "apfs, sealed, local"
                # the kernel may report either Unicode form
                table = {(unicodedata.normalize("NFD", k) if rng.random() < 0.5 else k): v for k, v in table.items()}
                norm_keys = {normalize_mount_path(k) for k in table}
                queries = []
                for key in list(table) + [random_mount_point(rng, prefix) for _n in range(2)]:
                    queries += [key, unicodedata.normalize("NFC", key), unicodedata.normalize("NFD", key),
                                key + "/", key + "/child", os.path.dirname(key) or "/", key + "x",
                                key.replace("/", "/./", 1)]
                with patch("remote_fleet.mount.get_macos_mount_table", new=lambda: table):
                    for q in queries:
                        want = normalize_mount_path(os.path.abspath(q)) in norm_keys
                        self.assertEqual(is_mounted(Path(q)), want, (q, sorted(table)))


class WslPathTests(unittest.TestCase):
    DISTROS = ["Ubuntu", "Ubuntu-22.04", "Debian", "kali-linux", "docker-desktop", "openSUSE-Leap-15.5"]
    PATHS = ["/", "/home/u", "/home/u/my proj", "/mnt/c/Users", "/srv/data.v2/a-b_c", "/caf\u00e9/\u65e5\u672c", "~", "~/proj",
             "~/a/b c/d", "/~weird", "/a/~/b"]

    def test_format_then_parse_round_trips(self) -> None:
        """Exhaustive over 6 distros x 11 canonical paths x 4 spellings."""
        for distro, path in itertools.product(self.DISTROS, self.PATHS):
            uri = format_wsl_path(distro, path)
            self.assertTrue(uri.startswith("wsl://"))
            self.assertEqual(parse_wsl_path(uri), (distro, path))
            self.assertEqual(parse_wsl_path("WSL://" + uri[6:]), (distro, path))
            self.assertEqual(parse_wsl_path("  " + uri + "  "), (distro, path))
            self.assertEqual(format_wsl_path(*parse_wsl_path(uri)), uri)  # type: ignore[misc]
            if path.startswith("/"):
                win = path.replace("/", "\\")
                for unc in (f"\\\\wsl.localhost\\{distro}{win}", f"\\\\wsl$\\{distro}{win}", f"//WSL.LOCALHOST/{distro}{path}"):
                    self.assertEqual(parse_wsl_path(unc), (distro, path), unc)

    def test_messy_spellings_canonicalise_to_a_fixed_point(self) -> None:
        for raw, want in {
            "wsl://Ubuntu": ("Ubuntu", "~"),
            "wsl://Ubuntu/": ("Ubuntu", "/"),
            "wsl://Ubuntu//home//u/": ("Ubuntu", "/home/u"),
            "wsl://Ubuntu\\home\\u": ("Ubuntu", "/home/u"),
            "wsl://Ubuntu/~/": ("Ubuntu", "~"),
            "wsl://Ubuntu/~//x/": ("Ubuntu", "~/x"),
            "\\\\wsl.localhost\\Ubuntu": ("Ubuntu", "/"),
            "\\\\wsl$\\Ubuntu\\": ("Ubuntu", "/"),
            "//wsl$/Ubuntu//etc///": ("Ubuntu", "/etc"),
        }.items():
            self.assertEqual(parse_wsl_path(raw), want, raw)
            canon = format_wsl_path(*want)
            self.assertEqual(parse_wsl_path(canon), want, canon)

    def test_non_wsl_paths_are_rejected(self) -> None:
        for raw in ("", "   ", "/home/u", "~/proj", "C:/Users/u", "C:\\Users\\u", "Y:", "\\\\server\\share\\x",
                    "//server/share", "//wsl.localhostX/Ubuntu/x", "//wslX/Ubuntu", "wsl:/Ubuntu/x", "wsl:Ubuntu",
                    "xwsl://Ubuntu/x", "wsl://", "wsl:///home/u", "\\\\wsl.localhost\\", "\\\\wsl$", "ssh://host/x"):
            self.assertIsNone(parse_wsl_path(raw), raw)
        self.assertIsNone(parse_wsl_path(None))  # type: ignore[arg-type]

    def test_windows_drive_alias_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as raw, patch.dict(os.environ, {"REMOTE_FLEET_CONFIG_DIR": raw}):
            drives = {"y": "Ubuntu", "Z:": "Debian:/home/d", "W:\\": "wsl://Kali/srv", "Q": "\\\\wsl.localhost\\Alpine"}
            cases: Dict[str, Optional[Tuple[str, str]]] = {
                "Y:/home/u/p": ("Ubuntu", "/home/u/p"),
                "y:\\home\\u": ("Ubuntu", "/home/u"),
                "Y:": ("Ubuntu", "/"),
                "Y:/": ("Ubuntu", "/"),
                "Z:/x y": ("Debian", "/home/d/x y"),
                "Z:": ("Debian", "/home/d"),
                "W:/a": ("Kali", "/srv/a"),
                "Q:\\etc": ("Alpine", "/etc"),
                "C:/Users/u": None,
                "Y:home": None,
                "YY:/x": None,
                "/home/u": None,
                "wsl://Ubuntu/x": None,
                ":/x": None,
                "": None,
            }
            for raw_path, want in cases.items():
                got = resolve_windows_wsl_drive_alias("pc", raw_path, wsl_drives=drives)
                self.assertEqual(got, want, raw_path)
                if got is not None:
                    self.assertEqual(parse_wsl_path(format_wsl_path(*got)), got)
            # a mapping recorded by a real mount is honoured too, and only for its own machine
            save_mounts_registry({
                "/x/pc/V": {"machine_id": "pc", "remote_root": "wsl://Fedora/", "wsl_distro": "Fedora", "wsl_root": "/",
                            "windows_drive": "V:"},
                "/x/pc": {"machine_id": "pc", "remote_root": "C:/Users/u", "container_only": "1"},
            })
            self.assertEqual(resolve_windows_wsl_drive_alias("pc", "V:/opt"), ("Fedora", "/opt"))
            self.assertIsNone(resolve_windows_wsl_drive_alias("other-pc", "V:/opt"))


class ConfigRoundTripTests(unittest.TestCase):
    @staticmethod
    def _random_machine_dict(rng: random.Random, i: int) -> Dict[str, Any]:
        d: Dict[str, Any] = {"id": rng.choice([f"m{i}", f" M{i} ", f"spark-{i}", f"pc{i}"])}
        if rng.random() < 0.8:
            d["name"] = rng.choice([f"Machine {i}", f"  DGX Spark {i}  ", f"Home PC ({i})"])
        if rng.random() < 0.7:
            d["lan_host"] = rng.choice([f"lan{i}.local", f" 192.168.68.{i % 250 + 1} ", f"Host{i}.Example.EDU"])
        if rng.random() < 0.6:
            d["tailscale_host"] = rng.choice([f"ts{i}.tail1234.ts.net", f"100.{64 + i % 64}.1.{i % 250 + 1}", f"ts{i}"])
        if rng.random() < 0.5:
            d["user"] = rng.choice(["u", " danli ", "root"])
        if rng.random() < 0.5:
            d["port"] = rng.choice([22, 2222, "2200", 65535])
        if rng.random() < 0.7:
            d["os"] = rng.choice(["linux", "Windows", " macOS ", "auto", None])
        if rng.random() < 0.5:
            d["default_roots"] = rng.choice([["~"], ["~/projects", "D:/work", "wsl://Ubuntu/home/u"]])
        if rng.random() < 0.6:
            d["tags"] = rng.sample(["hpc", "slurm", "vpn", "gpu", "linux", "spark", "VPN "], rng.randint(0, 4))
        if rng.random() < 0.3:
            d["ssh_identity_file"] = "~/.ssh/id_ed25519"
        if rng.random() < 0.3:
            d["ssh_extra_args"] = ["-o", "ProxyJump=bastion"]
        if rng.random() < 0.5:
            d["hostnames"] = [f"h{i}a", f"H{i}B.local", f"10.0.{i % 250}.7"][: rng.randint(0, 3)]
        if rng.random() < 0.3:
            d["description"] = "  some text  "
        if rng.random() < 0.4:
            d["wsl_drives"] = dict(rng.sample([("y", "Ubuntu"), ("Z:", "Debian:/home/d"), ("w:/", " wsl://Kali/srv "),
                                               ("X:\\", "Alpine"), (" ", "ignored"), ("V", "  ")], rng.randint(0, 4)))
        if rng.random() < 0.4:
            d["opt_in_only"] = rng.choice([True, False, 1, 0])
        return d

    def test_machine_and_fleet_config_round_trip(self) -> None:
        """Seeded random, 800 machines / 100 fleets (seed 3): `from_dict(to_dict(x)) == x`, through JSON too."""
        rng = random.Random(3)
        machines: List[MachineConfig] = []
        for i in range(800):
            raw = self._random_machine_dict(rng, i)
            m = MachineConfig.from_dict(raw)
            machines.append(m)
            self.assertEqual(MachineConfig.from_dict(m.to_dict()), m, raw)
            self.assertEqual(MachineConfig.from_dict(json.loads(json.dumps(m.to_dict()))), m, raw)
            self.assertEqual(MachineConfig.from_dict(m.to_dict()).to_dict(), m.to_dict())
            self.assertEqual(m.id, str(raw["id"]).strip())
            self.assertEqual(m.os, m.os.strip().lower())
            self.assertTrue(all(k == k.strip().rstrip(":/\\").upper() and k for k in m.wsl_drives), m.wsl_drives)
        for i in range(100):
            fleet = FleetConfig(
                machines=rng.sample(machines, rng.randint(0, 6)), prefer_lan=rng.random() < 0.5,
                lan_probe_timeout_ms=rng.choice([450, 900]), ssh_connect_timeout_sec=rng.choice([5, 8]),
                auto_discover_tailscale=rng.random() < 0.5, include_unlisted_tailscale_peers=rng.random() < 0.5,
                fleet_mount_dir=rng.choice(["~/Fleet", "/Volumes/X10 Pro/Fleet"]),
            )
            self.assertEqual(FleetConfig.from_dict(json.loads(json.dumps(fleet.to_dict()))), fleet)
        self.assertEqual(FleetConfig.from_dict(default_home_fleet_config().to_dict()), default_home_fleet_config())
        self.assertEqual(FleetConfig.from_dict({}), FleetConfig())

    def test_every_alias_of_a_machine_resolves_to_that_machine(self) -> None:
        """Seeded random, 200 fleets of 1-6 machines with pairwise distinct aliases (seed 5)."""
        rng = random.Random(5)
        for _ in range(200):
            raws = []
            for i in rng.sample(range(1, 200), rng.randint(1, 6)):
                raws.append({
                    "id": f"m{i}", "name": f"Machine {i}",
                    "lan_host": rng.choice([f"lan{i}.local", f"192.168.68.{i}", f"Lan{i}.Example.edu", ""]),
                    "tailscale_host": rng.choice([f"ts{i}.tail1234.ts.net", f"TS{i}", ""]),
                    "hostnames": [f"h{i}a", f"H{i}B"][: rng.randint(0, 2)],
                })
            fleet = FleetConfig.from_dict({"machines": raws})
            for m in fleet.machines:
                aliases = [m.id, m.name, *m.hostnames]
                if m.lan_host:
                    aliases.append(m.lan_host[:-6] if m.lan_host.lower().endswith(".local") else m.lan_host)
                if m.tailscale_host:
                    aliases.append(m.tailscale_host.split(".")[0])
                for alias in aliases:
                    for spelling in (alias, alias.upper(), alias.lower(), f"  {alias}\t"):
                        self.assertIs(fleet.get_machine(spelling), m, spelling)
            for missing in ("", "m", "m0", "machine", "lan", "nobody.local", "ts"):
                self.assertIsNone(fleet.get_machine(missing), missing)

    @unittest.expectedFailure
    def test_C1_an_exact_machine_id_wins_over_another_machines_alias(self) -> None:
        """Invariant: `get_machine(m.id) is m` for every configured machine.
        Counterexample: an earlier-listed machine carries the id of a later one as an alias (old hostname
        in `hostnames`, or `lan_host: "pc.local"`): lookup is first-match per machine across id, name,
        hostnames, LAN and Tailscale names, so the earlier machine shadows the id.
        Consequence: `fleet exec --machine pc ...` / `fleet_run_command(machine="pc")` silently runs on the
        other computer; `merge_tailscale_into_config` uses the same lookup to attach Tailscale addresses.
        Fix: two passes - exact id (then exact name) over all machines first, aliases second."""
        fleet = FleetConfig(machines=[
            MachineConfig(id="nas", name="NAS", lan_host="pc.local", hostnames=["spark01"]),
            MachineConfig(id="pc", name="Home PC", lan_host="192.168.68.70"),
            MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local"),
        ])
        self.assertEqual([fleet.get_machine(m.id).id for m in fleet.machines], ["nas", "pc", "spark01"])  # type: ignore[union-attr]

    def test_opt_in_truth_table_and_the_three_slurm_detectors_agree(self) -> None:
        """Exhaustive: all subsets of size <= 3 of 13 tag spellings x opt_in_only (756 machines)."""
        spellings = ["vpn", "slurm", "hpc", "VPN", " Slurm ", "HPC\n", "gpu", "linux", "vpnx", "xslurm", "hp c", "", "slurm-login"]
        gated = {"vpn", "slurm", "hpc"}
        count = 0
        for n in range(4):
            for tags in itertools.combinations(spellings, n):
                for flag in (False, True):
                    m = MachineConfig(id="h", name="H", tags=list(tags), opt_in_only=flag)
                    clean = {t.strip().lower() for t in tags}
                    self.assertEqual(m.is_opt_in_mount(), flag or bool(clean & gated), (tags, flag))
                    self.assertEqual(_is_slurm_machine(m), "slurm" in clean, tags)
                    if _is_slurm_machine(m):
                        self.assertTrue(m.is_opt_in_mount(), "a Slurm host must never be auto-probed")
                    self.assertEqual(MachineConfig.from_dict(m.to_dict()).is_opt_in_mount(), m.is_opt_in_mount())
                    count += 1
        self.assertEqual(count, 2 * sum(1 for n in range(4) for _ in itertools.combinations(spellings, n)))


class SelfDetectionTests(unittest.TestCase):
    def _fleet(self) -> List[MachineConfig]:
        return [
            MachineConfig(id="mac-mini", name="Mac Mini", lan_host="Sims-Mac-Mini.local", tailscale_host="sims-mac-mini.tail1234.ts.net"),
            MachineConfig(id="pc", name="Home PC", lan_host="192.168.68.70", tailscale_host="100.93.148.108", os="windows"),
            MachineConfig(id="spark01", name="Spark 01", lan_host="spark01.local", tailscale_host="100.85.241.120",
                          hostnames=["spark01", "100.85.241.120", "192.168.68.67"]),
            MachineConfig(id="spark03", name="Spark 03", lan_host="192.168.68.80", tailscale_host="spark03.tail1234.ts.net"),
            MachineConfig(id="hawk", name="Hawk (Slurm)", lan_host="hawk.example.edu", tags=["hpc", "slurm", "vpn"]),
            MachineConfig(id="loop", name="Loopback box", lan_host="localhost"),
        ]

    def test_remote_fleet_self_always_wins(self) -> None:
        boom = patch("remote_fleet.config.get_local_host_identifiers", side_effect=AssertionError("consulted the host"))
        me = TailscaleNodeInfo(hostname="pc", dns_name="pc.tail1234.ts.net", ips=["100.93.148.108"], os="windows",
                               online=True, is_self=True)
        for explicit in ("mac-mini", "MAC-MINI", "  Mac Mini ", "pc", "home pc", "hawk", "nobody", "localhost"):
            with patch.dict(os.environ, {"REMOTE_FLEET_SELF": explicit}), boom:
                want = explicit.strip().lower()
                for m in self._fleet():
                    for ts_self in (None, me):
                        self.assertEqual(is_self_machine(m, ts_self), want in (m.id.lower(), m.name.lower()), (explicit, m.id))

    def test_sharing_an_ip_prefix_never_makes_a_machine_self(self) -> None:
        """Exhaustive over all 256 first octets x 3 second octets, with and without bogus short labels."""
        env = {k: v for k, v in os.environ.items() if k != "REMOTE_FLEET_SELF"}
        with patch.dict(os.environ, env, clear=True):
            for a in range(256):
                for b in (0, 64, 168):
                    local = [f"{a}.{b}.1.2", "sims-mac-mini", "sims-mac-mini.local"]
                    peer = MachineConfig(id="peer", name="Peer", lan_host=f"{a}.{b}.1.3", tailscale_host=f"{a}.{b}.9.2",
                                         hostnames=[f"{a}.{b}.1.20", f"{a}.{b}.1"])
                    for ids in (local, local + [str(a), f"{a}.{b}", f"{a}.{b}.1"]):
                        with patch("remote_fleet.config.get_local_host_identifiers", return_value=ids):
                            ts_self = TailscaleNodeInfo(hostname="Sims-Mac-Mini", dns_name="", ips=[f"{a}.{b}.9.1"],
                                                        os="macos", online=True, is_self=True)
                            if ids is local:
                                self.assertFalse(is_self_machine(peer, None), (a, b))
                                self.assertFalse(is_self_machine(peer, ts_self), (a, b))
                            else:
                                # even if a bogus short label such as "100" leaked into the local ids, only a
                                # machine that literally lists that label could match - a full address never does
                                plain = MachineConfig(id="peer", name="Peer", lan_host=f"{a}.{b}.1.3", tailscale_host=f"{a}.{b}.9.2")
                                self.assertFalse(is_self_machine(plain, ts_self), (a, b))
                    me = MachineConfig(id="me", name="Me", lan_host=f"{a}.{b}.1.2")
                    with patch("remote_fleet.config.get_local_host_identifiers", return_value=local):
                        self.assertTrue(is_self_machine(me, None))

    def test_only_this_mac_is_self_in_a_realistic_fleet(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "REMOTE_FLEET_SELF"}
        local = ["sims-mac-mini.local", "sims-mac-mini", "192.168.68.55", "fe80::1c2b:3a4d%en0"]
        me = TailscaleNodeInfo(hostname="Sims-Mac-Mini", dns_name="sims-mac-mini.tail1234.ts.net",
                               ips=["100.101.102.103", "fd7a:115c:a1e0::1"], os="macos", online=True, is_self=True)
        with patch.dict(os.environ, env, clear=True), \
                patch("remote_fleet.config.get_local_host_identifiers", return_value=local):
            for ts_self in (None, me):
                self.assertEqual([m.id for m in self._fleet() if is_self_machine(m, ts_self)], ["mac-mini", "loop"])
            with patch("remote_fleet.config.get_local_host_identifiers", return_value=["mac-mini.local", "mac-mini"]):
                self.assertEqual([m.id for m in default_home_fleet_config().machines if is_self_machine(m, None)], ["mac-mini"])
            # a Mac that is not in the fleet at all: nobody is self (except an explicit localhost entry)
            with patch("remote_fleet.config.get_local_host_identifiers", return_value=["laptop.local", "laptop", "10.0.0.9"]):
                self.assertEqual([m.id for m in self._fleet() if is_self_machine(m, None)], ["loop"])


if __name__ == "__main__":
    unittest.main()
