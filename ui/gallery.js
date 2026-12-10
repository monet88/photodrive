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

  // --- Undo Trash Toast State ---
  let _undoState = null; // { items, ids, accountEmail, snapshotById, expiresAt }
  let _undoTimerId = null;
  let _infoTimerId = null;
  let _undoInFlight = false;
  const _recentSnapshots = new Map(); // id -> item object

  function ensureUndoToastEl() {
    let el = document.getElementById("pdUndoToast");
    if (el) return el;
    el = document.createElement("div");
    el.id = "pdUndoToast";
    el.className = "pd-undo-toast hidden";
    el.setAttribute("role", "status");
    el.setAttribute("aria-live", "polite");
    el.innerHTML = `
      <span id="pdUndoMsg" class="pd-undo-msg"></span>
      <button type="button" id="pdUndoBtn" class="pd-undo-btn hidden">Hoàn tác</button>
      <button type="button" id="pdUndoCloseBtn" class="pd-undo-close" title="Đóng">×</button>
    `;
    document.body.appendChild(el);
    el.querySelector("#pdUndoBtn")?.addEventListener("click", () => {
      triggerUndoTrash();
    });
    el.querySelector("#pdUndoCloseBtn")?.addEventListener("click", () => {
      dismissUndoToast();
    });
    return el;
  }

  function clearUndoTimers() {
    if (_undoTimerId) {
      clearInterval(_undoTimerId);
      _undoTimerId = null;
    }
    if (_infoTimerId) {
      clearTimeout(_infoTimerId);
      _infoTimerId = null;
    }
  }

  function dismissUndoToast() {
    clearUndoTimers();
    _undoState = null;
    _undoInFlight = false;
    const el = document.getElementById("pdUndoToast");
    if (el) el.classList.add("hidden");
  }

  function showProgressToast(message) {
    clearUndoTimers();
    const el = ensureUndoToastEl();
    const msgEl = el.querySelector("#pdUndoMsg");
    const btnEl = el.querySelector("#pdUndoBtn");
    if (msgEl) msgEl.textContent = message || "Đang xoá...";
    if (btnEl) btnEl.classList.add("hidden");
    el.classList.remove("hidden");
  }

  function showInfoToast(message, durationMs = 4500) {
    clearUndoTimers();
    _undoState = null;
    const el = ensureUndoToastEl();
    const msgEl = el.querySelector("#pdUndoMsg");
    const btnEl = el.querySelector("#pdUndoBtn");
    if (msgEl) msgEl.textContent = message;
    if (btnEl) btnEl.classList.add("hidden");
    el.classList.remove("hidden");
    _infoTimerId = setTimeout(() => {
      el.classList.add("hidden");
      _infoTimerId = null;
    }, durationMs);
  }

  function renderUndoCountdown() {
    if (!_undoState) return;
    const remMs = _undoState.expiresAt - Date.now();
    if (remMs <= 0) {
      dismissUndoToast();
      return;
    }
    const sec = Math.ceil(remMs / 1000);
    const el = ensureUndoToastEl();
    const msgEl = el.querySelector("#pdUndoMsg");
    const btnEl = el.querySelector("#pdUndoBtn");
    const count = _undoState.items.length;
    const label = count === 1 ? `'${_undoState.items[0].name || _undoState.items[0].id}'` : `${count} mục`;
    const shortcut = _ctx?.isMacPlatform?.() ? "Cmd+Z" : "Ctrl+Z";
    if (msgEl) msgEl.textContent = `Đã chuyển ${label} vào thùng rác (${sec}s)`;
    if (btnEl) {
      btnEl.textContent = `Hoàn tác (${shortcut})`;
      btnEl.classList.remove("hidden");
    }
    el.classList.remove("hidden");
  }

  function snapshotItemsById(ids, accountEmail) {
    const out = new Map();
    if (!_ctx) return out;
    const idSet = new Set(ids);
    const expItems = _ctx.getExpItemsCache?.() || [];
    for (const it of expItems) {
      if (it && idSet.has(it.id)) out.set(it.id, { ...it });
    }
    const dual = _ctx.getDualState?.();
    if (dual) {
      ["left", "right"].forEach((s) => {
        const st = dual[s];
        if (!st || (accountEmail && st.email && st.email !== accountEmail)) return;
        for (const it of st.items || []) {
          if (it && idSet.has(it.id) && !out.has(it.id)) out.set(it.id, { ...it });
        }
      });
    }
    const lb = _ctx.getLightboxState?.();
    if (lb && Array.isArray(lb.items)) {
      for (const it of lb.items) {
        if (it && idSet.has(it.id) && !out.has(it.id)) out.set(it.id, { ...it });
      }
    }
    for (const id of ids) {
      if (!out.has(id) && _recentSnapshots.has(id)) {
        out.set(id, { ..._recentSnapshots.get(id) });
      }
    }
    return out;
  }

  function removeExplorerItemsInPlace(ids, accountEmail = "") {
    if (!_ctx || !Array.isArray(ids) || !ids.length) return;
    const idSet = new Set(ids);
    const snaps = snapshotItemsById(ids, accountEmail);
    snaps.forEach((v, k) => _recentSnapshots.set(k, v));

    const dual = _ctx.getDualState?.();
    if (_ctx.getExpLayoutMode?.() === "dual" && dual) {
      ["left", "right"].forEach((side) => {
        const st = dual[side];
        if (!st) return;
        if (accountEmail && st.email && st.email !== accountEmail) return;
        const before = st.items.length;
        st.items = st.items.filter((x) => !idSet.has(x.id));
        idSet.forEach((id) => st.selectedIds.delete(id));
        if (st.items.length !== before) {
          const paneEl = document.getElementById(side === "left" ? "dualLeftList" : "dualRightList");
          if (paneEl) {
            idSet.forEach((id) => {
              paneEl.querySelector(`.exp-item[data-id="${CSS.escape(id)}"]`)?.remove();
            });
            if (!st.items.length) _ctx.renderDualPaneInPlace?.(side);
          }
        }
      });
      return;
    }

    const activeEmail = _ctx.getLastAuthEmail?.() || "";
    if (accountEmail && activeEmail && accountEmail !== activeEmail) return;

    const listEl = document.getElementById("explorerList");
    const prevTop = listEl ? listEl.scrollTop : 0;
    const curItems = _ctx.getExpItemsCache?.() || [];
    const nextItems = curItems.filter((x) => !idSet.has(x.id));
    if (nextItems.length !== curItems.length) {
      _ctx.setExpItemsCache?.(nextItems);
      const backup = _ctx.getExpFolderItemsBackup?.();
      if (Array.isArray(backup)) {
        _ctx.setExpFolderItemsBackup?.(backup.filter((x) => !idSet.has(x.id)));
      }
      const sorted = (_ctx.getExpSortedCache?.() || []).filter((x) => !idSet.has(x.id));
      _ctx.setExpSortedCache?.(sorted);
      const sel = _ctx.getExpSelectedIds?.();
      if (sel) idSet.forEach((id) => sel.delete(id));

      if (listEl) {
        let removedDom = 0;
        idSet.forEach((id) => {
          const card = listEl.querySelector(`.exp-item[data-id="${CSS.escape(id)}"]`);
          if (card) {
            card.remove();
            removedDom++;
          }
        });
        const curRendered = _ctx.getExpRenderedCount?.() || 0;
        _ctx.setExpRenderedCount?.(Math.max(0, curRendered - removedDom));
        if (!sorted.length) {
          listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Thư mục trống. Kéo thả file/thư mục từ máy vào đây để tải lên.</div>`;
        } else {
          listEl.scrollTop = prevTop;
        }
      }
      _ctx.updateExplorerQuotaText?.();
    }
  }

  function restoreExplorerItemsInPlace(restoredIds, undoEntry) {
    if (!_ctx || !Array.isArray(restoredIds) || !restoredIds.length || !undoEntry) return false;
    const targetEmail = undoEntry.accountEmail || "";
    const restoredIdSet = new Set(restoredIds);
    const itemsToRestore = [];
    for (const meta of undoEntry.items) {
      if (!restoredIdSet.has(meta.id)) continue;
      const snap = undoEntry.snapshotById.get(meta.id) || _recentSnapshots.get(meta.id);
      itemsToRestore.push(
        snap
          ? { ...snap }
          : {
              id: meta.id,
              name: meta.name || meta.id,
              mimeType: "application/octet-stream",
              is_folder: false,
              size: 0,
              modifiedTime: "",
              thumbnailLink: "",
              shared: false,
            }
      );
    }
    if (!itemsToRestore.length) return false;

    const dual = _ctx.getDualState?.();
    if (_ctx.getExpLayoutMode?.() === "dual" && dual) {
      let insertedAny = false;
      ["left", "right"].forEach((side) => {
        const st = dual[side];
        if (!st || (targetEmail && st.email !== targetEmail)) return;
        const cur = st.stack[st.stack.length - 1];
        const curId = cur?.id || "root";
        const matching = itemsToRestore.filter((it) => {
          const meta = undoEntry.items.find((m) => m.id === it.id);
          return !meta?.parent_id || meta.parent_id === curId;
        });
        if (!matching.length) return;
        const existing = new Set(st.items.map((x) => x.id));
        for (const it of matching) {
          if (!existing.has(it.id)) {
            st.items.push(it);
            existing.add(it.id);
            insertedAny = true;
          }
        }
        if (insertedAny) _ctx.renderDualPaneInPlace?.(side);
      });
      return insertedAny;
    }

    const activeEmail = _ctx.getLastAuthEmail?.() || "";
    if (targetEmail && activeEmail && targetEmail !== activeEmail) return false;
    if (_ctx.getIsExpTrashView?.()) return false;

    const stack = _ctx.getExpStack?.() || [];
    const curFolderId = stack[stack.length - 1]?.id || "root";
    const matching = itemsToRestore.filter((it) => {
      const meta = undoEntry.items.find((m) => m.id === it.id);
      return !meta?.parent_id || meta.parent_id === curFolderId;
    });
    if (!matching.length) return false;

    const listEl = document.getElementById("explorerList");
    const prevTop = listEl ? listEl.scrollTop : 0;
    const curCache = _ctx.getExpItemsCache?.() || [];
    const existingIds = new Set(curCache.map((x) => x.id));
    for (const it of matching) {
      if (!existingIds.has(it.id)) {
        curCache.push(it);
        existingIds.add(it.id);
      }
    }
    _ctx.setExpItemsCache?.(curCache);
    const backup = _ctx.getExpFolderItemsBackup?.();
    if (Array.isArray(backup)) {
      const bIds = new Set(backup.map((x) => x.id));
      for (const it of matching) {
        if (!bIds.has(it.id)) backup.push(it);
      }
      _ctx.setExpFolderItemsBackup?.(backup);
    }

    const sorted = _ctx.getSortedItems?.() || curCache;
    _ctx.setExpSortedCache?.(sorted);

    if (listEl) {
      const emptyEl = listEl.querySelector(".empty-state");
      if (emptyEl) emptyEl.remove();
      for (const it of matching) {
        if (listEl.querySelector(`.exp-item[data-id="${CSS.escape(it.id)}"]`)) continue;
        const newIdx = sorted.findIndex((x) => x.id === it.id);
        const tmp = document.createElement("div");
        tmp.innerHTML = (_ctx.renderExplorerItemHtml?.(it) || "").trim();
        const newEl = tmp.firstElementChild;
        if (newEl) {
          const domItems = listEl.querySelectorAll(".exp-item");
          const refNode = newIdx >= 0 ? domItems[newIdx] || null : null;
          if (refNode) listEl.insertBefore(newEl, refNode);
          else listEl.appendChild(newEl);
        }
      }
      _ctx.setExpRenderedCount?.(listEl.querySelectorAll(".exp-item").length);
      listEl.scrollTop = prevTop;
    }
    _ctx.updateExplorerQuotaText?.();

    // Update open Lightbox if applicable
    const lb = _ctx.getLightboxState?.();
    if (lb && lb.open && (!lb.accountEmail || !targetEmail || lb.accountEmail === targetEmail)) {
      const lbExisting = new Set(lb.items.map((x) => x.id));
      const nextLb = [...lb.items];
      for (const it of matching) {
        if (!it.is_folder && it.thumbnailLink && !lbExisting.has(it.id)) {
          nextLb.push(it);
        }
      }
      _ctx.setLightboxItems?.(nextLb, lb.index);
      _ctx.renderStudioLightboxCurrent?.();
    }
    return true;
  }

  async function triggerUndoTrash() {
    if (!_undoState || _undoInFlight) return;
    const entry = _undoState;
    _undoInFlight = true;
    dismissUndoToast();
    try {
      const res = await window.pywebview?.api?.explorer_restore_many?.(entry.ids, entry.accountEmail);
      const restored = Array.isArray(res?.restored) ? res.restored : res?.ok ? entry.ids : [];
      if (restored.length) {
        _ctx?.invalidateCleanerResult?.();
        const restoredInPlace = restoreExplorerItemsInPlace(restored, entry);
        if (!restoredInPlace) {
          const names = entry.items
            .filter((it) => restored.includes(it.id))
            .map((it) => it.name || it.id);
          const label = names.length <= 2 ? names.join(", ") : `${names[0]} và ${names.length - 1} mục khác`;
          const folderLabel = entry.items[0]?.parent_id === "root" ? "My Drive" : entry.items[0]?.parent_id || "Drive";
          const acctLabel = entry.accountEmail ? ` (${entry.accountEmail})` : "";
          showInfoToast(`Đã khôi phục ${label} về ${folderLabel}${acctLabel}`);
        }
      } else if (res?.error) {
        showInfoToast(`Không thể khôi phục: ${res.error}`);
      }
    } catch (err) {
      showInfoToast(`Không thể khôi phục: ${err?.message || err}`);
    } finally {
      _undoInFlight = false;
    }
  }

  function startUndoToast(payload) {
    const items = Array.isArray(payload?.items) ? payload.items.filter((x) => x && x.id) : [];
    if (!items.length) return;
    const accountEmail = payload.account_email || "";
    const ids = items.map((x) => x.id);
    const snapshotById = snapshotItemsById(ids, accountEmail);
    snapshotById.forEach((v, k) => _recentSnapshots.set(k, v));

    clearUndoTimers();
    _undoState = {
      items,
      ids,
      accountEmail,
      snapshotById,
      expiresAt: Date.now() + 20000,
    };
    renderUndoCountdown();
    _undoTimerId = setInterval(renderUndoCountdown, 1000);
  }

  // Mod+Z shortcut for Undo Trash
  window.addEventListener(
    "keydown",
    (e) => {
      if (!_undoState || _undoInFlight) return;
      const isMac = _ctx?.isMacPlatform?.() ?? /Mac/i.test(navigator.platform || "");
      const mod = isMac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
      if (!mod || e.altKey || e.shiftKey) return;
      if ((e.key || "").toLowerCase() !== "z") return;
      const activeEl = document.activeElement;
      if (
        activeEl &&
        (["INPUT", "SELECT", "TEXTAREA"].includes(activeEl.tagName) || activeEl.isContentEditable)
      ) {
        return;
      }
      if (_ctx?.hasNonLightboxModal?.()) return;
      e.preventDefault();
      e.stopPropagation();
      triggerUndoTrash();
    },
    { capture: true }
  );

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

  const IMAGE_EXT_RE = /\.(jpe?g|png|webp|gif|bmp|tiff?|heic|heif|cr2|cr3|arw|nef|dng|raf|orf|rw2|psd)$/i;

  function isImageLikeItem(it) {
    if (!it || it.is_folder) return false;
    const mime = String(it.mimeType || "").toLowerCase();
    if (mime.startsWith("image/")) return true;
    return IMAGE_EXT_RE.test(String(it.name || ""));
  }

  function renderThumbHtml(it, isSmall = false, accountEmail = "") {
    if (it.is_folder) {
      if (isSmall) {
        return it.shared ? MINI_SHARED_FOLDER_SVG : `<span style="font-size:18px;">📁</span>`;
      }
      return it.shared ? SHARED_FOLDER_SVG : FOLDER_SVG;
    }
    if (it.thumbnailLink || (it.from_cache && isImageLikeItem(it))) {
      const cls = isSmall ? "details-thumb" : "exp-thumb-img";
      const src = buildProxyImageUrl(it, 400, accountEmail);
      // Omit crossorigin so no-CORS <img> loads succeed from file:// on WebView2 and WKWebView.
      return `<img src="${escapeHtml(src)}" class="${cls}" data-file-id="${escapeHtml(it.id)}" data-account="${escapeHtml(accountEmail || "")}" data-small="${isSmall ? "1" : "0"}" draggable="false" loading="lazy" onerror="window.PhotoDriveHooks?.onThumbError?.(this)" />`;
    }
    return isSmall
      ? `<span class="pd-no-thumb pd-no-thumb-placeholder" style="font-size:16px;">📄</span>`
      : `<div class="pd-no-thumb-placeholder">${FILE_SVG}</div>`;
  }

  function _appendCacheBust(url) {
    const clean = String(url || "").replace(/([?&])retry=\d+/g, "$1").replace(/[?&]$/, "");
    const sep = clean.includes("?") ? "&" : "?";
    return `${clean}${sep}retry=${Date.now()}`;
  }

  async function onThumbError(imgEl) {
    if (!imgEl || imgEl.dataset.pdHandlingError === "1") return;
    imgEl.dataset.pdHandlingError = "1";
    imgEl.style.display = "none";

    const host = imgEl.parentElement;
    if (!host) return;
    host.querySelectorAll(".pd-thumb-retry-btn, .pd-no-thumb-placeholder").forEach((el) => el.remove());

    const fileId = imgEl.dataset.fileId || "";
    const accountEmail = imgEl.dataset.account || "";
    const isSmall = imgEl.dataset.small === "1";

    let status = "no_thumb";
    if (fileId && window.pywebview?.api?.gallery_thumb_status) {
      try {
        const res = await window.pywebview.api.gallery_thumb_status(fileId, accountEmail);
        if (res && res.status) status = res.status;
      } catch (_err) {
        status = "transient_error";
      }
    }

    if (status === "transient_error") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "pd-thumb-retry-btn";
      btn.dataset.fileId = fileId;
      btn.title = "Lỗi tạm thời khi tải ảnh — bấm để thử lại";
      btn.textContent = isSmall ? "↻" : "↻ Thử lại";
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        btn.remove();
        delete imgEl.dataset.pdHandlingError;
        imgEl.style.display = "";
        imgEl.src = _appendCacheBust(imgEl.getAttribute("src") || imgEl.src);
      });
      host.appendChild(btn);
      return;
    }

    const placeholder = document.createElement("div");
    placeholder.className = "pd-no-thumb-placeholder";
    if (isSmall) {
      placeholder.innerHTML = `<span class="pd-no-thumb" style="font-size:16px;">📄</span>`;
    } else {
      placeholder.innerHTML = FILE_SVG;
    }
    host.appendChild(placeholder);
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
    ensureUndoToastEl();
    mountPixelCacheSettings();
    refreshPixelCacheStats();
    mountAutoShareControls(_settings);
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
  function onBackendEvent(type, payload) {
    if (type === "explorer_op" && payload && payload.op === "trash") {
      if (payload.busy) {
        showProgressToast(payload.message || "Đang xoá...");
      } else if (!_undoState) {
        const el = document.getElementById("pdUndoToast");
        if (el) el.classList.add("hidden");
      }
    } else if (type === "explorer_trashed" && payload) {
      const items = Array.isArray(payload.items) ? payload.items : [];
      const ids = items.map((x) => x.id).filter(Boolean);
      const acct = payload.account_email || "";
      startUndoToast(payload);
      removeExplorerItemsInPlace(ids, acct);
      _ctx?.invalidateCleanerResult?.();
    } else if (type === "explorer_permanent_delete") {
      dismissUndoToast();
    } else if (type === "upload_auto_shared" && payload && typeof payload === "object") {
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
    // Keep _undoState intact across account switches so Undo restores on the originating account.
  }

  // --- 3. Public Extension Contracts ---
  window.PhotoDriveHooks = {
    onInit,
    onSaveSettings,
    onBackendEvent,
    onAccountChanged,
    removeExplorerItemsInPlace,
    renderThumbHtml,
    onThumbError,
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
    buildProxyImageUrl,
    refreshPixelCacheStats,
    showToast,
    getAutoCopyShareNext: () => {
      const cb = document.getElementById("expAutoShareCheck");
      if (cb) return Boolean(cb.checked);
      return _settings?.auto_copy_share_link !== false;
    },
  };
})();