"""Configuration and fnOS TRIM_* environment discovery for PhotoBridge."""

from __future__ import annotations

import copy
import json
import logging
import os
import secrets
import threading
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger("photobridge.config")


def _split_colon_paths(raw: str) -> List[str]:
    out: List[str] = []
    for part in (raw or "").split(":"):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    return out


def _as_int(val: Any, default: int, lo: int, hi: int) -> int:
    """Coerce UI/JSON values ("15", 15.0, None, "abc") into a clamped int without raising."""
    if isinstance(val, bool):
        val = int(val)
    try:
        num = int(float(str(val).strip())) if not isinstance(val, int) else val
    except (TypeError, ValueError, OverflowError):
        num = default
    return max(lo, min(hi, num))


def _as_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(str(val).strip()) if not isinstance(val, (int, float)) else float(val)
        if num != num or num in (float("inf"), float("-inf")):  # NaN / inf
            num = default
    except (TypeError, ValueError):
        num = default
    return max(lo, min(hi, num))


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


class ConfigManager:
    """Thread-safe JSON config & secret token store inside TRIM_PKGETC."""

    def __init__(self, etc_dir: Path, var_dir: Path, tmp_dir: Path) -> None:
        self.etc_dir = Path(etc_dir).resolve()
        self.var_dir = Path(var_dir).resolve()
        self.tmp_dir = Path(tmp_dir).resolve()
        self.etc_dir.mkdir(parents=True, exist_ok=True)
        self.var_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        self.settings_path = self.etc_dir / "settings.json"
        self.google_tokens_path = self.etc_dir / "google_tokens.json"
        self.pkce_state_path = self.etc_dir / "google_pkce_state.json"
        self._lock = threading.RLock()

    def discover_fnos_paths(self) -> Dict[str, List[str]]:
        """Return directories granted by fnOS data-share and user/app authorization."""
        share_paths = _split_colon_paths(os.environ.get("TRIM_DATA_SHARE_PATHS", ""))
        accessible_paths = _split_colon_paths(os.environ.get("TRIM_DATA_ACCESSIBLE_PATHS", ""))

        app_name = os.environ.get("TRIM_APPNAME", "fn-photo-bridge")
        shares_symlink_root = Path(f"/var/apps/{app_name}/shares")
        if shares_symlink_root.is_dir():
            for child in sorted(shares_symlink_root.iterdir()):
                try:
                    resolved = str(child.resolve())
                    if resolved not in share_paths:
                        share_paths.append(resolved)
                except OSError:
                    continue

        return {
            "share_paths": share_paths,
            "accessible_paths": accessible_paths,
        }

    def default_settings(self) -> Dict[str, Any]:
        discovered = self.discover_fnos_paths()
        share_paths = discovered["share_paths"]
        accessible_paths = discovered["accessible_paths"]

        default_icloud_dir = ""
        default_gphotos_import_dir = ""
        for sp in share_paths:
            low = sp.lower()
            if "icloud" in low and not default_icloud_dir:
                default_icloud_dir = sp
            elif ("from-google" in low or "google" in low) and not default_gphotos_import_dir:
                default_gphotos_import_dir = sp

        if not default_icloud_dir and share_paths:
            default_icloud_dir = str(Path(share_paths[0]) / "icloud")
        if not default_gphotos_import_dir and share_paths:
            default_gphotos_import_dir = str(Path(share_paths[0]) / "from-google")

        if not default_icloud_dir:
            default_icloud_dir = str(self.var_dir / "photos" / "icloud")
        if not default_gphotos_import_dir:
            default_gphotos_import_dir = str(self.var_dir / "photos" / "from-google")

        photo_dirs: List[str] = []
        for p in accessible_paths:
            if p not in photo_dirs:
                photo_dirs.append(p)

        return {
            "fnos_photo_dirs": photo_dirs,
            "icloud_watch_dir": default_icloud_dir,
            "google_import_dir": default_gphotos_import_dir,
            "auto_sync_enabled": True,
            "sync_interval_min": 60,
            "live_photo_policy": "photo_only",  # "photo_only" | "both"
            "live_photo_max_mov_mb": 40.0,
            "live_photo_max_duration_sec": 5.5,
            "circuit_breaker_max_missing": 20,
            "icloud_pull_mode": "external_folder",  # "external_folder" | "managed_cli"
            "icloud_managed": {
                "apple_id": "",
                "webui_port": 18681,
                "daemon_autostart": True,
                "adp_web_access": False,
                "download_adjusted": False,
                "sync_shared_library": False,
                "shared_libraries": [],
                "sync_personal_albums": False,
                "include_favorites_album": True,
                "include_hidden_album": False,
                "recent_limit": 0,
                "library": "",
                "folder_structure": "{:%Y/%m}",
                "pypi_mirror": "https://pypi.org/simple",
            },
            "icloud_bidirectional": {
                "auto_upload_to_icloud": True,
                "upload_modified_coexist": True,
                "delete_mode": "semi_auto",  # "semi_auto" | "disabled"
                "delete_circuit_breaker": 15,
                "upload_batch_size": 15,
            },
            "google_oauth": {
                "client_id": "",
                "client_secret": "",
                "redirect_uri": "http://localhost:18680/oauth/google/callback",
                "auto_upload_enabled": True,
                "upload_batch_size": 25,
            },
            "icloud_push_agent": {
                "enabled": False,
                "agent_token": secrets.token_hex(24),
                "claim_ttl_min": 30,
            },
            "security": {
                "admin_pin": "",
            },
        }

    def _deep_merge(self, base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
        merged = copy.deepcopy(base)
        for k, v in override.items():
            base_v = merged.get(k)
            if isinstance(v, dict) and isinstance(base_v, dict):
                merged[k] = self._deep_merge(merged[k], v)
            elif isinstance(base_v, dict) and not isinstance(v, dict):
                # Never let a null / scalar / list clobber a nested settings section
                # (e.g. {"icloud_managed": null}) -- callers index into these dicts.
                continue
            else:
                merged[k] = copy.deepcopy(v)
        return merged

    def load(self) -> Dict[str, Any]:
        with self._lock:
            defaults = self.default_settings()
            if not self.settings_path.exists():
                self._atomic_write_json(self.settings_path, defaults)
                return defaults
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                # ValueError covers JSONDecodeError and UnicodeDecodeError.
                self._backup_corrupt_settings(exc)
                return defaults
            if not isinstance(raw, dict):
                self._backup_corrupt_settings(TypeError("settings root is not an object"))
                return defaults
            merged = self._deep_merge(defaults, raw)
            raw_agent = raw.get("icloud_push_agent")
            persisted_token = (
                str(raw_agent.get("agent_token") or "").strip() if isinstance(raw_agent, dict) else ""
            )
            if not persisted_token:
                # Settings written by an older version (or with a blank token) previously got a
                # *different* random token on every load() -> agent auth could never succeed.
                # Persist one stable token instead.
                merged["icloud_push_agent"]["agent_token"] = secrets.token_hex(24)
                try:
                    self._atomic_write_json(self.settings_path, merged)
                except OSError as exc:
                    logger.warning("Could not persist generated agent token: %s", exc)
            return merged

    def _backup_corrupt_settings(self, exc: Exception) -> None:
        """Keep a copy of an unreadable settings.json so a later save() can't silently wipe it."""
        backup = self.settings_path.with_name(self.settings_path.name + ".corrupt")
        try:
            if self.settings_path.exists() and not backup.exists():
                backup.write_bytes(self.settings_path.read_bytes())
                os.chmod(str(backup), 0o600)
                logger.error("settings.json unreadable (%s); backup saved to %s", exc, backup)
        except OSError:
            pass

    def save(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            current = self.load()
            merged = self._deep_merge(current, updates if isinstance(updates, dict) else {})
            merged = self._sanitize(merged)
            self._atomic_write_json(self.settings_path, merged)
            return merged

    def apply_wizard_env(self) -> Dict[str, Any]:
        """Apply fnOS wizard_* environment variables into settings.json."""
        updates: Dict[str, Any] = {}
        raw_interval = os.environ.get("wizard_sync_interval_min", "").strip()
        if raw_interval.isdigit():
            val = int(raw_interval)
            if 1 <= val <= 9999:
                updates["sync_interval_min"] = val

        raw_lp = os.environ.get("wizard_live_photo_policy", "").strip()
        if raw_lp in ("photo_only", "both"):
            updates["live_photo_policy"] = raw_lp

        raw_ic = os.environ.get("wizard_icloud_pull_mode", "").strip()
        if raw_ic in ("external_folder", "managed_cli"):
            updates["icloud_pull_mode"] = raw_ic

        if updates:
            return self.save(updates)
        return self.load()

    def _sanitize(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        cfg["sync_interval_min"] = _as_int(cfg.get("sync_interval_min", 60) or 60, 60, 1, 9999)
        cfg["auto_sync_enabled"] = _as_bool(cfg.get("auto_sync_enabled"), True)
        cfg["live_photo_max_mov_mb"] = _as_float(cfg.get("live_photo_max_mov_mb"), 40.0, 0.1, 10000.0)
        cfg["live_photo_max_duration_sec"] = _as_float(
            cfg.get("live_photo_max_duration_sec"), 5.5, 0.5, 600.0
        )
        cfg["circuit_breaker_max_missing"] = _as_int(
            cfg.get("circuit_breaker_max_missing"), 20, 1, 100000
        )
        if cfg.get("live_photo_policy") not in ("photo_only", "both"):
            cfg["live_photo_policy"] = "photo_only"
        if cfg.get("icloud_pull_mode") not in ("external_folder", "managed_cli"):
            cfg["icloud_pull_mode"] = "external_folder"

        clean_dirs: List[str] = []
        raw_dirs = cfg.get("fnos_photo_dirs", []) or []
        if isinstance(raw_dirs, str):
            raw_dirs = raw_dirs.splitlines()
        if not isinstance(raw_dirs, (list, tuple)):
            raw_dirs = []
        for d in raw_dirs:
            s = str(d).strip()
            if s and s not in clean_dirs:
                clean_dirs.append(s)
        cfg["fnos_photo_dirs"] = clean_dirs
        cfg["icloud_watch_dir"] = str(cfg.get("icloud_watch_dir") or "").strip()
        cfg["google_import_dir"] = str(cfg.get("google_import_dir") or "").strip()

        icm = cfg.get("icloud_managed")
        if isinstance(icm, dict):
            icm["recent_limit"] = _as_int(icm.get("recent_limit"), 0, 0, 10_000_000)
            icm["webui_port"] = _as_int(icm.get("webui_port"), 18681, 1, 65535)
            for key, dflt in (
                ("daemon_autostart", True),
                ("adp_web_access", False),
                ("download_adjusted", False),
                ("sync_shared_library", False),
                ("sync_personal_albums", False),
                ("include_favorites_album", True),
                ("include_hidden_album", False),
            ):
                if key in icm:
                    icm[key] = _as_bool(icm.get(key), dflt)
            libs = icm.get("shared_libraries")
            if not isinstance(libs, list):
                icm["shared_libraries"] = []
            for key in ("apple_id", "library", "folder_structure", "pypi_mirror"):
                if key in icm and icm[key] is not None and not isinstance(icm[key], str):
                    icm[key] = str(icm[key])

        gp = cfg.get("google_oauth")
        if isinstance(gp, dict):
            gp["upload_batch_size"] = _as_int(gp.get("upload_batch_size"), 25, 1, 50)
            gp["auto_upload_enabled"] = _as_bool(gp.get("auto_upload_enabled"), True)
            for key in ("client_id", "client_secret", "redirect_uri"):
                gp[key] = str(gp.get(key) or "").strip()

        agent = cfg.get("icloud_push_agent")
        if isinstance(agent, dict):
            agent["enabled"] = _as_bool(agent.get("enabled"), False)
            agent["claim_ttl_min"] = _as_int(agent.get("claim_ttl_min"), 30, 1, 1440)
            agent["agent_token"] = str(agent.get("agent_token") or "").strip() or secrets.token_hex(24)

        sec = cfg.get("security")
        if isinstance(sec, dict):
            sec["admin_pin"] = str(sec.get("admin_pin") or "").strip()

        bidir = cfg.setdefault("icloud_bidirectional", {})
        if not isinstance(bidir, dict):
            bidir = {}
            cfg["icloud_bidirectional"] = bidir
        bidir["auto_upload_to_icloud"] = _as_bool(bidir.get("auto_upload_to_icloud", True), True)
        bidir["upload_modified_coexist"] = _as_bool(bidir.get("upload_modified_coexist", True), True)
        if bidir.get("delete_mode") not in ("semi_auto", "disabled"):
            bidir["delete_mode"] = "semi_auto"
        bidir["delete_circuit_breaker"] = _as_int(
            bidir.get("delete_circuit_breaker", 15) or 15, 15, 1, 500
        )
        bidir["upload_batch_size"] = _as_int(bidir.get("upload_batch_size", 15) or 15, 15, 1, 100)
        return cfg

    def load_google_tokens(self) -> Dict[str, Any]:
        with self._lock:
            if not self.google_tokens_path.exists():
                return {}
            try:
                data = json.loads(self.google_tokens_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def save_google_tokens(self, tokens: Dict[str, Any]) -> None:
        with self._lock:
            self._atomic_write_json(self.google_tokens_path, tokens)

    def clear_google_tokens(self) -> None:
        with self._lock:
            if self.google_tokens_path.exists():
                self.google_tokens_path.unlink()

    def save_pkce_state(self, state_obj: Dict[str, Any]) -> None:
        with self._lock:
            self._atomic_write_json(self.pkce_state_path, state_obj)

    def load_pkce_state(self) -> Dict[str, Any]:
        with self._lock:
            if not self.pkce_state_path.exists():
                return {}
            try:
                data = json.loads(self.pkce_state_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def _atomic_write_json(self, path: Path, payload: Dict[str, Any]) -> None:
        tmp = path.with_suffix(f".{secrets.token_hex(4)}.tmp")
        encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp), str(path))
            self._fsync_dir(path.parent)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    @staticmethod
    def _fsync_dir(dir_path: Path) -> None:
        """Best-effort directory fsync so the rename itself survives a power cut (ext4/btrfs)."""
        try:
            dfd = os.open(str(dir_path), os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dfd)
        except OSError:
            pass
        finally:
            os.close(dfd)
