/* v0.4.0 Visual Bento Dashboard Renderer: Tri-Cloud Flow, Donut Rings, Filmstrip & Diagnostics */

import { $, esc, fmtBytes, fmtDuration, openLightbox } from "./utils.js";

const CIRCUMFERENCE = 2 * Math.PI * 17.5; // ~109.96 for r=17.5

function setDonutProgress(circleId, pct) {
  const el = $(circleId);
  if (!el) return;
  const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
  const filled = ((clamped / 100) * CIRCUMFERENCE).toFixed(2);
  el.setAttribute("stroke-dasharray", `${filled} ${CIRCUMFERENCE.toFixed(2)}`);
}

export function renderRuntimeHeaderAndTopology(
  rt = {},
  connections = {},
  badges = {},
  authCtx = {}
) {
  const isSyncing = Boolean(rt.is_syncing);
  const activeFlow = rt.active_flow || "idle";
  const phaseLabel = rt.phase_label || (isSyncing ? rt.current_phase : "待機中");
  const done = Number(rt.phase_done || 0);
  const total = Number(rt.phase_total || 0);
  const rateMbps = Number(rt.rate_mbps || 0);
  const itemsPerSec = Number(rt.items_per_sec || 0);
  const progParts = [];
  if (isSyncing && done > 0) {
    progParts.push(total > 0 ? `${done}/${total}` : `${done} 檔`);
  }
  if (isSyncing && rateMbps > 0) {
    progParts.push(`${rateMbps.toFixed(1)} MB/s`);
  } else if (isSyncing && itemsPerSec >= 1) {
    progParts.push(`${itemsPerSec.toFixed(0)} 檔/秒`);
  }
  const rateSuffix = progParts.length ? ` · ${progParts.join(" · ")}` : "";

  // Topbar status pill & sync CTA button spinner
  const gwPill = $("gateway-auth-pill");
  if (gwPill) {
    if (authCtx && authCtx.via_gateway) {
      gwPill.classList.remove("hidden");
      const who = authCtx.gateway_username || authCtx.gateway_uid || "飛牛登入";
      gwPill.textContent = authCtx.is_admin ? `🛡️ 飛牛網關 · ${who}` : `👀 唯讀 · ${who}`;
      gwPill.className = authCtx.is_admin ? "badge ok" : "badge warn";
    } else {
      gwPill.classList.add("hidden");
    }
  }
  const rtBadge = $("runtime-badge");
  const rtText = $("runtime-badge-text");
  if (rtBadge && rtText) {
    rtBadge.className = isSyncing || activeFlow !== "idle" ? "status-pill running" : "status-pill idle";
    rtText.textContent = phaseLabel;
  }
  const spin = $("sync-btn-spinner");
  const btnLbl = $("sync-btn-label");
  if (spin && btnLbl) {
    spin.classList.toggle("hidden", !isSyncing);
    btnLbl.textContent = isSyncing ? `${phaseLabel}...` : "立即掃描並同步";
  }

  // Sidebar footer health dot
  const sDot = $("sidebar-dot");
  const sTxt = $("sidebar-health-text");
  if (sDot && sTxt) {
    if (rt.circuit_breaker) {
      sDot.className = "pulse-dot warn";
      sTxt.textContent = "防誤刪熔斷保護中";
    } else if (isSyncing || activeFlow !== "idle") {
      sDot.className = "pulse-dot busy";
      sTxt.textContent = phaseLabel;
    } else {
      sDot.className = "pulse-dot ok";
      sTxt.textContent = "三方對帳引擎就緒";
    }
  }

  // Pending deletion red tab badge
  const pendingDel = Number(badges.pending_deletes || 0);
  const tabBadge = $("tab-del-badge");
  if (tabBadge) {
    tabBadge.textContent = String(pendingDel);
    tabBadge.classList.toggle("hidden", pendingDel <= 0);
  }

  // Dashboard alert banner
  const dashBanner = $("dash-del-banner");
  const dashBannerTxt = $("dash-del-banner-text");
  if (dashBanner && dashBannerTxt) {
    if (rt.circuit_breaker) {
      dashBanner.classList.remove("hidden");
      dashBanner.classList.add("danger-banner");
      if (rt.circuit_breaker.reason === "root_empty") {
        dashBannerTxt.textContent = `🛑 硬碟防誤刪保護已啟動：目錄 ${rt.circuit_breaker.root_dir || ""} 內全部 ${rt.circuit_breaker.missing_count} 個檔案無法讀取（疑似未掛載），已自動鎖死刪除同步！`;
      } else {
        dashBannerTxt.textContent = `防誤刪熔斷已觸發：單次偵測到 ${rt.circuit_breaker.missing_count} 張相片消失（超過上限 ${rt.circuit_breaker.limit} 張），請前往確認！`;
      }
    } else if (pendingDel > 0) {
      dashBanner.classList.remove("hidden");
      dashBanner.classList.remove("danger-banner");
      dashBannerTxt.textContent = `你有 ${pendingDel} 張已從飛牛刪除嘅相片等待確認移入 iCloud「最近刪除」（或一鍵救回）。`;
    } else {
      dashBanner.classList.add("hidden");
    }
  }

  // Tri-Cloud Live Flow Topology Hero
  const flowPill = $("topo-flow-pill");
  const subTitle = $("topo-stage-subtitle");
  const pipeIc = $("pipe-ic-fnos");
  const pipeGp = $("pipe-fnos-gp");
  const pipeIcLbl = $("pipe-ic-label");
  const pipeGpLbl = $("pipe-gp-label");

  $("node-icloud").classList.toggle("active-node", activeFlow === "icloud_to_fnos" || activeFlow === "fnos_to_icloud");
  $("node-fnos").classList.toggle("active-node", activeFlow !== "idle");
  $("node-gphotos").classList.toggle("active-node", activeFlow === "fnos_to_google");

  if (activeFlow === "icloud_to_fnos") {
    pipeIc.setAttribute("data-dir", "forward");
    pipeGp.setAttribute("data-dir", "idle");
    pipeIcLbl.textContent = `📥 iCloud ➔ 飛牛拉取中${rateSuffix}`;
    pipeGpLbl.textContent = "備份待命";
    flowPill.className = "flow-stage-pill active";
    flowPill.textContent = `${phaseLabel}${rateSuffix}`;
  } else if (activeFlow === "fnos_to_icloud") {
    pipeIc.setAttribute("data-dir", "reverse");
    pipeGp.setAttribute("data-dir", "idle");
    pipeIcLbl.textContent = `📤 飛牛 ➔ iCloud 同步中${rateSuffix}`;
    pipeGpLbl.textContent = "備份待命";
    flowPill.className = "flow-stage-pill active";
    flowPill.textContent = `${phaseLabel}${rateSuffix}`;
  } else if (activeFlow === "fnos_to_google") {
    pipeIc.setAttribute("data-dir", "idle");
    pipeGp.setAttribute("data-dir", "forward");
    pipeIcLbl.textContent = "雙向就緒";
    pipeGpLbl.textContent = `☁️ 飛牛 ➔ Google 備份中${rateSuffix}`;
    flowPill.className = "flow-stage-pill active";
    flowPill.textContent = `${phaseLabel}${rateSuffix}`;
  } else {
    pipeIc.setAttribute("data-dir", "idle");
    pipeGp.setAttribute("data-dir", "idle");
    pipeIcLbl.textContent = pendingDel > 0 ? `${pendingDel} 項待審批` : "雙向就緒";
    pipeGpLbl.textContent = connections.gphotos && connections.gphotos.authorized ? "自動備份就緒" : "待綁定授權";
    flowPill.className = "flow-stage-pill idle";
    flowPill.textContent = isSyncing ? `${phaseLabel}${rateSuffix}` : "待機守護中";
  }

  if (subTitle) {
    if (rt.is_indexing_icloud) {
      subTitle.textContent = "正在背景建立輕量 iCloud 雲端資產索引（零下載流量）...";
    } else if (rt.last_sync_epoch) {
      const dt = new Date(rt.last_sync_epoch * 1000);
      subTitle.textContent = `上次對帳完成：${dt.toLocaleTimeString("zh-HK", { hour12: false })}`;
    } else {
      subTitle.textContent = "雙向防迴圈對帳引擎運作正常";
    }
  }

  // Update Topology Node pills if connection snapshot available
  if (connections.icloud) {
    const ic = connections.icloud;
    const icPill = $("topo-ic-pill");
    if (ic.daemon_running) {
      icPill.className = "badge ok";
      icPill.textContent = `守護運行中`;
    } else if (ic.cloudkit_ready) {
      icPill.className = "badge info";
      icPill.textContent = "CloudKit 已就緒";
    } else {
      icPill.className = "badge warn";
      icPill.textContent = "待登入 2FA";
    }
    $("topo-ic-metric").textContent =
      ic.indexed_count > 0 ? `${ic.indexed_count.toLocaleString()} 張雲端索引` : (ic.cloudkit_ready ? "雙向直連已啟用" : "尚未建立雲端索引");
    $("topo-ic-sub").textContent = ic.apple_id ? `Apple ID: ${ic.apple_id}` : "共用 2FA Session 免重複驗證";

    const diagIdxEl = $("diag-ic-index");
    if (diagIdxEl) {
      const idxCnt = Number(ic.indexed_count || 0).toLocaleString();
      diagIdxEl.textContent = rt.is_indexing_icloud ? `背景索引中 (${idxCnt} 張)...` : `${idxCnt} 張`;
    }
  }

  if (connections.fnos) {
    $("kpi-total-assets").textContent = Number(connections.fnos.total_assets || 0).toLocaleString();
    $("kpi-total-bytes").textContent = `共 ${fmtBytes(connections.fnos.total_bytes || 0)} 原檔在庫`;
  }

  if (connections.gphotos) {
    const gp = connections.gphotos;
    const gpPill = $("topo-gp-pill");
    gpPill.className = gp.authorized ? "badge ok" : "badge warn";
    gpPill.textContent = gp.authorized ? "OAuth 已授權" : "未連結";
    $("kpi-gp-uploaded").textContent = Number(gp.uploaded_count || 0).toLocaleString();
    $("kpi-gp-pending").textContent = `待上傳 ${gp.pending_count || 0} · 失敗 ${gp.failed_count || 0}`;
  }
}

export function renderDashboardOverview(data) {
  const st = data.stats || {};
  const gpCounts = st.gphotos_counts || {};
  const icQ = st.icloud_queue_counts || {};
  const icDel = st.icloud_delete_counts || {};

  const totalAssets = Number(st.total_assets || 0);
  const skippedLive = Number(gpCounts.skipped_live_video || 0);
  const gpUploaded = Number(gpCounts.uploaded || 0) + Number(gpCounts.imported || 0);
  const gpPending = Number(gpCounts.pending || 0);
  const gpFailed = Number(gpCounts.failed || 0);
  const gpEligible = Math.max(0, totalAssets - skippedLive);
  const gpPct = gpEligible > 0 ? Math.round((gpUploaded / gpEligible) * 100) : 0;

  setDonutProgress("ring-gp-bar", gpPct);
  $("ring-gp-pct").textContent = `${gpPct}%`;
  $("ring-gp-headline").textContent = `${gpUploaded.toLocaleString()} / ${gpEligible.toLocaleString()} 檔已備份`;
  $("ring-gp-detail").textContent = `待上傳 ${gpPending} · 失敗 ${gpFailed}`;

  const livePairs = Number(st.live_photo_pairs || 0);
  const liveAssetRatio = totalAssets > 0 ? Math.min(100, Math.round(((livePairs * 2) / totalAssets) * 100)) : 0;
  setDonutProgress("ring-live-bar", livePairs > 0 ? Math.max(12, liveAssetRatio) : 0);
  $("kpi-live-pairs").textContent = `${livePairs.toLocaleString()} 對 Live Photo`;
  $("kpi-skipped-mov").textContent = `已過濾 ${skippedLive.toLocaleString()} 段短片免洗版 Google`;

  const pendingDelCount = Number(icDel.pending_approval || 0) + Number(icDel.failed || 0);
  const pendingPushCount = Number(icQ.pending || 0) + Number(icQ.claimed || 0);
  const completedPush = Number(icQ.completed || 0);
  const failedPush = Number(icQ.failed || 0);
  const icHealthPct =
    pendingDelCount + failedPush > 0
      ? Math.max(25, 100 - (pendingDelCount + failedPush) * 5)
      : 100;
  const icRing = $("ring-ic-bar");
  if (icRing) {
    icRing.setAttribute(
      "class",
      `donut-bar ${pendingDelCount > 0 || failedPush > 0 ? "warn-stroke" : "fnos-stroke"}`
    );
  }
  setDonutProgress("ring-ic-bar", icHealthPct);
  $("ring-ic-pct").textContent = pendingDelCount > 0 ? `${pendingDelCount} 待審` : "就緒";
  $("kpi-ic-pending").textContent =
    pendingDelCount > 0 ? `${pendingDelCount} 項待確認刪 iCloud` : `已直推 ${completedPush} 檔上 iCloud`;
  $("kpi-ic-origin").textContent = `待上傳 ${pendingPushCount} · 改相並存 ${
    st.modified_assets_count || 0
  } · 已刪雲端 ${icDel.deleted_icloud || 0}`;

  renderRecentFilmstrip(st.recent_assets || []);
  renderRecentRuns(st.recent_runs || []);
}

function originShortLabel(src) {
  if (src === "icloud") return "iCloud";
  if (src === "gphotos_picker") return "Picker";
  return "飛牛本地";
}

function renderRecentFilmstrip(assets) {
  const wrap = $("recent-filmstrip");
  const countPill = $("filmstrip-count-pill");
  if (countPill) countPill.textContent = `${assets.length} 項`;
  if (!wrap) return;

  if (!assets.length) {
    wrap.innerHTML = `<div class="empty-state">尚未掃描到相片或影片，撳右上角「立即掃描並同步」開始建立相庫。</div>`;
    return;
  }

  const lbSlides = assets.map((a) => {
    const id = Number(a.id);
    const ckTag = a.icloud_master_id ? "&ck=1" : "";
    const dur = a.media_kind === "video" ? fmtDuration(a.mov_duration_sec) : "";
    const isLive = a.live_role === "primary_photo" || a.live_role === "live_video";
    const badges = [];
    if (isLive) badges.push(`<span class="badge info">LIVE</span>`);
    if (dur) badges.push(`<span class="badge">▶ ${esc(dur)}</span>`);
    return {
      smUrl: `api/media/thumb?asset_id=${id}&size=sm${ckTag}`,
      lgUrl: `api/media/thumb?asset_id=${id}&size=lg${ckTag}`,
      filename: a.filename,
      badgesHtml: badges.join(""),
      metaText: `${originShortLabel(a.origin_source)} · ${fmtBytes(a.file_size)} · ${a.rel_path || ""}`,
    };
  });

  wrap.innerHTML = assets
    .map((a, idx) => {
      const id = Number(a.id);
      const ckTag = a.icloud_master_id ? "&ck=1" : "";
      const isLive = a.live_role === "primary_photo" || a.live_role === "live_video";
      const dur = a.media_kind === "video" ? fmtDuration(a.mov_duration_sec) : "";
      let leftBadge = "";
      if (isLive) {
        leftBadge = `<span class="media-pill live">LIVE</span>`;
      } else if (a.media_kind === "video") {
        leftBadge = `<span class="media-pill">▶ ${esc(dur || "影片")}</span>`;
      } else {
        const extTag = String(a.ext || "").replace(".", "").toUpperCase();
        if (extTag) leftBadge = `<span class="media-pill">${esc(extTag)}</span>`;
      }

      const icDot =
        a.icloud_status === "synced"
          ? "ic-ok"
          : a.icloud_status === "pending_push"
          ? "pending"
          : "";
      const gpDot =
        a.gphotos_status === "uploaded" || a.gphotos_status === "imported"
          ? "gp-ok"
          : a.gphotos_status === "pending"
          ? "pending"
          : "";

      return `<div class="photo-card" data-idx="${idx}" title="${esc(a.rel_path || a.filename)}">
        <img src="api/media/thumb?asset_id=${id}&size=sm${ckTag}" alt="${esc(a.filename)}" loading="lazy" />
        <div class="photo-top-badges">
          <div>${leftBadge}</div>
          <div class="sync-dots" title="藍點=iCloud 已同步 · 綠點=Google 已備份">
            <span class="sync-dot ${icDot}"></span>
            <span class="sync-dot ${gpDot}"></span>
          </div>
        </div>
        <div class="photo-caption">
          <div class="photo-name">${esc(a.filename)}</div>
          <div class="photo-sub">
            <span>${esc(originShortLabel(a.origin_source))}</span>
            <span class="num">${fmtBytes(a.file_size)}</span>
          </div>
        </div>
      </div>`;
    })
    .join("");

  wrap.querySelectorAll(".photo-card").forEach((card) => {
    card.addEventListener("click", () => {
      const idx = Number(card.getAttribute("data-idx") || 0);
      openLightbox(lbSlides, idx);
    });
  });
}

function renderRecentRuns(runs) {
  const tbody = $("runs-tbody");
  if (!tbody) return;
  if (!runs.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">尚無同步記錄</td></tr>`;
    return;
  }
  tbody.innerHTML = runs
    .map((r) => {
      const cls =
        r.status === "success" ? "ok" : r.status === "warning" ? "warn" : r.status === "error" ? "err" : "info";
      return `<tr>
        <td>#${Number(r.run_id)}</td>
        <td>${esc(r.trigger_type)}</td>
        <td><span class="badge ${cls}">${esc(r.status)}</span></td>
        <td>${esc(r.summary || "執行中...")}</td>
        <td class="muted">${esc(r.finished_at || r.started_at)}</td>
      </tr>`;
    })
    .join("");
}

export function renderDiagnosticsCard(diag) {
  if (!diag) return;
  const mem = diag.memory || {};
  $("diag-pb-ram").textContent = `${mem.photobridge_rss_mb != null ? mem.photobridge_rss_mb : "—"} MB`;
  $("diag-engine-tag").textContent = `引擎：${(diag.engine_backend || "python").toUpperCase()} (PID ${mem.photobridge_pid || "?"})`;
  $("diag-ic-ram").textContent = mem.icloudpd_pid ? `${mem.icloudpd_rss_mb} MB` : "未啟動 (0 MB)";
  $("diag-total-ram").textContent = `合共 ${mem.total_rss_mb != null ? mem.total_rss_mb : "—"} MB`;

  const arch = diag.cpu_arch || {};
  $("diag-arch").textContent = arch.display || arch.raw || "未知";

  const osInfo = diag.os || {};
  const fnVer = osInfo.fnos_version ? `fnOS ${osInfo.fnos_version} · ` : "";
  $("diag-os").textContent = `${fnVer}Py ${diag.python_version || ""}`;

  const tc = diag.thumb_capabilities || {};
  const extList = tc.external_tools || [];
  $("diag-thumb-tools").textContent = extList.length
    ? `iCloud 雲端 + ${extList.join(", ")}`
    : "iCloud 雲端微縮圖 + EXIF 直出";

  const cache = diag.thumb_cache || {};
  $("diag-thumb-cache").textContent = `${cache.total_mb || 0} MB / ${cache.limit_mb || 500} MB (${cache.files_count || 0} 張)`;

  const idx = diag.icloud_index || {};
  $("diag-ic-index").textContent = idx.is_indexing
    ? `背景索引中 (${Number(idx.indexed_count || 0).toLocaleString()} 張)...`
    : `${Number(idx.indexed_count || 0).toLocaleString()} 張`;

  const backups = diag.backups || [];
  $("diag-backups").textContent = `${backups.length} 份（保留最近 3 份）`;
}
