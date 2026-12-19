/* PhotoDrive modular frontend extension (loaded as classic script before app.js). */
(function () {
  "use strict";

  let _ctx = null;
  let _state = null;
  let _settings = null;
  const _registeredModals = [];

  // --- Canonical Media Taxonomy ---
  const PHOTOS_EXTS = Object.freeze([
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
    ".tif", ".tiff", ".heic", ".heif", ".avif",
  ]);
  const RAW_EXTS = Object.freeze([
    ".cr3", ".cr2", ".arw", ".nef", ".nrw", ".dng", ".psd",
    ".psb", ".raf", ".orf", ".rw2", ".pef", ".srw", ".3fr", ".iiq",
  ]);
  const VIDEO_EXTS = Object.freeze([
    ".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mts", ".m2ts", ".mxf",
  ]);
  const _PHOTOS_SET = new Set(PHOTOS_EXTS);
  const _RAW_SET = new Set(RAW_EXTS);
  const _VIDEO_SET = new Set(VIDEO_EXTS);

  function getFileExt(name) {
    const raw = String(name || "").trim().toLowerCase();
    const dot = raw.lastIndexOf(".");
    return dot >= 0 && dot < raw.length - 1 ? raw.slice(dot) : "";
  }

  function classifyMedia(item) {
    if (!item) return "other";
    const mime = String(item.mimeType || "").toLowerCase();
    if (item.is_folder || mime === "application/vnd.google-apps.folder") {
      return "folder";
    }
    const ext = getFileExt(item.name);
    if (_RAW_SET.has(ext)) return "raw";
    if (_PHOTOS_SET.has(ext) || mime.startsWith("image/")) return "photos";
    if (_VIDEO_SET.has(ext) || mime.startsWith("video/")) return "video";
    return "other";
  }

  function getFormatBadge(item) {
    if (!item) return "";
    const mime = String(item.mimeType || "").toLowerCase();
    if (item.is_folder || mime === "application/vnd.google-apps.folder") return "";
    const ext = getFileExt(item.name);
    if (ext && ext.length > 1 && ext.length <= 7) {
      return ext.slice(1).toUpperCase();
    }
    return "";
  }

  function isLightboxInspectable(item) {
    const kind = classifyMedia(item);
    return kind === "photos" || kind === "raw";
  }

  // --- Gallery Mode State & Controls ---
  let _galleryMode = false;
  let _galleryThumbSize = 200;
  let _galleryFitMode = "contain";
  let _galleryMediaFilter = "all";
  let _savedUploadHeight = null;

  function clampThumbSize(val) {
    const n = Number(val);
    if (!Number.isFinite(n)) return 200;
    return Math.max(140, Math.min(320, Math.round(n)));
  }

  function isSpecialSystemView() {
    if (_ctx?.getIsExpTrashView?.()) return true;
    const stack = _ctx?.getExpStack?.() || [];
    const curId = stack[stack.length - 1]?.id || "";
    return curId === "__trash__" || curId === "__drives__";
  }

  function isGalleryActiveEffective() {
    return _galleryMode && !isSpecialSystemView();
  }

  function persistGalleryState(patch) {
    if (!patch || typeof patch !== "object") return;
    _ctx?.syncSettings?.(patch);
    if (_settings && typeof _settings === "object") {
      Object.assign(_settings, patch);
    }
    if (window.pywebview?.api?.save_ui_state) {
      window.pywebview.api.save_ui_state(patch).catch(() => {});
    }
  }

  function syncGalleryListClasses(listEl) {
    const target = listEl || document.getElementById("explorerList");
    if (!target) return;
    const active = isGalleryActiveEffective();
    target.style.setProperty("--pd-thumb-size", `${_galleryThumbSize}px`);
    target.classList.toggle("pd-gallery-grid", active);
    target.classList.toggle("pd-fit-cover", active && _galleryFitMode === "cover");
    target.classList.toggle("pd-fit-contain", active && _galleryFitMode !== "cover");
  }

  function syncSpecialViewState() {
    const special = isSpecialSystemView();
    const toggleBtn = document.getElementById("pdGalleryToggleBtn");
    if (toggleBtn) {
      toggleBtn.disabled = special;
      toggleBtn.classList.toggle("hidden", special);
    }
    const shareBtn = document.getElementById("expShareCurrentBtn");
    if (shareBtn) {
      shareBtn.disabled = special;
      shareBtn.classList.toggle("hidden", special);
    }
    applyGalleryStateToDom();
  }

  function applyGalleryStateToDom() {
    const active = isGalleryActiveEffective();
    if (!isGalleryVirtualized()) {
      resetVirtualState();
    }
    document.body.classList.toggle("pd-gallery-active", active);
    const expCard = document.getElementById("explorerCard");
    if (expCard) expCard.classList.toggle("pd-gallery-active", active);

    const toggleBtn = document.getElementById("pdGalleryToggleBtn");
    if (toggleBtn) {
      toggleBtn.classList.toggle("active", active);
      toggleBtn.setAttribute("aria-pressed", active ? "true" : "false");
    }

    const bar = document.getElementById("pdGalleryBar");
    if (bar) bar.classList.toggle("hidden", !active);

    const slider = document.getElementById("pdGallerySizeSlider");
    if (slider && slider.value !== String(_galleryThumbSize)) {
      slider.value = String(_galleryThumbSize);
    }
    const sizeLabel = document.getElementById("pdGallerySizeLabel");
    if (sizeLabel) sizeLabel.textContent = `${_galleryThumbSize} px`;

    const fitBtn = document.getElementById("pdGalleryFitBtn");
    if (fitBtn) {
      const isCover = _galleryFitMode === "cover";
      fitBtn.dataset.fit = _galleryFitMode;
      fitBtn.textContent = isCover ? "▢ Khung: Vuông (Cover)" : "▭ Khung: Giữ tỷ lệ";
      fitBtn.classList.toggle("active", isCover);
    }

    const pills = document.querySelectorAll("#pdGalleryFilterPills button[data-filter]");
    pills.forEach((btn) => {
      const isMatch = btn.dataset.filter === _galleryMediaFilter;
      btn.classList.toggle("active", isMatch);
      btn.setAttribute("aria-pressed", isMatch ? "true" : "false");
    });

    const uploadCard = document.getElementById("uploadQueueCard");
    if (uploadCard && !uploadCard.classList.contains("expanded")) {
      if (active) {
        if (_savedUploadHeight === null) {
          _savedUploadHeight = uploadCard.style.height || "";
          uploadCard.style.height = "110px";
        }
      } else if (_savedUploadHeight !== null) {
        uploadCard.style.height = _savedUploadHeight;
        _savedUploadHeight = null;
      }
    }

    syncGalleryListClasses();
  }

  function setGalleryMode(enabled, persist = true) {
    if (isSpecialSystemView() && enabled) return;
    _galleryMode = Boolean(enabled);
    applyGalleryStateToDom();
    if (persist) {
      persistGalleryState({ gallery_mode: _galleryMode });
    }
    _ctx?.renderExplorerItems?.();
    if (isGalleryActiveEffective()) {
      _ctx?.pruneSelectionToVisible?.();
    }
  }

  function mountGalleryControls(settings) {
    _galleryMode = Boolean(settings?.gallery_mode);
    _galleryThumbSize = clampThumbSize(settings?.gallery_thumb_size ?? 200);
    _galleryFitMode = settings?.gallery_fit_mode === "cover" ? "cover" : "contain";
    const f = settings?.gallery_media_filter;
    _galleryMediaFilter = ["all", "photos", "raw", "video"].includes(f) ? f : "all";

    const toolbar = document.querySelector(".explorer-toolbar");
    if (toolbar && !document.getElementById("pdGalleryToggleBtn")) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.id = "pdGalleryToggleBtn";
      btn.className = "btn-secondary btn-sm pd-gallery-toggle-btn";
      btn.title = "Bật/tắt Gallery Mode (Phím G)";
      btn.textContent = "🖼 Gallery";
      btn.setAttribute("aria-pressed", "false");
      const spacer = toolbar.querySelector(".exp-cmd-spacer");
      if (spacer) toolbar.insertBefore(btn, spacer);
      else toolbar.appendChild(btn);
      btn.addEventListener("click", () => setGalleryMode(!_galleryMode, true));
    }

    const singleView = document.getElementById("expSingleView");
    const splitEl = singleView?.querySelector(".explorer-split");
    if (singleView && splitEl && !document.getElementById("pdGalleryBar")) {
      const bar = document.createElement("div");
      bar.id = "pdGalleryBar";
      bar.className = "pd-gallery-bar hidden";
      bar.innerHTML = `
        <div class="pd-gallery-pills" id="pdGalleryFilterPills" role="group" aria-label="Bộ lọc media">
          <button type="button" class="btn-mini pd-filter-pill active" data-filter="all" aria-pressed="true">All</button>
          <button type="button" class="btn-mini pd-filter-pill" data-filter="photos" aria-pressed="false">Photos</button>
          <button type="button" class="btn-mini pd-filter-pill" data-filter="raw" aria-pressed="false">RAW</button>
          <button type="button" class="btn-mini pd-filter-pill" data-filter="video" aria-pressed="false">Video</button>
        </div>
        <div class="pd-gallery-spacer"></div>
        <button type="button" class="btn-mini pd-fit-btn" id="pdGalleryFitBtn" data-fit="contain" title="Chuyển đổi khung ảnh giữ tỷ lệ / vuông">▭ Khung: Giữ tỷ lệ</button>
        <label class="pd-gallery-size-wrap" title="Kích thước ảnh thu nhỏ (140–320 px)">
          <span class="pd-gallery-size-title">Cỡ</span>
          <input type="range" id="pdGallerySizeSlider" min="140" max="320" step="10" value="${_galleryThumbSize}" />
          <span id="pdGallerySizeLabel" class="pd-gallery-size-label">${_galleryThumbSize} px</span>
        </label>
      `;
      singleView.insertBefore(bar, splitEl);

      bar.querySelectorAll("#pdGalleryFilterPills button[data-filter]").forEach((pill) => {
        pill.addEventListener("click", () => {
          const next = pill.dataset.filter || "all";
          if (_galleryMediaFilter === next) return;
          _galleryMediaFilter = next;
          applyGalleryStateToDom();
          persistGalleryState({ gallery_media_filter: _galleryMediaFilter });
          _ctx?.renderExplorerItems?.();
          _ctx?.pruneSelectionToVisible?.();
        });
      });

      bar.querySelector("#pdGalleryFitBtn")?.addEventListener("click", () => {
        _galleryFitMode = _galleryFitMode === "cover" ? "contain" : "cover";
        applyGalleryStateToDom();
        persistGalleryState({ gallery_fit_mode: _galleryFitMode });
      });

      const slider = bar.querySelector("#pdGallerySizeSlider");
      if (slider) {
        slider.addEventListener("input", () => {
          _galleryThumbSize = clampThumbSize(slider.value);
          const lbl = document.getElementById("pdGallerySizeLabel");
          if (lbl) lbl.textContent = `${_galleryThumbSize} px`;
          syncGalleryListClasses();
          if (isGalleryVirtualized()) {
            refreshVirtualGalleryInPlace();
          }
        });
        slider.addEventListener("change", () => {
          _galleryThumbSize = clampThumbSize(slider.value);
          persistGalleryState({ gallery_thumb_size: _galleryThumbSize });
        });
      }
    }

    const listEl = document.getElementById("explorerList");
    if (listEl && typeof ResizeObserver !== "undefined" && !listEl._pdResizeObserved) {
      listEl._pdResizeObserved = true;
      const ro = new ResizeObserver(() => {
        if (listEl.classList.contains("pd-virtualized") && isGalleryVirtualized() && _vState.items.length > 0) {
          const g = computeVirtualGridGeometry(listEl);
          const totalRows = Math.ceil(_vState.items.length / g.cols);
          const viewH = listEl.clientHeight || 400;
          const scrollTop = Math.max(0, listEl.scrollTop || 0);
          const startRow = Math.max(0, Math.floor(Math.max(0, scrollTop - g.padTop) / g.rowStride) - VGRID_OVERSCAN_ROWS);
          const endRow = Math.min(totalRows - 1, Math.floor(Math.max(0, scrollTop + viewH - g.padTop) / g.rowStride) + VGRID_OVERSCAN_ROWS);
          if (
            g.cols === _vState.cols &&
            g.rowHeight === _vState.rowHeight &&
            startRow === _vState.startRow &&
            endRow === _vState.endRow
          ) {
            return;
          }
          refreshVirtualGalleryInPlace();
        }
      });
      ro.observe(listEl);
    }

    syncSpecialViewState();
  }

  function filterGalleryItems(items) {
    if (!Array.isArray(items)) return [];
    if (!isGalleryActiveEffective() || _galleryMediaFilter === "all") return items;
    return items.filter((it) => it && (it.is_folder || classifyMedia(it) === _galleryMediaFilter));
  }

  function renderGalleryItemHtml(it, stateFlags) {
    if (!isGalleryActiveEffective() || !it) return null;
    const sel = stateFlags?.selected ? "selected" : "";
    const cut = stateFlags?.cut ? "cut" : "";
    const shareNote = it.shared ? "\n👥 Đang chia sẻ" : "";
    const tip = (it.folder_path ? `${it.name}\n📁 ${it.folder_path}` : it.name) + shareNote;

    if (it.is_folder) {
      return `
        <div class="exp-item exp-grid-item pd-folder-tile ${sel} ${cut}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(tip)}">
          <div class="exp-thumb-box">${renderThumbHtml(it, false)}</div>
          <div class="exp-item-name">${escapeHtml(it.name)}</div>
          ${it.folder_path ? `<div class="exp-item-path">📁 ${escapeHtml(it.folder_path)}</div>` : ""}
        </div>
      `;
    }

    const kind = classifyMedia(it);
    const badge = getFormatBadge(it);
    const badgeHtml = badge
      ? `<span class="pd-format-badge pd-badge-${escapeHtml(kind)}">${escapeHtml(badge)}</span>`
      : "";

    let thumbInner = "";
    if (kind === "raw" && !it.thumbnailLink && !it.from_cache) {
      const sizeText = _ctx?.formatBytes ? _ctx.formatBytes(it.size || 0) : `${it.size || 0} B`;
      const dateText = it.modifiedTime || "";
      thumbInner = `
        <div class="pd-raw-meta-card">
          <div class="pd-raw-meta-ext">${escapeHtml(badge || "RAW")}</div>
          <div class="pd-raw-meta-name">${escapeHtml(it.name)}</div>
          <div class="pd-raw-meta-info">${escapeHtml(sizeText)}${dateText ? ` · ${escapeHtml(dateText)}` : ""}</div>
        </div>
      `;
    } else {
      thumbInner = `${renderThumbHtml(it, false)}${badgeHtml}`;
    }

    return `
      <div class="exp-item exp-grid-item pd-gallery-card ${sel} ${cut}" data-id="${escapeHtml(it.id)}" data-media-kind="${escapeHtml(kind)}" title="${escapeHtml(tip)}">
        <div class="exp-thumb-box">${thumbInner}</div>
        <div class="exp-item-name">${escapeHtml(it.name)}</div>
        ${it.folder_path ? `<div class="exp-item-path">📁 ${escapeHtml(it.folder_path)}</div>` : ""}
      </div>
    `;
  }

  // --- Windowed Row Virtualization (Gallery Mode) ---
  const VGRID_GAP = 10;
  const VGRID_OVERSCAN_ROWS = 2;
  const _vState = {
    items: [],
    startRow: -1,
    endRow: -1,
    cols: 1,
    thumbSize: 200,
    rowHeight: 200,
    rowStride: 210,
    colWidth: 200,
    padLeft: 10,
    padTop: 10,
    padBottom: 10,
  };

  function isGalleryVirtualized() {
    return isGalleryActiveEffective() && _ctx?.getExpLayoutMode?.() !== "dual";
  }

  function resetVirtualState() {
    _vState.items = [];
    _vState.startRow = -1;
    _vState.endRow = -1;
  }

  function clearDetachedTileImages(rootEl) {
    if (!rootEl) return;
    const imgs = rootEl.querySelectorAll("img");
    for (let i = 0; i < imgs.length; i++) {
      imgs[i].onload = null;
      imgs[i].onerror = null;
      imgs[i].removeAttribute("onerror");
      imgs[i].removeAttribute("src");
    }
  }

  function computeVirtualGridGeometry(listEl, items = null) {
    const target = listEl || document.getElementById("explorerList");
    const cs = target ? getComputedStyle(target) : null;
    const padLeft = cs ? parseFloat(cs.paddingLeft) || 10 : 10;
    const padRight = cs ? parseFloat(cs.paddingRight) || 10 : 10;
    const padTop = cs ? parseFloat(cs.paddingTop) || 10 : 10;
    const padBottom = cs ? parseFloat(cs.paddingBottom) || 10 : 10;
    const clientW = target?.clientWidth || 800;
    const innerW = Math.max(_galleryThumbSize, clientW - padLeft - padRight);
    const cols = Math.max(1, Math.floor((innerW + VGRID_GAP) / (_galleryThumbSize + VGRID_GAP)));
    const colWidth = (innerW - VGRID_GAP * (cols - 1)) / cols;
    const srcItems = Array.isArray(items) ? items : (_vState.items || []);
    const hasPaths = srcItems.some((x) => x && x.folder_path);
    const rowHeight = Math.round(_galleryThumbSize * 0.72) + (hasPaths ? 84 : 68);
    const rowStride = rowHeight + VGRID_GAP;
    return { cols, colWidth, rowHeight, rowStride, gap: VGRID_GAP, padLeft, padTop, padBottom };
  }

  function getVirtualGridColumns() {
    return computeVirtualGridGeometry(document.getElementById("explorerList")).cols;
  }

  function paintVirtualWindow(listEl, items, geom, force = false) {
    if (!listEl || !Array.isArray(items) || !items.length) return;
    const g = geom || computeVirtualGridGeometry(listEl);
    const totalRows = Math.ceil(items.length / g.cols);
    const viewH = listEl.clientHeight || 400;
    const scrollTop = Math.max(0, listEl.scrollTop || 0);
    const firstVisRow = Math.floor(Math.max(0, scrollTop - g.padTop) / g.rowStride);
    const lastVisRow = Math.floor(Math.max(0, scrollTop + viewH - g.padTop) / g.rowStride);
    const startRow = Math.max(0, firstVisRow - VGRID_OVERSCAN_ROWS);
    const endRow = Math.min(totalRows - 1, lastVisRow + VGRID_OVERSCAN_ROWS);

    if (
      !force &&
      _vState.items === items &&
      _vState.startRow === startRow &&
      _vState.endRow === endRow &&
      _vState.cols === g.cols &&
      _vState.thumbSize === _galleryThumbSize
    ) {
      return;
    }

    _vState.items = items;
    _vState.startRow = startRow;
    _vState.endRow = endRow;
    _vState.cols = g.cols;
    _vState.thumbSize = _galleryThumbSize;
    _vState.rowHeight = g.rowHeight;
    _vState.rowStride = g.rowStride;
    _vState.colWidth = g.colWidth;
    _vState.padLeft = g.padLeft;
    _vState.padTop = g.padTop;
    _vState.padBottom = g.padBottom;

    const winEl = listEl.querySelector(".pd-vgrid-window");
    if (!winEl) return;
    clearDetachedTileImages(winEl);

    const startIdx = startRow * g.cols;
    const endIdx = Math.min(items.length, (endRow + 1) * g.cols);
    const renderItem = _ctx?.renderExplorerItemHtml;
    const parts = [];
    for (let i = startIdx; i < endIdx; i++) {
      if (renderItem) parts.push(renderItem(items[i]));
    }
    winEl.style.top = `${g.padTop + startRow * g.rowStride}px`;
    winEl.innerHTML = parts.join("");
    _ctx?.setExpRenderedCount?.(endIdx);
  }

  function renderVirtualizedGallery(listEl, items, opts = {}) {
    if (!listEl || !isGalleryVirtualized()) return false;
    if (!Array.isArray(items) || !items.length) {
      resetVirtualState();
      listEl.classList.remove("pd-virtualized");
      return false;
    }

    const g = computeVirtualGridGeometry(listEl, items);
    const totalRows = Math.ceil(items.length / g.cols);
    const totalHeight = Math.max(0, totalRows * g.rowStride - g.gap);

    listEl.classList.add("pd-virtualized");
    listEl.style.setProperty("--pd-vgrid-cols", String(g.cols));
    listEl.style.setProperty("--pd-vgrid-row-h", `${g.rowHeight}px`);

    let spacer = listEl.querySelector(".pd-vgrid-spacer");
    let winEl = listEl.querySelector(".pd-vgrid-window");
    if (!spacer || !winEl) {
      clearDetachedTileImages(listEl);
      listEl.innerHTML = `<div class="pd-vgrid-spacer"></div><div class="pd-vgrid-window"></div>`;
      spacer = listEl.querySelector(".pd-vgrid-spacer");
      winEl = listEl.querySelector(".pd-vgrid-window");
    }
    spacer.style.height = `${totalHeight}px`;

    if (opts.anchorId) {
      const aIdx = items.findIndex((x) => x && x.id === opts.anchorId);
      if (aIdx >= 0) {
        const aRow = Math.floor(aIdx / g.cols);
        listEl.scrollTop = Math.max(0, g.padTop + aRow * g.rowStride + (Number(opts.anchorOffset) || 0));
      }
    } else if (!opts.preserveScroll) {
      listEl.scrollTop = 0;
    }

    paintVirtualWindow(listEl, items, g, true);
    return true;
  }

  function refreshVirtualGalleryInPlace() {
    const listEl = document.getElementById("explorerList");
    if (!listEl || !isGalleryVirtualized()) return false;
    const sorted = _ctx?.getExpSortedCache?.() || [];
    if (!sorted.length) {
      clearDetachedTileImages(listEl);
      resetVirtualState();
      listEl.classList.remove("pd-virtualized");
      listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Thư mục trống. Kéo thả file/thư mục từ máy vào đây để tải lên.</div>`;
      return true;
    }
    return renderVirtualizedGallery(listEl, sorted, { preserveScroll: true });
  }

  function onVirtualGalleryScroll() {
    const listEl = document.getElementById("explorerList");
    if (!listEl || !listEl.classList.contains("pd-virtualized") || !isGalleryVirtualized() || !_vState.items.length) {
      return false;
    }
    paintVirtualWindow(listEl, _vState.items, null, false);
    return true;
  }

  function scrollVirtualGalleryToIndex(idx) {
    const listEl = document.getElementById("explorerList");
    if (!listEl || !listEl.classList.contains("pd-virtualized") || !isGalleryVirtualized() || !_vState.items.length) {
      return false;
    }
    const g = computeVirtualGridGeometry(listEl);
    const row = Math.floor(Math.max(0, idx) / g.cols);
    const rowTop = g.padTop + row * g.rowStride;
    const rowBottom = rowTop + g.rowHeight;
    const viewTop = listEl.scrollTop || 0;
    const viewBottom = viewTop + (listEl.clientHeight || 400);
    if (rowTop < viewTop) {
      listEl.scrollTop = Math.max(0, rowTop - g.padTop);
    } else if (rowBottom > viewBottom) {
      listEl.scrollTop = Math.max(0, rowBottom - (listEl.clientHeight || 400) + g.padBottom);
    }
    paintVirtualWindow(listEl, _vState.items, g, false);
    return true;
  }

  function getFirstVisibleVirtualAnchor() {
    const listEl = document.getElementById("explorerList");
    const items = _vState.items;
    if (!listEl || !listEl.classList.contains("pd-virtualized") || !items.length || !isGalleryVirtualized()) {
      return null;
    }
    const g = computeVirtualGridGeometry(listEl);
    const scrollTop = Math.max(0, listEl.scrollTop || 0);
    const relTop = Math.max(0, scrollTop - g.padTop);
    const firstRow = Math.floor(relTop / g.rowStride);
    const firstIdx = Math.min(items.length - 1, firstRow * g.cols);
    const anchorItem = items[firstIdx];
    if (!anchorItem) return null;
    return {
      anchorId: anchorItem.id,
      anchorOffset: relTop - firstRow * g.rowStride,
    };
  }

  function getVirtualItemsInViewportRect(left, top, right, bottom) {
    const listEl = document.getElementById("explorerList");
    const items = _vState.items;
    if (!listEl || !listEl.classList.contains("pd-virtualized") || !items.length || !isGalleryVirtualized()) {
      return [];
    }
    const listRect = listEl.getBoundingClientRect();
    const g = computeVirtualGridGeometry(listEl);
    const scrollTop = listEl.scrollTop || 0;
    const relLeft = left - listRect.left - g.padLeft;
    const relRight = right - listRect.left - g.padLeft;
    const relTop = top - listRect.top + scrollTop - g.padTop;
    const relBottom = bottom - listRect.top + scrollTop - g.padTop;

    const totalRows = Math.ceil(items.length / g.cols);
    const minRow = Math.max(0, Math.floor(relTop / g.rowStride));
    const maxRow = Math.min(totalRows - 1, Math.floor(relBottom / g.rowStride));
    const colStride = g.colWidth + g.gap;
    const minCol = Math.max(0, Math.floor(relLeft / colStride));
    const maxCol = Math.min(g.cols - 1, Math.floor(relRight / colStride));

    const hits = [];
    for (let r = minRow; r <= maxRow; r++) {
      const rowY0 = r * g.rowStride;
      const rowY1 = rowY0 + g.rowHeight;
      if (rowY1 < relTop || rowY0 > relBottom) continue;
      for (let c = minCol; c <= maxCol; c++) {
        const colX0 = c * colStride;
        const colX1 = colX0 + g.colWidth;
        if (colX1 < relLeft || colX0 > relRight) continue;
        const idx = r * g.cols + c;
        if (idx >= 0 && idx < items.length) {
          hits.push(items[idx].id);
        }
      }
    }
    return hits;
  }

  // Hotkey G: toggle Gallery Mode when Explorer is active and no input/modal is focused
  window.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
    if ((e.key || "").toLowerCase() !== "g") return;
    if (!_ctx?.isExplorerVisible?.()) return;
    if (_ctx?.getExpLayoutMode?.() === "dual") return;
    if (_ctx?.hasOpenModal?.()) return;
    const activeEl = document.activeElement;
    if (
      activeEl &&
      (["INPUT", "SELECT", "TEXTAREA"].includes(activeEl.tagName) || activeEl.isContentEditable)
    ) {
      return;
    }
    if (isSpecialSystemView()) return;
    e.preventDefault();
    e.stopPropagation();
    setGalleryMode(!_galleryMode, true);
  });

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
  const _recentSnapshots = new Map(); // `${normalizedAccount}:${id}` -> item object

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
    const targetAcct = normalizeRawEmail(accountEmail);
    const activeAcct = normalizeRawEmail(_ctx.getLastAuthEmail?.());
    if (!targetAcct || !activeAcct || targetAcct === activeAcct) {
      const expItems = _ctx.getExpItemsCache?.() || [];
      for (const it of expItems) {
        if (it && idSet.has(it.id)) out.set(it.id, { ...it });
      }
    }
    const dual = _ctx.getDualState?.();
    if (dual) {
      ["left", "right"].forEach((s) => {
        const st = dual[s];
        const stAcct = normalizeRawEmail(st?.email);
        if (!st || (targetAcct && stAcct && stAcct !== targetAcct)) return;
        for (const it of st.items || []) {
          if (it && idSet.has(it.id) && !out.has(it.id)) out.set(it.id, { ...it });
        }
      });
    }
    const lb = _ctx.getLightboxState?.();
    const lbAcct = normalizeRawEmail(lb?.accountEmail);
    const lbMatches = targetAcct ? Boolean(lbAcct && targetAcct === lbAcct) : !lbAcct;
    if (lb?.open && Array.isArray(lb.items) && lbMatches) {
      for (const it of lb.items) {
        if (it && idSet.has(it.id) && !out.has(it.id)) out.set(it.id, { ...it });
      }
    }
    for (const id of ids) {
      const sKey = snapshotKey(accountEmail, id);
      if (!out.has(id) && _recentSnapshots.has(sKey)) {
        out.set(id, { ..._recentSnapshots.get(sKey) });
      }
    }
    return out;
  }

  function renameExplorerItemInPlace(id, newName, accountEmail = "") {
    if (!_ctx || !id || !newName) return false;
    const targetAcct = normalizeRawEmail(accountEmail);
    const dual = _ctx.getDualState?.();
    if (_ctx.getExpLayoutMode?.() === "dual" && dual) {
      let changed = false;
      ["left", "right"].forEach((side) => {
        const st = dual[side];
        const stAcct = normalizeRawEmail(st?.email);
        if (!st || (targetAcct && stAcct && stAcct !== targetAcct)) return;
        if (st.items.some((x) => x.id === id)) {
          st.items = st.items.map((x) => (x.id === id ? { ...x, name: newName } : x));
          _ctx.renderDualPaneInPlace?.(side);
          changed = true;
        }
      });
      return changed;
    }

    const activeEmail = normalizeRawEmail(_ctx.getLastAuthEmail?.());
    if (targetAcct && activeEmail && targetAcct !== activeEmail) return false;
    const curItems = _ctx.getExpItemsCache?.() || [];
    let updatedItem = null;
    const nextItems = curItems.map((it) => {
      if (it.id === id) {
        updatedItem = { ...it, name: newName };
        return updatedItem;
      }
      return it;
    });
    if (!updatedItem) return false;

    const listEl = document.getElementById("explorerList");
    const prevTop = listEl ? listEl.scrollTop : 0;
    _ctx.setExpItemsCache?.(nextItems);
    const backup = _ctx.getExpFolderItemsBackup?.();
    if (Array.isArray(backup)) {
      _ctx.setExpFolderItemsBackup?.(backup.map((x) => (x.id === id ? { ...x, name: newName } : x)));
    }
    const sorted = (_ctx.getExpSortedCache?.() || []).map((x) => (x.id === id ? { ...x, name: newName } : x));
    _ctx.setExpSortedCache?.(sorted);

    if (listEl) {
      if (isGalleryVirtualized()) {
        _vState.items = sorted;
        refreshVirtualGalleryInPlace();
        listEl.scrollTop = prevTop;
      } else {
        const card = listEl.querySelector(`.exp-item[data-id="${CSS.escape(id)}"]`);
        if (card) {
          const nameEl = card.querySelector(".exp-item-name, .exp-name");
          if (nameEl) nameEl.textContent = newName;
          const rawNameEl = card.querySelector(".pd-raw-meta-name");
          if (rawNameEl) rawNameEl.textContent = newName;
          const shareNote = updatedItem.shared ? "\n👥 Đang chia sẻ" : "";
          card.title = (updatedItem.folder_path ? `${newName}\n📁 ${updatedItem.folder_path}` : newName) + shareNote;
        }
        listEl.scrollTop = prevTop;
      }
    }
    if (updatedItem.is_folder) {
      _ctx.syncTreeAfterFolderChange?.();
    }
    return true;
  }

  function removeExplorerItemsInPlace(ids, accountEmail = "") {
    if (!_ctx || !Array.isArray(ids) || !ids.length) return;
    const idSet = new Set(ids);
    const targetAcct = normalizeRawEmail(accountEmail);
    const snaps = snapshotItemsById(ids, accountEmail);
    snaps.forEach((v, k) => _recentSnapshots.set(snapshotKey(accountEmail, k), v));

    const dual = _ctx.getDualState?.();
    if (_ctx.getExpLayoutMode?.() === "dual" && dual) {
      ["left", "right"].forEach((side) => {
        const st = dual[side];
        if (!st) return;
        const stAcct = normalizeRawEmail(st.email);
        if (targetAcct && stAcct && stAcct !== targetAcct) return;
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

    const activeEmail = normalizeRawEmail(_ctx.getLastAuthEmail?.());
    if (targetAcct && activeEmail && targetAcct !== activeEmail) return;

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
        if (isGalleryVirtualized()) {
          if (!sorted.length) {
            clearDetachedTileImages(listEl);
            resetVirtualState();
            listEl.classList.remove("pd-virtualized");
            listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Thư mục trống. Kéo thả file/thư mục từ máy vào đây để tải lên.</div>`;
          } else {
            renderVirtualizedGallery(listEl, sorted, { preserveScroll: true });
          }
        } else {
          let removedDom = 0;
          idSet.forEach((id) => {
            const card = listEl.querySelector(`.exp-item[data-id="${CSS.escape(id)}"]`);
            if (card) {
              clearDetachedTileImages(card);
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
      }
      if (nextItems.some((_x) => false) || curItems.some((x) => idSet.has(x.id) && x.is_folder)) {
        _ctx.syncTreeAfterFolderChange?.();
      }
      _ctx.updateExplorerQuotaText?.();
    }
  }

  function restoreExplorerItemsInPlace(restoredIds, undoEntry) {
    if (!_ctx || !Array.isArray(restoredIds) || !restoredIds.length || !undoEntry) return false;
    const targetEmail = undoEntry.accountEmail || "";
    const targetAcct = normalizeRawEmail(targetEmail);
    const restoredIdSet = new Set(restoredIds);
    const itemsToRestore = [];
    for (const meta of undoEntry.items) {
      if (!restoredIdSet.has(meta.id)) continue;
      const snap = undoEntry.snapshotById.get(meta.id) || _recentSnapshots.get(snapshotKey(targetEmail, meta.id));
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

    let handled = false;
    const matchedForLightbox = [];
    const dual = _ctx.getDualState?.();
    const isDual = _ctx.getExpLayoutMode?.() === "dual" && Boolean(dual);
    const lb = _ctx.getLightboxState?.();
    const lbEmail = normalizeRawEmail(lb?.accountEmail || (isDual ? "" : _ctx.getLastAuthEmail?.()));
    if (isDual) {
      let insertedAny = false;
      ["left", "right"].forEach((side) => {
        const st = dual[side];
        const stAcct = normalizeRawEmail(st?.email);
        if (!st || !targetAcct || !stAcct || stAcct !== targetAcct) return;
        const cur = st.stack[st.stack.length - 1];
        const curId = cur?.id || "root";
        const matching = itemsToRestore.filter((it) => {
          const meta = undoEntry.items.find((m) => m.id === it.id);
          return !meta?.parent_id || meta.parent_id === curId;
        });
        if (!matching.length) return;
        const existing = new Set(st.items.map((x) => x.id));
        let sideInserted = false;
        for (const it of matching) {
          if (!existing.has(it.id)) {
            st.items.push(it);
            existing.add(it.id);
            sideInserted = true;
            insertedAny = true;
          }
        }
        if (sideInserted) _ctx.renderDualPaneInPlace?.(side);
        if (lbEmail && stAcct === lbEmail) {
          matchedForLightbox.push(...matching);
        }
      });
      if (!insertedAny) return false;
      handled = true;
    } else {
      const activeEmail = normalizeRawEmail(_ctx.getLastAuthEmail?.());
      if (!targetAcct || !activeEmail || targetAcct !== activeEmail) return false;
      if (_ctx.getIsExpTrashView?.()) return false;

      const stack = _ctx.getExpStack?.() || [];
      const curFolderId = stack[stack.length - 1]?.id || "root";
      const matching = itemsToRestore.filter((it) => {
        const meta = undoEntry.items.find((m) => m.id === it.id);
        return !meta?.parent_id || meta.parent_id === curFolderId;
      });
      if (!matching.length) return false;
      matchedForLightbox.push(...matching);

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
        if (isGalleryVirtualized()) {
          renderVirtualizedGallery(listEl, sorted, { preserveScroll: true });
        } else {
          const emptyEl = listEl.querySelector(".empty-state");
          if (emptyEl) emptyEl.remove();
          for (const it of matching) {
            if (listEl.querySelector(`.exp-item[data-id="${CSS.escape(it.id)}"]`)) continue;
            const newIdx = sorted.findIndex((x) => x.id === it.id);
            const domItems = listEl.querySelectorAll(".exp-item");
            if (newIdx >= domItems.length && domItems.length < sorted.length) {
              continue;
            }
            const tmp = document.createElement("div");
            tmp.innerHTML = (_ctx.renderExplorerItemHtml?.(it) || "").trim();
            const newEl = tmp.firstElementChild;
            if (newEl) {
              const refNode = newIdx >= 0 ? domItems[newIdx] || null : null;
              if (refNode) listEl.insertBefore(newEl, refNode);
              else listEl.appendChild(newEl);
            }
          }
          _ctx.setExpRenderedCount?.(listEl.querySelectorAll(".exp-item").length);
          listEl.scrollTop = prevTop;
        }
      }
      if (matching.some((it) => it.is_folder)) {
        _ctx.syncTreeAfterFolderChange?.();
      }
      _ctx.updateExplorerQuotaText?.();
      handled = true;
    }

    // Update open Lightbox if applicable (both single-pane and dual-pane)
    if (lb && lb.open && lbEmail && targetAcct && lbEmail === targetAcct && matchedForLightbox.length) {
      const lbExisting = new Set(lb.items.map((x) => x.id));
      const nextLb = [...lb.items];
      let lbAdded = false;
      for (const it of matchedForLightbox) {
        if (!it.is_folder && isLightboxInspectable(it) && !lbExisting.has(it.id)) {
          nextLb.push(it);
          lbExisting.add(it.id);
          lbAdded = true;
        }
      }
      if (lbAdded) {
        _ctx.setLightboxItems?.(nextLb, lb.index);
        _ctx.renderStudioLightboxCurrent?.();
      }
    }
    return handled;
  }

  async function triggerUndoTrash() {
    if (!_undoState || _undoInFlight) return;
    if (Date.now() > _undoState.expiresAt) {
      dismissUndoToast();
      return;
    }
    const entry = _undoState;
    _undoInFlight = true;
    dismissUndoToast();
    const notifyRestore = (msg, kind = "info") => {
      if (_undoState && _undoState !== entry) {
        showToast(msg, kind);
      } else {
        showInfoToast(msg);
      }
    };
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
          notifyRestore(`Đã khôi phục ${label} về ${folderLabel}${acctLabel}`, "info");
        }
      } else if (res?.error) {
        notifyRestore(`Không thể khôi phục: ${res.error}`, "warn");
      }
    } catch (err) {
      notifyRestore(`Không thể khôi phục: ${err?.message || err}`, "warn");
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
    snapshotById.forEach((v, k) => _recentSnapshots.set(snapshotKey(accountEmail, k), v));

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
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function normalizeRawEmail(email) {
    const raw = String(email || "").trim().toLowerCase();
    return raw === "__connected__" ? "" : raw;
  }

  function normalizeAccountKey(email) {
    const ctxEmail = _ctx?.getLastAuthEmail?.() || "";
    const liveEmail = ctxEmail && ctxEmail !== "__connected__" ? ctxEmail : "";
    const stateEmail = (_state && _state.auth && _state.auth.email) || "";
    const raw = String(email || liveEmail || stateEmail || "")
      .trim()
      .toLowerCase();
    const cleaned = raw.replace(/[^a-zA-Z0-9._@-]+/g, "_");
    return cleaned || "default";
  }

  function snapshotKey(accountEmail, id) {
    return `${normalizeAccountKey(accountEmail)}:${id}`;
  }

  let _thumbErrorBound = false;

  function isSafeHttpsUrl(raw) {
    const text = String(raw || "").trim();
    if (!text) return false;
    try {
      const parsed = new URL(text);
      return parsed.protocol === "https:";
    } catch (_err) {
      return false;
    }
  }

  function ensureThumbErrorListener() {
    if (_thumbErrorBound || typeof document === "undefined") return;
    _thumbErrorBound = true;
    // Capture phase is required because <img> error events do not bubble.
    document.addEventListener(
      "error",
      (event) => {
        const target = event && event.target;
        if (target && target.tagName === "IMG" && target.dataset.pdThumb === "1") {
          onThumbError(target);
        }
      },
      true
    );
  }

  function cancelPendingProxyFetches() {
    try {
      const call = window.pywebview?.api?.gallery_cancel_pending?.();
      if (call && typeof call.catch === "function") {
        call.catch(() => {});
      }
    } catch (_err) {
      // Ignore bridge teardown errors
    }
  }

  function buildProxyImageUrl(it, size = 400, accountEmail = "") {
    if (!it || !it.id) return "";
    const proxy = _state && _state.gallery_proxy;
    if (proxy && proxy.base_url && proxy.token) {
      const acct = normalizeAccountKey(accountEmail);
      const ver = it.thumbnailVersion || it.modifiedTimeRaw || "";
      return `${proxy.base_url}/v1/${encodeURIComponent(proxy.token)}/img/${encodeURIComponent(acct)}/${encodeURIComponent(it.id)}?s=${Number(size) || 400}&v=${encodeURIComponent(ver)}`;
    }
    return isSafeHttpsUrl(it.thumbnailLink) ? it.thumbnailLink : "";
  }

  function isImageLikeItem(it) {
    return Boolean(it && !it.is_folder && isLightboxInspectable(it));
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
      if (src) {
        const acctAttr = normalizeAccountKey(accountEmail);
        // Omit crossorigin so no-CORS <img> loads succeed from file:// on WebView2 and WKWebView.
        return `<img src="${escapeHtml(src)}" class="${cls}" data-pd-thumb="1" data-file-id="${escapeHtml(it.id)}" data-account="${escapeHtml(acctAttr)}" data-small="${isSmall ? "1" : "0"}" draggable="false" loading="lazy" referrerpolicy="no-referrer" />`;
      }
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
    if (!imgEl || !imgEl.isConnected || imgEl.dataset.pdHandlingError === "1") return;
    imgEl.dataset.pdHandlingError = "1";
    imgEl.style.display = "none";

    const host = imgEl.parentElement;
    if (!host) return;
    host.querySelectorAll(".pd-thumb-retry-btn, .pd-no-thumb-placeholder").forEach((el) => el.remove());

    const fileId = imgEl.dataset.fileId || "";
    const accountEmail = imgEl.dataset.account || normalizeAccountKey("");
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
    if (!imgEl.isConnected) return;

    if (status === "transient_error" || status === "unknown") {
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
      imgEl.insertAdjacentElement("afterend", btn);
      return;
    }

    const placeholder = document.createElement("div");
    placeholder.className = "pd-no-thumb-placeholder";
    if (isSmall) {
      placeholder.innerHTML = `<span class="pd-no-thumb" style="font-size:16px;">📄</span>`;
    } else {
      placeholder.innerHTML = FILE_SVG;
    }
    imgEl.insertAdjacentElement("afterend", placeholder);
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
        refreshPixelCacheStats();
      });
    }
  }

  // --- Local Editor Handoff & Edit Cache ---
  let _activeHandoffId = "";
  let _editConflictAccountEmail = "";
  let _editConflictPrevFocusEl = null;

  function trapFocusInModal(modalEl, e) {
    if (!modalEl || e.key !== "Tab") return;
    const focusables = Array.from(
      modalEl.querySelectorAll(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => {
      if (el.closest(".hidden")) return false;
      const cs = getComputedStyle(el);
      return cs.display !== "none" && cs.visibility !== "hidden";
    });
    if (!focusables.length) {
      e.preventDefault();
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (!modalEl.contains(active) || active === modalEl) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus();
    } else if (!e.shiftKey && active === last) {
      e.preventDefault();
      first.focus();
    } else if (e.shiftKey && active === first) {
      e.preventDefault();
      last.focus();
    }
  }

  function closeEditConflictModal() {
    _editConflictAccountEmail = "";
    const modal = document.getElementById("pdEditConflictModal");
    if (modal) modal.classList.add("hidden");
    const prev = _editConflictPrevFocusEl;
    _editConflictPrevFocusEl = null;
    if (prev && prev.isConnected && typeof prev.focus === "function") {
      prev.focus();
    }
  }

  function focusEditConflictModal(modal) {
    if (!modal) return;
    if (!_editConflictPrevFocusEl) _editConflictPrevFocusEl = document.activeElement;
    modal.tabIndex = -1;
    modal.focus({ preventScroll: true });
  }

  function ensureEditorProgressToast() {
    let el = document.getElementById("pdEditorProgressToast");
    if (el) return el;
    el = document.createElement("div");
    el.id = "pdEditorProgressToast";
    el.className = "pd-editor-progress-toast hidden";
    el.innerHTML = `
      <span id="pdEditorProgressText">Đang tải ảnh gốc vào Edit Cache...</span>
      <button type="button" class="btn-secondary btn-sm" id="pdEditorCancelBtn">Huỷ</button>
    `;
    document.body.appendChild(el);
    document.getElementById("pdEditorCancelBtn")?.addEventListener("click", async () => {
      const hid = _activeHandoffId;
      _activeHandoffId = "";
      try {
        await window.pywebview?.api?.gallery_cancel_editor_handoff?.(hid);
      } catch (_err) {
        // Ignore cancel errors
      }
      el.classList.add("hidden");
    });
    return el;
  }

  function hideEditorProgressToastFor(handoffId) {
    const hid = String(handoffId || "");
    if (_activeHandoffId && hid !== _activeHandoffId) {
      return false;
    }
    ensureEditorProgressToast().classList.add("hidden");
    if (!hid || hid === _activeHandoffId) {
      _activeHandoffId = "";
    }
    return true;
  }

  function updateEditorProgressToast(payload) {
    if (!payload || typeof payload !== "object") return;
    const state = payload.state || "";
    const hid = String(payload.handoff_id || "");
    const el = ensureEditorProgressToast();
    if (state === "done" || state === "cancelled" || state === "error" || state === "abuse_warning") {
      if (!_activeHandoffId || hid !== _activeHandoffId) {
        return;
      }
      el.classList.add("hidden");
      _activeHandoffId = "";
      if (state === "error" && payload.error) {
        showToast(payload.error, "warn");
      }
      return;
    }
    _activeHandoffId = hid || _activeHandoffId || "";
    const total = Number(payload.total || 0);
    const completed = Number(payload.completed || 0);
    const curName = payload.current_name ? `: ${payload.current_name}` : "";
    const textEl = document.getElementById("pdEditorProgressText");
    if (textEl) {
      textEl.textContent =
        total > 1
          ? `Đang mở trong Editor (${completed}/${total})${curName}`
          : `Đang tải vào Edit Cache${curName}`;
    }
    el.classList.remove("hidden");
  }

  function ensureEditConflictModal() {
    let modal = document.getElementById("pdEditConflictModal");
    if (modal) return modal;
    registerModal("pdEditConflictModal");
    modal = document.createElement("div");
    modal.id = "pdEditConflictModal";
    modal.className = "modal-backdrop hidden";
    modal.innerHTML = `
      <div class="modal modal-lg">
        <div class="modal-header">
          <span class="modal-title" id="pdEditConflictTitle">Phát hiện chỉnh sửa cục bộ trong Edit Cache</span>
          <button type="button" class="icon-close" id="pdEditConflictCloseBtn">×</button>
        </div>
        <div class="modal-body">
          <p class="modal-desc" id="pdEditConflictDesc"></p>
          <div class="pd-edit-conflict-list hidden" id="pdEditConflictList"></div>
        </div>
        <div class="modal-footer" id="pdEditConflictFooter"></div>
      </div>
    `;
    document.body.appendChild(modal);
    document.getElementById("pdEditConflictCloseBtn")?.addEventListener("click", closeEditConflictModal);
    document.addEventListener("keydown", (e) => {
      if (modal.classList.contains("hidden")) return;
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeEditConflictModal();
      } else if (e.key === "Tab") {
        trapFocusInModal(modal, e);
      }
    }, { capture: true });
    return modal;
  }

  function openEditConflictModal(conflicts, items, accountEmail, handoffId) {
    const modal = ensureEditConflictModal();
    const listEl = document.getElementById("pdEditConflictList");
    const descEl = document.getElementById("pdEditConflictDesc");
    const footerEl = document.getElementById("pdEditConflictFooter");
    if (!listEl || !descEl || !footerEl) return;

    const closeModal = closeEditConflictModal;
    _editConflictAccountEmail = normalizeRawEmail(accountEmail);
    const titleEl = document.getElementById("pdEditConflictTitle");
    if (titleEl) titleEl.textContent = "Phát hiện chỉnh sửa cục bộ trong Edit Cache";

    if (conflicts.length === 1) {
      const c = conflicts[0];
      descEl.textContent = `Bản cục bộ "${c.name}" trong Edit Cache khác với bản trên Drive (${c.local_path}). Bạn muốn xử lý thế nào?`;
      listEl.classList.add("hidden");
      listEl.innerHTML = "";
      footerEl.innerHTML = `
        <button type="button" class="btn-secondary" id="pdConflictCancelBtn">Huỷ</button>
        <button type="button" class="btn-secondary" id="pdConflictRevealBtn">Hiện trong Explorer/Finder</button>
        <button type="button" class="btn-secondary" id="pdConflictRedownloadBtn">Tải lại bản gốc từ Drive</button>
        <button type="button" class="btn-primary" id="pdConflictOpenLocalBtn">Mở bản đã chỉnh cục bộ</button>
      `;
      document.getElementById("pdConflictCancelBtn").onclick = closeModal;
      document.getElementById("pdConflictOpenLocalBtn").onclick = () => {
        closeModal();
        openInEditor(items, accountEmail, { [c.file_id]: "open_local" }, handoffId);
      };
      document.getElementById("pdConflictRedownloadBtn").onclick = () => {
        closeModal();
        openInEditor(items, accountEmail, { [c.file_id]: "redownload" }, handoffId);
      };
      document.getElementById("pdConflictRevealBtn").onclick = () => {
        closeModal();
        openInEditor(items, accountEmail, { [c.file_id]: "reveal" }, handoffId);
      };
    } else {
      descEl.textContent = `Có ${conflicts.length} file trong Edit Cache đã được chỉnh sửa cục bộ. Chọn cách xử lý cho từng file hoặc áp dụng hàng loạt:`;
      listEl.classList.remove("hidden");
      listEl.innerHTML = conflicts
        .map(
          (c) => `
          <div class="pd-edit-conflict-row" data-file-id="${escapeHtml(c.file_id)}">
            <div class="pd-edit-conflict-info">
              <div class="pd-edit-conflict-name">${escapeHtml(c.name)}</div>
              <div class="pd-edit-conflict-path">${escapeHtml(c.local_path)}</div>
            </div>
            <select class="text-input pd-conflict-select" data-file-id="${escapeHtml(c.file_id)}" style="width:auto;min-width:190px;">
              <option value="open_local">Mở bản đã chỉnh cục bộ</option>
              <option value="redownload">Tải lại bản gốc từ Drive</option>
              <option value="reveal">Hiện trong Explorer/Finder</option>
            </select>
          </div>`
        )
        .join("");

      footerEl.innerHTML = `
        <button type="button" class="btn-secondary" id="pdConflictAllLocalBtn">Mở cục bộ tất cả</button>
        <button type="button" class="btn-secondary" id="pdConflictAllRedlBtn">Tải lại tất cả</button>
        <button type="button" class="btn-secondary" id="pdConflictCancelBtn">Huỷ</button>
        <button type="button" class="btn-primary" id="pdConflictApplyBtn">Áp dụng</button>
      `;
      document.getElementById("pdConflictCancelBtn").onclick = closeModal;
      document.getElementById("pdConflictAllLocalBtn").onclick = () => {
        listEl.querySelectorAll(".pd-conflict-select").forEach((sel) => {
          sel.value = "open_local";
        });
      };
      document.getElementById("pdConflictAllRedlBtn").onclick = () => {
        listEl.querySelectorAll(".pd-conflict-select").forEach((sel) => {
          sel.value = "redownload";
        });
      };
      document.getElementById("pdConflictApplyBtn").onclick = () => {
        const resMap = {};
        listEl.querySelectorAll(".pd-conflict-select").forEach((sel) => {
          if (sel.dataset.fileId) resMap[sel.dataset.fileId] = sel.value;
        });
        closeModal();
        openInEditor(items, accountEmail, resMap, handoffId);
      };
    }

    modal.classList.remove("hidden");
    focusEditConflictModal(modal);
  }

  function openAbuseConfirmModal(warnings, items, resolvedAccountEmail, prevResolutions, handoffId) {
    const modal = ensureEditConflictModal();
    const listEl = document.getElementById("pdEditConflictList");
    const descEl = document.getElementById("pdEditConflictDesc");
    const footerEl = document.getElementById("pdEditConflictFooter");
    const titleEl = document.getElementById("pdEditConflictTitle");
    if (!listEl || !descEl || !footerEl) return;

    const closeModal = closeEditConflictModal;
    _editConflictAccountEmail = normalizeRawEmail(resolvedAccountEmail);
    if (titleEl) titleEl.textContent = "Cảnh báo bảo mật từ Google Drive";
    const names = warnings.map((w) => w.name || w.file_id).join(", ");
    descEl.textContent = `Google Drive cảnh báo file sau có thể không an toàn: ${names}. Chỉ tiếp tục nếu bạn tin tưởng nguồn file này.`;
    listEl.classList.add("hidden");
    listEl.innerHTML = "";
    footerEl.innerHTML = `
      <button type="button" class="btn-secondary" id="pdAbuseCancelBtn">Huỷ</button>
      <button type="button" class="btn-primary" id="pdAbuseConfirmBtn">Vẫn tải và mở</button>
    `;
    document.getElementById("pdAbuseCancelBtn").onclick = closeModal;
    document.getElementById("pdAbuseConfirmBtn").onclick = () => {
      const nextRes = { ...(prevResolutions || {}) };
      warnings.forEach((w) => {
        if (w.file_id) nextRes[w.file_id] = "acknowledge_abuse";
      });
      closeModal();
      openInEditor(items, resolvedAccountEmail, nextRes, handoffId);
    };
    modal.classList.remove("hidden");
    focusEditConflictModal(modal);
  }

  async function openInEditor(items, accountEmail = "", resolutions = null, handoffId = "") {
    const list = Array.isArray(items) ? items.filter(Boolean) : items ? [items] : [];
    if (!list.length) return { ok: false, error: "Chưa chọn ảnh nào." };
    const api = window.pywebview?.api;
    if (!api?.gallery_open_in_editor) return { ok: false, error: "Bridge chưa sẵn sàng." };

    const resolvedAccountEmail = String(accountEmail || _ctx?.getLastAuthEmail?.() || "").trim().toLowerCase();
    const curStack = _ctx?.getExpStack?.() || [];
    const curFolder = curStack[curStack.length - 1] || { id: "root", name: "My Drive" };
    const normalized = list.map((it) => ({
      ...it,
      parent_id: it.parent_id || curFolder.id || "root",
      parent_name: it.parent_name || curFolder.name || "My Drive",
    }));

    try {
      const res = await api.gallery_open_in_editor(
        normalized,
        resolvedAccountEmail,
        resolutions,
        handoffId
      );
      hideEditorProgressToastFor(res?.handoff_id || handoffId);
      if (res && res.status === "conflict" && Array.isArray(res.conflicts) && res.conflicts.length) {
        openEditConflictModal(res.conflicts, normalized, resolvedAccountEmail, res.handoff_id || "");
        return res;
      }
      if (res && res.status === "abuse_warning" && Array.isArray(res.abuse_warnings) && res.abuse_warnings.length) {
        openAbuseConfirmModal(res.abuse_warnings, normalized, resolvedAccountEmail, resolutions, res.handoff_id || handoffId);
        return res;
      }
      if (res && !res.ok && !res.cancelled && res.error) {
        showToast(res.error, "warn", 6500);
      }
      return res;
    } catch (err) {
      hideEditorProgressToastFor(handoffId);
      showToast(`Lỗi mở Editor: ${err?.message || err}`, "warn");
      return { ok: false, error: String(err) };
    }
  }

  async function revealEditFile(item, accountEmail = "") {
    const api = window.pywebview?.api;
    if (!api?.gallery_reveal_edit_file || !item) return { ok: false };
    const res = await api.gallery_reveal_edit_file(
      item.id || "",
      "",
      item.parent_id || "",
      item.parent_name || "",
      accountEmail || _ctx?.getLastAuthEmail?.() || ""
    );
    if (res && !res.ok && res.error) {
      showToast(res.error, "warn");
    }
    return res;
  }

  function formatEditCacheStats(stats) {
    const usedMb = (Number(stats?.used_bytes || 0) / (1024 * 1024)).toFixed(1);
    const count = Number(stats?.count || 0);
    return `Đã dùng ${usedMb} MB (${count} file gốc)`;
  }

  async function refreshEditCacheStats() {
    const statsLabel = document.getElementById("pdEditCacheStatsText");
    const pathLabel = document.getElementById("pdEditCachePathText");
    if (!window.pywebview?.api?.gallery_edit_cache_stats) return;
    try {
      const res = await window.pywebview.api.gallery_edit_cache_stats();
      if (res && res.ok !== false) {
        if (statsLabel) statsLabel.textContent = formatEditCacheStats(res);
        if (pathLabel) pathLabel.textContent = res.path || "(Mặc định trong AppData cục bộ)";
      }
    } catch (_err) {
      // Ignore transient errors
    }
  }

  function mountEditorSettings() {
    const body = document.querySelector("#settingsModal .modal-body");
    if (!body || document.getElementById("pdEditorSettingsSection")) return;

    const section = document.createElement("div");
    section.className = "modal-section pd-editor-settings";
    section.id = "pdEditorSettingsSection";
    const mode = (_settings && _settings.local_editor_mode) || "default";
    const edPath = (_settings && _settings.local_editor_path) || "";
    const isMac = Boolean(_ctx?.isMacPlatform?.());
    const bundleOptions = isMac
      ? `
        <option value="bundle:com.adobe.Photoshop">Adobe Photoshop (macOS Bundle ID)</option>
        <option value="bundle:com.adobe.LightroomClassicCC7">Adobe Lightroom Classic (macOS Bundle ID)</option>
        <option value="bundle:com.adobe.lightroomCC">Adobe Lightroom CC (macOS Bundle ID)</option>
      `
      : "";

    section.innerHTML = `
      <div class="field-label">LOCAL EDITOR HANDOFF &amp; EDIT CACHE</div>
      <div class="pd-editor-settings-row">
        <select id="pdEditorModeSelect" class="text-input">
          <option value="default">Ứng dụng mặc định của hệ thống</option>
          <option value="path">Chọn ứng dụng / file thực thi</option>
          ${bundleOptions}
        </select>
        <button type="button" class="btn-secondary btn-sm" id="pdChooseEditorBtn">Chọn Editor...</button>
      </div>
      <div class="pd-editor-settings-row">
        <input type="text" id="pdEditorPathInput" class="text-input" placeholder="Đường dẫn Photoshop / Lightroom (.exe hoặc .app)..." value="${escapeHtml(edPath)}" />
      </div>
      <div class="cred-hint">Gợi ý: Hỗ trợ Photoshop, Lightroom Classic (dùng Hiện trong Explorer/Finder nếu cần import Catalog).</div>
      <div class="pd-editor-settings-row hidden" id="pdDetectedEditorsRow" style="flex-wrap:wrap;gap:6px;"></div>
      <div class="pd-editor-settings-row" style="margin-top:10px;">
        <span class="cred-hint" id="pdEditCachePathText" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">Edit Cache mặc định</span>
        <button type="button" class="btn-secondary btn-sm" id="pdChooseEditCacheBtn">Đổi thư mục</button>
        <button type="button" class="btn-secondary btn-sm" id="pdOpenEditCacheBtn">Mở thư mục</button>
        <button type="button" class="btn-secondary btn-sm" id="pdClearEditCacheBtn">Xoá Edit Cache</button>
      </div>
      <div class="cred-hint" id="pdEditCacheStatsText">Đã dùng 0.0 MB (0 file gốc)</div>
    `;
    body.appendChild(section);

    const modeSelect = document.getElementById("pdEditorModeSelect");
    const pathInput = document.getElementById("pdEditorPathInput");
    if (modeSelect) {
      if (mode === "bundle_id" && edPath && isMac) {
        modeSelect.value = `bundle:${edPath}`;
      } else {
        modeSelect.value = mode === "path" ? "path" : "default";
      }
      modeSelect.addEventListener("change", () => {
        const val = modeSelect.value;
        if (val.startsWith("bundle:") && pathInput) {
          pathInput.value = val.slice("bundle:".length);
        }
      });
    }

    if (!isMac && window.pywebview?.api?.gallery_detect_editors) {
      window.pywebview.api.gallery_detect_editors().then((res) => {
        const row = document.getElementById("pdDetectedEditorsRow");
        const list = Array.isArray(res?.editors) ? res.editors : [];
        if (!row || !list.length) return;
        row.classList.remove("hidden");
        row.innerHTML = list
          .map(
            (ed, i) =>
              `<button type="button" class="btn-mini pd-detected-editor-btn" data-idx="${i}" title="${escapeHtml(ed.path)}">⚡ ${escapeHtml(ed.label)}</button>`
          )
          .join("");
        row.querySelectorAll(".pd-detected-editor-btn").forEach((btn) => {
          btn.addEventListener("click", () => {
            const ed = list[Number(btn.dataset.idx)];
            if (!ed) return;
            if (modeSelect) modeSelect.value = "path";
            if (pathInput) pathInput.value = ed.path;
          });
        });
      }).catch(() => {});
    }

    document.getElementById("pdChooseEditorBtn")?.addEventListener("click", async () => {
      const res = await window.pywebview?.api?.gallery_choose_editor?.();
      if (res && res.ok && res.path) {
        if (modeSelect) modeSelect.value = "path";
        if (pathInput) pathInput.value = res.path;
      }
    });

    document.getElementById("pdChooseEditCacheBtn")?.addEventListener("click", async () => {
      const res = await window.pywebview?.api?.gallery_choose_edit_cache_dir?.();
      if (res && res.ok) {
        syncSettings({ edit_cache_dir: res.path || "" });
        refreshEditCacheStats();
      } else if (res && !res.ok && !res.cancelled && res.error) {
        showToast(res.error, "warn");
      }
    });

    document.getElementById("pdOpenEditCacheBtn")?.addEventListener("click", async () => {
      await window.pywebview?.api?.gallery_open_edit_cache_dir?.();
    });

    document.getElementById("pdClearEditCacheBtn")?.addEventListener("click", async () => {
      const res = await window.pywebview?.api?.gallery_clear_edit_cache?.();
      const statsLabel = document.getElementById("pdEditCacheStatsText");
      if (res && res.ok === false && res.error) {
        showToast(res.error, "warn");
      }
      if (statsLabel && res && typeof res.used_bytes === "number") {
        statsLabel.textContent = formatEditCacheStats(res);
      }
    });

    document.getElementById("settingsBtn")?.addEventListener("click", () => {
      refreshEditCacheStats();
    });
  }

  function onReloadSettingsModal(settings) {
    const src = settings && typeof settings === "object" ? settings : _settings;
    if (!src) return;
    const pcInput = document.getElementById("pdPixelCacheMaxMbInput");
    if (pcInput) {
      pcInput.value = String(Math.max(100, Math.min(200, Number(src.pixel_cache_max_mb || 150))));
    }
    const settingCb = document.getElementById("settingAutoCopyShareLinkCheck");
    if (settingCb) {
      settingCb.checked = src.auto_copy_share_link !== false;
    }
    const modeSelect = document.getElementById("pdEditorModeSelect");
    const pathInput = document.getElementById("pdEditorPathInput");
    if (modeSelect) {
      const isMac = Boolean(_ctx?.isMacPlatform?.());
      const curMode = src.local_editor_mode || "default";
      const curPath = src.local_editor_path || "";
      if (curMode === "bundle_id" && curPath && isMac) {
        modeSelect.value = `bundle:${curPath}`;
      } else {
        modeSelect.value = curMode === "path" ? "path" : "default";
      }
      if (pathInput) pathInput.value = curPath;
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
    ensureThumbErrorListener();
    ensureUndoToastEl();
    mountPixelCacheSettings();
    refreshPixelCacheStats();
    mountEditorSettings();
    refreshEditCacheStats();
    mountAutoShareControls(_settings);
    mountGalleryControls(_settings);
  }

  function onSaveSettings(settings) {
    if (settings && typeof settings === "object") {
      const modal = document.getElementById("settingsModal");
      const modalOpen = Boolean(modal && !modal.classList.contains("hidden"));
      if (!modalOpen) return;
      const input = document.getElementById("pdPixelCacheMaxMbInput");
      if (input) {
        settings.pixel_cache_max_mb = Math.max(100, Math.min(200, Number(input.value || 150) || 150));
      }
      const modeSelect = document.getElementById("pdEditorModeSelect");
      const pathInput = document.getElementById("pdEditorPathInput");
      if (modeSelect) {
        const val = modeSelect.value || "default";
        if (val.startsWith("bundle:")) {
          settings.local_editor_mode = "bundle_id";
          settings.local_editor_path = val.slice("bundle:".length);
        } else {
          settings.local_editor_mode = val === "path" ? "path" : "default";
          settings.local_editor_path = pathInput ? pathInput.value.trim() : "";
        }
      }
      const settingCb = document.getElementById("settingAutoCopyShareLinkCheck");
      if (settingCb) {
        settings.auto_copy_share_link = Boolean(settingCb.checked);
      }
    }
  }

  function onSettingsSaved(committedSettings, prevSettings) {
    if (!committedSettings || typeof committedSettings !== "object") return;
    _settings = committedSettings;
    const input = document.getElementById("pdPixelCacheMaxMbInput");
    if (input) {
      input.value = String(Math.max(100, Math.min(200, Number(committedSettings.pixel_cache_max_mb || 150) || 150)));
    }
    const prevAutoShare = Boolean(prevSettings?.auto_copy_share_link !== false);
    const nextAutoShare = Boolean(committedSettings.auto_copy_share_link !== false);
    if (prevAutoShare !== nextAutoShare) {
      syncAutoShareCheckboxes(nextAutoShare, true);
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
    if (type === "auth" && payload && typeof payload === "object") {
      _state = _state || {};
      _state.auth = Object.assign({}, _state.auth || {}, payload);
    } else if (type === "explorer_op" && payload && payload.op === "trash") {
      if (payload.busy) {
        showProgressToast(payload.message || "Đang xoá...");
      } else if (_undoState && Date.now() < _undoState.expiresAt) {
        clearUndoTimers();
        renderUndoCountdown();
        _undoTimerId = setInterval(renderUndoCountdown, 1000);
      } else {
        dismissUndoToast();
      }
    } else if (type === "explorer_trashed" && payload) {
      const items = Array.isArray(payload.items) ? payload.items : [];
      const ids = items.map((x) => x.id).filter(Boolean);
      const acct = payload.account_email || "";
      startUndoToast(payload);
      removeExplorerItemsInPlace(ids, acct);
      _ctx?.invalidateCleanerResult?.();
    } else if (type === "explorer_permanent_delete") {
      if (_undoState) {
        const evAcct = normalizeRawEmail(payload?.account_email);
        const undoAcct = normalizeRawEmail(_undoState.accountEmail);
        const acctMatch = !evAcct || !undoAcct || evAcct === undoAcct;
        const evIds = Array.isArray(payload?.file_ids) ? payload.file_ids : [];
        const idOverlap = !evIds.length || evIds.some((id) => _undoState.ids?.includes(id));
        if (acctMatch && idOverlap) dismissUndoToast();
      }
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
    } else if (type === "editor_handoff_status" && payload) {
      updateEditorProgressToast(payload);
    }
  }

  function onAccountChanged(newEmail, _prevEmail) {
    _state = _state || {};
    _state.auth = _state.auth || {};
    _state.auth.connected = Boolean(newEmail);
    if (!newEmail) {
      _state.auth.email = "";
    } else if (newEmail !== "__connected__") {
      _state.auth.email = String(newEmail);
    }
    cancelPendingProxyFetches();
    // Keep _undoState intact across account switches so Undo restores on the originating account.
    if (_ctx?.getLightboxState?.()?.open) {
      _ctx?.closeStudioLightbox?.();
    }
  }

  function onAccountRemoved(removedEmail) {
    const removed = normalizeRawEmail(removedEmail);
    if (!removed) return;
    const prefix = `${normalizeAccountKey(removed)}:`;
    for (const key of Array.from(_recentSnapshots.keys())) {
      if (key.startsWith(prefix)) _recentSnapshots.delete(key);
    }
    if (_undoState && normalizeRawEmail(_undoState.accountEmail) === removed) {
      dismissUndoToast();
    }
    const lb = _ctx?.getLightboxState?.();
    if (lb?.open && normalizeRawEmail(lb.accountEmail) === removed) {
      _ctx?.closeStudioLightbox?.();
    }
    const conflictModal = document.getElementById("pdEditConflictModal");
    if (conflictModal && !conflictModal.classList.contains("hidden") && _editConflictAccountEmail === removed) {
      closeEditConflictModal();
    }
  }

  // --- Lightbox Slideshow, RAW Placeholder & Prefetch (ADR-0001) ---
  let _lbPrefetchTimer = null;
  let _lbPrefetchImgs = [];
  let _lbSlideshowPlaying = false;
  let _lbSlideshowTimer = null;
  let _lbSlideshowSec = 3;
  const _lbNoThumbIds = new Set();

  function syncSlideshowUi() {
    const btn = document.getElementById("lbSlideshowBtn");
    if (btn) {
      btn.setAttribute("aria-pressed", _lbSlideshowPlaying ? "true" : "false");
      btn.classList.toggle("pd-lb-slideshow-active", _lbSlideshowPlaying);
      btn.textContent = _lbSlideshowPlaying ? "⏸ Tạm dừng" : "▶ Trình chiếu";
    }
    const sel = document.getElementById("lbSlideshowSec");
    if (sel && String(sel.value) !== String(_lbSlideshowSec)) {
      sel.value = String(_lbSlideshowSec);
    }
  }

  function clearLightboxSlideshowTimer() {
    if (_lbSlideshowTimer) {
      clearTimeout(_lbSlideshowTimer);
      _lbSlideshowTimer = null;
    }
  }

  function pauseLightboxSlideshow() {
    clearLightboxSlideshowTimer();
    if (_lbSlideshowPlaying) {
      _lbSlideshowPlaying = false;
      syncSlideshowUi();
    }
  }

  function isPreviewableLightboxItem(item) {
    if (!item) return false;
    if (_lbNoThumbIds.has(item.id)) return false;
    return Boolean(item.thumbnailLink || item.from_cache);
  }

  function findNextSlideshowIndex(items, fromIdx) {
    if (!Array.isArray(items) || items.length <= 1) return -1;
    for (let off = 1; off < items.length; off++) {
      const idx = (fromIdx + off) % items.length;
      if (isPreviewableLightboxItem(items[idx])) return idx;
    }
    return -1;
  }

  function scheduleLightboxSlideshowStep() {
    clearLightboxSlideshowTimer();
    const lb = _ctx?.getLightboxState?.();
    if (!_lbSlideshowPlaying || !lb?.imageLoaded || !lb?.open) return;
    _lbSlideshowTimer = setTimeout(() => {
      _lbSlideshowTimer = null;
      const curLb = _ctx?.getLightboxState?.();
      if (!_lbSlideshowPlaying || !curLb?.open) return;
      const items = curLb.items || [];
      const nextIdx = findNextSlideshowIndex(items, curLb.index);
      if (nextIdx < 0) {
        pauseLightboxSlideshow();
        showToast("Không có ảnh xem trước nào trong thư mục để trình chiếu.", "info");
        return;
      }
      _ctx?.setLightboxItems?.(items, nextIdx);
      _ctx?.renderStudioLightboxCurrent?.();
    }, Math.max(2, _lbSlideshowSec) * 1000);
  }

  function toggleLightboxSlideshow() {
    if (_lbSlideshowPlaying) {
      pauseLightboxSlideshow();
      return;
    }
    const lb = _ctx?.getLightboxState?.();
    const items = lb?.items || [];
    const idx = typeof lb?.index === "number" ? lb.index : 0;
    const nextIdx = findNextSlideshowIndex(items, idx);
    if (nextIdx < 0) {
      pauseLightboxSlideshow();
      showToast("Không có ảnh xem trước nào trong thư mục để trình chiếu.", "info");
      return;
    }
    if ((lb?.zoom || 1) > 1.01) _ctx?.setLightboxZoom?.(1);
    _lbSlideshowPlaying = true;
    syncSlideshowUi();
    const cur = items[idx];
    if (!isPreviewableLightboxItem(cur)) {
      _ctx?.setLightboxItems?.(items, nextIdx);
      _ctx?.renderStudioLightboxCurrent?.();
    } else {
      scheduleLightboxSlideshowStep();
    }
  }

  function initLightboxSlideshow(savedSec) {
    _lbNoThumbIds.clear();
    pauseLightboxSlideshow();
    const sec = Number(savedSec);
    _lbSlideshowSec = [2, 3, 5, 10].includes(sec) ? sec : 3;
    syncSlideshowUi();
  }

  function setLightboxSlideshowSec(sec) {
    const parsed = Number(sec);
    _lbSlideshowSec = [2, 3, 5, 10].includes(parsed) ? parsed : 3;
    if (_lbSlideshowPlaying) scheduleLightboxSlideshowStep();
    return _lbSlideshowSec;
  }

  function handleLightboxNoThumb(cur) {
    if (cur?.id) _lbNoThumbIds.add(cur.id);
    showLightboxRawPlaceholder(cur);
    if (_lbSlideshowPlaying) {
      const lb = _ctx?.getLightboxState?.();
      const items = lb?.items || [];
      const nextIdx = findNextSlideshowIndex(items, lb?.index ?? 0);
      if (nextIdx < 0) {
        pauseLightboxSlideshow();
        showToast("Không có ảnh xem trước nào trong thư mục để trình chiếu.", "info");
      } else {
        _ctx?.setLightboxItems?.(items, nextIdx);
        _ctx?.renderStudioLightboxCurrent?.();
      }
    }
  }

  function hideLightboxRawPlaceholder() {
    const card = document.getElementById("lbRawPlaceholder");
    if (card) {
      card.classList.add("hidden");
      card.innerHTML = "";
    }
  }

  function showLightboxRawPlaceholder(cur) {
    const img = document.getElementById("lightboxImg");
    if (img) {
      img.classList.remove("pd-lb-blurup");
      img.removeAttribute("src");
      img.style.display = "none";
    }
    const card = document.getElementById("lbRawPlaceholder");
    if (!card || !cur) return;
    const badge = getFormatBadge(cur) || "RAW";
    const ts = cur.imageMediaMetadata?.time || cur.modifiedTimeRaw || cur.modifiedTime || "";
    const metaParts = [];
    if (cur.size) {
      metaParts.push(_ctx?.formatBytes ? _ctx.formatBytes(cur.size) : `${cur.size} B`);
    }
    if (ts) metaParts.push(ts);
    card.innerHTML = `
      <span class="pd-lb-raw-badge">${escapeHtml(badge)}</span>
      <div class="pd-lb-raw-name">${escapeHtml(cur.name || "")}</div>
      <div class="pd-lb-raw-meta">${escapeHtml(metaParts.join(" · ") || "RAW Asset")}</div>
      <div class="pd-lb-raw-actions">
        <button type="button" class="btn-primary" id="lbRawEditorBtn">🎨 Mở trong Editor</button>
        <button type="button" class="btn-secondary" id="lbRawDownloadBtn">↓ Tải về</button>
        <button type="button" class="btn-secondary" id="lbRawRevealBtn">📂 Hiện trong Explorer/Finder</button>
      </div>
    `;
    card.classList.remove("hidden");
    const acct = _ctx?.getLightboxState?.()?.accountEmail || _ctx?.getLastAuthEmail?.() || "";
    document.getElementById("lbRawEditorBtn")?.addEventListener("click", () => {
      pauseLightboxSlideshow();
      openInEditor([cur], acct);
    });
    document.getElementById("lbRawDownloadBtn")?.addEventListener("click", () => {
      document.getElementById("lbDownloadBtn")?.click();
    });
    document.getElementById("lbRawRevealBtn")?.addEventListener("click", () => {
      revealEditFile(cur, acct);
    });
  }

  function showLightboxTransientError(cur, onRetry) {
    const img = document.getElementById("lightboxImg");
    if (img) {
      img.classList.remove("pd-lb-blurup");
      img.removeAttribute("src");
      img.style.display = "none";
    }
    const card = document.getElementById("lbRawPlaceholder");
    if (!card || !cur) return;
    card.innerHTML = `
      <span class="pd-lb-raw-badge">⚠ 503</span>
      <div class="pd-lb-raw-name">${escapeHtml(cur.name || "")}</div>
      <div class="pd-lb-raw-meta">Không thể tải ảnh xem trước (lỗi tạm thời hoặc giới hạn tốc độ Drive).</div>
      <div class="pd-lb-raw-actions">
        <button type="button" class="btn-primary" id="lbRetryPreviewBtn">↻ Thử lại</button>
        <button type="button" class="btn-secondary" id="lbErrDownloadBtn">↓ Tải về</button>
      </div>
    `;
    card.classList.remove("hidden");
    document.getElementById("lbRetryPreviewBtn")?.addEventListener("click", () => {
      if (typeof onRetry === "function") onRetry();
    });
    document.getElementById("lbErrDownloadBtn")?.addEventListener("click", () => {
      document.getElementById("lbDownloadBtn")?.click();
    });
  }

  function abortLightboxPrefetch(opts = null) {
    if (_lbPrefetchTimer) {
      clearTimeout(_lbPrefetchTimer);
      _lbPrefetchTimer = null;
    }
    for (const pre of _lbPrefetchImgs) {
      pre.onload = null;
      pre.onerror = null;
      pre.src = "";
    }
    _lbPrefetchImgs = [];
    if (!opts || opts.cancelBackend !== false) {
      cancelPendingProxyFetches();
    }
  }

  function scheduleLightboxPrefetch(seq) {
    abortLightboxPrefetch({ cancelBackend: false });
    const lb = _ctx?.getLightboxState?.();
    const items = lb?.items || [];
    if (items.length <= 1) return;
    _lbPrefetchTimer = setTimeout(() => {
      _lbPrefetchTimer = null;
      const curLb = _ctx?.getLightboxState?.();
      if (!curLb?.open || seq !== curLb.renderSeq) return;
      const curItems = curLb.items || [];
      if (curItems.length <= 1) return;
      const offsets = [1, 2, -1];
      const seen = new Set();
      for (const off of offsets) {
        const idx = (curLb.index + off + curItems.length) % curItems.length;
        const target = curItems[idx];
        if (!target || seen.has(target.id)) continue;
        if (!target.thumbnailLink && !target.from_cache) continue;
        seen.add(target.id);
        const url = buildProxyImageUrl(target, 2048, curLb.accountEmail);
        if (!url) continue;
        const pre = new Image();
        pre.referrerPolicy = "no-referrer";
        pre.src = url;
        _lbPrefetchImgs.push(pre);
      }
    }, 150);
  }

  // --- 3. Public Extension Contracts ---
  window.PhotoDriveHooks = {
    onInit,
    onSaveSettings,
    onSettingsSaved,
    onReloadSettingsModal,
    onBackendEvent,
    onAccountChanged,
    onAccountRemoved,
    removeExplorerItemsInPlace,
    renameExplorerItemInPlace,
    buildProxyImageUrl,
    renderThumbHtml,
    onThumbError,
    filterGalleryItems,
    renderGalleryItemHtml,
    syncGalleryListClasses,
    syncSpecialViewState,
    isGalleryVirtualized,
    resetVirtualState,
    trapFocusInModal,
    getVirtualGridColumns,
    renderVirtualizedGallery,
    refreshVirtualGalleryInPlace,
    onVirtualGalleryScroll,
    scrollVirtualGalleryToIndex,
    getFirstVisibleVirtualAnchor,
    getVirtualItemsInViewportRect,
    clearDetachedTileImages,
    openInEditor,
    revealEditFile,
    showToast,
    PHOTOS_EXTS,
    RAW_EXTS,
    VIDEO_EXTS,
    classifyMedia,
    getFormatBadge,
    isLightboxInspectable,
    syncSlideshowUi,
    toggleLightboxSlideshow,
    scheduleLightboxSlideshowStep,
    clearLightboxSlideshowTimer,
    pauseLightboxSlideshow,
    isPreviewableLightboxItem,
    initLightboxSlideshow,
    setLightboxSlideshowSec,
    handleLightboxNoThumb,
    showLightboxRawPlaceholder,
    showLightboxTransientError,
    hideLightboxRawPlaceholder,
    scheduleLightboxPrefetch,
    abortLightboxPrefetch,
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
    buildProxyImageUrl,
    refreshPixelCacheStats,
    openInEditor,
    revealEditFile,
    showToast,
    PHOTOS_EXTS,
    RAW_EXTS,
    VIDEO_EXTS,
    classifyMedia,
    getFormatBadge,
    isLightboxInspectable,
    getAutoCopyShareNext: () => {
      const cb = document.getElementById("expAutoShareCheck");
      if (cb) return Boolean(cb.checked);
      return _settings?.auto_copy_share_link !== false;
    },
  };
})();