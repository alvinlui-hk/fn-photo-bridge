"""SQLite WAL state ledger, version history, iCloud push queue & semi-auto delete queue."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS media_assets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_uuid          TEXT UNIQUE NOT NULL,
    rel_path            TEXT NOT NULL,
    abs_path            TEXT UNIQUE NOT NULL,
    root_dir            TEXT NOT NULL,
    filename            TEXT NOT NULL,
    stem_key            TEXT NOT NULL,
    ext                 TEXT NOT NULL,
    mime_type           TEXT NOT NULL,
    media_kind          TEXT NOT NULL,
    file_size           INTEGER NOT NULL,
    mtime_ns            INTEGER NOT NULL,
    sha256              TEXT NOT NULL,
    captured_at         TEXT,
    mov_duration_sec    REAL,
    content_identifier  TEXT,
    live_group_id       TEXT,
    live_role           TEXT NOT NULL DEFAULT 'standalone',
    origin_source       TEXT NOT NULL,
    gphotos_status      TEXT NOT NULL DEFAULT 'pending',
    gphotos_media_id    TEXT,
    gphotos_error       TEXT,
    gphotos_synced_at   TEXT,
    icloud_status       TEXT NOT NULL DEFAULT 'not_queued',
    icloud_local_id     TEXT,
    icloud_master_id    TEXT,
    icloud_zone_name    TEXT NOT NULL DEFAULT 'PrimarySync',
    icloud_error        TEXT,
    icloud_synced_at    TEXT,
    revision_count      INTEGER NOT NULL DEFAULT 1,
    previous_sha256     TEXT,
    is_missing          INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_assets_sha256 ON media_assets(sha256);
CREATE INDEX IF NOT EXISTS idx_assets_gphotos_id ON media_assets(gphotos_media_id);
CREATE INDEX IF NOT EXISTS idx_assets_gphotos_status ON media_assets(gphotos_status);
CREATE INDEX IF NOT EXISTS idx_assets_icloud_status ON media_assets(icloud_status);
CREATE INDEX IF NOT EXISTS idx_assets_live_group ON media_assets(live_group_id);
CREATE INDEX IF NOT EXISTS idx_assets_root_missing ON media_assets(root_dir, is_missing);
CREATE INDEX IF NOT EXISTS idx_assets_missing_updated ON media_assets(is_missing, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS asset_hash_history (
    sha256              TEXT PRIMARY KEY,
    asset_id            INTEGER REFERENCES media_assets(id) ON DELETE SET NULL,
    gphotos_status      TEXT,
    gphotos_media_id    TEXT,
    icloud_status       TEXT,
    icloud_local_id     TEXT,
    icloud_master_id    TEXT,
    recorded_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS icloud_push_queue (
    queue_id                INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_key               TEXT UNIQUE NOT NULL,
    primary_asset_id        INTEGER NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    companion_asset_id      INTEGER REFERENCES media_assets(id) ON DELETE SET NULL,
    origin_source           TEXT NOT NULL,
    is_modification         INTEGER NOT NULL DEFAULT 0,
    revision_num            INTEGER NOT NULL DEFAULT 1,
    status                  TEXT NOT NULL DEFAULT 'pending',
    claimed_by              TEXT,
    claimed_at              TEXT,
    attempts                INTEGER NOT NULL DEFAULT 0,
    icloud_local_identifier TEXT,
    icloud_master_identifier TEXT,
    last_error              TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_icloud_queue_status ON icloud_push_queue(status);
CREATE INDEX IF NOT EXISTS idx_icloud_queue_primary ON icloud_push_queue(primary_asset_id);
CREATE INDEX IF NOT EXISTS idx_icloud_queue_companion ON icloud_push_queue(companion_asset_id);

CREATE TABLE IF NOT EXISTS icloud_delete_queue (
    del_id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id                    INTEGER UNIQUE NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    companion_asset_id          INTEGER REFERENCES media_assets(id) ON DELETE SET NULL,
    filename                    TEXT NOT NULL,
    companion_filename          TEXT,
    rel_path                    TEXT NOT NULL,
    abs_path                    TEXT NOT NULL,
    companion_abs_path          TEXT,
    file_size                   INTEGER NOT NULL,
    sha256                      TEXT NOT NULL,
    captured_at                 TEXT,
    mtime_ns                    INTEGER NOT NULL,
    icloud_zone_name            TEXT NOT NULL DEFAULT 'PrimarySync',
    cpl_asset_id                TEXT,
    cpl_master_id               TEXT,
    quarantine_path             TEXT,
    companion_quarantine_path   TEXT,
    status                      TEXT NOT NULL DEFAULT 'pending_approval',
    last_error                  TEXT,
    detected_at                 TEXT NOT NULL,
    resolved_at                 TEXT
);

CREATE INDEX IF NOT EXISTS idx_icloud_del_status ON icloud_delete_queue(status);
CREATE INDEX IF NOT EXISTS idx_icloud_del_abs_path ON icloud_delete_queue(abs_path);
CREATE INDEX IF NOT EXISTS idx_icloud_del_comp_path ON icloud_delete_queue(companion_abs_path);

CREATE TABLE IF NOT EXISTS picker_sessions (
    session_id          TEXT PRIMARY KEY,
    picker_uri          TEXT NOT NULL,
    status              TEXT NOT NULL,
    poll_interval_sec   REAL NOT NULL DEFAULT 5.0,
    imported_count      INTEGER NOT NULL DEFAULT 0,
    skipped_count       INTEGER NOT NULL DEFAULT 0,
    error_msg           TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    run_id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_type            TEXT NOT NULL,
    status                  TEXT NOT NULL,
    scanned_files           INTEGER NOT NULL DEFAULT 0,
    new_assets              INTEGER NOT NULL DEFAULT 0,
    modified_assets         INTEGER NOT NULL DEFAULT 0,
    deletes_staged          INTEGER NOT NULL DEFAULT 0,
    live_pairs_found        INTEGER NOT NULL DEFAULT 0,
    gphotos_uploaded        INTEGER NOT NULL DEFAULT 0,
    gphotos_skipped_live    INTEGER NOT NULL DEFAULT 0,
    icloud_queued           INTEGER NOT NULL DEFAULT 0,
    icloud_uploaded         INTEGER NOT NULL DEFAULT 0,
    summary                 TEXT,
    started_at              TEXT NOT NULL,
    finished_at             TEXT
);

CREATE TABLE IF NOT EXISTS shared_album_streams (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    token               TEXT UNIQUE NOT NULL,
    source_url          TEXT NOT NULL,
    stream_name         TEXT,
    custom_label        TEXT,
    last_ctag           TEXT,
    downloaded_count    INTEGER NOT NULL DEFAULT 0,
    last_synced_at      TEXT,
    last_error          TEXT,
    enabled             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shared_album_assets (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_token        TEXT NOT NULL,
    photo_guid          TEXT NOT NULL,
    checksum            TEXT NOT NULL,
    local_path          TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE(stream_token, photo_guid)
);

CREATE INDEX IF NOT EXISTS idx_shared_album_token ON shared_album_assets(stream_token);

CREATE TABLE IF NOT EXISTS icloud_asset_index (
    cpl_asset_id            TEXT PRIMARY KEY,
    cpl_master_id           TEXT NOT NULL,
    zone_name               TEXT NOT NULL DEFAULT 'PrimarySync',
    scope                   TEXT NOT NULL DEFAULT 'private',
    filename                TEXT NOT NULL,
    filename_ascii_lower    TEXT NOT NULL,
    filename_unicode_lower  TEXT NOT NULL,
    item_type               TEXT,
    orig_ext_hint           TEXT,
    fingerprint             TEXT,
    asset_date_ms           INTEGER,
    added_date_ms           INTEGER,
    is_hidden               INTEGER NOT NULL DEFAULT 0,
    is_deleted              INTEGER NOT NULL DEFAULT 0,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ic_index_ascii ON icloud_asset_index(filename_ascii_lower);
CREATE INDEX IF NOT EXISTS idx_ic_index_unicode ON icloud_asset_index(filename_unicode_lower);
CREATE INDEX IF NOT EXISTS idx_ic_index_master ON icloud_asset_index(cpl_master_id);
"""


class LedgerDB:
    """Thread-safe SQLite database wrapper for PhotoBridge."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.write_tx() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate_columns(
                conn,
                "media_assets",
                [
                    ("icloud_master_id", "TEXT"),
                    ("icloud_zone_name", "TEXT NOT NULL DEFAULT 'PrimarySync'"),
                    ("revision_count", "INTEGER NOT NULL DEFAULT 1"),
                    ("previous_sha256", "TEXT"),
                ],
            )
            self._migrate_columns(
                conn,
                "icloud_push_queue",
                [
                    ("is_modification", "INTEGER NOT NULL DEFAULT 0"),
                    ("revision_num", "INTEGER NOT NULL DEFAULT 1"),
                    ("icloud_master_identifier", "TEXT"),
                ],
            )
            self._migrate_columns(
                conn,
                "sync_runs",
                [
                    ("modified_assets", "INTEGER NOT NULL DEFAULT 0"),
                    ("deletes_staged", "INTEGER NOT NULL DEFAULT 0"),
                    ("icloud_uploaded", "INTEGER NOT NULL DEFAULT 0"),
                ],
            )
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE sync_runs
                SET status = 'interrupted',
                    summary = COALESCE(summary, '插件重啟，上一輪未完成同步已自動收尾'),
                    finished_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )

    @staticmethod
    def _migrate_columns(
        conn: sqlite3.Connection, table_name: str, columns: List[tuple[str, str]]
    ) -> None:
        existing_cols = {
            row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        for col_name, col_def in columns:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")

    def get_asset_by_path(self, abs_path: str) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM media_assets WHERE abs_path = ?", (abs_path,)
            ).fetchone()
            return dict(row) if row else None

    def find_asset_by_sha256(self, sha256: str) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM media_assets WHERE sha256 = ? ORDER BY id ASC LIMIT 1",
                (sha256,),
            ).fetchone()
            return dict(row) if row else None

    def find_asset_by_gphotos_id(self, gphotos_id: str) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM media_assets WHERE gphotos_media_id = ? LIMIT 1",
                (gphotos_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_asset_by_id(self, asset_id: int) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM media_assets WHERE id = ?", (asset_id,)
            ).fetchone()
            return dict(row) if row else None

    def load_asset_scan_cache(self) -> Dict[str, Dict[str, Any]]:
        """Bulk preload known media_assets metadata keyed by abs_path to avoid N+1 per-file SQLite opens."""
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT id, abs_path, rel_path, root_dir, filename, file_size, mtime_ns,
                       sha256, mov_duration_sec, content_identifier, live_group_id,
                       live_role, origin_source, gphotos_status, icloud_status,
                       icloud_local_id, is_missing
                FROM media_assets
                """
            ).fetchall()
            return {str(r["abs_path"]): dict(r) for r in rows}

    def get_active_pending_deletes_by_path(self) -> Dict[str, Dict[str, Any]]:
        """Bulk preload pending/failed delete-approval rows keyed by both abs_path and companion_abs_path."""
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM icloud_delete_queue
                WHERE status IN ('pending_approval', 'failed')
                """
            ).fetchall()
            out: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                d = dict(r)
                if d.get("abs_path"):
                    out[str(d["abs_path"])] = d
                if d.get("companion_abs_path"):
                    out[str(d["companion_abs_path"])] = d
            return out

    def _upsert_scanned_asset_in_tx(
        self,
        conn: sqlite3.Connection,
        record: Dict[str, Any],
        live_photo_policy: str,
        upload_modified_coexist: bool,
        now: str,
    ) -> Dict[str, Any]:
        existing = conn.execute(
            "SELECT * FROM media_assets WHERE abs_path = ?",
            (record["abs_path"],),
        ).fetchone()

        origin = record["origin_source"]
        live_role = record.get("live_role", "standalone")
        live_group_id = record.get("live_group_id")
        zone_name = record.get("icloud_zone_name") or "PrimarySync"

        # If a previously paired Live Photo companion .MOV loses its in-directory pair
        # because the user deleted the primary .HEIC/.JPG in fnOS Photos, preserve its
        # live_group_id & live_video role so orphan cleanup & anti-spam filter stay linked!
        if (
            existing is not None
            and existing["live_role"] == "live_video"
            and existing["live_group_id"]
            and not live_group_id
        ):
            paired_primary = conn.execute(
                """
                SELECT id FROM media_assets
                WHERE live_group_id = ? AND live_role = 'primary_photo'
                LIMIT 1
                """,
                (existing["live_group_id"],),
            ).fetchone()
            if paired_primary:
                live_role = "live_video"
                live_group_id = existing["live_group_id"]

        # Fast-path for unchanged existing files: avoid 2 extra hash-lookup queries and skip
        # unnecessary UPDATEs so updated_at stays truthful and 100k-photo scans run in <1s!
        if existing is not None and existing["sha256"] == record["sha256"]:
            asset_id = int(existing["id"])
            gp_status = existing["gphotos_status"]
            if (
                live_role == "live_video"
                and live_photo_policy == "photo_only"
                and gp_status == "pending"
            ):
                gp_status = "skipped_live_video"
            elif (
                live_role == "live_video"
                and live_photo_policy == "both"
                and gp_status == "skipped_live_video"
            ):
                gp_status = "pending"
            elif live_role != "live_video" and gp_status == "skipped_live_video":
                gp_status = "pending"

            ic_status = existing["icloud_status"]
            was_pending_del = ic_status in ("pending_delete_approval", "delete_dismissed")
            if was_pending_del:
                ic_status = "synced"

            unchanged_row = (
                not was_pending_del
                and int(existing["is_missing"]) == 0
                and existing["rel_path"] == record["rel_path"]
                and existing["root_dir"] == record["root_dir"]
                and existing["filename"] == record["filename"]
                and existing["stem_key"] == record["stem_key"]
                and existing["ext"] == record["ext"]
                and existing["mime_type"] == record["mime_type"]
                and existing["media_kind"] == record["media_kind"]
                and int(existing["file_size"]) == int(record["file_size"])
                and int(existing["mtime_ns"]) == int(record["mtime_ns"])
                and existing["mov_duration_sec"] == record.get("mov_duration_sec")
                and existing["content_identifier"] == record.get("content_identifier")
                and existing["live_group_id"] == live_group_id
                and existing["live_role"] == live_role
                and existing["gphotos_status"] == gp_status
                and existing["icloud_status"] == ic_status
                and existing["icloud_zone_name"] == zone_name
            )
            if unchanged_row:
                out = dict(existing)
                out["_is_new"] = False
                out["_is_modified"] = False
                return out

            if was_pending_del:
                conn.execute(
                    """
                    UPDATE icloud_delete_queue
                    SET status = 'dismissed', resolved_at = ?
                    WHERE asset_id = ? AND status IN ('pending_approval', 'failed')
                    """,
                    (now, asset_id),
                )

            conn.execute(
                """
                UPDATE media_assets
                SET rel_path = ?, root_dir = ?, filename = ?, stem_key = ?, ext = ?,
                    mime_type = ?, media_kind = ?, file_size = ?, mtime_ns = ?, sha256 = ?,
                    mov_duration_sec = ?, content_identifier = ?, live_group_id = ?,
                    live_role = ?, gphotos_status = ?, icloud_status = ?,
                    icloud_zone_name = ?, is_missing = 0, updated_at = ?
                WHERE id = ?
                """,
                (
                    record["rel_path"],
                    record["root_dir"],
                    record["filename"],
                    record["stem_key"],
                    record["ext"],
                    record["mime_type"],
                    record["media_kind"],
                    record["file_size"],
                    record["mtime_ns"],
                    record["sha256"],
                    record.get("mov_duration_sec"),
                    record.get("content_identifier"),
                    live_group_id,
                    live_role,
                    gp_status,
                    ic_status,
                    zone_name,
                    now,
                    asset_id,
                ),
            )
            row = conn.execute("SELECT * FROM media_assets WHERE id = ?", (asset_id,)).fetchone()
            out = dict(row)
            out["_is_new"] = False
            out["_is_modified"] = False
            return out

        same_hash = conn.execute(
            "SELECT * FROM media_assets WHERE sha256 = ? AND abs_path != ? ORDER BY id ASC LIMIT 1",
            (record["sha256"], record["abs_path"]),
        ).fetchone()
        hist_hash = conn.execute(
            "SELECT * FROM asset_hash_history WHERE sha256 = ?",
            (record["sha256"],),
        ).fetchone()

        gp_already_done = (
            (same_hash and same_hash["gphotos_status"] in ("uploaded", "imported"))
            or (hist_hash and hist_hash["gphotos_status"] in ("uploaded", "imported"))
        )
        ic_already_done = (
            (same_hash and same_hash["icloud_status"] == "synced")
            or (hist_hash and hist_hash["icloud_status"] == "synced")
        )

        # Determine initial Google Photos status for new or modified bytes
        if live_role == "live_video" and live_photo_policy == "photo_only":
            default_gp_status = "skipped_live_video"
        elif origin == "gphotos_picker" and existing is None:
            default_gp_status = "imported"
        elif same_hash and same_hash["gphotos_status"] in ("uploaded", "imported"):
            default_gp_status = same_hash["gphotos_status"]
        elif hist_hash and hist_hash["gphotos_status"] in ("uploaded", "imported"):
            default_gp_status = hist_hash["gphotos_status"]
        else:
            default_gp_status = "pending"

        default_gp_id = (
            record.get("gphotos_media_id")
            or (same_hash["gphotos_media_id"] if same_hash else None)
            or (hist_hash["gphotos_media_id"] if hist_hash else None)
        )

        if existing is None:
            if origin == "icloud" or ic_already_done:
                default_ic_status = "synced"
            else:
                default_ic_status = "pending_push"

            # Never inherit a primary photo's CPLAsset ID onto a Live Photo companion video
            if live_role == "live_video":
                default_ic_local = None
                default_ic_master = None
            else:
                default_ic_local = (
                    (same_hash["icloud_local_id"] if same_hash else None)
                    or (hist_hash["icloud_local_id"] if hist_hash else None)
                )
                default_ic_master = (
                    (same_hash["icloud_master_id"] if same_hash else None)
                    or (hist_hash["icloud_master_id"] if hist_hash else None)
                )

            asset_uuid = str(uuid.uuid4())
            cur = conn.execute(
                """
                INSERT INTO media_assets (
                    asset_uuid, rel_path, abs_path, root_dir, filename, stem_key, ext,
                    mime_type, media_kind, file_size, mtime_ns, sha256, captured_at,
                    mov_duration_sec, content_identifier, live_group_id, live_role,
                    origin_source, gphotos_status, gphotos_media_id, icloud_status,
                    icloud_local_id, icloud_master_id, icloud_zone_name,
                    revision_count, is_missing, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)
                """,
                (
                    asset_uuid,
                    record["rel_path"],
                    record["abs_path"],
                    record["root_dir"],
                    record["filename"],
                    record["stem_key"],
                    record["ext"],
                    record["mime_type"],
                    record["media_kind"],
                    record["file_size"],
                    record["mtime_ns"],
                    record["sha256"],
                    record.get("captured_at"),
                    record.get("mov_duration_sec"),
                    record.get("content_identifier"),
                    live_group_id,
                    live_role,
                    origin,
                    default_gp_status,
                    default_gp_id,
                    default_ic_status,
                    default_ic_local,
                    default_ic_master,
                    zone_name,
                    now,
                    now,
                ),
            )
            asset_id = int(cur.lastrowid)
            is_new = True
            is_modified = False
        else:
            asset_id = int(existing["id"])
            is_new = False
            is_modified = True

            # Archive old SHA-256 so if icloudpd keeps/redownloads the old original alongside
            # the edited version (e.g. IMG_0001-<origsize>.JPG), it won't re-upload anywhere!
            old_ic_local = None if existing["live_role"] == "live_video" else existing["icloud_local_id"]
            old_ic_master = None if existing["live_role"] == "live_video" else existing["icloud_master_id"]
            conn.execute(
                """
                INSERT INTO asset_hash_history (
                    sha256, asset_id, gphotos_status, gphotos_media_id,
                    icloud_status, icloud_local_id, icloud_master_id, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    gphotos_status = COALESCE(excluded.gphotos_status, asset_hash_history.gphotos_status),
                    gphotos_media_id = COALESCE(excluded.gphotos_media_id, asset_hash_history.gphotos_media_id),
                    icloud_status = COALESCE(excluded.icloud_status, asset_hash_history.icloud_status),
                    icloud_local_id = COALESCE(excluded.icloud_local_id, asset_hash_history.icloud_local_id),
                    icloud_master_id = COALESCE(excluded.icloud_master_id, asset_hash_history.icloud_master_id),
                    recorded_at = excluded.recorded_at
                """,
                (
                    existing["sha256"],
                    asset_id,
                    existing["gphotos_status"],
                    existing["gphotos_media_id"],
                    existing["icloud_status"],
                    old_ic_local,
                    old_ic_master,
                    now,
                ),
            )
            new_rev = int(existing["revision_count"] or 1) + 1
            prev_sha = existing["sha256"]
            gp_status = default_gp_status
            gp_id = default_gp_id if gp_already_done else None

            if ic_already_done:
                ic_status = "synced"
                if live_role == "live_video":
                    ic_local = None
                    ic_master = None
                else:
                    ic_local = (
                        (same_hash["icloud_local_id"] if same_hash else None)
                        or (hist_hash["icloud_local_id"] if hist_hash else None)
                    )
                    ic_master = (
                        (same_hash["icloud_master_id"] if same_hash else None)
                        or (hist_hash["icloud_master_id"] if hist_hash else None)
                    )
            elif upload_modified_coexist:
                # Option 2B: Upload modified version as coexisting new asset in iCloud!
                ic_status = "pending_push"
                ic_local = None
                ic_master = None
            else:
                ic_status = existing["icloud_status"]
                ic_local = existing["icloud_local_id"]
                ic_master = existing["icloud_master_id"]

            # Dismiss any stale pending/failed delete approval if user replaced the file with new content
            conn.execute(
                """
                UPDATE icloud_delete_queue
                SET status = 'dismissed', resolved_at = ?
                WHERE asset_id = ? AND status IN ('pending_approval', 'failed')
                """,
                (now, asset_id),
            )

            conn.execute(
                """
                UPDATE media_assets
                SET rel_path = ?, root_dir = ?, filename = ?, stem_key = ?, ext = ?,
                    mime_type = ?, media_kind = ?, file_size = ?, mtime_ns = ?, sha256 = ?,
                    mov_duration_sec = ?, content_identifier = ?, live_group_id = ?,
                    live_role = ?, gphotos_status = ?, gphotos_media_id = ?, gphotos_error = NULL,
                    icloud_status = ?, icloud_local_id = ?, icloud_master_id = ?,
                    icloud_zone_name = ?, icloud_error = NULL,
                    revision_count = ?, previous_sha256 = ?, is_missing = 0, updated_at = ?
                WHERE id = ?
                """,
                (
                    record["rel_path"],
                    record["root_dir"],
                    record["filename"],
                    record["stem_key"],
                    record["ext"],
                    record["mime_type"],
                    record["media_kind"],
                    record["file_size"],
                    record["mtime_ns"],
                    record["sha256"],
                    record.get("mov_duration_sec"),
                    record.get("content_identifier"),
                    live_group_id,
                    live_role,
                    gp_status,
                    gp_id,
                    ic_status,
                    ic_local,
                    ic_master,
                    zone_name,
                    new_rev,
                    prev_sha,
                    now,
                    asset_id,
                ),
            )

        row = conn.execute("SELECT * FROM media_assets WHERE id = ?", (asset_id,)).fetchone()
        out = dict(row)
        out["_is_new"] = is_new
        out["_is_modified"] = is_modified
        return out

    def upsert_scanned_asset(
        self,
        record: Dict[str, Any],
        live_photo_policy: str,
        upload_modified_coexist: bool = True,
    ) -> Dict[str, Any]:
        """
        Insert or update a scanned local file while preventing sync loops across platforms.
        When an existing file's SHA-256 changes on disk (edited/rotated/cropped in fnOS),
        archives the prior SHA-256 in asset_hash_history and queues the modified version
        for coexisting upload to iCloud (Option 2B: 新舊並存) and Google Photos.
        """
        now = utc_now_iso()
        with self.write_tx() as conn:
            return self._upsert_scanned_asset_in_tx(
                conn, record, live_photo_policy, upload_modified_coexist, now
            )

    def upsert_scanned_assets_batch(
        self,
        records: List[Dict[str, Any]],
        live_photo_policy: str,
        upload_modified_coexist: bool = True,
    ) -> List[Dict[str, Any]]:
        """Upsert a batch of scanned records inside a single SQLite write transaction."""
        if not records:
            return []
        now = utc_now_iso()
        with self.write_tx() as conn:
            return [
                self._upsert_scanned_asset_in_tx(
                    conn, rec, live_photo_policy, upload_modified_coexist, now
                )
                for rec in records
            ]

    def sync_icloud_push_queue(self) -> int:
        """Ensure new non-iCloud assets AND modified revisions are registered in icloud_push_queue."""
        now = utc_now_iso()
        enqueued = 0
        with self.write_tx() as conn:
            # 1) Live Photo groups needing push
            live_groups = conn.execute(
                """
                SELECT live_group_id
                FROM media_assets
                WHERE live_group_id IS NOT NULL
                  AND icloud_status = 'pending_push'
                  AND is_missing = 0
                GROUP BY live_group_id
                """
            ).fetchall()

            for grp in live_groups:
                gid = grp["live_group_id"]
                members = conn.execute(
                    """
                    SELECT id, live_role, origin_source, revision_count
                    FROM media_assets
                    WHERE live_group_id = ? AND is_missing = 0
                    ORDER BY CASE WHEN live_role = 'primary_photo' THEN 0 ELSE 1 END, id ASC
                    """,
                    (gid,),
                ).fetchall()
                if not members:
                    continue
                primary_id = int(members[0]["id"])
                companion_id = int(members[1]["id"]) if len(members) > 1 else None
                max_rev = max(int(m["revision_count"] or 1) for m in members)
                is_mod = 1 if max_rev > 1 else 0
                qkey = f"live:{gid}" if max_rev == 1 else f"live:{gid}:rev{max_rev}"

                exists = conn.execute(
                    "SELECT queue_id FROM icloud_push_queue WHERE queue_key = ?", (qkey,)
                ).fetchone()
                if not exists:
                    if max_rev > 1:
                        conn.execute(
                            """
                            UPDATE icloud_push_queue
                            SET status = 'superseded', updated_at = ?
                            WHERE primary_asset_id = ?
                              AND revision_num < ?
                              AND status IN ('pending', 'failed')
                            """,
                            (now, primary_id, max_rev),
                        )
                    conn.execute(
                        """
                        INSERT INTO icloud_push_queue (
                            queue_key, primary_asset_id, companion_asset_id, origin_source,
                            is_modification, revision_num, status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            qkey,
                            primary_id,
                            companion_id,
                            members[0]["origin_source"],
                            is_mod,
                            max_rev,
                            now,
                            now,
                        ),
                    )
                    enqueued += 1
                elif companion_id is not None:
                    conn.execute(
                        """
                        UPDATE icloud_push_queue
                        SET companion_asset_id = COALESCE(companion_asset_id, ?),
                            updated_at = ?
                        WHERE queue_key = ?
                        """,
                        (companion_id, now, qkey),
                    )

            # 2) Standalone assets needing push
            standalones = conn.execute(
                """
                SELECT id, asset_uuid, origin_source, revision_count
                FROM media_assets
                WHERE live_group_id IS NULL
                  AND icloud_status = 'pending_push'
                  AND is_missing = 0
                """
            ).fetchall()

            for item in standalones:
                rev = int(item["revision_count"] or 1)
                is_mod = 1 if rev > 1 else 0
                qkey = (
                    f"asset:{item['asset_uuid']}"
                    if rev == 1
                    else f"asset:{item['asset_uuid']}:rev{rev}"
                )
                exists = conn.execute(
                    "SELECT queue_id FROM icloud_push_queue WHERE queue_key = ?", (qkey,)
                ).fetchone()
                if not exists:
                    if rev > 1:
                        conn.execute(
                            """
                            UPDATE icloud_push_queue
                            SET status = 'superseded', updated_at = ?
                            WHERE primary_asset_id = ?
                              AND revision_num < ?
                              AND status IN ('pending', 'failed')
                            """,
                            (now, int(item["id"]), rev),
                        )
                    conn.execute(
                        """
                        INSERT INTO icloud_push_queue (
                            queue_key, primary_asset_id, companion_asset_id, origin_source,
                            is_modification, revision_num, status, created_at, updated_at
                        ) VALUES (?, ?, NULL, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (qkey, int(item["id"]), item["origin_source"], is_mod, rev, now, now),
                    )
                    enqueued += 1

        return enqueued

    def list_pending_gphotos_uploads(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM media_assets
                WHERE gphotos_status = 'pending' AND is_missing = 0
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_gphotos_uploaded(self, asset_id: int, gphotos_media_id: str) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE media_assets
                SET gphotos_status = 'uploaded',
                    gphotos_media_id = ?,
                    gphotos_error = NULL,
                    gphotos_synced_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (gphotos_media_id, now, now, asset_id),
            )
            row = conn.execute(
                "SELECT sha256, icloud_status, icloud_local_id, icloud_master_id FROM media_assets WHERE id = ?",
                (asset_id,),
            ).fetchone()
            if row:
                conn.execute(
                    """
                    INSERT INTO asset_hash_history (
                        sha256, asset_id, gphotos_status, gphotos_media_id,
                        icloud_status, icloud_local_id, icloud_master_id, recorded_at
                    ) VALUES (?, ?, 'uploaded', ?, ?, ?, ?, ?)
                    ON CONFLICT(sha256) DO UPDATE SET
                        gphotos_status = 'uploaded',
                        gphotos_media_id = excluded.gphotos_media_id,
                        recorded_at = excluded.recorded_at
                    """,
                    (
                        row["sha256"],
                        asset_id,
                        gphotos_media_id,
                        row["icloud_status"],
                        row["icloud_local_id"],
                        row["icloud_master_id"],
                        now,
                    ),
                )

    def mark_gphotos_failed(self, asset_id: int, error_msg: str) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE media_assets
                SET gphotos_status = 'failed',
                    gphotos_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error_msg[:500], now, asset_id),
            )

    def retry_failed_gphotos(self) -> int:
        now = utc_now_iso()
        with self.write_tx() as conn:
            cur = conn.execute(
                """
                UPDATE media_assets
                SET gphotos_status = 'pending', gphotos_error = NULL, updated_at = ?
                WHERE gphotos_status = 'failed' AND is_missing = 0
                """,
                (now,),
            )
            return int(cur.rowcount)

    # --- Phase 2 iCloud Push Queue Operations (Internal fnOS CloudKit + External Agent) ---

    def claim_icloud_push_tasks(
        self, agent_name: str, limit: int = 10, claim_ttl_min: int = 30
    ) -> List[Dict[str, Any]]:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat()
        expired_cutoff = (now_dt - timedelta(minutes=max(1, claim_ttl_min))).isoformat()

        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE icloud_push_queue
                SET status = 'pending', claimed_by = NULL, claimed_at = NULL, updated_at = ?
                WHERE status = 'claimed' AND claimed_at IS NOT NULL AND claimed_at < ?
                """,
                (now, expired_cutoff),
            )

            rows = conn.execute(
                """
                SELECT q.*
                FROM icloud_push_queue q
                JOIN media_assets p ON p.id = q.primary_asset_id
                WHERE q.status = 'pending' AND p.is_missing = 0
                ORDER BY q.queue_id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

            tasks: List[Dict[str, Any]] = []
            asset_cols = (
                "id, asset_uuid, abs_path, rel_path, filename, mime_type, media_kind, "
                "file_size, mtime_ns, captured_at, sha256, live_role, icloud_zone_name, revision_count"
            )
            for r in rows:
                qid = int(r["queue_id"])
                conn.execute(
                    """
                    UPDATE icloud_push_queue
                    SET status = 'claimed',
                        claimed_by = ?,
                        claimed_at = ?,
                        attempts = attempts + 1,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (agent_name, now, now, qid),
                )
                primary = dict(
                    conn.execute(
                        f"SELECT {asset_cols} FROM media_assets WHERE id = ?",
                        (r["primary_asset_id"],),
                    ).fetchone()
                )
                companion = None
                if r["companion_asset_id"]:
                    comp_row = conn.execute(
                        f"SELECT {asset_cols} FROM media_assets WHERE id = ?",
                        (r["companion_asset_id"],),
                    ).fetchone()
                    if comp_row:
                        companion = dict(comp_row)

                tasks.append(
                    {
                        "queue_id": qid,
                        "queue_key": r["queue_key"],
                        "is_live_photo_pair": companion is not None,
                        "is_modification": bool(r["is_modification"]),
                        "revision_num": int(r["revision_num"] or 1),
                        "origin_source": r["origin_source"],
                        "attempts": int(r["attempts"]) + 1,
                        "primary_asset": primary,
                        "companion_asset": companion,
                    }
                )
            return tasks

    def ack_icloud_push_task(
        self,
        queue_id: int,
        success: bool,
        icloud_local_identifier: Optional[str] = None,
        error_msg: Optional[str] = None,
        icloud_master_identifier: Optional[str] = None,
    ) -> bool:
        now = utc_now_iso()
        with self.write_tx() as conn:
            q = conn.execute(
                "SELECT * FROM icloud_push_queue WHERE queue_id = ?", (queue_id,)
            ).fetchone()
            if not q:
                return False

            primary_aid = int(q["primary_asset_id"])
            asset_ids = [primary_aid]
            if q["companion_asset_id"]:
                asset_ids.append(int(q["companion_asset_id"]))

            if success:
                conn.execute(
                    """
                    UPDATE icloud_push_queue
                    SET status = 'completed',
                        icloud_local_identifier = ?,
                        icloud_master_identifier = COALESCE(?, icloud_master_identifier),
                        last_error = NULL,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (icloud_local_identifier, icloud_master_identifier, now, queue_id),
                )
                for aid in asset_ids:
                    # Only stamp primary photo's CPLAsset/CPLMaster IDs on primary_aid, never on companion .MOV!
                    aid_ic_local = icloud_local_identifier if aid == primary_aid else None
                    aid_ic_master = icloud_master_identifier if aid == primary_aid else None
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET icloud_status = 'synced',
                            icloud_local_id = CASE WHEN ? IS NOT NULL THEN ? ELSE icloud_local_id END,
                            icloud_master_id = COALESCE(?, icloud_master_id),
                            icloud_error = NULL,
                            icloud_synced_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (aid_ic_local, aid_ic_local, aid_ic_master, now, now, aid),
                    )
                    arow = conn.execute(
                        "SELECT sha256, gphotos_status, gphotos_media_id FROM media_assets WHERE id = ?",
                        (aid,),
                    ).fetchone()
                    if arow:
                        conn.execute(
                            """
                            INSERT INTO asset_hash_history (
                                sha256, asset_id, gphotos_status, gphotos_media_id,
                                icloud_status, icloud_local_id, icloud_master_id, recorded_at
                            ) VALUES (?, ?, ?, ?, 'synced', ?, ?, ?)
                            ON CONFLICT(sha256) DO UPDATE SET
                                icloud_status = 'synced',
                                icloud_local_id = COALESCE(excluded.icloud_local_id, asset_hash_history.icloud_local_id),
                                icloud_master_id = COALESCE(excluded.icloud_master_id, asset_hash_history.icloud_master_id),
                                recorded_at = excluded.recorded_at
                            """,
                            (
                                arow["sha256"],
                                aid,
                                arow["gphotos_status"],
                                arow["gphotos_media_id"],
                                aid_ic_local,
                                aid_ic_master,
                                now,
                            ),
                        )
            else:
                err_clean = (error_msg or "Unknown push error")[:500]
                conn.execute(
                    """
                    UPDATE icloud_push_queue
                    SET status = 'failed',
                        last_error = ?,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (err_clean, now, queue_id),
                )
                for aid in asset_ids:
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET icloud_status = 'failed',
                            icloud_error = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (err_clean, now, aid),
                    )
            return True

    def retry_failed_icloud_pushes(self) -> int:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE media_assets
                SET icloud_status = 'pending_push', icloud_error = NULL, updated_at = ?
                WHERE icloud_status = 'failed' AND is_missing = 0
                """,
                (now,),
            )
            cur = conn.execute(
                """
                UPDATE icloud_push_queue
                SET status = 'pending', claimed_by = NULL, claimed_at = NULL,
                    last_error = NULL, updated_at = ?
                WHERE status = 'failed'
                """,
                (now,),
            )
            return int(cur.rowcount)

    def list_icloud_queue_preview(self, limit: int = 60) -> List[Dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT q.queue_id, q.queue_key, q.origin_source, q.is_modification, q.revision_num,
                       q.status, q.claimed_by, q.attempts, q.icloud_local_identifier,
                       q.icloud_master_identifier, q.last_error, q.created_at, q.updated_at,
                       p.filename AS primary_filename, p.file_size AS primary_size, p.rel_path AS primary_rel_path,
                       c.filename AS companion_filename
                FROM icloud_push_queue q
                JOIN media_assets p ON p.id = q.primary_asset_id
                LEFT JOIN media_assets c ON c.id = q.companion_asset_id
                ORDER BY q.queue_id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Semi-Auto iCloud Deletion Approval Queue (Option 1A) ---

    def list_active_assets_for_root(self, root_dir: str) -> List[Dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM media_assets
                WHERE root_dir = ? AND is_missing = 0
                ORDER BY id ASC
                """,
                (root_dir,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_asset_missing_without_icloud_delete(self, asset_id: int) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                "UPDATE media_assets SET is_missing = 1, updated_at = ? WHERE id = ?",
                (now, asset_id),
            )
            conn.execute(
                """
                UPDATE icloud_push_queue
                SET status = 'cancelled_missing', updated_at = ?
                WHERE (primary_asset_id = ? OR companion_asset_id = ?)
                  AND status IN ('pending', 'failed')
                """,
                (now, asset_id, asset_id),
            )

    def stage_icloud_deletion(
        self,
        primary_asset: Dict[str, Any],
        companion_asset: Optional[Dict[str, Any]] = None,
        quarantine_path: Optional[str] = None,
        companion_quarantine_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        aid = int(primary_asset["id"])
        comp_id = int(companion_asset["id"]) if companion_asset else None
        zone_name = primary_asset.get("icloud_zone_name") or "PrimarySync"

        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO icloud_delete_queue (
                    asset_id, companion_asset_id, filename, companion_filename,
                    rel_path, abs_path, companion_abs_path, file_size, sha256,
                    captured_at, mtime_ns, icloud_zone_name, cpl_asset_id, cpl_master_id,
                    quarantine_path, companion_quarantine_path, status, last_error,
                    detected_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', NULL, ?, NULL)
                ON CONFLICT(asset_id) DO UPDATE SET
                    companion_asset_id = COALESCE(excluded.companion_asset_id, icloud_delete_queue.companion_asset_id),
                    companion_filename = COALESCE(excluded.companion_filename, icloud_delete_queue.companion_filename),
                    companion_abs_path = COALESCE(excluded.companion_abs_path, icloud_delete_queue.companion_abs_path),
                    file_size = excluded.file_size,
                    sha256 = excluded.sha256,
                    cpl_asset_id = COALESCE(excluded.cpl_asset_id, icloud_delete_queue.cpl_asset_id),
                    cpl_master_id = COALESCE(excluded.cpl_master_id, icloud_delete_queue.cpl_master_id),
                    quarantine_path = COALESCE(excluded.quarantine_path, icloud_delete_queue.quarantine_path),
                    companion_quarantine_path = COALESCE(excluded.companion_quarantine_path, icloud_delete_queue.companion_quarantine_path),
                    status = 'pending_approval',
                    last_error = NULL,
                    detected_at = excluded.detected_at,
                    resolved_at = NULL
                """,
                (
                    aid,
                    comp_id,
                    primary_asset["filename"],
                    companion_asset["filename"] if companion_asset else None,
                    primary_asset["rel_path"],
                    primary_asset["abs_path"],
                    companion_asset["abs_path"] if companion_asset else None,
                    int(primary_asset["file_size"]),
                    primary_asset["sha256"],
                    primary_asset.get("captured_at"),
                    int(primary_asset["mtime_ns"]),
                    zone_name,
                    primary_asset.get("icloud_local_id"),
                    primary_asset.get("icloud_master_id"),
                    quarantine_path,
                    companion_quarantine_path,
                    now,
                ),
            )
            conn.execute(
                """
                UPDATE media_assets
                SET is_missing = 1, icloud_status = 'pending_delete_approval', updated_at = ?
                WHERE id = ?
                """,
                (now, aid),
            )
            if comp_id is not None:
                conn.execute(
                    """
                    UPDATE media_assets
                    SET is_missing = 1, icloud_status = 'pending_delete_approval', updated_at = ?
                    WHERE id = ?
                    """,
                    (now, comp_id),
                )
            row = conn.execute(
                "SELECT * FROM icloud_delete_queue WHERE asset_id = ?", (aid,)
            ).fetchone()
            return dict(row)

    def get_pending_delete_by_path(self, abs_path: str) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM icloud_delete_queue
                WHERE status IN ('pending_approval', 'failed')
                  AND (abs_path = ? OR companion_abs_path = ?)
                LIMIT 1
                """,
                (abs_path, abs_path),
            ).fetchone()
            return dict(row) if row else None

    def get_pending_delete_filenames(self) -> set[str]:
        with self.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT filename, companion_filename
                FROM icloud_delete_queue
                WHERE status IN ('pending_approval', 'failed')
                """
            ).fetchall()
            out: set[str] = set()
            for r in rows:
                if r["filename"]:
                    out.add(r["filename"])
                if r["companion_filename"]:
                    out.add(r["companion_filename"])
            return out

    def update_delete_quarantine(
        self,
        del_id: int,
        quarantine_path: Optional[str] = None,
        companion_quarantine_path: Optional[str] = None,
    ) -> None:
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE icloud_delete_queue
                SET quarantine_path = COALESCE(?, quarantine_path),
                    companion_quarantine_path = COALESCE(?, companion_quarantine_path)
                WHERE del_id = ?
                """,
                (quarantine_path, companion_quarantine_path, del_id),
            )

    def is_asset_in_active_push_queue(self, asset_id: int) -> bool:
        with self.read_conn() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM icloud_push_queue
                WHERE (primary_asset_id = ? OR companion_asset_id = ?)
                  AND status IN ('pending', 'claimed')
                LIMIT 1
                """,
                (int(asset_id), int(asset_id)),
            ).fetchone()
            return row is not None

    def list_icloud_delete_queue(
        self,
        status_filter: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        sf = (status_filter or "").strip()
        sf_low = sf.lower()
        lim = max(1, int(limit))
        off = max(0, int(offset))
        with self.read_conn() as conn:
            if sf_low in ("", "all"):
                rows = conn.execute(
                    """
                    SELECT * FROM icloud_delete_queue
                    ORDER BY CASE WHEN status IN ('pending_approval', 'failed') THEN 0 ELSE 1 END,
                             del_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (lim, off),
                ).fetchall()
            elif sf_low == "actionable":
                rows = conn.execute(
                    """
                    SELECT * FROM icloud_delete_queue
                    WHERE status IN ('pending_approval', 'failed')
                    ORDER BY del_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (lim, off),
                ).fetchall()
            elif sf_low == "history":
                rows = conn.execute(
                    """
                    SELECT * FROM icloud_delete_queue
                    WHERE status IN ('deleted_icloud', 'restored_local', 'dismissed')
                    ORDER BY COALESCE(resolved_at, detected_at) DESC,
                             del_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (lim, off),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM icloud_delete_queue
                    WHERE status = ?
                    ORDER BY del_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (sf, lim, off),
                ).fetchall()
            return [dict(r) for r in rows]

    def count_icloud_delete_queue(self, status_filter: Optional[str] = None) -> Dict[str, Any]:
        sf = (status_filter or "").strip()
        sf_low = sf.lower()
        by_status: Dict[str, int] = {
            "pending_approval": 0,
            "failed": 0,
            "deleted_icloud": 0,
            "restored_local": 0,
            "dismissed": 0,
        }
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM icloud_delete_queue GROUP BY status"
            ).fetchall()
        for r in rows:
            st_key = str(r["status"] or "")
            by_status[st_key] = int(r["cnt"] or 0)

        if sf_low in ("", "all"):
            total_filtered = sum(by_status.values())
        elif sf_low == "actionable":
            total_filtered = by_status.get("pending_approval", 0) + by_status.get("failed", 0)
        elif sf_low == "history":
            total_filtered = (
                by_status.get("deleted_icloud", 0)
                + by_status.get("restored_local", 0)
                + by_status.get("dismissed", 0)
            )
        else:
            total_filtered = by_status.get(sf, 0)
        return {"total_filtered": total_filtered, "by_status": by_status}

    def list_actionable_icloud_deletions(
        self,
        del_ids: Optional[List[int]] = None,
        all_actionable: bool = False,
    ) -> List[Dict[str, Any]]:
        with self.read_conn() as conn:
            if all_actionable:
                rows = conn.execute(
                    """
                    SELECT * FROM icloud_delete_queue
                    WHERE status IN ('pending_approval', 'failed')
                    ORDER BY del_id ASC
                    """
                ).fetchall()
                return [dict(r) for r in rows]
            clean_ids = sorted({int(x) for x in (del_ids or [])})
            if not clean_ids:
                return []
            out: List[Dict[str, Any]] = []
            for i in range(0, len(clean_ids), 400):
                chunk = clean_ids[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT * FROM icloud_delete_queue
                    WHERE del_id IN ({placeholders})
                      AND status IN ('pending_approval', 'failed')
                    ORDER BY del_id ASC
                    """,
                    tuple(chunk),
                ).fetchall()
                out.extend(dict(r) for r in rows)
            return out

    def get_icloud_delete_item(self, del_id: int) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM icloud_delete_queue WHERE del_id = ?", (del_id,)
            ).fetchone()
            return dict(row) if row else None

    def resolve_icloud_delete_item(
        self,
        del_id: int,
        new_status: str,
        cpl_asset_id: Optional[str] = None,
        cpl_master_id: Optional[str] = None,
        error_msg: Optional[str] = None,
    ) -> bool:
        now = utc_now_iso()
        with self.write_tx() as conn:
            item = conn.execute(
                "SELECT * FROM icloud_delete_queue WHERE del_id = ?", (del_id,)
            ).fetchone()
            if not item:
                return False

            resolved_at = None if new_status in ("pending_approval", "failed") else now
            clean_err = error_msg[:500] if error_msg else None
            conn.execute(
                """
                UPDATE icloud_delete_queue
                SET status = ?,
                    cpl_asset_id = COALESCE(?, cpl_asset_id),
                    cpl_master_id = COALESCE(?, cpl_master_id),
                    last_error = ?,
                    resolved_at = ?,
                    quarantine_path = CASE WHEN ? IN ('deleted_icloud', 'restored_local', 'dismissed') THEN NULL ELSE quarantine_path END,
                    companion_quarantine_path = CASE WHEN ? IN ('deleted_icloud', 'restored_local', 'dismissed') THEN NULL ELSE companion_quarantine_path END
                WHERE del_id = ?
                """,
                (
                    new_status,
                    cpl_asset_id,
                    cpl_master_id,
                    clean_err,
                    resolved_at,
                    new_status,
                    new_status,
                    del_id,
                ),
            )

            primary_aid = int(item["asset_id"])
            asset_ids = [primary_aid]
            if item["companion_asset_id"]:
                asset_ids.append(int(item["companion_asset_id"]))

            for aid in asset_ids:
                aid_cpl_asset = cpl_asset_id if aid == primary_aid else None
                aid_cpl_master = cpl_master_id if aid == primary_aid else None
                if new_status == "deleted_icloud":
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET is_missing = 1,
                            icloud_status = 'deleted_icloud',
                            icloud_local_id = COALESCE(?, icloud_local_id),
                            icloud_master_id = COALESCE(?, icloud_master_id),
                            icloud_error = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (aid_cpl_asset, aid_cpl_master, now, aid),
                    )
                elif new_status == "restored_local":
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET is_missing = 0,
                            icloud_status = 'synced',
                            icloud_local_id = COALESCE(?, icloud_local_id),
                            icloud_master_id = COALESCE(?, icloud_master_id),
                            icloud_error = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (aid_cpl_asset, aid_cpl_master, now, aid),
                    )
                elif new_status == "dismissed":
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET is_missing = 1,
                            icloud_status = 'delete_dismissed',
                            icloud_error = NULL,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now, aid),
                    )
                elif new_status == "failed":
                    conn.execute(
                        """
                        UPDATE media_assets
                        SET icloud_error = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (clean_err, now, aid),
                    )
            return True

    def cache_asset_cloudkit_ids(
        self,
        asset_id: int,
        cpl_asset_id: str,
        cpl_master_id: Optional[str] = None,
        zone_name: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE media_assets
                SET icloud_local_id = ?,
                    icloud_master_id = COALESCE(?, icloud_master_id),
                    icloud_zone_name = COALESCE(?, icloud_zone_name),
                    updated_at = ?
                WHERE id = ?
                """,
                (cpl_asset_id, cpl_master_id, zone_name, now, asset_id),
            )

    # --- Legacy Shared Albums (Public Website sharedstreams) ---

    def add_shared_album_stream(
        self, token: str, source_url: str, custom_label: str = ""
    ) -> Dict[str, Any]:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO shared_album_streams (
                    token, source_url, custom_label, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    source_url = excluded.source_url,
                    custom_label = CASE
                        WHEN excluded.custom_label != '' THEN excluded.custom_label
                        ELSE shared_album_streams.custom_label
                    END,
                    enabled = 1,
                    updated_at = excluded.updated_at
                """,
                (token, source_url, custom_label.strip(), now, now),
            )
            row = conn.execute(
                "SELECT * FROM shared_album_streams WHERE token = ?", (token,)
            ).fetchone()
            return dict(row)

    def remove_shared_album_stream(self, token: str) -> bool:
        with self.write_tx() as conn:
            cur = conn.execute(
                "DELETE FROM shared_album_streams WHERE token = ?", (token,)
            )
            return cur.rowcount > 0

    def list_shared_album_streams(self) -> List[Dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM shared_album_streams ORDER BY id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_downloaded_shared_album_guids(self, token: str) -> Dict[str, str]:
        with self.read_conn() as conn:
            rows = conn.execute(
                "SELECT photo_guid, local_path FROM shared_album_assets WHERE stream_token = ?",
                (token,),
            ).fetchall()
            return {r["photo_guid"]: r["local_path"] for r in rows}

    def record_shared_album_asset(
        self, stream_token: str, photo_guid: str, checksum: str, local_path: str
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO shared_album_assets (
                    stream_token, photo_guid, checksum, local_path, created_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(stream_token, photo_guid) DO UPDATE SET
                    checksum = excluded.checksum,
                    local_path = excluded.local_path
                """,
                (stream_token, photo_guid, checksum, local_path, now),
            )

    def update_shared_album_stream_sync(
        self,
        token: str,
        stream_name: Optional[str],
        last_ctag: Optional[str],
        downloaded_count: int,
        last_error: Optional[str],
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE shared_album_streams
                SET stream_name = COALESCE(?, stream_name),
                    last_ctag = COALESCE(?, last_ctag),
                    downloaded_count = ?,
                    last_synced_at = CASE WHEN ? IS NULL THEN ? ELSE last_synced_at END,
                    last_error = ?,
                    updated_at = ?
                WHERE token = ?
                """,
                (
                    stream_name,
                    last_ctag,
                    downloaded_count,
                    last_error,
                    now,
                    last_error[:500] if last_error else None,
                    now,
                    token,
                ),
            )

    # --- Picker Sessions & Sync Runs ---

    def save_picker_session(
        self, session_id: str, picker_uri: str, status: str = "waiting_user", poll_sec: float = 5.0
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO picker_sessions (
                    session_id, picker_uri, status, poll_interval_sec, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    status = excluded.status,
                    poll_interval_sec = excluded.poll_interval_sec,
                    updated_at = excluded.updated_at
                """,
                (session_id, picker_uri, status, poll_sec, now, now),
            )

    def update_picker_session(
        self,
        session_id: str,
        status: str,
        imported_count: int = 0,
        skipped_count: int = 0,
        error_msg: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE picker_sessions
                SET status = ?, imported_count = ?, skipped_count = ?, error_msg = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (status, imported_count, skipped_count, error_msg, now, session_id),
            )

    def get_picker_session_record(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM picker_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return dict(row) if row else None

    def start_sync_run(self, trigger_type: str) -> int:
        now = utc_now_iso()
        with self.write_tx() as conn:
            cur = conn.execute(
                "INSERT INTO sync_runs (trigger_type, status, started_at) VALUES (?, 'running', ?)",
                (trigger_type, now),
            )
            return int(cur.lastrowid)

    def finish_sync_run(self, run_id: int, status: str, stats: Dict[str, Any], summary: str) -> None:
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.execute(
                """
                UPDATE sync_runs
                SET status = ?,
                    scanned_files = ?,
                    new_assets = ?,
                    modified_assets = ?,
                    deletes_staged = ?,
                    live_pairs_found = ?,
                    gphotos_uploaded = ?,
                    gphotos_skipped_live = ?,
                    icloud_queued = ?,
                    icloud_uploaded = ?,
                    summary = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    int(stats.get("scanned_files", 0)),
                    int(stats.get("new_assets", 0)),
                    int(stats.get("modified_assets", 0)),
                    int(stats.get("deletes_staged", 0)),
                    int(stats.get("live_pairs_found", 0)),
                    int(stats.get("gphotos_uploaded", 0)),
                    int(stats.get("gphotos_skipped_live", 0)),
                    int(stats.get("icloud_queued", 0)),
                    int(stats.get("icloud_uploaded", 0)),
                    summary,
                    now,
                    run_id,
                ),
            )

    def get_dashboard_stats(self) -> Dict[str, Any]:
        with self.read_conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(file_size), 0) AS bytes FROM media_assets WHERE is_missing = 0"
            ).fetchone()

            by_gp = {
                r["gphotos_status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT gphotos_status, COUNT(*) AS c FROM media_assets WHERE is_missing = 0 GROUP BY gphotos_status"
                ).fetchall()
            }
            by_origin = {
                r["origin_source"]: int(r["c"])
                for r in conn.execute(
                    "SELECT origin_source, COUNT(*) AS c FROM media_assets WHERE is_missing = 0 GROUP BY origin_source"
                ).fetchall()
            }
            by_ic_status = {
                r["icloud_status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT icloud_status, COUNT(*) AS c FROM media_assets WHERE is_missing = 0 GROUP BY icloud_status"
                ).fetchall()
            }
            by_ic_queue = {
                r["status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS c FROM icloud_push_queue GROUP BY status"
                ).fetchall()
            }
            by_ic_del = {
                r["status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS c FROM icloud_delete_queue GROUP BY status"
                ).fetchall()
            }
            modified_count = conn.execute(
                "SELECT COUNT(*) AS c FROM media_assets WHERE revision_count > 1 AND is_missing = 0"
            ).fetchone()["c"]
            live_pairs = conn.execute(
                "SELECT COUNT(DISTINCT live_group_id) AS c FROM media_assets WHERE live_group_id IS NOT NULL AND is_missing = 0"
            ).fetchone()["c"]
            shared_streams_count = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(downloaded_count), 0) AS dl FROM shared_album_streams WHERE enabled = 1"
            ).fetchone()

            recent_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM sync_runs ORDER BY run_id DESC LIMIT 12"
                ).fetchall()
            ]
            recent_assets = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, filename, rel_path, ext, mime_type, media_kind, file_size,
                           mov_duration_sec, captured_at, live_role, live_group_id,
                           origin_source, gphotos_status, icloud_status, icloud_master_id,
                           revision_count, updated_at
                    FROM media_assets
                    WHERE is_missing = 0 AND live_role != 'live_video'
                    ORDER BY updated_at DESC, id DESC
                    LIMIT 30
                    """
                ).fetchall()
            ]
            ic_idx = conn.execute(
                "SELECT COUNT(*) AS c, MAX(updated_at) AS last_at FROM icloud_asset_index WHERE is_deleted = 0"
            ).fetchone()

            return {
                "total_assets": int(total["c"]),
                "total_bytes": int(total["bytes"]),
                "modified_assets_count": int(modified_count),
                "live_photo_pairs": int(live_pairs),
                "shared_album_streams": int(shared_streams_count["c"]),
                "shared_album_downloaded": int(shared_streams_count["dl"]),
                "icloud_indexed_count": int(ic_idx["c"] or 0),
                "icloud_indexed_at": ic_idx["last_at"],
                "gphotos_counts": by_gp,
                "origin_counts": by_origin,
                "by_origin": by_origin,
                "icloud_status_counts": by_ic_status,
                "icloud_queue_counts": by_ic_queue,
                "icloud_delete_counts": by_ic_del,
                "recent_runs": recent_runs,
                "recent_assets": recent_assets,
            }

    def get_lightweight_status_counts(self) -> Dict[str, Any]:
        """Fast O(1)/indexed counts for frequent /api/status polling (no large recent lists)."""
        with self.read_conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(file_size), 0) AS bytes FROM media_assets WHERE is_missing = 0"
            ).fetchone()
            by_gp = {
                r["gphotos_status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT gphotos_status, COUNT(*) AS c FROM media_assets WHERE is_missing = 0 GROUP BY gphotos_status"
                ).fetchall()
            }
            by_ic_queue = {
                r["status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS c FROM icloud_push_queue GROUP BY status"
                ).fetchall()
            }
            by_ic_del = {
                r["status"]: int(r["c"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS c FROM icloud_delete_queue GROUP BY status"
                ).fetchall()
            }
            ic_idx = conn.execute(
                "SELECT COUNT(*) AS c, MAX(updated_at) AS last_at FROM icloud_asset_index WHERE is_deleted = 0"
            ).fetchone()
            return {
                "total_assets": int(total["c"]),
                "total_bytes": int(total["bytes"]),
                "gphotos_counts": by_gp,
                "icloud_queue_counts": by_ic_queue,
                "icloud_delete_counts": by_ic_del,
                "icloud_indexed_count": int(ic_idx["c"] or 0),
                "icloud_indexed_at": ic_idx["last_at"],
            }

    # --- v0.4.0 Lightweight iCloud Asset Metadata Index (Thumbnail & v1.0 Pull Foundation) ---

    def upsert_icloud_asset_index_batch(self, entries: List[Dict[str, Any]]) -> int:
        if not entries:
            return 0
        now = utc_now_iso()
        with self.write_tx() as conn:
            conn.executemany(
                """
                INSERT INTO icloud_asset_index (
                    cpl_asset_id, cpl_master_id, zone_name, scope, filename,
                    filename_ascii_lower, filename_unicode_lower, item_type,
                    orig_ext_hint, fingerprint, asset_date_ms, added_date_ms,
                    is_hidden, is_deleted, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cpl_asset_id) DO UPDATE SET
                    cpl_master_id = excluded.cpl_master_id,
                    zone_name = excluded.zone_name,
                    scope = excluded.scope,
                    filename = excluded.filename,
                    filename_ascii_lower = excluded.filename_ascii_lower,
                    filename_unicode_lower = excluded.filename_unicode_lower,
                    item_type = COALESCE(excluded.item_type, icloud_asset_index.item_type),
                    orig_ext_hint = COALESCE(excluded.orig_ext_hint, icloud_asset_index.orig_ext_hint),
                    fingerprint = COALESCE(excluded.fingerprint, icloud_asset_index.fingerprint),
                    asset_date_ms = COALESCE(excluded.asset_date_ms, icloud_asset_index.asset_date_ms),
                    added_date_ms = COALESCE(excluded.added_date_ms, icloud_asset_index.added_date_ms),
                    is_hidden = excluded.is_hidden,
                    is_deleted = excluded.is_deleted,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        str(e["cpl_asset_id"]),
                        str(e["cpl_master_id"]),
                        str(e.get("zone_name") or "PrimarySync"),
                        str(e.get("scope") or "private"),
                        str(e["filename"]),
                        str(e["filename_ascii_lower"]),
                        str(e["filename_unicode_lower"]),
                        e.get("item_type"),
                        e.get("orig_ext_hint"),
                        e.get("fingerprint"),
                        e.get("asset_date_ms"),
                        e.get("added_date_ms"),
                        1 if e.get("is_hidden") else 0,
                        1 if e.get("is_deleted") else 0,
                        now,
                    )
                    for e in entries
                    if e.get("cpl_asset_id") and e.get("cpl_master_id") and e.get("filename")
                ],
            )
        return len(entries)

    def get_icloud_index_stats(self) -> Dict[str, Any]:
        with self.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c, MAX(updated_at) AS last_at FROM icloud_asset_index WHERE is_deleted = 0"
            ).fetchone()
            return {
                "indexed_count": int(row["c"] or 0),
                "last_indexed_at": row["last_at"],
            }

    def resolve_cloudkit_master_for_local_item(
        self,
        *,
        filename: str,
        file_size: int = 0,
        mtime_ns: Optional[int] = None,
        known_master_id: Optional[str] = None,
        known_asset_id: Optional[str] = None,
        zone_name: str = "PrimarySync",
    ) -> Optional[Dict[str, Any]]:
        """Resolve (cpl_asset_id, cpl_master_id, zone_name, scope) from icloud_asset_index for thumbnails."""
        with self.read_conn() as conn:
            return self._resolve_cloudkit_master_with_conn(
                conn,
                filename=filename,
                file_size=file_size,
                mtime_ns=mtime_ns,
                known_master_id=known_master_id,
                known_asset_id=known_asset_id,
                zone_name=zone_name,
            )

    @staticmethod
    def _resolve_cloudkit_master_with_conn(
        conn: sqlite3.Connection,
        *,
        filename: str,
        file_size: int = 0,
        mtime_ns: Optional[int] = None,
        known_master_id: Optional[str] = None,
        known_asset_id: Optional[str] = None,
        zone_name: str = "PrimarySync",
    ) -> Optional[Dict[str, Any]]:
        if known_master_id:
            resolved_scope = "private"
            if zone_name and zone_name != "PrimarySync":
                srow = conn.execute(
                    "SELECT scope FROM icloud_asset_index WHERE cpl_master_id = ? LIMIT 1",
                    (known_master_id,),
                ).fetchone()
                if srow and srow["scope"]:
                    resolved_scope = str(srow["scope"])
            return {
                "cpl_asset_id": known_asset_id,
                "cpl_master_id": known_master_id,
                "zone_name": zone_name or "PrimarySync",
                "scope": resolved_scope,
            }
        if known_asset_id:
            by_id = conn.execute(
                "SELECT cpl_asset_id, cpl_master_id, zone_name, scope FROM icloud_asset_index WHERE cpl_asset_id = ?",
                (known_asset_id,),
            ).fetchone()
            if by_id:
                return dict(by_id)

        fname_low = (filename or "").strip().lower()
        if not fname_low:
            return None

        # Build candidate lookup names (exact, size-dedup stripped IMG_0001-12345.heic, -adjusted stem)
        p = Path(fname_low)
        stem = p.stem
        ext = p.suffix
        exact_names = {fname_low}
        if "-" in stem:
            left, right = stem.rsplit("-", 1)
            if right.isdigit() and (not file_size or int(right) == int(file_size)):
                exact_names.add(f"{left}{ext}")
        stem_match: Optional[str] = None
        if stem.endswith("-adjusted"):
            stem_match = stem[: -len("-adjusted")]
        elif stem.endswith("_hevc"):
            stem_match = stem[: -len("_hevc")]

        placeholders = ",".join("?" for _ in exact_names)
        params: List[Any] = list(exact_names) + list(exact_names)
        rows = conn.execute(
            f"""
            SELECT cpl_asset_id, cpl_master_id, zone_name, scope, asset_date_ms, filename_ascii_lower
            FROM icloud_asset_index
            WHERE filename_ascii_lower IN ({placeholders})
               OR filename_unicode_lower IN ({placeholders})
            """,
            params,
        ).fetchall()

        if not rows and stem_match:
            like_pat = f"{stem_match}.%"
            rows = conn.execute(
                """
                SELECT cpl_asset_id, cpl_master_id, zone_name, scope, asset_date_ms, filename_ascii_lower
                FROM icloud_asset_index
                WHERE filename_ascii_lower LIKE ? OR filename_unicode_lower LIKE ?
                LIMIT 25
                """,
                (like_pat, like_pat),
            ).fetchall()

        if not rows:
            return None
        if len(rows) == 1:
            return dict(rows[0])

        # Disambiguate multiple same-named photos across months/years by capture timestamp (icloudpd sets mtime == assetDate)
        if mtime_ns and int(mtime_ns) > 0:
            mtime_sec = int(mtime_ns) / 1_000_000_000.0
            scored = []
            for r in rows:
                ams = r["asset_date_ms"]
                if isinstance(ams, (int, float)):
                    diff = abs((ams / 1000.0) - mtime_sec)
                    if diff <= 15.0:
                        scored.append((diff, dict(r)))
            if len(scored) == 1:
                return scored[0][1]
            if scored:
                scored.sort(key=lambda x: x[0])
                if scored[0][0] + 1.0 < scored[1][0]:
                    return scored[0][1]
        return None

    def backfill_unlinked_assets_from_icloud_index(self, max_scan: Optional[int] = None) -> int:
        """
        Link local iCloud photos missing icloud_master_id using icloud_asset_index.
        Uses a single read connection and cursor pagination (DESC from newest ID) so libraries
        of 100k+ photos never truncate at 5,000 items or hammer SQLite connection setup.
        """
        total_updated = 0
        cursor_id: Optional[int] = None
        scanned = 0
        batch_sz = 2000

        while True:
            if max_scan is not None and scanned >= max_scan:
                break
            step_limit = min(batch_sz, max_scan - scanned) if max_scan is not None else batch_sz
            updates: List[tuple[Optional[str], str, str, int]] = []

            with self.read_conn() as conn:
                if cursor_id is None:
                    unlinked = conn.execute(
                        """
                        SELECT id, filename, file_size, mtime_ns, live_role, icloud_local_id, icloud_zone_name
                        FROM media_assets
                        WHERE icloud_master_id IS NULL
                          AND live_role != 'live_video'
                          AND (origin_source = 'icloud' OR icloud_status IN ('synced', 'pending_delete_approval', 'deleted_icloud'))
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (step_limit,),
                    ).fetchall()
                else:
                    unlinked = conn.execute(
                        """
                        SELECT id, filename, file_size, mtime_ns, live_role, icloud_local_id, icloud_zone_name
                        FROM media_assets
                        WHERE id < ?
                          AND icloud_master_id IS NULL
                          AND live_role != 'live_video'
                          AND (origin_source = 'icloud' OR icloud_status IN ('synced', 'pending_delete_approval', 'deleted_icloud'))
                        ORDER BY id DESC
                        LIMIT ?
                        """,
                        (cursor_id, step_limit),
                    ).fetchall()

                if not unlinked:
                    break

                scanned += len(unlinked)
                cursor_id = int(unlinked[-1]["id"])

                for row in unlinked:
                    matched = self._resolve_cloudkit_master_with_conn(
                        conn,
                        filename=row["filename"],
                        file_size=int(row["file_size"] or 0),
                        mtime_ns=int(row["mtime_ns"] or 0),
                        known_asset_id=row["icloud_local_id"],
                        zone_name=row["icloud_zone_name"] or "PrimarySync",
                    )
                    if matched and matched.get("cpl_master_id"):
                        updates.append(
                            (
                                matched.get("cpl_asset_id"),
                                str(matched["cpl_master_id"]),
                                str(matched.get("zone_name") or row["icloud_zone_name"] or "PrimarySync"),
                                int(row["id"]),
                            )
                        )

            if updates:
                with self.write_tx() as wconn:
                    wconn.executemany(
                        """
                        UPDATE media_assets
                        SET icloud_local_id = COALESCE(icloud_local_id, ?),
                            icloud_master_id = ?,
                            icloud_zone_name = ?
                        WHERE id = ?
                        """,
                        updates,
                    )
                total_updated += len(updates)

            if len(unlinked) < step_limit:
                break

        # Always enrich any active icloud_delete_queue rows lacking cpl_master_id
        with self.write_tx() as wconn:
            wconn.execute(
                """
                UPDATE icloud_delete_queue
                SET cpl_asset_id = COALESCE(icloud_delete_queue.cpl_asset_id, (
                        SELECT m.icloud_local_id FROM media_assets m WHERE m.id = icloud_delete_queue.asset_id
                    )),
                    cpl_master_id = COALESCE(icloud_delete_queue.cpl_master_id, (
                        SELECT m.icloud_master_id FROM media_assets m WHERE m.id = icloud_delete_queue.asset_id
                    ))
                WHERE cpl_master_id IS NULL
                """
            )
            # Direct fallback resolution for delete queue rows whose media_assets row had not been linked
            unresolved_dels = wconn.execute(
                """
                SELECT del_id, filename, file_size, mtime_ns, cpl_asset_id, icloud_zone_name
                FROM icloud_delete_queue
                WHERE cpl_master_id IS NULL
                LIMIT 500
                """
            ).fetchall()
            for drow in unresolved_dels:
                m_del = self._resolve_cloudkit_master_with_conn(
                    wconn,
                    filename=drow["filename"],
                    file_size=int(drow["file_size"] or 0),
                    mtime_ns=int(drow["mtime_ns"] or 0),
                    known_asset_id=drow["cpl_asset_id"],
                    zone_name=drow["icloud_zone_name"] or "PrimarySync",
                )
                if m_del and m_del.get("cpl_master_id"):
                    wconn.execute(
                        """
                        UPDATE icloud_delete_queue
                        SET cpl_asset_id = COALESCE(cpl_asset_id, ?),
                            cpl_master_id = ?,
                            icloud_zone_name = COALESCE(?, icloud_zone_name)
                        WHERE del_id = ?
                        """,
                        (
                            m_del.get("cpl_asset_id"),
                            str(m_del["cpl_master_id"]),
                            m_del.get("zone_name"),
                            int(drow["del_id"]),
                        ),
                    )
        return total_updated
