# 相片三方同步中樞 · PhotoBridge for fnOS (`fn-photo-bridge`)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](./LICENSE)
[![Version](https://img.shields.io/badge/version-0.5.1-0071E3.svg)](./CHANGELOG.md)
[![Platform](https://img.shields.io/badge/fnOS-%E2%89%A5%201.2.0%20(x86%20%2F%20ARM)-4F46E5.svg)](./fn-photo-bridge/manifest)

> **飛牛相冊 (fnOS Photos) × Apple iCloud Photos × Google Photos** 原生雙向對帳與視覺化同步插件（免開 Mac・直連 CloudKit・多重防誤刪保護）。
>
> **Native Tri-Cloud Photo Sync Hub for fnOS NAS** — bridging **fnOS Photos**, **Apple iCloud Photos**, and **Google Photos** with 24/7 standalone CloudKit bidirectional sync, Live Photo deduplication, and multi-layered deletion safeguards.

[繁體中文](#-功能亮點-highlights) · [English](#-english-overview) · [廣東話零基礎一步步教學](./PHOTO_BRIDGE_README.md) · [五階段 Rust 轉型路線圖](./RUST_AND_UI_ROADMAP.md) · [下載最新 `.fpk` 安裝包](../../releases/latest)

---

## ✨ 功能亮點 (Highlights)

```
┌────────────────────┐      2FA Session / CloudKit 直連       ┌──────────────────────┐      appendonly 防洗版備份      ┌────────────────────┐
│                    │  ─── 原檔+執相拉取 / 共享圖庫 / 相簿 ──▶ │                      │  ─── 自動過濾 Live 2秒短片 ───▶ │                    │
│   iCloud Photos    │                                        │   飛牛相冊 (fnOS)     │                                │   Google Photos    │
│                    │  ◀── 新相直推 / 改相並存 / 審批軟刪 ─── │   SQLite WAL 對帳中樞 │  ◀── 官方 Picker 揀相拉回 ──── │                    │
└────────────────────┘                                        └──────────────────────┘                                └────────────────────┘
```

### 1. 次世代預設淺色 Bento 視覺介面 & 飛牛統一網關整合（`v0.5.0` UI 全面完工）
- **飛牛桌面統一網關 (`app.sock`) 原生免 PIN 直開**：由飛牛桌面圖示以 `iframe` 原生視窗開啟，直接複用飛牛系統登入保護與 `X-Trim-Isadmin` 管理員權限校驗（支援飛牛 HTTPS 遠端訪問），同時保留 `:18680` 獨立端口作局域網後備。
- **無長表單化 (Formless Bento UI) + 右側滑出設定抽屜**：iCloud 即按即存滑動開關大卡、共享相簿卡片牆、Google OAuth「3 步設定精靈」抽屜，以及收納目錄／安全／高級參數／日誌嘅右側滑出抽屜。
- **三方雲端動態流光拓撲圖 & 雙色圓環統計卡**：實時顯示三方連線健康度、同步階段與流動管道動畫（智能輕量輪詢：同步中 3 秒、待機 15 秒）。
- **待刪審批相片畫廊 + 四級跨瀏覽器縮圖引擎**：網格／列表雙視圖、高清 Lightbox（支援鍵盤方向鍵及手機左右掃翻頁）、底部毛玻璃多選批次救回／刪除操作欄與防誤刪熔斷受影響相片縮圖預覽；**Windows / Android / Mac 均可直接預覽 `.HEIC` / `.MOV` 與本地已刪待審相片縮圖**。
- **實時資源與硬體架構診斷卡**：即時監測 CPU 架構（`x86` / `arm`）、系統版本及 PhotoBridge / `icloudpd` 實測 RAM 佔用。

### 2. 純飛牛 ⇄ iCloud Photos 雙向同步（免開 Mac・零額外驗證碼）
- **單次 2FA 登入共用 Session**：內置託管 `icloudpd`（支援網頁內嵌直接輸入 Apple ID 密碼與 6 位數 2FA 驗證碼），CloudKit 雙向引擎自動共用同一組 Cookie，無需二次登入。
- **飛牛新相 & Google Picker 匯入 ➔ 自動直推 iCloud**：大影片採用磁碟串流直傳，記憶體佔用恆定。
- **飛牛修圖／旋轉 ➔「新舊並存」同步上 iCloud**：偵測 `SHA-256` 變更後自動上傳修改版至 iCloud 與 Google Photos，同時保留雲端舊原圖不覆蓋，並具備歷史指紋防迴圈記憶。
- **飛牛刪相 ➔ 半自動審批 + 30 日雙重保險**：
  - 飛牛刪除相片後先進入「待刪審批清單」（附微縮圖核對、自動攔截 `icloudpd` 殭屍重拉、一併清理伴隨 Live 短片與相簿硬連結）；
  - 人工確認後才透過 CloudKit `isDeleted=1` 移入 iPhone **「最近刪除」保留 30 日**；
  - 萬一誤刪可 **一鍵救回原檔落飛牛**（如本地仍有相簿硬連結更可零流量秒速離線還原）；
  - 內置 **15 張防誤刪熔斷、跨資料夾搬相保護、硬碟未掛載保護、子目錄權限異常保護**。

### 3. 完整 Apple 生態相簿支援
- **`original + adjusted` 雙版本下載**：同時保留未修原檔與 iPhone 調色／人像景深成品相。
- **個人 Album 零空間硬連結分類**：純 CloudKit 元數據直連極速建立 `Albums/相簿名/` Linux 硬連結（Hardlink），飛牛相冊可直接按相簿瀏覽且**不佔雙倍空間**。
- **iOS 16+ iCloud 共享圖庫 (`SharedSync`)** 與 **傳統公開連結共享相簿 (Shared Albums 免密碼自動追新)**。

### 4. Google Photos 安全雙向橋接
- **防洗版自動備份**：採用 `appendonly` 最小權限，自動識別 Live Photo 配對並過濾 2–3 秒伴隨 `.MOV` 短片，避免洗版 Google Photos 時間軸（長影片如常完整備份）。
- **官方 Picker API 揀相拉回**：在網頁打開 Google Photos Picker 揀選手機舊相，自動下載原檔回飛牛並同步直推上 iCloud。

---

## 🚀 快速安裝與升級 (Quick Installation)

1. 在飛牛 fnOS 桌面打開 **「應用中心」**，確認已安裝官方 **`Python 3.12`** 運行環境。
2. 前往本專案 [**GitHub Releases**](../../releases/latest) 下載最新嘅 **`fn-photo-bridge.fpk`**。
3. 在飛牛「應用中心」右上角點擊 **「手動安裝」**，上傳 `fn-photo-bridge.fpk`（舊版用戶直接覆蓋安裝即可，升級前會自動備份 `photobridge.db` 與 `settings.json`，所有設定及登入狀態 100% 保留）。
4. 直接喺飛牛桌面點擊 **「相片三方同步中樞」** 圖示即可免 PIN 安全打開（或於局域網瀏覽器打開後備端口 `http://<你的飛牛IP>:18680`）。

👉 **詳細圖文步驟教學（含飛牛相冊目錄授權設定）**：請參閱 [PHOTO_BRIDGE_README.md](./PHOTO_BRIDGE_README.md)。

---

## 🗺️ 五階段版本演進路線圖 (Roadmap to Pure Rust `v1.0.0`)

本專案採用嚴格嘅分階段演進策略，詳見 [RUST_AND_UI_ROADMAP.md](./RUST_AND_UI_ROADMAP.md)：

| 版本 | 狀態 | 核心里程碑 |
|---|---|---|
| **`v0.4.1`** | ✅ **已發佈** | 預設淺色 Bento 毛玻璃 UI、三方動態拓撲（含實時速率）、四級縮圖快取服務（防分塊 HEIC 污染）、倒序優先輕量 iCloud 資產索引表、實時資源診斷與升級自動備份 |
| **`v0.5.1`** | ✅ **已發佈** | 待刪審批相片畫廊（跨頁多選批次操作欄 + 卸載／熔斷縮圖預覽）、右側滑出設定抽屜與 Google 3 步精靈、飛牛統一網關 Unix Socket Fail-Closed 安全整合、黑盒 HTTP API 與 DB 規格 1:1 凍結 ([`docs/API_AND_DB_SPEC_V05.md`](./docs/API_AND_DB_SPEC_V05.md)) |
| **`v0.6.0`** | 🔜 下一版 | Rust 核心引擎 (`axum` + `rusqlite`) + `inotify` 安全聚合即時監聽 + Google Photos / 共享相簿 Rust 化（雙出 `x86` / `arm` 包，保留一鍵切換 Python 後備） |
| **`v0.7.0`** | 📋 規劃中 | CloudKit 雙向引擎全 Rust 化，移除全部自研 Python 代碼 |
| **`v1.0.0`** | 📋 規劃中 | 原生 Rust Apple SRP-6a 登入 + 原生拉相器（經影子對照模式 ≥ 99.5% 吻合驗證），徹底免除 Python 依賴 |

---

## 🌐 English Overview

**PhotoBridge (`fn-photo-bridge`)** is an open-source native plugin (`.fpk`) for **fnOS NAS** that acts as a smart, loop-free 3-way synchronization ledger across **fnOS Photos**, **Apple iCloud Photos**, and **Google Photos**.

### Key Capabilities
- **Formless Nordic Daylight Bento Console & fnOS Unified Gateway (`v0.5.0`)**: Native fnOS desktop `iframe` integration over Unix Domain Socket (`app.sock` with `X-Trim-Isadmin` enforcement, plus `:18680` fallback), Pending Deletion Photo Gallery with floating batch action bar & touch-swipe Lightbox, slide-over settings drawers, and live RAM/CPU diagnostics.
- **4-Tier Cross-Browser Thumbnail Engine**: Renders `.HEIC`, `.MOV`, and even locally-deleted photos waiting for approval across Windows/Android/macOS browsers via batched CloudKit `records/lookup` thumbnails + zero-dependency EXIF extraction + 500 MB LRU disk cache.
- **Standalone 24/7 Bidirectional iCloud Sync (No Mac Required)**:
  - Reuses `icloudpd`'s 2FA session cookie for zero-prompt CloudKit access;
  - Streams new fnOS photos/videos and Google Picker imports directly to iCloud Photos;
  - Syncs edited local photos to iCloud in **non-destructive coexist mode**;
  - Stages local deletions into a **semi-automatic approval queue** (moving approved items to iCloud *Recently Deleted* for 30 days, with 1-click restore and a 15-photo circuit breaker against unmounted drives).
- **Live Photo & Album Intelligence**: Zero-extra-space Linux hardlinks for personal iCloud Albums, iOS 16+ Shared Library support, password-less Shared Album tracking, and automatic Live Photo short-clip filtering before uploading to Google Photos (`appendonly`).

### Quick Start
1. Install **Python 3.12** from the fnOS App Center.
2. Download `fn-photo-bridge.fpk` from [**Releases**](../../releases/latest) and upload it via **App Center → Manual Install**.
3. Launch **PhotoBridge** directly from the fnOS Desktop (via Unified Gateway) or open `http://<NAS-IP>:18680` to configure folders, iCloud 2FA login, and optional Google Photos OAuth.

---

## 🛠️ 本地開發與測試 (Development & Verification)

```bash
# 1. 執行全套自動化檢查（單元/整合測試 + Shell/JS 語法 + DOM ID 對齊 + 版本號校驗）
./scripts/verify_release.sh

# 2. 本地打包 .fpk（需先將官方 fnpack 放入 ./tools/fnpack 或系統 PATH）
./build_fpk.sh
```

想了解分支管理與發佈新版本流程，請參閱 [CONTRIBUTING.md](./CONTRIBUTING.md)。

---

## ⚠️ 免責聲明與安全提示 (Disclaimer & Security)

- 本專案為社群獨立開發之開源工具，與飛牛 (fnOS)、Apple Inc. 及 Google LLC 無任何官方關聯。
- 所有 Apple Cookie、Google OAuth Token 及管理員 PIN 均**只儲存在你個人 NAS 本機**（`TRIM_PKGVAR` / `TRIM_PKGETC`），絕不經過任何第三方伺服器。
- `18680` 管理端口建議僅在家庭局域網（或經 Tailscale / WireGuard / 飛牛內網穿透認證）內使用，並建議於設定頁啟用管理員 PIN 碼；切勿將未設密碼保護之端口直接裸露公網。
- 進行大規模相庫同步前，請務必確保重要相片已有獨立備份。

## 📄 開源授權 (License)

本專案採用 [**GNU General Public License v3.0 (GPL-3.0)**](./LICENSE) 授權發佈。
