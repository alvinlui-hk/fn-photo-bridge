"""Google Photos OAuth 2.0 (PKCE), Library API (appendonly upload), and Picker API v1."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ConfigManager
from .media import atomic_write_stream

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
LIBRARY_API_HOST = "photoslibrary.googleapis.com"
PICKER_API_BASE = "https://photospicker.googleapis.com/v1"

REQUIRED_SCOPES = [
    "https://www.googleapis.com/auth/photoslibrary.appendonly",
    "https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
]

MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/heif": ".heif",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}


class GooglePhotosError(RuntimeError):
    """Raised when Google OAuth, Library API, or Picker API returns an error."""


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _parse_duration_seconds(val: Any, default: float = 5.0) -> float:
    if isinstance(val, (int, float)):
        return max(1.0, float(val))
    if isinstance(val, str):
        m = re.match(r"^([0-9]+(?:\.[0-9]+)?)s$", val.strip())
        if m:
            return max(1.0, float(m.group(1)))
    return default


_MAX_RETRY_AFTER_SEC = 120.0


def _retry_delay(retry_after: Optional[str], fallback: float) -> float:
    """Honour a numeric Retry-After header (capped) instead of a fixed backoff when provided."""
    if retry_after:
        try:
            return max(1.0, min(_MAX_RETRY_AFTER_SEC, float(retry_after.strip())))
        except ValueError:
            pass
    return fallback


class GooglePhotosClient:
    """Thread-safe Google Photos API client complying with 2025/2026 scope rules."""

    def __init__(self, config_mgr: ConfigManager) -> None:
        self.config_mgr = config_mgr
        self._token_lock = threading.RLock()
        # Google Photos docs mandate strictly serial batchCreate calls per user
        self._batch_create_lock = threading.Lock()
        self._ssl_ctx = ssl.create_default_context()
        # Indirection so tests can avoid real sleeps.
        self._sleep = time.sleep
        self._token_endpoint = (
            os.environ.get("PB_GOOGLE_OAUTH_TOKEN_URL") or GOOGLE_TOKEN_ENDPOINT
        ).strip()
        self._library_base = (
            os.environ.get("PB_GOOGLE_LIBRARY_BASE_URL") or f"https://{LIBRARY_API_HOST}"
        ).strip().rstrip("/")
        self._picker_base = (
            os.environ.get("PB_GOOGLE_PICKER_BASE_URL") or PICKER_API_BASE
        ).strip().rstrip("/")
        if os.environ.get("PB_FAST_RETRY") == "1":
            self._sleep = lambda _s: None

    def connection_status(self) -> Dict[str, Any]:
        cfg = self.config_mgr.load().get("google_oauth", {})
        tokens = self.config_mgr.load_google_tokens()
        has_creds = bool(cfg.get("client_id") and cfg.get("client_secret"))
        has_refresh = bool(tokens.get("refresh_token") or tokens.get("access_token"))
        return {
            "configured_credentials": has_creds,
            "authorized": has_refresh,
            "scopes": tokens.get("scope", "").split() if tokens.get("scope") else [],
            "expires_at": tokens.get("expires_at"),
            "redirect_uri": cfg.get("redirect_uri", "http://localhost:18680/oauth/google/callback"),
            "auto_upload_enabled": bool(cfg.get("auto_upload_enabled", True)),
        }

    def build_authorization_url(self) -> Dict[str, str]:
        cfg = self.config_mgr.load().get("google_oauth", {})
        client_id = (cfg.get("client_id") or "").strip()
        redirect_uri = (cfg.get("redirect_uri") or "http://localhost:18680/oauth/google/callback").strip()
        if not client_id:
            raise GooglePhotosError("請先填寫並儲存 Google Cloud OAuth Client ID 同 Client Secret。")

        code_verifier = _b64url_nopad(secrets.token_bytes(32))
        code_challenge = _b64url_nopad(hashlib.sha256(code_verifier.encode("ascii")).digest())
        state = secrets.token_urlsafe(24)

        self.config_mgr.save_pkce_state(
            {
                "state": state,
                "code_verifier": code_verifier,
                "redirect_uri": redirect_uri,
                "created_ts": int(time.time()),
            }
        )

        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(REQUIRED_SCOPES),
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        url = f"{GOOGLE_AUTH_ENDPOINT}?{urllib.parse.urlencode(params)}"
        return {"auth_url": url, "state": state, "redirect_uri": redirect_uri}

    def exchange_code_or_url(self, code_or_url: str, expected_state_check: bool = True) -> Dict[str, Any]:
        """
        Accept either a raw authorization code OR a full redirected callback URL
        (e.g. http://localhost:18680/oauth/google/callback?code=...&state=...),
        so users accessing fnOS via a private LAN IP can complete OAuth without errors.
        """
        raw = (code_or_url or "").strip()
        if not raw:
            raise GooglePhotosError("授權碼或回調網址不能為空。")

        if raw.startswith("/"):
            # Request path from the direct callback handler ("/oauth/google/callback?code=...").
            # Without a scheme+host the old fallback parsed "/oauth/...?code" as the query key
            # and never found `code`, so the automatic callback always failed.
            raw = f"http://localhost{raw}"
        code = raw
        returned_state: Optional[str] = None
        if raw.startswith(("http://", "https://")) or "code=" in raw:
            parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://localhost/?{raw.lstrip('?')}")
            qs = urllib.parse.parse_qs(parsed.query)
            if "error" in qs:
                raise GooglePhotosError(f"Google 授權被拒絕：{qs['error'][0]}")
            if "code" not in qs or not qs["code"][0]:
                raise GooglePhotosError("喺貼上嘅網址入面搵唔到 code= 參數。")
            code = qs["code"][0]
            returned_state = qs.get("state", [None])[0]

        pkce = self.config_mgr.load_pkce_state()
        if expected_state_check and returned_state and pkce.get("state"):
            if returned_state != pkce["state"]:
                raise GooglePhotosError("OAuth state 驗證不符，請重新點擊「產生 Google 授權連結」。")

        cfg = self.config_mgr.load().get("google_oauth", {})
        client_id = (cfg.get("client_id") or "").strip()
        client_secret = (cfg.get("client_secret") or "").strip()
        redirect_uri = pkce.get("redirect_uri") or (
            cfg.get("redirect_uri") or "http://localhost:18680/oauth/google/callback"
        ).strip()

        if not client_id or not client_secret:
            raise GooglePhotosError("缺少 Google OAuth Client ID 或 Client Secret。")

        form: Dict[str, str] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        }
        if pkce.get("code_verifier"):
            form["code_verifier"] = pkce["code_verifier"]

        token_resp = self._post_form(self._token_endpoint, form)
        now = int(time.time())
        expires_in = int(token_resp.get("expires_in", 3600))
        existing = self.config_mgr.load_google_tokens()

        saved = {
            "access_token": token_resp["access_token"],
            "refresh_token": token_resp.get("refresh_token") or existing.get("refresh_token", ""),
            "token_type": token_resp.get("token_type", "Bearer"),
            "scope": token_resp.get("scope", " ".join(REQUIRED_SCOPES)),
            "expires_at": now + expires_in,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.config_mgr.save_google_tokens(saved)
        # PKCE verifier/state are single-use: drop them so a captured callback URL can't be replayed.
        try:
            self.config_mgr.save_pkce_state({})
        except OSError:
            pass
        return self.connection_status()

    def get_valid_access_token(self) -> str:
        with self._token_lock:
            tokens = self.config_mgr.load_google_tokens()
            if not tokens:
                raise GooglePhotosError("尚未連結 Google Photos OAuth 帳號。")

            now = int(time.time())
            access_token = tokens.get("access_token", "")
            expires_at = int(tokens.get("expires_at", 0) or 0)
            if access_token and expires_at - now > 120:
                return access_token

            refresh_token = tokens.get("refresh_token", "")
            if not refresh_token:
                raise GooglePhotosError("Google Access Token 已過期且無 Refresh Token，請重新授權。")

            cfg = self.config_mgr.load().get("google_oauth", {})
            form = {
                "client_id": (cfg.get("client_id") or "").strip(),
                "client_secret": (cfg.get("client_secret") or "").strip(),
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
            resp = self._post_form(self._token_endpoint, form)
            tokens["access_token"] = resp["access_token"]
            tokens["expires_at"] = int(time.time()) + int(resp.get("expires_in", 3600))
            if resp.get("scope"):
                tokens["scope"] = resp["scope"]
            tokens["updated_at"] = datetime.now(timezone.utc).isoformat()
            self.config_mgr.save_google_tokens(tokens)
            return tokens["access_token"]

    def _invalidate_access_token(self, used_token: str) -> None:
        """
        Called after Google answered 401 for `used_token` (revoked / clock skew). Mark it expired so
        the next get_valid_access_token() refreshes -- but only if no other thread already did.
        """
        with self._token_lock:
            tokens = self.config_mgr.load_google_tokens()
            if tokens and tokens.get("access_token") == used_token:
                tokens["expires_at"] = 0
                self.config_mgr.save_google_tokens(tokens)

    # --- Library API (appendonly upload) ---

    def upload_file_bytes(self, file_path: Path, mime_type: str) -> str:
        """
        Stream raw media bytes from disk to POST https://photoslibrary.googleapis.com/v1/uploads
        without buffering large videos in RAM. Returns raw uploadToken string.
        """
        if not file_path.is_file():
            raise GooglePhotosError(f"檔案不存在：{file_path}")

        file_size = file_path.stat().st_size
        backoff = 30.0
        auth_retried = False
        attempts = 3
        attempt = 0
        lib_parsed = urllib.parse.urlparse(self._library_base)
        lib_scheme = (lib_parsed.scheme or "https").lower()
        lib_host = lib_parsed.hostname or LIBRARY_API_HOST
        lib_port = lib_parsed.port
        lib_prefix = lib_parsed.path.rstrip("/")
        while attempt < attempts:
            attempt += 1
            token = self.get_valid_access_token()
            if lib_scheme == "http":
                conn: http.client.HTTPConnection = http.client.HTTPConnection(
                    lib_host, lib_port or 80, timeout=300
                )
            else:
                conn = http.client.HTTPSConnection(
                    lib_host, lib_port or 443, timeout=300, context=self._ssl_ctx
                )
            try:
                conn.putrequest("POST", f"{lib_prefix}/v1/uploads")
                conn.putheader("Authorization", f"Bearer {token}")
                conn.putheader("Content-Type", "application/octet-stream")
                conn.putheader("Content-Length", str(file_size))
                conn.putheader("X-Goog-Upload-Content-Type", mime_type)
                conn.putheader("X-Goog-Upload-Protocol", "raw")
                conn.endheaders()

                with file_path.open("rb") as fh:
                    while True:
                        chunk = fh.read(131072)
                        if not chunk:
                            break
                        conn.send(chunk)

                resp = conn.getresponse()
                body = resp.read().decode("utf-8", errors="replace").strip()
                if 200 <= resp.status < 300 and body:
                    return body
                if resp.status == 401 and not auth_retried:
                    auth_retried = True
                    attempts += 1  # the auth refresh retry does not consume a backoff attempt
                    self._invalidate_access_token(token)
                    continue
                if resp.status in (429, 500, 502, 503, 504) and attempt < attempts:
                    self._sleep(_retry_delay(resp.getheader("Retry-After"), backoff))
                    backoff *= 2
                    continue
                raise GooglePhotosError(f"Google byte upload HTTP {resp.status}: {body[:300]}")
            except (OSError, http.client.HTTPException) as exc:
                # Connection reset / timeout mid-stream: the raw upload is idempotent, so retry.
                if attempt < attempts:
                    self._sleep(min(backoff, 10.0))
                    backoff *= 2
                    continue
                raise GooglePhotosError(f"Google byte upload 網絡錯誤：{exc}") from exc
            finally:
                conn.close()
        raise GooglePhotosError("Google byte upload 重試超時。")

    def batch_create_media_items(
        self, uploaded_tokens: List[Tuple[int, str, str]]
    ) -> Dict[int, Tuple[bool, str]]:
        """
        Create media items serially (up to 50 items per batch).
        uploaded_tokens: list of (asset_id, upload_token, filename).
        Returns {asset_id: (is_success, media_item_id_or_error)}.
        """
        results: Dict[int, Tuple[bool, str]] = {}
        if not uploaded_tokens:
            return results

        with self._batch_create_lock:
            for i in range(0, len(uploaded_tokens), 50):
                chunk = uploaded_tokens[i : i + 50]
                payload = {
                    "newMediaItems": [
                        {
                            "simpleMediaItem": {
                                "uploadToken": up_tok,
                                "fileName": fname[:255],
                            }
                        }
                        for (_, up_tok, fname) in chunk
                    ]
                }
                try:
                    resp = self._api_json(
                        "POST",
                        f"{self._library_base}/v1/mediaItems:batchCreate",
                        payload,
                    )
                except GooglePhotosError as exc:
                    if not results:
                        raise
                    # Earlier chunks were already created on Google: keep their success results
                    # (otherwise the caller marks them failed and re-uploads -> duplicates).
                    for asset_id, _, _ in uploaded_tokens[i:]:
                        results[asset_id] = (False, f"batchCreate 中斷：{exc}")
                    break
                item_results = resp.get("newMediaItemResults", [])
                # Map by uploadToken when Google echoes it (robust against re-ordering);
                # fall back to positional mapping otherwise.
                by_token: Dict[str, Dict[str, Any]] = {}
                for ir in item_results:
                    if isinstance(ir, dict) and ir.get("uploadToken"):
                        by_token.setdefault(str(ir["uploadToken"]), ir)
                for idx, (asset_id, up_tok, _) in enumerate(chunk):
                    ir = by_token.get(up_tok)
                    if ir is None:
                        if by_token or idx >= len(item_results):
                            results[asset_id] = (False, "batchCreate missing item result")
                            continue
                        ir = item_results[idx]
                    st = ir.get("status") or {}
                    code = int(st.get("code", 0) or 0)
                    media_item = ir.get("mediaItem") or {}
                    if code == 0 and media_item.get("id"):
                        results[asset_id] = (True, str(media_item["id"]))
                    else:
                        msg = st.get("message") or f"gRPC status code {code}"
                        results[asset_id] = (False, msg)
        return results

    # --- Picker API v1 (photospicker.googleapis.com) ---

    def create_picker_session(self) -> Dict[str, Any]:
        req_id = str(uuid.uuid4())
        url = f"{self._picker_base}/sessions?requestId={urllib.parse.quote(req_id)}"
        resp = self._api_json("POST", url, {})
        session_id = resp.get("id")
        picker_uri = resp.get("pickerUri")
        if not session_id or not picker_uri:
            raise GooglePhotosError(f"建立 Picker Session 失敗：{resp}")
        polling = resp.get("pollingConfig") or {}
        poll_sec = _parse_duration_seconds(polling.get("pollInterval"), 5.0)
        return {
            "session_id": session_id,
            "picker_uri": picker_uri,
            "picker_uri_autoclose": picker_uri.rstrip("/") + "/autoclose",
            "media_items_set": bool(resp.get("mediaItemsSet", False)),
            "poll_interval_sec": poll_sec,
        }

    def get_picker_session(self, session_id: str) -> Dict[str, Any]:
        url = f"{self._picker_base}/sessions/{urllib.parse.quote(session_id)}"
        resp = self._api_json("GET", url)
        polling = resp.get("pollingConfig") or {}
        return {
            "session_id": resp.get("id", session_id),
            "picker_uri": resp.get("pickerUri", ""),
            "media_items_set": bool(resp.get("mediaItemsSet", False)),
            "poll_interval_sec": _parse_duration_seconds(polling.get("pollInterval"), 5.0),
        }

    def delete_picker_session(self, session_id: str) -> None:
        url = f"{self._picker_base}/sessions/{urllib.parse.quote(session_id)}"
        try:
            self._api_json("DELETE", url)
        except GooglePhotosError:
            pass

    def list_picked_items(self, session_id: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            params = {"sessionId": session_id, "pageSize": "100"}
            if page_token:
                params["pageToken"] = page_token
            url = f"{self._picker_base}/mediaItems?{urllib.parse.urlencode(params)}"
            resp = self._api_json("GET", url)
            batch = resp.get("mediaItems") or []
            items.extend(batch)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def download_picked_item(
        self, item: Dict[str, Any], import_root: Path
    ) -> Tuple[Path, str, int, str]:
        """
        Download a PickedMediaItem using authenticated baseUrl (=d for PHOTO, =dv for VIDEO)
        into <import_root>/YYYY/MM/<filename>.
        Returns (final_path, sha256_hex, size_bytes, create_time).
        """
        item_type = (item.get("type") or "PHOTO").upper()
        create_time = item.get("createTime") or ""
        mfile = item.get("mediaFile") or {}
        base_url = mfile.get("baseUrl")
        if not base_url:
            raise GooglePhotosError(f"PickedMediaItem {item.get('id')} 缺少 baseUrl")

        mime_type = (mfile.get("mimeType") or "image/jpeg").lower()
        fallback_ext = MIME_TO_EXT.get(mime_type, ".bin")
        filename = mfile.get("filename") or f"{item.get('id', 'picked')}{fallback_ext}"

        if item_type == "VIDEO":
            vmeta = (mfile.get("mediaFileMetadata") or {}).get("videoMetadata") or {}
            pstatus = vmeta.get("processingStatus")
            if pstatus and pstatus not in ("READY", "UNSPECIFIED"):
                raise GooglePhotosError(f"Google 雲端影片仍在處理中 ({pstatus})，稍後再試：{filename}")
            dl_url = f"{base_url}=dv"
        else:
            dl_url = f"{base_url}=d"

        # Group into YYYY/MM subfolder based on createTime when available
        sub_dir = import_root
        if re.match(r"^\d{4}-\d{2}", create_time):
            sub_dir = import_root / create_time[:4] / create_time[5:7]

        token = self.get_valid_access_token()
        req = urllib.request.Request(
            dl_url,
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": "fn-photo-bridge/0.1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=300, context=self._ssl_ctx) as resp:
                final_path, sha256_hex, size_bytes = atomic_write_stream(
                    resp, sub_dir, filename, captured_rfc3339=create_time
                )
                return final_path, sha256_hex, size_bytes, create_time
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            raise GooglePhotosError(f"下載 Picker 相片失敗 HTTP {exc.code}: {err_body}") from exc

    # --- Internal HTTP helpers ---

    def _post_form(self, url: str, data: Dict[str, str]) -> Dict[str, Any]:
        encoded = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=encoded,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30, context=self._ssl_ctx) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
            raise GooglePhotosError(f"OAuth Token 請求失敗 ({exc.code}): {detail}") from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise GooglePhotosError(f"OAuth Token 請求網絡錯誤：{exc}") from exc

    def _api_json(
        self, method: str, url: str, payload: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        backoff = 30.0
        auth_retried = False
        idempotent = method.upper() in ("GET", "DELETE")
        attempts = 3
        attempt = 0
        while attempt < attempts:
            attempt += 1
            token = self.get_valid_access_token()
            body_bytes = None
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if payload is not None:
                body_bytes = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"

            req = urllib.request.Request(url, data=body_bytes, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60, context=self._ssl_ctx) as resp:
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400]
                if exc.code == 401 and not auth_retried:
                    # Access token revoked / expired early: force one refresh and retry.
                    auth_retried = True
                    attempts += 1
                    self._invalidate_access_token(token)
                    continue
                if exc.code in (429, 500, 502, 503, 504) and attempt < attempts:
                    self._sleep(_retry_delay(exc.headers.get("Retry-After") if exc.headers else None, backoff))
                    backoff *= 2
                    continue
                raise GooglePhotosError(f"Google API {method} {exc.code}: {detail}") from exc
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                # Network blips: only auto-retry idempotent calls (a timed-out batchCreate may
                # already have created items -> retrying would duplicate them).
                if idempotent and attempt < attempts:
                    self._sleep(min(backoff, 10.0))
                    backoff *= 2
                    continue
                raise GooglePhotosError(f"Google API {method} 網絡錯誤：{exc}") from exc
            except ValueError as exc:
                raise GooglePhotosError(f"Google API {method} 回應唔係有效 JSON：{exc}") from exc
        raise GooglePhotosError(f"Google API {method} 重試失敗。")
