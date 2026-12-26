/* PhotoBridge v0.5.0 Main Frontend Coordinator (Native ES Modules, Zero Build Step, Formless Bento UI) */

import { api, setAdminPin, toRelativeUrl } from "./api.js";
import {
  renderDashboardOverview,
  renderDiagnosticsCard,
  renderRuntimeHeaderAndTopology,
} from "./dashboard.js";
import {
  hydrateDrawers,
  initDrawers,
  isAnyDrawerOpen,
  openGoogleWizardDrawer,
  openSettingsDrawer,
} from "./drawers.js";
import { initDeletionGallery, refreshQueue, setGalleryReadOnly } from "./gallery.js";
import {
  $,
  esc,
  fmtShortTime,
  initLightbox,
  initTheme,
  onClick,
  showToast,
} from "./utils.js";

const FAST_POLL_MS = 3000;
const IDLE_POLL_MS = 15000;
const PICKER_MAX_POLL_MS = 30 * 60 * 1000;

const PAGE_TITLES = {
  dashboard: ["總覽與三方動態", "飛牛相冊 × iCloud Photos × Google Photos 視覺化增量對帳中樞"],
  phase2: ["待刪審批畫廊 & 雙向佇列", "縮圖網格審批（保留 30 日）・懸浮批次救回／刪除・防誤刪熔斷縮圖預覽"],
  folders: ["iCloud Photos 雙向中樞", "Apple ID 守護狀態・即按即存滑動開關・傳統共享相簿卡片牆"],
  google: ["Google Photos 備份 & Picker", "自動 appendonly 防洗版備份・大尺寸官方 Picker 手揀舊相拉回飛牛並直推 iCloud"],
};

let drawersHydrated = false;
let overviewInFlight = false;
let statusInFlight = false;
let pollTimer = null;
let activePickerTimer = null;
let lastKnownSyncEpoch = null;
let lastKnownPendingDel = null;
let lastKnownICloudAuthState = "";
let wasIndexingICloud = false;
let earlyIndexFilmstripReloaded = false;
let currentSettings = {};
let currentGoogleStatus = {};

function applyReadOnlyViewerMode(authCtx = {}) {
  const readOnly = Boolean(authCtx.via_gateway && authCtx.is_admin === false);
  document.body.classList.toggle("is-readonly-viewer", readOnly);
  setGalleryReadOnly(readOnly);
  const mutatingIds = [
    "btn-sync-now",
    "btn-retry-failed",
    "btn-gp-retry-failed",
    "btn-del-toggle-select-all",
    "btn-del-approve-all",
    "btn-cb-override",
    "btn-ic-push-now",
    "btn-ic-retry-push",
    "btn-ic-setup-apple-id",
    "btn-start-ic-daemon",
    "btn-stop-ic-daemon",
    "btn-ic-resume-now",
    "btn-ic-submit-pwd",
    "btn-ic-submit-mfa",
    "btn-discover-libs",
    "btn-sync-albums-now",
    "btn-sa-toggle-add",
    "btn-sa-add",
    "btn-sa-sync-all",
    "btn-gp-disconnect",
    "btn-start-picker",
    "btn-open-gp-wizard",
    "btn-save-folders",
    "btn-clear-pin",
    "btn-save-ic-cfg",
    "btn-install-icloudpd",
    "btn-rotate-token",
    "ic-sw-adjusted",
    "ic-sw-shared-lib",
    "ic-sw-albums",
    "ic-sw-auto-upload",
    "ic-sw-mod-coexist",
    "ic-sw-semi-delete",
    "gp-auto-upload",
  ];
  for (const id of mutatingIds) {
    const el = $(id);
    if (!el) continue;
    el.disabled = readOnly;
    el.classList.toggle("readonly-lock", readOnly);
    if (readOnly) {
      el.setAttribute("title", "唯讀模式：此操作需要飛牛系統管理員權限");
    }
  }
  const webuiLink = $("link-ic-webui");
  if (webuiLink && readOnly) {
    webuiLink.classList.add("hidden");
  }
}

function switchTab(tabName) {
  document.querySelectorAll(".tab").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-tab") === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  const titles = PAGE_TITLES[tabName];
  if (titles) {
    $("page-heading").textContent = titles[0];
    $("page-subheading").textContent = titles[1];
  }
  if (tabName === "phase2") refreshQueue();
  if (tabName === "dashboard") refreshDiagnostics();
}

async function refreshDiagnostics() {
  try {
    const diag = await api("api/diagnostics");
    renderDiagnosticsCard(diag);
  } catch (err) {
    console.warn("Diagnostics refresh error:", err.message);
  }
}

export async function refreshOverview(forceHydrate = false) {
  if (overviewInFlight) return;
  overviewInFlight = true;
  try {
    const data = await api("api/overview");
    $("app-version").textContent = `v${data.version}`;
    const topVer = $("topbar-ver-pill");
    if (topVer) topVer.textContent = `v${data.version}`;

    const rt = data.runtime || {};
    const st = data.stats || {};
    const ic = data.icloud || {};
    const gp = data.google || {};
    const authCtx = data.auth_context || {};
    const cfg = data.settings || {};
    currentSettings = cfg;
    currentGoogleStatus = gp;

    const icDel = st.icloud_delete_counts || {};
    const icQ = st.icloud_queue_counts || {};
    const gpCounts = st.gphotos_counts || {};
    const pendingDel = Number(icDel.pending_approval || 0) + Number(icDel.failed || 0);

    lastKnownSyncEpoch = rt.last_sync_epoch || null;
    lastKnownPendingDel = pendingDel;
    lastKnownICloudAuthState = String(((ic.live_auth || {}).state) || "");
    wasIndexingICloud = Boolean(rt.is_indexing_icloud);

    renderRuntimeHeaderAndTopology(
      rt,
      {
        icloud: {
          cloudkit_ready: Boolean(data.cloudkit_ready),
          daemon_running: Boolean(ic.daemon_running),
          apple_id: (cfg.icloud_managed || {}).apple_id || "",
          indexed_count: st.icloud_indexed_count || 0,
        },
        fnos: {
          total_assets: st.total_assets || 0,
          total_bytes: st.total_bytes || 0,
        },
        gphotos: {
          authorized: Boolean(gp.authorized),
          uploaded_count: Number(gpCounts.uploaded || 0) + Number(gpCounts.imported || 0),
          pending_count: gpCounts.pending || 0,
          failed_count: gpCounts.failed || 0,
        },
      },
      {
        pending_deletes: pendingDel,
        pending_icloud_pushes: Number(icQ.pending || 0) + Number(icQ.claimed || 0),
        failed_icloud_pushes: Number(icQ.failed || 0),
      },
      authCtx
    );

    renderDashboardOverview(data);

    // Tab 2 CloudKit status pill
    const ckPill = $("ck-ready-pill");
    if (ckPill) {
      ckPill.textContent = data.cloudkit_ready
        ? "CloudKit 雙向直連已就緒"
        : "等待 iCloud 2FA 登入 Cookie";
      ckPill.className = data.cloudkit_ready ? "badge ok" : "badge warn";
    }

    // Tab 3 iCloud Hero Card + Instant Sliding Switches + Shared Album Card Wall
    renderICloudTab(data);

    // Tab 4 Google Photos Account & Backup Progress Card
    renderGoogleTab(data);
    applyReadOnlyViewerMode(authCtx);

    // Drawer logs & fields
    if (ic.recent_logs && ic.recent_logs.length) {
      $("ic-log-box").textContent = ic.recent_logs.join("\n");
    }

    if (!drawersHydrated || forceHydrate) {
      hydrateDrawers(cfg, data.fnos_paths || {}, authCtx);
      drawersHydrated = true;
    }

    const tabP2 = $("tab-phase2");
    if (tabP2 && tabP2.classList.contains("active")) {
      refreshQueue({ silent: true });
    }
  } catch (err) {
    console.warn("Overview refresh error:", err.message);
  } finally {
    overviewInFlight = false;
  }
}

function renderICloudTab(data) {
  const cfg = data.settings || {};
  const ic = data.icloud || {};
  const st = data.stats || {};
  const icm = cfg.icloud_managed || {};
  const bidir = cfg.icloud_bidirectional || {};
  const isManaged = (cfg.icloud_pull_mode || "external_folder") === "managed_cli";
  const hasAppleId = Boolean((icm.apple_id || "").trim());

  $("ic-hero-apple-id").textContent = isManaged
    ? icm.apple_id || "尚未填寫 Apple ID"
    : "外部 icloudpd 目錄協同模式";
  $("ic-hero-watch-dir").textContent = cfg.icloud_watch_dir || "未設定目錄";
  $("ic-hero-indexed").textContent = `${Number(st.icloud_indexed_count || 0).toLocaleString()} 張雲端索引`;

  const icPill = $("ic-daemon-pill");
  if (isManaged) {
    if (ic.daemon_running) {
      icPill.textContent = `託管運行中 (PID ${ic.daemon_pid})`;
      icPill.className = "badge ok";
    } else if (ic.install_in_progress) {
      icPill.textContent = "正在安裝 icloudpd...";
      icPill.className = "badge info";
    } else {
      icPill.textContent = ic.icloudpd_installed ? "已安裝・未啟動" : "尚未安裝 icloudpd";
      icPill.className = "badge warn";
    }
  } else {
    icPill.textContent = ic.watch_dir_exists ? "外部目錄監聽就緒" : "等待建立監聽目錄";
    icPill.className = ic.watch_dir_exists ? "badge info" : "badge warn";
  }

  const ckBadge = $("ic-ck-pill");
  ckBadge.textContent = data.cloudkit_ready ? "2FA 雙向 Session 有效" : "未偵測到 2FA Cookie";
  ckBadge.className = data.cloudkit_ready ? "badge ok" : "badge";

  $("btn-ic-setup-apple-id").classList.toggle("hidden", isManaged && hasAppleId);
  $("btn-start-ic-daemon").classList.toggle(
    "hidden",
    !isManaged || !hasAppleId || Boolean(ic.daemon_running)
  );
  $("btn-stop-ic-daemon").classList.toggle("hidden", !isManaged || !ic.daemon_running);
  $("link-ic-webui").classList.toggle("hidden", !isManaged);
  $("link-ic-webui").href = toRelativeUrl(ic.webui_proxy_path || "icloud-webui/");

  // Download progress bar & live auth prompt
  renderICloudProgressAndAuth(ic, isManaged);

  // Sync instant-save sliding switches (without triggering change events)
  $("ic-sw-adjusted").checked = Boolean(icm.download_adjusted);
  $("ic-sw-shared-lib").checked = Boolean(icm.sync_shared_library);
  $("ic-sw-albums").checked = Boolean(icm.sync_personal_albums);
  $("ic-sw-auto-upload").checked = bidir.auto_upload_to_icloud !== false;
  $("ic-sw-mod-coexist").checked = bidir.upload_modified_coexist !== false;
  $("ic-sw-semi-delete").checked = (bidir.delete_mode || "semi_auto") === "semi_auto";

  const sLibs = ic.shared_libraries || [];
  const sHint = $("ic-shared-libs-hint");
  if (sHint) {
    sHint.textContent = sLibs.length ? `已偵測 ${sLibs.length} 個共享圖庫` : "未偵測";
    sHint.className = sLibs.length ? "badge ok" : "badge";
  }

  renderSharedAlbumsWall(data.shared_albums || []);
}

function renderICloudProgressAndAuth(ic, isManaged) {
  const progWrap = $("ic-progress-wrap");
  const progBar = $("ic-progress-bar");
  const progLbl = $("ic-progress-label");
  const authCard = $("ic-live-auth-card");

  if (!isManaged || !ic.daemon_running) {
    progWrap.classList.add("hidden");
    authCard.classList.add("hidden");
    $("btn-ic-resume-now").classList.add("hidden");
    return;
  }

  const auth = ic.live_auth || {};
  const state = auth.state || "";
  const prog = auth.progress || {};
  const dlProg = ic.download_progress || {};
  const errSuffix = auth.error ? `（提示：${auth.error}）` : "";

  const needInteractive =
    state === "need_password" ||
    state === "supplied_password" ||
    state === "checking_password" ||
    state === "need_mfa" ||
    state === "supplied_mfa" ||
    state === "checking_mfa";

  authCard.classList.toggle("hidden", !needInteractive);
  $("ic-auth-pwd-row").classList.toggle("hidden", state !== "need_password");
  $("ic-auth-mfa-row").classList.toggle("hidden", state !== "need_mfa");
  $("btn-ic-resume-now").classList.toggle("hidden", state !== "waiting");

  if (needInteractive) {
    const txtEl = $("ic-live-state-text");
    if (state === "need_password") {
      txtEl.textContent = `🔑 第 1 步：請直接喺下面輸入你嘅 Apple ID 密碼（唔使開新分頁）${errSuffix}`;
    } else if (state === "supplied_password" || state === "checking_password") {
      txtEl.textContent = "⏳ 正在向 Apple 驗證密碼，請留意你部 iPhone 即將彈出「允許登入」通知...";
    } else if (state === "need_mfa") {
      txtEl.textContent = `📱 第 2 步：請喺 iPhone 撳「允許」，然後填寫顯示嘅 6 位數驗證碼${errSuffix}`;
    } else {
      txtEl.textContent = "⏳ 正在驗證 2FA 並建立長效 Session...";
    }
    progWrap.classList.add("hidden");
    return;
  }

  progWrap.classList.remove("hidden");
  if (state === "syncing" || dlProg.phase === "downloading") {
    const cnt = prog.photos_counter || dlProg.downloaded || 0;
    const tot = prog.photos_count || dlProg.total || 0;
    const pct = Math.max(6, Math.min(100, Number(prog.photos_percent || dlProg.percent || 25)));
    progBar.style.width = `${pct}%`;
    progLbl.textContent =
      `📥 正在由 iCloud 下載原檔落飛牛：${cnt}${tot ? ` / ${tot}` : ""} (${pct}%)` +
      (auth.downloaded_total ? ` · 本進程累計已下載 ${auth.downloaded_total} 檔` : "");
  } else if (state === "waiting") {
    const mins = Math.max(1, Math.round((prog.waiting_seconds || 0) / 60));
    progBar.style.width = "100%";
    progLbl.textContent = `✅ iCloud 守護就緒 · 本進程累計下載 ${auth.downloaded_total || 0} 檔 · 約 ${mins} 分鐘後自動巡檢新相`;
  } else {
    progBar.style.width = "35%";
    progLbl.textContent = `ℹ️ 託管進程狀態：${state || "初始化中"}${errSuffix}`;
  }
}

function renderSharedAlbumsWall(streams) {
  const wall = $("sa-card-wall");
  if (!wall) return;
  if (!streams.length) {
    wall.innerHTML = `<div class="empty-state">尚未訂閱任何傳統公開共享相簿 · 撳右上角「＋ 新增共享相簿」貼上連結即可每小時免密碼自動追新相</div>`;
    return;
  }

  wall.innerHTML = streams
    .map((s) => {
      const title = s.custom_label || s.stream_name || "未命名共享相簿";
      const statusHtml = s.last_error
        ? `<span class="badge err" title="${esc(s.last_error)}">失敗：${esc(s.last_error.slice(0, 24))}</span>`
        : `<span class="badge ok">每小時追蹤中</span>`;
      return `<article class="sa-album-card">
        <div class="sa-card-head">
          <div class="sa-album-icon" aria-hidden="true">☁️</div>
          ${statusHtml}
        </div>
        <h3 class="sa-album-title">${esc(title)}</h3>
        <div class="sa-album-token"><code>#${esc(s.token)}</code></div>
        <div class="sa-album-stats">
          <div>
            <span class="sa-stat-num num">${Number(s.downloaded_count || 0).toLocaleString()}</span>
            <span class="muted" style="font-size:12px;">已下載原檔</span>
          </div>
          <div class="sa-sync-time muted num">${esc(s.last_synced_at ? fmtShortTime(s.last_synced_at) : "尚未檢查")}</div>
        </div>
        <div class="sa-card-foot">
          <a class="btn ghost small" href="${esc(s.source_url || `https://www.icloud.com/sharedalbum/#${s.token}`)}" target="_blank" rel="noopener">開啟公開頁 ↗</a>
          <button type="button" class="btn danger ghost small btn-sa-del" data-token="${esc(s.token)}">移除追蹤</button>
        </div>
      </article>`;
    })
    .join("");

  wall.querySelectorAll(".btn-sa-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const tok = btn.getAttribute("data-token");
      if (!window.confirm("確定停止追蹤呢個共享相簿？（已下載落飛牛嘅相片原檔會完整保留）")) {
        return;
      }
      btn.disabled = true;
      try {
        const res = await api("api/shared-albums/remove", {
          method: "POST",
          body: { token: tok },
        });
        renderSharedAlbumsWall(res.shared_albums || []);
        showToast("已停止追蹤該共享相簿（本地已下載相片已保留）");
      } catch (err) {
        btn.disabled = false;
        showToast(err.message);
      }
    });
  });
}

function renderGoogleTab(data) {
  const gp = data.google || {};
  const cfg = data.settings || {};
  const gpCfg = cfg.google_oauth || {};
  const gpCounts = (data.stats || {}).gphotos_counts || {};

  const gpPill = $("gp-conn-pill");
  gpPill.textContent = gp.authorized
    ? "已連接 Google Photos"
    : gp.configured_credentials
    ? "已填憑證・待完成授權"
    : "尚未設定 OAuth";
  gpPill.className = gp.authorized ? "badge ok" : "badge warn";

  $("gp-hero-import-dir").textContent = cfg.google_import_dir || "未設定匯入目錄";
  $("gp-auto-upload").checked = gpCfg.auto_upload_enabled !== false;
  $("btn-gp-disconnect").classList.toggle("hidden", !gp.authorized);

  const uploaded = Number(gpCounts.uploaded || 0) + Number(gpCounts.imported || 0);
  const pending = Number(gpCounts.pending || 0);
  const failed = Number(gpCounts.failed || 0);
  const denom = uploaded + pending + failed;
  const pct = denom > 0 ? Math.round((uploaded / denom) * 100) : gp.authorized ? 100 : 0;

  $("gp-backup-bar").style.width = `${pct}%`;
  $("gp-backup-pct").textContent = `${pct}%`;
  $("gp-stat-uploaded").textContent = uploaded.toLocaleString();
  $("gp-stat-pending").textContent = pending.toLocaleString();
  $("gp-stat-failed").textContent = failed.toLocaleString();
  $("btn-gp-retry-failed").classList.toggle("hidden", failed <= 0);
}

async function pollLightweightStatus() {
  if (document.hidden || statusInFlight) {
    scheduleNextPoll(IDLE_POLL_MS);
    return;
  }
  statusInFlight = true;
  let nextDelay = IDLE_POLL_MS;
  try {
    const st = await api("api/status");
    const rt = st.runtime || {};
    const badges = st.badges || {};
    const icConn = (st.connections || {}).icloud || {};
    renderRuntimeHeaderAndTopology(rt, st.connections || {}, badges, st.auth_context || {});

    const isIndexing = Boolean(rt.is_indexing_icloud);
    const icAuthState = String(icConn.auth_state || "");
    const icInteractiveOrBusy =
      Boolean(icConn.daemon_running) &&
      icAuthState !== "" &&
      icAuthState !== "waiting";
    const active =
      Boolean(rt.is_syncing) ||
      isIndexing ||
      icInteractiveOrBusy ||
      (rt.active_flow && rt.active_flow !== "idle");
    nextDelay = active ? FAST_POLL_MS : IDLE_POLL_MS;

    const epochChanged = rt.last_sync_epoch && rt.last_sync_epoch !== lastKnownSyncEpoch;
    const delChanged =
      lastKnownPendingDel !== null && Number(badges.pending_deletes || 0) !== lastKnownPendingDel;
    const authStateChanged = icAuthState !== lastKnownICloudAuthState;
    lastKnownICloudAuthState = icAuthState;
    const indexingJustFinished = wasIndexingICloud && !isIndexing;
    const firstNewestBatchReady =
      isIndexing && !earlyIndexFilmstripReloaded && Number(icConn.indexed_count || 0) >= 200;
    if (firstNewestBatchReady) {
      earlyIndexFilmstripReloaded = true;
    }
    if (!isIndexing) {
      earlyIndexFilmstripReloaded = false;
    }
    wasIndexingICloud = isIndexing;

    if (
      epochChanged ||
      delChanged ||
      authStateChanged ||
      indexingJustFinished ||
      firstNewestBatchReady
    ) {
      await refreshOverview(false);
      await refreshDiagnostics();
    } else {
      const tabFolders = $("tab-folders");
      if (tabFolders && tabFolders.classList.contains("active") && active) {
        await refreshOverview(false);
      }
    }
  } catch (err) {
    console.warn("Status poll error:", err.message);
  } finally {
    statusInFlight = false;
    scheduleNextPoll(nextDelay);
  }
}

function scheduleNextPoll(ms) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(pollLightweightStatus, ms);
}

function pollPickerSession(sessionId, intervalMs, startedAt, errCount) {
  clearTimeout(activePickerTimer);
  if (Date.now() - startedAt > PICKER_MAX_POLL_MS) {
    $("picker-live-status").textContent =
      "⌛ 揀相會話已逾時（30 分鐘未完成），請重新撳「打開 Google Photos Picker 揀相匯入」。";
    return;
  }
  activePickerTimer = setTimeout(async () => {
    const box = $("picker-live-status");
    try {
      const st = await api(`api/google/picker/status?session_id=${encodeURIComponent(sessionId)}`);
      if (st.status === "completed") {
        box.textContent =
          `✅ Google Picker 匯入完成！共新增 ${Number(st.imported_count || 0)} 個原檔（跳過重複 ${Number(st.skipped_count || 0)} 個）。` +
          (st.error_msg ? `部分失敗：${st.error_msg}` : "");
        refreshOverview(false);
        return;
      }
      if (st.status === "failed") {
        box.textContent = `❌ Picker 匯入失敗：${st.error_msg || "未知錯誤"}`;
        return;
      }
      if (st.status === "importing") {
        box.textContent = "⏳ 已收到你揀選嘅相片，飛牛正在背景下載原檔並排入直推 iCloud 佇列...";
        pollPickerSession(sessionId, 3000, startedAt, 0);
        return;
      }
      pollPickerSession(sessionId, Math.max(3000, (st.poll_interval_sec || 5) * 1000), startedAt, 0);
    } catch (err) {
      if (errCount < 4) {
        box.textContent = `查詢 Picker 狀態失敗（${err.message}），${Math.round((intervalMs * 2) / 1000)} 秒後重試...`;
        pollPickerSession(sessionId, Math.min(60000, intervalMs * 2), startedAt, errCount + 1);
      } else {
        box.textContent = `查詢 Picker 狀態失敗：${err.message}`;
      }
    }
  }, intervalMs);
}

async function saveInstantToggle(patchObj, toastMsg) {
  try {
    await api("api/settings", { method: "POST", body: patchObj });
    showToast(toastMsg);
    await refreshOverview(!isAnyDrawerOpen());
  } catch (err) {
    showToast(err.message);
    await refreshOverview(!isAnyDrawerOpen());
  }
}

function bindEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
  });

  $("btn-jump-del-tab").addEventListener("click", () => switchTab("phase2"));
  $("btn-open-settings-drawer").addEventListener("click", () => openSettingsDrawer("paths"));
  $("btn-ic-open-drawer").addEventListener("click", () => openSettingsDrawer("icloud"));
  $("btn-ic-setup-apple-id").addEventListener("click", () => {
    openSettingsDrawer("icloud");
    const modeSel = $("cfg-icloud-mode");
    if (modeSel && modeSel.value !== "managed_cli") {
      modeSel.value = "managed_cli";
      modeSel.dispatchEvent(new Event("change"));
    }
    setTimeout(() => {
      const inp = $("ic-apple-id");
      if (inp) inp.focus();
    }, 80);
  });
  $("btn-ic-open-logs").addEventListener("click", () => openSettingsDrawer("logs"));
  $("btn-gp-open-paths").addEventListener("click", () => openSettingsDrawer("paths"));

  $("btn-open-gp-wizard").addEventListener("click", () => {
    const hasCreds = Boolean(currentGoogleStatus.configured_credentials);
    openGoogleWizardDrawer(hasCreds ? 2 : 1);
  });

  // Admin PIN unlock modal (for fallback port 18680)
  const submitPin = async () => {
    setAdminPin($("pin-input").value);
    $("pin-input").value = "";
    await refreshOverview(true);
    await refreshDiagnostics();
  };
  onClick("btn-pin-submit", submitPin);
  $("pin-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      $("btn-pin-submit").click();
    }
  });

  onClick("btn-sync-now", async () => {
    try {
      const res = await api("api/sync/trigger", { method: "POST", body: {} });
      showToast(res.message || "已觸發背景同步！");
      scheduleNextPoll(1000);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-refresh-diag", refreshDiagnostics);

  const retryGoogleFailed = async () => {
    try {
      const res = await api("api/google/retry-failed", { method: "POST", body: {} });
      showToast(`已重設 ${res.reset_count} 個 Google 失敗項目為待上傳！`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  };
  onClick("btn-retry-failed", retryGoogleFailed);
  onClick("btn-gp-retry-failed", retryGoogleFailed);

  // Instant-save iOS Sliding Switches on Tab 3 (iCloud) & Tab 4 (Google)
  $("ic-sw-adjusted").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_managed: { download_adjusted: ev.target.checked } },
      ev.target.checked ? "已開啟 original + adjusted 雙版本下載" : "已切換為只下載原檔"
    )
  );
  $("ic-sw-shared-lib").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_managed: { sync_shared_library: ev.target.checked } },
      ev.target.checked ? "已開啟 iOS 16+ 共享圖庫同步" : "已關閉共享圖庫同步"
    )
  );
  $("ic-sw-albums").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_managed: { sync_personal_albums: ev.target.checked } },
      ev.target.checked ? "已開啟個人相簿零空間硬連結分類" : "已關閉個人相簿自動分類"
    )
  );
  $("ic-sw-auto-upload").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_bidirectional: { auto_upload_to_icloud: ev.target.checked } },
      ev.target.checked ? "已開啟飛牛新相自動回推上 iCloud" : "已暫停自動回推 iCloud"
    )
  );
  $("ic-sw-mod-coexist").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_bidirectional: { upload_modified_coexist: ev.target.checked } },
      ev.target.checked ? "已開啟改相「新舊並存」同步" : "已關閉改相自動回推"
    )
  );
  $("ic-sw-semi-delete").addEventListener("change", (ev) =>
    saveInstantToggle(
      { icloud_bidirectional: { delete_mode: ev.target.checked ? "semi_auto" : "disabled" } },
      ev.target.checked ? "已開啟半自動刪相審批保護（保留 30 日）" : "已關閉飛牛刪相回推 iCloud"
    )
  );
  $("gp-auto-upload").addEventListener("change", (ev) =>
    saveInstantToggle(
      { google_oauth: { auto_upload_enabled: ev.target.checked } },
      ev.target.checked ? "已開啟自動備份上 Google Photos" : "已暫停自動備份上 Google Photos"
    )
  );

  // iCloud Managed Daemon & Inline 2FA Controls
  onClick("btn-start-ic-daemon", async () => {
    try {
      await api("api/icloud/start-daemon", { method: "POST", body: {} });
      showToast("已啟動託管 icloudpd 守護進程！");
      scheduleNextPoll(1000);
      setTimeout(() => refreshOverview(false), 1200);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-stop-ic-daemon", async () => {
    try {
      await api("api/icloud/stop-daemon", { method: "POST", body: {} });
      showToast("已停止託管 icloudpd 進程");
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-submit-pwd", async () => {
    const pwd = $("ic-pwd-input").value;
    if (!pwd) return showToast("請先輸入 Apple ID 密碼");
    try {
      await api("api/icloud/submit-password", { method: "POST", body: { password: pwd } });
      $("ic-pwd-input").value = "";
      showToast("已提交密碼！請留意 iPhone 彈出嘅「允許」同 6 位數驗證碼...");
      scheduleNextPoll(1000);
      setTimeout(() => refreshOverview(false), 1500);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-submit-mfa", async () => {
    const code = $("ic-mfa-input").value.trim();
    if (!code) return showToast("請輸入 6 位數雙重認證碼");
    try {
      await api("api/icloud/submit-mfa", { method: "POST", body: { code } });
      $("ic-mfa-input").value = "";
      showToast("已提交 2FA 驗證碼！正在登入並開始拉取相片...");
      scheduleNextPoll(1000);
      setTimeout(() => refreshOverview(false), 1800);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-resume-now", async () => {
    try {
      await api("api/icloud/resume-now", { method: "POST", body: {} });
      showToast("已喚醒 icloudpd 立即檢查並拉取 iCloud 新相！");
      setTimeout(() => refreshOverview(false), 1200);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-discover-libs", async () => {
    try {
      showToast("正在向 Apple 查詢你帳號下嘅共享圖庫...");
      const res = await api("api/icloud/discover-libraries", { method: "POST", body: {} });
      const s = res.shared_libraries || [];
      showToast(
        s.length
          ? `成功搵到 ${s.length} 個共享圖庫 (${s.join(", ")})！重啟託管進程即可一齊拉相。`
          : "此帳號目前只有個人圖庫 (PrimarySync)，未發現額外 iOS 16+ 共享圖庫。"
      );
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-sync-albums-now", async () => {
    try {
      showToast("正在透過 CloudKit 極速建立個人相簿分類硬連結...");
      const res = await api("api/icloud/sync-albums", { method: "POST", body: {} });
      showToast(`分類完成：共整理 ${res.albums_synced} 個個人相簿（新增連結 ${res.links_created} 張）！`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Shared Album Card Wall Add Popover & Sync
  $("btn-sa-toggle-add").addEventListener("click", () => {
    const bar = $("sa-add-bar");
    const willShow = bar.classList.contains("hidden");
    bar.classList.toggle("hidden", !willShow);
    if (willShow) $("sa-url-input").focus();
  });

  onClick("btn-sa-add", async () => {
    const rawUrl = $("sa-url-input").value.trim();
    const label = $("sa-label-input").value.trim();
    if (!rawUrl) return showToast("請貼上 iCloud 共享相簿公開連結");
    try {
      showToast("正在連線 Apple 共享相簿伺服器並下載新相...");
      const res = await api("api/shared-albums/add", {
        method: "POST",
        body: { url: rawUrl, label },
      });
      $("sa-url-input").value = "";
      $("sa-label-input").value = "";
      $("sa-add-bar").classList.add("hidden");
      renderSharedAlbumsWall(res.shared_albums || []);
      const sr = res.sync_result || res.sync || {};
      showToast(`共享相簿「${sr.stream_name || label || ""}」訂閱成功！新下載 ${sr.newly_downloaded || 0} 檔。`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-sa-sync-all", async () => {
    try {
      showToast("正在檢查全部已訂閱嘅共享相簿...");
      const res = await api("api/shared-albums/sync", { method: "POST", body: {} });
      renderSharedAlbumsWall(res.shared_albums || []);
      showToast(`共享相簿檢查完成，共新下載 ${res.newly_downloaded || 0} 檔！`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Google Disconnect & Big Picker CTA
  onClick("btn-gp-disconnect", async () => {
    if (!window.confirm("確定解除 Google Photos 帳號授權綁定？")) return;
    try {
      await api("api/google/oauth/disconnect", { method: "POST", body: {} });
      showToast("已解除 Google Photos 綁定");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-start-picker", async () => {
    const box = $("picker-live-status");
    try {
      const sess = await api("api/google/picker/start", { method: "POST", body: {} });
      box.classList.remove("hidden");
      box.innerHTML = `已建立揀相會話！如果瀏覽器攔截新視窗，請<a href="${esc(sess.picker_uri_autoclose)}" target="_blank" rel="noopener">撳呢度打開 Google Photos 揀相視窗 ↗</a>。揀完撳右上角 Done，飛牛即會自動拉原檔並直推 iCloud...`;
      window.open(sess.picker_uri_autoclose, "_blank", "noopener");
      pollPickerSession(sess.session_id, (sess.poll_interval_sec || 5) * 1000, Date.now(), 0);
    } catch (err) {
      box.classList.remove("hidden");
      box.textContent = `啟動 Picker 失敗：${err.message}`;
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollLightweightStatus();
    }
  });
}

/* --- Boot --- */
initTheme();
initLightbox();
initDrawers({ onSaved: (force) => refreshOverview(Boolean(force)) });
initDeletionGallery({
  onMutated: () => refreshOverview(false),
  onOpenAdvancedDrawer: (tab) => openSettingsDrawer(tab),
});
bindEvents();
refreshOverview(true).then(() => {
  refreshDiagnostics();
  scheduleNextPoll(IDLE_POLL_MS);
});
