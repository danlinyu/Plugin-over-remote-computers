"""Slurm cluster (`hawk`) guards: no detached compute on the login node, verified SSH host keys."""

import unittest
from unittest.mock import patch

from remote_fleet.config import FleetConfig, MachineConfig
from remote_fleet.mac_integration import _select_verified_rclone_sftp_flags, build_rclone_sftp_ssh_command
from remote_fleet.transport import EndpointStatus, FleetTransport


class SlurmGuardTests(unittest.TestCase):
    def test_rejects_detached_compute_before_contacting_host(self) -> None:
        machine = MachineConfig(id="hawk", name="Hawk", tags=["slurm"])
        transport = FleetTransport(FleetConfig(machines=[machine]))
        with patch.object(transport, "resolve_endpoint") as resolve:
            result = transport.run_worker_op(machine, {"op": "start_job", "command": "python train.py"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "scheduler_required")
        resolve.assert_not_called()

    def test_keeps_file_operations_available(self) -> None:
        machine = MachineConfig(id="hawk", name="Hawk", tags=["slurm"])
        transport = FleetTransport(FleetConfig(machines=[machine]))
        endpoint = EndpointStatus("hawk", "lan", "hawk.example", 22, True)
        with (
            patch.object(transport, "resolve_endpoint", return_value=endpoint),
            patch.object(transport, "_exec_worker_on_endpoint", return_value={"ok": True, "text": "hello"}) as execute,
        ):
            result = transport.run_worker_op(machine, {"op": "read_file", "path": "example.txt"})
        self.assertTrue(result["ok"])
        execute.assert_called_once()

    def test_detached_jobs_still_allowed_on_ordinary_machines(self) -> None:
        machine = MachineConfig(id="spark01", name="Spark 01", tags=["linux", "gpu", "spark"])
        transport = FleetTransport(FleetConfig(machines=[machine]))
        endpoint = EndpointStatus("spark01", "lan", "spark01.local", 22, True)
        with (
            patch.object(transport, "resolve_endpoint", return_value=endpoint),
            patch.object(transport, "_exec_worker_on_endpoint", return_value={"ok": True, "job_id": "j1"}) as execute,
        ):
            result = transport.run_worker_op(machine, {"op": "start_job", "command": "python train.py"})
        self.assertTrue(result["ok"])
        execute.assert_called_once()

    def test_slurm_mount_uses_verified_host_key(self) -> None:
        machine = MachineConfig(id="hawk", name="Hawk", user="yud", tags=["slurm"])
        command = build_rclone_sftp_ssh_command(machine, "hawk.csam.montclair.edu")
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertNotIn("accept-new", command)

        ordinary = MachineConfig(id="spark01", name="Spark 01", user="danlinyu", tags=["linux"])
        self.assertIn("StrictHostKeyChecking=accept-new", build_rclone_sftp_ssh_command(ordinary, "spark01.local"))

    def test_slurm_mount_never_uses_rclone_builtin_ssh_client(self) -> None:
        """rclone's built-in SSH client skips host-key verification, so a Slurm host must only ever be
        offered the `--sftp-ssh` (system `/usr/bin/ssh`) candidate."""
        machine = MachineConfig(id="hawk", name="Hawk", user="yud", os="linux", tags=["slurm", "vpn"])
        seen_cmds: list[list[str]] = []

        class _Done:
            returncode = 0
            stdout = "projects/\n"
            stderr = ""

        def fake_run(cmd: list[str], **kwargs: object) -> _Done:
            seen_cmds.append(list(cmd))
            return _Done()

        with (
            patch("remote_fleet.mac_integration._detect_default_ssh_key", return_value="/tmp/fake_hawk_key"),
            patch("remote_fleet.mac_integration.subprocess.run", side_effect=fake_run),
        ):
            path, flags, err = _select_verified_rclone_sftp_flags(
                "/usr/local/bin/rclone", machine, "hawk.csam.montclair.edu", "/home/yud", allow_empty_fallback=False
            )
        self.assertEqual(path, "/home/yud")
        self.assertEqual(err, "")
        assert flags is not None
        self.assertIn("--sftp-ssh", flags)
        self.assertNotIn("--sftp-key-file", flags)
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn("StrictHostKeyChecking=yes", " ".join(seen_cmds[0]))


if __name__ == "__main__":
    unittest.main()
