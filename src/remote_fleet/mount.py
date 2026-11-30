"""Local workspace bridge: macOS soft `rclone serve nfs` / SSHFS mounts, dataset-safe code sync, live watch, and Start-Here launchpad."""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import unicodedata

from remote_fleet.config import (
    ActiveProjectState,
    FleetConfig,
    MachineConfig,
    WORKSPACE_MARKER_FILENAME,
)
from remote_fleet.transport import FleetTransport, IGNORED_DIRS


# Heavy dataset / checkpoint patterns excluded during code sync so large data stays on Sparks/PC
DATASET_IGNORE_DIRS = {
    "checkpoints",
    "datasets",
    "wandb",
    "mlruns",
    "outputs",
    "logs",
}

DATASET_IGNORE_GLOBS = (
    "*.pt",
    "*.pth",
    "*.safetensors",
    "*.ckpt",
    "*.onnx",
    "*.gguf",
    "*.bin",
    "*.parquet",
    "*.arrow",
    "*.feather",
    "*.h5",
    "*.hdf5",
    "*.npy",
    "*.npz",
    "*.tar",
    "*.tar.gz",
    "*.tgz",
    "*.zip",
    "*.7z",
    "*.mp4",
    "*.mov",
    "*.bag",
)

BRIDGE_META_FILES = {
    WORKSPACE_MARKER_FILENAME,
    ".mcp.json",
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
}


def get_repo_root() -> Path:
    """Return the root directory of the Plugin-over-remote-computers installation."""
    return Path(__file__).resolve().parents[2]


def _is_dataset_artifact(rel_path: str) -> bool:
    parts = rel_path.replace("\\", "/").split("/")
    if any(part in DATASET_IGNORE_DIRS for part in parts[:-1]):
        return True
    fname = parts[-1]
    return any(fnmatch.fnmatch(fname.lower(), pat) for pat in DATASET_IGNORE_GLOBS)


def compute_local_workspace_dir(
    config: FleetConfig, machine: MachineConfig, remote_path: str
) -> Path:
    """Compute deterministic local folder path under `~/Fleet/<machine_id>/<project_name>`."""
    base = Path(os.path.expanduser(config.fleet_mount_dir)).resolve()
    cleaned = remote_path.rstrip("/\\")
    leaf = cleaned.split("/")[-1].split("\\")[-1] or "root"
    if leaf in ("~", ".", ""):
        leaf = "home"
    safe_leaf = re.sub(r"[^A-Za-z0-9._-]+", "-", leaf).strip("-") or "project"
    return base / machine.id / safe_leaf


def safe_lexical_resolve(path: Path) -> Path:
    """Resolve parent directory symlinks (e.g. `/tmp` -> `/private/tmp`) WITHOUT calling `stat`/`lstat` on `path` itself.

    Crucial on macOS when `path` is a wedged hard NFS mountpoint: `Path.resolve()` calls `lstat(path)` which
    blocks in kernel RPC wait, whereas resolving `path.parent` (local APFS) + `path.name` never touches the NFS mount.
    """
    expanded = Path(os.path.abspath(os.path.expanduser(str(path))))
    if str(expanded) == expanded.anchor:
        return expanded
    try:
        return expanded.parent.resolve() / expanded.name
    except OSError:
        return expanded


def parse_macos_mount_output(raw: str) -> Dict[str, str]:
    """Parse `/sbin/mount` (`MNT_NOWAIT`) output into `{mount_point: options_str}`."""
    mounts: Dict[str, str] = {}
    for line in raw.splitlines():
        # Anchor at " on /": a device name may itself contain " on " (an SMB share "Photos on NAS").
        m = re.match(r"^.+?\s+on\s+(/.*)\s+\(([^()]*)\)\s*$", line.strip())
        if m:
            mounts[m.group(1)] = m.group(2)
    return mounts


def get_macos_mount_table() -> Optional[Dict[str, str]]:
    """Read the macOS kernel mount table via `/sbin/mount` (`getmntinfo(MNT_NOWAIT)` — never blocks on dead NFS)."""
    if platform.system().lower() != "darwin" or not os.path.exists("/sbin/mount"):
        return None
    try:
        proc = subprocess.run(
            ["/sbin/mount"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            return parse_macos_mount_output(proc.stdout)
    except (subprocess.TimeoutExpired, OSError):
        pass
    return None


def normalize_mount_path(path_str: str) -> str:
    """Normalize macOS/POSIX mountpoint paths (normpath + NFC) so `/sbin/mount` keys always match."""
    return unicodedata.normalize("NFC", os.path.normpath(path_str))


def is_mounted(path: Path) -> bool:
    """Check whether `path` is currently an active OS mountpoint without ever hanging on a dead NFS mount."""
    safe_path = safe_lexical_resolve(path)
    expanded_str = os.path.abspath(os.path.expanduser(str(path)))

    table = get_macos_mount_table()
    if table is not None:
        if str(safe_path) in table or expanded_str in table:
            return True
        norm_targets = {normalize_mount_path(str(safe_path)), normalize_mount_path(expanded_str)}
        return any(normalize_mount_path(k) in norm_targets for k in table.keys())

    out: Dict[str, bool] = {}

    def _ismount_worker() -> None:
        try:
            out["mounted"] = os.path.ismount(str(safe_path))
        except Exception:
            out["mounted"] = False

    t = threading.Thread(target=_ismount_worker, daemon=True)
    t.start()
    t.join(timeout=2.0)
    return bool(out.get("mounted", False))


def create_launchpad_workspace(
    fleet_mount_dir: str = "~/Fleet",
    python_executable: Optional[str] = None,
) -> Path:
    """Create `~/Fleet/Start-Here` — open this folder in ANY harness on your Mac to start a remote project."""
    base = Path(os.path.expanduser(fleet_mount_dir)).resolve()
    launchpad = base / "Start-Here"
    launchpad.mkdir(parents=True, exist_ok=True)

    py_exe = python_executable or sys.executable or "python3"
    repo_src = str(get_repo_root() / "src")
    mcp_payload = {
        "mcpServers": {
            "remote-fleet": {
                "command": py_exe,
                "args": ["-m", "remote_fleet.mcp_server"],
                "env": {"PYTHONPATH": repo_src},
            }
        }
    }
    (launchpad / ".mcp.json").write_text(
        json.dumps(mcp_payload, indent=2) + "\n", encoding="utf-8"
    )

    launchpad_doc = """# Remote Fleet Launchpad (Start a New Project on Any Machine)

You are running on the user's **local interface/terminal machine** (e.g., Mac Mini), while heavy compute and large local datasets live on their remote machines (**PC** and **DGX Sparks** over Home LAN / Tailscale).

## Mandatory Startup Behavior in This Folder

1. **Immediately offer to pick a target computer & folder**:
   - Call `fleet_list_machines(probe=true, include_load=true)` to show all configured online computers (e.g., `mac-mini`, `pc`, `spark01`, `spark03`, `spark04`) along with their live LAN/Tailscale latency and CPU/GPU load.
   - Let the user browse folders with `fleet_browse_folders(machine=...)` and either pick an existing folder (`fleet_select_project`) or create a new project folder (`fleet_create_project`).
2. **Keep ALL files, changes, and heavy computation on the remote machine**:
   - Do **NOT** create project source files inside this `Start-Here` folder or run heavy CPU/GPU jobs locally on this Mac.
   - Use `fleet_read_file`, `fleet_write_file`, `fleet_edit_file`, `fleet_list_files`, and `fleet_search_files` so every file change stays directly in the selected folder on the remote machine (with full access to its local `/data` or drives).
   - Use `fleet_run_command` for quick commands/tests on the remote machine, and `fleet_start_job` / `fleet_job_status` / `fleet_job_logs` for heavy or long-running calculations so this harness never blocks or slows down.
"""
    for doc_name in ("GEMINI.md", "CLAUDE.md", "AGENTS.md", "README.md"):
        (launchpad / doc_name).write_text(launchpad_doc, encoding="utf-8")

    return launchpad


def _write_harness_bridge_files(
    local_dir: Path,
    machine: MachineConfig,
    remote_path: str,
) -> None:
    """Write `.remote-fleet.json`, `.mcp.json`, `GEMINI.md`, `CLAUDE.md`, and `AGENTS.md` into a linked workspace."""
    local_dir.mkdir(parents=True, exist_ok=True)
    state = ActiveProjectState(
        machine_id=machine.id,
        remote_path=remote_path,
        local_workspace_path=str(local_dir),
    )
    (local_dir / WORKSPACE_MARKER_FILENAME).write_text(
        json.dumps(state.to_dict(), indent=2) + "\n",
        encoding="utf-8",
    )

    repo_src = str(get_repo_root() / "src")
    mcp_payload = {
        "mcpServers": {
            "remote-fleet": {
                "command": sys.executable or "python3",
                "args": ["-m", "remote_fleet.mcp_server"],
                "env": {
                    "PYTHONPATH": repo_src,
                    "REMOTE_FLEET_MACHINE": machine.id,
                    "REMOTE_FLEET_PATH": remote_path,
                },
            }
        }
    }
    mcp_file = local_dir / ".mcp.json"
    mcp_file.write_text(json.dumps(mcp_payload, indent=2) + "\n", encoding="utf-8")

    instructions = f"""# Remote Fleet Linked Workspace (`{machine.id}:{remote_path}`)

This local folder (`{local_dir}`) is a lightweight control handle on your interface machine pointing to:

- **Target Computer**: `{machine.id}` ({machine.name})
- **Remote Project Folder**: `{remote_path}`

## Rules for Working on This Project

1. **Keep files, edits, and data on `{machine.id}` — NOT only on this local machine**:
   - Perform all file reads, writes, surgical edits, and code searches directly on `{machine.id}` using the `remote-fleet` MCP tools: `fleet_read_file`, `fleet_write_file`, `fleet_edit_file`, `fleet_list_files`, and `fleet_search_files`.
   - You can also read any other local dataset path on `{machine.id}` (such as `/data/...` or `~/datasets/...`) by passing that absolute path to `fleet_read_file`, `fleet_list_files`, or `fleet_run_command`.
2. **Keep heavy calculations off this interface computer**:
   - Execute builds, tests, python scripts, and GPU workloads on `{machine.id}` via `fleet_run_command` (runs inside `{remote_path}`).
   - For heavy or long-running training/calculation jobs on `{machine.id}`, use `fleet_start_job`, `fleet_job_status`, and `fleet_job_logs` so `{machine.id}` runs detached without slowing down or timing out this harness.
3. **CLI Fallback (`fleet`)**:
   - `fleet ls`, `fleet read <file>`, `fleet exec -- <cmd>`, `fleet jobs start -- <cmd>`, `fleet sync pull`, `fleet sync push`.
"""
    for doc_name in ("GEMINI.md", "CLAUDE.md", "AGENTS.md"):
        doc_path = local_dir / doc_name
        if not doc_path.exists():
            doc_path.write_text(instructions, encoding="utf-8")


def mount_sshfs(
    transport: FleetTransport,
    machine: MachineConfig,
    remote_path: str,
    local_dir: Path,
) -> Dict[str, Any]:
    """Mount `machine:remote_path` onto `local_dir` using macOS soft `rclone serve nfs` (no macFUSE!) or `sshfs`."""
    ep = transport.resolve_endpoint(machine)
    if ep.transport == "local":
        return {
            "ok": True,
            "mode": "local",
            "local_path": os.path.expanduser(remote_path),
            "message": "Target machine is the current computer; using local directory directly.",
        }
    if not ep.reachable:
        return {"ok": False, "error": f"Machine '{machine.id}' is unreachable: {ep.error}"}

    local_dir = safe_lexical_resolve(local_dir)
    if is_mounted(local_dir):
        return {
            "ok": True,
            "mode": "mount",
            "local_path": str(local_dir),
            "already_mounted": True,
            "endpoint": ep.to_dict(),
        }

    try:
        local_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"Cannot access local mount directory {local_dir}: {exc}"}

    inspected = transport.run_worker_op(
        machine, {"op": "inspect_project", "path": remote_path, "create_if_missing": False}
    )
    resolved_remote = inspected.get("path", remote_path) if inspected.get("ok") else remote_path

    rclone_bin = shutil.which("rclone")
    if not rclone_bin:
        for cand in (
            Path.home() / ".local" / "bin" / "rclone",
            Path("/opt/homebrew/bin/rclone"),
            Path("/usr/local/bin/rclone"),
        ):
            if cand.is_file() and os.access(cand, os.X_OK):
                rclone_bin = str(cand)
                break
    is_macos = platform.system().lower() == "darwin"
    sshfs_bin = shutil.which("sshfs")

    # 1. On macOS, ALWAYS use soft-NFS `_mount_sftp_directory` (`rclone serve nfs` + `soft,intr,nolocks,locallocks,nfc`)
    # instead of legacy hard `rclone nfsmount` which can wedge Finder!
    if rclone_bin and is_macos:
        from remote_fleet.mac_integration import _mount_sftp_directory

        safe_leaf = re.sub(r"[^A-Za-z0-9._-]+", "-", local_dir.name).strip("-") or "root"
        res = _mount_sftp_directory(
            machine=machine,
            ep_dict=ep.to_dict(),
            host=ep.host,
            remote_target=resolved_remote,
            mount_point=local_dir,
            vol_label=f"Fleet-{machine.id}-{safe_leaf}",
            log_stem=f"ws-{machine.id}-{safe_leaf}",
            allow_empty_fallback=False,
        )
        if res.get("ok"):
            return {
                "ok": True,
                "mode": str(res.get("engine") or "rclone-serve-nfs-soft"),
                "local_path": str(res.get("mount_point") or local_dir),
                "remote_path": resolved_remote,
                "already_mounted": bool(res.get("already_mounted")),
                "endpoint": ep.to_dict(),
            }
        if not sshfs_bin:
            return {
                "ok": False,
                "error": str(res.get("error") or f"Failed to mount {machine.id}:{resolved_remote}"),
                "endpoint": ep.to_dict(),
            }

    # 2. On Linux/non-macOS when sshfs is absent, use `rclone mount` (FUSE)
    if rclone_bin and not is_macos and not sshfs_bin:
        ssh_parts = [
            shutil.which("ssh") or "/usr/bin/ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
        ]
        if machine.port and machine.port != 22:
            ssh_parts.extend(["-p", str(machine.port)])
        if machine.ssh_identity_file:
            ssh_parts.extend(["-i", os.path.expanduser(machine.ssh_identity_file)])
        ssh_parts.append(f"{machine.user}@{ep.host}" if machine.user else ep.host)
        ssh_ext = " ".join(f'"{p}"' if " " in p else p for p in ssh_parts)

        rclone_path = (
            f"/{resolved_remote}"
            if (len(resolved_remote) >= 2 and resolved_remote[0].isalpha() and resolved_remote[1] == ":")
            else resolved_remote
        )
        cmd = [
            rclone_bin,
            "mount",
            f":sftp:{rclone_path}",
            str(local_dir),
            "--sftp-ssh",
            ssh_ext,
            "--daemon",
            "--daemon-wait",
            "5s",
            "--vfs-cache-mode",
            "writes",
            "--vfs-fast-fingerprint",
        ]
        try:
            proc: Optional[subprocess.CompletedProcess[str]] = subprocess.run(
                cmd, capture_output=True, text=True, timeout=25, check=False
            )
        except (subprocess.TimeoutExpired, OSError):
            proc = None
        if (proc is not None and proc.returncode == 0) or is_mounted(local_dir):
            return {
                "ok": True,
                "mode": "rclone-mount",
                "local_path": str(local_dir),
                "remote_path": resolved_remote,
                "endpoint": ep.to_dict(),
            }

    # 2. Try `sshfs`
    if sshfs_bin:
        target_spec = (
            f"{machine.user}@{ep.host}:{resolved_remote}"
            if machine.user
            else f"{ep.host}:{resolved_remote}"
        )
        cmd = [
            sshfs_bin,
            target_spec,
            str(local_dir),
            "-o",
            "reconnect,ServerAliveInterval=15,ServerAliveCountMax=3",
        ]
        if machine.port and machine.port != 22:
            cmd.extend(["-p", str(machine.port)])
        if machine.ssh_identity_file:
            cmd.extend(["-o", f"IdentityFile={os.path.expanduser(machine.ssh_identity_file)}"])

        try:
            proc2 = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "error": f"sshfs mount failed: {exc}",
                "endpoint": ep.to_dict(),
            }
        if proc2.returncode == 0:
            return {
                "ok": True,
                "mode": "sshfs",
                "local_path": str(local_dir),
                "remote_path": resolved_remote,
                "endpoint": ep.to_dict(),
            }
        return {
            "ok": False,
            "error": f"sshfs mount failed: {proc2.stderr.strip() or proc2.stdout.strip()}",
            "endpoint": ep.to_dict(),
        }

    hint = (
        "Install `rclone` (`brew install rclone` — mounts on macOS without macFUSE!) or use `--mode link` / `--mode sync`."
        if is_macos
        else "Install `sshfs` or `rclone`, or use `--mode link` / `--mode sync`."
    )
    return {"ok": False, "error": f"Neither rclone nor sshfs is installed. {hint}"}


def unmount_sshfs(local_dir: Path) -> Dict[str, Any]:
    """Unmount an rclone/NFS/SSHFS-mounted directory immediately (even if wedged or open in macOS Finder)."""
    resolved = safe_lexical_resolve(local_dir)
    if not is_mounted(resolved):
        return {"ok": True, "unmounted": False, "message": f"{resolved} is not currently mounted."}

    is_macos = platform.system().lower() == "darwin"
    candidates = (
        [
            ["diskutil", "unmount", "force", str(resolved)],
            ["/sbin/umount", "-f", str(resolved)],
            ["umount", "-f", str(resolved)],
        ]
        if is_macos
        else [
            ["umount", str(resolved)],
            ["fusermount", "-u", str(resolved)],
            ["fusermount3", "-u", str(resolved)],
            ["umount", "-f", str(resolved)],
        ]
    )

    # Peel up to 3 layers in case multiple mounts were ever stacked on the same path
    for _layer in range(3):
        if not is_mounted(resolved):
            return {"ok": True, "unmounted": True, "local_path": str(resolved)}
        dislodged_layer = False
        for candidate_cmd in candidates:
            exe = candidate_cmd[0] if os.path.isabs(candidate_cmd[0]) else shutil.which(candidate_cmd[0])
            if not exe:
                continue
            try:
                proc = subprocess.run(
                    [exe, *candidate_cmd[1:]], capture_output=True, text=True, timeout=8, check=False
                )
            except (subprocess.TimeoutExpired, OSError):
                continue
            for _ in range(8):
                if not is_mounted(resolved):
                    return {"ok": True, "unmounted": True, "local_path": str(resolved)}
                time.sleep(0.08)
            if proc.returncode == 0:
                # Peeled one layer of a stacked mount; loop to peel the next layer
                dislodged_layer = True
                break
        if not dislodged_layer:
            break

    if not is_mounted(resolved):
        return {"ok": True, "unmounted": True, "local_path": str(resolved)}
    return {"ok": False, "error": f"Failed to unmount {resolved}"}


def sync_workspace(
    transport: FleetTransport,
    machine: MachineConfig,
    remote_path: str,
    local_dir: Path,
    direction: str = "pull",
    delete: bool = False,
    include_datasets: bool = False,
) -> Dict[str, Any]:
    """Synchronize code files between `local_dir` and `machine:remote_path` (`pull` or `push`).

    By default, excludes heavy dataset/checkpoint files (`*.pt`, `*.safetensors`, `*.parquet`, `datasets/`, etc.)
    so large local data stays on the PC/Sparks without filling up the Mac Mini.
    """
    if direction not in ("pull", "push"):
        return {"ok": False, "error": f"Invalid sync direction '{direction}'; expected 'pull' or 'push'."}

    ep = transport.resolve_endpoint(machine)
    if ep.transport == "local":
        return {
            "ok": True,
            "direction": direction,
            "engine": "noop-local",
            "local_path": os.path.expanduser(remote_path),
            "message": "Machine is local; no network sync needed.",
        }
    if not ep.reachable:
        return {"ok": False, "error": f"Machine '{machine.id}' is unreachable: {ep.error}"}

    inspected = transport.run_worker_op(
        machine,
        {"op": "inspect_project", "path": remote_path, "create_if_missing": direction == "push"},
    )
    if not inspected.get("ok"):
        return inspected
    resolved_remote = inspected["path"]

    local_dir = local_dir.expanduser().resolve()
    local_dir.mkdir(parents=True, exist_ok=True)

    # Prefer rsync when available locally, on POSIX remote hosts, and using real ssh
    if (
        shutil.which("rsync")
        and machine.os != "windows"
        and not os.environ.get("REMOTE_FLEET_SSH_BIN")
    ):
        ssh_parts = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if machine.port and machine.port != 22:
            ssh_parts.extend(["-p", str(machine.port)])
        if machine.ssh_identity_file:
            ssh_parts.extend(["-i", os.path.expanduser(machine.ssh_identity_file)])

        trimmed_remote = resolved_remote.rstrip("/")
        remote_spec = (
            f"{machine.user}@{ep.host}:{trimmed_remote}/"
            if machine.user
            else f"{ep.host}:{trimmed_remote}/"
        )
        trimmed_local = str(local_dir).rstrip("/")
        local_spec = f"{trimmed_local}/"

        cmd = ["rsync", "-az", "--max-size=5m" if not include_datasets else "--max-size=10g"]
        if delete:
            cmd.append("--delete")
        for ignored in sorted(IGNORED_DIRS - {".git"}):
            cmd.extend(["--exclude", ignored])
        if not include_datasets:
            for d_ign in sorted(DATASET_IGNORE_DIRS):
                cmd.extend(["--exclude", f"{d_ign}/"])
            for g_ign in DATASET_IGNORE_GLOBS:
                cmd.extend(["--exclude", g_ign])
        for meta_f in sorted(BRIDGE_META_FILES):
            cmd.extend(["--exclude", meta_f])
        cmd.extend(["-e", " ".join(shlex.quote(p) for p in ssh_parts)])

        if direction == "pull":
            cmd.extend([remote_spec, local_spec])
        else:
            cmd.extend([local_spec, remote_spec])

        try:
            rsync_proc: Optional[subprocess.CompletedProcess[str]] = subprocess.run(
                cmd, capture_output=True, text=True, timeout=180, check=False
            )
        except (subprocess.TimeoutExpired, OSError):
            rsync_proc = None
        if rsync_proc is not None and rsync_proc.returncode == 0:
            _write_harness_bridge_files(local_dir, machine, resolved_remote)
            return {
                "ok": True,
                "direction": direction,
                "engine": "rsync",
                "local_path": str(local_dir),
                "remote_path": resolved_remote,
                "endpoint": ep.to_dict(),
            }

    # Portable fallback (works on Windows, macOS, Linux, and custom SSH wrappers without rsync)
    if direction == "pull":
        listing = transport.run_worker_op(
            machine,
            {"op": "list_files", "base_dir": resolved_remote, "path": "", "max_depth": 6, "max_entries": 400},
            timeout_sec=60,
        )
        if not listing.get("ok"):
            return listing
        synced_files = 0
        for item in listing.get("items", []):
            if item.get("type") != "file":
                continue
            rel_path = item["path"]
            if not include_datasets and _is_dataset_artifact(rel_path):
                continue
            if item.get("size", 0) > 2_000_000:
                continue
            read_res = transport.run_worker_op(
                machine,
                {"op": "read_file", "base_dir": resolved_remote, "path": rel_path},
                timeout_sec=30,
            )
            if read_res.get("ok"):
                dest = local_dir / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(read_res["content"], encoding="utf-8")
                synced_files += 1
        _write_harness_bridge_files(local_dir, machine, resolved_remote)
        return {
            "ok": True,
            "direction": "pull",
            "engine": "ssh-worker",
            "files_synced": synced_files,
            "local_path": str(local_dir),
            "remote_path": resolved_remote,
            "endpoint": ep.to_dict(),
        }
    else:
        synced_files = 0
        for root_str, dirs, files in os.walk(local_dir):
            dirs[:] = [
                d
                for d in dirs
                if d not in IGNORED_DIRS
                and (include_datasets or d not in DATASET_IGNORE_DIRS)
                and not d.startswith(".")
            ]
            for fname in files:
                if fname in BRIDGE_META_FILES:
                    continue
                fpath = Path(root_str) / fname
                rel = str(fpath.relative_to(local_dir)).replace("\\", "/")
                if not include_datasets and _is_dataset_artifact(rel):
                    continue
                try:
                    raw = fpath.read_bytes()
                    if len(raw) > 2_000_000 or b"\x00" in raw[:4096]:
                        continue
                    text = raw.decode("utf-8")
                except Exception:
                    continue
                wres = transport.run_worker_op(
                    machine,
                    {"op": "write_file", "base_dir": resolved_remote, "path": rel, "content": text},
                    timeout_sec=30,
                )
                if wres.get("ok"):
                    synced_files += 1
        return {
            "ok": True,
            "direction": "push",
            "engine": "ssh-worker",
            "files_synced": synced_files,
            "local_path": str(local_dir),
            "remote_path": resolved_remote,
            "endpoint": ep.to_dict(),
        }


def watch_workspace(
    transport: FleetTransport,
    machine: MachineConfig,
    remote_path: str,
    local_dir: Path,
    interval_sec: float = 1.5,
    max_cycles: Optional[int] = None,
    print_fn: Callable[[str], None] = print,
) -> int:
    """Pull lightweight code files once, then auto-push any local file edits to `machine:remote_path`."""
    init_pull = sync_workspace(transport, machine, remote_path, local_dir, direction="pull")
    if not init_pull.get("ok"):
        print_fn(f"Initial pull failed: {init_pull.get('error')}")
        return 1
    resolved_remote = init_pull.get("remote_path", remote_path)
    local_dir = Path(init_pull["local_path"]).resolve()

    def _snapshot() -> Dict[str, float]:
        mtimes: Dict[str, float] = {}
        for root_str, dirs, files in os.walk(local_dir):
            dirs[:] = [
                d for d in dirs if d not in IGNORED_DIRS and d not in DATASET_IGNORE_DIRS and not d.startswith(".")
            ]
            for fname in files:
                if fname in BRIDGE_META_FILES:
                    continue
                fpath = Path(root_str) / fname
                rel = str(fpath.relative_to(local_dir)).replace("\\", "/")
                if _is_dataset_artifact(rel):
                    continue
                try:
                    st = fpath.stat()
                    if st.st_size <= 2_000_000:
                        mtimes[rel] = st.st_mtime
                except OSError:
                    continue
        return mtimes

    known = _snapshot()
    print_fn(
        f"Watching {local_dir} -> {machine.id}:{resolved_remote} "
        f"({len(known)} code files mirrored; datasets stay on {machine.id}). Press Ctrl+C to stop."
    )

    cycles = 0
    try:
        while True:
            if max_cycles is not None and cycles >= max_cycles:
                break
            time.sleep(interval_sec)
            cycles += 1
            current = _snapshot()
            changed = [rel for rel, mt in current.items() if known.get(rel) != mt]
            for rel in changed:
                fpath = local_dir / rel
                try:
                    content = fpath.read_text(encoding="utf-8")
                except Exception:
                    continue
                res = transport.run_worker_op(
                    machine,
                    {"op": "write_file", "base_dir": resolved_remote, "path": rel, "content": content},
                    timeout_sec=20,
                )
                if res.get("ok"):
                    print_fn(f"  [synced -> {machine.id}] {rel}")
                    known[rel] = current[rel]
    except KeyboardInterrupt:
        print_fn("\nStopped workspace watcher.")
    return 0


def prepare_local_workspace(
    config: FleetConfig,
    transport: FleetTransport,
    machine: MachineConfig,
    remote_path: str,
    mode: str = "link",  # "link" | "sync" | "sshfs"
) -> Dict[str, Any]:
    """Prepare a local folder that any harness can open for `machine:remote_path`."""
    ep = transport.resolve_endpoint(machine)
    if ep.transport == "local":
        local_real = str(Path(os.path.expanduser(remote_path)).resolve())
        return {
            "ok": True,
            "mode": "local",
            "local_path": local_real,
            "remote_path": local_real,
            "endpoint": ep.to_dict(),
        }

    local_dir = compute_local_workspace_dir(config, machine, remote_path)
    if mode == "sshfs":
        return mount_sshfs(transport, machine, remote_path, local_dir)
    if mode == "sync":
        return sync_workspace(transport, machine, remote_path, local_dir, direction="pull")

    inspected = transport.run_worker_op(
        machine, {"op": "inspect_project", "path": remote_path, "create_if_missing": False}
    )
    resolved_remote = inspected["path"] if inspected.get("ok") else remote_path
    _write_harness_bridge_files(local_dir, machine, resolved_remote)
    return {
        "ok": True,
        "mode": "link",
        "local_path": str(local_dir),
        "remote_path": resolved_remote,
        "endpoint": ep.to_dict(),
    }
