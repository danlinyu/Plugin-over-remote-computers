"""Property tests distilled from the bug history of the parsers and command builders in
`remote_fleet.mac_integration`: `sftp` drive discovery output, `ifconfig` VPN detection, Windows WSL discovery
(`reg.exe` / `wsl.exe -l -v`), the `~/.ssh/config` block, and the SSH command rclone is told to use."""

from __future__ import annotations

import ipaddress
import os
import random
import re
import shlex
import stat
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import (  # noqa: E402
    SELF_ID,
    FleetWorld,
    HermeticTestCase,
    completed,
    rand_case,
    rand_cgnat_ip,
    rand_ipv4,
    rand_label,
    rand_lan_ip,
    rand_word,
)

from remote_fleet import mac_integration as mi_mod  # noqa: E402
from remote_fleet.config import FleetConfig, MachineConfig, format_wsl_path, is_tailscale_only_host, save_mounts_registry  # noqa: E402
from remote_fleet.mac_integration import (  # noqa: E402
    SSH_BEGIN_MARKER,
    SSH_END_MARKER,
    build_rclone_sftp_ssh_command,
    discover_windows_wsl_targets,
    render_ssh_config_block,
    sync_ssh_config,
)

DRIVE_LETTERS = "CDEFGHIJKLMNOPQRSTUVWXYZ"


class SftpDriveDiscoveryProperties(HermeticTestCase):
    def test_drive_letters_come_only_from_successful_cd_and_survive_a_truncated_session(self) -> None:
        """90ced36 + bc79ee8: Windows drives are discovered from ONE `sftp` batch (`pwd`, then `cd /X:/` + `pwd`
        for C..Z) instead of leaking PowerShell processes. A failed `cd` leaves the previous directory, so its
        repeated `pwd` must not count as a drive; and when a late mapped share hangs the session, the drives
        printed before the timeout must still be recovered."""
        rng = random.Random(0x90CED36)
        parse = mi_mod._parse_sftp_windows_batch_output
        for i in range(400):
            user = rng.choice(["", "danli", rand_label(rng)])
            home_kind = rng.randrange(5)
            home_letter = rng.choice("CcDd")
            sub = "/".join(rng.choice(["Users", user or "u", "My Docs", rand_word(rng)]) for _ in range(rng.randint(1, 3)))
            if home_kind == 0:
                home_line, home = f"/{home_letter}:/{sub}", f"{home_letter.upper()}:/{sub}"
            elif home_kind == 1:
                home_line, home = f"{home_letter}:/{sub}/", f"{home_letter.upper()}:/{sub}"
            elif home_kind == 2:
                home_line, home = f"{home_letter}:\\" + sub.replace("/", "\\"), f"{home_letter.upper()}:/{sub}"
            else:  # not a Windows home at all (or a bare drive root): fall back to the conventional profile path
                home_line = rng.choice(["/home/" + (user or "u"), "/C:/", "/"])
                home = f"C:/Users/{user}" if user else "C:/"
            available = {ch for ch in DRIVE_LETTERS if rng.random() < 0.35}
            home_drive = re.match(r"^/?([A-Za-z]):", home_line)
            if home_drive:
                available.add(home_drive.group(1).upper())  # the drive the session starts on certainly exists
            lines = [f"Remote working directory: {home_line}"]
            current = home_line
            for ch in DRIVE_LETTERS:
                if ch in available:
                    current = rng.choice([f"/{ch}:/", f"/{ch.lower()}:/", f"{ch}:/", f"/{ch}:"])
                lines.append(f"Remote working directory: {current}" + rng.choice(["", " ", "\r"]))
                if rng.random() < 0.1:
                    lines.append(rng.choice(["sftp> ", "Couldn't canonicalize: No such file or directory", ""]))
            expected = [ch for ch in DRIVE_LETTERS if ch in available]
            with self.case(i=i, lines=lines, user=user):
                self.assertEqual(parse("\n".join(lines) + "\n", default_user=user), (home, expected))
                cut = rng.randint(0, len(lines))
                partial_home, partial = parse("\n".join(lines[:cut]), default_user=user)
                seen = [m.group(1).upper() for m in (re.search(r"/?([A-Za-z]):/?\s*$", ln) for ln in lines[1:cut]) if m]
                self.assertEqual(partial, [ch for ch in expected if ch in seen])
                self.assertEqual(partial_home, home if cut >= 1 else (f"C:/Users/{user}" if user else "C:/"))
                self.assertEqual(len(set(partial)), len(partial))


class VpnDetectionProperties(HermeticTestCase):
    TUNNELS = ("utun0", "utun4", "utun12", "cscotun0", "ppp0", "ipsec0", "tun0", "tap1", "gpd0", "utun")
    OTHERS = ("lo0", "en0", "en5", "bridge0", "awdl0", "llw0", "anpi0", "utunx", "mytun0", "tunnel0", "vmenet0")

    @staticmethod
    def _address(rng: random.Random) -> str:
        return rng.choice(
            [
                f"127.0.0.{rng.randint(1, 254)}",
                f"169.254.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
                rand_cgnat_ip(rng),
                f"100.{rng.choice([0, 12, 63, 128, 200])}.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
                rand_lan_ip(rng),
                f"130.68.{rng.randint(0, 255)}.{rng.randint(1, 254)}",
            ]
        )

    def test_only_an_up_tunnel_with_a_routable_non_tailscale_ipv4_counts_as_a_vpn(self) -> None:
        """50141c3: `hawk` must mount when the campus VPN (Cisco) connects, but macOS always has idle `utun*`
        interfaces (IPv6-only) and Tailscale's own tunnel (100.64.0.0/10). Exactly the IPv4 addresses on UP tunnel
        interfaces outside loopback, link-local and Tailscale's range indicate a VPN."""
        rng = random.Random(0x50141C3)
        parse = mi_mod._parse_ifconfig_vpn_ipv4
        cgnat = ipaddress.ip_network("100.64.0.0/10")
        for i in range(400):
            text = ""
            expected: List[str] = []
            for name in rng.sample(self.TUNNELS + self.OTHERS, rng.randint(1, 9)):
                up = rng.random() < 0.7
                flags = ",".join((["UP"] if up else []) + rng.sample(["POINTOPOINT", "RUNNING", "MULTICAST", "NOARP", "BROADCAST"], 3))
                text += f"{name}: flags={rng.choice(['8051', '80d1', '8863'])}<{flags}> mtu {rng.choice([1280, 1380, 1406, 1500])}\n"
                for _ in range(rng.randint(0, 3)):
                    kind = rng.randrange(4)
                    if kind == 0:
                        text += f"\tinet6 fe80::{rng.randint(1, 0xFFFF):x}%{name} prefixlen 64 scopeid 0x{rng.randint(1, 20):x}\n"
                    elif kind == 1:
                        text += rng.choice(["\tether aa:bb:cc:dd:ee:ff\n", "\tstatus: active\n", "\tnd6 options=201<PERFORMNUD,DAD>\n"])
                    else:
                        ip = self._address(rng)
                        text += f"\tinet {ip} --> {ip} netmask 0xffffff{rng.choice(['00', 'ff'])}\n"
                        addr = ipaddress.ip_address(ip)
                        counts = (
                            up
                            and name in self.TUNNELS
                            and not addr.is_loopback
                            and not addr.is_link_local
                            and addr not in cgnat
                        )
                        if counts and ip not in expected:
                            expected.append(ip)
            with self.case(i=i, ifconfig=text):
                self.assertEqual(parse(text), expected)
        self.assertEqual(parse(""), [])
        self.assertEqual(parse(None), [])  # type: ignore[arg-type]


class WslDiscoveryProperties(HermeticTestCase):
    INTERNAL = ("docker-desktop", "docker-desktop-data", "rancher-desktop", "rancher-desktop-data", "podman-machine-default")
    USER_DISTROS = ("Ubuntu", "Ubuntu-24.04", "Debian", "kali-linux", "openSUSE-Leap-15.6", "My Distro", "Alpine")
    SFTP_SERVERS = ("/usr/lib/openssh/sftp-server", "/usr/libexec/openssh/sftp-server", "/usr/lib/ssh/sftp-server", "/usr/libexec/sftp-server")

    @staticmethod
    def _encode(rng: random.Random, text: str) -> bytes:
        how = rng.randrange(3)
        if how == 0:
            return text.encode("utf-16-le")  # what `wsl.exe` really prints
        if how == 1:
            return b"\xff\xfe" + text.encode("utf-16-le")
        return text.encode("utf-8")

    def test_wsl_targets_follow_mapped_drives_and_never_wake_stopped_or_internal_distros(self) -> None:
        """acd21c9 + 9578f33: WSL discovery reads `reg.exe` (drive letters mapped to `\\\\wsl.localhost\\<distro>`)
        and `wsl.exe -l -v` (UTF-16). Docker/Rancher/Podman helper distros are not the user's; and once a mapped
        or primary target exists, probing an unmapped STOPPED distro cold-boots an old WSL VM for nothing."""
        rng = random.Random(0x9578F33)
        world = FleetWorld(self)
        for i in range(200):
            world.reset()
            installed: List[Tuple[str, str, bool]] = []
            names = rng.sample(self.USER_DISTROS, rng.randint(0, 4))
            default_name = rng.choice(names) if names else ""
            for name in names + rng.sample(self.INTERNAL, rng.randint(0, 3)):
                installed.append((name, rng.choice(["Running", "Stopped"]), name == default_name))
            rng.shuffle(installed)
            mapped: Dict[str, Tuple[str, str]] = {}
            for letter in rng.sample("XYZW", rng.randint(0, 2)):
                if names:
                    mapped[letter] = (rand_case(rng, rng.choice(names)), rng.choice(["", "\\home\\danli"]))
            explicit: Dict[str, str] = {}
            if names and rng.random() < 0.3:
                explicit[rng.choice("YV")] = rng.choice(names)
            servers = {name.lower(): rng.choice(self.SFTP_SERVERS + ("",)) for name, _state, _dflt in installed}

            wsl_text = "  NAME                   STATE           VERSION\r\n" + "".join(
                f"{'*' if dflt else ' '} {name:<22} {state:<15} {rng.choice([1, 2])}\r\n" for name, state, dflt in installed
            )
            reg_text = "\r\n"
            for letter, (distro, sub) in mapped.items():
                prefix = rng.choice(["\\\\wsl.localhost\\", "\\\\wsl$\\"])
                reg_text += f"HKEY_CURRENT_USER\\Network\\{letter}\r\n    RemotePath    REG_SZ    {prefix}{distro}{sub}\r\n    UserName    REG_SZ    \r\n\r\n"
            reg_text += "HKEY_CURRENT_USER\\Network\\Q\r\n    RemotePath    REG_SZ    \\\\nas\\media\r\n\r\n"
            probed: List[str] = []

            def ssh(argv: List[str], kwargs: Dict[str, Any]) -> Any:
                remote = argv[-1]
                if "reg.exe query" in remote:
                    return completed(argv, 0, self._encode(rng, reg_text), b"")
                if remote.endswith("wsl.exe -l -v"):
                    return completed(argv, 0, self._encode(rng, wsl_text), b"")
                probe = re.search(r'wsl\.exe -d (?:"([^"]+)"|(\S+)) -e ls -1 ', remote)
                assert probe is not None, remote
                distro = probe.group(1) or probe.group(2)
                self.assertEqual(bool(probe.group(1)), " " in distro, "quote the distro only when it has a space")
                probed.append(distro)
                server = servers.get(distro.lower(), "")
                return completed(argv, 0 if server else 2, (server + "\n").encode() if server else b"", b"ls: cannot access\n")

            world.ssh_hook = ssh
            machine = MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", user="danli", os="windows", wsl_drives=explicit)
            state_of = {name.lower(): state for name, state, _d in installed}
            canonical = {name.lower(): name for name, _s, _d in installed}
            with self.case(i=i, installed=installed, mapped=mapped, explicit=explicit, servers=servers):
                targets = discover_windows_wsl_targets(machine, "192.168.68.70")
                by_name = {t["mount_name"]: t for t in targets}
                self.assertEqual(len(by_name), len(targets), "mount names must be unique")
                self.assertEqual(len(set(probed)), len(probed), "each distro is probed once")
                for t in targets:
                    low = t["distro"].lower()
                    self.assertFalse(low in self.INTERNAL, "a container-runtime distro was offered as a drive")
                    self.assertEqual(t["distro"], canonical.get(low, t["distro"]), "use the casing `wsl -l -v` reports")
                    self.assertEqual(t["remote_uri"], format_wsl_path(t["distro"], t["wsl_root"]))
                    server = servers.get(low, "")
                    if server:
                        shown = f'"{t["distro"]}"' if " " in t["distro"] else t["distro"]
                        self.assertEqual(t["sftp_server_command"], f"C:\\Windows\\System32\\wsl.exe -d {shown} -e {server}")
                    else:
                        self.assertEqual(t["sftp_server_command"], "")
                        self.assertTrue(t["probe_error"])
                for name in probed:
                    self.assertNotIn(name.lower(), self.INTERNAL)

                letters = dict(mapped)
                letters.update({letter: (distro, "") for letter, distro in explicit.items()})  # config wins
                for letter, (distro, sub) in letters.items():
                    t = by_name[letter]
                    self.assertEqual((t["drive_letter"], t["distro"].lower()), (letter, distro.lower()))
                    self.assertEqual(t["wsl_root"], sub.replace("\\", "/") or "/")
                    self.assertTrue(t["explicit"])
                covered = {d.lower() for d, _sub in letters.values()}
                unmapped = [(n, s) for n, s, _d in installed if n.lower() not in covered and n not in self.INTERNAL]
                if letters:
                    for name, state in unmapped:
                        slug = "WSL-" + re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-")
                        self.assertEqual(slug in by_name, state == "Running", f"{name} is {state}")
                        if state != "Running":
                            self.assertNotIn(name, probed, "a stopped, unmapped distro was cold-booted")
                elif unmapped:
                    primary = by_name["WSL"]
                    self.assertEqual(primary["distro"], default_name if default_name.lower() not in covered and default_name else primary["distro"])
                    self.assertTrue(primary["explicit"])
                    for name, state in unmapped:
                        if name != primary["distro"] and state != "Running":
                            self.assertNotIn(name, probed)
                            self.assertNotIn(name, [t["distro"] for t in targets])
                else:
                    self.assertEqual(targets, [])
                for t in targets:
                    self.assertIn(state_of.get(t["distro"].lower(), "Running"), ("Running", "Stopped"))

    def test_wsl_discovery_degrades_to_saved_mappings_and_then_to_the_default_distro(self) -> None:
        """8c471a9 + bc79ee8: right after a cold boot `reg.exe` / `wsl.exe` time out, and after a DHCP move plain
        `ssh` fails outright; discovery then returned nothing and `Y:` stayed missing. It falls back to the
        mappings saved from the last good mount, and finally to probing the default distro through rclone,
        choosing a mount name that cannot collide with a real Windows drive."""
        rng = random.Random(0x8C47)
        world = FleetWorld(self)
        machine = MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", user="danli", os="windows")
        server = "/usr/lib/openssh/sftp-server"
        for i in range(120):
            world.reset()
            ssh_failure = rng.choice(["timeout", "rc1-empty", "rc255", "oserror"])
            saved = rng.random() < 0.5
            saved_distro, saved_letter = rng.choice(self.USER_DISTROS), rng.choice("YZ")
            if saved:
                world.add_container_registry(
                    "pc", "C:/Users/danli", known_drives="C,D",
                    known_wsl='[{"mount_name": "%s", "drive_letter": "%s", "distro": "%s", "wsl_root": "/"}]' % (saved_letter, saved_letter, saved_distro),
                )
            rclone_default_ok = rng.random() < 0.6
            drives = [f"{ch}:/" for ch in "CDEY" if rng.random() < 0.5]

            def ssh(argv: List[str], kwargs: Dict[str, Any]) -> Any:
                if " -e ls -1 " in argv[-1]:  # the per-distro sftp-server probe still answers
                    return completed(argv, 0, (server + "\n").encode(), b"")
                if ssh_failure == "timeout":
                    import subprocess as sp

                    return sp.TimeoutExpired(argv, 6)
                if ssh_failure == "oserror":
                    return OSError("ssh: exec failed")
                return completed(argv, 255 if ssh_failure == "rc255" else 1, b"", b"Connection reset")

            world.ssh_hook = ssh
            world.rclone_lsf_hook = lambda argv: (0, "", "") if rclone_default_ok and "--sftp-server-command" in argv else (1, "", "nope")
            with self.case(i=i, ssh_failure=ssh_failure, saved=saved, rclone_default_ok=rclone_default_ok, drives=drives):
                targets = discover_windows_wsl_targets(machine, "192.168.68.70", discovered_drives=drives)
                if saved:
                    self.assertEqual([(t["mount_name"], t["drive_letter"], t["distro"]) for t in targets], [(saved_letter, saved_letter, saved_distro)])
                    self.assertTrue(targets[0]["sftp_server_command"].endswith(f"-e {server}"))
                elif rclone_default_ok:
                    (only,) = targets
                    self.assertEqual(only["distro"], "default")
                    self.assertEqual(only["sftp_server_command"], f"C:\\Windows\\System32\\wsl.exe -e {server}")
                    self.assertNotIn(" -d ", only["sftp_server_command"])
                    if "Y:/" in drives:
                        self.assertEqual((only["mount_name"], only["drive_letter"]), ("WSL", ""))
                    else:
                        self.assertEqual((only["mount_name"], only["drive_letter"]), ("Y", "Y"))
                else:
                    self.assertEqual(targets, [])

    def test_a_distro_name_that_could_inject_a_command_is_never_sent_to_windows(self) -> None:
        """acd21c9: distro names from `fleet.json` end up inside a command line run by Windows' `sshd`
        (`wsl.exe -d <name> -e ...`). A name with shell metacharacters must never reach any spawned command."""
        rng = random.Random(0x1213)
        world = FleetWorld(self)
        for i in range(150):
            world.reset()
            world.ssh_hook = lambda argv, kwargs: completed(argv, 1, b"", b"")
            world.rclone_lsf_hook = lambda argv: (0, "", "")
            evil = rand_word(rng, 1, 5) + rng.choice(";&|`$\n\r") + rng.choice(["calc.exe", "shutdown /s", "rm -rf ~"])
            machine = MachineConfig(id="pc", name="PC", lan_host="192.168.68.70", os="windows", wsl_drives={"Y": evil})
            with self.case(i=i, distro=evil):
                targets = discover_windows_wsl_targets(machine, "192.168.68.70")
                for t in targets:
                    self.assertEqual(t["sftp_server_command"], "")
                payload = evil.split(evil[re.search(r"[;&|`$\n\r]", evil).start()])[-1]  # type: ignore[union-attr]
                for event in world.events:
                    for part in event[1] if len(event) > 1 and isinstance(event[1], list) else []:
                        self.assertNotIn(payload, part, "the injected text reached a command line")


class SshConfigProperties(HermeticTestCase):
    @staticmethod
    def _fleet(rng: random.Random) -> FleetConfig:
        machines: List[MachineConfig] = []
        for n in range(rng.randint(1, 6)):
            name = f"m{n}{rand_label(rng)}"
            machines.append(
                MachineConfig(
                    id=name,
                    name=name.upper(),
                    lan_host=rng.choice(["", f"{name}.local", f"{name.upper()}.LOCAL", rand_lan_ip(rng)]),
                    tailscale_host=rng.choice(["", rand_cgnat_ip(rng), f"{name}.tail{rng.randint(1, 9)}.ts.net", f"{name}.corp.example.com"]),
                    user=rng.choice(["", "danlinyu", "danli"]),
                    port=rng.choice([22, 22, 2222]),
                    ssh_identity_file=rng.choice(["", "~/.ssh/id_fleet"]),
                )
            )
        if rng.random() < 0.5:
            machines.insert(rng.randint(0, len(machines)), MachineConfig(id=SELF_ID, name="This Mac", lan_host="this-mac.local", tailscale_host=rand_cgnat_ip(rng)))
        return FleetConfig(machines=machines, prefer_lan=rng.random() < 0.8, lan_probe_timeout_ms=rng.choice([100, 450, 2000]))

    @staticmethod
    def _stanzas(block: str) -> List[Tuple[str, str, Dict[str, str]]]:
        """[(kind, machine id, {option: value})] in file order; kind is "Match" or "Host"."""
        out: List[Tuple[str, str, Dict[str, str]]] = []
        for line in block.splitlines():
            if line.startswith("Match host "):
                out.append(("Match", line.split()[2], {"exec": line.split(" exec ", 1)[1]}))
            elif line.startswith("Host "):
                out.append(("Host", line.split()[1], {}))
            elif line.startswith("    ") and out:
                key, _, value = line.strip().partition(" ")
                out[-1][2][key] = value
        return out

    def test_ssh_config_never_points_at_tailscale_without_tailscale_and_prefers_lan_with_it(self) -> None:
        """9ae967f: the generated `~/.ssh/config` always used the Tailscale address as `HostName`, so on a Mac
        without Tailscale `ssh spark01` went to an unroutable 100.x address. Without Tailscale every entry uses
        a LAN (or at least non-Tailscale) name; with it, a LAN-first `Match ... exec` probe precedes the fallback."""
        rng = random.Random(0x55C)
        for i in range(300):
            fleet = self._fleet(rng)
            ts_available = rng.random() < 0.5
            with self.case(i=i, fleet=fleet.to_dict(), ts_available=ts_available):
                block = render_ssh_config_block(fleet, tailscale_available=ts_available)
                self.assertTrue(block.startswith(SSH_BEGIN_MARKER + "\n") and block.endswith(SSH_END_MARKER + "\n"))
                self.assertEqual(block, render_ssh_config_block(fleet, tailscale_available=ts_available))
                stanzas = self._stanzas(block)
                hosts = [s for s in stanzas if s[0] == "Host"]
                self.assertEqual([s[1] for s in hosts], [m.id for m in fleet.machines if m.id != SELF_ID])
                for machine in fleet.machines:
                    if machine.id == SELF_ID:
                        continue
                    position = next(k for k, s in enumerate(stanzas) if s[:2] == ("Host", machine.id))
                    options = stanzas[position][2]
                    lan, ts = machine.lan_host, machine.tailscale_host
                    ts_usable = bool(ts) and (ts_available or not is_tailscale_only_host(ts))
                    if not ts_available:
                        self.assertFalse(is_tailscale_only_host(options["HostName"]), options)
                    matches = [s for s in stanzas if s[:2] == ("Match", machine.id)]
                    if fleet.prefer_lan and lan and ts_usable:
                        (match,) = matches
                        self.assertEqual(stanzas[position - 1], match, "the LAN probe must come right before its fallback")
                        self.assertEqual(match[2]["HostName"], lan)
                        self.assertIn(f'(("{lan}",{machine.port}),', match[2]["exec"])
                        probe_sec = float(re.search(r"\),([0-9.]+)\)", match[2]["exec"]).group(1))  # type: ignore[union-attr]
                        if lan.lower().endswith(".local"):
                            self.assertGreaterEqual(probe_sec, 1.2, "mDNS needs more than a LAN-sized timeout")
                        self.assertEqual(options["HostName"], ts)
                    else:
                        self.assertEqual(matches, [])
                        self.assertEqual(options["HostName"], lan or (ts if ts_usable else "") or machine.id)
                    self.assertEqual(options.get("User"), machine.user or None)
                    self.assertEqual(options.get("Port"), None if machine.port == 22 else str(machine.port))
                    self.assertEqual(options.get("IdentityFile"), machine.ssh_identity_file or None)

    def test_syncing_ssh_config_is_idempotent_and_keeps_everything_that_is_not_ours(self) -> None:
        """3f1d184 + 9ae967f: `fleet ssh-config` rewrites a managed block inside the user's own `~/.ssh/config`.
        It must replace only that block, leave every other line byte-for-byte in place, sit above a catch-all
        `Host *`, converge after one run, and keep the file private (0600)."""
        rng = random.Random(0x5C)
        snippets = (
            "Host github.com\n    User git\n    IdentityFile ~/.ssh/id_github\n",
            "# my notes\n",
            "Include ~/.orbstack/ssh/config\n",
            "Host bastion\n    HostName 203.0.113.9\n    Port 2200\n",
            "\n",
        )
        wildcard = "Host *\n    ServerAliveInterval 60\n    AddKeysToAgent yes\n"
        for i in range(120):
            path = self.sandbox / f"ssh{i}" / "config"
            before_parts = [rng.choice(snippets) for _ in range(rng.randint(0, 4))]
            has_wildcard = rng.random() < 0.5
            has_old_block = rng.random() < 0.4
            original = "".join(before_parts)
            if has_old_block:
                original += render_ssh_config_block(self._fleet(rng), tailscale_available=True)
            if has_wildcard:
                original += wildcard
            if rng.random() < 0.3:
                original = original.rstrip("\n")
            if original or rng.random() < 0.5:
                path.parent.mkdir(parents=True)
                path.write_text(original, encoding="utf-8")
            fleet = self._fleet(rng)
            ts_available = rng.random() < 0.5
            with self.case(i=i, original=original, fleet=fleet.to_dict()):
                written = sync_ssh_config(fleet, ssh_config_path=path, tailscale_available=ts_available)
                self.assertEqual(written, path)
                once = path.read_text(encoding="utf-8")
                sync_ssh_config(fleet, ssh_config_path=path, tailscale_available=ts_available)
                self.assertEqual(path.read_text(encoding="utf-8"), once, "a second run must change nothing")
                block = render_ssh_config_block(fleet, tailscale_available=ts_available)
                self.assertEqual(once.count(SSH_BEGIN_MARKER), 1)
                self.assertEqual(once.count(SSH_END_MARKER), 1)
                self.assertIn(block, once)
                outside = once.replace(block, "", 1)
                theirs = [ln for ln in "".join(before_parts + ([wildcard] if has_wildcard else [])).splitlines() if ln.strip()]
                self.assertEqual([ln for ln in outside.splitlines() if ln.strip()], theirs)
                if has_wildcard and not has_old_block:
                    self.assertLess(once.index(SSH_BEGIN_MARKER), once.index("Host *"))
                self.assertEqual(stat.S_IMODE(os.stat(str(path)).st_mode), 0o600)

                other = self._fleet(rng)
                sync_ssh_config(other, ssh_config_path=path, tailscale_available=not ts_available)
                replaced = path.read_text(encoding="utf-8")
                self.assertEqual(replaced.count(SSH_BEGIN_MARKER), 1)
                self.assertIn(render_ssh_config_block(other, tailscale_available=not ts_available), replaced)


class RcloneSshCommandProperties(HermeticTestCase):
    def test_rclone_ssh_command_keeps_alive_offers_a_key_and_verifies_cluster_host_keys(self) -> None:
        """acd21c9 + 8c471a9 + a748de1: the SSH command handed to rclone had no connect timeout or keepalives
        (dead links lingered until macOS showed "Server connections interrupted"), offered no key before
        ssh-agent was loaded, and trusted a university cluster's host key on first use. Every command carries the
        keepalive set, the first available key, and `StrictHostKeyChecking=yes` exactly for Slurm machines."""
        rng = random.Random(0x55B)
        self.tools["ssh"] = "/fake/bin/ssh"
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir()
        key_names = ("id_ed25519", "id_ecdsa", "id_rsa")
        configured = self.sandbox / "keys with space" / "id_work"
        configured.parent.mkdir()
        configured.write_text("KEY", encoding="utf-8")
        for i in range(300):
            present = [name for name in key_names if rng.random() < 0.4]
            for name in key_names:
                path = ssh_dir / name
                if name in present:
                    path.write_text("KEY", encoding="utf-8")
                elif path.exists():
                    path.unlink()
            tags = rng.sample(["hpc", "vpn", "gpu", "slurm-like", "spark"], rng.randint(0, 3))
            is_slurm = rng.random() < 0.4
            if is_slurm:
                tags.append(rng.choice(["", " "]) + rand_case(rng, "slurm"))
            identity = rng.choice(["", str(configured), "~/.ssh/does-not-exist"])
            machine = MachineConfig(
                id="m", name="M", user=rng.choice(["", "yud"]), port=rng.choice([22, 2222]), tags=tags, ssh_identity_file=identity
            )
            host = rng.choice(["hawk.csam.montclair.edu", rand_lan_ip(rng), "spark01.local"])
            with self.case(i=i, tags=tags, present=present, identity=identity, port=machine.port, user=machine.user):
                argv = shlex.split(build_rclone_sftp_ssh_command(machine, host))
                self.assertEqual(argv[0], "/fake/bin/ssh")
                self.assertEqual(argv[-1], f"{machine.user}@{host}" if machine.user else host)
                for option in ("BatchMode=yes", "ConnectTimeout=5", "ServerAliveInterval=15", "ServerAliveCountMax=2", "TCPKeepAlive=yes"):
                    self.assertIn(option, argv)
                strict = [a for a in argv if a.startswith("StrictHostKeyChecking=")]
                self.assertEqual(strict, ["StrictHostKeyChecking=yes" if is_slurm else "StrictHostKeyChecking=accept-new"])
                keys = [argv[k + 1] for k, a in enumerate(argv[:-1]) if a == "-i"]
                if identity == str(configured):
                    self.assertEqual(keys, [str(configured)])
                elif present:
                    self.assertEqual(keys, [str(ssh_dir / present[0])])
                else:
                    self.assertEqual(keys, [])
                self.assertEqual([argv[k + 1] for k, a in enumerate(argv[:-1]) if a == "-p"], [] if machine.port == 22 else [str(machine.port)])


if __name__ == "__main__":
    unittest.main()
