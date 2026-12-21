const $ = (id) => document.getElementById(id);
const extraModalIds = new Set();

function isMacPlatform() {
  const plat = (typeof navigator !== "undefined" && navigator.platform) || "";
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) || "";
  return /^Mac/i.test(plat) || /Macintosh|Mac OS X/i.test(ua);
}

function isModKey(e) {
  if (!e) return false;
  return isMacPlatform() ? Boolean(e.metaKey && !e.ctrlKey) : Boolean(e.ctrlKey && !e.metaKey);
}

function isExplorerVisible() {
  const tab = $("tabExplorer");
  const card = $("explorerCard");
  if (!tab || tab.classList.contains("hidden")) return false;
  if (!card || card.classList.contains("hidden")) return false;
  return true;
}

function hasOpenModal() {
  const baseIds = ["settingsModal", "previewModal", "uploadConflictModal", "expNameModal", "lightboxModal", "loginGuideModal"];
  for (const id of baseIds) {
    const el = $(id);
    if (el && !el.classList.contains("hidden")) return true;
  }
  for (const id of extraModalIds) {
    const el = $(id);
    if (el && !el.classList.contains("hidden")) return true;
  }
  return false;
}

function hasNonLightboxModal() {
  const nonLbIds = ["settingsModal", "previewModal", "uploadConflictModal", "expNameModal", "loginGuideModal"];
  for (const id of nonLbIds) {
    const el = $(id);
    if (el && !el.classList.contains("hidden")) return true;
  }
  for (const id of extraModalIds) {
    if (id === "lightboxModal") continue;
    const el = $(id);
    if (el && !el.classList.contains("hidden")) return true;
  }
  return false;
}

window.PhotoDriveHelpers = {
  isMacPlatform,
  isModKey,
  isExplorerVisible,
  hasOpenModal,
};

let currentSettings = {
  download_dir: "",
  recent_dirs: [],
  speed_mode: "auto",
  custom_workers: 6,
  upload_workers: 4,
  upload_conflict_mode: "ask",
  api_key: "",
  duplicate_mode: "rename",
  export_google_docs: true,
  verify_md5: true,
  max_speed_mbps: 0,
  reserve_bandwidth_pct: 20,
  clipboard_watch: true,
  notify_on_done: true,
  minimize_to_tray: true,
  auto_shutdown_mode: "off",
  hide_legacy_cross_copy_controls: true,
};

let logs = [];
let lastClipText = "";
let clipTimer = null;
let previewData = null;
let previewSelectedIds = new Set();
let loginGuideUrl = "";
let expStack = [{ id: "root", name: "My Drive" }];
let expItemsCache = [];
let expItemsById = new Map();
let expSortedCache = [];
let expRenderedCount = 0;
const EXP_BATCH_SIZE = 150;
const EXP_COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
let expLoadSeq = 0;
let expStreamActiveSeq = 0;
let expStreamFolderId = "";
let expPendingThumbIds = new Set();
let expThumbSyncAttempts = 0;
const dualLoadSeq = { left: 0, right: 0 };

function rebuildExpItemsById() {
  const m = new Map();
  for (let i = 0; i < expItemsCache.length; i++) {
    const it = expItemsCache[i];
    if (it && it.id) m.set(it.id, it);
  }
  expItemsById = m;
}
let expViewMode = "md";
let expSortBy = "name";
let expSortDir = "asc";
let expSelectedIds = new Set();
let expSelectionAnchorId = null;
let expSelectionFocusId = null;
let expTreeFocusedId = null;
let expFreeBytesText = "";
let expJustFinishedMarquee = false;
const expPinnedNewFolders = new Map(); // parentId -> Map<folderId, { item, ts }>
const expPendingRenames = new Map();   // itemId -> { name, ts }
let expClipboard = { mode: null, ids: [] };
let lastAuthEmail = "";
let authEpoch = 0;
let expTreeQuotaSeq = 0;
let cleanerLoadSeq = 0;

function normalizeAcctEmail(email) {
  const raw = String(email || "").trim().toLowerCase();
  return raw === "__connected__" ? "" : raw;
}

let savedAccounts = [];
let expLayoutMode = "single"; // "single" | "dual"
const dualState = {
  left: { email: "", stack: [{ id: "root", name: "My Drive" }], items: [], selectedIds: new Set(), anchorId: null, query: "", quotaInfo: null },
  right: { email: "", stack: [{ id: "root", name: "My Drive" }], items: [], selectedIds: new Set(), anchorId: null, query: "", quotaInfo: null },
};
let activeDualPane = "left";
let dualViewMode = "list"; // "list" | "grid"
let lastOsDropTargetKey = "";
let lastTransferJobsSig = "";
let latestTransferJobsMap = {};
let expandedTransferJobIds = new Set();
let transferJobDrawerState = {};
let lastUploadDoneCount = 0;
let lastJobsSig = "";
let lastUploadJobsSig = "";
let latestJobsMap = {};
let expandedJobIds = new Set();
let jobDrawerState = {};
let latestUploadJobsMap = {};
let expandedUploadJobIds = new Set();
let uploadJobDrawerState = {};
let previewSearchQuery = "";
let previewLimit = 300;
let previewPendingText = "";
let previewScanSeq = 0;
let expTreeLoaded = false;
let isExpTrashView = false;
let treeChildrenMap = {};
let treeExpanded = new Set(["root"]);
let treeRootName = "Drive của tôi";
let expSearchTimer = null;
let expSearchSeq = 0;
let expSearchMode = ""; // "" | "cache" | "local" | "online"
let expFolderItemsBackup = null;

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let val = bytes;
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024;
    i++;
  }
  return `${val.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

function formatSpeed(bps) {
  if (!bps || bps <= 0) return "";
  return `${formatBytes(bps)}/s`;
}

function formatDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return "0s";
  const total = Math.max(1, Math.round(seconds));
  if (total < 60) return `${total}s`;
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (days > 0) return hours > 0 ? `${days} ngày ${hours}g` : `${days} ngày`;
  if (hours > 0) return mins > 0 ? `${hours}g ${String(mins).padStart(2, "0")}p` : `${hours}g`;
  return secs > 0 ? `${mins}p ${String(secs).padStart(2, "0")}s` : `${mins}p`;
}

function formatFinishClock(etaSec) {
  if (!Number.isFinite(etaSec) || etaSec < 60 || etaSec >= 86400 * 7) return "";
  const now = new Date();
  const fin = new Date(now.getTime() + etaSec * 1000);
  const hh = String(fin.getHours()).padStart(2, "0");
  const mm = String(fin.getMinutes()).padStart(2, "0");
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const startOfFin = new Date(fin.getFullYear(), fin.getMonth(), fin.getDate());
  const dayDiff = Math.round((startOfFin - startOfToday) / 86400000);
  const suffix = dayDiff === 1 ? " ngày mai" : dayDiff > 1 ? ` (+${dayDiff} ngày)` : "";
  return `xong ~${hh}:${mm}${suffix}`;
}

function resolveJobEtaSec(job, doneBytes) {
  if (job.eta_sec && job.eta_sec > 0) return job.eta_sec;
  const remaining = Math.max(0, (job.total_bytes || 0) - (doneBytes || 0));
  if (remaining > 0 && job.speed_bps > 0) return remaining / job.speed_bps;
  return 0;
}

function formatEtaLabel(etaSec, includeClock = true) {
  if (!Number.isFinite(etaSec) || etaSec <= 0) return "";
  const dur = formatDuration(etaSec);
  const clock = includeClock ? formatFinishClock(etaSec) : "";
  return clock ? `Còn ~${dur} (${clock})` : `Còn ~${dur}`;
}

function shortenPath(p) {
  if (!p) return "...";
  if (p.length <= 42) return p;
  const parts = p.split(/[/\\]/);
  if (parts.length <= 2) return p;
  return `.../${parts.slice(-2).join("/")}`;
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isSafeImageUrl(raw) {
  const text = String(raw || "").trim();
  if (!text) return false;
  try {
    const parsed = new URL(text);
    if (parsed.protocol === "https:") return true;
    return (
      parsed.protocol === "http:" &&
      parsed.hostname === "127.0.0.1" &&
      /^\d+$/.test(parsed.port) &&
      !parsed.username &&
      !parsed.password
    );
  } catch (_err) {
    return false;
  }
}

function isSafeExternalUrl(raw) {
  const text = String(raw || "").trim();
  if (!/^https?:\/\//i.test(text)) return false;
  try {
    const parsed = new URL(text);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch (_err) {
    return false;
  }
}

function extractDriveFolderId(raw) {
  const text = String(raw || "").trim().replace(/^[<>"']+|[<>"']+$/g, "");
  if (!text) return "";
  const idRe = /^[A-Za-z0-9_-]{10,80}$/;
  const normalized = /^https?:\/\//i.test(text) ? text : `https://${text}`;
  let parsed;
  try {
    parsed = new URL(normalized);
  } catch (_err) {
    return "";
  }
  const host = parsed.hostname.toLowerCase();
  if (host !== "drive.google.com" && host !== "docs.google.com") return "";
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return "";
  const folderMatch = parsed.pathname.match(/\/drive\/(?:u\/\d+\/)?folders\/([A-Za-z0-9_-]+)/);
  if (folderMatch && idRe.test(folderMatch[1])) return folderMatch[1];
  const fileMatch =
    parsed.pathname.match(/\/file\/d\/([A-Za-z0-9_-]+)/) ||
    parsed.pathname.match(/\/(?:document|spreadsheets|presentation|drawings)\/d\/([A-Za-z0-9_-]+)/);
  if (fileMatch && idRe.test(fileMatch[1])) return fileMatch[1];
  const qid = (parsed.searchParams.get("id") || "").trim();
  if (idRe.test(qid)) return qid;
  return "";
}

function bindJobListActions(listEl, handlers) {
  if (!listEl || listEl._pdActionsBound) return;
  listEl._pdActionsBound = true;
  listEl.addEventListener("click", (e) => {
    const el = e.target.closest("[data-action]");
    if (!el || !listEl.contains(el)) return;
    const action = el.dataset.action;
    const handler = handlers[action];
    if (!handler) return;
    if (action !== "toggle") e.stopPropagation();
    handler(el.dataset.jobId, el);
  });
}

// Capture phase is required because <img> error events do not bubble.
document.addEventListener(
  "error",
  (e) => {
    const target = e && e.target;
    if (target && target.tagName === "IMG" && target.dataset.expThumb === "1") {
      target.style.display = "none";
    }
  },
  true
);

window.onBackendEvent = function (type, payload) {
  if (type === "jobs") {
    renderJobs(payload);
  } else if (type === "upload_jobs") {
    renderUploadJobs(payload);
    const doneNow = (payload || []).filter((j) => j.status === "done").length;
    if (doneNow > lastUploadDoneCount) {
      lastUploadDoneCount = doneNow;
      if (!$("tabExplorer").classList.contains("hidden")) {
        if (expPendingThumbIds.size > 0) {
          const cur = expStack[expStack.length - 1];
          if (cur) scheduleExplorerThumbnailSync(cur.id);
        }
      } else {
        treeChildrenMap = {};
      }
    }
  } else if (type === "log") {
    appendLog(payload);
  } else if (type === "auth") {
    const prevAccountEmails = savedAccounts.map((a) => normalizeAcctEmail(a && a.email)).filter(Boolean);
    const prevEmail = lastAuthEmail;
    renderAuthStatus(payload, { skipDualSync: true });
    const nextAccountSet = new Set(savedAccounts.map((a) => normalizeAcctEmail(a && a.email)).filter(Boolean));
    const newEmail = payload.connected === "true" || payload.connected === true ? (payload.email || "__connected__") : "";
    const removedSet = new Set(prevAccountEmails.filter((em) => !nextAccountSet.has(em)));
    const prevNorm = normalizeAcctEmail(prevEmail);
    const newNorm = normalizeAcctEmail(newEmail);
    if (prevNorm && !newNorm && !nextAccountSet.has(prevNorm)) {
      removedSet.add(prevNorm);
    }

    const resetSides = [];
    for (const removed of removedSet) {
      if (normalizeAcctEmail(lbAccountEmail) === removed) {
        closeExpNameModal(null);
      }
      ["left", "right"].forEach((side) => {
        if (normalizeAcctEmail(dualState[side].email) === removed) {
          resetDualPaneState(side);
          resetSides.push(side);
        }
      });
      window.PhotoDriveHooks?.onAccountRemoved?.(removed);
    }

    if (newEmail !== lastAuthEmail) {
      closeExpNameModal(null);
      authEpoch++;
      lastAuthEmail = newEmail;
      expLoadSeq++;
      expTreeQuotaSeq++;
      expSearchSeq++;
      cleanerLoadSeq++;
      expTreeLoaded = false;
      treeChildrenMap = {};
      treeExpanded = new Set(["root"]);
      treeRootName = "Drive của tôi";
      expStack = [{ id: "root", name: "My Drive" }];
      expItemsCache = [];
      expItemsById.clear();
      expSortedCache = [];
      expFolderItemsBackup = null;
      expPendingThumbIds.clear();
      expSelectedIds.clear();
      expSelectionAnchorId = null;
      expSelectionFocusId = null;
      expTreeFocusedId = null;
      expRenderedCount = 0;
      expClipboard = { mode: null, ids: [] };
      expPinnedNewFolders.clear();
      expPendingRenames.clear();
      clearTimeout(expSearchTimer);
      expSearchTimer = null;
      clearTimeout(expThumbSyncTimer);
      expThumbSyncTimer = null;
      expThumbSyncAttempts = 0;
      expSearchMode = "";
      hideExpSearchBanner();
      isExpTrashView = false;
      expFreeBytesText = "";
      lastOsDropTargetKey = "";
      if ($("expSearchInput")) $("expSearchInput").value = "";
      $("expSearchClearBtn")?.classList.add("hidden");
      const expListEl = $("explorerList");
      if (expListEl) {
        window.PhotoDriveHooks?.clearDetachedTileImages?.(expListEl);
        expListEl.innerHTML = "";
      }
      updateExplorerQuotaText();
      closeUploadConflictModal();
      cleanerResult = null;
      cleanerSelectedIds.clear();
      cleanerRenderedDupCount = 0;
      const cleanerListEl = $("cleanerList");
      if (cleanerListEl) cleanerListEl.innerHTML = "";
      $("cleanerQuotaWrap")?.classList.add("hidden");
      syncDualAccountSelects();
      window.PhotoDriveHooks?.onAccountChanged?.(newEmail, prevEmail);
      if (!$("tabExplorer").classList.contains("hidden")) {
        if (expLayoutMode === "dual") {
          initDualExplorer(true);
        } else {
          initExplorerTreeAndQuota();
          loadExplorer("root", "");
        }
      }
      if (!$("tabCleaner").classList.contains("hidden") && typeof loadCleanerCachedIfAny === "function") {
        loadCleanerCachedIfAny();
      }
    } else {
      syncDualAccountSelects();
      if (resetSides.length && expLayoutMode === "dual" && !$("tabExplorer").classList.contains("hidden")) {
        resetSides.forEach((side) => loadDualPane(side));
      }
    }
  } else if (type === "explorer_dropped") {
    lastOsDropTargetKey = "";
    appendLog({
      ts: new Date().toTimeString().slice(0, 8),
      level: "info",
      message: `Đã nhận ${payload.count} mục kéo thả để tải lên Drive.`,
    });
  } else if (type === "explorer_op") {
    const banner = $("expOpBanner");
    if (payload.op === "trash") {
      banner.classList.add("hidden");
      if (payload.error) {
        alert(payload.error);
      }
    } else if (payload.busy) {
      banner.textContent = payload.message || "Đang xử lý...";
      banner.classList.remove("hidden");
    } else {
      banner.classList.add("hidden");
      if (payload.error) {
        alert(payload.error);
      }
      if (payload.refresh) {
        if (expLayoutMode === "dual") {
          refreshDualExplorerAll();
        } else {
          refreshExplorerAll();
        }
      }
    }
  } else if (type === "transfer_jobs") {
    renderTransferJobs(payload);
  } else if (type === "cleaner_state") {
    handleCleanerEvent(payload);
  } else if (type === "upload_conflict_prompt") {
    openUploadConflictModal(payload);
  } else if (type === "explorer_item_added") {
    handleExplorerItemAdded(payload);
  } else if (type === "explorer_items_batch") {
    handleExplorerItemsBatch(payload);
  } else if (type === "explorer_list_page") {
    handleExplorerListPage(payload);
  }
  window.PhotoDriveHooks?.onBackendEvent?.(type, payload);
};

function renderAuthAccountDropdown() {
  const listEl = $("authAccountList");
  if (!listEl) return;
  if (!savedAccounts.length) {
    listEl.innerHTML = `<div style="padding:8px 10px;font-size:12px;color:var(--text-muted);">Chưa lưu tài khoản Google nào.</div>`;
    return;
  }
  listEl.innerHTML = savedAccounts
    .map((acc) => {
      const emailEsc = escapeHtml(acc.email);
      const nameEsc = escapeHtml(acc.name || "Google Drive");
      return `
        <div class="auth-dd-row ${acc.active ? "active" : ""}" data-email="${emailEsc}">
          <span class="status-dot ${acc.active ? "connected" : ""}"></span>
          <div class="auth-dd-info">
            <div class="auth-dd-email">${emailEsc}</div>
            <div class="auth-dd-name">${acc.active ? "Đang hoạt động · " : ""}${nameEsc}</div>
          </div>
          <button class="auth-dd-rm" data-rm-email="${emailEsc}" title="Ngắt kết nối tài khoản này">×</button>
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll(".auth-dd-row").forEach((row) => {
    row.addEventListener("click", async (e) => {
      const rmBtn = e.target.closest(".auth-dd-rm");
      if (rmBtn) {
        e.stopPropagation();
        const em = rmBtn.dataset.rmEmail;
        if (!confirm(`Ngắt kết nối tài khoản '${em}'?`)) return;
        $("authDropdown")?.classList.add("hidden");
        const res = await window.pywebview.api.remove_google_account(em);
        if (res && !res.ok && res.error) alert(res.error);
        return;
      }
      const targetEmail = row.dataset.email;
      $("authDropdown")?.classList.add("hidden");
      if (!targetEmail || row.classList.contains("active")) return;
      const res = await window.pywebview.api.switch_google_account(targetEmail);
      if (res && !res.ok && res.error) alert(res.error);
    });
  });
}

function renderAuthStatus(auth, opts = {}) {
  const dot = $("authDot");
  const text = $("authStatusText");
  const connectBtn = $("connectOauthBtn");
  const disconnectBtn = $("disconnectOauthBtn");
  const importCredsBtn = $("importCredsBtn");
  const oauthDesc = $("oauthDesc");
  const credHint = $("credStatusHint");

  savedAccounts = Array.isArray(auth?.accounts) ? auth.accounts : [];
  renderAuthAccountDropdown();
  if (!opts.skipDualSync && typeof syncDualAccountSelects === "function") syncDualAccountSelects();

  const connected = auth.connected === "true" || auth.connected === true;
  if (connected) {
    dot.classList.add("connected");
    const extraCount = savedAccounts.length > 1 ? ` (+${savedAccounts.length - 1})` : "";
    text.textContent = auth.email ? `Đã kết nối (${auth.email})${extraCount}` : "Đã kết nối Google Drive";
    connectBtn.classList.add("hidden");
    disconnectBtn.classList.remove("hidden");
    oauthDesc.textContent = `Đang đăng nhập Google Drive${auth.email ? ` (${auth.email})` : ""}. Tải được cả file riêng tư và thư mục lớn không giới hạn.`;
  } else {
    dot.classList.remove("connected");
    text.textContent = "Chế độ Link công khai";
    connectBtn.classList.remove("hidden");
    disconnectBtn.classList.add("hidden");
    oauthDesc.textContent =
      "Kết nối tài khoản Google Drive để tải file riêng tư, thư mục lớn không giới hạn 50 file và không bị sót file.";
  }

  if (auth.has_credentials !== undefined) {
    const hasCreds = Boolean(auth.has_credentials);
    if (importCredsBtn) importCredsBtn.classList.toggle("hidden", hasCreds);
    if (credHint) {
      credHint.classList.toggle("hidden", hasCreds);
      credHint.textContent = hasCreds
        ? ""
        : "Chưa có credentials.json — bấm 'Chọn credentials.json...' để nạp.";
    }
  }
}

function formatDownloadJobMeta(job) {
  const isPaused = job.status === "paused";
  if (job.status === "queued") return { text: "Đang xếp hàng chờ lượt...", cls: "job-meta" };
  if (job.status === "scanning") {
    if (job.total_files > 0) {
      const sz = job.total_bytes ? ` · ${formatBytes(job.total_bytes)}` : "";
      return { text: `Đang quét: ${job.total_files.toLocaleString("vi-VN")} file${sz}...`, cls: "job-meta" };
    }
    return { text: "Đang quét toàn bộ cấu trúc thư mục Drive...", cls: "job-meta" };
  }
  if (job.status === "downloading" || isPaused) {
    const spd = formatSpeed(job.speed_bps);
    const bytesInfo = job.total_bytes
      ? `${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`
      : formatBytes(job.downloaded_bytes);
    const prefix = isPaused ? "Đã tạm dừng · " : "";
    const etaPart = !isPaused ? formatEtaLabel(resolveJobEtaSec(job, job.downloaded_bytes)) : "";
    const elapsedPart = job.elapsed_sec > 0 ? `Đã chạy ${formatDuration(job.elapsed_sec)}` : "";
    return {
      text: `${prefix}${job.percent}% · ${job.completed_files}/${job.total_files} file · ${bytesInfo}${spd ? ` · ${spd}` : ""}${etaPart ? ` · ${etaPart}` : ""}${elapsedPart ? ` · ${elapsedPart}` : ""}`,
      cls: "job-meta",
    };
  }
  if (job.status === "done") {
    const dupPart =
      job.duplicate_files > 0
        ? ` · ${job.duplicate_files} file trùng tên lưu thành "... (1)"`
        : "";
    const skipPart = job.skipped_files > 0 ? ` (${job.skipped_files} bỏ qua/đồng bộ)` : "";
    const failPart = job.failed_files > 0 ? ` · ${job.failed_files} lỗi` : "";
    const sizePart = formatBytes(job.downloaded_bytes || job.total_bytes);
    const outShort = shortenPath(job.output_path);
    const doneTotal = job.completed_files + (job.skipped_files || 0);
    return {
      text: `Đủ ${doneTotal}/${job.total_files} file${skipPart}${dupPart}${failPart} · ${formatDuration(job.elapsed_sec)} · ${sizePart} · → ${outShort}`,
      cls: "job-meta done-text",
    };
  }
  if (job.status === "cancelled") {
    return { text: `Đã huỷ tức thì (${job.completed_files}/${job.total_files} file)`, cls: "job-meta" };
  }
  return { text: job.error_message || "Lỗi tải file", cls: "job-meta error-text" };
}

function renderJobs(jobs) {
  const list = $("jobList");
  const empty = $("emptyState");
  const doneCount = jobs.filter((j) => j.status === "done").length;
  const activeJob = jobs.find((j) => j.status === "downloading");
  const runningCount = jobs.filter((j) => ["downloading", "scanning"].includes(j.status)).length;
  const queuedCount = jobs.filter((j) => j.status === "queued").length;
  const headerParts = [];
  if (runningCount > 0) headerParts.push(`${runningCount} đang tải`);
  if (queuedCount > 0) headerParts.push(`${queuedCount} chờ`);
  headerParts.push(`${doneCount} xong`);
  if (activeJob) {
    const activeEta = resolveJobEtaSec(activeJob, activeJob.downloaded_bytes);
    const etaLabel = formatEtaLabel(activeEta, false);
    if (etaLabel) headerParts.push(etaLabel);
  }
  $("doneCountText").textContent = `· ${headerParts.join(" · ")}`;

  if (!jobs.length) {
    lastJobsSig = "";
    latestJobsMap = {};
    list.innerHTML = "";
    list.appendChild(empty);
    empty.classList.remove("hidden");
    return;
  }

  latestJobsMap = {};
  jobs.forEach((j) => {
    latestJobsMap[j.job_id] = j;
  });

  const sig = jobs.map((j) => `${j.job_id}:${j.status}:${j.can_retry_failed ? 1 : 0}`).join("|");
  if (sig === lastJobsSig) {
    // Fast in-place update without rebuilding DOM or breaking button hover/clicks
    jobs.forEach((job) => {
      const card = list.querySelector(`.job-item[data-job-id="${CSS.escape(job.job_id)}"]`);
      if (!card) return;
      const titleEl = card.querySelector(".job-title");
      if (titleEl && titleEl.textContent !== job.title) titleEl.textContent = job.title;
      const meta = formatDownloadJobMeta(job);
      const metaEl = card.querySelector(".job-meta");
      if (metaEl) {
        metaEl.textContent = meta.text;
        metaEl.className = meta.cls;
        metaEl.title = meta.text;
      }
      const fillEl = card.querySelector(".progress-fill");
      if (fillEl) fillEl.style.width = `${job.percent}%`;
      if (expandedJobIds.has(job.job_id)) {
        refreshJobDrawer(job.job_id, false);
      }
    });
    return;
  }
  lastJobsSig = sig;

  list.innerHTML = jobs
    .map((job) => {
      const isRunning = ["queued", "scanning", "downloading"].includes(job.status);
      const isPaused = job.status === "paused";
      const isExp = expandedJobIds.has(job.job_id);

      let iconClass = "active";
      let iconChar = "↻";
      if (job.status === "done") {
        iconClass = "done";
        iconChar = "✓";
      } else if (job.status === "cancelled" || isPaused) {
        iconClass = "cancelled";
        iconChar = isPaused ? "❚❚" : "!";
      } else if (job.status === "error") {
        iconClass = "error";
        iconChar = "✕";
      }

      const meta = formatDownloadJobMeta(job);
      const metaHtml = `<div class="${meta.cls}" title="${escapeHtml(meta.text)}">${escapeHtml(meta.text)}</div>`;

      const progressBar =
        isRunning || isPaused
          ? `<div class="progress-track"><div class="progress-fill" style="width:${job.percent}%"></div></div>`
          : "";

      const jidEsc = escapeHtml(job.job_id);
      const openFolderBtn = `<button class="icon-action-btn" title="Mở thư mục lưu để kiểm tra file" data-action="open-folder" data-job-id="${jidEsc}">📁</button>`;
      const hasOtherActiveDl = jobs.some(
        (j) => ["scanning", "downloading"].includes(j.status) && j.job_id !== job.job_id
      );
      const canPrioritizeDl = job.status === "queued" || isPaused;
      const prioBtnsDl = canPrioritizeDl
        ? `<button class="btn-prioritize" title="Đưa lên đầu hàng đợi" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="0">⬆ Lên đầu</button>` +
          (hasOtherActiveDl
            ? `<button class="btn-prioritize" title="Tạm dừng mục đang chạy và tải ngay mục này" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="1">⚡ Chạy ngay</button>`
            : "")
        : "";

      let actions = "";
      if (isRunning) {
        actions = `
          ${prioBtnsDl}
          ${openFolderBtn}
          <button class="btn-pause" data-action="pause" data-job-id="${jidEsc}">⏸ Tạm dừng</button>
          <button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ tức thì</button>
        `;
      } else if (isPaused) {
        actions = `
          ${prioBtnsDl}
          ${openFolderBtn}
          <button class="btn-resume" data-action="resume" data-job-id="${jidEsc}">▶ Tiếp tục</button>
          <button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ</button>
        `;
      } else {
        const retryLabel = job.failed_files > 0 ? "↻ Tải lại lỗi" : "↻ Thử lại";
        actions = `
          ${job.can_retry_failed ? `<button class="btn-resume" data-action="retry" data-job-id="${jidEsc}">${retryLabel}</button>` : ""}
          ${openFolderBtn}
          <button class="icon-action-btn" title="Xoá khỏi danh sách" data-action="remove" data-job-id="${jidEsc}">×</button>
        `;
      }

      return `
        <div class="job-item ${isExp ? "expanded" : ""}" data-job-id="${jidEsc}">
          <div class="job-item-head" data-action="toggle" data-job-id="${jidEsc}" title="Bấm để xem danh sách file và tình trạng tải">
            <span class="job-chevron">▶</span>
            <div class="job-status-icon ${iconClass}">${iconChar}</div>
            <div class="job-info">
              <div class="job-title">${escapeHtml(job.title)}</div>
              ${metaHtml}
              ${progressBar}
            </div>
            <div class="job-actions">${actions}</div>
          </div>
          <div class="job-files-drawer ${isExp ? "" : "hidden"}" id="drawer-${jidEsc}"></div>
        </div>
      `;
    })
    .join("");

  jobs.forEach((job) => {
    if (expandedJobIds.has(job.job_id)) {
      refreshJobDrawer(job.job_id, true);
    }
  });
}

function getJobFileBadge(st) {
  switch (st) {
    case "done":
      return { cls: "done", label: "✓ Xong" };
    case "downloading":
      return { cls: "downloading", label: "↻ Đang tải" };
    case "uploading":
      return { cls: "downloading", label: "↑ Đang up" };
    case "transferring":
      return { cls: "downloading", label: "⇄ Đang chuyển" };
    case "skipped":
      return { cls: "skipped", label: "⏭ Đã có" };
    case "error":
      return { cls: "error", label: "✕ Lỗi" };
    case "paused":
      return { cls: "paused", label: "❚❚ Tạm dừng" };
    case "cancelled":
      return { cls: "error", label: "! Đã huỷ" };
    default:
      return { cls: "pending", label: "⏳ Đang chờ" };
  }
}

function renderTransferDrawerContents(drawerId, stateMap, jobId, opts) {
  const drawer = document.getElementById(drawerId);
  const st = stateMap[jobId];
  if (!drawer || !st || !st.data) return;

  const data = st.data;
  const c = data.counts || {};
  const filterDefs = [
    ["all", `Tất cả (${(c.all || 0).toLocaleString("vi-VN")})`],
    [opts.activeKey, `${opts.activeLabel} (${(c[opts.activeKey] || 0).toLocaleString("vi-VN")})`],
    ["pending", `Chờ (${(c.pending || 0).toLocaleString("vi-VN")})`],
    ["done", `Xong (${(c.done || 0).toLocaleString("vi-VN")})`],
    ["skipped", `Đã có (${(c.skipped || 0).toLocaleString("vi-VN")})`],
    ["error", `Lỗi (${(c.error || 0).toLocaleString("vi-VN")})`],
  ];

  // Build drawer skeleton once so search input preserves focus while refreshing live progress
  if (!drawer.querySelector(".job-drawer-bar")) {
    const extraBtn = opts.extraToolHtml ? opts.extraToolHtml(jobId) : "";
    drawer.innerHTML = `
      <div class="job-drawer-bar">
        <div class="job-drawer-filters"></div>
        <div class="job-drawer-tools">
          <input type="text" class="job-drawer-search" placeholder="Tìm file..." value="${escapeHtml(st.query || "")}" />
          ${extraBtn}
          <button class="btn-mini" data-action="${opts.folderAction}" data-job-id="${escapeHtml(jobId)}">${opts.folderBtnLabel}</button>
        </div>
      </div>
      <div class="job-files-scroll"></div>
    `;
    const searchEl = drawer.querySelector(".job-drawer-search");
    searchEl.addEventListener("input", () => {
      st.query = searchEl.value.trim().toLowerCase();
      st.limit = 150;
      renderTransferDrawerContents(drawerId, stateMap, jobId, opts);
    });
  }

  const filtersWrap = drawer.querySelector(".job-drawer-filters");
  filtersWrap.innerHTML = filterDefs
    .filter(([key]) => key === "all" || (c[key] || 0) > 0)
    .map(
      ([key, label]) =>
        `<button class="job-filter-chip ${st.filter === key ? "active" : ""}" data-filter="${key}">${label}</button>`
    )
    .join("");
  filtersWrap.querySelectorAll(".job-filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      st.filter = btn.dataset.filter || "all";
      st.limit = 150;
      renderTransferDrawerContents(drawerId, stateMap, jobId, opts);
    });
  });

  const scrollEl = drawer.querySelector(".job-files-scroll");
  const prevTop = scrollEl.scrollTop;
  let files = data.files || [];
  if (st.filter && st.filter !== "all") {
    files = files.filter((f) => {
      if (st.filter === "pending") return ![opts.activeKey, "done", "skipped", "error"].includes(f.status);
      return f.status === st.filter;
    });
  }
  if (st.query) {
    files = files.filter((f) => (f.rel || f.name || "").toLowerCase().includes(st.query));
  }

  if (!files.length) {
    const emptyMsg =
      data.status === "scanning" || data.status === "preparing"
        ? opts.scanningText
        : "Không có file nào khớp bộ lọc hiện tại.";
    scrollEl.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:8px 4px;">${emptyMsg}</div>`;
    return;
  }

  const slice = files.slice(0, st.limit || 150);
  let rowsHtml = slice
    .map((f) => {
      const badge = getJobFileBadge(f.status);
      let badgeCls = badge.cls;
      let badgeLabel = badge.label;
      let sizeStr = f.size > 0 ? formatBytes(f.size) : "—";
      if (f.status === "done" && f.overwritten) {
        badgeCls = "downloading";
        badgeLabel = "↻ Ghi đè";
      } else if ((f.status === "downloading" || f.status === "uploading") && f.size > 0) {
        const doneBytes = f[opts.byteField] || 0;
        const pct = Math.min(100, Math.round((doneBytes / f.size) * 100));
        badgeLabel = `${f.status === "uploading" ? "↑" : "↻"} ${pct}%`;
        sizeStr = `${formatBytes(doneBytes)} / ${formatBytes(f.size)}`;
      }
      const methodBadge =
        f.status === "done" && f.method
          ? `<span class="transfer-method-badge">${f.method === "server_copy" ? "⚡ Server" : "🌊 Luồng"}</span>`
          : "";
      return `
        <div class="job-file-row" title="${escapeHtml(f.error || f.rel || f.name)}">
          <span class="job-file-badge ${badgeCls}">${badgeLabel}</span>
          ${methodBadge}
          <span class="job-file-rel">${escapeHtml(f.rel || f.name)}</span>
          <span class="job-file-size">${sizeStr}</span>
        </div>
      `;
    })
    .join("");

  if (files.length > slice.length) {
    const rem = files.length - slice.length;
    rowsHtml += `<button class="btn-mini" style="align-self:center;margin-top:4px;" data-action="${opts.loadMoreAction}" data-job-id="${escapeHtml(jobId)}">Hiện thêm (${rem.toLocaleString("vi-VN")} file nữa)</button>`;
  }

  scrollEl.innerHTML = rowsHtml;
  scrollEl.scrollTop = prevTop;
}

const DL_DRAWER_OPTS = {
  activeKey: "downloading",
  activeLabel: "Đang tải",
  folderBtnLabel: "📂 Mở thư mục",
  folderAction: "open-folder",
  loadMoreAction: "load-more",
  byteField: "downloaded",
  scanningText: "Đang quét danh sách file trên Google Drive...",
};

const UP_DRAWER_OPTS = {
  activeKey: "uploading",
  activeLabel: "Đang up",
  folderBtnLabel: "📂 Thư mục máy",
  folderAction: "open-source",
  extraToolHtml: (jobId) =>
    `<button class="btn-drive-open" style="padding:4px 10px;font-size:11.5px;" data-action="open-drive" data-job-id="${escapeHtml(jobId)}" title="Mở thư mục đích trên Google Drive trong Explorer">☁ Mở trên Drive</button>`,
  loadMoreAction: "load-more",
  byteField: "uploaded",
  scanningText: "Đang tạo cấu trúc thư mục và quét file nguồn...",
};

function renderJobDrawerContents(jobId) {
  renderTransferDrawerContents(`drawer-${jobId}`, jobDrawerState, jobId, DL_DRAWER_OPTS);
}

async function refreshJobDrawer(jobId, force = false) {
  if (!expandedJobIds.has(jobId)) return;
  if (!jobDrawerState[jobId]) {
    jobDrawerState[jobId] = { filter: "all", query: "", limit: 150, data: null, lastFetchAt: 0 };
  }
  const st = jobDrawerState[jobId];
  const now = Date.now();
  if (!force && now - st.lastFetchAt < 900) return;
  st.lastFetchAt = now;

  const drawer = document.getElementById(`drawer-${jobId}`);
  if (drawer && !st.data) {
    drawer.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:4px 2px;">Đang tải danh sách file...</div>`;
  }
  try {
    const res = await window.pywebview.api.get_job_files(jobId);
    if (res && res.ok && expandedJobIds.has(jobId)) {
      st.data = res;
      renderJobDrawerContents(jobId);
    }
  } catch (_) {}
}

window.toggleJobExpand = (jobId) => {
  const card = document.querySelector(`.job-item[data-job-id="${CSS.escape(jobId)}"]`);
  const drawer = document.getElementById(`drawer-${jobId}`);
  if (expandedJobIds.has(jobId)) {
    expandedJobIds.delete(jobId);
    if (card) card.classList.remove("expanded");
    if (drawer) drawer.classList.add("hidden");
  } else {
    expandedJobIds.add(jobId);
    if (card) card.classList.add("expanded");
    if (drawer) drawer.classList.remove("hidden");
    refreshJobDrawer(jobId, true);
    setTimeout(() => drawer?.scrollIntoView({ block: "nearest", behavior: "smooth" }), 40);
  }
};

window.loadMoreJobFiles = (jobId) => {
  if (!jobDrawerState[jobId]) return;
  jobDrawerState[jobId].limit = (jobDrawerState[jobId].limit || 150) + 200;
  renderJobDrawerContents(jobId);
};

window.openJobFolder = async (jobId) => {
  const path = latestJobsMap[jobId]?.output_path || currentSettings.download_dir || "";
  await window.pywebview.api.open_folder(path);
};

bindJobListActions($("jobList"), {
  toggle: (id) => window.toggleJobExpand(id),
  "open-folder": (id) => window.openJobFolder(id),
  prioritize: (id, el) => window.prioritizeJob(id, el.dataset.preempt === "1"),
  pause: (id) => window.pauseJob(id),
  cancel: (id) => window.cancelJob(id),
  resume: (id) => window.resumeJob(id),
  retry: (id) => window.retryFailed(id),
  remove: (id) => window.removeJob(id),
  "load-more": (id) => window.loadMoreJobFiles(id),
});

function renderRecentDirs(dirs, activeDir) {
  const sel = $("recentDirsSelect");
  const list = Array.isArray(dirs) && dirs.length ? dirs : activeDir ? [activeDir] : [];
  sel.innerHTML = list
    .map(
      (d) =>
        `<option value="${escapeHtml(d)}" ${d === activeDir ? "selected" : ""}>${escapeHtml(d)}</option>`
    )
    .join("");
}

function renderLogs() {
  $("logCount").textContent = String(logs.length);
  $("logEntries").innerHTML = logs
    .map(
      (l) =>
        `<div class="log-entry ${l.level}">[${escapeHtml(l.ts)}] ${escapeHtml(l.message)}</div>`
    )
    .join("");
}

function appendLog(entry) {
  logs.unshift(entry);
  if (logs.length > 200) logs.pop();
  renderLogs();
}

async function addLinksDirect(text) {
  const clean = (text || "").trim();
  if (!clean) return;
  const res = await window.pywebview.api.add_links(clean);
  if (res && res.ok) {
    $("linkInput").value = "";
  } else if (res && res.error) {
    appendLog({ ts: new Date().toTimeString().slice(0, 8), level: "error", message: res.error });
  }
}

window.pauseJob = async (jobId) => window.pywebview.api.pause_job(jobId);
window.resumeJob = async (jobId) => window.pywebview.api.resume_job(jobId);
window.prioritizeJob = async (jobId, preempt = false) => window.pywebview.api.prioritize_job(jobId, Boolean(preempt));
window.retryFailed = async (jobId) => window.pywebview.api.retry_failed(jobId);
window.cancelJob = async (jobId) => window.pywebview.api.cancel_job(jobId);
window.removeJob = async (jobId) => window.pywebview.api.remove_job(jobId);
window.openFolder = async (path) => window.pywebview.api.open_folder(path);

let _clipPollInFlight = false;

function updateClipboardWatcher(enabled) {
  $("clipDot").classList.toggle("active", enabled);
  if (clipTimer) {
    clearInterval(clipTimer);
    clipTimer = null;
  }
  if (enabled) {
    clipTimer = setInterval(async () => {
      if (_clipPollInFlight) return;
      _clipPollInFlight = true;
      try {
        const text = await window.pywebview.api.read_clipboard(true);
        if (
          text &&
          text !== lastClipText &&
          (text.includes("drive.google.com") || text.includes("docs.google.com"))
        ) {
          lastClipText = text;
          $("linkInput").value = text;
          appendLog({
            ts: new Date().toTimeString().slice(0, 8),
            level: "info",
            message: "Đã tự động bắt link Drive từ Clipboard.",
          });
        }
      } catch (_) {
      } finally {
        _clipPollInFlight = false;
      }
    }, 1500);
  }
}

async function openPreview() {
  const text = $("linkInput").value.trim();
  if (!text) return;
  previewScanSeq += 1;
  const mySeq = previewScanSeq;
  previewPendingText = text;
  previewData = null;
  previewSearchQuery = "";
  previewLimit = 300;

  $("previewModal").classList.remove("hidden");
  $("previewTitle").textContent = "Đang kiểm tra trước khi tải...";
  $("previewSummary").textContent = "⏳ Đang quét số lượng file, thư mục con và dung lượng trên Google Drive...";
  $("previewStatsGrid").classList.add("hidden");
  $("previewToolsRow").classList.add("hidden");
  $("previewSearchInput").value = "";
  $("extChips").innerHTML = "";
  $("previewList").innerHTML = "";
  $("previewDestHint").textContent = currentSettings.download_dir
    ? `Lưu vào: ${shortenPath(currentSettings.download_dir)}`
    : "";
  $("previewDirectBtn").classList.remove("hidden");
  $("previewSelectAllBtn").disabled = true;
  $("previewDownloadBtn").disabled = true;
  $("previewDownloadBtn").textContent = "Đang kiểm tra...";

  let res = null;
  let scanErr = null;
  try {
    res = await window.pywebview.api.preview_link(text);
  } catch (err) {
    scanErr = err;
  } finally {
    if (mySeq === previewScanSeq) {
      $("previewDownloadBtn").textContent = "⬇️ Bắt đầu tải";
    }
  }
  if (mySeq !== previewScanSeq || $("previewModal").classList.contains("hidden")) return;

  if (scanErr || !res || !res.ok) {
    const errMsg = scanErr ? (scanErr?.message || String(scanErr)) : (res?.error || "Không thể quét link.");
    $("previewSummary").textContent = `⚠️ ${errMsg}`;
    $("previewSelectAllBtn").disabled = true;
    $("previewDownloadBtn").disabled = true;
    return;
  }

  previewData = res.preview;
  previewSelectedIds = new Set((previewData.files || []).map((f) => f.id));
  $("previewTitle").textContent = `Kiểm tra trước khi tải: ${previewData.title}`;
  $("previewDirectBtn").classList.add("hidden");
  $("previewSelectAllBtn").disabled = false;
  $("previewStatsGrid").classList.remove("hidden");
  $("previewToolsRow").classList.remove("hidden");
  renderPreviewModal();
}

function renderPreviewModal() {
  if (!previewData) return;
  const allFiles = previewData.files || [];
  const selectedFiles = allFiles.filter((f) => previewSelectedIds.has(f.id));
  const selBytes = selectedFiles.reduce((acc, f) => acc + (f.size || 0), 0);
  const totalFolders = previewData.total_folders || 0;

  $("previewStatsGrid").innerHTML = `
    <div class="preview-stat-box">
      <div class="preview-stat-val">${(previewData.total_files || allFiles.length).toLocaleString("vi-VN")}</div>
      <div class="preview-stat-lbl">Tổng số file</div>
    </div>
    <div class="preview-stat-box">
      <div class="preview-stat-val">${totalFolders.toLocaleString("vi-VN")}</div>
      <div class="preview-stat-lbl">Thư mục con</div>
    </div>
    <div class="preview-stat-box">
      <div class="preview-stat-val">${formatBytes(previewData.total_bytes || 0)}</div>
      <div class="preview-stat-lbl">Tổng dung lượng</div>
    </div>
    <div class="preview-stat-box">
      <div class="preview-stat-val" style="color:#6ce3a2;">${selectedFiles.length.toLocaleString("vi-VN")} · ${formatBytes(selBytes)}</div>
      <div class="preview-stat-lbl">Sẽ tải về máy</div>
    </div>
  `;

  $("previewSummary").textContent =
    selectedFiles.length === allFiles.length
      ? "Sẵn sàng tải toàn bộ. Bạn có thể bỏ chọn bớt định dạng hoặc file không cần trước khi bấm Bắt đầu tải."
      : `Đang chọn ${selectedFiles.length.toLocaleString("vi-VN")}/${allFiles.length.toLocaleString("vi-VN")} file (${formatBytes(selBytes)}).`;

  const dlBtn = $("previewDownloadBtn");
  dlBtn.disabled = selectedFiles.length === 0;
  dlBtn.textContent =
    selectedFiles.length > 0
      ? `⬇️ Bắt đầu tải (${selectedFiles.length.toLocaleString("vi-VN")} file · ${formatBytes(selBytes)})`
      : "Chọn ít nhất 1 file";

  const extBytes = previewData.ext_bytes || {};
  $("extChips").innerHTML = Object.entries(previewData.extensions || {})
    .sort((a, b) => b[1] - a[1])
    .map(([ext, cnt]) => {
      const allExtChecked = allFiles
        .filter((f) => f.ext === ext)
        .every((f) => previewSelectedIds.has(f.id));
      const szHint = extBytes[ext] > 0 ? ` · ${formatBytes(extBytes[ext])}` : "";
      return `<button class="ext-chip ${allExtChecked ? "active" : ""}" data-ext="${escapeHtml(ext)}">${escapeHtml(ext)} (${cnt.toLocaleString("vi-VN")}${szHint})</button>`;
    })
    .join("");

  document.querySelectorAll(".ext-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const ext = chip.dataset.ext;
      const targets = allFiles.filter((f) => f.ext === ext);
      const allOn = targets.every((f) => previewSelectedIds.has(f.id));
      targets.forEach((f) => {
        if (allOn) previewSelectedIds.delete(f.id);
        else previewSelectedIds.add(f.id);
      });
      renderPreviewModal();
    });
  });

  const filtered = previewSearchQuery
    ? allFiles.filter((f) => (f.rel || f.name || "").toLowerCase().includes(previewSearchQuery))
    : allFiles;
  const visible = filtered.slice(0, previewLimit);

  let listHtml = visible
    .map((f) => {
      const checked = previewSelectedIds.has(f.id) ? "checked" : "";
      return `
        <label class="preview-row">
          <input type="checkbox" class="preview-chk" data-id="${escapeHtml(f.id)}" ${checked} />
          <span class="preview-row-name" title="${escapeHtml(f.rel)}">${escapeHtml(f.rel)}</span>
          <span class="preview-row-size">${formatBytes(f.size)}</span>
        </label>
      `;
    })
    .join("");

  if (filtered.length > visible.length) {
    listHtml += `<button class="btn-mini" id="previewMoreBtn" style="align-self:center;margin-top:6px;">Hiện thêm (${(filtered.length - visible.length).toLocaleString("vi-VN")} file nữa)</button>`;
  }

  $("previewList").innerHTML =
    listHtml || `<div style="font-size:12px;color:var(--text-muted);padding:6px;">Không tìm thấy file phù hợp.</div>`;

  const moreBtn = document.getElementById("previewMoreBtn");
  if (moreBtn) {
    moreBtn.addEventListener("click", () => {
      previewLimit += 400;
      renderPreviewModal();
    });
  }

  document.querySelectorAll(".preview-chk").forEach((chk) => {
    chk.addEventListener("change", () => {
      if (chk.checked) previewSelectedIds.add(chk.dataset.id);
      else previewSelectedIds.delete(chk.dataset.id);
      renderPreviewModal();
    });
  });
}

let initialized = false;

function persistUiState(patch) {
  Object.assign(currentSettings, patch);
  if (window.pywebview && window.pywebview.api && window.pywebview.api.save_ui_state) {
    window.pywebview.api.save_ui_state(patch).catch(() => {});
  }
}

function persistExplorerLocation() {
  if (!Array.isArray(expStack) || !expStack.length) return;
  persistUiState({
    exp_last_stack: expStack.map((c) => ({ id: String(c.id || "root"), name: String(c.name || "My Drive") })),
    exp_last_account: lastAuthEmail || "",
  });
}

function switchTab(target, save = true, isInitialRestore = false) {
  const activeTab = target === "explorer" || target === "cleaner" ? target : "download";
  document.querySelectorAll(".mode-tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === activeTab);
  });
  $("tabDownload").classList.toggle("hidden", activeTab !== "download");
  $("tabExplorer").classList.toggle("hidden", activeTab !== "explorer");
  $("tabCleaner").classList.toggle("hidden", activeTab !== "cleaner");
  if (save) {
    persistUiState({ active_tab: activeTab });
  }
  if (activeTab === "explorer") {
    applyExplorerLayout(expLayoutMode, false);
  } else if (activeTab === "cleaner") {
    loadCleanerCachedIfAny();
  }
}

function setLogsExpanded(expanded, save = true) {
  const body = $("logBody");
  const chev = $("logChevron");
  body.classList.toggle("hidden", !expanded);
  chev.classList.toggle("open", expanded);
  $("logToggleBtn").setAttribute("aria-expanded", String(expanded));
  if (save) {
    persistUiState({ logs_expanded: expanded });
  }
}

async function init() {
  if (initialized) return;
  initialized = true;
  const state = await window.pywebview.api.get_initial_state();
  currentSettings = state.settings;
  loginGuideUrl = state.login_guide_url || "";
  const ver = state.version || "2.3.0";
  $("versionBadge").textContent = `v${ver}`;
  if ($("footerText")) {
    $("footerText").textContent = `DriveFlow v${ver} · chạy hoàn toàn trên máy của bạn · giữ nguyên cấu trúc thư mục Drive`;
  }
  renderRecentDirs(currentSettings.recent_dirs, currentSettings.download_dir);
  $("autoShutdownSelect").value = currentSettings.auto_shutdown_mode || "off";
  loadSettingsIntoModal();
  syncDriveLinkButtonVisibility();

  if (Array.isArray(state.logs)) {
    logs = state.logs;
    renderLogs();
  }

  try {
    const initialClip = await window.pywebview.api.read_clipboard(true);
    if (initialClip) lastClipText = initialClip;
  } catch (_) {}
  updateClipboardWatcher(currentSettings.clipboard_watch !== false);
  lastAuthEmail =
    state.auth && (state.auth.connected === "true" || state.auth.connected === true)
      ? state.auth.email || "__connected__"
      : "";
  renderAuthStatus(state.auth);
  renderJobs(state.jobs || []);
  renderUploadJobs(state.upload_jobs || []);
  renderTransferJobs(state.transfer_jobs || []);

  // Restore saved UI state (view mode, sort, logs open/closed, last Explorer folder, layout, active tab)
  if (currentSettings.exp_view_mode) expViewMode = currentSettings.exp_view_mode;
  if (currentSettings.exp_sort_by) expSortBy = currentSettings.exp_sort_by;
  if (currentSettings.exp_sort_dir) expSortDir = currentSettings.exp_sort_dir;
  if (currentSettings.exp_view_layout === "dual") expLayoutMode = "dual";
  if (currentSettings.exp_dual_view_mode === "grid") dualViewMode = "grid";
  if (currentSettings.exp_dual_left_account) dualState.left.email = currentSettings.exp_dual_left_account;
  if (currentSettings.exp_dual_right_account) dualState.right.email = currentSettings.exp_dual_right_account;
  syncDualViewModeBtn();
  updateSortViewMenus();
  if (currentSettings.upload_panel_height) {
    const h = Math.max(110, Math.min(600, Number(currentSettings.upload_panel_height)));
    $("uploadQueueCard").style.height = `${h}px`;
  }
  const savedStack = currentSettings.exp_last_stack;
  const savedAcct = currentSettings.exp_last_account || "";
  if (
    Array.isArray(savedStack) &&
    savedStack.length > 0 &&
    savedStack.every((c) => c && typeof c.id === "string" && typeof c.name === "string") &&
    (!savedAcct || !lastAuthEmail || savedAcct === lastAuthEmail)
  ) {
    expStack = savedStack.map((c) => ({ id: c.id, name: c.name }));
    expStack.slice(0, -1).forEach((c) => {
      if (c.id && c.id !== "__trash__") treeExpanded.add(c.id);
    });
  }
  setLogsExpanded(Boolean(currentSettings.logs_expanded), false);
  const hookContext = {
    getSettings: () => currentSettings,
    setSettings: (s) => {
      if (s && typeof s === "object") currentSettings = s;
    },
    syncSettings: (patch) => {
      if (patch && typeof patch === "object") Object.assign(currentSettings, patch);
      return currentSettings;
    },
    getExpItemsCache: () => expItemsCache,
    setExpItemsCache: (items) => {
      expItemsCache = Array.isArray(items) ? items : [];
      rebuildExpItemsById();
    },
    getExpSortedCache: () => expSortedCache,
    setExpSortedCache: (items) => {
      expSortedCache = Array.isArray(items) ? items : [];
    },
    getExpStack: () => expStack,
    setExpStack: (stack) => {
      expStack = Array.isArray(stack) && stack.length ? stack : [{ id: "root", name: "My Drive" }];
    },
    getLastAuthEmail: () => lastAuthEmail,
    setLastAuthEmail: (email) => {
      lastAuthEmail = email || "";
    },
    registerModal: (id) => {
      if (id) extraModalIds.add(String(id));
    },
    isMacPlatform,
    isModKey,
    isExplorerVisible,
    hasOpenModal,
    hasNonLightboxModal,
    getExpLayoutMode: () => expLayoutMode,
    getIsExpTrashView: () => isExpTrashView,
    getExpSearchMode: () => expSearchMode,
    getExpSelectedIds: () => expSelectedIds,
    getExpFolderItemsBackup: () => expFolderItemsBackup,
    setExpFolderItemsBackup: (items) => {
      expFolderItemsBackup = Array.isArray(items) ? items : null;
    },
    getSortedItems: () => getSortedItems(),
    renderExplorerItemHtml: (item) => renderExplorerItemHtml(item),
    renderExplorerItems: () => renderExplorerItems(),
    formatBytes: (b) => formatBytes(b),
    updateExplorerQuotaText: () => updateExplorerQuotaText(),
    getExpRenderedCount: () => expRenderedCount,
    setExpRenderedCount: (n) => {
      expRenderedCount = Number(n) || 0;
    },
    syncExplorerSelectionClasses: () => syncExplorerSelectionClasses(),
    pruneSelectionToVisible: () => {
      const visible = new Set(expSortedCache.map((x) => x.id));
      let changed = false;
      for (const id of Array.from(expSelectedIds)) {
        if (!visible.has(id)) {
          expSelectedIds.delete(id);
          changed = true;
        }
      }
      if (expSelectionAnchorId && !visible.has(expSelectionAnchorId)) expSelectionAnchorId = null;
      if (expSelectionFocusId && !visible.has(expSelectionFocusId)) expSelectionFocusId = null;
      if (changed) updateExplorerQuotaText();
    },
    syncTreeAfterFolderChange: () => {
      const cur = expStack[expStack.length - 1];
      if (!cur || !cur.id || isExpTrashView || cur.id === "__drives__" || cur.id === "__shared__") return;
      treeChildrenMap[cur.id] = sortTreeChildren(
        expItemsCache.filter((x) => x.is_folder).map((x) => ({ id: x.id, name: x.name }))
      );
      renderTree();
    },
    getDualState: () => dualState,
    renderDualPaneInPlace: (side) => {
      const listEl = $(DUAL_DOM[side]?.list);
      const prevTop = listEl ? listEl.scrollTop : 0;
      renderDualPane(side);
      if (listEl) listEl.scrollTop = prevTop;
    },
    getLightboxState: () => ({
      open: Boolean($("lightboxModal") && !$("lightboxModal").classList.contains("hidden")),
      items: lbItems,
      index: lbIndex,
      zoom: lbZoom,
      renderSeq: lbRenderSeq,
      imageLoaded: lbImageLoaded,
      accountEmail: lbAccountEmail,
    }),
    setLightboxItems: (items, index) => {
      lbItems = Array.isArray(items) ? items : [];
      if (typeof index === "number") lbIndex = index;
    },
    setLightboxZoom: (z) => setLightboxZoom(z),
    renderStudioLightboxCurrent: () => renderStudioLightboxCurrent(),
    closeStudioLightbox: () => closeStudioLightbox(),
    invalidateCleanerResult: () => {
      cleanerResult = null;
      if (cleanerSelectedIds) cleanerSelectedIds.clear();
    },
  };
  window.PhotoDriveHooks?.onInit?.(state, currentSettings, hookContext);
  switchTab(currentSettings.active_tab || "download", false, true);
  if (lastAuthEmail && window.pywebview?.api?.cleaner_ensure_initial_scan) {
    window.pywebview.api.cleaner_ensure_initial_scan().catch(() => {});
  }
}

$("addBtn").addEventListener("click", openPreview);
$("linkInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") openPreview();
});

// Drag & Drop URL support
$("dropZone").addEventListener("dragover", (e) => e.preventDefault());
$("dropZone").addEventListener("drop", (e) => {
  e.preventDefault();
  const dropped = e.dataTransfer?.getData("text/uri-list") || e.dataTransfer?.getData("text/plain");
  if (dropped) {
    const input = $("linkInput");
    input.value = input.value ? `${input.value} ${dropped}` : dropped;
    input.focus();
  }
});

$("pasteBtn").addEventListener("click", async () => {
  const text = await window.pywebview.api.read_clipboard();
  if (text) {
    const input = $("linkInput");
    input.value = input.value ? `${input.value} ${text}` : text;
    input.focus();
  }
});

$("clipWatchBtn").addEventListener("click", async () => {
  const prevVal = Boolean(currentSettings.clipboard_watch);
  const nextVal = !prevVal;
  currentSettings.clipboard_watch = nextVal;
  updateClipboardWatcher(nextVal);
  const res = await window.pywebview.api.save_user_settings({ clipboard_watch: nextVal });
  if (res && res.ok === false) {
    currentSettings.clipboard_watch = prevVal;
    updateClipboardWatcher(prevVal);
  }
});

$("chooseDirBtn").addEventListener("click", async () => {
  const res = await window.pywebview.api.choose_download_dir();
  if (res && res.ok) {
    currentSettings.download_dir = res.path;
    currentSettings.recent_dirs = res.recent_dirs;
    renderRecentDirs(res.recent_dirs, res.path);
  }
});

$("recentDirsSelect").addEventListener("change", async (e) => {
  const chosen = e.target.value;
  const res = await window.pywebview.api.select_recent_dir(chosen);
  if (res && res.ok) {
    currentSettings.download_dir = res.path;
    currentSettings.recent_dirs = res.recent_dirs;
  }
});

$("autoShutdownSelect").addEventListener("change", async (e) => {
  currentSettings.auto_shutdown_mode = e.target.value;
  await window.pywebview.api.set_auto_shutdown(e.target.value);
});

$("trayBtn").addEventListener("click", async () => {
  await window.pywebview.api.hide_to_tray();
});

$("clearDoneBtn").addEventListener("click", async () => {
  await window.pywebview.api.clear_completed();
});

$("logToggleBtn").addEventListener("click", () => {
  const willExpand = $("logBody").classList.contains("hidden");
  setLogsExpanded(willExpand, true);
});

// Preview Modal controls
$("closePreviewBtn").addEventListener("click", () => {
  previewScanSeq += 1;
  $("previewModal").classList.add("hidden");
});
$("previewSearchInput").addEventListener("input", (e) => {
  previewSearchQuery = (e.target.value || "").trim().toLowerCase();
  previewLimit = 300;
  renderPreviewModal();
});
$("previewDirectBtn").addEventListener("click", async () => {
  previewScanSeq += 1;
  $("previewModal").classList.add("hidden");
  await addLinksDirect(previewPendingText);
});
$("previewSelectAllBtn").addEventListener("click", () => {
  if (!previewData) return;
  if (previewSelectedIds.size === previewData.files.length) {
    previewSelectedIds.clear();
  } else {
    previewSelectedIds = new Set(previewData.files.map((f) => f.id));
  }
  renderPreviewModal();
});
$("previewDownloadBtn").addEventListener("click", async () => {
  const btn = $("previewDownloadBtn");
  if (!previewData || !previewSelectedIds.size || btn.disabled) return;
  btn.disabled = true;
  const allSelected = previewSelectedIds.size === previewData.files.length;
  const idsPayload = allSelected ? null : Array.from(previewSelectedIds);
  try {
    const res = await window.pywebview.api.enqueue_filtered(
      previewData.raw_text || previewData.url,
      idsPayload
    );
    if (res && !res.ok && res.error) {
      alert(res.error);
      return;
    }
    $("previewModal").classList.add("hidden");
    $("linkInput").value = "";
  } catch (err) {
    alert(err?.message || String(err));
  } finally {
    btn.disabled = !previewData || previewSelectedIds.size === 0;
  }
});

// Settings Modal
function ensureSettingsErrorEl() {
  let el = $("settingsErrorText");
  if (el) return el;
  const footer = document.querySelector("#settingsModal .modal-footer");
  if (!footer) return null;
  el = document.createElement("div");
  el.id = "settingsErrorText";
  el.className = "cred-hint hidden";
  el.setAttribute("role", "alert");
  el.style.color = "#ff8ea1";
  el.style.marginRight = "auto";
  footer.insertBefore(el, footer.firstChild);
  return el;
}

function setSettingsError(msg) {
  const el = ensureSettingsErrorEl();
  if (!el) return;
  if (msg) {
    el.textContent = String(msg);
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

function loadSettingsIntoModal() {
  if (!currentSettings || typeof currentSettings !== "object") return;
  $("speedModeSelect").value = currentSettings.speed_mode || "auto";
  $("apiKeyInput").value = currentSettings.api_key || "";
  $("duplicateModeSelect").value = currentSettings.duplicate_mode || "rename";
  $("customWorkersInput").value = currentSettings.custom_workers || 6;
  $("uploadWorkersInput").value = currentSettings.upload_workers || 4;
  $("uploadConflictSelect").value = currentSettings.upload_conflict_mode || "ask";
  $("maxSpeedInput").value = currentSettings.max_speed_mbps || 0;
  $("reservePctInput").value =
    currentSettings.reserve_bandwidth_pct !== undefined ? currentSettings.reserve_bandwidth_pct : 20;
  $("autostartCheck").checked = currentSettings.auto_start_minimized !== false;
  $("autoResumeCheck").checked = currentSettings.auto_resume_on_startup !== false;
  $("minimizeTrayCheck").checked = currentSettings.minimize_to_tray !== false;
  $("exportDocsCheck").checked = currentSettings.export_google_docs !== false;
  $("verifyMd5Check").checked = currentSettings.verify_md5 !== false;
  $("notifyDoneCheck").checked = currentSettings.notify_on_done !== false;
  if ($("hideLegacyCrossCopyCheck")) {
    $("hideLegacyCrossCopyCheck").checked = isLegacyCrossCopyHidden();
  }
  applyLegacyCrossCopyVisibility();
  window.PhotoDriveHooks?.onReloadSettingsModal?.(currentSettings);
  setSettingsError("");
}

const openModal = () => {
  loadSettingsIntoModal();
  $("settingsModal").classList.remove("hidden");
};
const closeModal = () => {
  $("settingsModal").classList.add("hidden");
  loadSettingsIntoModal();
};

$("settingsBtn").addEventListener("click", openModal);
$("authStatusBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  const dd = $("authDropdown");
  if (!dd) {
    openModal();
    return;
  }
  renderAuthAccountDropdown();
  dd.classList.toggle("hidden");
});
$("authAddAccountBtn")?.addEventListener("click", async (e) => {
  e.stopPropagation();
  $("authDropdown")?.classList.add("hidden");
  const api = window.pywebview.api;
  const res = typeof api.add_google_account === "function" ? await api.add_google_account() : await api.connect_oauth();
  if (res && !res.ok && res.error) {
    appendLog({ ts: new Date().toTimeString().slice(0, 8), level: "error", message: res.error });
    alert(res.error);
  }
});
$("closeSettingsBtn").addEventListener("click", closeModal);

$("connectOauthBtn").addEventListener("click", async () => {
  const res = await window.pywebview.api.connect_oauth();
  if (res && !res.ok && res.error) {
    appendLog({ ts: new Date().toTimeString().slice(0, 8), level: "error", message: res.error });
    alert(res.error);
  }
});

$("disconnectOauthBtn").addEventListener("click", async () => {
  await window.pywebview.api.disconnect_oauth();
});

$("importCredsBtn").addEventListener("click", async () => {
  const res = await window.pywebview.api.import_credentials();
  if (res && res.ok) {
    renderAuthStatus(res.auth);
  }
});

$("exportLogBtn").addEventListener("click", async () => {
  const res = await window.pywebview.api.export_logs();
  if (res && res.ok) {
    appendLog({
      ts: new Date().toTimeString().slice(0, 8),
      level: "success",
      message: `Đã lưu nhật ký ra: ${res.path}`,
    });
  }
});

$("clearLogBtn").addEventListener("click", async () => {
  await window.pywebview.api.clear_logs();
  logs = [];
  renderLogs();
});

$("showLoginGuideBtn").addEventListener("click", () => {
  if (loginGuideUrl && (loginGuideUrl.startsWith("file://") || isSafeImageUrl(loginGuideUrl))) {
    $("loginGuideImg").src = loginGuideUrl;
  }
  $("loginGuideModal").classList.remove("hidden");
});

$("closeGuideBtn").addEventListener("click", () => {
  $("loginGuideModal").classList.add("hidden");
});

$("saveSettingsBtn").addEventListener("click", async () => {
  const btn = $("saveSettingsBtn");
  setSettingsError("");
  const prevSettings = { ...currentSettings };
  const draft = { ...currentSettings };
  draft.speed_mode = $("speedModeSelect").value;
  draft.api_key = $("apiKeyInput").value.trim();
  draft.duplicate_mode = $("duplicateModeSelect").value;
  draft.custom_workers = Number($("customWorkersInput").value || 6);
  draft.upload_workers = Number($("uploadWorkersInput").value || 4);
  draft.upload_conflict_mode = $("uploadConflictSelect").value;
  draft.max_speed_mbps = Number($("maxSpeedInput").value || 0);
  draft.reserve_bandwidth_pct = Number($("reservePctInput").value || 20);
  draft.auto_start_minimized = $("autostartCheck").checked;
  draft.auto_resume_on_startup = $("autoResumeCheck").checked;
  draft.minimize_to_tray = $("minimizeTrayCheck").checked;
  draft.export_google_docs = $("exportDocsCheck").checked;
  draft.verify_md5 = $("verifyMd5Check").checked;
  draft.notify_on_done = $("notifyDoneCheck").checked;
  if ($("hideLegacyCrossCopyCheck")) {
    draft.hide_legacy_cross_copy_controls = $("hideLegacyCrossCopyCheck").checked;
  }
  window.PhotoDriveHooks?.onSaveSettings?.(draft);
  btn.disabled = true;
  try {
    const res = await window.pywebview.api.save_user_settings(draft);
    if (!res || res.ok === false) {
      setSettingsError(res?.error || "Không thể lưu cài đặt.");
      return;
    }
    currentSettings = draft;
    applyLegacyCrossCopyVisibility();
    window.PhotoDriveHooks?.onSettingsSaved?.(currentSettings, prevSettings);
    closeModal();
  } catch (err) {
    setSettingsError(err?.message || "Không thể lưu cài đặt.");
  } finally {
    btn.disabled = false;
  }
});

$("hideLegacyCrossCopyCheck")?.addEventListener("change", (e) => {
  applyLegacyCrossCopyVisibility(Boolean(e.target?.checked));
});

// --- Tabs & Explorer / Upload ---
document.querySelectorAll(".mode-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    switchTab(tab.dataset.tab, true);
  });
});

const FOLDER_SVG = `<svg viewBox="0 0 64 52" width="52" height="44"><path d="M4 10C4 6.7 6.7 4 10 4H24L29 10H54C57.3 10 60 12.7 60 16V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V10Z" fill="#f59e0b"/><path d="M4 16H60V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V16Z" fill="#fbbf24"/></svg>`;
const SHARED_FOLDER_SVG = `<svg viewBox="0 0 64 52" width="52" height="44"><path d="M4 10C4 6.7 6.7 4 10 4H24L29 10H54C57.3 10 60 12.7 60 16V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V10Z" fill="#f59e0b"/><path d="M4 16H60V44C60 47.3 57.3 50 54 50H10C6.7 50 4 47.3 4 44V16Z" fill="#fbbf24"/><circle cx="32" cy="27" r="4.5" fill="#78350f"/><path d="M22.5 41.5C22.5 36.6 26.8 33.5 32 33.5C37.2 33.5 41.5 36.6 41.5 41.5V43H22.5V41.5Z" fill="#78350f"/></svg>`;
const MINI_SHARED_FOLDER_SVG = `<svg viewBox="0 0 24 20" width="18" height="15" style="vertical-align:-2px;flex-shrink:0;"><path d="M2 4C2 2.9 2.9 2 4 2H9L11 4.5H20C21.1 4.5 22 5.4 22 6.5V16.5C22 17.6 21.1 18.5 20 18.5H4C2.9 18.5 2 17.6 2 16.5V4Z" fill="#f59e0b"/><path d="M2 6.5H22V16.5C22 17.6 21.1 18.5 20 18.5H4C2.9 18.5 2 17.6 2 16.5V6.5Z" fill="#fbbf24"/><circle cx="12" cy="10.4" r="1.9" fill="#78350f"/><path d="M8.3 16C8.3 14 9.9 12.8 12 12.8C14.1 12.8 15.7 14 15.7 16H8.3Z" fill="#78350f"/></svg>`;
const FILE_SVG = `<svg viewBox="0 0 48 56" width="42" height="48"><path d="M8 4H30L42 16V50C42 52.2 40.2 54 38 54H8C5.8 54 4 52.2 4 50V8C4 5.8 5.8 4 8 4Z" fill="#334155"/><path d="M30 4V16H42L30 4Z" fill="#64748b"/><path d="M12 28H34M12 36H34M12 44H24" stroke="#94a3b8" stroke-width="2.5" stroke-linecap="round"/></svg>`;

async function initExplorerTreeAndQuota() {
  const mySeq = ++expTreeQuotaSeq;
  const reqEmail = lastAuthEmail;
  const reqApiEmail = normalizeAcctEmail(reqEmail);
  const reqEpoch = authEpoch;
  expTreeLoaded = true;
  const qRes = await window.pywebview.api.explorer_quota(reqApiEmail);
  if (mySeq !== expTreeQuotaSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
  if (qRes && qRes.ok && qRes.info) {
    const info = qRes.info;
    treeRootName = info.user_name ? `Drive của tôi [${info.user_name}]` : "Drive của tôi";
    if (expStack[0] && expStack[0].id === "root") {
      expStack[0].name = treeRootName;
      renderBreadcrumbs();
    }
    const freeStr = info.free_bytes ? `${(info.free_bytes / (1024 ** 3)).toFixed(2)} GB trống` : "Không giới hạn";
    expFreeBytesText = freeStr;
    updateExplorerQuotaText();
  } else {
    treeRootName = "Drive của tôi";
    treeChildrenMap = {};
    expFreeBytesText = "";
    $("expQuotaText").textContent = "Chưa kết nối Google Drive";
    $("explorerTree").innerHTML = `<div class="tree-loading">Kết nối Google Drive để xem cây thư mục.</div>`;
    return;
  }
  const tRes = await window.pywebview.api.explorer_tree_children("root", reqApiEmail);
  if (mySeq !== expTreeQuotaSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
  if (tRes && tRes.ok) {
    treeChildrenMap["root"] = mergePinnedTreeChildren("root", tRes.folders || []);
  }
  // Preload children for any expanded ancestors of the restored folder path
  for (const crumb of expStack.slice(0, -1)) {
    if (!crumb.id || crumb.id === "root" || crumb.id === "__trash__") continue;
    treeExpanded.add(crumb.id);
    if (!treeChildrenMap[crumb.id]) {
      const subRes = await window.pywebview.api.explorer_tree_children(crumb.id, reqApiEmail);
      if (mySeq !== expTreeQuotaSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
      if (subRes && subRes.ok) {
        treeChildrenMap[crumb.id] = subRes.folders;
      }
    }
  }
  renderTree();
}

function renderTreeNode(id, name, icon = "📁", expandable = true) {
  const curId = expStack[expStack.length - 1]?.id;
  const isExpanded = expandable && treeExpanded.has(id);
  const children = treeChildrenMap[id] || [];
  const caretHtml = expandable
    ? `<span class="tree-caret" data-tree-toggle-id="${escapeHtml(id)}">${isExpanded ? "▾" : "▸"}</span>`
    : `<span class="tree-caret"></span>`;
  const childrenHtml = isExpanded
    ? `<div class="tree-children">${children.map((c) => renderTreeNode(c.id, c.name, c.shared ? MINI_SHARED_FOLDER_SVG : "📁", true)).join("")}</div>`
    : "";
  return `
    <div>
      <div class="tree-node-row ${curId === id ? "active" : ""}" data-tree-id="${escapeHtml(id)}" data-tree-name="${escapeHtml(name)}">
        ${caretHtml}
        <span>${icon}</span>
        <span style="overflow:hidden;text-overflow:ellipsis;">${escapeHtml(name)}</span>
      </div>
      ${childrenHtml}
    </div>
  `;
}

function renderTree() {
  const treeEl = $("explorerTree");
  treeEl.innerHTML =
    renderTreeNode("root", treeRootName, "📁", true) +
    `<div class="tree-section-sep"></div>` +
    renderTreeNode("__shared__", "Được chia sẻ với tôi", "👥", true) +
    renderTreeNode("__drives__", "Bộ nhớ dùng chung", "🏢", true) +
    `<div class="tree-section-sep"></div>` +
    renderTreeNode("__trash__", "Thùng rác", "🗑", false);
  if (!treeEl._pdDelegatedClick) {
    treeEl._pdDelegatedClick = true;
    treeEl.addEventListener("click", (e) => {
      const caret = e.target.closest(".tree-caret[data-tree-toggle-id]");
      if (caret) {
        e.stopPropagation();
        window.toggleTreeFolder(caret.dataset.treeToggleId);
        return;
      }
      if (e.target.closest(".tree-caret")) return;
      const row = e.target.closest(".tree-node-row[data-tree-id]");
      if (row) window.selectTreeFolder(row.dataset.treeId, row.dataset.treeName || "");
    });
  }
}

window.toggleTreeFolder = async (id) => {
  if (id === "__trash__") return;
  if (treeExpanded.has(id)) {
    treeExpanded.delete(id);
  } else {
    treeExpanded.add(id);
    if (!treeChildrenMap[id]) {
      const reqEmail = lastAuthEmail;
      const reqEpoch = authEpoch;
      const res = await window.pywebview.api.explorer_tree_children(id, normalizeAcctEmail(reqEmail));
      if (reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
      treeChildrenMap[id] = res && res.ok ? res.folders : [];
    }
  }
  renderTree();
};

function findTreePath(nodeId, nodeName, targetId) {
  if (nodeId === targetId) return [{ id: nodeId, name: nodeName }];
  const kids = treeChildrenMap[nodeId] || [];
  for (const child of kids) {
    const sub = findTreePath(child.id, child.name, targetId);
    if (sub) return [{ id: nodeId, name: nodeName }, ...sub];
  }
  return null;
}

window.selectTreeFolder = (id, name) => {
  expTreeFocusedId = id;
  if (id === "root") {
    expStack = [{ id: "root", name: treeRootName }];
  } else if (id === "__shared__") {
    expStack = [{ id: "__shared__", name: "Được chia sẻ với tôi" }];
  } else if (id === "__drives__") {
    expStack = [{ id: "__drives__", name: "Bộ nhớ dùng chung" }];
  } else if (id === "__trash__") {
    expStack = [{ id: "__trash__", name: "Thùng rác" }];
  } else {
    const fullPath =
      findTreePath("root", treeRootName, id) ||
      findTreePath("__shared__", "Được chia sẻ với tôi", id) ||
      findTreePath("__drives__", "Bộ nhớ dùng chung", id);
    expStack = fullPath || [{ id: "root", name: treeRootName }, { id, name }];
  }
  $("expSearchInput").value = "";
  $("expSearchClearBtn")?.classList.add("hidden");
  expSearchMode = "";
  expFolderItemsBackup = null;
  hideExpSearchBanner();
  loadExplorer(id, "");
  renderTree();
};

function getItemTypeLabel(item) {
  if (item.is_folder) return "Thư mục";
  const ext = (item.name.split(".").pop() || "").toUpperCase();
  return ext && ext !== item.name.toUpperCase() ? `Tệp ${ext}` : "Tệp";
}

function getSortedItems() {
  const base = window.PhotoDriveHooks?.filterGalleryItems
    ? window.PhotoDriveHooks.filterGalleryItems(expItemsCache)
    : expItemsCache;
  const arr = [...base];
  const dir = expSortDir === "asc" ? 1 : -1;
  arr.sort((a, b) => {
    // Folders always first like Windows Explorer
    if (a.is_folder !== b.is_folder) return a.is_folder ? -1 : 1;
    if (expSortBy === "modified") {
      const ma = a.modifiedTimeRaw || a.modifiedTime || "";
      const mb = b.modifiedTimeRaw || b.modifiedTime || "";
      return (ma < mb ? -1 : ma > mb ? 1 : 0) * dir;
    }
    if (expSortBy === "size") {
      return ((a.size || 0) - (b.size || 0)) * dir;
    }
    if (expSortBy === "type") {
      return EXP_COLLATOR.compare(getItemTypeLabel(a), getItemTypeLabel(b)) * dir;
    }
    return EXP_COLLATOR.compare(a.name || "", b.name || "") * dir;
  });
  return arr;
}

function renderThumbHtml(it, isSmall = false, accountEmail = "") {
  if (window.PhotoDriveHooks?.renderThumbHtml) {
    return window.PhotoDriveHooks.renderThumbHtml(it, isSmall, accountEmail);
  }
  if (it.is_folder) {
    if (isSmall) {
      return it.shared ? MINI_SHARED_FOLDER_SVG : `<span style="font-size:18px;">📁</span>`;
    }
    return it.shared ? SHARED_FOLDER_SVG : FOLDER_SVG;
  }
  if (it.thumbnailLink && isSafeImageUrl(it.thumbnailLink)) {
    const cls = isSmall ? "details-thumb" : "exp-thumb-img";
    return `<img src="${escapeHtml(it.thumbnailLink)}" class="${cls}" data-exp-thumb="1" draggable="false" referrerpolicy="no-referrer" loading="lazy" />`;
  }
  return isSmall ? `<span style="font-size:16px;">📄</span>` : FILE_SVG;
}

function markItemSharedInUi(id, accountEmail = "") {
  if (!id) return;
  const targetAcct = normalizeAcctEmail(accountEmail);
  const lbAcct = normalizeAcctEmail(lbAccountEmail);
  if (Array.isArray(lbItems) && lbItems.length && (!targetAcct || (lbAcct && targetAcct === lbAcct))) {
    lbItems = lbItems.map((it) => (it.id === id ? { ...it, shared: true } : it));
  }
  const activeAcct = normalizeAcctEmail(lastAuthEmail);
  let singleChanged = false;
  let treeChanged = false;
  if (!targetAcct || !activeAcct || targetAcct === activeAcct) {
    expItemsCache = expItemsCache.map((it) => {
      if (it.id === id && !it.shared) {
        singleChanged = true;
        const updated = { ...it, shared: true };
        expItemsById.set(id, updated);
        return updated;
      }
      return it;
    });
    if (Array.isArray(expFolderItemsBackup)) {
      expFolderItemsBackup = expFolderItemsBackup.map((it) => (it.id === id ? { ...it, shared: true } : it));
    }
    expSortedCache = expSortedCache.map((it) => (it.id === id ? { ...it, shared: true } : it));
    for (const pid of Object.keys(treeChildrenMap)) {
      const list = treeChildrenMap[pid];
      if (Array.isArray(list) && list.some((c) => c.id === id && !c.shared)) {
        treeChildrenMap[pid] = list.map((c) => (c.id === id ? { ...c, shared: true } : c));
        treeChanged = true;
      }
    }
  }
  if (treeChanged) renderTree();
  if (singleChanged) {
    const listEl = $("explorerList");
    const prevTop = listEl ? listEl.scrollTop : 0;
    if (listEl.classList.contains("pd-virtualized") && window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
      window.PhotoDriveHooks.refreshVirtualGalleryInPlace?.();
      if (listEl) listEl.scrollTop = prevTop;
    } else if (listEl) {
      const card = listEl.querySelector(`.exp-item[data-id="${CSS.escape(id)}"]`);
      if (card && card.title && !card.title.includes("Đang chia sẻ")) {
        card.title = `${card.title}\n👥 Đang chia sẻ`;
      }
      listEl.scrollTop = prevTop;
    }
  }
  if (expLayoutMode === "dual") {
    ["left", "right"].forEach((s) => {
      const st = dualState[s];
      if (!st || (targetAcct && normalizeAcctEmail(st.email) !== targetAcct)) return;
      if (st.items.some((it) => it.id === id && !it.shared)) {
        st.items = st.items.map((it) => (it.id === id ? { ...it, shared: true } : it));
        const listEl = $(DUAL_DOM[s]?.list);
        const prevTop = listEl ? listEl.scrollTop : 0;
        renderDualPane(s);
        if (listEl) listEl.scrollTop = prevTop;
      }
    });
  }
}

function updateSortViewMenus() {
  document.querySelectorAll("#expSortMenu .exp-menu-item").forEach((el) => {
    if (el.dataset.sortBy) el.classList.toggle("active", el.dataset.sortBy === expSortBy);
    if (el.dataset.sortDir) el.classList.toggle("active", el.dataset.sortDir === expSortDir);
  });
  document.querySelectorAll("#expViewMenu .exp-menu-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.view === expViewMode);
  });
}

function renderExplorerItemHtml(it) {
  const galleryHtml = window.PhotoDriveHooks?.renderGalleryItemHtml?.(it, {
    selected: expSelectedIds.has(it.id),
    cut: expClipboard.mode === "cut" && expClipboard.ids.includes(it.id),
  });
  if (galleryHtml) return galleryHtml;

  const sel = expSelectedIds.has(it.id) ? "selected" : "";
  const cut = expClipboard.mode === "cut" && expClipboard.ids.includes(it.id) ? "cut" : "";
  const shareNote = it.shared ? "\n👥 Đang chia sẻ" : "";
  const tip = (it.folder_path ? `${it.name}\n📁 ${it.folder_path}` : it.name) + shareNote;

  if (["xl", "lg", "md", "sm"].includes(expViewMode)) {
    return `
      <div class="exp-item exp-grid-item ${sel} ${cut}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(tip)}">
        <div class="exp-thumb-box">${renderThumbHtml(it, false)}</div>
        <div class="exp-item-name">${escapeHtml(it.name)}</div>
        ${it.folder_path ? `<div class="exp-item-path">📁 ${escapeHtml(it.folder_path)}</div>` : ""}
      </div>
    `;
  }
  if (expViewMode === "tiles" || expViewMode === "content") {
    const baseSub = it.is_folder
      ? `Thư mục · ${it.modifiedTime || ""}`
      : `${getItemTypeLabel(it)} · ${formatBytes(it.size)} · ${it.modifiedTime || ""}`;
    const sub = it.folder_path ? `📁 ${it.folder_path} · ${baseSub}` : baseSub;
    return `
      <div class="exp-item exp-tile-item ${sel} ${cut}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(tip)}">
        <div class="exp-thumb-box">${renderThumbHtml(it, false)}</div>
        <div class="exp-tile-info">
          <div class="exp-item-name">${escapeHtml(it.name)}</div>
          <div class="exp-tile-sub">${escapeHtml(sub)}</div>
        </div>
      </div>
    `;
  }
  if (expViewMode === "details") {
    return `
      <div class="exp-item details-row ${sel} ${cut}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(tip)}">
        <div class="details-name-cell">
          ${renderThumbHtml(it, true)}
          <div style="min-width:0;overflow:hidden;">
            <div class="exp-item-name" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(it.name)}</div>
            ${it.folder_path ? `<div class="exp-item-path">📁 ${escapeHtml(it.folder_path)}</div>` : ""}
          </div>
        </div>
        <span style="color:var(--text-muted);">${escapeHtml(it.modifiedTime || "")}</span>
        <span style="color:var(--text-muted);">${escapeHtml(getItemTypeLabel(it))}</span>
        <span style="text-align:right;color:var(--text-muted);">${it.is_folder ? "" : formatBytes(it.size)}</span>
      </div>
    `;
  }
  return `
    <div class="exp-item exp-row ${sel} ${cut}" data-id="${escapeHtml(it.id)}" title="${escapeHtml(tip)}">
      ${renderThumbHtml(it, true)}
      <span class="exp-name">${escapeHtml(it.name)}</span>
      ${it.folder_path ? `<span class="exp-row-path">📁 ${escapeHtml(it.folder_path)}</span>` : ""}
    </div>
  `;
}

function appendExplorerBatch() {
  if (expRenderedCount >= expSortedCache.length) return;
  const listEl = $("explorerList");
  const nextSlice = expSortedCache.slice(expRenderedCount, expRenderedCount + EXP_BATCH_SIZE);
  expRenderedCount += nextSlice.length;
  listEl.insertAdjacentHTML("beforeend", nextSlice.map(renderExplorerItemHtml).join(""));
}

function updateExplorerQuotaText() {
  const el = $("expQuotaText");
  if (!el) return;
  const totalCount = expSortedCache.length;
  const parts = [`${totalCount} mục`];
  if (expSelectedIds.size > 0) {
    let selBytes = 0;
    for (let i = 0; i < expSortedCache.length; i++) {
      const it = expSortedCache[i];
      if (it && !it.is_folder && it.size && expSelectedIds.has(it.id)) {
        selBytes += Number(it.size) || 0;
      }
    }
    const sizeNote = selBytes > 0 ? ` (${formatBytes(selBytes)})` : "";
    parts.push(`Đã chọn ${expSelectedIds.size} mục${sizeNote}`);
  }
  if (expFreeBytesText) {
    parts.push(expFreeBytesText);
  } else {
    const curQuota = el.textContent || "";
    if (curQuota.includes("Chưa kết nối")) {
      el.textContent = "Chưa kết nối Google Drive";
      return;
    }
  }
  el.textContent = parts.join(" · ");
}

function syncExplorerSelectionClasses() {
  const cutSet = expClipboard.mode === "cut" ? new Set(expClipboard.ids) : null;
  document.querySelectorAll("#explorerList .exp-item").forEach((el) => {
    const id = el.dataset.id;
    el.classList.toggle("selected", expSelectedIds.has(id));
    el.classList.toggle("focused", id === expSelectionFocusId);
    el.classList.toggle("cut", Boolean(cutSet && cutSet.has(id)));
  });
  updateExplorerQuotaText();
}

let expThumbSyncTimer = null;

function patchExplorerThumbnailsFromServer(freshItems) {
  if (!Array.isArray(freshItems) || !freshItems.length) return;
  const freshById = new Map(freshItems.map((x) => [x.id, x]));
  let updatedAny = false;
  expItemsCache = expItemsCache.map((it) => {
    const f = freshById.get(it.id);
    if (!f) return it;
    if (!it.thumbnailLink && f.thumbnailLink) {
      updatedAny = true;
      const updated = {
        ...it,
        thumbnailLink: f.thumbnailLink,
        hasThumbnail: f.hasThumbnail,
        thumbnailVersion: f.thumbnailVersion || it.thumbnailVersion || "",
        modifiedTime: f.modifiedTime || it.modifiedTime || "",
        modifiedTimeRaw: f.modifiedTimeRaw || it.modifiedTimeRaw || "",
      };
      expItemsById.set(updated.id, updated);
      return updated;
    }
    return it;
  });
  if (!updatedAny) return;
  expSortedCache = getSortedItems();
  if (window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
    window.PhotoDriveHooks.refreshVirtualGalleryInPlace?.();
    return;
  }
  document.querySelectorAll("#explorerList .exp-item").forEach((el) => {
    const f = freshById.get(el.dataset.id);
    const merged = expItemsById.get(el.dataset.id);
    if (!f || !merged || !merged.thumbnailLink || merged.is_folder) return;
    const box = el.querySelector(".exp-thumb-box");
    if (box && !box.querySelector("img")) {
      box.innerHTML = renderThumbHtml(merged, false);
    } else if (!box && (expViewMode === "details" || expViewMode === "list")) {
      // List / details rows have small inline img/span; skip flicker unless missing img
      if (!el.querySelector("img")) {
        const tmp = document.createElement("div");
        tmp.innerHTML = renderExplorerItemHtml(merged).trim();
        if (tmp.firstElementChild) el.replaceWith(tmp.firstElementChild);
      }
    }
  });
}

function scheduleExplorerThumbnailSync(folderId) {
  clearTimeout(expThumbSyncTimer);
  if (!expPendingThumbIds.size) return;
  expThumbSyncTimer = setTimeout(async () => {
    const cur = expStack[expStack.length - 1];
    if (!cur || cur.id !== folderId || expSearchMode || isExpTrashView) return;
    if ($("tabExplorer")?.classList.contains("hidden")) return;
    const missingIds = Array.from(expPendingThumbIds).filter((id) => {
      const existing = expItemsById.get(id);
      return !existing || !existing.thumbnailLink;
    });
    if (!missingIds.length) {
      expPendingThumbIds.clear();
      expThumbSyncAttempts = 0;
      return;
    }
    const fetcher = window.pywebview?.api?.explorer_fetch_thumbnails;
    if (!fetcher) return;
    const reqEmail = lastAuthEmail;
    const reqEpoch = authEpoch;
    const res = await fetcher(missingIds, normalizeAcctEmail(reqEmail));
    if (reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
    if (!res || !res.ok || cur.id !== (expStack[expStack.length - 1]?.id)) return;
    const fresh = res.items || [];
    patchExplorerThumbnailsFromServer(fresh);
    for (const f of fresh) {
      if (f && f.id && f.thumbnailLink) {
        expPendingThumbIds.delete(f.id);
      }
    }
    if (expPendingThumbIds.size > 0 && expThumbSyncAttempts < 3) {
      expThumbSyncAttempts += 1;
      scheduleExplorerThumbnailSync(folderId);
    } else if (!expPendingThumbIds.size) {
      expThumbSyncAttempts = 0;
    }
  }, 3200);
}

function handleExplorerItemAdded(payload) {
  if (!payload || !payload.item || !payload.item.id) return;
  const evAcct = normalizeAcctEmail(payload.account_email);
  const activeAcct = normalizeAcctEmail(lastAuthEmail);
  if (evAcct && activeAcct && evAcct !== activeAcct) {
    if (expLayoutMode === "dual" && typeof handleDualItemAdded === "function") {
      handleDualItemAdded(payload);
    }
    return;
  }
  const parentId = payload.parent_id || "root";
  const item = payload.item;

  if (expLayoutMode === "dual" && typeof handleDualItemAdded === "function") {
    handleDualItemAdded(payload);
  }

  // 1) Update left folder tree if a subfolder was added
  if (item.is_folder) {
    if (!expPinnedNewFolders.has(parentId)) expPinnedNewFolders.set(parentId, new Map());
    expPinnedNewFolders.get(parentId).set(item.id, { item, ts: Date.now() });
    if (Array.isArray(treeChildrenMap[parentId]) && !treeChildrenMap[parentId].some((x) => x.id === item.id)) {
      treeChildrenMap[parentId] = sortTreeChildren([...treeChildrenMap[parentId], { id: item.id, name: item.name }]);
      renderTree();
    }
  }

  // 2) If Explorer is currently viewing parentId (not search/trash), insert/update DOM in-place cleanly (0ms, zero scroll jump/flicker)
  const cur = expStack[expStack.length - 1];
  if (!cur || cur.id !== parentId || expSearchMode || isExpTrashView) return;

  const listEl = $("explorerList");
  if (!listEl) return;

  const existingItem = expItemsById.get(item.id);
  const isVirtualized = Boolean(window.PhotoDriveHooks?.isGalleryVirtualized?.());

  if (existingItem) {
    const merged = { ...existingItem, ...item };
    const existingIdx = expItemsCache.findIndex((x) => x.id === item.id);
    if (existingIdx >= 0) expItemsCache[existingIdx] = merged;
    expItemsById.set(merged.id, merged);
    expSortedCache = getSortedItems();
    if (isVirtualized) {
      window.PhotoDriveHooks.refreshVirtualGalleryInPlace?.();
    } else {
      const domEl = listEl.querySelector(`.exp-item[data-id="${CSS.escape(item.id)}"]`);
      if (domEl) {
        const tmp = document.createElement("div");
        tmp.innerHTML = renderExplorerItemHtml(merged).trim();
        if (tmp.firstElementChild) domEl.replaceWith(tmp.firstElementChild);
      }
    }
    updateExplorerQuotaText();
  } else {
    expItemsCache.push(item);
    expItemsById.set(item.id, item);
    expSortedCache = getSortedItems();
    if (isVirtualized) {
      window.PhotoDriveHooks.refreshVirtualGalleryInPlace?.();
      updateExplorerQuotaText();
    } else {
      const wasNearBottom = listEl.scrollTop + listEl.clientHeight >= listEl.scrollHeight - 180;
      const newIdx = expSortedCache.findIndex((x) => x.id === item.id);
      const hadEmpty = Boolean(listEl.querySelector(".empty-state"));
      if (hadEmpty) {
        listEl.innerHTML =
          expViewMode === "details"
            ? `<div class="details-header"><span>Tên</span><span>Ngày sửa</span><span>Loại</span><span style="text-align:right;">Kích thước</span></div>`
            : "";
        expRenderedCount = 0;
      }

      const allPreviouslyRendered = expRenderedCount >= expSortedCache.length - 1;
      const shouldInsertIntoDom =
        newIdx >= 0 && (newIdx < expRenderedCount || allPreviouslyRendered || expRenderedCount < EXP_BATCH_SIZE || wasNearBottom);
      if (shouldInsertIntoDom) {
        if (newIdx > expRenderedCount) {
          const gapSlice = expSortedCache.slice(expRenderedCount, newIdx);
          expRenderedCount += gapSlice.length;
          listEl.insertAdjacentHTML("beforeend", gapSlice.map(renderExplorerItemHtml).join(""));
        }
        if (!listEl.querySelector(`.exp-item[data-id="${CSS.escape(item.id)}"]`)) {
          const domItems = listEl.querySelectorAll(".exp-item");
          const tmp = document.createElement("div");
          tmp.innerHTML = renderExplorerItemHtml(item).trim();
          const newEl = tmp.firstElementChild;
          if (newEl) {
            const refNode = domItems[newIdx] || null;
            if (refNode) {
              listEl.insertBefore(newEl, refNode);
            } else {
              listEl.appendChild(newEl);
            }
          }
        }
        expRenderedCount = listEl.querySelectorAll(".exp-item").length;
      }
      updateExplorerQuotaText();
    }
  }

  // If newly uploaded image didn't have Drive thumbnail generated at exact PUT 200ms, poll targeted files.get for its ID
  const mediaKind = window.PhotoDriveHooks?.classifyMedia?.(item);
  if (
    !item.is_folder &&
    !item.thumbnailLink &&
    (["photos", "raw", "video"].includes(mediaKind) ||
      /\.(jpe?g|png|webp|gif|bmp|tiff?|heic|heif|avif|cr2|cr3|arw|nef|nrw|dng|psd|psb|raf|orf|rw2|pef|srw|3fr|iiq|mp4|mov|mkv|avi|webm|m4v|mts|m2ts|mxf)$/i.test(item.name || ""))
  ) {
    expPendingThumbIds.add(item.id);
    expThumbSyncAttempts = 0;
    scheduleExplorerThumbnailSync(parentId);
  }
}

function handleExplorerItemsBatch(batch) {
  if (!Array.isArray(batch) || !batch.length) return;
  if (expLayoutMode === "dual") {
    const touched = new Set();
    batch.forEach((p) => {
      if (!p || !p.item || !p.item.id) return;
      const pid = p.parent_id || "root";
      const targetEmail = normalizeAcctEmail(p.account_email || lastAuthEmail);
      ["left", "right"].forEach((side) => {
        const st = dualState[side];
        if (!st.email || (targetEmail && normalizeAcctEmail(st.email) !== targetEmail)) return;
        const cur = st.stack[st.stack.length - 1];
        if (!cur || cur.id !== pid) return;
        const idx = st.items.findIndex((x) => x.id === p.item.id);
        if (idx >= 0) st.items[idx] = { ...st.items[idx], ...p.item };
        else st.items.push(p.item);
        touched.add(side);
      });
    });
    touched.forEach((side) => renderDualPane(side));
    return;
  }
  const cur = expStack[expStack.length - 1];
  if (!cur || expSearchMode || isExpTrashView) return;
  let singleTouched = false;
  batch.forEach((p) => {
    if (!p || !p.item || !p.item.id) return;
    if ((p.parent_id || "root") !== cur.id) return;
    const pAcct = normalizeAcctEmail(p.account_email);
    const activeAcct = normalizeAcctEmail(lastAuthEmail);
    if (pAcct && activeAcct && pAcct !== activeAcct) return;
    const existing = expItemsById.get(p.item.id);
    if (existing) {
      const merged = { ...existing, ...p.item };
      const idx = expItemsCache.findIndex((x) => x.id === p.item.id);
      if (idx >= 0) expItemsCache[idx] = merged;
      expItemsById.set(merged.id, merged);
    } else {
      expItemsCache.push(p.item);
      expItemsById.set(p.item.id, p.item);
    }
    singleTouched = true;
  });
  if (singleTouched) {
    renderExplorerItems({ preserveScroll: true });
    updateExplorerQuotaText();
  }
}

function renderExplorerItems(opts = {}) {
  const listEl = $("explorerList");
  listEl.className = `explorer-content view-${expViewMode}`;
  window.PhotoDriveHooks?.syncSpecialViewState?.();
  window.PhotoDriveHooks?.syncGalleryListClasses?.(listEl);
  if (!opts.keepSortedOrder) {
    expSortedCache = getSortedItems();
  }
  expRenderedCount = 0;
  updateExplorerQuotaText();

  if (!expSortedCache.length) {
    window.PhotoDriveHooks?.clearDetachedTileImages?.(listEl);
    window.PhotoDriveHooks?.resetVirtualState?.();
    listEl.classList.remove("pd-virtualized");
    const emptyMsg = expSearchMode
      ? "Không tìm thấy file hoặc thư mục nào phù hợp."
      : "Thư mục trống. Kéo thả file/thư mục từ máy vào đây để tải lên.";
    listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">${emptyMsg}</div>`;
    return;
  }

  if (window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
    window.PhotoDriveHooks.renderVirtualizedGallery(listEl, expSortedCache, opts);
    return;
  }

  window.PhotoDriveHooks?.clearDetachedTileImages?.(listEl);
  window.PhotoDriveHooks?.resetVirtualState?.();
  listEl.classList.remove("pd-virtualized");
  listEl.innerHTML =
    expViewMode === "details"
      ? `<div class="details-header"><span>Tên</span><span>Ngày sửa</span><span>Loại</span><span style="text-align:right;">Kích thước</span></div>`
      : "";
  if (!opts.preserveScroll) {
    listEl.scrollTop = 0;
  }
  appendExplorerBatch();
}

function getItemById(id) {
  return expItemsById.get(id);
}

function openItemAction(it) {
  if (!it) return;
  if (it.is_folder) {
    if (Array.isArray(it.breadcrumbs) && it.breadcrumbs.length > 0) {
      expStack = it.breadcrumbs.map((c, idx) =>
        idx === 0 && c.id === "root" ? { id: "root", name: treeRootName || "My Drive" } : c
      );
      treeExpanded.add("root");
      expStack.forEach((c) => {
        if (c.id && c.id !== "root") treeExpanded.add(c.id);
      });
    }
    window.openExpFolder(it.id, it.name);
  } else if (window.PhotoDriveHooks?.isLightboxInspectable?.(it)) {
    openStudioLightbox(it);
  }
}

// Single delegated listeners on #explorerList (no per-item rebinding, zero thumbnail flicker)
$("explorerList").addEventListener("scroll", () => {
  if (window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
    window.PhotoDriveHooks.onVirtualGalleryScroll?.();
    return;
  }
  const listEl = $("explorerList");
  if (listEl.scrollTop + listEl.clientHeight >= listEl.scrollHeight - 260) {
    appendExplorerBatch();
  }
});

function selectExplorerRange(fromId, toId, additive = false) {
  const endIdx = expSortedCache.findIndex((x) => x.id === toId);
  if (endIdx < 0) return;
  let startIdx = fromId ? expSortedCache.findIndex((x) => x.id === fromId) : -1;
  if (startIdx < 0) {
    startIdx = endIdx;
    expSelectionAnchorId = toId;
  }
  const lo = Math.min(startIdx, endIdx);
  const hi = Math.max(startIdx, endIdx);
  if (!additive) expSelectedIds.clear();
  for (let i = lo; i <= hi; i++) {
    expSelectedIds.add(expSortedCache[i].id);
  }
  expSelectionFocusId = toId;
}

function getExplorerGridColumns() {
  if (window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
    return window.PhotoDriveHooks.getVirtualGridColumns();
  }
  const items = document.querySelectorAll("#explorerList .exp-item");
  if (items.length < 2) return 1;
  const firstTop = Math.round(items[0].getBoundingClientRect().top);
  let cols = 0;
  for (const it of items) {
    if (Math.abs(Math.round(it.getBoundingClientRect().top) - firstTop) <= 6) {
      cols++;
    } else {
      break;
    }
  }
  return Math.max(1, cols);
}

$("explorerList").addEventListener("click", (e) => {
  if (e.target.closest("button, .pd-thumb-retry-btn, .pd-card-action-btn")) return;
  const el = e.target.closest(".exp-item");
  if (!el) return;
  e.stopPropagation();
  hideContextMenu();
  expTreeFocusedId = null;
  const id = el.dataset.id;
  const ctrl = e.ctrlKey || e.metaKey;
  if (e.shiftKey) {
    selectExplorerRange(expSelectionAnchorId, id, ctrl);
  } else if (ctrl) {
    if (expSelectedIds.has(id)) expSelectedIds.delete(id);
    else expSelectedIds.add(id);
    expSelectionAnchorId = id;
    expSelectionFocusId = id;
  } else {
    expSelectedIds.clear();
    expSelectedIds.add(id);
    expSelectionAnchorId = id;
    expSelectionFocusId = id;
  }
  syncExplorerSelectionClasses();
});

$("explorerList").addEventListener("dblclick", (e) => {
  if (e.target.closest("button, .pd-thumb-retry-btn, .pd-card-action-btn")) return;
  const el = e.target.closest(".exp-item");
  if (!el) return;
  e.stopPropagation();
  openItemAction(getItemById(el.dataset.id));
});

$("explorerList").addEventListener("contextmenu", (e) => {
  const el = e.target.closest(".exp-item");
  if (!el) return;
  e.preventDefault();
  e.stopPropagation();
  const id = el.dataset.id;
  if (!expSelectedIds.has(id)) {
    expSelectedIds.clear();
    expSelectedIds.add(id);
    expSelectionAnchorId = id;
    expSelectionFocusId = id;
    syncExplorerSelectionClasses();
  }
  showItemContextMenu(e.clientX, e.clientY, getItemById(id));
});

function hideContextMenu() {
  $("expContextMenu").classList.add("hidden");
}

function positionContextMenu(menu, x, y) {
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 210;
  const mh = menu.offsetHeight || 220;
  const left = Math.min(x, window.innerWidth - mw - 8);
  const top = Math.min(y, window.innerHeight - mh - 8);
  menu.style.left = `${Math.max(6, left)}px`;
  menu.style.top = `${Math.max(6, top)}px`;
}

const IS_MAC = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent);
const MOD_KEY = IS_MAC ? "⌘" : "Ctrl+";

function showItemContextMenu(x, y, item) {
  if (!item) return;
  const menu = $("expContextMenu");
  const selectedCount = expSelectedIds.size > 0 ? expSelectedIds.size : 1;
  const countSuffix = selectedCount > 1 ? ` (${selectedCount} mục)` : "";
  if (isExpTrashView) {
    menu.innerHTML = `
      <button class="ctx-item" id="ctxRestore"><span>♻️ Khôi phục${countSuffix}</span></button>
      <div class="exp-menu-sep"></div>
      <button class="ctx-item danger" id="ctxDeletePerm"><span>🔥 Xoá vĩnh viễn${countSuffix}</span><span class="ctx-shortcut">Del</span></button>
    `;
    positionContextMenu(menu, x, y);
    $("ctxRestore").onclick = () => { hideContextMenu(); restoreSelectedItems(item); };
    $("ctxDeletePerm").onclick = () => { hideContextMenu(); deletePermanentSelectedItems(item); };
    return;
  }

  const curId = expStack[expStack.length - 1]?.id || "";
  const isDrivesView = curId === "__drives__";
  const selectedItems =
    expSelectedIds.size > 0
      ? Array.from(expSelectedIds).map((id) => getItemById(id)).filter(Boolean)
      : [item];
  const allPhotoAssets =
    !isDrivesView &&
    selectedItems.length > 0 &&
    selectedItems.every((it) => window.PhotoDriveHooks?.isLightboxInspectable?.(it));
  const openLabel = item.is_folder
    ? "📂 Mở thư mục"
    : window.PhotoDriveHooks?.isLightboxInspectable?.(item)
      ? "🖼 Xem ảnh thu nhỏ"
      : "📄 Mở";
  const hasReveal = selectedCount === 1 && Boolean(item.parent_id && Array.isArray(item.breadcrumbs));
  menu.innerHTML = `
    ${selectedCount === 1 ? `<button class="ctx-item" id="ctxOpen"><span>${openLabel}</span><span class="ctx-shortcut">Enter</span></button>` : ""}
    ${allPhotoAssets ? `<button class="ctx-item" id="ctxOpenEditor"><span>🎨 Mở trong Editor${countSuffix}</span><span class="ctx-shortcut">${MOD_KEY}E</span></button>` : ""}
    ${allPhotoAssets && selectedCount === 1 ? `<button class="ctx-item" id="ctxRevealEdit"><span>📂 Hiện trong Explorer/Finder</span></button>` : ""}
    ${hasReveal ? `<button class="ctx-item" id="ctxRevealFolder"><span>📍 Mở thư mục chứa mục này</span></button>` : ""}
    ${selectedCount === 1 && !isDrivesView ? `<button class="ctx-item" id="ctxShare"><span>🔗 Lấy link share</span></button>` : ""}
    <button class="ctx-item" id="ctxDownload"><span>↓ Tải về máy${countSuffix}</span></button>
    <div class="exp-menu-sep"></div>
    <button class="ctx-item" id="ctxCopy"><span>📋 Sao chép${countSuffix}</span><span class="ctx-shortcut">${MOD_KEY}C</span></button>
    <button class="ctx-item" id="ctxCut"><span>✂ Cắt (Di chuyển)${countSuffix}</span><span class="ctx-shortcut">${MOD_KEY}X</span></button>
    ${selectedCount === 1 ? `<button class="ctx-item" id="ctxRename"><span>✎ Đổi tên</span><span class="ctx-shortcut">F2</span></button>` : ""}
    <button class="ctx-item danger" id="ctxTrash"><span>🗑 Xoá vào thùng rác${countSuffix}</span><span class="ctx-shortcut">Del</span></button>
  `;
  positionContextMenu(menu, x, y);

  if ($("ctxOpen")) $("ctxOpen").onclick = () => { hideContextMenu(); openItemAction(item); };
  if ($("ctxOpenEditor")) $("ctxOpenEditor").onclick = () => { hideContextMenu(); window.PhotoDriveHooks?.openInEditor?.(selectedItems, lastAuthEmail); };
  if ($("ctxRevealEdit")) $("ctxRevealEdit").onclick = () => { hideContextMenu(); window.PhotoDriveHooks?.revealEditFile?.(item, lastAuthEmail); };
  if ($("ctxRevealFolder")) {
    $("ctxRevealFolder").onclick = () => { hideContextMenu(); revealItemInFolder(item); };
  }
  if ($("ctxShare")) $("ctxShare").onclick = () => { hideContextMenu(); window.shareExpItem(item.id, item.name); };
  $("ctxDownload").onclick = () => { hideContextMenu(); window.downloadSelectedExpItems(item); };
  $("ctxCopy").onclick = () => { hideContextMenu(); copySelected("copy"); };
  $("ctxCut").onclick = () => { hideContextMenu(); copySelected("cut"); };
  if ($("ctxRename")) $("ctxRename").onclick = () => { hideContextMenu(); window.renameExpItem(item.id, item.name); };
  $("ctxTrash").onclick = () => { hideContextMenu(); trashSelectedItems(item); };
}

function showBlankContextMenu(x, y) {
  const menu = $("expContextMenu");
  const cur = expStack[expStack.length - 1];
  if (isExpTrashView) {
    menu.innerHTML = `
      <button class="ctx-item danger" id="ctxEmptyTrash"><span>🔥 Dọn sạch thùng rác</span></button>
      <div class="exp-menu-sep"></div>
      <button class="ctx-item" id="ctxRefresh"><span>↻ Làm mới</span><span class="ctx-shortcut">F5</span></button>
    `;
    positionContextMenu(menu, x, y);
    $("ctxEmptyTrash").onclick = async () => {
      hideContextMenu();
      if (!confirm("Xoá vĩnh viễn toàn bộ file trong Thùng rác Google Drive? Hành động này không thể hoàn tác!")) return;
      await window.pywebview.api.explorer_empty_trash(normalizeAcctEmail(lastAuthEmail));
    };
    $("ctxRefresh").onclick = () => { hideContextMenu(); refreshExplorerAll(); };
    return;
  }

  const isDrivesView = cur?.id === "__drives__";
  menu.innerHTML = `
    <button class="ctx-item" id="ctxMkdir"><span>📁 Tạo thư mục mới</span></button>
    <button class="ctx-item" id="ctxPaste"><span>📌 Dán vào đây</span><span class="ctx-shortcut">${MOD_KEY}V</span></button>
    <button class="ctx-item" id="ctxUpFiles"><span>↑ Tải file lên đây</span></button>
    <button class="ctx-item" id="ctxUpFolder"><span>📁 Tải thư mục lên đây</span></button>
    <div class="exp-menu-sep"></div>
    ${!isDrivesView ? `<button class="ctx-item" id="ctxShareCur"><span>🔗 Lấy link share thư mục này</span></button>` : ""}
    <button class="ctx-item" id="ctxRefresh"><span>↻ Làm mới</span><span class="ctx-shortcut">F5</span></button>
  `;
  positionContextMenu(menu, x, y);

  $("ctxMkdir").onclick = () => { hideContextMenu(); $("expMkdirBtn").click(); };
  $("ctxPaste").onclick = () => { hideContextMenu(); pasteHere(); };
  $("ctxUpFiles").onclick = () => { hideContextMenu(); $("expUploadFilesBtn").click(); };
  $("ctxUpFolder").onclick = () => { hideContextMenu(); $("expUploadFolderBtn").click(); };
  if ($("ctxShareCur")) $("ctxShareCur").onclick = () => { hideContextMenu(); window.shareExpItem(cur.id, cur.name); };
  $("ctxRefresh").onclick = () => { hideContextMenu(); refreshExplorerAll(); };
}

function copySelected(mode) {
  const ids = Array.from(expSelectedIds);
  if (!ids.length) return;
  expClipboard = { mode, ids };
  syncExplorerSelectionClasses();
  appendLog({
    ts: new Date().toTimeString().slice(0, 8),
    level: "info",
    message: `${mode === "cut" ? "Đã cắt" : "Đã sao chép"} ${ids.length} mục trên Drive.`,
  });
}

async function trashSelectedItems(fallbackItem) {
  if (isExpTrashView) {
    await deletePermanentSelectedItems(fallbackItem);
    return;
  }
  const ids = expSelectedIds.size > 0 ? Array.from(expSelectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  const label = ids.length === 1 ? `'${(getItemById(ids[0]) || fallbackItem)?.name || ""}'` : `${ids.length} mục đã chọn`;
  if (!confirm(`Chuyển ${label} vào thùng rác Drive?`)) return;
  expSelectedIds.clear();
  syncExplorerSelectionClasses();
  await window.pywebview.api.explorer_trash_many(ids);
}

async function restoreSelectedItems(fallbackItem) {
  const ids = expSelectedIds.size > 0 ? Array.from(expSelectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  expSelectedIds.clear();
  syncExplorerSelectionClasses();
  const res = await window.pywebview.api.explorer_restore_many(ids);
  if (res && Array.isArray(res.restored) && res.restored.length) {
    cleanerResult = null;
    window.PhotoDriveHooks?.removeExplorerItemsInPlace?.(res.restored);
  }
}

async function deletePermanentSelectedItems(fallbackItem) {
  const ids = expSelectedIds.size > 0 ? Array.from(expSelectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  const label = ids.length === 1 ? `'${(getItemById(ids[0]) || fallbackItem)?.name || ""}'` : `${ids.length} mục đã chọn`;
  if (!confirm(`Xoá vĩnh viễn ${label}? Hành động này không thể hoàn tác!`)) return;
  expSelectedIds.clear();
  syncExplorerSelectionClasses();
  await window.pywebview.api.explorer_delete_permanent_many(ids, normalizeAcctEmail(lastAuthEmail));
}

async function pasteHere() {
  const cur = expStack[expStack.length - 1];
  if (expClipboard.ids.length > 0) {
    const mode = expClipboard.mode || "copy";
    const ids = [...expClipboard.ids];
    if (mode === "cut") expClipboard = { mode: null, ids: [] };
    syncExplorerSelectionClasses();
    const res = await window.pywebview.api.explorer_paste_drive_items(mode, ids, cur.id);
    if (res && res.ok) {
      appendLog({
        ts: new Date().toTimeString().slice(0, 8),
        level: "info",
        message: `${mode === "cut" ? "Đang di chuyển" : "Đang sao chép"} ${ids.length} mục vào '${cur.name}'...`,
      });
    } else if (res && res.error) {
      alert(res.error);
    }
    return;
  }
  // Fallback: check Windows Explorer CF_HDROP clipboard to upload local files!
  const autoShare = window.PhotoDriveGallery?.getAutoCopyShareNext?.() ?? (currentSettings.auto_copy_share_link !== false);
  const osRes = await window.pywebview.api.explorer_paste_os_files(cur.id, cur.name, autoShare);
  if (osRes && osRes.ok) {
    appendLog({
      ts: new Date().toTimeString().slice(0, 8),
      level: "info",
      message: `Đã dán ${osRes.count} mục từ máy tính để tải lên '${cur.name}'.`,
    });
  }
}

let expNameModalResolve = null;
let expNamePrevFocusEl = null;

function openExpNameModal({ title, label, initialValue = "", selectStem = false, confirmLabel = "Xác nhận" }) {
  return new Promise((resolve) => {
    if (expNameModalResolve) expNameModalResolve(null);
    expNameModalResolve = resolve;
    if (!expNamePrevFocusEl) expNamePrevFocusEl = document.activeElement;
    const modal = $("expNameModal");
    const input = $("expNameInput");
    if (!modal || !input) {
      const val = prompt(label || title, initialValue);
      expNameModalResolve = null;
      resolve(val ? val.trim() : null);
      return;
    }
    $("expNameTitle").textContent = title || "Nhập tên";
    $("expNameLabel").textContent = label || "Tên:";
    $("expNameConfirmBtn").textContent = confirmLabel || "Xác nhận";
    input.value = initialValue || "";
    modal.classList.remove("hidden");
    input.focus();
    if (selectStem && input.value.includes(".")) {
      const dotIdx = input.value.lastIndexOf(".");
      if (dotIdx > 0) input.setSelectionRange(0, dotIdx);
      else input.select();
    } else {
      input.select();
    }
  });
}

function closeExpNameModal(result) {
  $("expNameInput")?.blur();
  const modal = $("expNameModal");
  if (modal) modal.classList.add("hidden");
  const prevFocus = expNamePrevFocusEl;
  expNamePrevFocusEl = null;
  if (prevFocus && prevFocus.isConnected && typeof prevFocus.focus === "function") {
    prevFocus.focus({ preventScroll: true });
  }
  const r = expNameModalResolve;
  expNameModalResolve = null;
  if (r) r(result);
}

$("closeExpNameBtn")?.addEventListener("click", () => closeExpNameModal(null));
$("expNameCancelBtn")?.addEventListener("click", () => closeExpNameModal(null));
$("expNameConfirmBtn")?.addEventListener("click", () => {
  const val = ($("expNameInput")?.value || "").trim();
  closeExpNameModal(val || null);
});
$("expNameInput")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    e.stopPropagation();
    const val = ($("expNameInput")?.value || "").trim();
    closeExpNameModal(val || null);
  } else if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    closeExpNameModal(null);
  }
});

function sortTreeChildren(list) {
  return [...list].sort((a, b) =>
    (a.name || "").localeCompare(b.name || "", undefined, { numeric: true, sensitivity: "base" })
  );
}

async function refreshExplorerTreeInBackground() {
  const reqEmail = lastAuthEmail;
  const reqApiEmail = normalizeAcctEmail(reqEmail);
  const reqEpoch = authEpoch;
  const expandedIds = Array.from(treeExpanded).filter((id) => id && id !== "root");
  await Promise.all([
    initExplorerTreeAndQuota(),
    ...expandedIds.map(async (expId) => {
      const tRes = await window.pywebview.api.explorer_tree_children(expId, reqApiEmail);
      if (reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
      if (tRes && tRes.ok) {
        treeChildrenMap[expId] = mergePinnedTreeChildren(expId, tRes.folders || []);
      }
    }),
  ]);
  if (reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
  renderTree();
}

function mergePinnedTreeChildren(parentId, serverFolders) {
  const now = Date.now();
  const base = (serverFolders || []).map((f) => {
    const ren = expPendingRenames.get(f.id);
    if (ren && now - ren.ts < 15000) return { ...f, name: ren.name };
    return f;
  });
  const pinnedMap = expPinnedNewFolders.get(parentId);
  if (!pinnedMap || !pinnedMap.size) return base;
  const seen = new Set(base.map((f) => f.id));
  for (const [fid, rec] of Array.from(pinnedMap.entries())) {
    if (seen.has(fid)) {
      pinnedMap.delete(fid);
    } else if (now - rec.ts > 15000) {
      pinnedMap.delete(fid);
    } else {
      const ren = expPendingRenames.get(fid);
      base.push({ id: fid, name: ren && now - ren.ts < 15000 ? ren.name : rec.item.name });
    }
  }
  return sortTreeChildren(base);
}

async function refreshExplorerAll() {
  const cur = expStack[expStack.length - 1];
  const q = $("expSearchInput").value.trim();
  const mainTask =
    q && (expSearchMode === "cache" || expSearchMode === "local")
      ? runExplorerSearch(q, { forceOnline: false })
      : loadExplorer(cur.id, q);
  await Promise.all([mainTask, refreshExplorerTreeInBackground()]);
}

// Sort & View dropdown toggles
$("expSortBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  $("expViewMenu").classList.add("hidden");
  updateSortViewMenus();
  $("expSortMenu").classList.toggle("hidden");
});

$("expViewBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  $("expSortMenu").classList.add("hidden");
  updateSortViewMenus();
  $("expViewMenu").classList.toggle("hidden");
});

document.querySelectorAll("#expSortMenu .exp-menu-item").forEach((btn) => {
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (btn.dataset.sortBy) expSortBy = btn.dataset.sortBy;
    if (btn.dataset.sortDir) expSortDir = btn.dataset.sortDir;
    $("expSortMenu").classList.add("hidden");
    persistUiState({ exp_sort_by: expSortBy, exp_sort_dir: expSortDir });
    renderExplorerItems();
  });
});

document.querySelectorAll("#expViewMenu .exp-menu-item").forEach((btn) => {
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (btn.dataset.view) expViewMode = btn.dataset.view;
    $("expViewMenu").classList.add("hidden");
    persistUiState({ exp_view_mode: expViewMode });
    renderExplorerItems();
  });
});

// Drag-to-select (marquee box) inside Explorer blank space
$("explorerList").addEventListener("mousedown", (e) => {
  if (e.button !== 0) return;
  if (e.target.closest(".exp-item, .details-header, .empty-state")) return;
  const listEl = $("explorerList");
  const listRect = listEl.getBoundingClientRect();
  if (e.clientX >= listRect.right - 14 || e.clientY >= listRect.bottom - 14) return;
  const startX = e.clientX;
  const startY = e.clientY;
  const additive = e.ctrlKey || e.metaKey || e.shiftKey;
  const initialSelected = additive ? new Set(expSelectedIds) : new Set();
  let boxEl = null;
  let moved = false;
  let rafId = 0;
  let lastClientX = startX;
  let lastClientY = startY;

  const updateMarquee = (curX, curY) => {
    const left = Math.max(listRect.left, Math.min(startX, curX));
    const top = Math.max(listRect.top, Math.min(startY, curY));
    const right = Math.min(listRect.right, Math.max(startX, curX));
    const bottom = Math.min(listRect.bottom, Math.max(startY, curY));
    if (boxEl) {
      boxEl.style.left = `${left}px`;
      boxEl.style.top = `${top}px`;
      boxEl.style.width = `${Math.max(0, right - left)}px`;
      boxEl.style.height = `${Math.max(0, bottom - top)}px`;
    }
    const nextSel = new Set(initialSelected);
    let firstHit = null;
    let lastHit = null;
    if (listEl.classList.contains("pd-virtualized") && window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
      const hitIds = window.PhotoDriveHooks.getVirtualItemsInViewportRect(left, top, right, bottom);
      for (let i = 0; i < hitIds.length; i++) {
        const itemId = hitIds[i];
        nextSel.add(itemId);
        if (!firstHit) firstHit = itemId;
        lastHit = itemId;
      }
    } else {
      listEl.querySelectorAll(".exp-item").forEach((itEl) => {
        const r = itEl.getBoundingClientRect();
        const overlaps = !(r.right < left || r.left > right || r.bottom < top || r.top > bottom);
        if (overlaps) {
          const itemId = itEl.dataset.id;
          nextSel.add(itemId);
          if (!firstHit) firstHit = itemId;
          lastHit = itemId;
        }
      });
    }
    expSelectedIds = nextSel;
    if (firstHit && !expSelectionAnchorId) expSelectionAnchorId = firstHit;
    if (lastHit) expSelectionFocusId = lastHit;
    syncExplorerSelectionClasses();
  };

  const onMove = (mv) => {
    if (!moved && Math.hypot(mv.clientX - startX, mv.clientY - startY) < 6) return;
    if (!moved) {
      moved = true;
      boxEl = document.createElement("div");
      boxEl.className = "exp-marquee";
      document.body.appendChild(boxEl);
    }
    lastClientX = mv.clientX;
    lastClientY = mv.clientY;
    if (!rafId) {
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        updateMarquee(lastClientX, lastClientY);
      });
    }
  };

  const cleanupMarquee = (finalize) => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    window.removeEventListener("blur", onBlur);
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (finalize && moved) {
      updateMarquee(lastClientX, lastClientY);
    }
    if (boxEl) boxEl.remove();
    if (finalize && moved) {
      expJustFinishedMarquee = true;
      setTimeout(() => { expJustFinishedMarquee = false; }, 0);
    }
  };

  const onUp = () => cleanupMarquee(true);
  const onBlur = () => cleanupMarquee(false);

  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
  window.addEventListener("blur", onBlur);
});

$("expMainPane").addEventListener("click", (e) => {
  if (expJustFinishedMarquee) return;
  if (e.ctrlKey || e.metaKey || e.shiftKey) return;
  expSelectedIds.clear();
  expSelectionAnchorId = null;
  expSelectionFocusId = null;
  syncExplorerSelectionClasses();
});

$("expMainPane").addEventListener("contextmenu", (e) => {
  e.preventDefault();
  showBlankContextMenu(e.clientX, e.clientY);
});

$("expMainPane").addEventListener("dragenter", (e) => {
  e.preventDefault();
  $("expDropHint").classList.remove("hidden");
});

$("expMainPane").addEventListener("dragleave", (e) => {
  if (!e.currentTarget.contains(e.relatedTarget)) {
    $("expDropHint").classList.add("hidden");
  }
});

$("expMainPane").addEventListener("drop", () => {
  $("expDropHint").classList.add("hidden");
});

document.addEventListener("click", () => {
  hideContextMenu();
  $("expSortMenu").classList.add("hidden");
  $("expViewMenu").classList.add("hidden");
  $("authDropdown")?.classList.add("hidden");
});

window.addEventListener(
  "keydown",
  (e) => {
    const key = e.key || "";
    const code = e.code || "";
    const isF5 = key === "F5" || code === "F5" || e.keyCode === 116;
    const isF2 = key === "F2" || code === "F2" || e.keyCode === 113;

    // Always hijack F5 at window-capture level so EdgeWebView2 never triggers browser page reload
    if (isF5) {
      e.preventDefault();
      e.stopPropagation();
      if (!$("tabExplorer").classList.contains("hidden")) {
        if (expLayoutMode === "dual") refreshDualExplorerAll();
        else refreshExplorerAll();
      } else if (!$("tabCleaner").classList.contains("hidden") && window.pywebview?.api?.cleaner_get_cached) {
        const reqEmail = lastAuthEmail;
        const reqEpoch = authEpoch;
        window.pywebview.api.cleaner_get_cached().then((res) => {
          if (reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
          if (res && res.ok && res.result) {
            cleanerResult = res.result;
            renderCleanerResult();
          }
        }).catch(() => {});
      } else {
        window.pywebview?.api?.get_initial_state?.().then((st) => {
          if (Array.isArray(st?.jobs)) renderJobs(st.jobs);
          if (Array.isArray(st?.upload_jobs)) renderUploadJobs(st.upload_jobs);
        }).catch(() => {});
      }
      return;
    }

    // Trap Tab focus inside the topmost visible modal ordered by z-index (e.g. #expNameModal over #lightboxModal).
    if (key === "Tab") {
      const openModals = Array.from(document.querySelectorAll(".modal-backdrop:not(.hidden)"));
      if (openModals.length) {
        let topModal = openModals[0];
        let topZ = parseInt(getComputedStyle(topModal).zIndex, 10) || 0;
        for (let i = 1; i < openModals.length; i++) {
          const z = parseInt(getComputedStyle(openModals[i]).zIndex, 10) || 0;
          if (z >= topZ) {
            topModal = openModals[i];
            topZ = z;
          }
        }
        window.PhotoDriveHooks?.trapFocusInModal?.(topModal, e);
        return;
      }
    }

    // Handle Studio Lightbox shortcuts when open
    if ($("lightboxModal") && !$("lightboxModal").classList.contains("hidden")) {
      if (hasNonLightboxModal()) return;
      const targetEl = e.target && e.target.nodeType === 1 ? e.target : document.activeElement;
      if (targetEl?.id === "lbSlideshowSec" && (key === "Escape" || key === "ArrowLeft" || key === "ArrowRight")) {
        e.preventDefault();
        e.stopPropagation();
        targetEl.blur();
        if (key === "ArrowLeft") stepLightbox(-1);
        else if (key === "ArrowRight") stepLightbox(1);
        return;
      }
      const isTyping = Boolean(
        targetEl && (["INPUT", "SELECT", "TEXTAREA"].includes(targetEl.tagName) || targetEl.isContentEditable)
      );
      if (isTyping) return;
      const isBtnFocused = Boolean(
        (targetEl && targetEl.tagName === "BUTTON") ||
        (document.activeElement && document.activeElement.tagName === "BUTTON")
      );
      const macRename = isMacPlatform() && key === "Enter" && !isBtnFocused && !e.ctrlKey && !e.metaKey && !e.altKey;
      const macDelete = isMacPlatform() && isModKey(e) && key === "Backspace";

      if (key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeStudioLightbox();
      } else if (key === " " && !isBtnFocused) {
        e.preventDefault();
        e.stopPropagation();
        window.PhotoDriveHooks?.toggleLightboxSlideshow?.();
      } else if (key === "ArrowLeft") {
        e.preventDefault();
        e.stopPropagation();
        stepLightbox(-1);
      } else if (key === "ArrowRight") {
        e.preventDefault();
        e.stopPropagation();
        stepLightbox(1);
      } else if (key === "+" || key === "=") {
        e.preventDefault();
        setLightboxZoom(lbZoom * 1.25);
      } else if (key === "-") {
        e.preventDefault();
        setLightboxZoom(lbZoom / 1.25);
      } else if (key === "0") {
        e.preventDefault();
        setLightboxZoom(1);
      } else if (!e.ctrlKey && !e.metaKey && !e.altKey && key.toLowerCase() === "e") {
        e.preventDefault();
        e.stopPropagation();
        $("lbEditorBtn")?.click();
      } else if (!e.ctrlKey && !e.metaKey && !e.altKey && key.toLowerCase() === "r") {
        e.preventDefault();
        e.stopPropagation();
        $("lbRevealBtn")?.click();
      } else if (isF2 || macRename) {
        e.preventDefault();
        e.stopPropagation();
        $("lbRenameBtn")?.click();
      } else if (key === "Delete" || macDelete) {
        e.preventDefault();
        e.stopPropagation();
        $("lbTrashBtn")?.click();
      }
      return;
    }

    if (!isExplorerVisible()) return;
    // Do not intercept keys while any modal dialog is open
    if (hasOpenModal()) return;
    const activeEl = document.activeElement;
    const isTypingInInput = Boolean(
      activeEl && (["INPUT", "SELECT", "TEXTAREA"].includes(activeEl.tagName) || activeEl.isContentEditable)
    );

    if (expLayoutMode === "dual") {
      if (typeof handleDualExplorerKeydown === "function") {
        handleDualExplorerKeydown(e, isTypingInInput, isF2);
      }
      return;
    }

    if (isF2) {
      if (isTypingInInput) return;
      e.preventDefault();
      e.stopPropagation();
      const targetId =
        expSelectionFocusId && expSelectedIds.has(expSelectionFocusId)
          ? expSelectionFocusId
          : Array.from(expSelectedIds)[0];
      let targetItem = targetId ? getItemById(targetId) : null;
      if (!targetItem && expTreeFocusedId && !["root", "__shared__", "__drives__", "__trash__"].includes(expTreeFocusedId)) {
        const cur = expStack[expStack.length - 1];
        if (cur && cur.id === expTreeFocusedId) {
          targetItem = { id: cur.id, name: cur.name, is_folder: true };
        }
      }
      if (targetItem) {
        window.renameExpItem(targetItem.id, targetItem.name);
      }
      return;
    }

    if (isTypingInInput) return;
    const ctrl = e.ctrlKey || e.metaKey;
    const mod = isModKey(e) && !e.altKey;
    const firstId = Array.from(expSelectedIds)[0];
    const item = firstId ? getItemById(firstId) : null;

    if (mod && key.toLowerCase() === "c" && expSelectedIds.size > 0) {
      e.preventDefault();
      copySelected("copy");
    } else if (mod && key.toLowerCase() === "x" && expSelectedIds.size > 0) {
      e.preventDefault();
      copySelected("cut");
    } else if (mod && key.toLowerCase() === "v") {
      e.preventDefault();
      pasteHere();
    } else if (mod && key.toLowerCase() === "a") {
      e.preventDefault();
      expSelectedIds = new Set(expSortedCache.map((x) => x.id));
      expSelectionAnchorId = expSortedCache[0]?.id || null;
      expSelectionFocusId = expSortedCache[expSortedCache.length - 1]?.id || null;
      syncExplorerSelectionClasses();
    } else if (mod && key.toLowerCase() === "l") {
      const cur = expStack[expStack.length - 1];
      const curId = cur?.id || "root";
      if (!isExpTrashView && curId !== "__trash__" && curId !== "__drives__") {
        const shareTarget = item || (cur ? { id: curId, name: cur.name || "My Drive" } : null);
        if (shareTarget) {
          e.preventDefault();
          e.stopPropagation();
          window.shareExpItem(shareTarget.id, shareTarget.name);
        }
      }
    } else if (mod && key.toLowerCase() === "e") {
      const curId = expStack[expStack.length - 1]?.id || "root";
      if (!isExpTrashView && curId !== "__trash__" && curId !== "__drives__" && expSelectedIds.size > 0) {
        const selectedItems = Array.from(expSelectedIds).map((id) => getItemById(id)).filter(Boolean);
        if (
          selectedItems.length > 0 &&
          selectedItems.every((it) => window.PhotoDriveHooks?.isLightboxInspectable?.(it))
        ) {
          e.preventDefault();
          e.stopPropagation();
          window.PhotoDriveHooks?.openInEditor?.(selectedItems, lastAuthEmail);
        }
      }
    } else if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(key) && expSortedCache.length > 0) {
      e.preventDefault();
      const curId = expSelectionFocusId || firstId || expSelectionAnchorId;
      let idx = curId ? expSortedCache.findIndex((x) => x.id === curId) : -1;
      const cols = getExplorerGridColumns();
      if (idx < 0) {
        idx = 0;
      } else if (key === "ArrowLeft") {
        idx = Math.max(0, idx - 1);
      } else if (key === "ArrowRight") {
        idx = Math.min(expSortedCache.length - 1, idx + 1);
      } else if (key === "ArrowUp") {
        idx = Math.max(0, idx - cols);
      } else if (key === "ArrowDown") {
        idx = Math.min(expSortedCache.length - 1, idx + cols);
      }
      const isVirtualized = Boolean(window.PhotoDriveHooks?.isGalleryVirtualized?.());
      if (!isVirtualized) {
        while (idx >= expRenderedCount && expRenderedCount < expSortedCache.length) {
          appendExplorerBatch();
        }
      }
      const targetId = expSortedCache[idx]?.id;
      if (!targetId) return;
      if (e.shiftKey) {
        if (!expSelectionAnchorId) expSelectionAnchorId = curId || targetId;
        selectExplorerRange(expSelectionAnchorId, targetId, ctrl);
      } else {
        expSelectedIds.clear();
        expSelectedIds.add(targetId);
        expSelectionAnchorId = targetId;
        expSelectionFocusId = targetId;
      }
      if (isVirtualized) {
        window.PhotoDriveHooks.scrollVirtualGalleryToIndex?.(idx);
      }
      syncExplorerSelectionClasses();
      if (!isVirtualized) {
        const targetEl = document.querySelector(`#explorerList .exp-item[data-id="${CSS.escape(targetId)}"]`);
        if (targetEl) targetEl.scrollIntoView({ block: "nearest" });
      }
    } else if (key === "Escape") {
      expClipboard = { mode: null, ids: [] };
      expSelectedIds.clear();
      expSelectionAnchorId = null;
      expSelectionFocusId = null;
      hideContextMenu();
      syncExplorerSelectionClasses();
    } else if (key === "Delete" || (isMacPlatform() && mod && key === "Backspace")) {
      const curId = expStack[expStack.length - 1]?.id || "root";
      if (!isExpTrashView && curId !== "__trash__" && curId !== "__drives__" && expSelectedIds.size > 0 && item) {
        e.preventDefault();
        trashSelectedItems(item);
      }
    } else if (key === "Enter" && item) {
      e.preventDefault();
      openItemAction(item);
    } else if (key === " " && item) {
      e.preventDefault();
      if (window.PhotoDriveHooks?.isLightboxInspectable?.(item)) openStudioLightbox(item);
      else openItemAction(item);
    }
  },
  { capture: true }
);

// --- Studio Lightbox Viewer ---
let lbItems = [];
let lbIndex = -1;
let lbZoom = 1;
let lbPanX = 0;
let lbPanY = 0;
let lbAccountEmail = "";
let lbPrevFocusEl = null;
let lbRenderSeq = 0;
let lbImageLoaded = false;
let lbDragActive = false;
let lbHiImg = null;
let lbActionInFlight = false;

function abortLightboxHiImg() {
  if (!lbHiImg) return;
  lbHiImg.onload = null;
  lbHiImg.onerror = null;
  lbHiImg.removeAttribute("src");
  lbHiImg = null;
}

function getLightboxPreviewUrl(item, size = 2048) {
  if (!item) return "";
  if (window.PhotoDriveHooks?.buildProxyImageUrl) {
    return window.PhotoDriveHooks.buildProxyImageUrl(item, size, lbAccountEmail);
  }
  const raw = item.thumbnailLink || "";
  const candidate = raw ? raw.replace(/=s\d+/, `=s${size}`) : "";
  return isSafeImageUrl(candidate) ? candidate : "";
}

function applyLightboxTransform() {
  const img = $("lightboxImg");
  if (!img) return;
  if (lbZoom <= 1.01) {
    lbZoom = 1;
    lbPanX = 0;
    lbPanY = 0;
  }
  img.style.transform = `translate(${lbPanX}px, ${lbPanY}px) scale(${lbZoom})`;
  if ($("lightboxZoomText")) {
    $("lightboxZoomText").textContent = `${Math.round(lbZoom * 100)}%`;
  }
}

function setLightboxZoom(nextZoom) {
  lbZoom = Math.max(1, Math.min(5, Number(nextZoom) || 1));
  if (lbZoom > 1.01) window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
  applyLightboxTransform();
}

function renderStudioLightboxCurrent() {
  const cur = lbItems[lbIndex];
  if (!cur) return;
  lbRenderSeq++;
  const seq = lbRenderSeq;
  window.PhotoDriveHooks?.abortLightboxPrefetch?.();
  window.PhotoDriveHooks?.clearLightboxSlideshowTimer?.();
  lbImageLoaded = false;

  $("lightboxTitle").textContent = cur.name || "Xem trước ảnh";
  const parts = [`${lbIndex + 1} / ${lbItems.length}`];
  if (cur.size) parts.push(formatBytes(cur.size));
  if (cur.modifiedTime) parts.push(cur.modifiedTime);
  if ($("lightboxMeta")) $("lightboxMeta").textContent = parts.join(" · ");

  const handleNoThumb = async () => {
    if (lbImageLoaded) return;
    let status = "no_thumb";
    if (cur.id && window.pywebview?.api?.gallery_thumb_status) {
      try {
        const res = await window.pywebview.api.gallery_thumb_status(cur.id, lbAccountEmail || "");
        if (res && res.status) status = res.status;
      } catch (_err) {
        status = "transient_error";
      }
    }
    if (seq !== lbRenderSeq || $("lightboxModal")?.classList.contains("hidden") || lbImageLoaded || status === "ok") return;
    if (status === "no_thumb") {
      lbImageLoaded = true;
      window.PhotoDriveHooks?.handleLightboxNoThumb?.(cur);
      return;
    }
    window.PhotoDriveHooks?.showLightboxTransientError?.(cur, () => renderStudioLightboxCurrent());
    lbImageLoaded = true;
    window.PhotoDriveHooks?.scheduleLightboxSlideshowStep?.();
  };

  abortLightboxHiImg();
  const img = $("lightboxImg");
  if (img) {
    const previewable = window.PhotoDriveHooks?.isPreviewableLightboxItem
      ? window.PhotoDriveHooks.isPreviewableLightboxItem(cur)
      : Boolean(cur.thumbnailLink || cur.from_cache);
    if (!previewable) {
      window.PhotoDriveHooks?.showLightboxRawPlaceholder?.(cur);
      lbImageLoaded = true;
      window.PhotoDriveHooks?.scheduleLightboxSlideshowStep?.();
    } else {
      window.PhotoDriveHooks?.hideLightboxRawPlaceholder?.();
      const s400Url = getLightboxPreviewUrl(cur, 400);
      const s2048Url = getLightboxPreviewUrl(cur, 2048);
      if (!s400Url && !s2048Url) {
        window.PhotoDriveHooks?.showLightboxRawPlaceholder?.(cur);
        lbImageLoaded = true;
        window.PhotoDriveHooks?.scheduleLightboxSlideshowStep?.();
      } else {
        img.style.display = "";
        img.classList.add("pd-lb-blurup");
        img.onerror = null;
        if (s400Url) img.src = s400Url;
        else img.removeAttribute("src");

        if (s2048Url) {
          const hi = new Image();
          lbHiImg = hi;
          hi.referrerPolicy = "no-referrer";
          hi.onload = () => {
            if (seq !== lbRenderSeq || $("lightboxModal")?.classList.contains("hidden")) return;
            window.PhotoDriveHooks?.hideLightboxRawPlaceholder?.();
            img.style.display = "";
            img.onerror = null;
            img.src = s2048Url;
            img.classList.remove("pd-lb-blurup");
            lbImageLoaded = true;
            window.PhotoDriveHooks?.scheduleLightboxSlideshowStep?.();
          };
          hi.onerror = () => {
            if (seq !== lbRenderSeq || $("lightboxModal")?.classList.contains("hidden")) return;
            handleNoThumb();
          };
          hi.src = s2048Url;
        }
      }
    }
  }
  setLightboxZoom(1);
  if ($("lbPrevBtn")) $("lbPrevBtn").disabled = lbItems.length <= 1;
  if ($("lbNextBtn")) $("lbNextBtn").disabled = lbItems.length <= 1;
  window.PhotoDriveHooks?.scheduleLightboxPrefetch?.(seq);
}

function openStudioLightbox(item, customList = null, accountEmail = "") {
  if (!item || !window.PhotoDriveHooks?.isLightboxInspectable?.(item)) return;
  const srcList = Array.isArray(customList) ? customList : expSortedCache;
  lbAccountEmail = normalizeAcctEmail(accountEmail || lastAuthEmail);
  window.PhotoDriveHooks?.initLightboxSlideshow?.(currentSettings?.lb_slideshow_sec);
  lbItems = (srcList || []).filter((x) => !x.is_folder && window.PhotoDriveHooks?.isLightboxInspectable?.(x));
  lbIndex = lbItems.findIndex((x) => x.id === item.id);
  if (lbIndex < 0) {
    lbItems = [item];
    lbIndex = 0;
  }
  const lbEl = $("lightboxModal");
  if (!lbPrevFocusEl) lbPrevFocusEl = document.activeElement;
  lbEl.classList.remove("hidden");
  lbEl.tabIndex = -1;
  lbEl.focus({ preventScroll: true });
  renderStudioLightboxCurrent();
}

function closeStudioLightbox() {
  lbRenderSeq++;
  abortLightboxHiImg();
  window.PhotoDriveHooks?.abortLightboxPrefetch?.();
  window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
  window.PhotoDriveHooks?.hideLightboxRawPlaceholder?.();
  $("lightboxModal")?.classList.add("hidden");
  const img = $("lightboxImg");
  if (img) {
    img.onerror = null;
    img.classList.remove("pd-lb-blurup");
    img.removeAttribute("src");
    img.style.display = "";
  }
  lbZoom = 1;
  lbPanX = 0;
  lbPanY = 0;
  lbDragActive = false;
  $("lightboxViewport")?.classList.remove("panning");
  lbAccountEmail = "";
  lbItems = [];
  lbIndex = -1;
  lbImageLoaded = false;
  const prevFocus = lbPrevFocusEl;
  lbPrevFocusEl = null;
  if (prevFocus && prevFocus.isConnected && typeof prevFocus.focus === "function") {
    prevFocus.focus({ preventScroll: true });
  }
}

function stepLightbox(delta) {
  if (lbItems.length <= 1) return;
  lbIndex = (lbIndex + delta + lbItems.length) % lbItems.length;
  renderStudioLightboxCurrent();
}

$("closeLightboxBtn").addEventListener("click", closeStudioLightbox);
$("lbPrevBtn")?.addEventListener("click", () => stepLightbox(-1));
$("lbNextBtn")?.addEventListener("click", () => stepLightbox(1));
$("lbSlideshowBtn")?.addEventListener("click", () => window.PhotoDriveHooks?.toggleLightboxSlideshow?.());
$("lbSlideshowSec")?.addEventListener("change", (e) => {
  const savedSec = window.PhotoDriveHooks?.setLightboxSlideshowSec?.(e.target.value) ?? 3;
  if (currentSettings) currentSettings.lb_slideshow_sec = savedSec;
  window.PhotoDriveGallery?.syncSettings?.({ lb_slideshow_sec: savedSec });
  window.pywebview?.api?.save_ui_state?.({ lb_slideshow_sec: savedSec })?.catch?.(() => {});
  e.target.blur();
});
$("lbEditorBtn")?.addEventListener("click", () => {
  const cur = lbItems[lbIndex];
  if (!cur) return;
  window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
  window.PhotoDriveHooks?.openInEditor?.([cur], lbAccountEmail || lastAuthEmail);
});
$("lbRevealBtn")?.addEventListener("click", () => {
  const cur = lbItems[lbIndex];
  if (!cur) return;
  window.PhotoDriveHooks?.revealEditFile?.(cur, lbAccountEmail || lastAuthEmail);
});
$("lbZoomInBtn")?.addEventListener("click", () => setLightboxZoom(lbZoom * 1.25));
$("lbZoomOutBtn")?.addEventListener("click", () => setLightboxZoom(lbZoom / 1.25));
$("lbZoomResetBtn")?.addEventListener("click", () => setLightboxZoom(1));
$("lbDownloadBtn")?.addEventListener("click", async () => {
  const cur = lbItems[lbIndex];
  if (!cur) return;
  if (lbAccountEmail) {
    const res = await window.pywebview.api.explorer_download_item(cur.id, lbAccountEmail);
    if (res && !res.ok && res.error) { alert(res.error); return; }
    document.querySelector('.mode-tab[data-tab="download"]').click();
  } else {
    window.downloadExpItem(cur.id);
  }
});
$("lbShareBtn")?.addEventListener("click", async () => {
  const cur = lbItems[lbIndex];
  if (!cur) return;
  if (lbAccountEmail) {
    const res = await window.pywebview.api.explorer_share(cur.id, lbAccountEmail);
    if (res && res.ok) {
      markItemSharedInUi(cur.id, lbAccountEmail);
      alert(`Đã tạo & copy link share:\n${res.link}`);
    } else {
      alert(res?.error || "Không thể lấy link share.");
    }
  } else {
    window.shareExpItem(cur.id, cur.name);
  }
});
$("lbRenameBtn")?.addEventListener("click", async () => {
  if (lbActionInFlight) return;
  const cur = lbItems[lbIndex];
  if (!cur) return;
  lbActionInFlight = true;
  const reqAcct = normalizeAcctEmail(lbAccountEmail);
  try {
    window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
    const next = await openExpNameModal({
      title: "Đổi tên",
      label: "Nhập tên mới:",
      initialValue: cur.name,
      selectStem: !cur.is_folder,
      confirmLabel: "Lưu tên mới",
    });
    if (!next || next === cur.name) return;
    if ($("lightboxModal")?.classList.contains("hidden") || normalizeAcctEmail(lbAccountEmail) !== reqAcct) return;
    const res = reqAcct
      ? await window.pywebview.api.explorer_rename(cur.id, next, reqAcct)
      : await window.pywebview.api.explorer_rename(cur.id, next);
    if (res && res.ok) {
      const idx = lbItems.findIndex((x) => x.id === cur.id);
      if (idx >= 0) lbItems[idx] = { ...lbItems[idx], name: next };
      if (typeof expPendingRenames !== "undefined") {
        expPendingRenames.set(cur.id, { name: next, ts: Date.now() });
      }
      window.PhotoDriveHooks?.renameExplorerItemInPlace?.(cur.id, next, lbAccountEmail || lastAuthEmail);
      if (!$("lightboxModal")?.classList.contains("hidden") && lbItems[lbIndex]?.id === cur.id) {
        $("lightboxTitle").textContent = next;
        const rawName = $("lbRawPlaceholder")?.querySelector(".pd-lb-raw-name");
        if (rawName) rawName.textContent = next;
      }
    } else {
      alert(res?.error || "Không thể đổi tên.");
    }
  } finally {
    lbActionInFlight = false;
  }
});
$("lbTrashBtn")?.addEventListener("click", async () => {
  if (lbActionInFlight) return;
  const cur = lbItems[lbIndex];
  if (!cur) return;
  lbActionInFlight = true;
  try {
    window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
    if (!confirm(`Chuyển '${cur.name}' vào thùng rác Drive?`)) return;
    const res = lbAccountEmail
      ? await window.pywebview.api.explorer_trash(cur.id, lbAccountEmail)
      : await window.pywebview.api.explorer_trash(cur.id);
    if (!res || !res.ok) {
      alert(res?.error || "Không thể xoá.");
      return;
    }
    window.PhotoDriveHooks?.removeExplorerItemsInPlace?.([cur.id], lbAccountEmail || lastAuthEmail);
    const idx = lbItems.findIndex((x) => x.id === cur.id);
    if (idx >= 0) {
      lbItems.splice(idx, 1);
      if (idx < lbIndex) lbIndex = Math.max(0, lbIndex - 1);
    }
    if ($("lightboxModal")?.classList.contains("hidden")) return;
    if (!lbItems.length) {
      closeStudioLightbox();
    } else {
      if (lbIndex >= lbItems.length) lbIndex = lbItems.length - 1;
      renderStudioLightboxCurrent();
    }
  } finally {
    lbActionInFlight = false;
  }
});

(() => {
  const vp = $("lightboxViewport");
  if (!vp) return;
  let sx = 0;
  let sy = 0;
  let px0 = 0;
  let py0 = 0;
  vp.addEventListener("wheel", (e) => {
    e.preventDefault();
    setLightboxZoom(e.deltaY < 0 ? lbZoom * 1.18 : lbZoom / 1.18);
  }, { passive: false });
  vp.addEventListener("dblclick", () => {
    setLightboxZoom(lbZoom > 1.1 ? 1 : 2);
  });
  vp.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || lbZoom <= 1.01) return;
    window.PhotoDriveHooks?.pauseLightboxSlideshow?.();
    lbDragActive = true;
    sx = e.clientX;
    sy = e.clientY;
    px0 = lbPanX;
    py0 = lbPanY;
    vp.classList.add("panning");
  });
  window.addEventListener("mousemove", (e) => {
    if (!lbDragActive) return;
    lbPanX = px0 + (e.clientX - sx);
    lbPanY = py0 + (e.clientY - sy);
    applyLightboxTransform();
  });
  window.addEventListener("mouseup", () => {
    if (!lbDragActive) return;
    lbDragActive = false;
    vp.classList.remove("panning");
  });
})();

function renderBreadcrumbs() {
  const el = $("expBreadcrumbs");
  el.innerHTML = expStack
    .map(
      (c, idx) =>
        `<button class="crumb-btn" data-crumb-idx="${idx}">${escapeHtml(c.name)}</button>${idx < expStack.length - 1 ? " / " : ""}`
    )
    .join("");
  if (!el._pdDelegatedCrumbClick) {
    el._pdDelegatedCrumbClick = true;
    el.addEventListener("click", (e) => {
      const btn = e.target.closest(".crumb-btn[data-crumb-idx]");
      if (btn) window.jumpCrumb(Number(btn.dataset.crumbIdx));
    });
  }
}

function hideExpSearchBanner() {
  const banner = $("expSearchBanner");
  if (banner) {
    banner.classList.add("hidden");
    banner.innerHTML = "";
  }
}

function showExpSearchBanner(html) {
  const banner = $("expSearchBanner");
  if (!banner) return;
  banner.innerHTML = html;
  banner.classList.remove("hidden");
}

function resetExplorerSearchState() {
  clearTimeout(expSearchTimer);
  expSearchSeq++;
  if ($("expSearchInput")) $("expSearchInput").value = "";
  $("expSearchClearBtn")?.classList.add("hidden");
  expSearchMode = "";
  expFolderItemsBackup = null;
  hideExpSearchBanner();
}

function foldSearchText(str) {
  return String(str || "")
    .replace(/đ/g, "d")
    .replace(/Đ/g, "d")
    .toLowerCase()
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "");
}

function clearExplorerSearch({ reload = false } = {}) {
  clearTimeout(expSearchTimer);
  expSearchSeq++;
  expLoadSeq++;
  if ($("expSearchInput")) $("expSearchInput").value = "";
  $("expSearchClearBtn")?.classList.add("hidden");
  const hadBackup = Array.isArray(expFolderItemsBackup);
  const backup = expFolderItemsBackup;
  expSearchMode = "";
  expFolderItemsBackup = null;
  hideExpSearchBanner();
  if (!reload && hadBackup) {
    expItemsCache = backup;
    rebuildExpItemsById();
    renderExplorerItems();
  } else {
    const cur = expStack[expStack.length - 1];
    loadExplorer(cur.id, "");
  }
}

async function revealItemInFolder(it) {
  if (!it) return;
  const targetFolderId = it.parent_id || "root";
  if (Array.isArray(it.breadcrumbs) && it.breadcrumbs.length > 0) {
    expStack = it.breadcrumbs.map((c, idx) =>
      idx === 0 && c.id === "root" ? { id: "root", name: treeRootName || "My Drive" } : c
    );
  } else {
    expStack = [{ id: targetFolderId, name: "Thư mục" }];
  }
  treeExpanded.add("root");
  expStack.forEach((c) => {
    if (c.id && c.id !== "root") treeExpanded.add(c.id);
  });
  resetExplorerSearchState();
  await loadExplorer(targetFolderId, "");
  expSelectedIds = new Set([it.id]);
  expSelectionAnchorId = it.id;
  expSelectionFocusId = it.id;
  syncExplorerSelectionClasses();
  if (window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
    const idx = expSortedCache.findIndex((x) => x.id === it.id);
    if (idx >= 0) window.PhotoDriveHooks.scrollVirtualGalleryToIndex?.(idx);
    syncExplorerSelectionClasses();
  } else {
    const row = document.querySelector(`#explorerList .exp-item[data-id="${CSS.escape(it.id)}"]`);
    if (row) row.scrollIntoView({ block: "center" });
  }
}

async function runExplorerSearch(rawQuery, opts = {}) {
  const q = String(rawQuery || "").trim();
  const mySeq = ++expSearchSeq;
  if (!q) {
    clearExplorerSearch();
    return;
  }
  if (q.includes("drive.google.com")) {
    const extractedId = extractDriveFolderId(q);
    if (!extractedId) {
      showExpSearchBanner(`<span>⚠️ Link Google Drive không hợp lệ.</span>`);
      return;
    }
    resetExplorerSearchState();
    expStack = [{ id: extractedId, name: "Thư mục từ Link" }];
    await loadExplorer(extractedId, "");
    return;
  }

  if (!expSearchMode && expFolderItemsBackup === null) {
    expFolderItemsBackup = [...expItemsCache];
  }

  const cur = expStack[expStack.length - 1];
  if (opts.forceOnline) {
    expSearchMode = "online";
    showExpSearchBanner(`
      <span>🌐 Đang tìm trực tuyến trên Google Drive cho "<b>${escapeHtml(q)}</b>"...</span>
      <div class="exp-search-banner-actions">
        <button class="btn-mini" id="btnBannerCloseSearch">✕ Đóng</button>
      </div>
    `);
    $("btnBannerCloseSearch")?.addEventListener("click", () => clearExplorerSearch({ reload: true }));
    await loadExplorer(cur.id, q);
    if (mySeq !== expSearchSeq) return;
    showExpSearchBanner(`
      <span>🌐 Tìm trực tuyến cho "<b>${escapeHtml(q)}</b>" · ${expItemsCache.length.toLocaleString("vi-VN")} kết quả</span>
      <div class="exp-search-banner-actions">
        <button class="btn-mini" id="btnBannerUseCacheSearch">⚡ Tìm trong bản quét tạm</button>
        <button class="btn-mini" id="btnBannerCloseSearch">✕ Thoát tìm kiếm</button>
      </div>
    `);
    $("btnBannerUseCacheSearch")?.addEventListener("click", () => runExplorerSearch(q, { forceOnline: false }));
    $("btnBannerCloseSearch")?.addEventListener("click", () => clearExplorerSearch({ reload: true }));
    return;
  }

  const reqEmail = lastAuthEmail;
  const reqEpoch = authEpoch;
  const res = await window.pywebview.api.explorer_search_cached(q, normalizeAcctEmail(reqEmail));
  if (mySeq !== expSearchSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;

  if (res && res.ok && res.data && res.data.has_cache) {
    expLoadSeq++;
    const d = res.data;
    isExpTrashView = false;
    expSearchMode = "cache";
    expItemsCache = d.items || [];
    rebuildExpItemsById();
    const capNote = d.total_matches > expItemsCache.length ? ` (hiện ${expItemsCache.length} đầu)` : "";
    const scanNote = d.scanned_at ? ` · quét lúc ${escapeHtml(d.scanned_at)}` : "";
    showExpSearchBanner(`
      <span>⚡ Bản quét tạm (${(d.total_indexed || 0).toLocaleString("vi-VN")} mục${scanNote}): thấy <b>${(d.total_matches || 0).toLocaleString("vi-VN")}</b> kết quả${capNote}</span>
      <div class="exp-search-banner-actions">
        <button class="btn-mini" id="btnBannerOnlineSearch" title="Tìm trực tiếp trên Google Drive API">🌐 Tìm trực tuyến</button>
        <button class="btn-mini" id="btnBannerRescanCache" title="Quét lại để cập nhật bản lưu tạm mới nhất">↻ Quét lại</button>
        <button class="btn-mini" id="btnBannerCloseSearch">✕ Đóng</button>
      </div>
    `);
    $("btnBannerOnlineSearch")?.addEventListener("click", () => runExplorerSearch(q, { forceOnline: true }));
    $("btnBannerRescanCache")?.addEventListener("click", async () => {
      const scanRes = await window.pywebview.api.cleaner_start_scan();
      if (scanRes && !scanRes.ok && scanRes.error) alert(scanRes.error);
    });
    $("btnBannerCloseSearch")?.addEventListener("click", () => clearExplorerSearch());
    renderExplorerItems();
    return;
  }

  // Fallback when user hasn't scanned Storage Cleaner yet: instant local filter in current folder + 1-click index scan
  expLoadSeq++;
  expSearchMode = "local";
  const baseItems = expFolderItemsBackup || [];
  const tokens = foldSearchText(q).split(/\s+/).filter(Boolean);
  expItemsCache = baseItems.filter((it) => {
    const fn = foldSearchText(it.name);
    return tokens.every((t) => fn.includes(t));
  });
  rebuildExpItemsById();
  showExpSearchBanner(`
    <span>💡 Chưa có bản quét lưu tạm toàn Drive (đang lọc trong <b>${escapeHtml(cur.name)}</b>: ${expItemsCache.length} mục).</span>
    <div class="exp-search-banner-actions">
      <button class="btn-mini" id="btnBannerScanNow" style="border-color:rgba(56,189,248,0.5);color:#bae6fd;">⚡ Quét bản tạm toàn Drive</button>
      <button class="btn-mini" id="btnBannerOnlineSearch">🌐 Tìm trực tuyến</button>
      <button class="btn-mini" id="btnBannerCloseSearch">✕ Đóng</button>
    </div>
  `);
  $("btnBannerScanNow")?.addEventListener("click", async () => {
    const scanRes = await window.pywebview.api.cleaner_start_scan();
    if (scanRes && !scanRes.ok && scanRes.error) alert(scanRes.error);
  });
  $("btnBannerOnlineSearch")?.addEventListener("click", () => runExplorerSearch(q, { forceOnline: true }));
  $("btnBannerCloseSearch")?.addEventListener("click", () => clearExplorerSearch());
  renderExplorerItems();
}

window.jumpCrumb = (idx) => {
  expStack = expStack.slice(0, idx + 1);
  resetExplorerSearchState();
  loadExplorer(expStack[idx].id, "");
};

function normalizeLoadedItems(rawItems, applyPinnedFolderId = null) {
  const nowTs = Date.now();
  const loadedItems = (rawItems || []).map((it) => {
    const ren = expPendingRenames.get(it.id);
    if (ren && nowTs - ren.ts < 15000) return { ...it, name: ren.name };
    return it;
  });
  const pinnedMap = applyPinnedFolderId ? expPinnedNewFolders.get(applyPinnedFolderId) : null;
  if (pinnedMap && pinnedMap.size) {
    const seenIds = new Set(loadedItems.map((x) => x.id));
    for (const [fid, rec] of Array.from(pinnedMap.entries())) {
      if (seenIds.has(fid)) {
        pinnedMap.delete(fid);
      } else if (nowTs - rec.ts > 15000) {
        pinnedMap.delete(fid);
      } else {
        const ren = expPendingRenames.get(fid);
        const itemCopy = ren && nowTs - ren.ts < 15000 ? { ...rec.item, name: ren.name } : { ...rec.item };
        loadedItems.unshift(itemCopy);
      }
    }
  }
  return loadedItems;
}

function handleExplorerListPage(payload) {
  if (!payload || Number(payload.load_seq || 0) !== expLoadSeq) return;
  if (expSearchMode === "cache" || expSearchMode === "local") return;
  const pageIndex = Number(payload.page_index || 0);
  const fid = payload.folder_id || "root";
  const pageItems = normalizeLoadedItems(payload.items || [], pageIndex === 0 ? fid : null);
  expStreamActiveSeq = expLoadSeq;
  expStreamFolderId = fid;

  if (pageIndex === 0) {
    expItemsCache = pageItems;
    rebuildExpItemsById();
    isExpTrashView = fid === "__trash__";
    renderExplorerItems();
    return;
  }

  const listEl = $("explorerList");
  const isVirtualized = Boolean(window.PhotoDriveHooks?.isGalleryVirtualized?.());
  const anchor = isVirtualized ? window.PhotoDriveHooks.getFirstVisibleVirtualAnchor?.() : null;
  const prevTop = listEl ? listEl.scrollTop : 0;

  for (let i = 0; i < pageItems.length; i++) {
    const it = pageItems[i];
    if (!it || !it.id) continue;
    const prev = expItemsById.get(it.id);
    if (prev) {
      const merged = { ...prev, ...it };
      const idx = expItemsCache.findIndex((x) => x.id === it.id);
      if (idx >= 0) expItemsCache[idx] = merged;
      expItemsById.set(it.id, merged);
    } else {
      expItemsCache.push(it);
      expItemsById.set(it.id, it);
    }
  }

  const isDefaultSort = expSortBy === "name" && expSortDir === "asc";
  if (!isDefaultSort && !payload.done) {
    // Defer re-sorting during intermediate pages on non-default sorts so visible rows never jump
    const filteredNew = window.PhotoDriveHooks?.filterGalleryItems
      ? window.PhotoDriveHooks.filterGalleryItems(pageItems)
      : pageItems;
    const existingSortedIds = new Set(expSortedCache.map((x) => x.id));
    for (let i = 0; i < filteredNew.length; i++) {
      const it = filteredNew[i];
      if (it && it.id && !existingSortedIds.has(it.id)) {
        expSortedCache.push(it);
        existingSortedIds.add(it.id);
      }
    }
    if (isVirtualized) {
      renderExplorerItems({ keepSortedOrder: true, preserveScroll: true });
    } else {
      updateExplorerQuotaText();
    }
    return;
  }

  if (isVirtualized) {
    renderExplorerItems(anchor ? { anchorId: anchor.anchorId, anchorOffset: anchor.anchorOffset } : { preserveScroll: true });
  } else {
    const prevRendered = Math.max(EXP_BATCH_SIZE, expRenderedCount);
    renderExplorerItems({ preserveScroll: true });
    while (expRenderedCount < prevRendered && expRenderedCount < expSortedCache.length) {
      appendExplorerBatch();
    }
    if (listEl) listEl.scrollTop = prevTop;
  }
}

async function loadExplorer(folderId, search, opts = {}) {
  const mySeq = ++expLoadSeq;
  const reqEmail = lastAuthEmail;
  const reqEpoch = authEpoch;
  const listEl = $("explorerList");
  expStreamActiveSeq = 0;
  expStreamFolderId = "";
  if (!opts.silent) {
    expSelectedIds.clear();
    expSelectionAnchorId = null;
    expSelectionFocusId = null;
    renderBreadcrumbs();
    window.PhotoDriveHooks?.clearDetachedTileImages?.(listEl);
    listEl?.classList.remove("pd-virtualized");
    if (listEl) listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Đang tải danh sách Google Drive...</div>`;
  }
  const res = await window.pywebview.api.explorer_list(folderId, search || "", normalizeAcctEmail(reqEmail), mySeq, true);
  if (mySeq !== expLoadSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
  if (res && res.cancelled) return;
  if (!res || !res.ok) {
    if (opts.silent) return;
    if (opts.fallbackToRoot && folderId !== "root" && !search) {
      expStack = [{ id: "root", name: treeRootName || "My Drive" }];
      persistExplorerLocation();
      return loadExplorer("root", "", { fallbackToRoot: false });
    }
    $("explorerList").innerHTML = `<div class="empty-state" style="grid-column:1/-1;">${escapeHtml(res?.error || "Không thể tải danh sách.")}</div>`;
    return;
  }
  const data = res.data;
  if (data.folder_id !== expStack[expStack.length - 1].id) {
    expStack[expStack.length - 1] = { id: data.folder_id, name: data.folder_name };
    renderBreadcrumbs();
  }
  const alreadyStreamed = Boolean(res.streamed && expStreamActiveSeq === mySeq);
  if (!alreadyStreamed) {
    expItemsCache = normalizeLoadedItems(data.items || [], !search ? data.folder_id : null);
    rebuildExpItemsById();
  }
  isExpTrashView = Boolean(data.is_trash);
  if (!search) {
    persistExplorerLocation();
    if (!isExpTrashView) {
      treeChildrenMap[data.folder_id] = sortTreeChildren(
        expItemsCache
          .filter((x) => x.is_folder)
          .map((x) => ({ id: x.id, name: x.name }))
      );
      renderTree();
    }
  }
  if (opts.selectId && expItemsById.has(opts.selectId)) {
    expSelectedIds = new Set([opts.selectId]);
    expSelectionAnchorId = opts.selectId;
    expSelectionFocusId = opts.selectId;
  }
  if (!alreadyStreamed) {
    renderExplorerItems();
  }
  if (opts.selectId) {
    if (listEl?.classList.contains("pd-virtualized") && window.PhotoDriveHooks?.isGalleryVirtualized?.()) {
      const idx = expSortedCache.findIndex((x) => x.id === opts.selectId);
      if (idx >= 0) window.PhotoDriveHooks.scrollVirtualGalleryToIndex?.(idx);
      syncExplorerSelectionClasses();
    } else {
      const row = document.querySelector(`#explorerList .exp-item[data-id="${CSS.escape(opts.selectId)}"]`);
      if (row) row.scrollIntoView({ block: "nearest" });
      syncExplorerSelectionClasses();
    }
  }
}

window.openExpFolder = (id, name) => {
  expStack.push({ id, name });
  $("expSearchInput").value = "";
  $("expSearchClearBtn")?.classList.add("hidden");
  expSearchMode = "";
  expFolderItemsBackup = null;
  hideExpSearchBanner();
  loadExplorer(id, "");
  renderTree();
};

window.shareExpItem = async (id, name) => {
  const res = await window.pywebview.api.explorer_share(id);
  if (res && res.ok) {
    markItemSharedInUi(id);
    appendLog({
      ts: new Date().toTimeString().slice(0, 8),
      level: "success",
      message: `Đã copy link share '${name}': ${res.link}`,
    });
    alert(`Đã tạo & copy link share:\n${res.link}`);
  } else {
    alert(res?.error || "Không thể lấy link share.");
  }
};

window.downloadExpItem = async (id) => {
  const res = await window.pywebview.api.explorer_download_item(id);
  if (res && !res.ok && res.error) {
    alert(res.error);
    return;
  }
  document.querySelector('.mode-tab[data-tab="download"]').click();
};

window.downloadSelectedExpItems = async (fallbackItem) => {
  const ids = expSelectedIds.size > 0 ? Array.from(expSelectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  const api = window.pywebview.api;
  const res = typeof api.explorer_download_items === "function"
    ? await api.explorer_download_items(ids)
    : await api.explorer_download_item(ids.join("\n"));
  if (res && !res.ok && res.error) {
    alert(res.error);
    return;
  }
  document.querySelector('.mode-tab[data-tab="download"]').click();
};

window.renameExpItem = async (id, oldName) => {
  const reqEpoch = authEpoch;
  const reqEmail = normalizeAcctEmail(lastAuthEmail);
  const existing = getItemById(id);
  const isFolder = existing ? Boolean(existing.is_folder) : true;
  const next = await openExpNameModal({
    title: "Đổi tên",
    label: "Nhập tên mới:",
    initialValue: oldName,
    selectStem: !isFolder,
    confirmLabel: "Lưu tên mới",
  });
  if (!next || next === oldName || reqEpoch !== authEpoch) return;
  const res = await window.pywebview.api.explorer_rename(id, next, reqEmail);
  if (reqEpoch !== authEpoch) return;
  if (res && res.ok) {
    expPendingRenames.set(id, { name: next, ts: Date.now() });
    expItemsCache = expItemsCache.map((it) => {
      if (it.id === id) {
        const updated = { ...it, name: next };
        expItemsById.set(id, updated);
        return updated;
      }
      return it;
    });
    for (const parentId of Object.keys(treeChildrenMap)) {
      const list = treeChildrenMap[parentId];
      if (Array.isArray(list) && list.some((c) => c.id === id)) {
        treeChildrenMap[parentId] = sortTreeChildren(list.map((c) => (c.id === id ? { ...c, name: next } : c)));
      }
    }
    expStack = expStack.map((c) => (c.id === id ? { ...c, name: next } : c));
    renderBreadcrumbs();
    renderTree();
    renderExplorerItems();
    const cur = expStack[expStack.length - 1];
    loadExplorer(cur.id, $("expSearchInput")?.value.trim() || "", { selectId: id, silent: true });
  } else {
    alert(res?.error || "Không thể đổi tên.");
  }
};

window.trashExpItem = async (id, name) => {
  if (!confirm(`Chuyển '${name}' vào thùng rác Drive?`)) return;
  const res = await window.pywebview.api.explorer_trash(id);
  if (!res || !res.ok) alert(res?.error || "Không thể xoá.");
};

$("expHomeBtn").addEventListener("click", () => {
  expStack = [{ id: "root", name: treeRootName || "My Drive" }];
  resetExplorerSearchState();
  loadExplorer("root", "");
  renderTree();
});

$("expUpBtn").addEventListener("click", () => {
  if (expStack.length > 1) {
    expStack.pop();
    resetExplorerSearchState();
    loadExplorer(expStack[expStack.length - 1].id, "");
    renderTree();
  }
});

$("expRefreshBtn").addEventListener("click", () => {
  refreshExplorerAll();
});

$("expSearchInput").addEventListener("input", (e) => {
  const val = e.target.value;
  $("expSearchClearBtn")?.classList.toggle("hidden", !val.length);
  const trimmed = val.trim();
  clearTimeout(expSearchTimer);
  if (!trimmed) {
    clearExplorerSearch();
    return;
  }
  if (trimmed.includes("drive.google.com")) return;
  expSearchTimer = setTimeout(() => {
    runExplorerSearch(trimmed, { forceOnline: false });
  }, 160);
});

$("expSearchInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    clearTimeout(expSearchTimer);
    const val = e.target.value.trim();
    if (!val) {
      clearExplorerSearch();
      return;
    }
    runExplorerSearch(val, { forceOnline: expSearchMode === "local" });
  } else if (e.key === "Escape") {
    e.preventDefault();
    clearExplorerSearch();
  }
});

$("expSearchClearBtn")?.addEventListener("click", () => {
  clearExplorerSearch();
  $("expSearchInput").focus();
});

$("expSearchBtn")?.addEventListener("click", () => {
  clearTimeout(expSearchTimer);
  const val = $("expSearchInput").value.trim();
  if (val) runExplorerSearch(val, { forceOnline: false });
  else $("expSearchInput").focus();
});

$("expMkdirBtn").addEventListener("click", async () => {
  const reqEpoch = authEpoch;
  const reqEmail = normalizeAcctEmail(lastAuthEmail);
  const cur = expStack[expStack.length - 1];
  const name = await openExpNameModal({
    title: "Tạo thư mục mới",
    label: "Nhập tên thư mục mới:",
    initialValue: "",
    selectStem: false,
    confirmLabel: "+ Tạo thư mục",
  });
  if (!name || reqEpoch !== authEpoch || !cur) return;
  const res = await window.pywebview.api.explorer_mkdir(cur.id, name, reqEmail);
  if (reqEpoch !== authEpoch) return;
  if (res && res.ok) {
    const f = res.folder || {};
    const newFolderItem = {
      id: f.id,
      name: f.name || name,
      mimeType: f.mimeType || "application/vnd.google-apps.folder",
      is_folder: true,
      size: 0,
      modifiedTime: f.modifiedTime || "",
      webViewLink: f.webViewLink || "",
      shared: false,
      thumbnailLink: "",
      hasThumbnail: false,
    };
    if (newFolderItem.id) {
      if (!expPinnedNewFolders.has(cur.id)) expPinnedNewFolders.set(cur.id, new Map());
      expPinnedNewFolders.get(cur.id).set(newFolderItem.id, { item: newFolderItem, ts: Date.now() });
      // Clear local/search filter if active so user immediately sees newly created folder in cur
      if ($("expSearchInput")?.value.trim() || expSearchMode) {
        resetExplorerSearchState();
      }
      if (!expItemsById.has(newFolderItem.id)) {
        expItemsCache = [newFolderItem, ...expItemsCache];
        expItemsById.set(newFolderItem.id, newFolderItem);
      }
      const prevTreeKids = Array.isArray(treeChildrenMap[cur.id]) ? treeChildrenMap[cur.id] : [];
      if (!prevTreeKids.some((x) => x.id === newFolderItem.id)) {
        treeChildrenMap[cur.id] = sortTreeChildren([...prevTreeKids, { id: newFolderItem.id, name: newFolderItem.name }]);
      }
      treeExpanded.add(cur.id);
      expSelectedIds = new Set([newFolderItem.id]);
      expSelectionAnchorId = newFolderItem.id;
      expSelectionFocusId = newFolderItem.id;
      renderTree();
      renderExplorerItems();
      const row = document.querySelector(`#explorerList .exp-item[data-id="${CSS.escape(newFolderItem.id)}"]`);
      if (row) row.scrollIntoView({ block: "nearest" });
      refreshExplorerTreeInBackground();
      loadExplorer(cur.id, "", { selectId: newFolderItem.id, silent: true });
    } else {
      refreshExplorerAll();
    }
  } else {
    alert(res?.error || "Không thể tạo thư mục.");
  }
});

$("expShareCurrentBtn").addEventListener("click", async () => {
  const cur = expStack[expStack.length - 1];
  await window.shareExpItem(cur.id, cur.name);
});

$("expUploadFilesBtn").addEventListener("click", async () => {
  const cur = expStack[expStack.length - 1];
  const autoShare = window.PhotoDriveGallery?.getAutoCopyShareNext?.() ?? (currentSettings.auto_copy_share_link !== false);
  const res = await window.pywebview.api.upload_pick_files(cur.id, cur.name, "", autoShare);
  if (res && !res.ok && res.error) alert(res.error);
});

$("expUploadFolderBtn").addEventListener("click", async () => {
  const cur = expStack[expStack.length - 1];
  const autoShare = window.PhotoDriveGallery?.getAutoCopyShareNext?.() ?? (currentSettings.auto_copy_share_link !== false);
  const res = await window.pywebview.api.upload_pick_folder(cur.id, cur.name, "", autoShare);
  if (res && !res.ok && res.error) alert(res.error);
});

// PhotoDrive: upstream auto-updater focus/visibility checks and #checkUpdateBtn are disabled.

$("clearUploadDoneBtn").addEventListener("click", async () => {
  await window.pywebview.api.upload_clear_completed();
});

// Resizable Upload Queue Panel + Full Expand Toggle
let isUploadExpanded = false;
$("toggleExpandUploadBtn").addEventListener("click", () => {
  isUploadExpanded = !isUploadExpanded;
  $("uploadQueueCard").classList.toggle("expanded", isUploadExpanded);
  $("explorerCard").classList.toggle("hidden", isUploadExpanded);
  $("uploadPanelResizer").classList.toggle("hidden", isUploadExpanded);
  $("toggleExpandUploadBtn").textContent = isUploadExpanded ? "⤡ Thu gọn" : "⤢ Mở rộng";
});

(() => {
  const resizer = $("uploadPanelResizer");
  const uploadCard = $("uploadQueueCard");
  let dragging = false;
  let startY = 0;
  let startH = 210;

  resizer.addEventListener("mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    startY = e.clientY;
    startH = uploadCard.getBoundingClientRect().height;
    resizer.classList.add("dragging");
    document.body.style.cursor = "ns-resize";
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const delta = startY - e.clientY; // drag up = taller upload queue
    const maxH = Math.max(240, window.innerHeight - 280);
    const nextH = Math.max(110, Math.min(maxH, Math.round(startH + delta)));
    uploadCard.style.height = `${nextH}px`;
  });

  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove("dragging");
    document.body.style.cursor = "";
    const finalH = Math.round(uploadCard.getBoundingClientRect().height);
    persistUiState({ upload_panel_height: finalH });
  });
})();

window.pauseUpload = async (id) => window.pywebview.api.upload_pause(id);
window.resumeUpload = async (id) => window.pywebview.api.upload_resume(id);
window.prioritizeUpload = async (id, preempt = false) => window.pywebview.api.upload_prioritize(id, Boolean(preempt));
window.cancelUpload = async (id) => window.pywebview.api.upload_cancel(id);
window.removeUpload = async (id) => {
  expandedUploadJobIds.delete(id);
  delete uploadJobDrawerState[id];
  return window.pywebview.api.upload_remove(id);
};

function formatUploadJobMeta(job, activeSpeedBps = 0) {
  const isPaused = job.status === "paused";
  if (job.status === "queued") {
    if (job.total_files > 0) {
      const sz = job.total_bytes ? ` · ${formatBytes(job.total_bytes)}` : "";
      const qEta =
        activeSpeedBps > 0 && job.total_bytes > 0
          ? ` · Ước tính ~${formatDuration(job.total_bytes / activeSpeedBps)}`
          : "";
      return {
        text: `Đang xếp hàng · ${job.total_files.toLocaleString("vi-VN")} file${sz}${qEta}`,
        cls: "job-meta",
      };
    }
    return { text: "Đang xếp hàng tải lên...", cls: "job-meta" };
  }
  if (job.status === "preparing") return { text: "Đang tạo cấu trúc thư mục trên Drive...", cls: "job-meta" };
  if (job.status === "uploading" || isPaused) {
    const spd = formatSpeed(job.speed_bps);
    const etaPart = !isPaused ? formatEtaLabel(resolveJobEtaSec(job, job.uploaded_bytes)) : "";
    const elapsedPart = job.elapsed_sec > 0 ? `Đã chạy ${formatDuration(job.elapsed_sec)}` : "";
    return {
      text: `${isPaused ? "Tạm dừng · " : ""}${job.percent}% · ${job.completed_files}/${job.total_files} file · ${formatBytes(job.uploaded_bytes)} / ${formatBytes(job.total_bytes)}${spd ? ` · ${spd}` : ""}${etaPart ? ` · ${etaPart}` : ""}${elapsedPart ? ` · ${elapsedPart}` : ""}`,
      cls: "job-meta",
    };
  }
  if (job.status === "done") {
    const sz = job.total_bytes ? ` · ${formatBytes(job.total_bytes)}` : "";
    return {
      text: `Đã tải lên ${job.completed_files + job.skipped_files}/${job.total_files} file → ${job.target_folder_name}${sz} · ${formatDuration(job.elapsed_sec)}`,
      cls: "job-meta done-text",
    };
  }
  if (job.status === "cancelled") return { text: "Đã huỷ tức thì", cls: "job-meta" };
  return { text: job.error_message || "Lỗi tải lên", cls: "job-meta error-text" };
}

function renderUploadJobDrawerContents(jobId) {
  renderTransferDrawerContents(`up-drawer-${jobId}`, uploadJobDrawerState, jobId, UP_DRAWER_OPTS);
}

async function refreshUploadJobDrawer(jobId, force = false) {
  if (!expandedUploadJobIds.has(jobId)) return;
  if (!uploadJobDrawerState[jobId]) {
    uploadJobDrawerState[jobId] = { filter: "all", query: "", limit: 150, data: null, lastFetchAt: 0 };
  }
  const st = uploadJobDrawerState[jobId];
  const now = Date.now();
  if (!force && now - st.lastFetchAt < 900) return;
  st.lastFetchAt = now;

  const drawer = document.getElementById(`up-drawer-${jobId}`);
  if (drawer && !st.data) {
    drawer.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:4px 2px;">Đang tải danh sách file...</div>`;
  }
  try {
    const res = await window.pywebview.api.upload_get_job_files(jobId);
    if (res && res.ok && expandedUploadJobIds.has(jobId)) {
      st.data = res;
      renderUploadJobDrawerContents(jobId);
    }
  } catch (_) {}
}

window.toggleUploadJobExpand = (jobId) => {
  const card = document.querySelector(`.job-item[data-upload-job-id="${CSS.escape(jobId)}"]`);
  const drawer = document.getElementById(`up-drawer-${jobId}`);
  if (expandedUploadJobIds.has(jobId)) {
    expandedUploadJobIds.delete(jobId);
    if (card) card.classList.remove("expanded");
    if (drawer) drawer.classList.add("hidden");
  } else {
    expandedUploadJobIds.add(jobId);
    if (card) card.classList.add("expanded");
    if (drawer) drawer.classList.remove("hidden");
    refreshUploadJobDrawer(jobId, true);
    setTimeout(() => drawer?.scrollIntoView({ block: "nearest", behavior: "smooth" }), 40);
  }
};

window.loadMoreUploadJobFiles = (jobId) => {
  if (!uploadJobDrawerState[jobId]) return;
  uploadJobDrawerState[jobId].limit = (uploadJobDrawerState[jobId].limit || 150) + 200;
  renderUploadJobDrawerContents(jobId);
};

window.openUploadSource = async (jobId) => {
  const paths = latestUploadJobsMap[jobId]?.local_paths || [];
  if (paths.length && paths[0]) {
    await window.pywebview.api.open_folder(paths[0]);
  }
};

function openDriveFolderInExplorer(targetId, targetName, accountEmail = "") {
  const fid = targetId || "root";
  const fname = targetName || (fid === "root" ? treeRootName || "My Drive" : fid);
  const reqAcct = normalizeAcctEmail(accountEmail);
  const activeAcct = normalizeAcctEmail(lastAuthEmail);
  const shouldUseDual = expLayoutMode === "dual" || Boolean(reqAcct && reqAcct !== activeAcct);
  const stack =
    fid === "root"
      ? [{ id: "root", name: "My Drive" }]
      : [{ id: "root", name: "My Drive" }, { id: fid, name: fname }];

  if (shouldUseDual) {
    const destEmail = accountEmail || lastAuthEmail || "";
    const normDest = normalizeAcctEmail(destEmail);
    const available = typeof getAvailableDualAccounts === "function" ? getAvailableDualAccounts() : [];
    if (normDest && !available.some((a) => normalizeAcctEmail(a?.email) === normDest)) {
      window.PhotoDriveHooks?.showToast?.(`Tài khoản ${destEmail} không còn được kết nối.`, "warn");
      return;
    }
    const pane =
      normalizeAcctEmail(dualState.left.email) === normDest
        ? "left"
        : normalizeAcctEmail(dualState.right.email) === normDest
          ? "right"
          : activeDualPane || "left";
    dualLoadSeq[pane] = (dualLoadSeq[pane] || 0) + 1;
    dualState[pane].email = destEmail;
    dualState[pane].stack = stack;
    dualState[pane].items = [];
    dualState[pane].selectedIds.clear();
    dualState[pane].anchorId = null;
    dualState[pane].query = "";
    dualState[pane].loaded = false;
    if ($(DUAL_DOM[pane].search)) $(DUAL_DOM[pane].search).value = "";
    lastOsDropTargetKey = "";
    if (expLayoutMode !== "dual") applyExplorerLayout("dual", true);
    syncDualAccountSelects();
    setActiveDualPane(pane);
    switchTab("explorer", true);
    return;
  }

  resetExplorerSearchState();
  expStack =
    fid === "root"
      ? [{ id: "root", name: treeRootName || "My Drive" }]
      : [{ id: "root", name: treeRootName || "My Drive" }, { id: fid, name: fname }];
  if (fid !== "root") treeExpanded.add(fid);
  persistExplorerLocation();
  const wasTreeLoaded = expTreeLoaded;
  switchTab("explorer", true);
  if (wasTreeLoaded) {
    loadExplorer(fid, "");
  }
}

window.openUploadDriveFolder = (jobId) => {
  const job = latestUploadJobsMap[jobId];
  if (!job) return;
  if (typeof isUploadExpanded !== "undefined" && isUploadExpanded) {
    isUploadExpanded = false;
    $("uploadQueueCard").classList.remove("expanded");
    $("explorerCard").classList.remove("hidden");
    $("uploadPanelResizer").classList.remove("hidden");
    $("toggleExpandUploadBtn").textContent = "⤢ Mở rộng";
  }
  openDriveFolderInExplorer(job.target_folder_id || "root", job.target_folder_name || "My Drive", job.account_email || "");
};

function renderUploadJobs(jobs) {
  const list = $("uploadJobList");
  const empty = $("uploadEmptyState");
  latestUploadJobsMap = {};
  jobs.forEach((j) => {
    latestUploadJobsMap[j.job_id] = j;
  });

  const doneCount = jobs.filter((j) => j.status === "done").length;
  const activeJob = jobs.find((j) => j.status === "uploading");
  let activeSpeedBps = 0;
  let activeEtaSec = 0;
  if (activeJob) {
    activeEtaSec = resolveJobEtaSec(activeJob, activeJob.uploaded_bytes);
    const activeRem = Math.max(0, (activeJob.total_bytes || 0) - (activeJob.uploaded_bytes || 0));
    activeSpeedBps =
      activeEtaSec > 0 && activeRem > 0 ? activeRem / activeEtaSec : activeJob.speed_bps || 0;
  }
  const queuedJobs = jobs.filter((j) => j.status === "queued");
  const runningCount = jobs.filter((j) => ["uploading", "preparing"].includes(j.status)).length;
  const headerParts = [];
  if (runningCount > 0) headerParts.push(`${runningCount} đang tải`);
  if (queuedJobs.length > 0) headerParts.push(`${queuedJobs.length} chờ`);
  headerParts.push(`${doneCount} xong`);
  if (activeEtaSec > 0) {
    const queuedBytes = queuedJobs.reduce((acc, j) => acc + (j.total_bytes || 0), 0);
    if (queuedBytes > 0 && activeSpeedBps > 0) {
      const totalEtaSec = activeEtaSec + queuedBytes / activeSpeedBps;
      const clock = formatFinishClock(totalEtaSec);
      headerParts.push(
        `Tổng còn ~${formatDuration(totalEtaSec)}${clock ? ` (${clock})` : ""}`
      );
    } else {
      headerParts.push(formatEtaLabel(activeEtaSec, false));
    }
  }
  $("uploadDoneCountText").textContent = `· ${headerParts.join(" · ")}`;

  if (!jobs.length) {
    lastUploadJobsSig = "";
    list.innerHTML = "";
    list.appendChild(empty);
    empty.classList.remove("hidden");
    return;
  }

  const sig = jobs
    .map((j) => `${j.job_id}:${j.status}:${j.failed_files || 0}:${j.title || ""}`)
    .join("|");
  if (sig === lastUploadJobsSig) {
    jobs.forEach((job) => {
      const card = list.querySelector(`.job-item[data-upload-job-id="${CSS.escape(job.job_id)}"]`);
      if (!card) return;
      const meta = formatUploadJobMeta(job, activeSpeedBps);
      const metaEl = card.querySelector(".job-meta");
      if (metaEl) {
        metaEl.textContent = meta.text;
        metaEl.className = meta.cls;
        metaEl.title = meta.text;
      }
      const fillEl = card.querySelector(".progress-fill");
      if (fillEl) fillEl.style.width = `${job.percent}%`;
      if (expandedUploadJobIds.has(job.job_id)) {
        refreshUploadJobDrawer(job.job_id, false);
      }
    });
    return;
  }
  lastUploadJobsSig = sig;

  list.innerHTML = jobs
    .map((job) => {
      const isRunning = ["queued", "preparing", "uploading"].includes(job.status);
      const isPaused = job.status === "paused";
      const isExp = expandedUploadJobIds.has(job.job_id);
      let iconClass = "active";
      let iconChar = "↑";
      if (job.status === "done") {
        iconClass = "done";
        iconChar = "✓";
      } else if (job.status === "cancelled" || isPaused) {
        iconClass = "cancelled";
        iconChar = isPaused ? "❚❚" : "!";
      } else if (job.status === "error") {
        iconClass = "error";
        iconChar = "✕";
      }

      const meta = formatUploadJobMeta(job, activeSpeedBps);
      const bar =
        isRunning || isPaused
          ? `<div class="progress-track"><div class="progress-fill" style="width:${job.percent}%"></div></div>`
          : "";

      const jidEsc = escapeHtml(job.job_id);
      const openDriveBtn = `<button class="btn-drive-open" title="Mở thư mục đích '${escapeHtml(job.target_folder_name || "My Drive")}' ngay trong Explorer" data-action="open-drive" data-job-id="${jidEsc}">☁ Mở trên Drive</button>`;
      const openSrcBtn =
        Array.isArray(job.local_paths) && job.local_paths.length
          ? `<button class="icon-action-btn" title="Mở thư mục nguồn trên ổ đĩa máy tính" data-action="open-source" data-job-id="${jidEsc}">📁</button>`
          : "";

      const hasOtherActiveUp = jobs.some(
        (j) => ["preparing", "uploading"].includes(j.status) && j.job_id !== job.job_id
      );
      const canPrioritizeUp = job.status === "queued" || isPaused;
      const prioBtnsUp = canPrioritizeUp
        ? `<button class="btn-prioritize" title="Đưa lên đầu hàng đợi tải lên" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="0">⬆ Lên đầu</button>` +
          (hasOtherActiveUp
            ? `<button class="btn-prioritize" title="Tạm dừng mục đang tải lên và chạy ngay mục này" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="1">⚡ Chạy ngay</button>`
            : "")
        : "";

      let actions = "";
      if (isRunning) {
        actions = `
          ${prioBtnsUp}
          ${openDriveBtn}
          ${openSrcBtn}
          <button class="btn-pause" data-action="pause" data-job-id="${jidEsc}">⏸ Tạm dừng</button>
          <button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ tức thì</button>
        `;
      } else if (isPaused) {
        actions = `
          ${prioBtnsUp}
          ${openDriveBtn}
          ${openSrcBtn}
          <button class="btn-resume" data-action="resume" data-job-id="${jidEsc}">▶ Tiếp tục</button>
          <button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ</button>
        `;
      } else {
        const retryLabel = job.failed_files > 0 ? "↻ Tải lại lỗi" : "↻ Thử lại";
        const retryBtn =
          job.can_retry_failed || job.status === "error"
            ? `<button class="btn-resume" data-action="resume" data-job-id="${jidEsc}">${retryLabel}</button>`
            : "";
        actions = `
          ${retryBtn}
          ${openDriveBtn}
          ${openSrcBtn}
          <button class="icon-action-btn" title="Xoá khỏi danh sách" data-action="remove" data-job-id="${jidEsc}">×</button>
        `;
      }

      const destChip = job.target_folder_name
        ? `<span class="job-dest-chip" title="Bấm để mở thư mục '${escapeHtml(job.target_folder_name)}' trên Drive" data-action="open-drive" data-job-id="${jidEsc}">☁ ${escapeHtml(job.target_folder_name)}</span>`
        : "";

      return `
        <div class="job-item ${isExp ? "expanded" : ""}" data-upload-job-id="${jidEsc}">
          <div class="job-item-head" data-action="toggle" data-job-id="${jidEsc}" title="Bấm để xem danh sách file và tiến trình tải lên">
            <span class="job-chevron">▶</span>
            <div class="job-status-icon ${iconClass}">${iconChar}</div>
            <div class="job-info">
              <div class="job-title-row">
                <div class="job-title">${escapeHtml(job.title)}</div>
                ${destChip}
              </div>
              <div class="${meta.cls}" title="${escapeHtml(meta.text)}">${escapeHtml(meta.text)}</div>
              ${bar}
            </div>
            <div class="job-actions">${actions}</div>
          </div>
          <div class="job-files-drawer ${isExp ? "" : "hidden"}" id="up-drawer-${jidEsc}"></div>
        </div>
      `;
    })
    .join("");

  jobs.forEach((job) => {
    if (expandedUploadJobIds.has(job.job_id)) {
      refreshUploadJobDrawer(job.job_id, true);
    }
  });
}

bindJobListActions($("uploadJobList"), {
  toggle: (id) => window.toggleUploadJobExpand(id),
  "open-drive": (id) => window.openUploadDriveFolder(id),
  "open-source": (id) => window.openUploadSource(id),
  prioritize: (id, el) => window.prioritizeUpload(id, el.dataset.preempt === "1"),
  pause: (id) => window.pauseUpload(id),
  cancel: (id) => window.cancelUpload(id),
  resume: (id) => window.resumeUpload(id),
  remove: (id) => window.removeUpload(id),
  "load-more": (id) => window.loadMoreUploadJobFiles(id),
});

// --- Upload Conflict Prompt Modal ---
let pendingUploadConflict = null;

function openUploadConflictModal(data) {
  if (!data || !Array.isArray(data.paths) || !data.paths.length) return;
  pendingUploadConflict = data;
  const totalFiles = data.total_files || data.conflict_count || 0;
  const cCount = data.conflict_count || (data.conflicts || []).length;
  const folderName = data.target_folder_name || "Google Drive";
  const matchedDirs = Array.isArray(data.matched_folders) && data.matched_folders.length
    ? ` (gộp vào thư mục có sẵn: ${data.matched_folders.join(", ")})`
    : "";
  $("upConflictSummary").textContent =
    `Thư mục "${folderName}" đã có ${cCount.toLocaleString("vi-VN")} file trùng tên${matchedDirs} (trên tổng ${totalFiles.toLocaleString("vi-VN")} file tải lên). Bạn muốn xử lý thế nào?`;

  const listEl = $("upConflictList");
  const rows = (data.conflicts || []).map((c) => {
    let badgeHtml = `<span class="up-conflict-badge diff">Khác dung lượng</span>`;
    if (c.same_md5 === true) {
      badgeHtml = `<span class="up-conflict-badge same">Giống hệt MD5</span>`;
    } else if (c.same_md5 === false) {
      badgeHtml = `<span class="up-conflict-badge diff">Khác nội dung</span>`;
    } else if (c.same_size) {
      badgeHtml = `<span class="up-conflict-badge same">Cùng kích thước</span>`;
    }
    const szText = `Máy: ${formatBytes(c.local_size || 0)} ↔ Drive: ${formatBytes(c.remote_size || 0)}`;
    return `
      <div class="up-conflict-row" title="${escapeHtml(c.rel || c.name)}">
        <div class="up-conflict-name">${escapeHtml(c.rel || c.name)}</div>
        <div class="up-conflict-meta">
          <span>${szText}</span>
          ${badgeHtml}
        </div>
      </div>
    `;
  });
  if (cCount > (data.conflicts || []).length) {
    rows.push(
      `<div class="up-conflict-row" style="justify-content:center;color:var(--text-muted);">...và ${(cCount - data.conflicts.length).toLocaleString("vi-VN")} file trùng khác</div>`
    );
  }
  listEl.innerHTML = rows.join("");
  $("upConflictRememberCheck").checked = false;
  $("uploadConflictModal").classList.remove("hidden");
}

function closeUploadConflictModal() {
  pendingUploadConflict = null;
  $("uploadConflictModal").classList.add("hidden");
}

async function resolveUploadConflictChoice(choice) {
  const data = pendingUploadConflict;
  if (!data) return;
  const remember = $("upConflictRememberCheck").checked;
  closeUploadConflictModal();
  if (remember) {
    currentSettings.upload_conflict_mode = choice;
    if ($("uploadConflictSelect")) $("uploadConflictSelect").value = choice;
  }
  const autoShare =
    data.auto_copy_share_link !== undefined
      ? Boolean(data.auto_copy_share_link)
      : window.PhotoDriveGallery?.getAutoCopyShareNext?.() ?? (currentSettings.auto_copy_share_link !== false);
  await window.pywebview.api.upload_confirm_conflict(
    data.paths,
    data.target_folder_id || "root",
    data.target_folder_name || "My Drive",
    choice,
    remember,
    data.account_email || "",
    autoShare
  );
}

$("closeUpConflictBtn").addEventListener("click", closeUploadConflictModal);
$("upConflictCancelBtn").addEventListener("click", closeUploadConflictModal);
$("upConflictOverwriteBtn").addEventListener("click", () => resolveUploadConflictChoice("overwrite"));
$("upConflictSkipBtn").addEventListener("click", () => resolveUploadConflictChoice("skip_all"));
$("upConflictKeepBtn").addEventListener("click", () => resolveUploadConflictChoice("keep_both"));

// --- Storage Cleaner & Duplicate Analyzer ---
let cleanerResult = null;
let cleanerView = "duplicates"; // "duplicates" | "files" | "folders"
let cleanerSelectedIds = new Set();
let cleanerRenderedDupCount = 0;
const CLEANER_DUP_BATCH = 40;

async function loadCleanerCachedIfAny() {
  if (cleanerResult) return;
  const mySeq = ++cleanerLoadSeq;
  const reqEmail = lastAuthEmail;
  const reqEpoch = authEpoch;
  const res = await window.pywebview.api.cleaner_get_cached();
  if (mySeq !== cleanerLoadSeq || reqEpoch !== authEpoch || reqEmail !== lastAuthEmail) return;
  if (res && res.ok && res.result) {
    cleanerResult = res.result;
    const s = cleanerResult.summary || {};
    $("cleanerScanBtn").textContent = res.has_delta ? "⚡ Cập nhật nhanh" : "🔍 Quét lại dung lượng";
    $("cleanerFullScanBtn")?.classList.remove("hidden");
    $("cleanerStatusText").textContent = `📦 Đã nạp bản quét lưu tạm (${cleanerResult.scanned_at || ""}) — ${(s.total_files || 0).toLocaleString("vi-VN")} file · ${(s.duplicate_groups_count || 0).toLocaleString("vi-VN")} nhóm trùng (${formatBytes(s.reclaimable_bytes || 0)} có thể giải phóng).`;
    renderCleanerResult();
  } else if (res && res.ok && res.scanning) {
    $("cleanerScanBtn").disabled = true;
    $("cleanerScanBtn").textContent = "Đang quét...";
    $("cleanerFullScanBtn")?.classList.add("hidden");
    $("cleanerCancelBtn").classList.remove("hidden");
    $("cleanerStatusText").textContent = "⏳ Đang tự động quét cấu trúc Google Drive để tạo chỉ mục ban đầu...";
  }
}

function getCleanerSelectedBytes() {
  if (!cleanerResult || !cleanerSelectedIds.size) return 0;
  let total = 0;
  const counted = new Set();
  const addItems = (arr) => {
    for (const it of arr || []) {
      if (it && cleanerSelectedIds.has(it.id) && !counted.has(it.id)) {
        counted.add(it.id);
        total += Number(it.size || 0);
      }
    }
  };
  for (const g of cleanerResult.duplicate_groups || []) addItems(g.items);
  addItems(cleanerResult.top_files);
  return total;
}

function updateCleanerSelectionButton() {
  const btn = $("cleanerTrashSelBtn");
  const count = cleanerSelectedIds.size;
  const bytes = getCleanerSelectedBytes();
  btn.textContent =
    count > 0
      ? `🗑 Chuyển vào Thùng rác (${count.toLocaleString("vi-VN")} · ${formatBytes(bytes)})`
      : "🗑 Chuyển vào Thùng rác (0)";
  btn.disabled = count === 0;
}

function renderDuplicateGroupHtml(g) {
  return `
    <div class="dup-group">
      <div class="dup-group-head">
        <span><strong>${escapeHtml(g.items[0]?.name || "")}</strong> · ${g.count} bản giống hệt nhau (${formatBytes(g.size)}/file)</span>
        <span class="dup-badge">Có thể giải phóng ${formatBytes(g.reclaimable_bytes)}</span>
      </div>
      ${g.items
        .map((it) => {
          const isKeep = it.id === g.keep_id;
          const checked = cleanerSelectedIds.has(it.id) ? "checked" : "";
          return `
            <label class="cleaner-row" style="cursor:pointer;">
              <input type="checkbox" class="cleaner-chk" data-id="${escapeHtml(it.id)}" ${checked} />
              <div class="cleaner-row-main">
                <div class="cleaner-row-name">${escapeHtml(it.name)}</div>
                <div class="cleaner-row-path">${escapeHtml(it.folder_path)} · ${escapeHtml(it.modified_time || "")}</div>
              </div>
              ${isKeep ? `<span class="keep-badge">Nên giữ (bản gốc)</span>` : ""}
              <span class="cleaner-row-size">${formatBytes(it.size)}</span>
              <button class="btn-mini pd-cleaner-link-btn" type="button" data-cleaner-link="${escapeHtml(it.web_link || "")}">Mở</button>
            </label>`;
        })
        .join("")}
    </div>`;
}

function appendDuplicateGroupBatch() {
  const groups = cleanerResult?.duplicate_groups || [];
  if (cleanerView !== "duplicates" || cleanerRenderedDupCount >= groups.length) return;
  const slice = groups.slice(cleanerRenderedDupCount, cleanerRenderedDupCount + CLEANER_DUP_BATCH);
  cleanerRenderedDupCount += slice.length;
  $("cleanerList").insertAdjacentHTML("beforeend", slice.map(renderDuplicateGroupHtml).join(""));
}

function syncCleanerCheckboxStates() {
  document.querySelectorAll("#cleanerList .cleaner-chk").forEach((chk) => {
    chk.checked = cleanerSelectedIds.has(chk.dataset.id);
  });
  updateCleanerSelectionButton();
}

function renderCleanerResult() {
  if (!cleanerResult) return;
  const s = cleanerResult.summary || {};
  $("cleanerQuotaWrap").classList.remove("hidden");

  const limit = s.limit || 0;
  const used = s.used_total || 0;
  const pct = limit > 0 ? Math.min(100, (used / limit) * 100) : 0;
  $("cleanerQuotaLabel").textContent = limit
    ? `Đã dùng: ${formatBytes(used)} / ${formatBytes(limit)} (${pct.toFixed(1)}%)`
    : `Đã dùng: ${formatBytes(used)} (Không giới hạn)`;
  $("cleanerQuotaDetail").textContent = `${(s.total_files || 0).toLocaleString("vi-VN")} file · ${(s.total_folders || 0).toLocaleString("vi-VN")} thư mục · Quét lúc ${cleanerResult.scanned_at || ""}`;
  $("cleanerQuotaFill").style.width = `${pct}%`;

  const cats = cleanerResult.categories || [];
  const catHtml = cats
    .map(
      (c) => `
      <div class="cleaner-stat-box">
        <div class="cleaner-stat-val">${formatBytes(c.bytes)}</div>
        <div class="cleaner-stat-lbl">${escapeHtml(c.label)} (${(c.count || 0).toLocaleString("vi-VN")})</div>
      </div>`
    )
    .join("");

  $("cleanerStatsGrid").innerHTML = `
    ${catHtml}
    <div class="cleaner-stat-box">
      <div class="cleaner-stat-val" style="color:#fcd34d;">${formatBytes(s.reclaimable_bytes || 0)}</div>
      <div class="cleaner-stat-lbl">Có thể dọn trùng (${(s.duplicate_extra_files || 0).toLocaleString("vi-VN")} file)</div>
    </div>
    <div class="cleaner-stat-box">
      <div class="cleaner-stat-val" style="color:#ff8ea1;">${formatBytes(s.trash_bytes || 0)}</div>
      <div class="cleaner-stat-lbl">Đang ở Thùng rác</div>
    </div>
  `;

  $("cDupCount").textContent = (s.duplicate_groups_count ?? (cleanerResult.duplicate_groups || []).length).toLocaleString("vi-VN");
  $("cFilesCount").textContent = (cleanerResult.top_files || []).length;
  $("cFoldersCount").textContent = (cleanerResult.top_folders || []).length;
  $("cleanerEmptyTrashBtn").classList.toggle("hidden", !(s.trash_bytes > 0));

  const showSelectionTools = cleanerView !== "folders";
  $("cleanerAutoSelectBtn").classList.toggle("hidden", cleanerView !== "duplicates");
  $("cleanerClearSelBtn").classList.toggle("hidden", !showSelectionTools);
  $("cleanerTrashSelBtn").classList.toggle("hidden", !showSelectionTools);
  updateCleanerSelectionButton();

  const listEl = $("cleanerList");
  listEl.scrollTop = 0;
  if (cleanerView === "duplicates") {
    const groups = cleanerResult.duplicate_groups || [];
    cleanerRenderedDupCount = 0;
    if (!groups.length) {
      listEl.innerHTML = `<div class="empty-state">🎉 Tuyệt vời! Không phát hiện file trùng lặp nào (theo MD5) trên Drive của bạn.</div>`;
      return;
    }
    listEl.innerHTML = "";
    appendDuplicateGroupBatch();
  } else if (cleanerView === "files") {
    const files = cleanerResult.top_files || [];
    if (!files.length) {
      listEl.innerHTML = `<div class="empty-state">Không có file nào.</div>`;
      return;
    }
    listEl.innerHTML = files
      .map((it) => {
        const checked = cleanerSelectedIds.has(it.id) ? "checked" : "";
        return `
          <label class="cleaner-row" style="cursor:pointer;background:rgba(255,255,255,0.02);border:1px solid var(--card-border);border-radius:10px;">
            <input type="checkbox" class="cleaner-chk" data-id="${escapeHtml(it.id)}" ${checked} />
            <div class="cleaner-row-main">
              <div class="cleaner-row-name">${escapeHtml(it.name)}</div>
              <div class="cleaner-row-path">${escapeHtml(it.folder_path)} · ${escapeHtml(it.category)} · ${escapeHtml(it.modified_time || "")}</div>
            </div>
            <span class="cleaner-row-size">${formatBytes(it.size)}</span>
            <button class="btn-mini pd-cleaner-link-btn" type="button" data-cleaner-link="${escapeHtml(it.web_link || "")}">Mở</button>
          </label>`;
      })
      .join("");
  } else {
    const folders = cleanerResult.top_folders || [];
    if (!folders.length) {
      listEl.innerHTML = `<div class="empty-state">Không có thư mục có dữ liệu.</div>`;
      return;
    }
    listEl.innerHTML = folders
      .map(
        (fld) => `
        <div class="cleaner-row" style="background:rgba(255,255,255,0.02);border:1px solid var(--card-border);border-radius:10px;">
          <span style="font-size:18px;">📁</span>
          <div class="cleaner-row-main">
            <div class="cleaner-row-name">${escapeHtml(fld.name)}</div>
            <div class="cleaner-row-path">${escapeHtml(fld.path)} · ${fld.file_count.toLocaleString("vi-VN")} file</div>
          </div>
          <span class="cleaner-row-size">${formatBytes(fld.bytes)}</span>
          <button class="btn-mini pd-cleaner-open-btn" data-cleaner-fid="${escapeHtml(fld.id)}" data-cleaner-fname="${escapeHtml(fld.name)}">Mở Explorer</button>
        </div>`
      )
      .join("");
  }
}

function handleCleanerEvent(ev) {
  if (!ev) return;
  if (ev.account_email && lastAuthEmail && normalizeAcctEmail(ev.account_email) !== normalizeAcctEmail(lastAuthEmail)) {
    return;
  }
  if (ev.stage === "scanning") {
    $("cleanerScanBtn").disabled = true;
    $("cleanerScanBtn").textContent = ev.mode === "delta" ? "Đang đồng bộ..." : "Đang quét...";
    $("cleanerFullScanBtn")?.classList.add("hidden");
    $("cleanerCancelBtn").classList.remove("hidden");
    $("cleanerStatusText").textContent =
      ev.mode === "delta"
        ? `⚡ Đang đồng bộ thay đổi mới trên Google Drive... (${(ev.scanned || 0).toLocaleString("vi-VN")} mục)`
        : `⏳ Đang quét đa luồng cấu trúc Google Drive... (${(ev.scanned || 0).toLocaleString("vi-VN")} mục)`;
    if (expSearchMode && $("expSearchInput")?.value.trim()) {
      showExpSearchBanner(`
        <span>⏳ Đang quét toàn bộ Google Drive làm chỉ mục tìm kiếm... (${(ev.scanned || 0).toLocaleString("vi-VN")} mục)</span>
        <div class="exp-search-banner-actions">
          <button class="btn-mini" id="btnBannerCloseSearch">✕ Đóng</button>
        </div>
      `);
      $("btnBannerCloseSearch")?.addEventListener("click", () => clearExplorerSearch());
    }
  } else if (ev.stage === "done") {
    $("cleanerScanBtn").disabled = false;
    $("cleanerScanBtn").textContent = "⚡ Cập nhật nhanh";
    $("cleanerFullScanBtn")?.classList.remove("hidden");
    $("cleanerCancelBtn").classList.add("hidden");
    cleanerResult = ev.result;
    cleanerSelectedIds.clear();
    const s = cleanerResult?.summary || {};
    const modeLabel = ev.mode === "delta" || cleanerResult?.scan_mode === "delta" ? "Đồng bộ nhanh xong" : "Quét xong";
    $("cleanerStatusText").textContent = `✓ ${modeLabel} ${(s.total_files || 0).toLocaleString("vi-VN")} file — tìm thấy ${s.duplicate_groups_count || 0} nhóm trùng (${formatBytes(s.reclaimable_bytes || 0)} có thể giải phóng).`;
    renderCleanerResult();
    const curQuery = $("expSearchInput")?.value.trim();
    if (curQuery && !$("tabExplorer").classList.contains("hidden")) {
      runExplorerSearch(curQuery, { forceOnline: false });
    }
  } else if (ev.stage === "trashing") {
    $("cleanerTrashSelBtn").disabled = true;
    $("cleanerStatusText").textContent = `⏳ Đang chuyển vào Thùng rác (${ev.done || 0}/${ev.total || 0})...`;
  } else if (ev.stage === "trash_done") {
    cleanerSelectedIds.clear();
    if (ev.result) cleanerResult = ev.result;
    renderCleanerResult();
    $("cleanerStatusText").textContent = ev.error
      ? `⚠️ Đã chuyển ${ev.trashed_count || 0} mục vào Thùng rác (${formatBytes(ev.trashed_bytes || 0)}), có lỗi: ${ev.error}`
      : `✓ Đã chuyển ${ev.trashed_count || 0} mục vào Thùng rác Drive (giải phóng ${formatBytes(ev.trashed_bytes || 0)}).`;
  } else if (ev.stage === "cancelled") {
    $("cleanerScanBtn").disabled = false;
    $("cleanerScanBtn").textContent = cleanerResult ? "⚡ Cập nhật nhanh" : "🔍 Quét dung lượng Drive";
    $("cleanerFullScanBtn")?.classList.toggle("hidden", !cleanerResult);
    $("cleanerCancelBtn").classList.add("hidden");
    $("cleanerStatusText").textContent = "Đã dừng quét dung lượng.";
  } else if (ev.stage === "error") {
    $("cleanerScanBtn").disabled = false;
    $("cleanerScanBtn").textContent = cleanerResult ? "⚡ Cập nhật nhanh" : "🔍 Quét dung lượng Drive";
    $("cleanerFullScanBtn")?.classList.toggle("hidden", !cleanerResult);
    $("cleanerCancelBtn").classList.add("hidden");
    $("cleanerStatusText").textContent = `⚠️ Lỗi quét dung lượng: ${ev.error || "Không xác định"}`;
  }
}

window.openCleanerLink = (url) => {
  const text = String(url || "").trim();
  if (isSafeExternalUrl(text)) window.pywebview.api.open_external_url(text);
};

window.openCleanerFolderInExplorer = (id, name, accountEmail = "") => {
  openDriveFolderInExplorer(id, name, accountEmail || lastAuthEmail || "");
};

$("cleanerList").addEventListener("scroll", () => {
  const el = $("cleanerList");
  if (el.scrollTop + el.clientHeight >= el.scrollHeight - 280) {
    appendDuplicateGroupBatch();
  }
});

$("cleanerList").addEventListener("click", (e) => {
  const linkBtn = e.target.closest(".pd-cleaner-link-btn[data-cleaner-link]");
  if (linkBtn) {
    e.preventDefault();
    e.stopPropagation();
    window.openCleanerLink(linkBtn.dataset.cleanerLink || "");
    return;
  }
  const openBtn = e.target.closest(".pd-cleaner-open-btn[data-cleaner-fid]");
  if (openBtn) {
    window.openCleanerFolderInExplorer(openBtn.dataset.cleanerFid, openBtn.dataset.cleanerFname || "");
  }
});

$("cleanerList").addEventListener("change", (e) => {
  if (e.target && e.target.classList.contains("cleaner-chk")) {
    const id = e.target.dataset.id;
    if (e.target.checked) cleanerSelectedIds.add(id);
    else cleanerSelectedIds.delete(id);
    updateCleanerSelectionButton();
  }
});

$("cleanerScanBtn").addEventListener("click", async () => {
  const res = await window.pywebview.api.cleaner_start_scan(false);
  if (res && !res.ok && res.error) alert(res.error);
});

$("cleanerFullScanBtn")?.addEventListener("click", async () => {
  const res = await window.pywebview.api.cleaner_start_scan(true);
  if (res && !res.ok && res.error) alert(res.error);
});

$("cleanerCancelBtn").addEventListener("click", async () => {
  await window.pywebview.api.cleaner_cancel_scan();
});

document.querySelectorAll(".cleaner-subtab").forEach((btn) => {
  btn.addEventListener("click", () => {
    cleanerView = btn.dataset.cview || "duplicates";
    document.querySelectorAll(".cleaner-subtab").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    cleanerSelectedIds.clear();
    renderCleanerResult();
  });
});

$("cleanerAutoSelectBtn").addEventListener("click", () => {
  if (!cleanerResult || !cleanerResult.duplicate_groups) return;
  cleanerSelectedIds.clear();
  cleanerResult.duplicate_groups.forEach((g) => {
    (g.items || []).forEach((it) => {
      if (it.id !== g.keep_id) cleanerSelectedIds.add(it.id);
    });
  });
  syncCleanerCheckboxStates();
});

$("cleanerClearSelBtn").addEventListener("click", () => {
  cleanerSelectedIds.clear();
  syncCleanerCheckboxStates();
});

$("cleanerTrashSelBtn").addEventListener("click", async () => {
  const btn = $("cleanerTrashSelBtn");
  const ids = Array.from(cleanerSelectedIds);
  if (!ids.length || btn.disabled) return;
  if (!confirm(`Chuyển ${ids.length} file đã chọn vào Thùng rác Google Drive?\n(Bạn vẫn có thể khôi phục lại trong Thùng rác nếu cần.)`)) {
    return;
  }
  btn.disabled = true;
  try {
    const res = await window.pywebview.api.cleaner_trash_files(ids);
    if (res && !res.ok && res.error) alert(res.error);
  } catch (err) {
    alert(err?.message || String(err));
  } finally {
    updateCleanerSelectionButton();
  }
});

$("cleanerEmptyTrashBtn").addEventListener("click", async () => {
  if (!confirm("Dọn sạch toàn bộ Thùng rác Google Drive?\nHành động này sẽ xoá vĩnh viễn các file đang ở trong Thùng rác và giải phóng dung lượng ngay lập tức!")) {
    return;
  }
  const btn = $("cleanerEmptyTrashBtn");
  btn.disabled = true;
  btn.textContent = "Đang dọn...";
  try {
    const res = await window.pywebview.api.cleaner_empty_trash();
    if (res && res.ok) {
      if (res.result) cleanerResult = res.result;
      renderCleanerResult();
      $("cleanerStatusText").textContent = "✓ Đã dọn sạch Thùng rác Google Drive.";
    } else if (res && res.error) {
      alert(res.error);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "🔥 Dọn sạch Thùng rác";
  }
});

// --- Dual-Pane Parallel Drive & Cross-Account Transfer ---
const DUAL_DOM = {
  left: {
    pane: "dualPaneLeft",
    select: "dualLeftAccountSelect",
    quota: "dualLeftQuota",
    home: "dualLeftHomeBtn",
    up: "dualLeftUpBtn",
    crumbs: "dualLeftCrumbs",
    search: "dualLeftSearch",
    mkdir: "dualLeftMkdirBtn",
    upload: "dualLeftUploadBtn",
    refresh: "dualLeftRefreshBtn",
    list: "dualLeftList",
  },
  right: {
    pane: "dualPaneRight",
    select: "dualRightAccountSelect",
    quota: "dualRightQuota",
    home: "dualRightHomeBtn",
    up: "dualRightUpBtn",
    crumbs: "dualRightCrumbs",
    search: "dualRightSearch",
    mkdir: "dualRightMkdirBtn",
    upload: "dualRightUploadBtn",
    refresh: "dualRightRefreshBtn",
    list: "dualRightList",
  },
};

function syncDualViewModeBtn() {
  const btn = $("dualViewModeBtn");
  if (btn) {
    btn.textContent = dualViewMode === "grid" ? "☰ Danh sách" : "⊞ Dạng lưới";
  }
}

function resetDualPaneState(side) {
  const st = dualState[side];
  const dom = DUAL_DOM[side];
  if (!st || !dom) return;
  dualLoadSeq[side] = (dualLoadSeq[side] || 0) + 1;
  st.email = "";
  st.stack = [{ id: "root", name: "My Drive" }];
  st.items = [];
  st.selectedIds.clear();
  st.anchorId = null;
  st.query = "";
  st.quotaInfo = null;
  st.loaded = false;
  if ($(dom.search)) $(dom.search).value = "";
  if ($(dom.quota)) $(dom.quota).textContent = "";
  if ($(dom.list)) $(dom.list).innerHTML = "";
  lastOsDropTargetKey = "";
}

function setActiveDualPane(side) {
  const next = side === "right" ? "right" : "left";
  if (next !== activeDualPane) lastOsDropTargetKey = "";
  activeDualPane = next;
  $("dualPaneLeft")?.classList.toggle("active-pane", activeDualPane === "left");
  $("dualPaneRight")?.classList.toggle("active-pane", activeDualPane === "right");
}

function updateOsDropTarget(side = "", force = false) {
  if (!window.pywebview?.api?.set_os_drop_target) return;
  let email = "";
  let fid = "";
  let fname = "";
  const layout = expLayoutMode === "dual" && side ? "dual" : "single";
  if (layout === "dual" && dualState[side]) {
    const st = dualState[side];
    const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
    email = st.email || "";
    fid = cur.id || "root";
    fname = cur.name || "My Drive";
  }
  const key = `${layout}|${email}|${fid}`;
  if (!force && key === lastOsDropTargetKey) return;
  lastOsDropTargetKey = key;
  window.pywebview.api.set_os_drop_target(email, fid, fname, layout).catch(() => {});
}

function dualGetSortedItems(items) {
  const arr = [...(items || [])];
  const dir = expSortDir === "asc" ? 1 : -1;
  arr.sort((a, b) => {
    if (Boolean(a.is_folder) !== Boolean(b.is_folder)) return a.is_folder ? -1 : 1;
    if (expSortBy === "modified") {
      return (a.modifiedTime || "").localeCompare(b.modifiedTime || "") * dir;
    }
    if (expSortBy === "size") {
      return ((a.size || 0) - (b.size || 0)) * dir;
    }
    if (expSortBy === "type") {
      return getItemTypeLabel(a).localeCompare(getItemTypeLabel(b)) * dir;
    }
    return (a.name || "").localeCompare(b.name || "", undefined, { numeric: true, sensitivity: "base" }) * dir;
  });
  return arr;
}

function getAvailableDualAccounts() {
  if (Array.isArray(savedAccounts) && savedAccounts.length > 0) {
    return savedAccounts;
  }
  if (lastAuthEmail && lastAuthEmail !== "__connected__") {
    return [{ email: lastAuthEmail, active: true }];
  }
  return [];
}

function syncDualAccountSelects() {
  const accounts = getAvailableDualAccounts();
  const emails = accounts.map((a) => a.email).filter(Boolean);

  if (emails.length > 0) {
    if (!dualState.left.email || !emails.includes(dualState.left.email)) {
      const activeAcc = accounts.find((a) => a.active);
      dualState.left.email = activeAcc?.email || emails[0];
    }
    if (!dualState.right.email || !emails.includes(dualState.right.email)) {
      dualState.right.email = emails.find((e) => e !== dualState.left.email) || emails[0];
    }
  } else {
    dualState.left.email = "";
    dualState.right.email = "";
  }

  ["left", "right"].forEach((side) => {
    const sel = $(DUAL_DOM[side].select);
    if (!sel) return;
    if (!emails.length) {
      sel.innerHTML = `<option value="">Chưa đăng nhập tài khoản Google Drive</option>`;
      sel.disabled = true;
    } else {
      sel.disabled = false;
      sel.innerHTML = accounts
        .map((a) => {
          const disp = a.display_name ? `${a.email} (${a.display_name})` : a.email;
          const isSel = a.email === dualState[side].email ? "selected" : "";
          return `<option value="${escapeHtml(a.email)}" ${isSel}>${escapeHtml(disp)}</option>`;
        })
        .join("");
    }
  });
}

function applyExplorerLayout(mode, save = true) {
  expLayoutMode = mode === "dual" ? "dual" : "single";
  document.querySelectorAll("#expLayoutToggle .exp-layout-btn").forEach((btn) => {
    btn.classList.toggle("active", (btn.dataset.layout || "single") === expLayoutMode);
  });
  $("expSingleView")?.classList.toggle("hidden", expLayoutMode === "dual");
  $("expDualView")?.classList.toggle("hidden", expLayoutMode !== "dual");

  if (save) {
    persistUiState({ exp_view_layout: expLayoutMode });
  }

  if (expLayoutMode === "dual") {
    setActiveDualPane(activeDualPane);
    syncDualViewModeBtn();
    initDualExplorer(false);
  } else {
    updateOsDropTarget("", true);
    if (!expTreeLoaded) {
      initExplorerTreeAndQuota();
      const cur = expStack[expStack.length - 1] || { id: "root", name: "My Drive" };
      loadExplorer(cur.id, $("expSearchInput")?.value.trim() || "");
    }
  }
}

document.querySelectorAll("#expLayoutToggle .exp-layout-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    applyExplorerLayout(btn.dataset.layout || "single", true);
  });
});

function renderDualBreadcrumbs(side) {
  const st = dualState[side];
  const el = $(DUAL_DOM[side].crumbs);
  if (!el) return;
  el.innerHTML = (st.stack || [])
    .map(
      (c, idx) =>
        `<button class="crumb-btn" data-side="${escapeHtml(side)}" data-crumb-idx="${idx}" data-fid="${escapeHtml(c.id || "root")}" data-fname="${escapeHtml(c.name || "My Drive")}">${escapeHtml(c.name || "My Drive")}</button>${idx < st.stack.length - 1 ? " / " : ""}`
    )
    .join("");
  if (!el._pdDelegatedCrumbClick) {
    el._pdDelegatedCrumbClick = true;
    el.addEventListener("click", (e) => {
      const btn = e.target.closest(".crumb-btn[data-crumb-idx]");
      if (btn) window.jumpDualCrumb(btn.dataset.side || side, Number(btn.dataset.crumbIdx));
    });
  }
}

window.jumpDualCrumb = (side, idx) => {
  const st = dualState[side];
  if (!st || idx < 0 || idx >= st.stack.length) return;
  st.stack = st.stack.slice(0, idx + 1);
  st.selectedIds.clear();
  st.anchorId = null;
  loadDualPane(side);
};

function getDualVisibleSortedItems(side) {
  const st = dualState[side];
  const q = (st.query || "").trim().toLowerCase();
  const base = dualGetSortedItems(st.items || []);
  return q ? base.filter((it) => (it.name || "").toLowerCase().includes(q)) : base;
}

function renderDualPane(side) {
  const st = dualState[side];
  const dom = DUAL_DOM[side];
  const listEl = $(dom.list);
  if (!listEl) return;

  listEl.className = `explorer-content dual-list ${dualViewMode === "grid" ? "view-grid" : "view-list"}`;
  renderDualBreadcrumbs(side);
  const upBtn = $(dom.up);
  if (upBtn) upBtn.disabled = !st.stack || st.stack.length <= 1;

  if (!st.email) {
    listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Hãy kết nối ít nhất 1 tài khoản Google Drive ở góc trên bên phải (hoặc bấm "+ Thêm tài khoản khác").</div>`;
    return;
  }

  const visible = getDualVisibleSortedItems(side);
  if (!visible.length) {
    const msg = st.query ? "Không có mục nào khớp bộ lọc." : "Thư mục trống. Kéo thả file từ máy hoặc bấm ↑ để tải lên.";
    listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">${msg}</div>`;
    return;
  }

  if (dualViewMode === "grid") {
    listEl.innerHTML = visible
      .map((it) => {
        const sel = st.selectedIds.has(it.id) ? "selected" : "";
        const shareNote = it.shared ? "\n👥 Đang chia sẻ" : "";
        const tip = (it.is_folder ? it.name : `${it.name}\n${formatBytes(it.size || 0)}`) + shareNote;
        return `
          <div class="exp-item exp-grid-item ${sel}" data-id="${escapeHtml(it.id)}" data-folder="${it.is_folder ? "1" : "0"}" draggable="false" title="${escapeHtml(tip)}">
            <div class="exp-thumb-box">${renderThumbHtml(it, false, st.email)}</div>
            <div class="exp-item-name">${escapeHtml(it.name)}</div>
          </div>`;
      })
      .join("");
    return;
  }

  listEl.innerHTML = visible
    .map((it) => {
      const sel = st.selectedIds.has(it.id) ? "selected" : "";
      const metaRight = it.is_folder ? (it.shared ? "Thư mục · 👥" : "Thư mục") : formatBytes(it.size || 0);
      const tip = it.shared ? `${it.name}\n👥 Đang chia sẻ` : it.name;
      return `
        <div class="exp-item exp-row ${sel}" data-id="${escapeHtml(it.id)}" data-folder="${it.is_folder ? "1" : "0"}" draggable="false" title="${escapeHtml(tip)}">
          ${renderThumbHtml(it, true, st.email)}
          <span class="exp-name">${escapeHtml(it.name)}</span>
          <span class="exp-row-path">${escapeHtml(metaRight)}</span>
        </div>`;
    })
    .join("");
}

function syncDualPaneSelectionClasses(side) {
  const st = dualState[side];
  const listEl = $(DUAL_DOM[side].list);
  if (!listEl) return;
  listEl.querySelectorAll(".exp-item").forEach((el) => {
    el.classList.toggle("selected", st.selectedIds.has(el.dataset.id));
  });
}

async function loadDualPane(side) {
  const st = dualState[side];
  const dom = DUAL_DOM[side];
  const myDualSeq = (dualLoadSeq[side] = (dualLoadSeq[side] || 0) + 1);
  lastOsDropTargetKey = "";
  if (!st.email) {
    st.items = [];
    st.quotaInfo = null;
    st.loaded = true;
    if ($(dom.quota)) $(dom.quota).textContent = "Chưa kết nối";
    renderDualPane(side);
    return;
  }

  const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
  const listEl = $(dom.list);
  if (listEl && !st.items.length) {
    listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">Đang tải danh sách...</div>`;
  }

  const [quotaRes, listRes] = await Promise.all([
    window.pywebview.api.explorer_quota(st.email).catch(() => null),
    window.pywebview.api.explorer_list(cur.id, "", st.email).catch(() => null),
  ]);
  if (myDualSeq !== dualLoadSeq[side]) return;

  const q = quotaRes && quotaRes.ok ? (quotaRes.info || quotaRes.quota) : null;
  st.quotaInfo = q || null;
  if (q && $(dom.quota)) {
    const freeBytes = Number(q.free_bytes ?? q.free ?? 0);
    const limitBytes = Number(q.limit || 0);
    $(dom.quota).textContent =
      freeBytes > 0
        ? `Trống ${formatBytes(freeBytes)}`
        : limitBytes === 0 && Number(q.usage || 0) > 0
          ? `${formatBytes(q.usage)} (Không giới hạn)`
          : `${formatBytes(q.usage || 0)} đã dùng`;
  }

  if (listRes && listRes.ok && listRes.data) {
    st.items = listRes.data.items || [];
    const validIds = new Set(st.items.map((x) => x.id));
    for (const id of Array.from(st.selectedIds)) {
      if (!validIds.has(id)) st.selectedIds.delete(id);
    }
    st.loaded = true;
    renderDualPane(side);
  } else if (listEl) {
    const err = listRes?.error || "Không thể tải danh sách Drive.";
    listEl.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">${escapeHtml(err)}</div>`;
  }
}

function initDualExplorer(forceReload = false) {
  syncDualAccountSelects();
  ["left", "right"].forEach((side) => {
    if (forceReload || !dualState[side].loaded) {
      loadDualPane(side);
    } else {
      renderDualPane(side);
    }
  });
}

function refreshDualExplorerAll() {
  syncDualAccountSelects();
  loadDualPane("left");
  loadDualPane("right");
}

function handleDualItemAdded(payload) {
  if (!payload || !payload.item || !payload.item.id) return;
  const parentId = payload.parent_id || "root";
  const item = payload.item;
  const targetEmail = normalizeAcctEmail(payload.account_email || lastAuthEmail);
  ["left", "right"].forEach((side) => {
    const st = dualState[side];
    if (!st.email || (targetEmail && normalizeAcctEmail(st.email) !== targetEmail)) return;
    const cur = st.stack[st.stack.length - 1];
    if (!cur || cur.id !== parentId) return;
    const idx = st.items.findIndex((x) => x.id === item.id);
    if (idx >= 0) {
      st.items[idx] = { ...st.items[idx], ...item };
    } else {
      st.items.push(item);
    }
    renderDualPane(side);
  });
}

function isLegacyCrossCopyHidden() {
  return currentSettings.hide_legacy_cross_copy_controls !== false;
}

function applyLegacyCrossCopyVisibility(overrideHidden) {
  const hide = typeof overrideHidden === "boolean" ? overrideHidden : isLegacyCrossCopyHidden();
  [
    "dualCopyL2RBtn",
    "dualMoveL2RBtn",
    "dualCopyR2LBtn",
    "dualMoveR2LBtn",
    "dualConflictSelect",
  ].forEach((id) => {
    $(id)?.classList.toggle("hidden", hide);
  });
  document.querySelectorAll(".exp-dual-bridge .bridge-hint, .exp-dual-bridge .bridge-sep").forEach((el) => {
    el.classList.toggle("hidden", hide);
  });
  const wrap = $("transferQueueWrap");
  if (wrap) {
    if (hide) wrap.classList.add("hidden");
    else if (Object.keys(latestTransferJobsMap || {}).length > 0) wrap.classList.remove("hidden");
  }
}

function syncDriveLinkButtonVisibility() {
  const btn = $("dualOpenDriveLinkBtn");
  if (btn) btn.classList.toggle("hidden", isMacPlatform());
}

async function startDualTransfer(srcSide, dstSide, mode = "copy", explicitIds = null, explicitDstTarget = null) {
  if (isLegacyCrossCopyHidden()) return;
  const src = dualState[srcSide];
  const dst = dualState[dstSide];
  if (!src.email || !dst.email) {
    alert("Vui lòng chọn tài khoản Google Drive cho cả 2 khung.");
    return;
  }
  const chosenIds = Array.isArray(explicitIds) && explicitIds.length
    ? explicitIds
    : Array.from(src.selectedIds);
  if (!chosenIds.length) {
    alert(`Hãy chọn ít nhất 1 file hoặc thư mục ở khung bên ${srcSide === "left" ? "Trái" : "Phải"} trước.`);
    return;
  }

  const byId = new Map(src.items.map((x) => [x.id, x]));
  const items = chosenIds.map((id) => byId.get(id)).filter(Boolean);
  if (!items.length) return;

  // Quick pre-check known file bytes against destination free quota
  const dstLimit = Number(dst.quotaInfo?.limit || 0);
  const dstFree = Number(dst.quotaInfo?.free_bytes ?? dst.quotaInfo?.free ?? 0);
  const knownBytes = items.reduce((acc, it) => acc + (it.is_folder ? 0 : Number(it.size || 0)), 0);
  if (dstLimit > 0 && knownBytes > 0 && knownBytes > dstFree) {
    if (
      !confirm(
        `⚠️ Cảnh báo dung lượng: Các file đã chọn (${formatBytes(knownBytes)}) vượt quá dung lượng trống bên ${dst.email} (${formatBytes(dstFree)}).\nBạn vẫn muốn tiếp tục?`
      )
    ) {
      return;
    }
  }

  const dstCur =
    explicitDstTarget && explicitDstTarget.id
      ? explicitDstTarget
      : dst.stack[dst.stack.length - 1] || { id: "root", name: "My Drive" };
  const conflictMode = $("dualConflictSelect")?.value || "skip";
  if (
    mode === "move" &&
    !confirm(
      `Chuyển hẳn ${items.length} mục từ ${src.email} sang '${dstCur.name}' (${dst.email})?\n(Sau khi sao chép xong, bản gốc bên ${src.email} sẽ được đưa vào Thùng rác Drive.)`
    )
  ) {
    return;
  }

  const res = await window.pywebview.api.transfer_start(
    src.email,
    dst.email,
    items,
    dstCur.id || "root",
    dstCur.name || "My Drive",
    mode,
    conflictMode
  );
  if (res && res.ok) {
    $("transferQueueWrap")?.classList.remove("hidden");
  } else if (res && res.error) {
    alert(res.error);
  }
}

async function dualMkdirInPane(side) {
  const st = dualState[side];
  if (!st.email) return;
  const name = await openExpNameModal({
    title: "Tạo thư mục mới",
    label: `Tạo trong '${st.stack[st.stack.length - 1]?.name || "My Drive"}' (${st.email}):`,
    initialValue: "",
    confirmLabel: "Tạo thư mục",
  });
  if (!name) return;
  const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
  const res = await window.pywebview.api.explorer_mkdir(cur.id, name, st.email);
  if (res && res.ok) {
    if (res.folder) {
      st.items.push(res.folder);
      st.selectedIds = new Set([res.folder.id]);
      renderDualPane(side);
    }
    loadDualPane(side);
  } else if (res && res.error) {
    alert(res.error);
  }
}

async function dualUploadFilesToPane(side, isFolder = false) {
  const st = dualState[side];
  if (!st.email) {
    alert("Vui lòng chọn tài khoản Google Drive cho khung này.");
    return;
  }
  const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
  const api = window.pywebview.api;
  const autoShare = window.PhotoDriveGallery?.getAutoCopyShareNext?.() ?? (currentSettings.auto_copy_share_link !== false);
  const res = isFolder
    ? await api.upload_pick_folder(cur.id, cur.name, st.email, autoShare)
    : await api.upload_pick_files(cur.id, cur.name, st.email, autoShare);
  if (res && !res.ok && res.error) alert(res.error);
}

async function dualShareItem(side, item) {
  const st = dualState[side];
  if (!item || !st.email) return;
  const res = await window.pywebview.api.explorer_share(item.id, st.email);
  if (res && res.ok) {
    markItemSharedInUi(item.id, st.email);
    alert(`Đã tạo & copy link share:\n${res.link}`);
  } else {
    alert(res?.error || "Không thể lấy link share.");
  }
}

async function dualDownloadSelected(side, fallbackItem = null) {
  const st = dualState[side];
  if (!st.email) return;
  const ids = st.selectedIds.size > 0 ? Array.from(st.selectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  const res = await window.pywebview.api.explorer_download_items(ids, st.email);
  if (res && !res.ok && res.error) {
    alert(res.error);
    return;
  }
  document.querySelector('.mode-tab[data-tab="download"]')?.click();
}

async function dualRenameItem(side, item) {
  const st = dualState[side];
  if (!item || !st.email) return;
  const next = await openExpNameModal({
    title: "Đổi tên",
    label: "Nhập tên mới:",
    initialValue: item.name,
    selectStem: !item.is_folder,
    confirmLabel: "Lưu tên mới",
  });
  if (!next || next === item.name) return;
  const res = await window.pywebview.api.explorer_rename(item.id, next, st.email);
  if (res && res.ok) {
    st.items = st.items.map((x) => (x.id === item.id ? { ...x, name: next } : x));
    renderDualPane(side);
    loadDualPane(side);
  } else {
    alert(res?.error || "Không thể đổi tên.");
  }
}

async function dualTrashSelected(side, fallbackItem = null) {
  const st = dualState[side];
  if (!st.email) return;
  const ids = st.selectedIds.size > 0 ? Array.from(st.selectedIds) : fallbackItem ? [fallbackItem.id] : [];
  if (!ids.length) return;
  const label = ids.length === 1 ? `'${(st.items.find((x) => x.id === ids[0]) || fallbackItem)?.name || ""}'` : `${ids.length} mục đã chọn`;
  if (!confirm(`Chuyển ${label} (${st.email}) vào thùng rác Drive?`)) return;
  st.selectedIds.clear();
  syncDualPaneSelectionClasses(side);
  await window.pywebview.api.explorer_trash_many(ids, st.email);
}

function dualOpenItem(side, item) {
  const st = dualState[side];
  const dom = DUAL_DOM[side];
  if (!item) return;
  if (item.is_folder) {
    st.stack.push({ id: item.id, name: item.name });
    st.selectedIds.clear();
    st.anchorId = null;
    st.query = "";
    if ($(dom.search)) $(dom.search).value = "";
    loadDualPane(side);
  } else if (window.PhotoDriveHooks?.isLightboxInspectable?.(item)) {
    openStudioLightbox(item, getDualVisibleSortedItems(side), st.email);
  }
}

function showDualItemContextMenu(side, x, y, item) {
  if (!item) return;
  const menu = $("expContextMenu");
  const st = dualState[side];
  const otherSide = side === "left" ? "right" : "left";
  const selectedCount = st.selectedIds.size > 0 ? st.selectedIds.size : 1;
  const suffix = selectedCount > 1 ? ` (${selectedCount} mục)` : "";
  const transferDirCopy = side === "left" ? `→ Chép sang khung Phải${suffix}` : `← Chép sang khung Trái${suffix}`;
  const transferDirMove = side === "left" ? `⇉ Chuyển sang khung Phải${suffix}` : `⇇ Chuyển sang khung Trái${suffix}`;
  const openLabel = item.is_folder
    ? "📂 Mở thư mục"
    : window.PhotoDriveHooks?.isLightboxInspectable?.(item)
      ? "🖼 Xem ảnh Studio"
      : "📄 Mở";

  const hideTransfer = isLegacyCrossCopyHidden();
  const transferMenuHtml = hideTransfer
    ? ""
    : `
    <button class="ctx-item" id="ctxDualCopyOther"><span>${transferDirCopy}</span></button>
    <button class="ctx-item" id="ctxDualMoveOther"><span>${transferDirMove}</span></button>
    <div class="exp-menu-sep"></div>`;

  const dualCur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
  const dualSelected =
    st.selectedIds.size > 0
      ? st.items.filter((x) => st.selectedIds.has(x.id))
      : [item];
  const dualAllPhotos =
    dualCur.id !== "__trash__" &&
    dualCur.id !== "__drives__" &&
    dualSelected.length > 0 &&
    dualSelected.every((it) => window.PhotoDriveHooks?.isLightboxInspectable?.(it));

  menu.innerHTML = `
    ${selectedCount === 1 ? `<button class="ctx-item" id="ctxDualOpen"><span>${openLabel}</span><span class="ctx-shortcut">Enter</span></button>` : ""}
    ${dualAllPhotos ? `<button class="ctx-item" id="ctxDualOpenEditor"><span>🎨 Mở trong Editor${suffix}</span><span class="ctx-shortcut">${MOD_KEY}E</span></button>` : ""}
    ${dualAllPhotos && selectedCount === 1 ? `<button class="ctx-item" id="ctxDualRevealEdit"><span>📂 Hiện trong Explorer/Finder</span></button>` : ""}
    ${transferMenuHtml}
    ${selectedCount === 1 ? `<button class="ctx-item" id="ctxDualShare"><span>🔗 Lấy link share</span></button>` : ""}
    <button class="ctx-item" id="ctxDualDownload"><span>↓ Tải về máy${suffix}</span></button>
    ${selectedCount === 1 ? `<button class="ctx-item" id="ctxDualRename"><span>✎ Đổi tên</span><span class="ctx-shortcut">F2</span></button>` : ""}
    <button class="ctx-item danger" id="ctxDualTrash"><span>🗑 Xoá vào thùng rác${suffix}</span><span class="ctx-shortcut">Del</span></button>
  `;
  positionContextMenu(menu, x, y);

  if ($("ctxDualOpen")) $("ctxDualOpen").onclick = () => { hideContextMenu(); dualOpenItem(side, item); };
  if ($("ctxDualOpenEditor")) $("ctxDualOpenEditor").onclick = () => { hideContextMenu(); window.PhotoDriveHooks?.openInEditor?.(dualSelected, st.email); };
  if ($("ctxDualRevealEdit")) $("ctxDualRevealEdit").onclick = () => { hideContextMenu(); window.PhotoDriveHooks?.revealEditFile?.(item, st.email); };
  if ($("ctxDualCopyOther")) $("ctxDualCopyOther").onclick = () => { hideContextMenu(); startDualTransfer(side, otherSide, "copy"); };
  if ($("ctxDualMoveOther")) $("ctxDualMoveOther").onclick = () => { hideContextMenu(); startDualTransfer(side, otherSide, "move"); };
  if ($("ctxDualShare")) $("ctxDualShare").onclick = () => { hideContextMenu(); dualShareItem(side, item); };
  $("ctxDualDownload").onclick = () => { hideContextMenu(); dualDownloadSelected(side, item); };
  if ($("ctxDualRename")) $("ctxDualRename").onclick = () => { hideContextMenu(); dualRenameItem(side, item); };
  $("ctxDualTrash").onclick = () => { hideContextMenu(); dualTrashSelected(side, item); };
}

function showDualBlankContextMenu(side, x, y) {
  const menu = $("expContextMenu");
  const st = dualState[side];
  if (!st.email) return;
  const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };
  menu.innerHTML = `
    <button class="ctx-item" id="ctxDualMkdir"><span>📁 Tạo thư mục mới</span></button>
    <button class="ctx-item" id="ctxDualUpFiles"><span>↑ Tải file lên khung này</span></button>
    <button class="ctx-item" id="ctxDualUpFolder"><span>📁 Tải thư mục lên khung này</span></button>
    <div class="exp-menu-sep"></div>
    <button class="ctx-item" id="ctxDualShareCur"><span>🔗 Lấy link share thư mục này</span></button>
    <button class="ctx-item" id="ctxDualRefresh"><span>↻ Làm mới</span><span class="ctx-shortcut">F5</span></button>
  `;
  positionContextMenu(menu, x, y);

  $("ctxDualMkdir").onclick = () => { hideContextMenu(); dualMkdirInPane(side); };
  $("ctxDualUpFiles").onclick = () => { hideContextMenu(); dualUploadFilesToPane(side, false); };
  $("ctxDualUpFolder").onclick = () => { hideContextMenu(); dualUploadFilesToPane(side, true); };
  $("ctxDualShareCur").onclick = () => { hideContextMenu(); dualShareItem(side, { id: cur.id, name: cur.name }); };
  $("ctxDualRefresh").onclick = () => { hideContextMenu(); loadDualPane(side); };
}

function handleDualExplorerKeydown(e, isTypingInInput, isF2) {
  const side = activeDualPane || "left";
  const st = dualState[side];
  if (!st) return;
  const visible = getDualVisibleSortedItems(side);
  const firstId = st.anchorId && st.selectedIds.has(st.anchorId) ? st.anchorId : Array.from(st.selectedIds)[0];
  const firstItem = firstId ? st.items.find((x) => x.id === firstId) : null;

  if (isF2) {
    if (isTypingInInput) return;
    e.preventDefault();
    e.stopPropagation();
    if (firstItem) dualRenameItem(side, firstItem);
    return;
  }
  if (isTypingInInput) return;

  const key = e.key;
  const ctrl = e.ctrlKey || e.metaKey;
  const mod = isModKey(e) && !e.altKey;
  const cur = st.stack[st.stack.length - 1] || { id: "root", name: "My Drive" };

  if (key === "Tab" && !ctrl && !e.altKey) {
    e.preventDefault();
    setActiveDualPane(side === "left" ? "right" : "left");
  } else if (mod && key.toLowerCase() === "a") {
    e.preventDefault();
    st.selectedIds = new Set(visible.map((x) => x.id));
    st.anchorId = visible[0]?.id || null;
    syncDualPaneSelectionClasses(side);
  } else if (mod && key.toLowerCase() === "l") {
    if (st.email && cur.id !== "__trash__" && cur.id !== "__drives__") {
      const shareTarget = firstItem || { id: cur.id, name: cur.name };
      e.preventDefault();
      e.stopPropagation();
      dualShareItem(side, shareTarget);
    }
  } else if (mod && key.toLowerCase() === "e") {
    if (st.email && cur.id !== "__trash__" && cur.id !== "__drives__" && st.selectedIds.size > 0) {
      const selectedItems = st.items.filter((x) => st.selectedIds.has(x.id));
      if (
        selectedItems.length > 0 &&
        selectedItems.every((it) => window.PhotoDriveHooks?.isLightboxInspectable?.(it))
      ) {
        e.preventDefault();
        e.stopPropagation();
        window.PhotoDriveHooks?.openInEditor?.(selectedItems, st.email);
      }
    }
  } else if (key === "Delete" || (isMacPlatform() && mod && key === "Backspace")) {
    if (cur.id !== "__trash__" && cur.id !== "__drives__" && (st.selectedIds.size > 0 || firstItem)) {
      e.preventDefault();
      dualTrashSelected(side, firstItem);
    }
  } else if (key === "Enter" && firstItem) {
    e.preventDefault();
    dualOpenItem(side, firstItem);
  } else if (key === " " && firstItem) {
    e.preventDefault();
    if (window.PhotoDriveHooks?.isLightboxInspectable?.(firstItem)) openStudioLightbox(firstItem, visible, st.email);
    else dualOpenItem(side, firstItem);
  } else if (key === "Escape") {
    st.selectedIds.clear();
    st.anchorId = null;
    hideContextMenu();
    syncDualPaneSelectionClasses(side);
  } else if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(key) && visible.length > 0) {
    e.preventDefault();
    const listEl = $(DUAL_DOM[side].list);
    let cols = 1;
    if (dualViewMode === "grid" && listEl) {
      const domItems = listEl.querySelectorAll(".exp-item");
      if (domItems.length >= 2) {
        const top0 = Math.round(domItems[0].getBoundingClientRect().top);
        cols = 0;
        for (const el of domItems) {
          if (Math.abs(Math.round(el.getBoundingClientRect().top) - top0) <= 6) cols++;
          else break;
        }
        cols = Math.max(1, cols);
      }
    }
    const curIdx = firstId ? visible.findIndex((x) => x.id === firstId) : -1;
    let nextIdx = curIdx < 0 ? 0 : curIdx;
    if (curIdx >= 0) {
      if (key === "ArrowLeft") nextIdx = Math.max(0, curIdx - 1);
      else if (key === "ArrowRight") nextIdx = Math.min(visible.length - 1, curIdx + 1);
      else if (key === "ArrowUp") nextIdx = Math.max(0, curIdx - cols);
      else if (key === "ArrowDown") nextIdx = Math.min(visible.length - 1, curIdx + cols);
    }
    const target = visible[nextIdx];
    if (!target) return;
    if (e.shiftKey && st.anchorId) {
      const aIdx = visible.findIndex((x) => x.id === st.anchorId);
      if (aIdx >= 0) {
        if (!ctrl) st.selectedIds.clear();
        const lo = Math.min(aIdx, nextIdx);
        const hi = Math.max(aIdx, nextIdx);
        for (let i = lo; i <= hi; i++) st.selectedIds.add(visible[i].id);
      }
    } else {
      st.selectedIds.clear();
      st.selectedIds.add(target.id);
      st.anchorId = target.id;
    }
    syncDualPaneSelectionClasses(side);
    listEl?.querySelector(`.exp-item[data-id="${CSS.escape(target.id)}"]`)?.scrollIntoView({ block: "nearest" });
  }
}

let dualJustDragged = false;

["left", "right"].forEach((side) => {
  const dom = DUAL_DOM[side];
  const otherSide = side === "left" ? "right" : "left";

  $(dom.pane)?.addEventListener("mousedown", () => setActiveDualPane(side));

  $(dom.select)?.addEventListener("change", () => {
    const nextEmail = $(dom.select).value || "";
    dualState[side].email = nextEmail;
    dualState[side].stack = [{ id: "root", name: "My Drive" }];
    dualState[side].items = [];
    dualState[side].quotaInfo = null;
    dualState[side].selectedIds.clear();
    dualState[side].anchorId = null;
    dualState[side].query = "";
    if ($(dom.search)) $(dom.search).value = "";
    persistUiState(
      side === "left"
        ? { exp_dual_left_account: nextEmail }
        : { exp_dual_right_account: nextEmail }
    );
    loadDualPane(side);
  });

  $(dom.home)?.addEventListener("click", () => {
    setActiveDualPane(side);
    dualState[side].stack = [{ id: "root", name: "My Drive" }];
    dualState[side].selectedIds.clear();
    loadDualPane(side);
  });

  $(dom.up)?.addEventListener("click", () => {
    setActiveDualPane(side);
    if (dualState[side].stack.length > 1) {
      dualState[side].stack.pop();
      dualState[side].selectedIds.clear();
      loadDualPane(side);
    }
  });

  $(dom.search)?.addEventListener("input", () => {
    dualState[side].query = $(dom.search).value || "";
    renderDualPane(side);
  });

  $(dom.refresh)?.addEventListener("click", () => {
    setActiveDualPane(side);
    loadDualPane(side);
  });

  $(dom.mkdir)?.addEventListener("click", () => {
    setActiveDualPane(side);
    dualMkdirInPane(side);
  });

  $(dom.upload)?.addEventListener("click", () => {
    setActiveDualPane(side);
    dualUploadFilesToPane(side, false);
  });

  const listEl = $(dom.list);
  listEl?.addEventListener("click", (e) => {
    if (dualJustDragged) {
      dualJustDragged = false;
      return;
    }
    setActiveDualPane(side);
    hideContextMenu();
    const row = e.target.closest(".exp-item");
    if (!row) {
      dualState[side].selectedIds.clear();
      syncDualPaneSelectionClasses(side);
      return;
    }
    e.stopPropagation();
    const st = dualState[side];
    const id = row.dataset.id;
    const ctrl = e.ctrlKey || e.metaKey;
    const visible = getDualVisibleSortedItems(side);
    if (e.shiftKey && st.anchorId) {
      const aIdx = visible.findIndex((x) => x.id === st.anchorId);
      const bIdx = visible.findIndex((x) => x.id === id);
      if (aIdx >= 0 && bIdx >= 0) {
        if (!ctrl) st.selectedIds.clear();
        const lo = Math.min(aIdx, bIdx);
        const hi = Math.max(aIdx, bIdx);
        for (let i = lo; i <= hi; i++) st.selectedIds.add(visible[i].id);
      }
    } else if (ctrl) {
      if (st.selectedIds.has(id)) st.selectedIds.delete(id);
      else st.selectedIds.add(id);
      st.anchorId = id;
    } else {
      st.selectedIds.clear();
      st.selectedIds.add(id);
      st.anchorId = id;
    }
    syncDualPaneSelectionClasses(side);
  });

  listEl?.addEventListener("dblclick", (e) => {
    const row = e.target.closest(".exp-item");
    if (!row) return;
    const st = dualState[side];
    const item = st.items.find((x) => x.id === row.dataset.id);
    if (item) dualOpenItem(side, item);
  });

  listEl?.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    e.stopPropagation();
    setActiveDualPane(side);
    const st = dualState[side];
    const row = e.target.closest(".exp-item");
    if (row) {
      const id = row.dataset.id;
      if (!st.selectedIds.has(id)) {
        st.selectedIds.clear();
        st.selectedIds.add(id);
        st.anchorId = id;
        syncDualPaneSelectionClasses(side);
      }
      const item = st.items.find((x) => x.id === id);
      if (item) showDualItemContextMenu(side, e.clientX, e.clientY, item);
    } else {
      showDualBlankContextMenu(side, e.clientX, e.clientY);
    }
  });

  listEl?.addEventListener("mousedown", (e) => {
    if (isLegacyCrossCopyHidden()) return;
    if (e.button !== 0 || e.detail > 1) return;
    const row = e.target.closest(".exp-item");
    if (!row) return;
    const st = dualState[side];
    const id = row.dataset.id;
    if (!id || !st.email) return;

    const startX = e.clientX;
    const startY = e.clientY;
    let dragging = false;
    let cancelled = false;
    let dragIds = st.selectedIds.has(id) && st.selectedIds.size > 0 ? Array.from(st.selectedIds) : [id];
    let lastX = startX;
    let lastY = startY;
    let lastShift = e.shiftKey;
    let ghostEl = null;
    let currentTarget = null;

    const clearHighlights = () => {
      document.querySelectorAll(".dual-pane.drag-over").forEach((el) => el.classList.remove("drag-over"));
      document
        .querySelectorAll(".exp-item.drop-folder-target, .crumb-btn.drop-folder-target")
        .forEach((el) => el.classList.remove("drop-folder-target"));
    };

    const resolveDropTarget = (x, y) => {
      const hit = document.elementFromPoint(x, y);
      const paneHit = hit?.closest?.(".dual-pane");
      const targetSide = paneHit?.dataset?.pane;
      if (!targetSide || targetSide === side) return null;
      const dstSt = dualState[targetSide];
      if (!dstSt || !dstSt.email) return null;

      const folderEl = hit.closest('.exp-item[data-folder="1"]');
      if (folderEl && paneHit.contains(folderEl)) {
        const fid = folderEl.dataset.id;
        const fItem = (dstSt.items || []).find((x) => x.id === fid);
        if (fItem) {
          return {
            dstSide: targetSide,
            paneEl: paneHit,
            highlightEl: folderEl,
            folder: { id: fItem.id, name: fItem.name || "Thư mục" },
          };
        }
      }

      const crumbEl = hit.closest(".crumb-btn[data-fid]");
      if (crumbEl && paneHit.contains(crumbEl)) {
        return {
          dstSide: targetSide,
          paneEl: paneHit,
          highlightEl: crumbEl,
          folder: { id: crumbEl.dataset.fid || "root", name: crumbEl.dataset.fname || "My Drive" },
        };
      }

      const cur = (dstSt.stack && dstSt.stack[dstSt.stack.length - 1]) || { id: "root", name: "My Drive" };
      return {
        dstSide: targetSide,
        paneEl: paneHit,
        highlightEl: null,
        folder: { id: cur.id || "root", name: cur.name || "My Drive" },
      };
    };

    const updateGhostAndTargets = (x, y, shiftPressed) => {
      lastX = x;
      lastY = y;
      lastShift = shiftPressed;
      if (ghostEl) {
        ghostEl.style.left = `${Math.min(window.innerWidth - 220, x + 14)}px`;
        ghostEl.style.top = `${Math.min(window.innerHeight - 64, y + 14)}px`;
      }
      clearHighlights();
      currentTarget = resolveDropTarget(x, y);
      const subEl = ghostEl?.querySelector(".ghost-sub");
      if (currentTarget) {
        currentTarget.paneEl.classList.add("drag-over");
        if (currentTarget.highlightEl) {
          currentTarget.highlightEl.classList.add("drop-folder-target");
        }
        ghostEl?.classList.toggle("is-move", shiftPressed);
        if (subEl) {
          subEl.textContent = `${shiftPressed ? "⇉ Chuyển hẳn" : "→ Chép"} vào "${currentTarget.folder.name}" · Giữ Shift = Chuyển`;
        }
      } else {
        ghostEl?.classList.remove("is-move");
        if (subEl) {
          const targetLabel = otherSide === "right" ? "Phải" : "Trái";
          subEl.textContent = `Kéo sang khung ${targetLabel} để thả · Esc để huỷ`;
        }
      }
    };

    const onMove = (mv) => {
      if (cancelled) return;
      if (!dragging && Math.hypot(mv.clientX - startX, mv.clientY - startY) < 6) return;
      if (!dragging) {
        dragging = true;
        if (!st.selectedIds.has(id)) {
          st.selectedIds.clear();
          st.selectedIds.add(id);
          st.anchorId = id;
          syncDualPaneSelectionClasses(side);
          dragIds = [id];
        }
        listEl.querySelectorAll(".exp-item").forEach((el) => {
          if (dragIds.includes(el.dataset.id)) el.classList.add("dragging-source");
        });
        const firstItem = (st.items || []).find((x) => x.id === dragIds[0]);
        const titleText =
          dragIds.length > 1
            ? `📦 ${dragIds.length} mục đã chọn`
            : `${firstItem?.is_folder ? "📁" : "📄"} ${firstItem?.name || "1 mục"}`;
        ghostEl = document.createElement("div");
        ghostEl.className = "dual-drag-ghost";
        ghostEl.innerHTML = `<div class="ghost-main">${escapeHtml(titleText)}</div><div class="ghost-sub"></div>`;
        document.body.appendChild(ghostEl);
      }
      updateGhostAndTargets(mv.clientX, mv.clientY, mv.shiftKey);
    };

    const onKey = (kv) => {
      if (!dragging) return;
      if (kv.key === "Escape") {
        cleanup(false);
        return;
      }
      if (kv.key === "Shift") {
        updateGhostAndTargets(lastX, lastY, kv.shiftKey);
      }
    };

    const cleanup = (commitDrop, shiftAtDrop = lastShift) => {
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", onUp);
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("keyup", onKey);
      window.removeEventListener("blur", onBlur);
      clearHighlights();
      listEl.querySelectorAll(".exp-item.dragging-source").forEach((el) => el.classList.remove("dragging-source"));
      if (ghostEl) {
        ghostEl.remove();
        ghostEl = null;
      }
      if (dragging) {
        dualJustDragged = true;
        setTimeout(() => {
          dualJustDragged = false;
        }, 40);
      }
      const dropInfo = commitDrop && !cancelled ? currentTarget : null;
      cancelled = true;
      currentTarget = null;
      if (dropInfo) {
        startDualTransfer(side, dropInfo.dstSide, shiftAtDrop ? "move" : "copy", dragIds, dropInfo.folder);
      }
    };

    const onUp = (upEv) => {
      if (dragging && !cancelled) {
        updateGhostAndTargets(upEv.clientX, upEv.clientY, upEv.shiftKey);
      }
      cleanup(true, upEv.shiftKey);
    };

    const onBlur = () => cleanup(false);

    document.addEventListener("mousemove", onMove);
    document.addEventListener("mouseup", onUp);
    document.addEventListener("keydown", onKey);
    document.addEventListener("keyup", onKey);
    window.addEventListener("blur", onBlur);
  });

  const paneEl = $(dom.pane);
  paneEl?.addEventListener("dragenter", (e) => {
    const types = Array.from(e.dataTransfer?.types || []);
    if (types.includes("Files")) {
      paneEl.classList.add("drag-over");
      updateOsDropTarget(side, true);
    }
  });
  paneEl?.addEventListener("dragover", (e) => {
    const types = Array.from(e.dataTransfer?.types || []);
    if (types.includes("Files")) {
      e.preventDefault();
      paneEl.classList.add("drag-over");
      updateOsDropTarget(side);
    }
  });
  paneEl?.addEventListener("dragleave", (e) => {
    if (!paneEl.contains(e.relatedTarget)) {
      paneEl.classList.remove("drag-over");
    }
  });
  paneEl?.addEventListener("drop", () => {
    paneEl.classList.remove("drag-over");
    lastOsDropTargetKey = "";
  });
});

$("dualViewModeBtn")?.addEventListener("click", () => {
  dualViewMode = dualViewMode === "grid" ? "list" : "grid";
  syncDualViewModeBtn();
  persistUiState({ exp_dual_view_mode: dualViewMode });
  renderDualPane("left");
  renderDualPane("right");
});

$("dualCopyL2RBtn")?.addEventListener("click", () => startDualTransfer("left", "right", "copy"));
$("dualMoveL2RBtn")?.addEventListener("click", () => startDualTransfer("left", "right", "move"));
$("dualCopyR2LBtn")?.addEventListener("click", () => startDualTransfer("right", "left", "copy"));
$("dualMoveR2LBtn")?.addEventListener("click", () => startDualTransfer("right", "left", "move"));

syncDriveLinkButtonVisibility();
applyLegacyCrossCopyVisibility();
$("dualOpenDriveLinkBtn")?.addEventListener("click", async () => {
  const res = await window.pywebview.api.gallery_open_drivelink?.();
  if (res && !res.ok && !res.cancelled && res.error) {
    alert(res.error);
  }
});

$("dualSwapBtn")?.addEventListener("click", () => {
  const prevL = {
    email: dualState.left.email,
    stack: [...dualState.left.stack],
    items: [...dualState.left.items],
    selectedIds: new Set(dualState.left.selectedIds),
    anchorId: dualState.left.anchorId,
    query: dualState.left.query,
    loaded: dualState.left.loaded,
  };
  const prevR = {
    email: dualState.right.email,
    stack: [...dualState.right.stack],
    items: [...dualState.right.items],
    selectedIds: new Set(dualState.right.selectedIds),
    anchorId: dualState.right.anchorId,
    query: dualState.right.query,
    loaded: dualState.right.loaded,
  };
  Object.assign(dualState.left, prevR);
  Object.assign(dualState.right, prevL);
  lastOsDropTargetKey = "";
  if ($("dualLeftSearch")) $("dualLeftSearch").value = dualState.left.query || "";
  if ($("dualRightSearch")) $("dualRightSearch").value = dualState.right.query || "";
  persistUiState({
    exp_dual_left_account: dualState.left.email || "",
    exp_dual_right_account: dualState.right.email || "",
  });
  syncDualAccountSelects();
  renderDualPane("left");
  renderDualPane("right");
});

window.pauseTransfer = async (id) => window.pywebview.api.transfer_pause(id);
window.resumeTransfer = async (id) => window.pywebview.api.transfer_resume(id);
window.prioritizeTransfer = async (id, preempt = false) =>
  window.pywebview.api.transfer_prioritize(id, Boolean(preempt));
window.retryTransfer = async (id) => window.pywebview.api.transfer_retry_failed(id);
window.cancelTransfer = async (id) => window.pywebview.api.transfer_cancel(id);

const TRANSFER_DRAWER_OPTS = {
  activeKey: "transferring",
  activeLabel: "Đang chuyển",
  folderBtnLabel: "☁ Mở thư mục đích",
  folderAction: "open-dest",
  loadMoreAction: "load-more",
  byteField: "transferred",
  scanningText: "Đang lập chỉ mục cây thư mục nguồn...",
};

function renderTransferJobDrawerContents(jobId) {
  renderTransferDrawerContents(`tr-drawer-${jobId}`, transferJobDrawerState, jobId, TRANSFER_DRAWER_OPTS);
}

async function refreshTransferJobDrawer(jobId, force = false) {
  if (!expandedTransferJobIds.has(jobId)) return;
  if (!transferJobDrawerState[jobId]) {
    transferJobDrawerState[jobId] = { filter: "all", query: "", limit: 150, data: null, lastFetchAt: 0 };
  }
  const st = transferJobDrawerState[jobId];
  const now = Date.now();
  if (!force && now - st.lastFetchAt < 900) return;
  st.lastFetchAt = now;
  const drawer = document.getElementById(`tr-drawer-${jobId}`);
  if (drawer && !st.data) {
    drawer.innerHTML = `<div style="font-size:12px;color:var(--text-muted);padding:4px 2px;">Đang tải danh sách file...</div>`;
  }
  try {
    const res = await window.pywebview.api.transfer_get_job_files(jobId);
    if (res && res.ok && expandedTransferJobIds.has(jobId)) {
      st.data = res;
      renderTransferJobDrawerContents(jobId);
    }
  } catch (_) {}
}

window.toggleTransferJobExpand = (jobId) => {
  const card = document.querySelector(`.job-item[data-transfer-job-id="${CSS.escape(jobId)}"]`);
  const drawer = document.getElementById(`tr-drawer-${jobId}`);
  if (expandedTransferJobIds.has(jobId)) {
    expandedTransferJobIds.delete(jobId);
    if (card) card.classList.remove("expanded");
    if (drawer) drawer.classList.add("hidden");
  } else {
    expandedTransferJobIds.add(jobId);
    if (card) card.classList.add("expanded");
    if (drawer) drawer.classList.remove("hidden");
    refreshTransferJobDrawer(jobId, true);
  }
};

window.loadMoreTransferJobFiles = (jobId) => {
  if (!transferJobDrawerState[jobId]) return;
  transferJobDrawerState[jobId].limit = (transferJobDrawerState[jobId].limit || 150) + 200;
  renderTransferJobDrawerContents(jobId);
};

window.openTransferDestFolder = (jobId) => {
  const job = latestTransferJobsMap[jobId];
  if (!job) return;
  const dstEmail = job.dst_email || "";
  const normDst = normalizeAcctEmail(dstEmail);
  const available = typeof getAvailableDualAccounts === "function" ? getAvailableDualAccounts() : [];
  if (normDst && !available.some((a) => normalizeAcctEmail(a?.email) === normDst)) {
    window.PhotoDriveHooks?.showToast?.(`Tài khoản ${dstEmail} không còn được kết nối.`, "warn");
    return;
  }
  const targetId = job.dst_folder_id || "root";
  const targetName = job.dst_folder_name || "My Drive";
  if (expLayoutMode !== "dual") applyExplorerLayout("dual", true);
  const pane = dualState.right.email === dstEmail ? "right" : dualState.left.email === dstEmail ? "left" : "right";
  dualState[pane].email = dstEmail;
  dualState[pane].stack = targetId === "root" ? [{ id: "root", name: "My Drive" }] : [{ id: "root", name: "My Drive" }, { id: targetId, name: targetName }];
  syncDualAccountSelects();
  switchTab("explorer", true);
  loadDualPane(pane);
};

$("clearTransferDoneBtn")?.addEventListener("click", async () => {
  await window.pywebview.api.transfer_clear_completed();
});

function formatTransferJobMeta(job) {
  if (job.status === "queued") return { text: `Đang chờ: ${job.src_email} → ${job.dst_email}`, cls: "job-meta" };
  if (job.status === "preparing") {
    return { text: `Đang lập chỉ mục ${job.total_files || 0} mục...`, cls: "job-meta" };
  }
  if (job.status === "running" || job.status === "paused") {
    const verb = job.status === "paused" ? "Tạm dừng · " : "";
    const spd = formatSpeed(job.speed_bps);
    const eta = job.status !== "paused" ? formatEtaLabel(resolveJobEtaSec(job, job.transferred_bytes)) : "";
    const modeTag =
      job.stream_bridge_count > 0 && !job.server_copy_count
        ? " · 🌐 Qua máy"
        : job.server_copy_count > 0
          ? " · ⚡ Server"
          : "";
    return {
      text: `${verb}${job.percent}% · ${job.completed_files}/${job.total_files} file · ${formatBytes(job.transferred_bytes)} / ${formatBytes(job.total_bytes)}${spd ? ` · ${spd}` : ""}${modeTag}${eta ? ` · ${eta}` : ""}`,
      cls: "job-meta",
    };
  }
  if (job.status === "done") {
    const skippedNote = job.skipped_files > 0 ? ` · bỏ qua ${job.skipped_files} trùng` : "";
    const errNote = job.failed_files > 0 ? ` · ${job.failed_files} lỗi` : "";
    const modeWord = job.mode === "move" ? "Đã chuyển" : "Đã chép";
    return {
      text: `${modeWord} ${job.completed_files}/${job.total_files} file → ${job.dst_folder_name} (${job.dst_email})${skippedNote}${errNote} · ${formatDuration(job.elapsed_sec)}`,
      cls: job.failed_files > 0 ? "job-meta error-text" : "job-meta done-text",
    };
  }
  if (job.status === "cancelled") return { text: "Đã huỷ chuyển dữ liệu", cls: "job-meta" };
  return { text: job.error_message || "Lỗi chuyển dữ liệu", cls: "job-meta error-text" };
}

function renderTransferJobs(jobs) {
  const wrap = $("transferQueueWrap");
  const list = $("transferJobList");
  if (!wrap || !list) return;
  const arr = Array.isArray(jobs) ? jobs : [];
  latestTransferJobsMap = {};
  arr.forEach((j) => {
    latestTransferJobsMap[j.job_id] = j;
  });

  if (!arr.length) {
    lastTransferJobsSig = "";
    wrap.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  if (isLegacyCrossCopyHidden()) {
    wrap.classList.add("hidden");
  } else {
    wrap.classList.remove("hidden");
  }

  const sig = arr.map((j) => `${j.job_id}:${j.status}:${j.failed_files || 0}`).join("|");
  if (sig === lastTransferJobsSig) {
    arr.forEach((job) => {
      const card = list.querySelector(`.job-item[data-transfer-job-id="${CSS.escape(job.job_id)}"]`);
      if (!card) return;
      const meta = formatTransferJobMeta(job);
      const metaEl = card.querySelector(".job-meta");
      if (metaEl) {
        metaEl.textContent = meta.text;
        metaEl.className = meta.cls;
        metaEl.title = meta.text;
      }
      const fillEl = card.querySelector(".progress-fill");
      if (fillEl) fillEl.style.width = `${job.percent}%`;
      if (expandedTransferJobIds.has(job.job_id)) {
        refreshTransferJobDrawer(job.job_id, false);
      }
    });
    return;
  }
  lastTransferJobsSig = sig;

  const hasOtherActiveTr = arr.some((j) => ["preparing", "running"].includes(j.status));
  list.innerHTML = arr
    .map((job) => {
      const isRunning = ["queued", "preparing", "running"].includes(job.status);
      const isPaused = job.status === "paused";
      const isExp = expandedTransferJobIds.has(job.job_id);
      let iconClass = "active";
      let iconChar = "⇄";
      if (job.status === "done") {
        iconClass = "done";
        iconChar = "✓";
      } else if (job.status === "cancelled" || isPaused) {
        iconClass = "cancelled";
        iconChar = isPaused ? "❚❚" : "!";
      } else if (job.status === "error") {
        iconClass = "error";
        iconChar = "✕";
      }
      const meta = formatTransferJobMeta(job);
      const bar =
        isRunning || isPaused
          ? `<div class="progress-track"><div class="progress-fill" style="width:${job.percent}%"></div></div>`
          : "";
      const jidEsc = escapeHtml(job.job_id);
      const canPrio = job.status === "queued" || isPaused;
      const prioBtns = canPrio
        ? `<button class="btn-prioritize" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="0">⬆ Lên đầu</button>` +
          (hasOtherActiveTr
            ? `<button class="btn-prioritize" data-action="prioritize" data-job-id="${jidEsc}" data-preempt="1">⚡ Chạy ngay</button>`
            : "")
        : "";
      let actions = "";
      if (isRunning) {
        actions = `${prioBtns}<button class="btn-pause" data-action="pause" data-job-id="${jidEsc}">⏸ Tạm dừng</button><button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ</button>`;
      } else if (isPaused) {
        actions = `${prioBtns}<button class="btn-resume" data-action="resume" data-job-id="${jidEsc}">▶ Tiếp tục</button><button class="btn-cancel" data-action="cancel" data-job-id="${jidEsc}">✕ Huỷ</button>`;
      } else if (job.can_retry_failed) {
        actions = `<button class="btn-resume" data-action="retry" data-job-id="${jidEsc}">↻ Thử lại lỗi</button>`;
      }
      return `
        <div class="job-item ${isExp ? "expanded" : ""}" data-transfer-job-id="${jidEsc}">
          <div class="job-item-head" data-action="toggle" data-job-id="${jidEsc}" title="Bấm để xem danh sách file đã/đang chuyển">
            <span class="job-chevron">▶</span>
            <div class="job-status-icon ${iconClass}">${iconChar}</div>
            <div class="job-info">
              <div class="job-title">${escapeHtml(job.title || `${job.src_email} → ${job.dst_email}`)}</div>
              <div class="${meta.cls}" title="${escapeHtml(meta.text)}">${escapeHtml(meta.text)}</div>
              ${bar}
            </div>
            <div class="job-actions">${actions}</div>
          </div>
          <div class="job-files-drawer ${isExp ? "" : "hidden"}" id="tr-drawer-${jidEsc}"></div>
        </div>`;
    })
    .join("");

  arr.forEach((job) => {
    if (expandedTransferJobIds.has(job.job_id)) {
      refreshTransferJobDrawer(job.job_id, true);
    }
  });
}

bindJobListActions($("transferJobList"), {
  toggle: (id) => window.toggleTransferJobExpand(id),
  prioritize: (id, el) => window.prioritizeTransfer(id, el.dataset.preempt === "1"),
  pause: (id) => window.pauseTransfer(id),
  cancel: (id) => window.cancelTransfer(id),
  resume: (id) => window.resumeTransfer(id),
  retry: (id) => window.retryTransfer(id),
  "open-dest": (id) => window.openTransferDestFolder(id),
  "load-more": (id) => window.loadMoreTransferJobFiles(id),
});

if (window.pywebview && window.pywebview.api) {
  init();
} else {
  window.addEventListener("pywebviewready", init);
}
