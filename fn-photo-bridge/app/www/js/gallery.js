/* v0.5.0 Pending Deletion Photo Gallery, Circuit Breaker Visual Preview & Floating Batch Bar */

import { api } from "./api.js";
import {
  $,
  esc,
  extractFolderLabel,
  fmtBytes,
  fmtEpochNs,
  fmtShortTime,
  onClick,
  openLightbox,
  showToast,
} from "./utils.js";

const PAGE_SIZE = 48;
const VIEW_MODE_KEY = "pb_del_gallery_view";

let viewMode = localStorage.getItem(VIEW_MODE_KEY) === "list" ? "list" : "grid";
let statusFilter = "actionable";
let loadedDeleteItems = [];
let deleteTotal = 0;
let deleteHasMore = false;
let deleteCounts = {};
let queueInFlight = false;
let queueRefreshPending = false;
let loadingMore = false;
let querySeq = 0;
let isViewerReadOnly = false;
let scrollObserver = null;
const selectedIds = new Set();
const busyIds = new Set();

let onOverviewDirty = () => {};

function originBadge(src) {
  if (src === "icloud") return `<span class="badge info">iCloud 原檔</span>`;
  if (src === "gphotos_picker") return `<span class="badge ok">Google Picker 匯入</span>`;
  return `<span class="badge">飛牛本地</span>`;
}

function isActionable(item) {
  return item && (item.status === "pending_approval" || item.status === "failed");
}

function statusPillHtml(item) {
  if (item.status === "deleted_icloud") {
    return `<span class="badge ok">已移入最近刪除 (30日)</span>`;
  }
  if (item.status === "restored_local") {
    return `<span class="badge info">已救回飛牛</span>`;
  }
  if (item.status === "dismissed") {
    return `<span class="badge">已忽略</span>`;
  }
  if (item.status === "failed") {
    return `<span class="badge err" title="${esc(item.last_error || "")}">失敗：${esc((item.last_error || "").slice(0, 22))}</span>`;
  }
  return `<span class="badge warn">待審批刪 iCloud</span>`;
}

export function setGalleryReadOnly(readOnly) {
  const next = Boolean(readOnly);
  if (isViewerReadOnly === next) return;
  isViewerReadOnly = next;
  if (next) {
    selectedIds.clear();
  }
  renderDeletionViews();
}

function formatDeletionTime(d) {
  if (d.captured_at) return fmtShortTime(d.captured_at);
  const fromMtime = fmtEpochNs(d.mtime_ns);
  if (fromMtime) return fromMtime;
  return fmtShortTime(d.resolved_at || d.detected_at);
}

export function initDeletionGallery({ onMutated, onOpenAdvancedDrawer }) {
  if (typeof onMutated === "function") {
    onOverviewDirty = onMutated;
  }

  applyViewModeUI();

  $("btn-view-grid").addEventListener("click", () => {
    viewMode = "grid";
    localStorage.setItem(VIEW_MODE_KEY, "grid");
    applyViewModeUI();
  });

  $("btn-view-list").addEventListener("click", () => {
    viewMode = "list";
    localStorage.setItem(VIEW_MODE_KEY, "list");
    applyViewModeUI();
  });

  document.querySelectorAll(".del-filter-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.getAttribute("data-filter") || "actionable";
      if (statusFilter === next) return;
      statusFilter = next;
      querySeq += 1;
      document.querySelectorAll(".del-filter-pill").forEach((b) => {
        b.classList.toggle("active", b.getAttribute("data-filter") === statusFilter);
      });
      selectedIds.clear();
      updateBatchBar();
      refreshQueue({ resetPage: true });
    });
  });

  if (typeof onOpenAdvancedDrawer === "function") {
    $("btn-p2-open-drawer").addEventListener("click", () => onOpenAdvancedDrawer("icloud"));
  }

  $("btn-del-toggle-select-all").addEventListener("click", () => {
    const actionableIds = loadedDeleteItems.filter(isActionable).map((d) => Number(d.del_id));
    if (!actionableIds.length) {
      showToast("目前清單冇待審批嘅相片可揀選");
      return;
    }
    const allSelected = actionableIds.every((id) => selectedIds.has(id));
    if (allSelected) {
      actionableIds.forEach((id) => selectedIds.delete(id));
    } else {
      actionableIds.forEach((id) => selectedIds.add(id));
    }
    syncSelectionDOM();
  });

  $("del-list-select-all").addEventListener("change", (ev) => {
    const checked = ev.target.checked;
    loadedDeleteItems.filter(isActionable).forEach((d) => {
      const id = Number(d.del_id);
      if (busyIds.has(id)) return;
      if (checked) selectedIds.add(id);
      else selectedIds.delete(id);
    });
    syncSelectionDOM();
  });

  $("btn-batch-clear").addEventListener("click", () => {
    selectedIds.clear();
    syncSelectionDOM();
  });

  onClick("btn-batch-restore", async () => {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    if (!window.confirm(`確定將所選 ${ids.length} 張相片一鍵救回飛牛原資料夾？（保留 iCloud 原檔唔刪除）`)) {
      return;
    }
    try {
      showToast(`正在批次救回 ${ids.length} 張相片返飛牛...`);
      const res = await api("api/icloud/deletions/restore", {
        method: "POST",
        body: { del_ids: ids },
      });
      ids.forEach((id) => selectedIds.delete(id));
      showToast(
        `已成功救回 ${res.restored_count || 0} 張相片返飛牛` +
          (res.failed ? `（失敗 ${res.failed} 張）` : "！")
      );
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-batch-approve", async () => {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    if (!window.confirm(`確定將所選 ${ids.length} 張相片移入 iCloud「最近刪除」？（30 日內仍可喺 iPhone 救回）`)) {
      return;
    }
    try {
      showToast(`正在將所選 ${ids.length} 張相片移入 iCloud「最近刪除」...`);
      const res = await api("api/icloud/deletions/approve", {
        method: "POST",
        body: { del_ids: ids },
      });
      ids.forEach((id) => selectedIds.delete(id));
      showToast(
        `已將 ${res.approved || 0} 項移入 iCloud「最近刪除」` +
          (res.failed ? `（失敗 ${res.failed} 項）` : "！")
      );
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-batch-dismiss", async () => {
    const ids = Array.from(selectedIds);
    if (!ids.length) return;
    if (!window.confirm(`確定忽略所選 ${ids.length} 筆刪除記錄？（保留 iCloud 雲端相片，亦唔還原回飛牛本地）`)) {
      return;
    }
    try {
      const res = await api("api/icloud/deletions/dismiss", {
        method: "POST",
        body: { del_ids: ids },
      });
      ids.forEach((id) => selectedIds.delete(id));
      showToast(`已忽略 ${res.dismissed_count || 0} 筆待刪記錄（保留 iCloud 原檔）`);
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-del-approve-all", async () => {
    const pendingTotal = Number(deleteCounts.pending_approval || 0) + Number(deleteCounts.failed || 0);
    if (!pendingTotal) {
      showToast("目前冇待審批刪除嘅相片");
      return;
    }
    if (
      !window.confirm(
        `確定將全部 ${pendingTotal} 項待審批相片移入 iCloud「最近刪除」？\n（30 日內仍可喺 iPhone「最近刪除」救回）`
      )
    ) {
      return;
    }
    try {
      showToast(`正在將全部 ${pendingTotal} 項移入 iCloud「最近刪除」...`);
      const res = await api("api/icloud/deletions/approve", {
        method: "POST",
        body: { approve_all: true },
      });
      selectedIds.clear();
      showToast(
        `已將 ${res.approved || 0} 項移入 iCloud「最近刪除」` +
          (res.failed ? `（失敗 ${res.failed} 項）` : "！")
      );
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-cb-override", async () => {
    if (
      !window.confirm(
        "防誤刪熔斷係為咗防止硬碟未掛載或誤刪整個資料夾。確定係你本人大量刪相，要解除本輪熔斷並載入待審批畫廊？"
      )
    ) {
      return;
    }
    try {
      const res = await api("api/icloud/deletions/bypass-circuit-breaker", {
        method: "POST",
        body: {},
      });
      showToast(res.message || "已解除本輪防誤刪熔斷並重新掃描！");
      setTimeout(() => {
        refreshQueue({ silent: true });
        onOverviewDirty();
      }, 2200);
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
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-ic-retry-push", async () => {
    try {
      const res = await api("api/icloud/retry-failed-push", { method: "POST", body: {} });
      showToast(`已重設 ${res.reset_count} 個失敗項目，可撳「立即執行上傳佇列」重試。`);
      await refreshQueue({ silent: true });
      onOverviewDirty();
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-refresh-queue", () => refreshQueue());
  onClick("btn-del-load-more", () => loadMoreDeletions());

  // Lazy-loading IntersectionObserver sentinel for large galleries
  const sentinel = $("del-scroll-sentinel");
  if (sentinel && "IntersectionObserver" in window) {
    scrollObserver = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting) && deleteHasMore && !loadingMore && !queueInFlight) {
          loadMoreDeletions();
        }
      },
      { rootMargin: "240px" }
    );
    scrollObserver.observe(sentinel);
  }
}

function applyViewModeUI() {
  const isGrid = viewMode === "grid";
  $("btn-view-grid").classList.toggle("active", isGrid);
  $("btn-view-list").classList.toggle("active", !isGrid);
  $("del-gallery-grid").classList.toggle("hidden", !isGrid);
  $("del-list-wrap").classList.toggle("hidden", isGrid);
}

export async function refreshQueue(opts = {}) {
  if (queueInFlight) {
    queueRefreshPending = true;
    return;
  }
  queueInFlight = true;
  const reqSeq = ++querySeq;
  try {
    const fetchLimit = opts.resetPage
      ? PAGE_SIZE
      : Math.min(200, Math.max(PAGE_SIZE, loadedDeleteItems.length));
    const qs = `del_offset=0&del_limit=${fetchLimit}&del_status=${encodeURIComponent(statusFilter)}`;
    const data = await api(`api/icloud-queue?${qs}`);
    if (reqSeq !== querySeq) return;

    const bidir = data.bidirectional_config || {};
    const modeLabel =
      bidir.delete_mode === "disabled"
        ? "已關閉刪相回推"
        : `半自動審批 · 熔斷上限 ${bidir.delete_circuit_breaker || 15} 張`;
    $("del-mode-summary-pill").textContent = modeLabel;

    deleteCounts = data.delete_counts || {};
    deleteTotal = Number(data.delete_total || 0);
    deleteHasMore = Boolean(data.delete_has_more);
    loadedDeleteItems = data.delete_items || [];

    const actCount = Number(deleteCounts.pending_approval || 0) + Number(deleteCounts.failed || 0);
    const allCount = Object.values(deleteCounts).reduce((acc, v) => acc + Number(v || 0), 0);
    $("filter-cnt-actionable").textContent = String(actCount);
    $("filter-cnt-all").textContent = String(allCount);
    $("filter-cnt-history").textContent = String(Math.max(0, allCount - actCount));

    // Prune selected IDs that are visible in loadedDeleteItems and no longer actionable,
    // or when total actionable count drops to 0 (preserving selections across loaded pages).
    if (actCount === 0 || isViewerReadOnly) {
      selectedIds.clear();
    } else {
      const byId = new Map(loadedDeleteItems.map((d) => [Number(d.del_id), d]));
      for (const id of Array.from(selectedIds)) {
        const row = byId.get(id);
        if (row && !isActionable(row)) {
          selectedIds.delete(id);
        }
      }
    }

    renderCircuitBreakerCard(data.circuit_breaker || null);
    renderDeletionViews();
    renderPushQueueTable(data.items || []);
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

async function loadMoreDeletions() {
  if (!deleteHasMore || loadingMore || queueInFlight) return;
  loadingMore = true;
  const reqSeq = querySeq;
  const reqFilter = statusFilter;
  try {
    const offset = loadedDeleteItems.length;
    const qs = `del_offset=${offset}&del_limit=${PAGE_SIZE}&del_status=${encodeURIComponent(reqFilter)}`;
    const data = await api(`api/icloud-queue?${qs}`);
    if (reqSeq !== querySeq || reqFilter !== statusFilter) return;
    const nextBatch = data.delete_items || [];
    const seen = new Set(loadedDeleteItems.map((d) => Number(d.del_id)));
    for (const item of nextBatch) {
      if (!seen.has(Number(item.del_id))) {
        loadedDeleteItems.push(item);
      }
    }
    deleteTotal = Number(data.delete_total || loadedDeleteItems.length);
    deleteHasMore = Boolean(data.delete_has_more) && nextBatch.length > 0;
    renderDeletionViews();
  } catch (err) {
    showToast(err.message);
  } finally {
    loadingMore = false;
  }
}

function renderCircuitBreakerCard(cb) {
  const box = $("cb-alert-box");
  const txt = $("cb-alert-text");
  const strip = $("cb-sample-grid");
  if (!box || !txt || !strip) return;
  if (!cb) {
    box.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  const samples = (cb.sample_filenames || []).join("、");
  if (cb.reason === "root_empty") {
    txt.textContent = `🛑 硬碟防誤刪保護已啟動：目錄 ${cb.root_dir || ""} 入面全部 ${cb.missing_count} 個檔案同時消失（疑似硬碟未掛載），已自動鎖死唔排入待刪！`;
  } else {
    txt.textContent = `⚠️ 防誤刪熔斷已觸發：單次偵測到 ${cb.missing_count} 張相片同時消失（超過安全上限 ${cb.limit} 張${samples ? `；例如：${samples}` : ""}）。請核對下方受影響相片縮圖，如確認係你本人刪相，可撳右上方按鈕解除本輪熔斷。`;
  }

  const assets = Array.isArray(cb.sample_assets) ? cb.sample_assets : [];
  if (!assets.length) {
    strip.classList.add("hidden");
    strip.innerHTML = "";
    return;
  }
  strip.classList.remove("hidden");
  const slides = assets.map((a) => {
    const aid = Number(a.asset_id);
    const ckTag = a.icloud_master_id ? "&ck=1" : "";
    const isLive = a.live_role === "primary_photo" || a.live_role === "live_video";
    return {
      smUrl: `api/media/thumb?asset_id=${aid}&size=sm${ckTag}`,
      lgUrl: `api/media/thumb?asset_id=${aid}&size=lg${ckTag}`,
      filename: a.filename,
      badgesHtml: isLive ? `<span class="badge info">LIVE</span>` : "",
      metaText: `熔斷保護中 · 📂 ${extractFolderLabel(a.rel_path)} · ${fmtBytes(a.file_size)}`,
    };
  });

  strip.innerHTML = assets
    .map((a, idx) => {
      const aid = Number(a.asset_id);
      const ckTag = a.icloud_master_id ? "&ck=1" : "";
      const isLive = a.live_role === "primary_photo" || a.live_role === "live_video";
      return `<button type="button" class="cb-thumb-tile" data-idx="${idx}" title="${esc(a.rel_path || a.filename)}">
        <img src="api/media/thumb?asset_id=${aid}&size=sm${ckTag}" alt="${esc(a.filename)}" loading="lazy" />
        ${isLive ? `<span class="media-pill live cb-live-tag">LIVE</span>` : ""}
        <span class="cb-thumb-name">${esc(a.filename)}</span>
      </button>`;
    })
    .join("");

  strip.querySelectorAll(".cb-thumb-tile").forEach((tile) => {
    tile.addEventListener("click", () => {
      openLightbox(slides, Number(tile.getAttribute("data-idx") || 0));
    });
  });
}

function buildLightboxSlides() {
  return loadedDeleteItems.map((d) => {
    const delId = Number(d.del_id);
    const ckTag = d.cpl_master_id ? "&ck=1" : "";
    const actionable = isActionable(d) && !isViewerReadOnly;
    const folder = extractFolderLabel(d.rel_path);
    const ts = formatDeletionTime(d);
    return {
      smUrl: `api/media/thumb?del_id=${delId}&size=sm${ckTag}`,
      lgUrl: `api/media/thumb?del_id=${delId}&size=lg${ckTag}`,
      filename: d.filename,
      badgesHtml:
        (d.companion_filename ? `<span class="badge info">LIVE</span> ` : "") + statusPillHtml(d),
      metaText: `📂 ${folder} · 🕒 ${ts} · ${fmtBytes(d.file_size)}`,
      onRestore: actionable ? () => restoreSingleItem(delId) : null,
      onDelete: actionable ? () => approveSingleItem(delId) : null,
    };
  });
}

async function restoreSingleItem(delId) {
  if (busyIds.has(delId)) return false;
  busyIds.add(delId);
  setItemBusyDOM(delId, true);
  try {
    showToast("正在將原檔救回飛牛原資料夾...");
    const res = await api("api/icloud/deletions/restore", {
      method: "POST",
      body: { del_id: delId },
    });
    selectedIds.delete(delId);
    showToast(`已成功救回飛牛：${res.filename || `#${delId}`}`);
    return true;
  } catch (err) {
    showToast(err.message);
    return false;
  } finally {
    busyIds.delete(delId);
    await refreshQueue({ silent: true });
    onOverviewDirty();
  }
}

async function approveSingleItem(delId) {
  if (busyIds.has(delId)) return false;
  if (!window.confirm("確定將呢張相移入 iCloud「最近刪除」？（30 日內仍可喺 iPhone 救回）")) {
    return false;
  }
  busyIds.add(delId);
  setItemBusyDOM(delId, true);
  try {
    showToast(`正在將相片 #${delId} 移入 iCloud「最近刪除」...`);
    const res = await api("api/icloud/deletions/approve", {
      method: "POST",
      body: { del_ids: [delId] },
    });
    selectedIds.delete(delId);
    showToast(
      res.failed
        ? `刪除失敗：${(res.errors || [])[0] || ""}`
        : "已移入 iCloud「最近刪除」（30 日內仍可喺 iPhone 救回）！"
    );
    return !res.failed;
  } catch (err) {
    showToast(err.message);
    return false;
  } finally {
    busyIds.delete(delId);
    await refreshQueue({ silent: true });
    onOverviewDirty();
  }
}

async function dismissSingleItem(delId) {
  if (busyIds.has(delId)) return false;
  if (
    !window.confirm(
      "確定忽略呢筆刪除記錄？（會保留 iCloud 雲端相片唔刪，同時清理本地暫存備份、唔還原回飛牛）"
    )
  ) {
    return false;
  }
  busyIds.add(delId);
  setItemBusyDOM(delId, true);
  try {
    await api("api/icloud/deletions/dismiss", {
      method: "POST",
      body: { del_id: delId },
    });
    selectedIds.delete(delId);
    showToast("已忽略此筆刪除（保留 iCloud 雲端原檔）。");
    return true;
  } catch (err) {
    showToast(err.message);
    return false;
  } finally {
    busyIds.delete(delId);
    await refreshQueue({ silent: true });
    onOverviewDirty();
  }
}

function setItemBusyDOM(delId, disabled) {
  document
    .querySelectorAll(`[data-del-id="${delId}"] button, [data-del-id="${delId}"] input`)
    .forEach((el) => {
      el.disabled = disabled;
    });
}

function renderDeletionViews() {
  const grid = $("del-gallery-grid");
  const tbody = $("del-queue-tbody");
  const moreWrap = $("del-load-more-wrap");
  const moreBtn = $("btn-del-load-more");

  if (!loadedDeleteItems.length) {
    const emptyMsg =
      statusFilter === "actionable"
        ? "目前冇待審批刪除嘅 iCloud 相片 ✨"
        : statusFilter === "history"
        ? "尚無已處理嘅刪相審批歷史記錄"
        : "目前待刪審批清單為空";
    grid.innerHTML = `<div class="empty-state">${esc(emptyMsg)}</div>`;
    tbody.innerHTML = `<tr><td colspan="7" class="muted">${esc(emptyMsg)}</td></tr>`;
    moreWrap.classList.add("hidden");
    updateBatchBar();
    return;
  }

  const lbSlides = buildLightboxSlides();

  // 1) Visual Gallery Card Grid
  grid.innerHTML = loadedDeleteItems
    .map((d, idx) => {
      const delId = Number(d.del_id);
      const ckTag = d.cpl_master_id ? "&ck=1" : "";
      const actionable = isActionable(d) && !isViewerReadOnly;
      const checked = selectedIds.has(delId);
      const dis = busyIds.has(delId) ? "disabled" : "";
      const folder = extractFolderLabel(d.rel_path);
      const timeStr = formatDeletionTime(d);

      return `<article class="del-photo-card ${checked ? "is-selected" : ""}" data-del-id="${delId}">
        <div class="del-card-media">
          <img class="del-open-lb" data-idx="${idx}" src="api/media/thumb?del_id=${delId}&size=sm${ckTag}" alt="${esc(d.filename)}" loading="lazy" />
          <div class="del-card-top">
            <div class="del-card-top-left">
              ${
                actionable
                  ? `<label class="del-chk-pill" title="勾選以批次救回或刪除">
                      <input type="checkbox" class="del-item-chk" value="${delId}" ${checked ? "checked" : ""} ${dis} />
                    </label>`
                  : ""
              }
              ${d.companion_filename ? `<span class="media-pill live">LIVE</span>` : ""}
            </div>
            <div>${statusPillHtml(d)}</div>
          </div>
        </div>
        <div class="del-card-body">
          <div class="del-card-title" title="${esc(d.abs_path || d.filename)}">${esc(d.filename)}</div>
          <div class="del-card-meta">
            <span title="${esc(d.rel_path || "")}">📂 ${esc(folder)}</span>
            <span class="num">${fmtBytes(d.file_size)}</span>
          </div>
          <div class="del-card-time num">🕒 ${esc(timeStr)}</div>
          ${
            actionable
              ? `<div class="del-card-actions">
                  <button type="button" class="btn small btn-restore-one" data-id="${delId}" ${dis}>↩️ 救回飛牛</button>
                  <button type="button" class="btn danger small btn-del-one" data-id="${delId}" ${dis}>🗑️ 刪 iCloud</button>
                  <button type="button" class="btn ghost small btn-dismiss-one" data-id="${delId}" title="忽略（保留 iCloud，唔救回本地）" ${dis}>忽略</button>
                </div>`
              : ""
          }
        </div>
      </article>`;
    })
    .join("");

  // 2) Compact Switchable List View
  tbody.innerHTML = loadedDeleteItems
    .map((d, idx) => {
      const delId = Number(d.del_id);
      const ckTag = d.cpl_master_id ? "&ck=1" : "";
      const actionable = isActionable(d) && !isViewerReadOnly;
      const checked = selectedIds.has(delId);
      const dis = busyIds.has(delId) ? "disabled" : "";
      const folder = extractFolderLabel(d.rel_path);
      const timeStr = formatDeletionTime(d);

      return `<tr class="${checked ? "row-selected" : ""}" data-del-id="${delId}">
        <td>${
          actionable
            ? `<input type="checkbox" class="del-item-chk" value="${delId}" ${checked ? "checked" : ""} ${dis} />`
            : ""
        }</td>
        <td>
          <img class="del-mini-thumb del-open-lb" data-idx="${idx}" src="api/media/thumb?del_id=${delId}&size=sm${ckTag}" alt="${esc(d.filename)}" loading="lazy" />
        </td>
        <td title="${esc(d.abs_path || "")}">
          <div class="list-name-row">
            <strong>${esc(d.filename)}</strong>
            ${d.companion_filename ? `<span class="badge info">LIVE</span>` : ""}
          </div>
          <div class="muted" style="font-size:12px;">📂 ${esc(folder)}</div>
        </td>
        <td class="num">${fmtBytes(d.file_size)}</td>
        <td class="muted num">${esc(timeStr)}</td>
        <td>${statusPillHtml(d)}</td>
        <td>${
          actionable
            ? `<div class="btn-row">
                <button type="button" class="btn small btn-restore-one" data-id="${delId}" ${dis}>↩️ 救回飛牛</button>
                <button type="button" class="btn danger small btn-del-one" data-id="${delId}" ${dis}>🗑️ 刪 iCloud</button>
                <button type="button" class="btn ghost small btn-dismiss-one" data-id="${delId}" ${dis}>忽略</button>
              </div>`
            : `<span class="muted">—</span>`
        }</td>
      </tr>`;
    })
    .join("");

  // Wire Lightbox, Checkboxes & Single-Item Actions across both Grid and List
  document.querySelectorAll("#del-gallery-grid .del-open-lb, #del-queue-tbody .del-open-lb").forEach((img) => {
    img.addEventListener("click", () => {
      openLightbox(lbSlides, Number(img.getAttribute("data-idx") || 0));
    });
  });

  document.querySelectorAll("#del-gallery-grid .del-item-chk, #del-queue-tbody .del-item-chk").forEach((chk) => {
    chk.addEventListener("change", (ev) => {
      const id = Number(ev.target.value);
      if (ev.target.checked) selectedIds.add(id);
      else selectedIds.delete(id);
      syncSelectionDOM();
    });
  });

  document.querySelectorAll(".btn-restore-one").forEach((btn) => {
    btn.addEventListener("click", () => restoreSingleItem(Number(btn.getAttribute("data-id"))));
  });
  document.querySelectorAll(".btn-del-one").forEach((btn) => {
    btn.addEventListener("click", () => approveSingleItem(Number(btn.getAttribute("data-id"))));
  });
  document.querySelectorAll(".btn-dismiss-one").forEach((btn) => {
    btn.addEventListener("click", () => dismissSingleItem(Number(btn.getAttribute("data-id"))));
  });

  if (deleteHasMore) {
    moreWrap.classList.remove("hidden");
    moreBtn.textContent = `載入更多相片（已顯示 ${loadedDeleteItems.length} / 共 ${deleteTotal} 項）`;
  } else {
    moreWrap.classList.add("hidden");
  }

  syncSelectionDOM();
}

function syncSelectionDOM() {
  document.querySelectorAll(".del-item-chk").forEach((chk) => {
    const id = Number(chk.value);
    chk.checked = selectedIds.has(id);
  });
  document.querySelectorAll(".del-photo-card").forEach((card) => {
    const id = Number(card.getAttribute("data-del-id"));
    card.classList.toggle("is-selected", selectedIds.has(id));
  });
  document.querySelectorAll("#del-queue-tbody tr[data-del-id]").forEach((row) => {
    const id = Number(row.getAttribute("data-del-id"));
    row.classList.toggle("row-selected", selectedIds.has(id));
  });
  const actionableIds = loadedDeleteItems.filter(isActionable).map((d) => Number(d.del_id));
  const masterChk = $("del-list-select-all");
  if (masterChk) {
    masterChk.checked = actionableIds.length > 0 && actionableIds.every((id) => selectedIds.has(id));
  }
  updateBatchBar();
}

function updateBatchBar() {
  const bar = $("del-batch-bar");
  const cnt = $("del-selected-count");
  if (!bar || !cnt) return;
  cnt.textContent = String(selectedIds.size);
  bar.classList.toggle("hidden", selectedIds.size === 0);
}

function renderPushQueueTable(items) {
  const tbody = $("queue-tbody");
  if (!tbody) return;
  tbody.innerHTML = items.length
    ? items
        .map((q) => {
          const typeHtml = q.is_modification
            ? `<span class="badge warn">改相並存 (v${Number(q.revision_num || 2)})</span>`
            : `<span class="badge info">新增上傳</span>`;
          const stCls =
            q.status === "completed" ? "ok" : q.status === "failed" ? "err" : "info";
          return `<tr>
            <td class="num">#${Number(q.queue_id)}</td>
            <td>${typeHtml}</td>
            <td title="${esc(q.primary_rel_path || "")}"><strong>${esc(q.primary_filename)}</strong> (${fmtBytes(q.primary_size)})</td>
            <td>${q.companion_filename ? esc(q.companion_filename) : `<span class="muted">—</span>`}</td>
            <td>${originBadge(q.origin_source)}</td>
            <td><span class="badge ${stCls}" title="${esc(q.last_error || "")}">${esc(q.status)}</span></td>
            <td class="muted num">${esc(fmtShortTime(q.updated_at || q.created_at))}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="7" class="muted">目前冇待上傳或已回推嘅項目</td></tr>`;
}
