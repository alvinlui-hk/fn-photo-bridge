"""Media file discovery, QuickTime/Live Photo pairing, and atomic writing."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import secrets
import struct
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".avif",
    ".gif", ".bmp", ".tif", ".tiff", ".dng", ".cr2", ".cr3",
    ".nef", ".arw", ".raf", ".orf", ".rw2",
}

VIDEO_EXTS = {
    ".mov", ".mp4", ".m4v", ".3gp", ".mkv", ".avi", ".mts", ".m2ts",
}

IGNORED_DIRS = {
    "@eadir", ".thumbnails", "#recycle", ".trash", ".trashes",
    ".photobridge_tmp", "__macosx", ".git",
    "@recycle", "#snapshot", "@tmp", "lost+found", ".@__thumb",
}

# In-flight / partial download suffixes (icloudpd writes "<name>.part" then renames)
PARTIAL_SUFFIXES = (".part", ".tmp", ".download", ".crdownload", ".partial")

# Linux NAME_MAX is 255 *bytes*; CJK chars are 3 bytes in UTF-8. Leave room for our
# ".<name>.<hex8>.part" temp names and "_<n>" collision suffixes.
MAX_FILENAME_BYTES = 200

EXTRA_MIMES = {
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".avif": "image/avif",
    ".dng": "image/x-adobe-dng",
    ".cr2": "image/x-canon-cr2",
    ".cr3": "image/x-canon-cr3",
    ".nef": "image/x-nikon-nef",
    ".arw": "image/x-sony-arw",
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mkv": "video/x-matroska",
}

UUID_ASCII_RE = re.compile(
    rb"([0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})"
)
LIVE_SUFFIX_RE = re.compile(r"^(.*?)(?:_hevc|_live)$", re.IGNORECASE)


def guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIMES:
        return EXTRA_MIMES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def classify_media_ext(path: Path) -> Optional[str]:
    ext = path.suffix.lower()
    if ext in PHOTO_EXTS:
        return "photo"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def compute_sha256(path: Path, chunk_size: int = 65536) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def normalize_live_stem(stem: str, is_video: bool) -> str:
    """Normalize stem so icloudpd's IMG_1234_HEVC.MOV pairs cleanly with IMG_1234.HEIC."""
    low = stem.strip().lower()
    if is_video:
        m = LIVE_SUFFIX_RE.match(low)
        if m and m.group(1):
            return m.group(1)
    return low


def inspect_quicktime_mov(path: Path) -> Tuple[Optional[float], Optional[str]]:
    """
    Pure-Python ISO-BMFF / QuickTime (.MOV / .MP4) box scanner.
    Extracts (duration_seconds, apple_content_identifier_uuid) without reading mdat video streams.
    """
    duration_sec: Optional[float] = None
    content_id: Optional[str] = None
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            pos = 0
            while pos + 8 <= file_size:
                fh.seek(pos)
                hdr = fh.read(8)
                if len(hdr) < 8:
                    break
                size32, box_type = struct.unpack(">I4s", hdr)
                header_len = 8
                if size32 == 1:
                    ext_hdr = fh.read(8)
                    if len(ext_hdr) < 8:
                        break
                    box_size = struct.unpack(">Q", ext_hdr)[0]
                    header_len = 16
                elif size32 == 0:
                    box_size = file_size - pos
                else:
                    box_size = size32

                if box_size < header_len or pos + box_size > file_size:
                    break

                if box_type == b"moov":
                    # Read up to 2 MB of moov metadata container
                    moov_len = min(box_size - header_len, 2 * 1024 * 1024)
                    moov_bytes = fh.read(moov_len)
                    duration_sec = _parse_mvhd_duration(moov_bytes)
                    content_id = _extract_apple_content_id(moov_bytes)
                    break

                pos += box_size
    except OSError:
        return None, None
    return duration_sec, content_id


def _parse_mvhd_duration(moov_bytes: bytes) -> Optional[float]:
    idx = 0
    n = len(moov_bytes)
    while idx + 8 <= n:
        size32 = struct.unpack(">I", moov_bytes[idx : idx + 4])[0]
        btype = moov_bytes[idx + 4 : idx + 8]
        if size32 < 8 or idx + size32 > n:
            break
        if btype == b"mvhd":
            payload = moov_bytes[idx + 8 : idx + size32]
            if len(payload) >= 20:
                version = payload[0]
                if version == 0 and len(payload) >= 20:
                    timescale, duration = struct.unpack(">II", payload[12:20])
                    if timescale > 0:
                        return round(duration / float(timescale), 3)
                elif version == 1 and len(payload) >= 32:
                    timescale, duration = struct.unpack(">IQ", payload[20:32])
                    if timescale > 0:
                        return round(duration / float(timescale), 3)
            break
        idx += size32
    return None


def _extract_apple_content_id(blob: bytes) -> Optional[str]:
    marker = b"com.apple.quicktime.content.identifier"
    pos = blob.find(marker)
    if pos == -1:
        return None
    window = blob[pos : min(len(blob), pos + 4096)]
    m = UUID_ASCII_RE.search(window)
    if m:
        return m.group(1).decode("ascii").upper()
    return None


def extract_photo_content_id(path: Path) -> Optional[str]:
    """Scan initial 256 KB header of HEIC/JPEG for Apple ContentIdentifier UUID when present."""
    try:
        with path.open("rb") as fh:
            head = fh.read(262144)
        for marker in (
            b"ContentIdentifier",
            b"com.apple.quicktime.content.identifier",
        ):
            pos = head.find(marker)
            if pos != -1:
                m = UUID_ASCII_RE.search(head[pos : pos + 512])
                if m:
                    return m.group(1).decode("ascii").upper()
    except OSError:
        return None
    return None


def iter_media_files(
    root_dir: Path,
    skip_top_dirs: Optional[set[str]] = None,
    on_error: Optional[Callable[[OSError], None]] = None,
) -> Iterable[Path]:
    """Walk root_dir safely skipping hidden files, temp .part files, NAS thumbnail folders, and optional top-level view folders.

    Unreadable sub-directories are reported to ``on_error`` (default: logged as a warning) instead of
    being skipped silently -- callers that infer deletions from absence must know a subtree was missing.
    Symlinked directories are not followed (no loops).
    """
    if not root_dir.is_dir():
        return
    skip_low = {s.lower() for s in (skip_top_dirs or set())}

    def _report(exc: OSError) -> None:
        if on_error is not None:
            on_error(exc)
        else:
            logger.warning("Cannot read directory %s: %s", getattr(exc, "filename", "?"), exc)

    is_top = True  # os.walk (topdown) always yields root_dir first; avoids a realpath() per directory
    for dirpath, dirnames, filenames in os.walk(str(root_dir), onerror=_report):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".")
            and d.lower() not in IGNORED_DIRS
            and not (is_top and d.lower() in skip_low)
        )
        is_top = False
        for fname in sorted(filenames):
            if fname.startswith(".") or fname.lower().endswith(PARTIAL_SUFFIXES):
                continue
            p = Path(dirpath) / fname
            if classify_media_ext(p) is not None and p.is_file():
                yield p


def pair_live_photos_in_directory(
    entries: List[Dict[str, Any]],
    max_mov_mb: float = 40.0,
    max_duration_sec: float = 5.5,
) -> int:
    """
    Mutate directory entries in-place to set live_group_id and live_role
    ('primary_photo' | 'live_video' | 'standalone'). Returns number of pairs matched.
    """
    photos_by_cid: Dict[str, Dict[str, Any]] = {}
    photos_by_stem: Dict[str, Dict[str, Any]] = {}

    for e in entries:
        e["live_group_id"] = None
        e["live_role"] = "standalone"
        if e["media_kind"] == "photo":
            if e.get("content_identifier"):
                cid_key = e["content_identifier"]
                # Prefer unedited original over '-adjusted' edit as primary Live Photo image
                if cid_key not in photos_by_cid or not e["stem_key"].endswith("-adjusted"):
                    photos_by_cid[cid_key] = e
            photos_by_stem.setdefault(e["stem_key"], e)

    max_bytes = int(max_mov_mb * 1024 * 1024)
    pairs = 0

    for e in entries:
        if e["media_kind"] != "video":
            continue
        if e["ext"] not in (".mov", ".mp4"):
            continue
        if e["file_size"] > max_bytes:
            continue
        dur = e.get("mov_duration_sec")
        if dur is not None and dur > max_duration_sec:
            continue

        matched_photo: Optional[Dict[str, Any]] = None
        cid = e.get("content_identifier")
        if cid and cid in photos_by_cid:
            matched_photo = photos_by_cid[cid]
        elif e["stem_key"] in photos_by_stem:
            matched_photo = photos_by_stem[e["stem_key"]]
        elif Path(e["filename"]).stem.lower() in photos_by_stem:
            matched_photo = photos_by_stem[Path(e["filename"]).stem.lower()]

        if matched_photo and matched_photo["live_role"] == "standalone":
            parent_dir = str(Path(matched_photo["abs_path"]).parent)
            gid_seed = f"{parent_dir}:{cid or matched_photo['stem_key']}"
            gid = hashlib.sha1(gid_seed.encode("utf-8")).hexdigest()[:16]
            matched_photo["live_group_id"] = gid
            matched_photo["live_role"] = "primary_photo"
            e["live_group_id"] = gid
            e["live_role"] = "live_video"
            pairs += 1

    return pairs


def parse_rfc3339_timestamp(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        cleaned = ts.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        # Trim nanoseconds to microseconds for Python datetime.fromisoformat compatibility
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(.*)$", cleaned)
        if m:
            frac = (m.group(2) or "")[:7]
            cleaned = f"{m.group(1)}{frac}{m.group(3)}"
        return datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return None


def sanitize_filename(name: str, fallback_ext: str = ".jpg") -> str:
    base = os.path.basename(name or "").strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", base)
    if not base or base in (".", ".."):
        base = f"IMG_{secrets.token_hex(4)}{fallback_ext}"
    if len(base.encode("utf-8")) > MAX_FILENAME_BYTES:
        stem, ext = os.path.splitext(base)
        if len(ext.encode("utf-8")) > 16:
            stem, ext = base, ""
        budget = MAX_FILENAME_BYTES - len(ext.encode("utf-8"))
        stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip() or "IMG"
        base = stem + ext
    return base


def atomic_write_stream(
    stream: BinaryIO,
    dest_dir: Path,
    filename: str,
    captured_rfc3339: Optional[str] = None,
) -> Tuple[Path, str, int]:
    """
    Stream bytes atomically into dest_dir via a hidden .part file so fnOS Photos inotify
    only sees the complete file once 100% written and timestamped.
    Returns (final_path, sha256_hex, total_bytes).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(filename)
    tmp_path = dest_dir / f".{safe_name}.{secrets.token_hex(4)}.part"

    h = hashlib.sha256()
    total = 0
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                total += len(chunk)
            out.flush()
            os.fsync(out.fileno())

        sha256_hex = h.hexdigest()
        ts = parse_rfc3339_timestamp(captured_rfc3339)
        if ts is not None:
            os.utime(str(tmp_path), (ts, ts))

        candidate = dest_dir / safe_name
        stem = candidate.stem
        ext = candidate.suffix
        idx = 1
        while candidate.exists():
            if compute_sha256(candidate) == sha256_hex:
                tmp_path.unlink(missing_ok=True)
                return candidate, sha256_hex, total
            candidate = dest_dir / f"{stem}_{idx}{ext}"
            idx += 1

        os.replace(str(tmp_path), str(candidate))
        return candidate, sha256_hex, total
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
