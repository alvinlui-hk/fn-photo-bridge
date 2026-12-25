#!/usr/bin/env python3
"""v0.3.2 Hardening & Optimization Regression Suite for fn-photo-bridge."""

from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "fn-photo-bridge" / "app" / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from photobridge.config import ConfigManager
from photobridge.db import LedgerDB
from photobridge.engine import SyncEngine
from photobridge.gphotos import GooglePhotosClient
from photobridge.icloud import ICloudPullManager, hardlink_album_manifest
from photobridge.icloud_cloudkit import (
    ICloudCloudKitClient,
    ICloudCloudKitError,
    format_icloudpd_date_dir,
    icloudpd_cookie_slug,
)
from photobridge.server import PhotoBridgeHTTPServer


class V032HardeningTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.etc_dir = self.base / "etc"
        self.var_dir = self.base / "var"
        self.tmp_dir = self.base / "tmp"
        self.icloud_dir = self.base / "icloud_watch"
        self.fnos_dir = self.base / "fnos_photos"
        self.gimport_dir = self.base / "google_imports"
        for d in (self.icloud_dir, self.fnos_dir, self.gimport_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.cfg_mgr = ConfigManager(self.etc_dir, self.var_dir, self.tmp_dir)
        self.cfg_mgr.save(
            {
                "icloud_watch_dir": str(self.icloud_dir),
                "google_import_dir": str(self.gimport_dir),
                "fnos_photo_dirs": [str(self.fnos_dir)],
                "icloud_managed": {
                    "apple_id": "tester@example.com",
                    "sync_personal_albums": True,
                },
            }
        )
        self.db = LedgerDB(self.var_dir / "photobridge.db")
        self.gp = GooglePhotosClient(self.cfg_mgr)
        self.ic = ICloudPullManager(self.cfg_mgr)
        self.engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_cookies(self, apple_id: str = "tester@example.com") -> None:
        cookie_dir = self.var_dir / "icloud_cookies"
        cookie_dir.mkdir(parents=True, exist_ok=True)
        slug = icloudpd_cookie_slug(apple_id)
        jar = http.cookiejar.LWPCookieJar(str(cookie_dir / slug))
        jar.save(ignore_discard=True, ignore_expires=True)
        (cookie_dir / f"{slug}.session").write_text(
            json.dumps({"session_token": "tok-1", "trust_token": "trust-1"}),
            encoding="utf-8",
        )

    def test_stale_running_sync_run_recovered_on_startup(self) -> None:
        rid = self.db.start_sync_run("scheduled")
        # Simulate daemon restart while run was in progress
        reopened = LedgerDB(self.var_dir / "photobridge.db")
        runs = reopened.get_dashboard_stats()["recent_runs"]
        matched = next(r for r in runs if int(r["run_id"]) == rid)
        self.assertEqual(matched["status"], "interrupted")
        self.assertIsNotNone(matched["finished_at"])

    def test_unchanged_rescan_preserves_updated_at_and_skips_writes(self) -> None:
        p = self.fnos_dir / "KEEP_TS.JPG"
        p.write_bytes(b"\xff\xd8\xff\xe0unchanged-photo-bytes" * 16)
        self.engine.run_sync_cycle("manual")

        row1 = self.db.get_asset_by_path(str(p.resolve()))
        assert row1 is not None
        # Backdate updated_at in DB to prove second scan of unchanged file does not clobber it
        old_ts = "2025-01-01T00:00:00+00:00"
        with self.db.write_tx() as conn:
            conn.execute("UPDATE media_assets SET updated_at = ? WHERE id = ?", (old_ts, row1["id"]))

        res2 = self.engine.run_sync_cycle("scheduled")
        self.assertEqual(res2["stats"]["scanned_files"], 1)
        self.assertEqual(res2["stats"]["new_assets"], 0)
        row2 = self.db.get_asset_by_path(str(p.resolve()))
        assert row2 is not None
        self.assertEqual(row2["updated_at"], old_ts)

    def test_live_photo_push_isolates_cpl_asset_id_from_companion_mov(self) -> None:
        photo_p = self.fnos_dir / "IMG_8888.JPG"
        mov_p = self.fnos_dir / "IMG_8888_HEVC.MOV"
        photo_p.write_bytes(b"\xff\xd8\xff\xe0live-primary-bytes" * 20)
        mov_p.write_bytes(b"\x00\x00\x00\x14ftypqt  live-motion-clip" * 20)

        self.engine.run_sync_cycle("manual")
        tasks = self.db.claim_icloud_push_tasks("test-agent", limit=5)
        self.assertEqual(len(tasks), 1)
        self.assertTrue(tasks[0]["is_live_photo_pair"])

        self.db.ack_icloud_push_task(
            queue_id=tasks[0]["queue_id"],
            success=True,
            icloud_local_identifier="CPLAsset-LIVE-PRIMARY",
            icloud_master_identifier="CPLMaster-LIVE-PRIMARY",
        )

        p_row = self.db.get_asset_by_path(str(photo_p.resolve()))
        m_row = self.db.get_asset_by_path(str(mov_p.resolve()))
        assert p_row is not None and m_row is not None
        self.assertEqual(p_row["icloud_local_id"], "CPLAsset-LIVE-PRIMARY")
        self.assertIsNone(m_row["icloud_local_id"])
        self.assertIsNone(m_row["icloud_master_id"])

        # Copying the .MOV elsewhere as a standalone clip must NOT inherit primary photo's CPLAsset ID
        standalone_copy = self.fnos_dir / "clips" / "COPIED_CLIP.MOV"
        standalone_copy.parent.mkdir(parents=True, exist_ok=True)
        standalone_copy.write_bytes(mov_p.read_bytes())
        self.engine.run_sync_cycle("manual")
        c_row = self.db.get_asset_by_path(str(standalone_copy.resolve()))
        assert c_row is not None
        self.assertIsNone(c_row["icloud_local_id"])

    def test_multiple_edits_before_upload_supersede_older_queue_revision(self) -> None:
        p = self.fnos_dir / "MULTI_EDIT.JPG"
        p.write_bytes(b"rev-1-bytes" * 30)
        self.engine.run_sync_cycle("manual")

        # Edit to rev 2 before rev 1 is uploaded
        p.write_bytes(b"rev-2-edited-bytes" * 35)
        self.engine.run_sync_cycle("manual")

        tasks = self.db.claim_icloud_push_tasks("test-agent", limit=10)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["revision_num"], 2)

        preview = self.db.list_icloud_queue_preview(limit=10)
        statuses = {int(q["revision_num"]): q["status"] for q in preview}
        self.assertEqual(statuses[1], "superseded")
        self.assertEqual(statuses[2], "claimed")

    def test_moving_photo_across_folders_never_stages_false_icloud_delete(self) -> None:
        src = self.icloud_dir / "2026" / "05" / "IMG_MOVE.JPG"
        src.parent.mkdir(parents=True, exist_ok=True)
        payload = b"\xff\xd8\xff\xe0important-family-photo" * 30
        src.write_bytes(payload)
        self.engine.run_sync_cycle("manual")

        # Move photo from icloud_watch to fnos_photos (user reorganizing folders in fnOS)
        dst = self.fnos_dir / "精選" / "IMG_MOVE.JPG"
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)

        res = self.engine.run_sync_cycle("manual")
        self.assertEqual(res["stats"]["deletes_staged"], 0)
        self.assertEqual(len(self.db.list_icloud_delete_queue()), 0)

        # Now delete the last remaining copy -> should properly stage for semi-auto approval
        dst.unlink()
        res2 = self.engine.run_sync_cycle("manual")
        self.assertEqual(res2["stats"]["deletes_staged"], 1)

    def test_album_collision_links_and_instant_offline_rescue_on_delete(self) -> None:
        jan = self.icloud_dir / "2026" / "01" / "IMG_0001.JPG"
        may = self.icloud_dir / "2026" / "05" / "IMG_0001.JPG"
        jan.parent.mkdir(parents=True, exist_ok=True)
        may.parent.mkdir(parents=True, exist_ok=True)
        jan_bytes = b"january-photo-payload" * 40
        may_bytes = b"may-photo-different-payload" * 45
        jan.write_bytes(jan_bytes)
        may.write_bytes(may_bytes)

        # Both same-named files belong to the same album -> must get IMG_0001.JPG and IMG_0001_1.JPG
        summary = hardlink_album_manifest(
            self.icloud_dir,
            {"Travel": ["2026/01/IMG_0001.JPG", "2026/05/IMG_0001.JPG"]},
        )
        self.assertEqual(summary["links_created"], 2)
        travel_dir = self.icloud_dir / "Albums" / "Travel"
        self.assertTrue((travel_dir / "IMG_0001.JPG").is_file())
        self.assertTrue((travel_dir / "IMG_0001_1.JPG").is_file())

        # Index library, then delete May's IMG_0001.JPG in fnOS
        self.engine.run_sync_cycle("manual")
        may.unlink()
        res = self.engine.run_sync_cycle("manual")
        self.assertEqual(res["stats"]["deletes_staged"], 1)

        # January's hardlink in Albums/Travel must remain intact; May's hardlink was rescued to quarantine!
        self.assertTrue((travel_dir / "IMG_0001.JPG").is_file())
        self.assertFalse((travel_dir / "IMG_0001_1.JPG").exists())

        del_items = self.db.list_icloud_delete_queue()
        self.assertEqual(len(del_items), 1)
        self.assertTrue(Path(del_items[0]["quarantine_path"]).is_file())

        # Restore works 100% offline with NO CloudKit session configured!
        restored = self.engine.restore_icloud_deletion(int(del_items[0]["del_id"]))
        self.assertTrue(restored["restored"])
        self.assertEqual(may.read_bytes(), may_bytes)

    def test_unreadable_subdirectory_protected_from_false_deletions(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root bypasses chmod 000 permission checks")
        sub_ok = self.icloud_dir / "2026" / "06"
        sub_locked = self.icloud_dir / "2026" / "07"
        sub_ok.mkdir(parents=True, exist_ok=True)
        sub_locked.mkdir(parents=True, exist_ok=True)
        (sub_ok / "A.JPG").write_bytes(b"ok-photo" * 20)
        (sub_locked / "B.JPG").write_bytes(b"locked-photo" * 20)
        self.engine.run_sync_cycle("manual")

        os.chmod(str(sub_locked), 0o000)
        try:
            res = self.engine.run_sync_cycle("manual")
            self.assertEqual(res["stats"]["deletes_staged"], 0)
            self.assertIn("子目錄無法讀取", res["summary"])
            b_row = self.db.get_asset_by_path(str((sub_locked / "B.JPG").resolve()))
            assert b_row is not None
            self.assertEqual(int(b_row["is_missing"]), 0)
        finally:
            os.chmod(str(sub_locked), 0o755)

    def test_cloudkit_421_reauth_503_retry_hidden_prefix_and_unicode_match(self) -> None:
        self._seed_cookies("tester@example.com")
        state = {"validate_calls": 0, "login_calls": 0, "sent_421": False, "sent_503": False}
        base_url_holder = {"url": ""}

        class MockCKHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def _json(self, obj: object, status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(ln) if ln > 0 else b"{}"
                burl = base_url_holder["url"]
                if self.path.startswith("/setup/ws/1/validate"):
                    state["validate_calls"] += 1
                    if state["validate_calls"] >= 2:
                        self._json({"error": "expired"}, status=421)
                        return
                    self._json(
                        {
                            "dsInfo": {"dsid": "999", "primaryEmail": "tester@example.com"},
                            "webservices": {
                                "ckdatabasews": {"url": burl},
                                "photosupload": {"url": burl},
                            },
                        }
                    )
                    return
                if self.path.startswith("/setup/ws/1/accountLogin"):
                    state["login_calls"] += 1
                    self._json(
                        {
                            "dsInfo": {"dsid": "999", "primaryEmail": "tester@example.com"},
                            "webservices": {
                                "ckdatabasews": {"url": burl},
                                "photosupload": {"url": burl},
                            },
                        }
                    )
                    return
                if "/records/query" in self.path:
                    if not state["sent_421"]:
                        state["sent_421"] = True
                        self._json({"reason": "session expired"}, status=421)
                        return
                    if not state["sent_503"]:
                        state["sent_503"] = True
                        self._json({"reason": "throttled"}, status=503)
                        return
                    req_j = json.loads(body.decode("utf-8"))
                    rt = req_j["query"]["recordType"]
                    if rt == "CPLAlbumByPositionLive":
                        self._json({"records": []})
                        return
                    if rt == "CPLAssetAndMasterHiddenByAssetDate":
                        self._json(
                            {
                                "records": [
                                    {
                                        "recordName": "MAS-HID-1",
                                        "recordType": "CPLMaster",
                                        "fields": {
                                            "filenameEnc": {
                                                "type": "ENCRYPTED_BYTES",
                                                "value": base64.b64encode(
                                                    "香港夜景_01.JPG".encode("utf-8")
                                                ).decode("ascii"),
                                            }
                                        },
                                    },
                                    {
                                        "recordName": "ASS-HID-1",
                                        "recordType": "CPLAsset",
                                        "fields": {
                                            "assetDate": {"value": 1747267200000},
                                            "masterRef": {"value": {"recordName": "MAS-HID-1"}},
                                        },
                                    },
                                ]
                            }
                        )
                        return
                    self._json({"records": []})
                    return
                self._json({}, status=404)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), MockCKHandler)
        base_url_holder["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ck = ICloudCloudKitClient(
                self.cfg_mgr,
                setup_endpoint_override=f"{base_url_holder['url']}/setup/ws/1",
                allow_http_upload=True,
            )
            ck.retry_backoff_sec = 0.01
            manifest = ck.fetch_personal_albums_manifest(
                folder_structure="{:%Y/%m}",
                include_favorites=False,
                include_hidden=True,
            )
            self.assertEqual(state["login_calls"], 1)
            expected_sub = format_icloudpd_date_dir("{:%Y/%m}", 1747267200000)
            # icloudpd default strips Chinese chars ("香港夜景_01.JPG" -> "_01.JPG") and puts Hidden under Hidden/
            self.assertEqual(manifest["Hidden"], [f"Hidden/{expected_sub}/_01.JPG"])

            # Verify soft-delete filename matcher matches icloudpd's ASCII-stripped name + exact size
            self.assertTrue(
                ICloudCloudKitClient._filename_and_size_matches(
                    "_01.JPG",
                    123456,
                    {"filename": "香港夜景_01.JPG", "orig_size": 123456},
                )
            )
            # Pre-1970 negative timestamp (e.g. scanned 1965 photo) must format without raising
            self.assertEqual(format_icloudpd_date_dir("{:%Y}", -157766400000), "1965")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_csrf_guard_and_config_stability(self) -> None:
        # Stable agent token across consecutive loads
        t1 = self.cfg_mgr.load()["icloud_push_agent"]["agent_token"]
        t2 = self.cfg_mgr.load()["icloud_push_agent"]["agent_token"]
        self.assertEqual(t1, t2)
        # Null section never clobbers nested dict
        merged = self.cfg_mgr.save({"icloud_managed": None})
        self.assertIsInstance(merged["icloud_managed"], dict)

        www_dir = ROOT / "fn-photo-bridge" / "app" / "www"
        httpd = PhotoBridgeHTTPServer(
            ("127.0.0.1", 0), www_dir, self.cfg_mgr, self.db, self.gp, self.ic, self.engine
        )
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            # Cross-site form POST (application/x-www-form-urlencoded or Sec-Fetch-Site: cross-site) -> 403
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/icloud/deletions/approve",
                data=b"approve_all=true",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # Relative path in /api/settings -> 400 BadRequest
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/settings",
                data=json.dumps({"icloud_watch_dir": "relative/path"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req2, timeout=5)
            self.assertEqual(ctx2.exception.code, 400)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
