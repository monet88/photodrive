/* PhotoDrive modular frontend extension (loaded as classic script before app.js). */
(function () {
  "use strict";

  let _ctx = null;
  let _state = null;
  let _settings = null;
  const _registeredModals = [];
  let _toastTimer = null;

  function showToast(message, kind = "info", durationMs = 5000) {
    if (!message) return;
    let container = document.getElementById("photodriveToastContainer");
    if (!container) {
      container = document.createElement("div");
      container.id = "photodriveToastContainer";
      container.className = "pd-toast-container";
      document.body.appendChild(container);
    }
    const toast = document.createElement("div");
    toast.className = `pd-toast pd-toast-${kind}`;
    toast.textContent = String(message);
    container.appendChild(toast);
    if (_toastTimer) clearTimeout(_toastTimer);
    setTimeout(() => {
      toast.classList.add("pd-toast-leave");
      setTimeout(() => toast.remove(), 220);
    }, durationMs);
  }

  function syncAutoShareCheckboxes(checked, syncBackend = false) {
    const val = Boolean(checked);
    const expCb = document.getElementById("expAutoShareCheck");
    const qCb = document.getElementById("queueAutoShareCheck");
    if (expCb && expCb.checked !== val) expCb.checked = val;
    if (qCb && qCb.checked !== val) qCb.checked = val;
    if (syncBackend && window.pywebview?.api?.gallery_set_auto_share_opt_out) {
      window.pywebview.api.gallery_set_auto_share_opt_out(val).catch(() => {});
    }
  }

  function mountAutoShareControls(settings) {
    const enabled = settings?.auto_copy_share_link !== false;

    // 1. Settings modal toggle
    const checksWrap = document.querySelector("#settingsModal .checkbox-col");
    if (checksWrap && !document.getElementById("settingAutoCopyShareLinkCheck")) {
      const lbl = document.createElement("label");
      lbl.className = "checkbox-label";
      lbl.innerHTML =
        '<input type="checkbox" id="settingAutoCopyShareLinkCheck" />' +
        "<span>Tự động bật chia sẻ &amp; copy Client Share Link sau khi tải lên xong</span>";
      checksWrap.appendChild(lbl);
    }
    const settingCb = document.getElementById("settingAutoCopyShareLinkCheck");
    if (settingCb) settingCb.checked = enabled;

    // 2. Explorer toolbar one-click per-upload opt-out checkbox
    const toolbar = document.querySelector(".explorer-toolbar");
    if (toolbar && !document.getElementById("expAutoShareCheck")) {
      const lbl = document.createElement("label");
      lbl.className = "exp-autoshare-toggle";
      lbl.title = "Tự động bật chia sẻ và copy Client Share Link khi tải lên hoàn tất";
      lbl.innerHTML =
        '<input type="checkbox" id="expAutoShareCheck" />' +
        "<span>Auto-copy Share Link</span>";
      const spacer = toolbar.querySelector(".exp-cmd-spacer");
      if (spacer) {
        toolbar.insertBefore(lbl, spacer);
      } else {
        toolbar.appendChild(lbl);
      }
      const cb = document.getElementById("expAutoShareCheck");
      cb.addEventListener("change", () => syncAutoShareCheckboxes(cb.checked, true));
    }

    // 3. Mirrored checkbox in Upload Queue header
    const qActions = document.querySelector("#uploadQueueCard .card-header-actions");
    if (qActions && !document.getElementById("queueAutoShareCheck")) {
      const lbl = document.createElement("label");
      lbl.className = "queue-autoshare-toggle";
      lbl.title = "Tự động bật chia sẻ và copy Client Share Link khi tải lên hoàn tất";
      lbl.innerHTML =
        '<input type="checkbox" id="queueAutoShareCheck" />' +
        "<span>Auto-copy link</span>";
      qActions.insertBefore(lbl, qActions.firstChild);
      const qCb = document.getElementById("queueAutoShareCheck");
      qCb.addEventListener("change", () => syncAutoShareCheckboxes(qCb.checked, true));
    }

    syncAutoShareCheckboxes(enabled, true);
  }

  // --- 1. Bootstrap & Settings Sync ---
  function onInit(state, settings, ctx) {
    _state = state || {};
    _settings = settings || {};
    _ctx = ctx || null;
    if (_ctx && typeof _ctx.registerModal === "function") {
      _registeredModals.forEach((id) => _ctx.registerModal(id));
    }
    mountAutoShareControls(_settings);
  }

  function onSaveSettings(settings) {
    if (settings && typeof settings === "object") {
      const settingCb = document.getElementById("settingAutoCopyShareLinkCheck");
      if (settingCb) {
        settings.auto_copy_share_link = Boolean(settingCb.checked);
      }
      _settings = settings;
      syncAutoShareCheckboxes(_settings.auto_copy_share_link !== false, true);
    }
  }

  function syncSettings(patch) {
    if (!patch || typeof patch !== "object") return _settings;
    if (_ctx && typeof _ctx.syncSettings === "function") {
      _settings = _ctx.syncSettings(patch);
      return _settings;
    }
    if (_settings && typeof _settings === "object") {
      Object.assign(_settings, patch);
    }
    return _settings;
  }

  function registerModal(id) {
    if (!id) return;
    if (!_registeredModals.includes(id)) {
      _registeredModals.push(id);
    }
    if (_ctx && typeof _ctx.registerModal === "function") {
      _ctx.registerModal(id);
    }
  }

  // --- 2. Backend Events & Account Switching ---
  function onBackendEvent(type, payload) {
    if (type === "upload_auto_shared" && payload && typeof payload === "object") {
      if (payload.ok) {
        const count = Number(payload.count || 1);
        const firstLink = payload.links?.[0]?.link || payload.text || "";
        let msg =
          count > 1
            ? `Đã copy ${count} Client Share Link vào Clipboard.`
            : `Đã copy Client Share Link: ${firstLink}`;
        if (payload.permission_warning) {
          msg += " (Shared Drive hạn chế quyền — đã copy link hiện có)";
        }
        showToast(msg, payload.permission_warning ? "warn" : "success");
      } else if (payload.skipped_partial) {
        showToast(
          `Tải lên có ${payload.failed_files || 1} file lỗi — đã bỏ qua tự động copy Client Share Link.`,
          "warn"
        );
      } else if (payload.error) {
        showToast(`Không thể tạo Client Share Link: ${payload.error}`, "warn");
      }
    }
  }

  function onAccountChanged(_newEmail, _prevEmail) {
    // Extended by downstream PhotoDrive slices.
  }

  // --- 3. Public Extension Contracts ---
  window.PhotoDriveHooks = {
    onInit,
    onSaveSettings,
    onBackendEvent,
    onAccountChanged,
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
    showToast,
    getAutoCopyShareNext: () => {
      const cb = document.getElementById("expAutoShareCheck");
      if (cb) return Boolean(cb.checked);
      return _settings?.auto_copy_share_link !== false;
    },
  };
})();
