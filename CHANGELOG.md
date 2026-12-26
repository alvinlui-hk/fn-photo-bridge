# Changelog

All notable changes to **PhotoBridge for fnOS (`fn-photo-bridge`)** are documented in this file.
This project adheres to [Semantic Versioning](https://semver.org/lang/zh-TW/).

---

## [0.5.1] - 2026-12-26

### Security & Gateway Hardening
- **統一網關 Unix Socket (`app.sock`) 改為 Fail-Closed 預設拒絕並隔離非管理員敏感欄位**：
  - 當請求經 `app.sock` 進入但缺少飛牛網關 `X-Trim-Userid` / `X-Trim-Username` 標頭時，嚴格返回 `401 Unauthorized`（不再回退至無 PIN 開放模式）；
  - 非管理員飛牛帳號（`X-Trim-Isadmin != true`）讀取 `GET /api/overview` 與 `GET /api/icloud-queue` 時自動遮罩 `icloud_push_agent.agent_token` 與 `icloud.recent_logs`，並禁止非管理員呼叫會觸發落盤匯入之 `GET /api/google/picker/status`（返回 `403`）；
  - `GET /api/v1/agent/icloud/file/<asset_id>` 新增佇列狀態校驗，僅允許下載處於 `pending` / `claimed` 狀態之待推資產；
  - 加固 `/icloud-webui` 反向代理：精確路徑匹配、`302` 補齊尾斜線、轉發 `Cookie` / `Set-Cookie`、重寫 `http://127.0.0.1:8080` 絕對跳轉並防止破壞 `//` 協議相對網址，同時兼容局域網純 HTTP 飛牛網關表單提交。

### Fixed & Improved
- **修復內嵌 Apple ID 密碼／2FA 驗證卡自動彈出、`iCloud ➔ 飛牛` 實時流光進度與滑動開關即時生效**：
  - `ICloudPullManager.status()` 由 `live_auth` 即時合成 `download_progress`，`/api/status` 同步回傳 `auth_state`，令啟動守護進程或提交密碼後無需手動按 F5 即可自動彈出密碼／6 位數 2FA 卡片並驅動首頁拓撲流光；
  - iCloud 卡片新增「設定 Apple ID / 啟用託管」一鍵引導掣，且於 `icloudpd` 運行期間切換 `original + adjusted` 或「iOS 16+ 共享圖庫」開關時自動平滑重啟守護進程令新參數即時生效；
  - 修正 `icloud_cloudkit.py` 輕量資產索引查詢方向為 `"DESCENDING"`（最新相片優先），確保首 200 張最新相片秒速回填首頁縮圖。
- **修復目錄卸載／多目錄防誤刪熔斷覆寫及離線相簿縮圖回退**：
  - 當監聽目錄本身不存在／未掛載或無權限讀取時，立即觸發 `root_empty` 紅色熔斷警示卡並展示受影響相片縮圖（自動過濾 Live Photo 重複短片縮圖）；修復多監聽目錄下正常小量刪除覆寫清零另一目錄 `root_empty` 警報嘅問題；
  - 熔斷鎖定期間 `thumbs.py` 自動檢索 `Albums/` 尚存硬連結提供本地高清縮圖，並於背景雲端索引完成後動態更新熔斷樣本之 `icloud_master_id`。
- **修復首頁圓環統計卡 CSS、~900px 飛牛桌面視窗排版、待刪畫廊跨頁勾選與 Google 精靈彈窗連結**：
  - 對齊首頁 3 張 SVG 圓環卡 `.ring-pct` / `.ring-copy` / `.kpi-main` 置中樣式、補齊首頁膠卷與待刪畫廊載入骨架屏流光（Skeleton Shimmer），並優化 `900px` 飛牛 `iframe` 視窗下之橫向三方拓撲與頂欄版本號顯示；
  - 修復待刪畫廊載入第 2+ 頁後背景輪詢／單項操作重置分頁並清空跨頁勾選嘅問題、加入篩選切換序號防競態、優先以 `mtime_ns` 顯示相片拍攝時間、補齊單張「忽略」二次確認，並修正 Lightbox 內取消刪除確認時提前關閉預覽窗嘅問題；
  - 修正 Google OAuth 3 步精靈第 2 步點擊產生授權連結後過早隱藏防攔截手動連結嘅問題，並為統一網關非管理員訪客自動啟用全站唯讀鎖定介面。
- **100% 對齊 `v0.5.1+` 凍結規格與黑盒契約測試（為 `v0.6.0` Rust 引擎鋪平道路）**：
  - 修復 `POST /api/v1/agent/icloud/ack` 漏傳 `icloud_master_identifier` 參數及非 ASCII 數字查詢參數異常；將 [docs/API_AND_DB_SPEC_V05.md](./docs/API_AND_DB_SPEC_V05.md) 與實作及 [tests/test_v050_api_contract.py](./tests/test_v050_api_contract.py) 逐欄位 1:1 對齊，並補齊卸載徹底清理（含 `cloudkit_cookie_cache` 與 `backups/`）。

---

## [0.5.0] - 2026-12-26

### Added
- **待刪審批相片畫廊 (`gallery.js`) 與懸浮毛玻璃批次操作欄**：
  - 支援縮圖網格（Grid）與明細列表（List）視圖一鍵切換並自動記憶偏好，每張相片直觀顯示 `LIVE` 標章、修改時間、檔案大小與原資料夾標籤；
  - 高清 Lightbox 大圖預覽新增**手機觸控左右滑動翻頁**（配合鍵盤 `←` / `→` 方向鍵）及預覽窗內直接執行單張「↩️ 救回飛牛」或「🗑️ 刪 iCloud」；
  - 多選相片後底部自動浮出毛玻璃批次操作欄，支援**批次救回飛牛**、**批次確認刪 iCloud（移入最近刪除保留 30 日）**與**批次忽略記錄**（均附二次確認保護）；
  - **防誤刪熔斷視覺化警示卡**：觸發 15 張大量刪除熔斷或硬碟未掛載保護時，紅色警示卡直接附帶受影響相片縮圖預覽，核對更直觀；
  - 大量待審項目採用 `IntersectionObserver` 分頁懶加載（每頁 48 張），保持十萬級相庫流暢滾動。
- **全站無長表單化 (Formless Bento UI) 與右側滑出設定抽屜 (`drawers.js`)**：
  - **iCloud 雙向中樞頁**：重構為 Apple ID 守護狀態大卡（含內嵌密碼／6 位數 2FA 驗證卡與實時下載進度條）、6 項即按即存 iOS 滑動開關（`original + adjusted` 雙版本、iOS 16+ 共享圖庫、個人 Album 硬連結、新相自動回推、改相新舊並存、刪相半自動審批）及傳統共享相簿卡片牆；
  - **Google Photos 頁**：重構為帳號授權與備份進度狀態卡 + 大尺寸官方 Picker 揀相匯入英雄卡；OAuth 憑證設定收納為 **「3 步設定精靈」滑出抽屜**（含一鍵複製 Redirect URI）；
  - **系統設定滑出抽屜**：將目錄授權晶片、全局同步排程、18680 端口 PIN 碼、iCloud 高級參數、Phase 2 外部 Agent Token 及 `icloudpd` 日誌整合進右側分段滑出抽屜，徹底移除舊版長表單。
- **飛牛 fnOS 統一網關 (`app.sock`) 雙監聽整合**：
  - 後端同時監聽 Unix Domain Socket (`${TRIM_APPDEST}/app.sock`, 前綴 `/app/fn-photo-bridge`) 與 `18680` 獨立 TCP 端口後備；
  - 飛牛桌面圖示改以原生 `iframe` 經統一網關直接開啟，自動複用飛牛系統登入態（免重複輸入 PIN，支援飛牛 HTTPS 外網域名安全訪問），頂部與設定抽屜自動顯示當前飛牛登入身份。
- **新增批次忽略接口與佇列篩選強化**：
  - 新增 `POST /api/icloud/deletions/dismiss`（支援單張 `del_id` 或批次 `del_ids`）；
  - `GET /api/icloud-queue` 新增 `del_status=actionable`（一次過拉取 `pending_approval + failed` 待處理項目，並於頂部返回各狀態統計 `delete_counts`）；
  - `POST /api/icloud/discover-libraries` 升級為優先透過已就緒之 CloudKit Session 直連 `zones/list` 秒速偵測 `PrimarySync` 與 `SharedSync` 共享圖庫（零子進程冷啟動開銷）。

### Security & Frozen Contract
- **嚴格網關與端口雙軌鑑權隔離**：統一網關入口對所有狀態變更操作（`POST /api/*` 及 `/icloud-webui*`）強制要求 `X-Trim-Isadmin: true`（非管理員返回 `403 Forbidden`）；獨立 `18680` TCP 端口絕不信任任何偽造之 `X-Trim-*` Header，繼續執行 PIN / HMAC Cookie 與暴力破解鎖定保護。
- **API 與 SQLite 規格正式凍結 (`docs/API_AND_DB_SPEC_V05.md` + `tests/test_v050_api_contract.py`)**：建立零內部 `photobridge.*` import 之純黑盒進程級契約測試套件（涵蓋雙通道 HTTP/Unix Socket 鑑權、模擬 Apple CloudKit / 共享相簿 / Google OAuth + Picker 伺服器及全部 17 項安全不變量），作為後續 `v0.6.0`–`v1.0.0` Rust 引擎 100% 兼容驗收基準。

---

## [0.4.1] - 2026-12-26

### Fixed & Improved
- **禁止舊版 `ffmpeg` 處理分塊 (grid) `.HEIC` 相片並自動修復舊快取**：針對飛牛 `fnOS 1.2.x` (Debian 12) 預載 `ffmpeg 5.x` 解碼 iPhone 分塊 HEIC 只會抽出單一 `512×512` 區塊嘅問題，嚴格限制 `ffmpeg` 僅用於影片抽幀（`.mov` / `.mp4` 等），`vipsthumbnail` 補齊 `--rotate` 自動正向參數，並將縮圖快取升級為 `v2_` 前綴（啟動時自動清理舊無前綴快取）。
- **iCloud 雲端資產索引改為「最新相片優先 (`DESCENDING`)」+ 全庫游標極速回填**：
  - 首批 200 張最新相片落庫即觸發增量回填，首頁最新相片縮圖 2 秒內即可配對雲端 ID；
  - 移除 `backfill_unlinked_assets_from_icloud_index` 原有 `LIMIT 5000` 上限，改為單一 SQLite 讀取連線 + `id` 游標分頁掃描全庫，並修復 `media_assets` 無新增更新時漏回填 `icloud_delete_queue` 嘅問題；
  - 分頁索引期間自動限制 `masters_by_name` 記憶體字典大小，壓低數萬張大相庫索引期間之 Python RAM 峰值。
- **首頁相片膠卷 Live Photo 去重 & 背景索引實時無縫刷新**：
  - `recent_assets` 自動過濾 `live_role = 'live_video'` 伴隨短片，每組 Live Photo 合併顯示為單張 `LIVE` 卡片（獨立長影片照常顯示時長）；
  - 背景索引進行期間每 3 秒實時更新診斷卡已索引張數，索引完成（及首批最新相片就緒）時自動刷新首頁膠卷並透過 `&ck=1` 即時將向量佔位卡升級為 Apple 官方 JPEG 真縮圖，無需手動按 F5。
- **補齊 `/api/status` 實時傳輸速率與進度 & 診斷卡 RAM 精確對齊**：
  - `runtime` 新增 `phase_done`、`phase_total`、`bytes_processed`、`rate_mbps` (`MB/s`) 與 `items_per_sec`，並顯示於三方動態拓撲管道膠囊；
  - Linux 下優先讀取 `/proc/<pid>/smaps_rollup` 之 `Pss`（避免 PyInstaller 父子進程重複計算共用頁），並修正總記憶體 MB 顯示之 `0.01 MB` 四捨五入視覺誤差。

---

## [0.4.0] - 2026-12-26

### Added
- **預設淺色 Bento 毛玻璃設計系統 (Nordic Daylight Bento UI)**：
  - 全新響應式左側毛玻璃導航欄（窄視窗 `<= 920px` 自動切換為底部懸浮 Dock，適配飛牛桌面視窗與手機瀏覽器）；
  - 頂部同步狀態膠囊、右上角 ☀️/🌙 深淺色外觀切換、iOS 式滑動開關、`tabular-nums` 等寬數字與右上角堆疊通知；
  - 原生 ES Modules 架構（零外部 CDN、全站相對路徑，為 `v0.5.0` 飛牛統一網關鋪路）。
- **總覽頁視覺化儀表板**：
  - **三方雲端實時同步拓撲圖**（iCloud ⇄ 飛牛 NAS ⇄ Google Photos 動態流光管道與階段提示）；
  - **雙色 SVG 圓環統計卡**（Google 備份覆蓋率、Live Photo 配對過濾、iCloud 雙向佇列與待刪健康度）；
  - **最新入庫相片／影片縮圖膠卷 + 高清 Lightbox 大圖預覽**（支援鍵盤方向鍵翻頁，待刪審批表格同步加入微縮圖核對）；
  - **系統資源與硬體架構診斷卡**（實測 CPU 架構 `x86`/`arm`、飛牛與 Python 版本、PhotoBridge 與 `icloudpd` 實際 RAM、縮圖快取與自動備份狀態）。
- **四級跨瀏覽器縮圖服務 (`/api/media/thumb`)**：
  - Tier 1 批次 CloudKit `records/lookup` 提取 Apple 官方 JPEG 縮圖（支援 Windows / Android 直睇 `.HEIC` 與本地已刪除待審批相片，並支援 iOS 16+ 共享圖庫 `SharedSync`）；
  - Tier 2 純 Python 零依賴提取 JPEG EXIF 內嵌縮圖及本機工具轉碼（限併發 2 個保護 NAS CPU）；
  - Tier 3 瀏覽器原生圖片格式直出；Tier 4 精美向量佔位卡（永不裂圖）；
  - 內置 `var/thumb_cache/` 500 MB 自動 LRU 快取清理與 `ETag` / `304 Not Modified` 快取。
- **背景輕量 iCloud 雲端資產索引表 (`icloud_asset_index`)**：
  - 每日背景更新輕量元數據索引（零原檔下載網址簽發），自動回填本地相片與待刪清單之 `cpl_master_id`（支援中文檔名、`NAME-<size>` 防撞名、`-adjusted` 與跨年份同名相片時間戳消歧義）。
- **輕量狀態接口 (`/api/status`) 與診斷接口 (`/api/diagnostics`)**：
  - 前端改為同步中每 3 秒、待機每 15 秒輕量輪詢，大幅降低 NAS 無謂 I/O。
- **升級前自動快照備份**：
  - `cmd/upgrade_callback` 升級前自動使用 SQLite Online Backup 備份 `photobridge.db` 與 `settings.json`（保留最近 3 份）。

### Security & Fixes
- 將管理員 PIN `HttpOnly; SameSite=Strict` Cookie 鑑權安全擴展至 `/api/media/thumb`（只接受數字 `asset_id` / `del_id`），解決啟用 PIN 後 `<img>` 縮圖無法載入問題，並修正修改現有 PIN 時之請求次序。
- 背景 iCloud 資產索引新增失敗冷卻保護（120 秒退避），避免網絡離線時重複請求 CloudKit。

---

## [0.3.2] - 2026-12-25

### Added
- **十萬級大相庫極速引擎**：個人 Album 分類改用純 CloudKit 輕量元數據直連，比子進程模式快 100 倍；支援跨月份同名相片自動防撞名與過期硬連結清理。
- **目錄級 SQLite 批次事務與記憶體預載快取**：無變動檔案巡檢零多餘磁碟寫入。
- **跨資料夾搬相保護、子目錄權限異常保護與秒速離線救回**：若相簿硬連結仍存在於本機，誤刪救回可直接本地秒速還原免下載。
- **守護進程自動恢復與防鎖號指數退避**：插件升級或飛牛重啟後自動恢復 `icloudpd`，並清理舊版殘留進程。

### Security
- 新增 JSON `Content-Type` + `Sec-Fetch-Site` / `Origin` 跨站請求偽造（CSRF）防護及管理員 PIN 暴力破解鎖定保護。

---

## [0.3.0] - 2026-12-25

### Added
- **純飛牛 ⇄ iCloud Photos 免開 Mac 雙向同步**：直接複用 `icloudpd` 2FA Cookie 直連 CloudKit 與 4 步上傳接口（大影片串流直傳）。
- **飛牛改相「新舊並存」回推 iCloud**：保留雲端原圖並同步上傳修改後新版本，附歷史 `SHA-256` 防迴圈帳本。
- **飛牛刪相「半自動審批清單」**：確認後移入 iCloud「最近刪除」（保留 30 日）、支援一鍵救回原檔、伴隨 Live 短片同步隔離、防殭屍重拉及 15 張防誤刪熔斷保護。

---

## [0.2.0] - 2026-12-25

### Added
- `original + adjusted` 原檔＋修圖雙版本下載開關。
- 傳統公開連結型「iCloud 共享相簿 (Shared Albums)」免密碼每小時自動追蹤下載（支援 HTTP 330 分區跳轉）。
- iOS 16+「iCloud 共享圖庫 (`SharedSync`)」一鍵偵測與同步。
- 個人 Album Linux 硬連結自動分類資料夾（零額外硬碟空間佔用）。
- 網頁內嵌 Apple ID 密碼與 6 位數 2FA 驗證碼即時提交卡片。

---

## [0.1.0] - 2026-12-24

### Added
- 初版飛牛 fnOS 原生插件 `.fpk` 架構：SQLite WAL 媒體對帳庫、QuickTime `.MOV` 時長與 `ContentIdentifier` 解析、Live Photo 智能配對過濾、Google Photos `appendonly` 備份與官方 Picker API 揀相匯入、託管 `icloudpd` 虛擬環境安裝器及 Phase 2 外部 Agent REST 接口。
