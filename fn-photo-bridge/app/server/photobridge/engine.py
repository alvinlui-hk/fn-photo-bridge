"""Core synchronization orchestrator, bidirectional iCloud manager, Live Photo filter & scheduler."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ConfigManager
from .db import LedgerDB
from .gphotos import GooglePhotosClient, GooglePhotosError
from .icloud import ICloudPullManager
from .icloud_cloudkit import ICloudCloudKitClient, ICloudCloudKitError
from .media import (
    classify_media_ext,
    compute_sha256,
    extract_photo_content_id,
    guess_mime_type,
    inspect_quicktime_mov,
    iter_media_files,
    normalize_live_stem,
    pair_live_photos_in_directory,
)
from .shared_album import SharedAlbumDownloader

logger = logging.getLogger("photobridge.engine")

ICLOUD_INDEX_REFRESH_INTERVAL_SEC = 86400.0  # Refresh lightweight CloudKit index once per 24h

PHASE_LABELS: Dict[str, Tuple[str, int, str]] = {
    "idle": ("待機中", 0, "idle"),
    "scanning": ("正在掃描飛牛本地相庫", 18, "fnos"),
    "pairing_and_indexing": ("正在配對 Live Photo 與更新帳本", 36, "fnos"),
    "reconciling_deletions": ("正在核對刪除與防誤刪保護", 48, "fnos_to_icloud"),
    "updating_icloud_queue": ("正在整理 iCloud 上傳佇列", 58, "fnos_to_icloud"),
    "uploading_icloud": ("正在直推相片上 iCloud Photos", 68, "fnos_to_icloud"),
    "pulling_shared_albums": ("正在追蹤下載 iCloud 共享相簿", 78, "icloud_to_fnos"),
    "classifying_personal_albums": ("正在極速同步個人相簿硬連結", 86, "icloud_to_fnos"),
    "uploading_google_photos": ("正在備份相片至 Google Photos", 94, "fnos_to_google"),
}


class SyncEngine:
    """Coordinates fnOS local folders, iCloud bidirectional sync, Google Photos upload & Picker import."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        db: LedgerDB,
        gphotos: GooglePhotosClient,
        icloud: ICloudPullManager,
        cloudkit: Optional[ICloudCloudKitClient] = None,
    ) -> None:
        self.config_mgr = config_mgr
        self.db = db
        self.gphotos = gphotos
        self.icloud = icloud
        self.cloudkit = cloudkit or ICloudCloudKitClient(config_mgr)
        self.shared_albums = SharedAlbumDownloader(db)
        self.quarantine_dir = config_mgr.var_dir / "pending_delete_trash"
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)

        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._is_syncing = False
        self._current_phase = "idle"
        self._last_sync_ts: Optional[float] = None
        self._circuit_breaker_tripped: Optional[Dict[str, Any]] = None
        self._phase_started_mono: float = 0.0
        self._phase_done: int = 0
        self._phase_total: int = 0
        self._phase_bytes: int = 0

        self._index_lock = threading.Lock()
        self._is_indexing_icloud = False
        self._last_icloud_index_ts: Optional[float] = None
        self._last_icloud_index_attempt_ts: Optional[float] = None
        self._last_icloud_index_error: Optional[str] = None

    def start_background_scheduler(self) -> None:
        if self._scheduler_thread and self._scheduler_thread.is_alive():
            return
        self._stop_event.clear()
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop, name="photobridge-scheduler", daemon=True
        )
        self._scheduler_thread.start()

    def stop_background_scheduler(self) -> None:
        self._stop_event.set()
        self.icloud.stop_managed_daemon()

    def _enter_phase(self, phase: str, total: int = 0) -> None:
        self._current_phase = phase
        self._phase_started_mono = time.monotonic()
        self._phase_done = 0
        self._phase_total = max(0, int(total))
        self._phase_bytes = 0

    def runtime_state(self) -> Dict[str, Any]:
        label, pct, flow_dir = PHASE_LABELS.get(
            self._current_phase, (self._current_phase, 50, "fnos")
        )
        done = self._phase_done if self._is_syncing else 0
        total = self._phase_total if self._is_syncing else 0
        p_bytes = self._phase_bytes if self._is_syncing else 0
        rate_mbps = 0.0
        items_per_sec = 0.0
        if self._is_syncing and self._phase_started_mono > 0:
            elapsed = max(0.05, time.monotonic() - self._phase_started_mono)
            if p_bytes > 0:
                rate_mbps = round((p_bytes / (1024 * 1024)) / elapsed, 2)
            if done > 0:
                items_per_sec = round(done / elapsed, 1)
            if total > 0:
                ratio = min(1.0, done / total)
                pct = min(99, max(pct, int(round(pct + ratio * 10))))
        cb_snapshot = self._circuit_breaker_tripped
        if isinstance(cb_snapshot, dict):
            samples = cb_snapshot.get("sample_assets")
            if isinstance(samples, list) and any(not a.get("icloud_master_id") for a in samples):
                refreshed_samples = []
                for a in samples:
                    if not a.get("icloud_master_id") and a.get("asset_id"):
                        fresh = self.db.get_asset_by_id(int(a["asset_id"]))
                        if fresh and fresh.get("icloud_master_id"):
                            a = {**a, "icloud_master_id": fresh["icloud_master_id"]}
                    refreshed_samples.append(a)
                cb_snapshot = {**cb_snapshot, "sample_assets": refreshed_samples}
                self._circuit_breaker_tripped = cb_snapshot
        return {
            "is_syncing": self._is_syncing,
            "current_phase": self._current_phase,
            "phase_label": label,
            "phase_progress_pct": pct if self._is_syncing else 0,
            "phase_done": done,
            "phase_total": total,
            "bytes_processed": p_bytes,
            "rate_mbps": rate_mbps,
            "items_per_sec": items_per_sec,
            "active_flow": flow_dir if self._is_syncing else "idle",
            "last_sync_epoch": self._last_sync_ts,
            "circuit_breaker": cb_snapshot,
            "is_indexing_icloud": self._is_indexing_icloud,
            "last_icloud_index_epoch": self._last_icloud_index_ts,
            "last_icloud_index_error": self._last_icloud_index_error,
        }

    def trigger_icloud_index_refresh_async(self, force: bool = False) -> bool:
        if self._is_indexing_icloud or not self.cloudkit.is_ready():
            return False
        now = time.time()
        if (
            not force
            and self._last_icloud_index_ts is not None
            and (now - self._last_icloud_index_ts) < 900.0
        ):
            return False
        if (
            not force
            and self._last_icloud_index_attempt_ts is not None
            and (now - self._last_icloud_index_attempt_ts) < 120.0
        ):
            return False
        threading.Thread(
            target=self.refresh_icloud_asset_index,
            name="photobridge-icloud-indexer",
            daemon=True,
        ).start()
        return True

    def refresh_icloud_asset_index(self) -> Dict[str, Any]:
        """Build or refresh lightweight icloud_asset_index in the background (no MMCS URL signing)."""
        if not self._index_lock.acquire(blocking=False):
            return {"status": "busy"}
        self._is_indexing_icloud = True
        self._last_icloud_index_attempt_ts = time.time()
        try:
            if not self.cloudkit.is_ready():
                return {"status": "skipped", "reason": "cloudkit_not_ready"}
            cfg = self.config_mgr.load()
            icm = cfg.get("icloud_managed") or {}
            early_backfill_done = False
            accumulated = 0

            def _on_index_batch(batch: List[Dict[str, Any]]) -> None:
                nonlocal early_backfill_done, accumulated
                self.db.upsert_icloud_asset_index_batch(batch)
                accumulated += len(batch)
                # Because indexing now streams DESCENDING (newest first), link recent Dashboard
                # photos as soon as the first ~200 newest items land in SQLite!
                if not early_backfill_done and accumulated >= 200:
                    early_backfill_done = True
                    try:
                        self.db.backfill_unlinked_assets_from_icloud_index(max_scan=400)
                    except Exception:
                        pass

            total = self.cloudkit.fetch_lightweight_library_index(
                include_hidden=bool(icm.get("include_hidden_album", False)),
                include_shared=bool(icm.get("sync_shared_library", False)),
                on_batch=_on_index_batch,
            )
            linked = self.db.backfill_unlinked_assets_from_icloud_index()
            self._last_icloud_index_ts = time.time()
            self._last_icloud_index_error = None
            return {"status": "ok", "indexed": total, "linked_local": linked}
        except Exception as exc:
            self._last_icloud_index_error = str(exc)[:240]
            logger.warning("Background iCloud metadata index refresh warning: %s", exc)
            return {"status": "error", "error": str(exc)}
        finally:
            self._is_indexing_icloud = False
            self._index_lock.release()

    def trigger_sync_async(
        self,
        trigger_type: str = "manual",
        bypass_delete_circuit_breaker: bool = False,
    ) -> bool:
        if self._is_syncing:
            return False
        t = threading.Thread(
            target=self.run_sync_cycle,
            kwargs={
                "trigger_type": trigger_type,
                "bypass_delete_circuit_breaker": bypass_delete_circuit_breaker,
            },
            daemon=True,
        )
        t.start()
        return True

    def _scheduler_loop(self) -> None:
        if self._stop_event.wait(4.0):
            return
        # Auto-resume managed icloudpd immediately after plugin upgrade or fnOS restart
        self.icloud.ensure_daemon_running_if_configured()
        if self._stop_event.wait(4.0):
            return
        while not self._stop_event.is_set():
            self.icloud.ensure_daemon_running_if_configured()
            if self.cloudkit.is_ready() and not self._is_indexing_icloud:
                now_idx = time.time()
                idx_stats = self.db.get_icloud_index_stats()
                need_daily = (
                    idx_stats["indexed_count"] == 0 and self._last_icloud_index_ts is None
                ) or (
                    self._last_icloud_index_ts is not None
                    and (now_idx - self._last_icloud_index_ts) >= ICLOUD_INDEX_REFRESH_INTERVAL_SEC
                )
                if need_daily:
                    self.trigger_icloud_index_refresh_async()
            cfg = self.config_mgr.load()
            if cfg.get("auto_sync_enabled", True):
                interval_sec = max(60, int(cfg.get("sync_interval_min", 60)) * 60)
                now = time.time()
                if self._last_sync_ts is None or (now - self._last_sync_ts) >= interval_sec:
                    try:
                        self.run_sync_cycle(trigger_type="scheduled")
                    except Exception as exc:
                        logger.exception("Scheduled sync failed: %s", exc)
            self._stop_event.wait(15.0)

    def _collect_scan_roots(self, cfg: Dict[str, Any]) -> List[Tuple[Path, str]]:
        """
        Return ordered list of (root_path, origin_source).
        Do NOT auto-create missing root directories before scanning so unmounted volumes
        can be accurately detected by the mount safety guard!
        """
        roots: List[Tuple[Path, str]] = []
        ic_dir = (cfg.get("icloud_watch_dir") or "").strip()
        if ic_dir:
            p = Path(ic_dir)
            if not self.db.list_active_assets_for_root(str(p.resolve())):
                try:
                    p.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            roots.append((p.resolve(), "icloud"))

        gp_dir = (cfg.get("google_import_dir") or "").strip()
        if gp_dir:
            p = Path(gp_dir)
            if not self.db.list_active_assets_for_root(str(p.resolve())):
                try:
                    p.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            if all(p.resolve() != existing for existing, _ in roots):
                roots.append((p.resolve(), "gphotos_picker"))

        for raw in cfg.get("fnos_photo_dirs", []) or []:
            s = str(raw).strip()
            if not s:
                continue
            rp = Path(s).resolve()
            if all(rp != existing for existing, _ in roots):
                roots.append((rp, "fnos_local"))

        return roots

    def _attribute_origin(
        self, file_path: Path, roots: List[Tuple[Path, str]], default_origin: str
    ) -> Tuple[Path, str]:
        """Choose the deepest matching configured root so nested icloud/google folders get exact attribution."""
        best_root: Optional[Path] = None
        best_origin = default_origin
        for root_path, origin in roots:
            try:
                file_path.relative_to(root_path)
                if best_root is None or len(str(root_path)) > len(str(best_root)):
                    best_root = root_path
                    best_origin = origin
            except ValueError:
                continue
        return (best_root or file_path.parent), best_origin

    def _quarantine_file(self, src: Path, prefix: str) -> Optional[Path]:
        if not src.is_file():
            return None
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = self.quarantine_dir / f"{prefix}_{src.name}"
        try:
            shutil.move(str(src), str(dest))
            return dest
        except OSError as exc:
            logger.warning("Failed to quarantine %s -> %s: %s", src, dest, exc)
            return None

    def _unlink_album_hardlinks(
        self,
        ic_watch_root: Optional[Path],
        filename: str,
        expected_size: Optional[int] = None,
        expected_sha256: Optional[str] = None,
        rescue_prefix: Optional[str] = None,
    ) -> int:
        removed, _ = self._cleanup_album_links(
            ic_watch_root,
            filename,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            rescue_prefix=rescue_prefix,
        )
        return removed

    def _cleanup_album_links(
        self,
        ic_watch_root: Optional[Path],
        filename: str,
        expected_size: Optional[int] = None,
        expected_sha256: Optional[str] = None,
        rescue_prefix: Optional[str] = None,
    ) -> Tuple[int, Optional[Path]]:
        """Remove matching hardlinks/symlinks in Albums/ (including _1 collision names) and optionally rescue one copy to quarantine."""
        if not ic_watch_root:
            return 0, None
        albums_dir = ic_watch_root / "Albums"
        if not albums_dir.is_dir():
            return 0, None
        stem, ext = os.path.splitext(filename)
        ext_low = ext.lower()
        removed = 0
        rescued: Optional[Path] = None
        for root, _, files in os.walk(str(albums_dir)):
            for fn in files:
                if fn != filename:
                    f_stem, f_ext = os.path.splitext(fn)
                    if (
                        f_ext.lower() != ext_low
                        or not f_stem.startswith(f"{stem}_")
                        or not f_stem[len(stem) + 1 :].isdigit()
                    ):
                        continue
                cand = Path(root) / fn
                try:
                    lst = os.lstat(str(cand))
                    if stat.S_ISLNK(lst.st_mode):
                        if not cand.exists():
                            cand.unlink()
                            removed += 1
                            continue
                        st = cand.stat()
                    else:
                        st = lst
                    if expected_size is not None and st.st_size != expected_size:
                        continue
                    if expected_sha256 and compute_sha256(cand) != expected_sha256:
                        continue
                    if (
                        rescue_prefix
                        and rescued is None
                        and stat.S_ISREG(lst.st_mode)
                    ):
                        rescued = self._quarantine_file(cand, rescue_prefix)
                        if rescued is not None:
                            removed += 1
                            continue
                    cand.unlink()
                    removed += 1
                except OSError:
                    continue
        return removed, rescued

    def run_sync_cycle(
        self,
        trigger_type: str = "manual",
        bypass_delete_circuit_breaker: bool = False,
    ) -> Dict[str, Any]:
        if not self._sync_lock.acquire(blocking=False):
            return {"status": "busy", "message": "同步任務已在執行中"}

        self._is_syncing = True
        self._enter_phase("scanning")
        run_id = self.db.start_sync_run(trigger_type)
        stats = {
            "scanned_files": 0,
            "new_assets": 0,
            "modified_assets": 0,
            "deletes_staged": 0,
            "live_pairs_found": 0,
            "gphotos_uploaded": 0,
            "gphotos_skipped_live": 0,
            "icloud_queued": 0,
            "icloud_uploaded": 0,
            "shared_albums_downloaded": 0,
            "personal_album_links": 0,
        }
        warnings: List[str] = []

        try:
            cfg = self.config_mgr.load()
            live_policy = cfg.get("live_photo_policy", "photo_only")
            max_mov_mb = float(cfg.get("live_photo_max_mov_mb", 40.0))
            max_dur_sec = float(cfg.get("live_photo_max_duration_sec", 5.5))
            bidir_cfg = cfg.get("icloud_bidirectional", {})
            upload_mod_coexist = bool(bidir_cfg.get("upload_modified_coexist", True))
            delete_mode = str(bidir_cfg.get("delete_mode", "semi_auto"))
            cb_limit = int(bidir_cfg.get("delete_circuit_breaker", 15) or 15)

            ic_watch_str = (cfg.get("icloud_watch_dir") or "").strip()
            ic_watch_root = Path(ic_watch_str).resolve() if ic_watch_str else None

            # Ensure managed icloudpd daemon is running if configured
            self.icloud.ensure_daemon_running_if_configured()

            # ------------------------------------------------------------------
            # PHASE 1: Scan Local Filesystem FIRST (detect modifications/deletes
            #          & quarantine any zombie re-downloads of pending deletions!)
            # ------------------------------------------------------------------
            roots = self._collect_scan_roots(cfg)
            scan_cache = self.db.load_asset_scan_cache()
            self._phase_total = len(scan_cache)
            pending_deletes_by_path = self.db.get_active_pending_deletes_by_path()
            seen_paths: set[str] = set()
            seen_sha256s: set[str] = set()
            seen_count_by_eff_root: Dict[str, int] = defaultdict(int)
            mounted_eff_roots: set[str] = set()
            unmounted_roots: List[str] = []
            unreadable_subtrees: List[str] = []
            by_parent_dir: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

            for root_path, root_origin in roots:
                if not root_path.exists():
                    unmounted_roots.append(str(root_path))
                    warnings.append(f"目錄未掛載或不存在（已觸發防誤刪跳過）：{root_path}")
                    continue
                try:
                    os.listdir(str(root_path))
                except PermissionError:
                    unmounted_roots.append(str(root_path))
                    warnings.append(
                        f"目錄無讀寫權限（請去飛牛「應用中心 → 相片三方同步中樞 → 設置 → 文件夾權限」添加此目錄並設為讀寫）：{root_path}"
                    )
                    continue
                except OSError as exc:
                    unmounted_roots.append(str(root_path))
                    warnings.append(f"無法讀取目錄 {root_path}：{exc}")
                    continue

                mounted_eff_roots.add(str(root_path))
                skip_top = {"Albums"} if (ic_watch_root and root_path == ic_watch_root) else None

                def _on_walk_error(exc: OSError) -> None:
                    bad_dir = getattr(exc, "filename", None)
                    if bad_dir:
                        try:
                            norm_bad = str(Path(bad_dir).resolve())
                        except OSError:
                            norm_bad = str(bad_dir)
                        prefix = norm_bad.rstrip(os.sep) + os.sep
                        if prefix not in unreadable_subtrees:
                            unreadable_subtrees.append(prefix)
                        warnings.append(f"子目錄無法讀取（已保護免觸發誤刪）：{bad_dir}")

                for fpath in iter_media_files(
                    root_path, skip_top_dirs=skip_top, on_error=_on_walk_error
                ):
                    abs_str = str(fpath.resolve())
                    if abs_str in seen_paths:
                        continue

                    eff_root, eff_origin = self._attribute_origin(
                        Path(abs_str), roots, root_origin
                    )
                    # If a symlink inside root_path pointed outside configured roots, keep root_path attribution
                    if str(eff_root) not in mounted_eff_roots:
                        eff_root = root_path
                    try:
                        st = os.stat(abs_str)
                    except OSError:
                        continue

                    kind = classify_media_ext(fpath)
                    if not kind:
                        continue
                    self._phase_done += 1
                    self._phase_bytes += int(st.st_size)

                    # Anti-Zombie Quarantine: if icloudpd re-downloaded a file while it is
                    # awaiting semi-auto deletion approval, intercept and quarantine it!
                    pending_del = pending_deletes_by_path.get(abs_str)
                    if pending_del and pending_del.get("status") in ("pending_approval", "failed"):
                        live_sha = compute_sha256(fpath)
                        if abs_str == pending_del["abs_path"] and live_sha == pending_del["sha256"]:
                            q_dest = self._quarantine_file(
                                fpath, f"del_{pending_del['del_id']}_primary"
                            )
                            if q_dest:
                                self.db.update_delete_quarantine(
                                    int(pending_del["del_id"]), quarantine_path=str(q_dest)
                                )
                                self._unlink_album_hardlinks(
                                    ic_watch_root,
                                    fpath.name,
                                    st.st_size,
                                    expected_sha256=live_sha,
                                )
                            continue
                        if abs_str == pending_del.get("companion_abs_path"):
                            q_comp = self._quarantine_file(
                                fpath, f"del_{pending_del['del_id']}_comp"
                            )
                            if q_comp:
                                self.db.update_delete_quarantine(
                                    int(pending_del["del_id"]),
                                    companion_quarantine_path=str(q_comp),
                                )
                                self._unlink_album_hardlinks(
                                    ic_watch_root, fpath.name, st.st_size
                                )
                            continue

                    seen_paths.add(abs_str)
                    seen_count_by_eff_root[str(eff_root)] += 1
                    stats["scanned_files"] += 1

                    cached = scan_cache.get(abs_str)
                    if (
                        cached
                        and int(cached["file_size"]) == st.st_size
                        and int(cached["mtime_ns"]) == st.st_mtime_ns
                    ):
                        sha256_hex = cached["sha256"]
                        mov_dur = cached["mov_duration_sec"]
                        cid = cached["content_identifier"]
                    else:
                        sha256_hex = compute_sha256(fpath)
                        mov_dur = None
                        cid = None
                        if kind == "video" and fpath.suffix.lower() in (".mov", ".mp4"):
                            mov_dur, cid = inspect_quicktime_mov(fpath)
                        elif kind == "photo" and fpath.suffix.lower() in (
                            ".heic", ".heif", ".jpg", ".jpeg"
                        ):
                            cid = extract_photo_content_id(fpath)

                    seen_sha256s.add(sha256_hex)
                    try:
                        rel_path = str(Path(abs_str).relative_to(eff_root))
                    except ValueError:
                        rel_path = fpath.name

                    entry = {
                        "abs_path": abs_str,
                        "rel_path": rel_path,
                        "root_dir": str(eff_root),
                        "filename": fpath.name,
                        "stem_key": normalize_live_stem(fpath.stem, is_video=(kind == "video")),
                        "ext": fpath.suffix.lower(),
                        "mime_type": guess_mime_type(fpath),
                        "media_kind": kind,
                        "file_size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "sha256": sha256_hex,
                        "mov_duration_sec": mov_dur,
                        "content_identifier": cid,
                        "origin_source": eff_origin,
                    }
                    by_parent_dir[str(fpath.parent.resolve())].append(entry)

            # Pair Live Photos directory-by-directory and upsert into SQLite ledger
            self._enter_phase("pairing_and_indexing", total=len(by_parent_dir))
            for _, dir_entries in by_parent_dir.items():
                self._phase_done += 1
                stats["live_pairs_found"] += pair_live_photos_in_directory(
                    dir_entries,
                    max_mov_mb=max_mov_mb,
                    max_duration_sec=max_dur_sec,
                )
                saved_rows = self.db.upsert_scanned_assets_batch(
                    dir_entries,
                    live_photo_policy=live_policy,
                    upload_modified_coexist=upload_mod_coexist,
                )
                for saved in saved_rows:
                    if saved.get("_is_new"):
                        stats["new_assets"] += 1
                    if saved.get("_is_modified"):
                        stats["modified_assets"] += 1
                    if saved.get("gphotos_status") == "skipped_live_video":
                        stats["gphotos_skipped_live"] += 1

            # ------------------------------------------------------------------
            # PHASE 2: Reconcile Missing Files -> Semi-Auto iCloud Delete Queue
            # ------------------------------------------------------------------
            self._enter_phase("reconciling_deletions")
            self._reconcile_missing_assets(
                mounted_eff_roots=mounted_eff_roots,
                unmounted_roots=unmounted_roots,
                seen_paths=seen_paths,
                seen_sha256s=seen_sha256s,
                unreadable_subtrees=unreadable_subtrees,
                seen_count_by_eff_root=seen_count_by_eff_root,
                delete_mode=delete_mode,
                cb_limit=cb_limit,
                bypass_cb=bypass_delete_circuit_breaker,
                ic_watch_root=ic_watch_root,
                stats=stats,
                warnings=warnings,
            )

            # ------------------------------------------------------------------
            # PHASE 3: Enqueue & Auto-Upload New + Modified Assets to iCloud
            # ------------------------------------------------------------------
            self._enter_phase("updating_icloud_queue")
            stats["icloud_queued"] = self.db.sync_icloud_push_queue()

            if bidir_cfg.get("auto_upload_to_icloud", True) and self.cloudkit.is_ready():
                batch_sz = max(1, int(bidir_cfg.get("upload_batch_size", 15) or 15))
                self._enter_phase("uploading_icloud", total=max(1, stats["icloud_queued"]))
                up_res = self.run_icloud_uploads_batch(max_items=batch_sz * 4)
                stats["icloud_uploaded"] = up_res["uploaded"]
                for err in up_res["errors"]:
                    warnings.append(f"iCloud 上傳：{err}")

            # ------------------------------------------------------------------
            # PHASE 4: Pull Legacy Shared Albums & Personal Album Hardlinks
            # ------------------------------------------------------------------
            if ic_watch_root and ic_watch_root.exists():
                self._enter_phase("pulling_shared_albums")
                sa_res = self.shared_albums.sync_all_enabled(ic_watch_root / "SharedAlbums")
                stats["shared_albums_downloaded"] = int(sa_res.get("newly_downloaded", 0))
                for err in sa_res.get("errors", []):
                    warnings.append(f"共享相簿：{err}")

            ic_managed = cfg.get("icloud_managed", {})
            if (
                ic_managed.get("sync_personal_albums", False)
                and self.cloudkit.is_ready()
                and ic_watch_root
                and ic_watch_root.exists()
                and seen_count_by_eff_root.get(str(ic_watch_root), 0) > 0
            ):
                self._enter_phase("classifying_personal_albums")
                try:
                    blocked_names = self.db.get_pending_delete_filenames()
                    alb_res = self.icloud.sync_personal_albums_folders(
                        skip_filenames=blocked_names,
                        cloudkit_client=self.cloudkit,
                    )
                    stats["personal_album_links"] = int(alb_res.get("links_created", 0))
                except Exception as exc:
                    warnings.append(f"個人相簿分類：{exc}")

            # ------------------------------------------------------------------
            # PHASE 5: Upload Pending Items to Google Photos (appendonly)
            # ------------------------------------------------------------------
            gp_cfg = cfg.get("google_oauth", {})
            gp_status = self.gphotos.connection_status()
            if gp_cfg.get("auto_upload_enabled", True) and gp_status.get("authorized"):
                gp_pending_total = int(
                    (self.db.get_lightweight_status_counts().get("gphotos_counts") or {}).get("pending", 0)
                )
                self._enter_phase("uploading_google_photos", total=gp_pending_total)
                batch_limit = max(1, min(50, int(gp_cfg.get("upload_batch_size", 25))))
                while True:
                    pending = self.db.list_pending_gphotos_uploads(limit=batch_limit)
                    if not pending:
                        break
                    uploaded_tokens: List[Tuple[int, str, str]] = []
                    for item in pending:
                        aid = int(item["id"])
                        p = Path(item["abs_path"])
                        try:
                            tok = self.gphotos.upload_file_bytes(p, item["mime_type"])
                            uploaded_tokens.append((aid, tok, item["filename"]))
                            self._phase_done += 1
                            self._phase_bytes += int(item.get("file_size") or 0)
                        except Exception as exc:
                            self.db.mark_gphotos_failed(aid, str(exc))
                            warnings.append(f"Google 上傳失敗 ({item['filename']}): {exc}")

                    if uploaded_tokens:
                        try:
                            created = self.gphotos.batch_create_media_items(uploaded_tokens)
                            for aid, (ok, val) in created.items():
                                if ok:
                                    self.db.mark_gphotos_uploaded(aid, val)
                                    stats["gphotos_uploaded"] += 1
                                else:
                                    self.db.mark_gphotos_failed(aid, val)
                                    warnings.append(f"batchCreate 失敗 (#{aid}): {val}")
                        except Exception as exc:
                            for aid, _, _ in uploaded_tokens:
                                self.db.mark_gphotos_failed(aid, str(exc))
                            warnings.append(f"Google batchCreate 中斷: {exc}")
                            break
                    else:
                        break

            final_status = "warning" if warnings else "success"
            summary = (
                f"掃描 {stats['scanned_files']} 檔，新增 {stats['new_assets']} 檔"
                f"（修改重推 {stats['modified_assets']} 檔、待審批刪除 {stats['deletes_staged']} 項），"
                f"直推 iCloud {stats['icloud_uploaded']} 檔（新排入佇列 {stats['icloud_queued']} 項），"
                f"上傳 Google {stats['gphotos_uploaded']} 檔，"
                f"共享相簿新拉 {stats['shared_albums_downloaded']} 檔，"
                f"個人相簿分類 {stats['personal_album_links']} 檔，"
                f"Live Photo {stats['live_pairs_found']} 對。"
            )
            if stats["scanned_files"] == 0 and not warnings:
                ic_st = self.icloud.status()
                if ic_st.get("daemon_running"):
                    summary += "（提示：託管 icloudpd 正在背景向 iCloud 索引並下載原檔中，首批相片落盤後下次掃描即會入庫）"
                elif cfg.get("icloud_pull_mode") == "managed_cli":
                    summary += "（提示：託管 icloudpd 尚未啟動，請到第 3 分頁撳「啟動託管 icloudpd」）"
            if warnings:
                summary += " 警告：" + "；".join(warnings[:3])

            self.db.finish_sync_run(run_id, final_status, stats, summary)
            if stats["new_assets"] > 0:
                try:
                    self.db.backfill_unlinked_assets_from_icloud_index()
                except Exception:
                    pass
            self._last_sync_ts = time.time()
            return {"status": final_status, "run_id": run_id, "stats": stats, "summary": summary}
        except Exception as exc:
            logger.exception("Sync cycle crashed")
            self.db.finish_sync_run(run_id, "error", stats, f"同步異常：{exc}")
            return {"status": "error", "run_id": run_id, "error": str(exc)}
        finally:
            self._enter_phase("idle")
            self._is_syncing = False
            self._sync_lock.release()

    def _reconcile_missing_assets(
        self,
        *,
        mounted_eff_roots: set[str],
        unmounted_roots: Optional[List[str]] = None,
        seen_paths: set[str],
        seen_sha256s: set[str],
        unreadable_subtrees: List[str],
        seen_count_by_eff_root: Dict[str, int],
        delete_mode: str,
        cb_limit: int,
        bypass_cb: bool,
        ic_watch_root: Optional[Path],
        stats: Dict[str, Any],
        warnings: List[str],
    ) -> None:
        eligible_deletes: List[Tuple[Dict[str, Any], Optional[Dict[str, Any]]]] = []
        root_empty_tripped = False

        for um_root in unmounted_roots or []:
            um_active = self.db.list_active_assets_for_root(um_root)
            if um_active and not bypass_cb:
                root_empty_tripped = True
                um_display = [r for r in um_active if r.get("live_role") != "live_video"] or um_active
                self._circuit_breaker_tripped = {
                    "reason": "root_empty",
                    "missing_count": len(um_active),
                    "limit": cb_limit,
                    "root_dir": um_root,
                    "sample_filenames": [r["filename"] for r in um_display[:5]],
                    "sample_assets": self._format_cb_sample_assets(um_display[:12]),
                    "detected_at": time.time(),
                }

        for root_str in sorted(mounted_eff_roots):
            active_rows = self.db.list_active_assets_for_root(root_str)
            if not active_rows:
                continue

            missing_rows = [
                r
                for r in active_rows
                if r["abs_path"] not in seen_paths
                and not any(str(r["abs_path"]).startswith(pref) for pref in unreadable_subtrees)
            ]
            if not missing_rows:
                continue

            # Guard against unmounted/wiped folder when >= 5 tracked files vanish to 0 files
            if seen_count_by_eff_root.get(root_str, 0) == 0 and len(active_rows) >= 5 and not bypass_cb:
                root_empty_tripped = True
                empty_display = [r for r in missing_rows if r.get("live_role") != "live_video"] or missing_rows
                self._circuit_breaker_tripped = {
                    "reason": "root_empty",
                    "missing_count": len(missing_rows),
                    "limit": cb_limit,
                    "root_dir": root_str,
                    "sample_filenames": [r["filename"] for r in empty_display[:5]],
                    "sample_assets": self._format_cb_sample_assets(empty_display[:12]),
                    "detected_at": time.time(),
                }
                warnings.append(
                    f"防誤刪熔斷：目錄 {root_str} 內全部 {len(active_rows)} 個檔案同時消失（疑似硬碟未掛載），已鎖死刪除同步！"
                )
                continue

            by_live_group: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for r in active_rows:
                if r.get("live_group_id"):
                    by_live_group[str(r["live_group_id"])].append(r)

            for r in missing_rows:
                rel_norm = str(r.get("rel_path") or "").replace("\\", "/")
                is_icloud_linked = (
                    r.get("origin_source") == "icloud" or r.get("icloud_status") == "synced"
                ) and not rel_norm.startswith("SharedAlbums/")

                if delete_mode != "semi_auto" or not is_icloud_linked:
                    self.db.mark_asset_missing_without_icloud_delete(int(r["id"]))
                    continue

                # If an identical-SHA256 copy of this photo still exists in another monitored
                # fnOS folder (e.g. file moved/reorganized across folders or duplicate deleted),
                # never delete the user's photo on iCloud!
                if r.get("sha256") and r["sha256"] in seen_sha256s:
                    self.db.mark_asset_missing_without_icloud_delete(int(r["id"]))
                    continue

                role = r.get("live_role", "standalone")
                gid = r.get("live_group_id")

                if role == "live_video" and gid:
                    grp_members = by_live_group.get(str(gid), [])
                    primary = next(
                        (m for m in grp_members if m.get("live_role") == "primary_photo"), None
                    )
                    if primary:
                        if primary["abs_path"] in seen_paths:
                            # Primary photo is still intact on disk -> don't delete photo in iCloud!
                            self.db.mark_asset_missing_without_icloud_delete(int(r["id"]))
                        # Otherwise primary is also missing and handles both as 1 unified item
                        continue

                comp_row: Optional[Dict[str, Any]] = None
                if role == "primary_photo" and gid:
                    grp_members = by_live_group.get(str(gid), [])
                    comp_row = next(
                        (m for m in grp_members if m.get("live_role") == "live_video"), None
                    )

                eligible_deletes.append((r, comp_row))

        if not eligible_deletes:
            if not root_empty_tripped:
                self._circuit_breaker_tripped = None
            return

        if len(eligible_deletes) > cb_limit and not bypass_cb:
            self._circuit_breaker_tripped = {
                "reason": "threshold_exceeded",
                "missing_count": len(eligible_deletes),
                "limit": cb_limit,
                "sample_filenames": [p["filename"] for p, _ in eligible_deletes[:5]],
                "sample_assets": self._format_cb_sample_assets([p for p, _ in eligible_deletes[:12]]),
                "detected_at": time.time(),
            }
            warnings.append(
                f"防誤刪熔斷觸發：單次偵測到 {len(eligible_deletes)} 張相片被刪（超過上限 {cb_limit} 張），已暫停排入待刪清單，請到「iCloud 雙向同步」確認。"
            )
            return

        if not root_empty_tripped:
            self._circuit_breaker_tripped = None
        for primary_row, comp_row in eligible_deletes:
            _, rescued_primary = self._cleanup_album_links(
                ic_watch_root,
                primary_row["filename"],
                expected_size=int(primary_row["file_size"]),
                expected_sha256=primary_row.get("sha256"),
                rescue_prefix=f"album_rescue_{primary_row['id']}",
            )
            primary_q_str = str(rescued_primary) if rescued_primary else None
            comp_q_str: Optional[str] = None
            if comp_row:
                comp_path = Path(comp_row["abs_path"])
                if comp_path.is_file():
                    q_dest = self._quarantine_file(comp_path, f"orphan_live_{primary_row['id']}")
                    if q_dest:
                        comp_q_str = str(q_dest)
                _, rescued_comp = self._cleanup_album_links(
                    ic_watch_root,
                    comp_row["filename"],
                    expected_size=int(comp_row["file_size"]),
                    expected_sha256=comp_row.get("sha256"),
                    rescue_prefix=None if comp_q_str else f"album_rescue_comp_{primary_row['id']}",
                )
                if not comp_q_str and rescued_comp:
                    comp_q_str = str(rescued_comp)

            self.db.stage_icloud_deletion(
                primary_row,
                companion_asset=comp_row,
                quarantine_path=primary_q_str,
                companion_quarantine_path=comp_q_str,
            )
            stats["deletes_staged"] += 1

    # ------------------------------------------------------------------
    # Direct fnOS -> iCloud Auto-Upload & Semi-Auto Delete Actions
    # ------------------------------------------------------------------

    def run_icloud_uploads_batch(self, max_items: int = 30) -> Dict[str, Any]:
        """Claim pending icloud_push_queue items and upload directly to iCloud via CloudKit."""
        uploaded = 0
        failed = 0
        errors: List[str] = []

        if not self.cloudkit.is_ready():
            return {"uploaded": 0, "failed": 0, "errors": []}

        remaining = max(1, max_items)
        while remaining > 0:
            step = min(10, remaining)
            tasks = self.db.claim_icloud_push_tasks(
                agent_name="fnos-cloudkit", limit=step, claim_ttl_min=20
            )
            if not tasks:
                break
            remaining -= len(tasks)

            for task in tasks:
                qid = int(task["queue_id"])
                primary = task["primary_asset"]
                fpath = Path(primary["abs_path"])
                zone_name = str(primary.get("icloud_zone_name") or "PrimarySync")
                try:
                    res = self.cloudkit.upload_file(
                        fpath,
                        captured_at=primary.get("captured_at"),
                        zone_name=zone_name,
                    )
                    self.db.ack_icloud_push_task(
                        queue_id=qid,
                        success=True,
                        icloud_local_identifier=res.get("cplAsset"),
                        icloud_master_identifier=res.get("cplMaster"),
                    )
                    uploaded += 1
                    if self._is_syncing:
                        self._phase_done += 1
                        self._phase_bytes += int(primary.get("file_size") or 0)
                except Exception as exc:
                    failed += 1
                    err_str = f"{primary['filename']}: {exc}"
                    errors.append(err_str)
                    self.db.ack_icloud_push_task(
                        queue_id=qid,
                        success=False,
                        error_msg=str(exc),
                    )

        return {"uploaded": uploaded, "failed": failed, "errors": errors}

    @staticmethod
    def _format_cb_sample_assets(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                "asset_id": int(r["id"]),
                "filename": str(r.get("filename") or ""),
                "rel_path": str(r.get("rel_path") or ""),
                "file_size": int(r.get("file_size") or 0),
                "live_role": str(r.get("live_role") or "standalone"),
                "media_kind": str(r.get("media_kind") or "photo"),
                "ext": str(r.get("ext") or ""),
                "icloud_master_id": r.get("icloud_master_id"),
                "captured_at": r.get("captured_at"),
            }
            for r in rows
        ]

    def approve_icloud_deletions(
        self,
        del_ids: Optional[List[int]] = None,
        approve_all: bool = False,
    ) -> Dict[str, Any]:
        """Execute user-approved soft-deletions on iCloud (moves items to iCloud Recently Deleted)."""
        cfg = self.config_mgr.load()
        ic_watch_str = (cfg.get("icloud_watch_dir") or "").strip()
        ic_watch_root = Path(ic_watch_str).resolve() if ic_watch_str else None

        targets = self.db.list_actionable_icloud_deletions(
            del_ids=del_ids, all_actionable=approve_all
        )

        if not targets:
            return {"approved": 0, "failed": 0, "errors": []}

        approved_count = 0
        failed_count = 0
        errors: List[str] = []

        for item in targets:
            did = int(item["del_id"])
            try:
                res = self.cloudkit.soft_delete_item(item)
                for q_col in ("quarantine_path", "companion_quarantine_path"):
                    qp = item.get(q_col)
                    if qp and Path(qp).exists():
                        try:
                            Path(qp).unlink()
                        except OSError:
                            pass
                self._unlink_album_hardlinks(
                    ic_watch_root,
                    item["filename"],
                    int(item["file_size"]),
                    expected_sha256=item.get("sha256"),
                )
                if item.get("companion_filename"):
                    self._unlink_album_hardlinks(ic_watch_root, item["companion_filename"])

                self.db.resolve_icloud_delete_item(
                    did,
                    "deleted_icloud",
                    cpl_asset_id=res.get("cplAsset"),
                    cpl_master_id=res.get("cplMaster"),
                )
                approved_count += 1
            except Exception as exc:
                failed_count += 1
                msg = str(exc)
                errors.append(f"{item['filename']}: {msg}")
                self.db.resolve_icloud_delete_item(did, "failed", error_msg=msg)

        return {"approved": approved_count, "failed": failed_count, "errors": errors}

    def restore_icloud_deletion(self, del_id: int) -> Dict[str, Any]:
        """Cancel a pending deletion and restore the original file(s) back onto fnOS disk."""
        item = self.db.get_icloud_delete_item(del_id)
        if not item:
            raise ICloudCloudKitError("搵唔到呢筆待刪記錄。")

        dest_path = Path(item["abs_path"])
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        q_primary = item.get("quarantine_path")
        cpl_asset: Optional[str] = item.get("cpl_asset_id")
        cpl_master: Optional[str] = item.get("cpl_master_id")

        if q_primary and Path(q_primary).is_file():
            shutil.move(q_primary, str(dest_path))

        q_comp = item.get("companion_quarantine_path")
        comp_abs = item.get("companion_abs_path")
        if q_comp and comp_abs and Path(q_comp).is_file():
            Path(comp_abs).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(q_comp, comp_abs)

        need_primary = not dest_path.is_file()
        need_comp = bool(comp_abs) and not Path(comp_abs).is_file()
        if need_primary or (need_comp and self.cloudkit.is_ready()):
            res = self.cloudkit.restore_item_from_icloud(item)
            cpl_asset = res.get("cplAsset") or cpl_asset
            cpl_master = res.get("cplMaster") or cpl_master

        self.db.resolve_icloud_delete_item(
            del_id,
            "restored_local",
            cpl_asset_id=cpl_asset,
            cpl_master_id=cpl_master,
        )
        return {
            "restored": True,
            "del_id": del_id,
            "abs_path": str(dest_path),
            "filename": item["filename"],
        }

    def restore_icloud_deletions(
        self,
        del_ids: Optional[List[int]] = None,
        restore_all: bool = False,
    ) -> Dict[str, Any]:
        """Batch-restore multiple pending deletions back onto fnOS disk."""
        targets = self.db.list_actionable_icloud_deletions(
            del_ids=del_ids, all_actionable=restore_all
        )
        if not targets:
            return {"restored": False, "restored_count": 0, "failed": 0, "errors": []}

        restored_count = 0
        failed_count = 0
        errors: List[str] = []
        last_restored: Dict[str, Any] = {}
        for item in targets:
            did = int(item["del_id"])
            try:
                last_restored = self.restore_icloud_deletion(did)
                restored_count += 1
            except Exception as exc:
                failed_count += 1
                errors.append(f"{item['filename']}: {exc}")
        return {
            "restored": restored_count > 0,
            "restored_count": restored_count,
            "failed": failed_count,
            "errors": errors,
            **(last_restored if restored_count == 1 else {}),
        }

    def dismiss_icloud_deletion(self, del_id: int) -> Dict[str, Any]:
        """Dismiss a pending iCloud deletion (leave iCloud untouched, do not restore locally)."""
        item = self.db.get_icloud_delete_item(del_id)
        if not item:
            raise ICloudCloudKitError("搵唔到呢筆待刪記錄。")
        for q_col in ("quarantine_path", "companion_quarantine_path"):
            qp = item.get(q_col)
            if qp and Path(qp).exists():
                try:
                    Path(qp).unlink()
                except OSError:
                    pass
        self.db.resolve_icloud_delete_item(del_id, "dismissed")
        return {"dismissed": True, "del_id": del_id}

    def dismiss_icloud_deletions(
        self,
        del_ids: Optional[List[int]] = None,
        dismiss_all: bool = False,
    ) -> Dict[str, Any]:
        """Batch-dismiss multiple pending deletions without modifying iCloud or local files."""
        targets = self.db.list_actionable_icloud_deletions(
            del_ids=del_ids, all_actionable=dismiss_all
        )
        if not targets:
            return {"dismissed": False, "dismissed_count": 0}
        dismissed_count = 0
        for item in targets:
            self.dismiss_icloud_deletion(int(item["del_id"]))
            dismissed_count += 1
        return {"dismissed": dismissed_count > 0, "dismissed_count": dismissed_count}

    # ------------------------------------------------------------------
    # Google Photos Picker Workflow
    # ------------------------------------------------------------------

    def start_picker_flow(self) -> Dict[str, Any]:
        sess = self.gphotos.create_picker_session()
        self.db.save_picker_session(
            session_id=sess["session_id"],
            picker_uri=sess["picker_uri_autoclose"],
            status="waiting_user",
            poll_sec=sess["poll_interval_sec"],
        )
        return sess

    def check_and_import_picker_session(self, session_id: str) -> Dict[str, Any]:
        rec = self.db.get_picker_session_record(session_id)
        if not rec:
            raise GooglePhotosError("搵唔到呢個 Picker Session。")

        if rec["status"] in ("importing", "completed", "failed"):
            return rec

        remote = self.gphotos.get_picker_session(session_id)
        if not remote["media_items_set"]:
            return {
                **rec,
                "media_items_set": False,
                "poll_interval_sec": remote["poll_interval_sec"],
            }

        self.db.update_picker_session(session_id, status="importing")
        threading.Thread(
            target=self._import_picked_items_worker,
            args=(session_id,),
            daemon=True,
        ).start()
        return self.db.get_picker_session_record(session_id) or {"status": "importing"}

    def _import_picked_items_worker(self, session_id: str) -> None:
        run_id = self.db.start_sync_run("picker")
        imported = 0
        skipped = 0
        ic_uploaded = 0
        errors: List[str] = []
        try:
            cfg = self.config_mgr.load()
            import_dir = Path(cfg["google_import_dir"]).resolve()
            import_dir.mkdir(parents=True, exist_ok=True)
            live_policy = cfg.get("live_photo_policy", "photo_only")
            bidir_cfg = cfg.get("icloud_bidirectional", {})

            items = self.gphotos.list_picked_items(session_id)
            for item in items:
                gid = str(item.get("id") or "")
                if gid and self.db.find_asset_by_gphotos_id(gid):
                    skipped += 1
                    continue
                try:
                    final_path, sha256_hex, size_bytes, create_time = (
                        self.gphotos.download_picked_item(item, import_dir)
                    )
                    st = final_path.stat()
                    kind = classify_media_ext(final_path) or "photo"
                    rel_path = str(final_path.relative_to(import_dir))
                    self.db.upsert_scanned_asset(
                        {
                            "abs_path": str(final_path),
                            "rel_path": rel_path,
                            "root_dir": str(import_dir),
                            "filename": final_path.name,
                            "stem_key": normalize_live_stem(
                                final_path.stem, is_video=(kind == "video")
                            ),
                            "ext": final_path.suffix.lower(),
                            "mime_type": guess_mime_type(final_path),
                            "media_kind": kind,
                            "file_size": size_bytes,
                            "mtime_ns": st.st_mtime_ns,
                            "sha256": sha256_hex,
                            "captured_at": create_time or None,
                            "origin_source": "gphotos_picker",
                            "gphotos_media_id": gid or None,
                        },
                        live_photo_policy=live_policy,
                    )
                    imported += 1
                except Exception as exc:
                    errors.append(str(exc))

            queued = self.db.sync_icloud_push_queue()
            if bidir_cfg.get("auto_upload_to_icloud", True) and self.cloudkit.is_ready():
                up_res = self.run_icloud_uploads_batch(max_items=max(20, imported))
                ic_uploaded = up_res["uploaded"]
                errors.extend(up_res["errors"])

            err_text = "；".join(errors[:3]) if errors else None
            final_st = "completed" if not errors else ("completed" if imported > 0 else "failed")
            self.db.update_picker_session(
                session_id,
                status=final_st,
                imported_count=imported,
                skipped_count=skipped,
                error_msg=err_text,
            )
            self.gphotos.delete_picker_session(session_id)
            self.db.finish_sync_run(
                run_id,
                "warning" if errors else "success",
                {
                    "scanned_files": len(items),
                    "new_assets": imported,
                    "icloud_queued": queued,
                    "icloud_uploaded": ic_uploaded,
                },
                f"Google Picker 匯入完成：新增 {imported} 檔，跳過已存在 {skipped} 檔，直推上 iCloud {ic_uploaded} 檔。"
                + (f" 錯誤：{err_text}" if err_text else ""),
            )
        except Exception as exc:
            logger.exception("Picker import failed")
            self.db.update_picker_session(
                session_id,
                status="failed",
                imported_count=imported,
                skipped_count=skipped,
                error_msg=str(exc),
            )
            self.db.finish_sync_run(
                run_id, "error", {"new_assets": imported}, f"Picker 匯入失敗：{exc}"
            )
