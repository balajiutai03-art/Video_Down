const urlInput = document.getElementById("urlInput");
const fetchForm = document.getElementById("fetchForm");
const fetchBtn = document.getElementById("fetchBtn");
const btnLabel = fetchBtn.querySelector(".btn-label");
const btnSpinner = fetchBtn.querySelector(".btn-spinner");
const pasteBtn = document.getElementById("pasteBtn");
const clearBtn = document.getElementById("clearBtn");
const playlistToggle = document.getElementById("playlistToggle");

const errorBox = document.getElementById("errorBox");
const loadingBox = document.getElementById("loadingBox");
const loadingTitle = document.getElementById("loadingTitle");
const loadingSub = document.getElementById("loadingSub");
const cancelScanBtn = document.getElementById("cancelScanBtn");

const queueSection = document.getElementById("queueSection");
const queueList = document.getElementById("queueList");
const queueCount = document.getElementById("queueCount");
const clearDoneQueueBtn = document.getElementById("clearDoneQueueBtn");

const resultSection = document.getElementById("resultSection");
const videoThumb = document.getElementById("videoThumb");
const videoDuration = document.getElementById("videoDuration");
const previewPlayBtn = document.getElementById("previewPlayBtn");
const saveThumbBtn = document.getElementById("saveThumbBtn");
const videoExtractor = document.getElementById("videoExtractor");
const videoDomain = document.getElementById("videoDomain");
const videoTitle = document.getElementById("videoTitle");
const videoUploader = document.getElementById("videoUploader");
const bestDownloadBtn = document.getElementById("bestDownloadBtn");
const bestBtnText = document.getElementById("bestBtnText");

const videoTab = document.getElementById("videoTab");
const audioTab = document.getElementById("audioTab");
const subsTab = document.getElementById("subsTab");
const videoCount = document.getElementById("videoCount");
const audioCount = document.getElementById("audioCount");
const subsCount = document.getElementById("subsCount");
const tabButtons = document.querySelectorAll(".tab-btn");

const toggleToolsBtn = document.getElementById("toggleToolsBtn");
const toolsBar = document.getElementById("toolsBar");
const trimStartInput = document.getElementById("trimStartInput");
const trimEndInput = document.getElementById("trimEndInput");
const muteAudioChk = document.getElementById("muteAudioChk");
const exportGifChk = document.getElementById("exportGifChk");
const audioBitrateSelect = document.getElementById("audioBitrateSelect");

const playlistSection = document.getElementById("playlistSection");
const playlistExtractor = document.getElementById("playlistExtractor");
const playlistTitle = document.getElementById("playlistTitle");
const playlistMeta = document.getElementById("playlistMeta");
const playlistSelectAll = document.getElementById("playlistSelectAll");
const playlistQualitySelect = document.getElementById("playlistQualitySelect");
const playlistQueueBtn = document.getElementById("playlistQueueBtn");
const playlistZipBtn = document.getElementById("playlistZipBtn");
const playlistGrid = document.getElementById("playlistGrid");

const historySection = document.getElementById("historySection");
const historyList = document.getElementById("historyList");
const clearHistoryBtn = document.getElementById("clearHistoryBtn");

const previewModal = document.getElementById("previewModal");
const previewTitle = document.getElementById("previewTitle");
const previewVideo = document.getElementById("previewVideo");
const closePreviewBtn = document.getElementById("closePreviewBtn");

const openSettingsBtn = document.getElementById("openSettingsBtn");
const settingsModal = document.getElementById("settingsModal");
const closeSettingsBtn = document.getElementById("closeSettingsBtn");
const saveFolderInput = document.getElementById("saveFolderInput");
const autoSaveFolderChk = document.getElementById("autoSaveFolderChk");
const browserCookiesSelect = document.getElementById("browserCookiesSelect");
const cookiesTextInput = document.getElementById("cookiesTextInput");
const cookiesStatus = document.getElementById("cookiesStatus");
const clearCookiesBtn = document.getElementById("clearCookiesBtn");
const saveSettingsBtn = document.getElementById("saveSettingsBtn");

const HISTORY_STORAGE_KEY = "clipfetch_history_v1";

let currentCatalog = null;
let currentPlaylist = null;
let lastFetchedUrl = "";
let activeInfoController = null;
let scanElapsedTimer = null;
let currentRequestSeq = 0;

// Multi-job active download queue: jobId -> { title, timer, status, ... }
const activeJobs = new Map();

const FALLBACK_THUMB =
  "data:image/svg+xml;utf8," +
  encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360">
      <rect width="640" height="360" fill="#0d0b18"/>
      <circle cx="320" cy="180" r="44" fill="#8b5cf6" fill-opacity="0.25"/>
      <polygon points="306,156 350,180 306,204" fill="#c4b5fd"/>
    </svg>`
  );

function setFetchingState(isLoading) {
  if (scanElapsedTimer) {
    clearInterval(scanElapsedTimer);
    scanElapsedTimer = null;
  }

  btnSpinner.classList.toggle("hidden", !isLoading);
  btnLabel.textContent = isLoading ? "Scanning" : "Analyze";
  loadingBox.classList.toggle("hidden", !isLoading);

  if (isLoading) {
    const startMs = Date.now();
    loadingTitle.textContent = "Scanning link...";
    loadingSub.textContent = "0s";
    scanElapsedTimer = setInterval(() => {
      const sec = Math.floor((Date.now() - startMs) / 1000);
      loadingSub.textContent = `${sec}s`;
    }, 500);
  }
}

function showError(message) {
  errorBox.textContent = message;
  errorBox.classList.remove("hidden");
}

function hideError() {
  errorBox.textContent = "";
  errorBox.classList.add("hidden");
}

function toggleClearBtn() {
  clearBtn.classList.toggle("hidden", !urlInput.value.trim());
}

function looksLikeUrl(value) {
  const v = value.trim();
  return /^https?:\/\/.+\..+/i.test(v) || /^[a-z0-9.-]+\.[a-z]{2,}\/.+/i.test(v);
}

async function fetchVideoInfo(rawUrl) {
  const cleanUrl = (rawUrl || "").trim();
  if (!cleanUrl) {
    showError("Please paste a video link first.");
    return;
  }

  if (activeInfoController) {
    activeInfoController.abort("superseded");
    activeInfoController = null;
  }

  const reqSeq = ++currentRequestSeq;
  const controller = new AbortController();
  activeInfoController = controller;
  let timedOut = false;

  const clientTimeout = setTimeout(() => {
    timedOut = true;
    controller.abort("timeout");
  }, 50000);

  hideError();
  resultSection.classList.add("hidden");
  playlistSection.classList.add("hidden");
  setFetchingState(true);
  lastFetchedUrl = cleanUrl;

  try {
    const resp = await fetch("/api/info", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url: cleanUrl,
        include_playlist: Boolean(playlistToggle.checked),
      }),
      signal: controller.signal,
    });
    const data = await resp.json();
    if (reqSeq !== currentRequestSeq) return;
    if (!resp.ok) {
      throw new Error(data.error || "Unable to fetch video formats.");
    }

    if (data.type === "playlist") {
      currentPlaylist = data;
      currentCatalog = null;
      renderPlaylist(data);
    } else {
      currentCatalog = data;
      currentPlaylist = null;
      renderCatalog(data);
    }
  } catch (err) {
    if (reqSeq !== currentRequestSeq) return;
    if (err.name === "AbortError") {
      if (timedOut) {
        showError("Request timed out (50s). Check if the link opens in your browser or if your ISP/network blocks this domain.");
      }
      return;
    }
    showError(err.message || "Something went wrong while checking this link.");
  } finally {
    clearTimeout(clientTimeout);
    if (reqSeq === currentRequestSeq) {
      activeInfoController = null;
      setFetchingState(false);
    }
  }
}

function renderCatalog(data) {
  videoTitle.textContent = data.title || "Untitled Video";
  videoUploader.textContent = data.uploader ? `By ${data.uploader}` : "Web Video";
  videoDuration.textContent = data.duration_str || "Video";
  videoExtractor.textContent = data.extractor || "Web";
  videoDomain.textContent = data.domain || "";
  videoDomain.classList.toggle("hidden", !data.domain);

  if (data.thumbnail) {
    const thumbSrc = `/api/thumb?url=${encodeURIComponent(data.thumbnail)}`;
    videoThumb.src = thumbSrc;
    videoThumb.onerror = () => {
      videoThumb.onerror = null;
      videoThumb.src = FALLBACK_THUMB;
    };
    saveThumbBtn.href = `/api/thumb?url=${encodeURIComponent(data.thumbnail)}&download=1&title=${encodeURIComponent(data.title || "thumb")}`;
    saveThumbBtn.classList.remove("hidden");
  } else {
    videoThumb.src = FALLBACK_THUMB;
    saveThumbBtn.classList.add("hidden");
  }

  previewPlayBtn.classList.toggle("hidden", !data.preview_token);
  previewPlayBtn.onclick = () => {
    if (!data.preview_token) return;
    openPreviewModal(data.preview_token, data.title || "Preview");
  };

  const best = data.best_preset;
  const bestSize = best && best.filesize_str && best.filesize_str !== "Size unknown" ? ` • ${best.filesize_str}` : "";
  bestBtnText.textContent =
    best && best.height ? `Download ${best.label}${bestSize}` : "Download Best";
  bestDownloadBtn.onclick = () =>
    startDownload({
      format_spec: best ? best.format_spec : "bv*+ba/b",
      stream_token: best ? best.stream_token : "",
      instant_stream: best ? Boolean(best.instant_stream) : false,
      mode: "video",
      raw_ext: best ? best.raw_ext : "mp4",
      convert_mp3: false,
      label: best ? best.label : "Best",
      filesize_str: best ? best.filesize_str : "",
    });

  renderVideoFormats(data.video_formats || [], best);
  renderAudioFormats(data.audio_formats || []);
  renderSubtitles(data.subtitles || [], data.title || "subtitles");

  resultSection.classList.remove("hidden");
}

function formatCodecLabel(vcodec) {
  const c = String(vcodec || "").toLowerCase();
  if (c.includes("avc") || c.includes("h264")) return "H.264";
  if (c.includes("vp9") || c.includes("vp09")) return "VP9";
  if (c.includes("av01") || c.includes("av1")) return "AV1";
  if (c.includes("hev") || c.includes("hvc")) return "HEVC";
  return "";
}

function renderVideoFormats(formats, bestPreset) {
  videoTab.innerHTML = "";
  const list = formats.length ? formats : bestPreset ? [bestPreset] : [];
  videoCount.textContent = String(list.length);

  if (!list.length) {
    videoTab.innerHTML = `<p style="color: var(--muted)">No separate video streams found. Try "Download Best".</p>`;
    return;
  }

  list.forEach((fmt) => {
    const card = document.createElement("div");
    card.className = "quality-card";

    const badgeClass = fmt.height >= 1440 ? "uhd" : fmt.height >= 720 ? "hd" : "";
    const fpsText = fmt.fps >= 50 ? ` • ${fmt.fps}fps` : "";
    const codecText = formatCodecLabel(fmt.vcodec);

    card.innerHTML = `
      <div class="q-left">
        <div class="q-title-row">
          <span class="q-res">${escapeHtml(fmt.label)}</span>
          <span class="q-badge ${badgeClass}">${escapeHtml(fmt.badge || fmt.ext)}</span>
        </div>
        <div class="q-meta">${escapeHtml(fmt.ext)}${codecText ? ` • ${codecText}` : ""}${fpsText} • ${escapeHtml(fmt.filesize_str)}</div>
      </div>
      <button class="dl-btn" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
          <path d="M12 3v12m0 0l-4-4m4 4l4-4"/>
          <path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>
        </svg>
        <span>Save</span>
      </button>
    `;

    card.querySelector(".dl-btn").addEventListener("click", () => {
      startDownload({
        format_spec: fmt.format_spec,
        stream_token: fmt.stream_token || "",
        instant_stream: Boolean(fmt.instant_stream),
        mode: "video",
        raw_ext: fmt.raw_ext || "mp4",
        convert_mp3: false,
        label: fmt.label,
        filesize_str: fmt.filesize_str || "",
      });
    });

    videoTab.appendChild(card);
  });
}

function renderAudioFormats(formats) {
  audioTab.innerHTML = "";
  audioCount.textContent = String(formats.length);

  formats.forEach((fmt) => {
    const card = document.createElement("div");
    card.className = "quality-card";

    card.innerHTML = `
      <div class="q-left">
        <div class="q-title-row">
          <span class="q-res">${escapeHtml(fmt.badge || fmt.ext)}</span>
          <span class="q-badge">AUDIO</span>
        </div>
        <div class="q-meta">${escapeHtml(fmt.label)} • ${escapeHtml(fmt.filesize_str)}</div>
      </div>
      <button class="dl-btn" type="button">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
          <path d="M12 3v12m0 0l-4-4m4 4l4-4"/>
          <path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>
        </svg>
        <span>Save</span>
      </button>
    `;

    card.querySelector(".dl-btn").addEventListener("click", () => {
      startDownload({
        format_spec: fmt.format_spec,
        stream_token: fmt.stream_token || "",
        instant_stream: false,
        mode: "audio",
        raw_ext: fmt.raw_ext || "mp3",
        convert_mp3: Boolean(fmt.convert_mp3),
        label: fmt.label,
      });
    });

    audioTab.appendChild(card);
  });
}

function renderSubtitles(subtitles, title) {
  subsTab.innerHTML = "";
  subsCount.textContent = String(subtitles.length);

  if (!subtitles.length) {
    subsTab.innerHTML = `<p style="color: var(--muted)">No subtitles found for this video.</p>`;
    return;
  }

  subtitles.forEach((sub) => {
    const card = document.createElement("div");
    card.className = "quality-card";
    const srtUrl = `/api/subtitle?url=${encodeURIComponent(sub.url)}&lang=${encodeURIComponent(sub.lang)}&title=${encodeURIComponent(title)}&format=srt`;
    const vttUrl = `/api/subtitle?url=${encodeURIComponent(sub.url)}&lang=${encodeURIComponent(sub.lang)}&title=${encodeURIComponent(title)}&format=vtt`;

    card.innerHTML = `
      <div class="q-left">
        <div class="q-title-row">
          <span class="q-res">${escapeHtml(sub.lang.toUpperCase())}</span>
          <span class="q-badge ${sub.is_auto ? "" : "hd"}">${sub.is_auto ? "AUTO" : "CC"}</span>
        </div>
        <div class="q-meta">${escapeHtml(sub.name)}</div>
      </div>
      <div class="sub-actions">
        <a class="dl-btn" href="${srtUrl}" download>SRT</a>
        <a class="dl-btn" href="${vttUrl}" download>VTT</a>
      </div>
    `;
    subsTab.appendChild(card);
  });
}

function renderPlaylist(data) {
  playlistExtractor.textContent = data.extractor || "Playlist";
  playlistTitle.textContent = data.title || "Playlist";
  playlistMeta.textContent = `${data.count || 0} videos • ${data.uploader || data.domain || ""}`;
  playlistSelectAll.checked = true;
  playlistGrid.innerHTML = "";

  (data.entries || []).forEach((item) => {
    const row = document.createElement("div");
    row.className = "pl-row";
    const thumbUrl = item.thumbnail ? `/api/thumb?url=${encodeURIComponent(item.thumbnail)}` : FALLBACK_THUMB;

    row.innerHTML = `
      <input type="checkbox" class="pl-chk" checked data-url="${escapeHtml(item.url)}" data-title="${escapeHtml(item.title)}" />
      <img class="pl-thumb" src="${thumbUrl}" alt="" onerror="this.src='${FALLBACK_THUMB}'" />
      <div class="pl-info">
        <strong>${item.index}. ${escapeHtml(item.title)}</strong>
        <span>${escapeHtml(item.duration_str || "")}</span>
      </div>
      <button type="button" class="paste-chip pl-inspect">Single</button>
    `;

    row.querySelector(".pl-inspect").addEventListener("click", () => {
      playlistToggle.checked = false;
      urlInput.value = item.url;
      toggleClearBtn();
      fetchVideoInfo(item.url);
    });

    playlistGrid.appendChild(row);
  });

  playlistSection.classList.remove("hidden");
}

function getActiveToolOptions() {
  return {
    trim_start: trimStartInput.value.trim(),
    trim_end: trimEndInput.value.trim(),
    mute_audio: Boolean(muteAudioChk.checked),
    export_gif: Boolean(exportGifChk.checked),
    audio_bitrate: audioBitrateSelect.value || "320",
  };
}

function ensureQueueDom(jobId, titleLabel) {
  queueSection.classList.remove("hidden");
  let el = document.getElementById(`job-${jobId}`);
  if (!el) {
    el = document.createElement("div");
    el.id = `job-${jobId}`;
    el.className = "queue-item";
    el.innerHTML = `
      <div class="transfer-top">
        <div class="transfer-left">
          <span class="transfer-badge">Downloading</span>
          <h3 class="transfer-title">${escapeHtml(titleLabel)}</h3>
        </div>
        <div class="transfer-right">
          <span class="transfer-pct">0%</span>
          <button type="button" class="mini-link danger cancel-job-btn">Cancel</button>
        </div>
      </div>
      <div class="transfer-rail">
        <div class="transfer-fill" style="width: 2%"></div>
      </div>
      <div class="transfer-foot">
        <span class="q-detail">Starting...</span>
        <a class="save-pill hidden" href="#" download>Save</a>
      </div>
    `;
    queueList.prepend(el);

    el.querySelector(".cancel-job-btn").addEventListener("click", async () => {
      await fetch(`/api/download/cancel/${jobId}`, { method: "POST" });
    });
  }
  updateQueueCount();
  return el;
}

function updateQueueCount() {
  queueCount.textContent = String(queueList.children.length);
  queueSection.classList.toggle("hidden", queueList.children.length === 0);
}

async function startDownload(choice, overrideUrl = null, overrideTitle = null) {
  const catalog = currentCatalog;
  const targetUrl = overrideUrl || (catalog && (catalog.source_url || urlInput.value.trim()));
  const videoName = overrideTitle || (catalog && catalog.title) || "video";
  if (!targetUrl) return;
  hideError();

  const tools = getActiveToolOptions();
  const hasTransforms = Boolean(
    tools.trim_start || tools.trim_end || tools.mute_audio || tools.export_gif
  );

  // Instant direct Chrome stream when no FFmpeg transforms are requested
  if (!hasTransforms && choice.instant_stream && choice.stream_token) {
    const streamUrl = `/api/stream/${choice.stream_token}`;
    const ext = choice.raw_ext || "mp4";
    const filename = `${videoName}.${ext}`;
    const instantId = `inst_${Date.now().toString(36)}`;
    const row = ensureQueueDom(instantId, `${videoName} (${choice.label})`);
    row.querySelector(".transfer-badge").textContent = "Browser Download";
    row.querySelector(".transfer-pct").textContent = "Live";
    row.querySelector(".transfer-fill").style.width = "100%";
    row.querySelector(".q-detail").textContent = `Started in Chrome${choice.filesize_str ? ` • ${choice.filesize_str}` : ""}`;
    row.querySelector(".cancel-job-btn").classList.add("hidden");
    const saveLink = row.querySelector(".save-pill");
    saveLink.href = streamUrl;
    saveLink.setAttribute("download", filename);
    saveLink.classList.remove("hidden");

    triggerBrowserDownload(streamUrl, filename);
    addHistoryItem(filename, choice.filesize_str || "", streamUrl);
    return;
  }

  try {
    const resp = await fetch("/api/download/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url: targetUrl,
        format_spec: choice.format_spec,
        stream_token: choice.stream_token || "",
        mode: choice.mode,
        raw_ext: choice.raw_ext,
        convert_mp3: choice.convert_mp3,
        title: videoName,
        used_impersonate: Boolean(catalog && catalog.used_impersonate),
        ...tools,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.error || "Failed to start download.");
    }

    enqueueJobPoller(data.job_id, `${videoName} (${choice.label})`);
  } catch (err) {
    showError(err.message || "Could not start download.");
  }
}

function enqueueJobPoller(jobId, titleLabel) {
  const row = ensureQueueDom(jobId, titleLabel);

  const check = async () => {
    try {
      const resp = await fetch(`/api/download/status/${jobId}`);
      const job = await resp.json();
      if (!resp.ok) {
        throw new Error(job.error || "Job status error.");
      }

      const pct = Math.max(0, Math.min(100, Number(job.percent || 0)));
      row.querySelector(".transfer-badge").textContent = job.stage || "Downloading...";
      row.querySelector(".transfer-pct").textContent = `${pct.toFixed(0)}%`;
      row.querySelector(".transfer-fill").style.width = `${pct}%`;

      const details = [
        job.downloaded_str && job.total_str ? `${job.downloaded_str} / ${job.total_str}` : "",
        job.speed_str,
        job.eta_str ? `ETA ${job.eta_str}` : "",
      ]
        .filter(Boolean)
        .join(" • ");
      row.querySelector(".q-detail").textContent = details || job.stage || "Working...";

      if (job.status === "ready") {
        stopJobPoller(jobId);
        const fileUrl = `/api/download/file/${jobId}`;
        row.querySelector(".transfer-badge").textContent = "Completed";
        row.querySelector(".transfer-pct").textContent = "100%";
        row.querySelector(".transfer-fill").style.width = "100%";
        row.querySelector(".cancel-job-btn").classList.add("hidden");
        row.querySelector(".q-detail").textContent = job.saved_path
          ? `Saved to ${job.saved_path} (${job.filesize_str})`
          : `Ready (${job.filesize_str || "Done"})`;

        const saveLink = row.querySelector(".save-pill");
        saveLink.href = fileUrl;
        saveLink.setAttribute("download", job.filename || "video.mp4");
        saveLink.classList.remove("hidden");

        triggerBrowserDownload(fileUrl, job.filename);
        addHistoryItem(job.filename || "video.mp4", job.filesize_str || "", fileUrl);
      } else if (job.status === "error" || job.status === "cancelled") {
        stopJobPoller(jobId);
        row.classList.add("error");
        row.querySelector(".transfer-badge").textContent = job.status === "cancelled" ? "Cancelled" : "Failed";
        row.querySelector(".cancel-job-btn").classList.add("hidden");
        row.querySelector(".q-detail").textContent = job.error || "Download stopped.";
      }
    } catch (err) {
      stopJobPoller(jobId);
      row.classList.add("error");
      row.querySelector(".q-detail").textContent = err.message || "Lost connection.";
    }
  };

  const timer = setInterval(check, 450);
  activeJobs.set(jobId, { timer });
  check();
}

function stopJobPoller(jobId) {
  const entry = activeJobs.get(jobId);
  if (entry && entry.timer) {
    clearInterval(entry.timer);
  }
  activeJobs.delete(jobId);
}

function triggerBrowserDownload(fileUrl, filename) {
  const a = document.createElement("a");
  a.href = fileUrl;
  a.download = filename || "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

// Persistent History (localStorage)
function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_STORAGE_KEY) || "[]");
  } catch {
    return [];
  }
}

function renderHistory() {
  const items = loadHistory();
  historyList.innerHTML = "";
  historySection.classList.toggle("hidden", items.length === 0);
  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = "history-item";
    row.innerHTML = `
      <span>${escapeHtml(item.filename)} ${item.sizeStr ? `(${escapeHtml(item.sizeStr)})` : ""}</span>
      <a href="${escapeHtml(item.fileUrl)}" download="${escapeHtml(item.filename)}">Save</a>
    `;
    historyList.appendChild(row);
  });
}

function addHistoryItem(filename, sizeStr, fileUrl) {
  const items = loadHistory();
  items.unshift({ filename, sizeStr, fileUrl, ts: Date.now() });
  localStorage.setItem(HISTORY_STORAGE_KEY, JSON.stringify(items.slice(0, 20)));
  renderHistory();
}

clearHistoryBtn.addEventListener("click", () => {
  localStorage.removeItem(HISTORY_STORAGE_KEY);
  renderHistory();
});

clearDoneQueueBtn.addEventListener("click", () => {
  Array.from(queueList.children).forEach((node) => {
    const jid = node.id.replace("job-", "");
    if (!activeJobs.has(jid)) {
      node.remove();
    }
  });
  updateQueueCount();
});

// Preview Modal
function openPreviewModal(token, title) {
  previewTitle.textContent = title;
  previewVideo.src = `/api/stream/${token}?inline=1`;
  previewModal.classList.remove("hidden");
  previewVideo.play().catch(() => {});
}

function closePreviewModal() {
  previewVideo.pause();
  previewVideo.removeAttribute("src");
  previewVideo.load();
  previewModal.classList.add("hidden");
}

closePreviewBtn.addEventListener("click", closePreviewModal);
previewModal.addEventListener("click", (e) => {
  if (e.target === previewModal) closePreviewModal();
});

// Settings Modal
async function openSettingsModal() {
  settingsModal.classList.remove("hidden");
  try {
    const resp = await fetch("/api/settings");
    const s = await resp.json();
    saveFolderInput.value = s.save_folder || "";
    autoSaveFolderChk.checked = Boolean(s.auto_save_folder);
    browserCookiesSelect.value = s.browser_cookies || "";
    cookiesStatus.textContent = s.has_cookies_file ? "cookies.txt is active" : "No cookies.txt uploaded";
  } catch {}
}

openSettingsBtn.addEventListener("click", openSettingsModal);
closeSettingsBtn.addEventListener("click", () => settingsModal.classList.add("hidden"));
settingsModal.addEventListener("click", (e) => {
  if (e.target === settingsModal) settingsModal.classList.add("hidden");
});

saveSettingsBtn.addEventListener("click", async () => {
  try {
    if (cookiesTextInput.value.trim()) {
      const cResp = await fetch("/api/cookies", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cookies_text: cookiesTextInput.value.trim() }),
      });
      if (!cResp.ok) {
        const err = await cResp.json();
        throw new Error(err.error || "Failed to save cookies.");
      }
      cookiesTextInput.value = "";
      cookiesStatus.textContent = "cookies.txt is active";
    }

    const resp = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        save_folder: saveFolderInput.value.trim(),
        auto_save_folder: Boolean(autoSaveFolderChk.checked),
        browser_cookies: browserCookiesSelect.value,
      }),
    });
    if (!resp.ok) throw new Error("Could not save settings.");
    settingsModal.classList.add("hidden");
  } catch (err) {
    showError(err.message);
  }
});

clearCookiesBtn.addEventListener("click", async () => {
  await fetch("/api/cookies", { method: "DELETE" });
  cookiesStatus.textContent = "No cookies.txt uploaded";
});

// Playlist Actions
playlistSelectAll.addEventListener("change", () => {
  playlistGrid.querySelectorAll(".pl-chk").forEach((chk) => {
    chk.checked = playlistSelectAll.checked;
  });
});

function getSelectedPlaylistItems() {
  const items = [];
  playlistGrid.querySelectorAll(".pl-chk:checked").forEach((chk) => {
    items.push({ url: chk.dataset.url, title: chk.dataset.title });
  });
  return items;
}

playlistQueueBtn.addEventListener("click", () => {
  const items = getSelectedPlaylistItems();
  if (!items.length) return showError("Select at least one playlist video.");
  const q = playlistQualitySelect.value;
  const specMap = {
    best: { format_spec: "bv*+ba[ext=m4a]/bv*+ba/b", mode: "video", raw_ext: "mp4", convert_mp3: false, label: "Best" },
    "720p": { format_spec: "bv*[height<=720]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b", mode: "video", raw_ext: "mp4", convert_mp3: false, label: "720p" },
    "480p": { format_spec: "bv*[height<=480]+ba[ext=m4a]/bv*[height<=480]+ba/b[height<=480]/b", mode: "video", raw_ext: "mp4", convert_mp3: false, label: "480p" },
    mp3: { format_spec: "ba/b", mode: "audio", raw_ext: "mp3", convert_mp3: true, label: "MP3" },
  };
  const choice = specMap[q] || specMap.best;
  items.slice(0, 10).forEach((item) => {
    startDownload(choice, item.url, item.title);
  });
});

playlistZipBtn.addEventListener("click", async () => {
  if (!currentPlaylist) return;
  const items = getSelectedPlaylistItems();
  if (!items.length) return showError("Select at least one playlist video.");
  hideError();
  try {
    const resp = await fetch("/api/playlist/zip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: currentPlaylist.title || "playlist",
        quality: playlistQualitySelect.value,
        items,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || "Playlist ZIP failed.");
    enqueueJobPoller(data.job_id, `${currentPlaylist.title} (${items.length} videos ZIP)`);
  } catch (err) {
    showError(err.message);
  }
});

// Tools Drawer & Tabs
toggleToolsBtn.addEventListener("click", () => {
  toolsBar.classList.toggle("hidden");
  toggleToolsBtn.classList.toggle("active", !toolsBar.classList.contains("hidden"));
});

tabButtons.forEach((btn) => {
  btn.addEventListener("click", () => {
    tabButtons.forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const tab = btn.dataset.tab;
    videoTab.classList.toggle("hidden", tab !== "video");
    audioTab.classList.toggle("hidden", tab !== "audio");
    subsTab.classList.toggle("hidden", tab !== "subs");
  });
});

function escapeHtml(str) {
  return String(str || "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

fetchForm.addEventListener("submit", (e) => {
  e.preventDefault();
  fetchVideoInfo(urlInput.value);
});

urlInput.addEventListener("paste", () => {
  setTimeout(() => {
    toggleClearBtn();
    const val = urlInput.value.trim();
    if (looksLikeUrl(val) && val !== lastFetchedUrl) {
      fetchVideoInfo(val);
    }
  }, 30);
});

urlInput.addEventListener("input", toggleClearBtn);

cancelScanBtn.addEventListener("click", () => {
  currentRequestSeq++;
  if (activeInfoController) {
    activeInfoController.abort("user_cancel");
    activeInfoController = null;
  }
  setFetchingState(false);
});

clearBtn.addEventListener("click", () => {
  currentRequestSeq++;
  if (activeInfoController) {
    activeInfoController.abort("cleared");
    activeInfoController = null;
  }
  setFetchingState(false);
  urlInput.value = "";
  lastFetchedUrl = "";
  toggleClearBtn();
  hideError();
  resultSection.classList.add("hidden");
  playlistSection.classList.add("hidden");
  urlInput.focus();
});

pasteBtn.addEventListener("click", async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (text && text.trim()) {
      urlInput.value = text.trim();
      toggleClearBtn();
      fetchVideoInfo(text.trim());
    }
  } catch {
    urlInput.focus();
    showError("Clipboard access denied by browser. Use Ctrl+V inside the link box.");
  }
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closePreviewModal();
    settingsModal.classList.add("hidden");
  }
});

renderHistory();

// Kinetic geometric wave-grid & rising hollow squares background
(function initAnimatedBackground() {
  const canvas = document.getElementById("bgCanvas");
  if (!canvas) return;
  if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    return;
  }

  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  let width = 0;
  let height = 0;
  let squares = [];
  let tick = 0;
  const pointer = { x: -9999, y: -9999 };

  function spawnSquare(randomY) {
    const size = Math.random() * 20 + 10;
    return {
      x: Math.random() * width,
      y: randomY ? Math.random() * height : height + size + 10,
      size,
      speed: Math.random() * 0.45 + 0.2,
      rot: Math.random() * Math.PI,
      rotSpeed: (Math.random() - 0.5) * 0.008,
      alpha: Math.random() * 0.16 + 0.05,
      color: Math.random() > 0.45 ? "139, 92, 246" : Math.random() > 0.5 ? "45, 212, 191" : "236, 72, 153",
    };
  }

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const count = Math.min(28, Math.max(12, Math.floor((width * height) / 52000)));
    squares = Array.from({ length: count }, () => spawnSquare(true));
  }

  window.addEventListener("resize", resize);
  window.addEventListener("mousemove", (e) => {
    pointer.x = e.clientX;
    pointer.y = e.clientY;
  });
  window.addEventListener("mouseleave", () => {
    pointer.x = -9999;
    pointer.y = -9999;
  });

  function step() {
    tick += 0.018;
    ctx.clearRect(0, 0, width, height);

    const gap = 46;
    for (let gx = (width % gap) / 2; gx < width; gx += gap) {
      for (let gy = (height % gap) / 2; gy < height; gy += gap) {
        const wave = Math.sin(gx * 0.012 + tick) * Math.cos(gy * 0.012 - tick * 0.8);
        const dist = Math.hypot(gx - pointer.x, gy - pointer.y);
        const nearMouse = dist < 150 ? (1 - dist / 150) * 0.45 : 0;
        const radius = 1.1 + (wave + 1) * 0.45 + nearMouse * 1.4;
        const alpha = 0.08 + (wave + 1) * 0.05 + nearMouse;

        ctx.fillStyle = nearMouse > 0.1 ? `rgba(167, 139, 250, ${alpha.toFixed(3)})` : `rgba(148, 163, 184, ${alpha.toFixed(3)})`;
        ctx.fillRect(gx - radius * 0.5, gy - radius * 0.5, radius, radius);
      }
    }

    for (let i = 0; i < squares.length; i++) {
      const sq = squares[i];
      sq.y -= sq.speed;
      sq.rot += sq.rotSpeed;

      if (sq.y < -sq.size - 20) {
        squares[i] = spawnSquare(false);
        continue;
      }

      ctx.save();
      ctx.translate(sq.x, sq.y);
      ctx.rotate(sq.rot);
      ctx.strokeStyle = `rgba(${sq.color}, ${sq.alpha.toFixed(3)})`;
      ctx.lineWidth = 1.1;
      ctx.strokeRect(-sq.size / 2, -sq.size / 2, sq.size, sq.size);
      ctx.restore();
    }

    requestAnimationFrame(step);
  }

  resize();
  requestAnimationFrame(step);
})();
