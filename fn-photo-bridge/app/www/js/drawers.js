/* v0.5.0 Right-Side Slide-Over Settings Drawer & Google OAuth 3-Step Setup Wizard */

import { api, setAdminPin } from "./api.js";
import { $, esc, numInput, onClick, showToast } from "./utils.js";

let activeDrawerId = null;
let gpWizardStep = 1;
let onSettingsSaved = () => {};

export function isAnyDrawerOpen() {
  return Boolean(activeDrawerId);
}

export function initDrawers({ onSaved }) {
  if (typeof onSaved === "function") {
    onSettingsSaved = onSaved;
  }

  $("drawer-backdrop").addEventListener("click", closeAllDrawers);
  $("btn-close-settings-drawer").addEventListener("click", closeAllDrawers);
  $("btn-close-gp-wizard").addEventListener("click", closeAllDrawers);

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && activeDrawerId) {
      const lb = $("lightbox-modal");
      if (lb && !lb.classList.contains("hidden")) return;
      closeAllDrawers();
    }
  });

  // Segmented tabs inside Settings Drawer (Paths / iCloud Advanced / Logs)
  document.querySelectorAll(".drawer-seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchSettingsDrawerTab(btn.getAttribute("data-dtab") || "paths");
    });
  });

  // Stepper pills inside Google OAuth 3-Step Wizard Drawer
  document.querySelectorAll(".wiz-step-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      setGoogleWizardStep(Number(pill.getAttribute("data-step") || 1));
    });
  });

  $("cfg-icloud-mode").addEventListener("change", syncManagedFieldsVisibility);

  // Save Paths & Global Security Settings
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
      };
      if (pinVal) {
        payload.security = { admin_pin: pinVal };
      }
      await api("api/settings", { method: "POST", body: payload });
      if (pinVal) {
        setAdminPin(pinVal);
      }
      $("cfg-admin-pin").value = "";
      showToast("已儲存目錄與全局同步設定！");
      await onSettingsSaved(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-clear-pin", async () => {
    if (!window.confirm("確定清除 18680 端口管理員 PIN 碼？（飛牛桌面統一網關入口仍受飛牛系統登入保護）")) {
      return;
    }
    try {
      await api("api/settings", { method: "POST", body: { security: { clear_pin: true } } });
      setAdminPin("");
      $("cfg-admin-pin").value = "";
      showToast("已清除 18680 端口管理員 PIN！");
      await onSettingsSaved(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  // Save iCloud Advanced Params
  onClick("btn-save-ic-cfg", async () => {
    try {
      await saveICloudDrawerSettings();
      showToast("已儲存 iCloud 高級參數！");
      await onSettingsSaved(true);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-install-icloudpd", async () => {
    try {
      await saveICloudDrawerSettings();
      await api("api/icloud/install-venv", { method: "POST", body: {} });
      showToast("已喺背景開始安裝／更新 icloudpd，已自動切換至日誌分頁...");
      switchSettingsDrawerTab("logs");
      await onSettingsSaved(false);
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

  onClick("btn-refresh-ic-logs", async () => {
    await onSettingsSaved(false);
    showToast("已重新整理 icloudpd 進程日誌");
  });

  // Google OAuth 3-Step Wizard Actions
  onClick("btn-copy-redirect", async () => {
    const uri = $("gp-redirect-uri").value.trim();
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(uri);
        showToast("已複製 Redirect URI！");
      } else {
        $("gp-redirect-uri").select();
        document.execCommand("copy");
        showToast("已複製 Redirect URI！");
      }
    } catch (_err) {
      showToast("請手動選取並複製 Redirect URI");
    }
  });

  onClick("btn-gp-step1-next", async () => {
    try {
      const cid = $("gp-client-id").value.trim();
      if (!cid) {
        showToast("請先填寫 OAuth Client ID");
        return;
      }
      await saveGoogleWizardCredentials();
      showToast("憑證已儲存！請繼續第 2 步打開 Google 授權頁面。");
      await onSettingsSaved(true);
      setGoogleWizardStep(2);
    } catch (err) {
      showToast(err.message);
    }
  });

  onClick("btn-oauth-url", async () => {
    try {
      await saveGoogleWizardCredentials();
      const res = await api("api/google/oauth/start", { method: "POST", body: {} });
      const linkBox = $("gp-auth-link-box");
      linkBox.classList.remove("hidden");
      linkBox.innerHTML = `✅ 授權連結已產生！如新視窗被瀏覽器攔截，請直接點擊：<a href="${esc(res.auth_url)}" target="_blank" rel="noopener"><strong>喺新分頁打開 Google OAuth 授權頁面 ↗</strong></a><br><span class="muted">喺新分頁撳「允許」後，請點下方「已同意授權 ➔ 第 3 步」貼上回調網址。</span>`;
      const popup = window.open(res.auth_url, "_blank", "noopener");
      if (popup) {
        showToast("已開啟 Google 授權頁！同意權限後請撳「已同意授權 ➔ 第 3 步」。");
      } else {
        showToast("瀏覽器攔截咗自動彈窗，請直接點擊抽屜內嘅藍色授權連結 ↗");
      }
    } catch (err) {
      showToast(err.message);
    }
  });

  $("btn-gp-step2-back").addEventListener("click", () => setGoogleWizardStep(1));
  $("btn-gp-step2-next").addEventListener("click", () => setGoogleWizardStep(3));
  $("btn-gp-step3-back").addEventListener("click", () => setGoogleWizardStep(2));

  onClick("btn-oauth-exchange", async () => {
    const val = $("gp-paste-url").value.trim();
    if (!val) {
      showToast("請貼上瀏覽器跳轉後網址列嘅完整回調 URL");
      return;
    }
    try {
      await api("api/google/oauth/exchange", { method: "POST", body: { code_or_url: val } });
      $("gp-paste-url").value = "";
      showToast("✅ Google Photos 授權綁定成功！");
      closeAllDrawers();
      await onSettingsSaved(true);
    } catch (err) {
      showToast(err.message);
    }
  });
}

export function openSettingsDrawer(tab = "paths") {
  closeAllDrawers();
  activeDrawerId = "settings-drawer";
  switchSettingsDrawerTab(tab);
  $("drawer-backdrop").classList.remove("hidden");
  $("settings-drawer").classList.remove("hidden");
}

export function openGoogleWizardDrawer(startStep = 1) {
  closeAllDrawers();
  activeDrawerId = "gp-wizard-drawer";
  setGoogleWizardStep(startStep);
  $("drawer-backdrop").classList.remove("hidden");
  $("gp-wizard-drawer").classList.remove("hidden");
}

export function closeAllDrawers() {
  activeDrawerId = null;
  $("drawer-backdrop").classList.add("hidden");
  $("settings-drawer").classList.add("hidden");
  $("gp-wizard-drawer").classList.add("hidden");
}

function switchSettingsDrawerTab(tab) {
  document.querySelectorAll(".drawer-seg-btn").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-dtab") === tab);
  });
  document.querySelectorAll(".drawer-tab-pane").forEach((p) => {
    p.classList.toggle("active", p.id === `dtab-${tab}`);
  });
}

function setGoogleWizardStep(step) {
  gpWizardStep = Math.max(1, Math.min(3, Number(step) || 1));
  document.querySelectorAll(".wiz-step-pill").forEach((p) => {
    const s = Number(p.getAttribute("data-step") || 1);
    p.classList.toggle("active", s === gpWizardStep);
    p.classList.toggle("done", s < gpWizardStep);
  });
  $("gp-wiz-step-1").classList.toggle("hidden", gpWizardStep !== 1);
  $("gp-wiz-step-2").classList.toggle("hidden", gpWizardStep !== 2);
  $("gp-wiz-step-3").classList.toggle("hidden", gpWizardStep !== 3);
}

function syncManagedFieldsVisibility() {
  const mode = $("cfg-icloud-mode").value;
  $("drawer-managed-fields").classList.toggle("hidden", mode !== "managed_cli");
}

export async function saveICloudDrawerSettings() {
  await api("api/settings", {
    method: "POST",
    body: {
      icloud_pull_mode: $("cfg-icloud-mode").value,
      icloud_managed: {
        apple_id: $("ic-apple-id").value.trim(),
        recent_limit: numInput("ic-recent-limit", 0, 0, 10000000),
        pypi_mirror: $("ic-pypi-mirror").value.trim() || "https://pypi.org/simple",
        adp_web_access: $("ic-adp").checked,
        include_hidden_album: $("ic-include-hidden").checked,
      },
      icloud_bidirectional: {
        delete_circuit_breaker: numInput("bidir-cb-limit", 15, 1, 500),
      },
      icloud_push_agent: {
        enabled: $("p2-agent-enabled").checked,
      },
    },
  });
}

async function saveGoogleWizardCredentials() {
  await api("api/settings", {
    method: "POST",
    body: {
      google_oauth: {
        client_id: $("gp-client-id").value.trim(),
        client_secret: $("gp-client-secret").value.trim(),
        redirect_uri: $("gp-redirect-uri").value.trim(),
      },
    },
  });
  $("gp-client-secret").value = "";
}

export function hydrateDrawers(cfg = {}, fnosPaths = {}, authCtx = {}) {
  // 1) Paths & Security
  $("cfg-icloud-dir").value = cfg.icloud_watch_dir || "";
  $("cfg-gphotos-dir").value = cfg.google_import_dir || "";
  $("cfg-fnos-dirs").value = (cfg.fnos_photo_dirs || []).join("\n");
  $("cfg-live-policy").value = cfg.live_photo_policy || "photo_only";
  $("cfg-interval").value = cfg.sync_interval_min || 60;
  $("cfg-auto-sync").checked = cfg.auto_sync_enabled !== false;

  const sec = cfg.security || {};
  const hasPin = Boolean(sec.has_pin);
  $("btn-clear-pin").classList.toggle("hidden", !hasPin);
  $("pin-status-hint").textContent = hasPin ? "（目前已啟用 PIN 保護）" : "（目前未設 PIN）";
  $("pin-gateway-note").textContent = authCtx.via_gateway
    ? `🛡️ 目前正透過飛牛統一網關安全連線（用戶：${authCtx.gateway_username || authCtx.gateway_uid || "已登入"}），免輸入 PIN；下方 PIN 僅用於保護 18680 後備端口。`
    : "此 PIN 用於保護局域網 18680 直接端口訪問；若由飛牛桌面統一網關打開，系統會自動沿用飛牛登入態。";

  const allPaths = []
    .concat(fnosPaths.accessible_paths || [])
    .concat(fnosPaths.share_paths || []);
  const chipsEl = $("fnos-path-chips");
  if (!allPaths.length) {
    chipsEl.innerHTML = `<span class="muted">目前未偵測到額外授權路徑（可去飛牛「應用中心 → 設置 → 授權目錄」勾選相冊資料夾）</span>`;
  } else {
    chipsEl.innerHTML = allPaths
      .map((p) => `<button type="button" class="chip" data-path="${esc(p)}">${esc(p)}</button>`)
      .join("");
    chipsEl.querySelectorAll(".chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.getAttribute("data-path");
        const targetField = $("chip-target-select").value;
        if (targetField === "icloud") {
          $("cfg-icloud-dir").value = p;
          showToast(`已填入 iCloud 目錄：${p}`);
        } else if (targetField === "gphotos") {
          $("cfg-gphotos-dir").value = p;
          showToast(`已填入 Google 匯入目錄：${p}`);
        } else {
          const cur = $("cfg-fnos-dirs").value.trim();
          const lines = cur ? cur.split("\n").map((x) => x.trim()) : [];
          if (!lines.includes(p)) {
            lines.push(p);
            $("cfg-fnos-dirs").value = lines.join("\n");
            showToast(`已加入飛牛相冊目錄：${p}`);
          }
        }
      });
    });
  }

  // 2) iCloud Advanced
  $("cfg-icloud-mode").value = cfg.icloud_pull_mode || "external_folder";
  syncManagedFieldsVisibility();
  const icm = cfg.icloud_managed || {};
  $("ic-apple-id").value = icm.apple_id || "";
  $("ic-recent-limit").value = icm.recent_limit != null ? icm.recent_limit : 0;
  $("ic-pypi-mirror").value = icm.pypi_mirror || "https://pypi.org/simple";
  $("ic-adp").checked = Boolean(icm.adp_web_access);
  $("ic-include-hidden").checked = Boolean(icm.include_hidden_album);

  const bidir = cfg.icloud_bidirectional || {};
  $("bidir-cb-limit").value =
    bidir.delete_circuit_breaker != null ? bidir.delete_circuit_breaker : 15;

  const p2 = cfg.icloud_push_agent || {};
  $("p2-agent-enabled").checked = Boolean(p2.enabled);
  $("p2-agent-token").value = p2.agent_token || "";
  updateCurlPreview(p2.agent_token || "<TOKEN>");

  // 3) Google OAuth 3-Step Wizard
  const gp = cfg.google_oauth || {};
  $("gp-client-id").value = gp.client_id || "";
  $("gp-secret-hint").textContent = gp.client_secret_masked ? `(已儲存 ${gp.client_secret_masked})` : "";
  $("gp-redirect-uri").value = gp.redirect_uri || "http://localhost:18680/oauth/google/callback";
}

function updateCurlPreview(token) {
  const isGatewayPath = window.location.pathname.includes("/app/fn-photo-bridge");
  const origin = isGatewayPath
    ? `http://${window.location.hostname || "NAS_IP"}:18680`
    : window.location.origin;
  $("p2-curl-example").textContent =
    `# 1) 拉取待補推任務：\n` +
    `curl -H "Authorization: Bearer ${token}" "${origin}/api/v1/agent/icloud/pending?limit=5"\n\n` +
    `# 2) 下載原檔：\n` +
    `curl -OJ -H "Authorization: Bearer ${token}" "${origin}/api/v1/agent/icloud/file/<ASSET_ID>"\n\n` +
    `# 3) 回報 ACK：\n` +
    `curl -X POST -H "Authorization: Bearer ${token}" -H "Content-Type: application/json" \\\n` +
    `  -d '{"queue_id": 1, "success": true, "icloud_local_identifier": "UUID/L0/001"}' \\\n` +
    `  "${origin}/api/v1/agent/icloud/ack"`;
}
