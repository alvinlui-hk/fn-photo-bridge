"""Runtime resource monitor, host architecture/tool diagnostics & pre-upgrade state backups."""

from __future__ import annotations

import logging
import os
import platform
import resource
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__

logger = logging.getLogger("photobridge.diagnostics")

THUMB_TOOL_CANDIDATES = (
    "vipsthumbnail",
    "heif-thumbnailer",
    "ffmpeg",
    "sips",
)


def detect_available_thumb_tools() -> Dict[str, Optional[str]]:
    """Return mapping of external thumbnail tool name -> absolute path if present on host."""
    found: Dict[str, Optional[str]] = {}
    for name in THUMB_TOOL_CANDIDATES:
        path = shutil.which(name)
        if path:
            found[name] = path
    return found


def normalize_cpu_arch() -> Dict[str, str]:
    raw = (platform.machine() or "unknown").strip()
    low = raw.lower()
    if low in ("x86_64", "amd64"):
        fnos_platform = "x86"
    elif low in ("aarch64", "arm64") or low.startswith("arm"):
        fnos_platform = "arm"
    else:
        fnos_platform = low
    return {
        "raw": raw,
        "fnos_platform": fnos_platform,
        "display": f"{raw} ({fnos_platform})",
    }


def detect_os_and_fnos_version() -> Dict[str, Optional[str]]:
    os_pretty = f"{platform.system()} {platform.release()}"
    fnos_ver: Optional[str] = None

    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        try:
            for line in os_rel.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("PRETTY_NAME="):
                    os_pretty = line.split("=", 1)[1].strip().strip('"')
                elif line.startswith("BUILD_ID=") or line.startswith("FNOS_VERSION="):
                    fnos_ver = fnos_ver or line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass

    for candidate in ("/etc/trim_version", "/etc/fnos_version", "/usr/trim/etc/version"):
        p = Path(candidate)
        if p.is_file():
            try:
                txt = p.read_text(encoding="utf-8", errors="replace").strip()
                if txt:
                    fnos_ver = txt.splitlines()[0][:64]
                    break
            except OSError:
                pass

    return {
        "os_pretty": os_pretty,
        "fnos_version": fnos_ver,
    }


def _read_proc_rss_bytes(pid: int) -> Optional[int]:
    """Read Linux process memory in bytes (prefers proportional Pss from smaps_rollup to avoid double-counting shared pages, falling back to VmRSS)."""
    rollup_file = Path(f"/proc/{pid}/smaps_rollup")
    if rollup_file.is_file():
        try:
            for line in rollup_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("Pss:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1]) * 1024
        except OSError:
            pass

    status_file = Path(f"/proc/{pid}/status")
    if status_file.is_file():
        try:
            for line in status_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return int(parts[1]) * 1024
        except OSError:
            return None
    return None


def _list_linux_child_pids(root_pid: int) -> List[int]:
    """Find direct & indirect child PIDs of root_pid via /proc on Linux."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    children_map: Dict[int, List[int]] = {}
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            cpid = int(entry.name)
            stat_p = Path(entry.path) / "stat"
            try:
                raw = stat_p.read_text(encoding="utf-8", errors="replace")
                rparen = raw.rfind(")")
                if rparen == -1:
                    continue
                fields = raw[rparen + 2 :].split()
                if len(fields) >= 2 and fields[1].isdigit():
                    ppid = int(fields[1])
                    children_map.setdefault(ppid, []).append(cpid)
            except OSError:
                continue
    except OSError:
        return []

    descendants: List[int] = []
    queue = [root_pid]
    seen = {root_pid}
    while queue:
        cur = queue.pop(0)
        for ch in children_map.get(cur, []):
            if ch not in seen:
                seen.add(ch)
                descendants.append(ch)
                queue.append(ch)
    return descendants


def measure_process_rss_bytes(pid: Optional[int] = None) -> int:
    """Measure resident set size (RSS) in bytes for self or a specific PID tree."""
    target_pid = os.getpid() if pid is None else int(pid)
    if target_pid <= 0:
        return 0

    # 1) Linux /proc exact VmRSS (sums PyInstaller bootloader + worker child when pid != self)
    rss = _read_proc_rss_bytes(target_pid)
    if rss is not None:
        if pid is not None and pid != os.getpid():
            for child_pid in _list_linux_child_pids(target_pid):
                c_rss = _read_proc_rss_bytes(child_pid)
                if c_rss:
                    rss += c_rss
        return rss

    # 2) macOS / POSIX fallback
    if target_pid == os.getpid():
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS ru_maxrss is in bytes; Linux/BSD is in KiB
        return int(ru) if sys.platform == "darwin" else int(ru) * 1024

    try:
        res = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(target_pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        val = (res.stdout or "").strip().splitlines()
        if val and val[0].strip().isdigit():
            return int(val[0].strip()) * 1024
    except (OSError, subprocess.SubprocessError):
        pass
    return 0


def create_state_backup(
    etc_dir: Path,
    var_dir: Path,
    *,
    keep: int = 3,
    label: str = "upgrade",
) -> Optional[Dict[str, Any]]:
    """
    Create an atomic pre-upgrade snapshot of photobridge.db (using SQLite online backup API)
    and settings.json under <var_dir>/backups/, pruning older snapshots beyond `keep`.
    """
    db_file = Path(var_dir) / "photobridge.db"
    settings_file = Path(etc_dir) / "settings.json"
    if not db_file.is_file() and not settings_file.is_file():
        return None

    backups_root = Path(var_dir) / "backups"
    backups_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_label = "".join(c for c in label if c.isalnum() or c in ("-", "_"))[:24] or "auto"
    base_name = f"backup_{stamp}_{safe_label}_v{__version__}"
    snap_dir = backups_root / base_name
    if snap_dir.exists():
        seq = 2
        while (backups_root / f"{base_name}_{seq:02d}").exists():
            seq += 1
        snap_dir = backups_root / f"{base_name}_{seq:02d}"
    snap_dir.mkdir(parents=True, exist_ok=True)

    copied_files: List[str] = []
    try:
        if db_file.is_file():
            dst_db = snap_dir / "photobridge.db"
            src_conn = sqlite3.connect(str(db_file), timeout=15.0)
            try:
                dst_conn = sqlite3.connect(str(dst_db))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
            finally:
                src_conn.close()
            copied_files.append("photobridge.db")

        if settings_file.is_file():
            shutil.copy2(str(settings_file), str(snap_dir / "settings.json"))
            copied_files.append("settings.json")
    except Exception as exc:
        logger.warning("Pre-upgrade state backup warning: %s", exc)
        if not copied_files:
            shutil.rmtree(str(snap_dir), ignore_errors=True)
            return None

    # Prune older backup snapshots beyond `keep`
    keep_n = max(1, int(keep))
    snaps = sorted(
        (p for p in backups_root.iterdir() if p.is_dir() and p.name.startswith("backup_")),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in snaps[keep_n:]:
        shutil.rmtree(str(stale), ignore_errors=True)

    total_bytes = sum(
        f.stat().st_size for f in snap_dir.iterdir() if f.is_file()
    )
    return {
        "name": snap_dir.name,
        "path": str(snap_dir),
        "files": copied_files,
        "size_bytes": total_bytes,
    }


def list_state_backups(var_dir: Path) -> List[Dict[str, Any]]:
    backups_root = Path(var_dir) / "backups"
    if not backups_root.is_dir():
        return []
    out: List[Dict[str, Any]] = []
    try:
        snaps = sorted(
            (p for p in backups_root.iterdir() if p.is_dir() and p.name.startswith("backup_")),
            key=lambda p: p.name,
            reverse=True,
        )
        for p in snaps[:10]:
            files = [f.name for f in sorted(p.iterdir()) if f.is_file()]
            sz = sum(f.stat().st_size for f in p.iterdir() if f.is_file())
            mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).replace(microsecond=0).isoformat()
            out.append(
                {
                    "name": p.name,
                    "files": files,
                    "size_bytes": sz,
                    "created_at": mtime,
                }
            )
    except OSError:
        pass
    return out


def collect_runtime_diagnostics(
    *,
    var_dir: Path,
    icloudpd_pid: Optional[int],
    thumb_cache_stats: Dict[str, Any],
    icloud_index_stats: Dict[str, Any],
) -> Dict[str, Any]:
    pb_rss = measure_process_rss_bytes(None)
    ic_rss = measure_process_rss_bytes(icloudpd_pid) if icloudpd_pid else 0
    pb_mb = round(pb_rss / (1024 * 1024), 2)
    ic_mb = round(ic_rss / (1024 * 1024), 2)
    ext_tools = detect_available_thumb_tools()
    os_info = detect_os_and_fnos_version()
    arch = normalize_cpu_arch()

    return {
        "version": __version__,
        "engine_backend": "python",
        "cpu_arch": arch,
        "os": os_info,
        "python_version": platform.python_version(),
        "thumb_capabilities": {
            "icloud_cloudkit_thumb": True,
            "browser_native_passthrough": True,
            "jpeg_exif_preview_builtin": True,
            "external_tools": list(ext_tools.keys()),
            "external_tool_paths": ext_tools,
        },
        "memory": {
            "photobridge_pid": os.getpid(),
            "photobridge_rss_bytes": pb_rss,
            "photobridge_rss_mb": pb_mb,
            "icloudpd_pid": icloudpd_pid,
            "icloudpd_rss_bytes": ic_rss,
            "icloudpd_rss_mb": ic_mb,
            "total_rss_bytes": pb_rss + ic_rss,
            "total_rss_mb": round(pb_mb + ic_mb, 2),
        },
        "thumb_cache": thumb_cache_stats,
        "icloud_index": icloud_index_stats,
        "backups": list_state_backups(var_dir),
    }
