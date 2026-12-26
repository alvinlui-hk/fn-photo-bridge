/* Shared UI Utilities, Stacked Toast Notifications, Theme Switcher & Touch/Keyboard Lightbox */

export const $ = (id) => document.getElementById(id);

export function esc(s) {
  const d = document.createElement("div");
  d.textContent = s == null ? "" : String(s);
  return d.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

export function fmtBytes(bytes) {
  const b = Number(bytes || 0);
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function fmtDuration(sec) {
  const n = Number(sec);
  if (!Number.isFinite(n) || n <= 0) return "";
  const total = Math.max(1, Math.round(n));
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function fmtShortTime(isoStr) {
  if (!isoStr) return "—";
  const s = String(isoStr).trim();
  const d = new Date(s);
  if (!Number.isNaN(d.getTime())) {
    const yyyy = d.getFullYear();
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const dd = String(d.getDate()).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${yyyy}-${mm}-${dd} ${hh}:${mi}`;
  }
  return s.replace("T", " ").slice(0, 16);
}

export function fmtEpochNs(nsVal) {
  const ns = Number(nsVal || 0);
  if (!Number.isFinite(ns) || ns <= 0) return "";
  const ms = ns > 1e15 ? Math.round(ns / 1e6) : ns > 1e12 ? Math.round(ns) : Math.round(ns * 1000);
  const d = new Date(ms);
  if (Number.isNaN(d.getTime())) return "";
  return fmtShortTime(d.toISOString());
}

export function extractFolderLabel(relPath) {
  const raw = String(relPath || "").replace(/\\/g, "/").trim();
  if (!raw || !raw.includes("/")) return "根目錄";
  return raw.slice(0, raw.lastIndexOf("/")) || "根目錄";
}

export function numInput(id, def, min, max) {
  const el = $(id);
  const n = Number(el ? el.value : NaN);
  if (!Number.isFinite(n)) return def;
  return Math.min(max, Math.max(min, Math.round(n)));
}

export function onClick(id, handler) {
  const btn = $(id);
  if (!btn) return;
  btn.addEventListener("click", async (ev) => {
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      await handler(ev);
    } finally {
      btn.disabled = false;
    }
  });
}

export function showToast(msg, durationMs = 3800) {
  const stack = $("toast-stack");
  if (!stack) return;
  const item = document.createElement("div");
  item.className = "toast-item";
  item.textContent = msg;
  stack.appendChild(item);
  setTimeout(() => {
    item.remove();
  }, durationMs);
}

/* --- Theme Switcher (Strictly Light Mode Default) --- */
const THEME_KEY = "pb_ui_theme";

export function initTheme() {
  const saved = localStorage.getItem(THEME_KEY);
  const initial = saved === "dark" ? "dark" : "light";
  applyTheme(initial);

  const btn = $("btn-theme-toggle");
  if (btn) {
    btn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "light";
      const next = cur === "dark" ? "light" : "dark";
      localStorage.setItem(THEME_KEY, next);
      applyTheme(next);
    });
  }
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  const icon = $("theme-icon");
  if (icon) {
    icon.textContent = theme === "dark" ? "🌙" : "☀️";
  }
}

/* --- High-Res Lightbox Modal Controller (Keyboard + Mobile Touch Swipe) --- */
let lbItems = [];
let lbIndex = 0;
let touchStartX = null;
let touchStartY = null;

export function closeLightbox() {
  const modal = $("lightbox-modal");
  if (!modal) return;
  modal.classList.add("hidden");
  const img = $("lb-image");
  if (img) img.removeAttribute("src");
}

export function initLightbox() {
  const modal = $("lightbox-modal");
  if (!modal) return;

  $("btn-lb-close").addEventListener("click", closeLightbox);
  $("lightbox-backdrop").addEventListener("click", closeLightbox);
  $("btn-lb-prev").addEventListener("click", () => stepLightbox(-1));
  $("btn-lb-next").addEventListener("click", () => stepLightbox(1));

  document.addEventListener("keydown", (ev) => {
    if (modal.classList.contains("hidden")) return;
    if (ev.key === "Escape") closeLightbox();
    else if (ev.key === "ArrowLeft") stepLightbox(-1);
    else if (ev.key === "ArrowRight") stepLightbox(1);
  });

  // Mobile / tablet horizontal swipe gesture for prev / next photo navigation
  modal.addEventListener(
    "touchstart",
    (ev) => {
      if (!ev.touches || ev.touches.length !== 1) {
        touchStartX = null;
        return;
      }
      touchStartX = ev.touches[0].clientX;
      touchStartY = ev.touches[0].clientY;
    },
    { passive: true }
  );

  modal.addEventListener(
    "touchend",
    (ev) => {
      if (touchStartX == null || !ev.changedTouches || !ev.changedTouches.length) return;
      const dx = ev.changedTouches[0].clientX - touchStartX;
      const dy = ev.changedTouches[0].clientY - (touchStartY || 0);
      touchStartX = null;
      touchStartY = null;
      if (Math.abs(dx) >= 42 && Math.abs(dx) > Math.abs(dy) * 1.25) {
        stepLightbox(dx < 0 ? 1 : -1);
      }
    },
    { passive: true }
  );
}

export function openLightbox(items, startIndex = 0) {
  if (!Array.isArray(items) || !items.length) return;
  lbItems = items;
  lbIndex = Math.max(0, Math.min(items.length - 1, startIndex));
  renderLightboxSlide();
  $("lightbox-modal").classList.remove("hidden");
}

function stepLightbox(delta) {
  if (!lbItems.length) return;
  lbIndex = (lbIndex + delta + lbItems.length) % lbItems.length;
  renderLightboxSlide();
}

function renderLightboxSlide() {
  const item = lbItems[lbIndex];
  if (!item) return;
  $("lb-image").src = item.lgUrl;
  $("lb-filename").textContent = item.filename || "Media";
  $("lb-badges").innerHTML = item.badgesHtml || "";
  $("lb-meta").textContent = `${lbIndex + 1} / ${lbItems.length} · ${item.metaText || ""}`;

  const actWrap = $("lb-actions");
  if (actWrap) {
    actWrap.innerHTML = "";
    if (typeof item.onRestore === "function" || typeof item.onDelete === "function") {
      actWrap.classList.remove("hidden");
      if (typeof item.onRestore === "function") {
        const bRes = document.createElement("button");
        bRes.type = "button";
        bRes.className = "btn small";
        bRes.textContent = "↩️ 救回飛牛";
        bRes.addEventListener("click", async () => {
          bRes.disabled = true;
          try {
            const ok = await item.onRestore();
            if (ok !== false) closeLightbox();
          } finally {
            bRes.disabled = false;
          }
        });
        actWrap.appendChild(bRes);
      }
      if (typeof item.onDelete === "function") {
        const bDel = document.createElement("button");
        bDel.type = "button";
        bDel.className = "btn danger small";
        bDel.textContent = "🗑️ 刪 iCloud";
        bDel.addEventListener("click", async () => {
          bDel.disabled = true;
          try {
            const ok = await item.onDelete();
            if (ok !== false) closeLightbox();
          } finally {
            bDel.disabled = false;
          }
        });
        actWrap.appendChild(bDel);
      }
    } else {
      actWrap.classList.add("hidden");
    }
  }

  const showNav = lbItems.length > 1;
  $("btn-lb-prev").classList.toggle("hidden", !showNav);
  $("btn-lb-next").classList.toggle("hidden", !showNav);
}
