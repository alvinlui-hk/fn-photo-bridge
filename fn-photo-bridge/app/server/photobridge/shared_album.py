"""Apple iCloud Legacy Shared Albums (Public Website sharedstreams API) downloader.

Requires ZERO Apple ID password and ZERO 2FA — tracks public website links like:
https://www.icloud.com/sharedalbum/#B0z5qXGF1...
"""

from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .db import LedgerDB
from .media import VIDEO_EXTS, atomic_write_stream, sanitize_filename

BASE62_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
TOKEN_RE = re.compile(r"^[A-Za-z0-9]{6,64}$")
# Apple partition redirect target must stay inside Apple's sharedstreams domains (no SSRF via 330).
MME_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+\.icloud\.com(\.cn)?$")
MAX_330_REDIRECTS = 3
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER_SEC = 10.0

SHAREDSTREAMS_HEADERS = {
    "Origin": "https://www.icloud.com",
    "Referer": "https://www.icloud.com/sharedalbum/",
    "Content-Type": "text/plain;charset=UTF-8",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.8",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}


class SharedAlbumError(RuntimeError):
    """Raised when an iCloud Shared Album token or sharedstreams API request fails."""


def extract_shared_album_token(url_or_token: str) -> Tuple[str, str]:
    """Parse an iCloud Shared Album URL or raw token into (clean_token, canonical_url)."""
    raw = (url_or_token or "").strip()
    if not raw:
        raise SharedAlbumError("請輸入 iCloud 共享相簿「公開網站」連結（例如 https://www.icloud.com/sharedalbum/#...）。")

    if "#" in raw:
        frag = raw.split("#", 1)[1].strip()
    elif "/sharedstreams/" in raw:
        parts = [p for p in urllib.parse.urlparse(raw).path.split("/") if p]
        frag = parts[0] if parts else raw
    else:
        frag = raw.strip("/")

    # Strip single-photo suffix ';GUID' or query params if user copied a photo view URL
    frag = frag.split(";", 1)[0].split("?", 1)[0].split("/", 1)[0].strip()

    if not TOKEN_RE.match(frag):
        raise SharedAlbumError(f"共享相簿連結格式無效（找不到合法 Token）：{url_or_token}")

    return frag, f"https://www.icloud.com/sharedalbum/#{frag}"


def _base62_to_int(s: str) -> int:
    val = 0
    for ch in s:
        idx = BASE62_CHARS.find(ch)
        if idx < 0:
            raise SharedAlbumError(f"非法 Base62 字元：{ch}")
        val = val * 62 + idx
    return val


def compute_sharedstreams_host(token: str) -> str:
    """Compute initial Apple pXX-sharedstreams.icloud.com partition host from album token."""
    part = _base62_to_int(token[1]) if token[0] == "A" else _base62_to_int(token[1:3])
    return f"p{part:02d}-sharedstreams.icloud.com"


def _safe_album_folder(label: str, fallback: str) -> str:
    cleaned = (label or "").strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return sanitize_filename(cleaned, fallback_ext="").strip().rstrip(".").strip() or fallback


def select_best_derivative(
    photo: Dict[str, Any], asset_urls: Dict[str, str]
) -> Optional[Tuple[str, str]]:
    """
    Choose (checksum, download_url) for the highest quality derivative of a Shared Album item.
    For videos (mediaAssetType == 'video'), prefers video file URLs (.mp4/.mov/.m4v) over poster JPEGs.
    """
    derivs = photo.get("derivatives") or {}
    if not isinstance(derivs, dict) or not derivs:
        return None

    is_video = str(photo.get("mediaAssetType") or "").lower() == "video"
    candidates: List[Tuple[int, int, int, str, str]] = []

    for d in derivs.values():
        if not isinstance(d, dict):
            continue
        checksum = str(d.get("checksum") or "")
        if not checksum or checksum not in asset_urls:
            continue
        url = asset_urls[checksum]
        path_ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
        is_video_ext = 1 if path_ext in VIDEO_EXTS else 0
        pixels = int(d.get("width", 0) or 0) * int(d.get("height", 0) or 0)
        fsize = int(d.get("fileSize", 0) or 0)

        if is_video:
            # Prefer actual video file over poster JPEG, then largest file size / resolution
            candidates.append((is_video_ext, fsize, pixels, checksum, url))
        else:
            candidates.append((1 - is_video_ext, pixels, fsize, checksum, url))

    if not candidates:
        return None
    candidates.sort(reverse=True)
    best = candidates[0]
    return best[3], best[4]


class SharedAlbumDownloader:
    """Polls and downloads new media from public iCloud Shared Album links without 2FA."""

    def __init__(
        self,
        db: LedgerDB,
        endpoint_override: Optional[str] = None,
    ) -> None:
        self.db = db
        # endpoint_override allows local HTTP mock server testing (e.g. "http://127.0.0.1:9999")
        env_override = (os.environ.get("PB_SHARED_ALBUM_BASE_URL") or "").strip() or None
        self.endpoint_override = endpoint_override or env_override
        self._ssl_ctx = ssl.create_default_context()
        self._sleep = time.sleep  # injectable for tests
        if os.environ.get("PB_FAST_RETRY") == "1":
            self._sleep = lambda _s: None

    def _post_json_raw(
        self, scheme: str, host: str, port: Optional[int], path: str, payload: Dict[str, Any]
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        """POST JSON with one polite retry on 429/5xx (honouring Retry-After, capped)."""
        attempt = 0
        while True:
            status, hdrs, parsed = self._post_json_once(scheme, host, port, path, payload)
            if status not in RETRYABLE_STATUS or attempt >= 1:
                return status, hdrs, parsed
            attempt += 1
            try:
                wait = float(hdrs.get("retry-after") or 2.0)
            except ValueError:
                wait = 2.0
            self._sleep(max(0.0, min(wait, MAX_RETRY_AFTER_SEC)))

    def _post_json_once(
        self, scheme: str, host: str, port: Optional[int], path: str, payload: Dict[str, Any]
    ) -> Tuple[int, Dict[str, str], Dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8")
        if scheme == "http":
            conn: http.client.HTTPConnection = http.client.HTTPConnection(
                host, port or 80, timeout=30
            )
        else:
            conn = http.client.HTTPSConnection(
                host, port or 443, timeout=30, context=self._ssl_ctx
            )
        try:
            conn.request("POST", path, body=body, headers=SHAREDSTREAMS_HEADERS)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace").strip()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            try:
                parsed = json.loads(raw) if raw.startswith("{") else {}
            except ValueError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            return resp.status, hdrs, parsed
        except (OSError, http.client.HTTPException) as exc:
            raise SharedAlbumError(f"連線 Apple 共享相簿伺服器失敗 ({host}): {exc}") from exc
        finally:
            conn.close()

    def fetch_webstream(self, token: str) -> Tuple[str, Optional[int], str, Dict[str, Any]]:
        """
        Fetch /webstream while handling Apple's HTTP 330 X-Apple-MMe-Host partition redirect.
        Returns (scheme, port, active_host, webstream_json).
        """
        if self.endpoint_override:
            u = urllib.parse.urlparse(self.endpoint_override)
            scheme = u.scheme or "http"
            host = u.hostname or "127.0.0.1"
            port = u.port
        else:
            scheme = "https"
            host = compute_sharedstreams_host(token)
            port = None

        base_path = f"/{token}/sharedstreams/webstream"
        status, hdrs, data = self._post_json_raw(
            scheme, host, port, base_path, {"streamCtag": None}
        )

        redirects = 0
        while status == 330:
            redirects += 1
            if redirects > MAX_330_REDIRECTS:
                raise SharedAlbumError("Apple 共享相簿分區跳轉次數過多 (HTTP 330 loop)。")
            redirect_host = (
                str(data.get("X-Apple-MMe-Host") or "")
                or hdrs.get("x-apple-mme-host")
                or ""
            ).strip()
            if not redirect_host:
                raise SharedAlbumError("Apple 回傳 HTTP 330 分區跳轉但缺少 X-Apple-MMe-Host。")
            if ":" in redirect_host:
                r_host, r_port_s = redirect_host.rsplit(":", 1)
                if not r_port_s.isdigit():
                    raise SharedAlbumError(f"Apple 回傳無效分區主機：{redirect_host}")
                host = r_host
                port = int(r_port_s)
            else:
                host = redirect_host
            if not self.endpoint_override and not MME_HOST_RE.match(host):
                raise SharedAlbumError(f"拒絕跳轉至非 Apple 網域：{host}")
            status, hdrs, data = self._post_json_raw(
                scheme, host, port, base_path, {"streamCtag": None}
            )

        if status == 429 or status == 503:
            raise SharedAlbumError(
                f"Apple 共享相簿伺服器暫時限流 (HTTP {status})，稍後自動重試。"
            )
        if status < 200 or status >= 300:
            raise SharedAlbumError(
                f"讀取共享相簿失敗 (HTTP {status})，請確認已喺 iPhone 開啟該共享相簿嘅「公開網站」開關。"
            )
        return scheme, port, host, data

    def fetch_asset_urls(
        self, scheme: str, host: str, port: Optional[int], token: str, photo_guids: List[str]
    ) -> Dict[str, str]:
        urls: Dict[str, str] = {}
        path = f"/{token}/sharedstreams/webasseturls"
        for i in range(0, len(photo_guids), 25):
            chunk = photo_guids[i : i + 25]
            status, _, data = self._post_json_raw(
                scheme, host, port, path, {"photoGuids": chunk}
            )
            if status < 200 or status >= 300:
                raise SharedAlbumError(f"取得共享相簿圖片下載網址失敗 (HTTP {status})")
            items = data.get("items") or {}
            if not isinstance(items, dict):
                continue
            for checksum, info in items.items():
                if not isinstance(info, dict):
                    continue
                loc = (info.get("url_location") or "").strip()
                upath = (info.get("url_path") or "").strip()
                if loc and upath:
                    dl_scheme = info.get("scheme") or scheme
                    urls[checksum] = f"{dl_scheme}://{loc}{upath}"
        return urls

    def sync_stream(self, stream_row: Dict[str, Any], shared_albums_root: Path) -> Dict[str, Any]:
        """Sync one subscribed Shared Album stream into <shared_albums_root>/<album_folder>/."""
        token = stream_row["token"]
        scheme, port, host, ws = self.fetch_webstream(token)
        stream_name = (ws.get("streamName") or "").strip() or f"SharedAlbum_{token[:8]}"
        folder_label = (stream_row.get("custom_label") or "").strip() or stream_name
        # Deterministic: sanitize_filename() would return a *random* name for "." / "..",
        # creating a new folder on every poll.
        safe_folder = _safe_album_folder(folder_label, f"SharedAlbum_{token[:8]}")
        dest_dir = shared_albums_root / safe_folder
        dest_dir.mkdir(parents=True, exist_ok=True)

        photos: List[Dict[str, Any]] = ws.get("photos") or []
        if not isinstance(photos, list):
            photos = []
        known_guids = self.db.get_downloaded_shared_album_guids(token)

        pending_photos: List[Dict[str, Any]] = []
        for p in photos:
            if not isinstance(p, dict):
                continue
            guid = str(p.get("photoGuid") or "")
            if not guid:
                continue
            existing_path = known_guids.get(guid)
            if existing_path and Path(existing_path).is_file():
                continue
            pending_photos.append(p)

        downloaded = 0
        item_errors: List[str] = []
        if pending_photos:
            guids_to_resolve = [str(p["photoGuid"]) for p in pending_photos]
            asset_urls = self.fetch_asset_urls(scheme, host, port, token, guids_to_resolve)

            for p in pending_photos:
                guid = str(p["photoGuid"])
                picked = select_best_derivative(p, asset_urls)
                if not picked:
                    continue
                checksum, dl_url = picked
                url_path = urllib.parse.unquote(urllib.parse.urlparse(dl_url).path)
                orig_name = os.path.basename(url_path) or f"{guid[:12]}.JPG"
                # Prefix short photoGuid segment if generic name could collide
                stem, ext = os.path.splitext(orig_name)
                if not ext:
                    ext = ".MP4" if str(p.get("mediaAssetType") or "").lower() == "video" else ".JPG"
                out_name = f"{stem}_{guid[:8]}{ext}"

                req = urllib.request.Request(
                    dl_url, headers={"User-Agent": SHAREDSTREAMS_HEADERS["User-Agent"]}
                )
                ctx = self._ssl_ctx if dl_url.startswith("https://") else None
                # One bad/expired asset URL must not abort the whole stream (and lose the
                # progress bookkeeping below); record it and continue with the rest.
                try:
                    with urllib.request.urlopen(req, timeout=180, context=ctx) as resp:
                        final_path, _, _ = atomic_write_stream(
                            resp,
                            dest_dir,
                            out_name,
                            captured_rfc3339=p.get("dateCreated"),
                        )
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    reason = exc.code if isinstance(exc, urllib.error.HTTPError) else exc
                    item_errors.append(f"{out_name}: {reason}")
                    if isinstance(exc, urllib.error.HTTPError) and exc.code in (429, 503):
                        break  # Apple is throttling: stop hammering, retry next cycle
                    continue
                self.db.record_shared_album_asset(
                    stream_token=token,
                    photo_guid=guid,
                    checksum=checksum,
                    local_path=str(final_path),
                )
                downloaded += 1

        total_recorded = len(self.db.get_downloaded_shared_album_guids(token))
        last_error: Optional[str] = None
        if item_errors:
            last_error = f"{len(item_errors)} 個檔案下載失敗（下次巡檢自動重試）：" + "; ".join(item_errors[:3])
        self.db.update_shared_album_stream_sync(
            token=token,
            stream_name=stream_name,
            last_ctag=ws.get("streamCtag"),
            downloaded_count=total_recorded,
            last_error=last_error,
        )
        return {
            "token": token,
            "stream_name": stream_name,
            "total_in_stream": len(photos),
            "newly_downloaded": downloaded,
            "failed": len(item_errors),
            "errors": item_errors,
            "dest_dir": str(dest_dir),
        }

    def sync_all_enabled(self, shared_albums_root: Path) -> Dict[str, Any]:
        streams = [s for s in self.db.list_shared_album_streams() if s.get("enabled")]
        total_new = 0
        errors: List[str] = []
        for s in streams:
            try:
                res = self.sync_stream(s, shared_albums_root)
                total_new += int(res["newly_downloaded"])
                if res.get("errors"):
                    errors.append(
                        f"{s.get('custom_label') or s['token'][:8]}: {len(res['errors'])} 個檔案下載失敗"
                    )
            except Exception as exc:
                self.db.update_shared_album_stream_sync(
                    token=s["token"],
                    stream_name=s.get("stream_name"),
                    last_ctag=s.get("last_ctag"),
                    downloaded_count=int(s.get("downloaded_count", 0)),
                    last_error=str(exc),
                )
                errors.append(f"{s.get('custom_label') or s['token'][:8]}: {exc}")
        return {
            "streams_checked": len(streams),
            "newly_downloaded": total_new,
            "errors": errors,
        }
