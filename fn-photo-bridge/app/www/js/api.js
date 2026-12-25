/* Relative-Path HTTP Client with PIN Session & CSRF JSON Headers */

import { $ } from "./utils.js";

let adminPin = sessionStorage.getItem("pb_admin_pin") || "";

export function setAdminPin(pin) {
  adminPin = (pin || "").trim();
  if (adminPin) {
    sessionStorage.setItem("pb_admin_pin", adminPin);
  } else {
    sessionStorage.removeItem("pb_admin_pin");
  }
}

export function toRelativeUrl(path) {
  return String(path || "").replace(/^\/+/, "");
}

export async function api(path, opts = {}) {
  const relPath = toRelativeUrl(path);
  const headers = Object.assign({ Accept: "application/json" }, opts.headers || {});
  if (adminPin) headers["X-Admin-Pin"] = adminPin;

  const method = String(opts.method || "GET").toUpperCase();
  const reqOpts = Object.assign({ credentials: "same-origin" }, opts);
  if (reqOpts.body && typeof reqOpts.body === "object") {
    headers["Content-Type"] = "application/json";
    reqOpts.body = JSON.stringify(reqOpts.body);
  } else if (method === "POST" && reqOpts.body === undefined) {
    headers["Content-Type"] = "application/json";
    reqOpts.body = "{}";
  }
  reqOpts.headers = headers;

  const resp = await fetch(relPath, reqOpts);
  const data = await resp.json().catch(() => ({}));
  if ((resp.status === 401 || resp.status === 429) && data.pin_required) {
    if (resp.status === 401 && adminPin) {
      setAdminPin("");
    }
    const banner = $("pin-banner");
    if (banner) banner.classList.remove("hidden");
    throw new Error(data.error || "需要管理員 PIN 碼解鎖");
  }
  if (!resp.ok) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  const banner = $("pin-banner");
  if (banner) banner.classList.add("hidden");
  return data;
}
