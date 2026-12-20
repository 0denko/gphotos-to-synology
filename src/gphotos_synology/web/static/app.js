(() => {
  const $ = (id) => document.getElementById(id);

  // Supports direct mode (http://nas:8765/) and Synology DSM 7 CGI mode
  // (/webman/3rdparty/gphotos-migrator/proxy.cgi?p=/api/...)
  const IS_CGI_PROXY = window.location.pathname.endsWith(".cgi");
  const BASE_PATH = window.location.pathname.endsWith("/")
    ? window.location.pathname
    : `${window.location.pathname}/`;

  const urlFor = (relPath) => {
    const clean = relPath.replace(/^\/+/, "");
    if (!IS_CGI_PROXY) {
      return `${BASE_PATH}${clean}`;
    }
    const qIdx = clean.indexOf("?");
    const subPath = "/" + (qIdx >= 0 ? clean.slice(0, qIdx) : clean);
    const extraQs = qIdx >= 0 ? clean.slice(qIdx + 1) : "";
    const base = `${window.location.pathname}?p=${encodeURIComponent(subPath)}`;
    return extraQs ? `${base}&${extraQs}` : base;
  };

  let activeProfileId = "default";
  let profilesCache = [];
  let isPaused = false;
  let toastTimer = null;

  // Theme management (DSM Light default, Dark & Follow System persisted in localStorage)
  const UI_THEME_KEY = "gphotos_ui_theme";
  let currentEffectiveTheme = "light";
  function applyUiTheme(mode) {
    const clean = mode === "dark" || mode === "system" ? mode : "light";
    let effective = clean;
    if (clean === "system") {
      try {
        effective =
          window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
            ? "dark"
            : "light";
      } catch {
        effective = "light";
      }
    }
    currentEffectiveTheme = effective;
    if (document.documentElement) {
      if (effective === "dark") {
        document.documentElement.setAttribute("data-theme", "dark");
      } else {
        document.documentElement.removeAttribute("data-theme");
      }
    }
    const sel = $("ui-theme-select");
    if (sel && sel.value !== clean) {
      sel.value = clean;
    }
    const toggleBtn = $("btn-theme-toggle");
    if (toggleBtn) {
      toggleBtn.textContent = effective === "dark" ? "Light" : "Dark";
      toggleBtn.title = effective === "dark" ? "Switch to DSM Light theme" : "Switch to Dark theme";
    }
  }
  try {
    applyUiTheme(window.localStorage ? window.localStorage.getItem(UI_THEME_KEY) || "light" : "light");
  } catch {
    applyUiTheme("light");
  }
  const themeSelectEl = $("ui-theme-select");
  if (themeSelectEl) {
    themeSelectEl.addEventListener("change", () => {
      const val = themeSelectEl.value || "light";
      try {
        if (window.localStorage) window.localStorage.setItem(UI_THEME_KEY, val);
      } catch {
        // Ignore storage errors
      }
      applyUiTheme(val);
    });
  }
  const themeToggleBtn = $("btn-theme-toggle");
  if (themeToggleBtn) {
    themeToggleBtn.addEventListener("click", () => {
      const next = currentEffectiveTheme === "dark" ? "light" : "dark";
      try {
        if (window.localStorage) window.localStorage.setItem(UI_THEME_KEY, next);
      } catch {
        // Ignore storage errors
      }
      applyUiTheme(next);
    });
  }

  async function withButtonLoading(btn, loadingText, fn) {
    if (!btn) return fn();
    const prevText = btn.textContent;
    btn.disabled = true;
    btn.classList.add("is-loading");
    if (loadingText) btn.textContent = loadingText;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.classList.remove("is-loading");
      btn.textContent = prevText;
    }
  }

  function formatDuration(totalSeconds) {
    if (totalSeconds === null || totalSeconds === undefined || !Number.isFinite(Number(totalSeconds))) {
      return "--";
    }
    const secs = Math.max(0, Math.round(Number(totalSeconds)));
    if (secs < 60) return `${secs}s`;
    if (secs < 3600) {
      const m = Math.floor(secs / 60);
      const s = secs % 60;
      return s > 0 ? `${m}m ${s}s` : `${m}m`;
    }
    if (secs < 86400) {
      const h = Math.floor(secs / 3600);
      const m = Math.floor((secs % 3600) / 60);
      return m > 0 ? `${h}h ${m}m` : `${h}h`;
    }
    const d = Math.floor(secs / 86400);
    const h = Math.floor((secs % 86400) / 3600);
    return h > 0 ? `${d}d ${h}h` : `${d}d`;
  }

  // Reusable DSM confirmation modal for destructive/irreversible actions (Issue #32)
  let activeConfirmResolve = null;
  function closeConfirmModal(accepted) {
    const modal = $("confirm-modal");
    if (modal) modal.classList.add("hidden");
    const resolve = activeConfirmResolve;
    activeConfirmResolve = null;
    if (typeof resolve === "function") resolve(Boolean(accepted));
  }

  function confirmAction({
    title = "Confirm Action",
    objectText = "",
    consequence = "",
    reversible = false,
    confirmLabel = "Confirm",
    danger = true,
  } = {}) {
    const modal = $("confirm-modal");
    if (!modal) return Promise.resolve(true);
    if (activeConfirmResolve) closeConfirmModal(false);
    const titleEl = $("confirm-modal-title");
    const revEl = $("confirm-modal-reversibility");
    const objEl = $("confirm-modal-object");
    const consEl = $("confirm-modal-consequence");
    const okBtn = $("btn-confirm-ok");
    if (titleEl) titleEl.textContent = title;
    if (revEl) {
      revEl.textContent = reversible ? "Reversible" : "Irreversible";
      revEl.className = "pill " + (reversible ? "pill-muted" : "pill-err");
    }
    if (objEl) objEl.textContent = objectText;
    if (consEl) consEl.textContent = consequence;
    if (okBtn) {
      okBtn.textContent = confirmLabel;
      okBtn.className = "btn " + (danger ? "btn-danger" : "btn-primary");
    }
    modal.classList.remove("hidden");
    return new Promise((resolve) => {
      activeConfirmResolve = resolve;
    });
  }

  if ($("btn-confirm-ok")) {
    $("btn-confirm-ok").addEventListener("click", () => closeConfirmModal(true));
  }
  if ($("btn-confirm-cancel")) {
    $("btn-confirm-cancel").addEventListener("click", () => closeConfirmModal(false));
  }
  if ($("btn-confirm-cancel-x")) {
    $("btn-confirm-cancel-x").addEventListener("click", () => closeConfirmModal(false));
  }
  if ($("confirm-modal")) {
    $("confirm-modal").addEventListener("click", (e) => {
      if (e.target === $("confirm-modal")) closeConfirmModal(false);
    });
  }

  let toastIsRetryHint = false;

  function showToast(message, isError = false, isRetryHint = false) {
    const el = $("toast");
    el.textContent = message;
    el.style.borderLeftColor = isError ? "var(--danger)" : "var(--primary)";
    el.classList.remove("hidden");
    toastIsRetryHint = Boolean(isRetryHint);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.classList.add("hidden");
      toastIsRetryHint = false;
    }, isRetryHint ? 6000 : 4500);
  }

  function hideToastIfRetry() {
    if (!toastIsRetryHint) return;
    const el = $("toast");
    if (el) el.classList.add("hidden");
    clearTimeout(toastTimer);
    toastIsRetryHint = false;
  }

  function formatBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    let val = bytes;
    while (val >= 1024 && i < units.length - 1) {
      val /= 1024;
      i++;
    }
    return `${val.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function formatTime(iso) {
    if (!iso) return "--";
    try {
      return new Date(iso).toLocaleString();
    } catch {
      return iso;
    }
  }

  function escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function getDsmSynoToken() {
    if (!IS_CGI_PROXY) return "";
    try {
      const sess =
        (window.parent && window.parent.SYNO && window.parent.SYNO.SDS && window.parent.SYNO.SDS.Session) ||
        (window.SYNO && window.SYNO.SDS && window.SYNO.SDS.Session) ||
        null;
      const fromSess = sess && (sess.SynoToken || sess.synoToken);
      if (typeof fromSess === "string" && fromSess.trim()) {
        return fromSess.trim();
      }
    } catch {
      // Ignore cross-origin parent access errors
    }
    try {
      const qs = new URLSearchParams(window.location.search || "");
      const fromUrl = qs.get("syno_token") || qs.get("SynoToken") || "";
      if (fromUrl.trim()) return fromUrl.trim();
    } catch {
      // Ignore malformed query strings
    }
    return "";
  }

  function getDsmUserHint() {
    if (!IS_CGI_PROXY) return "";
    try {
      const sess =
        (window.parent && window.parent.SYNO && window.parent.SYNO.SDS && window.parent.SYNO.SDS.Session) ||
        (window.SYNO && window.SYNO.SDS && window.SYNO.SDS.Session) ||
        null;
      const fromSess = sess && (sess.user || sess.account || sess.username);
      if (typeof fromSess === "string" && fromSess.trim()) {
        return fromSess.trim();
      }
    } catch {
      // Ignore cross-origin parent access errors
    }
    try {
      const qs = new URLSearchParams(window.location.search || "");
      const fromUrl = qs.get("dsm_user") || "";
      if (fromUrl.trim()) return fromUrl.trim();
    } catch {
      // Ignore malformed query strings
    }
    return "";
  }

  let authSelfHealTriggered = false;
  function attemptCgiAuthSelfHeal() {
    if (!IS_CGI_PROXY || authSelfHealTriggered) return;
    try {
      const storageKey = "gphotos_403_heal_ts";
      const now = Date.now();
      const last =
        typeof sessionStorage !== "undefined" ? Number(sessionStorage.getItem(storageKey) || 0) : 0;
      if (last && now - last < 30000) return;
      if (typeof sessionStorage !== "undefined") {
        sessionStorage.setItem(storageKey, String(now));
      }
      authSelfHealTriggered = true;
      const params = [];
      const user = getDsmUserHint();
      if (user) params.push(`dsm_user=${encodeURIComponent(user)}`);
      const tok = getDsmSynoToken();
      if (tok) params.push(`syno_token=${encodeURIComponent(tok)}`);
      const target = params.length
        ? `${window.location.pathname}?${params.join("&")}`
        : window.location.pathname;
      if (window.location && typeof window.location.replace === "function") {
        window.location.replace(target);
      } else if (window.location && typeof window.location.reload === "function") {
        window.location.reload();
      }
    } catch {
      // Ignore in non-browser test environments
    }
  }

  function isTransientFetchError(err) {
    if (!err) return false;
    if (err.isTransient) return true;
    const name = String(err.name || "");
    const msg = String(err.message || "").toLowerCase();
    return (
      name === "AbortError" ||
      name === "TimeoutError" ||
      msg.includes("abort") ||
      msg.includes("timed out") ||
      msg.includes("failed to fetch") ||
      msg.includes("networkerror") ||
      msg.includes("load failed")
    );
  }

  async function apiFetch(url, options = {}) {
    const {
      headers: customHeaders,
      timeoutMs = 25000,
      retries,
      ...restOptions
    } = options;
    const method = String(restOptions.method || "GET").toUpperCase();
    const maxRetries = typeof retries === "number" ? retries : method === "GET" ? 2 : 0;
    const synoToken = getDsmSynoToken();
    const dsmUserHint = getDsmUserHint();
    const baseHeaders = {
      "Content-Type": "application/json",
      "X-Profile-Id": activeProfileId,
      "X-Requested-With": "XMLHttpRequest",
    };
    if (synoToken) {
      baseHeaders["X-SYNO-TOKEN"] = synoToken;
    }
    if (dsmUserHint) {
      baseHeaders["X-DSM-User-Hint"] = dsmUserHint;
    }

    let lastErr = null;
    for (let attempt = 0; attempt <= maxRetries; attempt++) {
      let controller = null;
      let timer = null;
      if (typeof AbortController !== "undefined" && !restOptions.signal && timeoutMs > 0) {
        controller = new AbortController();
        timer = setTimeout(() => controller.abort(), timeoutMs);
      }
      try {
        const resp = await fetch(urlFor(url), {
          ...restOptions,
          ...(controller ? { signal: controller.signal } : {}),
          headers: {
            ...baseHeaders,
            ...(customHeaders || {}),
          },
        });
        let data = {};
        let rawText = "";
        if (typeof resp.text === "function") {
          rawText = await resp.text().catch(() => "");
          if (rawText) {
            try {
              data = JSON.parse(rawText);
            } catch {
              data = {};
            }
          }
        } else if (typeof resp.json === "function") {
          data = await resp.json().catch(() => ({}));
        }
        if (!resp.ok) {
          if (resp.status === 403 && IS_CGI_PROXY) {
            attemptCgiAuthSelfHeal();
          }
          const hdrErr =
            resp.headers && typeof resp.headers.get === "function"
              ? resp.headers.get("X-GPhotos-Auth-Error") || ""
              : "";
          const hdrSummary =
            resp.headers && typeof resp.headers.get === "function"
              ? resp.headers.get("X-GPhotos-Auth-Summary") || ""
              : "";
          const authCode = (data && data.auth_error) || hdrErr || "";
          const authSummary = (data && data.auth_summary) || hdrSummary || "";
          let errMsg = (data && data.detail) || "";
          if (!errMsg) {
            const isHtml = /^\s*</.test(rawText);
            if (rawText && !isHtml && rawText.length <= 240) {
              errMsg = rawText.trim();
            } else if (resp.status === 403 && isHtml) {
              errMsg = "Request failed (403 — DSM proxy returned HTML instead of JSON)";
            } else {
              errMsg = `Request failed (${resp.status})`;
            }
          }
          if (authCode && !errMsg.includes(authCode)) {
            errMsg = `${errMsg} [${authCode}]`;
          }
          if (authSummary && !errMsg.includes(authSummary)) {
            errMsg = `${errMsg} (${authSummary})`;
          }
          const httpErr = new Error(errMsg);
          httpErr.status = resp.status;
          if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
            httpErr.isTransient = true;
          }
          throw httpErr;
        }
        return data;
      } catch (err) {
        let wrapped = err;
        if (
          err &&
          (err.name === "AbortError" ||
            String(err.message || "").toLowerCase().includes("abort"))
        ) {
          wrapped = new Error("Request timed out while NAS disk is busy");
          wrapped.name = "TimeoutError";
          wrapped.isTransient = true;
        }
        lastErr = wrapped;
        const canRetry =
          attempt < maxRetries && !restOptions.signal && isTransientFetchError(wrapped);
        if (!canRetry) {
          throw wrapped;
        }
        await new Promise((resolve) => setTimeout(resolve, 800 * (attempt + 1)));
      } finally {
        if (timer !== null) clearTimeout(timer);
      }
    }
    throw lastErr || new Error("Request failed");
  }

  // Tab switching with aria-selected + URL hash persistence
  const VALID_TABS = new Set(["overview", "upgrades", "albums", "settings"]);
  function activateTab(tabName, updateHash = true) {
    const clean = VALID_TABS.has(tabName) ? tabName : "overview";
    document.querySelectorAll(".tab").forEach((t) => {
      const active = t.dataset.tab === clean;
      t.classList.toggle("active", active);
      if (typeof t.setAttribute === "function") {
        t.setAttribute("aria-selected", active ? "true" : "false");
      }
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${clean}`);
    });
    if (updateHash) {
      try {
        if (window.history && typeof window.history.replaceState === "function") {
          const url = `${window.location.pathname}${window.location.search}#${clean}`;
          window.history.replaceState(null, "", url);
        }
      } catch {
        // Ignore in non-browser harnesses
      }
    }
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => activateTab(btn.dataset.tab, true));
  });

  try {
    const initialHash = String((window.location && window.location.hash) || "").replace(/^#/, "");
    if (VALID_TABS.has(initialHash)) {
      activateTab(initialHash, false);
    }
  } catch {
    // Ignore hash read errors
  }

  function renderStatus(data) {
    const { progress, stats, disk } = data;
    isPaused = Boolean(data.worker_paused);

    // Worker badge
    const badge = $("worker-badge");
    const state = progress.state || "idle";
    badge.textContent = isPaused ? "Paused" : state.replace("_", " ").toUpperCase();
    badge.className = "pill " + (
      isPaused ? "pill-warn" :
      state === "error" ? "pill-err" :
      state === "idle" ? "pill-ok" : "pill-warn"
    );

    $("btn-toggle-pause").textContent = isPaused ? "Resume" : "Pause";

    // Drive badge
    const driveBadge = $("gdrive-badge");
    if (data.gdrive_connected) {
      driveBadge.textContent = "Connected";
      driveBadge.className = "pill pill-ok";
    } else if (data.gdrive_oauth_configured) {
      driveBadge.textContent = "Ready to Authorize";
      driveBadge.className = "pill pill-warn";
    } else {
      driveBadge.textContent = "Not Configured";
      driveBadge.className = "pill pill-muted";
    }

    // KPIs
    $("kpi-media").textContent = stats.total_media.toLocaleString();
    $("kpi-bytes").textContent = `${formatBytes(stats.total_bytes)} · ${stats.exif_repaired} EXIF repaired`;
    $("kpi-dups").textContent = stats.total_duplicates_skipped.toLocaleString();
    $("kpi-archives").textContent =
      `${stats.existing_nas_indexed.toLocaleString()} existing NAS indexed · ${stats.completed_archives} archives`;
    $("kpi-albums").textContent = stats.total_albums.toLocaleString();
    $("kpi-album-sync").textContent = `${stats.synced_album_items} synced · ${stats.pending_album_items} pending`;
    $("kpi-disk").textContent = `${disk.photos_free_gb} GB`;
    $("kpi-health").textContent =
      `EXIF: ${data.exiftool_available ? "ExifTool" : "Built-in"} · Drive: ${data.gdrive_connected ? "Linked" : "Local Inbox Only"}`;

    const isUnwritable = data.photos_dir_writable === false;
    $("perm-banner").classList.toggle("hidden", !isUnwritable);
    if (isUnwritable) {
      const failingPath = data.photos_dir || (data.profile && data.profile.photos_dir) || "";
      const pathEl = $("perm-banner-path");
      if (pathEl) pathEl.textContent = failingPath || "(configured photos directory)";
      const hintEl = $("perm-banner-hint");
      if (hintEl) {
        const isPersonal =
          (data.profile && data.profile.target_space === "personal") ||
          failingPath.includes("/homes/");
        hintEl.innerHTML = isPersonal
          ? "Grant <strong>Read/Write</strong> for <code>gphotos-migrator</code> on the <code>homes</code> shared folder (<strong>Control Panel → Shared Folder → homes → Permissions → System internal user</strong>) and ensure this user's home <code>Photos</code> folder inherits or includes that ACL."
          : "Open <strong>Control Panel → Shared Folder</strong>, edit <code>photo</code>, go to <strong>Permissions → System internal user</strong>, and check <strong>Read/Write</strong> for <code>gphotos-migrator</code>.";
      }
    }

    // Progress bar
    $("worker-step").textContent = progress.current_step || "Idle";
    $("last-run").textContent = `Last run: ${formatTime(progress.last_run_at)}`;
    $("next-run").textContent = `Next poll: ${formatTime(progress.next_run_at)}`;

    let pct = 0;
    let detail = "Idle";
    let indeterminate = false;
    const isItemPhase =
      (state === "indexing_nas" || state === "importing" || state === "syncing_albums" || state === "ocr") &&
      progress.total_files > 0;

    if (state === "downloading") {
      pct = progress.download_pct || 0;
      detail = `Downloading ${progress.current_archive} (${pct.toFixed(1)}%)`;
    } else if (isItemPhase) {
      pct = (progress.processed_files / progress.total_files) * 100;
      if (state === "syncing_albums") {
        const bDone = Number(progress.batch_processed || 0);
        const bTot = Number(progress.batch_total || 0);
        const batchSuffix = bTot > 0 ? ` · batch ${bDone.toLocaleString()}/${bTot.toLocaleString()}` : "";
        detail = `Album sync: ${progress.processed_files.toLocaleString()} / ${progress.total_files.toLocaleString()} (${pct.toFixed(1)}%)${batchSuffix}`;
      } else if (state === "ocr") {
        detail = `Offline OCR: ${progress.processed_files.toLocaleString()} / ${progress.total_files.toLocaleString()} (${pct.toFixed(1)}%)`;
      } else {
        const prefix = state === "indexing_nas" ? "Existing NAS index" : progress.current_archive;
        detail = `${prefix}: ${progress.processed_files.toLocaleString()} / ${progress.total_files.toLocaleString()} items`;
      }
    } else if (state === "extracting" || state === "scanning" || state === "syncing_albums" || state === "ocr") {
      indeterminate = true;
      pct = 35;
      detail = progress.current_step;
    } else if (progress.last_error) {
      detail = `Last error: ${progress.last_error}`;
    }

    const barEl = $("progress-bar");
    barEl.classList.toggle("indeterminate", indeterminate);
    barEl.style.width = `${Math.min(100, Math.max(0, pct))}%`;
    $("progress-detail").textContent = detail;

    // Live worker telemetry (rolling rate, ETA, elapsed, CPU load, active workers, throttle)
    const rateEl = $("telemetry-rate");
    const etaEl = $("telemetry-eta");
    const elapsedEl = $("telemetry-elapsed");
    const cpuEl = $("telemetry-cpu");
    const workersEl = $("telemetry-workers");
    const throttledEl = $("telemetry-throttled");

    if (rateEl) {
      const ipm = Number(progress.items_per_min || 0);
      if (isItemPhase && ipm > 0) {
        rateEl.textContent = `${ipm >= 100 ? Math.round(ipm).toLocaleString() : ipm.toFixed(1)} items/min`;
        rateEl.classList.remove("hidden");
      } else {
        rateEl.classList.add("hidden");
      }
    }
    if (etaEl) {
      const eta = progress.eta_seconds;
      if (isItemPhase && eta !== null && eta !== undefined && Number.isFinite(Number(eta))) {
        etaEl.textContent = `ETA: ${formatDuration(eta)}`;
        etaEl.classList.remove("hidden");
      } else {
        etaEl.classList.add("hidden");
      }
    }
    if (elapsedEl) {
      const elapsed = Number(progress.elapsed_seconds || 0);
      if (isItemPhase && elapsed > 0) {
        elapsedEl.textContent = `Elapsed: ${formatDuration(elapsed)}`;
        elapsedEl.classList.remove("hidden");
      } else {
        elapsedEl.classList.add("hidden");
      }
    }
    if (cpuEl) {
      const cpuPct = Number(progress.worker_cpu_pct || 0);
      const cpuCores = Number(progress.worker_cpu_cores || 0);
      cpuEl.textContent = `CPU: ${cpuPct.toFixed(1)}% (${cpuCores.toFixed(2)} cores)`;
      cpuEl.className = "pill " + (cpuPct >= 75 ? "pill-warn" : "pill-muted");
    }
    if (workersEl) {
      const activeW = Number(progress.active_index_workers || 0);
      const cfgW = Number(progress.configured_index_workers || 0);
      if (state === "indexing_nas" && cfgW > 0) {
        workersEl.textContent = `Workers: ${activeW}/${cfgW}`;
        workersEl.classList.remove("hidden");
      } else {
        workersEl.classList.add("hidden");
      }
    }
    if (throttledEl) {
      const isThrottled = (state === "indexing_nas" || state === "ocr") && Boolean(progress.index_throttled);
      const reason = progress.index_throttle_reason ? ` (${progress.index_throttle_reason})` : "";
      throttledEl.textContent = `Throttled${reason}`;
      throttledEl.classList.toggle("hidden", !isThrottled);
    }

    // Pipeline Stage Queue panel (Issues #29, #31)
    if (data.queue) {
      renderPipelineQueue(data.queue);
    }

    // Renewal banner
    $("renewal-banner").classList.toggle("hidden", !progress.renewal_reminder_due);

    // Quality upgrades quarantine badge on tab
    const qCount = stats.quarantined_count || 0;
    const upBadge = $("upgrades-tab-badge");
    upBadge.textContent = String(qCount);
    upBadge.className = "pill " + (qCount > 0 ? "pill-warn" : "pill-muted");
    upBadge.classList.toggle("hidden", qCount === 0);

    // Offline OCR status pill, actionable overview bar, & engine availability badge
    const ocrStats = stats.ocr || null;
    const ocrPill = $("ocr-status-pill");
    const ocrEnabledFlag = Boolean(data.ocr_enabled ?? ($("ocr_enabled") && $("ocr_enabled").checked));
    if (ocrPill && ocrStats && ocrStats.total > 0) {
      const done = (ocrStats.done || 0) + (ocrStats.api_only || 0) + (ocrStats.empty || 0) + (ocrStats.skipped || 0);
      ocrPill.textContent = `OCR: ${done.toLocaleString()}/${ocrStats.total.toLocaleString()} (${(ocrStats.with_text || 0).toLocaleString()} text)`;
      ocrPill.classList.remove("hidden");
    } else if (ocrPill) {
      ocrPill.classList.add("hidden");
    }

    const ocrEngineEl = $("ocr-engine-status");
    const ocrEngine = data.ocr_engine || null;
    if (ocrEngineEl && ocrEngine) {
      ocrEngineEl.textContent = ocrEngine.available ? `Engine: ${ocrEngine.engine}` : "Engine unavailable ([ocr] extra)";
      ocrEngineEl.className = "pill " + (ocrEngine.available ? "pill-ok" : "pill-warn");
      ocrEngineEl.title = ocrEngine.reason || "";
    }

    const ocrBar = $("ocr-overview-bar");
    if (ocrBar) {
      const total = (ocrStats && ocrStats.total) || 0;
      const done = ocrStats
        ? (ocrStats.done || 0) + (ocrStats.api_only || 0) + (ocrStats.empty || 0) + (ocrStats.skipped || 0)
        : 0;
      const withText = (ocrStats && ocrStats.with_text) || 0;
      const errCount = (ocrStats && ocrStats.errors) || 0;
      const enginesMap = (ocrEngine && ocrEngine.engines) || {};
      const unhealthyEngines = Object.entries(enginesMap)
        .filter(([, info]) => info && info.healthy === false)
        .map(([k]) => k);
      const showBar = total > 0 || ocrEnabledFlag || unhealthyEngines.length > 0;
      ocrBar.classList.toggle("hidden", !showBar);

      const summaryEl = $("ocr-overview-summary");
      if (summaryEl) {
        const statusLabel = ocrEnabledFlag ? "Enabled" : "Paused";
        summaryEl.textContent = `${statusLabel} · ${done.toLocaleString()}/${total.toLocaleString()} scanned · ${withText.toLocaleString()} with text`;
      }
      const errBadge = $("ocr-overview-errors");
      if (errBadge) {
        errBadge.textContent = `${errCount.toLocaleString()} error${errCount === 1 ? "" : "s"}`;
        errBadge.classList.toggle("hidden", errCount === 0);
      }
      const engWarn = $("ocr-overview-engine-warn");
      if (engWarn) {
        engWarn.textContent = unhealthyEngines.length
          ? `Engine issue: ${unhealthyEngines.join(", ")}`
          : "";
        engWarn.classList.toggle("hidden", unhealthyEngines.length === 0);
      }
      const retryBtn = $("btn-overview-retry-ocr");
      if (retryBtn) retryBtn.classList.toggle("hidden", errCount === 0);
      const toggleOcrBtn = $("btn-overview-toggle-ocr");
      if (toggleOcrBtn) {
        toggleOcrBtn.textContent = ocrEnabledFlag ? "Pause OCR" : "Enable OCR";
        toggleOcrBtn.dataset.ocrEnabled = ocrEnabledFlag ? "1" : "0";
      }
    }

    renderReadinessChecklist(data);
  }

  let readinessUserToggled = false;
  const readinessCardEl = $("readiness-card");
  if (readinessCardEl) {
    readinessCardEl.addEventListener("toggle", () => {
      if (readinessCardEl.dataset.autoToggle === "1") {
        readinessCardEl.dataset.autoToggle = "0";
        return;
      }
      readinessUserToggled = true;
    });
  }

  function renderReadinessChecklist(data) {
    const listEl = $("readiness-list");
    const badgeEl = $("readiness-summary-badge");
    const noteEl = $("readiness-summary-note");
    if (!listEl) return;

    const stats = data.stats || {};
    const disk = data.disk || {};
    const ocrEngine = data.ocr_engine || {};
    const writable = data.photos_dir_writable !== false;
    const driveLinked = Boolean(data.gdrive_connected);
    const hasArchives = Number(stats.completed_archives || 0) > 0;
    const indexedCount = Number(stats.existing_nas_indexed || 0);
    const synoApi = Boolean(data.synology_api_enabled);
    const ocrEnabled = Boolean(data.ocr_enabled);
    const ocrAvail = Boolean(ocrEngine.available);
    const freeGb = Number(disk.photos_free_gb ?? 0);
    const minGb = Number(disk.min_free_disk_gb ?? 1);
    const diskOk = freeGb >= minGb;

    const items = [
      {
        title: "1. Folder Permissions",
        status: writable ? "ok" : "err",
        badge: writable ? "Ready" : "Action Needed",
        detail: writable
          ? "Photos folder is writable by gphotos-migrator."
          : "Read-only folder — grant Read/Write in DSM Control Panel.",
      },
      {
        title: "2. Import Source",
        status: driveLinked ? "ok" : hasArchives ? "ok" : "warn",
        badge: driveLinked ? "Google Drive" : hasArchives ? "Local Inbox" : "Optional",
        detail: driveLinked
          ? "Google Drive connected for automatic Takeout polling."
          : "Using Local Inbox only. Connect Google Drive for hands-free exports.",
        actionLabel: driveLinked ? "" : "Connect Drive",
        navTab: "settings",
        navSec: "sec-gdrive",
      },
      {
        title: "3. Existing NAS Library",
        status: indexedCount > 0 ? "ok" : "warn",
        badge: indexedCount > 0 ? `${indexedCount.toLocaleString()} indexed` : "Not Indexed",
        detail:
          indexedCount > 0
            ? "Pre-existing NAS photos are indexed to prevent duplicates."
            : "Index your existing NAS photos before importing Takeout archives.",
        actionLabel: indexedCount > 0 ? "" : "Index Now",
        actionId: "btn-index-existing",
      },
      {
        title: "4. Synology Photos API",
        status: synoApi ? "ok" : "muted",
        badge: synoApi ? "Enabled" : "Optional",
        detail: synoApi
          ? "Native virtual albums & instant OCR search sync enabled."
          : "Enable in Settings for native virtual albums & mobile tags.",
        actionLabel: synoApi ? "" : "Configure API",
        navTab: "settings",
        navSec: "sec-synology",
      },
      {
        title: "5. Offline OCR Search",
        status: ocrEnabled && ocrAvail ? "ok" : ocrEnabled && !ocrAvail ? "warn" : "muted",
        badge: ocrEnabled && ocrAvail ? "Active" : ocrEnabled ? "Engine Missing" : "Off",
        detail:
          ocrEnabled && ocrAvail
            ? "Scanning documents & receipts offline for Synology Photos search."
            : ocrEnabled
            ? "OCR is enabled, but the RapidOCR engine is unavailable."
            : "Opt-in offline text recognition for receipts & documents.",
        actionLabel: ocrEnabled ? "" : "Enable OCR",
        navTab: "settings",
        navSec: "sec-ocr",
      },
      {
        title: "6. Space & Deduplication",
        status: diskOk ? "ok" : "err",
        badge: diskOk ? `${freeGb} GB free` : "Low Space",
        detail: diskOk
          ? "Disk guard healthy. Run a dry-run dedup plan anytime to reclaim space."
          : `Below ${minGb} GB safety guard — free space before importing.`,
        actionLabel: "Dedup Plan",
        navTab: "upgrades",
      },
    ];

    const readyCount = items.filter((it) => it.status === "ok").length;
    const coreReady = writable && diskOk && (indexedCount > 0 || driveLinked || hasArchives);

    if (badgeEl) {
      badgeEl.textContent = coreReady ? `${readyCount}/${items.length} Ready` : "Setup Needed";
      badgeEl.className = "pill " + (coreReady ? "pill-ok" : "pill-warn");
    }
    if (noteEl) {
      noteEl.textContent = coreReady
        ? "Core pipeline is ready — click to expand or review optional features."
        : "Complete the highlighted steps below to start unattended migration.";
    }
    if (readinessCardEl && !readinessUserToggled) {
      const shouldBeOpen = !coreReady;
      if (readinessCardEl.open !== shouldBeOpen) {
        readinessCardEl.dataset.autoToggle = "1";
        readinessCardEl.open = shouldBeOpen;
      }
    }

    listEl.innerHTML = items
      .map((it) => {
        const pillCls =
          it.status === "ok"
            ? "pill-ok"
            : it.status === "err"
            ? "pill-err"
            : it.status === "warn"
            ? "pill-warn"
            : "pill-muted";
        const actionBtn = it.actionLabel
          ? `<button type="button" class="btn btn-sm btn-secondary readiness-action" ${
              it.navTab ? `data-nav-tab="${escapeHtml(it.navTab)}"` : ""
            } ${it.navSec ? `data-nav-sec="${escapeHtml(it.navSec)}"` : ""} ${
              it.actionId ? `data-trigger-id="${escapeHtml(it.actionId)}"` : ""
            }>${escapeHtml(it.actionLabel)}</button>`
          : "";
        return `
          <div class="readiness-item is-${it.status}">
            <div class="readiness-item-head">
              <span>${escapeHtml(it.title)}</span>
              <span class="pill ${pillCls}">${escapeHtml(it.badge)}</span>
            </div>
            <div class="readiness-item-detail">${escapeHtml(it.detail)}</div>
            ${actionBtn}
          </div>
        `;
      })
      .join("");
  }

  const readinessListEl = $("readiness-list");
  if (readinessListEl) {
    readinessListEl.addEventListener("click", (e) => {
      const btn = e.target && e.target.closest ? e.target.closest(".readiness-action") : null;
      if (!btn) return;
      const triggerId = btn.dataset.triggerId;
      if (triggerId && $(triggerId)) {
        $(triggerId).click();
        return;
      }
      const tabName = btn.dataset.navTab;
      if (tabName) {
        activateTab(tabName);
      }
      const secId = btn.dataset.navSec;
      if (secId && $(secId) && typeof $(secId).scrollIntoView === "function") {
        setTimeout(() => $(secId).scrollIntoView({ behavior: "smooth", block: "start" }), 60);
      }
    });
  }

  function renderPipelineQueue(queue) {
    const listEl = $("pipeline-queue-list");
    const prioSel = $("queue-priority-select");
    const toggleAlbBtn = $("btn-toggle-album-sync");
    if (prioSel && queue.priority && prioSel.value !== queue.priority) {
      prioSel.value = queue.priority;
    }
    if (toggleAlbBtn) {
      const albPaused = Boolean(queue.album_sync_paused);
      toggleAlbBtn.textContent = albPaused ? "Resume Album Sync" : "Pause Album Sync";
      toggleAlbBtn.dataset.albumPaused = albPaused ? "1" : "0";
    }
    if (!listEl) return;
    const stages = Array.isArray(queue.stages) ? queue.stages : [];
    listEl.innerHTML = stages
      .map((s) => {
        const st = String(s.state || "idle");
        const pillCls =
          st === "running"
            ? "pill-warn"
            : st === "done"
            ? "pill-ok"
            : st === "paused"
            ? "pill-warn"
            : "pill-muted";
        const isRunning = st === "running";
        const done = Number(s.done || 0);
        const total = Number(s.total || 0);
        const pctStr = total > 0 ? ` (${Math.min(100, (done / total) * 100).toFixed(1)}%)` : "";
        const countStr = total > 0 ? `${done.toLocaleString()}/${total.toLocaleString()}${pctStr}` : "--";
        const batchStr =
          Number(s.batch_total || 0) > 0
            ? ` · batch ${Number(s.batch_done || 0).toLocaleString()}/${Number(s.batch_total || 0).toLocaleString()}`
            : "";
        const rateStr = Number(s.rate_per_min || 0) > 0 ? ` · ${Number(s.rate_per_min).toFixed(1)}/min` : "";
        const etaStr =
          s.eta_seconds !== null && s.eta_seconds !== undefined && isRunning
            ? ` · ETA ${formatDuration(s.eta_seconds)}`
            : "";
        const elapsedStr =
          Number(s.elapsed_seconds || 0) > 0 && isRunning ? ` · ${formatDuration(s.elapsed_seconds)}` : "";
        const errBadge =
          Number(s.errors || 0) > 0
            ? `<span class="pill pill-err">${Number(s.errors).toLocaleString()} err</span>`
            : "";
        const reasonStr = s.waiting_reason ? `<span class="muted">${escapeHtml(s.waiting_reason)}</span>` : "";
        return `
          <div class="queue-stage-row ${isRunning ? "is-running" : ""}">
            <div class="queue-stage-left">
              <strong>${escapeHtml(s.label)}</strong>
              <span class="pill ${pillCls}">${escapeHtml(st.toUpperCase())}</span>
              ${errBadge}
            </div>
            <div class="queue-stage-meta">
              <span>${countStr}${batchStr}${rateStr}${etaStr}${elapsedStr}</span>
              ${reasonStr}
            </div>
          </div>`;
      })
      .join("");
  }

  const queuePrioritySelect = $("queue-priority-select");
  if (queuePrioritySelect) {
    queuePrioritySelect.addEventListener("change", async () => {
      try {
        const res = await apiFetch("/api/actions/queue-control", {
          method: "POST",
          body: JSON.stringify({ priority: queuePrioritySelect.value }),
        });
        if (res && res.queue) renderPipelineQueue(res.queue);
        showToast(`Pipeline priority set to ${queuePrioritySelect.value.replace("_", " ")}.`);
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  const toggleAlbumSyncBtn = $("btn-toggle-album-sync");
  if (toggleAlbumSyncBtn) {
    toggleAlbumSyncBtn.addEventListener("click", async () => {
      const nextPaused = toggleAlbumSyncBtn.dataset.albumPaused !== "1";
      try {
        const res = await apiFetch("/api/actions/queue-control", {
          method: "POST",
          body: JSON.stringify({ album_sync_paused: nextPaused }),
        });
        if (res && res.queue) renderPipelineQueue(res.queue);
        showToast(nextPaused ? "Album sync paused — OCR can proceed." : "Album sync resumed.");
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  let showResolvedUpgrades = false;
  let lastUpgradesCache = [];

  function renderUpgrades(upgrades) {
    lastUpgradesCache = Array.isArray(upgrades) ? upgrades : [];
    const container = $("upgrades-list");
    const actionable = lastUpgradesCache.filter((u) => u.status === "quarantined");
    const resolvedCount = lastUpgradesCache.length - actionable.length;
    const countEl = $("upgrades-resolved-count");
    if (countEl) countEl.textContent = String(resolvedCount);
    const purgeAllBtn = $("btn-purge-all");
    if (purgeAllBtn) purgeAllBtn.disabled = actionable.length === 0;

    const visible = showResolvedUpgrades ? lastUpgradesCache : actionable;
    if (!visible.length) {
      const histNote =
        resolvedCount > 0 && !showResolvedUpgrades
          ? ` (${resolvedCount} resolved in history — enable "Show history" above to view.)`
          : "";
      container.innerHTML = `<div class="muted center">No quarantined quality upgrades awaiting review.${histNote}</div>`;
      return;
    }
    container.innerHTML = visible
      .map((u) => {
        const statusCls =
          u.status === "quarantined" ? "pill-warn" : u.status === "restored" ? "pill-muted" : "pill-ok";
        const isQuarantined = u.status === "quarantined";
        return `
        <div class="upgrade-card">
          <div class="upgrade-head">
            <div>
              <strong>${escapeHtml(u.kept_rel_path)}</strong>
              <span class="pill ${statusCls}">${escapeHtml(u.status)}</span>
              <div class="muted" style="font-size:0.84rem;margin-top:3px;">
                ${escapeHtml(u.upgrade_reason)} · Match: ${escapeHtml(u.match_reason)}
              </div>
            </div>
            ${
              isQuarantined
                ? `<div class="inline-actions" style="margin-top:0">
                     <button class="btn btn-sm btn-secondary" data-restore-id="${u.id}" type="button">Restore Replaced Copy</button>
                     <button class="btn btn-sm btn-danger" data-purge-id="${u.id}" type="button">Purge Quarantined</button>
                   </div>`
                : `<span class="muted" style="font-size:0.8rem">${formatTime(u.resolved_at || u.created_at)}</span>`
            }
          </div>
          <div class="compare-grid">
            <div class="compare-pane">
              <div><span class="pill pill-ok">Kept in Synology Photos</span> <strong>${escapeHtml(u.new_filename)}</strong></div>
              <img src="${urlFor(`api/upgrades/${u.id}/preview/kept?profile=${encodeURIComponent(activeProfileId)}`)}" alt="Kept higher quality copy" loading="lazy" />
              <div class="compare-meta">
                <span>${u.new_width}×${u.new_height}</span>
                <span>${formatBytes(u.new_file_size)}</span>
                <span>Clarity: ${Number(u.new_sharpness || 0).toFixed(1)}</span>
              </div>
            </div>
            <div class="compare-pane">
              <div><span class="pill pill-warn">Quarantined (Replaced)</span> <strong>${escapeHtml(u.old_filename)}</strong></div>
              ${
                isQuarantined
                  ? `<img src="${urlFor(`api/upgrades/${u.id}/preview/quarantined?profile=${encodeURIComponent(activeProfileId)}`)}" alt="Quarantined replaced copy" loading="lazy" />`
                  : `<div class="muted center" style="padding:48px 10px">Quarantined file ${escapeHtml(u.status)}</div>`
              }
              <div class="compare-meta">
                <span>${u.old_width}×${u.old_height}</span>
                <span>${formatBytes(u.old_file_size)}</span>
                <span>Clarity: ${Number(u.old_sharpness || 0).toFixed(1)}</span>
              </div>
            </div>
          </div>
        </div>`;
      })
      .join("");
  }

  function renderArchives(archives) {
    const tbody = $("archives-tbody");
    if (!archives.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted center">No archives processed yet.</td></tr>';
      return;
    }
    tbody.innerHTML = archives
      .map((a) => {
        const cls = a.status === "completed" ? "pill-ok" : a.status === "failed" ? "pill-err" : "pill-warn";
        return `
          <tr>
            <td data-label="Archive" title="${escapeHtml(a.error_message || a.filename)}">${escapeHtml(a.filename)}</td>
            <td data-label="Source">${escapeHtml(a.source)}</td>
            <td data-label="Status"><span class="pill ${cls}">${escapeHtml(a.status)}</span></td>
            <td data-label="Imported">${a.imported_files}</td>
            <td data-label="Dups">${a.duplicate_files}</td>
          </tr>`;
      })
      .join("");
  }

  let lastAlbumsCache = [];

  function renderAlbums(albums) {
    if (Array.isArray(albums)) {
      lastAlbumsCache = albums;
    }
    const tbody = $("albums-tbody");
    const searchEl = $("albums-search-input");
    const filterEl = $("albums-filter-select");
    const countEl = $("albums-count-label");
    const query = searchEl ? String(searchEl.value || "").trim().toLowerCase() : "";
    const statusFilter = filterEl ? String(filterEl.value || "all") : "all";

    const filtered = lastAlbumsCache.filter((al) => {
      if (query && !String(al.name || "").toLowerCase().includes(query)) return false;
      if (statusFilter === "pending" && !(Number(al.pending_items || 0) > 0)) return false;
      if (statusFilter === "synced" && Number(al.pending_items || 0) > 0) return false;
      return true;
    });

    if (countEl) {
      countEl.textContent =
        lastAlbumsCache.length > 0
          ? `Showing ${filtered.length} of ${lastAlbumsCache.length}`
          : "";
    }
    if (!lastAlbumsCache.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted center">No albums detected yet.</td></tr>';
      return;
    }
    if (!filtered.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted center">No albums match your filter.</td></tr>';
      return;
    }
    tbody.innerHTML = filtered
      .map(
        (al) => `
        <tr>
          <td data-label="Album">${escapeHtml(al.name)}</td>
          <td data-label="Total">${al.total_items}</td>
          <td data-label="Synced">${al.synced_items}</td>
          <td data-label="Pending">${al.pending_items}</td>
          <td data-label="Synology ID">${al.synology_album_id ?? '<span class="muted">--</span>'}</td>
        </tr>`
      )
      .join("");
  }

  let lastLogsCache = [];
  let activeLogFilter = "all";

  function getFilteredLogs() {
    const searchEl = $("log-search-input");
    const q = searchEl ? String(searchEl.value || "").trim().toLowerCase() : "";
    return lastLogsCache.filter((entry) => {
      const lvl = String(entry.level || "").toUpperCase();
      const comp = String(entry.component || "").toLowerCase();
      const msg = String(entry.message || "").toLowerCase();
      if (activeLogFilter === "issues" && lvl !== "ERROR" && lvl !== "WARNING" && lvl !== "WARN") {
        return false;
      }
      if (activeLogFilter === "ocr" && !comp.includes("ocr") && !msg.includes("ocr")) {
        return false;
      }
      if (activeLogFilter === "dedup" && !comp.includes("dedup") && !msg.includes("dedup") && !msg.includes("hardlink")) {
        return false;
      }
      if (q && !msg.includes(q) && !comp.includes(q) && !lvl.toLowerCase().includes(q)) {
        return false;
      }
      return true;
    });
  }

  function renderLogs(logs) {
    if (Array.isArray(logs)) {
      lastLogsCache = logs;
    }
    const container = $("logs-container");
    if (!lastLogsCache.length) {
      container.innerHTML = '<div class="muted center">No activity logged yet.</div>';
      return;
    }
    const visible = getFilteredLogs();
    if (!visible.length) {
      container.innerHTML = '<div class="muted center">No log entries match the active filter.</div>';
      return;
    }
    container.innerHTML = visible
      .map(
        (entry) => `
        <div class="log-item log-level-${escapeHtml(entry.level)}">
          <div class="log-meta">
            <span>[${escapeHtml(entry.component)}] ${escapeHtml(entry.level)}</span>
            <span>${formatTime(entry.created_at)}</span>
          </div>
          <div>${escapeHtml(entry.message)}</div>
        </div>`
      )
      .join("");
  }

  // Filter toolbar bindings for Albums & Activity Log
  const albumsSearchInput = $("albums-search-input");
  const albumsFilterSelect = $("albums-filter-select");
  if (albumsSearchInput) albumsSearchInput.addEventListener("input", () => renderAlbums());
  if (albumsFilterSelect) albumsFilterSelect.addEventListener("change", () => renderAlbums());

  const logFilterBar = $("log-filter-bar");
  if (logFilterBar) {
    logFilterBar.addEventListener("click", (e) => {
      const chip = e.target && e.target.closest ? e.target.closest("[data-log-filter]") : null;
      if (!chip) return;
      activeLogFilter = chip.dataset.logFilter || "all";
      logFilterBar.querySelectorAll(".filter-chip").forEach((c) => {
        c.classList.toggle("active", c === chip);
      });
      renderLogs();
    });
  }
  const logSearchInput = $("log-search-input");
  if (logSearchInput) logSearchInput.addEventListener("input", () => renderLogs());

  const copyLogsBtn = $("btn-copy-logs");
  if (copyLogsBtn) {
    copyLogsBtn.addEventListener("click", async () => {
      const lines = getFilteredLogs().map(
        (e) => `${e.created_at || ""} [${e.component || ""}] ${e.level || ""}: ${e.message || ""}`
      );
      if (!lines.length) {
        showToast("No log entries to copy.");
        return;
      }
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(lines.join("\n"));
          showToast(`Copied ${lines.length} log line(s) to clipboard.`);
        } else {
          showToast("Clipboard API unavailable in this browser.", true);
        }
      } catch (err) {
        showToast(`Could not copy logs: ${err.message}`, true);
      }
    });
  }

  let refreshInFlight = false;
  let refreshTickCount = 0;
  let lastStatusOkMs = 0;
  let consecutiveStatusFailures = 0;

  function updateStatusFreshness(isStale = false) {
    const updatedEl = $("status-updated-at");
    const staleBanner = $("stale-banner");
    const staleLastEl = $("stale-last-ok");
    const ageSec = lastStatusOkMs ? Math.max(0, Math.round((Date.now() - lastStatusOkMs) / 1000)) : null;

    if (updatedEl) {
      if (ageSec === null) {
        updatedEl.textContent = isStale ? "Updated: unreachable" : "Updated: --";
      } else if (ageSec <= 5) {
        updatedEl.textContent = "Updated: just now";
      } else {
        updatedEl.textContent = `Updated: ${formatDuration(ageSec)} ago`;
      }
    }
    if (staleBanner) {
      staleBanner.classList.toggle("hidden", !isStale);
    }
    if (staleLastEl && isStale) {
      staleLastEl.textContent =
        ageSec === null
          ? "Could not reach NAS backend yet."
          : `Last successful update was ${formatDuration(ageSec)} ago.`;
    }
    if (isStale) {
      const badge = $("worker-badge");
      if (badge) {
        badge.textContent = "STALE";
        badge.className = "pill pill-warn";
      }
    }
  }

  async function refreshPrimaryStatus() {
    try {
      const d = await apiFetch("/api/status", { timeoutMs: 25000 });
      lastStatusOkMs = Date.now();
      consecutiveStatusFailures = 0;
      renderStatus(d);
      updateStatusFreshness(false);
      return d;
    } catch (err) {
      consecutiveStatusFailures += 1;
      const ageMs = lastStatusOkMs ? Date.now() - lastStatusOkMs : 0;
      const isStale = consecutiveStatusFailures >= 2 || (lastStatusOkMs > 0 && ageMs >= 15000);
      updateStatusFreshness(isStale);
      throw err;
    }
  }

  const retryConnBtn = $("btn-retry-connection");
  if (retryConnBtn) {
    retryConnBtn.addEventListener("click", () =>
      withButtonLoading(retryConnBtn, "Retrying…", async () => {
        await refreshDashboard(true);
      })
    );
  }

  async function refreshSecondaryTabs() {
    const batch1 = [
      apiFetch("/api/archives?limit=25").then((d) => renderArchives(d.archives || [])),
      apiFetch("/api/upgrades?limit=50").then((d) => renderUpgrades(d.upgrades || [])),
    ];
    for (const res of await Promise.allSettled(batch1)) {
      if (res.status === "rejected") {
        console.error("Dashboard endpoint refresh error:", res.reason);
      }
    }
    const batch2 = [
      apiFetch("/api/albums").then((d) => renderAlbums(d.albums || [])),
      apiFetch("/api/logs?limit=60").then((d) => renderLogs(d.logs || [])),
    ];
    for (const res of await Promise.allSettled(batch2)) {
      if (res.status === "rejected") {
        console.error("Dashboard endpoint refresh error:", res.reason);
      }
    }
  }

  async function refreshDashboard(forceAll = false) {
    if (refreshInFlight) return;
    refreshInFlight = true;
    try {
      refreshTickCount += 1;
      try {
        await refreshPrimaryStatus();
      } catch (err) {
        console.error("Dashboard status refresh error:", err);
      }
      // On saturated NAS disks, avoid spawning 5 concurrent proxy.cgi processes every 4s:
      // refresh secondary tabs on explicit actions (forceAll) or every 3rd poll (~12s).
      if (forceAll || refreshTickCount % 3 === 1) {
        await refreshSecondaryTabs();
      }
    } finally {
      refreshInFlight = false;
    }
  }

  function isPrivateIpUrl(urlStr) {
    try {
      const host = (new URL(urlStr).hostname || "").replace(/^\[|\]$/g, "").toLowerCase();
      if (!host) return false;
      const ipv4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
      if (ipv4) {
        const [a, b] = [Number(ipv4[1]), Number(ipv4[2])];
        if (a === 10) return true;
        if (a === 172 && b >= 16 && b <= 31) return true;
        if (a === 192 && b === 168) return true;
        if (a === 169 && b === 254) return true;
        if (a === 100 && b >= 64 && b <= 127) return true;
        return false;
      }
      if (host.startsWith("fc") || host.startsWith("fd") || host.startsWith("fe80:")) {
        return true;
      }
      return false;
    } catch {
      return false;
    }
  }

  function updateRedirectUriWarning(defaultRedirectUri) {
    const warnEl = $("redirect-uri-ip-warning");
    if (!warnEl) return;
    const input = $("google_redirect_uri");
    const effective = (input && input.value.trim()) || defaultRedirectUri || "";
    warnEl.classList.toggle("hidden", !isPrivateIpUrl(effective));
  }

  let settingsRetryTimer = null;
  let settingsDirty = false;

  function setSettingsDirty(isDirty) {
    settingsDirty = Boolean(isDirty);
    const bar = $("settings-dirty-bar");
    if (bar) bar.classList.toggle("hidden", !settingsDirty);
  }

  function syncOcrLangCheckboxesFromInput() {
    const input = $("ocr_languages");
    const group = $("ocr-lang-pills");
    if (!input || !group) return;
    const selected = new Set(
      String(input.value || "")
        .split(",")
        .map((s) => s.trim().toLowerCase())
        .filter(Boolean)
    );
    group.querySelectorAll("input[data-ocr-lang]").forEach((cb) => {
      cb.checked = selected.has(String(cb.dataset.ocrLang || "").toLowerCase());
    });
  }

  function syncOcrLangInputFromCheckboxes() {
    const input = $("ocr_languages");
    const group = $("ocr-lang-pills");
    if (!input || !group) return;
    const vals = [];
    group.querySelectorAll("input[data-ocr-lang]").forEach((cb) => {
      if (cb.checked && cb.dataset.ocrLang) vals.push(cb.dataset.ocrLang);
    });
    input.value = vals.join(",");
  }

  async function loadSettings(bgRetryAttempt = 0) {
    const defaultRedirectUri = IS_CGI_PROXY
      ? `${window.location.origin}${window.location.pathname.replace(/[^/]+$/, "oauth_callback.cgi")}`
      : `${window.location.origin}${urlFor("api/oauth/google/callback")}`;
    $("computed-redirect-uri").textContent = defaultRedirectUri;
    try {
      const { settings } = await apiFetch("/api/settings", { timeoutMs: 30000, retries: 2 });
      if (settingsRetryTimer !== null) {
        clearTimeout(settingsRetryTimer);
        settingsRetryTimer = null;
      }
      hideToastIfRetry();
      const form = $("settings-form");
      for (const [key, val] of Object.entries(settings)) {
        const el = form.elements.namedItem(key);
        if (!el) continue;
        if (el.type === "checkbox") {
          el.checked = Boolean(val);
        } else {
          el.value = val ?? "";
        }
      }
      syncOcrLangCheckboxesFromInput();
      lastLoadedPostActions = {
        inbox: String(settings.inbox_post_action || ""),
        gdrive: String(settings.gdrive_post_action || ""),
      };
      setSettingsDirty(false);
      updateRedirectUriWarning(defaultRedirectUri);
      const redirectInput = $("google_redirect_uri");
      if (redirectInput && !redirectInput.dataset.warnBound) {
        redirectInput.dataset.warnBound = "1";
        redirectInput.addEventListener("input", () => updateRedirectUriWarning(defaultRedirectUri));
      }
    } catch (err) {
      if (isTransientFetchError(err) && bgRetryAttempt < 3) {
        const delayMs = 3000 * Math.pow(2, bgRetryAttempt);
        showToast(
          `NAS disk is busy — retrying settings load in ${Math.round(delayMs / 1000)}s...`,
          false,
          true
        );
        if (settingsRetryTimer !== null) clearTimeout(settingsRetryTimer);
        settingsRetryTimer = setTimeout(() => {
          settingsRetryTimer = null;
          loadSettings(bgRetryAttempt + 1);
        }, delayMs);
      } else {
        showToast(`Could not load settings: ${err.message}`, true);
      }
    }
  }

  let lastLoadedPostActions = { inbox: "", gdrive: "" };

  async function saveSettings(e) {
    if (e) e.preventDefault();
    const form = $("settings-form");
    const updates = {};
    for (const el of form.elements) {
      if (!el.name) continue;
      if (el.type === "checkbox") {
        updates[el.name] = el.checked;
      } else if (el.type === "number") {
        updates[el.name] = Number(el.value);
      } else {
        updates[el.name] = el.value;
      }
    }

    const destructiveNotes = [];
    if (updates.inbox_post_action === "delete" && lastLoadedPostActions.inbox !== "delete") {
      destructiveNotes.push("Local inbox archives will be permanently deleted after verified import.");
    }
    if (updates.gdrive_post_action === "trash" && lastLoadedPostActions.gdrive !== "trash") {
      destructiveNotes.push("Google Drive Takeout archives will be moved to Trash after verified import.");
    }
    if (destructiveNotes.length) {
      const ok = await confirmAction({
        title: "Enable Destructive Archive Post-Action?",
        objectText: destructiveNotes.join(" "),
        consequence: "Only enable automatic archive deletion/trashing if you keep an independent backup of your Takeout exports.",
        reversible: true,
        confirmLabel: "Save Destructive Policy",
        danger: true,
      });
      if (!ok) return false;
    }

    const saveBtn = $("btn-save-settings");
    const stickySaveBtn = $("btn-save-settings-sticky");
    if (stickySaveBtn) stickySaveBtn.disabled = true;
    try {
      return await withButtonLoading(saveBtn, "Saving…", async () => {
        await apiFetch("/api/settings", {
          method: "PUT",
          body: JSON.stringify({ updates }),
        });
        lastLoadedPostActions = {
          inbox: String(updates.inbox_post_action || ""),
          gdrive: String(updates.gdrive_post_action || ""),
        };
        setSettingsDirty(false);
        showToast("Settings saved and applied.");
        await refreshDashboard();
        return true;
      });
    } catch (err) {
      showToast(err.message, true);
      return false;
    } finally {
      if (stickySaveBtn) stickySaveBtn.disabled = false;
    }
  }

  // Bind controls
  const settingsFormEl = $("settings-form");
  settingsFormEl.addEventListener("submit", saveSettings);
  const markDirtyFromEvent = (e) => {
    const t = e && e.target;
    if (!t) return;
    if (t.id === "ui-theme-select" || t.id === "mobile-token-label" || t.id === "mobile-token-url") {
      return;
    }
    setSettingsDirty(true);
  };
  settingsFormEl.addEventListener("input", markDirtyFromEvent);
  settingsFormEl.addEventListener("change", markDirtyFromEvent);

  const ocrLangGroup = $("ocr-lang-pills");
  if (ocrLangGroup) {
    ocrLangGroup.addEventListener("change", () => {
      syncOcrLangInputFromCheckboxes();
      setSettingsDirty(true);
    });
  }

  const discardSettingsBtn = $("btn-discard-settings");
  if (discardSettingsBtn) {
    discardSettingsBtn.addEventListener("click", async () => {
      await loadSettings();
      showToast("Unsaved settings changes discarded.");
    });
  }
  const stickySaveBtnEl = $("btn-save-settings-sticky");
  if (stickySaveBtnEl) {
    stickySaveBtnEl.addEventListener("click", () => saveSettings());
  }

  const copyRedirectBtn = $("btn-copy-redirect-uri");
  if (copyRedirectBtn) {
    copyRedirectBtn.addEventListener("click", async () => {
      const uri = ($("computed-redirect-uri") && $("computed-redirect-uri").textContent) || "";
      if (!uri) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(uri);
          showToast("OAuth Redirect URI copied to clipboard.");
        } else {
          showToast("Clipboard API unavailable in this browser.", true);
        }
      } catch (err) {
        showToast(`Could not copy URI: ${err.message}`, true);
      }
    });
  }

  document.querySelectorAll(".settings-nav-link").forEach((link) => {
    link.addEventListener("click", () => {
      document.querySelectorAll(".settings-nav-link").forEach((l) => {
        l.classList.toggle("active", l === link);
      });
    });
  });

  $("btn-scan").addEventListener("click", async () => {
    try {
      await withButtonLoading($("btn-scan"), "Starting…", async () => {
        await apiFetch("/api/actions/scan", { method: "POST" });
        showToast("Background scan started.");
        await refreshDashboard();
      });
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-toggle-pause").addEventListener("click", async () => {
    try {
      await apiFetch(isPaused ? "/api/actions/resume" : "/api/actions/pause", { method: "POST" });
      showToast(isPaused ? "Background worker resumed." : "Background worker paused.");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-index-existing").addEventListener("click", async () => {
    try {
      await withButtonLoading($("btn-index-existing"), "Queuing…", async () => {
        await apiFetch("/api/actions/index-existing", { method: "POST" });
        showToast("Incremental existing NAS library index queued.");
        await refreshDashboard();
      });
    } catch (err) {
      showToast(err.message, true);
    }
  });

  if ($("btn-run-ocr")) {
    $("btn-run-ocr").addEventListener("click", async () => {
      try {
        await withButtonLoading($("btn-run-ocr"), "Queuing…", async () => {
          await apiFetch("/api/actions/run-ocr", { method: "POST" });
          showToast("Offline OCR & auto-tagging pass queued.");
          await refreshDashboard();
        });
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  const handleResetFailedOcr = async (btn) => {
    try {
      await withButtonLoading(btn, "Resetting…", async () => {
        const res = await apiFetch("/api/actions/reset-ocr", {
          method: "POST",
          body: JSON.stringify({ scope: "errors" }),
        });
        showToast(`Reset ${res.reset_count || 0} failed OCR item(s) to pending.`);
        await refreshDashboard();
      });
    } catch (err) {
      showToast(err.message, true);
    }
  };

  if ($("btn-reset-ocr")) {
    $("btn-reset-ocr").addEventListener("click", () => handleResetFailedOcr($("btn-reset-ocr")));
  }
  if ($("btn-overview-retry-ocr")) {
    $("btn-overview-retry-ocr").addEventListener("click", () =>
      handleResetFailedOcr($("btn-overview-retry-ocr"))
    );
  }
  if ($("btn-overview-toggle-ocr")) {
    $("btn-overview-toggle-ocr").addEventListener("click", async () => {
      const btn = $("btn-overview-toggle-ocr");
      const currentlyEnabled = btn.dataset.ocrEnabled === "1";
      const nextEnabled = !currentlyEnabled;
      try {
        await withButtonLoading(btn, nextEnabled ? "Enabling…" : "Pausing…", async () => {
          await apiFetch("/api/settings", {
            method: "PUT",
            body: JSON.stringify({ updates: { ocr_enabled: nextEnabled } }),
          });
          const chk = $("ocr_enabled");
          if (chk) chk.checked = nextEnabled;
          showToast(nextEnabled ? "Offline OCR enabled." : "Offline OCR paused.");
          await refreshDashboard();
        });
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  const handleSyncAlbums = async () => {
    try {
      await apiFetch("/api/actions/sync-albums", { method: "POST" });
      showToast("Synology Photos album sync queued.");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, true);
    }
  };
  $("btn-sync-albums").addEventListener("click", handleSyncAlbums);
  $("btn-sync-albums-2").addEventListener("click", handleSyncAlbums);

  $("btn-reset-renewal").addEventListener("click", async () => {
    try {
      await apiFetch("/api/actions/reset-renewal", { method: "POST" });
      showToast("Annual Takeout schedule timer reset.");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-gdrive-connect").addEventListener("click", async () => {
    const saved = await saveSettings();
    if (!saved) return;
    try {
      const { authorization_url } = await apiFetch("/api/oauth/google/start");
      if (window.self !== window.top) {
        // Google OAuth blocks iframe embedding; open consent in a new tab and auto-refresh here
        window.open(authorization_url, "_blank", "noopener");
        showToast("Complete Google sign-in in the new tab — this DSM window will update automatically.");
      } else {
        window.location.href = authorization_url;
      }
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-gdrive-disconnect").addEventListener("click", async () => {
    const ok = await confirmAction({
      title: "Disconnect Google Drive?",
      objectText: "Target: Saved Google Drive OAuth token on this NAS",
      consequence: "Automatic Google Takeout polling from Drive will stop until you sign in again. Existing photos on your NAS are untouched.",
      reversible: true,
      confirmLabel: "Disconnect",
      danger: true,
    });
    if (!ok) return;
    try {
      await apiFetch("/api/oauth/google/disconnect", { method: "POST" });
      showToast("Disconnected Google Drive.");
      await refreshDashboard();
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-test-synology").addEventListener("click", async () => {
    const saved = await saveSettings();
    if (!saved) return;
    try {
      const res = await apiFetch("/api/actions/test-synology", { method: "POST" });
      showToast(`Connected to Synology Photos (${res.space} space, ${res.album_count} albums).`);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("btn-test-notify").addEventListener("click", async () => {
    const saved = await saveSettings();
    if (!saved) return;
    try {
      await apiFetch("/api/actions/test-notification", { method: "POST" });
      showToast("Test notification delivered!");
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("upgrades-list").addEventListener("click", async (e) => {
    const restoreBtn = e.target.closest("[data-restore-id]");
    if (restoreBtn) {
      const id = restoreBtn.dataset.restoreId;
      const item = lastUpgradesCache.find((u) => String(u.id) === String(id));
      const ok = await confirmAction({
        title: "Restore Replaced Copy?",
        objectText: item
          ? `Restore '${item.old_filename}' (${formatBytes(item.old_file_size)}) over '${item.new_filename}'`
          : `Restore quarantined upgrade #${id}`,
        consequence: "The higher-quality replacement will be overwritten with the quarantined original in Synology Photos.",
        reversible: true,
        confirmLabel: "Restore Copy",
        danger: false,
      });
      if (!ok) return;
      try {
        await apiFetch(`/api/upgrades/${id}/restore`, { method: "POST" });
        showToast("Restored original copy back into Synology Photos.");
        await refreshDashboard();
      } catch (err) {
        showToast(err.message, true);
      }
      return;
    }
    const purgeBtn = e.target.closest("[data-purge-id]");
    if (purgeBtn) {
      const id = purgeBtn.dataset.purgeId;
      const item = lastUpgradesCache.find((u) => String(u.id) === String(id));
      const ok = await confirmAction({
        title: "Permanently Purge Quarantined Copy?",
        objectText: item
          ? `Delete quarantined '${item.old_filename}' (${formatBytes(item.old_file_size)})`
          : `Delete quarantined duplicate #${id}`,
        consequence: "This permanently deletes the quarantined lower-quality copy from disk. The kept higher-quality copy in Synology Photos remains untouched.",
        reversible: false,
        confirmLabel: "Purge Permanently",
        danger: true,
      });
      if (!ok) return;
      try {
        await apiFetch(`/api/upgrades/${id}/purge`, { method: "POST" });
        showToast("Quarantined duplicate purged.");
        await refreshDashboard();
      } catch (err) {
        showToast(err.message, true);
      }
    }
  });

  $("btn-purge-all").addEventListener("click", () => {
    const actionable = lastUpgradesCache.filter((u) => u.status === "quarantined");
    const totalBytes = actionable.reduce((acc, u) => acc + Number(u.old_file_size || 0), 0);
    confirmAction({
      title: "Purge All Quarantined Duplicates?",
      objectText: `${actionable.length.toLocaleString()} quarantined file(s) · ${formatBytes(totalBytes)}`,
      consequence: "All quarantined lower-quality copies will be permanently deleted from disk. Higher-quality copies kept in Synology Photos are untouched.",
      reversible: false,
      confirmLabel: "Purge All",
      danger: true,
    }).then(async (ok) => {
      if (!ok) return;
      try {
        const res = await apiFetch("/api/upgrades/purge-all", { method: "POST" });
        showToast(`Purged ${res.purged} quarantined duplicate(s).`);
        await refreshDashboard();
      } catch (err) {
        showToast(err.message, true);
      }
    });
  });

  const chkShowResolvedUpgrades = $("chk-show-resolved-upgrades");
  if (chkShowResolvedUpgrades) {
    chkShowResolvedUpgrades.addEventListener("change", () => {
      showResolvedUpgrades = Boolean(chkShowResolvedUpgrades.checked);
      renderUpgrades(lastUpgradesCache);
    });
  }

  let currentBuildSha = "";
  let latestAvailableVersion = "";
  const DISMISSED_UPDATE_KEY = "gphotos_dismissed_update_version";

  function renderUpdateStatus(u, notifyIfCurrent = false) {
    currentBuildSha = u.current_sha || "";
    const verLabel = `v${u.current_version}`;
    $("version-badge").textContent = verLabel;

    const banner = $("update-banner");
    const targetVersion = u.latest_version || "";
    const dismissedVer = window.localStorage.getItem(DISMISSED_UPDATE_KEY) || "";

    if (u.update_available && targetVersion) {
      latestAvailableVersion = targetVersion;
      const isSpk = Boolean(u.is_spk_install || IS_CGI_PROXY || !u.auto_updater_configured);
      const hint = isSpk
        ? " — update in DSM Package Center or download the .spk."
        : "";
      $("update-banner-text").textContent =
        `Installed ${u.current_version} → Available ${targetVersion}${hint}`;

      const notesLink = $("link-release-notes");
      if (notesLink) {
        notesLink.href = u.release_url || "#";
      }
      const spkLink = $("link-download-spk");
      if (spkLink) {
        spkLink.href = u.spk_download_url || u.release_url || "#";
      }

      const applyBtn = $("btn-apply-update");
      if (applyBtn) {
        if (u.auto_updater_configured && !u.is_spk_install && !IS_CGI_PROXY) {
          applyBtn.textContent = "Update Now";
          applyBtn.disabled = false;
          applyBtn.classList.remove("hidden");
        } else {
          applyBtn.classList.add("hidden");
        }
      }

      if (!notifyIfCurrent && dismissedVer === targetVersion) {
        banner.classList.add("hidden");
      } else {
        banner.classList.remove("hidden");
      }
    } else {
      latestAvailableVersion = "";
      banner.classList.add("hidden");
      if (notifyIfCurrent) {
        if (u.error) {
          showToast(u.error, true);
        } else {
          showToast(`Up to date (${verLabel}).`);
        }
      }
    }
  }

  const dismissUpdateBtn = $("btn-dismiss-update");
  if (dismissUpdateBtn) {
    dismissUpdateBtn.addEventListener("click", () => {
      if (latestAvailableVersion) {
        window.localStorage.setItem(DISMISSED_UPDATE_KEY, latestAvailableVersion);
      }
      $("update-banner").classList.add("hidden");
    });
  }

  async function checkUpdates(force = false) {
    if (force) {
      window.localStorage.removeItem(DISMISSED_UPDATE_KEY);
    }
    try {
      const data = await apiFetch(`/api/updates?force=${force ? "true" : "false"}`);
      renderUpdateStatus(data, force);
    } catch (err) {
      if (force) showToast(`Update check failed: ${err.message}`, true);
    }
  }

  function waitForReconnectAfterUpdate(previousSha) {
    let attempts = 0;
    const poll = setInterval(async () => {
      attempts++;
      try {
        const health = await apiFetch("/api/health");
        if (health && health.status === "ok" && (health.build_sha !== previousSha || attempts >= 8)) {
          clearInterval(poll);
          showToast("Update complete! Reloading dashboard...");
          setTimeout(() => window.location.reload(), 800);
        }
      } catch {
        // Expected while Watchtower stops & starts the new container
      }
      if (attempts >= 45) {
        clearInterval(poll);
        showToast("Update still restarting — click Reload once the container is back.", true);
      }
    }, 3000);
  }

  $("btn-check-updates").addEventListener("click", () => checkUpdates(true));

  $("btn-apply-update").addEventListener("click", async () => {
    const ok = await confirmAction({
      title: "Apply Update & Restart Service?",
      objectText: latestAvailableVersion
        ? `Update to version ${latestAvailableVersion}`
        : "Apply available software update",
      consequence: "The background worker will pause and restart to apply the update. Active scans will resume after restart.",
      reversible: true,
      confirmLabel: "Update Now",
      danger: false,
    });
    if (!ok) return;
    const prevSha = currentBuildSha;
    const btn = $("btn-apply-update");
    btn.disabled = true;
    btn.textContent = "Updating...";
    try {
      const res = await apiFetch("/api/updates/apply", { method: "POST" });
      showToast(res.message || "Update started — restarting container...");
      waitForReconnectAfterUpdate(prevSha);
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "Update Now";
      showToast(err.message, true);
    }
  });

  function updateProfilePathPill() {
    const found = profilesCache.find((p) => p.id === activeProfileId);
    if (found) {
      $("profile-path-pill").textContent = found.photos_dir;
    }
  }

  function renderProfilesModal(data) {
    const discBox = $("discovered-users-box");
    const chipsEl = $("discovered-users-chips");
    const discovered = data.discovered_synology_users || [];
    if (data.homes_mounted && discovered.length) {
      discBox.classList.remove("hidden");
      chipsEl.innerHTML = discovered
        .map((u) => {
          const disabled = u.already_configured ? "disabled" : "";
          const label = u.already_configured ? `${u.username} (added)` : `+ Add ${u.username}`;
          return `<button class="user-chip" type="button" data-quick-user="${escapeHtml(u.username)}" ${disabled}>${escapeHtml(label)}</button>`;
        })
        .join("");
    } else {
      discBox.classList.add("hidden");
    }

    const tbody = $("profiles-tbody");
    tbody.innerHTML = (data.profiles || [])
      .map((p) => {
        const activeCls = p.enabled ? "pill-ok" : "pill-muted";
        const delBtn = p.is_default
          ? '<span class="muted">Default</span>'
          : `<button class="btn btn-sm btn-danger" type="button" data-del-profile="${escapeHtml(p.id)}">Remove</button>`;
        return `
        <tr>
          <td data-label="Profile"><strong>${escapeHtml(p.display_name)}</strong></td>
          <td data-label="Destination"><code>${escapeHtml(p.photos_dir)}</code></td>
          <td data-label="Migrated">${(p.stats && p.stats.total_media) || 0}</td>
          <td data-label="Active">
            <button class="pill ${activeCls}" style="border:none;cursor:pointer" type="button"
              data-toggle-profile="${escapeHtml(p.id)}" data-enabled="${p.enabled ? "1" : "0"}">
              ${p.enabled ? "Enabled" : "Disabled"}
            </button>
          </td>
          <td data-label="Actions">${delBtn}</td>
        </tr>`;
      })
      .join("");
  }

  let profilesRetryTimer = null;

  async function loadProfiles(selectOnInit = false, bgRetryAttempt = 0) {
    try {
      const data = await apiFetch("/api/profiles", { timeoutMs: 30000, retries: 2 });
      if (profilesRetryTimer !== null) {
        clearTimeout(profilesRetryTimer);
        profilesRetryTimer = null;
      }
      profilesCache = data.profiles || [];

      if (data.current_dsm_user) {
        const pill = $("dsm-user-pill");
        pill.textContent = `DSM: ${data.current_dsm_user}`;
        pill.classList.remove("hidden");
      }

      if (selectOnInit) {
        const urlProfile = new URLSearchParams(window.location.search).get("profile");
        const savedProfile = window.localStorage.getItem("gphotos_active_profile");
        const candidate = urlProfile || savedProfile || data.recommended_profile_id || "default";
        activeProfileId = profilesCache.some((p) => p.id === candidate) ? candidate : "default";
      } else if (!profilesCache.some((p) => p.id === activeProfileId)) {
        activeProfileId = "default";
      }

      const sel = $("profile-select");
      sel.innerHTML = profilesCache
        .map((p) => {
          const suffix = p.enabled ? "" : " (Paused)";
          return `<option value="${escapeHtml(p.id)}">${escapeHtml(p.display_name)}${suffix}</option>`;
        })
        .join("");
      sel.value = activeProfileId;
      updateProfilePathPill();
      renderProfilesModal(data);
    } catch (err) {
      console.error("Failed loading profiles:", err);
      if (isTransientFetchError(err) && bgRetryAttempt < 3) {
        const delayMs = 3000 * Math.pow(2, bgRetryAttempt);
        if (profilesRetryTimer !== null) clearTimeout(profilesRetryTimer);
        profilesRetryTimer = setTimeout(() => {
          profilesRetryTimer = null;
          loadProfiles(selectOnInit, bgRetryAttempt + 1);
        }, delayMs);
      }
    }
  }

  async function switchProfile(newId) {
    activeProfileId = newId || "default";
    window.localStorage.setItem("gphotos_active_profile", activeProfileId);
    $("profile-select").value = activeProfileId;
    updateProfilePathPill();
    await Promise.all([loadSettings(), refreshDashboard()]);
  }

  $("profile-select").addEventListener("change", (e) => switchProfile(e.target.value));

  $("btn-manage-users").addEventListener("click", async () => {
    await loadProfiles(false);
    $("users-modal").classList.remove("hidden");
  });

  $("btn-close-users-modal").addEventListener("click", () => {
    $("users-modal").classList.add("hidden");
  });

  $("users-modal").addEventListener("click", (e) => {
    if (e.target === $("users-modal")) {
      $("users-modal").classList.add("hidden");
    }
  });

  $("discovered-users-chips").addEventListener("click", async (e) => {
    const chip = e.target.closest("[data-quick-user]");
    if (!chip || chip.disabled) return;
    const username = chip.dataset.quickUser;
    try {
      const res = await apiFetch("/api/profiles", {
        method: "POST",
        body: JSON.stringify({
          dsm_username: username,
          display_name: `${username} (Personal Space)`,
          target_space: "personal",
        }),
      });
      showToast(`Added Synology user '${username}'.`);
      await loadProfiles(false);
      await switchProfile(res.profile.id);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("add-user-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const form = e.target;
    try {
      const res = await apiFetch("/api/profiles", {
        method: "POST",
        body: JSON.stringify({
          target_space: form.elements.target_space.value,
          dsm_username: form.elements.dsm_username.value.trim(),
          display_name: form.elements.display_name.value.trim(),
          custom_subfolder: form.elements.custom_subfolder.value.trim(),
        }),
      });
      form.reset();
      showToast(`Added profile '${res.profile.display_name}'.`);
      await loadProfiles(false);
      await switchProfile(res.profile.id);
    } catch (err) {
      showToast(err.message, true);
    }
  });

  $("profiles-tbody").addEventListener("click", async (e) => {
    const toggleBtn = e.target.closest("[data-toggle-profile]");
    if (toggleBtn) {
      const pid = toggleBtn.dataset.toggleProfile;
      const nextEnabled = toggleBtn.dataset.enabled !== "1";
      try {
        await apiFetch(`/api/profiles/${encodeURIComponent(pid)}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: nextEnabled }),
        });
        await loadProfiles(false);
      } catch (err) {
        showToast(err.message, true);
      }
      return;
    }

    const delBtn = e.target.closest("[data-del-profile]");
    if (delBtn) {
      const pid = delBtn.dataset.delProfile;
      const prof = profilesCache.find((p) => p.id === pid);
      const ok = await confirmAction({
        title: "Remove User Profile?",
        objectText: prof ? `Profile '${prof.display_name}' (${prof.photos_dir})` : `Profile '${pid}'`,
        consequence: "Removes this profile's sync settings and index from the app. Photos already on your NAS remain completely untouched.",
        reversible: true,
        confirmLabel: "Remove Profile",
        danger: true,
      });
      if (!ok) return;
      try {
        await apiFetch(`/api/profiles/${encodeURIComponent(pid)}`, { method: "DELETE" });
        showToast("Profile removed (photos on NAS were kept untouched).");
        await loadProfiles(false);
        await switchProfile(activeProfileId);
      } catch (err) {
        showToast(err.message, true);
      }
    }
  });

  // Check OAuth callback query status
  const params = new URLSearchParams(window.location.search);
  if (params.get("oauth") === "success") {
    showToast("Google Drive connected! Initial background scan started.");
    window.history.replaceState({}, "", BASE_PATH);
  } else if (params.get("oauth") === "error") {
    showToast(`Google OAuth error: ${params.get("detail") || "unknown"}`, true);
    window.history.replaceState({}, "", BASE_PATH);
  }

  async function loadMobileTokens() {
    const tbody = $("mobile-tokens-tbody");
    if (!tbody) return;
    try {
      const data = await apiFetch("/api/mobile-tokens");
      const tokens = data.tokens || [];
      if (!tokens.length) {
        tbody.innerHTML = '<tr><td colspan="4" class="muted center">No personal mobile links generated.</td></tr>';
        return;
      }
      tbody.innerHTML = tokens
        .map(
          (t) => `
          <tr>
            <td data-label="Device"><strong>${escapeHtml(t.label)}</strong> <span class="muted">(${escapeHtml(t.id)})</span></td>
            <td data-label="Created">${formatTime(t.created_at)}</td>
            <td data-label="Last Used">${t.last_used_at ? formatTime(t.last_used_at) : '<span class="muted">Never</span>'}</td>
            <td data-label="Action"><button class="btn btn-sm btn-danger" type="button" data-revoke-mobile-token="${escapeHtml(t.id)}">Revoke</button></td>
          </tr>`
        )
        .join("");
    } catch {
      // Ignore if unauthenticated or unavailable
    }
  }

  const createMobileTokenBtn = $("btn-create-mobile-token");
  if (createMobileTokenBtn) {
    createMobileTokenBtn.addEventListener("click", async () => {
      const labelInput = $("mobile-token-label");
      const label = (labelInput && labelInput.value.trim()) || "";
      try {
        const res = await apiFetch("/api/mobile-tokens", {
          method: "POST",
          body: JSON.stringify({ label }),
        });
        const baseUrl = IS_CGI_PROXY
          ? `${window.location.origin}${window.location.pathname}`
          : `${window.location.origin}${BASE_PATH}`;
        const fullUrl = `${baseUrl}?token=${encodeURIComponent(res.token)}`;
        const urlInput = $("mobile-token-url");
        if (urlInput) urlInput.value = fullUrl;
        const box = $("mobile-token-created");
        if (box) box.classList.remove("hidden");
        if (labelInput) labelInput.value = "";
        showToast("Personal mobile access link generated — copy it now.");
        await loadMobileTokens();
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  const copyMobileTokenBtn = $("btn-copy-mobile-token");
  if (copyMobileTokenBtn) {
    copyMobileTokenBtn.addEventListener("click", async () => {
      const urlInput = $("mobile-token-url");
      if (!urlInput || !urlInput.value) return;
      try {
        await navigator.clipboard.writeText(urlInput.value);
        showToast("Mobile link copied to clipboard.");
      } catch {
        urlInput.select();
        document.execCommand("copy");
        showToast("Mobile link copied.");
      }
    });
  }

  const mobileTokensTbody = $("mobile-tokens-tbody");
  if (mobileTokensTbody) {
    mobileTokensTbody.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-revoke-mobile-token]");
      if (!btn) return;
      const id = btn.dataset.revokeMobileToken;
      const ok = await confirmAction({
        title: "Revoke Mobile Access Link?",
        objectText: `Revoke personal mobile token #${id}`,
        consequence: "Any phone using this bookmarked link will immediately lose access. You can generate a new link afterward.",
        reversible: false,
        confirmLabel: "Revoke Link",
        danger: true,
      });
      if (!ok) return;
      try {
        await apiFetch(`/api/mobile-tokens/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast("Mobile access link revoked.");
        await loadMobileTokens();
      } catch (err) {
        showToast(err.message, true);
      }
    });
  }

  // Library Deduplication & Space Reclaim (Issue #22)
  let currentDedupPlanHash = "";
  let dedupPollTimer = null;

  function renderDedupPlan(plan) {
    currentDedupPlanHash = plan.plan_hash || "";
    const box = $("dedup-plan-box");
    if (box) box.classList.remove("hidden");
    const hashEl = $("dedup-plan-hash");
    if (hashEl) hashEl.textContent = currentDedupPlanHash || "--";
    const kpiReclaim = $("dedup-kpi-reclaim");
    if (kpiReclaim) kpiReclaim.textContent = formatBytes(plan.total_bytes_reclaimable || 0);
    const kpiVariants = $("dedup-kpi-variants");
    if (kpiVariants) kpiVariants.textContent = Number(plan.total_variant_dups_to_remove || 0).toLocaleString();
    const kpiHardlinks = $("dedup-kpi-hardlinks");
    if (kpiHardlinks) kpiHardlinks.textContent = Number(plan.total_hardlinks_planned || 0).toLocaleString();
    const summaryEl = $("dedup-plan-summary");
    if (summaryEl) {
      summaryEl.innerHTML =
        `<strong>${Number(plan.total_unique_media || 0).toLocaleString()}</strong> unique items across ` +
        `<strong>${Number(plan.total_paths || 0).toLocaleString()}</strong> paths · ` +
        `<strong>${Number(plan.total_moves_into_union || 0).toLocaleString()}</strong> union moves · ` +
        `<strong>${Number(plan.total_variant_dups_to_remove || 0).toLocaleString()}</strong> variant duplicates · ` +
        `<strong>${Number(plan.total_hardlinks_planned || 0).toLocaleString()}</strong> cross-album hardlinks · ` +
        `<strong>${formatBytes(plan.total_bytes_reclaimable || 0)}</strong> reclaimable`;
    }
    const tbody = $("dedup-groups-tbody");
    if (tbody) {
      const groups = plan.album_merge_groups || [];
      if (!groups.length) {
        tbody.innerHTML = '<tr><td colspan="6" class="muted center">No duplicate album variant folders detected.</td></tr>';
      } else {
        tbody.innerHTML = groups
          .slice(0, 50)
          .map(
            (g) => `
          <tr>
            <td data-label="Surviving Folder"><code>${escapeHtml(g.survivor_dir || "/")}</code></td>
            <td data-label="Variant Folders">${(g.variant_dirs || []).length}</td>
            <td data-label="Unique Items">${Number(g.unique_hashes || 0).toLocaleString()}</td>
            <td data-label="Moves to Union">${Number(g.moves_into_survivor || 0).toLocaleString()}</td>
            <td data-label="Dups Removed">${Number(g.duplicates_to_remove || 0).toLocaleString()}</td>
            <td data-label="Reclaimable">${formatBytes(g.bytes_reclaimable || 0)}</td>
          </tr>`
          )
          .join("");
      }
    }
    const chk = $("chk-dedup-confirm");
    const execBtn = $("btn-dedup-execute");
    if (chk) chk.checked = false;
    if (execBtn) execBtn.disabled = true;
  }

  async function loadDedupAudit() {
    const tbody = $("dedup-audit-tbody");
    if (!tbody) return;
    try {
      const res = await apiFetch("/api/dedup/audit?limit=50");
      const entries = (res && res.entries) || [];
      if (!entries.length) {
        tbody.innerHTML = '<tr><td colspan="5" class="muted center">No deduplication audit entries recorded yet.</td></tr>';
        return;
      }
      tbody.innerHTML = entries
        .map((e) => {
          const act = String(e.action || "");
          const pillCls = act.includes("abort") || act.includes("error") ? "pill-err" : "pill-ok";
          return `
          <tr>
            <td data-label="Time">${formatTime(e.created_at)}</td>
            <td data-label="Action"><span class="pill ${pillCls}">${escapeHtml(act)}</span></td>
            <td data-label="Source"><code>${escapeHtml(e.source_rel_path || "--")}</code></td>
            <td data-label="Target"><code>${escapeHtml(e.target_rel_path || "--")}</code></td>
            <td data-label="Reclaimed">${formatBytes(e.bytes_reclaimed || 0)}</td>
          </tr>`;
        })
        .join("");
    } catch (err) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted center">Could not load audit log: ${escapeHtml(err.message)}</td></tr>`;
    }
  }

  async function pollDedupStatus() {
    try {
      const { status } = await apiFetch("/api/dedup/status");
      const statusEl = $("dedup-exec-status");
      const stopBtn = $("btn-dedup-stop");
      if (!statusEl || !status) return;
      if (stopBtn) stopBtn.classList.toggle("hidden", status.state !== "running");
      if (status.state === "running") {
        statusEl.textContent = `Running (${status.phase || "working"}): ${status.done || 0}/${status.total || 0} · ${formatBytes(status.bytes_reclaimed || 0)} reclaimed...`;
        dedupPollTimer = setTimeout(pollDedupStatus, 2500);
      } else if (status.state === "completed") {
        statusEl.textContent = `Completed (run ${status.run_id}): ${status.moves_completed || 0} merged, ${status.variant_dups_removed || 0} variant dups removed, ${status.variant_dirs_removed || 0} variant folders removed, ${status.hardlinks_created || 0} hardlinks created, ${formatBytes(status.bytes_reclaimed || 0)} reclaimed (${status.aborted_items || 0} aborted).`;
        showToast(`Deduplication complete: ${formatBytes(status.bytes_reclaimed || 0)} reclaimed.`);
        refreshDashboard(true);
        loadDedupAudit();
      } else if (status.state === "stopped") {
        statusEl.textContent = `Stopped safely (run ${status.run_id}): ${status.moves_completed || 0} merged, ${status.hardlinks_created || 0} hardlinks created, ${formatBytes(status.bytes_reclaimed || 0)} reclaimed so far.`;
        showToast("Deduplication stopped safely between files.");
        refreshDashboard(true);
        loadDedupAudit();
      } else if (status.state === "error") {
        statusEl.textContent = `Deduplication error: ${status.error || "unknown"}`;
        showToast(`Deduplication failed: ${status.error || "unknown"}`, true);
      }
    } catch {
      // Ignore transient poll error
    }
  }

  const dedupStopBtn = $("btn-dedup-stop");
  if (dedupStopBtn) {
    dedupStopBtn.addEventListener("click", async () => {
      try {
        await withButtonLoading(dedupStopBtn, "Stopping…", async () => {
          await apiFetch("/api/dedup/stop", { method: "POST" });
          showToast("Stop requested — deduplication will halt after the current file.");
        });
      } catch (err) {
        showToast(`Could not stop deduplication: ${err.message}`, true);
      }
    });
  }

  const dedupPlanBtn = $("btn-dedup-plan");
  if (dedupPlanBtn) {
    dedupPlanBtn.addEventListener("click", async () => {
      try {
        await withButtonLoading(dedupPlanBtn, "Analyzing…", async () => {
          const res = await apiFetch("/api/dedup/plan", { timeoutMs: 60000 });
          renderDedupPlan(res.plan || {});
          showToast("Dry-run deduplication plan ready for review.");
        });
      } catch (err) {
        showToast(`Could not build dry-run plan: ${err.message}`, true);
      }
    });
  }

  const dedupAuditDetails = $("dedup-audit-details");
  if (dedupAuditDetails) {
    dedupAuditDetails.addEventListener("toggle", () => {
      if (dedupAuditDetails.open) loadDedupAudit();
    });
  }
  const dedupAuditRefreshBtn = $("btn-dedup-audit-refresh");
  if (dedupAuditRefreshBtn) {
    dedupAuditRefreshBtn.addEventListener("click", () =>
      withButtonLoading(dedupAuditRefreshBtn, "Loading…", loadDedupAudit)
    );
  }

  const dedupConfirmChk = $("chk-dedup-confirm");
  const dedupExecBtn = $("btn-dedup-execute");
  if (dedupConfirmChk && dedupExecBtn) {
    dedupConfirmChk.addEventListener("change", () => {
      dedupExecBtn.disabled = !(dedupConfirmChk.checked && currentDedupPlanHash);
    });
    dedupExecBtn.addEventListener("click", async () => {
      if (!dedupConfirmChk.checked || !currentDedupPlanHash) return;
      dedupExecBtn.disabled = true;
      try {
        await apiFetch("/api/dedup/execute", {
          method: "POST",
          body: JSON.stringify({
            plan_hash: currentDedupPlanHash,
            confirm_backup_acknowledged: true,
          }),
        });
        showToast("Approved deduplication plan started.");
        if (dedupStopBtn) dedupStopBtn.classList.remove("hidden");
        if (dedupPollTimer) clearTimeout(dedupPollTimer);
        pollDedupStatus();
      } catch (err) {
        showToast(`Could not start deduplication: ${err.message}`, true);
        dedupExecBtn.disabled = false;
      }
    });
  }

  // Close Users or Confirm modal on Escape key & restore focus
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", (e) => {
      if (e && e.key === "Escape") {
        const confirmModal = $("confirm-modal");
        if (confirmModal && !confirmModal.classList.contains("hidden")) {
          closeConfirmModal(false);
          return;
        }
        const modal = $("users-modal");
        if (modal && !modal.classList.contains("hidden")) {
          modal.classList.add("hidden");
          const trigger = $("btn-manage-users");
          if (trigger && typeof trigger.focus === "function") trigger.focus();
        }
      }
    });
  }

  (async () => {
    // Phase 1: critical first paint (profiles -> status + settings only, avoiding CGI stampede)
    await loadProfiles(true);
    await Promise.allSettled([refreshPrimaryStatus(), loadSettings()]);
    // Phase 2: staggered secondary tabs (archives/upgrades, then albums/logs)
    setTimeout(() => {
      refreshSecondaryTabs();
    }, 350);
    // Phase 3: low-priority background checks
    setTimeout(() => {
      Promise.allSettled([checkUpdates(false), loadMobileTokens()]);
    }, 1500);
    setInterval(() => refreshDashboard(false), 4000);
    setInterval(() => checkUpdates(false), 30 * 60 * 1000);
  })();
})();
