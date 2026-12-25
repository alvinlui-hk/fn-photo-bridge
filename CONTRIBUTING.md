# 版本演進與開發貢獻指南 (Versioning & Contributing Guide)

呢份指南專門幫你（同埋日後參與嘅貢獻者）**有系統、零混亂咁推進每個版本**（`v0.4.x` ➔ `v0.5.0` ➔ `v0.6.0` ➔ `v0.7.0` ➔ `v1.0.0`）。

---

## 一、分支與版本號策略 (Branching & SemVer)

本專案採用 **Semantic Versioning (`MAJOR.MINOR.PATCH`)** 配合簡潔嘅 **GitHub Flow**：

1. **`main` 主分支**：永遠保持「隨時可打包安裝、測試 100% 通過」嘅穩定狀態。
2. **大／中版本功能分支 (`feat/v0.5-...`)**：
   - 對照 [RUST_AND_UI_ROADMAP.md](./RUST_AND_UI_ROADMAP.md) 開發下一版時，先開分支：
     ```bash
     git checkout -b feat/v0.5-gallery-and-gateway
     ```
   - 開發完成並通過測試後，開 Pull Request（或本地 Merge）合併返 `main`，GitHub Actions `CI` 會自動跑晒全部檢查。
3. **日常 Bug 修正分支 (`fix/v0.4.1-...`)**：
   - 喺飛牛實機試用期間如果發現細 Bug，隨時由 `main` 開 `fix/v0.4.1-xxx` 修正，出小版本 `v0.4.1`，唔會同開發緊嘅大版本互相干擾。

---

## 二、每次發佈新版本嘅標準 4 步流程 (Release Checklist)

每當要發佈一個新版本（例如 `0.4.1` 或 `0.5.0`）：

### 第 1 步：同步更新 3 個版本記錄點
1. `fn-photo-bridge/manifest`：更新 `version = X.Y.Z` 同 `changelog = ...`
2. `fn-photo-bridge/app/server/photobridge/__init__.py`：更新 `__version__ = "X.Y.Z"`
3. `CHANGELOG.md`：新增 `## [X.Y.Z] - YYYY-MM-DD` 小節（GitHub Actions 發佈 Release 時會自動擷取呢一段做 Release Notes！）

> 💡 注意：如果 `tests/test_photobridge.py` 或 `tests/test_v040_ui_thumbs_and_index.py` 有顯式斷言版本號，記得一併更新。

### 第 2 步：一行指令跑晒全套發版前檢查
```bash
./scripts/verify_release.sh
```
呢隻腳本會自動幫你檢查晒：
- `manifest` 版本號同 Python `__version__` 係咪完全一致；
- 全套 Python 自動化測試（單元 + 模擬 CloudKit + HTTP 安全測試）；
- 全部 Shell 生命週期腳本 `bash -n` 語法；
- 全部前端 ES Modules `.js` 語法、零外部 CDN 及 HTML ↔ JS DOM ID 100% 對齊。

### 第 3 步：Commit 並合併入 `main`
```bash
git add -A
git commit -m "chore(release): bump version to vX.Y.Z"
git push origin main
```

### 第 4 步：打 Git Tag 觸發 GitHub 自動打包發佈 `.fpk`
```bash
git tag -a vX.Y.Z -m "Release vX.Y.Z"
git push origin vX.Y.Z
```
推送 `v*` Tag 之後，GitHub Actions（`.github/workflows/release.yml`）會自動喺雲端：
1. 重跑全套測試同驗證 Tag 名稱與 `manifest` 版本一致；
2. 自動下載飛牛官方 Linux 版 `fnpack` 打包出 `fn-photo-bridge.fpk` 同 `fn-photo-bridge-vX.Y.Z.fpk`；
3. 產生 `SHA256SUMS.txt` 校驗碼；
4. 自動擷取 `CHANGELOG.md` 內容，建立正式 **GitHub Release** 並掛載 `.fpk` 俾所有用家一鍵下載！

---

## 三、回滾與歷史比對 (Rollback & Diff)

- **隨時比對兩版改動**：`git diff v0.4.0..v0.5.0`
- **隨時重出任何舊版 `.fpk`**：`git checkout v0.4.0 && ./build_fpk.sh`
- **NAS 資料零遺失鐵律**：所有版本升級必須遵守「SQLite Schema 只加唔改、升級前自動快照備份 `photobridge.db` + `settings.json`」。

---

## 四、歡迎社群提交 Issue 與 Pull Request

- 提交 Bug 回報時，請附上首頁右下角 **「系統資源與架構診斷」** 卡片顯示嘅 **CPU 硬體架構 (`x86` / `arm`)**、**飛牛系統版本** 同埋錯誤日誌（切勿貼出真實 Apple ID Cookie、Google Client Secret 或 Token）。
- 提交 PR 前請先喺本地執行 `./scripts/verify_release.sh` 確保全部檢查通過。
