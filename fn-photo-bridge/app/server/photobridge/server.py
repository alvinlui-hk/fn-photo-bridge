"""Multi-threaded HTTP server for PhotoBridge Web UI, Admin API, and Phase 2 iCloud Agent API."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import html
import http.client
import http.cookies
import json
import logging
import mimetypes
import os
import re
import secrets
import socketserver
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from . import __version__
from .config import ConfigManager
from .db import LedgerDB
from .diagnostics import collect_runtime_diagnostics
from .engine import SyncEngine
from .gphotos import GooglePhotosClient, GooglePhotosError
from .icloud import ICloudPullManager
from .shared_album import extract_shared_album_token
from .thumbs import ThumbService

logger = logging.getLogger("photobridge.server")

MAX_JSON_BODY = 2 * 1024 * 1024
MAX_PROXY_BODY = 1 * 1024 * 1024
PIN_COOKIE_NAME = "pb_pin_auth"
# Brute-force guard for the (often 4-6 digit) admin PIN reachable over the LAN.
PIN_FAIL_WINDOW_SEC = 300.0
PIN_FAIL_MAX = 15
PIN_LOCKOUT_SEC = 300.0
DEFAULT_GATEWAY_PREFIX = "/app/fn-photo-bridge"


class BadRequest(ValueError):
    """Client error whose message is safe to show to the user."""


def _is_ascii_uint(val: Any) -> bool:
    s = str(val).strip() if val is not None else ""
    return bool(s) and s.isascii() and s.isdigit()


def _normalize_gateway_prefix(raw_prefix: str) -> str:
    cleaned = (raw_prefix or "").strip()
    if not cleaned or cleaned == "/":
        return ""
    return "/" + cleaned.strip("/")


class PhotoBridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    is_gateway_socket = False

    def __init__(
        self,
        server_address: tuple[str, int],
        www_dir: Path,
        config_mgr: ConfigManager,
        db: LedgerDB,
        gphotos: GooglePhotosClient,
        icloud: ICloudPullManager,
        engine: SyncEngine,
        gateway_prefix: str = DEFAULT_GATEWAY_PREFIX,
    ) -> None:
        self.www_dir = Path(www_dir).resolve()
        self.config_mgr = config_mgr
        self.db = db
        self.gphotos = gphotos
        self.icloud = icloud
        self.engine = engine
        self.gateway_prefix = _normalize_gateway_prefix(gateway_prefix)
        self.is_gateway_socket = False
        self.thumbs = ThumbService(
            var_dir=config_mgr.var_dir,
            db=db,
            cloudkit=engine.cloudkit,
            on_need_index_refresh=engine.trigger_icloud_index_refresh_async,
        )
        # Per-process secret used to derive the PIN cookie (restart => cookie re-issued).
        self.cookie_secret = secrets.token_bytes(32)
        self._pin_fail_lock = threading.Lock()
        self._pin_failures: Dict[str, List[float]] = {}
        self._pin_lockout_until: Dict[str, float] = {}
        # Single-flight guards for long-running admin actions (double-click / overlapping tabs).
        self._op_locks: Dict[str, threading.Lock] = {}
        self._op_locks_guard = threading.Lock()
        # Serialises approve / restore / dismiss so two requests can't act on the same row.
        self.deletion_lock = threading.Lock()
        super().__init__(server_address, PhotoBridgeRequestHandler)

    def op_lock(self, name: str) -> threading.Lock:
        with self._op_locks_guard:
            lk = self._op_locks.get(name)
            if lk is None:
                lk = threading.Lock()
                self._op_locks[name] = lk
            return lk

    # --- PIN brute-force throttling ---

    def pin_locked_for(self, client_ip: str) -> float:
        with self._pin_fail_lock:
            until = self._pin_lockout_until.get(client_ip, 0.0)
            remaining = until - time.monotonic()
            if remaining <= 0 and until:
                self._pin_lockout_until.pop(client_ip, None)
            return max(0.0, remaining)

    def record_pin_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._pin_fail_lock:
            fails = [t for t in self._pin_failures.get(client_ip, []) if now - t < PIN_FAIL_WINDOW_SEC]
            fails.append(now)
            if len(fails) >= PIN_FAIL_MAX:
                self._pin_lockout_until[client_ip] = now + PIN_LOCKOUT_SEC
                fails = []
            self._pin_failures[client_ip] = fails
            # Bound memory if many distinct clients probe the port.
            if len(self._pin_failures) > 1024:
                for ip in list(self._pin_failures)[:512]:
                    self._pin_failures.pop(ip, None)

    def record_pin_success(self, client_ip: str) -> None:
        with self._pin_fail_lock:
            self._pin_failures.pop(client_ip, None)


def create_unix_gateway_server(
    socket_path: Path,
    shared_from: PhotoBridgeHTTPServer,
) -> socketserver.BaseServer:
    """
    Create a multi-threaded Unix Domain Socket HTTP server for fnOS Unified Gateway
    that shares state, single-flight locks, and thumbnail cache with the TCP server.
    """
    if not hasattr(socketserver, "UnixStreamServer"):
        raise OSError("Unix domain sockets are not supported on this platform.")

    resolved_sock = Path(socket_path)
    resolved_sock.parent.mkdir(parents=True, exist_ok=True)
    if resolved_sock.exists() or resolved_sock.is_symlink():
        resolved_sock.unlink()

    class PhotoBridgeUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        is_gateway_socket = True

        def __init__(self) -> None:
            self.socket_file = resolved_sock
            self.server_name = "fnos-gateway-unix"
            self.server_port = 0
            self.www_dir = shared_from.www_dir
            self.config_mgr = shared_from.config_mgr
            self.db = shared_from.db
            self.gphotos = shared_from.gphotos
            self.icloud = shared_from.icloud
            self.engine = shared_from.engine
            self.thumbs = shared_from.thumbs
            self.gateway_prefix = shared_from.gateway_prefix
            self.cookie_secret = shared_from.cookie_secret
            self._pin_fail_lock = shared_from._pin_fail_lock
            self._pin_failures = shared_from._pin_failures
            self._pin_lockout_until = shared_from._pin_lockout_until
            self._op_locks = shared_from._op_locks
            self._op_locks_guard = shared_from._op_locks_guard
            self.deletion_lock = shared_from.deletion_lock
            super().__init__(str(resolved_sock), PhotoBridgeRequestHandler)

        def op_lock(self, name: str) -> threading.Lock:
            return shared_from.op_lock(name)

        def pin_locked_for(self, client_ip: str) -> float:
            return shared_from.pin_locked_for(client_ip)

        def record_pin_failure(self, client_ip: str) -> None:
            shared_from.record_pin_failure(client_ip)

        def record_pin_success(self, client_ip: str) -> None:
            shared_from.record_pin_success(client_ip)

        def server_close(self) -> None:
            super().server_close()
            with contextlib.suppress(OSError):
                if self.socket_file.exists() or self.socket_file.is_symlink():
                    self.socket_file.unlink()

    return PhotoBridgeUnixHTTPServer()


class PhotoBridgeRequestHandler(BaseHTTPRequestHandler):
    server: PhotoBridgeHTTPServer

    def address_string(self) -> str:
        ca = self.client_address
        if isinstance(ca, tuple) and ca:
            return str(ca[0])
        return "unix-gateway"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep access logs concise
        return

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        for name, value in getattr(self, "_extra_headers", []):
            self.send_header(name, value)
        self._extra_headers = []
        self._headers_finished = True
        super().end_headers()

    def _safe_write(self, body: bytes) -> None:
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # Browser navigated away / closed the tab mid-response.
            self.close_connection = True

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._safe_write(body)

    def _send_html(self, html_body: str, status: int = 200) -> None:
        body = html_body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self._safe_write(body)

    def _content_length(self, limit: int) -> int:
        raw = (self.headers.get("Content-Length") or "0").strip() or "0"
        if not raw.isdigit():
            raise BadRequest("Content-Length 無效")
        length = int(raw)
        if length > limit:
            self.close_connection = True  # don't try to drain a huge body
            raise BadRequest("Request body too large")
        return length

    def _read_json_body(self) -> Dict[str, Any]:
        length = self._content_length(MAX_JSON_BODY)
        if length <= 0:
            return {}
        try:
            raw = self.rfile.read(length).decode("utf-8")
            data = json.loads(raw) if raw.strip() else {}
        except UnicodeDecodeError as exc:
            raise BadRequest("Request body 唔係 UTF-8") from exc
        except ValueError as exc:
            raise BadRequest(f"JSON 格式錯誤（第 {getattr(exc, 'lineno', '?')} 行）") from exc
        return data if isinstance(data, dict) else {}

    # --- Admin auth (optional PIN) & CSRF ---

    def _gateway_identity(self) -> Optional[Dict[str, Any]]:
        """
        Return fnOS Unified Gateway user context ONLY when the request arrived over the local
        Unix Domain Socket. Requests on TCP port 18680 NEVER trust X-Trim-* headers.
        """
        if not getattr(self.server, "is_gateway_socket", False):
            return None
        uid = (self.headers.get("X-Trim-Userid") or "").strip()
        uname = (self.headers.get("X-Trim-Username") or "").strip()
        raw_admin = (self.headers.get("X-Trim-Isadmin") or "").strip().lower()
        if not uid and not uname:
            return None
        return {
            "uid": uid,
            "username": uname,
            "is_admin": raw_admin == "true",
        }

    def _auth_context_payload(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        gw = self._gateway_identity()
        on_gw_sock = bool(getattr(self.server, "is_gateway_socket", False))
        pin_set = bool(str((cfg.get("security") or {}).get("admin_pin") or "").strip())
        return {
            "via_gateway": on_gw_sock or (gw is not None),
            "gateway_uid": gw["uid"] if gw else "",
            "gateway_username": gw["username"] if gw else "",
            "is_admin": (gw["is_admin"] if gw else False) if on_gw_sock else True,
            "pin_configured": pin_set,
        }

    def _require_gateway_admin(self, as_html: bool = False) -> bool:
        """
        Enforce X-Trim-Isadmin: true for dangerous / state-mutating operations when accessed
        through the fnOS Unified Gateway. Direct TCP port requests are guarded by _check_admin_pin.
        """
        if not getattr(self.server, "is_gateway_socket", False):
            return True
        gw = self._gateway_identity()
        if gw is not None and gw["is_admin"]:
            return True
        msg = "此操作需要飛牛系統管理員權限（X-Trim-Isadmin: true）"
        if as_html:
            self._send_html(f"<h3>{html.escape(msg)}</h3>", status=HTTPStatus.FORBIDDEN)
        else:
            self._send_json(
                {"error": msg, "admin_required": True},
                status=HTTPStatus.FORBIDDEN,
            )
        return False

    def _pin_cookie_value(self, pin: str) -> str:
        return hmac.new(self.server.cookie_secret, pin.encode("utf-8"), hashlib.sha256).hexdigest()

    def _cookie_pin_ok(self, pin: str) -> bool:
        raw = self.headers.get("Cookie") or ""
        if PIN_COOKIE_NAME not in raw:
            return False
        try:
            jar = http.cookies.SimpleCookie()
            jar.load(raw)
        except http.cookies.CookieError:
            return False
        morsel = jar.get(PIN_COOKIE_NAME)
        if morsel is None:
            return False
        return hmac.compare_digest(morsel.value.encode("utf-8"), self._pin_cookie_value(pin).encode("utf-8"))

    def _check_admin_pin(self, allow_cookie: bool = False) -> bool:
        if getattr(self.server, "is_gateway_socket", False):
            # Fail-closed on app.sock: every API/webui call over the Unix socket MUST carry
            # fnOS Unified Gateway identity headers (X-Trim-Userid / X-Trim-Username).
            return self._gateway_identity() is not None
        if self._gateway_identity() is not None:
            # Session already authenticated by fnOS Unified Gateway before forwarding to app.sock.
            return True
        cfg = self.server.config_mgr.load()
        pin = str((cfg.get("security") or {}).get("admin_pin") or "").strip()
        if not pin:
            return True
        self._pin_lockout_remaining = 0.0
        client_ip = self.address_string()
        remaining = self.server.pin_locked_for(client_ip)
        if remaining > 0:
            self._pin_lockout_remaining = remaining
            return False
        provided = (self.headers.get("X-Admin-Pin") or "").strip()
        if provided and hmac.compare_digest(pin.encode("utf-8"), provided.encode("utf-8")):
            self.server.record_pin_success(client_ip)
            if not self._cookie_pin_ok(pin):
                # Lets plain <img src="api/media/thumb?..."> and <a href="icloud-webui/"> requests
                # authenticate cleanly when a PIN is set. SameSite=Strict => never sent cross-site.
                self._extra_headers = getattr(self, "_extra_headers", []) + [
                    (
                        "Set-Cookie",
                        f"{PIN_COOKIE_NAME}={self._pin_cookie_value(pin)}; Path=/; "
                        "HttpOnly; SameSite=Strict",
                    )
                ]
            return True
        if allow_cookie and self._cookie_pin_ok(pin):
            return True
        if provided:
            # Only count real guesses; an empty header (e.g. a stale tab polling) isn't a guess.
            self.server.record_pin_failure(client_ip)
        return False

    def _send_pin_required(self, as_html: bool = False) -> None:
        if getattr(self.server, "is_gateway_socket", False) and self._gateway_identity() is None:
            msg = "需要經由飛牛統一網關登入訪問（缺少 X-Trim-Userid 認證標頭）"
            if as_html:
                self._send_html(f"<h3>{html.escape(msg)}</h3>", status=HTTPStatus.UNAUTHORIZED)
            else:
                self._send_json(
                    {"error": msg, "gateway_auth_required": True},
                    status=HTTPStatus.UNAUTHORIZED,
                )
            return
        remaining = getattr(self, "_pin_lockout_remaining", 0.0)
        if remaining > 0:
            mins = max(1, int(remaining // 60) + 1)
            msg = f"PIN 錯誤次數過多，請 {mins} 分鐘後再試"
            if as_html:
                self._send_html(f"<h3>{html.escape(msg)}</h3>", status=HTTPStatus.TOO_MANY_REQUESTS)
            else:
                self._send_json(
                    {"error": msg, "pin_required": True, "locked": True},
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                )
            return
        if as_html:
            self._send_html("<h3>需要管理員 PIN 解鎖後先可打開 iCloud 登入頁</h3>", status=401)
        else:
            self._send_json(
                {"error": "需要輸入管理員 PIN 碼", "pin_required": True},
                status=HTTPStatus.UNAUTHORIZED,
            )

    def _origin_matches_host(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True  # same-origin navigations / non-browser clients
        if origin == "null":
            return False
        parsed = urllib.parse.urlsplit(origin)
        default_port = {"http": 80, "https": 443}.get(parsed.scheme)

        def _norm(netloc: str, dport: Optional[int]) -> str:
            netloc = netloc.strip().lower()
            if dport and netloc.endswith(f":{dport}"):
                netloc = netloc[: -len(f":{dport}")]
            return netloc

        origin_host = _norm(parsed.netloc, default_port)
        candidates = [self.headers.get("Host") or ""]
        candidates += [h for h in (self.headers.get("X-Forwarded-Host") or "").split(",") if h.strip()]
        return any(origin_host == _norm(c, default_port) for c in candidates)

    def _csrf_ok(self, require_json: bool) -> bool:
        """
        Block cross-site state-changing requests. Admin endpoints are often PIN-less on a home LAN,
        so any web page the user visits could otherwise POST to http://<nas>:18680/api/... (e.g.
        approve every pending iCloud deletion). Requiring application/json forces a CORS
        preflight, which this server never grants.
        """
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs == "cross-site":
            return False
        if require_json:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                return False
            return True
        if sfs in ("same-origin", "same-site", "none"):
            return True
        if self._origin_matches_host():
            return True
        # On plain-HTTP LAN access through fnOS Unified Gateway -> unix:app.sock, browsers omit
        # Sec-Fetch-Site and the internal reverse proxy may rewrite Host to localhost/unix-socket
        # without X-Forwarded-Host. Because the gateway already verified the NAS session and we
        # enforced X-Trim-Isadmin: true, allow same-LAN non-null Origin when Host is local-only.
        if getattr(self.server, "is_gateway_socket", False) and self._gateway_identity() is not None:
            origin = (self.headers.get("Origin") or "").strip()
            host_hdr = (self.headers.get("Host") or "").split(":", 1)[0].strip().lower()
            if origin and origin != "null" and not self.headers.get("X-Forwarded-Host"):
                if host_hdr in ("", "localhost", "127.0.0.1", "unix", "app.sock"):
                    return True
        return False

    def _check_icloud_agent_auth(self) -> bool:
        cfg = self.server.config_mgr.load()
        ic_agent = cfg.get("icloud_push_agent") or {}
        if not ic_agent.get("enabled", False):
            return False
        expected = (ic_agent.get("agent_token") or "").strip()
        if not expected:
            return False
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return False
        provided = auth[7:].strip()
        return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))

    def _public_settings(self, cfg: Dict[str, Any], include_agent_token: bool = True) -> Dict[str, Any]:
        masked = json.loads(json.dumps(cfg))
        gp = masked.setdefault("google_oauth", {})
        secret = gp.get("client_secret", "")
        if secret:
            gp["client_secret_masked"] = (
                secret[:4] + "••••••••" + secret[-3:] if len(secret) > 8 else "••••••••"
            )
            gp["client_secret"] = ""
        sec = masked.setdefault("security", {})
        sec["has_pin"] = bool(sec.get("admin_pin", ""))
        sec["admin_pin"] = ""
        p2 = masked.setdefault("icloud_push_agent", {})
        raw_tok = str(p2.get("agent_token") or "")
        p2["has_agent_token"] = bool(raw_tok)
        if not include_agent_token:
            p2["agent_token"] = ""
        return masked

    def _send_internal_error(self, exc: BaseException) -> None:
        logger.exception("Unhandled error serving %s %s", self.command, urllib.parse.urlsplit(self.path).path)
        if getattr(self, "_headers_finished", False):
            self.close_connection = True
            return
        try:
            self._send_json(
                {"error": f"伺服器內部錯誤（{type(exc).__name__}），詳情請睇插件日誌"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )
        except OSError:
            self.close_connection = True

    def do_GET(self) -> None:
        self._headers_finished = False
        try:
            self._do_GET()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001 - last-resort guard: never drop the socket silently
            self._send_internal_error(exc)

    def do_POST(self) -> None:
        self._headers_finished = False
        try:
            self._do_POST()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001
            self._send_internal_error(exc)

    def _do_GET(self) -> None:
        routed = self._resolve_routed_path(allow_slash_redirect=True)
        if routed is None:
            return
        path, qs, req_prefix, inner_raw_path = routed

        # 1) Direct Google OAuth browser callback
        if path == "/oauth/google/callback":
            self._handle_oauth_callback(qs, inner_raw_path=inner_raw_path)
            return

        # 2) Health endpoint
        if path == "/api/health":
            self._send_json({"ok": True, "version": __version__})
            return

        # 3) Phase 2 iCloud Push Agent endpoints (Bearer token auth)
        if path == "/api/v1/agent/icloud/pending":
            if not self._check_icloud_agent_auth():
                self._send_json(
                    {"error": "Unauthorized or Phase 2 iCloud Push Agent API is disabled."},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return
            raw_limit = (qs.get("limit", ["10"])[0] or "10").strip()
            limit = max(1, min(50, int(raw_limit))) if _is_ascii_uint(raw_limit) else 10
            agent_name = (qs.get("agent", ["mac-photokit-agent"])[0] or "mac-photokit-agent")[:64]
            cfg = self.server.config_mgr.load()
            try:
                ttl = max(1, int((cfg.get("icloud_push_agent") or {}).get("claim_ttl_min", 30)))
            except (TypeError, ValueError):
                ttl = 30
            tasks = self.server.db.claim_icloud_push_tasks(
                agent_name=agent_name, limit=limit, claim_ttl_min=ttl
            )
            self._send_json({"tasks": tasks})
            return

        if path.startswith("/api/v1/agent/icloud/file/"):
            if not self._check_icloud_agent_auth():
                self._send_json({"error": "Unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            raw_id = path.rsplit("/", 1)[-1]
            if not _is_ascii_uint(raw_id) or int(raw_id) <= 0:
                self._send_json({"error": "Invalid asset id"}, status=HTTPStatus.BAD_REQUEST)
                return
            self._stream_agent_asset_file(int(raw_id))
            return

        # 4) Admin Web Console API
        if path == "/icloud-webui" or path.startswith("/icloud-webui/"):
            if not self._check_admin_pin(allow_cookie=True):
                self._send_pin_required(as_html=True)
                return
            if not self._require_gateway_admin(as_html=True):
                return
            eff_prefix = self._effective_proxy_prefix(req_prefix)
            if path == "/icloud-webui":
                parsed_q = urllib.parse.urlparse(inner_raw_path).query
                target = f"{eff_prefix}/icloud-webui/" + (f"?{parsed_q}" if parsed_q else "")
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._proxy_icloud_webui("GET", inner_raw_path, None, req_prefix=eff_prefix)
            return

        if path == "/api/media/thumb":
            if not self._check_admin_pin(allow_cookie=True):
                self._send_pin_required()
                return
            self._handle_media_thumb(qs)
            return

        if path.startswith("/api/"):
            if not self._check_admin_pin():
                self._send_pin_required()
                return
            self._handle_admin_get(path, qs)
            return

        # 5) Static Frontend Assets
        self._serve_static(path)

    def _do_POST(self) -> None:
        routed = self._resolve_routed_path(allow_slash_redirect=False)
        if routed is None:
            return
        path, _qs, req_prefix, inner_raw_path = routed

        # Phase 2 iCloud Push Agent ACK
        if path == "/api/v1/agent/icloud/ack":
            if not self._check_icloud_agent_auth():
                self._send_json({"error": "Unauthorized"}, status=HTTPStatus.UNAUTHORIZED)
                return
            try:
                body = self._read_json_body()
                queue_id = int(body["queue_id"])
                success = bool(body.get("success", False))
                ok = self.server.db.ack_icloud_push_task(
                    queue_id=queue_id,
                    success=success,
                    icloud_local_identifier=body.get("icloud_local_identifier"),
                    icloud_master_identifier=body.get("icloud_master_identifier"),
                    error_msg=body.get("error"),
                )
                if not ok:
                    self._send_json({"error": "queue_id not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True})
            except BadRequest as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except (KeyError, TypeError, ValueError) as exc:
                self._send_json({"error": f"請求參數錯誤：{exc}"}, status=HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                logger.exception("Agent ACK failed")
                self._send_json({"error": f"ACK 處理失敗：{type(exc).__name__}"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if path.startswith("/api/"):
            if not self._check_admin_pin():
                self._send_pin_required()
                return
            if not self._require_gateway_admin():
                return
            if not self._csrf_ok(require_json=True):
                self._send_json(
                    {"error": "已拒絕跨站請求（需要 Content-Type: application/json 嘅同源請求）"},
                    status=HTTPStatus.FORBIDDEN,
                )
                return
            self._handle_admin_post(path)
            return

        if path == "/icloud-webui" or path.startswith("/icloud-webui/"):
            if not self._check_admin_pin(allow_cookie=True):
                self._send_pin_required(as_html=True)
                return
            if not self._require_gateway_admin(as_html=True):
                return
            if not self._csrf_ok(require_json=False):
                self._send_html("<h3>已拒絕跨站請求</h3>", status=HTTPStatus.FORBIDDEN)
                return
            try:
                length = self._content_length(MAX_PROXY_BODY)
            except BadRequest as exc:
                self._send_html(f"<h3>{html.escape(str(exc))}</h3>", status=HTTPStatus.BAD_REQUEST)
                return
            raw_body = self.rfile.read(length) if length > 0 else b""
            eff_prefix = self._effective_proxy_prefix(req_prefix)
            self._proxy_icloud_webui("POST", inner_raw_path, raw_body, req_prefix=eff_prefix)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def _effective_proxy_prefix(self, req_prefix: str) -> str:
        if req_prefix:
            return req_prefix
        if getattr(self.server, "is_gateway_socket", False):
            fwd = _normalize_gateway_prefix(self.headers.get("X-Forwarded-Prefix") or "")
            return fwd or getattr(self.server, "gateway_prefix", "") or ""
        return ""

    def _resolve_routed_path(
        self, allow_slash_redirect: bool
    ) -> Optional[tuple[str, Dict[str, List[str]], str, str]]:
        parsed = urllib.parse.urlparse(self.path)
        raw_path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        gw_prefix = getattr(self.server, "gateway_prefix", "") or ""

        if gw_prefix and raw_path == gw_prefix:
            if allow_slash_redirect:
                target = f"{gw_prefix}/" + (f"?{parsed.query}" if parsed.query else "")
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            inner_raw = "/" + (f"?{parsed.query}" if parsed.query else "")
            return "/", qs, gw_prefix, inner_raw

        if gw_prefix and raw_path.startswith(gw_prefix + "/"):
            inner_path = raw_path[len(gw_prefix) :]
            inner_raw = self.path[len(gw_prefix) :]
            return inner_path, qs, gw_prefix, inner_raw

        return raw_path, qs, "", self.path

    def _handle_admin_get(self, path: str, qs: Dict[str, list[str]]) -> None:
        if path == "/api/status":
            cfg = self.server.config_mgr.load()
            rt = self.server.engine.runtime_state()
            ic_st = self.server.icloud.status()
            gp_st = self.server.gphotos.connection_status()
            counts = self.server.db.get_lightweight_status_counts()
            ck_ready = self.server.engine.cloudkit.is_ready()

            watch_dir_str = str(cfg.get("icloud_watch_dir") or "").strip()
            watch_ok = bool(watch_dir_str and Path(watch_dir_str).is_dir())

            del_counts = counts["icloud_delete_counts"]
            q_counts = counts["icloud_queue_counts"]
            gp_counts = counts["gphotos_counts"]
            pending_del = int(del_counts.get("pending_approval", 0)) + int(del_counts.get("failed", 0))
            pending_push = int(q_counts.get("pending", 0)) + int(q_counts.get("claimed", 0))
            failed_push = int(q_counts.get("failed", 0))

            dl_prog = ic_st.get("download_progress") or {}
            ic_pulling = bool(ic_st.get("daemon_running") and dl_prog.get("phase") == "downloading")
            if not rt["is_syncing"] and ic_pulling:
                rt = {
                    **rt,
                    "active_flow": "icloud_to_fnos",
                    "phase_label": f"正在由 iCloud 下載原檔 ({dl_prog.get('downloaded', 0)}/{dl_prog.get('total', '?')})",
                    "phase_progress_pct": int(dl_prog.get("percent") or 25),
                }

            self._send_json(
                {
                    "version": __version__,
                    "auth_context": self._auth_context_payload(cfg),
                    "runtime": rt,
                    "connections": {
                        "icloud": {
                            "cloudkit_ready": ck_ready,
                            "daemon_running": bool(ic_st.get("daemon_running")),
                            "daemon_pid": ic_st.get("daemon_pid"),
                            "apple_id": (cfg.get("icloud_managed") or {}).get("apple_id", ""),
                            "pull_mode": cfg.get("icloud_pull_mode", "external_folder"),
                            "download_progress": dl_prog if dl_prog else None,
                            "auth_state": str(((ic_st.get("live_auth") or {}).get("state")) or ""),
                            "indexed_count": counts["icloud_indexed_count"],
                            "indexed_at": counts["icloud_indexed_at"],
                        },
                        "fnos": {
                            "total_assets": counts["total_assets"],
                            "total_bytes": counts["total_bytes"],
                            "watch_dir_ok": watch_ok,
                        },
                        "gphotos": {
                            "authorized": bool(gp_st.get("authorized")),
                            "auto_upload_enabled": bool((cfg.get("google_oauth") or {}).get("auto_upload_enabled", True)),
                            "uploaded_count": int(gp_counts.get("uploaded", 0)) + int(gp_counts.get("imported", 0)),
                            "pending_count": int(gp_counts.get("pending", 0)),
                            "failed_count": int(gp_counts.get("failed", 0)),
                        },
                    },
                    "badges": {
                        "pending_deletes": pending_del,
                        "pending_icloud_pushes": pending_push,
                        "failed_icloud_pushes": failed_push,
                    },
                }
            )
            return

        if path == "/api/diagnostics":
            ic_st = self.server.icloud.status()
            idx_st = self.server.db.get_icloud_index_stats()
            rt = self.server.engine.runtime_state()
            idx_st["is_indexing"] = rt.get("is_indexing_icloud", False)
            idx_st["last_error"] = rt.get("last_icloud_index_error")
            diag = collect_runtime_diagnostics(
                var_dir=self.server.config_mgr.var_dir,
                icloudpd_pid=ic_st.get("daemon_pid"),
                thumb_cache_stats=self.server.thumbs.cache_stats(),
                icloud_index_stats=idx_st,
            )
            self._send_json(diag)
            return

        if path == "/api/overview":
            cfg = self.server.config_mgr.load()
            auth_ctx = self._auth_context_payload(cfg)
            ic_payload = self.server.icloud.status()
            if not auth_ctx["is_admin"]:
                ic_payload = {**ic_payload, "recent_logs": []}
            self._send_json(
                {
                    "version": __version__,
                    "auth_context": auth_ctx,
                    "runtime": self.server.engine.runtime_state(),
                    "stats": self.server.db.get_dashboard_stats(),
                    "google": self.server.gphotos.connection_status(),
                    "icloud": ic_payload,
                    "cloudkit_ready": self.server.engine.cloudkit.is_ready(),
                    "shared_albums": self.server.db.list_shared_album_streams(),
                    "fnos_paths": self.server.config_mgr.discover_fnos_paths(),
                    "settings": self._public_settings(cfg, include_agent_token=auth_ctx["is_admin"]),
                }
            )
            return

        if path == "/api/icloud-queue":
            raw_push_limit = (qs.get("push_limit", ["60"])[0] or "60").strip()
            push_limit = max(1, min(200, int(raw_push_limit))) if _is_ascii_uint(raw_push_limit) else 60
            raw_del_limit = (qs.get("del_limit", ["120"])[0] or "120").strip()
            del_limit = max(1, min(200, int(raw_del_limit))) if _is_ascii_uint(raw_del_limit) else 120
            raw_del_offset = (qs.get("del_offset", ["0"])[0] or "0").strip()
            del_offset = max(0, int(raw_del_offset)) if _is_ascii_uint(raw_del_offset) else 0
            del_status = (qs.get("del_status", [""])[0] or "").strip()

            items = self.server.db.list_icloud_queue_preview(limit=push_limit)
            del_items = self.server.db.list_icloud_delete_queue(
                status_filter=del_status or None,
                limit=del_limit,
                offset=del_offset,
            )
            cnt_info = self.server.db.count_icloud_delete_queue(status_filter=del_status or None)
            del_total = int(cnt_info["total_filtered"])
            cfg = self.server.config_mgr.load()
            auth_ctx = self._auth_context_payload(cfg)
            pub_agent_cfg = dict(cfg.get("icloud_push_agent") or {})
            pub_agent_cfg["has_agent_token"] = bool(pub_agent_cfg.get("agent_token"))
            if not auth_ctx["is_admin"]:
                pub_agent_cfg["agent_token"] = ""
            self._send_json(
                {
                    "agent_config": pub_agent_cfg,
                    "bidirectional_config": cfg.get("icloud_bidirectional", {}),
                    "cloudkit_ready": self.server.engine.cloudkit.is_ready(),
                    "circuit_breaker": self.server.engine.runtime_state().get("circuit_breaker"),
                    "items": items,
                    "delete_items": del_items,
                    "delete_total": del_total,
                    "delete_offset": del_offset,
                    "delete_limit": del_limit,
                    "delete_has_more": (del_offset + len(del_items)) < del_total,
                    "delete_counts": cnt_info["by_status"],
                }
            )
            return

        if path == "/api/google/picker/status":
            if not self._require_gateway_admin():
                return
            sid = (qs.get("session_id", [""])[0] or "").strip()
            if not sid:
                self._send_json({"error": "缺少 session_id"}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                st = self.server.engine.check_and_import_picker_session(sid)
                self._send_json(st)
            except GooglePhotosError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
            except OSError as exc:
                self._send_json({"error": f"查詢 Picker 狀態網絡錯誤：{exc}"}, status=HTTPStatus.BAD_GATEWAY)
            return

        self._send_json({"error": "Unknown API endpoint"}, status=HTTPStatus.NOT_FOUND)

    @contextlib.contextmanager
    def _single_flight(self, name: str) -> Iterator[bool]:
        """Yield True if this request owns the named long-running operation, False if busy."""
        lk = self.server.op_lock(name)
        acquired = lk.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                lk.release()

    def _send_busy(self) -> None:
        self._send_json(
            {"error": "相同操作已經喺背景執行緊，請等佢完成後再試。", "busy": True},
            status=HTTPStatus.CONFLICT,
        )

    @staticmethod
    def _validate_settings_paths(body: Dict[str, Any]) -> None:
        """Directory settings must be absolute: relative paths would resolve against the daemon CWD."""
        for key in ("icloud_watch_dir", "google_import_dir"):
            if key in body:
                val = str(body.get(key) or "").strip()
                if val and not os.path.isabs(val):
                    raise BadRequest(f"{key} 必須係絕對路徑（例如 /vol1/1000/Photos），而家係：{val}")
                if "\x00" in val:
                    raise BadRequest(f"{key} 含有無效字元")
        if "fnos_photo_dirs" in body:
            dirs = body.get("fnos_photo_dirs")
            if isinstance(dirs, str):
                dirs = dirs.splitlines()
            if dirs is not None and not isinstance(dirs, list):
                raise BadRequest("fnos_photo_dirs 必須係路徑清單")
            for d in dirs or []:
                val = str(d or "").strip()
                if val and (not os.path.isabs(val) or "\x00" in val):
                    raise BadRequest(f"飛牛相冊目錄必須係絕對路徑：{val}")

    def _shared_albums_root(self) -> Path:
        cfg = self.server.config_mgr.load()
        ic_dir = str(cfg.get("icloud_watch_dir") or "").strip()
        if not ic_dir:
            # Path("").resolve() would silently write into the daemon's working directory.
            raise BadRequest("請先喺第 3 分頁設定 iCloud 原檔目錄，再使用共享相簿功能。")
        return Path(ic_dir).resolve() / "SharedAlbums"

    def _handle_admin_post(self, path: str) -> None:
        try:
            body = self._read_json_body()
        except BadRequest as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        try:
            if path == "/api/settings":
                self._validate_settings_paths(body)
                current = self.server.config_mgr.load()
                # Preserve masked secrets when left blank in UI
                if "google_oauth" in body and isinstance(body["google_oauth"], dict):
                    if not body["google_oauth"].get("client_secret"):
                        body["google_oauth"]["client_secret"] = (current.get("google_oauth") or {}).get(
                            "client_secret", ""
                        )
                if "security" in body and isinstance(body["security"], dict):
                    if body["security"].get("clear_pin"):
                        body["security"]["admin_pin"] = ""
                    elif not body["security"].get("admin_pin"):
                        body["security"]["admin_pin"] = (current.get("security") or {}).get("admin_pin", "")
                    body["security"].pop("clear_pin", None)
                # The agent bearer token is only changed via /api/icloud-agent/rotate-token.
                if isinstance(body.get("icloud_push_agent"), dict):
                    body["icloud_push_agent"].pop("agent_token", None)

                updated = self.server.config_mgr.save(body)
                # If managed icloudpd is running and CLI-affecting pull parameters changed,
                # restart (or stop) the daemon so instant switches take effect immediately.
                if self.server.icloud.status().get("daemon_running"):
                    old_icm = current.get("icloud_managed") or {}
                    new_icm = updated.get("icloud_managed") or {}
                    cli_keys = (
                        "apple_id",
                        "download_adjusted",
                        "sync_shared_library",
                        "shared_libraries",
                        "recent_limit",
                        "adp_web_access",
                        "include_hidden_album",
                    )
                    cli_changed = (
                        current.get("icloud_watch_dir") != updated.get("icloud_watch_dir")
                        or current.get("icloud_pull_mode") != updated.get("icloud_pull_mode")
                        or any(old_icm.get(k) != new_icm.get(k) for k in cli_keys)
                    )
                    if cli_changed:
                        if updated.get("icloud_pull_mode") != "managed_cli":
                            with contextlib.suppress(Exception):
                                self.server.icloud.stop_managed_daemon(user_initiated=True)
                        else:
                            with contextlib.suppress(Exception):
                                self.server.icloud.stop_managed_daemon(user_initiated=False)
                                self.server.icloud.start_managed_daemon()
                new_pin = str((updated.get("security") or {}).get("admin_pin") or "").strip()
                if new_pin:
                    self._extra_headers = getattr(self, "_extra_headers", []) + [
                        (
                            "Set-Cookie",
                            f"{PIN_COOKIE_NAME}={self._pin_cookie_value(new_pin)}; Path=/; "
                            "HttpOnly; SameSite=Strict",
                        )
                    ]
                self._send_json({"ok": True, "settings": self._public_settings(updated)})
                return

            if path == "/api/sync/trigger":
                started = self.server.engine.trigger_sync_async("manual")
                self._send_json(
                    {
                        "ok": True,
                        "started": started,
                        "message": "已啟動背景同步任務！" if started else "同步任務已經喺背景執行緊。",
                    }
                )
                return

            if path == "/api/google/retry-failed":
                count = self.server.db.retry_failed_gphotos()
                self._send_json({"ok": True, "reset_count": count})
                return

            if path == "/api/google/oauth/start":
                res = self.server.gphotos.build_authorization_url()
                self._send_json(res)
                return

            if path == "/api/google/oauth/exchange":
                code_or_url = str(body.get("code_or_url", ""))
                st = self.server.gphotos.exchange_code_or_url(code_or_url)
                self._send_json({"ok": True, "google": st})
                return

            if path == "/api/google/oauth/disconnect":
                self.server.config_mgr.clear_google_tokens()
                self._send_json({"ok": True, "google": self.server.gphotos.connection_status()})
                return

            if path == "/api/google/picker/start":
                sess = self.server.engine.start_picker_flow()
                self._send_json(sess)
                return

            if path == "/api/icloud/install-venv":
                started = self.server.icloud.install_icloudpd_async()
                self._send_json({"ok": True, "started": started})
                return

            if path == "/api/icloud/start-daemon":
                st = self.server.icloud.start_managed_daemon()
                self._send_json({"ok": True, "icloud": st})
                return

            if path == "/api/icloud/stop-daemon":
                st = self.server.icloud.stop_managed_daemon(user_initiated=True)
                self._send_json({"ok": True, "icloud": st})
                return

            if path == "/api/icloud/submit-password":
                pwd = str(body.get("password", ""))
                self.server.icloud.submit_webui_password(pwd)
                self._send_json({"ok": True, "icloud": self.server.icloud.status()})
                return

            if path == "/api/icloud/submit-mfa":
                code = str(body.get("code", ""))
                self.server.icloud.submit_webui_mfa_code(code)
                self._send_json({"ok": True, "icloud": self.server.icloud.status()})
                return

            if path == "/api/icloud/resume-now":
                self.server.icloud.trigger_webui_resume()
                self._send_json({"ok": True, "icloud": self.server.icloud.status()})
                return

            if path == "/api/icloud/discover-libraries":
                with self._single_flight("icloud-discover") as owned:
                    if not owned:
                        self._send_busy()
                        return
                    res = self.server.icloud.discover_libraries(
                        cloudkit_client=self.server.engine.cloudkit
                    )
                self._send_json({"ok": True, **res})
                return

            if path == "/api/icloud/sync-albums":
                with self._single_flight("icloud-sync-albums") as owned:
                    if not owned:
                        self._send_busy()
                        return
                    res = self.server.icloud.sync_personal_albums_folders(
                        skip_filenames=self.server.db.get_pending_delete_filenames(),
                        cloudkit_client=self.server.engine.cloudkit,
                    )
                self._send_json({"ok": True, **res})
                return

            if path == "/api/shared-albums/add":
                raw_url = str(body.get("url") or body.get("url_or_token") or "")
                custom_label = str(body.get("label") or body.get("custom_label") or "").strip()[:120]
                ic_root = self._shared_albums_root()
                token, canonical_url = extract_shared_album_token(raw_url)
                with self._single_flight("shared-albums") as owned:
                    if not owned:
                        self._send_busy()
                        return
                    row = self.server.db.add_shared_album_stream(token, canonical_url, custom_label)
                    sync_res = self.server.engine.shared_albums.sync_stream(row, ic_root)
                self.server.engine.trigger_sync_async("manual")
                self._send_json(
                    {
                        "ok": True,
                        "stream": row,
                        "sync": sync_res,
                        "sync_result": sync_res,
                        "shared_albums": self.server.db.list_shared_album_streams(),
                    }
                )
                return

            if path == "/api/shared-albums/remove":
                token = str(body.get("token", "")).strip()
                removed = self.server.db.remove_shared_album_stream(token)
                self._send_json(
                    {
                        "ok": removed,
                        "shared_albums": self.server.db.list_shared_album_streams(),
                    }
                )
                return

            if path == "/api/shared-albums/sync":
                ic_root = self._shared_albums_root()
                with self._single_flight("shared-albums") as owned:
                    if not owned:
                        self._send_busy()
                        return
                    res = self.server.engine.shared_albums.sync_all_enabled(ic_root)
                self.server.engine.trigger_sync_async("manual")
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "shared_albums": self.server.db.list_shared_album_streams(),
                    }
                )
                return

            if path == "/api/icloud-agent/rotate-token":
                new_tok = secrets.token_hex(24)
                updated = self.server.config_mgr.save(
                    {"icloud_push_agent": {"agent_token": new_tok}}
                )
                self._send_json(
                    {"ok": True, "agent_token": updated["icloud_push_agent"]["agent_token"]}
                )
                return

            if path == "/api/icloud/push-now":
                try:
                    max_items = max(1, min(200, int(body.get("max_items", 30) or 30)))
                except (TypeError, ValueError):
                    max_items = 30
                with self._single_flight("icloud-push") as owned:
                    if not owned:
                        self._send_busy()
                        return
                    self.server.db.sync_icloud_push_queue()
                    res = self.server.engine.run_icloud_uploads_batch(max_items=max_items)
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "items": self.server.db.list_icloud_queue_preview(limit=60),
                    }
                )
                return

            if path == "/api/icloud/retry-failed-push":
                cnt = self.server.db.retry_failed_icloud_pushes()
                self._send_json(
                    {
                        "ok": True,
                        "reset_count": cnt,
                        "items": self.server.db.list_icloud_queue_preview(limit=60),
                    }
                )
                return

            if path == "/api/icloud/deletions/approve":
                raw_ids = body.get("del_ids") or []
                if not isinstance(raw_ids, list):
                    raise BadRequest("del_ids 必須係數字清單")
                del_ids = [int(str(x).strip()) for x in raw_ids if _is_ascii_uint(x) and int(str(x).strip()) > 0]
                approve_all = body.get("approve_all") is True
                if not del_ids and not approve_all:
                    raise BadRequest("請先揀選要刪除嘅項目")
                with self._deletion_guard() as owned:
                    if not owned:
                        self._send_busy()
                        return
                    res = self.server.engine.approve_icloud_deletions(
                        del_ids=del_ids, approve_all=approve_all
                    )
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "delete_items": self.server.db.list_icloud_delete_queue(limit=120),
                    }
                )
                return

            if path == "/api/icloud/deletions/restore":
                raw_ids = body.get("del_ids")
                restore_all = body.get("restore_all") is True
                if raw_ids is not None or restore_all:
                    if raw_ids is not None and not isinstance(raw_ids, list):
                        raise BadRequest("del_ids 必須係數字清單")
                    del_ids = [int(str(x).strip()) for x in (raw_ids or []) if _is_ascii_uint(x) and int(str(x).strip()) > 0]
                    if not del_ids and not restore_all:
                        raise BadRequest("請先揀選要救回嘅相片")
                    with self._deletion_guard() as owned:
                        if not owned:
                            self._send_busy()
                            return
                        res = self.server.engine.restore_icloud_deletions(
                            del_ids=del_ids, restore_all=restore_all
                        )
                else:
                    del_id = self._body_del_id(body)
                    with self._deletion_guard() as owned:
                        if not owned:
                            self._send_busy()
                            return
                        item = self.server.db.get_icloud_delete_item(del_id)
                        if item and item.get("status") == "restored_local":
                            raise BadRequest("呢筆記錄已經救回咗，唔使重複操作。")
                        single_res = self.server.engine.restore_icloud_deletion(del_id)
                        res = {"restored_count": 1, "failed": 0, "errors": [], **single_res}
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "delete_items": self.server.db.list_icloud_delete_queue(limit=120),
                    }
                )
                return

            if path == "/api/icloud/deletions/dismiss":
                raw_ids = body.get("del_ids")
                dismiss_all = body.get("dismiss_all") is True
                if raw_ids is not None or dismiss_all:
                    if raw_ids is not None and not isinstance(raw_ids, list):
                        raise BadRequest("del_ids 必須係數字清單")
                    del_ids = [int(str(x).strip()) for x in (raw_ids or []) if _is_ascii_uint(x) and int(str(x).strip()) > 0]
                    if not del_ids and not dismiss_all:
                        raise BadRequest("請先揀選要忽略嘅項目")
                    with self._deletion_guard() as owned:
                        if not owned:
                            self._send_busy()
                            return
                        res = self.server.engine.dismiss_icloud_deletions(
                            del_ids=del_ids, dismiss_all=dismiss_all
                        )
                else:
                    del_id = self._body_del_id(body)
                    with self._deletion_guard() as owned:
                        if not owned:
                            self._send_busy()
                            return
                        item = self.server.db.get_icloud_delete_item(del_id)
                        if item and item.get("status") not in ("pending_approval", "failed"):
                            # e.g. already deleted on iCloud -> "dismissed" would mislabel the record
                            raise BadRequest("呢筆記錄已經處理咗，唔可以再忽略。")
                        single_res = self.server.engine.dismiss_icloud_deletion(del_id)
                        res = {"dismissed_count": 1, **single_res}
                self._send_json(
                    {
                        "ok": True,
                        **res,
                        "delete_items": self.server.db.list_icloud_delete_queue(limit=120),
                    }
                )
                return

            if path == "/api/icloud/deletions/bypass-circuit-breaker":
                started = self.server.engine.trigger_sync_async(
                    "manual_cb_override", bypass_delete_circuit_breaker=True
                )
                self._send_json(
                    {
                        "ok": True,
                        "started": started,
                        "message": (
                            "已解除本輪防誤刪熔斷並重新掃描載入待審批清單！"
                            if started
                            else "而家有同步任務執行緊，未能解除熔斷；請等佢完成後再撳一次。"
                        ),
                    }
                )
                return

            self._send_json({"error": "Unknown POST endpoint"}, status=HTTPStatus.NOT_FOUND)
        except BadRequest as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            # Domain errors from icloud/gphotos/cloudkit carry user-facing (Cantonese) messages.
            # They never include the submitted password/MFA code, but log type only for safety.
            logger.warning("Admin POST %s failed: %s", path, type(exc).__name__)
            if getattr(self, "_headers_finished", False):
                self.close_connection = True
                return
            self._send_json({"error": str(exc) or type(exc).__name__}, status=HTTPStatus.BAD_REQUEST)

    @staticmethod
    def _body_del_id(body: Dict[str, Any]) -> int:
        raw = body.get("del_id")
        if not _is_ascii_uint(raw) or int(str(raw).strip()) <= 0:
            raise BadRequest("缺少或無效嘅 del_id")
        return int(str(raw).strip())

    @contextlib.contextmanager
    def _deletion_guard(self) -> Iterator[bool]:
        # Serialise (rather than reject) so clicking row A then row B quickly both succeed,
        # while a double-click on the same row is a no-op the second time.
        acquired = self.server.deletion_lock.acquire(timeout=300)
        try:
            yield acquired
        finally:
            if acquired:
                self.server.deletion_lock.release()

    def _handle_oauth_callback(
        self, qs: Dict[str, list[str]], inner_raw_path: Optional[str] = None
    ) -> None:
        if "error" in qs:
            err = html.escape(qs["error"][0])
            self._send_html(
                f"<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                f"<h2>Google 授權未完成</h2><p>錯誤：<code>{err}</code></p>"
                f"<p>請返回飛牛「相片三方同步中樞」介面重試。</p></body></html>",
                status=400,
            )
            return

        # This endpoint is unauthenticated (Google redirects the browser here), so insist on the
        # one-time PKCE state we issued instead of exchanging arbitrary codes.
        returned_state = (qs.get("state", [""])[0] or "").strip()
        expected_state = str(self.server.config_mgr.load_pkce_state().get("state") or "")
        if not expected_state or not returned_state or not hmac.compare_digest(
            expected_state.encode("utf-8"), returned_state.encode("utf-8")
        ):
            self._send_html(
                "<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                "<h2>Google OAuth state 驗證失敗或連結已使用過</h2>"
                "<p>如果你啱啱已經授權成功，可以直接關閉呢頁；否則請返回控制台重新撳「產生 Google 授權連結」。</p>"
                "</body></html>",
                status=400,
            )
            return

        try:
            self.server.gphotos.exchange_code_or_url(
                inner_raw_path or self.path, expected_state_check=True
            )
            self._send_html(
                "<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                "<h2>✅ Google Photos 授權成功！</h2>"
                "<p>你可以關閉呢個分頁，返回飛牛「相片三方同步中樞」控制台。</p>"
                "<script>setTimeout(()=>window.close(),1500);</script></body></html>"
            )
        except Exception as exc:
            err = html.escape(str(exc))
            self._send_html(
                f"<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                f"<h2>Google OAuth 換取 Token 失敗</h2><p><code>{err}</code></p>"
                f"<p>你亦可以複製瀏覽器網址列完整 URL，貼返去插件控制台手動完成換取。</p></body></html>",
                status=400,
            )

    def _proxy_icloud_webui(
        self,
        method: str,
        full_path: str,
        body: Optional[bytes],
        req_prefix: str = "",
    ) -> None:
        """Reverse-proxy /icloud-webui/* to managed icloudpd listening on webui_bind_host:8080."""
        upstream_path = full_path[len("/icloud-webui") :]
        if not upstream_path.startswith("/"):
            upstream_path = "/" + upstream_path
        proxy_base = f"{req_prefix}/icloud-webui"
        bind_host = self.server.icloud.webui_bind_host or "127.0.0.1"
        conn = http.client.HTTPConnection(bind_host, 8080, timeout=15)
        try:
            hdrs = {}
            if self.headers.get("Content-Type"):
                hdrs["Content-Type"] = self.headers["Content-Type"]
            if self.headers.get("Cookie"):
                hdrs["Cookie"] = self.headers["Cookie"]
            if body is not None:
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, upstream_path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type") or "text/html; charset=utf-8"
            loc = resp.getheader("Location")
            set_cookies: List[str] = []
            if hasattr(resp, "headers") and hasattr(resp.headers, "get_all"):
                set_cookies = list(resp.headers.get_all("Set-Cookie") or [])
            elif resp.getheader("Set-Cookie"):
                set_cookies = [resp.getheader("Set-Cookie")]

            if "text/html" in ctype:
                txt = data.decode("utf-8", errors="replace")
                txt = re.sub(
                    r"""\b(action|formaction|href|src|hx-get|hx-post)=(["'])/(?!/)""",
                    rf"\1=\2{proxy_base}/",
                    txt,
                )
                txt = re.sub(
                    r"""\bfetch\(\s*(["'])/(?!/)""",
                    rf"fetch(\1{proxy_base}/",
                    txt,
                )
                data = txt.encode("utf-8")

            self.send_response(resp.status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for sc in set_cookies:
                rewritten_sc = re.sub(
                    r"(?i)(;\s*Path=)/(?=\s*(?:;|$))",
                    rf"\1{proxy_base}/",
                    sc,
                )
                self.send_header("Set-Cookie", rewritten_sc)
            if loc:
                for local_origin in (
                    f"http://{bind_host}:8080",
                    "http://127.0.0.1:8080",
                    "http://localhost:8080",
                ):
                    if loc.startswith(local_origin):
                        loc = loc[len(local_origin) :] or "/"
                        break
                if loc.startswith("/") and not loc.startswith("//"):
                    loc = proxy_base + loc
                self.send_header("Location", loc)
            self.end_headers()
            self._safe_write(data)
        except OSError:
            if getattr(self, "_headers_finished", False):
                self.close_connection = True
                return
            self._send_html(
                "<!doctype html><html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                "<h3>內置 icloudpd 尚未啟動或正在初始化</h3>"
                "<p>請先喺控制台撳「啟動託管 icloudpd」，等 2–3 秒再重新整理呢頁。</p></body></html>",
                status=502,
            )
        finally:
            conn.close()

    def _stream_agent_asset_file(self, asset_id: int) -> None:
        if not self.server.db.is_asset_in_active_push_queue(asset_id):
            self._send_json(
                {"error": "Asset is not in an active iCloud push queue task"},
                status=HTTPStatus.FORBIDDEN,
            )
            return
        asset = self.server.db.get_asset_by_id(asset_id)
        if not asset:
            self._send_json({"error": "Asset not found"}, status=HTTPStatus.NOT_FOUND)
            return
        fpath = Path(asset["abs_path"])
        if not fpath.is_file():
            self._send_json({"error": "File missing on NAS disk"}, status=HTTPStatus.NOT_FOUND)
            return

        size = fpath.stat().st_size
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", asset.get("mime_type") or "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("X-Asset-SHA256", asset.get("sha256") or "")
        disp_name = urllib.parse.quote(asset.get("filename") or fpath.name)
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{disp_name}")
        self.end_headers()
        try:
            with fpath.open("rb") as fh:
                while True:
                    chunk = fh.read(131072)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # agent aborted the download

    def _handle_media_thumb(self, qs: Dict[str, list[str]]) -> None:
        raw_asset = (qs.get("asset_id", [""])[0] or "").strip()
        raw_del = (qs.get("del_id", [""])[0] or "").strip()
        size = (qs.get("size", ["sm"])[0] or "sm").strip().lower()
        if size not in ("sm", "lg"):
            self._send_json({"error": "size must be sm or lg"}, status=HTTPStatus.BAD_REQUEST)
            return
        if bool(raw_asset) == bool(raw_del):
            self._send_json(
                {"error": "Provide exactly one of asset_id or del_id"},
                status=HTTPStatus.BAD_REQUEST,
            )
            return
        if raw_asset and (not _is_ascii_uint(raw_asset) or int(raw_asset) <= 0):
            self._send_json({"error": "asset_id must be a positive integer"}, status=HTTPStatus.BAD_REQUEST)
            return
        if raw_del and (not _is_ascii_uint(raw_del) or int(raw_del) <= 0):
            self._send_json({"error": "del_id must be a positive integer"}, status=HTTPStatus.BAD_REQUEST)
            return

        res = self.server.thumbs.get_thumbnail(
            asset_id=int(raw_asset) if raw_asset else None,
            del_id=int(raw_del) if raw_del else None,
            size=size,
        )
        if res is None:
            self._send_json({"error": "Media record not found"}, status=HTTPStatus.NOT_FOUND)
            return

        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and inm == res.etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", res.etag)
            self.send_header("Cache-Control", f"private, max-age={res.cache_max_age}")
            self.end_headers()
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", res.content_type)
        self.send_header("Content-Length", str(len(res.body)))
        self.send_header("ETag", res.etag)
        self.send_header("X-Thumb-Tier", res.tier)
        self.send_header("Cache-Control", f"private, max-age={res.cache_max_age}")
        self.end_headers()
        self._safe_write(res.body)

    def _serve_static(self, req_path: str) -> None:
        rel = urllib.parse.unquote(req_path).lstrip("/") or "index.html"
        if "\x00" in rel:
            self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
            return
        target = (self.server.www_dir / rel).resolve()
        try:
            target.relative_to(self.server.www_dir)
        except ValueError:
            self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
            return

        if not target.is_file():
            target = self.server.www_dir / "index.html"
            if not target.is_file():
                self._send_json({"error": "UI assets missing"}, status=HTTPStatus.NOT_FOUND)
                return

        ctype, _ = mimetypes.guess_type(target.name)
        ext_low = target.suffix.lower()
        if ext_low in (".js", ".mjs"):
            ctype = "text/javascript"
        elif ext_low == ".svg":
            ctype = "image/svg+xml"
        elif ext_low == ".css":
            ctype = "text/css"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header(
            "Content-Type",
            f"{ctype or 'application/octet-stream'}; charset=utf-8"
            if (ctype or "").startswith(("text/", "application/javascript", "application/json"))
            else (ctype or "application/octet-stream"),
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self._safe_write(body)
