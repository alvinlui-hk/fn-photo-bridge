#!/usr/bin/env python3
"""
v0.5.0 Frozen Black-Box HTTP API & SQLite Contract Test Suite.

IMPORTANT ARCHITECTURAL RULE:
This test suite imports ZERO internal `photobridge.*` modules. It launches the PhotoBridge
daemon as an external OS subprocess (defaulting to `python3 fn-photo-bridge/app/server/main.py`,
or `PHOTOBRIDGE_SERVER_CMD` for the v0.6.0+ Rust binary), communicates exclusively via HTTP
over TCP and fnOS Unified Gateway Unix Domain Sockets (`app.sock`), mocks external Apple and
Google servers over localhost HTTP, and asserts final disk + SQLite (`photobridge.db`) state.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.cookiejar
import json
import os
import re
import shlex
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
WWW_DIR = ROOT / "fn-photo-bridge" / "app" / "www"
MAIN_PY = ROOT / "fn-photo-bridge" / "app" / "server" / "main.py"
MANIFEST_PATH = ROOT / "fn-photo-bridge" / "manifest"


def read_manifest_version() -> str:
    txt = MANIFEST_PATH.read_text(encoding="utf-8")
    m = re.search(r"^version\s*=\s*([^\s]+)", txt, re.M)
    assert m, "Could not parse version from manifest"
    return m.group(1).strip()


def find_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def make_short_quicktime_mov(duration_sec: float = 2.1) -> bytes:
    """Construct a valid ISO-BMFF / QuickTime .MOV header with an mvhd atom (version 0)."""
    ftyp = struct.pack(">I4s4sI", 16, b"ftyp", b"qt  ", 0)
    timescale = 600
    duration_units = int(round(duration_sec * timescale))
    # mvhd v0 payload: 1 byte version + 3 bytes flags + create(4) + mod(4) + scale(4) + dur(4) + rest(80)
    mvhd_payload = struct.pack(">IIII", 0, 0, 0, timescale) + struct.pack(">I", duration_units) + (b"\x00" * 80)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mdat = struct.pack(">I4s", 24, b"mdat") + (b"LIVECLIPDATA1234")
    return ftyp + moov + mdat


def seed_icloudpd_cookie_files(var_dir: Path, apple_id: str, session_token: str = "MOCK_2FA_TOK") -> None:
    """Write standard LWPCookieJar + .session JSON matching pyicloud_ipd on-disk layout."""
    cookie_dir = var_dir / "icloud_cookies"
    cookie_dir.mkdir(parents=True, exist_ok=True)
    slug = "".join(c for c in apple_id.strip() if re.match(r"\w", c))
    jar = http.cookiejar.LWPCookieJar(str(cookie_dir / slug))
    ck = http.cookiejar.Cookie(
        version=0,
        name="X-APPLE-WEBAUTH-TOKEN",
        value="INITIAL_COOKIE",
        port=None,
        port_specified=False,
        domain=".icloud.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=False,
        expires=int(time.time()) + 86400,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )
    jar.set_cookie(ck)
    jar.save(ignore_discard=True, ignore_expires=True)
    (cookie_dir / f"{slug}.session").write_text(
        json.dumps({"session_token": session_token, "trust_token": "TRUST_TOK_01"}),
        encoding="utf-8",
    )


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 client over a Unix Domain Socket (simulating fnOS Unified Gateway -> app.sock)."""

    def __init__(self, socket_path: Path, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class BlackBoxDaemonHarness:
    """Manages an external PhotoBridge server subprocess listening on both TCP and Unix Socket."""

    def __init__(self, base_dir: Path, extra_env: Optional[Dict[str, str]] = None) -> None:
        self.base_dir = base_dir
        self.etc_dir = base_dir / "etc"
        self.var_dir = base_dir / "var"
        self.tmp_dir = base_dir / "tmp"
        self.icloud_dir = base_dir / "ic"
        self.fnos_dir = base_dir / "fn"
        self.gimport_dir = base_dir / "gp"
        for d in (self.etc_dir, self.var_dir, self.tmp_dir, self.icloud_dir, self.fnos_dir, self.gimport_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.sock_path = base_dir / "app.sock"
        self.port = find_free_tcp_port()
        self.gateway_prefix = "/app/fn-photo-bridge"
        self.extra_env = extra_env or {}
        self.proc: Optional[subprocess.Popen[bytes]] = None

    @property
    def db_path(self) -> Path:
        return self.var_dir / "photobridge.db"

    def write_initial_settings(self, overrides: Dict[str, Any]) -> None:
        base_cfg = {
            "icloud_watch_dir": str(self.icloud_dir.resolve()),
            "google_import_dir": str(self.gimport_dir.resolve()),
            "fnos_photo_dirs": [str(self.fnos_dir.resolve())],
            "auto_sync_enabled": False,
            "sync_interval_min": 60,
            "live_photo_policy": "photo_only",
            "icloud_pull_mode": "external_folder",
            "icloud_managed": {
                "apple_id": "contract@example.com",
                "sync_personal_albums": False,
            },
            "icloud_bidirectional": {
                "auto_upload_to_icloud": True,
                "upload_modified_coexist": True,
                "delete_mode": "semi_auto",
                "delete_circuit_breaker": 15,
            },
        }
        base_cfg.update(overrides)
        (self.etc_dir / "settings.json").write_text(
            json.dumps(base_cfg, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def build_cmd(self, extra_flags: Optional[List[str]] = None) -> List[str]:
        custom_cmd = (os.environ.get("PHOTOBRIDGE_SERVER_CMD") or "").strip()
        if custom_cmd:
            cmd = shlex.split(custom_cmd)
        else:
            cmd = [sys.executable, str(MAIN_PY)]
        cmd += [
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--unix-socket",
            str(self.sock_path),
            "--gateway-prefix",
            self.gateway_prefix,
            "--etc",
            str(self.etc_dir),
            "--var",
            str(self.var_dir),
            "--tmp",
            str(self.tmp_dir),
            "--www",
            str(WWW_DIR),
        ]
        if extra_flags:
            cmd += extra_flags
        return cmd

    def run_init_only(
        self,
        pre_upgrade_backup: bool = False,
        apply_wizard_env: bool = False,
        wizard_env: Optional[Dict[str, str]] = None,
    ) -> None:
        flags = ["--apply-wizard-env"] if apply_wizard_env else ["--init-only"]
        if pre_upgrade_backup:
            flags.append("--pre-upgrade-backup")
        env = {**os.environ, "PB_FAST_RETRY": "1", **self.extra_env, **(wizard_env or {})}
        res = subprocess.run(self.build_cmd(flags), env=env, capture_output=True, timeout=15)
        if res.returncode != 0:
            raise AssertionError(f"--init-only failed: {res.stderr.decode('utf-8', 'replace')}")

    def start(self) -> None:
        env = {**os.environ, "PB_FAST_RETRY": "1", **self.extra_env}
        self.proc = subprocess.Popen(
            self.build_cmd(),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 12.0
        last_err = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out = self.proc.stdout.read().decode("utf-8", "replace") if self.proc.stdout else ""
                raise AssertionError(f"Daemon exited early ({self.proc.returncode}):\n{out}")
            try:
                st_tcp, data_tcp, _ = self.tcp_request("GET", "/api/health")
                st_uds, data_uds, _ = self.unix_request("GET", f"{self.gateway_prefix}/api/health")
                if st_tcp == 200 and st_uds == 200 and data_tcp.get("ok") and data_uds.get("ok"):
                    return
            except OSError as exc:
                last_err = str(exc)
            time.sleep(0.08)
        self.stop()
        raise AssertionError(f"Daemon failed to become healthy on TCP + Unix socket: {last_err}")

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
        if self.proc.stdout:
            self.proc.stdout.close()
        self.proc = None

    def tcp_request(
        self,
        method: str,
        path: str,
        body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        raw_bytes: Optional[bytes] = None,
    ) -> Tuple[int, Any, Dict[str, str]]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        return self._send(conn, method, path, body=body, headers=headers, raw_bytes=raw_bytes)

    def unix_request(
        self,
        method: str,
        path: str,
        body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        gateway_user: Optional[Tuple[str, str, bool]] = None,
    ) -> Tuple[int, Any, Dict[str, str]]:
        hdrs = dict(headers or {})
        if gateway_user is not None:
            uid, uname, is_admin = gateway_user
            hdrs["X-Trim-Userid"] = uid
            hdrs["X-Trim-Username"] = uname
            hdrs["X-Trim-Isadmin"] = "true" if is_admin else "false"
        conn = UnixHTTPConnection(self.sock_path, timeout=15)
        return self._send(conn, method, path, body=body, headers=hdrs)

    @staticmethod
    def _send(
        conn: http.client.HTTPConnection,
        method: str,
        path: str,
        body: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
        raw_bytes: Optional[bytes] = None,
    ) -> Tuple[int, Any, Dict[str, str]]:
        try:
            hdrs = dict(headers or {})
            payload: Optional[bytes] = raw_bytes
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif method.upper() == "POST" and raw_bytes is None:
                payload = b"{}"
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            ctype = resp_hdrs.get("content-type", "")
            if "application/json" in ctype:
                parsed: Any = json.loads(raw.decode("utf-8")) if raw else {}
            else:
                parsed = raw
            return resp.status, parsed, resp_hdrs
        finally:
            conn.close()

    def trigger_sync_and_wait(self, via_gateway_admin: bool = False) -> Dict[str, Any]:
        prev_st = self._get_status_unrestricted()
        prev_epoch = (prev_st.get("runtime") or {}).get("last_sync_epoch")

        if via_gateway_admin:
            code, res, _ = self.unix_request(
                "POST",
                f"{self.gateway_prefix}/api/sync/trigger",
                body={},
                gateway_user=("1000", "admin", True),
            )
        else:
            code, res, _ = self.tcp_request("POST", "/api/sync/trigger", body={})
        assert code == 200 and res.get("ok"), f"Sync trigger failed: {code} {res}"

        return self.wait_until_sync_finishes(prev_epoch)

    def wait_until_sync_finishes(self, prev_epoch: Any) -> Dict[str, Any]:
        deadline = time.time() + 20.0
        saw_running_or_changed = False
        while time.time() < deadline:
            st = self._get_status_unrestricted()
            rt = st.get("runtime") or {}
            if rt.get("is_syncing"):
                saw_running_or_changed = True
            if not rt.get("is_syncing") and (
                saw_running_or_changed or (rt.get("last_sync_epoch") and rt.get("last_sync_epoch") != prev_epoch)
            ):
                return st
            time.sleep(0.08)
        raise AssertionError("Timed out waiting for background sync cycle to complete")

    def _get_status_unrestricted(self) -> Dict[str, Any]:
        code, st, _ = self.unix_request(
            "GET",
            f"{self.gateway_prefix}/api/status",
            gateway_user=("1000", "admin", True),
        )
        assert code == 200, f"Status poll failed: {code} {st}"
        return st

    def query_db(self, sql: str, params: Tuple[Any, ...] = ()) -> List[Dict[str, Any]]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()


class V050BlackBoxContractTestSuite(unittest.TestCase):
    """Full black-box contract suite covering all frozen v0.5.0 APIs, Gateway Auth, and 17 Safety Invariants."""

    def _make_short_tempdir(self) -> tempfile.TemporaryDirectory[str]:
        # Keep AF_UNIX path well below macOS 104-byte sun_path limit.
        short_root = "/tmp" if Path("/tmp").is_dir() else None
        return tempfile.TemporaryDirectory(prefix="pb5_", dir=short_root)

    def test_01_gateway_unix_socket_vs_tcp_auth_csrf_and_pin_lockout(self) -> None:
        with self._make_short_tempdir() as td:
            harness = BlackBoxDaemonHarness(Path(td))
            harness.write_initial_settings({})
            harness.start()
            try:
                expected_ver = read_manifest_version()
                code, health, hdrs = harness.tcp_request("GET", "/api/health")
                self.assertEqual(code, 200)
                self.assertEqual(health["version"], expected_ver)
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")

                # Add a sample JPEG so we can also test /api/media/thumb under PIN + Gateway
                (harness.fnos_dir / "PIN_TEST.JPG").write_bytes(b"\xff\xd8\xff\xe0" + b"JPEGDATA" * 30 + b"\xff\xd9")
                harness.trigger_sync_and_wait()
                asset_id = int(harness.query_db("SELECT id FROM media_assets LIMIT 1")[0]["id"])

                # 1) Gateway prefix without trailing slash redirects 302 -> /app/fn-photo-bridge/
                code, _, gw_hdrs = harness.unix_request("GET", "/app/fn-photo-bridge")
                self.assertEqual(code, 302)
                self.assertEqual(gw_hdrs.get("location"), "/app/fn-photo-bridge/")

                # Static UI & new v0.5.0 ES modules load over Unified Gateway prefix
                for asset_path in ("/", "/js/app.js", "/js/gallery.js", "/js/drawers.js"):
                    c_st, raw_b, s_hdrs = harness.unix_request("GET", f"/app/fn-photo-bridge{asset_path}")
                    self.assertEqual(c_st, 200)
                    self.assertGreater(len(raw_b), 40)
                    if asset_path.endswith(".js"):
                        self.assertIn("text/javascript", s_hdrs.get("content-type", ""))

                # 2) Attempt to spoof agent_token via POST /api/settings -> must be ignored
                _, ov0, _ = harness.tcp_request("GET", "/api/overview")
                orig_agent_tok = ov0["settings"]["icloud_push_agent"]["agent_token"]
                code, _, _ = harness.tcp_request(
                    "POST",
                    "/api/settings",
                    body={
                        "security": {"admin_pin": "246810"},
                        "icloud_push_agent": {"agent_token": "SPOOFED_TOKEN"},
                    },
                )
                self.assertEqual(code, 200)

                # Relative path in /api/settings must return 400 BadRequest
                code_rel, _, _ = harness.tcp_request(
                    "POST",
                    "/api/settings",
                    body={"icloud_watch_dir": "relative/not/allowed"},
                    headers={"X-Admin-Pin": "246810"},
                )
                self.assertEqual(code_rel, 400)

                # Cross-site / form-encoded CSRF attempts must return 403 Forbidden
                code_csrf, _, _ = harness.tcp_request(
                    "POST",
                    "/api/icloud/deletions/approve",
                    raw_bytes=b"approve_all=true",
                    headers={
                        "X-Admin-Pin": "246810",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                )
                self.assertEqual(code_csrf, 403)

                code_sfs_csrf, _, _ = harness.tcp_request(
                    "POST",
                    "/api/settings",
                    body={"sync_interval_min": 45},
                    headers={
                        "X-Admin-Pin": "246810",
                        "Sec-Fetch-Site": "cross-site",
                    },
                )
                self.assertEqual(code_sfs_csrf, 403)

                # 3) TCP fallback port MUST reject unauthenticated requests AND MUST NOT trust forged X-Trim-Isadmin!
                code_no_pin, err_no_pin, _ = harness.tcp_request("GET", "/api/overview")
                self.assertEqual(code_no_pin, 401)
                self.assertTrue(err_no_pin.get("pin_required"))

                code_spoof, err_spoof, _ = harness.tcp_request(
                    "POST",
                    "/api/settings",
                    body={"sync_interval_min": 99},
                    headers={
                        "X-Trim-Userid": "1000",
                        "X-Trim-Username": "admin",
                        "X-Trim-Isadmin": "true",
                    },
                )
                self.assertEqual(code_spoof, 401)
                self.assertTrue(err_spoof.get("pin_required"))

                # 3b) Unix Gateway Socket MUST fail closed (401/403) when X-Trim-* headers are missing!
                c_raw_sock_get, err_raw_sock, _ = harness.unix_request(
                    "GET", "/app/fn-photo-bridge/api/overview"
                )
                self.assertEqual(c_raw_sock_get, 401)
                self.assertTrue(err_raw_sock.get("gateway_auth_required"))

                c_raw_sock_post, _, _ = harness.unix_request(
                    "POST", "/app/fn-photo-bridge/api/settings", body={"sync_interval_min": 15}
                )
                self.assertIn(c_raw_sock_post, (401, 403))

                # 4) Unified Gateway Unix Socket: authenticated fnOS non-admin user reads WITHOUT PIN,
                #    receives masked agent_token, and is strictly blocked (403) on all admin mutations!
                code_gw_read, gw_ov, _ = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/api/overview",
                    gateway_user=("1002", "family_member", False),
                )
                self.assertEqual(code_gw_read, 200)
                self.assertTrue(gw_ov["auth_context"]["via_gateway"])
                self.assertEqual(gw_ov["auth_context"]["gateway_username"], "family_member")
                self.assertFalse(gw_ov["auth_context"]["is_admin"])
                self.assertTrue(gw_ov["settings"]["security"]["has_pin"])
                self.assertEqual(gw_ov["settings"]["security"]["admin_pin"], "")
                self.assertTrue(gw_ov["settings"]["icloud_push_agent"]["has_agent_token"])
                self.assertEqual(gw_ov["settings"]["icloud_push_agent"]["agent_token"], "")

                _, gw_q_nonadmin, _ = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/api/icloud-queue",
                    gateway_user=("1002", "family_member", False),
                )
                self.assertEqual(gw_q_nonadmin["agent_config"]["agent_token"], "")
                self.assertTrue(gw_q_nonadmin["agent_config"]["has_agent_token"])

                _, gw_ov_admin, _ = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/api/overview",
                    gateway_user=("1000", "admin", True),
                )
                self.assertEqual(gw_ov_admin["settings"]["icloud_push_agent"]["agent_token"], orig_agent_tok)

                c_pk_forbid, res_pk_forbid, _ = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/api/google/picker/status?session_id=S1",
                    gateway_user=("1002", "family_member", False),
                )
                self.assertEqual(c_pk_forbid, 403)
                self.assertTrue(res_pk_forbid.get("admin_required"))

                # Thumbnail also works over Gateway without PIN
                c_th_gw, th_bytes_gw, _ = harness.unix_request(
                    "GET",
                    f"/app/fn-photo-bridge/api/media/thumb?asset_id={asset_id}&size=sm",
                    gateway_user=("1002", "family_member", False),
                )
                self.assertEqual(c_th_gw, 200)
                self.assertTrue(th_bytes_gw.startswith(b"\xff\xd8"))

                for mut_path, mut_body in (
                    ("/app/fn-photo-bridge/api/settings", {"sync_interval_min": 30}),
                    ("/app/fn-photo-bridge/api/icloud/deletions/approve", {"approve_all": True}),
                    ("/app/fn-photo-bridge/api/icloud/deletions/bypass-circuit-breaker", {}),
                    ("/app/fn-photo-bridge/api/icloud-agent/rotate-token", {}),
                ):
                    c_forbid, res_forbid, _ = harness.unix_request(
                        "POST",
                        mut_path,
                        body=mut_body,
                        gateway_user=("1002", "family_member", False),
                    )
                    self.assertEqual(c_forbid, 403, f"Expected 403 for non-admin on {mut_path}")
                    self.assertTrue(res_forbid.get("admin_required"))

                c_webui_forbid, _, _ = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/icloud-webui/",
                    gateway_user=("1002", "family_member", False),
                )
                self.assertEqual(c_webui_forbid, 403)

                # Gateway admin visiting /app/fn-photo-bridge/icloud-webui (no slash) gets 302 -> .../icloud-webui/
                c_webui_slash, _, webui_hdrs = harness.unix_request(
                    "GET",
                    "/app/fn-photo-bridge/icloud-webui",
                    gateway_user=("1000", "admin", True),
                )
                self.assertEqual(c_webui_slash, 302)
                self.assertEqual(webui_hdrs.get("location"), "/app/fn-photo-bridge/icloud-webui/")

                # Gateway admin (X-Trim-Isadmin: true) CAN mutate settings & rotate agent token without PIN!
                c_admin_ok, res_rot, _ = harness.unix_request(
                    "POST",
                    "/app/fn-photo-bridge/api/icloud-agent/rotate-token",
                    body={},
                    gateway_user=("1000", "admin", True),
                )
                self.assertEqual(c_admin_ok, 200)
                self.assertNotEqual(res_rot["agent_token"], orig_agent_tok)

                # 5) TCP Port PIN unlock -> issues pb_pin_auth cookie -> <img> thumb works via cookie;
                #    15 bad PIN guesses trigger 429 lockout!
                c_pin_ok, _, pin_hdrs = harness.tcp_request(
                    "GET",
                    "/api/status",
                    headers={"X-Admin-Pin": "246810"},
                )
                self.assertEqual(c_pin_ok, 200)
                set_cookie = pin_hdrs.get("set-cookie", "")
                self.assertIn("pb_pin_auth=", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

                c_cookie_th, _, _ = harness.tcp_request(
                    "GET",
                    f"/api/media/thumb?asset_id={asset_id}&size=sm",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(c_cookie_th, 200)

                # Invalid / zero / Unicode superscript asset_id on /api/media/thumb must return 400 (never 500)
                for bad_q in ("asset_id=0", "del_id=0", "asset_id=%C2%B2", "asset_id=1&del_id=1", "size=xl&asset_id=1"):
                    c_bad_th, _, _ = harness.tcp_request(
                        "GET",
                        f"/api/media/thumb?{bad_q}",
                        headers={"Cookie": cookie_pair},
                    )
                    self.assertEqual(c_bad_th, 400, f"Expected 400 for query {bad_q}")

                # Cookie auth is ONLY permitted on /api/media/thumb and /icloud-webui*, NEVER on JSON /api/overview!
                c_cookie_json, _, _ = harness.tcp_request(
                    "GET", "/api/overview", headers={"Cookie": cookie_pair}
                )
                self.assertEqual(c_cookie_json, 401)

                # Rotating admin PIN immediately invalidates the old pb_pin_auth cookie
                c_rot_pin, _, rot_hdrs = harness.tcp_request(
                    "POST",
                    "/api/settings",
                    body={"security": {"admin_pin": "135790"}},
                    headers={"X-Admin-Pin": "246810"},
                )
                self.assertEqual(c_rot_pin, 200)
                c_stale_cookie, _, _ = harness.tcp_request(
                    "GET",
                    f"/api/media/thumb?asset_id={asset_id}&size=sm",
                    headers={"Cookie": cookie_pair},
                )
                self.assertEqual(c_stale_cookie, 401)

                for _ in range(15):
                    c_bad, _, _ = harness.tcp_request(
                        "GET", "/api/status", headers={"X-Admin-Pin": "000000"}
                    )
                    self.assertIn(c_bad, (401, 429))

                c_locked, res_locked, _ = harness.tcp_request(
                    "GET", "/api/status", headers={"X-Admin-Pin": "135790"}
                )
                self.assertEqual(c_locked, 429)
                self.assertTrue(res_locked.get("locked"))
            finally:
                harness.stop()

    def test_02_startup_recovery_unchanged_rescan_live_pairing_and_phase2_agent(self) -> None:
        with self._make_short_tempdir() as td:
            harness = BlackBoxDaemonHarness(Path(td))
            harness.write_initial_settings({"icloud_push_agent": {"enabled": True}})

            # Initialize schema via --init-only, then inject a crashed 'running' sync_run row
            harness.run_init_only(pre_upgrade_backup=True)
            harness.run_init_only(
                apply_wizard_env=True,
                wizard_env={"wizard_sync_interval_min": "45"},
            )
            conn = sqlite3.connect(str(harness.db_path))
            conn.execute(
                "INSERT INTO sync_runs (trigger_type, status, started_at) VALUES ('scheduled', 'running', '2026-01-01T00:00:00+00:00')"
            )
            conn.commit()
            conn.close()
            # Run 4 pre-upgrade backups against populated photobridge.db -> keep=3 retention!
            for _ in range(4):
                time.sleep(0.02)
                harness.run_init_only(pre_upgrade_backup=True)

            harness.start()
            try:
                # Invariant #1: Stale running sync_run recovered to 'interrupted' on startup
                runs = harness.query_db("SELECT status, finished_at FROM sync_runs")
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0]["status"], "interrupted")
                self.assertIsNotNone(runs[0]["finished_at"])

                # Verify pre-upgrade backup keep=3 retention & SQLite backup file presence in /api/diagnostics
                c_diag, diag, _ = harness.tcp_request("GET", "/api/diagnostics")
                self.assertEqual(c_diag, 200)
                backups = diag.get("backups") or []
                self.assertEqual(len(backups), 3)
                self.assertIn("photobridge.db", backups[0]["files"])
                self.assertIn("settings.json", backups[0]["files"])

                # Seed 1 iCloud-origin photo + 1 local Live Photo pair (.JPG + short QuickTime .MOV)
                (harness.icloud_dir / "IC_ORIGIN.JPG").write_bytes(b"\xff\xd8\xff\xe0ICLOUDORIG" * 25 + b"\xff\xd9")
                live_jpg = harness.fnos_dir / "IMG_2026.JPG"
                live_mov = harness.fnos_dir / "IMG_2026_HEVC.MOV"
                live_jpg_bytes = b"\xff\xd8\xff\xe0LIVEPHOTOSTILL" * 25 + b"\xff\xd9"
                live_jpg.write_bytes(live_jpg_bytes)
                live_mov.write_bytes(make_short_quicktime_mov(2.2))

                harness.trigger_sync_and_wait()

                # Invariant #3: iCloud-origin asset is NEVER queued into icloud_push_queue
                push_rows = harness.query_db("SELECT * FROM icloud_push_queue")
                self.assertEqual(len(push_rows), 1)
                self.assertEqual(push_rows[0]["origin_source"], "fnos_local")

                # Invariant #4: Live Photo companion .MOV paired & skipped from Google Photos spam
                mov_row = harness.query_db(
                    "SELECT * FROM media_assets WHERE filename = 'IMG_2026_HEVC.MOV'"
                )[0]
                self.assertEqual(mov_row["live_role"], "live_video")
                self.assertEqual(mov_row["gphotos_status"], "skipped_live_video")

                # Invariant #2: Unchanged rescan preserves updated_at without redundant DB writes
                old_ts = "2024-06-01T00:00:00+00:00"
                conn = sqlite3.connect(str(harness.db_path))
                conn.execute("UPDATE media_assets SET updated_at = ?", (old_ts,))
                conn.commit()
                conn.close()

                harness.trigger_sync_and_wait()
                ts_rows = harness.query_db("SELECT DISTINCT updated_at FROM media_assets")
                self.assertEqual([r["updated_at"] for r in ts_rows], [old_ts])

                # Phase 2 External Agent REST protocol + Invariant #5 (CPLAsset ID isolated from companion .MOV)
                _, ov, _ = harness.tcp_request("GET", "/api/overview")
                agent_tok = ov["settings"]["icloud_push_agent"]["agent_token"]
                self.assertEqual(ov["settings"]["sync_interval_min"], 45)
                # Recent filmstrip excludes live_video companion .MOV
                recent_roles = [a["live_role"] for a in (ov["stats"].get("recent_assets") or [])]
                self.assertNotIn("live_video", recent_roles)

                c_unauth, _, _ = harness.tcp_request("GET", "/api/v1/agent/icloud/pending")
                self.assertEqual(c_unauth, 401)

                c_pend, pend, _ = harness.tcp_request(
                    "GET",
                    "/api/v1/agent/icloud/pending?limit=5&agent=contract-agent",
                    headers={"Authorization": f"Bearer {agent_tok}"},
                )
                self.assertEqual(c_pend, 200)
                self.assertEqual(len(pend["tasks"]), 1)
                task = pend["tasks"][0]
                self.assertTrue(task["is_live_photo_pair"])
                qid = int(task["queue_id"])
                primary_id = int(task["primary_asset"]["id"])

                # Agent token MUST NOT allow downloading an unqueued iCloud-origin asset!
                ic_only_id = int(
                    harness.query_db("SELECT id FROM media_assets WHERE filename = 'IC_ORIGIN.JPG'")[0]["id"]
                )
                c_unq_dl, _, _ = harness.tcp_request(
                    "GET",
                    f"/api/v1/agent/icloud/file/{ic_only_id}",
                    headers={"Authorization": f"Bearer {agent_tok}"},
                )
                self.assertEqual(c_unq_dl, 403)

                c_dl, dl_bytes, dl_hdrs = harness.tcp_request(
                    "GET",
                    f"/api/v1/agent/icloud/file/{primary_id}",
                    headers={"Authorization": f"Bearer {agent_tok}"},
                )
                self.assertEqual(c_dl, 200)
                self.assertEqual(dl_bytes, live_jpg_bytes)
                self.assertEqual(
                    dl_hdrs.get("x-asset-sha256"),
                    hashlib.sha256(live_jpg_bytes).hexdigest(),
                )

                c_ack, ack_res, _ = harness.tcp_request(
                    "POST",
                    "/api/v1/agent/icloud/ack",
                    body={
                        "queue_id": qid,
                        "success": True,
                        "icloud_local_identifier": "CPLAsset-AGENT-01",
                        "icloud_master_identifier": "CPLMaster-AGENT-01",
                    },
                    headers={"Authorization": f"Bearer {agent_tok}"},
                )
                self.assertEqual(c_ack, 200)
                self.assertTrue(ack_res["ok"])

                p_after = harness.query_db("SELECT * FROM media_assets WHERE id = ?", (primary_id,))[0]
                m_after = harness.query_db(
                    "SELECT * FROM media_assets WHERE filename = 'IMG_2026_HEVC.MOV'"
                )[0]
                self.assertEqual(p_after["icloud_local_id"], "CPLAsset-AGENT-01")
                self.assertEqual(p_after["icloud_master_id"], "CPLMaster-AGENT-01")
                self.assertIsNone(m_after["icloud_local_id"])
                self.assertIsNone(m_after["icloud_master_id"])
            finally:
                harness.stop()

    def test_03_mock_apple_cloudkit_shared_albums_gallery_batch_and_circuit_breakers(self) -> None:
        mock_thumb_jpg = b"\xff\xd8\xff\xe0MOCK_CLOUDKIT_JPEG_THUMB_BYTES\xff\xd9"
        shared_photo_jpg = b"\xff\xd8\xff\xe0MOCK_SHARED_ALBUM_PHOTO_BYTES\xff\xd9"

        state: Dict[str, Any] = {
            "port": 0,
            "validate_calls": 0,
            "login_calls": 0,
            "query_503_injected": False,
            "soft_deleted_records": [],
            "uploaded_blobs": {},
            "put_assets": [],
            "sa_330_redirected": False,
            "cloud_records": {},
        }

        def add_cloud_record(asset_id: str, master_id: str, filename: str, size: int, asset_ms: int = 1747267200000) -> None:
            state["cloud_records"][asset_id] = {
                "asset_id": asset_id,
                "master_id": master_id,
                "filename": filename,
                "size": size,
                "asset_ms": asset_ms,
                "is_deleted": 0,
            }

        class MockAppleServer(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _json(self, obj: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.startswith("/thumb/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(mock_thumb_jpg)))
                    self.end_headers()
                    self.wfile.write(mock_thumb_jpg)
                    return
                if self.path.startswith("/sa-blob/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(shared_photo_jpg)))
                    self.end_headers()
                    self.wfile.write(shared_photo_jpg)
                    return
                self._json({"error": "not found"}, 404)

            def do_POST(self) -> None:
                p = int(state["port"])
                base_u = f"http://127.0.0.1:{p}"
                ln = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(ln) if ln > 0 else b""

                if self.path.startswith("/upload-blob/"):
                    uid = self.path.rsplit("/", 1)[-1]
                    state["uploaded_blobs"][uid] = raw_body
                    self._json(
                        {
                            "singleFile": {
                                "fileChecksum": hashlib.sha256(raw_body).hexdigest(),
                                "referenceChecksum": f"REF-{uid}",
                                "receipt": f"RCPT-{uid}",
                                "size": len(raw_body),
                            }
                        }
                    )
                    return

                req_j = json.loads(raw_body.decode("utf-8")) if raw_body else {}

                # Invariant #13: 421 expired cookie -> auto re-auth via /accountLogin
                if "/setup/ws/1/validate" in self.path:
                    state["validate_calls"] += 1
                    if state["validate_calls"] == 1:
                        self._json({"error": "SESSION_EXPIRED"}, status=421)
                        return
                    self._json(
                        {
                            "dsInfo": {"dsid": "99887766"},
                            "webservices": {
                                "ckdatabasews": {"url": f"{base_u}/ck"},
                                "photosupload": {"url": f"{base_u}/pu"},
                            },
                        }
                    )
                    return

                if "/setup/ws/1/accountLogin" in self.path:
                    state["login_calls"] += 1
                    self._json(
                        {
                            "dsInfo": {"dsid": "99887766"},
                            "webservices": {
                                "ckdatabasews": {"url": f"{base_u}/ck"},
                                "photosupload": {"url": f"{base_u}/pu"},
                            },
                        }
                    )
                    return

                # 4-Step PhotosUpload
                if "/pu/photosupload/createUploadUrl" in self.path:
                    urls = {uid: f"{base_u}/upload-blob/{uid}" for uid in (req_j.get("assets") or {})}
                    self._json({"uploadUrls": urls})
                    return

                if "/pu/photosupload/putAsset" in self.path:
                    state["put_assets"].append(req_j)
                    idx = len(state["put_assets"])
                    f_entry = req_j["files"][0]
                    aid = f"CPLAsset-UP-{idx:03d}"
                    mid = f"CPLMaster-UP-{idx:03d}"
                    last_blob = next(reversed(state["uploaded_blobs"].values()), b"")
                    add_cloud_record(aid, mid, f_entry.get("fileName", "UP.JPG"), len(last_blob))
                    self._json(
                        [
                            {
                                "uploadJobId": f"JOB-{idx:03d}",
                                "cplAsset": aid,
                                "cplMaster": mid,
                                "response": {"status": 200},
                            }
                        ]
                    )
                    return

                # CloudKit zones/list
                if "/zones/list" in self.path:
                    if "/shared/" in self.path:
                        self._json({"zones": [{"zoneID": {"zoneName": "SharedSync-FAMILY01"}}]})
                    else:
                        self._json({"zones": [{"zoneID": {"zoneName": "PrimarySync"}}]})
                    return

                # CloudKit records/query
                if "/records/query" in self.path:
                    if not state["query_503_injected"]:
                        state["query_503_injected"] = True
                        self._json({"serverErrorCode": "SERVICE_UNAVAILABLE"}, status=503)
                        return
                    q_obj = req_j.get("query") or {}
                    rtype = q_obj.get("recordType") or ""
                    filters = q_obj.get("filterBy") or []
                    start_rank = next(
                        (
                            int((f.get("fieldValue") or {}).get("value") or 0)
                            for f in filters
                            if isinstance(f, dict) and f.get("fieldName") == "startRank"
                        ),
                        0,
                    )
                    if start_rank > 0:
                        self._json({"records": []})
                        return
                    if rtype == "CPLAlbumByPositionLive":
                        self._json(
                            {
                                "records": [
                                    {
                                        "recordName": "ALB-TRAVEL",
                                        "recordType": "CPLAlbum",
                                        "fields": {
                                            "albumNameEnc": {
                                                "type": "ENCRYPTED_BYTES",
                                                "value": base64.b64encode("Travel".encode("utf-8")).decode("ascii"),
                                            },
                                            "albumType": {"value": 0},
                                        },
                                    }
                                ]
                            }
                        )
                        return
                    if rtype == "CPLContainerRelationLiveByAssetDate":
                        alb_recs = []
                        for aid_k in ("ASS-JAN", "ASS-MAY"):
                            rec = state["cloud_records"][aid_k]
                            alb_recs.append(
                                {
                                    "recordName": rec["master_id"],
                                    "recordType": "CPLMaster",
                                    "fields": {
                                        "filenameEnc": {
                                            "type": "ENCRYPTED_BYTES",
                                            "value": base64.b64encode(rec["filename"].encode("utf-8")).decode("ascii"),
                                        }
                                    },
                                }
                            )
                            alb_recs.append(
                                {
                                    "recordName": rec["asset_id"],
                                    "recordType": "CPLAsset",
                                    "fields": {
                                        "assetDate": {"value": rec["asset_ms"]},
                                        "isDeleted": {"value": 0},
                                        "masterRef": {"value": {"recordName": rec["master_id"]}},
                                    },
                                }
                            )
                        self._json({"records": alb_recs})
                        return
                    if rtype in (
                        "CPLAssetAndMasterByAssetDate",
                        "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted",
                    ):
                        out_recs = []
                        for rec in state["cloud_records"].values():
                            if rec["is_deleted"]:
                                continue
                            out_recs.append(
                                {
                                    "recordName": rec["master_id"],
                                    "recordType": "CPLMaster",
                                    "fields": {
                                        "filenameEnc": {
                                            "type": "ENCRYPTED_BYTES",
                                            "value": base64.b64encode(rec["filename"].encode("utf-8")).decode("ascii"),
                                        },
                                        "resOriginalRes": {
                                            "value": {
                                                "size": rec["size"],
                                                "fileChecksum": "CHK",
                                                "downloadURL": f"{base_u}/thumb/{rec['master_id']}",
                                            }
                                        },
                                        "resJPEGThumbRes": {
                                            "value": {"downloadURL": f"{base_u}/thumb/{rec['master_id']}"}
                                        },
                                    },
                                }
                            )
                            out_recs.append(
                                {
                                    "recordName": rec["asset_id"],
                                    "recordType": "CPLAsset",
                                    "recordChangeTag": "tag1",
                                    "fields": {
                                        "assetDate": {"value": rec["asset_ms"]},
                                        "addedDate": {"value": rec["asset_ms"]},
                                        "isDeleted": {"value": 0},
                                        "isHidden": {"value": 0},
                                        "masterRef": {"value": {"recordName": rec["master_id"]}},
                                    },
                                }
                            )
                        self._json({"records": out_recs})
                        return
                    self._json({"records": []})
                    return

                # CloudKit records/lookup (thumbnail signed URLs & album lookups)
                if "/records/lookup" in self.path:
                    wanted = [r.get("recordName") for r in (req_j.get("records") or [])]
                    found = []
                    for rec in state["cloud_records"].values():
                        if rec["master_id"] in wanted:
                            found.append(
                                {
                                    "recordName": rec["master_id"],
                                    "recordType": "CPLMaster",
                                    "fields": {
                                        "filenameEnc": {"type": "STRING", "value": rec["filename"]},
                                        "resJPEGThumbRes": {
                                            "value": {"downloadURL": f"{base_u}/thumb/{rec['master_id']}"}
                                        },
                                        "resJPEGMedRes": {
                                            "value": {"downloadURL": f"{base_u}/thumb/{rec['master_id']}"}
                                        },
                                        "resOriginalRes": {
                                            "value": {
                                                "size": rec["size"],
                                                "downloadURL": f"{base_u}/thumb/{rec['master_id']}",
                                            }
                                        },
                                    },
                                }
                            )
                        if rec["asset_id"] in wanted:
                            found.append(
                                {
                                    "recordName": rec["asset_id"],
                                    "recordType": "CPLAsset",
                                    "recordChangeTag": "tag1",
                                    "fields": {
                                        "assetDate": {"value": rec["asset_ms"]},
                                        "isDeleted": {"value": rec["is_deleted"]},
                                        "masterRef": {"value": {"recordName": rec["master_id"]}},
                                    },
                                }
                            )
                    self._json({"records": found})
                    return

                # CloudKit records/modify (soft-delete isDeleted = 1)
                if "/records/modify" in self.path:
                    modified = []
                    for op in req_j.get("operations") or []:
                        rec = op.get("record") or {}
                        rname = rec.get("recordName")
                        is_del = (((rec.get("fields") or {}).get("isDeleted") or {}).get("value"))
                        if rname in state["cloud_records"] and is_del == 1:
                            state["cloud_records"][rname]["is_deleted"] = 1
                            state["soft_deleted_records"].append(rname)
                        modified.append({"recordName": rname, "recordType": "CPLAsset", "fields": rec.get("fields", {})})
                    self._json({"records": modified})
                    return

                # Invariant #14: Legacy Shared Album HTTP 330 partition redirect
                if "/sharedstreams/webstream" in self.path:
                    if not state["sa_330_redirected"]:
                        state["sa_330_redirected"] = True
                        self._json(
                            {"X-Apple-MMe-Host": f"127.0.0.1:{p}"},
                            status=330,
                            extra_headers={"X-Apple-MMe-Host": f"127.0.0.1:{p}"},
                        )
                        return
                    self._json(
                        {
                            "streamName": "FamilyShared",
                            "streamCtag": "ctag-1",
                            "photos": [
                                {
                                    "photoGuid": "GUID-SA-1",
                                    "dateCreated": "2026-05-01T10:00:00Z",
                                    "derivatives": {
                                        "2048": {"checksum": "CHK-SA-1", "width": 2048, "height": 1536, "fileSize": len(shared_photo_jpg)}
                                    },
                                }
                            ],
                        }
                    )
                    return

                if "/sharedstreams/webasseturls" in self.path:
                    self._json(
                        {
                            "items": {
                                "CHK-SA-1": {
                                    "scheme": "http",
                                    "url_location": f"127.0.0.1:{p}",
                                    "url_path": "/sa-blob/SA_PHOTO.JPG",
                                }
                            },
                        }
                    )
                    return

                self._json({"error": f"Unhandled mock Apple path {self.path}"}, 404)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAppleServer)
        state["port"] = mock_srv.server_address[1]
        mock_base = f"http://127.0.0.1:{state['port']}"
        threading.Thread(target=mock_srv.serve_forever, daemon=True).start()

        try:
            with self._make_short_tempdir() as td:
                harness = BlackBoxDaemonHarness(
                    Path(td),
                    extra_env={
                        "PB_APPLE_SETUP_BASE_URL": f"{mock_base}/setup/ws/1",
                        "PB_SHARED_ALBUM_BASE_URL": mock_base,
                    },
                )
                seed_icloudpd_cookie_files(harness.var_dir, "contract@example.com")
                harness.write_initial_settings(
                    {
                        "icloud_bidirectional": {
                            "auto_upload_to_icloud": False,
                            "upload_modified_coexist": True,
                            "delete_mode": "semi_auto",
                            "delete_circuit_breaker": 2,
                        }
                    }
                )

                # Seed 2 same-named album photos across months + 1 Chinese-named HEIC + 1 Live Photo pair + 1 extra photo (= 6 files in icloud_dir)
                jan_ts_ms = 1736899200000  # 2025-01-15 UTC
                may_ts_ms = 1747267200000  # 2025-05-15 UTC
                jan_sub = time.strftime("%Y/%m", time.localtime(jan_ts_ms / 1000))
                may_sub = time.strftime("%Y/%m", time.localtime(may_ts_ms / 1000))

                jan_p = harness.icloud_dir / jan_sub / "IMG_0001.JPG"
                may_p = harness.icloud_dir / may_sub / "IMG_0001.JPG"
                cn_heic = harness.icloud_dir / may_sub / "_88.HEIC"  # ASCII-stripped from "香港_88.HEIC"
                live_heic = harness.icloud_dir / may_sub / "IMG_LIVE9.HEIC"
                live_mov = harness.icloud_dir / may_sub / "IMG_LIVE9_HEVC.MOV"
                move_p = harness.icloud_dir / may_sub / "IMG_MOVE.JPG"
                for fp in (jan_p, may_p, cn_heic, live_heic, live_mov, move_p):
                    fp.parent.mkdir(parents=True, exist_ok=True)

                jan_bytes = b"\xff\xd8\xff\xe0JAN_PHOTO" * 20 + b"\xff\xd9"
                may_bytes = b"\xff\xd8\xff\xe0MAY_PHOTO_DIFF" * 22 + b"\xff\xd9"
                cn_bytes = b"\x00\x00\x00\x18ftypheicCN_HEIC_DATA" * 16
                live_h_bytes = b"\x00\x00\x00\x18ftypheicLIVE_HEIC_DATA" * 16
                live_m_bytes = make_short_quicktime_mov(1.8)
                move_bytes = b"\xff\xd8\xff\xe0MOVE_PHOTO" * 18 + b"\xff\xd9"

                jan_p.write_bytes(jan_bytes)
                may_p.write_bytes(may_bytes)
                cn_heic.write_bytes(cn_bytes)
                live_heic.write_bytes(live_h_bytes)
                live_mov.write_bytes(live_m_bytes)
                move_p.write_bytes(move_bytes)

                add_cloud_record("ASS-JAN", "MAS-JAN", "IMG_0001.JPG", len(jan_bytes), jan_ts_ms)
                add_cloud_record("ASS-MAY", "MAS-MAY", "IMG_0001.JPG", len(may_bytes), may_ts_ms)
                add_cloud_record("ASS-CN", "MAS-CN", "香港_88.HEIC", len(cn_bytes), may_ts_ms)
                add_cloud_record("ASS-LIVE9", "MAS-LIVE9", "IMG_LIVE9.HEIC", len(live_h_bytes), may_ts_ms)
                add_cloud_record("ASS-MOVE", "MAS-MOVE", "IMG_MOVE.JPG", len(move_bytes), may_ts_ms)

                harness.start()
                try:
                    # Discover Shared Libraries (also exercises 421 re-auth!)
                    c_disc, disc, _ = harness.tcp_request("POST", "/api/icloud/discover-libraries")
                    self.assertEqual(c_disc, 200)
                    self.assertIn("SharedSync-FAMILY01", disc["shared_libraries"])
                    self.assertGreaterEqual(state["login_calls"], 1)

                    # Sync personal albums -> creates IMG_0001.JPG & IMG_0001_1.JPG collision hardlinks (#11)
                    c_alb, alb, _ = harness.tcp_request("POST", "/api/icloud/sync-albums")
                    self.assertEqual(c_alb, 200)
                    self.assertEqual(alb["links_created"], 2)
                    travel_dir = harness.icloud_dir / "Albums" / "Travel"
                    self.assertTrue((travel_dir / "IMG_0001.JPG").is_file())
                    self.assertTrue((travel_dir / "IMG_0001_1.JPG").is_file())

                    # Initial scan: Albums/ hardlinks must NOT inflate media_assets count (#11)
                    harness.trigger_sync_and_wait()
                    self.assertEqual(len(harness.query_db("SELECT id FROM media_assets")), 6)

                    # Invariant #6: Multi-edit before upload supersedes rev1 -> uploads rev2 via push-now
                    edit_file = harness.fnos_dir / "LOCAL_EDIT.JPG"
                    edit_file.write_bytes(b"\xff\xd8\xff\xe0REV1_BYTES" * 20 + b"\xff\xd9")
                    harness.trigger_sync_and_wait()
                    time.sleep(0.02)
                    edit_file.write_bytes(b"\xff\xd8\xff\xe0REV2_EDITED_BYTES" * 25 + b"\xff\xd9")
                    harness.trigger_sync_and_wait()

                    q_statuses = {
                        int(r["revision_num"]): r["status"]
                        for r in harness.query_db("SELECT revision_num, status FROM icloud_push_queue")
                    }
                    self.assertEqual(q_statuses[1], "superseded")
                    self.assertEqual(q_statuses[2], "pending")

                    c_push, push_res, _ = harness.tcp_request("POST", "/api/icloud/push-now", body={"max_items": 10})
                    self.assertEqual(c_push, 200)
                    self.assertEqual(push_res["uploaded"], 1)
                    self.assertEqual(len(state["put_assets"]), 1)

                    c_retry_push, rp_res, _ = harness.tcp_request("POST", "/api/icloud/retry-failed-push")
                    self.assertEqual(c_retry_push, 200)
                    self.assertEqual(rp_res["reset_count"], 0)

                    # Legacy Shared Album add (HTTP 330 redirect #14), manual sync, & remove
                    c_sa, sa_res, _ = harness.tcp_request(
                        "POST",
                        "/api/shared-albums/add",
                        body={"url": "https://www.icloud.com/sharedalbum/#B0z5qXGF1Contract", "label": "家人共享"},
                    )
                    self.assertEqual(c_sa, 200)
                    self.assertTrue(state["sa_330_redirected"])
                    self.assertEqual(sa_res["sync_result"]["newly_downloaded"], 1)

                    c_sa_sync, sa_sync_res, _ = harness.tcp_request("POST", "/api/shared-albums/sync")
                    self.assertEqual(c_sa_sync, 200)
                    self.assertEqual(sa_sync_res["streams_checked"], 1)
                    self.assertEqual(sa_sync_res["newly_downloaded"], 0)
                    # Wait for the async scan kicked off by shared-albums/add to settle
                    time.sleep(0.25)
                    harness.trigger_sync_and_wait()

                    # Remove SharedAlbums subfolder before testing root_empty on icloud_dir
                    c_sa_rm, _, _ = harness.tcp_request(
                        "POST", "/api/shared-albums/remove", body={"token": "B0z5qXGF1Contract"}
                    )
                    self.assertEqual(c_sa_rm, 200)

                    # Invariant #7: Moving IMG_MOVE.JPG across monitored folders stages ZERO deletions
                    moved_dst = harness.fnos_dir / "IMG_MOVE.JPG"
                    move_p.rename(moved_dst)
                    harness.trigger_sync_and_wait()
                    self.assertEqual(len(harness.query_db("SELECT del_id FROM icloud_delete_queue")), 0)

                    # Invariant #8: Unreadable subdirectory never stages false deletions
                    if os.geteuid() != 0:
                        locked_dir = jan_p.parent
                        locked_dir.chmod(0o000)
                        try:
                            harness.trigger_sync_and_wait()
                            self.assertEqual(len(harness.query_db("SELECT del_id FROM icloud_delete_queue")), 0)
                            jan_missing = harness.query_db(
                                "SELECT is_missing FROM media_assets WHERE abs_path = ?", (str(jan_p.resolve()),)
                            )[0]["is_missing"]
                            self.assertEqual(jan_missing, 0)
                        finally:
                            locked_dir.chmod(0o755)

                    # Invariant #9: Unmounted / missing root directory (!exists) AND empty mountpoint
                    # MUST trigger root_empty circuit breaker (even if another root has normal changes!)
                    backup_hold = Path(td) / "hold_unmount"
                    harness.icloud_dir.rename(backup_hold)
                    try:
                        harness.trigger_sync_and_wait()
                        _, q_cb_missing, _ = harness.tcp_request("GET", "/api/icloud-queue")
                        self.assertEqual(q_cb_missing["circuit_breaker"]["reason"], "root_empty")
                        self.assertGreater(len(q_cb_missing["circuit_breaker"]["sample_assets"]), 0)
                        self.assertEqual(q_cb_missing["delete_total"], 0)

                        harness.icloud_dir.mkdir(parents=True, exist_ok=True)
                        harness.trigger_sync_and_wait()
                        _, q_cb_empty, _ = harness.tcp_request("GET", "/api/icloud-queue")
                        self.assertEqual(q_cb_empty["circuit_breaker"]["reason"], "root_empty")
                        self.assertGreater(len(q_cb_empty["circuit_breaker"]["sample_assets"]), 0)
                        self.assertEqual(q_cb_empty["delete_total"], 0)
                    finally:
                        if harness.icloud_dir.exists():
                            harness.icloud_dir.rmdir()
                        backup_hold.rename(harness.icloud_dir)
                    harness.trigger_sync_and_wait()

                    # Invariant #10: Threshold circuit breaker (> 2 deletions: delete may_p, cn_heic, live_heic)
                    may_p.unlink()
                    cn_heic.unlink()
                    live_heic.unlink()  # Live companion live_mov still on disk -> will be quarantined on stage!
                    harness.trigger_sync_and_wait()

                    _, q_cb, _ = harness.tcp_request("GET", "/api/icloud-queue")
                    cb = q_cb["circuit_breaker"]
                    self.assertIsNotNone(cb)
                    self.assertEqual(cb["reason"], "threshold_exceeded")
                    self.assertEqual(cb["missing_count"], 3)
                    self.assertEqual(len(cb["sample_assets"]), 3)
                    self.assertEqual(q_cb["delete_total"], 0)

                    # Affected photo thumbnail in circuit breaker warning card renders 200 OK!
                    sample_aid = int(cb["sample_assets"][0]["asset_id"])
                    c_cb_th, cb_th_body, _ = harness.tcp_request(
                        "GET", f"/api/media/thumb?asset_id={sample_aid}&size=sm"
                    )
                    self.assertEqual(c_cb_th, 200)
                    self.assertGreater(len(cb_th_body), 20)

                    # Bypass circuit breaker via Unified Gateway Admin -> stages all 3 items!
                    _, ov_before_cb, _ = harness.tcp_request("GET", "/api/status")
                    ep_before = (ov_before_cb.get("runtime") or {}).get("last_sync_epoch")
                    c_byp, res_byp, _ = harness.unix_request(
                        "POST",
                        "/app/fn-photo-bridge/api/icloud/deletions/bypass-circuit-breaker",
                        body={},
                        gateway_user=("1000", "admin", True),
                    )
                    self.assertEqual(c_byp, 200)
                    self.assertTrue(res_byp["started"])
                    harness.wait_until_sync_finishes(ep_before)

                    # Companion Live .MOV was automatically quarantined (#12) & May hardlink rescued (#11)
                    self.assertFalse(live_mov.exists())
                    self.assertTrue((travel_dir / "IMG_0001.JPG").is_file())
                    self.assertFalse((travel_dir / "IMG_0001_1.JPG").exists())

                    # Pagination contract: del_limit=2, del_offset=0 -> 2 items, delete_has_more=True, delete_total=3
                    c_p1, page1, _ = harness.tcp_request(
                        "GET", "/api/icloud-queue?del_offset=0&del_limit=2&del_status=actionable"
                    )
                    self.assertEqual(c_p1, 200)
                    self.assertEqual(page1["delete_total"], 3)
                    self.assertEqual(len(page1["delete_items"]), 2)
                    self.assertTrue(page1["delete_has_more"])

                    c_p2, page2, _ = harness.tcp_request(
                        "GET", "/api/icloud-queue?del_offset=2&del_limit=2&del_status=actionable"
                    )
                    self.assertEqual(c_p2, 200)
                    self.assertEqual(len(page2["delete_items"]), 1)
                    self.assertFalse(page2["delete_has_more"])

                    all_del = page1["delete_items"] + page2["delete_items"]
                    by_name = {d["filename"]: int(d["del_id"]) for d in all_del}

                    # HEIC thumbnail for deleted item served via CloudKit Tier 1 JPEG!
                    # Cold index first returns fast SVG placeholder while kicking off async index build,
                    # then upgrades to Tier 1 CloudKit JPEG as soon as background index finishes.
                    c_del_th, del_th_bytes, del_th_hdrs = harness.tcp_request(
                        "GET", f"/api/media/thumb?del_id={by_name['_88.HEIC']}&size=sm"
                    )
                    self.assertEqual(c_del_th, 200)
                    if del_th_hdrs.get("x-thumb-tier") == "tier4_placeholder":
                        idx_deadline = time.time() + 8.0
                        while time.time() < idx_deadline:
                            _, d_now, _ = harness.tcp_request("GET", "/api/diagnostics")
                            ic_idx = d_now.get("icloud_index") or {}
                            if int(ic_idx.get("indexed_count") or 0) >= 5 and not ic_idx.get("is_indexing"):
                                break
                            time.sleep(0.08)
                        c_del_th, del_th_bytes, del_th_hdrs = harness.tcp_request(
                            "GET", f"/api/media/thumb?del_id={by_name['_88.HEIC']}&size=sm&ck=1"
                        )
                        self.assertEqual(c_del_th, 200)
                    self.assertEqual(del_th_bytes, mock_thumb_jpg)
                    self.assertIn(del_th_hdrs.get("x-thumb-tier"), ("tier1_icloud", "cache"))

                    # Second fetch hits disk cache ("cache") & honors If-None-Match -> 304 Not Modified!
                    c_del_th2, _, del_th_hdrs2 = harness.tcp_request(
                        "GET", f"/api/media/thumb?del_id={by_name['_88.HEIC']}&size=sm"
                    )
                    self.assertEqual(c_del_th2, 200)
                    self.assertEqual(del_th_hdrs2.get("x-thumb-tier"), "cache")
                    etag_val = del_th_hdrs2.get("etag")
                    self.assertTrue(etag_val)
                    c_304, _, _ = harness.tcp_request(
                        "GET",
                        f"/api/media/thumb?del_id={by_name['_88.HEIC']}&size=sm",
                        headers={"If-None-Match": etag_val},
                    )
                    self.assertEqual(c_304, 304)

                    # v0.5.0 Batch Restore: restore IMG_0001.JPG (offline hardlink rescue) + IMG_LIVE9.HEIC (with companion .MOV!)
                    c_bres, bres, _ = harness.unix_request(
                        "POST",
                        "/app/fn-photo-bridge/api/icloud/deletions/restore",
                        body={"del_ids": [by_name["IMG_0001.JPG"], by_name["IMG_LIVE9.HEIC"]]},
                        gateway_user=("1000", "admin", True),
                    )
                    self.assertEqual(c_bres, 200)
                    self.assertEqual(bres["restored_count"], 2)
                    self.assertEqual(may_p.read_bytes(), may_bytes)
                    self.assertTrue(live_heic.is_file())
                    self.assertTrue(live_mov.is_file())

                    # Soft-delete Chinese-stripped _88.HEIC on iCloud (#13 Unicode/ASCII match + size)
                    c_app, app_res, _ = harness.unix_request(
                        "POST",
                        "/app/fn-photo-bridge/api/icloud/deletions/approve",
                        body={"del_ids": [by_name["_88.HEIC"]]},
                        gateway_user=("1000", "admin", True),
                    )
                    self.assertEqual(c_app, 200)
                    self.assertEqual(app_res["approved"], 1)
                    self.assertIn("ASS-CN", state["soft_deleted_records"])

                    # Also verify v0.5.0 Batch Dismiss endpoint over Unified Gateway
                    may_p.unlink()
                    harness.trigger_sync_and_wait()
                    _, q_dis, _ = harness.tcp_request(
                        "GET", "/api/icloud-queue?del_status=actionable"
                    )
                    self.assertEqual(q_dis["delete_total"], 1)
                    dis_id = int(q_dis["delete_items"][0]["del_id"])
                    c_dis, res_dis, _ = harness.unix_request(
                        "POST",
                        "/app/fn-photo-bridge/api/icloud/deletions/dismiss",
                        body={"del_ids": [dis_id]},
                        gateway_user=("1000", "admin", True),
                    )
                    self.assertEqual(c_dis, 200)
                    self.assertEqual(res_dis["dismissed_count"], 1)
                    row_dis = harness.query_db(
                        "SELECT status FROM icloud_delete_queue WHERE del_id = ?", (dis_id,)
                    )[0]
                    self.assertEqual(row_dis["status"], "dismissed")
                finally:
                    harness.stop()
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()

    def test_04_mock_google_oauth_pkce_library_upload_and_picker_pipeline(self) -> None:
        picked_jpg = b"\xff\xd8\xff\xe0PICKED_FROM_GOOGLE_PHOTOS_BYTES\xff\xd9"
        g_state: Dict[str, Any] = {
            "port": 0,
            "uploads": [],
            "batch_created": [],
            "picker_deleted": False,
        }

        class MockGoogleServer(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _json(self, obj: Any, status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                p = int(g_state["port"])
                base_u = f"http://127.0.0.1:{p}"
                if self.path.startswith("/picker/sessions/"):
                    self._json(
                        {
                            "id": "SESS-01",
                            "pickerUri": f"{base_u}/picker-ui/SESS-01",
                            "mediaItemsSet": True,
                            "pollingConfig": {"pollInterval": "1s"},
                        }
                    )
                    return
                if self.path.startswith("/picker/mediaItems"):
                    self._json(
                        {
                            "mediaItems": [
                                {
                                    "id": "GPHOTO-ITEM-99",
                                    "type": "PHOTO",
                                    "createTime": "2026-08-15T09:30:00Z",
                                    "mediaFile": {
                                        "baseUrl": f"{base_u}/gblob/IMG_PICKED",
                                        "mimeType": "image/jpeg",
                                        "filename": "IMG_PICKED_99.JPG",
                                    },
                                }
                            ]
                        }
                    )
                    return
                if self.path.startswith("/gblob/"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(picked_jpg)))
                    self.end_headers()
                    self.wfile.write(picked_jpg)
                    return
                self._json({"error": "not found"}, 404)

            def do_DELETE(self) -> None:
                if self.path.startswith("/picker/sessions/"):
                    g_state["picker_deleted"] = True
                    self._json({})
                    return
                self._json({}, 404)

            def do_POST(self) -> None:
                p = int(g_state["port"])
                base_u = f"http://127.0.0.1:{p}"
                ln = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(ln) if ln > 0 else b""

                if self.path == "/oauth/token":
                    form = urllib.parse.parse_qs(raw.decode("utf-8"))
                    assert "code_verifier" in form, "PKCE code_verifier must be sent"
                    self._json(
                        {
                            "access_token": "MOCK_G_ACCESS_TOK",
                            "refresh_token": "MOCK_G_REFRESH_TOK",
                            "expires_in": 3600,
                            "scope": "https://www.googleapis.com/auth/photoslibrary.appendonly https://www.googleapis.com/auth/photospicker.mediaitems.readonly",
                        }
                    )
                    return

                if self.path == "/lib/v1/uploads":
                    g_state["uploads"].append(raw)
                    tok = f"UPTOK-{len(g_state['uploads']):03d}".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(tok)))
                    self.end_headers()
                    self.wfile.write(tok)
                    return

                if self.path == "/lib/v1/mediaItems:batchCreate":
                    req_j = json.loads(raw.decode("utf-8"))
                    results = []
                    for idx, item in enumerate(req_j.get("newMediaItems") or [], start=1):
                        utok = item["simpleMediaItem"]["uploadToken"]
                        g_state["batch_created"].append(item["simpleMediaItem"]["fileName"])
                        results.append(
                            {
                                "uploadToken": utok,
                                "status": {"code": 0, "message": "Success"},
                                "mediaItem": {"id": f"GMEDIA-{idx:03d}"},
                            }
                        )
                    self._json({"newMediaItemResults": results})
                    return

                if self.path.startswith("/picker/sessions"):
                    self._json(
                        {
                            "id": "SESS-01",
                            "pickerUri": f"{base_u}/picker-ui/SESS-01",
                            "mediaItemsSet": False,
                            "pollingConfig": {"pollInterval": "1s"},
                        }
                    )
                    return

                self._json({"error": f"Unhandled Google mock {self.path}"}, 404)

        g_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockGoogleServer)
        g_state["port"] = g_srv.server_address[1]
        g_base = f"http://127.0.0.1:{g_state['port']}"
        threading.Thread(target=g_srv.serve_forever, daemon=True).start()

        try:
            with self._make_short_tempdir() as td:
                harness = BlackBoxDaemonHarness(
                    Path(td),
                    extra_env={
                        "PB_GOOGLE_OAUTH_TOKEN_URL": f"{g_base}/oauth/token",
                        "PB_GOOGLE_LIBRARY_BASE_URL": f"{g_base}/lib",
                        "PB_GOOGLE_PICKER_BASE_URL": f"{g_base}/picker",
                    },
                )
                harness.write_initial_settings(
                    {
                        "google_oauth": {
                            "client_id": "mock-client-id.apps.googleusercontent.com",
                            "client_secret": "mock-client-secret-xyz",
                            "redirect_uri": "http://localhost:18680/oauth/google/callback",
                            "auto_upload_enabled": True,
                        }
                    }
                )
                (harness.fnos_dir / "TO_GOOGLE.JPG").write_bytes(b"\xff\xd8\xff\xe0GOOGLE_UPLOAD_TEST\xff\xd9")

                harness.start()
                try:
                    # 1) Start OAuth PKCE flow -> forged state rejected (400), valid state succeeds (200), replay rejected (400)!
                    c_start, oa, _ = harness.tcp_request("POST", "/api/google/oauth/start")
                    self.assertEqual(c_start, 200)
                    valid_state = oa["state"]

                    c_forged, _, _ = harness.tcp_request(
                        "GET", "/oauth/google/callback?code=AUTH123&state=FORGED_STATE"
                    )
                    self.assertEqual(c_forged, 400)

                    c_cb, _, _ = harness.tcp_request(
                        "GET",
                        f"/oauth/google/callback?code=AUTH123&state={urllib.parse.quote(valid_state)}",
                    )
                    self.assertEqual(c_cb, 200)

                    # Replaying the exact same single-use callback URL MUST fail!
                    c_replay, _, _ = harness.tcp_request(
                        "GET",
                        f"/oauth/google/callback?code=AUTH123&state={urllib.parse.quote(valid_state)}",
                    )
                    self.assertEqual(c_replay, 400)

                    # 2) Trigger sync -> uploads TO_GOOGLE.JPG to mock Google Library API
                    harness.trigger_sync_and_wait()
                    self.assertEqual(g_state["batch_created"], ["TO_GOOGLE.JPG"])
                    gp_row = harness.query_db(
                        "SELECT gphotos_status, gphotos_media_id FROM media_assets WHERE filename='TO_GOOGLE.JPG'"
                    )[0]
                    self.assertEqual(gp_row["gphotos_status"], "uploaded")
                    self.assertEqual(gp_row["gphotos_media_id"], "GMEDIA-001")

                    # 3) Google Photos Picker session -> downloads picked photo to YYYY/MM and queues for iCloud push!
                    c_pk, pk_sess, _ = harness.tcp_request("POST", "/api/google/picker/start")
                    self.assertEqual(c_pk, 200)
                    sid = pk_sess["session_id"]

                    deadline = time.time() + 10.0
                    final_pk = {}
                    while time.time() < deadline:
                        _, final_pk, _ = harness.tcp_request(
                            "GET", f"/api/google/picker/status?session_id={urllib.parse.quote(sid)}"
                        )
                        if final_pk.get("status") == "completed":
                            break
                        time.sleep(0.1)

                    self.assertEqual(final_pk.get("status"), "completed")
                    self.assertEqual(final_pk.get("imported_count"), 1)
                    self.assertTrue(g_state["picker_deleted"])
                    expected_picked = harness.gimport_dir / "2026" / "08" / "IMG_PICKED_99.JPG"
                    self.assertTrue(expected_picked.is_file())
                    self.assertEqual(expected_picked.read_bytes(), picked_jpg)

                    # Verify picked item is queued in icloud_push_queue with origin_source='gphotos_picker'
                    picker_q = harness.query_db(
                        "SELECT status FROM icloud_push_queue WHERE origin_source='gphotos_picker'"
                    )
                    self.assertEqual(len(picker_q), 1)
                    self.assertEqual(picker_q[0]["status"], "pending")

                    # 4) Verify retry-failed, disconnect, and manual POST /api/google/oauth/exchange flow
                    c_gr, gr_res, _ = harness.tcp_request("POST", "/api/google/retry-failed")
                    self.assertEqual(c_gr, 200)
                    self.assertEqual(gr_res["reset_count"], 0)

                    c_disc_gp, disc_gp, _ = harness.tcp_request("POST", "/api/google/oauth/disconnect")
                    self.assertEqual(c_disc_gp, 200)
                    self.assertFalse(disc_gp["google"]["authorized"])

                    c_st2, oa2, _ = harness.tcp_request("POST", "/api/google/oauth/start")
                    self.assertEqual(c_st2, 200)
                    pasted_cb = (
                        f"http://localhost:18680/oauth/google/callback?code=AUTH999&state={urllib.parse.quote(oa2['state'])}"
                    )
                    c_ex, ex_res, _ = harness.tcp_request(
                        "POST", "/api/google/oauth/exchange", body={"code_or_url": pasted_cb}
                    )
                    self.assertEqual(c_ex, 200)
                    self.assertTrue(ex_res["google"]["authorized"])
                finally:
                    harness.stop()
        finally:
            g_srv.shutdown()
            g_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
