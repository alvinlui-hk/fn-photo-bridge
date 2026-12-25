#!/bin/bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
PKG_DIR="${ROOT_DIR}/fn-photo-bridge"
FNPACK_BIN="${FNPACK_BIN:-${ROOT_DIR}/tools/fnpack}"

if [ ! -x "${FNPACK_BIN}" ]; then
    if command -v fnpack >/dev/null 2>&1; then
        FNPACK_BIN="$(command -v fnpack)"
    else
        echo "找不到 ${FNPACK_BIN}，請先從 https://developer.fnnas.com/docs/cli/fnpack/ 下載對應系統嘅 fnpack 放入 tools/fnpack 或系統 PATH。" >&2
        exit 1
    fi
fi

# Clean macOS metadata and Python bytecode caches before packing
find "${PKG_DIR}" \( -name ".DS_Store" -o -name "__pycache__" -o -name "*.pyc" \) -exec rm -rf {} +

# Ensure lifecycle scripts and server entrypoint are executable
chmod +x "${PKG_DIR}"/cmd/* "${PKG_DIR}/app/server/main.py"

cd "${ROOT_DIR}"
rm -f "${ROOT_DIR}/fn-photo-bridge.fpk"
"${FNPACK_BIN}" build --directory "${PKG_DIR}" --nosign

echo "✅ 打包完成：${ROOT_DIR}/fn-photo-bridge.fpk"
ls -lh "${ROOT_DIR}/fn-photo-bridge.fpk"
