#!/usr/bin/env python3
"""v0.4.0 Automated Test Suite: Pre-upgrade Backups, iCloud Asset Index, 4-Tier Thumbnails, PIN Cookie, Status/Diagnostics & Bento UI Contracts."""

from __future__ import annotations

import base64
import http.cookiejar
import json
import os
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "fn-photo-bridge" / "app" / "server"
WWW_DIR = ROOT / "fn-photo-bridge" / "app" / "www"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from photobridge import __version__
from photobridge.config import ConfigManager
from photobridge.db import LedgerDB
from photobridge.diagnostics import create_state_backup, list_state_backups
from photobridge.engine import SyncEngine
from photobridge.gphotos import GooglePhotosClient
from photobridge.icloud import ICloudPullManager
from photobridge.icloud_cloudkit import (
    INDEX_DESIRED_KEYS,
    THUMB_DESIRED_KEYS,
    ICloudCloudKitClient,
    icloudpd_cookie_slug,
)
from photobridge.server import PhotoBridgeHTTPServer


def _enc_name(name: str) -> Dict[str, str]:
    return {
        "type": "ENCRYPTED_BYTES",
        "value": base64.b64encode(name.encode("utf-8")).decode("ascii"),
    }


def build_jpeg_with_exif_thumb() -> tuple[bytes, bytes]:
    """Build a synthetic valid JPEG containing an APP1 Exif segment with an embedded >600B JPEG thumbnail."""
    embedded_thumb = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + (
        b"\x11\x22\x33\x44" * 160
    ) + b"\xff\xd9"
    exif_payload = b"Exif\x00\x00II*\x00\x08\x00\x00\x00\x00\x00" + embedded_thumb
    app1_seg = b"\xff\xe1" + struct.pack(">H", 2 + len(exif_payload)) + exif_payload
    main_body = b"\xff\xdb\x00\x43" + (b"\x08" * 65) + b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00" + (
        b"\xaa\xbb\xcc\xdd" * 400
    )
    full_jpeg = b"\xff\xd8" + app1_seg + main_body + b"\xff\xd9"
    return full_jpeg, embedded_thumb


def build_synthetic_live_mov(duration_sec: float = 2.2) -> bytes:
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"qt  ", 0, b"qt  ")
    timescale = 1000
    dur_units = int(duration_sec * timescale)
    mvhd_payload = struct.pack(">B3sIIII", 0, b"\x00\x00\x00", 0, 0, timescale, dur_units) + (b"\x00" * 80)
    mvhd = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    mdat = struct.pack(">I4s", 16, b"mdat") + b"LIVEVID!"
    return ftyp + moov + mdat


class V040BentoThumbsAndIndexSuite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.etc_dir = self.base / "etc"
        self.var_dir = self.base / "var"
        self.tmp_dir = self.base / "tmp"
        self.icloud_dir = self.base / "icloud_watch"
        self.fnos_dir = self.base / "fnos_local"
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
                    "apple_id": "v040@example.com",
                    "include_hidden_album": True,
                    "sync_shared_library": True,
                },
            }
        )
        self.db = LedgerDB(self.var_dir / "photobridge.db")
        self.gp = GooglePhotosClient(self.cfg_mgr)
        self.ic = ICloudPullManager(self.cfg_mgr)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_icloud_cookies(self, apple_id: str = "v040@example.com") -> None:
        cookie_dir = self.var_dir / "icloud_cookies"
        cookie_dir.mkdir(parents=True, exist_ok=True)
        slug = icloudpd_cookie_slug(apple_id)
        jar = http.cookiejar.LWPCookieJar(str(cookie_dir / slug))
        jar.save(ignore_discard=True, ignore_expires=True)
        (cookie_dir / f"{slug}.session").write_text(
            json.dumps({"session_token": "tok-v040", "trust_token": "trust-v040"}),
            encoding="utf-8",
        )

    def test_pre_upgrade_backup_integrity_cli_and_keep_three_retention(self) -> None:
        sample = self.fnos_dir / "BACKUP_CHECK.JPG"
        sample.write_bytes(b"\xff\xd8\xff\xe0backup-payload" * 10 + b"\xff\xd9")
        engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic)
        engine.run_sync_cycle("manual")

        for i in range(1, 5):
            snap = create_state_backup(self.etc_dir, self.var_dir, keep=3, label=f"step{i}")
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertIn("photobridge.db", snap["files"])
            self.assertIn("settings.json", snap["files"])

        snaps = list_state_backups(self.var_dir)
        self.assertEqual(len(snaps), 3)

        # Verify SQLite online backup copy is intact and queryable
        latest_dir = self.var_dir / "backups" / snaps[0]["name"]
        conn = sqlite3.connect(str(latest_dir / "photobridge.db"))
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()
        backed_cfg = json.loads((latest_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(backed_cfg["icloud_watch_dir"], str(self.icloud_dir))

        # Exercise main.py --init-only --pre-upgrade-backup (same command invoked by cmd/upgrade_callback)
        res = subprocess.run(
            [
                sys.executable,
                str(SERVER_DIR / "main.py"),
                "--init-only",
                "--pre-upgrade-backup",
                "--etc",
                str(self.etc_dir),
                "--var",
                str(self.var_dir),
                "--tmp",
                str(self.tmp_dir),
                "--www",
                str(WWW_DIR),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(len(list_state_backups(self.var_dir)), 3)

    def test_icloud_index_backfill_and_four_tier_thumbnails_end_to_end(self) -> None:
        # Timestamps for duplicate-filename disambiguation across years
        ts_2024_sec = 1705276800  # 2024-01-15T00:00:00Z
        ts_2026_sec = 1781481600  # 2026-06-15T00:00:00Z

        # Local files in icloud_watch_dir (originally pulled by icloudpd without CloudKit IDs in DB)
        (self.icloud_dir / "2026" / "05").mkdir(parents=True, exist_ok=True)
        (self.icloud_dir / "2024" / "01").mkdir(parents=True, exist_ok=True)
        (self.icloud_dir / "2026" / "06").mkdir(parents=True, exist_ok=True)
        (self.icloud_dir / "SharedLibrary").mkdir(parents=True, exist_ok=True)

        p_unicode = self.icloud_dir / "2026" / "05" / "_01.HEIC"  # icloudpd stripped "香港旅行_01.HEIC"
        p_dedup = self.icloud_dir / "2026" / "05" / "IMG_1001-24.HEIC"
        p_adj = self.icloud_dir / "2026" / "05" / "IMG_1001-adjusted.JPG"
        p_dup_2024 = self.icloud_dir / "2024" / "01" / "IMG_DUP.HEIC"
        p_dup_2026 = self.icloud_dir / "2026" / "06" / "IMG_DUP.HEIC"
        p_shared = self.icloud_dir / "SharedLibrary" / "FAM_PIC.HEIC"
        p_to_delete = self.icloud_dir / "2026" / "05" / "TO_DELETE.HEIC"
        p_unindexed_heic = self.icloud_dir / "2026" / "05" / "OFFLINE_NEW.HEIC"

        p_unicode.write_bytes(b"HEIC_UNICODE_PAYLOAD_001")
        p_dedup.write_bytes(b"HEIC_1001_24BYTES_EXACT!")  # exactly 24 bytes matching -24 suffix
        p_adj.write_bytes(b"\xff\xd8\xff\xe0ADJUSTED_LOCAL_JPEG_BYTES\xff\xd9")
        p_dup_2024.write_bytes(b"HEIC_DUP_2024_BYTES")
        os.utime(str(p_dup_2024), (ts_2024_sec, ts_2024_sec))
        p_dup_2026.write_bytes(b"HEIC_DUP_2026_BYTES")
        os.utime(str(p_dup_2026), (ts_2026_sec, ts_2026_sec))
        p_shared.write_bytes(b"HEIC_SHARED_LIB_BYTES")
        p_to_delete.write_bytes(b"HEIC_WILL_BE_DELETED_LOCALLY")
        p_unindexed_heic.write_bytes(b"HEIC_NOT_IN_CLOUD_INDEX_YET")

        # Local fnOS files for Tier 2 (EXIF embedded thumb), Tier 3 (PNG + Live Photo), Tier 4 (standalone MOV)
        full_exif_jpg, embedded_exif_thumb = build_jpeg_with_exif_thumb()
        p_exif_jpg = self.fnos_dir / "CAMERA_EXIF.JPG"
        p_exif_jpg.write_bytes(full_exif_jpg)

        png_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00\x11\x22\x33" * 32)
        p_png = self.fnos_dir / "SCREENSHOT.PNG"
        p_png.write_bytes(png_bytes)

        live_jpg_bytes = b"\xff\xd8\xff\xe0PLAIN_LIVE_PHOTO_STILL\xff\xd9"
        p_live_jpg = self.fnos_dir / "LIVE_PAIR.JPG"
        p_live_mov = self.fnos_dir / "LIVE_PAIR.MOV"
        p_live_jpg.write_bytes(live_jpg_bytes)
        p_live_mov.write_bytes(build_synthetic_live_mov(2.1))

        p_long_mov = self.fnos_dir / "HOLIDAY_CLIP.MOV"
        p_long_mov.write_bytes(build_synthetic_live_mov(25.0))

        # Disable auto_upload_to_icloud during local fixture scan so we strictly test index & thumbnails
        self.cfg_mgr.save({"icloud_bidirectional": {"auto_upload_to_icloud": False}})

        mock_state: Dict[str, Any] = {
            "url": "",
            "index_query_keys": [],
            "lookup_calls": [],
            "shared_lookup_zones": [],
        }
        ck_sm_jpeg = b"\xff\xd8\xff\xe0APPLE_CLOUDKIT_SM_THUMB_JPEG\xff\xd9"
        ck_lg_jpeg = b"\xff\xd8\xff\xe0APPLE_CLOUDKIT_LG_PREVIEW_JPEG_HIGHRES\xff\xd9"

        class MockAppleV040Handler(BaseHTTPRequestHandler):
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
                if self.path.startswith("/mmcs/thumb_sm/"):
                    mid = self.path.rsplit("/", 1)[-1]
                    body = ck_sm_jpeg + mid.encode("ascii")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/mmcs/thumb_lg/"):
                    mid = self.path.rsplit("/", 1)[-1]
                    body = ck_lg_jpeg + mid.encode("ascii")
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self._json({}, status=404)

            def do_POST(self) -> None:
                clean_path = urllib.parse.urlsplit(self.path).path
                ln = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
                base_u = mock_state["url"]

                if clean_path.startswith("/setup/ws/1/validate"):
                    self._json(
                        {
                            "dsInfo": {"dsid": "90001", "appleId": "v040@example.com"},
                            "webservices": {"ckdatabasews": {"url": base_u}},
                        }
                    )
                    return

                if clean_path.endswith("/private/zones/list"):
                    self._json({"zones": [{"zoneID": {"zoneName": "PrimarySync"}}]})
                    return

                if clean_path.endswith("/shared/zones/list"):
                    self._json(
                        {
                            "zones": [
                                {
                                    "zoneID": {
                                        "zoneName": "SharedSync-FAM1",
                                        "ownerRecordName": "_owner123",
                                    }
                                }
                            ]
                        }
                    )
                    return

                if clean_path.endswith("/records/query"):
                    dkeys = body.get("desiredKeys") or []
                    mock_state["index_query_keys"].append(dkeys)
                    q = body.get("query") or {}
                    rtype = q.get("recordType")
                    zname = (body.get("zoneID") or {}).get("zoneName")
                    start_rank = 0
                    for fb in q.get("filterBy") or []:
                        if fb.get("fieldName") == "startRank":
                            start_rank = int((fb.get("fieldValue") or {}).get("value") or 0)

                    if zname == "PrimarySync" and rtype == "CPLAssetAndMasterByAssetDateWithoutHiddenOrDeleted":
                        if start_rank == 0:
                            self._json(
                                {
                                    "records": [
                                        {
                                            "recordType": "CPLMaster",
                                            "recordName": "MAS-UNI",
                                            "fields": {
                                                "filenameEnc": _enc_name("香港旅行_01.HEIC"),
                                                "itemType": {"value": "public.heic"},
                                            },
                                        },
                                        {
                                            "recordType": "CPLAsset",
                                            "recordName": "ASS-UNI",
                                            "fields": {
                                                "assetDate": {"value": 1778803200000},
                                                "masterRef": {"value": {"recordName": "MAS-UNI"}},
                                            },
                                        },
                                        {
                                            "recordType": "CPLMaster",
                                            "recordName": "MAS-1001",
                                            "fields": {
                                                "filenameEnc": _enc_name("IMG_1001.HEIC"),
                                                "itemType": {"value": "public.heic"},
                                            },
                                        },
                                        {
                                            "recordType": "CPLAsset",
                                            "recordName": "ASS-1001",
                                            "fields": {
                                                "assetDate": {"value": 1778803300000},
                                                "masterRef": {"value": {"recordName": "MAS-1001"}},
                                            },
                                        },
                                        {
                                            "recordType": "CPLMaster",
                                            "recordName": "MAS-DEL",
                                            "fields": {
                                                "filenameEnc": _enc_name("TO_DELETE.HEIC"),
                                                "itemType": {"value": "public.heic"},
                                            },
                                        },
                                        {
                                            "recordType": "CPLAsset",
                                            "recordName": "ASS-DEL",
                                            "fields": {
                                                "assetDate": {"value": 1778803400000},
                                                "masterRef": {"value": {"recordName": "MAS-DEL"}},
                                            },
                                        },
                                    ]
                                }
                            )
                            return
                        if start_rank == 3:
                            self._json(
                                {
                                    "records": [
                                        {
                                            "recordType": "CPLMaster",
                                            "recordName": "MAS-DUP-2024",
                                            "fields": {
                                                "filenameEnc": _enc_name("IMG_DUP.HEIC"),
                                                "itemType": {"value": "public.heic"},
                                            },
                                        },
                                        {
                                            "recordType": "CPLAsset",
                                            "recordName": "ASS-DUP-2024",
                                            "fields": {
                                                "assetDate": {"value": ts_2024_sec * 1000},
                                                "masterRef": {"value": {"recordName": "MAS-DUP-2024"}},
                                            },
                                        },
                                        {
                                            "recordType": "CPLMaster",
                                            "recordName": "MAS-DUP-2026",
                                            "fields": {
                                                "filenameEnc": _enc_name("IMG_DUP.HEIC"),
                                                "itemType": {"value": "public.heic"},
                                            },
                                        },
                                        {
                                            "recordType": "CPLAsset",
                                            "recordName": "ASS-DUP-2026",
                                            "fields": {
                                                "assetDate": {"value": ts_2026_sec * 1000},
                                                "masterRef": {"value": {"recordName": "MAS-DUP-2026"}},
                                            },
                                        },
                                    ]
                                }
                            )
                            return
                        self._json({"records": []})
                        return

                    if zname == "SharedSync-FAM1" and "/shared/" in clean_path and start_rank == 0:
                        self._json(
                            {
                                "records": [
                                    {
                                        "recordType": "CPLMaster",
                                        "recordName": "MAS-SHARED-1",
                                        "fields": {
                                            "filenameEnc": _enc_name("FAM_PIC.HEIC"),
                                            "itemType": {"value": "public.heic"},
                                        },
                                    },
                                    {
                                        "recordType": "CPLAsset",
                                        "recordName": "ASS-SHARED-1",
                                        "fields": {
                                            "assetDate": {"value": 1778803500000},
                                            "masterRef": {"value": {"recordName": "MAS-SHARED-1"}},
                                        },
                                    },
                                ]
                            }
                        )
                        return

                    self._json({"records": []})
                    return

                if clean_path.endswith("/records/lookup"):
                    req_names = [r["recordName"] for r in (body.get("records") or [])]
                    mock_state["lookup_calls"].append(
                        {
                            "path": clean_path,
                            "records": req_names,
                            "desiredKeys": body.get("desiredKeys"),
                            "zoneID": body.get("zoneID"),
                        }
                    )
                    if "/shared/" in clean_path:
                        mock_state["shared_lookup_zones"].append(body.get("zoneID"))
                    out_recs = [
                        {
                            "recordName": rn,
                            "recordType": "CPLMaster",
                            "fields": {
                                "resJPEGThumbRes": {"value": {"downloadURL": f"{base_u}/mmcs/thumb_sm/{rn}"}},
                                "resJPEGMedRes": {"value": {"downloadURL": f"{base_u}/mmcs/thumb_lg/{rn}"}},
                            },
                        }
                        for rn in req_names
                    ]
                    self._json({"records": out_recs})
                    return

                self._json({}, status=404)

        ck_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAppleV040Handler)
        mock_state["url"] = f"http://127.0.0.1:{ck_srv.server_address[1]}"
        threading.Thread(target=ck_srv.serve_forever, daemon=True).start()

        ck_client = ICloudCloudKitClient(
            self.cfg_mgr,
            setup_endpoint_override=f"{mock_state['url']}/setup/ws/1",
            allow_http_upload=True,
        )
        engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic, cloudkit=ck_client)
        httpd = PhotoBridgeHTTPServer(
            ("127.0.0.1", 0), WWW_DIR, self.cfg_mgr, self.db, self.gp, self.ic, engine
        )
        # Force deterministic pure-Python Tier 2 EXIF / Tier 3 / Tier 4 behavior regardless of host tools
        httpd.thumbs.allow_external_tools = False
        port = httpd.server_address[1]
        base_http = f"http://127.0.0.1:{port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        try:
            # 1) Initial scan + delete TO_DELETE.HEIC BEFORE CloudKit index exists!
            engine.run_sync_cycle("manual")
            p_to_delete.unlink()
            r_del = engine.run_sync_cycle("manual")
            self.assertEqual(r_del["stats"]["deletes_staged"], 1)
            # Simulate quarantine file also gone so deleted HEIC relies 100% on CloudKit index + Tier 1!
            del_rows_before = self.db.list_icloud_delete_queue()
            self.assertEqual(len(del_rows_before), 1)
            del_id = int(del_rows_before[0]["del_id"])
            qpath = del_rows_before[0].get("quarantine_path")
            if qpath and Path(qpath).exists():
                Path(qpath).unlink()

            # Before index exists: unindexed offline HEIC serves crisp SVG placeholder (Tier 4, short max-age=45)
            unindexed_rec = self.db.get_asset_by_path(str(p_unindexed_heic.resolve()))
            assert unindexed_rec is not None
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={unindexed_rec['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier4_placeholder")
                self.assertIn("image/svg+xml", resp.headers.get("Content-Type") or "")
                self.assertIn("max-age=45", resp.headers.get("Cache-Control") or "")
                svg_txt = resp.read().decode("utf-8")
                self.assertIn("<svg", svg_txt)
                self.assertIn("HEIC", svg_txt)

            # 2) Enable CloudKit cookies, build lightweight background iCloud asset index & verify zero *Res keys requested
            self._seed_icloud_cookies()
            idx_res = engine.refresh_icloud_asset_index()
            self.assertEqual(idx_res["status"], "ok")
            self.assertEqual(idx_res["indexed"], 6)
            for qkeys in mock_state["index_query_keys"]:
                self.assertEqual(qkeys, INDEX_DESIRED_KEYS)
                for forbidden in ("resOriginalRes", "resJPEGFullRes", "resJPEGThumbRes"):
                    self.assertNotIn(forbidden, qkeys)

            # Verify accurate local master ID backfill across Unicode, size-dedup, -adjusted, year duplicates, and SharedLibrary
            rec_uni = self.db.get_asset_by_path(str(p_unicode.resolve()))
            rec_dedup = self.db.get_asset_by_path(str(p_dedup.resolve()))
            rec_adj = self.db.get_asset_by_path(str(p_adj.resolve()))
            rec_2024 = self.db.get_asset_by_path(str(p_dup_2024.resolve()))
            rec_2026 = self.db.get_asset_by_path(str(p_dup_2026.resolve()))
            rec_shared = self.db.get_asset_by_path(str(p_shared.resolve()))
            assert rec_uni and rec_dedup and rec_adj and rec_2024 and rec_2026 and rec_shared

            self.assertEqual(rec_uni["icloud_master_id"], "MAS-UNI")
            self.assertEqual(rec_dedup["icloud_master_id"], "MAS-1001")
            self.assertEqual(rec_adj["icloud_master_id"], "MAS-1001")
            self.assertEqual(rec_2024["icloud_master_id"], "MAS-DUP-2024")
            self.assertEqual(rec_2026["icloud_master_id"], "MAS-DUP-2026")
            self.assertEqual(rec_shared["icloud_master_id"], "MAS-SHARED-1")
            self.assertEqual(rec_shared["icloud_zone_name"], "SharedSync-FAM1")

            # Deleted item in icloud_delete_queue must ALSO have its cpl_master_id backfilled!
            del_after = self.db.get_icloud_delete_item(del_id)
            assert del_after is not None
            self.assertEqual(del_after["cpl_master_id"], "MAS-DEL")

            # 3) Tier 1: Fetch thumbnail for DELETED local HEIC via del_id -> batched CloudKit lookup!
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?del_id={del_id}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier1_icloud")
                self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg")
                etag_del = resp.headers.get("ETag")
                self.assertEqual(resp.read(), ck_sm_jpeg + b"MAS-DEL")

            # Sibling PrimarySync HEICs should have been pre-batched in that single records/lookup call!
            self.assertEqual(len(mock_state["lookup_calls"]), 1)
            self.assertEqual(mock_state["lookup_calls"][0]["desiredKeys"], THUMB_DESIRED_KEYS)
            self.assertGreaterEqual(len(mock_state["lookup_calls"][0]["records"]), 5)

            # Requesting sibling Unicode HEIC sm & lg uses cached signed URLs (ZERO extra records/lookup calls!)
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_uni['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier1_icloud")
                self.assertEqual(resp.read(), ck_sm_jpeg + b"MAS-UNI")
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_uni['id']}&size=lg", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier1_icloud")
                self.assertEqual(resp.read(), ck_lg_jpeg + b"MAS-UNI")
            self.assertEqual(len(mock_state["lookup_calls"]), 1)

            # Second request hits disk cache ("cache") + If-None-Match returns 304 Not Modified!
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?del_id={del_id}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "cache")
            req_304 = urllib.request.Request(
                f"{base_http}/api/media/thumb?del_id={del_id}&size=sm",
                headers={"If-None-Match": etag_del or ""},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx304:
                urllib.request.urlopen(req_304, timeout=5)
            self.assertEqual(ctx304.exception.code, 304)

            # Shared Library participant HEIC lookup must pass ownerRecordName in shared zoneID!
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_shared['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier1_icloud")
                self.assertEqual(resp.read(), ck_sm_jpeg + b"MAS-SHARED-1")
            self.assertEqual(
                mock_state["shared_lookup_zones"],
                [{"zoneName": "SharedSync-FAM1", "ownerRecordName": "_owner123"}],
            )

            # Local -adjusted.JPG: sm uses CloudKit thumb, but lg prefers crisp local JPEG directly!
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_adj['id']}&size=lg", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier3_native")
                self.assertEqual(resp.read(), p_adj.read_bytes())

            # 4) Tier 2: Local JPEG with APP1 Exif embedded thumbnail -> sm extracts Exif thumb, lg serves full JPEG
            rec_exif = self.db.get_asset_by_path(str(p_exif_jpg.resolve()))
            assert rec_exif is not None
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_exif['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier2_local_tool")
                self.assertEqual(resp.read(), embedded_exif_thumb)
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_exif['id']}&size=lg", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier3_native")
                self.assertEqual(resp.read(), full_exif_jpg)

            # 5) Tier 3: PNG passthrough & Live Photo companion .MOV redirecting to paired primary photo
            rec_png = self.db.get_asset_by_path(str(p_png.resolve()))
            rec_live_mov = self.db.get_asset_by_path(str(p_live_mov.resolve()))
            rec_long_mov = self.db.get_asset_by_path(str(p_long_mov.resolve()))
            assert rec_png and rec_live_mov and rec_long_mov

            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_png['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier3_native")
                self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                self.assertEqual(resp.read(), png_bytes)

            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_live_mov['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier3_native")
                self.assertEqual(resp.read(), live_jpg_bytes)

            # Standalone video without ffmpeg falls back cleanly to Tier 4 video SVG card
            with urllib.request.urlopen(
                f"{base_http}/api/media/thumb?asset_id={rec_long_mov['id']}&size=sm", timeout=5
            ) as resp:
                self.assertEqual(resp.headers.get("X-Thumb-Tier"), "tier4_placeholder")
                self.assertIn(b"<polygon", resp.read())

            # 6) LRU disk cache pruning & strict parameter validation (no raw path parameter accepted)
            httpd.thumbs.max_cache_bytes = 4096
            for i in range(6):
                cp = httpd.thumbs.cache_dir / f"lru_test_{i}.jpg"
                cp.write_bytes(b"\xff\xd8" + (b"X" * 1000) + b"\xff\xd9")
                os.utime(str(cp), (1700000000 + i * 60, 1700000000 + i * 60))
            evicted = httpd.thumbs.prune_cache_if_needed(force=True)
            self.assertGreater(evicted, 0)
            self.assertLessEqual(httpd.thumbs.cache_stats()["total_bytes"], int(4096 * 0.85))
            self.assertFalse((httpd.thumbs.cache_dir / "lru_test_0.jpg").exists())
            self.assertTrue((httpd.thumbs.cache_dir / "lru_test_5.jpg").exists())

            for bad_qs, expected_code in (
                ("", 400),
                ("asset_id=1&del_id=1", 400),
                ("asset_id=../../etc/passwd", 400),
                ("asset_id=1&size=huge", 400),
                ("asset_id=999999", 404),
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                    urllib.request.urlopen(f"{base_http}/api/media/thumb?{bad_qs}", timeout=5)
                self.assertEqual(ctx_bad.exception.code, expected_code)
        finally:
            httpd.shutdown()
            httpd.server_close()
            ck_srv.shutdown()
            ck_srv.server_close()

    def test_pin_cookie_auth_for_img_thumbnails_and_pin_rotation(self) -> None:
        img_path = self.fnos_dir / "PIN_PROTECTED.JPG"
        img_bytes = b"\xff\xd8\xff\xe0PIN_GUARDED_IMAGE\xff\xd9"
        img_path.write_bytes(img_bytes)

        self.cfg_mgr.save(
            {
                "security": {"admin_pin": "2468"},
                "icloud_bidirectional": {"auto_upload_to_icloud": False},
            }
        )
        engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic)
        engine.run_sync_cycle("manual")
        asset = self.db.get_asset_by_path(str(img_path.resolve()))
        assert asset is not None

        httpd = PhotoBridgeHTTPServer(
            ("127.0.0.1", 0), WWW_DIR, self.cfg_mgr, self.db, self.gp, self.ic, engine
        )
        port = httpd.server_address[1]
        base_http = f"http://127.0.0.1:{port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            # 1) Unauthenticated requests to JSON APIs and thumbnail endpoint must 401 with pin_required
            for ep in (
                "/api/status",
                "/api/diagnostics",
                "/api/overview",
                f"/api/media/thumb?asset_id={asset['id']}&size=sm",
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx401:
                    urllib.request.urlopen(f"{base_http}{ep}", timeout=5)
                self.assertEqual(ctx401.exception.code, 401)
                err_payload = json.loads(ctx401.exception.read().decode("utf-8"))
                self.assertTrue(err_payload.get("pin_required"))

            # 2) Authenticate via X-Admin-Pin on /api/status -> server issues HttpOnly SameSite=Strict pb_pin_auth cookie
            req_auth = urllib.request.Request(
                f"{base_http}/api/status",
                headers={"X-Admin-Pin": "2468"},
            )
            with urllib.request.urlopen(req_auth, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                set_cookie = resp.headers.get("Set-Cookie") or ""
                self.assertIn("pb_pin_auth=", set_cookie)
                self.assertIn("HttpOnly", set_cookie)
                self.assertIn("SameSite=Strict", set_cookie)
                cookie_pair = set_cookie.split(";", 1)[0]

            # 3) Plain <img src="api/media/thumb?..."> sends Cookie ONLY (no X-Admin-Pin header) -> 200 OK!
            req_img = urllib.request.Request(
                f"{base_http}/api/media/thumb?asset_id={asset['id']}&size=sm",
                headers={"Cookie": cookie_pair},
            )
            with urllib.request.urlopen(req_img, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), img_bytes)

            # 4) JSON API endpoints still require explicit X-Admin-Pin header (cookie alone is rejected)
            req_api_cookie_only = urllib.request.Request(
                f"{base_http}/api/overview",
                headers={"Cookie": cookie_pair},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_cookie_only:
                urllib.request.urlopen(req_api_cookie_only, timeout=5)
            self.assertEqual(ctx_cookie_only.exception.code, 401)

            # 5) Rotate PIN from 2468 -> 9753 using current X-Admin-Pin: 2468
            req_rotate = urllib.request.Request(
                f"{base_http}/api/settings",
                data=json.dumps({"security": {"admin_pin": "9753"}}).encode("utf-8"),
                headers={
                    "X-Admin-Pin": "2468",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req_rotate, timeout=5) as resp:
                self.assertEqual(resp.status, 200)

            # Old cookie is immediately invalidated for thumbnails
            with self.assertRaises(urllib.error.HTTPError) as ctx_old_cookie:
                urllib.request.urlopen(req_img, timeout=5)
            self.assertEqual(ctx_old_cookie.exception.code, 401)

            # Unlocking with new PIN 9753 issues fresh working cookie
            req_new = urllib.request.Request(
                f"{base_http}/api/status",
                headers={"X-Admin-Pin": "9753"},
            )
            with urllib.request.urlopen(req_new, timeout=5) as resp:
                new_cookie = (resp.headers.get("Set-Cookie") or "").split(";", 1)[0]
            req_img_new = urllib.request.Request(
                f"{base_http}/api/media/thumb?asset_id={asset['id']}&size=sm",
                headers={"Cookie": new_cookie},
            )
            with urllib.request.urlopen(req_img_new, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), img_bytes)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_status_diagnostics_endpoints_and_bento_frontend_contracts(self) -> None:
        create_state_backup(self.etc_dir, self.var_dir, keep=3, label="diagtest")
        engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic)
        httpd = PhotoBridgeHTTPServer(
            ("127.0.0.1", 0), WWW_DIR, self.cfg_mgr, self.db, self.gp, self.ic, engine
        )
        port = httpd.server_address[1]
        base_http = f"http://127.0.0.1:{port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            with urllib.request.urlopen(f"{base_http}/api/status", timeout=5) as resp:
                st = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(st["version"], "0.5.0")
            self.assertEqual(__version__, "0.5.0")
            self.assertIn("active_flow", st["runtime"])
            self.assertIn("rate_mbps", st["runtime"])
            self.assertIn("phase_done", st["runtime"])
            self.assertIn("phase_total", st["runtime"])
            self.assertIn("icloud", st["connections"])
            self.assertIn("fnos", st["connections"])
            self.assertIn("gphotos", st["connections"])
            self.assertIn("pending_deletes", st["badges"])

            with urllib.request.urlopen(f"{base_http}/api/diagnostics", timeout=5) as resp:
                diag = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(diag["version"], "0.5.0")
            self.assertEqual(diag["engine_backend"], "python")
            self.assertIn(diag["cpu_arch"]["fnos_platform"], ("x86", "arm", diag["cpu_arch"]["raw"].lower()))
            self.assertGreater(diag["memory"]["photobridge_rss_bytes"], 0)
            self.assertEqual(
                diag["memory"]["total_rss_mb"],
                round(diag["memory"]["photobridge_rss_mb"] + diag["memory"]["icloudpd_rss_mb"], 2),
            )
            self.assertTrue(diag["thumb_capabilities"]["icloud_cloudkit_thumb"])
            self.assertEqual(len(diag["backups"]), 1)

            # Static HTML + ES Module serving checks
            with urllib.request.urlopen(f"{base_http}/", timeout=5) as resp:
                html_txt = resp.read().decode("utf-8")
            self.assertIn('data-theme="light"', html_txt)
            self.assertIn('href="./styles.css"', html_txt)
            self.assertIn('type="module" src="./js/app.js"', html_txt)
            # Zero external CDN stylesheets, scripts, or fonts
            self.assertIsNone(re.search(r'<(?:script|link)\b[^>]+https?://', html_txt, re.I))

            for mod_path in ("/js/app.js", "/js/dashboard.js", "/js/api.js", "/js/utils.js", "/app.js"):
                with urllib.request.urlopen(f"{base_http}{mod_path}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/javascript", resp.headers.get("Content-Type") or "")

            css_txt = (WWW_DIR / "styles.css").read_text(encoding="utf-8")
            self.assertIn("#F5F7FA", css_txt)
            self.assertIn("#0071E3", css_txt)
            self.assertIn("tabular-nums", css_txt)
            self.assertIn("prefers-reduced-motion", css_txt)
            self.assertIsNone(re.search(r"https?://", css_txt, re.I))

            # Full DOM ID parity contract between index.html and all ES modules
            html_ids = set(re.findall(r'\bid="([^"]+)"', html_txt))
            id_patterns = (
                r'\$\(\s*"([^"]+)"\s*\)',
                r'getElementById\(\s*"([^"]+)"\s*\)',
                r'onClick\(\s*"([^"]+)"',
                r'numInput\(\s*"([^"]+)"',
                r'setDonutProgress\(\s*"([^"]+)"',
            )
            missing_ids: Dict[str, List[str]] = {}
            for jf in sorted((WWW_DIR / "js").glob("*.js")):
                jtxt = jf.read_text(encoding="utf-8")
                for pat in id_patterns:
                    for ref_id in re.findall(pat, jtxt):
                        if ref_id not in html_ids:
                            missing_ids.setdefault(ref_id, []).append(jf.name)
            self.assertEqual(missing_ids, {}, msg=f"JS references missing DOM IDs: {missing_ids}")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v041_audit_regressions_heic_ffmpeg_guard_5200_backfill_and_live_dedup(self) -> None:
        from unittest import mock
        from photobridge.thumbs import ThumbService

        # 1) Legacy pre-v0.4.1 unprefixed .jpg cache files are automatically purged on startup
        cache_dir = self.var_dir / "thumb_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        legacy_file = cache_dir / "deadbeef1234567890abcdef_sm.jpg"
        v2_file = cache_dir / "v2_deadbeef1234567890abcdef_sm.jpg"
        legacy_file.write_bytes(b"\xff\xd8legacy\xff\xd9")
        v2_file.write_bytes(b"\xff\xd8valid_v2\xff\xd9")

        engine = SyncEngine(self.cfg_mgr, self.db, self.gp, self.ic)
        tsvc = ThumbService(var_dir=self.var_dir, db=self.db, cloudkit=engine.cloudkit)
        self.assertFalse(legacy_file.exists())
        self.assertTrue(v2_file.exists())

        # 2) Mock ffmpeg binary: MUST be invoked for .MOV video, MUST NEVER be invoked for .HEIC photo!
        fake_ffmpeg = self.base / "fake_ffmpeg.sh"
        ffmpeg_log = self.base / "ffmpeg_calls.log"
        fake_ffmpeg.write_text(
            "#!/bin/sh\n"
            f"echo \"$*\" >> '{ffmpeg_log}'\n"
            "for last; do true; done\n"
            "printf '\\377\\330\\377\\340FAKE_FFMPEG_FRAME' > \"$last\"\n"
            "dd if=/dev/zero bs=200 count=1 >> \"$last\" 2>/dev/null\n"
            "printf '\\377\\331' >> \"$last\"\n",
            encoding="utf-8",
        )
        fake_ffmpeg.chmod(0o755)

        p_heic = self.fnos_dir / "GRID_IPHONE.HEIC"
        p_heic.write_bytes(b"FAKE_GRID_HEIC_48MP_PAYLOAD")
        p_live_jpg = self.fnos_dir / "FILM_LIVE.JPG"
        p_live_mov = self.fnos_dir / "FILM_LIVE.MOV"
        p_live_jpg.write_bytes(b"\xff\xd8\xff\xe0LIVE_STILL\xff\xd9")
        p_live_mov.write_bytes(build_synthetic_live_mov(2.0))
        p_standalone_mov = self.fnos_dir / "STANDALONE_30S.MOV"
        p_standalone_mov.write_bytes(build_synthetic_live_mov(30.0))

        self.cfg_mgr.save({"icloud_bidirectional": {"auto_upload_to_icloud": False}})
        engine.run_sync_cycle("manual")

        # 3) Recent Filmstrip must exclude live_video companion (.MOV) while keeping primary_photo + standalone video!
        recent_names = [a["filename"] for a in self.db.get_dashboard_stats()["recent_assets"]]
        self.assertIn("FILM_LIVE.JPG", recent_names)
        self.assertIn("STANDALONE_30S.MOV", recent_names)
        self.assertNotIn("FILM_LIVE.MOV", recent_names)

        heic_row = self.db.get_asset_by_path(str(p_heic.resolve()))
        mov_row = self.db.get_asset_by_path(str(p_standalone_mov.resolve()))
        assert heic_row and mov_row

        with mock.patch("photobridge.thumbs.detect_available_thumb_tools", return_value={"ffmpeg": str(fake_ffmpeg)}):
            heic_thumb = tsvc.get_thumbnail(asset_id=int(heic_row["id"]), size="sm")
            assert heic_thumb is not None
            self.assertEqual(heic_thumb.tier, "tier4_placeholder")
            self.assertFalse(ffmpeg_log.exists(), "ffmpeg must NEVER be called on .HEIC grid photos!")

            mov_thumb = tsvc.get_thumbnail(asset_id=int(mov_row["id"]), size="sm")
            assert mov_thumb is not None
            self.assertEqual(mov_thumb.tier, "tier2_local_tool")
            self.assertTrue(ffmpeg_log.is_file(), "ffmpeg SHOULD be called on standalone .MOV video!")

        # 4) Cursor backfill across > 5,000 unlinked local iCloud assets (no 5,000-row ceiling)
        now_iso = "2026-12-26T00:00:00+00:00"
        with self.db.write_tx() as conn:
            bulk_rows = [
                (
                    f"uuid-bulk-{i}",
                    f"2026/12/BULK_{i}.HEIC",
                    str(self.icloud_dir / f"BULK_{i}.HEIC"),
                    str(self.icloud_dir),
                    f"BULK_{i}.HEIC",
                    f"bulk_{i}",
                    ".heic",
                    "image/heic",
                    "photo",
                    1024,
                    1780000000000000000,
                    f"sha-bulk-{i}",
                    "icloud",
                    now_iso,
                    now_iso,
                )
                for i in range(5205)
            ]
            conn.executemany(
                """
                INSERT INTO media_assets (
                    asset_uuid, rel_path, abs_path, root_dir, filename, stem_key, ext,
                    mime_type, media_kind, file_size, mtime_ns, sha256, origin_source,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                bulk_rows,
            )

        self.db.upsert_icloud_asset_index_batch(
            [
                {
                    "cpl_asset_id": "ASS-BULK-0",
                    "cpl_master_id": "MAS-BULK-0",
                    "filename": "BULK_0.HEIC",
                    "filename_ascii_lower": "bulk_0.heic",
                    "filename_unicode_lower": "bulk_0.heic",
                },
                {
                    "cpl_asset_id": "ASS-BULK-5204",
                    "cpl_master_id": "MAS-BULK-5204",
                    "filename": "BULK_5204.HEIC",
                    "filename_ascii_lower": "bulk_5204.heic",
                    "filename_unicode_lower": "bulk_5204.heic",
                },
            ]
        )
        linked_cnt = self.db.backfill_unlinked_assets_from_icloud_index()
        self.assertEqual(linked_cnt, 2)
        r0 = self.db.get_asset_by_path(str(self.icloud_dir / "BULK_0.HEIC"))
        r_last = self.db.get_asset_by_path(str(self.icloud_dir / "BULK_5204.HEIC"))
        assert r0 and r_last
        self.assertEqual(r0["icloud_master_id"], "MAS-BULK-0")
        self.assertEqual(r_last["icloud_master_id"], "MAS-BULK-5204")


if __name__ == "__main__":
    unittest.main(verbosity=2)
