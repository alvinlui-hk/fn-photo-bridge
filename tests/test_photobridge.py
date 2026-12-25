#!/usr/bin/env python3
"""Automated unit & HTTP integration tests for fn-photo-bridge v0.3.0."""

from __future__ import annotations

import base64
import hashlib
import http.cookiejar
import io
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parent.parent / "fn-photo-bridge" / "app" / "server"
WWW_ROOT = Path(__file__).resolve().parent.parent / "fn-photo-bridge" / "app" / "www"
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from photobridge.config import ConfigManager
from photobridge.db import LedgerDB
from photobridge.engine import SyncEngine
from photobridge.gphotos import GooglePhotosClient
from photobridge.icloud import ICloudPullManager, hardlink_album_manifest
from photobridge.icloud_cloudkit import ICloudCloudKitClient, icloudpd_cookie_slug
from photobridge.media import atomic_write_stream, inspect_quicktime_mov
from photobridge.server import PhotoBridgeHTTPServer
from photobridge.shared_album import (
    SharedAlbumDownloader,
    compute_sharedstreams_host,
    extract_shared_album_token,
)


def build_synthetic_mov(duration_sec: float, content_uuid: str = "") -> bytes:
    """Construct a valid minimal ISO-BMFF QuickTime .MOV binary with mvhd & optional Apple ContentIdentifier."""
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"qt  ", 0, b"qt  ")

    timescale = 1000
    duration_units = int(duration_sec * timescale)
    mvhd_payload = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, timescale, duration_units) + (
        b"\x00" * 80
    )
    mvhd = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload

    meta_box = b""
    if content_uuid:
        meta_payload = b"com.apple.quicktime.content.identifier\x00" + content_uuid.encode("ascii")
        meta_box = struct.pack(">I4s", 8 + len(meta_payload), b"meta") + meta_payload

    moov_payload = mvhd + meta_box
    moov = struct.pack(">I4s", 8 + len(moov_payload), b"moov") + moov_payload
    mdat = struct.pack(">I4s", 16, b"mdat") + b"VIDEODAT"
    return ftyp + moov + mdat


class PhotoBridgeTestSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.etc = self.base / "etc"
        self.var = self.base / "var"
        self.tmp = self.base / "tmp"
        self.icloud_dir = self.base / "photos_icloud"
        self.gphotos_dir = self.base / "photos_from_google"
        self.fnos_local_dir = self.base / "photos_fnos_camera"

        for d in (self.icloud_dir, self.gphotos_dir, self.fnos_local_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.cfg = ConfigManager(self.etc, self.var, self.tmp)
        self.cfg.save(
            {
                "icloud_watch_dir": str(self.icloud_dir),
                "google_import_dir": str(self.gphotos_dir),
                "fnos_photo_dirs": [str(self.fnos_local_dir)],
                "live_photo_policy": "photo_only",
            }
        )
        self.db = LedgerDB(self.var / "photobridge.db")
        self.gp = GooglePhotosClient(self.cfg)
        self.ic = ICloudPullManager(self.cfg)
        self.engine = SyncEngine(self.cfg, self.db, self.gp, self.ic)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_quicktime_inspector_duration_and_uuid(self) -> None:
        uid = "12345678-ABCD-4321-AAAA-112233445566"
        mov_path = self.base / "sample_live.mov"
        mov_path.write_bytes(build_synthetic_mov(2.45, uid))
        dur, extracted_uid = inspect_quicktime_mov(mov_path)
        self.assertAlmostEqual(dur or 0.0, 2.45, places=2)
        self.assertEqual(extracted_uid, uid)

    def test_live_photo_policy_and_origin_loop_prevention(self) -> None:
        (self.icloud_dir / "IMG_0001.HEIC").write_bytes(b"FAKE_HEIC_ICLOUD_IMAGE_0001")
        (self.icloud_dir / "IMG_0001_HEVC.MOV").write_bytes(build_synthetic_mov(2.1))

        # Long normal video sharing a photo stem (32s) -> must NOT be skipped as Live Photo!
        (self.icloud_dir / "TRIP_01.JPG").write_bytes(b"TRIP_STILL_PHOTO")
        (self.icloud_dir / "TRIP_01.MOV").write_bytes(build_synthetic_mov(32.0))

        # Local fnOS Live Photo pair -> queues into Phase 2 iCloud Push Queue as 1 paired task!
        (self.fnos_local_dir / "DSC_9000.HEIC").write_bytes(b"LOCAL_FNOS_HEIC_9000")
        (self.fnos_local_dir / "DSC_9000.MOV").write_bytes(build_synthetic_mov(1.8))

        res = self.engine.run_sync_cycle("manual")
        self.assertEqual(res["status"], "success")
        st = res["stats"]
        self.assertEqual(st["scanned_files"], 6)
        self.assertEqual(st["live_pairs_found"], 2)
        self.assertEqual(st["gphotos_skipped_live"], 2)

        pending_gp = self.db.list_pending_gphotos_uploads(limit=20)
        pending_names = {r["filename"] for r in pending_gp}
        self.assertEqual(
            pending_names,
            {"IMG_0001.HEIC", "TRIP_01.JPG", "TRIP_01.MOV", "DSC_9000.HEIC"},
        )

        queue_items = self.db.list_icloud_queue_preview()
        self.assertEqual(len(queue_items), 1)
        self.assertEqual(queue_items[0]["primary_filename"], "DSC_9000.HEIC")
        self.assertEqual(queue_items[0]["companion_filename"], "DSC_9000.MOV")

    def test_original_plus_adjusted_and_shared_library_cli_args(self) -> None:
        ic_cfg = {
            "folder_structure": "{:%Y/%m}",
            "download_adjusted": True,
            "adp_web_access": True,
            "recent_limit": 25,
        }
        args_primary = self.ic._build_user_section(
            "user@icloud.com", self.icloud_dir, "PrimarySync", ic_cfg
        )
        self.assertIn("original", args_primary)
        self.assertIn("adjusted", args_primary)
        self.assertIn("PrimarySync", args_primary)

        args_shared = self.ic._build_user_section(
            "user@icloud.com",
            self.icloud_dir / "SharedLibrary",
            "SharedSync-FAMILY01",
            ic_cfg,
        )
        self.assertIn("SharedSync-FAMILY01", args_shared)
        self.assertTrue((self.icloud_dir / "SharedLibrary").is_dir())

        # Also verify Live Photo pairing prefers unedited original over -adjusted when both share ContentIdentifier
        cid = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
        hdr = f"ContentIdentifier:{cid}".encode("ascii")
        (self.icloud_dir / "IMG_0099-adjusted.HEIC").write_bytes(b"EDITED_" + hdr)
        (self.icloud_dir / "IMG_0099.HEIC").write_bytes(b"ORIG_" + hdr)
        (self.icloud_dir / "IMG_0099_HEVC.MOV").write_bytes(build_synthetic_mov(2.0, cid))

        self.engine.run_sync_cycle("manual")
        orig = self.db.get_asset_by_path(str((self.icloud_dir / "IMG_0099.HEIC").resolve()))
        edited = self.db.get_asset_by_path(
            str((self.icloud_dir / "IMG_0099-adjusted.HEIC").resolve())
        )
        mov = self.db.get_asset_by_path(str((self.icloud_dir / "IMG_0099_HEVC.MOV").resolve()))
        assert orig and edited and mov
        self.assertEqual(orig["live_role"], "primary_photo")
        self.assertEqual(mov["live_role"], "live_video")
        self.assertEqual(edited["live_role"], "standalone")
        self.assertEqual(edited["gphotos_status"], "pending")

    def test_personal_album_hardlink_classification_zero_extra_count(self) -> None:
        sub = self.icloud_dir / "2026" / "12"
        sub.mkdir(parents=True, exist_ok=True)
        src1 = sub / "IMG_701.HEIC"
        src2 = sub / "IMG_702.JPG"
        src1.write_bytes(b"JAPAN_PHOTO_1")
        src2.write_bytes(b"CAT_PHOTO_2")

        res = hardlink_album_manifest(
            self.icloud_dir,
            {
                "Trips/2026/日本旅行": ["2026/12/IMG_701.HEIC"],
                "屋企貓貓": ["IMG_702.JPG"],  # Also tests filename fallback index!
            },
        )
        self.assertEqual(res["albums_synced"], 2)
        self.assertEqual(res["links_created"], 2)

        linked1 = self.icloud_dir / "Albums" / "Trips" / "2026" / "日本旅行" / "IMG_701.HEIC"
        linked2 = self.icloud_dir / "Albums" / "屋企貓貓" / "IMG_702.JPG"
        self.assertTrue(linked1.is_file())
        self.assertTrue(linked2.is_file())
        # Verify true zero-space Hardlink sharing exact inode!
        self.assertEqual(os.stat(src1).st_ino, os.stat(linked1).st_ino)
        self.assertEqual(os.stat(src2).st_ino, os.stat(linked2).st_ino)

        # Verify SyncEngine skips <icloud_watch_dir>/Albums so hardlinks aren't double-counted!
        sync_out = self.engine.run_sync_cycle("manual")
        self.assertEqual(sync_out["stats"]["scanned_files"], 2)

    def test_legacy_shared_album_330_redirect_and_download(self) -> None:
        token, canonical = extract_shared_album_token(
            "https://www.icloud.com/sharedalbum/zh-hk/#B0z5qXGF123456;PHOTO_GUID_HERE"
        )
        self.assertEqual(token, "B0z5qXGF123456")
        self.assertEqual(canonical, "https://www.icloud.com/sharedalbum/#B0z5qXGF123456")
        self.assertTrue(compute_sharedstreams_host(token).endswith("-sharedstreams.icloud.com"))

        # Start real target partition mock server + initial 330 redirector server
        target_port_holder: dict[str, int] = {}

        class PartitionTargetHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_POST(self) -> None:
                p = target_port_holder["port"]
                if self.path.endswith("/webstream"):
                    body = json.dumps(
                        {
                            "streamName": "家庭共享相簿",
                            "streamCtag": "CTAG-100",
                            "photos": [
                                {
                                    "photoGuid": "GUID-PHOTO-01",
                                    "dateCreated": "2026-06-15T10:20:30Z",
                                    "derivatives": {
                                        "thumb": {
                                            "checksum": "CHK_SMALL",
                                            "fileSize": 1000,
                                            "width": 300,
                                            "height": 200,
                                        },
                                        "full": {
                                            "checksum": "CHK_FULL",
                                            "fileSize": 50000,
                                            "width": 2048,
                                            "height": 1536,
                                        },
                                    },
                                },
                                {
                                    "photoGuid": "GUID-VID-02",
                                    "mediaAssetType": "video",
                                    "dateCreated": "2026-06-16T12:00:00Z",
                                    "derivatives": {
                                        "poster": {
                                            "checksum": "CHK_POSTER",
                                            "fileSize": 25000,
                                            "width": 1280,
                                            "height": 720,
                                        },
                                        "720p": {
                                            "checksum": "CHK_MP4",
                                            "fileSize": 900000,
                                            "width": 1280,
                                            "height": 720,
                                        },
                                    },
                                },
                            ],
                        }
                    ).encode("utf-8")
                else:
                    body = json.dumps(
                        {
                            "items": {
                                "CHK_SMALL": {
                                    "scheme": "http",
                                    "url_location": f"127.0.0.1:{p}",
                                    "url_path": "/dl/IMG_SMALL.JPG",
                                },
                                "CHK_FULL": {
                                    "scheme": "http",
                                    "url_location": f"127.0.0.1:{p}",
                                    "url_path": "/dl/IMG_FULL.JPG",
                                },
                                "CHK_POSTER": {
                                    "scheme": "http",
                                    "url_location": f"127.0.0.1:{p}",
                                    "url_path": "/dl/POSTER.JPG",
                                },
                                "CHK_MP4": {
                                    "scheme": "http",
                                    "url_location": f"127.0.0.1:{p}",
                                    "url_path": "/dl/CLIP_720P.MP4",
                                },
                            }
                        }
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                payload = f"ASSET_BYTES_FOR_{self.path}".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        target_srv = ThreadingHTTPServer(("127.0.0.1", 0), PartitionTargetHandler)
        target_port_holder["port"] = target_srv.server_address[1]

        class Redirect330Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def do_POST(self) -> None:
                body = json.dumps(
                    {"X-Apple-MMe-Host": f"127.0.0.1:{target_port_holder['port']}"}
                ).encode("utf-8")
                self.send_response(330)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        redir_srv = ThreadingHTTPServer(("127.0.0.1", 0), Redirect330Handler)
        threading.Thread(target=target_srv.serve_forever, daemon=True).start()
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
        try:
            self.db.add_shared_album_stream(token, canonical)
            downloader = SharedAlbumDownloader(
                self.db,
                endpoint_override=f"http://127.0.0.1:{redir_srv.server_address[1]}",
            )
            out1 = downloader.sync_all_enabled(self.icloud_dir / "SharedAlbums")
            self.assertEqual(out1["newly_downloaded"], 2)
            self.assertEqual(out1["errors"], [])

            album_folder = self.icloud_dir / "SharedAlbums" / "家庭共享相簿"
            files = sorted(p.name for p in album_folder.iterdir())
            self.assertEqual(len(files), 2)
            # Highest-res photo (IMG_FULL) & video (.MP4, not POSTER.JPG) were chosen!
            self.assertTrue(any(f.startswith("IMG_FULL_") and f.endswith(".JPG") for f in files))
            self.assertTrue(any(f.startswith("CLIP_720P_") and f.endswith(".MP4") for f in files))

            # Second pass downloads 0 duplicates
            out2 = downloader.sync_all_enabled(self.icloud_dir / "SharedAlbums")
            self.assertEqual(out2["newly_downloaded"], 0)
        finally:
            redir_srv.shutdown()
            redir_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

    def test_atomic_write_stream_dedup_and_collision(self) -> None:
        dest = self.base / "import_test"
        p1, h1, s1 = atomic_write_stream(
            io.BytesIO(b"HELLO_PHOTO_BYTES"), dest, "IMG_55.JPG", "2026-05-10T08:30:00Z"
        )
        self.assertTrue(p1.exists())
        self.assertEqual(s1, 17)
        self.assertEqual(h1, hashlib.sha256(b"HELLO_PHOTO_BYTES").hexdigest())

        p2, h2, _ = atomic_write_stream(io.BytesIO(b"HELLO_PHOTO_BYTES"), dest, "IMG_55.JPG")
        self.assertEqual(p1, p2)
        self.assertEqual(h1, h2)

        p3, h3, _ = atomic_write_stream(io.BytesIO(b"DIFFERENT_PHOTO_BYTES"), dest, "IMG_55.JPG")
        self.assertEqual(p3.name, "IMG_55_1.JPG")
        self.assertNotEqual(h1, h3)

    def test_http_server_and_phase2_icloud_agent_protocol(self) -> None:
        photo_bytes = b"CAMERA_RAW_JPEG_PAYLOAD_12345"
        (self.fnos_local_dir / "CAM_01.JPG").write_bytes(photo_bytes)
        self.engine.run_sync_cycle("manual")

        saved = self.cfg.save({"icloud_push_agent": {"enabled": True}})
        token = saved["icloud_push_agent"]["agent_token"]

        httpd = PhotoBridgeHTTPServer(
            server_address=("127.0.0.1", 0),
            www_dir=WWW_ROOT,
            config_mgr=self.cfg,
            db=self.db,
            gphotos=self.gp,
            icloud=self.ic,
            engine=self.engine,
        )
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            base_url = f"http://127.0.0.1:{port}"

            with urllib.request.urlopen(f"{base_url}/api/overview", timeout=5) as r:
                ov = json.loads(r.read().decode("utf-8"))
                self.assertEqual(ov["version"], "0.4.1")
                self.assertEqual(ov["stats"]["total_assets"], 1)

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base_url}/api/v1/agent/icloud/pending", timeout=5)
            self.assertEqual(ctx.exception.code, 401)

            req = urllib.request.Request(
                f"{base_url}/api/v1/agent/icloud/pending?limit=5&agent=test-mac-agent",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                tasks = json.loads(r.read().decode("utf-8"))["tasks"]
                self.assertEqual(len(tasks), 1)
                task = tasks[0]
                qid = task["queue_id"]
                aid = task["primary_asset"]["id"]

            dl_req = urllib.request.Request(
                f"{base_url}/api/v1/agent/icloud/file/{aid}",
                headers={"Authorization": f"Bearer {token}"},
            )
            with urllib.request.urlopen(dl_req, timeout=5) as r:
                downloaded = r.read()
                self.assertEqual(downloaded, photo_bytes)
                self.assertEqual(
                    r.headers.get("X-Asset-SHA256"),
                    hashlib.sha256(photo_bytes).hexdigest(),
                )

            ack_req = urllib.request.Request(
                f"{base_url}/api/v1/agent/icloud/ack",
                data=json.dumps(
                    {
                        "queue_id": qid,
                        "success": True,
                        "icloud_local_identifier": "PHASSET-UUID-0001/L0/001",
                    }
                ).encode("utf-8"),
                method="POST",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(ack_req, timeout=5) as r:
                ack_resp = json.loads(r.read().decode("utf-8"))
                self.assertTrue(ack_resp["ok"])

            updated_asset = self.db.get_asset_by_id(aid)
            assert updated_asset is not None
            self.assertEqual(updated_asset["icloud_status"], "synced")
            self.assertEqual(updated_asset["icloud_local_id"], "PHASSET-UUID-0001/L0/001")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v030_bidirectional_icloud_upload_modify_coexist_and_semi_auto_delete(self) -> None:
        """
        End-to-end verification of all 3 user-selected v0.3.0 features against a local mock
        Apple Setup + CloudKit + 4-Step PhotosUpload server:
        1) Choice 3: Direct fnOS -> iCloud auto-upload (with expired cookie -> trust_token auto-refresh)
        2) Choice 2B: In-place photo edit on fnOS -> coexisting upload + hash-history loop prevention
        3) Choice 1A: Semi-auto deletion approval + Live Photo companion quarantine + anti-zombie
           quarantine + CloudKit soft-delete (isDeleted=1) + one-click restore + circuit breaker
        """
        mock_state: dict[str, object] = {
            "port": 0,
            "validate_calls": 0,
            "account_login_calls": 0,
            "uploaded_blobs": {},
            "put_assets": [],
            "cloud_records": {},
            "modified_ops": [],
        }

        # Seed 3 existing iCloud assets on the mock CloudKit server:
        # - Two identically named IMG_2026.HEIC from different years/sizes to verify exact ID/size+ts disambiguation!
        live_heic_2026 = b"ICLOUD_LIVE_HEIC_2026_PAYLOAD_UNIQUE_SIZE_45"
        live_mov_2026 = build_synthetic_mov(2.2, "99999999-1111-2222-3333-444444444444")
        other_year_heic = b"OLDER_2024_IMG_2026_DIFFERENT_SIZE"
        restore_jpg_bytes = b"RESTORABLE_FAMILY_PORTRAIT_JPEG_BYTES_987654"
        editable_jpg_orig = b"ORIGINAL_ICLOUD_PHOTO_BEFORE_FNOS_ROTATE_2000"

        ts_2026_ms = 1766650000000
        ts_2024_ms = 1704067200000

        cloud_records: dict[str, dict[str, object]] = {
            "CPLAsset-OLD-2024": {
                "asset_id": "CPLAsset-OLD-2024",
                "master_id": "CPLMaster-OLD-2024",
                "change_tag": "tag-2024",
                "filename": "IMG_2026.HEIC",
                "bytes": other_year_heic,
                "live_bytes": None,
                "asset_date_ms": ts_2024_ms,
                "is_deleted": 0,
            },
            "CPLAsset-LIVE-2026": {
                "asset_id": "CPLAsset-LIVE-2026",
                "master_id": "CPLMaster-LIVE-2026",
                "change_tag": "tag-live-2026",
                "filename": "IMG_2026.HEIC",
                "bytes": live_heic_2026,
                "live_bytes": live_mov_2026,
                "asset_date_ms": ts_2026_ms,
                "is_deleted": 0,
            },
            "CPLAsset-RESTORE-01": {
                "asset_id": "CPLAsset-RESTORE-01",
                "master_id": "CPLMaster-RESTORE-01",
                "change_tag": "tag-restore-01",
                "filename": "RESTORE_ME.JPG",
                "bytes": restore_jpg_bytes,
                "live_bytes": None,
                "asset_date_ms": ts_2026_ms,
                "is_deleted": 0,
            },
            "CPLAsset-EDIT-ORIG": {
                "asset_id": "CPLAsset-EDIT-ORIG",
                "master_id": "CPLMaster-EDIT-ORIG",
                "change_tag": "tag-edit-orig",
                "filename": "EDIT_TARGET.JPG",
                "bytes": editable_jpg_orig,
                "live_bytes": None,
                "asset_date_ms": ts_2026_ms,
                "is_deleted": 0,
            },
        }
        mock_state["cloud_records"] = cloud_records

        class MockAppleICloudHandler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def _json(self, obj: object, status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.startswith("/blob/"):
                    parts = self.path.split("/")
                    rec_key = parts[2]
                    kind = parts[3] if len(parts) > 3 else "orig"
                    rec = cloud_records[rec_key]
                    payload = rec["live_bytes"] if kind == "live" else rec["bytes"]
                    assert isinstance(payload, bytes)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self._json({"error": "not found"}, 404)

            def do_POST(self) -> None:
                p = int(mock_state["port"])  # type: ignore[arg-type]
                base_u = f"http://127.0.0.1:{p}"
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""

                # 1) Simulate expired web cookie on first /validate -> refreshed via /accountLogin!
                if "/setup/ws/1/validate" in self.path:
                    mock_state["validate_calls"] = int(mock_state["validate_calls"]) + 1  # type: ignore[arg-type]
                    if int(mock_state["validate_calls"]) == 1:  # type: ignore[arg-type]
                        self._json({"error": "SESSION_EXPIRED"}, status=421)
                        return
                    self._json(
                        {
                            "dsInfo": {"dsid": "1077819437"},
                            "webservices": {
                                "ckdatabasews": {"url": f"{base_u}/ck"},
                                "photosupload": {"url": f"{base_u}/pu"},
                            },
                        }
                    )
                    return

                if "/setup/ws/1/accountLogin" in self.path:
                    mock_state["account_login_calls"] = int(mock_state["account_login_calls"]) + 1  # type: ignore[arg-type]
                    req_j = json.loads(raw_body.decode("utf-8"))
                    assert req_j["dsWebAuthToken"] == "MOCK_SESSION_TOKEN_2FA"
                    self._json(
                        {
                            "dsInfo": {"dsid": "1077819437"},
                            "webservices": {
                                "ckdatabasews": {"url": f"{base_u}/ck"},
                                "photosupload": {"url": f"{base_u}/pu"},
                            },
                        }
                    )
                    return

                # 2) 4-Step PhotosUpload endpoints
                if "/pu/photosupload/createUploadUrl" in self.path:
                    req_j = json.loads(raw_body.decode("utf-8"))
                    urls = {
                        uid: f"{base_u}/content-upload/{uid}"
                        for uid in req_j["assets"].keys()
                    }
                    self._json({"uploadUrls": urls})
                    return

                if self.path.startswith("/content-upload/"):
                    uid = self.path.rsplit("/", 1)[-1]
                    blobs = mock_state["uploaded_blobs"]
                    assert isinstance(blobs, dict)
                    blobs[uid] = raw_body
                    self._json(
                        {
                            "singleFile": {
                                "fileChecksum": hashlib.sha256(raw_body).hexdigest(),
                                "referenceChecksum": f"REF-{uid}",
                                "receipt": f"RECEIPT-{uid}",
                                "size": len(raw_body),
                            }
                        }
                    )
                    return

                if "/pu/photosupload/putAsset" in self.path:
                    req_j = json.loads(raw_body.decode("utf-8"))
                    puts = mock_state["put_assets"]
                    assert isinstance(puts, list)
                    puts.append(req_j)
                    idx = len(puts)
                    f_entry = req_j["files"][0]
                    asset_id = f"CPLAsset-UPLOADED-{idx:03d}"
                    master_id = f"CPLMaster-UPLOADED-{idx:03d}"
                    self._json(
                        [
                            {
                                "uploadJobId": f"JOB-{idx:03d}",
                                "cplAsset": asset_id,
                                "cplMaster": master_id,
                                "response": {"status": 200},
                            }
                        ]
                    )
                    return

                # 3) CloudKit query / lookup / modify endpoints
                if "/records/query" in self.path:
                    req_j = json.loads(raw_body.decode("utf-8"))
                    q_rtype = req_j["query"].get("recordType", "")
                    if q_rtype == "CPLAlbumByPositionLive":
                        parent_f = [
                            fb
                            for fb in req_j["query"].get("filterBy", [])
                            if fb["fieldName"] == "parentId"
                        ]
                        if parent_f:
                            self._json({"records": []})
                            return
                        self._json(
                            {
                                "records": [
                                    {
                                        "recordName": "ALBUM-HONEYMOON-01",
                                        "recordType": "CPLAlbum",
                                        "fields": {
                                            "albumType": {"value": 0},
                                            "albumNameEnc": {
                                                "type": "ENCRYPTED_BYTES",
                                                "value": base64.b64encode(
                                                    b"honeymoon from ball"
                                                ).decode("ascii"),
                                            },
                                        },
                                    }
                                ]
                            }
                        )
                        return

                    if q_rtype in (
                        "CPLContainerRelationLiveByAssetDate",
                        "CPLAssetAndMasterInSmartAlbumByAssetDate",
                    ):
                        # Verify fast metadata-only desiredKeys (no slow *Res MMCS URL signing!)
                        dkeys = req_j.get("desiredKeys") or []
                        assert "resOriginalRes" not in dkeys
                        if q_rtype == "CPLAssetAndMasterInSmartAlbumByAssetDate":
                            self._json({"records": []})
                            return

                    offset = 0
                    for fb in req_j["query"].get("filterBy", []):
                        if fb["fieldName"] == "startRank":
                            offset = int(fb["fieldValue"]["value"])
                    active_items = [
                        r for r in cloud_records.values() if int(r["is_deleted"]) == 0  # type: ignore[arg-type]
                    ]
                    sliced = active_items[offset : offset + 100]
                    out_recs = []
                    for r in sliced:
                        aid = str(r["asset_id"])
                        mid = str(r["master_id"])
                        b_orig = r["bytes"]
                        assert isinstance(b_orig, bytes)
                        m_fields: dict[str, object] = {
                            "filenameEnc": {
                                "type": "ENCRYPTED_BYTES",
                                "value": base64.b64encode(str(r["filename"]).encode("utf-8")).decode("ascii"),
                            },
                            "resOriginalRes": {
                                "value": {
                                    "size": len(b_orig),
                                    "downloadURL": f"{base_u}/blob/{aid}/orig",
                                }
                            },
                        }
                        if r["live_bytes"] is not None:
                            b_live = r["live_bytes"]
                            assert isinstance(b_live, bytes)
                            m_fields["resOriginalVidComplRes"] = {
                                "value": {
                                    "size": len(b_live),
                                    "downloadURL": f"{base_u}/blob/{aid}/live",
                                }
                            }
                        out_recs.append(
                            {
                                "recordName": mid,
                                "recordType": "CPLMaster",
                                "recordChangeTag": str(r["change_tag"]),
                                "zoneID": {"zoneName": "PrimarySync"},
                                "fields": m_fields,
                            }
                        )
                        out_recs.append(
                            {
                                "recordName": aid,
                                "recordType": "CPLAsset",
                                "recordChangeTag": str(r["change_tag"]),
                                "zoneID": {"zoneName": "PrimarySync"},
                                "fields": {
                                    "masterRef": {"value": {"recordName": mid}},
                                    "assetDate": {"value": r["asset_date_ms"]},
                                    "isDeleted": {"value": r["is_deleted"]},
                                },
                            }
                        )
                    self._json({"records": out_recs})
                    return

                if "/records/modify" in self.path:
                    req_j = json.loads(raw_body.decode("utf-8"))
                    ops = mock_state["modified_ops"]
                    assert isinstance(ops, list)
                    ops.append(req_j)
                    out_recs = []
                    for op in req_j["operations"]:
                        rn = op["record"]["recordName"]
                        del_val = int(op["record"]["fields"]["isDeleted"]["value"])
                        cloud_records[rn]["is_deleted"] = del_val
                        out_recs.append(
                            {
                                "recordName": rn,
                                "recordType": "CPLAsset",
                                "recordChangeTag": "tag-deleted",
                                "fields": {"isDeleted": {"value": del_val}},
                            }
                        )
                    self._json({"records": out_recs})
                    return

                self._json({"records": []})

        apple_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAppleICloudHandler)
        mock_state["port"] = apple_srv.server_address[1]
        threading.Thread(target=apple_srv.serve_forever, daemon=True).start()

        try:
            # Write authentic icloudpd LWPCookieJar + .session JSON into var/icloud_cookies
            apple_id = "wts027414@yahoo.com.hk"
            self.cfg.save(
                {
                    "icloud_managed": {"apple_id": apple_id},
                    "icloud_bidirectional": {
                        "auto_upload_to_icloud": True,
                        "upload_modified_coexist": True,
                        "delete_mode": "semi_auto",
                        "delete_circuit_breaker": 3,
                    },
                }
            )
            slug = icloudpd_cookie_slug(apple_id)
            cookie_dir = self.var / "icloud_cookies"
            cookie_dir.mkdir(parents=True, exist_ok=True)
            jar = http.cookiejar.LWPCookieJar(str(cookie_dir / slug))
            jar.save(ignore_discard=True, ignore_expires=True)
            (cookie_dir / f"{slug}.session").write_text(
                json.dumps(
                    {
                        "client_id": "mock-client-id-001",
                        "account_country": "HKG",
                        "session_token": "MOCK_SESSION_TOKEN_2FA",
                        "trust_token": "MOCK_TRUST_TOKEN_30D",
                    }
                ),
                encoding="utf-8",
            )

            ck_client = ICloudCloudKitClient(
                self.cfg,
                setup_endpoint_override=f"http://127.0.0.1:{mock_state['port']}/setup/ws/1",
                allow_http_upload=True,
            )
            engine = SyncEngine(self.cfg, self.db, self.gp, self.ic, cloudkit=ck_client)

            # ------------------------------------------------------------------
            # STEP 1: Initial scan with 3 iCloud items + 1 new fnOS local photo
            # ------------------------------------------------------------------
            heic_p = self.icloud_dir / "2026" / "12" / "IMG_2026.HEIC"
            mov_p = self.icloud_dir / "2026" / "12" / "IMG_2026_HEVC.MOV"
            rest_p = self.icloud_dir / "2026" / "12" / "RESTORE_ME.JPG"
            edit_p = self.icloud_dir / "2026" / "12" / "EDIT_TARGET.JPG"
            heic_p.parent.mkdir(parents=True, exist_ok=True)

            heic_p.write_bytes(live_heic_2026)
            mov_p.write_bytes(live_mov_2026)
            os.utime(heic_p, (ts_2026_ms / 1000.0, ts_2026_ms / 1000.0))
            os.utime(mov_p, (ts_2026_ms / 1000.0, ts_2026_ms / 1000.0))
            rest_p.write_bytes(restore_jpg_bytes)
            edit_p.write_bytes(editable_jpg_orig)

            # Create a Personal Album hardlink for IMG_2026.HEIC
            hardlink_album_manifest(self.icloud_dir, {"北海道": ["2026/12/IMG_2026.HEIC"]})
            album_link = self.icloud_dir / "Albums" / "北海道" / "IMG_2026.HEIC"
            self.assertTrue(album_link.is_file())

            # New fnOS photo -> Choice 3 auto-uploads directly to iCloud!
            new_local_p = self.fnos_local_dir / "FNOS_NEW_CAMERA.JPG"
            new_local_p.write_bytes(b"BRAND_NEW_FNOS_CAMERA_JPEG_DATA")

            r1 = engine.run_sync_cycle("manual")
            self.assertEqual(r1["status"], "success")
            self.assertEqual(r1["stats"]["icloud_uploaded"], 1)
            self.assertEqual(mock_state["account_login_calls"], 1)  # Auto-refreshed 421 cookie!

            uploaded_local = self.db.get_asset_by_path(str(new_local_p.resolve()))
            assert uploaded_local is not None
            self.assertEqual(uploaded_local["icloud_status"], "synced")
            self.assertEqual(uploaded_local["icloud_local_id"], "CPLAsset-UPLOADED-001")

            # Verify pure-CloudKit personal album sync ("honeymoon from ball") links primary + _HEVC.MOV with zero subprocess!
            alb_sync = self.ic.sync_personal_albums_folders(cloudkit_client=ck_client)
            self.assertEqual(alb_sync["albums_synced"], 1)
            hm_dir = self.icloud_dir / "Albums" / "honeymoon from ball"
            self.assertTrue((hm_dir / "IMG_2026.HEIC").is_file())
            self.assertTrue((hm_dir / "IMG_2026_HEVC.MOV").is_file())

            # ------------------------------------------------------------------
            # STEP 2: Choice 2B — Edit/Rotate EDIT_TARGET.JPG in-place on fnOS
            # ------------------------------------------------------------------
            edited_bytes = b"ROTATED_AND_CROPPED_IN_FNOS_PHOTOS_NEW_BYTES_123"
            edit_p.write_bytes(edited_bytes)
            os.utime(edit_p, (time.time() + 5, time.time() + 5))

            r2 = engine.run_sync_cycle("manual")
            self.assertEqual(r2["status"], "success")
            self.assertEqual(r2["stats"]["modified_assets"], 1)
            self.assertEqual(r2["stats"]["icloud_uploaded"], 1)
            # Old original in iCloud MUST remain untouched (coexist mode)!
            self.assertEqual(cloud_records["CPLAsset-EDIT-ORIG"]["is_deleted"], 0)

            # Simulate icloudpd saving the old original alongside as EDIT_TARGET-<size>.JPG -> zero re-upload loop!
            dedup_orig_p = edit_p.parent / f"EDIT_TARGET-{len(editable_jpg_orig)}.JPG"
            dedup_orig_p.write_bytes(editable_jpg_orig)
            r2b = engine.run_sync_cycle("scheduled")
            self.assertEqual(r2b["stats"]["icloud_uploaded"], 0)
            dedup_rec = self.db.get_asset_by_path(str(dedup_orig_p.resolve()))
            assert dedup_rec is not None
            self.assertEqual(dedup_rec["icloud_status"], "synced")

            # ------------------------------------------------------------------
            # STEP 3: Choice 1A — Delete IMG_2026.HEIC (leaving orphan .MOV!) & RESTORE_ME.JPG
            # ------------------------------------------------------------------
            heic_p.unlink()
            rest_p.unlink()
            self.assertTrue(mov_p.is_file())  # Orphan Live Photo .MOV still on disk before scan

            r3 = engine.run_sync_cycle("manual")
            self.assertEqual(r3["status"], "success")
            self.assertEqual(r3["stats"]["deletes_staged"], 2)
            # Orphan .MOV and Albums hardlink must be automatically cleaned/quarantined!
            self.assertFalse(mov_p.exists())
            self.assertFalse(album_link.exists())
            # Not deleted on iCloud yet (waiting for user approval)!
            self.assertEqual(cloud_records["CPLAsset-LIVE-2026"]["is_deleted"], 0)

            # Anti-Zombie Test: icloudpd re-downloads IMG_2026.HEIC before user approves -> immediately quarantined!
            heic_p.write_bytes(live_heic_2026)
            r3_zombie = engine.run_sync_cycle("scheduled")
            self.assertEqual(r3_zombie["stats"]["new_assets"], 0)
            self.assertFalse(heic_p.exists())

            # Approve IMG_2026.HEIC deletion & Restore RESTORE_ME.JPG!
            del_queue = self.db.list_icloud_delete_queue()
            self.assertEqual(len(del_queue), 2)
            live_del = next(d for d in del_queue if d["filename"] == "IMG_2026.HEIC")
            rest_del = next(d for d in del_queue if d["filename"] == "RESTORE_ME.JPG")

            app_res = engine.approve_icloud_deletions(del_ids=[int(live_del["del_id"])])
            self.assertEqual(app_res["approved"], 1)
            self.assertEqual(app_res["failed"], 0)
            # Verify exact 2026 CPLAsset was soft-deleted, NOT the 2024 photo with same filename!
            self.assertEqual(cloud_records["CPLAsset-LIVE-2026"]["is_deleted"], 1)
            self.assertEqual(cloud_records["CPLAsset-OLD-2024"]["is_deleted"], 0)

            # One-Click Restore RESTORE_ME.JPG back from CloudKit!
            rest_res = engine.restore_icloud_deletion(int(rest_del["del_id"]))
            self.assertTrue(rest_res["restored"])
            self.assertTrue(rest_p.is_file())
            self.assertEqual(rest_p.read_bytes(), restore_jpg_bytes)

            # ------------------------------------------------------------------
            # STEP 4: Circuit Breaker Test (>3 deletions at once blocks staging)
            # ------------------------------------------------------------------
            bulk_paths = []
            for i in range(4):
                bp = self.icloud_dir / "2026" / "12" / f"BULK_{i}.JPG"
                bp.write_bytes(f"BULK_PHOTO_PAYLOAD_{i}".encode("ascii"))
                bulk_paths.append(bp)
            engine.run_sync_cycle("manual")
            for bp in bulk_paths:
                bp.unlink()

            r_cb = engine.run_sync_cycle("scheduled")
            self.assertEqual(r_cb["status"], "warning")
            self.assertEqual(r_cb["stats"]["deletes_staged"], 0)
            cb_state = engine.runtime_state()["circuit_breaker"]
            self.assertIsNotNone(cb_state)
            self.assertEqual(cb_state["missing_count"], 4)

            # User explicitly overrides circuit breaker -> all 4 staged into semi-auto queue!
            r_override = engine.run_sync_cycle("manual", bypass_delete_circuit_breaker=True)
            self.assertEqual(r_override["stats"]["deletes_staged"], 4)
            self.assertIsNone(engine.runtime_state()["circuit_breaker"])
        finally:
            apple_srv.shutdown()
            apple_srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
