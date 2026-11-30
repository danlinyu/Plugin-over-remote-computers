"""SSH host-key identity belongs to the machine, not to whichever address currently reaches it.

Incident (2026-11-30): the Windows PC moved to a new DHCP address, so the fleet fell back to its mDNS
alias `danlin-hud.local`. That name was already in `~/.ssh/known_hosts` for a DIFFERENT sshd (the PC's
WSL instance on port 2222, saved by another tool under a `HostKeyAlias`). Every `fleet_*` operation on
the PC then died with "REMOTE HOST IDENTIFICATION HAS CHANGED", and the drive-discovery commands had been
patched to switch host-key checking off for all private addresses.
"""

from __future__ import annotations

import random
import unittest
from unittest.mock import patch

from remote_fleet.config import FleetConfig, MachineConfig, ssh_host_key_alias
from remote_fleet.mac_integration import (
    _build_direct_windows_ssh_cmd,
    _discover_windows_via_pure_sftp,
    build_rclone_sftp_ssh_command,
)
from remote_fleet.transport import FleetTransport


def _opt_values(cmd: list[str], name: str) -> list[str]:
    return [a.split("=", 1)[1] for a in cmd if a.startswith(name + "=")]


PC = MachineConfig(
    id="pc", name="Home PC", lan_host="192.168.68.70", tailscale_host="100.93.148.108", user="danli", os="windows"
)
SPARK = MachineConfig(
    id="spark01", name="Spark 01", lan_host="spark01.local", tailscale_host="100.85.241.120", user="u", os="linux"
)
HAWK = MachineConfig(
    id="hawk", name="Hawk", lan_host="hawk.csam.montclair.edu", user="yud", os="linux", tags=["slurm", "vpn"]
)


class HostKeyIdentityTests(unittest.TestCase):
    def test_alias_is_the_configured_primary_host_for_every_other_address(self) -> None:
        self.assertIsNone(ssh_host_key_alias(PC, "192.168.68.70"))
        self.assertEqual(ssh_host_key_alias(PC, "danlin-hud.local"), "192.168.68.70")
        self.assertEqual(ssh_host_key_alias(PC, "danlin-hud"), "192.168.68.70")
        self.assertEqual(ssh_host_key_alias(PC, "100.93.148.108"), "192.168.68.70")
        self.assertIsNone(ssh_host_key_alias(SPARK, "SPARK01.local"))  # host names are case-insensitive
        self.assertEqual(ssh_host_key_alias(SPARK, "100.85.241.120"), "spark01.local")
        self.assertIsNone(ssh_host_key_alias(HAWK, "hawk.csam.montclair.edu"))
        ts_only = MachineConfig(id="x", name="x", tailscale_host="x.tail1234.ts.net")
        self.assertIsNone(ssh_host_key_alias(ts_only, "x.tail1234.ts.net"))
        self.assertEqual(ssh_host_key_alias(ts_only, "100.64.0.9"), "x.tail1234.ts.net")
        self.assertIsNone(ssh_host_key_alias(MachineConfig(id="y", name="y"), "anything"))

    def test_property_every_address_of_a_machine_verifies_against_one_identity(self) -> None:
        """For any machine and any address used to reach it, the effective known_hosts name is the same."""
        rng = random.Random(20261130)
        labels = ["pc", "spark01", "danlin-hud", "nas", "mac-mini", "HOST-9"]
        for _ in range(500):
            lan = rng.choice([f"{rng.choice(labels)}.local", f"192.168.{rng.randrange(256)}.{rng.randrange(1, 255)}"])
            ts = rng.choice(["", f"100.{rng.randrange(64, 128)}.{rng.randrange(256)}.{rng.randrange(1, 255)}"])
            m = MachineConfig(id="m", name="m", lan_host=lan, tailscale_host=ts, user="u", os=rng.choice(["linux", "windows"]))
            addresses = [lan, lan.upper(), ts, f"{rng.choice(labels)}.local", rng.choice(labels)]
            identities = set()
            for addr in (a for a in addresses if a):
                identities.add((ssh_host_key_alias(m, addr) or addr).lower())
            self.assertEqual(identities, {lan.lower()}, (lan, ts, addresses))

    def test_worker_ssh_uses_the_machine_identity_after_a_dhcp_move(self) -> None:
        tr = FleetTransport(FleetConfig(machines=[PC, SPARK, HAWK]))
        moved = tr.build_ssh_args(PC, "danlin-hud.local")
        self.assertEqual(_opt_values(moved, "HostKeyAlias"), ["192.168.68.70"])
        self.assertEqual(_opt_values(moved, "StrictHostKeyChecking"), ["accept-new"])
        self.assertEqual(moved[-1], "danli@danlin-hud.local")

        self.assertEqual(_opt_values(tr.build_ssh_args(PC, "192.168.68.70"), "HostKeyAlias"), [])
        self.assertEqual(_opt_values(tr.build_ssh_args(SPARK, "100.85.241.120"), "HostKeyAlias"), ["spark01.local"])
        self.assertEqual(_opt_values(tr.build_ssh_args(HAWK, "hawk.csam.montclair.edu"), "HostKeyAlias"), [])

    def test_windows_discovery_never_switches_host_key_checking_off(self) -> None:
        """No address, private or not, may disable verification or discard known_hosts."""
        rng = random.Random(7)
        hosts = ["danlin-hud.local", "danlin-hud", "192.168.68.60", "10.0.0.5", "172.16.3.4", "100.93.148.108",
                 "127.0.0.1", "pc.example.com"]
        hosts += [f"192.168.{rng.randrange(256)}.{rng.randrange(1, 255)}" for _ in range(50)]
        seen_sftp: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = "Remote working directory: /C:/Users/danli\nRemote working directory: /C:/\n"
            stderr = ""

        def fake_run(cmd: list[str], **kw: object) -> _Done:
            seen_sftp.append(list(cmd))
            return _Done()

        for host in hosts:
            ssh_cmd = _build_direct_windows_ssh_cmd(PC, host)
            assert ssh_cmd is not None
            with (
                patch("remote_fleet.mac_integration.shutil.which", return_value="/usr/bin/sftp"),
                patch("remote_fleet.mac_integration.subprocess.run", side_effect=fake_run),
                patch("remote_fleet.mac_integration.load_mounts_registry", return_value={}),
            ):
                _discover_windows_via_pure_sftp(PC, host, __import__("pathlib").Path("/nonexistent/RemoteComputers/pc"))
            for cmd in (ssh_cmd, seen_sftp[-1]):
                joined = " ".join(cmd)
                self.assertEqual(_opt_values(cmd, "StrictHostKeyChecking"), ["accept-new"], joined)
                self.assertNotIn("UserKnownHostsFile", joined)
                expected_alias = [] if host == PC.lan_host else [PC.lan_host]
                self.assertEqual(_opt_values(cmd, "HostKeyAlias"), expected_alias, joined)

    def test_rclone_external_ssh_also_pins_the_identity(self) -> None:
        self.assertIn("HostKeyAlias=192.168.68.70", build_rclone_sftp_ssh_command(PC, "danlin-hud.local"))
        self.assertNotIn("HostKeyAlias", build_rclone_sftp_ssh_command(PC, "192.168.68.70"))
        hawk_cmd = build_rclone_sftp_ssh_command(HAWK, "hawk.csam.montclair.edu")
        self.assertIn("StrictHostKeyChecking=yes", hawk_cmd)
        self.assertNotIn("HostKeyAlias", hawk_cmd)


if __name__ == "__main__":
    unittest.main()
