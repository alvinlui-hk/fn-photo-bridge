/* PhotoBridge v0.4.0 Main Frontend Coordinator (Native ES Modules, Zero Build Step) */

import { api, setAdminPin, toRelativeUrl } from "./api.js";
import {
  renderDashboardOverview,
  renderDiagnosticsCard,
  renderRuntimeHeaderAndTopology,
} from "./dashboard.js";
import {
  $,
  esc,
  fmtBytes,
  initLightbox,
  initTheme,
  numInput,
  onClick,
  openLightbox,
  showToast,
} from "./utils.js";

const FAST_POLL_MS = 3000;
const IDLE_POLL_MS = 15000;
const PICKER_MAX_POLL_MS = 30 * 60 * 1000;

const PAGE_TITLES = {
  dashboard: ["總覽與三方動態", "飛牛相冊 × iCloud Photos × Google Photos 視覺化增量對帳中樞"],
  phase2: ["iCloud 雙向同步 & 待刪審批", "半自動軟刪除保護（保留 30 日）・一鍵救回落飛牛・新舊並存上傳佇列"],
  folders: ["iCloud 拉取與資料夾授權", "託管 icloudpd 守護進程・原檔+執相雙版本・個人相簿硬連結分類・共享相簿追蹤"],
  google: ["Google Photos 備份 & Picker 匯入", "自動 appendonly 防洗版備份・官方 Picker 手揀舊相拉回飛牛並直推 iCloud"],
};

let formHydrated = false;
let overviewInFlight = false;
let statusInFlight = false;
let queueInFlight = false;
let queueRefreshPending = false;
let pollTimer = null;
let activePickerTimer = null;
let lastKnownSyncEpoch = null;
let lastKnownPendingDel = null;
let wasIndexingICloud = false;
let earlyIndexFilmstripReloaded = false;
const delBusy = new Set();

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

function originBadge(src) {
  if (src === "icloud") return `<span class="badge info">iCloud 原檔</span>`;
  if (src === "gphotos_picker") return `<span class="badge ok">Google Picker 匯入</span>`;
  return `<span class="badge">飛牛本地</span>`;
}

async function refreshDiagnostics() {
  try {
    const diag = await api("api/diagnostics");
    renderDiagnosticsCard(diag);
  } catch (err) {
    console.warn("Diagnostics refresh error:", err.message);
  }
}

async function refreshOverview(forceHydrate = false) {
  if (overviewInFlight) return;
  overviewInFlight = true;
  try {
    const data = await api("api/overview");
    $("app-version").textContent = `v${data.version}`;

    const rt = data.runtime || {};
    const st = data.stats || {};
    const ic = data.icloud || {};
    const gp = data.google || {};
    const icDel = st.icloud_delete_counts || {};
    const icQ = st.icloud_queue_counts || {};
    const gpCounts = st.gphotos_counts || {};
    const pendingDel = Number(icDel.pending_approval || 0) + Number(icDel.failed || 0);

    lastKnownSyncEpoch = rt.last_sync_epoch || null;
    lastKnownPendingDel = pendingDel;
    wasIndexingICloud = Boolean(rt.is_indexing_icloud);

    renderRuntimeHeaderAndTopology(
      rt,
      {
        icloud: {
          cloudkit_ready: Boolean(data.cloudkit_ready),
          daemon_running: Boolean(ic.daemon_running),
          apple_id: ((data.settings || {}).icloud_managed || {}).apple_id || "",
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
      }
    );

    renderDashboardOverview(data);

    // Tab 2/3/4 Pills & Statuses
    const ckPill = $("ck-ready-pill");
    if (ckPill) {
      ckPill.textContent = data.cloudkit_ready
        ? "iCloud CloudKit 雙向直連已就緒"
        : "等待 iCloud 2FA 登入 Cookie（請先喺「iCloud 與資料夾」登入）";
      ckPill.className = data.cloudkit_ready ? "badge ok" : "badge warn";
    }

    const gpPill = $("gp-conn-pill");
    if (gpPill) {
      gpPill.textContent = gp.authorized ? "已連接 Google 帳號" : gp.configured ? "待完成授權" : "尚未設定憑證";
      gpPill.className = gp.authorized ? "badge ok" : "badge warn";
    }

    const icPill = $("ic-daemon-pill");
    if (ic.pull_mode === "managed_cli") {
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

    if (ic.recent_logs && ic.recent_logs.length) {
      $("ic-log-box").textContent = ic.recent_logs.join("\n");
    }
    $("link-ic-webui").href = toRelativeUrl(ic.webui_proxy_path || "icloud-webui/");

    const sLibs = ic.shared_libraries || [];
    const sHint = $("ic-shared-libs-hint");
    if (sHint) {
      sHint.textContent = sLibs.length ? `已偵測 ${sLibs.length} 個共享圖庫` : "未偵測／登入後可按偵測";
      sHint.className = sLibs.length ? "badge ok" : "badge";
    }

    renderICloudLiveAuth(ic);
    renderSharedAlbumsTable(data.shared_albums || []);

    if (!formHydrated || forceHydrate) {
      hydrateForms(data.settings || {}, data.fnos_paths || {});
      formHydrated = true;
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
    renderRuntimeHeaderAndTopology(rt, st.connections || {}, badges);

    const isIndexing = Boolean(rt.is_indexing_icloud);
    const active = Boolean(rt.is_syncing) || isIndexing || (rt.active_flow && rt.active_flow !== "idle");
    nextDelay = active ? FAST_POLL_MS : IDLE_POLL_MS;

    // Trigger full overview reload when sync finishes, pending deletions change, or iCloud indexing completes/streams its first newest batch
    const epochChanged = rt.last_sync_epoch && rt.last_sync_epoch !== lastKnownSyncEpoch;
    const delChanged =
      lastKnownPendingDel !== null && Number(badges.pending_deletes || 0) !== lastKnownPendingDel;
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

    if (epochChanged || delChanged || indexingJustFinished || firstNewestBatchReady) {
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

function hydrateForms(cfg, fnosPaths) {
  const gp = cfg.google_oauth || {};
  $("gp-client-id").value = gp.client_id || "";
  $("gp-secret-hint").textContent = gp.client_secret_masked ? `(已儲存 ${gp.client_secret_masked})` : "";
  $("gp-redirect-uri").value = gp.redirect_uri || "http://localhost:18680/oauth/google/callback";
  $("gp-auto-upload").checked = gp.auto_upload_enabled !== false;

  $("cfg-icloud-dir").value = cfg.icloud_watch_dir || "";
  $("cfg-gphotos-dir").value = cfg.google_import_dir || "";
  $("cfg-fnos-dirs").value = (cfg.fnos_photo_dirs || []).join("\n");
  $("cfg-live-policy").value = cfg.live_photo_policy || "photo_only";
  $("cfg-interval").value = cfg.sync_interval_min || 60;
  $("cfg-auto-sync").checked = cfg.auto_sync_enabled !== false;
  $("cfg-icloud-mode").value = cfg.icloud_pull_mode || "external_folder";
  toggleManagedPanel();

  const icm = cfg.icloud_managed || {};
  $("ic-apple-id").value = icm.apple_id || "";
  $("ic-recent-limit").value = icm.recent_limit != null ? icm.recent_limit : 0;
  $("ic-pypi-mirror").value = icm.pypi_mirror || "https://pypi.org/simple";
  $("ic-adp").checked = Boolean(icm.adp_web_access);
  $("ic-download-adjusted").checked = Boolean(icm.download_adjusted);
  $("ic-sync-shared-lib").checked = Boolean(icm.sync_shared_library);
  $("ic-sync-albums").checked = Boolean(icm.sync_personal_albums);
  $("ic-include-hidden").checked = Boolean(icm.include_hidden_album);

  const allPaths = []
    .concat(fnosPaths.accessible_paths || [])
    .concat(fnosPaths.share_paths || []);
  const chipsEl = $("fnos-path-chips");
  if (!allPaths.length) {
    chipsEl.innerHTML = `<span class="muted">目前未偵測到額外授權路徑（本地開發或尚未喺飛牛應用設置新增授權目錄）</span>`;
  } else {
    chipsEl.innerHTML = allPaths
      .map((p) => `<button type="button" class="chip" data-path="${esc(p)}">${esc(p)}</button>`)
      .join("");
    chipsEl.querySelectorAll(".chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.getAttribute("data-path");
        const cur = $("cfg-fnos-dirs").value.trim();
        const lines = cur ? cur.split("\n").map((x) => x.trim()) : [];
        if (!lines.includes(p)) {
          lines.push(p);
          $("cfg-fnos-dirs").value = lines.join("\n");
          showToast(`已加入飛牛相冊目錄：${p}`);
        }
      });
    });
  }

  const p2 = cfg.icloud_push_agent || {};
  $("p2-agent-enabled").checked = Boolean(p2.enabled);
  $("p2-agent-token").value = p2.agent_token || "";
  updateCurlPreview(p2.agent_token || "<TOKEN>");

  const bidir = cfg.icloud_bidirectional || {};
  $("bidir-auto-upload").checked = bidir.auto_upload_to_icloud !== false;
  $("bidir-mod-coexist").checked = bidir.upload_modified_coexist !== false;
  $("bidir-delete-mode").value = bidir.delete_mode || "semi_auto";
  $("bidir-cb-limit").value = bidir.delete_circuit_breaker != null ? bidir.delete_circuit_breaker : 15;
}

function updateCurlPreview(token) {
  const origin = window.location.origin;
  $("p2-curl-example").textContent =
    `# 1) 外部 Agent 拉取待補推至 iCloud 嘅相片／Live Photo 任務：\n` +
    `curl -H "Authorization: Bearer ${token}" "${origin}/api/v1/agent/icloud/pending?limit=5"\n\n` +
    `# 2) 下載原檔二進位內容（含 SHA-256 校驗 Header）：\n` +
    `curl -OJ -H "Authorization: Bearer ${token}" "${origin}/api/v1/agent/icloud/file/<ASSET_ID>"\n\n` +
    `# 3) 匯入 Apple Photos 成功後回報 ACK：\n` +
    `curl -X POST -H "Authorization: Bearer ${token}" -H "Content-Type: application/json" \\\n` +
    `  -d '{"queue_id": 1, "success": true, "icloud_local_identifier": "UUID/L0/001"}' \\\n` +
    `  "${origin}/api/v1/agent/icloud/ack"`;
}

function renderCircuitBreakerAlert(cb) {
  const box = $("cb-alert-box");
  const txt = $("cb-alert-text");
  if (!box || !txt) return;
  if (!cb) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const samples = (cb.sample_filenames || []).join("、");
  if (cb.reason === "root_empty") {
    txt.textContent = `🛑 硬碟防誤刪保護已啟動：目錄 ${cb.root_dir || ""} 入面全部 ${cb.missing_count} 個檔案同時消失（疑似未掛載），已自動鎖死唔排入待刪！`;
  } else {
    txt.textContent = `⚠️ 防誤刪熔斷已觸發：單次偵測到 ${cb.missing_count} 張相片被刪除（超過安全上限 ${cb.limit} 張；例如：${samples}）。如確認係你本人大量刪相，請撳右邊按鈕載入審批清單。`;
  }
}

async function refreshQueue(opts = {}) {
  if (queueInFlight) {
    queueRefreshPending = true;
    return;
  }
  queueInFlight = true;
  try {
    const data = await api("api/icloud-queue");
    renderCircuitBreakerAlert(data.circuit_breaker || null);
    renderDeleteQueueTable(data.delete_items || []);

    const tbody = $("queue-tbody");
    const items = data.items || [];
    tbody.innerHTML = items.length
      ? items
          .map((q) => {
            const typeHtml = q.is_modification
              ? `<span class="badge warn">改相並存 (v${Number(q.revision_num || 2)})</span>`
              : `<span class="badge info">新增上傳</span>`;
            const stCls =
              q.status === "completed" ? "ok" : q.status === "failed" ? "err" : "info";
            return `<tr>
              <td>#${Number(q.queue_id)}</td>
              <td>${typeHtml}</td>
              <td title="${esc(q.primary_rel_path || "")}"><strong>${esc(q.primary_filename)}</strong> (${fmtBytes(q.primary_size)})</td>
              <td>${q.companion_filename ? esc(q.companion_filename) : `<span class="muted">—</span>`}</td>
              <td>${originBadge(q.origin_source)}</td>
              <td><span class="badge ${stCls}" title="${esc(q.last_error || "")}">${esc(q.status)}</span></td>
              <td class="muted">${esc(q.updated_at || q.created_at)}</td>
            </tr>`;
          })
          .join("")
      : `<tr><td colspan="7" class="muted">目前冇待上傳或已回推嘅項目</td></tr>`;
  } catch (err) {
    if (!opts.silent) showToast(err.message);
    else console.warn("Queue refresh error:", err.message);
  } finally {
    queueInFlight = false;
    if (queueRefreshPending) {
      queueRefreshPending = false;
      refreshQueue({ silent: true });
    }
  }
}

function renderDeleteQueueTable(delItems) {
  const tbody = $("del-queue-tbody");
  if (!tbody) return;
  const prevChecked = new Set(
    Array.from(document.querySelectorAll(".del-row-chk:checked")).map((el) => String(el.value))
  );
  const masterChk = $("del-select-all");
  if (masterChk) masterChk.checked = false;

  if (!delItems.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted">目前冇待審批刪除嘅 iCloud 相片</td></tr>`;
    return;
  }

  const lbSlides = delItems.map((d) => {
    const delId = Number(d.del_id);
    const ckTag = d.cpl_master_id ? "&ck=1" : "";
    return {
      smUrl: `api/media/thumb?del_id=${delId}&size=sm${ckTag}`,
      lgUrl: `api/media/thumb?del_id=${delId}&size=lg${ckTag}`,
      filename: d.filename,
      badgesHtml: d.companion_filename ? `<span class="badge info">LIVE</span>` : "",
      metaText: `待刪審批 #${delId} · ${fmtBytes(d.file_size)} · ${d.rel_path || ""}`,
    };
  });

  tbody.innerHTML = delItems
    .map((d, idx) => {
      const delId = Number(d.del_id);
      const ckTag = d.cpl_master_id ? "&ck=1" : "";
      const actionable = d.status === "pending_approval" || d.status === "failed";
      const isChecked = prevChecked.has(String(delId)) ? "checked" : "";
      const dis = delBusy.has(delId) ? "disabled" : "";
      let badgeHtml = `<span class="badge warn">待確認刪 iCloud</span>`;
      if (d.status === "deleted_icloud") {
        badgeHtml = `<span class="badge ok">已移入 iCloud 最近刪除 (30日)</span>`;
      } else if (d.status === "restored_local") {
        badgeHtml = `<span class="badge info">已救回飛牛原位</span>`;
      } else if (d.status === "dismissed") {
        badgeHtml = `<span class="badge">已忽略（保留 iCloud）</span>`;
      } else if (d.status === "failed") {
        badgeHtml = `<span class="badge err" title="${esc(d.last_error || "")}">刪除失敗：${esc((d.last_error || "").slice(0, 34))}</span>`;
      }

      const compTag = d.companion_filename
        ? `<div class="muted" style="font-size:12px;">+ Live 短片：${esc(d.companion_filename)}</div>`
        : "";
      const actionsHtml = actionable
        ? `<div class="btn-row">
            <button type="button" class="btn danger small btn-del-one" data-id="${delId}" ${dis}>確認刪 iCloud</button>
            <button type="button" class="btn small btn-restore-one" data-id="${delId}" ${dis}>誤刪救回</button>
            <button type="button" class="btn ghost small btn-dismiss-one" data-id="${delId}" ${dis}>忽略</button>
          </div>`
        : `<span class="muted">—</span>`;

      return `<tr>
        <td>${actionable ? `<input type="checkbox" class="del-row-chk" value="${delId}" ${isChecked} ${dis} />` : ""}</td>
        <td><img class="del-mini-thumb" data-idx="${idx}" src="api/media/thumb?del_id=${delId}&size=sm${ckTag}" alt="${esc(d.filename)}" loading="lazy" /></td>
        <td title="${esc(d.abs_path || "")}">
          <strong>${esc(d.filename)}</strong>
          <div class="muted" style="font-size:12px;">${esc(d.rel_path || "")}</div>
          ${compTag}
        </td>
        <td>${fmtBytes(d.file_size)}</td>
        <td class="muted">${esc(d.resolved_at || d.detected_at)}</td>
        <td>${badgeHtml}</td>
        <td>${actionsHtml}</td>
      </tr>`;
    })
    .join("");

  tbody.querySelectorAll(".del-mini-thumb").forEach((img) => {
    img.addEventListener("click", () => {
      openLightbox(lbSlides, Number(img.getAttribute("data-idx") || 0));
    });
  });

  async function withRowBusy(btn, fn) {
    const id = Number(btn.getAttribute("data-id"));
    if (!Number.isFinite(id) || delBusy.has(id)) return;
    delBusy.add(id);
    tbody.querySelectorAll(`[data-id="${id}"], .del-row-chk[value="${id}"]`).forEach((el) => {
      el.disabled = true;
    });
    try {
      await fn(id);
    } finally {
      delBusy.delete(id);
      refreshQueue({ silent: true });
      refreshOverview(false);
    }
  }

  tbody.querySelectorAll(".btn-del-one").forEach((btn) => {
    btn.addEventListener("click", () =>
      withRowBusy(btn, async (id) => {
        if (!window.confirm("確定將呢張相移入 iCloud「最近刪除」？（30 日內仍可喺 iPhone 救回）")) return;
        try {
          showToast(`正在將項目 #${id} 移入 iCloud「最近刪除」...`);
          const res = await api("api/icloud/deletions/approve", {
            method: "POST",
            body: { del_ids: [id] },
          });
          showToast(
            res.failed
              ? `刪除失敗：${(res.errors || [])[0] || ""}`
              : "已移入 iCloud「最近刪除」（30 日內仍可喺 iPhone 救回）！"
          );
        } catch (err) {
          showToast(err.message);
        }
      })
    );
  });

  tbody.querySelectorAll(".btn-restore-one").forEach((btn) => {
    btn.addEventListener("click", () =>
      withRowBusy(btn, async (id) => {
        try {
          showToast(`正在為你將原檔救回飛牛資料夾...`);
          const res = await api("api/icloud/deletions/restore", {
            method: "POST",
            body: { del_id: id },
          });
          showToast(`已成功救回飛牛：${res.filename}`);
        } catch (err) {
          showToast(err.message);
        }
      })
    );
  });

  tbody.querySelectorAll(".btn-dismiss-one").forEach((btn) => {
    btn.addEventListener("click", () =>
      withRowBusy(btn, async (id) => {
        try {
          await api("api/icloud/deletions/dismiss", {
            method: "POST",
            body: { del_id: id },
          });
          showToast("已忽略此筆刪除（保留 iCloud 雲端原檔）。");
        } catch (err) {
          showToast(err.message);
        }
      })
    );
  });
}

function renderICloudLiveAuth(ic) {
  const card = $("ic-live-auth-card");
  if (!card) return;
  if (!ic.daemon_running || !ic.live_auth) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const auth = ic.live_auth;
  const state = auth.state || "";
  const prog = auth.progress || {};
  const errSuffix = auth.error ? `（提示：${auth.error}）` : "";

  $("ic-auth-pwd-row").classList.toggle("hidden", state !== "need_password");
  $("ic-auth-mfa-row").classList.toggle("hidden", state !== "need_mfa");
  $("ic-auth-running-row").classList.toggle("hidden", state !== "waiting");

  const txtEl = $("ic-live-state-text");
  if (state === "need_password") {
    txtEl.textContent = `🔑 第 1 步：請直接喺下面輸入你嘅 Apple ID 密碼（唔使開新分頁）${errSuffix}`;
  } else if (state === "supplied_password" || state === "checking_password") {
    txtEl.textContent = `⏳ 正在向 Apple 驗證密碼，請留意你部 iPhone 即將彈出「允許登入」通知...`;
  } else if (state === "need_mfa") {
    txtEl.textContent = `📱 第 2 步：請喺 iPhone 撳「允許」，然後將顯示嘅 6 位數驗證碼填落下面提交${errSuffix}`;
  } else if (state === "supplied_mfa" || state === "checking_mfa") {
    txtEl.textContent = `⏳ 正在驗證 2FA 並建立長效 Session...`;
  } else if (state === "syncing") {
    const cnt = prog.photos_counter || 0;
    const tot = prog.photos_count ? ` / ${prog.photos_count}` : "";
    const pct = prog.photos_percent ? ` (${prog.photos_percent}%)` : "";
    const msg = prog.last_message ? ` — ${prog.last_message}` : "";
    txtEl.textContent = `📥 正在由 iCloud 下載原檔落飛牛：進度 ${cnt}${tot}${pct}（本輪累計已下載 ${auth.downloaded_total || 0} 檔）${msg}`;
  } else if (state === "waiting") {
    const mins = Math.max(1, Math.round((prog.waiting_seconds || 0) / 60));
    txtEl.textContent = `✅ iCloud 已成功登入並自動守護中！本進程已下載 ${auth.downloaded_total || 0} 檔，距離下次自動檢查仲有約 ${mins} 分鐘。`;
  } else {
    txtEl.textContent = `ℹ️ icloudpd 狀態：${state}${errSuffix}`;
  }
}

function renderSharedAlbumsTable(streams) {
  const tbody = $("sa-tbody");
  if (!tbody) return;
  if (!streams.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">尚未加入任何傳統共享相簿連結</td></tr>`;
    return;
  }
  tbody.innerHTML = streams
    .map(
      (s) => `<tr>
        <td><strong>${esc(s.custom_label || s.stream_name || "未命名共享相簿")}</strong></td>
        <td><code>${esc(s.token)}</code></td>
        <td>${Number(s.downloaded_count || 0)} 檔</td>
        <td class="muted">${esc(s.last_synced_at || "尚未同步")}</td>
        <td>${
          s.last_error
            ? `<span class="badge err" title="${esc(s.last_error)}">失敗：${esc(s.last_error.slice(0, 36))}</span>`
            : `<span class="badge ok">自動追蹤中</span>`
        }</td>
        <td><button type="button" class="btn danger ghost small btn-sa-del" data-token="${esc(s.token)}">移除追蹤</button></td>
      </tr>`
    )
    .join("");
  tbody.querySelectorAll(".btn-sa-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      btn.disabled = true;
      const tok = btn.getAttribute("data-token");
      try {
        const res = await api("api/shared-albums/remove", {
          method: "POST",
          body: { token: tok },
        });
        renderSharedAlbumsTable(res.shared_albums || []);
        showToast("已移除共享相簿追蹤（已下載嘅相片原檔保留喺飛牛）");
      } catch (err) {
        btn.disabled = false;
        showToast(err.message);
      }
    });
  });
}

function toggleManagedPanel() {
  const mode = $("cfg-icloud-mode").value;
  $("managed-icloud-panel").classList.toggle("hidden", mode !== "managed_cli");
}

async function saveGoogleSettings() {
  const payload = {
    google_oauth: {
      client_id: $("gp-client-id").value.trim(),
      client_secret: $("gp-client-secret").value.trim(),
      redirect_uri: $("gp-redirect-uri").value.trim(),
      auto_upload_enabled: $("gp-auto-upload").checked,
    },
  };
  await api("api/settings", { method: "POST", body: payload });
  $("gp-client-secret").value = "";
}

async function saveICloudManagedCfg() {
  await api("api/settings", {
    method: "POST",
    body: {
      icloud_pull_mode: $("cfg-icloud-mode").value,
      icloud_managed: {
        apple_id: $("ic-apple-id").value.trim(),
        recent_limit: numInput("ic-recent-limit", 0, 0, 10000000),
        pypi_mirror: $("ic-pypi-mirror").value.trim() || "https://pypi.org/simple",
        adp_web_access: $("ic-adp").checked,
        download_adjusted: $("ic-download-adjusted").checked,
        sync_shared_library: $("ic-sync-shared-lib").checked,
        sync_personal_albums: $("ic-sync-albums").checked,
        include_hidden_album: $("ic-include-hidden").checked,
      },
    },
  });
}

function pollPickerSession(sessionId, intervalMs, startedAt, errCount) {
  clearTimeout(activePickerTimer);
  if (Date.now() - startedAt > PICKER_MAX_POLL_MS) {
    $("picker-live-status").textContent =
      "⌛ 揀相會話已逾時（30 分鐘未完成），請重新撳「開啟 Google Photos 揀相」。";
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
        box.textContent = `⏳ 已收到你揀選嘅相片，飛牛正在背景下載原檔落 NAS...`;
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

function bindEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
  });

  $("btn-jump-del-tab").addEventListener("click", () => switchTab("phase2"));
  $("cfg-icloud-mode").addEventListener("change", toggleManagedPanel);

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

  onClick("btn-retry-failed", async () => {
    try {
      const res = await api("api/google/retry-failed", { method: "POST", body: {} });
      showToast(`已重設 ${res.reset_count} 個失敗項目為待上傳，正在啟動重試...`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-save-gp", async () => {
    try {
      await saveGoogleSettings();
      showToast("已儲存 Google OAuth 設定！");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-oauth-url", async () => {
    try {
      await saveGoogleSettings();
      const res = await api("api/google/oauth/start", { method: "POST", body: {} });
      window.open(res.auth_url, "_blank", "noopener");
      showToast("已喺新分頁開啟 Google 授權頁面！");
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-oauth-exchange", async () => {
    try {
      const val = $("gp-paste-url").value.trim();
      await api("api/google/oauth/exchange", { method: "POST", body: { code_or_url: val } });
      $("gp-paste-url").value = "";
      showToast("Google Photos 授權綁定成功！");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-gp-disconnect", async () => {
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
      box.innerHTML = `已建立揀相會話！如果瀏覽器攔截彈窗，請<a href="${esc(sess.picker_uri_autoclose)}" target="_blank" rel="noopener">撳呢度打開 Google Photos 揀相視窗</a>。揀完撳右上角 Done，系統會自動開始下載...`;
      window.open(sess.picker_uri_autoclose, "_blank", "noopener");
      pollPickerSession(sess.session_id, (sess.poll_interval_sec || 5) * 1000, Date.now(), 0);
    } catch (err) {
      box.classList.remove("hidden");
      box.textContent = `啟動 Picker 失敗：${err.message}`;
    }
  });

  onClick("btn-save-folders", async () => {
    try {
      const fnosDirs = $("cfg-fnos-dirs")
        .value.split("\n")
        .map((s) => s.trim())
        .filter(Boolean);
      const pinVal = $("cfg-admin-pin").value.trim();
      const payload = {
        icloud_watch_dir: $("cfg-icloud-dir").value.trim(),
        google_import_dir: $("cfg-gphotos-dir").value.trim(),
        fnos_photo_dirs: fnosDirs,
        live_photo_policy: $("cfg-live-policy").value,
        sync_interval_min: numInput("cfg-interval", 60, 1, 9999),
        auto_sync_enabled: $("cfg-auto-sync").checked,
        icloud_pull_mode: $("cfg-icloud-mode").value,
      };
      if (pinVal) {
        payload.security = { admin_pin: pinVal };
      }
      await api("api/settings", { method: "POST", body: payload });
      if (pinVal) {
        setAdminPin(pinVal);
      }
      $("cfg-admin-pin").value = "";
      showToast("已儲存飛牛目錄與同步策略！");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-save-ic-cfg", async () => {
    try {
      await saveICloudManagedCfg();
      showToast("已儲存 iCloud 參數！");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-install-icloudpd", async () => {
    try {
      await saveICloudManagedCfg();
      await api("api/icloud/install-venv", { method: "POST", body: {} });
      showToast("已喺背景開始安裝 icloudpd，請留意下方進程日誌...");
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-start-ic-daemon", async () => {
    try {
      await saveICloudManagedCfg();
      await api("api/icloud/start-daemon", { method: "POST", body: {} });
      showToast("已啟動託管 icloudpd 守護進程！");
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
      showToast("已提交密碼！請睇實你部 iPhone 彈出嘅「允許」同 6 位數驗證碼...");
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
      await saveICloudManagedCfg();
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
      await saveICloudManagedCfg();
      showToast("正在透過 CloudKit 極速建立個人相簿分類硬連結...");
      const res = await api("api/icloud/sync-albums", { method: "POST", body: {} });
      showToast(`分類完成：共整理 ${res.albums_synced} 個個人相簿（新增連結 ${res.links_created} 張）！`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-sa-add", async () => {
    const rawUrl = $("sa-url-input").value.trim();
    const label = $("sa-label-input").value.trim();
    if (!rawUrl) return showToast("請貼上 iCloud 共享相簿公開連結");
    try {
      showToast("正在連線 Apple 共享相簿伺服器並下載新相...");
      const res = await api("api/shared-albums/add", {
        method: "POST",
        body: { url_or_token: rawUrl, custom_label: label },
      });
      $("sa-url-input").value = "";
      $("sa-label-input").value = "";
      renderSharedAlbumsTable(res.shared_albums || []);
      const sr = res.sync_result || {};
      showToast(`共享相簿「${sr.stream_name || ""}」拉取完成！新下載 ${sr.newly_downloaded || 0} 檔。`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-sa-sync-all", async () => {
    try {
      showToast("正在檢查全部已訂閱嘅共享相簿...");
      const res = await api("api/shared-albums/sync", { method: "POST", body: {} });
      renderSharedAlbumsTable(res.shared_albums || []);
      showToast(`共享相簿檢查完成，共新下載 ${res.newly_downloaded || 0} 檔！`);
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-save-bidir", async () => {
    try {
      await api("api/settings", {
        method: "POST",
        body: {
          icloud_bidirectional: {
            auto_upload_to_icloud: $("bidir-auto-upload").checked,
            upload_modified_coexist: $("bidir-mod-coexist").checked,
            delete_mode: $("bidir-delete-mode").value,
            delete_circuit_breaker: numInput("bidir-cb-limit", 15, 1, 500),
          },
        },
      });
      showToast("已儲存 iCloud 雙向同步策略！");
      refreshOverview(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-push-now", async () => {
    try {
      showToast("正在將待推佇列直推上 iCloud Photos...");
      const res = await api("api/icloud/push-now", { method: "POST", body: { max_items: 30 } });
      showToast(
        `iCloud 直推完成：成功上傳 ${res.uploaded || 0} 項` +
          (res.failed ? `，失敗 ${res.failed} 項` : "！")
      );
      refreshQueue();
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-retry-push", async () => {
    try {
      const res = await api("api/icloud/retry-failed-push", { method: "POST", body: {} });
      showToast(`已重設 ${res.reset_count} 個失敗項目，可撳「立即執行 iCloud 上傳佇列」重試。`);
      refreshQueue();
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  $("del-select-all").addEventListener("change", (ev) => {
    const checked = ev.target.checked;
    document.querySelectorAll(".del-row-chk").forEach((chk) => {
      if (!chk.disabled) chk.checked = checked;
    });
  });

  onClick("btn-del-approve-selected", async () => {
    const ids = Array.from(document.querySelectorAll(".del-row-chk:checked")).map((el) =>
      Number(el.value)
    );
    if (!ids.length) {
      showToast("請先喺表格左邊勾選要同步刪除嘅相片！");
      return;
    }
    if (!window.confirm(`確定將所選 ${ids.length} 項相片移入 iCloud「最近刪除」？（30 日內仍可喺 iPhone 救回）`)) {
      return;
    }
    try {
      showToast(`正在將所選 ${ids.length} 項移入 iCloud「最近刪除」...`);
      const res = await api("api/icloud/deletions/approve", {
        method: "POST",
        body: { del_ids: ids },
      });
      renderDeleteQueueTable(res.delete_items || []);
      showToast(
        `已將 ${res.approved || 0} 項移入 iCloud「最近刪除」` +
          (res.failed ? `（失敗 ${res.failed} 項）` : "！")
      );
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-del-approve-all", async () => {
    if (!window.confirm("確定將「全部」待審批項目移入 iCloud「最近刪除」？\n（建議先逐項檢查清單；30 日內仍可喺 iPhone 救回）")) {
      return;
    }
    try {
      showToast("正在將全部待審批項目移入 iCloud「最近刪除」...");
      const res = await api("api/icloud/deletions/approve", {
        method: "POST",
        body: { approve_all: true },
      });
      renderDeleteQueueTable(res.delete_items || []);
      showToast(
        `已將 ${res.approved || 0} 項移入 iCloud「最近刪除」` +
          (res.failed ? `（失敗 ${res.failed} 項）` : "！")
      );
      refreshOverview(false);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-cb-override", async () => {
    if (!window.confirm("防誤刪熔斷係為咗防止硬碟未掛載時誤刪。確定係你本人大量刪相，要解除熔斷並載入待審批清單？")) {
      return;
    }
    try {
      const res = await api("api/icloud/deletions/bypass-circuit-breaker", {
        method: "POST",
        body: {},
      });
      showToast(res.message || "已解除本輪防誤刪熔斷並重新掃描！");
      setTimeout(() => {
        refreshQueue();
        refreshOverview(false);
      }, 2200);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-save-p2", async () => {
    try {
      await api("api/settings", {
        method: "POST",
        body: {
          icloud_push_agent: {
            enabled: $("p2-agent-enabled").checked,
          },
        },
      });
      showToast("已更新外部 Agent 接口開關！");
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-rotate-token", async () => {
    try {
      const res = await api("api/icloud-agent/rotate-token", { method: "POST", body: {} });
      $("p2-agent-token").value = res.agent_token;
      updateCurlPreview(res.agent_token);
      showToast("已產生新嘅 Agent Bearer Token！");
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-refresh-queue", () => refreshQueue());

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollLightweightStatus();
    }
  });
}

/* --- Boot --- */
initTheme();
initLightbox();
bindEvents();
refreshOverview(true).then(() => {
  refreshDiagnostics();
  scheduleNextPoll(IDLE_POLL_MS);
});
