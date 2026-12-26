#!/usr/bin/env python3
"""CLI & Daemon Entrypoint for fn-photo-bridge native fnOS plugin."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path

# Ensure server directory is on sys.path
SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from photobridge.config import ConfigManager
from photobridge.db import LedgerDB
from photobridge.diagnostics import create_state_backup
from photobridge.engine import SyncEngine
from photobridge.gphotos import GooglePhotosClient
from photobridge.icloud import ICloudPullManager, kill_orphan_icloudpd_processes
from photobridge.server import PhotoBridgeHTTPServer, create_unix_gateway_server


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="PhotoBridge fnOS Native Plugin Server")
    p.add_argument("--host", default="0.0.0.0", help="Bind host")
    p.add_argument("--port", type=int, default=18680, help="Bind port")
    p.add_argument(
        "--unix-socket",
        default=os.environ.get("PB_UNIX_SOCKET", ""),
        help="Optional Unix domain socket path for fnOS Unified Gateway (e.g. ${TRIM_APPDEST}/app.sock)",
    )
    p.add_argument(
        "--gateway-prefix",
        default=os.environ.get("PB_GATEWAY_PREFIX", "/app/fn-photo-bridge"),
        help="fnOS Unified Gateway route prefix (default: /app/fn-photo-bridge)",
    )
    p.add_argument("--etc", required=True, help="TRIM_PKGETC config directory")
    p.add_argument("--var", required=True, help="TRIM_PKGVAR persistent runtime directory")
    p.add_argument("--tmp", required=True, help="TRIM_PKGTMP temp directory")
    p.add_argument("--www", required=True, help="Static frontend directory")
    p.add_argument(
        "--init-only",
        action="store_true",
        help="Initialize config, apply wizard env, create SQLite schema, and exit",
    )
    p.add_argument(
        "--apply-wizard-env",
        action="store_true",
        help="Apply fnOS wizard_* environment variables to settings.json and exit",
    )
    p.add_argument(
        "--pre-upgrade-backup",
        action="store_true",
        help="Snapshot existing photobridge.db and settings.json before schema migration",
    )
    return p.parse_args()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = parse_args()

    if args.pre_upgrade_backup:
        snap = create_state_backup(Path(args.etc), Path(args.var), keep=3, label="upgrade")
        if snap:
            logging.info("Created pre-upgrade backup snapshot: %s", snap["name"])

    cfg_mgr = ConfigManager(
        etc_dir=Path(args.etc),
        var_dir=Path(args.var),
        tmp_dir=Path(args.tmp),
    )
    cfg_mgr.load()
    cfg_mgr.apply_wizard_env()

    db = LedgerDB(Path(args.var) / "photobridge.db")

    if args.init_only or args.apply_wizard_env:
        # Sweep any orphaned icloudpd worker from an earlier package version during upgrade/reconfig
        kill_orphan_icloudpd_processes(
            Path(args.var) / "icloud_cookies",
            Path(args.var) / "venv",
            Path(args.var) / "icloudpd.pid",
        )
        logging.info("PhotoBridge initialized config & SQLite ledger successfully.")
        return 0

    gphotos = GooglePhotosClient(cfg_mgr)
    icloud = ICloudPullManager(cfg_mgr)
    engine = SyncEngine(cfg_mgr, db, gphotos, icloud)

    httpd = PhotoBridgeHTTPServer(
        server_address=(args.host, args.port),
        www_dir=Path(args.www),
        config_mgr=cfg_mgr,
        db=db,
        gphotos=gphotos,
        icloud=icloud,
        engine=engine,
        gateway_prefix=args.gateway_prefix,
    )
    unix_httpd = None
    sock_raw = (args.unix_socket or "").strip()
    if sock_raw:
        try:
            unix_httpd = create_unix_gateway_server(Path(sock_raw), shared_from=httpd)
        except OSError as exc:
            logging.warning(
                "Failed to bind fnOS gateway Unix socket %s (%s); fallback TCP port %d remains active.",
                sock_raw,
                exc,
                args.port,
            )

    def _shutdown(signum: int, _frame: object) -> None:
        logging.info("Received signal %s, shutting down PhotoBridge...", signum)
        engine.stop_background_scheduler()
        # shutdown() must run in a separate thread to avoid deadlocking serve_forever()
        if unix_httpd is not None:
            threading.Thread(target=unix_httpd.shutdown, daemon=True).start()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    engine.start_background_scheduler()
    if unix_httpd is not None:
        threading.Thread(
            target=unix_httpd.serve_forever,
            name="photobridge-gateway-unix",
            daemon=True,
        ).start()
        logging.info(
            "PhotoBridge fnOS Unified Gateway listening on unix:%s (prefix=%s)",
            sock_raw,
            httpd.gateway_prefix,
        )
    logging.info("PhotoBridge listening on http://%s:%d", args.host, args.port)
    try:
        httpd.serve_forever()
    finally:
        engine.stop_background_scheduler()
        if unix_httpd is not None:
            unix_httpd.server_close()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
