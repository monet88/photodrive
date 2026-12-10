/* PhotoDrive modular frontend extension (loaded as classic script before app.js). */
(function () {
  "use strict";

  let _ctx = null;
  let _state = null;
  let _settings = null;
  const _registeredModals = [];

  const FOLDER_SVG = `<svg viewBox="0 0 64 52" width="52" height="44"><path d="M4 10C4 6.7 6.7 4 10 4H24L29 10H54C57.3 10 60 12.7 60 16V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V10Z" fill="#f59e0b"/><path d="M4 16H60V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V16Z" fill="#fbbf24"/></svg>`;
  const SHARED_FOLDER_SVG = `<svg viewBox="0 0 64 52" width="52" height="44"><path d="M4 10C4 6.7 6.7 4 10 4H24L29 10H54C57.3 10 60 12.7 60 16V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V10Z" fill="#f59e0b"/><path d="M4 16H60V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V16Z" fill="#fbbf24"/><circle cx="32" cy="27" r="4.5" fill="#78350f"/><path d="M22.5 41.5C22.5 36.6 26.8 33.5 32 33.5C37.2 33.5 41.5 36.6 41.5 41.5V43H22.5V41.5Z" fill="#78350f"/></svg>`;
  const MINI_SHARED_FOLDER_SVG = `<svg viewBox="0 0 24 20" width="20" height="17" style="flex-shrink:0"><path d="M2 4C2 2.9 2.9 2 4 2H9L11 4H20C21.1 4 22 4.9 22 6V16C22 17.1 21.1 18 20 18H4C2.9 18 2 17.1 2 16V4Z" fill="#f59e0b"/><circle cx="12" cy="10" r="2" fill="#78350f"/><path d="M8.5 15.5C8.5 13.7 10 12.6 12 12.6C14 12.6 15.5 13.7 15.5 15.5V16H8.5V15.5Z" fill="#78350f"/></svg>`;
  const FILE_SVG = `<svg viewBox="0 0 48 56" width="42" height="48"><path d="M8 4H30L40 14V50C40 52.2 38.2 54 36 54H8C5.8 54 4 52.2 4 50V8C4 5.8 5.8 4 8 4Z" fill="#1e293b" stroke="#475569" stroke-width="2"/><path d="M30 4V14H40" fill="#334155"/></svg>`;

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function normalizeAccountKey(email) {
    const raw = String(email || (_state && _state.auth && _state.auth.email) || "")
      .trim()
      .toLowerCase();
    const cleaned = raw.replace(/[^a-zA-Z0-9._@-]+/g, "_");
    return cleaned || "default";
  }

  function buildProxyImageUrl(it, size = 400, accountEmail = "") {
    if (!it || !it.id) return "";
    const proxy = _state && _state.gallery_proxy;
    if (proxy && proxy.base_url && proxy.token) {
      const acct = normalizeAccountKey(accountEmail);
      const ver = it.thumbnailVersion || it.modifiedTimeRaw || "";
      return `${proxy.base_url}/v1/${encodeURIComponent(proxy.token)}/img/${encodeURIComponent(acct)}/${encodeURIComponent(it.id)}?s=${Number(size) || 400}&v=${encodeURIComponent(ver)}`;
    }
    return it.thumbnailLink || "";
  }

  function renderThumbHtml(it, isSmall = false, accountEmail = "") {
    if (it.is_folder) {
      if (isSmall) {
        return it.shared ? MINI_SHARED_FOLDER_SVG : `<span style="font-size:18px;">📁</span>`;
      }
      return it.shared ? SHARED_FOLDER_SVG : FOLDER_SVG;
    }
    if (it.thumbnailLink) {
      const cls = isSmall ? "details-thumb" : "exp-thumb-img";
      const src = buildProxyImageUrl(it, 400, accountEmail);
      // Omit crossorigin so no-CORS <img> loads succeed from file:// on WebView2 and WKWebView.
      return `<img src="${escapeHtml(src)}" class="${cls}" draggable="false" loading="lazy" onerror="this.style.display='none'" />`;
    }
    return isSmall ? `<span class="pd-no-thumb" style="font-size:16px;">📄</span>` : FILE_SVG;
  }

  function formatCacheStats(stats) {
    const usedMb = ((Number(stats && stats.used_bytes) || 0) / (1024 * 1024)).toFixed(1);
    const maxMb = Number(stats && stats.max_mb) || (_settings && _settings.pixel_cache_max_mb) || 150;
    const count = Number(stats && stats.count) || 0;
    return `Đang dùng: ${usedMb} MB / ${maxMb} MB (${count} mục)`;
  }

  async function refreshPixelCacheStats() {
    const label = document.getElementById("pdPixelCacheUsageText");
    if (!label || !window.pywebview?.api?.gallery_pixel_cache_stats) return;
    try {
      const res = await window.pywebview.api.gallery_pixel_cache_stats();
      if (res && res.ok !== false) {
        label.textContent = formatCacheStats(res);
      }
    } catch (_err) {
      // Ignore transient bridge errors
    }
  }

  function mountPixelCacheSettings() {
    const body = document.querySelector("#settingsModal .modal-body");
    if (!body || document.getElementById("pdPixelCacheSection")) return;

    const section = document.createElement("div");
    section.className = "modal-section pd-pixel-cache-settings";
    section.id = "pdPixelCacheSection";
    const currentMax = Math.max(100, Math.min(200, Number((_settings && _settings.pixel_cache_max_mb) || 150)));
    section.innerHTML = `
      <div class="field-label">PIXEL CACHE (ẢNH XEM TRƯỚC CỤC BỘ)</div>
      <div class="pd-pixel-cache-row">
        <div class="pd-pixel-cache-limit">
          <span class="pd-pixel-cache-sublabel">Giới hạn (100–200 MB)</span>
          <input type="number" id="pdPixelCacheMaxMbInput" class="text-input" min="100" max="200" step="10" value="${currentMax}" />
        </div>
        <button type="button" class="btn-secondary btn-sm" id="pdClearPixelCacheBtn">Xoá Pixel Cache</button>
      </div>
      <div class="cred-hint" id="pdPixelCacheUsageText">${formatCacheStats({ used_bytes: 0, max_mb: currentMax, count: 0 })}</div>
    `;
    body.appendChild(section);

    const clearBtn = document.getElementById("pdClearPixelCacheBtn");
    if (clearBtn) {
      clearBtn.addEventListener("click", async () => {
        if (!window.pywebview?.api?.gallery_clear_pixel_cache) return;
        const res = await window.pywebview.api.gallery_clear_pixel_cache();
        const label = document.getElementById("pdPixelCacheUsageText");
        if (label && res && res.ok !== false) {
          label.textContent = formatCacheStats(res);
        }
      });
    }

    const settingsBtn = document.getElementById("settingsBtn");
    if (settingsBtn) {
      settingsBtn.addEventListener("click", () => {
        const input = document.getElementById("pdPixelCacheMaxMbInput");
        if (input && _settings) {
          input.value = String(Math.max(100, Math.min(200, Number(_settings.pixel_cache_max_mb || 150))));
        }
        refreshPixelCacheStats();
      });
    }
  }

  // --- 1. Bootstrap & Settings Sync ---
  function onInit(state, settings, ctx) {
    _state = state || {};
    _settings = settings || {};
    _ctx = ctx || null;
    if (_ctx && typeof _ctx.registerModal === "function") {
      _registeredModals.forEach((id) => _ctx.registerModal(id));
    }
    mountPixelCacheSettings();
    refreshPixelCacheStats();
  }

  function onSaveSettings(settings) {
    if (settings && typeof settings === "object") {
      const modal = document.getElementById("settingsModal");
      const input = document.getElementById("pdPixelCacheMaxMbInput");
      if (input && modal && !modal.classList.contains("hidden")) {
        const clamped = Math.max(100, Math.min(200, Number(input.value || 150) || 150));
        input.value = String(clamped);
        settings.pixel_cache_max_mb = clamped;
      }
      _settings = settings;
    }
  }

  function syncSettings(patch) {
    if (!patch || typeof patch !== "object") return _settings;
    if (_ctx && typeof _ctx.syncSettings === "function") {
      _settings = _ctx.syncSettings(patch);
    } else if (_settings && typeof _settings === "object") {
      Object.assign(_settings, patch);
    }
    if (patch.pixel_cache_max_mb !== undefined) {
      const input = document.getElementById("pdPixelCacheMaxMbInput");
      if (input) {
        input.value = String(Math.max(100, Math.min(200, Number(patch.pixel_cache_max_mb || 150) || 150)));
      }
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
  function onBackendEvent(_type, _payload) {
    // Extended by downstream PhotoDrive slices.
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
    renderThumbHtml,
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
    buildProxyImageUrl,
    refreshPixelCacheStats,
  };
})();