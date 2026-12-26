"""Zero-dependency pure-Python iCloud Photos CloudKit & 4-Step Upload Bridge.

Reuses the existing 2FA LWPCookieJar + .session JSON created by icloudpd inside
TRIM_PKGVAR/icloud_cookies (no second password/2FA prompt and no third-party pip packages).

Capabilities:
1. Session validation (/setup/ws/1/validate) + automatic trust_token refresh (/accountLogin).
2. Modern 4-step iCloud Photos upload (createUploadUrl -> content POST -> putAsset),
   supporting new fnOS/Google Picker media AND coexisting modified photos (Option 2B).
3. Exact CPLAsset + CPLMaster matching (by known CPLAsset ID, or exact filename + byte size +
   capture timestamp + optional SHA-256 verification) and CloudKit soft-delete (isDeleted = 1),
   moving deleted items safely into iCloud 'Recently Deleted' (30-day recovery window).
4. One-click CloudKit original download restore when cancelling a local deletion.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.cookiejar
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import ConfigManager
from .media import atomic_write_stream, compute_sha256, parse_rfc3339_timestamp

logger = logging.getLogger("photobridge.icloud_cloudkit")

CLIENT_BUILD_NUMBER = "2534Project66"
CLIENT_MASTERING_NUMBER = "2534B22"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3.1 Safari/605.1.15"
)

UPLOADABLE_EXTS = {
    ".jpg", ".jpeg", ".heic", ".heif", ".png", ".gif", ".tif", ".tiff",
    ".webp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2",
    ".mov", ".mp4", ".m4v",
}

PHOTO_DESIRED_KEYS = [
    "filenameEnc",
    "itemType",
    "resOriginalFileType",
    "resOriginalFingerprint",
    "resOriginalRes",
    "resOriginalAltRes",
    "resJPEGFullRes",
    "resOriginalVidComplRes",
    "assetDate",
    "addedDate",
    "isDeleted",
    "isExpunged",
    "recordName",
    "recordType",
    "recordChangeTag",
    "masterRef",
]

# Lightweight metadata-only keys for fast album membership listing (no slow MMCS *Res downloadURL signing!)
ALBUM_MEMBER_DESIRED_KEYS = [
    "filenameEnc",
    "itemType",
    "resOriginalFileType",
    "resOriginalVidComplFileType",
    "assetDate",
    "addedDate",
    "isDeleted",
    "recordName",
    "recordType",
    "masterRef",
    "containerId",
    "itemId",
    "position",
]

# Lightweight keys for the deletion-matching asset index: filename/date/master only. The
# expensive *Res fields (signed MMCS download URLs + sizes) are fetched afterwards via
# records/lookup for the handful of filename candidates only.
INDEX_DESIRED_KEYS = [
    "filenameEnc",
    "itemType",
    "resOriginalFileType",
    "resOriginalFingerprint",
    "assetDate",
    "addedDate",
    "isDeleted",
    "recordName",
    "recordType",
    "masterRef",
]

THUMB_DESIRED_KEYS = [
    "resJPEGThumbRes",
    "resJPEGMedRes",
    "resJPEGFullRes",
    "resOriginalThumbRes",
]

# Safety cap on paging (prevents unbounded loops if Apple ignores startRank). Large enough
# that real libraries are never silently truncated (a truncated index could make a
# non-unique filename+size match look unique).
MAX_INDEX_ASSETS = 1_000_000
MAX_ALBUM_ASSETS = 200_000
LOOKUP_BATCH = 200

RETRYABLE_HTTP_STATUS = {429, 502, 503, 504}
REAUTH_HTTP_STATUS = {401, 421}

# icloudpd.paths.clean_filename: these chars are replaced by "_" in local filenames
ICLOUDPD_INVALID_FILENAME_CHARS = '<>:"/\\|?*\0'

APPLE_SMART_ALBUM_NAMES = {
    "all photos",
    "library",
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

SIZE_SUFFIX_RE = re.compile(r"^(.*)-(\d+)$")


class ICloudCloudKitError(RuntimeError):
    """Raised when an iCloud Setup, CloudKit, or PhotosUpload call fails."""


class ICloudCloudKitTransientError(ICloudCloudKitError):
    """Network-level failure (timeout / reset / DNS) that is safe to retry for idempotent calls."""


def icloudpd_cookie_slug(apple_id: str) -> str:
    """Match pyicloud_ipd's exact cookie/session filename slug rule."""
    return "".join(c for c in (apple_id or "").strip() if re.match(r"\w", c))


def icloudpd_clean_filename(filename: str) -> str:
    """Mirror icloudpd.paths.clean_filename (invalid filesystem chars -> '_')."""
    result = filename
    for ch in ICLOUDPD_INVALID_FILENAME_CHARS:
        result = result.replace(ch, "_")
    return result


def icloudpd_filename_variants(raw_filename: Optional[str]) -> List[str]:
    """
    Local filenames icloudpd may have produced for a CloudKit filenameEnc value:
    [default (clean + non-ASCII stripped), --keep-unicode-in-filenames (clean only)].
    """
    if not raw_filename:
        return []
    keep_unicode = icloudpd_clean_filename(raw_filename)
    default = keep_unicode.encode("utf-8").decode("ascii", "ignore")
    out: List[str] = []
    for v in (default, keep_unicode):
        if v and v not in out:
            out.append(v)
    return out


def _cloud_name_variants_lower(raw_filename: Optional[str]) -> List[str]:
    if not raw_filename:
        return []
    out: List[str] = []
    for v in [raw_filename] + icloudpd_filename_variants(raw_filename):
        low = v.lower()
        if low and low not in out:
            out.append(low)
    return out


def asset_date_local(asset_ms: Any) -> Optional[datetime]:
    """CloudKit assetDate (unix ms) -> aware datetime in the local timezone (icloudpd `created`)."""
    if isinstance(asset_ms, bool) or not isinstance(asset_ms, (int, float)):
        return None
    try:
        dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=asset_ms)
    except (OverflowError, ValueError):
        return None
    try:
        return dt_utc.astimezone()
    except (OverflowError, ValueError, OSError):
        return dt_utc


def format_icloudpd_date_dir(folder_structure: str, asset_ms: Any) -> str:
    """Reproduce icloudpd's `folder_structure.format(created_date)` local date directory."""
    if not folder_structure or folder_structure.strip().lower() == "none":
        return ""
    dt = asset_date_local(asset_ms)
    if dt is None:
        # icloudpd falls back to the Unix epoch when iCloud gave no usable assetDate
        dt = datetime.fromtimestamp(0)
    try:
        return folder_structure.format(dt)
    except (ValueError, IndexError, KeyError, AttributeError):
        try:
            return folder_structure.format(datetime.fromtimestamp(0))
        except (ValueError, IndexError, KeyError, AttributeError):
            return ""


def _short_repr(obj: Any, limit: int = 300) -> str:
    s = obj if isinstance(obj, str) else repr(obj)
    return s if len(s) <= limit else s[:limit] + "…"


def _master_ref_name(asset_rec: Dict[str, Any]) -> Optional[str]:
    ref = (((asset_rec.get("fields") or {}).get("masterRef") or {}).get("value") or {})
    name = ref.get("recordName") if isinstance(ref, dict) else None
    return str(name) if name else None


def decode_filename_enc(master_record: Dict[str, Any]) -> Optional[str]:
    """Decode CPLMaster.fields.filenameEnc (supports STRING and base64 ENCRYPTED_BYTES)."""
    return decode_encrypted_field(master_record, "filenameEnc")


def decode_encrypted_field(record: Dict[str, Any], field_name: str) -> Optional[str]:
    """Decode CloudKit STRING or base64 ENCRYPTED_BYTES text field (e.g. filenameEnc, albumNameEnc)."""
    fields = record.get("fields")
    if not isinstance(fields, dict):
        return None
    f_obj = fields.get(field_name)
    if not isinstance(f_obj, dict):
        return None
    val = f_obj.get("value")
    ftype = f_obj.get("type", "STRING")
    if not isinstance(val, str) or not val:
        return None
    if ftype == "STRING":
        return val
    try:
        return base64.b64decode(val).decode("utf-8")
    except Exception:
        return val


def local_timezone_info() -> Tuple[str, int]:
    """
    Return (IANA_timezone_id, js_timezone_offset_minutes).
    Apple's web uploader uses JS Date.getTimezoneOffset() sign convention: UTC - local (e.g. UTC+8 -> -480).
    """
    now = datetime.now().astimezone()
    offset = now.utcoffset()
    minutes = -int(offset.total_seconds() // 60) if offset is not None else 0
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env and "/" in tz_env:
        return tz_env, minutes
    try:
        localtime_link = Path("/etc/localtime")
        if localtime_link.is_symlink():
            target = str(localtime_link.resolve())
            if "zoneinfo/" in target:
                return target.split("zoneinfo/", 1)[1], minutes
    except OSError:
        pass
    if minutes == -480:
        return "Asia/Hong_Kong", minutes
    return str(now.tzname() or "UTC"), minutes


class ICloudCloudKitClient:
    """Direct fnOS -> iCloud Photos uploader, asset resolver, and soft-deleter."""

    # Base delay (seconds) for 429/5xx/network retry backoff (1x, 3x). Tests may set 0.
    retry_backoff_sec: float = 1.0

    def __init__(
        self,
        config_mgr: ConfigManager,
        *,
        setup_endpoint_override: Optional[str] = None,
        allow_http_upload: bool = False,
    ) -> None:
        self.config_mgr = config_mgr
        self.cookie_dir = config_mgr.var_dir / "icloud_cookies"
        self.sidecar_cookie_dir = config_mgr.var_dir / "cloudkit_cookie_cache"
        self.sidecar_cookie_dir.mkdir(parents=True, exist_ok=True)

        env_setup = (os.environ.get("PB_APPLE_SETUP_BASE_URL") or "").strip() or None
        if setup_endpoint_override is None and env_setup:
            setup_endpoint_override = env_setup
        if env_setup or os.environ.get("PB_APPLE_ALLOW_HTTP_UPLOAD") == "1":
            allow_http_upload = True
        if os.environ.get("PB_FAST_RETRY") == "1":
            self.retry_backoff_sec = 0.01

        self._setup_endpoint_override = setup_endpoint_override
        self._allow_http_upload = allow_http_upload

        self._lock = threading.RLock()
        self._opener: Optional[urllib.request.OpenerDirector] = None
        self._cookie_jar: Optional[http.cookiejar.LWPCookieJar] = None
        self._active_slug: str = ""
        self._source_cookie_mtime: float = 0.0
        self._client_id: str = ""
        self._dsid: str = ""
        self._home_endpoint: str = "https://www.icloud.com"
        self._setup_endpoint: str = setup_endpoint_override or "https://setup.icloud.com/setup/ws/1"
        self._ck_root: str = ""
        self._photos_upload_root: str = ""
        self._auth_valid_until: float = 0.0

        # Short-lived 120s CloudKit active asset index cache: zone_key -> (expires_ts, list[dict])
        self._zone_index_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        # Serialises full-library index builds so concurrent engine + HTTP-server callers
        # don't each page through the entire library at the same time.
        self._index_build_lock = threading.Lock()

    def invalidate_cache(self) -> None:
        with self._lock:
            self._zone_index_cache.clear()

    def _resolve_cookie_and_session_files(self) -> Tuple[str, Path, Path]:
        cfg = self.config_mgr.load()
        apple_id = (cfg.get("icloud_managed", {}).get("apple_id") or "").strip()
        if not apple_id:
            raise ICloudCloudKitError("尚未設定 Apple ID，請先喺「資料夾與 iCloud 拉取」填寫 Apple ID。")
        if not self.cookie_dir.is_dir():
            raise ICloudCloudKitError("搵唔到 iCloud Cookie 目錄，請先啟動託管 icloudpd 完成一次登入。")

        slug = icloudpd_cookie_slug(apple_id)
        candidates = [slug, icloudpd_cookie_slug(apple_id.lower())]
        cookie_path: Optional[Path] = None
        for cand in candidates:
            if cand and (self.cookie_dir / cand).is_file():
                cookie_path = self.cookie_dir / cand
                slug = cand
                break

        if cookie_path is None:
            # Fallback: pick newest non-hidden cookiejar file in cookie_dir
            jars = [
                p
                for p in self.cookie_dir.iterdir()
                if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".session")
            ]
            if not jars:
                raise ICloudCloudKitError("尚未搵到有效嘅 iCloud 2FA Cookie，請先完成一次 icloudpd 登入。")
            cookie_path = max(jars, key=lambda p: p.stat().st_mtime)
            slug = cookie_path.name

        session_path = self.cookie_dir / f"{slug}.session"
        return slug, cookie_path, session_path

    def is_ready(self) -> bool:
        try:
            self._resolve_cookie_and_session_files()
            return True
        except (ICloudCloudKitError, OSError):
            return False

    def _configured_apple_id(self) -> str:
        cfg = self.config_mgr.load()
        return str(cfg.get("icloud_managed", {}).get("apple_id") or "").strip()

    @staticmethod
    def _session_identity_matches(ds_info: Dict[str, Any], apple_id: str) -> Optional[bool]:
        """True/False if dsInfo exposes account identifiers, None if it can't be verified."""
        ids = set()
        for key in ("appleId", "primaryEmail", "appleIdAlias", "iCloudAppleIdAlias"):
            val = ds_info.get(key)
            if isinstance(val, str) and val.strip():
                ids.add(val.strip().lower())
        aliases = ds_info.get("appleIdAliases")
        if isinstance(aliases, list):
            ids.update(a.strip().lower() for a in aliases if isinstance(a, str) and a.strip())
        if not ids:
            return None
        return apple_id.strip().lower() in ids

    def _seed_sidecar_jar(self, src_cookie_path: Path, sidecar_jar_path: Path) -> None:
        """Atomically copy icloudpd's jar (read-only on the source; never a torn sidecar)."""
        tmp = sidecar_jar_path.with_name(f".{sidecar_jar_path.name}.{os.getpid()}.tmp")
        try:
            shutil.copy2(str(src_cookie_path), str(tmp))
            os.replace(str(tmp), str(sidecar_jar_path))
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _load_sidecar_jar(
        self, src_cookie_path: Path, sidecar_jar_path: Path
    ) -> http.cookiejar.LWPCookieJar:
        last_exc: Optional[BaseException] = None
        for attempt in range(3):
            if attempt > 0:
                # icloudpd may have been mid-write when we copied: re-seed and retry
                time.sleep(0.3 * attempt)
                try:
                    self._seed_sidecar_jar(src_cookie_path, sidecar_jar_path)
                except OSError as exc:
                    last_exc = exc
                    continue
            jar = http.cookiejar.LWPCookieJar(str(sidecar_jar_path))
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
                return jar
            except Exception as exc:  # LoadError / OSError
                last_exc = exc
        # Never echo the LoadError text: it can contain a raw cookie line (auth token).
        raise ICloudCloudKitError(
            f"讀取 iCloud Cookie 失敗 ({type(last_exc).__name__})，請重新登入一次 icloudpd。"
        )

    def ensure_authenticated(self, force: bool = False) -> None:
        with self._lock:
            slug, src_cookie_path, session_path = self._resolve_cookie_and_session_files()
            try:
                src_mtime = src_cookie_path.stat().st_mtime
            except OSError as exc:
                raise ICloudCloudKitError("iCloud Cookie 檔案暫時無法讀取，請稍後再試。") from exc
            now = time.time()

            if (
                not force
                and self._opener is not None
                and self._ck_root
                and self._active_slug == slug
                and src_mtime <= self._source_cookie_mtime
                and now < self._auth_valid_until
            ):
                return

            # Mark the session invalid until this refresh fully succeeds, so a failed
            # refresh never leaves a half-initialised opener looking "valid".
            self._auth_valid_until = 0.0

            apple_id = self._configured_apple_id()
            used_fallback_jar = slug not in (
                icloudpd_cookie_slug(apple_id),
                icloudpd_cookie_slug(apple_id.lower()),
            )

            session_data: Dict[str, Any] = {}
            if session_path.is_file():
                try:
                    raw_s = json.loads(session_path.read_text(encoding="utf-8"))
                    if isinstance(raw_s, dict):
                        session_data = raw_s
                except (OSError, json.JSONDecodeError):
                    session_data = {}

            self._client_id = str(session_data.get("client_id") or uuid.uuid1()).lower()

            # Seed sidecar cookiejar from icloudpd's cookiejar without ever locking/clobbering icloudpd's file
            sidecar_jar_path = self.sidecar_cookie_dir / slug
            try:
                if not sidecar_jar_path.is_file() or src_mtime > sidecar_jar_path.stat().st_mtime:
                    self._seed_sidecar_jar(src_cookie_path, sidecar_jar_path)
            except OSError as exc:
                raise ICloudCloudKitError(f"複製 iCloud Cookie 失敗 ({type(exc).__name__})。") from exc
            self._source_cookie_mtime = src_mtime
            self._active_slug = slug

            jar = self._load_sidecar_jar(src_cookie_path, sidecar_jar_path)

            self._cookie_jar = jar
            self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

            if self._setup_endpoint_override:
                self._setup_endpoint = self._setup_endpoint_override.rstrip("/")
                parsed_ov = urllib.parse.urlparse(self._setup_endpoint)
                self._home_endpoint = f"{parsed_ov.scheme}://{parsed_ov.netloc}"
            else:
                self._home_endpoint = "https://www.icloud.com"
                self._setup_endpoint = "https://setup.icloud.com/setup/ws/1"

            data = self._validate_or_refresh_session(session_data)

            ds_info = data.get("dsInfo") or {}
            dsid = ds_info.get("dsid")
            webservices = data.get("webservices") or {}
            ck_url = (webservices.get("ckdatabasews") or {}).get("url")
            if not dsid or not ck_url:
                raise ICloudCloudKitError("iCloud Session 回應缺少 ckdatabasews 或 dsid，請重新登入 icloudpd。")

            if used_fallback_jar:
                # The jar was picked by "newest file" fallback, not by the configured Apple ID's
                # slug: refuse to act unless Apple confirms it's the same account, otherwise we
                # could upload to / soft-delete from a *different* (e.g. previous) iCloud account.
                if self._session_identity_matches(ds_info, apple_id) is not True:
                    raise ICloudCloudKitError(
                        "搵到嘅 iCloud Cookie 唔屬於目前設定嘅 Apple ID，為安全起見已停止操作；請用新 Apple ID 重新登入 icloudpd。"
                    )

            self._dsid = str(dsid)
            self._ck_root = str(ck_url).rstrip("/")
            self._photos_upload_root = str(
                (webservices.get("photosupload") or {}).get("url") or ""
            ).rstrip("/")
            self._auth_valid_until = time.time() + 900.0

            try:
                jar.save(ignore_discard=True, ignore_expires=True)
            except Exception:  # OSError, or RuntimeError if another thread mutates the jar mid-save
                pass

    def _validate_or_refresh_session(self, session_data: Dict[str, Any]) -> Dict[str, Any]:
        q = urllib.parse.urlencode(
            {
                "clientBuildNumber": CLIENT_BUILD_NUMBER,
                "clientMasteringNumber": CLIENT_MASTERING_NUMBER,
                "clientId": self._client_id,
            }
        )
        validate_url = f"{self._setup_endpoint}/validate?{q}"
        status, payload = self._raw_json_request(
            "POST",
            validate_url,
            raw_body=b"null",
            content_type="text/plain",
            allow_http_error=True,
        )

        # Handle iCloud China (.com.cn) domain redirect if requested by Apple
        if isinstance(payload, dict) and payload.get("domainToUse") and not self._setup_endpoint_override:
            dom = str(payload["domainToUse"]).lower()
            if "icloud.com.cn" in dom:
                self._home_endpoint = "https://www.icloud.com.cn"
                self._setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"
                validate_url = f"{self._setup_endpoint}/validate?{q}"
                status, payload = self._raw_json_request(
                    "POST",
                    validate_url,
                    raw_body=b"null",
                    content_type="text/plain",
                    allow_http_error=True,
                )

        if status == 200 and isinstance(payload, dict) and payload.get("webservices"):
            return payload

        # Web cookies expired -> try refreshing via long-lived 2FA session_token + trust_token!
        session_token = session_data.get("session_token")
        if session_token:
            login_body = json.dumps(
                {
                    "accountCountryCode": session_data.get("account_country") or "HKG",
                    "dsWebAuthToken": session_token,
                    "extended_login": True,
                    "trustToken": session_data.get("trust_token") or "",
                }
            ).encode("utf-8")
            l_status, l_payload = self._raw_json_request(
                "POST",
                f"{self._setup_endpoint}/accountLogin?{q}",
                raw_body=login_body,
                content_type="text/plain",
                allow_http_error=True,
            )
            if (
                isinstance(l_payload, dict)
                and l_payload.get("domainToUse")
                and not self._setup_endpoint_override
                and "icloud.com.cn" in str(l_payload["domainToUse"]).lower()
            ):
                self._home_endpoint = "https://www.icloud.com.cn"
                self._setup_endpoint = "https://setup.icloud.com.cn/setup/ws/1"
                l_status, l_payload = self._raw_json_request(
                    "POST",
                    f"{self._setup_endpoint}/accountLogin?{q}",
                    raw_body=login_body,
                    content_type="text/plain",
                    allow_http_error=True,
                )
            if l_status == 200 and isinstance(l_payload, dict) and l_payload.get("webservices"):
                return l_payload

        raise ICloudCloudKitError(
            f"iCloud 2FA Session 已過期或失效 (HTTP {status})，請喺「資料夾與 iCloud 拉取」重新登入一次 icloudpd。"
        )

    def _base_params(self, include_ck_flags: bool = True) -> str:
        params: Dict[str, str] = {
            "clientBuildNumber": CLIENT_BUILD_NUMBER,
            "clientMasteringNumber": CLIENT_MASTERING_NUMBER,
            "clientId": self._client_id,
            "dsid": self._dsid,
        }
        if include_ck_flags:
            params["remapEnums"] = "True"
            params["getCurrentSyncToken"] = "True"
        return urllib.parse.urlencode(params)

    def _ck_base(self, scope: str = "private") -> str:
        return f"{self._ck_root}/database/1/com.apple.photos.cloud/production/{scope}"

    def _raw_json_request(
        self,
        method: str,
        url: str,
        *,
        json_obj: Any = None,
        raw_body: Optional[bytes] = None,
        content_type: str = "application/json",
        extra_headers: Optional[Dict[str, str]] = None,
        timeout: float = 45.0,
        allow_http_error: bool = False,
    ) -> Tuple[int, Any]:
        with self._lock:
            opener = self._opener
            home_ep = self._home_endpoint
        if opener is None:
            raise ICloudCloudKitError("iCloud Session 尚未初始化，請先完成登入。")
        body_bytes: Optional[bytes] = raw_body
        if json_obj is not None:
            body_bytes = json.dumps(json_obj, ensure_ascii=False).encode("utf-8")

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*",
            "Origin": home_ep,
            "Referer": f"{home_ep}/",
        }
        if body_bytes is not None:
            headers["Content-Type"] = content_type
            headers["Content-Length"] = str(len(body_bytes))
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        status = 0
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = int(resp.status)
                raw = resp.read().decode("utf-8", errors="replace").strip()
        except urllib.error.HTTPError as exc:
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            parsed_err: Any = raw_err
            if raw_err.startswith(("{", "[")):
                try:
                    parsed_err = json.loads(raw_err)
                except json.JSONDecodeError:
                    parsed_err = raw_err
            if allow_http_error:
                return int(exc.code), parsed_err
            raise ICloudCloudKitError(
                f"iCloud API 請求失敗 (HTTP {exc.code})：{_short_repr(raw_err, 240)}"
            ) from exc
        except urllib.error.URLError as exc:
            raise ICloudCloudKitTransientError(f"連線 Apple iCloud 伺服器失敗：{exc.reason}") from exc
        except (socket.timeout, OSError, http.client.HTTPException) as exc:
            # Read-phase timeouts / resets are NOT wrapped in URLError by urllib
            raise ICloudCloudKitTransientError(
                f"連線 Apple iCloud 伺服器中斷 ({type(exc).__name__})"
            ) from exc
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError as exc:
            raise ICloudCloudKitError(
                f"iCloud 回應唔係有效 JSON (HTTP {status})：{_short_repr(raw, 120)}"
            ) from exc
        return status, parsed

    def _sleep_backoff(self, attempt: int) -> None:
        delay = float(self.retry_backoff_sec) * (3 ** max(0, attempt - 1))
        if delay > 0:
            time.sleep(delay)

    def _ck_post(
        self,
        scope: str,
        endpoint: str,
        payload: Dict[str, Any],
        *,
        timeout: float = 45.0,
        retries: int = 2,
    ) -> Any:
        """
        POST to CloudKit database `endpoint` (e.g. 'records/query') with:
        - one forced re-auth (/validate -> /accountLogin) on HTTP 401/421 (expired web session),
        - bounded exponential backoff on 429/502/503/504 and network-level failures.
        Only use for idempotent calls (query/lookup) or modify guarded by recordChangeTag.
        The URL is rebuilt each attempt because re-auth can change ckdatabasews/dsid.
        """
        reauthed = False
        attempt = 0
        while True:
            url = f"{self._ck_base(scope)}/{endpoint}?{self._base_params(include_ck_flags=True)}"
            try:
                status, data = self._raw_json_request(
                    "POST",
                    url,
                    json_obj=payload,
                    content_type="text/plain",
                    timeout=timeout,
                    allow_http_error=True,
                )
            except ICloudCloudKitTransientError:
                if attempt < retries:
                    attempt += 1
                    self._sleep_backoff(attempt)
                    continue
                raise
            if 200 <= status < 300:
                return data
            if status in REAUTH_HTTP_STATUS and not reauthed:
                reauthed = True
                self.ensure_authenticated(force=True)
                continue
            if status in RETRYABLE_HTTP_STATUS and attempt < retries:
                attempt += 1
                self._sleep_backoff(attempt)
                continue
            raise ICloudCloudKitError(
                f"iCloud CloudKit 請求失敗 (HTTP {status})：{_short_repr(data, 240)}"
            )

    # ------------------------------------------------------------------
    # 1. Modern 4-Step iCloud Photos Upload (New & Coexisting Modified)
    # ------------------------------------------------------------------

    def upload_file(
        self,
        file_path: Path,
        *,
        captured_at: Optional[str] = None,
        zone_name: str = "PrimarySync",
    ) -> Dict[str, Any]:
        """
        Upload a single photo or video to iCloud Photos via Apple's 4-step photosupload protocol:
        1) POST /photosupload/createUploadUrl
        2) POST <reserved content host URL> with raw file bytes
        3) POST /photosupload/putAsset -> returns cplAsset & cplMaster record names
        """
        self.ensure_authenticated()
        fpath = Path(file_path)
        if not fpath.is_file():
            raise ICloudCloudKitError(f"本地檔案不存在，無法上傳：{fpath}")

        ext = fpath.suffix.lower()
        if ext not in UPLOADABLE_EXTS:
            raise ICloudCloudKitError(f"iCloud Photos 雲端上傳暫唔支援此副檔名格式 ({ext})：{fpath.name}")

        if not self._photos_upload_root:
            raise ICloudCloudKitError("此 Apple ID Session 未提供 photosupload 服務端點，請重新登入 icloudpd。")

        file_size = fpath.stat().st_size
        if file_size <= 0:
            raise ICloudCloudKitError(f"檔案大小為 0 bytes，跳過上傳：{fpath.name}")

        client_uuid = str(uuid.uuid4())

        # Step 1: Reserve upload URL (auto-refresh web session once on HTTP 401/421)
        status1, url_data = self._raw_json_request(
            "POST",
            f"{self._photos_upload_root}/photosupload/createUploadUrl?{self._base_params(include_ck_flags=True)}",
            json_obj={"zoneName": zone_name, "assets": {client_uuid: file_size}},
            content_type="application/json",
            timeout=30.0,
            allow_http_error=True,
        )
        if status1 in REAUTH_HTTP_STATUS:
            self.ensure_authenticated(force=True)
            status1, url_data = self._raw_json_request(
                "POST",
                f"{self._photos_upload_root}/photosupload/createUploadUrl?{self._base_params(include_ck_flags=True)}",
                json_obj={"zoneName": zone_name, "assets": {client_uuid: file_size}},
                content_type="application/json",
                timeout=30.0,
                allow_http_error=True,
            )
        if not (200 <= status1 < 300):
            raise ICloudCloudKitError(
                f"createUploadUrl 請求失敗 (HTTP {status1})：{_short_repr(url_data, 240)}"
            )
        upload_urls = url_data.get("uploadUrls") if isinstance(url_data, dict) else None
        target_url = upload_urls.get(client_uuid) if isinstance(upload_urls, dict) else None
        if not target_url or not isinstance(target_url, str):
            raise ICloudCloudKitError(f"createUploadUrl 未返回有效上傳網址：{url_data}")

        scheme = urllib.parse.urlparse(target_url).scheme.lower()
        if scheme != "https" and not self._allow_http_upload:
            raise ICloudCloudKitError(f"拒絕非 HTTPS 上傳網址：{scheme}")

        # Step 2: Stream file bytes to reserved content URL
        receipt = self._upload_raw_bytes(target_url, fpath, file_size)

        # Step 3: Register asset via putAsset
        ts_sec = parse_rfc3339_timestamp(captured_at)
        if ts_sec is None:
            ts_sec = fpath.stat().st_mtime
        last_mod_ms = int(ts_sec * 1000)
        tz_id, tz_offset_min = local_timezone_info()

        put_payload = {
            "zoneName": zone_name,
            "files": [
                {
                    "fileName": fpath.name,
                    "lastModDate": last_mod_ms,
                    "timeZoneOffset": tz_offset_min,
                    "singleFileUploadRequest": receipt,
                }
            ],
            "localTimeZoneId": tz_id,
            "importGroup": client_uuid,
        }
        _, put_data = self._raw_json_request(
            "POST",
            f"{self._photos_upload_root}/photosupload/putAsset?{self._base_params(include_ck_flags=True)}",
            json_obj=put_payload,
            content_type="application/json",
            timeout=60.0,
        )
        if not isinstance(put_data, list) or len(put_data) != 1 or not isinstance(put_data[0], dict):
            raise ICloudCloudKitError(f"putAsset 回應格式異常：{put_data}")

        res = put_data[0]
        resp_block = res.get("response") or {}
        st_code = resp_block.get("status")
        try:
            st_int: Optional[int] = int(st_code) if st_code is not None else None
        except (TypeError, ValueError):
            st_int = None
        is_dup = st_int == 409
        if st_int is not None and st_int >= 400 and not is_dup:
            err_msg = resp_block.get("errorMessage") or f"status={st_code}"
            raise ICloudCloudKitError(f"iCloud 拒絕註冊相片 ({fpath.name})：{err_msg}")

        self.invalidate_cache()
        return {
            "cplAsset": res.get("cplAsset"),
            "cplMaster": res.get("cplMaster"),
            "uploadJobId": res.get("uploadJobId"),
            "is_duplicate": is_dup,
        }

    def _upload_raw_bytes(self, target_url: str, fpath: Path, file_size: int) -> Dict[str, Any]:
        with self._lock:
            opener = self._opener
        if opener is None:
            raise ICloudCloudKitError("iCloud Session 尚未初始化。")
        # Stream from disk instead of read_bytes(): multi-GB videos must not be held in NAS RAM.
        try:
            fh = open(fpath, "rb")
        except OSError as exc:
            raise ICloudCloudKitError(f"無法讀取本地檔案 ({fpath.name})：{type(exc).__name__}") from exc
        with fh:
            actual_size = os.fstat(fh.fileno()).st_size
            if actual_size != file_size:
                raise ICloudCloudKitError(
                    f"檔案正在寫入或大小已變更 ({file_size} -> {actual_size} bytes)，留待下輪重試：{fpath.name}"
                )
            req = urllib.request.Request(
                target_url,
                data=fh,
                method="POST",
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(actual_size),
                },
            )
            # Socket timeout is per blocking op (not total), so cap it.
            sock_timeout = min(600.0, max(60.0, actual_size / (256 * 1024) + 30.0))
            try:
                with opener.open(req, timeout=sock_timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace").strip()
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                raise ICloudCloudKitError(f"上傳二進位內容失敗 (HTTP {exc.code})：{detail}") from exc
            except urllib.error.URLError as exc:
                raise ICloudCloudKitError(f"上傳檔案連線中斷：{exc.reason}") from exc
            except (OSError, http.client.HTTPException) as exc:
                raise ICloudCloudKitError(f"上傳檔案連線中斷 ({type(exc).__name__})") from exc
        try:
            parsed = json.loads(raw) if raw else {}
        except ValueError as exc:
            raise ICloudCloudKitError(f"singleFileUpload 回應唔係有效 JSON：{_short_repr(raw, 120)}") from exc

        single_file = parsed.get("singleFile") if isinstance(parsed, dict) else None
        if not isinstance(single_file, dict):
            raise ICloudCloudKitError(f"singleFileUpload 未返回有效 receipt：{_short_repr(parsed)}")
        return single_file

    # ------------------------------------------------------------------
    # 2. CloudKit CPLAsset Matching, Soft-Delete (isDeleted=1) & Restore
    # ------------------------------------------------------------------

    def _lookup_records(
        self,
        record_names: List[str],
        zone_name: str = "PrimarySync",
        scope: str = "private",
    ) -> List[Dict[str, Any]]:
        names = [rn for rn in record_names if rn]
        if not names:
            return []
        data = self._ck_post(
            scope,
            "records/lookup",
            {
                "records": [{"recordName": rn} for rn in names],
                "zoneID": {"zoneName": zone_name},
                "desiredKeys": PHOTO_DESIRED_KEYS,
            },
        )
        recs = data.get("records") if isinstance(data, dict) else None
        return [r for r in (recs or []) if isinstance(r, dict)]

    def _list_zones(self, scope: str = "private") -> List[Dict[str, Any]]:
        try:
            data = self._ck_post(scope, "zones/list", {}, timeout=30.0, retries=1)
        except ICloudCloudKitError:
            return []
        if not isinstance(data, dict):
            return []
        zones = data.get("zones") or []
        out: List[Dict[str, Any]] = []
        for z in zones:
            if isinstance(z, dict) and isinstance(z.get("zoneID"), dict) and not z.get("deleted"):
                out.append(z["zoneID"])
        return out

    def discover_photo_libraries(self) -> Dict[str, Any]:
        """List PrimarySync and iOS 16+ SharedSync photo zones directly via CloudKit (zero subprocess)."""
        self.ensure_authenticated()
        priv_data = self._ck_post("private", "zones/list", {}, timeout=30.0, retries=1)
        priv_zones = [
            str(z["zoneID"]["zoneName"])
            for z in ((priv_data or {}).get("zones") or [])
            if isinstance(z, dict)
            and isinstance(z.get("zoneID"), dict)
            and z["zoneID"].get("zoneName")
            and not z.get("deleted")
        ]
        shared_zones = [
            str(zid.get("zoneName"))
            for zid in self._list_zones("shared")
            if zid.get("zoneName")
        ]
        all_libs: List[str] = []
        for name in (priv_zones or ["PrimarySync"]) + shared_zones:
            if (name == "PrimarySync" or name.startswith("SharedSync")) and name not in all_libs:
                all_libs.append(name)
        if not all_libs:
            all_libs = ["PrimarySync"]
        shared_libs = [lb for lb in all_libs if lb != "PrimarySync"]
        return {"all_libraries": all_libs, "shared_libraries": shared_libs}

    def _parse_asset_master_entry(
        self,
        asset_rec: Dict[str, Any],
        master_rec: Optional[Dict[str, Any]],
        default_zone: Dict[str, Any],
        scope: str,
    ) -> Dict[str, Any]:
        afields = asset_rec.get("fields") or {}
        mfields = (master_rec or {}).get("fields") or {}

        def _res_info(field_name: str) -> Tuple[Optional[str], Optional[int]]:
            robj = (mfields.get(field_name) or {}).get("value")
            if isinstance(robj, dict):
                sz = robj.get("size")
                return robj.get("downloadURL"), (int(sz) if sz is not None else None)
            return None, None

        orig_url, orig_size = _res_info("resOriginalRes")
        adj_url, adj_size = _res_info("resJPEGFullRes")
        alt_url, alt_size = _res_info("resOriginalAltRes")
        live_url, live_size = _res_info("resOriginalVidComplRes")

        asset_date_val = (afields.get("assetDate") or {}).get("value")
        asset_date_ms = int(asset_date_val) if isinstance(asset_date_val, (int, float)) else None
        is_del_val = (afields.get("isDeleted") or {}).get("value")

        return {
            "scope": scope,
            "zone_id": asset_rec.get("zoneID") or default_zone,
            "cpl_asset_id": asset_rec.get("recordName"),
            "record_change_tag": asset_rec.get("recordChangeTag"),
            "is_deleted": bool(is_del_val),
            "cpl_master_id": (master_rec or {}).get("recordName")
            or (((afields.get("masterRef") or {}).get("value") or {}).get("recordName")),
            "filename": decode_filename_enc(master_rec) if master_rec else None,
            "orig_url": orig_url,
            "orig_size": orig_size,
            "adj_url": adj_url,
            "adj_size": adj_size,
            "alt_url": alt_url,
            "alt_size": alt_size,
            "live_vid_url": live_url,
            "live_vid_size": live_size,
            "asset_date_ms": asset_date_ms,
        }

    def _get_zone_index(
        self,
        zone_id: Dict[str, Any],
        scope: str = "private",
        list_type: str = "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
    ) -> List[Dict[str, Any]]:
        zone_name = str(zone_id.get("zoneName") or "PrimarySync")
        cache_key = f"{scope}:{zone_name}:{list_type}"
        now = time.time()
        with self._lock:
            cached = self._zone_index_cache.get(cache_key)
            if cached and now < cached[0]:
                return cached[1]

        with self._index_build_lock:
            now = time.time()
            with self._lock:
                cached = self._zone_index_cache.get(cache_key)
                if cached and now < cached[0]:
                    return cached[1]

            entries: List[Dict[str, Any]] = []
            masters_by_name: Dict[str, Dict[str, Any]] = {}
            seen_asset_ids: set[str] = set()
            offset = 0
            page_assets = 100

            while True:
                query_payload = {
                    "query": {
                        "recordType": list_type,
                        "filterBy": [
                            {
                                "fieldName": "startRank",
                                "comparator": "EQUALS",
                                "fieldValue": {"type": "INT64", "value": offset},
                            },
                            {
                                "fieldName": "direction",
                                "comparator": "EQUALS",
                                "fieldValue": {"type": "STRING", "value": "DESCENDING"},
                            },
                        ],
                    },
                    "zoneID": zone_id,
                    "resultsLimit": page_assets * 2,
                    "desiredKeys": PHOTO_DESIRED_KEYS,
                }
                data = self._ck_post(scope, "records/query", query_payload, timeout=60.0)
                records = data.get("records") if isinstance(data, dict) else None
                if not isinstance(records, list) or not records:
                    break

                page_asset_recs: List[Dict[str, Any]] = []
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    rtype = rec.get("recordType")
                    if rtype == "CPLMaster" and rec.get("recordName"):
                        masters_by_name[str(rec["recordName"])] = rec
                    elif rtype == "CPLAsset" and rec.get("recordName"):
                        page_asset_recs.append(rec)

                if not page_asset_recs:
                    break

                new_in_page = 0
                for arec in page_asset_recs:
                    aid = str(arec["recordName"])
                    if aid in seen_asset_ids:
                        continue
                    seen_asset_ids.add(aid)
                    new_in_page += 1
                    mref = _master_ref_name(arec)
                    mrec = masters_by_name.get(mref) if mref else None
                    entries.append(self._parse_asset_master_entry(arec, mrec, zone_id, scope))

                if new_in_page == 0:
                    break
                offset += len(page_asset_recs)
                # Safety cap at 500,000 photos to support large NAS libraries while preventing infinite loops
                if offset >= 500000:
                    break

            with self._lock:
                self._zone_index_cache[cache_key] = (time.time() + 120.0, entries)
            return entries

    @staticmethod
    def _filename_and_size_matches(local_filename: str, local_size: int, cand: Dict[str, Any]) -> bool:
        c_name = cand.get("filename")
        if not c_name:
            return False

        sizes = {
            s
            for s in (cand.get("orig_size"), cand.get("adj_size"), cand.get("alt_size"))
            if isinstance(s, int) and s > 0
        }
        if local_size not in sizes:
            return False

        l_low = local_filename.lower()
        c_variants = _cloud_name_variants_lower(c_name)
        if l_low in c_variants:
            return True

        l_path = Path(l_low)
        m = SIZE_SUFFIX_RE.match(l_path.stem)
        is_adjusted = l_path.stem.endswith("-adjusted")
        adj_base_stem = l_path.stem[: -len("-adjusted")] if is_adjusted else ""

        for c_low in c_variants:
            c_path = Path(c_low)
            # Match icloudpd deduplicated size-suffixed filename: IMG_0001-2097152.HEIC -> IMG_0001.HEIC
            if m and int(m.group(2)) == local_size and f"{m.group(1)}{l_path.suffix}" == c_low:
                return True
            # Match icloudpd adjusted filename: IMG_0001-adjusted.JPG -> stem IMG_0001 + adj_size
            if is_adjusted and adj_base_stem == c_path.stem and cand.get("adj_size") == local_size:
                return True

        return False

    def find_matching_cloud_asset(
        self,
        del_item: Dict[str, Any],
        *,
        include_recently_deleted: bool = False,
    ) -> Dict[str, Any]:
        """
        Resolve a local media_assets / icloud_delete_queue record to its exact CloudKit CPLAsset.
        Never guesses solely by filename: enforces CPLAsset ID or (filename + exact byte size +
        capture timestamp / SHA-256 verification).
        """
        self.ensure_authenticated()

        known_cpl_asset = (del_item.get("cpl_asset_id") or "").strip()
        zone_name = (del_item.get("icloud_zone_name") or "PrimarySync").strip() or "PrimarySync"
        rel_path = str(del_item.get("rel_path") or "")

        # 1) Fast O(1) direct lookup when CPLAsset recordName is already recorded
        if known_cpl_asset:
            recs = self._lookup_records([known_cpl_asset], zone_name=zone_name, scope="private")
            asset_rec = next(
                (r for r in recs if r.get("recordType") == "CPLAsset" and not r.get("serverErrorCode")),
                None,
            )
            if asset_rec:
                mref = (
                    (((asset_rec.get("fields") or {}).get("masterRef") or {}).get("value") or {}).get(
                        "recordName"
                    )
                )
                master_rec = None
                if mref:
                    m_recs = self._lookup_records([str(mref)], zone_name=zone_name, scope="private")
                    master_rec = next((r for r in m_recs if r.get("recordType") == "CPLMaster"), None)
                return self._parse_asset_master_entry(
                    asset_rec, master_rec, {"zoneName": zone_name}, "private"
                )

        # 2) Determine candidate CloudKit zones to search
        zones_to_search: List[Tuple[str, Dict[str, Any]]] = [("private", {"zoneName": zone_name})]
        if rel_path.replace("\\", "/").startswith("SharedLibrary/"):
            for scope in ("private", "shared"):
                for zid in self._list_zones(scope):
                    zname = str(zid.get("zoneName") or "")
                    if zname.startswith("SharedSync-") and (scope, zid) not in zones_to_search:
                        zones_to_search.append((scope, zid))

        list_types = ["CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted"]
        if rel_path.replace("\\", "/").startswith("Hidden/"):
            list_types.insert(0, "CPLAssetAndMasterHiddenByAssetDate")
        else:
            list_types.append("CPLAssetAndMasterHiddenByAssetDate")
        if include_recently_deleted:
            list_types.append("CPLAssetAndMasterDeletedByExpungedDate")

        local_filename = str(del_item["filename"])
        local_size = int(del_item["file_size"])
        local_mtime_sec = int(del_item.get("mtime_ns") or 0) / 1_000_000_000.0
        local_sha256 = str(del_item.get("sha256") or "")

        candidates: List[Dict[str, Any]] = []
        for scope, zid in zones_to_search:
            for ltype in list_types:
                idx_entries = self._get_zone_index(zid, scope=scope, list_type=ltype)
                for entry in idx_entries:
                    if self._filename_and_size_matches(local_filename, local_size, entry):
                        candidates.append(entry)
                if candidates:
                    break
            if candidates:
                break

        if not candidates:
            raise ICloudCloudKitError(
                f"喺 iCloud 圖庫搵唔到同名同大小嘅相片 ({local_filename}, {local_size} bytes) — 可能已喺 iPhone 被刪除。"
            )

        if len(candidates) == 1:
            return candidates[0]

        # Disambiguate rare multi-candidate collisions by capture timestamp (icloudpd sets mtime == assetDate)
        if local_mtime_sec > 0:
            ts_matched = [
                c
                for c in candidates
                if c.get("asset_date_ms") is not None
                and abs((c["asset_date_ms"] / 1000.0) - local_mtime_sec) <= 10.0
            ]
            if len(ts_matched) == 1:
                return ts_matched[0]
            if ts_matched:
                candidates = ts_matched

        # Cryptographic tie-breaker if multiple identical-name + identical-size + identical-timestamp items exist
        if local_sha256:
            for c in candidates:
                dl_url = c.get("adj_url") if "-adjusted" in local_filename.lower() else c.get("orig_url")
                if dl_url and self._verify_remote_sha256(dl_url, local_sha256):
                    return c

        raise ICloudCloudKitError(
            f"iCloud 有 {len(candidates)} 張同名同大小相片 ({local_filename}) 且無法唯一區分，為安全起見已中止自動刪除。"
        )

    def _verify_remote_sha256(self, download_url: str, expected_sha256: str) -> bool:
        with self._lock:
            opener = self._opener
        if opener is None:
            return False
        h = hashlib.sha256()
        try:
            with opener.open(download_url, timeout=45.0) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    h.update(chunk)
            return h.hexdigest() == expected_sha256
        except Exception:
            return False

    def soft_delete_item(self, del_item: Dict[str, Any]) -> Dict[str, Any]:
        """
        Soft-delete the matched CPLAsset in iCloud (sets fields.isDeleted.value = 1),
        which moves the photo/video/Live Photo into iCloud 'Recently Deleted' for 30 days.
        """
        matched = self.find_matching_cloud_asset(del_item, include_recently_deleted=False)
        cpl_asset_id = matched["cpl_asset_id"]
        cpl_master_id = matched.get("cpl_master_id")
        if matched.get("is_deleted"):
            return {
                "already_deleted": True,
                "cplAsset": cpl_asset_id,
                "cplMaster": cpl_master_id,
            }

        change_tag = matched.get("record_change_tag")
        if not change_tag:
            raise ICloudCloudKitError(f"無法取得 CloudKit recordChangeTag ({cpl_asset_id})。")

        scope = matched.get("scope") or "private"
        modify_payload = {
            "operations": [
                {
                    "operationType": "update",
                    "record": {
                        "recordName": cpl_asset_id,
                        "recordType": "CPLAsset",
                        "recordChangeTag": change_tag,
                        "fields": {
                            "isDeleted": {"value": 1},
                        },
                    },
                }
            ],
            "zoneID": matched["zone_id"],
            "atomic": True,
        }
        data = self._ck_post(scope, "records/modify", modify_payload, timeout=45.0)
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, list) or not records:
            raise ICloudCloudKitError(f"CloudKit records/modify 回應異常：{data}")

        first = records[0]
        if isinstance(first, dict) and first.get("serverErrorCode"):
            raise ICloudCloudKitError(
                f"iCloud 拒絕移入最近刪除 ({first.get('serverErrorCode')})：{first.get('reason') or ''}"
            )

        self.invalidate_cache()
        return {
            "already_deleted": False,
            "cplAsset": cpl_asset_id,
            "cplMaster": cpl_master_id,
        }

    def restore_item_from_icloud(self, del_item: Dict[str, Any]) -> Dict[str, Any]:
        """Download original bytes (and Live Photo companion if applicable) back from iCloud to fnOS."""
        matched = self.find_matching_cloud_asset(del_item, include_recently_deleted=True)

        target_path = Path(del_item["abs_path"])
        dl_url = (
            matched.get("adj_url")
            if Path(del_item["filename"]).stem.lower().endswith("-adjusted")
            else matched.get("orig_url")
        ) or matched.get("orig_url")
        if not dl_url:
            raise ICloudCloudKitError(f"iCloud 未提供原檔下載連結 ({del_item['filename']})。")

        captured_iso: Optional[str] = del_item.get("captured_at")
        if not captured_iso and matched.get("asset_date_ms") is not None:
            dt_loc = asset_date_local(matched["asset_date_ms"])
            if dt_loc is not None:
                captured_iso = dt_loc.astimezone(timezone.utc).replace(microsecond=0).isoformat()

        if not target_path.is_file():
            self._download_url_to_exact_path(
                dl_url, target_path, captured_iso, del_item.get("mtime_ns")
            )

        comp_abs = del_item.get("companion_abs_path")
        live_url = matched.get("live_vid_url")
        if comp_abs and live_url and not Path(comp_abs).is_file():
            self._download_url_to_exact_path(
                live_url, Path(comp_abs), captured_iso, del_item.get("mtime_ns")
            )

        return {
            "cplAsset": matched.get("cpl_asset_id"),
            "cplMaster": matched.get("cpl_master_id"),
            "restored_path": str(target_path),
        }

    def _download_url_to_exact_path(
        self,
        url: str,
        dest_path: Path,
        captured_rfc3339: Optional[str],
        fallback_mtime_ns: Optional[int],
    ) -> None:
        with self._lock:
            opener = self._opener
        if opener is None:
            raise ICloudCloudKitError("iCloud Session 尚未初始化。")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with opener.open(url, timeout=120.0) as resp:
            written_path, _, _ = atomic_write_stream(
                resp, dest_path.parent, dest_path.name, captured_rfc3339=captured_rfc3339
            )
        if written_path != dest_path:
            os.replace(str(written_path), str(dest_path))
        if not captured_rfc3339 and fallback_mtime_ns:
            sec = int(fallback_mtime_ns) / 1_000_000_000.0
            try:
                os.utime(str(dest_path), (sec, sec))
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 3. Ultra-Fast Pure-CloudKit Personal Album Membership Discovery
    #    (Replaces slow PyInstaller icloudpd --only-print-filenames loop!)
    # ------------------------------------------------------------------

    def _query_album_folders(
        self, parent_id: Optional[str], zone_id: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        query_obj: Dict[str, Any] = {"recordType": "CPLAlbumByPositionLive"}
        if parent_id is not None:
            query_obj["filterBy"] = [
                {
                    "fieldName": "parentId",
                    "comparator": "EQUALS",
                    "fieldValue": {"type": "STRING", "value": parent_id},
                }
            ]

        records: List[Dict[str, Any]] = []
        seen_markers: set[str] = set()
        continuation: Optional[str] = None
        while True:
            payload: Dict[str, Any] = {"query": query_obj, "zoneID": zone_id}
            if continuation:
                payload["continuationMarker"] = continuation
            data = self._ck_post("private", "records/query", payload, timeout=45.0)
            page_recs = data.get("records") if isinstance(data, dict) else None
            if isinstance(page_recs, list):
                records.extend(r for r in page_recs if isinstance(r, dict))
            marker = data.get("continuationMarker") if isinstance(data, dict) else None
            if not marker or not isinstance(marker, str) or marker in seen_markers:
                break
            seen_markers.add(marker)
            continuation = marker
        return records

    def _list_personal_albums(self, zone_id: Dict[str, Any]) -> List[Tuple[str, str]]:
        """Return list of (album_folder_path, album_record_name) walking nested iCloud album folders."""
        albums: List[Tuple[str, str]] = []
        visited_folders: set[str] = set()
        queue: List[Tuple[Optional[str], str]] = [(None, "")]

        while queue:
            parent_id, prefix = queue.pop(0)
            for rec in self._query_album_folders(parent_id, zone_id):
                rec_id = str(rec.get("recordName") or "")
                if not rec_id or rec_id in ("----Root-Folder----", "----Project-Root-Folder----"):
                    continue
                fields = rec.get("fields") or {}
                if (fields.get("isDeleted") or {}).get("value"):
                    continue
                name = decode_encrypted_field(rec, "albumNameEnc")
                if not name:
                    continue
                album_type_raw = (fields.get("albumType") or {}).get("value")
                album_type = int(album_type_raw) if isinstance(album_type_raw, (int, float)) else 0

                if album_type == 3:  # Folder containing child albums
                    if rec_id not in visited_folders:
                        visited_folders.add(rec_id)
                        queue.append((rec_id, f"{prefix}{name}/"))
                elif album_type == 0:  # User-created personal album
                    if name.strip().lower() not in APPLE_SMART_ALBUM_NAMES:
                        albums.append((f"{prefix}{name}", rec_id))
        return albums

    def _list_container_filenames(
        self,
        *,
        list_type: str,
        extra_filters: List[Dict[str, Any]],
        zone_id: Dict[str, Any],
        folder_structure: str,
        rel_prefix: str = "",
    ) -> List[str]:
        rel_paths: List[str] = []
        masters_by_name: Dict[str, Dict[str, Any]] = {}
        seen_asset_ids: set[str] = set()
        offset = 0
        page_size = 100

        while True:
            filters = [
                {
                    "fieldName": "startRank",
                    "comparator": "EQUALS",
                    "fieldValue": {"type": "INT64", "value": offset},
                },
                {
                    "fieldName": "direction",
                    "comparator": "EQUALS",
                    "fieldValue": {"type": "STRING", "value": "ASCENDING"},
                },
            ] + list(extra_filters)

            payload = {
                "query": {"recordType": list_type, "filterBy": filters},
                "zoneID": zone_id,
                "resultsLimit": page_size * 3,
                "desiredKeys": ALBUM_MEMBER_DESIRED_KEYS,
            }
            data = self._ck_post("private", "records/query", payload, timeout=45.0)
            records = data.get("records") if isinstance(data, dict) else None
            if not isinstance(records, list) or not records:
                break

            page_assets: List[Dict[str, Any]] = []
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                rt = rec.get("recordType")
                if rt == "CPLMaster" and rec.get("recordName"):
                    masters_by_name[str(rec["recordName"])] = rec
                elif rt == "CPLAsset" and rec.get("recordName"):
                    page_assets.append(rec)

            if not page_assets:
                break

            new_in_page = 0
            for arec in page_assets:
                aid = str(arec["recordName"])
                if aid in seen_asset_ids:
                    continue
                seen_asset_ids.add(aid)
                new_in_page += 1
                afields = arec.get("fields") or {}
                if (afields.get("isDeleted") or {}).get("value"):
                    continue
                mref = _master_ref_name(arec)
                mrec = masters_by_name.get(mref) if mref else None
                if not mrec:
                    continue
                fname = decode_filename_enc(mrec)
                if not fname:
                    continue
                variants = icloudpd_filename_variants(fname)
                local_fname = variants[0] if variants else fname

                asset_ms = (afields.get("assetDate") or {}).get("value")
                sub_dir = format_icloudpd_date_dir(folder_structure, asset_ms)
                rel_candidate = f"{sub_dir}/{local_fname}" if sub_dir else local_fname
                if rel_prefix:
                    rel_candidate = f"{rel_prefix.rstrip('/')}/{rel_candidate}"
                rel_paths.append(rel_candidate)

            if new_in_page == 0:
                break
            offset += len(page_assets)
            if offset >= 500000:
                break

        return rel_paths

    def fetch_personal_albums_manifest(
        self,
        *,
        folder_structure: str = "{:%Y/%m}",
        include_favorites: bool = True,
        include_hidden: bool = False,
        zone_name: str = "PrimarySync",
    ) -> Dict[str, List[str]]:
        """
        Fetch {album_path: [expected_rel_paths...]} directly via CloudKit metadata indexes
        without spawning any icloudpd subprocess or requesting MMCS download URLs.
        """
        self.ensure_authenticated()
        zone_id = {"zoneName": zone_name}
        manifest: Dict[str, List[str]] = {}

        personal_albums = self._list_personal_albums(zone_id)
        for album_title, album_rec_id in personal_albums:
            members = self._list_container_filenames(
                list_type="CPLContainerRelationLiveByAssetDate",
                extra_filters=[
                    {
                        "fieldName": "parentId",
                        "comparator": "EQUALS",
                        "fieldValue": {"type": "STRING", "value": album_rec_id},
                    }
                ],
                zone_id=zone_id,
                folder_structure=folder_structure,
            )
            manifest[album_title] = members

        if include_favorites:
            fav_members = self._list_container_filenames(
                list_type="CPLAssetAndMasterInSmartAlbumByAssetDate",
                extra_filters=[
                    {
                        "fieldName": "smartAlbum",
                        "comparator": "EQUALS",
                        "fieldValue": {"type": "STRING", "value": "FAVORITES"},
                    }
                ],
                zone_id=zone_id,
                folder_structure=folder_structure,
            )
            if fav_members:
                manifest["Favorites"] = fav_members

        if include_hidden:
            hid_members = self._list_container_filenames(
                list_type="CPLAssetAndMasterHiddenByAssetDate",
                extra_filters=[],
                zone_id=zone_id,
                folder_structure=folder_structure,
                rel_prefix="Hidden",
            )
            if hid_members:
                manifest["Hidden"] = hid_members

        return manifest

    # ------------------------------------------------------------------
    # 4. v0.4.0 Batched CloudKit Thumbnails & Lightweight Asset Indexer
    # ------------------------------------------------------------------

    def lookup_master_thumb_urls(
        self,
        master_ids: List[str],
        *,
        zone_name: str = "PrimarySync",
        scope: str = "private",
    ) -> Dict[str, Dict[str, Optional[str]]]:
        """
        Batch lookup up to 50 CPLMaster records per CloudKit request to retrieve
        official Apple JPEG thumbnail URLs (resJPEGThumbRes / resJPEGMedRes).
        """
        self.ensure_authenticated()
        clean_ids: List[str] = []
        for mid in master_ids:
            s = str(mid or "").strip()
            if s and s not in clean_ids:
                clean_ids.append(s)
        if not clean_ids:
            return {}

        zone_id: Dict[str, Any] = {"zoneName": zone_name}
        if scope == "shared" and zone_name != "PrimarySync":
            for zid in self._list_zones("shared"):
                if str(zid.get("zoneName") or "") == zone_name:
                    zone_id = zid
                    break

        out: Dict[str, Dict[str, Optional[str]]] = {}
        batch_sz = 50
        for i in range(0, len(clean_ids), batch_sz):
            chunk = clean_ids[i : i + batch_sz]
            data = self._ck_post(
                scope,
                "records/lookup",
                {
                    "records": [{"recordName": rn} for rn in chunk],
                    "zoneID": zone_id,
                    "desiredKeys": THUMB_DESIRED_KEYS,
                },
                timeout=35.0,
            )
            recs = data.get("records") if isinstance(data, dict) else None
            for rec in recs or []:
                if not isinstance(rec, dict) or rec.get("serverErrorCode"):
                    continue
                rname = str(rec.get("recordName") or "")
                if not rname:
                    continue
                mfields = rec.get("fields") or {}

                def _u(k: str) -> Optional[str]:
                    v = (mfields.get(k) or {}).get("value")
                    url = v.get("downloadURL") if isinstance(v, dict) else None
                    return str(url) if isinstance(url, str) and url else None

                u_thumb = _u("resJPEGThumbRes") or _u("resOriginalThumbRes")
                u_med = _u("resJPEGMedRes")
                u_full = _u("resJPEGFullRes")
                sm_url = u_thumb or u_med or u_full
                lg_url = u_med or u_full or u_thumb
                if sm_url or lg_url:
                    out[rname] = {"sm": sm_url, "lg": lg_url}
        return out

    def download_binary_bytes(
        self, download_url: str, max_bytes: int = 12 * 1024 * 1024
    ) -> Optional[bytes]:
        """Download a signed Apple thumbnail/preview image into memory with a strict byte cap."""
        self.ensure_authenticated()
        with self._lock:
            opener = self._opener
        if opener is None or not download_url:
            return None
        scheme = urllib.parse.urlparse(download_url).scheme.lower()
        if scheme != "https" and not self._allow_http_upload:
            return None
        req = urllib.request.Request(
            download_url,
            headers={"User-Agent": USER_AGENT},
            method="GET",
        )
        chunks: List[bytes] = []
        total = 0
        try:
            with opener.open(req, timeout=25.0) as resp:
                while True:
                    buf = resp.read(65536)
                    if not buf:
                        break
                    total += len(buf)
                    if total > max_bytes:
                        return None
                    chunks.append(buf)
            return b"".join(chunks) if chunks else None
        except Exception:
            return None

    def fetch_lightweight_library_index(
        self,
        *,
        include_hidden: bool = False,
        include_shared: bool = False,
        on_batch: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
    ) -> int:
        """
        Stream lightweight metadata-only CPLAsset + CPLMaster pairs (zero MMCS *Res URL signing!)
        to build icloud_asset_index in the background for O(1) thumbnail & v1.0 pull mapping.
        """
        self.ensure_authenticated()
        targets: List[Tuple[str, Dict[str, Any], str, bool]] = [
            (
                "private",
                {"zoneName": "PrimarySync"},
                "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
                False,
            )
        ]
        if include_hidden:
            targets.append(
                ("private", {"zoneName": "PrimarySync"}, "CPLAssetAndMasterHiddenByAssetDate", True)
            )
        if include_shared:
            for scope in ("private", "shared"):
                for zid in self._list_zones(scope):
                    zname = str(zid.get("zoneName") or "")
                    if zname.startswith("SharedSync-"):
                        targets.append(
                            (
                                scope,
                                zid,
                                "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
                                False,
                            )
                        )

        total_indexed = 0
        for scope, zone_id, list_type, is_hidden_flag in targets:
            zone_name = str(zone_id.get("zoneName") or "PrimarySync")
            masters_by_name: Dict[str, Dict[str, Any]] = {}
            seen_assets: set[str] = set()
            offset = 0
            page_sz = 100

            while True:
                payload = {
                    "query": {
                        "recordType": list_type,
                        "filterBy": [
                            {
                                "fieldName": "startRank",
                                "comparator": "EQUALS",
                                "fieldValue": {"type": "INT64", "value": offset},
                            },
                            {
                                "fieldName": "direction",
                                "comparator": "EQUALS",
                                "fieldValue": {"type": "STRING", "value": "DESCENDING"},
                            },
                        ],
                    },
                    "zoneID": zone_id,
                    "resultsLimit": page_sz * 2,
                    "desiredKeys": INDEX_DESIRED_KEYS,
                }
                data = self._ck_post(scope, "records/query", payload, timeout=45.0)
                records = data.get("records") if isinstance(data, dict) else None
                if not isinstance(records, list) or not records:
                    break

                page_assets: List[Dict[str, Any]] = []
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    rt = rec.get("recordType")
                    if rt == "CPLMaster" and rec.get("recordName"):
                        masters_by_name[str(rec["recordName"])] = rec
                    elif rt == "CPLAsset" and rec.get("recordName"):
                        page_assets.append(rec)

                if not page_assets:
                    break

                batch_rows: List[Dict[str, Any]] = []
                new_in_page = 0
                for arec in page_assets:
                    aid = str(arec["recordName"])
                    if aid in seen_assets:
                        continue
                    seen_assets.add(aid)
                    new_in_page += 1

                    mref = _master_ref_name(arec)
                    if not mref:
                        continue
                    mrec = masters_by_name.get(mref)
                    fname = decode_filename_enc(mrec) if mrec else None
                    if not fname:
                        continue

                    afields = arec.get("fields") or {}
                    mfields = (mrec or {}).get("fields") or {}
                    clean_uni = icloudpd_clean_filename(fname)
                    clean_asc = clean_uni.encode("utf-8").decode("ascii", "ignore") or clean_uni
                    asset_ms = (afields.get("assetDate") or {}).get("value")
                    added_ms = (afields.get("addedDate") or {}).get("value")

                    batch_rows.append(
                        {
                            "cpl_asset_id": aid,
                            "cpl_master_id": mref,
                            "zone_name": zone_name,
                            "scope": scope,
                            "filename": fname,
                            "filename_ascii_lower": clean_asc.lower(),
                            "filename_unicode_lower": clean_uni.lower(),
                            "item_type": (mfields.get("itemType") or {}).get("value"),
                            "orig_ext_hint": (mfields.get("resOriginalFileType") or {}).get("value"),
                            "fingerprint": (mfields.get("resOriginalFingerprint") or {}).get("value"),
                            "asset_date_ms": int(asset_ms) if isinstance(asset_ms, (int, float)) else None,
                            "added_date_ms": int(added_ms) if isinstance(added_ms, (int, float)) else None,
                            "is_hidden": is_hidden_flag,
                            "is_deleted": bool((afields.get("isDeleted") or {}).get("value")),
                        }
                    )

                if batch_rows and on_batch is not None:
                    on_batch(batch_rows)
                total_indexed += len(batch_rows)

                if new_in_page == 0:
                    break
                # Bound master dict memory on 50k-100k+ photo libraries while preserving recent cross-page masters
                if len(masters_by_name) > 400:
                    keep_keys = list(masters_by_name.keys())[-150:]
                    masters_by_name = {k: masters_by_name[k] for k in keep_keys}
                offset += len(page_assets)
                if offset >= MAX_INDEX_ASSETS:
                    break

        return total_indexed
