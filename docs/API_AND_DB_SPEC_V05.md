# `fn-photo-bridge` Frozen HTTP API & SQLite Database Specification (`v0.5.1+`)

> **Status**: **FROZEN CONTRACT (`v0.5.1`)**
> **Purpose**: Authoritative black-box specification for the `v0.5.1` Python reference engine and the `v0.6.0`–`v1.0.0` Rust (`axum` + `rusqlite`) engine.
> **Compatibility Rule**: All future releases MUST preserve 100% backward compatibility with every HTTP endpoint, JSON field, configuration file, and SQLite column documented here. Only additive JSON keys, additive SQLite columns (`ALTER TABLE ... ADD COLUMN` with defaults), or additive SQLite tables are permitted.

---

## 1. Transport, Dual-Listener & Unified Gateway Routing

### 1.1 CLI Entrypoint Flags
The daemon (`server/main.py` in `v0.5.0`; `photobridge` Rust binary in `v0.6.0+`) accepts:
- `--host <addr>` (default `0.0.0.0`)
- `--port <int>` (default `18680`)
- `--unix-socket <path>` (optional; e.g. `${TRIM_APPDEST}/app.sock` for fnOS Unified Gateway; falls back to `PB_UNIX_SOCKET` env var)
- `--gateway-prefix <prefix>` (default `/app/fn-photo-bridge`; falls back to `PB_GATEWAY_PREFIX` env var)
- `--etc <dir>`, `--var <dir>`, `--tmp <dir>`, `--www <dir>`
- Lifecycle one-shot flags: `--init-only`, `--apply-wizard-env`, `--pre-upgrade-backup`

### 1.2 Gateway Prefix Normalization
1. `GET /app/fn-photo-bridge` (exact prefix without trailing slash):
   - Responds `302 Found` with `Location: /app/fn-photo-bridge/` (preserving `?query` if present), ensuring browser relative URLs (`./styles.css`, `api/status`, `icloud-webui/`) resolve inside `/app/fn-photo-bridge/`.
2. Any request matching `/app/fn-photo-bridge/<inner_path>`:
   - Strips `/app/fn-photo-bridge` before route matching (`/<inner_path>`).
   - `GET .../icloud-webui` (without trailing slash) responds `302 Found` to `.../icloud-webui/`.
   - Reverse-proxied `/icloud-webui/*` HTML attributes, `Set-Cookie` paths, and `Location` headers (including upstream `http://127.0.0.1:8080/...`) rewrite to `/app/fn-photo-bridge/icloud-webui/...` when accessed under the gateway (falling back to `X-Forwarded-Prefix` or `gateway_prefix` on `app.sock`), and `/icloud-webui/...` on TCP `:18680`, without corrupting protocol-relative `//` URLs.
3. Every response sets `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`.

---

## 2. Authentication, Authorization & CSRF Rules

| Transport | Read Endpoints (`GET /api/*`, excluding `GET /api/google/picker/status`) | Admin Mutation Endpoints (`POST /api/*`, `GET /api/google/picker/status`) & `/icloud-webui*` |
|---|---|---|
| **fnOS Unified Gateway (`unix:app.sock`)** | **Fail-closed**: requires `X-Trim-Userid` or `X-Trim-Username` (`401 {"gateway_auth_required": true}` if missing). Allowed without PIN; non-admin viewers (`X-Trim-Isadmin != true`) receive `icloud_push_agent.agent_token = ""` (`has_agent_token: bool`) and `icloud.recent_logs = []`. | **Requires `X-Trim-Isadmin: true`** (case-insensitive); otherwise `403 Forbidden` JSON `{"error": "...", "admin_required": true}` on `/api/*`, or `403` `text/html` on `/icloud-webui*`. |
| **Fallback TCP Port (`:18680`)** | **Never trusts `X-Trim-*` headers!** If `security.admin_pin` is non-empty, requires `X-Admin-Pin` header (or `pb_pin_auth` cookie on `/api/media/thumb` and `/icloud-webui*` ONLY); otherwise `401` JSON `{"pin_required": true}` (or `401` `text/html` on `/icloud-webui*`). | Requires `X-Admin-Pin` (when configured) **AND** CSRF check |

### 2.1 PIN Cookie & Brute-Force Throttling (TCP Port)
- Valid `X-Admin-Pin` sets `Set-Cookie: pb_pin_auth=<HMAC-SHA256(cookie_secret, pin)>; Path=/; HttpOnly; SameSite=Strict`.
- `cookie_secret` is a random 32-byte per-process key; changing `admin_pin` immediately invalidates old cookies and issues a fresh cookie.
- 15 failed non-empty `X-Admin-Pin` guesses from one client IP within `300s` lock out that IP for `300s` (`429 Too Many Requests`, `{"error": "...", "pin_required": true, "locked": true}`). Empty `X-Admin-Pin` headers do not increment failure count.

### 2.2 CSRF Guard
- All `POST /api/*` admin endpoints reject requests with `Sec-Fetch-Site: cross-site` (`403`) and require `Content-Type: application/json` (`403` otherwise).
- `POST /icloud-webui*` rejects `Sec-Fetch-Site: cross-site` and verifies `Sec-Fetch-Site in ("same-origin", "same-site", "none")` or `Origin` host matching `Host` / `X-Forwarded-Host`.

### 2.3 Unauthenticated / Bearer-Authenticated Endpoints
- `GET /api/health` — unauthenticated liveness check (`{"ok": true, "version": "X.Y.Z"}`).
- `GET /oauth/google/callback` — unauthenticated browser redirect target; enforces single-use PKCE `state` verification via constant-time `hmac.compare_digest`.
- `/api/v1/agent/icloud/pending`, `/api/v1/agent/icloud/file/<asset_id>`, `/api/v1/agent/icloud/ack` — require `icloud_push_agent.enabled == true` and `Authorization: Bearer <agent_token>` (`401` otherwise). `GET /api/v1/agent/icloud/file/<asset_id>` additionally enforces that `<asset_id>` belongs to an active (`status IN ('pending', 'claimed')`) `icloud_push_queue` row (`403` otherwise).

---

## 3. Frozen HTTP API Endpoint Catalog

### 3.1 System, Status & Diagnostics (`GET`)

#### `GET /api/health`
- **Response `200`**: `{"ok": true, "version": "0.5.1"}`

#### `GET /api/status`
Lightweight polling endpoint (3s when active, 15s when idle).
- **Response `200`**:
  ```json
  {
    "version": "0.5.1",
    "auth_context": {
      "via_gateway": false,
      "gateway_uid": "",
      "gateway_username": "",
      "is_admin": true,
      "pin_configured": false
    },
    "runtime": {
      "is_syncing": false,
      "current_phase": "idle",
      "phase_label": "待機中",
      "phase_progress_pct": 0,
      "active_flow": "idle",
      "phase_done": 0,
      "phase_total": 0,
      "bytes_processed": 0,
      "rate_mbps": 0.0,
      "items_per_sec": 0.0,
      "last_sync_epoch": 1766718000,
      "circuit_breaker": null,
      "is_indexing_icloud": false,
      "last_icloud_index_epoch": null,
      "last_icloud_index_error": null
    },
    "connections": {
      "icloud": {
        "cloudkit_ready": true,
        "daemon_running": false,
        "daemon_pid": null,
        "apple_id": "user@icloud.com",
        "pull_mode": "managed_cli",
        "download_progress": null,
        "auth_state": "",
        "indexed_count": 1500,
        "indexed_at": "2026-12-26T00:00:00+00:00"
      },
      "fnos": {
        "total_assets": 1500,
        "total_bytes": 4294967296,
        "watch_dir_ok": true
      },
      "gphotos": {
        "authorized": true,
        "auto_upload_enabled": true,
        "uploaded_count": 1480,
        "pending_count": 20,
        "failed_count": 0
      }
    },
    "badges": {
      "pending_deletes": 2,
      "pending_icloud_pushes": 1,
      "failed_icloud_pushes": 0
    }
  }
  ```
  When `icloudpd` is actively downloading, `download_progress` is `{"phase": "downloading", "downloaded": int, "total": int, "percent": int, "downloaded_total": int}` and `runtime.active_flow` becomes `"icloud_to_fnos"`.

#### `GET /api/diagnostics`
- **Response `200`**:
  - `version`, `engine_backend` (`"python"` in `v0.5.x`, `"rust"` in `v0.6.0+`), `python_version`
  - `cpu_arch`: `{"raw": "x86_64"|"aarch64", "fnos_platform": "x86"|"arm", "display": "..."}`
  - `os`: `{"os_pretty": "...", "fnos_version": "..."}`
  - `memory`: `{"photobridge_pid": int, "photobridge_rss_bytes": int, "photobridge_rss_mb": float, "icloudpd_pid": int|null, "icloudpd_rss_bytes": int, "icloudpd_rss_mb": float, "total_rss_bytes": int, "total_rss_mb": float}`
  - `thumb_capabilities`: `{"icloud_cloudkit_thumb": true, "browser_native_passthrough": true, "jpeg_exif_preview_builtin": true, "external_tools": [...], "external_tool_paths": {...}}`
  - `thumb_cache`: `{"files_count": int, "total_bytes": int, "total_mb": float, "limit_bytes": int, "limit_mb": 500.0}`
  - `icloud_index`: `{"indexed_count": int, "last_indexed_at": str|null, "is_indexing": bool, "last_error": str|null}`
  - `backups`: `[{"name": str, "files": [str], "size_bytes": int, "created_at": str}, ...]`

#### `GET /api/overview`
- **Response `200`**:
  - `version`, `auth_context`, `runtime`, `stats` (`total_assets`, `total_bytes`, `live_photo_pairs`, `modified_assets_count`, `shared_album_streams`, `shared_album_downloaded`, `icloud_indexed_count`, `icloud_indexed_at`, `origin_counts`, `by_origin`, `gphotos_counts`, `icloud_status_counts`, `icloud_queue_counts`, `icloud_delete_counts`, `recent_runs`, `recent_assets` excluding `live_role == 'live_video'`), `google`, `icloud` (`recent_logs` cleared for non-admin gateway viewers), `cloudkit_ready`, `shared_albums`, `fnos_paths` (`share_paths`, `accessible_paths`), `settings` (with `client_secret` masked to `client_secret_masked`, `admin_pin` replaced by `has_pin: bool`, and `icloud_push_agent` adding `has_agent_token: bool` while masking `agent_token` to `""` when `auth_context.is_admin == false`).

#### `GET /api/icloud-queue`
- **Query Parameters**:
  - `del_offset`: integer `>= 0` (default `0`)
  - `del_limit`: integer `1..200` (default `120`)
  - `del_status`: `""` / `"all"` | `"actionable"` (`pending_approval` + `failed`) | `"history"` (`deleted_icloud` + `restored_local` + `dismissed`) | exact status string
  - `push_limit`: integer `1..200` (default `60`)
- **Response `200`**:
  ```json
  {
    "agent_config": { "enabled": false, "agent_token": "...", "has_agent_token": true, "claim_ttl_min": 30 },
    "bidirectional_config": {
      "auto_upload_to_icloud": true,
      "upload_modified_coexist": true,
      "delete_mode": "semi_auto",
      "delete_circuit_breaker": 15,
      "upload_batch_size": 15
    },
    "cloudkit_ready": true,
    "circuit_breaker": null,
    "items": [],
    "delete_items": [],
    "delete_total": 0,
    "delete_offset": 0,
    "delete_limit": 120,
    "delete_has_more": false,
    "delete_counts": {
      "pending_approval": 0,
      "failed": 0,
      "deleted_icloud": 0,
      "restored_local": 0,
      "dismissed": 0
    }
  }
  ```
  When tripped, `circuit_breaker` contains:
  `{"reason": "threshold_exceeded"|"root_empty", "missing_count": int, "limit": int, "root_dir"?: str, "sample_filenames": [str], "sample_assets": [{"asset_id": int, "filename": str, "rel_path": str, "file_size": int, "live_role": str, "media_kind": str, "ext": str, "icloud_master_id": str|null, "captured_at": str|null}], "detected_at": float}`.

#### `GET /api/media/thumb`
- **Query Parameters**:
  - Exactly one of `asset_id=<ascii_positive_int>` (`>= 1`) OR `del_id=<ascii_positive_int>` (`>= 1`) (`400` if both/neither/`0`/non-ASCII-numeric; `404` if record ID does not exist; raw file paths are NEVER accepted).
  - `size`: `"sm"` (default) or `"lg"` (`400` otherwise).
- **Headers**: Supports `If-None-Match` -> `304 Not Modified`. Sets `ETag`, `X-Thumb-Tier` (`cache` | `tier1_icloud` | `tier2_local_tool` | `tier3_native` | `tier4_placeholder`), `Cache-Control: private, max-age=...`.

---

### 3.2 Settings & Sync Control (`POST`)

- **`POST /api/settings`**: Deep-merges partial settings JSON into `etc/settings.json` atomically (`0600` temp file + `fsync` + `os.replace` + directory `fsync`).
  - Rejects relative paths or NUL bytes in `icloud_watch_dir`, `google_import_dir`, `fnos_photo_dirs` (`400`).
  - Blank `google_oauth.client_secret` preserves existing secret; blank `security.admin_pin` preserves existing PIN unless `security.clear_pin: true` is passed.
  - Ignores `icloud_push_agent.agent_token` (token rotation requires `/api/icloud-agent/rotate-token`).
  - Response: `{"ok": true, "settings": <public_settings>}`.
- **`POST /api/sync/trigger`**: Starts asynchronous sync cycle (`{"ok": true, "started": bool, "message": str}`).

---

### 3.3 iCloud Bidirectional & Deletion Approval Endpoints (`POST`)

- **`POST /api/icloud/push-now`**: `{"max_items"?: 1..200}` -> single-flight guard (`409 {"busy": true}` if concurrent) -> `{"ok": true, "uploaded": int, "failed": int, "errors": [str], "items": [...]}`.
- **`POST /api/icloud/retry-failed-push`**: `{}` -> `{"ok": true, "reset_count": int, "items": [...]}`.
- **`POST /api/icloud/deletions/approve`**: `{"del_ids"?: [int], "approve_all"?: bool}` -> serialised by `deletion_lock` -> CloudKit `isDeleted=1` soft-delete + quarantine/hardlink cleanup -> `{"ok": true, "approved": int, "failed": int, "errors": [str], "delete_items": [...]}`.
- **`POST /api/icloud/deletions/restore`**:
  - Single mode: `{"del_id": int}` -> restores from local quarantine/hardlink (offline!) or CloudKit fallback -> `{"ok": true, "restored": true, "restored_count": 1, "failed": 0, "errors": [], "del_id": int, "abs_path": str, "filename": str, "delete_items": [...]}`. Repeated restore on `restored_local` or unknown `del_id` returns `400`.
  - Batch mode: `{"del_ids": [int]}` or `{"restore_all": true}` (operates on `status IN ('pending_approval', 'failed')`) -> `{"ok": true, "restored": bool, "restored_count": int, "failed": int, "errors": [str], "delete_items": [...]}` (plus `del_id`, `abs_path`, `filename` when `restored_count == 1`).
- **`POST /api/icloud/deletions/dismiss`**:
  - Single mode: `{"del_id": int}` (must be `pending_approval` or `failed`, else `400`) -> `{"ok": true, "dismissed": true, "dismissed_count": 1, "del_id": int, "delete_items": [...]}`.
  - Batch mode: `{"del_ids": [int]}` or `{"dismiss_all": true}` -> `{"ok": true, "dismissed": bool, "dismissed_count": int, "delete_items": [...]}`.
- **`POST /api/icloud/deletions/bypass-circuit-breaker`**: `{}` -> triggers async sync with `bypass_delete_circuit_breaker=True` -> `{"ok": true, "started": bool, "message": str}`.

---

### 3.4 Managed `icloudpd`, Personal Albums & Shared Albums (`POST`)

- `POST /api/icloud/install-venv` -> `{"ok": true, "started": bool}`
- `POST /api/icloud/start-daemon` -> `{"ok": true, "icloud": <status>}`
- `POST /api/icloud/stop-daemon` -> `{"ok": true, "icloud": <status>}`
- `POST /api/icloud/submit-password` (`{"password": str}`) -> `{"ok": true, "icloud": <status>}`
- `POST /api/icloud/submit-mfa` (`{"code": str}`) -> `{"ok": true, "icloud": <status>}`
- `POST /api/icloud/resume-now` -> `{"ok": true, "icloud": <status>}`
- `POST /api/icloud/discover-libraries` (single-flight) -> `{"ok": true, "all_libraries": [str], "shared_libraries": [str]}`
- `POST /api/icloud/sync-albums` (single-flight) -> `{"ok": true, "albums_synced": int, "links_created": int, ...}`
- `POST /api/shared-albums/add` (`{"url"|"url_or_token": str, "label"|"custom_label"?: str}`, single-flight) -> `{"ok": true, "stream": {...}, "sync": {...}, "sync_result": {...}, "shared_albums": [...]}`
- `POST /api/shared-albums/remove` (`{"token": str}`) -> `{"ok": bool, "shared_albums": [...]}`
- `POST /api/shared-albums/sync` (single-flight) -> `{"ok": true, "streams_checked": int, "newly_downloaded": int, "errors": [str], "shared_albums": [...]}`
- `POST /api/icloud-agent/rotate-token` -> `{"ok": true, "agent_token": "<48-hex>"}`

---

### 3.5 Google Photos OAuth & Picker (`GET` / `POST`)

- `POST /api/google/retry-failed` -> `{"ok": true, "reset_count": int}`
- `POST /api/google/oauth/start` -> generates PKCE S256 challenge + single-use `state` -> `{"auth_url": str, "state": str, "redirect_uri": str}`
- `POST /api/google/oauth/exchange` (`{"code_or_url": str}`) -> exchanges code + PKCE verifier, clears PKCE state -> `{"ok": true, "google": <connection_status>}`
- `POST /api/google/oauth/disconnect` -> deletes `google_tokens.json` -> `{"ok": true, "google": <connection_status>}`
- `POST /api/google/picker/start` -> `{"session_id": str, "picker_uri": str, "picker_uri_autoclose": str, "media_items_set": bool, "poll_interval_sec": float}`
- `GET /api/google/picker/status?session_id=<id>` (requires admin on Unified Gateway) -> polls session (`{"session_id": str, "status": "waiting_user"|"importing"|"completed"|"failed", "poll_interval_sec": float, "imported_count"?: int, "skipped_count"?: int, "error_msg"?: str|null, "media_items_set"?: bool}`; upstream Google error returns `502`).

---

### 3.6 Phase 2 External Agent Protocol (`/api/v1/agent/icloud/*`)

- `GET /api/v1/agent/icloud/pending?limit=1..50&agent=<name>` -> claims tasks (`status='claimed'`, expires after `claim_ttl_min`) -> `{"tasks": [...]}`
- `GET /api/v1/agent/icloud/file/<asset_id>` -> streams raw binary with `X-Asset-SHA256` and `Content-Disposition`
- `POST /api/v1/agent/icloud/ack` (`{"queue_id": int, "success": bool, "icloud_local_identifier"?: str, "icloud_master_identifier"?: str, "error"?: str}`) -> `{"ok": true}`

---

## 4. Frozen SQLite WAL Schema (`var/photobridge.db`)

`PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`

1. **`media_assets`**: Master ledger of every tracked photo/video across `icloud_watch_dir`, `google_import_dir`, and `fnos_photo_dirs`.
   - Columns: `id` (PK), `asset_uuid` (UNIQUE), `rel_path`, `abs_path` (UNIQUE), `root_dir`, `filename`, `stem_key`, `ext`, `mime_type`, `media_kind` (`photo`|`video`), `file_size`, `mtime_ns`, `sha256`, `captured_at`, `mov_duration_sec`, `content_identifier`, `live_group_id`, `live_role` (`standalone`|`primary_photo`|`live_video`), `origin_source` (`icloud`|`gphotos_picker`|`fnos_local`), `gphotos_status` (`pending`|`uploaded`|`imported`|`skipped_live_video`|`failed`), `gphotos_media_id`, `gphotos_error`, `gphotos_synced_at`, `icloud_status` (`not_queued`|`synced`|`pending_push`|`failed`|`pending_delete_approval`|`deleted_icloud`|`delete_dismissed`), `icloud_local_id`, `icloud_master_id`, `icloud_zone_name`, `icloud_error`, `icloud_synced_at`, `revision_count`, `previous_sha256`, `is_missing`, `created_at`, `updated_at`.
2. **`asset_hash_history`**: Content-hash memory preventing sync loops after edits, re-downloads, or folder moves.
   - Columns: `sha256` (PK), `asset_id` (FK `ON DELETE SET NULL`), `gphotos_status`, `gphotos_media_id`, `icloud_status`, `icloud_local_id`, `icloud_master_id`, `recorded_at`.
3. **`icloud_push_queue`**: Outbound upload & modify-coexist queue (`fnOS -> iCloud`).
   - Columns: `queue_id` (PK), `queue_key` (UNIQUE), `primary_asset_id` (FK), `companion_asset_id` (FK), `origin_source`, `is_modification`, `revision_num`, `status` (`pending`|`claimed`|`completed`|`failed`|`superseded`|`cancelled_missing`), `claimed_by`, `claimed_at`, `attempts`, `icloud_local_identifier`, `icloud_master_identifier`, `last_error`, `created_at`, `updated_at`.
4. **`icloud_delete_queue`**: Semi-automatic deletion approval & local quarantine ledger.
   - Columns: `del_id` (PK), `asset_id` (UNIQUE FK), `companion_asset_id` (FK), `filename`, `companion_filename`, `rel_path`, `abs_path`, `companion_abs_path`, `file_size`, `sha256`, `captured_at`, `mtime_ns`, `icloud_zone_name`, `cpl_asset_id`, `cpl_master_id`, `quarantine_path`, `companion_quarantine_path`, `status` (`pending_approval`|`deleted_icloud`|`restored_local`|`dismissed`|`failed`), `last_error`, `detected_at`, `resolved_at`.
5. **`picker_sessions`**: Google Photos Picker v1 session state (`session_id` PK, `picker_uri`, `status`, `poll_interval_sec`, `imported_count`, `skipped_count`, `error_msg`, `created_at`, `updated_at`).
6. **`sync_runs`**: Execution history (`run_id` PK, `trigger_type`, `status`, `scanned_files`, `new_assets`, `modified_assets`, `deletes_staged`, `live_pairs_found`, `gphotos_uploaded`, `gphotos_skipped_live`, `icloud_queued`, `icloud_uploaded`, `summary`, `started_at`, `finished_at`). Startup automatically transitions stale `running` rows to `interrupted`.
7. **`shared_album_streams`** & **`shared_album_assets`**: Legacy public Shared Album tracking & per-GUID deduplication:
   - `shared_album_streams` columns: `id` (PK), `token` (UNIQUE), `source_url`, `stream_name`, `custom_label`, `last_ctag`, `downloaded_count`, `last_synced_at`, `last_error`, `enabled`, `created_at`, `updated_at`.
   - `shared_album_assets` columns: `id` (PK), `stream_token`, `photo_guid`, `checksum`, `local_path`, `created_at`, `UNIQUE(stream_token, photo_guid)`.
8. **`icloud_asset_index`**: Lightweight descending CloudKit metadata index mapping `cpl_asset_id` (PK) ↔ `cpl_master_id`, `zone_name`, `scope`, `filename`, `filename_ascii_lower`, `filename_unicode_lower`, `item_type`, `orig_ext_hint`, `fingerprint`, `asset_date_ms`, `added_date_ms`, `is_hidden`, `is_deleted`, `updated_at`.

---

## 5. Frozen Safety Invariants & Black-Box Contract Test Hooks

Every engine implementation (`Python v0.5.0` and `Rust v0.6.0+`) MUST satisfy all 17 safety invariants verified by `tests/test_v050_api_contract.py`:

1. **Startup Crash Recovery**: Stale `sync_runs.status = 'running'` rows recover to `'interrupted'` on boot.
2. **Zero-Write Unchanged Rescan**: Unchanged files (`size + mtime_ns`) do not trigger SHA-256 rehashing or overwrite `media_assets.updated_at`.
3. **Origin Anti-Loop Isolation**: Files inside `icloud_watch_dir` (`origin_source='icloud'`) are NEVER queued for outbound `icloud_push_queue` unless modified in-place (`upload_modified_coexist=true`).
4. **Live Photo Pairing & Google Anti-Spam**: Companion `.MOV` files paired via QuickTime `ContentIdentifier` or stem+duration (`<= 4.5s`) get `gphotos_status='skipped_live_video'` when `live_photo_policy='photo_only'`.
5. **Live Photo `CPLAsset` ID Isolation**: Companion `live_video` rows never inherit the primary photo's `icloud_local_id` / `icloud_master_id`.
6. **In-Place Edit Coexistence & Multi-Edit Superseding**: Editing an asset increments `revision_count`, queues `revN` for upload while preserving older hashes in `asset_hash_history`, and supersedes any unuploaded `rev(N-1)` queue rows (`status='superseded'`).
7. **Cross-Folder Move Protection**: Moving or reorganizing a photo between monitored folders (`sha256` still present elsewhere on disk) NEVER stages a false iCloud deletion.
8. **Unreadable Subdirectory Protection**: `PermissionError` / unreadable subdirectories do not mark contained assets as deleted.
9. **Unmounted Root Empty Circuit Breaker (`root_empty`)**: If an entire root with `>= 5` tracked assets drops to `0` readable files, deletion staging locks immediately without staging deletions.
10. **Threshold Circuit Breaker (`threshold_exceeded`) + Affected Asset Thumbnails**: Single-cycle deletions exceeding `delete_circuit_breaker` lock staging, expose `sample_assets` for thumbnail inspection, and only stage upon explicit `/api/icloud/deletions/bypass-circuit-breaker`.
11. **Personal Album Hardlink Collision & Offline Quarantine Rescue**: Same-named photos across months in one album use `IMG_0001_1.JPG` collision links (`Albums/` skipped during scan so zero duplicate counts); deleting the main photo rescues its remaining hardlink into `pending_delete_trash` so one-click restore works 100% offline.
12. **Live Photo Companion Quarantine & Restore**: Deleting a Live Photo quarantines its companion `_HEVC.MOV` alongside it (preventing orphan videos and `icloudpd` zombie re-pulls) and restores both together.
13. **CloudKit `421` Session Auto-Refresh, `503` Retry & Unicode/ASCII Filename Matching**: Expired web cookies automatically re-authenticate via `/setup/ws/1/accountLogin` using `session_token`, retry transient `503`, and match `icloudpd` ASCII-stripped Chinese filenames by variant + exact byte size.
14. **Shared Album `HTTP 330` Partition Redirect & SSRF Guard**: Follows `X-Apple-MMe-Host` partition redirects while rejecting non-Apple redirect domains.
15. **Google OAuth Single-Use PKCE State & Library + Picker End-to-End Pipeline**: Rejects replayed or forged OAuth callback `state`; streams uploads to Google Library API; imports picked items into `YYYY/MM` and auto-queues them for iCloud push.
16. **CSRF, Path Validation, PIN Cookie & Brute-Force Lockout**: Blocks cross-site or form-encoded POSTs (`403`), rejects relative paths in `/api/settings` (`400`), authenticates `/api/media/thumb` via `pb_pin_auth` cookie, and locks out after 15 bad PIN attempts (`429`).
17. **Unified Gateway Unix Socket Identity & `X-Trim-Isadmin` Boundary**: Unix socket requests with `X-Trim-Userid` bypass PIN for reads, enforce `X-Trim-Isadmin: true` (`403`) on all admin mutations & `/icloud-webui*`, and TCP `:18680` requests completely ignore forged `X-Trim-*` headers.

### Black-Box Test Environment Variables
Both Python and Rust servers honor these optional test-only overrides when set in process environment:
- `PHOTOBRIDGE_SERVER_CMD`: Space-separated or executable command override for launching the server binary under `tests/test_v050_api_contract.py`.
- `PB_APPLE_SETUP_BASE_URL`: Overrides `https://setup.icloud.com/setup/ws/1` and permits `http://` local mock upload/blob URLs.
- `PB_SHARED_ALBUM_BASE_URL`: Overrides `https://pXX-sharedstreams.icloud.com`.
- `PB_GOOGLE_OAUTH_TOKEN_URL`, `PB_GOOGLE_LIBRARY_BASE_URL`, `PB_GOOGLE_PICKER_BASE_URL`: Override Google OAuth token, Photos Library, and Photos Picker base URLs.
- `PB_FAST_RETRY=1`: Reduces retry backoff sleeps to `<= 10ms` during automated test runs.
