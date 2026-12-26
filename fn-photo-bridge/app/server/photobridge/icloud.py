"""Dual-mode iCloud Photos pull manager with:
- PyInstaller process-group + /proc orphan cleanup (prevents Errno 98 Address already in use on port 8080)
- Writable HOME / XDG_CACHE_HOME / TMPDIR inside TRIM_PKGVAR (eliminates pip cache warnings)
- Direct icloudpd --webui-api bridge (submit Apple ID password & 6-digit 2FA directly inside PhotoBridge UI)
- original + adjusted dual-version download, iOS 16+ Shared Libraries, & Hardlink Personal Albums
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any, Deque, Dict, List, Optional, Tuple

from .config import ConfigManager
from .media import (
    IGNORED_DIRS,
    classify_media_ext,
    inspect_quicktime_mov,
    iter_media_files,
    sanitize_filename,
)

if TYPE_CHECKING:
    from .icloud_cloudkit import ICloudCloudKitClient

logger = logging.getLogger(__name__)

# Live Photo clips are ~1.5-3 s; anything longer sharing a photo's stem is a separate normal video.
LIVE_MOV_MAX_SEC = 6.0

# managed icloudpd auto-restart policy (protects the Apple ID from login storms / account lock)
AUTOSTART_BASE_BACKOFF_SEC = 60.0
AUTOSTART_MAX_BACKOFF_SEC = 3600.0
DAEMON_STABLE_RUN_SEC = 600.0
SHUTDOWN_AUTOSTART_GRACE_SEC = 90.0
AUTH_FAILURE_MARKERS = (
    "invalid email/password",
    "invalid password",
    "authentication failed",
    "failed to authenticate",
    "failedloginexception",
    "account is locked",
    "account locked",
    "too many requests",
    "service temporarily unavailable",
)

APPLE_SMART_ALBUMS = {
    "all photos",
    "recents",
    "recently deleted",
    "videos",
    "screenshots",
    "selfies",
    "live",
    "live photos",
    "bursts",
    "panoramas",
    "slomo",
    "slo-mo",
    "time-lapse",
    "portrait",
    "raw",
    "spatial",
    "animated",
    "unable to upload",
    "imports",
    "duplicates",
}


def sanitize_album_rel_path(album_title: str) -> Path:
    parts = [p.strip() for p in (album_title or "").replace("\\", "/").split("/") if p.strip()]
    safe_parts = [
        sanitize_filename(part, fallback_ext="").rstrip(".") or "Album"
        for part in parts
        if part not in (".", "..")
    ]
    if not safe_parts:
        safe_parts = ["Untitled_Album"]
    return Path(*safe_parts)


def _same_album_file(src: Path, dst: Path) -> bool:
    """True when dst already represents src (same inode, live symlink to it, or a legacy full copy)."""
    try:
        if os.path.samefile(str(src), str(dst)):
            return True
        s_st = os.stat(str(src))
        d_st = os.lstat(str(dst))
    except OSError:
        return False
    # Pre-0.3.2 builds fell back to shutil.copy2 (size + mtime preserved, link count 1).
    return (
        stat.S_ISREG(d_st.st_mode)
        and d_st.st_nlink == 1
        and d_st.st_size == s_st.st_size
        and int(d_st.st_mtime) == int(s_st.st_mtime)
    )


def _create_album_link(src: Path, dst: Path, allow_copy: bool = False) -> bool:
    """Hardlink src -> dst; fall back to a zero-byte relative symlink (never silently double disk usage)."""
    try:
        os.link(str(src), str(dst))
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        link_err: OSError = exc
    try:
        os.symlink(os.path.relpath(str(src), str(dst.parent)), str(dst))
        logger.warning("hardlink %s -> %s failed (%s); created symlink instead", src, dst, link_err)
        return True
    except FileExistsError:
        return False
    except OSError:
        pass
    if allow_copy:
        shutil.copy2(str(src), str(dst))
        return True
    raise link_err


def hardlink_or_copy(src: Path, dst: Path, allow_copy: bool = False) -> bool:
    """Create dst as a hardlink of src (symlink fallback; full copy only when allow_copy=True).

    Returns True when a new entry was created, False when dst already exists.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(str(dst)):
        if os.path.islink(str(dst)) and not os.path.exists(str(dst)):
            # Dangling symlink: replace it instead of letting copy2 write *through* it.
            try:
                dst.unlink()
            except OSError:
                return False
        else:
            return False
    return _create_album_link(src, dst, allow_copy=allow_copy)


def _normalize_manifest_rel(rel: Any) -> Optional[str]:
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def _is_prunable_album_entry(path: Path, blocked: set) -> bool:
    """Only zero-cost entries we created (hardlinks with another live link, or symlinks) are pruned."""
    if path.name in blocked or path.name.startswith("."):
        return False
    try:
        lst = os.lstat(str(path))
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode):
        return True
    return stat.S_ISREG(lst.st_mode) and lst.st_nlink > 1


def hardlink_album_manifest(
    watch_dir: Path,
    album_to_rel_files: Dict[str, List[Any]],
    albums_root_name: str = "Albums",
    skip_filenames: Optional[set[str]] = None,
    prune_stale: bool = True,
) -> Dict[str, int]:
    """Mirror {album_title: [rel_path | {"rel_path": str, "size": int}, ...]} into <watch_dir>/Albums/.

    - same-name photos from different months inside one album get distinct names (IMG_0001_1.JPG)
    - icloudpd "-adjusted" edits, "_HEVC.MOV" (HEIC) and same-stem ".MOV" (JPEG) Live Photo clips are linked too
    - the full-library filename index is only built when an expected path is missing
    - links for photos removed from an album (or albums removed from iCloud) are pruned;
      only hardlinks whose data still lives elsewhere (nlink > 1) and our symlinks are ever deleted
    """
    albums_root = watch_dir / albums_root_name
    albums_root.mkdir(parents=True, exist_ok=True)
    blocked: set = set(skip_filenames or ())
    skip_top = {albums_root_name, "SharedAlbums", "SharedLibrary"}

    name_index: Optional[Dict[str, List[Path]]] = None
    dir_cache: Dict[str, List[Tuple[str, Path]]] = {}

    def lookup_by_name(name: str) -> List[Path]:
        nonlocal name_index
        if name_index is None:
            name_index = {}
            for existing in iter_media_files(watch_dir, skip_top_dirs=skip_top):
                if existing.name in blocked:
                    continue
                name_index.setdefault(existing.name, []).append(existing)
        return name_index.get(name, [])

    def list_dir(d: Path) -> List[Tuple[str, Path]]:
        key = str(d)
        cached = dir_cache.get(key)
        if cached is None:
            cached = []
            try:
                with os.scandir(key) as it:
                    for ent in it:
                        if ent.name.startswith(".") or ent.name.endswith((".part", ".tmp")):
                            continue
                        try:
                            if ent.is_file():
                                cached.append((ent.name, Path(ent.path)))
                        except OSError:
                            continue
            except OSError:
                pass
            dir_cache[key] = cached
        return cached

    def rel_parts(p: Path) -> List[str]:
        try:
            return list(p.parent.relative_to(watch_dir).parts)
        except ValueError:
            return []

    stats_counter = {"unresolved": 0, "ambiguous": 0}

    def resolve_entry(entry: Any) -> Optional[Path]:
        size: Optional[int] = None
        rel_raw: Any = entry
        if isinstance(entry, dict):
            rel_raw = entry.get("rel_path") or entry.get("path") or ""
            try:
                size = int(entry["size"]) if entry.get("size") else None
            except (TypeError, ValueError):
                size = None
        rel = _normalize_manifest_rel(rel_raw)
        if not rel:
            stats_counter["unresolved"] += 1
            return None
        name = rel.rsplit("/", 1)[-1]
        if name in blocked:
            return None
        candidate = watch_dir / rel
        if candidate.is_file():
            if size is not None:
                try:
                    if candidate.stat().st_size != size:
                        # icloudpd name-size-dedup-with-suffix: second "IMG_0001.JPG" becomes "IMG_0001-<size>.JPG"
                        dedup = candidate.with_name(f"{candidate.stem}-{size}{candidate.suffix}")
                        if dedup.is_file() and dedup.name not in blocked:
                            return dedup
                except OSError:
                    pass
            return candidate

        matches = lookup_by_name(name)
        if size is not None and len(matches) > 1:
            sized = []
            for m in matches:
                try:
                    if m.stat().st_size == size:
                        sized.append(m)
                except OSError:
                    continue
            if sized:
                matches = sized
        if not matches:
            stats_counter["unresolved"] += 1
            return None
        if len(matches) == 1:
            return matches[0]
        # Several same-name files (e.g. IMG_0001.JPG in 2019/02 and 2024/04): prefer the one whose folder
        # shares the longest prefix with the expected folder; refuse to guess on a tie.
        expected = rel.split("/")[:-1]
        scored = []
        for m in matches:
            mp = rel_parts(m)
            common = 0
            for a, b in zip(expected, mp):
                if a != b:
                    break
                common += 1
            scored.append((common, m))
        scored.sort(key=lambda t: t[0], reverse=True)
        if scored[0][0] > scored[1][0]:
            return scored[0][1]
        stats_counter["ambiguous"] += 1
        return None

    def siblings_of(candidate: Path) -> List[Path]:
        c_stem = candidate.stem.lower()
        c_is_photo = classify_media_ext(candidate) == "photo"
        out: List[Path] = []
        for name, path in list_dir(candidate.parent):
            if name == candidate.name or name in blocked:
                continue
            kind = classify_media_ext(path)
            if kind is None:
                continue
            s_stem, s_ext = os.path.splitext(name.lower())
            if s_stem == f"{c_stem}-adjusted":
                out.append(path)
            elif kind == "video" and s_stem in (f"{c_stem}_hevc", f"{c_stem}_live"):
                out.append(path)
            elif c_is_photo and kind == "video" and s_stem == c_stem and s_ext == ".mov":
                # icloudpd names JPEG Live Photo clips IMG_1234.MOV; never sweep in a long normal video
                dur, _ = inspect_quicktime_mov(path)
                if dur is not None and dur <= LIVE_MOV_MAX_SEC:
                    out.append(path)
        return out

    albums_synced = 0
    links_created = 0
    links_existing = 0
    links_pruned = 0
    link_failures = 0

    album_sources: Dict[Path, List[Path]] = {}
    for album_title, rel_files in album_to_rel_files.items():
        album_dir = albums_root / sanitize_album_rel_path(album_title)
        albums_synced += 1
        srcs = album_sources.setdefault(album_dir, [])
        for entry in rel_files or []:
            cand = resolve_entry(entry)
            if cand is None:
                continue
            srcs.append(cand)
            srcs.extend(siblings_of(cand))

    for album_dir, srcs in album_sources.items():
        album_dir.mkdir(parents=True, exist_ok=True)
        src_by_key: Dict[Tuple[int, int], Path] = {}
        for s in srcs:
            try:
                st = s.stat()
            except OSError:
                continue
            src_by_key.setdefault((st.st_dev, st.st_ino), s)

        present: Dict[Tuple[int, int], str] = {}
        occupied: set = set()
        try:
            entries = list(os.scandir(str(album_dir)))
        except OSError:
            entries = []
        for ent in entries:
            try:
                if ent.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            occupied.add(ent.name)
            ent_path = Path(ent.path)
            try:
                st = os.stat(ent.path)
            except OSError:
                if prune_stale and ent.is_symlink():  # dangling symlink: source deleted/moved
                    try:
                        ent_path.unlink()
                        occupied.discard(ent.name)
                        links_pruned += 1
                    except OSError:
                        pass
                continue
            key = (st.st_dev, st.st_ino)
            if key in src_by_key and key not in present:
                present[key] = ent.name
                continue
            if prune_stale and _is_prunable_album_entry(ent_path, blocked):
                try:
                    ent_path.unlink()
                    occupied.discard(ent.name)
                    links_pruned += 1
                except OSError:
                    pass

        for key, src in src_by_key.items():
            if key in present:
                links_existing += 1
                continue
            stem, ext = os.path.splitext(src.name)
            placed = False
            for n in range(0, 1000):
                name = src.name if n == 0 else f"{stem}_{n}{ext}"
                dst = album_dir / name
                if name in occupied or os.path.lexists(str(dst)):
                    if _same_album_file(src, dst):
                        links_existing += 1
                        placed = True
                        break
                    continue
                try:
                    created = _create_album_link(src, dst)
                except OSError as exc:
                    logger.warning("album link %s -> %s failed: %s", src, dst, exc)
                    link_failures += 1
                    placed = True
                    break
                occupied.add(name)
                if created:
                    links_created += 1
                else:
                    links_existing += 1
                placed = True
                break
            if not placed:
                link_failures += 1

    if prune_stale:
        managed = set(album_sources.keys())
        for dirpath, _dirnames, filenames in os.walk(str(albums_root), topdown=False):
            d = Path(dirpath)
            if d == albums_root or d in managed:
                continue
            try:
                rel_d = d.relative_to(albums_root).parts
            except ValueError:
                continue
            if any(part.startswith(".") or part.lower() in IGNORED_DIRS for part in rel_d):
                continue
            for fname in filenames:
                fp = d / fname
                if _is_prunable_album_entry(fp, blocked):
                    try:
                        fp.unlink()
                        links_pruned += 1
                    except OSError:
                        pass
            try:
                os.rmdir(str(d))  # only succeeds when the stale album folder is now empty
            except OSError:
                pass

    return {
        "albums_synced": albums_synced,
        "links_created": links_created,
        "links_existing": links_existing,
        "links_pruned": links_pruned,
        "link_failures": link_failures,
        "unresolved": stats_counter["unresolved"],
        "ambiguous": stats_counter["ambiguous"],
    }


def _read_proc_cmdline(pid: int) -> Optional[str]:
    """Best-effort command line of pid (Linux /proc; `ps` fallback on dev hosts without /proc)."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip() or None
    except OSError:
        if Path("/proc/self").exists():
            return None  # Linux: process is gone (or not ours to inspect)
    try:
        res = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (res.stdout or "").strip()
    return out or None


def kill_orphan_icloudpd_processes(cookie_dir: Path, venv_dir: Path, pid_file: Optional[Path] = None) -> int:
    """
    Clean up both process groups recorded in icloudpd.pid AND any orphaned PyInstaller child
    worker processes owned by our UID that hold 127.0.0.1:8080 across restarts/upgrades.

    The pid file lives in persistent TRIM_PKGVAR, so after a NAS reboot its PID may belong to an
    unrelated process (even PhotoBridge itself). It is only signalled after its cmdline is verified.
    """
    killed = 0
    my_pid = os.getpid()
    try:
        my_pgid = os.getpgrp()
    except OSError:
        my_pgid = -1

    # 1) Kill recorded process group if pid_file exists and still points at an icloudpd process
    if pid_file and pid_file.is_file():
        try:
            raw_pid = pid_file.read_text(encoding="utf-8").strip()
            if raw_pid.isdigit():
                pgid = int(raw_pid)
                cmd_str = _read_proc_cmdline(pgid) if pgid > 1 and pgid not in (my_pid, my_pgid) else None
                if cmd_str and "icloudpd" in cmd_str:
                    try:
                        os.killpg(pgid, signal.SIGTERM)
                        killed += 1
                    except OSError:
                        try:
                            os.kill(pgid, signal.SIGTERM)
                            killed += 1
                        except OSError:
                            pass
        except OSError:
            pass

    # 2) Scan Linux /proc for any surviving PyInstaller bootloader or child worker of ours
    proc_root = Path("/proc")
    targets: List[int] = []
    if proc_root.is_dir():
        my_uid = os.getuid()
        cookie_marker = str(cookie_dir)
        venv_marker = str(venv_dir / "bin" / "icloudpd")

        try:
            proc_entries = list(proc_root.iterdir())
        except OSError:
            proc_entries = []
        for entry in proc_entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == my_pid:
                continue
            try:
                if entry.stat().st_uid != my_uid:
                    continue
                raw_cmd = (entry / "cmdline").read_bytes()
                if not raw_cmd:
                    continue
                cmd_str = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="replace")
                if "icloudpd" in cmd_str and (cookie_marker in cmd_str or venv_marker in cmd_str):
                    targets.append(pid)
            except OSError:
                continue

        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

        if targets:
            deadline = time.time() + 4.0
            while time.time() < deadline:
                alive = [p for p in targets if _pid_alive_not_zombie(p)]
                if not alive:
                    break
                time.sleep(0.2)
            for pid in targets:
                if _pid_alive_not_zombie(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            killed += len(targets)

    if pid_file and pid_file.exists():
        try:
            pid_file.unlink()
        except OSError:
            pass

    return killed


def _pid_alive_not_zombie(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    # Field 3 (after the ")" closing comm) is the state; "Z" = zombie awaiting reap, "X" = dead
    tail = raw.rsplit(")", 1)[-1].split()
    return bool(tail) and tail[0] not in ("Z", "X")


def pick_free_loopback_host(port: int = 8080) -> Optional[str]:
    """
    Pick an available loopback IP on port 8080.
    Prefers 127.0.0.1; on Linux (where lo owns 127.0.0.0/8), can also fall back to 127.0.18.80+
    if another NAS app bound 127.0.0.1:8080 specifically.
    """
    candidates = ["127.0.0.1", "127.0.18.80", "127.0.18.81", "127.0.18.82"]
    for host in candidates:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            return host
        except OSError:
            continue
        finally:
            s.close()
    return None


class ICloudPullManager:
    """Manages external icloudpd download folder checks or a managed icloudpd venv daemon."""

    def __init__(self, config_mgr: ConfigManager) -> None:
        self.config_mgr = config_mgr
        self.venv_dir = config_mgr.var_dir / "venv"
        self.cookie_dir = config_mgr.var_dir / "icloud_cookies"
        self.home_dir = Path(os.environ.get("TRIM_PKGHOME") or (config_mgr.var_dir / "home"))
        self.cache_dir = config_mgr.var_dir / "cache"
        self.icloud_pid_file = config_mgr.var_dir / "icloudpd.pid"

        for d in (self.cookie_dir, self.home_dir, self.cache_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        # Serialises start attempts (slow: orphan sweep, library discovery) WITHOUT holding self._lock,
        # so status()/log streaming/HTTP handlers never block behind a 45 s icloudpd subprocess.
        self._start_lock = threading.Lock()
        self._stop_generation = 0
        self._daemon_proc: Optional[subprocess.Popen[str]] = None
        self._install_running = False
        self._recent_logs: Deque[str] = deque(maxlen=300)
        self.webui_bind_host: str = "127.0.0.1"
        # crash / restart-storm bookkeeping for ensure_daemon_running_if_configured()
        self._crash_streak = 0
        self._next_autostart_at = 0.0
        self._autostart_suppressed_until = 0.0
        self._last_exit_code: Optional[int] = None
        self._last_exit_at: Optional[float] = None

    def _runtime_env(self) -> Dict[str, str]:
        """Provide writable HOME, XDG_CACHE_HOME, PIP_CACHE_DIR, and TMPDIR for fnOS package user."""
        env = os.environ.copy()
        env["HOME"] = str(self.home_dir)
        env["XDG_CACHE_HOME"] = str(self.cache_dir)
        env["PIP_CACHE_DIR"] = str(self.cache_dir / "pip")
        env["TMPDIR"] = str(self.config_mgr.tmp_dir)
        # Stream icloudpd log lines (MFA prompts!) immediately and always as UTF-8 (album names are CJK)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        if not env.get("LANG") or env.get("LANG") in ("C", "POSIX"):
            env["LANG"] = "C.UTF-8"
        return env

    def _append_log(self, line: str) -> None:
        with self._lock:
            self._recent_logs.append(line.rstrip())

    def icloudpd_bin(self) -> Optional[Path]:
        venv_bin = self.venv_dir / "bin" / "icloudpd"
        if venv_bin.is_file() and os.access(str(venv_bin), os.X_OK):
            return venv_bin
        which_bin = shutil.which("icloudpd")
        return Path(which_bin) if which_bin else None

    def base_python(self) -> str:
        fnos_py = Path("/var/apps/python312/target/bin/python3")
        if fnos_py.is_file() and os.access(str(fnos_py), os.X_OK):
            return str(fnos_py)
        return sys.executable

    def has_cookies(self) -> bool:
        try:
            return any(
                p.is_file() and not p.name.startswith(".") for p in self.cookie_dir.iterdir()
            )
        except OSError:  # cookie dir purged/unmounted
            return False

    def query_webui_api_status(self) -> Optional[Dict[str, Any]]:
        """Poll icloudpd's internal --webui-api GET /api/status when daemon is running."""
        with self._lock:
            running = self._daemon_proc is not None and self._daemon_proc.poll() is None
            host = self.webui_bind_host
        if not running:
            return None

        conn = http.client.HTTPConnection(host, 8080, timeout=1.5)
        try:
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if resp.status == 200 and raw.startswith("{"):
                return json.loads(raw)
        except (OSError, ValueError, http.client.HTTPException):
            return None
        finally:
            conn.close()
        return None

    def submit_webui_password(self, password: str) -> None:
        if not password:
            raise RuntimeError("密碼不能為空。")
        self._post_webui_form("/password", {"password": password})
        self._append_log("[auth] 已向 icloudpd 提交 Apple ID 密碼，正在向 Apple 驗證...")

    def submit_webui_mfa_code(self, code: str) -> None:
        clean = (code or "").strip().replace(" ", "")
        if not clean:
            raise RuntimeError("請輸入 6 位數驗證碼。")
        self._post_webui_form("/code", {"code": clean})
        self._append_log("[auth] 已向 icloudpd 提交 2FA 驗證碼，正在建立長效 Session...")

    def trigger_webui_resume(self) -> None:
        self._post_webui_form("/resume", {})
        self._append_log("[icloudpd] 已手動觸發立即檢查 iCloud 新相。")

    def _post_webui_form(self, path: str, data: Dict[str, str]) -> None:
        with self._lock:
            running = self._daemon_proc is not None and self._daemon_proc.poll() is None
            host = self.webui_bind_host
        if not running:
            raise RuntimeError("託管 icloudpd 尚未啟動，請先撳「啟動託管 icloudpd」。")

        encoded = urllib.parse.urlencode(data).encode("utf-8")
        conn = http.client.HTTPConnection(host, 8080, timeout=10)
        try:
            conn.request(
                "POST",
                path,
                body=encoded,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Content-Length": str(len(encoded)),
                },
            )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"提交至 icloudpd 失敗 (HTTP {resp.status})：{body[:160]}")
        except (OSError, http.client.HTTPException) as exc:
            raise RuntimeError(f"無法連線內置 icloudpd WebUI ({host}:8080)，請等 2 秒再試：{exc}") from exc
        finally:
            conn.close()

    def status(self) -> Dict[str, Any]:
        cfg = self.config_mgr.load()
        icm = cfg.get("icloud_managed", {})
        watch_dir = Path(cfg["icloud_watch_dir"]) if cfg.get("icloud_watch_dir") else None
        bin_path = self.icloudpd_bin()
        with self._lock:
            daemon_running = (
                self._daemon_proc is not None and self._daemon_proc.poll() is None
            )
            daemon_pid = self._daemon_proc.pid if daemon_running and self._daemon_proc else None
            logs = list(self._recent_logs)[-90:]
            installing = self._install_running
            last_exit_code = self._last_exit_code
            crash_streak = self._crash_streak
            retry_in = max(0.0, self._next_autostart_at - time.time()) if not daemon_running else 0.0

        live_auth = self.query_webui_api_status() if daemon_running else None
        dl_progress: Optional[Dict[str, Any]] = None
        if daemon_running and isinstance(live_auth, dict):
            st_name = str(live_auth.get("state") or "")
            prog = live_auth.get("progress") or {}
            p_cnt = int(prog.get("photos_counter") or 0)
            p_tot = int(prog.get("photos_count") or 0)
            p_pct = int(prog.get("photos_percent") or 0)
            if st_name == "syncing" or (
                p_tot > 0 and st_name not in ("waiting", "need_password", "need_mfa")
            ):
                dl_progress = {
                    "phase": "downloading",
                    "downloaded": p_cnt,
                    "total": p_tot,
                    "percent": max(5, min(100, p_pct or (int(round((p_cnt / p_tot) * 100)) if p_tot else 25))),
                    "downloaded_total": int(live_auth.get("downloaded_total") or 0),
                }

        return {
            "pull_mode": cfg.get("icloud_pull_mode", "external_folder"),
            "watch_dir": str(watch_dir) if watch_dir else "",
            "watch_dir_exists": bool(watch_dir and watch_dir.is_dir()),
            "icloudpd_installed": bin_path is not None,
            "icloudpd_path": str(bin_path) if bin_path else "",
            "install_in_progress": installing,
            "daemon_running": daemon_running,
            "daemon_pid": daemon_pid,
            "daemon_last_exit_code": last_exit_code,
            "daemon_crash_streak": crash_streak,
            "daemon_autostart_retry_in_sec": int(retry_in),
            "webui_proxy_path": "/icloud-webui/",
            "live_auth": live_auth,
            "download_progress": dl_progress,
            "recent_limit": int(icm.get("recent_limit", 0) or 0),
            "download_adjusted": bool(icm.get("download_adjusted", False)),
            "sync_shared_library": bool(icm.get("sync_shared_library", False)),
            "shared_libraries": list(icm.get("shared_libraries") or []),
            "sync_personal_albums": bool(icm.get("sync_personal_albums", False)),
            "has_saved_cookies": self.has_cookies(),
            "recent_logs": logs,
        }

    def install_icloudpd_async(self) -> bool:
        with self._lock:
            if self._install_running:
                return False
            self._install_running = True

        t = threading.Thread(target=self._install_worker, daemon=True)
        t.start()
        return True

    def _install_worker(self) -> None:
        cfg = self.config_mgr.load()
        mirror = (
            cfg.get("icloud_managed", {}).get("pypi_mirror") or "https://pypi.org/simple"
        ).strip()
        if not mirror.startswith(("https://", "http://")) or any(ch.isspace() for ch in mirror):
            mirror = "https://pypi.org/simple"
        py = self.base_python()
        env = self._runtime_env()
        try:
            self._append_log(f"[install] 建立 Python 虛擬環境：{self.venv_dir}")
            if not (self.venv_dir / "bin" / "python3").exists():
                venv_res = subprocess.run(
                    [py, "-m", "venv", str(self.venv_dir)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                )
                if venv_res.returncode != 0:
                    detail = (venv_res.stderr or venv_res.stdout or "").strip()[-400:]
                    raise RuntimeError(f"建立虛擬環境失敗 (exit={venv_res.returncode})：{detail}")
            pip_bin = str(self.venv_dir / "bin" / "pip")
            cmd = [pip_bin, "install", "--upgrade", "pip", "icloudpd", "-i", mirror]
            self._append_log(f"[install] 執行：{' '.join(cmd)}")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            assert proc.stdout is not None
            for line in proc.stdout:
                self._append_log(f"[pip] {line}")
            rc = proc.wait()
            if rc == 0:
                self._append_log("[install] icloudpd 安裝成功！")
            else:
                self._append_log(f"[install] icloudpd 安裝失敗 (exit={rc})。")
        except Exception as exc:
            self._append_log(f"[install] 錯誤：{exc}")
        finally:
            with self._lock:
                self._install_running = False

    def discover_libraries(self, cloudkit_client: Optional[Any] = None) -> Dict[str, Any]:
        cfg = self.config_mgr.load()
        ic_cfg = cfg.get("icloud_managed", {})
        apple_id = (ic_cfg.get("apple_id") or "").strip()
        if not apple_id:
            raise RuntimeError("請先填寫 Apple ID 電郵並儲存。")
        if not self.has_cookies():
            raise RuntimeError("請先啟動託管 icloudpd 並完成一次密碼／2FA 登入，先可以自動偵測共享圖庫。")

        if cloudkit_client is not None and cloudkit_client.is_ready():
            try:
                res = cloudkit_client.discover_photo_libraries()
                libs = list(res.get("all_libraries") or ["PrimarySync"])
                shared_libs = list(res.get("shared_libraries") or [])
                self.config_mgr.save({"icloud_managed": {"shared_libraries": shared_libs}})
                self._append_log(
                    f"[libraries] CloudKit 極速偵測完成：全部={libs}，共享圖庫={shared_libs or '未發現共享圖庫'}"
                )
                return {"all_libraries": libs, "shared_libraries": shared_libs}
            except Exception as exc:
                self._append_log(f"[libraries] CloudKit 直連偵測回退至 CLI：{exc}")

        bin_path = self.icloudpd_bin()
        if not bin_path:
            raise RuntimeError("尚未安裝內置 icloudpd，請先撳「一鍵安裝／更新內置 icloudpd」。")

        cmd = [
            str(bin_path),
            "--cookie-directory",
            str(self.cookie_dir),
            "--no-progress-bar",
            "--log-level",
            "error",
            "--username",
            apple_id,
            "--list-libraries",
        ]
        if ic_cfg.get("adp_web_access", False):
            cmd.append("--adp-web-access")

        self._append_log(f"[libraries] 正在偵測圖庫清單 ({apple_id})...")
        returncode, out_text, err_text = self._run_icloudpd_oneshot(cmd, timeout=45.0)
        if returncode != 0:
            detail = (err_text or out_text or "").strip()[:300]
            raise RuntimeError(f"偵測圖庫失敗（可能 2FA Session 已過期）：{detail}")

        libs = [
            ln.strip()
            for ln in out_text.splitlines()
            if ln.strip() and not ln.strip().startswith(("20", "INFO", "DEBUG", "WARNING", "ERROR"))
        ]
        shared_libs = [lb for lb in libs if lb != "PrimarySync"]
        self.config_mgr.save({"icloud_managed": {"shared_libraries": shared_libs}})
        self._append_log(
            f"[libraries] 偵測完成：全部={libs}，共享圖庫={shared_libs or '未發現共享圖庫'}"
        )
        return {"all_libraries": libs, "shared_libraries": shared_libs}

    def _run_icloudpd_oneshot(self, cmd: List[str], timeout: float) -> Tuple[int, str, str]:
        """Run a short icloudpd command in its own process group so a timeout also kills the
        PyInstaller onefile child (subprocess.run(timeout=) would only kill the bootloader)."""
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._runtime_env(),
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(input="\n", timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            raise RuntimeError(f"icloudpd 回應逾時（{int(timeout)}s），已終止該次查詢。")
        return proc.returncode, out or "", err or ""

    def _build_user_section(
        self,
        apple_id: str,
        target_dir: Path,
        library_id: Optional[str],
        ic_cfg: Dict[str, Any],
        extra_album: Optional[str] = None,
    ) -> List[str]:
        target_dir.mkdir(parents=True, exist_ok=True)
        args: List[str] = [
            "--username",
            apple_id,
            "--directory",
            str(target_dir),
        ]
        if library_id:
            args.extend(["--library", library_id])
        if extra_album:
            args.extend(["--album", extra_album])
        if ic_cfg.get("folder_structure"):
            args.extend(["--folder-structure", str(ic_cfg["folder_structure"])])
        if ic_cfg.get("download_adjusted", False):
            args.extend(["--size", "original", "--size", "adjusted"])
        else:
            args.extend(["--size", "original"])
        if ic_cfg.get("adp_web_access", False):
            args.append("--adp-web-access")
        recent = int(ic_cfg.get("recent_limit", 0) or 0)
        if recent > 0:
            args.extend(["--recent", str(recent)])
        return args

    def start_managed_daemon(self) -> Dict[str, Any]:
        """Start managed icloudpd watch daemon after sweeping any orphaned PyInstaller worker.

        Explicit (user / API) start: clears crash back-off and re-enables daemon_autostart.
        """
        with self._lock:
            self._crash_streak = 0
            self._next_autostart_at = 0.0
            self._autostart_suppressed_until = 0.0
        self._start_daemon(autostart=False)
        return self.status()

    def _start_daemon(self, autostart: bool) -> bool:
        """Spawn icloudpd. Returns True when a new process was started.

        self._lock is only held for short state reads/writes; the slow preparation (orphan sweep up to
        4 s, optional `--list-libraries` up to 45 s) runs under self._start_lock so status() polls,
        the log-stream thread and WebUI form posts are never blocked.
        """
        with self._start_lock:
            with self._lock:
                if self._daemon_proc is not None and self._daemon_proc.poll() is None:
                    return False
                generation = self._stop_generation

            bin_path = self.icloudpd_bin()
            if not bin_path:
                raise RuntimeError("尚未安裝內置 icloudpd，請先撳「一鍵安裝／更新內置 icloudpd」。")

            cfg = self.config_mgr.load()
            ic_cfg = cfg.get("icloud_managed", {})
            apple_id = (ic_cfg.get("apple_id") or "").strip()
            if not apple_id:
                raise RuntimeError("請先填寫 Apple ID 電郵並儲存設定。")

            if not autostart and ic_cfg.get("daemon_autostart") is False:
                self.config_mgr.save({"icloud_managed": {"daemon_autostart": True}})

            # Clean up any leftover PyInstaller child holding 127.0.0.1:8080 from an earlier run
            swept = kill_orphan_icloudpd_processes(
                self.cookie_dir, self.venv_dir, self.icloud_pid_file
            )
            if swept:
                self._append_log(f"[icloudpd] 已自動清理 {swept} 個舊殘留子進程並釋放埠號。")
                time.sleep(0.5)

            bind_host = pick_free_loopback_host(8080)
            if not bind_host:
                raise RuntimeError(
                    "飛牛主機嘅 8080 埠號正被其他套件或容器（0.0.0.0:8080）佔用，請先改開該程式嘅 8080 埠。"
                )

            watch_dir = Path(cfg["icloud_watch_dir"])
            watch_dir.mkdir(parents=True, exist_ok=True)
            interval_sec = max(300, int(cfg.get("sync_interval_min", 60)) * 60)

            shared_libs: List[str] = list(ic_cfg.get("shared_libraries") or [])
            manual_lib = (ic_cfg.get("library") or "").strip()
            if manual_lib and manual_lib != "PrimarySync" and manual_lib not in shared_libs:
                shared_libs.append(manual_lib)

            # Library discovery logs in to Apple; never do it from the unattended auto-restart path.
            if (
                not autostart
                and ic_cfg.get("sync_shared_library", False)
                and not shared_libs
                and self.has_cookies()
            ):
                try:
                    disc = self.discover_libraries()
                    shared_libs = disc["shared_libraries"]
                except Exception as exc:
                    self._append_log(f"[libraries] 自動偵測共享圖庫跳過（登入後可再按偵測）：{exc}")

            cmd: List[str] = [
                str(bin_path),
                "--cookie-directory",
                str(self.cookie_dir),
                "--password-provider",
                "webui",
                "--mfa-provider",
                "webui",
                "--webui-host",
                bind_host,
                "--webui-api",
                "--watch-with-interval",
                str(interval_sec),
                "--no-progress-bar",
                "--log-level",
                "info",
            ]

            cmd.extend(self._build_user_section(apple_id, watch_dir, "PrimarySync", ic_cfg))

            if ic_cfg.get("include_hidden_album", False):
                cmd.extend(
                    self._build_user_section(
                        apple_id, watch_dir / "Hidden", "PrimarySync", ic_cfg, extra_album="Hidden"
                    )
                )

            if ic_cfg.get("sync_shared_library", False) and shared_libs:
                for slib in shared_libs:
                    sub = (
                        watch_dir / "SharedLibrary"
                        if len(shared_libs) == 1
                        else watch_dir / "SharedLibrary" / sanitize_filename(slib, "")
                    )
                    cmd.extend(self._build_user_section(apple_id, sub, slib, ic_cfg))

            with self._lock:
                if self._stop_generation != generation:
                    self._append_log("[icloudpd] 啟動期間收到停止指令，已取消本次啟動。")
                    return False
                self.webui_bind_host = bind_host
                self._append_log(
                    f"[icloudpd] 啟動託管進程 (WebUI={bind_host}:8080)：{' '.join(cmd)}"
                )
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=self._runtime_env(),
                    start_new_session=True,  # Crucial: puts PyInstaller parent + child in one PGID!
                )
                self._daemon_proc = proc
                started_at = time.time()
            try:
                self.icloud_pid_file.write_text(f"{proc.pid}\n", encoding="utf-8")
            except OSError:
                pass
            threading.Thread(
                target=self._stream_proc_logs,
                args=(proc, started_at),
                name=f"icloudpd-log-{proc.pid}",
                daemon=True,
            ).start()
            return True

    def ensure_daemon_running_if_configured(self) -> bool:
        """Auto-resume managed icloudpd after plugin upgrade, folder-permission restart, or NAS reboot.

        Called every ~15 s by the scheduler. If icloudpd keeps exiting (expired session, Apple 503,
        bad flag, port clash) restarts back off exponentially (60 s -> 1 h) instead of logging in to
        Apple every 15 s, which could get the Apple ID temporarily locked.
        """
        now = time.time()
        with self._lock:
            if self._daemon_proc is not None and self._daemon_proc.poll() is None:
                return False
            if self._install_running:
                return False
            if now < self._next_autostart_at or now < self._autostart_suppressed_until:
                return False
        if self._start_lock.locked():  # a (possibly slow) start is already in flight
            return False

        cfg = self.config_mgr.load()
        if cfg.get("icloud_pull_mode") != "managed_cli":
            return False
        ic_cfg = cfg.get("icloud_managed", {})
        if ic_cfg.get("daemon_autostart") is False:
            return False
        apple_id = (ic_cfg.get("apple_id") or "").strip()
        if not apple_id or not self.icloudpd_bin() or not self.has_cookies():
            return False

        try:
            self._append_log("[icloudpd] 偵測到插件啟動／重啟且已有登入 Cookie，自動恢復託管 icloudpd 守護進程...")
            return self._start_daemon(autostart=True)
        except Exception as exc:
            delay = self._register_failed_run(quick=True, auth_failure=False)
            self._append_log(f"[icloudpd] 自動恢復啟動失敗：{exc}（{int(delay)} 秒後再試）")
            return False

    def _register_failed_run(self, quick: bool, auth_failure: bool) -> float:
        with self._lock:
            if quick or auth_failure:
                self._crash_streak += 1
            else:
                self._crash_streak = 1
            delay = min(
                AUTOSTART_BASE_BACKOFF_SEC * (2 ** max(0, self._crash_streak - 1)),
                AUTOSTART_MAX_BACKOFF_SEC,
            )
            if auth_failure:
                delay = AUTOSTART_MAX_BACKOFF_SEC
            self._next_autostart_at = time.time() + delay
            return delay

    def sync_personal_albums_folders(
        self,
        skip_filenames: Optional[set[str]] = None,
        cloudkit_client: Optional["ICloudCloudKitClient"] = None,
    ) -> Dict[str, Any]:
        from .icloud_cloudkit import ICloudCloudKitClient

        cfg = self.config_mgr.load()
        ic_cfg = cfg.get("icloud_managed", {})
        apple_id = (ic_cfg.get("apple_id") or "").strip()
        if not apple_id or not self.has_cookies():
            raise RuntimeError("尚未完成 iCloud 登入或缺少 Apple ID Cookie，暫時無法同步個人相簿分類。")

        watch_dir = Path(cfg["icloud_watch_dir"]).resolve()
        if not watch_dir.is_dir():
            return {"albums_synced": 0, "links_created": 0, "links_existing": 0}

        inc_fav = bool(ic_cfg.get("include_favorites_album", True))
        inc_hid = bool(ic_cfg.get("include_hidden_album", False))
        folder_fmt = str(ic_cfg.get("folder_structure") or "{:%Y/%m}")
        ck = cloudkit_client or ICloudCloudKitClient(self.config_mgr)
        t0 = time.time()
        album_manifest = ck.fetch_personal_albums_manifest(
            folder_structure=folder_fmt,
            include_favorites=inc_fav,
            include_hidden=inc_hid,
            zone_name="PrimarySync",
        )
        if not album_manifest:
            # Never prune Albums/ on an empty manifest (could be a transient CloudKit hiccup).
            return {"albums_synced": 0, "links_created": 0, "links_existing": 0}

        summary = hardlink_album_manifest(
            watch_dir, album_manifest, skip_filenames=skip_filenames
        )
        elapsed = time.time() - t0
        self._append_log(
            f"[albums] CloudKit 直連極速分類完成 ({elapsed:.1f}s)：共 {summary['albums_synced']} 個個人相簿"
            f"（新增硬連結 {summary['links_created']} 檔，已存在 {summary['links_existing']} 檔，"
            f"清理過期 {summary.get('links_pruned', 0)} 檔，未下載 {summary.get('unresolved', 0)} 檔，"
            f"同名無法判斷 {summary.get('ambiguous', 0)} 檔）"
        )
        return summary

    def _stream_proc_logs(self, proc: subprocess.Popen[str], started_at: Optional[float] = None) -> None:
        auth_failure = False
        try:
            if proc.stdout:
                for line in proc.stdout:
                    self._append_log(f"[icloudpd] {line}")
                    low = line.lower()
                    if any(marker in low for marker in AUTH_FAILURE_MARKERS):
                        auth_failure = True
        except (OSError, ValueError) as exc:
            self._append_log(f"[icloudpd] 日誌串流中斷：{exc}")
        finally:
            rc = proc.wait()  # always reap -> no zombie bootloader
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
        self._append_log(f"[icloudpd] 進程已結束 (exit={rc})")

        with self._lock:
            self._last_exit_code = rc
            self._last_exit_at = time.time()
            unexpected = self._daemon_proc is proc  # stop_managed_daemon() detaches before killing
            if unexpected:
                self._daemon_proc = None
        if unexpected:
            lifetime = time.time() - (started_at or time.time())
            delay = self._register_failed_run(
                quick=lifetime < DAEMON_STABLE_RUN_SEC, auth_failure=auth_failure
            )
            reason = "（偵測到 Apple 登入／限流錯誤）" if auth_failure else ""
            self._append_log(
                f"[icloudpd] 守護進程意外結束{reason}，已運行 {int(lifetime)} 秒；"
                f"為保護 Apple ID 免被鎖，{int(delay)} 秒後先會自動重試（手動按「啟動」可立即重試）。"
            )

    def stop_managed_daemon(self, user_initiated: bool = False) -> Dict[str, Any]:
        if user_initiated:
            self.config_mgr.save({"icloud_managed": {"daemon_autostart": False}})
        with self._lock:
            proc = self._daemon_proc
            self._daemon_proc = None
            self._stop_generation += 1  # cancels a start that is still preparing
            if not user_initiated:
                # Plugin shutdown: keep the scheduler thread / an in-flight sync cycle from respawning
                # an icloudpd that would then be orphaned when this process exits.
                self._autostart_suppressed_until = time.time() + SHUTDOWN_AUTOSTART_GRACE_SEC

        if proc and proc.poll() is None:
            # Terminate the entire PyInstaller process group (bootloader + waitress child)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                proc.terminate()
            try:
                proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass

        kill_orphan_icloudpd_processes(self.cookie_dir, self.venv_dir, self.icloud_pid_file)
        return self.status()
