"""Transport layer: LAN-first / Tailscale-fallback endpoint resolution, local & SSH execution."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import difflib
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import uuid

from remote_fleet.config import (
    FleetConfig,
    MachineConfig,
    TailscaleNodeInfo,
    _is_ip_literal,
    format_wsl_path,
    get_registered_wsl_mounts,
    is_local_tailscale_running,
    is_self_machine,
    is_tailscale_only_host,
    parse_wsl_path,
    resolve_windows_wsl_drive_alias,
    ssh_host_key_alias,
)


IGNORED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    "target",
    "dist",
    "build",
}


@dataclass
class EndpointStatus:
    """Reachability and transport details for a machine."""

    machine_id: str
    transport: str  # "local" | "lan" | "tailscale" | "unreachable"
    host: str
    port: int
    reachable: bool
    latency_ms: Optional[float] = None
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "machine_id": self.machine_id,
            "transport": self.transport,
            "host": self.host,
            "port": self.port,
            "reachable": self.reachable,
            "latency_ms": round(self.latency_ms, 2) if self.latency_ms is not None else None,
            "error": self.error,
        }


# Embedded pure-Python worker executed identically in-process (for local machine)
# or over SSH stdin (for remote Linux, macOS, WSL, or Windows machines with Python).
REMOTE_WORKER_SOURCE = r'''
import difflib
import fnmatch
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys

IGNORED_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next", "target", "dist", "build",
}

def _expand(p: str) -> Path:
    if not p or p == "~":
        return Path.home().resolve()
    expanded = os.path.expanduser(os.path.expandvars(p))
    return Path(expanded).resolve()

def _resolve_target(base_dir: str, rel_or_abs: str) -> Path:
    if not rel_or_abs:
        return _expand(base_dir)
    expanded = os.path.expanduser(os.path.expandvars(rel_or_abs))
    p = Path(expanded)
    if p.is_absolute():
        return p.resolve()
    return (_expand(base_dir) / p).resolve()

def _windows_drives():
    if os.name != "nt":
        return []
    drives = []
    try:
        import ctypes
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if not (bitmask & (1 << i)):
                continue
            letter = chr(ord("A") + i)
            if letter in ("A", "B"):
                continue
            root = f"{letter}:\\"
            dtype = ctypes.windll.kernel32.GetDriveTypeW(root)
            # 2=REMOVABLE (USB/SD), 3=FIXED (NVMe/SSD/HDD/External USB), 4=REMOTE, 6=RAMDISK (skip 5=CDROM).
            # Never call os.path.isdir(root) here: spinning up 8 parked USB/SATA HDDs sequentially takes 15-40s!
            if dtype in (2, 3, 4, 6):
                drives.append(f"{letter}:/")
    except Exception:
        drives = ["C:/"]
    return drives or ["C:/"]

def _posix_extra_roots():
    if os.name == "nt":
        return []
    extra = []
    seen = set()
    for p_str in ("/data", "/raid", "/scratch", "/datasets"):
        p_obj = Path(p_str)
        if p_obj.is_dir():
            extra.append(p_str)
            seen.add(p_str)
    uname = Path.home().name
    for base_str in ("/mnt", "/media", f"/media/{uname}", f"/run/media/{uname}"):
        b_obj = Path(base_str)
        if b_obj.is_dir():
            try:
                for child in sorted(b_obj.iterdir()):
                    if child.is_dir() and not child.name.startswith(".") and str(child) not in seen:
                        if str(child) in (f"/media/{uname}", f"/run/media/{uname}"):
                            continue
                        try:
                            if any(child.iterdir()):
                                extra.append(str(child))
                                seen.add(str(child))
                        except OSError:
                            pass
            except OSError:
                pass
    return extra

def handle(req: dict) -> dict:
    op = req.get("op")
    if op == "ping":
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "os": platform.system().lower(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "home": str(Path.home()),
            "drives": _windows_drives(),
            "extra_roots": _posix_extra_roots(),
        }

    if op == "browse_folders":
        raw_path = (req.get("path") or "").strip()
        include_hidden = bool(req.get("include_hidden", False))
        default_roots = req.get("default_roots") or ["~/projects", "~"]
        resolved_roots = []
        for r in default_roots:
            rp = _expand(r)
            resolved_roots.append({"label": r, "path": str(rp), "exists": rp.is_dir()})
        for drv in _windows_drives():
            resolved_roots.append({"label": drv, "path": drv, "exists": True})
        for ext_r in _posix_extra_roots():
            resolved_roots.append({"label": ext_r, "path": ext_r, "exists": True})
        if os.name != "nt":
            resolved_roots.append({"label": "/", "path": "/", "exists": True})

        if not raw_path:
            # Pick first existing default root or home
            target = Path.home().resolve()
            for item in resolved_roots:
                if item["exists"]:
                    target = Path(item["path"]).resolve()
                    break
        else:
            target = _expand(raw_path)

        if not target.exists():
            return {
                "ok": False,
                "error": f"Path does not exist: {target}",
                "requested_path": str(target),
                "roots": resolved_roots,
            }
        if not target.is_dir():
            target = target.parent

        dirs = []
        files = []
        try:
            for entry in sorted(target.iterdir(), key=lambda e: e.name.lower()):
                if not include_hidden and entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir():
                        try:
                            is_git = (entry / ".git").exists()
                        except OSError:
                            is_git = False
                        dirs.append({
                            "name": entry.name,
                            "path": str(entry),
                            "is_git_repo": is_git,
                        })
                    elif entry.is_file():
                        files.append(entry.name)
                except OSError:
                    continue
        except OSError as exc:
            return {
                "ok": False,
                "error": f"Permission denied reading {target}: {exc}",
                "path": str(target),
                "roots": resolved_roots,
            }

        parent = str(target.parent) if target.parent != target else ""
        return {
            "ok": True,
            "path": str(target),
            "parent": parent,
            "is_git_repo": (target / ".git").exists(),
            "directories": dirs,
            "file_count": len(files),
            "sample_files": files[:30],
            "roots": resolved_roots,
        }

    if op == "inspect_project":
        target = _expand(req["path"])
        create_if_missing = bool(req.get("create_if_missing", False))
        init_git = bool(req.get("init_git", False))
        template = (req.get("template") or "").strip().lower()

        created = False
        if not target.exists():
            if not create_if_missing:
                return {"ok": False, "error": f"Folder does not exist: {target}"}
            target.mkdir(parents=True, exist_ok=True)
            created = True

        if not target.is_dir():
            return {"ok": False, "error": f"Path is not a directory: {target}"}

        if template == "python" and not (target / "pyproject.toml").exists():
            pkg_name = re.sub(r"[^a-zA-Z0-9_]", "_", target.name.lower()).strip("_") or "app"
            (target / "pyproject.toml").write_text(
                f'[project]\nname = "{target.name}"\nversion = "0.1.0"\nrequires-python = ">=3.10"\n',
                encoding="utf-8",
            )
            (target / "README.md").write_text(f"# {target.name}\n", encoding="utf-8")
            src_dir = target / "src" / pkg_name
            src_dir.mkdir(parents=True, exist_ok=True)
            (src_dir / "__init__.py").write_text("", encoding="utf-8")
        elif template == "node" and not (target / "package.json").exists():
            (target / "package.json").write_text(
                json.dumps({"name": target.name.lower(), "version": "0.1.0", "private": True}, indent=2) + "\n",
                encoding="utf-8",
            )
            (target / "README.md").write_text(f"# {target.name}\n", encoding="utf-8")

        if init_git and not (target / ".git").exists() and shutil.which("git"):
            try:
                subprocess.run(["git", "init"], cwd=str(target), capture_output=True, text=True, timeout=10, check=False)
            except (subprocess.TimeoutExpired, OSError):
                pass

        is_git = (target / ".git").exists()
        git_branch = ""
        git_status = ""
        if is_git and shutil.which("git"):
            try:
                b = subprocess.run(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    cwd=str(target), capture_output=True, text=True, timeout=3, check=False
                )
                if b.returncode == 0:
                    git_branch = b.stdout.strip()
            except (subprocess.TimeoutExpired, OSError):
                pass
            try:
                s = subprocess.run(
                    ["git", "status", "--short"],
                    cwd=str(target), capture_output=True, text=True, timeout=3, check=False
                )
                if s.returncode == 0:
                    git_status = "\n".join(s.stdout.splitlines()[:20])
            except (subprocess.TimeoutExpired, OSError):
                pass

        gpu_info = []
        if shutil.which("nvidia-smi"):
            try:
                g = subprocess.run(
                    ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                    capture_output=True, text=True, timeout=3, check=False
                )
                if g.returncode == 0 and g.stdout.strip():
                    gpu_info = [line.strip() for line in g.stdout.splitlines() if line.strip()]
            except (subprocess.TimeoutExpired, OSError):
                gpu_info = ["GPU busy (nvidia-smi timed out)"]

        entries = []
        try:
            for e in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))[:40]:
                try:
                    entries.append(e.name + ("/" if e.is_dir() else ""))
                except OSError:
                    continue
        except OSError:
            pass

        return {
            "ok": True,
            "path": str(target),
            "created": created,
            "hostname": socket.gethostname(),
            "os": platform.system().lower(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "is_git_repo": is_git,
            "git_branch": git_branch,
            "git_status_short": git_status,
            "gpus": gpu_info,
            "entries": entries,
        }

    if op == "list_files":
        root = _resolve_target(req.get("base_dir", "~"), req.get("path", ""))
        max_depth = int(req.get("max_depth", 3))
        include_hidden = bool(req.get("include_hidden", False))
        max_entries = int(req.get("max_entries", 500))
        if not root.exists():
            return {"ok": False, "error": f"Path does not exist: {root}"}
        if root.is_file():
            return {"ok": True, "root": str(root), "items": [{"path": root.name, "type": "file", "size": root.stat().st_size}]}

        items = []
        truncated = False

        def _walk(cur: Path, depth: int):
            nonlocal truncated
            if depth > max_depth or truncated:
                return
            try:
                children = sorted(cur.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except OSError:
                return
            for child in children:
                if len(items) >= max_entries:
                    truncated = True
                    return
                if not include_hidden and child.name.startswith("."):
                    continue
                try:
                    if child.is_symlink():
                        continue
                    is_dir_flag = child.is_dir()
                    is_file_flag = not is_dir_flag and child.is_file()
                except OSError:
                    continue
                if is_dir_flag and child.name in IGNORED_DIRS and not include_hidden:
                    continue
                rel = str(child.relative_to(root)).replace("\\", "/")
                if is_dir_flag:
                    items.append({"path": rel + "/", "type": "dir"})
                    _walk(child, depth + 1)
                elif is_file_flag:
                    try:
                        sz = child.stat().st_size
                    except OSError:
                        sz = 0
                    items.append({"path": rel, "type": "file", "size": sz})

        _walk(root, 1)
        return {"ok": True, "root": str(root), "items": items, "truncated": truncated}

    if op == "read_file":
        target = _resolve_target(req.get("base_dir", "~"), req["path"])
        if not target.exists():
            return {"ok": False, "error": f"File not found: {target}"}
        if not target.is_file():
            return {"ok": False, "error": f"Not a regular file: {target}"}
        raw = target.read_bytes()
        if b"\x00" in raw[:8192]:
            return {"ok": False, "error": f"Binary file cannot be read as text ({len(raw)} bytes): {target}"}
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        total = len(lines)
        start = int(req.get("start_line") or 1)
        end = int(req.get("end_line") or total)
        start = max(1, start)
        end = min(total, max(start, end)) if total > 0 else 0
        sliced = "".join(lines[start - 1 : end]) if total > 0 else ""
        return {
            "ok": True,
            "path": str(target),
            "size_bytes": len(raw),
            "total_lines": total,
            "start_line": start if total > 0 else 0,
            "end_line": end,
            "content": sliced,
        }

    if op == "write_file":
        target = _resolve_target(req.get("base_dir", "~"), req["path"])
        content = str(req.get("content", ""))
        if req.get("create_dirs", True):
            target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        target.write_bytes(data)
        return {
            "ok": True,
            "path": str(target),
            "bytes_written": len(data),
            "lines_written": len(content.splitlines()),
        }

    if op == "edit_file":
        target = _resolve_target(req.get("base_dir", "~"), req["path"])
        if not target.is_file():
            return {"ok": False, "error": f"File not found: {target}"}
        old_text = str(req["old_text"])
        if not old_text:
            return {"ok": False, "error": "old_text must be non-empty"}
        new_text = str(req["new_text"])
        replace_all = bool(req.get("replace_all", False))
        # Byte-faithful: no newline translation, so an edit never rewrites the file's other line endings.
        with open(target, "r", encoding="utf-8", newline="") as fh:
            original = fh.read()
        count = original.count(old_text)
        if count == 0 and "\r\n" in original and "\n" in old_text and "\r\n" not in old_text:
            # A Windows-style (CRLF) file edited with "\n" text: match it, and write the replacement in CRLF too.
            crlf_old = old_text.replace("\n", "\r\n")
            if crlf_old in original:
                old_text, new_text = crlf_old, new_text.replace("\r\n", "\n").replace("\n", "\r\n")
                count = original.count(old_text)
        if count == 0:
            return {"ok": False, "error": f"old_text not found in {target}"}
        if count > 1 and not replace_all:
            return {
                "ok": False,
                "error": f"old_text matched {count} times in {target}; provide more surrounding context or set replace_all=true",
            }
        updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
        diff_lines = list(
            difflib.unified_diff(
                original.splitlines(),
                updated.splitlines(),
                fromfile=f"a/{target.name}",
                tofile=f"b/{target.name}",
                lineterm="",
            )
        )
        return {
            "ok": True,
            "path": str(target),
            "replacements": count if replace_all else 1,
            "diff": "\n".join(diff_lines[:120]),
        }

    if op == "search_files":
        root = _resolve_target(req.get("base_dir", "~"), req.get("path", ""))
        query = str(req["query"])
        file_pattern = str(req.get("file_pattern") or "").strip()
        max_results = int(req.get("max_results") or 100)
        if not root.exists():
            return {"ok": False, "error": f"Search path does not exist: {root}"}

        matches = []
        if shutil.which("rg"):
            cmd = ["rg", "--line-number", "--no-heading", "--color=never", "--max-count", str(max_results)]
            if file_pattern:
                cmd.extend(["--glob", file_pattern])
            cmd.extend([query, str(root)])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
                for line in proc.stdout.splitlines():
                    if len(matches) >= max_results:
                        break
                    rm = re.match(r"^([A-Za-z]:[^:]+|[^:]+):(\d+):(.*)$", line)
                    if rm:
                        fpath, lno, snippet = rm.group(1), rm.group(2), rm.group(3)
                        try:
                            rel = str(Path(fpath).resolve().relative_to(root)).replace("\\", "/")
                        except Exception:
                            rel = fpath
                        matches.append({"file": rel, "line": int(lno), "text": snippet[:300]})
                return {"ok": True, "root": str(root), "matches": matches, "engine": "ripgrep"}
            except (subprocess.TimeoutExpired, OSError):
                pass

        try:
            pattern = re.compile(query)
        except re.error:
            pattern = re.compile(re.escape(query))

        def _search_dir(cur: Path):
            if len(matches) >= max_results:
                return
            try:
                entries = sorted(cur.iterdir(), key=lambda x: x.name.lower())
            except OSError:
                return
            for entry in entries:
                if len(matches) >= max_results:
                    return
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_symlink():
                        continue
                    is_dir_flag = entry.is_dir()
                    is_file_flag = not is_dir_flag and entry.is_file()
                except OSError:
                    continue
                if is_dir_flag and entry.name in IGNORED_DIRS:
                    continue
                if is_dir_flag:
                    _search_dir(entry)
                elif is_file_flag:
                    if file_pattern and not fnmatch.fnmatch(entry.name, file_pattern):
                        continue
                    try:
                        raw = entry.read_bytes()
                        if len(raw) > 2_000_000 or b"\x00" in raw[:4096]:
                            continue
                        text = raw.decode("utf-8", errors="replace")
                    except OSError:
                        continue
                    rel = str(entry.relative_to(root)).replace("\\", "/")
                    for idx, line in enumerate(text.splitlines(), 1):
                        if pattern.search(line):
                            matches.append({"file": rel, "line": idx, "text": line[:300]})
                            if len(matches) >= max_results:
                                return

        if root.is_file():
            text = root.read_text(encoding="utf-8", errors="replace")
            for idx, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    matches.append({"file": root.name, "line": idx, "text": line[:300]})
        else:
            _search_dir(root)
        return {"ok": True, "root": str(root), "matches": matches, "engine": "python"}

    if op == "machine_metrics":
        import time as _time
        cpu_count = os.cpu_count() or 1
        load_1m = None
        load_5m = None
        if hasattr(os, "getloadavg"):
            try:
                l1, l5, _ = os.getloadavg()
                load_1m = round(l1, 2)
                load_5m = round(l5, 2)
            except OSError:
                pass
        disk = shutil.disk_usage(str(Path.home()))
        gpus = []
        if shutil.which("nvidia-smi"):
            try:
                g = subprocess.run(
                    [
                        "nvidia-smi",
                        "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
                        "--format=csv,noheader",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if g.returncode == 0:
                    for line in g.stdout.splitlines():
                        if line.strip():
                            gpus.append(line.strip())
            except (subprocess.TimeoutExpired, OSError):
                gpus.append("GPU busy (nvidia-smi timed out)")
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "os": platform.system().lower(),
            "cpu_count": cpu_count,
            "load_1m": load_1m,
            "load_5m": load_5m,
            "disk_free_gb": round(disk.free / (1024 ** 3), 1),
            "disk_total_gb": round(disk.total / (1024 ** 3), 1),
            "gpus": gpus,
        }

    def _pid_alive(check_pid: int) -> bool:
        if check_pid <= 0:
            return False
        if os.name == "nt":
            try:
                import ctypes
                k32 = ctypes.windll.kernel32
                handle = k32.OpenProcess(0x1000, False, int(check_pid))
                if not handle:
                    return False
                try:
                    code = ctypes.c_ulong(0)
                    if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                        return int(code.value) == 259
                    return False
                finally:
                    k32.CloseHandle(handle)
            except Exception:
                return False
        try:
            os.kill(check_pid, 0)
            return True
        except OSError:
            return False

    if op == "start_job":
        import signal as _signal
        import time as _time
        import uuid as _uuid

        cwd_path = _expand(req.get("cwd") or "~")
        if not cwd_path.is_dir():
            return {"ok": False, "error": f"Working directory does not exist: {cwd_path}"}
        command = str(req["command"])
        low_priority = bool(req.get("low_priority", False))
        job_id = str(req.get("job_id") or f"job-{int(_time.time())}-{_uuid.uuid4().hex[:6]}")
        jobs_root = Path.home() / ".cache" / "remote-fleet" / "jobs"
        job_dir = jobs_root / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        log_file = job_dir / "output.log"
        meta_file = job_dir / "meta.json"
        done_file = job_dir / "done.json"
        runner_file = job_dir / "runner.py"

        actual_cmd = f"nice -n 10 {command}" if (low_priority and os.name == "posix") else command
        runner_src = (
            "import json, os, subprocess, time\n"
            f"log_path = {repr(str(log_file))}\n"
            f"done_path = {repr(str(done_file))}\n"
            f"cwd = {repr(str(cwd_path))}\n"
            f"cmd = {repr(actual_cmd)}\n"
            "with open(log_path, 'wb') as lf:\n"
            "    proc = subprocess.Popen(cmd, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT)\n"
            "    rc = proc.wait()\n"
            "with open(done_path, 'w', encoding='utf-8') as df:\n"
            "    json.dump({'exit_code': rc, 'finished_at': time.time()}, df)\n"
        )
        runner_file.write_text(runner_src, encoding="utf-8")

        popen_kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "cwd": str(cwd_path),
            "close_fds": True,
        }
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            popen_kwargs["creationflags"] = flags
        else:
            popen_kwargs["start_new_session"] = True

        child = subprocess.Popen([sys.executable, str(runner_file)], **popen_kwargs)
        meta = {
            "job_id": job_id,
            "pid": child.pid,
            "command": command,
            "cwd": str(cwd_path),
            "started_at": _time.time(),
            "log_path": str(log_file),
        }
        meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return {"ok": True, **meta}

    if op in ("job_status", "job_logs", "stop_job"):
        import signal as _signal
        job_id = str(req["job_id"])
        job_dir = Path.home() / ".cache" / "remote-fleet" / "jobs" / job_id
        meta_file = job_dir / "meta.json"
        done_file = job_dir / "done.json"
        log_file = job_dir / "output.log"
        if not meta_file.is_file():
            return {"ok": False, "error": f"Unknown job_id '{job_id}' on {socket.gethostname()}"}
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        pid = int(meta["pid"])

        done_info = json.loads(done_file.read_text(encoding="utf-8")) if done_file.is_file() else None
        running = _pid_alive(pid) if done_info is None else False

        if op == "stop_job":
            if running:
                try:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=10, check=False)
                    else:
                        os.killpg(pid, _signal.SIGTERM)
                except Exception:
                    try:
                        os.kill(pid, _signal.SIGTERM)
                    except Exception:
                        pass
            return {"ok": True, "job_id": job_id, "stopped": True, "was_running": running}

        tail_lines = int(req.get("tail_lines", 60))
        log_tail = ""
        if log_file.is_file():
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = "\n".join(lines[-tail_lines:])

        return {
            "ok": True,
            "job_id": job_id,
            "pid": pid,
            "command": meta.get("command"),
            "cwd": meta.get("cwd"),
            "running": running,
            "exit_code": done_info.get("exit_code") if done_info else None,
            "log_path": str(log_file),
            "log_tail": log_tail,
        }

    if op == "list_jobs":
        jobs_root = Path.home() / ".cache" / "remote-fleet" / "jobs"
        if not jobs_root.is_dir():
            return {"ok": True, "jobs": []}
        jobs = []
        for entry in sorted(jobs_root.iterdir(), reverse=True)[:30]:
            mf = entry / "meta.json"
            df = entry / "done.json"
            if not mf.is_file():
                continue
            meta = json.loads(mf.read_text(encoding="utf-8"))
            done_info = json.loads(df.read_text(encoding="utf-8")) if df.is_file() else None
            running = _pid_alive(int(meta["pid"])) if done_info is None else False
            jobs.append({
                "job_id": meta["job_id"],
                "pid": meta["pid"],
                "command": meta.get("command"),
                "cwd": meta.get("cwd"),
                "running": running,
                "exit_code": done_info.get("exit_code") if done_info else None,
            })
        return {"ok": True, "jobs": jobs}

    return {"ok": False, "error": f"Unknown worker op: {op}"}
'''


def _run_local_worker(req: Dict[str, Any]) -> Dict[str, Any]:
    """Execute `REMOTE_WORKER_SOURCE` directly in the current Python process."""
    ns: Dict[str, Any] = {}
    exec(REMOTE_WORKER_SOURCE, ns)
    return ns["handle"](req)


_PROBE_THREAD_STATE = threading.local()

# Watcher liveness by ping. A TCP probe of port 22 is a real connection to the machine's sshd: it forks a process
# there (a whole new `sshd.exe` on Windows) and logs "Connection closed by ..." - on every 4 s watcher tick, about
# 13-22 thousand times a day per machine. Once an address has answered both the TCP probe and an ICMP echo, the
# watcher pings it instead. A missed ping is never trusted on its own (the TCP sequence still decides), and the
# TCP probe still runs every `ICMP_REVALIDATE_SEC`, so a machine whose sshd died while it still answers pings is
# noticed within that time.
ICMP_TIMEOUT_SEC = 0.5
ICMP_REVALIDATE_SEC = 600.0
_ICMP_STATE: Dict[str, Optional[bool]] = {"supported": None}  # False once this OS refuses unprivileged ICMP sockets


def _inet_checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def _pingable_ipv4(addr: Optional[str]) -> Optional[str]:
    """`addr` if it is a unicast IPv4 address worth pinging (never loopback, link-local or multicast)."""
    try:
        ip = ipaddress.IPv4Address(str(addr or "").strip())
    except ValueError:
        return None
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return None
    return str(ip)


def _icmp_echo(ipv4: str, timeout_sec: float = ICMP_TIMEOUT_SEC) -> Tuple[bool, Optional[float]]:
    """Send one ICMP echo request to `ipv4` from an unprivileged datagram socket (macOS allows these without
    root; Linux only inside `net.ipv4.ping_group_range`). Returns (answered, round-trip ms) and never raises."""
    if _ICMP_STATE["supported"] is False:
        return False, None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except OSError:
        _ICMP_STATE["supported"] = False
        return False, None
    try:
        token = os.urandom(8)
        ident, seq = struct.unpack("!HH", os.urandom(4))
        header = struct.pack("!BBHHH", 8, 0, 0, ident, seq)
        packet = struct.pack("!BBHHH", 8, 0, _inet_checksum(header + token), ident, seq) + token
        sock.connect((ipv4, 0))  # only replies from this address reach the socket
        start = time.monotonic()
        deadline = start + max(0.05, float(timeout_sec))
        sock.send(packet)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, None
            sock.settimeout(remaining)
            data = sock.recv(512)
            if len(data) >= 20 and data[0] >> 4 == 4:  # macOS hands back the IP header as well
                data = data[(data[0] & 0x0F) * 4:]
            # type 0 = echo reply; match our random payload (Linux rewrites the identifier)
            if len(data) >= 16 and data[0] == 0 and data[8:16] == token:
                return True, (time.monotonic() - start) * 1000.0
    except OSError:  # timeout, host or network unreachable, ...
        return False, None
    finally:
        sock.close()


class FleetTransport:
    """Manages LAN/Tailscale endpoint probing, local execution, and SSH remote execution."""

    def __init__(
        self,
        config: FleetConfig,
        tailscale_self: Optional[TailscaleNodeInfo] = None,
        endpoint_cache_ttl_sec: float = 30.0,
    ) -> None:
        self.config = config
        self.tailscale_self = tailscale_self
        self.endpoint_cache_ttl_sec = endpoint_cache_ttl_sec
        self._endpoint_cache: Dict[str, Tuple[float, EndpointStatus]] = {}
        # (hostname, port) -> (monotonic timestamp, address that last answered); see `_tcp_probe_sticky`
        self.addr_cache_ttl_sec = 120.0
        self._addr_cache: Dict[Tuple[str, int], Tuple[float, str]] = {}
        # machine id -> (transport, host) of the candidate that answered the last fast probe
        self._last_good_candidate: Dict[str, Tuple[str, str]] = {}
        # (host, port) -> IPv4 address a real TCP connection reached last (set only by a real socket)
        self._peer_ip: Dict[Tuple[str, int], str] = {}
        # (transport, host) -> (IPv4 that answers ping, monotonic time the TCP probe last confirmed it)
        self.icmp_revalidate_sec = ICMP_REVALIDATE_SEC
        self._icmp_ok: Dict[Tuple[str, str], Tuple[str, float]] = {}

    def _ssh_binary(self) -> str:
        return os.environ.get("REMOTE_FLEET_SSH_BIN") or shutil.which("ssh") or "ssh"

    @staticmethod
    def _tcp_probe(host: str, port: int, timeout_sec: float) -> Tuple[bool, Optional[float], str]:
        if not host:
            return False, None, "empty host"
        start = time.monotonic()
        try:
            with socket.create_connection((host, port), timeout=timeout_sec) as sock:
                elapsed_ms = (time.monotonic() - start) * 1000.0
                try:
                    peer = sock.getpeername()
                    peer_ip = str(peer[0])
                    # IPv6 link-local peers (`fe80::...`, what `.local` names often resolve to first) are only
                    # reachable again with their interface scope attached.
                    if sock.family == socket.AF_INET6 and "%" not in peer_ip and len(peer) >= 4 and peer[3]:
                        peer_ip = f"{peer_ip}%{peer[3]}"
                    if sock.family in (socket.AF_INET, socket.AF_INET6):
                        _PROBE_THREAD_STATE.peer_ip = peer_ip
                except Exception:
                    pass
                return True, elapsed_ms, ""
        except Exception as exc:
            return False, None, str(exc)

    def _tcp_probe_sticky(self, host: str, port: int, timeout_sec: float) -> Tuple[bool, Optional[float], str]:
        """`_tcp_probe` that re-uses the address which last answered for a HOSTNAME.

        The watcher probes every machine every few seconds. Resolving `spark01.local` / `danlin-hud.local`
        on each of those ticks costs an mDNS A + AAAA query (and a burst of `mDNSResponder` log lines) every
        time, so while a host keeps answering we connect straight to its last known address and only go back
        to name resolution when that address stops answering or the entry is older than `addr_cache_ttl_sec`
        (so a DHCP move is still picked up)."""
        key = ((host or "").lower(), int(port))

        def _note_peer() -> Optional[str]:
            # Only a real socket sets the thread's peer address (see `_tcp_probe`)
            peer = getattr(_PROBE_THREAD_STATE, "peer_ip", None)
            if peer:
                self._peer_ip[key] = str(peer)
            return peer

        _PROBE_THREAD_STATE.peer_ip = None
        if not host or _is_ip_literal(host):
            ok, latency_ms, err = self._tcp_probe(host, port, timeout_sec)
            if ok:
                _note_peer()
            return ok, latency_ms, err
        cached = self._addr_cache.get(key)
        if cached is not None:
            if (time.monotonic() - cached[0]) < self.addr_cache_ttl_sec:
                ok, latency_ms, err = self._tcp_probe(cached[1], port, min(timeout_sec, 0.4))
                if ok:
                    _note_peer()
                    return ok, latency_ms, err
            self._addr_cache.pop(key, None)
        _PROBE_THREAD_STATE.peer_ip = None
        ok, latency_ms, err = self._tcp_probe(host, port, timeout_sec)
        if ok:
            peer_ip = _note_peer()
            if peer_ip:
                self._addr_cache[key] = (time.monotonic(), str(peer_ip))
        return ok, latency_ms, err

    def _learn_icmp(self, tname: str, host: str, port: int, now: float) -> None:
        """After the TCP probe of (`tname`, `host`) succeeded: remember whether its address answers ping."""
        cand = (tname, host)
        current = self._icmp_ok.get(cand)
        if current is not None and (now - current[1]) < self.icmp_revalidate_sec:
            return
        ip = _pingable_ipv4(self._peer_ip.get((host.lower(), int(port))))
        if ip is not None and _icmp_echo(ip)[0]:
            self._icmp_ok[cand] = (ip, now)
        else:
            self._icmp_ok.pop(cand, None)

    def _ping_last_good(self, machine: MachineConfig, now: float) -> Optional[EndpointStatus]:
        """The machine is up if the candidate that answered last time still answers ping; None = run TCP."""
        cand = self._last_good_candidate.get(machine.id)
        learned = self._icmp_ok.get(cand) if cand is not None else None
        if cand is None or learned is None:
            return None
        ip, confirmed_at = learned
        if (now - confirmed_at) >= self.icmp_revalidate_sec:
            return None  # time for a real TCP probe (it confirms sshd and re-learns the address)
        answered, latency_ms = _icmp_echo(ip)
        if not answered:
            self._icmp_ok.pop(cand, None)  # never trusted alone: the TCP sequence decides from here
            return None
        ep = EndpointStatus(
            machine_id=machine.id,
            transport=cand[0],
            host=cand[1],
            port=machine.port,
            reachable=True,
            latency_ms=latency_ms,
        )
        self._endpoint_cache[machine.id] = (now, ep)
        return ep

    def resolve_endpoint(
        self, machine: MachineConfig, force_refresh: bool = False
    ) -> EndpointStatus:
        """Resolve whether `machine` is local, reachable via Home LAN, or reachable via Tailscale."""
        now = time.monotonic()
        if not force_refresh and machine.id in self._endpoint_cache:
            cached_at, cached_ep = self._endpoint_cache[machine.id]
            if now - cached_at < self.endpoint_cache_ttl_sec and cached_ep.reachable:
                return cached_ep

        if is_self_machine(machine, self.tailscale_self):
            ep = EndpointStatus(
                machine_id=machine.id,
                transport="local",
                host="localhost",
                port=0,
                reachable=True,
                latency_ms=0.0,
            )
            self._endpoint_cache[machine.id] = (now, ep)
            return ep

        # Custom SSH binary override (e.g. testing or proxy wrapper): skip raw TCP check if requested
        if os.environ.get("REMOTE_FLEET_SKIP_TCP_PROBE") == "1":
            chosen_host = (
                (machine.lan_host or machine.tailscale_host)
                if self.config.prefer_lan
                else (machine.tailscale_host or machine.lan_host)
            )
            transport_kind = (
                "lan"
                if (chosen_host == machine.lan_host and machine.lan_host)
                else "tailscale"
            )
            ep = EndpointStatus(
                machine_id=machine.id,
                transport=transport_kind,
                host=chosen_host or machine.id,
                port=machine.port,
                reachable=True,
                latency_ms=0.5,
            )
            self._endpoint_cache[machine.id] = (now, ep)
            return ep

        candidates: List[Tuple[str, str, float]] = []
        base_lan_timeout = max(0.25, self.config.lan_probe_timeout_ms / 1000.0)
        # macOS Bonjour multicast DNS (`.local`) can take ~0.5-1.1s on a cold cache lookup
        lan_timeout = (
            max(1.25, base_lan_timeout)
            if (machine.lan_host and machine.lan_host.lower().endswith(".local"))
            else base_lan_timeout
        )
        ts_timeout = max(0.5, float(self.config.ssh_connect_timeout_sec))

        extra_lan_names: List[str] = []
        if machine.lan_host and re.match(r"^\d+\.\d+\.\d+\.\d+$", machine.lan_host):
            if machine.id == "pc" or "danlin-hud" in machine.name.lower():
                extra_lan_names = ["danlin-hud", "danlin-hud.local"]

        if self.config.prefer_lan:
            if machine.lan_host:
                candidates.append(("lan", machine.lan_host, lan_timeout))
            for alt_lan in extra_lan_names:
                candidates.append(("lan", alt_lan, max(1.0, base_lan_timeout)))
            if machine.tailscale_host and machine.tailscale_host != machine.lan_host:
                candidates.append(("tailscale", machine.tailscale_host, ts_timeout))
        else:
            if machine.tailscale_host:
                candidates.append(("tailscale", machine.tailscale_host, ts_timeout))
            if machine.lan_host and machine.lan_host != machine.tailscale_host:
                candidates.append(("lan", machine.lan_host, lan_timeout))
            for alt_lan in extra_lan_names:
                candidates.append(("lan", alt_lan, max(1.0, base_lan_timeout)))

        errors: List[str] = []
        local_ts_checked = False
        local_ts_running = False
        for transport_name, host, timeout_s in candidates:
            if is_tailscale_only_host(host):
                if not local_ts_checked:
                    local_ts_running = (self.tailscale_self is not None) or is_local_tailscale_running()
                    local_ts_checked = True
                if not local_ts_running:
                    errors.append(f"{transport_name}({host}): skipped (Tailscale not installed/running on this computer)")
                    continue
            ok, latency_ms, err = self._tcp_probe(host, machine.port, timeout_s)
            if ok:
                ep = EndpointStatus(
                    machine_id=machine.id,
                    transport=transport_name,
                    host=host,
                    port=machine.port,
                    reachable=True,
                    latency_ms=latency_ms,
                )
                self._endpoint_cache[machine.id] = (now, ep)
                return ep
            errors.append(f"{transport_name}({host}:{machine.port}): {err}")

        fallback_host = machine.lan_host or machine.tailscale_host or machine.id
        ep = EndpointStatus(
            machine_id=machine.id,
            transport="unreachable",
            host=fallback_host,
            port=machine.port,
            reachable=False,
            error="; ".join(errors) if errors else "No LAN or Tailscale host configured",
        )
        return ep

    def resolve_all_endpoints(
        self, machines: List[MachineConfig], force_refresh: bool = False
    ) -> Dict[str, EndpointStatus]:
        """Probe all machines in parallel so offline machines never add sequential latency."""
        if not machines:
            return {}
        workers = min(8, len(machines))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                m.id: pool.submit(self.resolve_endpoint, m, force_refresh)
                for m in machines
            }
            return {mid: fut.result() for mid, fut in futures.items()}

    def _bounded_tcp_probe(
        self, host: str, port: int, timeout_s: float, hard_cap_s: float
    ) -> Tuple[bool, Optional[float], str]:
        """Run `_tcp_probe` inside a daemon thread with a hard wall cap so macOS Bonjour `.local`
        `getaddrinfo` stalls on powered-off hosts never block past `hard_cap_s`."""
        outcome: Dict[str, Tuple[bool, Optional[float], str]] = {}

        def _worker() -> None:
            outcome["res"] = self._tcp_probe_sticky(host, port, timeout_s)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=max(0.2, hard_cap_s))
        if "res" not in outcome:
            return False, None, f"timed out after {hard_cap_s:.1f}s"
        return outcome["res"]

    def fast_probe_endpoint(
        self,
        machine: MachineConfig,
        lan_timeout: float = 0.8,
        ts_timeout: float = 1.2,
    ) -> EndpointStatus:
        """Pure TCP port-22 reachability probe bounded to ~1-2s even when a machine is completely powered off.

        Probes primary LAN first (1 packet, ~1-5ms when online); only on primary failure probes remaining
        candidates (DHCP mDNS aliases + Tailscale) in parallel with a hard deadline. Never runs SSH/SFTP.
        """
        if is_self_machine(machine, self.tailscale_self):
            return EndpointStatus(
                machine_id=machine.id,
                transport="local",
                host="localhost",
                port=machine.port,
                reachable=True,
                latency_ms=0.0,
            )

        if os.environ.get("REMOTE_FLEET_SKIP_TCP_PROBE") == "1":
            chosen_host = (
                (machine.lan_host or machine.tailscale_host)
                if self.config.prefer_lan
                else (machine.tailscale_host or machine.lan_host)
            )
            transport_kind = (
                "lan"
                if (chosen_host == machine.lan_host and machine.lan_host)
                else "tailscale"
            )
            return EndpointStatus(
                machine_id=machine.id,
                transport=transport_kind,
                host=chosen_host or machine.id,
                port=machine.port,
                reachable=True,
                latency_ms=0.5,
            )

        extra_lan_names: List[str] = []
        if machine.lan_host and re.match(r"^\d+\.\d+\.\d+\.\d+$", machine.lan_host):
            if machine.id == "pc" or "danlin-hud" in machine.name.lower():
                extra_lan_names = ["danlin-hud", "danlin-hud.local"]

        raw_candidates: List[Tuple[str, str, float]] = []
        if self.config.prefer_lan:
            if machine.lan_host:
                raw_candidates.append(("lan", machine.lan_host, lan_timeout))
            for alt_lan in extra_lan_names:
                raw_candidates.append(("lan", alt_lan, lan_timeout))
            if machine.tailscale_host and machine.tailscale_host != machine.lan_host:
                raw_candidates.append(("tailscale", machine.tailscale_host, ts_timeout))
        else:
            if machine.tailscale_host:
                raw_candidates.append(("tailscale", machine.tailscale_host, ts_timeout))
            if machine.lan_host and machine.lan_host != machine.tailscale_host:
                raw_candidates.append(("lan", machine.lan_host, lan_timeout))
            for alt_lan in extra_lan_names:
                raw_candidates.append(("lan", alt_lan, lan_timeout))

        candidates: List[Tuple[str, str, float]] = []
        errors: List[str] = []
        local_ts_checked = False
        local_ts_running = False
        for tname, host, to_s in raw_candidates:
            if is_tailscale_only_host(host):
                if not local_ts_checked:
                    local_ts_running = (self.tailscale_self is not None) or is_local_tailscale_running()
                    local_ts_checked = True
                if not local_ts_running:
                    errors.append(f"{tname}({host}): skipped (Tailscale not running)")
                    continue
            candidates.append((tname, host, to_s))

        if not candidates:
            fallback_host = machine.lan_host or machine.tailscale_host or machine.id
            return EndpointStatus(
                machine_id=machine.id,
                transport="unreachable",
                host=fallback_host,
                port=machine.port,
                reachable=False,
                error="; ".join(errors) if errors else "No LAN or Tailscale host configured",
            )

        # `_endpoint_cache` ages are compared against `time.monotonic()` in `resolve_endpoint`
        now = time.monotonic()

        # 00. Ping the candidate that answered last time, if its address is known to answer pings: no
        #     connection to the machine's sshd at all. A missed ping falls through to the TCP sequence.
        if any(c[:2] == self._last_good_candidate.get(machine.id) for c in candidates):
            pinged = self._ping_last_good(machine, now)
            if pinged is not None:
                return pinged

        # 0. Stickiest path: the LAN candidate that answered last time. When the configured primary went
        #    stale (e.g. the PC's DHCP address moved and only its mDNS alias `danlin-hud.local` still
        #    answers), re-trying the dead primary first would burn its full timeout on EVERY tick.
        last_good = self._last_good_candidate.get(machine.id)
        if last_good is not None and last_good[0] == "lan" and last_good != candidates[0][:2]:
            match = next((c for c in candidates if c[:2] == last_good), None)
            if match is not None:
                g_tname, g_host, g_timeout = match
                # Keep this shortcut cheap (a LAN host answers in milliseconds): if it misses, the full
                # sequence below still runs, so a machine that just went offline is detected just as fast.
                ok, latency_ms, err = self._bounded_tcp_probe(g_host, machine.port, min(g_timeout, 0.4), 0.5)
                if ok:
                    ep = EndpointStatus(
                        machine_id=machine.id,
                        transport=g_tname,
                        host=g_host,
                        port=machine.port,
                        reachable=True,
                        latency_ms=latency_ms,
                    )
                    self._endpoint_cache[machine.id] = (now, ep)
                    self._learn_icmp(g_tname, g_host, machine.port, now)
                    return ep
            self._last_good_candidate.pop(machine.id, None)

        # 1. Fast path: probe primary candidate first (~1-5ms when machine is online on LAN!)
        p_tname, p_host, p_timeout = candidates[0]
        p_cap = p_timeout + (0.4 if p_host.lower().endswith(".local") else 0.25)
        ok, latency_ms, err = self._bounded_tcp_probe(p_host, machine.port, p_timeout, p_cap)
        if ok:
            ep = EndpointStatus(
                machine_id=machine.id,
                transport=p_tname,
                host=p_host,
                port=machine.port,
                reachable=True,
                latency_ms=latency_ms,
            )
            self._endpoint_cache[machine.id] = (now, ep)
            self._last_good_candidate[machine.id] = (p_tname, p_host)
            self._learn_icmp(p_tname, p_host, machine.port, now)
            return ep
        errors.append(f"{p_tname}({p_host}:{machine.port}): {err}")

        # 2. Fallback path: probe all remaining candidates concurrently with a single bounded deadline
        remaining = candidates[1:]
        if remaining:
            results: Dict[int, Tuple[bool, Optional[float], str]] = {}
            threads: List[threading.Thread] = []

            def _run_one(idx: int, h: str, to_s: float) -> None:
                results[idx] = self._tcp_probe_sticky(h, machine.port, to_s)

            for idx, (_tn, h, to_s) in enumerate(remaining):
                th = threading.Thread(target=_run_one, args=(idx, h, to_s), daemon=True)
                th.start()
                threads.append(th)

            deadline = time.monotonic() + max(lan_timeout, ts_timeout) + 0.35
            for th in threads:
                rem_t = deadline - time.monotonic()
                if rem_t > 0:
                    th.join(timeout=rem_t)

            # Pick the highest-priority (lowest index) reachable fallback candidate
            for idx, (tn, h, _to_s) in enumerate(remaining):
                res = results.get(idx)
                if res and res[0]:
                    ep = EndpointStatus(
                        machine_id=machine.id,
                        transport=tn,
                        host=h,
                        port=machine.port,
                        reachable=True,
                        latency_ms=res[1],
                    )
                    self._endpoint_cache[machine.id] = (now, ep)
                    self._last_good_candidate[machine.id] = (tn, h)
                    self._learn_icmp(tn, h, machine.port, now)
                    return ep
                err_txt = res[2] if res else "timed out"
                errors.append(f"{tn}({h}:{machine.port}): {err_txt}")

        fallback_host = machine.lan_host or machine.tailscale_host or machine.id
        return EndpointStatus(
            machine_id=machine.id,
            transport="unreachable",
            host=fallback_host,
            port=machine.port,
            reachable=False,
            error="; ".join(errors) if errors else "Unreachable",
        )

    def fast_probe_all_endpoints(
        self,
        machines: List[MachineConfig],
        lan_timeout: float = 0.8,
        ts_timeout: float = 1.2,
    ) -> Dict[str, EndpointStatus]:
        """Probe all fleet machines concurrently with bounded pure-TCP timeouts."""
        if not machines:
            return {}
        workers = min(8, len(machines))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                m.id: pool.submit(self.fast_probe_endpoint, m, lan_timeout, ts_timeout)
                for m in machines
            }
            return {mid: fut.result() for mid, fut in futures.items()}

    def build_ssh_args(
        self,
        machine: MachineConfig,
        host: str,
        use_control_master: bool = True,
    ) -> List[str]:
        """Construct OpenSSH invocation arguments for `machine` at `host`."""
        args = [
            self._ssh_binary(),
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self.config.ssh_connect_timeout_sec}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
        ]
        # Never use ControlMaster against Windows OpenSSH (`Win32-OpenSSH` `sshd.exe` hangs on mux slave stdin EOF)
        allow_mux = (
            use_control_master
            and machine.os != "windows"
            and os.name == "posix"
            and not os.environ.get("REMOTE_FLEET_SSH_BIN")
        )
        if allow_mux:
            args.extend(
                [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    "ControlPersist=60",
                    "-o",
                    "ControlPath=/tmp/rf-ssh-%C",
                ]
            )
        elif os.name == "posix" and not os.environ.get("REMOTE_FLEET_SSH_BIN"):
            args.extend(["-o", "ControlMaster=no", "-o", "ControlPath=none"])

        key_alias = ssh_host_key_alias(machine, host)
        if key_alias:
            args.extend(["-o", f"HostKeyAlias={key_alias}"])
        if machine.port and machine.port != 22:
            args.extend(["-p", str(machine.port)])
        if machine.ssh_identity_file:
            args.extend(["-i", os.path.expanduser(machine.ssh_identity_file)])
        elif not os.environ.get("REMOTE_FLEET_SSH_BIN"):
            ssh_dir = Path.home() / ".ssh"
            for key_name in ("id_ed25519", "id_ecdsa", "id_rsa"):
                cand_key = ssh_dir / key_name
                if cand_key.is_file():
                    args.extend(["-i", str(cand_key)])
                    break
        if machine.ssh_extra_args:
            args.extend(machine.ssh_extra_args)

        target = f"{machine.user}@{host}" if machine.user else host
        args.append(target)
        return args

    _IDEMPOTENT_WORKER_OPS = frozenset(
        {
            "ping",
            "machine_metrics",
            "browse_folders",
            "list_files",
            "read_file",
            "search_files",
            "list_jobs",
            "job_status",
            "job_logs",
        }
    )

    @staticmethod
    def _resolve_wsl_path_for_machine(
        machine: MachineConfig, raw_path: str
    ) -> Optional[Tuple[str, str]]:
        """Resolve `wsl://...`, `\\\\wsl.localhost\\...`, or a registered WSL drive (`Y:/...`) to `(distro, linux_path)`."""
        if not raw_path:
            return None
        parsed = parse_wsl_path(raw_path)
        if parsed is not None:
            return parsed
        if machine.os == "windows":
            return resolve_windows_wsl_drive_alias(
                machine.id, raw_path, wsl_drives=machine.wsl_drives
            )
        return None

    @classmethod
    def _extract_wsl_worker_request(
        cls, machine: MachineConfig, req: Dict[str, Any]
    ) -> Tuple[Optional[str], Dict[str, Any]]:
        """If `req` targets WSL on a Windows machine, strip WSL prefixes and return `(distro, linux_req)`."""
        if machine.os != "windows":
            return None, req

        distro: Optional[str] = None
        explicit = str(req.get("wsl_distro") or "").strip()
        if explicit:
            distro = explicit

        job_id = str(req.get("job_id") or "").strip()
        jm = re.match(r"^wsl__(.+?)__job-", job_id)
        if jm:
            distro = jm.group(1)

        rewritten = dict(req)
        path_parsed: Dict[str, Tuple[str, str]] = {}
        for key in ("path", "base_dir", "cwd"):
            val = req.get(key)
            if isinstance(val, str) and val.strip():
                hit = cls._resolve_wsl_path_for_machine(machine, val)
                if hit is not None:
                    path_parsed[key] = hit
                    if not distro:
                        distro = hit[0]

        if not distro:
            return None, req

        rewritten.pop("wsl_distro", None)
        for key, (d_name, l_path) in path_parsed.items():
            if d_name.lower() == distro.lower():
                rewritten[key] = l_path

        # If `path` is an absolute WSL path while `base_dir` was a Windows path, normalize `base_dir` to `~`
        if "path" in path_parsed and "base_dir" in rewritten and "base_dir" not in path_parsed:
            bd = str(rewritten.get("base_dir") or "")
            if len(bd) >= 2 and bd[0].isalpha() and bd[1] == ":":
                rewritten["base_dir"] = "~"

        if rewritten.get("op") == "browse_folders":
            rewritten["default_roots"] = ["~/projects", "~"]
        elif rewritten.get("op") == "start_job" and not rewritten.get("job_id"):
            rewritten["job_id"] = f"wsl__{distro}__job-{int(time.time())}-{uuid.uuid4().hex[:6]}"

        return distro, rewritten

    @staticmethod
    def _annotate_wsl_worker_result(res: Dict[str, Any], distro: str) -> Dict[str, Any]:
        """Prefix returned POSIX paths from a WSL worker op with `wsl://<distro>` so callers round-trip cleanly."""
        res["wsl_distro"] = distro
        for key in ("path", "root", "cwd", "parent", "requested_path"):
            val = res.get(key)
            if isinstance(val, str) and val.startswith("/"):
                res[key] = format_wsl_path(distro, val)
        dirs = res.get("directories")
        if isinstance(dirs, list):
            for entry in dirs:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"].startswith("/"):
                    entry["path"] = format_wsl_path(distro, entry["path"])
        roots = res.get("roots")
        if isinstance(roots, list):
            for entry in roots:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"].startswith("/"):
                    entry["path"] = format_wsl_path(distro, entry["path"])
        return res

    def _exec_worker_on_endpoint(
        self,
        machine: MachineConfig,
        ep: EndpointStatus,
        req: Dict[str, Any],
        timeout_sec: int,
    ) -> Dict[str, Any]:
        """Run a worker request against a single resolved endpoint `ep`."""
        wsl_distro, effective_req = self._extract_wsl_worker_request(machine, req)
        is_win_fast_ping = machine.os == "windows" and not wsl_distro and effective_req.get("op") == "ping"
        envelope = "" if is_win_fast_ping else (json.dumps({"code": REMOTE_WORKER_SOURCE, "req": effective_req}) + "\n")

        if wsl_distro:
            remote_py_cmd = self._build_windows_wsl_worker_cmd(wsl_distro, timeout_sec=timeout_sec)
        elif is_win_fast_ping:
            remote_py_cmd = self._build_windows_fast_ping_cmd(timeout_sec=timeout_sec)
        elif machine.os == "windows":
            remote_py_cmd = self._build_windows_worker_cmd(timeout_sec=timeout_sec)
        else:
            wd_sec = max(5, int(timeout_sec) + 5)
            py_snippet = (
                "import json,sys; d=json.loads(sys.stdin.readline()); "
                "ns={}; exec(d['code'], ns); print(json.dumps(ns['handle'](d['req'])))"
            )
            remote_py_cmd = (
                "PY=$(command -v python3 || command -v /opt/homebrew/bin/python3 || "
                "command -v /usr/local/bin/python3 || command -v python); "
                f"if command -v timeout >/dev/null 2>&1; then "
                f"timeout -k 5 {wd_sec} \"$PY\" -c {shlex.quote(py_snippet)}; "
                f"else \"$PY\" -c {shlex.quote(py_snippet)}; fi"
            )

        ssh_cmd = [*self.build_ssh_args(machine, ep.host), remote_py_cmd]
        try:
            if is_win_fast_ping:
                proc = subprocess.run(
                    ssh_cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
            else:
                proc = subprocess.run(
                    ssh_cmd,
                    input=envelope,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "error": f"SSH execution timed out/failed on '{machine.id}' ({ep.transport}:{ep.host}): {exc}",
                "endpoint": ep.to_dict(),
            }

        # If POSIX shell lookup failed on an `os="auto"` host that turns out to be Windows OpenSSH:
        if proc.returncode != 0 and machine.os == "auto":
            ssh_win = [
                *self.build_ssh_args(machine, ep.host, use_control_master=False),
                (
                    self._build_windows_fast_ping_cmd(timeout_sec=timeout_sec)
                    if req.get("op") == "ping"
                    else self._build_windows_worker_cmd(timeout_sec=timeout_sec)
                ),
            ]
            try:
                if req.get("op") == "ping":
                    proc2 = subprocess.run(
                        ssh_win,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=timeout_sec,
                        check=False,
                    )
                else:
                    proc2 = subprocess.run(
                        ssh_win,
                        input=envelope,
                        capture_output=True,
                        text=True,
                        timeout=timeout_sec,
                        check=False,
                    )
                if proc2.returncode == 0 and proc2.stdout.strip():
                    proc = proc2
                    machine.os = "windows"
            except (subprocess.TimeoutExpired, OSError):
                pass

        if proc.returncode != 0:
            stderr = proc.stderr.strip() or proc.stdout.strip()
            return {
                "ok": False,
                "error": f"SSH execution failed on '{machine.id}' ({ep.transport}:{ep.host}): {stderr}",
                "endpoint": ep.to_dict(),
            }

        stdout = proc.stdout.strip()
        last_line = stdout.splitlines()[-1] if stdout else ""
        try:
            parsed = json.loads(last_line)
            if wsl_distro:
                self._annotate_wsl_worker_result(parsed, wsl_distro)
            elif (
                machine.os == "windows"
                and effective_req.get("op") == "browse_folders"
                and isinstance(parsed.get("roots"), list)
            ):
                existing_paths = {str(r.get("path") or "") for r in parsed["roots"] if isinstance(r, dict)}
                for wm in get_registered_wsl_mounts(machine.id, wsl_drives=machine.wsl_drives):
                    wpath = wm["remote_root"]
                    if wpath not in existing_paths:
                        win_drv = wm.get("windows_drive")
                        lbl = f"{win_drv} (WSL {wm['distro']})" if win_drv else f"WSL ({wm['distro']})"
                        parsed["roots"].append({"label": lbl, "path": wpath, "exists": True})
                        existing_paths.add(wpath)
            parsed["endpoint"] = ep.to_dict()
            return parsed
        except json.JSONDecodeError:
            return {
                "ok": False,
                "error": f"Unexpected non-JSON response from '{machine.id}': {stdout[:400]}",
                "endpoint": ep.to_dict(),
            }

    def run_worker_op(
        self, machine: MachineConfig, req: Dict[str, Any], timeout_sec: int = 30
    ) -> Dict[str, Any]:
        """Execute a structured filesystem/project operation on `machine` (local or remote SSH)."""
        # Slurm clusters (e.g. `hawk`): the SSH host is a shared LOGIN node. Never launch detached compute
        # there; file operations and quick commands stay available, heavy work must go through the scheduler.
        if req.get("op") == "start_job" and "slurm" in {str(tag).strip().lower() for tag in (machine.tags or [])}:
            return {
                "ok": False,
                "error_code": "scheduler_required",
                "error": (
                    f"Machine '{machine.id}' requires Slurm allocations. "
                    "Use ~/Hawk/hawk.py submit or sbatch/salloc with srun; "
                    "detached jobs on the cluster login host are disabled."
                ),
            }
        ep = self.resolve_endpoint(machine)
        if ep.transport == "local":
            res = _run_local_worker(req)
            res["endpoint"] = ep.to_dict()
            return res

        if not ep.reachable:
            return {
                "ok": False,
                "error": (
                    f"Machine '{machine.id}' ({machine.name}) is currently unreachable over "
                    f"Home LAN ({machine.lan_host or 'n/a'}) and Tailscale ({machine.tailscale_host or 'n/a'}). "
                    f"Details: {ep.error}"
                ),
                "endpoint": ep.to_dict(),
            }

        res = self._exec_worker_on_endpoint(machine, ep, req, timeout_sec)
        op_name = str(req.get("op") or "")
        is_idempotent = op_name in self._IDEMPOTENT_WORKER_OPS or (
            op_name == "inspect_project" and not req.get("create_if_missing")
        )
        # Only auto-failover LAN -> Tailscale for idempotent read-only ops (never double-execute writes/jobs!)
        if (
            not res.get("ok")
            and is_idempotent
            and ep.transport == "lan"
            and machine.tailscale_host
            and machine.tailscale_host != ep.host
        ):
            ts_host = machine.tailscale_host
            if not is_tailscale_only_host(ts_host) or (self.tailscale_self is not None) or is_local_tailscale_running():
                ok_ts, lat_ts, _ = self._tcp_probe(ts_host, machine.port, max(1.0, float(self.config.ssh_connect_timeout_sec)))
                if ok_ts:
                    ts_ep = EndpointStatus(
                        machine_id=machine.id,
                        transport="tailscale",
                        host=ts_host,
                        port=machine.port,
                        reachable=True,
                        latency_ms=lat_ts,
                    )
                    res_ts = self._exec_worker_on_endpoint(machine, ts_ep, req, timeout_sec)
                    if res_ts.get("ok"):
                        self._endpoint_cache[machine.id] = (time.monotonic(), ts_ep)
                        return res_ts
        return res

    @staticmethod
    def _encode_windows_powershell(ps_script: str) -> str:
        """Encode a PowerShell script as `-EncodedCommand` (UTF-16LE Base64) so `cmd.exe` and `powershell.exe` never mangle quotes."""
        b64 = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        return f"powershell -NoProfile -NonInteractive -EncodedCommand {b64}"

    _WINDOWS_WD_STOP = "try { $__rfWd.Stop(); $__rfWd.Dispose() } catch {}"

    @staticmethod
    def _windows_watchdog_prefix(timeout_sec: int) -> str:
        """In-process PowerShell self-destruct watchdog (zero extra OS processes while running).
        Guarantees every child process spawned by the remote `powershell.exe` is terminated via
        `taskkill.exe /F /T /PID` before calling `[Environment]::Exit(124)` if anything hangs or SSH drops."""
        wd_ms = max(5, int(timeout_sec) + 5) * 1000
        return (
            "$__rfWd = [powershell]::Create().AddScript({ param($p,$ms); Start-Sleep -Milliseconds $ms; "
            "try { $cs = @(Get-CimInstance Win32_Process -Filter \"ParentProcessId=$p\" -ErrorAction Stop); "
            "foreach ($c in $cs) { if ($c.ProcessId -and $c.ProcessId -ne $p) { & taskkill.exe /F /T /PID $c.ProcessId 2>$null | Out-Null } } } "
            "catch { try { & taskkill.exe /F /T /PID $p 2>$null | Out-Null } catch {} }; "
            "[Environment]::Exit(124) }).AddArgument($PID).AddArgument("
            f"{wd_ms}); $__rfWd.BeginInvoke() | Out-Null\n"
        )

    @classmethod
    def _build_windows_fast_ping_cmd(cls, timeout_sec: int = 20) -> str:
        """Zero-stdin, zero-disk-spinup Windows `ping` command (`DriveInfo::GetDrives()` checks `.DriveType` only,
        never `.IsReady` or `Test-Path`, so 8 parked USB/SATA HDDs never stall SSH discovery)."""
        ps_script = (
            cls._windows_watchdog_prefix(timeout_sec)
            + "[Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$drvs = @([System.IO.DriveInfo]::GetDrives() | Where-Object { $_.DriveType -in @('Fixed','Removable','Network','Ram') -and $_.Name[0] -notin @('A','B') } | ForEach-Object { \"$($_.Name[0]):/\" })\n"
            "if (-not $drvs -or $drvs.Count -eq 0) { $drvs = @('C:/') }\n"
            "@{ ok = $true; hostname = $env:COMPUTERNAME; os = 'windows'; arch = $env:PROCESSOR_ARCHITECTURE; home = $HOME; drives = $drvs } | ConvertTo-Json -Compress\n"
            f"{cls._WINDOWS_WD_STOP}\n"
            "exit 0\n"
        )
        return cls._encode_windows_powershell(ps_script)

    @classmethod
    def _build_windows_worker_cmd(cls, timeout_sec: int = 30) -> str:
        """Build a self-contained Windows PowerShell launcher using single-line `[Console]::In.ReadLine()`
        (never blocking on Win32-OpenSSH stdin EOF) plus an in-process self-destruct watchdog."""
        ps_script = (
            cls._windows_watchdog_prefix(timeout_sec)
            + "[Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            "$raw = [Console]::In.ReadLine()\n"
            f"if (-not $raw) {{ {cls._WINDOWS_WD_STOP}; exit 1 }}\n"
            "$py = $null\n"
            "foreach ($c in @(Get-Command python, python3 -ErrorAction SilentlyContinue)) {\n"
            "  if ($c.Source -and ($c.Source -notlike '*\\WindowsApps\\*')) { $py = $c.Source; break }\n"
            "}\n"
            "if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) {\n"
            "  $p = (& py -3 -c \"import sys; print(sys.executable)\" 2>$null)\n"
            "  if ($LASTEXITCODE -eq 0 -and $p) { $py = ($p | Select-Object -Last 1).ToString().Trim() }\n"
            "}\n"
            "if (-not $py) {\n"
            "  $cands = @(\n"
            "    \"$HOME\\miniconda3\\python.exe\",\n"
            "    \"$HOME\\anaconda3\\python.exe\",\n"
            "    \"$HOME\\miniforge3\\python.exe\",\n"
            "    \"C:\\ProgramData\\miniconda3\\python.exe\",\n"
            "    \"C:\\ProgramData\\anaconda3\\python.exe\"\n"
            "  )\n"
            "  $cands += @(Get-ChildItem \"$env:LOCALAPPDATA\\Programs\\Python\\Python*\\python.exe\", \"C:\\Python*\\python.exe\", \"$env:APPDATA\\uv\\python\\*\\python.exe\" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object { $_.FullName })\n"
            "  foreach ($p in $cands) { if ($p -and (Test-Path $p)) { $py = $p; break } }\n"
            "}\n"
            "if ($py) {\n"
            "  $env:PYTHONIOENCODING = 'utf-8'\n"
            "  $raw | & $py -c \"import json,sys; d=json.loads(sys.stdin.readline()); ns={}; exec(d['code'], ns); print(json.dumps(ns['handle'](d['req'])))\"\n"
            "  $__rc = $LASTEXITCODE\n"
            f"  {cls._WINDOWS_WD_STOP}\n"
            "  exit $__rc\n"
            "}\n"
            "$d = $raw | ConvertFrom-Json\n"
            "if ($d.req.op -eq 'ping') {\n"
            "  $drvs = @([System.IO.DriveInfo]::GetDrives() | Where-Object { $_.DriveType -in @('Fixed','Removable','Network','Ram') -and $_.Name[0] -notin @('A','B') } | ForEach-Object { \"$($_.Name[0]):/\" })\n"
            "  if (-not $drvs -or $drvs.Count -eq 0) { $drvs = @('C:/') }\n"
            "  @{ ok = $true; hostname = $env:COMPUTERNAME; os = 'windows'; arch = $env:PROCESSOR_ARCHITECTURE; python = 'not-installed'; home = $HOME; drives = $drvs; cwd = (Get-Location).Path } | ConvertTo-Json -Compress\n"
            f"  {cls._WINDOWS_WD_STOP}\n"
            "  exit 0\n"
            "}\n"
            "@{ ok = $false; error = \"Python 3 not found on Windows ($env:COMPUTERNAME); install Python or Miniconda on Windows for remote worker ops.\" } | ConvertTo-Json -Compress\n"
            f"{cls._WINDOWS_WD_STOP}\n"
            "exit 0\n"
        )
        return cls._encode_windows_powershell(ps_script)

    @classmethod
    def _build_windows_wsl_worker_cmd(cls, distro: str, timeout_sec: int = 30) -> str:
        """Build a watchdog-guarded Windows PowerShell launcher that streams the single-line JSON worker
        payload directly into `wsl.exe -d <distro>`'s Python 3 interpreter (zero quoting hazards)."""
        wd_sec = max(5, int(timeout_sec) + 5)
        esc_distro = distro.replace("'", "''")
        err_json = json.dumps(
            {"ok": False, "error": f"Python 3 not found inside WSL distro '{distro}'."}
        )
        inner_sh = (
            "PY=$(command -v python3 || command -v python)\n"
            'if [ -z "$PY" ]; then\n'
            f"  printf '%s\\n' {shlex.quote(err_json)}\n"
            "  exit 0\n"
            "fi\n"
            "PY_SNIP='import json,sys; d=json.loads(sys.stdin.readline()); ns={}; exec(d[\"code\"], ns); print(json.dumps(ns[\"handle\"](d[\"req\"])))'\n"
            "if command -v timeout >/dev/null 2>&1; then\n"
            f'  timeout -k 5 {wd_sec} "$PY" -c "$PY_SNIP"\n'
            "else\n"
            '  "$PY" -c "$PY_SNIP"\n'
            "fi\n"
        )
        b64_sh = base64.b64encode(inner_sh.encode("utf-8")).decode("ascii")
        # Zero single/double quotes so Windows PowerShell 5.1 / cmd.exe pass `-c` verbatim to wsl.exe
        sh_trampoline = (
            f"_t=$(mktemp) && printf %s {b64_sh} | base64 -d > $_t && /bin/sh $_t; "
            "_r=$?; rm -f $_t; exit $_r"
        )
        d_flag = "" if distro.strip().lower() == "default" else f"-d '{esc_distro}' "
        ps_script = (
            cls._windows_watchdog_prefix(timeout_sec)
            + "[Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            + "$raw = [Console]::In.ReadLine()\n"
            + f"if (-not $raw) {{ {cls._WINDOWS_WD_STOP}; exit 1 }}\n"
            + f"$raw | & 'C:\\Windows\\System32\\wsl.exe' {d_flag}-e /bin/sh -c '{sh_trampoline}'\n"
            + "$__rc = $LASTEXITCODE\n"
            + f"{cls._WINDOWS_WD_STOP}\n"
            + "exit $__rc\n"
        )
        return cls._encode_windows_powershell(ps_script)

    @staticmethod
    def _build_posix_remote_command(
        command: str,
        cwd: str,
        timeout_sec: int,
        env: Optional[Dict[str, str]] = None,
        extra_path_entries: Optional[List[str]] = None,
    ) -> str:
        env_prefix = ""
        if env:
            exports = [
                f"export {k}={shlex.quote(str(v))}"
                for k, v in env.items()
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k))
            ]
            if exports:
                env_prefix = "; ".join(exports) + "; "
        if cwd in ("", "~"):
            cd_expr = "cd ~"
        elif cwd.startswith("~/"):
            cd_expr = f"cd ~/{shlex.quote(cwd[2:])}"
        else:
            cd_expr = f"cd {shlex.quote(cwd)}"
        path_parts = [
            "$HOME/.local/bin",
            "$HOME/.cargo/bin",
            *(extra_path_entries or []),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "$PATH",
        ]
        path_init = f'export PATH="{":".join(path_parts)}"; '
        inner_cmd = f"{path_init}{cd_expr} && {{ {env_prefix}{command}; }}"
        wd_sec = max(5, int(timeout_sec) + 5)
        return (
            f"if command -v timeout >/dev/null 2>&1; then "
            f"_RF_SH=$(command -v bash || echo /bin/sh); "
            f"timeout -k 5 {wd_sec} \"$_RF_SH\" -c {shlex.quote(inner_cmd)}; "
            f"else {inner_cmd}; fi"
        )

    @classmethod
    def _build_windows_wsl_bash_cmd(
        cls,
        distro: str,
        command: str,
        linux_cwd: str,
        timeout_sec: int = 120,
        env: Optional[Dict[str, str]] = None,
    ) -> str:
        """Execute a Linux shell command directly inside `wsl.exe -d <distro>` with both Windows and Linux watchdogs."""
        esc_distro = distro.replace("'", "''")
        d_flag = "" if distro.strip().lower() == "default" else f"-d '{esc_distro}' "
        posix_script = cls._build_posix_remote_command(
            command=command,
            cwd=linux_cwd,
            timeout_sec=timeout_sec,
            env=env,
            extra_path_entries=[
                "$HOME/miniconda3/bin",
                "$HOME/miniforge3/bin",
                "$HOME/anaconda3/bin",
            ],
        )
        b64_sh = base64.b64encode((posix_script + "\n").encode("utf-8")).decode("ascii")
        sh_trampoline = (
            f"_t=$(mktemp) && printf %s {b64_sh} | base64 -d > $_t && /bin/sh $_t </dev/null; "
            "_r=$?; rm -f $_t; exit $_r"
        )
        ps_script = (
            cls._windows_watchdog_prefix(timeout_sec)
            + "[Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
            + f"& 'C:\\Windows\\System32\\wsl.exe' {d_flag}-e /bin/sh -c '{sh_trampoline}'\n"
            + "$__rc = $LASTEXITCODE\n"
            + f"{cls._WINDOWS_WD_STOP}\n"
            + "exit $__rc\n"
        )
        return cls._encode_windows_powershell(ps_script)

    def run_command(
        self,
        machine: MachineConfig,
        command: str,
        cwd: str = "~",
        timeout_sec: int = 120,
        env: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Execute an arbitrary shell command on `machine` inside `cwd`."""
        ep = self.resolve_endpoint(machine)
        start = time.monotonic()

        if ep.transport == "local":
            expanded_cwd = os.path.expanduser(os.path.expandvars(cwd or "~"))
            if not os.path.isdir(expanded_cwd):
                return {
                    "ok": False,
                    "error": f"Working directory does not exist on local machine: {expanded_cwd}",
                    "endpoint": ep.to_dict(),
                }
            merged_env = os.environ.copy()
            if env:
                merged_env.update({str(k): str(v) for k, v in env.items()})
            try:
                proc = subprocess.run(
                    command,
                    shell=True,
                    cwd=expanded_cwd,
                    env=merged_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec,
                    check=False,
                )
                elapsed_ms = (time.monotonic() - start) * 1000.0
                return {
                    "ok": proc.returncode == 0,
                    "exit_code": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "cwd": expanded_cwd,
                    "duration_ms": round(elapsed_ms, 1),
                    "endpoint": ep.to_dict(),
                }
            except subprocess.TimeoutExpired as exc:
                return {
                    "ok": False,
                    "exit_code": -1,
                    "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                    "stderr": f"Command timed out after {timeout_sec}s",
                    "cwd": expanded_cwd,
                    "endpoint": ep.to_dict(),
                }

        if not ep.reachable:
            return {
                "ok": False,
                "exit_code": -1,
                "stdout": "",
                "stderr": f"Machine '{machine.id}' is unreachable: {ep.error}",
                "endpoint": ep.to_dict(),
            }

        wsl_cwd = self._resolve_wsl_path_for_machine(machine, cwd) if machine.os == "windows" else None
        effective_cwd = format_wsl_path(wsl_cwd[0], wsl_cwd[1]) if wsl_cwd else cwd

        if wsl_cwd is not None:
            remote_cmd = self._build_windows_wsl_bash_cmd(
                distro=wsl_cwd[0],
                command=command,
                linux_cwd=wsl_cwd[1],
                timeout_sec=timeout_sec,
                env=env,
            )
        elif machine.os == "windows":
            env_lines = [
                self._windows_watchdog_prefix(timeout_sec).rstrip("\n"),
                "[Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
                "foreach ($d in @(\"$HOME\\.local\\bin\", \"$HOME\\miniconda3\", \"$HOME\\miniconda3\\Scripts\", \"$HOME\\anaconda3\", \"$HOME\\anaconda3\\Scripts\")) { if (Test-Path $d) { $env:PATH = \"$d;$env:PATH\" } }",
            ]
            if env:
                for k, v in env.items():
                    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
                        escaped_val = str(v).replace("'", "''")
                        env_lines.append(f"$env:{k} = '{escaped_val}'")
            if cwd in ("", "~"):
                cd_line = "Set-Location -LiteralPath $HOME"
            elif cwd.startswith("~/") or cwd.startswith("~\\"):
                rel_win = cwd[2:].replace("'", "''")
                cd_line = f"Set-Location -LiteralPath (Join-Path $HOME '{rel_win}')"
            else:
                lit_win = cwd.replace("'", "''")
                cd_line = f"Set-Location -LiteralPath '{lit_win}'"
            cd_check = f"if (-not $?) {{ {self._WINDOWS_WD_STOP}; exit 1 }}"
            footer_lines = [
                "$__ok = $?",
                "$__rc = if (-not $__ok) { if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { $LASTEXITCODE } else { 1 } } elseif ($null -ne $LASTEXITCODE) { $LASTEXITCODE } else { 0 }",
                self._WINDOWS_WD_STOP,
                "exit $__rc",
            ]
            ps_script = "\n".join([*env_lines, cd_line, cd_check, "$global:LASTEXITCODE = $null", command, *footer_lines])
            remote_cmd = self._encode_windows_powershell(ps_script)
        else:
            remote_cmd = self._build_posix_remote_command(
                command=command,
                cwd=cwd,
                timeout_sec=timeout_sec,
                env=env,
            )

        ssh_cmd = [*self.build_ssh_args(machine, ep.host), remote_cmd]
        try:
            proc = subprocess.run(
                ssh_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            elapsed_ms = (time.monotonic() - start) * 1000.0
            out_dict: Dict[str, Any] = {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "cwd": effective_cwd,
                "duration_ms": round(elapsed_ms, 1),
                "endpoint": ep.to_dict(),
            }
            if wsl_cwd is not None:
                out_dict["wsl_distro"] = wsl_cwd[0]
            return out_dict
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "exit_code": -1,
                "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
                "stderr": f"Remote command timed out after {timeout_sec}s on '{machine.id}'",
                "cwd": effective_cwd,
                "endpoint": ep.to_dict(),
            }
        except OSError as exc:
            return {
                "ok": False,
                "exit_code": -1,
                "stdout": "",
                "stderr": f"Failed to execute SSH command on '{machine.id}': {exc}",
                "cwd": effective_cwd,
                "endpoint": ep.to_dict(),
            }
