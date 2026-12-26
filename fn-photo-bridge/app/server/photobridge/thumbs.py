"""Four-tier thumbnail & Lightbox preview service with 500MB LRU disk cache and batched CloudKit lookup."""

from __future__ import annotations

import hashlib
import html
import logging
import os
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from .db import LedgerDB
from .diagnostics import detect_available_thumb_tools

if TYPE_CHECKING:
    from .icloud_cloudkit import ICloudCloudKitClient

logger = logging.getLogger("photobridge.thumbs")

BROWSER_NATIVE_IMAGE_MIMES: Dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

MAX_THUMB_CACHE_BYTES = 500 * 1024 * 1024  # 500 MB cap
MAX_PASSTHROUGH_BYTES = 25 * 1024 * 1024  # 25 MB cap for raw browser-native passthrough
SIGNED_URL_TTL_SEC = 1200.0  # Cache CloudKit signed thumb URLs for 20 minutes
THUMB_CACHE_PREFIX = "v2_"


@dataclass
class ThumbResult:
    body: bytes
    content_type: str
    etag: str
    cache_max_age: int = 86400
    tier: str = "cache"


def extract_jpeg_exif_thumbnail(path: Path) -> Optional[bytes]:
    """
    Pure-Python fast extractor for embedded JPEG thumbnails inside JPEG APP1 EXIF headers.
    Reads at most the first 128 KB of a JPEG and returns the embedded SOI..EOI thumbnail if valid.
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(131072)
    except OSError:
        return None

    if len(head) < 16 or head[:2] != b"\xff\xd8":
        return None

    idx = 2
    n = len(head)
    while idx + 4 <= n:
        if head[idx] != 0xFF:
            break
        marker = head[idx + 1]
        if marker == 0xDA or marker == 0xD9:  # SOS (start of main image scan) or EOI
            break
        if marker in (0xD8, 0x01) or (0xD0 <= marker <= 0xD7):
            idx += 2
            continue
        seg_len = (head[idx + 2] << 8) | head[idx + 3]
        if seg_len < 2 or idx + 2 + seg_len > n:
            break
        if marker == 0xE1:  # APP1 (Exif)
            seg = head[idx + 4 : idx + 2 + seg_len]
            if seg.startswith(b"Exif\x00\x00"):
                inner_soi = seg.find(b"\xff\xd8\xff", 6)
                if inner_soi != -1:
                    inner_eoi = seg.rfind(b"\xff\xd9")
                    if inner_eoi != -1 and inner_eoi > inner_soi + 256:
                        thumb = seg[inner_soi : inner_eoi + 2]
                        if 512 <= len(thumb) <= 120000:
                            return thumb
        idx += 2 + seg_len
    return None


def render_placeholder_svg(
    *,
    filename: str,
    ext: str,
    media_kind: str,
    is_live: bool = False,
) -> bytes:
    """Render a crisp Nordic-Daylight vector placeholder card so <img> never breaks."""
    ext_badge = (ext or "").lstrip(".").upper()[:6] or ("VIDEO" if media_kind == "video" else "PHOTO")
    short_name = filename or "Media"
    if len(short_name) > 22:
        short_name = short_name[:11] + "…" + short_name[-8:]
    safe_name = html.escape(short_name)
    safe_badge = html.escape(ext_badge)

    if media_kind == "video":
        grad_a, grad_b, accent = "#EEF2FF", "#E0E7FF", "#4F46E5"
        icon_svg = (
            '<rect x="134" y="106" width="92" height="68" rx="14" fill="#FFFFFF" fill-opacity="0.92"/>'
            '<polygon points="172,126 172,154 196,140" fill="#4F46E5"/>'
        )
    elif is_live:
        grad_a, grad_b, accent = "#EFF6FF", "#DBEAFE", "#0071E3"
        icon_svg = (
            '<circle cx="180" cy="140" r="34" fill="none" stroke="#0071E3" stroke-width="3" stroke-dasharray="4 4"/>'
            '<circle cx="180" cy="140" r="22" fill="#FFFFFF" fill-opacity="0.95"/>'
            '<circle cx="180" cy="140" r="9" fill="#0071E3"/>'
        )
    else:
        grad_a, grad_b, accent = "#F1F5F9", "#E2E8F0", "#0A84FF"
        icon_svg = (
            '<rect x="134" y="106" width="92" height="68" rx="14" fill="#FFFFFF" fill-opacity="0.92"/>'
            '<circle cx="160" cy="128" r="7" fill="#0A84FF" fill-opacity="0.8"/>'
            '<path d="M144 162 L166 140 L182 154 L198 136 L216 162 Z" fill="#0A84FF" fill-opacity="0.72"/>'
        )

    live_pill = (
        '<rect x="20" y="20" width="52" height="24" rx="12" fill="#FFFFFF" fill-opacity="0.9"/>'
        '<text x="46" y="36" text-anchor="middle" font-family="-apple-system,BlinkMacSystemFont,sans-serif" '
        'font-size="11" font-weight="700" fill="#0071E3">LIVE</text>'
        if is_live
        else ""
    )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 360 280" width="360" height="280">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="{grad_a}"/>
      <stop offset="100%" stop-color="{grad_b}"/>
    </linearGradient>
  </defs>
  <rect width="360" height="280" fill="url(#bg)"/>
  {live_pill}
  <rect x="284" y="20" width="56" height="24" rx="12" fill="{accent}" fill-opacity="0.14"/>
  <text x="312" y="36" text-anchor="middle" font-family="-apple-system,BlinkMacSystemFont,sans-serif" font-size="11" font-weight="700" fill="{accent}">{safe_badge}</text>
  {icon_svg}
  <text x="180" y="222" text-anchor="middle" font-family="-apple-system,BlinkMacSystemFont,PingFang HK,sans-serif" font-size="13" font-weight="600" fill="#334155">{safe_name}</text>
</svg>"""
    return svg.encode("utf-8")


class ThumbService:
    """
    4-Tier Thumbnail Provider:
      Tier 1: iCloud official thumbnail (resJPEGThumbRes / resJPEGMedRes) via batched CloudKit lookup
      Tier 2: Local thumbnail tool (vipsthumbnail / heif-thumbnailer / ffmpeg / sips) or built-in JPEG EXIF preview
      Tier 3: Browser-native passthrough (JPEG / PNG / WebP / GIF)
      Tier 4: Crisp Nordic-Daylight SVG placeholder card
    """

    def __init__(
        self,
        *,
        var_dir: Path,
        db: LedgerDB,
        cloudkit: "ICloudCloudKitClient",
        on_need_index_refresh: Optional[Callable[[], None]] = None,
        max_cache_bytes: int = MAX_THUMB_CACHE_BYTES,
        allow_external_tools: bool = True,
    ) -> None:
        self.cache_dir = Path(var_dir) / "thumb_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self.cloudkit = cloudkit
        self.on_need_index_refresh = on_need_index_refresh
        self.max_cache_bytes = max(4 * 1024 * 1024, int(max_cache_bytes))
        self.allow_external_tools = allow_external_tools

        # Limit concurrent thumbnail generation to 2 workers so NAS CPU stays cool
        self._gen_sem = threading.Semaphore(2)
        self._url_lock = threading.Lock()
        self._batch_lookup_lock = threading.Lock()
        # key: f"{scope}:{zone_name}:{cpl_master_id}" -> (expires_epoch, {"sm": url, "lg": url})
        self._signed_url_cache: Dict[str, Tuple[float, Dict[str, Optional[str]]]] = {}
        self._writes_since_prune = 0
        self._prune_lock = threading.Lock()
        self._purge_legacy_v1_cache()

    def _purge_legacy_v1_cache(self) -> None:
        """Remove pre-v0.4.1 unprefixed cache files that could contain single-tile ffmpeg HEIC renders."""
        try:
            with os.scandir(str(self.cache_dir)) as it:
                for ent in it:
                    if (
                        not ent.name.startswith(".")
                        and ent.name.endswith(".jpg")
                        and not ent.name.startswith(THUMB_CACHE_PREFIX)
                        and not ent.name.startswith("lru_test_")
                    ):
                        try:
                            Path(ent.path).unlink()
                        except OSError:
                            pass
        except OSError:
            pass

    def cache_stats(self) -> Dict[str, Any]:
        files_count = 0
        total_bytes = 0
        try:
            with os.scandir(str(self.cache_dir)) as it:
                for ent in it:
                    if ent.name.startswith(".") or not ent.name.endswith(".jpg"):
                        continue
                    try:
                        st = ent.stat()
                        files_count += 1
                        total_bytes += st.st_size
                    except OSError:
                        continue
        except OSError:
            pass
        return {
            "files_count": files_count,
            "total_bytes": total_bytes,
            "total_mb": round(total_bytes / (1024 * 1024), 2),
            "limit_bytes": self.max_cache_bytes,
            "limit_mb": round(self.max_cache_bytes / (1024 * 1024), 0),
        }

    def prune_cache_if_needed(self, force: bool = False) -> int:
        with self._prune_lock:
            self._writes_since_prune += 1
            if not force and self._writes_since_prune != 1 and self._writes_since_prune < 25:
                return 0
            if self._writes_since_prune >= 25 or force:
                self._writes_since_prune = 1

            entries: List[Tuple[float, int, Path]] = []
            total = 0
            try:
                with os.scandir(str(self.cache_dir)) as it:
                    for ent in it:
                        if ent.name.startswith(".") or not ent.name.endswith(".jpg"):
                            continue
                        try:
                            st = ent.stat()
                            total += st.st_size
                            entries.append((st.st_mtime, st.st_size, Path(ent.path)))
                        except OSError:
                            continue
            except OSError:
                return 0

            if total <= self.max_cache_bytes:
                return 0

            # Evict oldest-touched thumbnails until we drop to 85% of max_cache_bytes
            target = int(self.max_cache_bytes * 0.85)
            entries.sort(key=lambda x: x[0])
            removed = 0
            for _mtime, sz, p in entries:
                if total <= target:
                    break
                try:
                    p.unlink()
                    total -= sz
                    removed += 1
                except OSError:
                    continue
            return removed

    def _save_to_cache(self, cache_path: Path, data: bytes) -> None:
        if not data:
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_dir / f".{cache_path.name}.{secrets.token_hex(4)}.tmp"
        try:
            tmp.write_bytes(data)
            os.replace(str(tmp), str(cache_path))
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return
        self.prune_cache_if_needed()

    def _read_from_cache(self, cache_path: Path, cache_key: str) -> Optional[ThumbResult]:
        if not cache_path.is_file():
            return None
        try:
            st = cache_path.stat()
            data = cache_path.read_bytes()
            now = time.time()
            # Refresh mtime at most once per hour for low-wear LRU tracking on NAS disks
            if now - st.st_mtime > 3600:
                try:
                    os.utime(str(cache_path), (now, now))
                except OSError:
                    pass
            return ThumbResult(
                body=data,
                content_type="image/jpeg",
                etag=f'"{cache_key}"',
                cache_max_age=86400,
                tier="cache",
            )
        except OSError:
            return None

    def get_thumbnail(
        self,
        *,
        asset_id: Optional[int] = None,
        del_id: Optional[int] = None,
        size: str = "sm",
    ) -> Optional[ThumbResult]:
        norm_size = "lg" if size == "lg" else "sm"
        meta = self._resolve_target_metadata(asset_id=asset_id, del_id=del_id)
        if meta is None:
            return None

        sha_token = (meta["sha256"] or hashlib.sha1(meta["identity"].encode("utf-8")).hexdigest())[:24]
        cache_key = f"{THUMB_CACHE_PREFIX}{sha_token}_{norm_size}"
        cache_path = self.cache_dir / f"{cache_key}.jpg"

        hit = self._read_from_cache(cache_path, cache_key)
        if hit is not None:
            return hit

        with self._gen_sem:
            # Double-check cache after acquiring generation semaphore
            hit = self._read_from_cache(cache_path, cache_key)
            if hit is not None:
                return hit

            # Tier 1: iCloud Official Thumbnail via batched CloudKit CPLMaster lookup
            ck_bytes = self._try_tier1_icloud_thumb(meta, norm_size)
            if ck_bytes:
                self._save_to_cache(cache_path, ck_bytes)
                return ThumbResult(
                    body=ck_bytes,
                    content_type="image/jpeg",
                    etag=f'"{cache_key}"',
                    cache_max_age=86400,
                    tier="tier1_icloud",
                )

            local_file = meta["local_file"]

            # Tier 2: Built-in EXIF preview (for sm JPEG) or local system thumbnail tool
            if local_file is not None:
                t2_bytes = self._try_tier2_local_transcode(local_file, meta["ext"], norm_size)
                if t2_bytes:
                    self._save_to_cache(cache_path, t2_bytes)
                    return ThumbResult(
                        body=t2_bytes,
                        content_type="image/jpeg",
                        etag=f'"{cache_key}"',
                        cache_max_age=86400,
                        tier="tier2_local_tool",
                    )

            # Tier 3: Browser-native image passthrough (JPEG / PNG / WebP / GIF)
            if local_file is not None and meta["ext"] in BROWSER_NATIVE_IMAGE_MIMES:
                try:
                    st = local_file.stat()
                    if 0 < st.st_size <= MAX_PASSTHROUGH_BYTES:
                        raw_bytes = local_file.read_bytes()
                        return ThumbResult(
                            body=raw_bytes,
                            content_type=BROWSER_NATIVE_IMAGE_MIMES[meta["ext"]],
                            etag=f'"{cache_key}_raw"',
                            cache_max_age=86400,
                            tier="tier3_native",
                        )
                except OSError:
                    pass

        # Tier 4: Crisp Nordic-Daylight SVG placeholder card (short TTL so later indexing upgrades it)
        svg_bytes = render_placeholder_svg(
            filename=meta["filename"],
            ext=meta["ext"],
            media_kind=meta["media_kind"],
            is_live=meta["is_live"],
        )
        svg_etag = hashlib.sha1(svg_bytes).hexdigest()[:16]
        return ThumbResult(
            body=svg_bytes,
            content_type="image/svg+xml; charset=utf-8",
            etag=f'"ph_{svg_etag}"',
            cache_max_age=45,
            tier="tier4_placeholder",
        )

    def _resolve_target_metadata(
        self, *, asset_id: Optional[int], del_id: Optional[int]
    ) -> Optional[Dict[str, Any]]:
        if del_id is not None:
            drow = self.db.get_icloud_delete_item(int(del_id))
            if not drow:
                return None
            arow = self.db.get_asset_by_id(int(drow["asset_id"])) if drow.get("asset_id") else None
            filename = str(drow["filename"])
            ext = Path(filename).suffix.lower()
            local_file: Optional[Path] = None
            for cand_str in (drow.get("quarantine_path"), drow.get("abs_path")):
                if cand_str and Path(cand_str).is_file():
                    local_file = Path(cand_str)
                    break
            return {
                "identity": f"del:{del_id}",
                "asset_id": int(drow["asset_id"]) if drow.get("asset_id") else None,
                "del_id": int(del_id),
                "filename": filename,
                "ext": ext,
                "file_size": int(drow.get("file_size") or 0),
                "mtime_ns": int(drow.get("mtime_ns") or 0),
                "sha256": str(drow.get("sha256") or ""),
                "media_kind": (arow or {}).get("media_kind")
                or ("video" if ext in (".mov", ".mp4", ".m4v") else "photo"),
                "is_live": bool(drow.get("companion_filename"))
                or ((arow or {}).get("live_role") in ("primary_photo", "live_video")),
                "cpl_asset_id": drow.get("cpl_asset_id") or (arow or {}).get("icloud_local_id"),
                "cpl_master_id": drow.get("cpl_master_id") or (arow or {}).get("icloud_master_id"),
                "zone_name": str(drow.get("icloud_zone_name") or "PrimarySync"),
                "is_icloud_candidate": True,
                "local_file": local_file,
            }

        if asset_id is not None:
            arow = self.db.get_asset_by_id(int(asset_id))
            if not arow:
                return None
            # If this is a Live Photo companion .MOV, prefer its paired primary photo for a sharp still thumb
            if arow.get("live_role") == "live_video" and arow.get("live_group_id"):
                with self.db.read_conn() as conn:
                    paired = conn.execute(
                        """
                        SELECT * FROM media_assets
                        WHERE live_group_id = ? AND live_role = 'primary_photo'
                        LIMIT 1
                        """,
                        (arow["live_group_id"],),
                    ).fetchone()
                if paired:
                    arow = dict(paired)

            filename = str(arow["filename"])
            ext = str(arow.get("ext") or Path(filename).suffix).lower()
            local_file = Path(arow["abs_path"]) if arow.get("abs_path") and Path(arow["abs_path"]).is_file() else None
            if local_file is None:
                # Check if currently quarantined in icloud_delete_queue
                pdel = self.db.get_pending_delete_by_path(str(arow.get("abs_path") or ""))
                if pdel and pdel.get("quarantine_path") and Path(pdel["quarantine_path"]).is_file():
                    local_file = Path(pdel["quarantine_path"])
            if local_file is None and arow.get("root_dir"):
                # During circuit-breaker lock (before quarantine staging), check intact Albums/ hardlinks
                albums_dir = Path(str(arow["root_dir"])) / "Albums"
                if albums_dir.is_dir():
                    exp_sz = int(arow.get("file_size") or 0)
                    stem = Path(filename).stem
                    suf = Path(filename).suffix
                    try:
                        for sub in albums_dir.iterdir():
                            if not sub.is_dir():
                                continue
                            cand = sub / filename
                            if cand.is_file() and (not exp_sz or cand.stat().st_size == exp_sz):
                                local_file = cand
                                break
                            for col_cand in sub.glob(f"{stem}_*{suf}"):
                                if col_cand.is_file() and (not exp_sz or col_cand.stat().st_size == exp_sz):
                                    local_file = col_cand
                                    break
                            if local_file is not None:
                                break
                    except OSError:
                        pass

            is_ic = (
                arow.get("origin_source") == "icloud"
                or arow.get("icloud_status") in ("synced", "pending_delete_approval", "deleted_icloud")
                or bool(arow.get("icloud_master_id") or arow.get("icloud_local_id"))
            )
            return {
                "identity": f"asset:{arow['id']}",
                "asset_id": int(arow["id"]),
                "del_id": None,
                "filename": filename,
                "ext": ext,
                "file_size": int(arow.get("file_size") or 0),
                "mtime_ns": int(arow.get("mtime_ns") or 0),
                "sha256": str(arow.get("sha256") or ""),
                "media_kind": str(arow.get("media_kind") or "photo"),
                "is_live": arow.get("live_role") in ("primary_photo", "live_video"),
                "cpl_asset_id": arow.get("icloud_local_id"),
                "cpl_master_id": arow.get("icloud_master_id"),
                "zone_name": str(arow.get("icloud_zone_name") or "PrimarySync"),
                "is_icloud_candidate": is_ic,
                "local_file": local_file,
            }

        return None

    def _try_tier1_icloud_thumb(self, meta: Dict[str, Any], norm_size: str) -> Optional[bytes]:
        if not meta.get("is_icloud_candidate") or not self.cloudkit.is_ready():
            return None

        # If local file is already a browser-native JPEG/PNG and user requested full Lightbox (lg),
        # local file is higher resolution & zero network latency -> let Tier 2/3 serve lg locally!
        if (
            norm_size == "lg"
            and meta.get("local_file") is not None
            and meta.get("ext") in BROWSER_NATIVE_IMAGE_MIMES
        ):
            return None

        master_id = meta.get("cpl_master_id")
        asset_id_ck = meta.get("cpl_asset_id")
        zone_name = str(meta.get("zone_name") or "PrimarySync")
        scope = "private"

        if master_id and zone_name != "PrimarySync":
            sinfo = self.db.resolve_cloudkit_master_for_local_item(
                filename=meta["filename"],
                known_master_id=str(master_id),
                known_asset_id=asset_id_ck,
                zone_name=zone_name,
            )
            if sinfo and sinfo.get("scope"):
                scope = str(sinfo["scope"])
        elif not master_id:
            resolved = self.db.resolve_cloudkit_master_for_local_item(
                filename=meta["filename"],
                file_size=meta["file_size"],
                mtime_ns=meta["mtime_ns"],
                known_asset_id=asset_id_ck,
                zone_name=zone_name,
            )
            if resolved and resolved.get("cpl_master_id"):
                master_id = str(resolved["cpl_master_id"])
                asset_id_ck = resolved.get("cpl_asset_id") or asset_id_ck
                zone_name = str(resolved.get("zone_name") or zone_name)
                scope = str(resolved.get("scope") or "private")
                if meta.get("asset_id") and asset_id_ck:
                    try:
                        self.db.cache_asset_cloudkit_ids(
                            int(meta["asset_id"]),
                            str(asset_id_ck),
                            cpl_master_id=master_id,
                            zone_name=zone_name,
                        )
                    except Exception:
                        pass
            else:
                # Trigger non-blocking background index build if index is still empty
                if self.on_need_index_refresh is not None:
                    self.on_need_index_refresh()
                return None

        urls = self._get_or_batch_fetch_master_urls(str(master_id), zone_name=zone_name, scope=scope)
        if not urls:
            return None
        dl_url = urls.get(norm_size) or urls.get("sm") or urls.get("lg")
        if not dl_url:
            return None
        return self.cloudkit.download_binary_bytes(dl_url)

    def _get_or_batch_fetch_master_urls(
        self, master_id: str, *, zone_name: str, scope: str = "private"
    ) -> Optional[Dict[str, Optional[str]]]:
        ckey = f"{scope}:{zone_name}:{master_id}"
        now = time.time()
        with self._url_lock:
            cached = self._signed_url_cache.get(ckey)
            if cached and now < cached[0]:
                return cached[1]

        with self._batch_lookup_lock:
            now = time.time()
            with self._url_lock:
                cached = self._signed_url_cache.get(ckey)
                if cached and now < cached[0]:
                    return cached[1]

            # Batch-collect up to 45 sibling master IDs from recent_assets & pending delete queue
            batch_ids: List[str] = [master_id]
            try:
                with self.db.read_conn() as conn:
                    rows = conn.execute(
                        """
                        SELECT icloud_master_id FROM media_assets
                        WHERE icloud_master_id IS NOT NULL
                          AND icloud_zone_name = ?
                          AND is_missing = 0
                        ORDER BY updated_at DESC, id DESC
                        LIMIT 35
                        """,
                        (zone_name,),
                    ).fetchall()
                    del_rows = conn.execute(
                        """
                        SELECT cpl_master_id FROM icloud_delete_queue
                        WHERE cpl_master_id IS NOT NULL
                          AND icloud_zone_name = ?
                        ORDER BY del_id DESC
                        LIMIT 25
                        """,
                        (zone_name,),
                    ).fetchall()
                for r in list(rows) + list(del_rows):
                    mid = str(r[0] or "")
                    if mid and mid not in batch_ids:
                        pk = f"{scope}:{zone_name}:{mid}"
                        with self._url_lock:
                            still_valid = pk in self._signed_url_cache and now < self._signed_url_cache[pk][0]
                        if not still_valid:
                            batch_ids.append(mid)
                        if len(batch_ids) >= 48:
                            break
            except Exception:
                pass

            try:
                fetched = self.cloudkit.lookup_master_thumb_urls(
                    batch_ids, zone_name=zone_name, scope=scope
                )
            except Exception as exc:
                logger.debug("CloudKit master thumb batch lookup failed: %s", exc)
                return None

            exp = time.time() + SIGNED_URL_TTL_SEC
            neg_exp = time.time() + 120.0
            with self._url_lock:
                for mid in batch_ids:
                    if mid not in fetched:
                        self._signed_url_cache[f"{scope}:{zone_name}:{mid}"] = (neg_exp, {})
                for mid, url_map in fetched.items():
                    self._signed_url_cache[f"{scope}:{zone_name}:{mid}"] = (exp, url_map)
                return self._signed_url_cache.get(ckey, (0.0, None))[1]

    def _try_tier2_local_transcode(
        self, local_file: Path, ext: str, norm_size: str
    ) -> Optional[bytes]:
        # 2A) Built-in zero-dependency EXIF embedded JPEG thumbnail for small JPEG cards
        if norm_size == "sm" and ext in (".jpg", ".jpeg"):
            exif_thumb = extract_jpeg_exif_thumbnail(local_file)
            if exif_thumb:
                return exif_thumb

        if not self.allow_external_tools:
            return None

        tools = detect_available_thumb_tools()
        if not tools:
            return None

        max_px = 1440 if norm_size == "lg" else 360
        tmp_out = self.cache_dir / f".transcode_{secrets.token_hex(6)}.jpg"
        is_video = ext in (".mov", ".mp4", ".m4v", ".avi", ".mkv")

        cmds: List[List[str]] = []
        if not is_video and "vipsthumbnail" in tools:
            cmds.append(
                [
                    str(tools["vipsthumbnail"]),
                    "--rotate",
                    str(local_file),
                    "-s",
                    str(max_px),
                    "-o",
                    f"{tmp_out}[Q=82]",
                ]
            )
        if ext in (".heic", ".heif") and "heif-thumbnailer" in tools:
            cmds.append([str(tools["heif-thumbnailer"]), "-s", str(max_px), str(local_file), str(tmp_out)])
        # Never run ffmpeg on .heic/.heif: older Debian/fnOS ffmpeg (5.x) decodes only a single
        # 512x512 tile on iPhone grid HEIC photos instead of stitching the full frame!
        if is_video and "ffmpeg" in tools:
            ff_cmd = [
                str(tools["ffmpeg"]),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                "0.1",
                "-i",
                str(local_file),
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_px},iw)':-2",
                "-q:v",
                "4",
                str(tmp_out),
            ]
            cmds.append(ff_cmd)
        if not is_video and "sips" in tools:
            cmds.append(
                [
                    str(tools["sips"]),
                    "-s",
                    "format",
                    "jpeg",
                    "-s",
                    "formatOptions",
                    "80",
                    "-Z",
                    str(max_px),
                    str(local_file),
                    "--out",
                    str(tmp_out),
                ]
            )

        try:
            for cmd in cmds:
                try:
                    res = subprocess.run(
                        cmd,
                        capture_output=True,
                        timeout=12.0,
                    )
                    if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 128:
                        data = tmp_out.read_bytes()
                        if data[:2] == b"\xff\xd8":
                            return data
                except (OSError, subprocess.SubprocessError):
                    continue
                finally:
                    try:
                        if tmp_out.exists():
                            tmp_out.unlink()
                    except OSError:
                        pass
        finally:
            try:
                if tmp_out.exists():
                    tmp_out.unlink()
            except OSError:
                pass
        return None
