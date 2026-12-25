/* Shared UI Utilities, Stacked Toast Notifications, Theme Switcher & Lightbox */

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

/* --- High-Res Lightbox Modal Controller --- */
let lbItems = [];
let lbIndex = 0;

export function initLightbox() {
  const modal = $("lightbox-modal");
  if (!modal) return;

  const close = () => {
    modal.classList.add("hidden");
    const img = $("lb-image");
    if (img) img.src = "";
  };

  $("btn-lb-close").addEventListener("click", close);
  $("lightbox-backdrop").addEventListener("click", close);
  $("btn-lb-prev").addEventListener("click", () => stepLightbox(-1));
  $("btn-lb-next").addEventListener("click", () => stepLightbox(1));

  document.addEventListener("keydown", (ev) => {
    if (modal.classList.contains("hidden")) return;
    if (ev.key === "Escape") close();
    else if (ev.key === "ArrowLeft") stepLightbox(-1);
    else if (ev.key === "ArrowRight") stepLightbox(1);
  });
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

  const showNav = lbItems.length > 1;
  $("btn-lb-prev").classList.toggle("hidden", !showNav);
  $("btn-lb-next").classList.toggle("hidden", !showNav);
}
