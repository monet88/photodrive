/* PhotoDrive modular frontend extension (loaded as classic script before app.js). */
(function () {
  "use strict";

  let _ctx = null;
  let _state = null;
  let _settings = null;
  const _registeredModals = [];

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

  // --- 1. Bootstrap & Settings Sync ---
  function onInit(state, settings, ctx) {
    _state = state || {};
    _settings = settings || {};
    _ctx = ctx || null;
    if (_ctx && typeof _ctx.registerModal === "function") {
      _registeredModals.forEach((id) => _ctx.registerModal(id));
    }
    ensureUndoToastEl();
  }

  function onSaveSettings(settings) {
    if (settings && typeof settings === "object") {
      _settings = settings;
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
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
  };
})();
