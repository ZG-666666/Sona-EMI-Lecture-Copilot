/**
 * LectureLens v5.1 生产多页前端控制器
 * 核心工程约束：
 * 1. liveRun（活动录音上下文）与 viewSession（查看/回放上下文）彻底隔离；
 * 2. 单一课堂容器管理 P1/P6/P7，外层导航不发生循环；
 * 3. 音频时间窗盲标 [-8s, +2s] + 三桶余额展示 + 早鸟 5 折充值锚点；
 * 4. 关键逻辑统一中文注释，显式暴露所有边界异常。
 */

import { autoCropSlideFromImage } from "/static/auto_crop.js";
import { clearActiveDraft, loadActiveDraft, saveActiveDraft } from "/static/draft_store.js";

function cropSlideDataUrl(rawUrl) {
  return new Promise((resolve) => {
    const img = new Image();
    img.onload = async () => {
      try {
        const res = await autoCropSlideFromImage(img, true);
        resolve(res?.croppedDataUrl || rawUrl);
      } catch {
        resolve(rawUrl);
      }
    };
    img.onerror = () => resolve(rawUrl);
    img.src = rawUrl;
  });
}

// ==================== 本地持久化工具与常量 ====================

const STORAGE_KEYS = {
  AUTH_TOKEN: "ll_auth_token_v5",
  LANG_MODE: "ll_lang_mode_v5",
  DEMO_MODE: "ll_demo_mode_v5",
  DEMO_COURSE: "ll_demo_course_v5",
  AUTO_TRANSLATE_PHOTO: "ll_auto_translate_photo_v5",
};

const AUDIO_DB_NAME = "lecturelens_audio_v1";
const AUDIO_STORE = "recordings";

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtMMSS(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}

function fmtLocalDateTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr).slice(0, 16);
  const y = d.getFullYear();
  const mo = String(d.getMonth() + 1).padStart(2, "0");
  const da = String(d.getDate()).padStart(2, "0");
  const h = String(d.getHours()).padStart(2, "0");
  const mi = String(d.getMinutes()).padStart(2, "0");
  return `${y}/${mo}/${da} ${h}:${mi}`;
}

function genId(prefix) {
  return `${prefix}_${Math.random().toString(16).slice(2, 10)}${Date.now().toString(16).slice(-4)}`;
}

// 全站统一 1.85px 线框单色 SVG 图标（零 raw emoji）
const ICO_SVG = {
  mic: `<svg class="ico" viewBox="0 0 24 24"><rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3M8 21h8"/></svg>`,
  doc: `<svg class="ico" viewBox="0 0 24 24"><rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/></svg>`,
  photo: `<svg class="ico" viewBox="0 0 24 24"><path d="M4 8h3l2-2h6l2 2h3v11H4z"/><circle cx="12" cy="13" r="3.5"/></svg>`,
  flag: `<svg class="ico" viewBox="0 0 24 24"><path d="M6 21V4h11l-2 4 2 4H6"/></svg>`,
  more: `<svg class="ico" viewBox="0 0 24 24"><circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/></svg>`,
};

function pcmChunksToWavBlob(chunks) {
  let totalSamples = 0;
  for (const c of chunks) totalSamples += c.length;
  if (!totalSamples) return null;
  const dataBytes = totalSamples * 2;
  const buf = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buf);
  const writeStr = (off, s) => {
    for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i));
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, 16000, true);
  view.setUint32(28, 32000, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, dataBytes, true);
  let off = 44;
  for (const chunk of chunks) {
    for (let i = 0; i < chunk.length; i++, off += 2) {
      view.setInt16(off, chunk[i], true);
    }
  }
  return new Blob([buf], { type: "audio/wav" });
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    binary += String.fromCharCode(...bytes.subarray(i, i + step));
  }
  return btoa(binary);
}

// 本机录音音频 IndexedDB 存储（诚实声明仅留存本机，不谎称跨设备原声漫游）
function openAudioDb() {
  if (typeof indexedDB === "undefined") return Promise.resolve(null);
  return new Promise((resolve) => {
    try {
      const req = indexedDB.open(AUDIO_DB_NAME, 1);
      req.onupgradeneeded = () => {
        if (!req.result.objectStoreNames.contains(AUDIO_STORE)) {
          req.result.createObjectStore(AUDIO_STORE, { keyPath: "sessionId" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

async function saveLocalSessionAudio(sessionId, blob) {
  if (!sessionId || !blob) return false;
  const db = await openAudioDb();
  if (!db) return false;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(AUDIO_STORE, "readwrite");
      tx.objectStore(AUDIO_STORE).put({ sessionId, blob, savedAt: Date.now() });
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => resolve(false);
    } catch {
      resolve(false);
    }
  });
}

async function loadLocalSessionAudioUrl(sessionId) {
  if (!sessionId) return null;
  const db = await openAudioDb();
  if (!db) return null;
  return new Promise((resolve) => {
    try {
      const tx = db.transaction(AUDIO_STORE, "readonly");
      const req = tx.objectStore(AUDIO_STORE).get(sessionId);
      req.onsuccess = () => {
        const rec = req.result;
        if (rec && rec.blob) {
          resolve(URL.createObjectURL(rec.blob));
        } else {
          resolve(null);
        }
      };
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

// ==================== 全局唯一应用状态 ====================

const state = {
  route: { page: "home", origin: "home", clsTab: "p1", readerTab: "pages", histTab: "sessions" },
  auth: {
    token: localStorage.getItem(STORAGE_KEYS.AUTH_TOKEN) || "",
    user: null,
    enforceAuth: false,
  },
  catalog: null,
  contract: null,
  coreDict: null, // 本地 2.7 万词核心包（gzip 自动解压）
  langMode: localStorage.getItem(STORAGE_KEYS.LANG_MODE) || "bilingual", // 课堂实时字幕语言：bilingual | zh | en
  readerBilingual: false, // 课件与课堂拍图默认纯中文（上原图下中文），点击「双语对照」后切换中英对照
  autoTranslatePhoto: localStorage.getItem(STORAGE_KEYS.AUTO_TRANSLATE_PHOTO) !== "0", // 默认开启拍照自动精译 PPT
  demoMode: localStorage.getItem(STORAGE_KEYS.DEMO_MODE) === "1",
  demoCourse: localStorage.getItem(STORAGE_KEYS.DEMO_COURSE) || "datamining",
  searchQuery: "",
  scrollFollow: true,

  // 活动录制上下文（与浏览/回放视图严格解耦）
  liveRun: {
    active: false,
    sessionId: null,
    runId: null,
    captureState: "idle", // idle | starting | recording | paused | stopping
    syncState: "online",  // online | offline | catching_up | failed
    title: "新课堂笔记",
    provider: "volc_sauc",
    elapsedSec: 0,
    baseSec: 0,
    tickTimer: null,
    ws: null,
    micCtx: null,
    workletNode: null,
    micStream: null,
    demoAudioEl: null,
    demoTimer: null,
    demoBundle: null,
    demoSentIdx: 0,
    wakeLock: null,
    segments: [],
    photos: [],
    slides: [],
    slideIdx: 0,
    slideDockExpanded: false,
    pinnedSlideId: null,
    marks: [],
    bufferedChunks: [],
    seqCounter: 0,
    sampleCounter: 0,
    pcmChunksForLocal: [],
  },

  // 当前课堂视图正在渲染的会话（当 sessionId === liveRun.sessionId 且 liveRun.active 时实时同步）
  viewSession: {
    sessionId: null,
    isReplay: false,
    title: "新课堂笔记",
    createdAt: "",
    durationSec: 0,
    segments: [],
    photos: [],
    slides: [],
    slideIdx: 0,
    slideDockExpanded: false,
    marks: [],
    summary: null,
    summaryLoading: false,
    summaryLoadingText: "",
    audioEl: null,
    audioUrl: null,
    audioRate: 1.0,
    highlightSegId: null,
  },

  // 课件阅读器状态
  reader: {
    docId: null,
    doc: null,
    pages: [],
    pageIdx: 0,
    showOriginal: true,
    mindmap: null,
    mindmapLoading: false,
    mindmapLoadingText: "",
    batchRunning: false,
    batchAbort: false,
    batchDone: 0,
    batchTotal: 0,
    batchText: "",
  },

  // 历史库状态
  history: {
    sessions: [],
    docs: [],
    manageMode: false,
    selectedIds: new Set(),
  },

  pendingOrders: [],
  activeWordCtx: null,
};

const LANG_ORDER = ["bilingual", "zh", "en"];
const LANG_LABEL = { bilingual: "双语", zh: "纯中", en: "纯英" };

// ==================== 网络请求封装 ====================

async function apiFetch(url, options = {}) {
  const headers = new Headers(options.headers || {});
  if (state.auth.token) {
    headers.set("Authorization", `Bearer ${state.auth.token}`);
  }
  const fetchOpts = { ...options, headers };
  if (fetchOpts.json !== undefined) {
    headers.set("Content-Type", "application/json");
    fetchOpts.body = JSON.stringify(fetchOpts.json);
    delete fetchOpts.json;
    if (!fetchOpts.method) fetchOpts.method = "POST";
  }
  const resp = await fetch(url, fetchOpts);
  const text = await resp.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { rawText: text };
  }
  if (!resp.ok) {
    const err = new Error(data.error || data.message || `请求失败 (HTTP ${resp.status})`);
    err.status = resp.status;
    err.code = data.code || "";
    err.payload = data;
    throw err;
  }
  return data;
}

// ==================== Toast 与通用确认框 ====================

function showToast(message, { undoLabel = "", onUndo = null, durationMs = 3800 } = {}) {
  const stack = document.getElementById("toastStack");
  const item = document.createElement("div");
  item.className = "toast-item";
  const span = document.createElement("span");
  span.textContent = message;
  item.appendChild(span);

  if (undoLabel && typeof onUndo === "function") {
    const btn = document.createElement("button");
    btn.className = "toast-undo";
    btn.type = "button";
    btn.textContent = undoLabel;
    btn.addEventListener("click", () => {
      item.remove();
      onUndo();
    });
    item.appendChild(btn);
  }
  stack.appendChild(item);
  setTimeout(() => item.remove(), durationMs);
}

function openActionModal({ title, bodyHtml = "", withInput = false, inputValue = "", inputPlaceholder = "", buttons = [] }) {
  const modal = document.getElementById("actionModal");
  document.getElementById("amTitle").textContent = title;
  document.getElementById("amBody").innerHTML = bodyHtml;
  const input = document.getElementById("amInput");
  if (withInput) {
    input.classList.remove("hidden");
    input.value = inputValue;
    input.placeholder = inputPlaceholder;
  } else {
    input.classList.add("hidden");
  }
  const btnWrap = document.getElementById("amButtons");
  btnWrap.innerHTML = "";
  for (const b of buttons) {
    // 支持 htmlFor 渲染原生 <label>，确保 iOS/iPadOS Safari 弹出相册与文件选择器不被拦截
    const el = document.createElement(b.htmlFor ? "label" : "button");
    if (b.htmlFor) {
      el.htmlFor = b.htmlFor;
    } else {
      el.type = "button";
    }
    el.className = `btn btn-sm ${b.cls || "btn-ghost"}`;
    el.textContent = b.text;
    el.addEventListener("click", () => {
      const val = input.value;
      if (b.closeFirst !== false) closeActionModal();
      if (typeof b.onClick === "function") b.onClick(val);
    });
    btnWrap.appendChild(el);
  }
  modal.classList.remove("hidden");
  if (withInput) setTimeout(() => input.focus(), 40);
}

// 统一导出格式选择弹窗（支持 PDF 打印 / Word .doc / Markdown .md）
function openExportModal({ kind, id, title = "" }) {
  if (!id) {
    showToast("暂无可导出的记录");
    return;
  }
  const base = kind === "doc"
    ? `/api/docs/${encodeURIComponent(id)}/export`
    : `/api/sessions/${encodeURIComponent(id)}/export`;
  openActionModal({
    title: "选择导出格式",
    bodyHtml: `<div>将「<strong>${escapeHtml(title || (kind === "doc" ? "课件精译笔记" : "课堂笔记"))}</strong>」导出为适合复习或提交的文档：</div>`,
    buttons: [
      { text: "Markdown (.md)", cls: "btn-ghost", onClick: () => window.open(`${base}?format=md`, "_blank") },
      { text: "Word (.doc)", cls: "btn-secondary", onClick: () => window.open(`${base}?format=doc`, "_blank") },
      { text: "PDF（打印 / 另存）", cls: "btn-primary", onClick: () => window.open(`${base}?format=pdf`, "_blank") },
    ],
  });
}

// 将相册/相机大图压缩为清晰且轻量的 JPEG DataURL，避免 iOS/iPadOS 高像素原图超时
async function compressImageFileToDataUrl(file, { maxSide = 1600, quality = 0.84 } = {}) {
  const fallbackRead = () =>
    new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("读取图片文件失败"));
      reader.readAsDataURL(file);
    });

  const objUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("图片解码失败"));
      el.src = objUrl;
    });
    const sw = img.naturalWidth || img.width || 0;
    const sh = img.naturalHeight || img.height || 0;
    if (!sw || !sh) return await fallbackRead();
    const scale = Math.min(1, maxSide / Math.max(sw, sh));
    const dw = Math.max(1, Math.round(sw * scale));
    const dh = Math.max(1, Math.round(sh * scale));
    const canvas = document.createElement("canvas");
    canvas.width = dw;
    canvas.height = dh;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#FFFFFF";
    ctx.fillRect(0, 0, dw, dh);
    ctx.drawImage(img, 0, 0, dw, dh);
    return canvas.toDataURL("image/jpeg", quality);
  } catch {
    return await fallbackRead();
  } finally {
    URL.revokeObjectURL(objUrl);
  }
}

// 按需懒加载浏览器端 PDF.js（完整支持现代压缩流 PDF、数学字体与扫描版课件）
let _pdfJsPromise = null;
function loadPdfJsLib() {
  if (window.pdfjsLib) return Promise.resolve(window.pdfjsLib);
  if (_pdfJsPromise) return _pdfJsPromise;
  const sources = [
    {
      lib: "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js",
      worker: "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js",
    },
    {
      lib: "https://unpkg.com/pdfjs-dist@3.11.174/build/pdf.min.js",
      worker: "https://unpkg.com/pdfjs-dist@3.11.174/build/pdf.worker.min.js",
    },
  ];
  const tryLoad = (src) =>
    new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src.lib;
      s.async = true;
      const t = setTimeout(() => {
        s.remove();
        reject(new Error("PDF 渲染引擎加载超时"));
      }, 10000);
      s.onload = () => {
        clearTimeout(t);
        if (window.pdfjsLib) {
          window.pdfjsLib.GlobalWorkerOptions.workerSrc = src.worker;
          resolve(window.pdfjsLib);
        } else {
          reject(new Error("PDF 渲染引擎初始化失败"));
        }
      };
      s.onerror = () => {
        clearTimeout(t);
        s.remove();
        reject(new Error("无法加载 PDF 渲染引擎"));
      };
      document.head.appendChild(s);
    });

  _pdfJsPromise = tryLoad(sources[0]).catch(() => tryLoad(sources[1])).catch((err) => {
    _pdfJsPromise = null;
    throw err;
  });
  return _pdfJsPromise;
}

// 统一课件上传入口：PDF 优先在浏览器端渲染每页画面 + 提取文字（彻底解决压缩/扫描 PDF 报错）
async function uploadDocumentFileSmart(file, onProgress = () => {}) {
  const isPdf = /\.pdf$/i.test(file.name || "") || file.type === "application/pdf";
  if (isPdf) {
    try {
      onProgress("正在加载 PDF 解析引擎…");
      const pdfjs = await loadPdfJsLib();
      const buf = await file.arrayBuffer();
      const doc = await pdfjs.getDocument({ data: new Uint8Array(buf) }).promise;
      const total = Math.min(doc.numPages || 0, 40);
      if (total <= 0) throw new Error("PDF 文件不含可读取页面");
      const pages = [];
      for (let pno = 1; pno <= total; pno += 1) {
        onProgress(`正在解析 PDF · 第 ${pno} / ${total} 页（0 点免费）…`);
        const page = await doc.getPage(pno);
        let rawText = "";
        try {
          const tc = await page.getTextContent();
          rawText = (tc.items || [])
            .map((it) => String(it.str || "").trim())
            .filter(Boolean)
            .join(" ")
            .replace(/\s+/g, " ")
            .trim();
        } catch {
          rawText = "";
        }
        const vp1 = page.getViewport({ scale: 1.0 });
        const scale = Math.min(1.6, Math.max(0.8, 1120 / Math.max(vp1.width || 1, 1)));
        const vp = page.getViewport({ scale });
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(vp.width));
        canvas.height = Math.max(1, Math.round(vp.height));
        const ctx = canvas.getContext("2d");
        ctx.fillStyle = "#FFFFFF";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        await page.render({ canvasContext: ctx, viewport: vp }).promise;
        const imgUrl = canvas.toDataURL("image/jpeg", 0.76);
        const firstLine = rawText.split(/[\n。！？]/)[0]?.slice(0, 80) || `Page ${pno}`;
        pages.push({
          page_num: pno,
          title_en: firstLine,
          raw_text: rawText,
          image_data_url: imgUrl,
        });
      }
      onProgress(`正在上传 ${pages.length} 页课件结构…`);
      const cleanTitle = (file.name || "PDF 课件").replace(/\.pdf$/i, "").trim() || "PDF 课件";
      return await apiFetch("/api/docs/upload", {
        json: {
          title: cleanTitle,
          doc_type: "pdf_rendered",
          pages,
        },
      });
    } catch (pdfErr) {
      // 浏览器端渲染异常时降级尝试服务端解析，若仍失败则给出清晰报错
      onProgress("正在尝试服务端解析 PDF…");
      const fd = new FormData();
      fd.append("file", file);
      try {
        return await apiFetch("/api/docs/upload", { method: "POST", body: fd });
      } catch {
        throw pdfErr;
      }
    }
  }
  onProgress(`正在解析「${file.name}」课件结构（0 点免费）…`);
  const fd = new FormData();
  fd.append("file", file);
  return await apiFetch("/api/docs/upload", { method: "POST", body: fd });
}

function closeActionModal() {
  document.getElementById("actionModal").classList.add("hidden");
}

function closeWordModal() {
  document.getElementById("wordModal").classList.add("hidden");
}

// ==================== 页面路由与单容器导航 ====================

function navigateTo(page, { origin = null, clsTab = null, readerTab = null } = {}) {
  if (origin) state.route.origin = origin;
  if (clsTab) state.route.clsTab = clsTab;
  if (readerTab) state.route.readerTab = readerTab;
  state.route.page = page;

  document.getElementById("app").classList.toggle("wide-reader", page === "reader");
  document.querySelectorAll(".page").forEach((el) => {
    el.classList.toggle("active", el.dataset.page === page);
  });

  if (page === "home") renderHome();
  if (page === "classroom") renderClassroom();
  if (page === "courseware") {
    renderHomeWalletPill();
    refreshCoursewareDocs();
  }
  if (page === "reader") renderReader();
  if (page === "history") refreshHistory();
  if (page === "profile") renderProfile();
}

function handleBackNavigation() {
  if (!document.getElementById("actionModal").classList.contains("hidden")) {
    closeActionModal();
    return;
  }
  if (!document.getElementById("wordModal").classList.contains("hidden")) {
    closeWordModal();
    return;
  }
  const searchBar = document.getElementById("clsSearchBar");
  if (state.route.page === "classroom" && !searchBar.classList.contains("hidden")) {
    searchBar.classList.add("hidden");
    state.searchQuery = "";
    renderClassroomTimeline();
    return;
  }
  if (state.route.page === "history" && state.history.manageMode) {
    state.history.manageMode = false;
    state.history.selectedIds.clear();
    renderHistoryList();
    return;
  }
  if (state.route.page === "classroom") {
    const backTarget = state.route.origin === "history" ? "history" : "home";
    // 正在录制或暂停中点返回，明确给出「后台继续 / 放弃录音 / 结束并保存」三选一
    if (isViewingActiveLive() && (state.liveRun.captureState === "recording" || state.liveRun.captureState === "paused")) {
      openActionModal({
        title: "离开当前录音页面？",
        bodyHtml: "你可以让录音在后台继续运行，或直接放弃本次录音（不保存记录并退还冻结点数）。",
        buttons: [
          { text: "放弃录音（不保存）", cls: "btn-danger", onClick: discardLiveRun },
          { text: "结束并保存", cls: "btn-secondary", onClick: stopLiveRun },
          { text: "后台继续录音", cls: "btn-primary", onClick: () => navigateTo(backTarget) },
        ],
      });
      return;
    }
    stopReplayAudio();
    navigateTo(backTarget);
    return;
  }
  if (state.route.page === "reader") {
    const backTarget = state.route.origin === "history" ? "history" : "courseware";
    navigateTo(backTarget);
    return;
  }
  navigateTo("home");
}

// ==================== 钱包与认证逻辑 ====================

async function loadInitialBootstrap() {
  try {
    const [contract, catalog, me] = await Promise.all([
      apiFetch("/api/v2/contract").catch(() => null),
      apiFetch("/api/billing/catalog").catch(() => null),
      apiFetch("/api/auth/me").catch(() => null),
    ]);
    state.contract = contract;
    state.catalog = catalog;
    if (me) {
      state.auth.enforceAuth = Boolean(me.enforce_auth);
      state.auth.user = me.logged_in ? me.user : null;
      if (!me.logged_in && state.auth.token) {
        state.auth.token = "";
        localStorage.removeItem(STORAGE_KEYS.AUTH_TOKEN);
      }
    }
  } catch (err) {
    showToast(`初始化服务信息失败：${err.message}`);
  }
  renderHome();
  renderProfile();
  // 延迟 4 秒在后台静默加载 2.7 万词核心包，绝不抢占首屏与录音启动带宽
  setTimeout(() => {
    if (state.liveRun.captureState === "starting") {
      setTimeout(loadCoreDictionary, 4000);
      return;
    }
    loadCoreDictionary();
  }, 4000);
}

async function refreshAuthMe() {
  try {
    const me = await apiFetch("/api/auth/me");
    state.auth.enforceAuth = Boolean(me.enforce_auth);
    state.auth.user = me.logged_in ? me.user : null;
  } catch {
    state.auth.user = null;
  }
  renderHomeWalletPill();
  if (state.route.page === "profile") renderProfile();
}

async function loadCoreDictionary() {
  try {
    const resp = await fetch("/api/dict/core");
    if (resp.ok) {
      const json = await resp.json();
      if (json && json.w) state.coreDict = json;
    }
  } catch {
    // 核心词库加载失败不影响云端 /api/lookup
  }
}

function renderHomeWalletPill() {
  const pillText = document.getElementById("homeWalletText");
  const cwText = document.getElementById("cwWalletText");
  const avatarBtn = document.getElementById("btnHomeAvatar");
  const u = state.auth.user;
  if (!u) {
    if (pillText) pillText.textContent = "登录领 300 点";
    if (cwText) cwText.textContent = "登录领点";
    if (avatarBtn) avatarBtn.textContent = "我";
    return;
  }
  const avail = Number(u.balance_points || 0).toFixed(1).replace(/\.0$/, "");
  const held = Number(u.held_points || 0);
  if (pillText) pillText.textContent = held > 0 ? `${avail} 点 · 冻结 ${held}` : `${avail} 点`;
  if (cwText) cwText.textContent = `${avail} 点`;
  if (avatarBtn) {
    const ch = String(u.email || "").trim()[0];
    avatarBtn.textContent = ch ? ch.toUpperCase() : "我";
  }
}

// ==================== P0 首页渲染 ====================

async function renderHome() {
  renderHomeWalletPill();

  // 渲染后台录制保护条（recording / paused）
  const banner = document.getElementById("homeLiveBanner");
  const lr = state.liveRun;
  if (lr.active && (lr.captureState === "recording" || lr.captureState === "paused")) {
    banner.classList.remove("hidden");
    banner.classList.toggle("paused", lr.captureState === "paused");
    document.getElementById("lpbTitle").textContent =
      lr.captureState === "paused"
        ? `已暂停 · ${lr.title} (${fmtMMSS(lr.elapsedSec)})`
        : `录音中 · ${lr.title} (${fmtMMSS(lr.elapsedSec)})`;
  } else {
    banner.classList.add("hidden");
  }

  // 演示模式提示条
  const demoTag = document.getElementById("homeDemoTag");
  demoTag.classList.toggle("hidden", !state.demoMode);
  document.getElementById("homeDemoCourseName").textContent =
    state.demoCourse === "csc5051" ? "CSC5051 大模型真课" : "MDS5110 数据挖掘";

  // 拉取最近 4 条混合记录（Apple .group + .row 分组列表）
  try {
    const [sRes, dRes] = await Promise.all([
      apiFetch("/api/sessions").catch(() => ({ sessions: [] })),
      apiFetch("/api/docs").catch(() => ({ documents: [] })),
    ]);
    const listEl = document.getElementById("homeRecentList");
    const items = [];
    for (const s of (sRes.sessions || []).slice(0, 3)) {
      items.push({ kind: "session", ts: s.created_at, raw: s });
    }
    for (const d of (dRes.documents || []).slice(0, 3)) {
      items.push({ kind: "doc", ts: d.updated_at || d.created_at, raw: d });
    }
    items.sort((a, b) => String(b.ts).localeCompare(String(a.ts)));
    const top = items.slice(0, 4);
    if (!top.length) {
      listEl.innerHTML = `<div class="empty-card" style="box-shadow:none;border:none;">暂无记录，点上方卡片开始第一节课</div>`;
      return;
    }
    listEl.innerHTML = top
      .map((item) => {
        if (item.kind === "session") {
          const s = item.raw;
          const isLive = lr.active && lr.sessionId === s.session_id;
          return `
            <button class="row" data-open-session="${escapeHtml(s.session_id)}" type="button">
              <span class="ic">${ICO_SVG.mic}</span>
              <span class="tx">
                <b>${escapeHtml(s.title || "未命名课堂笔记")}</b>
                <span>${fmtLocalDateTime(s.created_at)} · ${fmtMMSS(s.duration_sec)} · ${s.subtitle_count || 0} 段字幕</span>
              </span>
              ${isLive ? `<span class="row-live-badge">录制中</span>` : `<span class="chev">›</span>`}
            </button>
          `;
        }
        const d = item.raw;
        return `
          <button class="row" data-open-doc="${escapeHtml(d.doc_id)}" type="button">
            <span class="ic ${d.kind === "photo" ? "amber" : ""}">${d.kind === "photo" ? ICO_SVG.photo : ICO_SVG.doc}</span>
            <span class="tx">
              <b>${escapeHtml(d.title || "未命名课件")}</b>
              <span>${fmtLocalDateTime(d.updated_at || d.created_at)} · 已精译 ${d.translated_count || 0}/${d.page_count || 0} 页</span>
            </span>
            <span class="chev">›</span>
          </button>
        `;
      })
      .join("");
  } catch {
    // 忽略首页刷新瞬时误差
  }
}

// ==================== 课堂录制核心引擎 (liveRun) ====================

async function requestWakeLockSafe() {
  try {
    if ("wakeLock" in navigator && document.visibilityState === "visible") {
      state.liveRun.wakeLock = await navigator.wakeLock.request("screen");
    }
  } catch {
    // 网页常亮锁受省电或权限影响可能失败，静默降级
  }
}

function releaseWakeLockSafe() {
  try {
    if (state.liveRun.wakeLock) {
      state.liveRun.wakeLock.release().catch(() => {});
      state.liveRun.wakeLock = null;
    }
  } catch {
    // ignore
  }
}

function mirrorLiveToView() {
  const lr = state.liveRun;
  state.viewSession = {
    sessionId: lr.sessionId,
    isReplay: false,
    title: lr.title,
    createdAt: new Date().toISOString(),
    durationSec: lr.elapsedSec,
    segments: lr.segments,
    photos: lr.photos,
    slides: lr.slides,
    slideIdx: lr.slideIdx,
    slideDockExpanded: lr.slideDockExpanded,
    marks: lr.marks,
    summary: state.viewSession.sessionId === lr.sessionId ? state.viewSession.summary : null,
    audioEl: null,
    audioUrl: null,
    audioRate: 1.0,
    highlightSegId: state.viewSession.highlightSegId,
  };
}

function isViewingActiveLive() {
  return state.liveRun.active && !state.viewSession.isReplay && (
    state.viewSession.sessionId === state.liveRun.sessionId || state.viewSession.sessionId === null
  );
}

async function handleStartLectureClick() {
  const lr = state.liveRun;
  if (lr.active) {
    openActionModal({
      title: "当前有正在进行的课堂",
      bodyHtml: `课堂「<strong>${escapeHtml(lr.title)}</strong>」正处于${lr.captureState === "paused" ? "暂停" : "录音"}状态（${fmtMMSS(lr.elapsedSec)}）。`,
      buttons: [
        {
          text: "保存旧课并开新课",
          cls: "btn-ghost",
          onClick: async () => {
            await stopLiveRun();
            await beginLiveSession();
          },
        },
        {
          text: "返回正在录的课",
          cls: "btn-primary",
          onClick: () => {
            mirrorLiveToView();
            navigateTo("classroom", { origin: "home", clsTab: "p1" });
          },
        },
      ],
    });
    return;
  }
  await beginLiveSession();
}

async function beginLiveSession({ resumeSessionId = null, baseOffsetSec = 0, existingTitle = "" } = {}) {
  // 检查强鉴权登录态与 3 点开播门槛
  if (state.auth.enforceAuth && !state.auth.user) {
    showToast("请先使用邮箱登录领取 300 点体验额度");
    navigateTo("profile", { origin: "home" });
    return;
  }
  if (state.auth.user && Number(state.auth.user.balance_points || 0) < 3.0) {
    openActionModal({
      title: "可用余额不足 3 点",
      bodyHtml: `当前可用点数 <strong>${state.auth.user.balance_points} 点</strong>，开播最低需 3 点。前往内测早鸟 5 折充值或使用兑换码即可继续。`,
      buttons: [
        { text: "取消", cls: "btn-ghost" },
        { text: "去充值 / 领兑换码", cls: "btn-primary", onClick: () => navigateTo("profile", { origin: "classroom" }) },
      ],
    });
    return;
  }

  const lr = state.liveRun;
  lr.active = true;
  lr.captureState = "starting";
  lr.syncState = navigator.onLine ? "online" : "offline";
  lr.runId = genId("run");
  lr.sessionId = resumeSessionId || null;
  lr.resumedExisting = Boolean(resumeSessionId);
  lr.title = existingTitle || (state.demoMode ? (state.demoCourse === "csc5051" ? "CSC5051 大模型真课演练" : "MDS5110 数据挖掘演练") : `课堂笔记 ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`);
  lr.baseSec = Number(baseOffsetSec) || 0;
  lr.elapsedSec = lr.baseSec;
  lr.seqCounter = 0;
  lr.sampleCounter = 0;
  lr.bufferedChunks = [];
  lr.pcmChunksForLocal = [];
  if (!resumeSessionId) {
    lr.segments = [];
    lr.photos = [];
    lr.slides = [];
    lr.marks = [];
    lr.pinnedSlideId = null;
  }

  // 决定实时引擎（Demo 外放 vs 真实麦克风推荐后端引擎）
  if (state.demoMode) {
    lr.provider = "demo_sync";
    try {
      const bundle = await apiFetch(`/api/demo/bundle?course=${encodeURIComponent(state.demoCourse)}`);
      lr.demoBundle = bundle;
      lr.slides = (bundle.slides || []).map((s) => ({
        slide_id: s.slide_id,
        title: s.title_zh || s.title_en || s.title,
        title_en: s.title_en || s.title,
        bullets: s.bullets_en || s.bullets || [],
        bullets_zh: s.bullets_zh || [],
        image_url: s.image_url || "",
        glossary: s.glossary || {},
      }));
      if (lr.slides.length) lr.pinnedSlideId = lr.slides[0].slide_id;
    } catch (err) {
      showToast(`加载演练数据包失败：${err.message}`);
    }
  } else {
    const rec = (state.contract?.providers_ready?.volc_sauc_asr) ? "volc_sauc" : "ark_audio";
    lr.provider = rec;
  }

  mirrorLiveToView();
  state.scrollFollow = true;
  navigateTo("classroom", { origin: "home", clsTab: "p1" });

  // 启动采集（先申请真实麦克风或加载外放音频）
  try {
    if (state.demoMode) {
      await startDemoPlaybackAndStream();
    } else {
      await startRealMicCapture();
    }
    await connectLiveWebSocket();
    lr.captureState = "recording";
    startLiveClock();
    requestWakeLockSafe();
    refreshAuthMe();
  } catch (err) {
    showToast(`启动采集失败：${err.message}`);
    await cleanupFailedLiveStart();
  }
  renderClassroom();
}

async function cleanupFailedLiveStart() {
  const lr = state.liveRun;
  lr.active = false;
  lr.captureState = "idle";
  stopCaptureMedia();
  clearInterval(lr.tickTimer);
  if (lr.ws) {
    try { lr.ws.close(); } catch {}
    lr.ws = null;
  }
  releaseWakeLockSafe();
  renderClassroom();
}

// 内联 16kHz Int16 离主线程采样脚本（零网络 Blob 加载，彻底规避弱网/ngrok 下 AudioWorklet.addModule 中断）
const INLINE_PCM_WORKLET_CODE = `
class Pcm16WorkletProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._targetRate = 16000;
    this._chunkSamples = 1280;
    this._ring = new Int16Array(this._chunkSamples);
    this._pos = 0;
    this._phase = 0.0;
    this._sumSq = 0.0;
    this._rawCount = 0;
  }
  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || !input[0].length) return true;
    const ch = input[0];
    const ratio = sampleRate / this._targetRate;
    for (let i = 0; i < ch.length; i++) { this._sumSq += ch[i] * ch[i]; this._rawCount++; }
    if (ratio <= 1.001) {
      for (let i = 0; i < ch.length; i++) {
        const s = Math.max(-1, Math.min(1, ch[i]));
        this._ring[this._pos++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (this._pos >= this._chunkSamples) this._flush();
      }
    } else {
      // 区间均值抗混叠降采样（如 48kHz -> 16kHz 每 3 点求均值），显著降低手机麦克风高频失真
      while (this._phase + ratio <= ch.length) {
        const start = Math.floor(this._phase);
        const end = Math.min(ch.length, Math.max(start + 1, Math.floor(this._phase + ratio)));
        let acc = 0;
        for (let k = start; k < end; k++) acc += ch[k];
        const s = Math.max(-1, Math.min(1, acc / (end - start)));
        this._ring[this._pos++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (this._pos >= this._chunkSamples) this._flush();
        this._phase += ratio;
      }
      this._phase -= ch.length;
      if (this._phase < 0) this._phase = 0;
    }
    return true;
  }
  _flush() {
    const out = this._ring.slice(0, this._pos);
    const rms = this._rawCount > 0 ? Math.sqrt(this._sumSq / this._rawCount) : 0;
    this.port.postMessage({ pcm: out.buffer, rms }, [out.buffer]);
    this._pos = 0; this._sumSq = 0.0; this._rawCount = 0;
  }
}
registerProcessor("pcm16-worklet", Pcm16WorkletProcessor);
`;

async function startRealMicCapture() {
  const lr = state.liveRun;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    throw new Error("当前浏览器不支持麦克风采集，请升级或改用 HTTPS 访问");
  }
  // 实测手机端开启硬件降噪与回声消除可显著压制房间混响与外放削波，保持英文识别清晰度
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  lr.micStream = stream;
  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  const ctx = new AudioCtx();
  lr.micCtx = ctx;
  // 手机浏览器授权麦克风后 AudioContext 可能处于 suspended，主动唤醒防止无声发包
  if (ctx.state === "suspended") {
    await ctx.resume().catch(() => {});
  }
  const src = ctx.createMediaStreamSource(stream);
  let attachedWorklet = false;
  if (ctx.audioWorklet && typeof AudioWorkletNode === "function") {
    const blobUrl = URL.createObjectURL(new Blob([INLINE_PCM_WORKLET_CODE], { type: "application/javascript" }));
    try {
      await ctx.audioWorklet.addModule(blobUrl);
      const node = new AudioWorkletNode(ctx, "pcm16-worklet");
      node.port.onmessage = (e) => {
        if (lr.captureState !== "recording") return;
        const pcmBuf = e.data?.pcm;
        if (!pcmBuf) return;
        enqueueAndSendPcm(new Int16Array(pcmBuf));
      };
      src.connect(node);
      node.connect(ctx.destination);
      lr.workletNode = node;
      attachedWorklet = true;
    } catch {
      // 降级到 ScriptProcessorNode，确保老旧或受限手机浏览器也能正常转写
    } finally {
      URL.revokeObjectURL(blobUrl);
    }
  }
  if (!attachedWorklet) {
    const proc = ctx.createScriptProcessor(4096, 1, 1);
    const ratio = ctx.sampleRate / 16000;
    let phase = 0;
    const ring = new Int16Array(1280);
    let pos = 0;
    proc.onaudioprocess = (ev) => {
      if (lr.captureState !== "recording") return;
      const ch = ev.inputBuffer.getChannelData(0);
      while (phase < ch.length) {
        const s = Math.max(-1, Math.min(1, ch[Math.floor(phase)]));
        ring[pos++] = s < 0 ? s * 0x8000 : s * 0x7fff;
        if (pos >= ring.length) {
          enqueueAndSendPcm(ring.slice(0));
          pos = 0;
        }
        phase += ratio;
      }
      phase -= ch.length;
    };
    src.connect(proc);
    proc.connect(ctx.destination);
    lr.workletNode = proc;
  }
}

async function startDemoPlaybackAndStream() {
  const lr = state.liveRun;
  const audioUrl = lr.demoBundle?.audio_url || `/api/demo/audio?course=${encodeURIComponent(state.demoCourse)}`;
  const audio = new Audio(audioUrl);
  audio.crossOrigin = "anonymous";
  lr.demoAudioEl = audio;
  await audio.play().catch(() => {
    showToast("演示音频已静音启动（无声也可实时查看云端字幕流）");
  });
  // 每 200ms 推送 3200 采样点（16kHz）驱动服务端 demo_sync 真流式双语字幕生成与计费
  lr.demoTimer = setInterval(() => {
    if (lr.captureState !== "recording") return;
    enqueueAndSendPcm(new Int16Array(3200));
  }, 200);
}

function enqueueAndSendPcm(int16Arr) {
  const lr = state.liveRun;
  lr.pcmChunksForLocal.push(int16Arr);
  lr.seqCounter += 1;
  const seq = lr.seqCounter;
  const startSample = lr.sampleCounter;
  const sampleCount = int16Arr.length;
  lr.sampleCounter += sampleCount;

  const pkt = {
    action: "audio_chunk",
    seq,
    start_sample: startSample,
    sample_count: sampleCount,
    pcm_b64: arrayBufferToBase64(int16Arr.buffer),
  };

  if (lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    try {
      lr.ws.send(JSON.stringify(pkt));
      lr.syncState = "online";
      return;
    } catch {
      // 落入本地缓存队列
    }
  }
  lr.syncState = "offline";
  // 离线队列最多缓 20 分钟（~1500 包/秒级或相应采样）防止爆内存
  if (lr.bufferedChunks.length < 15000) {
    lr.bufferedChunks.push(pkt);
  }
}

function connectLiveWebSocket() {
  const lr = state.liveRun;
  return new Promise((resolve) => {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const wsUrl = `${proto}//${location.host}/ws/session`;
    const ws = new WebSocket(wsUrl);
    lr.ws = ws;

    const timer = setTimeout(() => resolve(), 3000);

    ws.onopen = () => {
      lr.syncState = lr.bufferedChunks.length ? "catching_up" : "online";
      ws.send(JSON.stringify({
        action: "start",
        provider: state.demoMode ? "demo_sync" : lr.provider,
        ab_variant: "B",
        auth_token: state.auth.token || "",
        resume_session_id: lr.sessionId || "",
        run_id: lr.runId,
        allow_reconnect: true,
        title: lr.title,
        slide_id: lr.pinnedSlideId || "",
        audio_offset_sec: lr.baseSec,
      }));
    };

    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        handleWsIncomingMessage(msg, resolve, timer);
      } catch {
        // ignore invalid json
      }
    };

    ws.onclose = () => {
      if (lr.active && lr.captureState === "recording") {
        lr.syncState = "offline";
        updateClassroomStatusBar();
      }
    };

    ws.onerror = () => {
      clearTimeout(timer);
      lr.syncState = "offline";
      resolve();
    };
  });
}

function handleWsIncomingMessage(msg, onStartedResolve, timeoutHandle) {
  const lr = state.liveRun;
  if (msg.type === "started") {
    clearTimeout(timeoutHandle);
    lr.sessionId = msg.session_id;
    lr.runId = msg.run_id || lr.runId;
    if (msg.wallet && state.auth.user) {
      state.auth.user.balance_points = msg.wallet.available_points;
      state.auth.user.held_points = msg.wallet.held_points;
      state.auth.user.playable_seconds = msg.wallet.playable_seconds;
    }
    // 冲刷离线期间积压的音频包与盲标
    flushOfflineQueue();
    if (!state.viewSession.isReplay) {
      mirrorLiveToView();
      if (state.route.page === "classroom") renderClassroom();
      else renderClassroomStatusAndBanner();
    }
    saveDraftSnapshotSafe();
    onStartedResolve();
    return;
  }

  // 所有异步事件严格按 session_id 路由，绝不污染其他回放课堂！
  const targetSid = msg.session_id || lr.sessionId;
  if (targetSid && lr.sessionId && targetSid !== lr.sessionId) return;

  if (msg.type === "subtitle" && msg.segment) {
    upsertLiveSegment(msg.segment);
  } else if (msg.type === "confusion_marked" && msg.mark) {
    mergeMarkIntoList(lr.marks, msg.mark);
    if (isViewingActiveLive()) {
      mirrorLiveToView();
      renderClassroomMarksBadge();
      renderClassroomTimeline();
      if (state.route.clsTab === "p7") renderMarksTab();
    }
  } else if (msg.type === "confusion_unmarked" && msg.mark_id) {
    lr.marks = lr.marks.filter((m) => m.mark_id !== msg.mark_id);
    if (isViewingActiveLive()) {
      mirrorLiveToView();
      renderClassroomMarksBadge();
      renderClassroomTimeline();
      if (state.route.clsTab === "p7") renderMarksTab();
    }
  } else if (msg.type === "marks_updated" && Array.isArray(msg.marks)) {
    lr.marks = msg.marks;
    if (isViewingActiveLive()) {
      mirrorLiveToView();
      renderClassroomMarksBadge();
      renderClassroomTimeline();
      if (state.route.clsTab === "p7") renderMarksTab();
    }
  } else if (msg.type === "session_discarded") {
    if (msg.wallet && state.auth.user) {
      state.auth.user.balance_points = msg.wallet.available_points;
      state.auth.user.held_points = msg.wallet.held_points;
      state.auth.user.playable_seconds = msg.wallet.playable_seconds;
    }
  } else if (msg.type === "error") {
    if (msg.code === "INSUFFICIENT_POINTS") {
      showToast(msg.message || "算力点数已用完，已保留当前全部笔记");
      if (lr.captureState === "recording") pauseLiveRun({ silent: true });
    } else if (msg.message) {
      showToast(msg.message);
    }
  } else if (msg.type === "session_saved") {
    if (msg.wallet && state.auth.user) {
      state.auth.user.balance_points = msg.wallet.available_points;
      state.auth.user.held_points = msg.wallet.held_points;
      state.auth.user.playable_seconds = msg.wallet.playable_seconds;
    }
  }
}

function flushOfflineQueue() {
  const lr = state.liveRun;
  if (!lr.ws || lr.ws.readyState !== WebSocket.OPEN) return;
  while (lr.bufferedChunks.length > 0) {
    const pkt = lr.bufferedChunks.shift();
    lr.ws.send(JSON.stringify(pkt));
  }
  lr.syncState = "online";
}

function upsertLiveSegment(seg) {
  const lr = state.liveRun;
  const idx = lr.segments.findIndex((s) => s.seg_id === seg.seg_id);
  if (idx >= 0) {
    lr.segments[idx] = seg;
  } else {
    lr.segments.push(seg);
  }
  if (isViewingActiveLive()) {
    mirrorLiveToView();
    renderClassroomTimeline();
  }
  saveDraftSnapshotSafe();
}

function mergeMarkIntoList(list, mark) {
  const idx = list.findIndex((m) => m.mark_id === mark.mark_id);
  if (idx >= 0) list[idx] = mark;
  else list.push(mark);
}

function startLiveClock() {
  const lr = state.liveRun;
  clearInterval(lr.tickTimer);
  lr.tickTimer = setInterval(() => {
    if (lr.captureState !== "recording") return;
    lr.elapsedSec += 1;
    updateClassroomStatusBar();
    // 定期断网重连检测
    if (navigator.onLine && (!lr.ws || lr.ws.readyState === WebSocket.CLOSED)) {
      connectLiveWebSocket();
    }
    if (state.route.page === "home") {
      document.getElementById("lpbTitle").textContent = `录音中 · ${lr.title} (${fmtMMSS(lr.elapsedSec)})`;
    }
  }, 1000);
}

function stopCaptureMedia() {
  const lr = state.liveRun;
  clearInterval(lr.demoTimer);
  lr.demoTimer = null;
  if (lr.demoAudioEl) {
    try { lr.demoAudioEl.pause(); } catch {}
    lr.demoAudioEl = null;
  }
  if (lr.workletNode) {
    try { lr.workletNode.disconnect(); } catch {}
    lr.workletNode = null;
  }
  if (lr.micCtx) {
    try { lr.micCtx.close(); } catch {}
    lr.micCtx = null;
  }
  if (lr.micStream) {
    lr.micStream.getTracks().forEach((t) => t.stop());
    lr.micStream = null;
  }
}

async function pauseLiveRun({ silent = false } = {}) {
  const lr = state.liveRun;
  if (!lr.active || lr.captureState !== "recording") return;
  lr.captureState = "paused";
  clearInterval(lr.tickTimer);
  if (lr.demoAudioEl) {
    try { lr.demoAudioEl.pause(); } catch {}
  }
  // 暂停时立即释放硬件麦克风与 AudioContext，彻底归还系统麦克风权限（恢复时 resumeLiveRun 会自动重建）
  if (!state.demoMode) {
    stopCaptureMedia();
  }
  if (lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    lr.ws.send(JSON.stringify({ action: "pause" }));
  }
  releaseWakeLockSafe();
  saveDraftSnapshotSafe();
  if (!silent) showToast("已暂停录制并冻结计时与计费");
  renderClassroom();
  if (state.route.page === "home") renderHome();
}

async function resumeLiveRun() {
  const lr = state.liveRun;
  if (!lr.active || lr.captureState !== "paused") return;
  try {
    if (state.demoMode) {
      if (lr.demoAudioEl) {
        await lr.demoAudioEl.play().catch(() => {});
      }
    } else {
      // 手机端暂停或息屏后浏览器可能回收麦克风轨道或 AudioContext，续录前必须自检并自动重建
      const tracks = lr.micStream ? lr.micStream.getAudioTracks() : [];
      const micBroken = !lr.micStream || !tracks.length || tracks.some((t) => t.readyState !== "live")
        || !lr.micCtx || lr.micCtx.state === "closed" || !lr.workletNode;
      if (micBroken) {
        stopCaptureMedia();
        await startRealMicCapture();
      } else {
        tracks.forEach((t) => { t.enabled = true; });
        if (lr.micCtx.state === "suspended") {
          await lr.micCtx.resume().catch(() => {});
        }
      }
    }

    if (!lr.ws || lr.ws.readyState !== WebSocket.OPEN) {
      await connectLiveWebSocket();
    } else {
      lr.ws.send(JSON.stringify({ action: "resume" }));
    }
    lr.captureState = "recording";
    startLiveClock();
    requestWakeLockSafe();
    showToast("已重新连接语音引擎并继续录制");
  } catch (err) {
    lr.captureState = "paused";
    showToast(`恢复录音失败：${err.message}`);
  }
  renderClassroom();
  if (state.route.page === "home") renderHome();
}

async function stopLiveRun() {
  const lr = state.liveRun;
  if (!lr.active || lr.captureState === "stopping") return;
  lr.captureState = "stopping";
  clearInterval(lr.tickTimer);
  stopCaptureMedia();
  releaseWakeLockSafe();

  const targetSid = lr.sessionId;
  const targetRunId = lr.runId;

  // 把本机录音写入 IndexedDB（诚实仅留本机）
  if (targetSid && lr.pcmChunksForLocal.length) {
    const wavBlob = pcmChunksToWavBlob(lr.pcmChunksForLocal);
    if (wavBlob) await saveLocalSessionAudio(targetSid, wavBlob);
  }

  // 优先走 WS 幂等 stop，失败/断网走 HTTP 兜底收尾
  let savedOk = false;
  if (lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    flushOfflineQueue();
    await new Promise((resolve) => {
      const h = setTimeout(resolve, 2500);
      const prevOnMsg = lr.ws.onmessage;
      lr.ws.onmessage = (evt) => {
        if (prevOnMsg) prevOnMsg(evt);
        try {
          const m = JSON.parse(evt.data);
          if (m.type === "session_saved") {
            savedOk = true;
            clearTimeout(h);
            resolve();
          }
        } catch {}
      };
      lr.ws.send(JSON.stringify({ action: "stop", run_id: targetRunId }));
    });
    try { lr.ws.close(); } catch {}
  }

  if (!savedOk && targetSid) {
    await apiFetch(`/api/sessions/${encodeURIComponent(targetSid)}/stop`, {
      json: { run_id: targetRunId },
    }).catch(() => {});
  }

  lr.active = false;
  lr.captureState = "idle";
  lr.ws = null;
  await clearActiveDraft();
  await refreshAuthMe();

  if (targetSid) {
    await openSessionInClassroom(targetSid, { origin: state.route.origin || "home", clsTab: "p6" });
    showToast("课堂已保存，可点击「生成 AI 总结」或导出笔记");
  } else {
    navigateTo("home");
  }
}

// 放弃本次录音：停止采集、不保存草稿会话并向后端申请全额退还本次冻结点数
async function discardLiveRun() {
  const lr = state.liveRun;
  if (!lr.active || lr.captureState === "stopping") return;
  lr.captureState = "stopping";
  clearInterval(lr.tickTimer);
  stopCaptureMedia();
  releaseWakeLockSafe();

  const targetSid = lr.sessionId;
  const targetRunId = lr.runId;
  const wasResumed = Boolean(lr.resumedExisting);

  let discardedOk = false;
  if (lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    await new Promise((resolve) => {
      const h = setTimeout(resolve, 2000);
      const prevOnMsg = lr.ws.onmessage;
      lr.ws.onmessage = (evt) => {
        if (prevOnMsg) prevOnMsg(evt);
        try {
          const m = JSON.parse(evt.data);
          if (m.type === "session_discarded") {
            discardedOk = true;
            clearTimeout(h);
            resolve();
          }
        } catch {}
      };
      lr.ws.send(JSON.stringify({ action: "discard", run_id: targetRunId }));
    });
    try { lr.ws.close(); } catch {}
  }

  if (!discardedOk && targetSid && !wasResumed) {
    await apiFetch(`/api/sessions/${encodeURIComponent(targetSid)}`, { method: "DELETE" }).catch(() => {});
  }

  lr.active = false;
  lr.captureState = "idle";
  lr.ws = null;
  lr.sessionId = null;
  lr.resumedExisting = false;
  lr.segments = [];
  lr.photos = [];
  lr.marks = [];
  lr.bufferedChunks = [];
  lr.pcmChunksForLocal = [];
  await clearActiveDraft();
  await refreshAuthMe();
  navigateTo("home");
  showToast("已放弃本次录音，冻结点数已退还");
}

function saveDraftSnapshotSafe() {
  const lr = state.liveRun;
  if (!lr.sessionId) return;
  saveActiveDraft({
    sessionId: lr.sessionId,
    runId: lr.runId,
    title: lr.title,
    elapsedSec: lr.elapsedSec,
    segments: lr.segments.slice(-120),
    marks: lr.marks,
    photos: lr.photos.slice(-20),
  }).catch(() => {});
}

// ==================== 音频时间窗盲标 [-8s, +2s] ====================

async function placeBlindMark({ anchorSec = null, seg = null } = {}) {
  const viewingLive = isViewingActiveLive();
  const vs = state.viewSession;
  const lr = state.liveRun;
  const sid = viewingLive ? lr.sessionId : vs.sessionId;

  const anchor = anchorSec !== null ? Number(anchorSec) : (viewingLive ? lr.elapsedSec : Number(seg?.start_sec || 0));
  const winStart = Math.max(0, Math.round((anchor - 8.0) * 10) / 10);
  const winEnd = Math.round((anchor + 2.0) * 10) / 10;
  const markId = genId("mark");

  const markObj = {
    mark_id: markId,
    run_id: viewingLive ? lr.runId : "",
    timestamp_sec: Math.round(anchor * 10) / 10,
    anchor_sec: Math.round(anchor * 10) / 10,
    window_start: winStart,
    window_end: winEnd,
    bound_seg_id: seg && seg.seg_id ? Number(seg.seg_id) : null,
    context_en: seg?.en_text || "",
    context_zh: seg?.zh_text || "",
  };

  if (viewingLive) {
    mergeMarkIntoList(lr.marks, markObj);
    mirrorLiveToView();
  } else {
    mergeMarkIntoList(vs.marks, markObj);
  }
  renderClassroomMarksBadge();
  renderClassroomTimeline();
  if (state.route.clsTab === "p7") renderMarksTab();

  showToast(
    seg ? "已标记该句（再点可取消）" : `已标记刚才 [${fmtMMSS(winStart)}–${fmtMMSS(winEnd)}]`,
    {
      undoLabel: "撤销",
      onUndo: () => removeMarkById(markId),
    }
  );

  if (viewingLive && lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    lr.ws.send(JSON.stringify({ action: "mark_confusion", ...markObj }));
  } else if (sid) {
    try {
      const res = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}/marks/${encodeURIComponent(markId)}`, {
        method: "PUT",
        json: markObj,
      });
      if (res.mark) {
        if (viewingLive) {
          mergeMarkIntoList(lr.marks, res.mark);
          mirrorLiveToView();
        } else {
          mergeMarkIntoList(vs.marks, res.mark);
        }
        renderClassroomMarksBadge();
        renderClassroomTimeline();
        if (state.route.clsTab === "p7") renderMarksTab();
      }
    } catch (err) {
      showToast(`标记同步失败：${err.message}`);
    }
  }
}

async function removeMarkById(markId, { silent = false } = {}) {
  const viewingLive = isViewingActiveLive();
  const vs = state.viewSession;
  const lr = state.liveRun;
  const sid = viewingLive ? lr.sessionId : vs.sessionId;

  if (viewingLive) {
    lr.marks = lr.marks.filter((m) => m.mark_id !== markId);
    mirrorLiveToView();
  } else {
    vs.marks = vs.marks.filter((m) => m.mark_id !== markId);
  }
  renderClassroomMarksBadge();
  renderClassroomTimeline();
  if (state.route.clsTab === "p7") renderMarksTab();
  if (!silent) showToast("已取消该条标记");

  if (viewingLive && lr.ws && lr.ws.readyState === WebSocket.OPEN) {
    lr.ws.send(JSON.stringify({ action: "unmark_confusion", mark_id: markId }));
  }
  if (sid) {
    await apiFetch(`/api/sessions/${encodeURIComponent(sid)}/marks/${encodeURIComponent(markId)}`, {
      method: "DELETE",
    }).catch(() => {});
  }
}

// 点击某句字幕或小旗时：已标记则撤销全部绑定标记，未标记则立即选中标记
async function toggleSegmentMark(seg) {
  if (!seg || seg.seg_id === undefined || seg.seg_id === null) return;
  const segId = Number(seg.seg_id);
  const existing = (state.viewSession.marks || []).filter((m) => Number(m.bound_seg_id) === segId);
  if (existing.length) {
    for (let i = 0; i < existing.length; i += 1) {
      await removeMarkById(existing[i].mark_id, { silent: i > 0 });
    }
    return;
  }
  await placeBlindMark({ anchorSec: Number(seg.start_sec || 0), seg });
}

// ==================== 课堂容器渲染 (P1 / P6 / P7) ====================

async function openSessionInClassroom(sessionId, { origin = "history", clsTab = "p1" } = {}) {
  // 若点开的就是正在录制的课堂 A，直接切回活动现场
  if (state.liveRun.active && state.liveRun.sessionId === sessionId) {
    mirrorLiveToView();
    navigateTo("classroom", { origin, clsTab });
    return;
  }
  stopReplayAudio();
  try {
    const det = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    const sess = det.session || {};
    const timeline = det.timeline || [];
    const segs = timeline.filter((e) => e.kind === "subtitle");
    const slides = timeline.filter((e) => e.kind === "slide");
    const audioUrl = await loadLocalSessionAudioUrl(sessionId);

    state.viewSession = {
      sessionId,
      isReplay: true,
      title: sess.title || "未命名课堂笔记",
      createdAt: sess.created_at || "",
      durationSec: Number(sess.duration_sec || 0),
      segments: segs,
      photos: slides.filter((s) => s.source === "camera" || s.image_data_url),
      slides,
      slideIdx: 0,
      slideDockExpanded: false,
      marks: det.confusion_marks || [],
      summary: sess.summary || null,
      audioEl: audioUrl ? new Audio(audioUrl) : null,
      audioUrl,
      audioRate: 1.0,
      highlightSegId: null,
    };
    bindReplayAudioEvents();
    state.scrollFollow = false;
    navigateTo("classroom", { origin, clsTab });
  } catch (err) {
    showToast(`打开课堂失败：${err.message}`);
  }
}

function stopReplayAudio() {
  const vs = state.viewSession;
  if (vs.audioEl) {
    try { vs.audioEl.pause(); } catch {}
    vs.audioEl = null;
  }
  if (vs.audioUrl) {
    URL.revokeObjectURL(vs.audioUrl);
    vs.audioUrl = null;
  }
}

function bindReplayAudioEvents() {
  const vs = state.viewSession;
  if (!vs.audioEl) return;
  const el = vs.audioEl;
  const playBtn = document.getElementById("btnAudioPlayPause");
  const seekRange = document.getElementById("replaySeekRange");
  const timeLbl = document.getElementById("replayTimeLabel");

  el.ontimeupdate = () => {
    const dur = el.duration || vs.durationSec || 1;
    seekRange.value = String(Math.min(100, Math.round((el.currentTime / dur) * 100)));
    timeLbl.textContent = fmtMMSS(el.currentTime);
  };
  el.onended = () => {
    playBtn.textContent = "播放";
  };
}

function renderClassroom() {
  const vs = state.viewSession;
  document.getElementById("clsTitleBtn").textContent = vs.title || "新课堂笔记";
  document.getElementById("btnClsLang").textContent = LANG_LABEL[state.langMode] || "双语";

  // 内部 P1/P6/P7 视图切换（segment 使用 .on）
  document.querySelectorAll("[data-clstab]").forEach((btn) => {
    btn.classList.toggle("on", btn.dataset.clstab === state.route.clsTab);
  });
  ["p1", "p6", "p7"].forEach((t) => {
    document.getElementById(`tab-${t}`).classList.toggle("active", state.route.clsTab === t);
  });

  renderClassroomStatusAndBanner();
  renderClassroomSlideDock();
  renderClassroomMarksBadge();

  if (state.route.clsTab === "p1") renderClassroomTimeline();
  if (state.route.clsTab === "p6") renderSummaryTab();
  if (state.route.clsTab === "p7") renderMarksTab();

  // 底栏切换（实时 4 键 vs 回放条）
  const liveMode = isViewingActiveLive();
  document.getElementById("btnBackToLatest").classList.toggle("hidden", !liveMode || state.scrollFollow);
  document.getElementById("liveBottomBar").classList.toggle("hidden", !liveMode);
  document.getElementById("replayBottomBar").classList.toggle("hidden", liveMode);

  if (liveMode) {
    const paused = state.liveRun.captureState === "paused";
    const pauseSvg = document.getElementById("barPauseSvg");
    if (pauseSvg) {
      pauseSvg.innerHTML = paused
        ? '<polygon points="7 4 20 12 7 20 7 4" fill="currentColor" stroke="none"/>'
        : '<path d="M9 5v14M15 5v14"/>';
    }
    document.getElementById("barPauseLbl").textContent = paused ? "继续" : "暂停";
  } else {
    const hasAudio = Boolean(vs.audioEl);
    document.getElementById("replayAudioStrip").classList.toggle("hidden", !hasAudio);
    document.getElementById("replayNoAudioHint").classList.toggle("hidden", hasAudio);
    document.getElementById("btnAudioPlayPause").textContent =
      vs.audioEl && !vs.audioEl.paused ? "暂停" : "播放";
    document.getElementById("replayTimeLabel").textContent = fmtMMSS(vs.durationSec);
  }
}

function updateClassroomStatusBar() {
  renderClassroomStatusAndBanner();
}

function renderClassroomStatusAndBanner() {
  const recbar = document.getElementById("clsRecbar");
  const leftEl = document.getElementById("clsStatusLeft");
  const rightEl = document.getElementById("clsStatusRight");
  const alertEl = document.getElementById("clsAlertBanner");
  const liveMode = isViewingActiveLive();

  recbar.classList.remove("paused", "replay");
  if (liveMode) {
    const lr = state.liveRun;
    if (lr.captureState === "recording") {
      leftEl.textContent = `● ${fmtMMSS(lr.elapsedSec)}`;
      rightEl.textContent = lr.syncState === "online" ? "实时同步" : `离线缓存 (${lr.bufferedChunks.length})`;
    } else if (lr.captureState === "paused") {
      recbar.classList.add("paused");
      leftEl.textContent = `暂停 · ${fmtMMSS(lr.elapsedSec)}`;
      rightEl.textContent = "已冻结计费";
    } else {
      leftEl.textContent = fmtMMSS(lr.elapsedSec);
      rightEl.textContent = "就绪";
    }

    const playSec = state.auth.user?.playable_seconds;
    if (lr.syncState === "offline") {
      alertEl.classList.remove("hidden");
      alertEl.textContent = `网络中断，音频与标记缓存于本机（待传 ${lr.bufferedChunks.length} 包），联网后自动补传`;
    } else if (typeof playSec === "number" && playSec > 0 && playSec < 300) {
      alertEl.classList.remove("hidden");
      alertEl.textContent = `余额预警：约可听 ${Math.ceil(playSec / 60)} 分钟，建议前往「我的」补充点数`;
    } else {
      alertEl.classList.add("hidden");
    }
  } else {
    recbar.classList.add("replay");
    leftEl.textContent = `回放 · ${fmtMMSS(state.viewSession.durationSec)}`;
    rightEl.textContent = "只读记录";
    alertEl.classList.add("hidden");
  }
}

function renderClassroomSlideDock() {
  const vs = state.viewSession;
  const dock = document.getElementById("clsSlideDock");
  // 暂无课件时彻底隐藏，不浪费首屏空间
  if (!vs.slides || !vs.slides.length) {
    dock.classList.add("hidden");
    return;
  }
  dock.classList.remove("hidden");
  const idx = Math.max(0, Math.min(vs.slideIdx || 0, vs.slides.length - 1));
  vs.slideIdx = idx;
  const slide = vs.slides[idx];
  document.getElementById("slideDockPage").textContent = `P${idx + 1}/${vs.slides.length}`;
  document.getElementById("slideDockTitle").textContent = slide.title || slide.title_zh || slide.title_en || `课件第 ${idx + 1} 页`;

  const pinned = isViewingActiveLive() && state.liveRun.pinnedSlideId === slide.slide_id;
  const pinBtn = document.getElementById("btnSlidePin");
  pinBtn.classList.toggle("hidden", !isViewingActiveLive());
  pinBtn.classList.toggle("on", pinned);
  pinBtn.textContent = pinned ? "当前页" : "设为当前页";

  const body = document.getElementById("clsSlideBody");
  const chevSvg = document.getElementById("slideChevSvg");
  if (chevSvg) {
    chevSvg.style.transform = vs.slideDockExpanded ? "rotate(180deg)" : "";
  }
  body.classList.toggle("hidden", !vs.slideDockExpanded);
  if (vs.slideDockExpanded) {
    const imgHtml = slide.image_url || slide.image_data_url
      ? `<img src="${escapeHtml(slide.image_url || slide.image_data_url)}" alt="slide preview" />`
      : "";
    const bullets = (slide.bullets_zh && slide.bullets_zh.length ? slide.bullets_zh : slide.bullets) || [];
    body.innerHTML = `${imgHtml}<div>${bullets.map((b) => `<div>• ${escapeHtml(b)}</div>`).join("")}</div>`;
  }
}

function renderClassroomMarksBadge() {
  const cnt = (state.viewSession.marks || []).length;
  const b = document.getElementById("clsMarkBadge");
  b.textContent = String(cnt);
  b.classList.toggle("hidden", cnt === 0);
}

function renderInteractiveEnglishTokens(text, segIndex) {
  if (!text) return "";
  return String(text)
    .split(/([A-Za-z][A-Za-z0-9\-']*)/)
    .map((part) => {
      if (/^[A-Za-z][A-Za-z0-9\-']*$/.test(part)) {
        return `<span class="w" data-word="${escapeHtml(part)}" data-seg="${segIndex}">${escapeHtml(part)}</span>`;
      }
      return escapeHtml(part);
    })
    .join("");
}

function renderClassroomTimeline() {
  const vs = state.viewSession;
  const listEl = document.getElementById("timelineList");
  const scroller = document.getElementById("timelineScroll");
  const q = state.searchQuery.trim().toLowerCase();

  // 按时间混排字幕段与课堂拍照卡片
  const items = [];
  vs.segments.forEach((seg, idx) => items.push({ kind: "seg", ts: Number(seg.start_sec || 0), seg, idx }));
  (vs.photos || []).forEach((ph) => items.push({ kind: "photo", ts: Number(ph.timestamp_sec || 0), photo: ph }));
  items.sort((a, b) => a.ts - b.ts);

  const filtered = q
    ? items.filter((it) => {
        if (it.kind !== "seg") return true;
        return (it.seg.en_text || "").toLowerCase().includes(q) || (it.seg.zh_text || "").toLowerCase().includes(q);
      })
    : items;

  const countEl = document.getElementById("clsSearchCount");
  if (countEl) countEl.textContent = q ? `${filtered.length} 条` : "";

  if (!filtered.length) {
    listEl.innerHTML = q
      ? `<div class="empty-card">未搜到“${escapeHtml(state.searchQuery)}”</div>`
      : `<div class="empty-card">正在聆听… 随时可点下方「标记刚才」按 [-8s, +2s] 时间窗自动对齐原话。</div>`;
    return;
  }

  const markedSegIds = new Set((vs.marks || []).map((m) => Number(m.bound_seg_id)).filter(Boolean));

  listEl.innerHTML = filtered
    .map((it) => {
      if (it.kind === "photo") {
        const p = it.photo;
        const photoLang = state.readerBilingual ? "bilingual" : "zh";
        const reflowHtml = p.reflow ? renderSemanticBlocksHtml(p.reflow, photoLang) : "";
        let statusBarHtml = "";
        if (p.status === "translating" || p.status === "cropping") {
          statusBarHtml = `<div class="photo-progress-line"><span class="spin-sm" aria-hidden="true"></span><span>${escapeHtml(p.progressText || "正在识别英文与公式并语义重排…")}</span></div>`;
        } else if (p.status === "error") {
          statusBarHtml = `<div class="photo-progress-line error"><span>精译失败：${escapeHtml(p.errorMsg || "网络异常")}</span><button class="link-sm" data-reflow-photo="${escapeHtml(p.localId)}" type="button" style="color:var(--red);">重试</button></div>`;
        }
        const headActionHtml = p.reflow
          ? `<button class="pill ${state.readerBilingual ? "on" : ""}" data-toggle-photo-lang="1" type="button" style="min-height:24px;padding:2px 9px;font-size:11.5px;">${state.readerBilingual ? "仅看中文" : "双语对照"}</button>`
          : ((p.status === "translating" || p.status === "cropping")
            ? `<span class="ip-badge" style="color:var(--blue);background:var(--blue-soft);">${p.status === "cropping" ? "自动裁切中…" : "自动精译中…"}</span>`
            : `<button class="btn btn-secondary btn-sm" data-reflow-photo="${escapeHtml(p.localId)}" type="button">精译重排 (2 点)</button>`);
        return `
          <div class="tli ppt">
            <div class="ts-row">
              <span class="ts-btn">${fmtMMSS(p.timestamp_sec)}</span>
            </div>
            <div class="inline-ppt">
              <div class="ip-head">
                <span class="ip-badge">课堂拍图</span>
                ${headActionHtml}
              </div>
              <img src="${escapeHtml(p.image_data_url)}" alt="课堂拍摄 PPT" />
              ${statusBarHtml}
              ${reflowHtml}
            </div>
          </div>
        `;
      }
      const s = it.seg;
      const showEn = state.langMode === "bilingual" || state.langMode === "en";
      const showZh = state.langMode === "bilingual" || state.langMode === "zh";
      const isMarked = markedSegIds.has(Number(s.seg_id));
      const isHl = vs.highlightSegId && Number(vs.highlightSegId) === Number(s.seg_id);

      const stableText = s.zh_stable || (s.zh_final ? s.zh_text : "");
      const draftText = s.zh_draft || (!s.zh_final && !s.zh_stable ? s.zh_text : "");
      const dotsHtml = `<span class="draft-dots" aria-hidden="true"><i></i><i></i><i></i></span>`;

      return `
        <article class="tli ${isMarked ? "marked" : ""} ${isHl ? "highlight" : ""}" id="seg-card-${s.seg_id}" data-segid="${s.seg_id}">
          <div class="ts-row">
            <button class="ts-btn ${vs.isReplay && vs.audioEl ? "playable" : ""}" data-seek-sec="${Number(s.start_sec || 0)}" type="button">
              ${fmtMMSS(s.start_sec)}
            </button>
            <button class="mark-toggle" data-mark-seg="${s.seg_id}" type="button" title="${isMarked ? "点击取消标记" : "标记该句"}">
              ${ICO_SVG.flag}
              <span>${isMarked ? "已标记" : "标记"}</span>
            </button>
          </div>
          ${showEn && s.en_text ? `<div class="en-line">${renderInteractiveEnglishTokens(s.en_text, it.idx)}</div>` : ""}
          ${showZh && (stableText || draftText || !s.zh_final) ? `
            <div class="zh-line">
              ${stableText ? `<span>${escapeHtml(stableText)}</span>` : ""}
              ${draftText ? `<span class="zh-draft"> ${escapeHtml(draftText)}${dotsHtml}</span>` : ""}
              ${!stableText && !draftText && !s.zh_final ? `<span class="zh-draft">识别中${dotsHtml}</span>` : ""}
            </div>
          ` : ""}
        </article>
      `;
    })
    .join("");

  if (state.scrollFollow && !vs.isReplay && !vs.highlightSegId) {
    scroller.scrollTop = scroller.scrollHeight;
  }
}

function renderLoadingSkeletonHtml(title, sub) {
  return `
    <div class="loading-stage" role="status" aria-live="polite">
      <div class="loading-head">
        <span class="spin-sm" aria-hidden="true"></span>
        <div>
          <div class="loading-title">${escapeHtml(title)}</div>
          <div class="loading-sub">${escapeHtml(sub)}</div>
        </div>
      </div>
      <div class="skel-bar" style="width:92%;"></div>
      <div class="skel-bar" style="width:76%;"></div>
      <div class="skel-bar" style="width:84%;"></div>
      <div class="skel-bar" style="width:58%;"></div>
    </div>
  `;
}

function renderSummaryTab() {
  const vs = state.viewSession;
  const container = document.getElementById("summaryContent");
  if (vs.summaryLoading) {
    container.innerHTML = renderLoadingSkeletonHtml(
      "正在生成课后 AI 总结与大纲…",
      vs.summaryLoadingText || "正在通读本节双语字幕与卡顿标记，预计需 5–12 秒"
    );
    return;
  }
  const sum = vs.summary;
  if (!sum) {
    container.innerHTML = `<div class="empty-card">点右上角「生成 AI 总结」，自动提炼核心结论、高频术语与考点提示</div>`;
    return;
  }
  const takeaways = (sum.core_takeaways || [])
    .map((t, i) => `<div class="sum-takeaway-item"><span class="sum-num">${i + 1}</span><span>${escapeHtml(t)}</span></div>`)
    .join("");
  const terms = (sum.key_terms || [])
    .map((kt) => `
      <div class="term-chip-card">
        <div class="term-chip-head">${escapeHtml(kt.term)}<span class="term-chip-zh">${escapeHtml(kt.zh || "")}</span></div>
        ${kt.intuition ? `<div class="term-chip-desc">${escapeHtml(kt.intuition)}</div>` : ""}
      </div>
    `)
    .join("");
  const hints = (sum.exam_hints || []).map((h) => `<li>${escapeHtml(h)}</li>`).join("");
  const markCnt = (vs.marks || []).length;
  container.innerHTML = `
    <div class="sum-section">
      <div class="sum-sec-head">
        <h4 class="sum-sec-title">核心结论</h4>
        <span class="sum-sec-tag">${(sum.core_takeaways || []).length} 条要点</span>
      </div>
      <div class="sum-takeaway-list">${takeaways || `<div class="card-sub">暂无提炼要点</div>`}</div>
    </div>
    ${terms ? `
      <div class="sum-section">
        <div class="sum-sec-head">
          <h4 class="sum-sec-title">高频术语</h4>
          <span class="sum-sec-tag">${(sum.key_terms || []).length} 词</span>
        </div>
        <div class="term-grid">${terms}</div>
      </div>
    ` : ""}
    ${hints ? `
      <div class="sum-section exam-card">
        <div class="sum-sec-head">
          <h4 class="sum-sec-title">考点提示与易混点</h4>
        </div>
        <ul class="exam-list">${hints}</ul>
      </div>
    ` : ""}
    <div class="sum-section">
      <div class="sum-sec-head">
        <h4 class="sum-sec-title">卡顿复盘</h4>
        ${markCnt ? `<button class="link-sm" id="btnSumJumpMarks" type="button">查看 ${markCnt} 条标记 ›</button>` : ""}
      </div>
      <p class="card-sub" style="margin:0;line-height:1.6;">${escapeHtml(sum.confusion_recap || "本节课未记录卡顿点，整体跟听顺畅。")}</p>
    </div>
  `;
  const jumpBtn = document.getElementById("btnSumJumpMarks");
  if (jumpBtn) {
    jumpBtn.addEventListener("click", () => {
      state.route.clsTab = "p7";
      renderClassroom();
    });
  }
}

function renderMarksTab() {
  const vs = state.viewSession;
  const container = document.getElementById("marksContent");
  const marks = vs.marks || [];
  if (!marks.length) {
    container.innerHTML = `<div class="empty-card">听课时点击「标记刚才」或字幕旁小旗即可记录</div>`;
    return;
  }
  container.innerHTML = marks
    .map((m) => `
      <div class="surface-card">
        <div class="ts-row" style="margin-bottom:8px;">
          <span class="badge">
            ${fmtMMSS(m.window_start ?? Math.max(0, (m.anchor_sec || m.timestamp_sec || 0) - 8))} – ${fmtMMSS(m.window_end ?? ((m.anchor_sec || m.timestamp_sec || 0) + 2))}
          </span>
          <div style="display:flex;gap:6px;">
            <button class="pill" data-jump-mark="${escapeHtml(m.mark_id)}" type="button" style="min-height:28px;padding:3px 10px;">定位原话</button>
            ${m.ai_explanation ? "" : `<button class="btn btn-primary btn-sm" data-explain-mark="${escapeHtml(m.mark_id)}" type="button" style="min-height:28px;padding:0 10px;font-size:12px;">AI 精讲</button>`}
            <button class="link-sm" data-del-mark="${escapeHtml(m.mark_id)}" type="button" style="color:var(--red);padding:0 4px;">移除</button>
          </div>
        </div>
        <div class="en-line">${escapeHtml(m.context_en || "正在等待该时间窗字幕定稿…")}</div>
        ${m.context_zh ? `<div class="zh-line">${escapeHtml(m.context_zh)}</div>` : ""}
        ${m.ai_explanation ? `<div class="wm-ai-box" style="margin-top:8px;"><strong>AI 精讲：</strong>${escapeHtml(m.ai_explanation)}</div>` : ""}
      </div>
    `)
    .join("");
}

// ==================== 原页镜像 PPT 中文排版渲染器（默认纯中文，支持一键双语对照） ====================

const GENERIC_BLOCK_TITLES = new Set(["本页要点", "核心要点", "要点", "正文", "结构对比表", "推导流程", "核心公式"]);

// 轻量纯前端 LaTeX 数学符号美化（零外部 CDN 依赖，避免在手机端展示生硬反斜杠）
function formatPrettyLatex(raw) {
  let s = String(raw || "").trim();
  if (!s) return "";
  // 先展开常见包裹命令
  s = s.replace(/\\(?:mathrm|text|mathbf|mathcal|operatorname)\{([^{}]+)\}/g, "$1");
  s = s.replace(/\\frac\{([^{}]+)\}\{([^{}]+)\}/g, "($1) / ($2)");
  const symMap = [
    [/\\alpha\b/g, "α"], [/\\beta\b/g, "β"], [/\\gamma\b/g, "γ"], [/\\delta\b/g, "δ"],
    [/\\epsilon\b/g, "ε"], [/\\varepsilon\b/g, "ε"], [/\\theta\b/g, "θ"], [/\\lambda\b/g, "λ"],
    [/\\mu\b/g, "μ"], [/\\pi\b/g, "π"], [/\\sigma\b/g, "σ"], [/\\tau\b/g, "τ"],
    [/\\phi\b/g, "φ"], [/\\omega\b/g, "ω"], [/\\Sigma\b/g, "Σ"], [/\\Delta\b/g, "Δ"],
    [/\\sum\b/g, "∑"], [/\\prod\b/g, "∏"], [/\\int\b/g, "∫"], [/\\infty\b/g, "∞"],
    [/\\cdot\b/g, "·"], [/\\cdots\b/g, "⋯"], [/\\ldots\b/g, "…"], [/\\times\b/g, "×"],
    [/\\pm\b/g, "±"], [/\\leq\b/g, "≤"], [/\\geq\b/g, "≥"], [/\\neq\b/g, "≠"], [/\\approx\b/g, "≈"],
    [/\\rightarrow\b/g, "→"], [/\\to\b/g, "→"], [/\\leftarrow\b/g, "←"], [/\\in\b/g, "∈"],
    [/\\tanh\b/g, "tanh"], [/\\softmax\b/g, "softmax"], [/\\log\b/g, "log"], [/\\exp\b/g, "exp"],
    [/\\sin\b/g, "sin"], [/\\cos\b/g, "cos"], [/\\max\b/g, "max"], [/\\min\b/g, "min"],
    [/\\left\b/g, ""], [/\\right\b/g, ""], [/\\,/g, " "], [/\\;/g, " "], [/\\!/g, ""],
  ];
  for (const [rx, rep] of symMap) s = s.replace(rx, rep);
  s = s.replace(/\s{2,}/g, " ").trim();
  return s;
}

function renderSemanticBlocksHtml(reflow, langMode = "zh") {
  if (!reflow) return "";
  const isBilingual = langMode === "bilingual";
  const blocks = reflow.blocks || [];
  if (!blocks.length) {
    return `<div class="empty-card">尚未精译排版，点击上方「翻译本页 (1 点)」生成与原 PPT 排版一致的中文讲义。</div>`;
  }

  const headHtml = `
    <div class="sm-slide-head">
      ${isBilingual && reflow.title_en ? `<div class="bi-en sm-title-en">${escapeHtml(reflow.title_en)}</div>` : ""}
      ${reflow.title_zh ? `<div class="sm-title-zh">${escapeHtml(reflow.title_zh)}</div>` : ""}
      ${isBilingual && reflow.summary_en ? `<div class="bi-en" style="margin-top:5px;">${escapeHtml(reflow.summary_en)}</div>` : ""}
      ${reflow.summary_zh ? `<div class="sm-subtitle-zh">${escapeHtml(reflow.summary_zh)}</div>` : ""}
    </div>
  `;

  const renderSectionTitle = (rawTitle, rawTitleEn = "") => {
    const t = String(rawTitle || "").trim();
    const te = String(rawTitleEn || "").trim();
    if (!t || GENERIC_BLOCK_TITLES.has(t)) return "";
    return `<div class="sm-sec-title">${escapeHtml(t)}${isBilingual && te && te !== t ? `<span class="bi-en" style="margin-left:8px;font-weight:500;">${escapeHtml(te)}</span>` : ""}</div>`;
  };

  const bodyHtml = blocks
    .map((blk) => {
      if (blk.type === "callout") {
        const cTitle = String(blk.title_zh || "").trim();
        return `
          <div class="sm-section sm-callout">
            ${cTitle ? `<div class="sm-callout-title">${escapeHtml(cTitle)}</div>` : ""}
            <div class="${isBilingual ? "bi-pair" : ""}">
              ${isBilingual && blk.en ? `<div class="bi-en">${escapeHtml(blk.en)}</div>` : ""}
              ${blk.zh ? `<div class="bi-zh">${escapeHtml(blk.zh)}</div>` : ""}
            </div>
          </div>
        `;
      }
      if (blk.type === "formula") {
        // 双语模式下同时展示公式英文说明与各符号英文义项，确保公式页切换双语时完整呈现中英对照
        const formulaText = formatPrettyLatex(blk.latex || blk.en || "");
        const formulaEnNote = String(blk.intuition_en || "").trim() || (blk.en && formatPrettyLatex(blk.en) !== formulaText ? String(blk.en).trim() : "");
        const syms = (blk.symbols || [])
          .map((s) => {
            const symEn = isBilingual && s.meaning_en ? `<span class="bi-en" style="margin:0 4px 0 0;">${escapeHtml(s.meaning_en)} ·</span> ` : "";
            return `<span class="sm-sym-chip"><code>${escapeHtml(formatPrettyLatex(s.sym))}</code> ${symEn}${escapeHtml(s.meaning_zh)}</span>`;
          })
          .join("");
        return `
          <div class="sm-section sm-formula">
            ${renderSectionTitle(blk.title_zh, blk.title_en)}
            <div class="formula-code">${escapeHtml(formulaText)}</div>
            <div class="${isBilingual && formulaEnNote ? "bi-pair" : ""}">
              ${isBilingual && formulaEnNote ? `<div class="bi-en">${escapeHtml(formulaEnNote)}</div>` : ""}
              ${blk.intuition_zh ? `<div class="sm-formula-note">${escapeHtml(blk.intuition_zh)}</div>` : ""}
            </div>
            ${syms ? `<div class="sm-sym-row">${syms}</div>` : ""}
          </div>
        `;
      }
      if (blk.type === "table") {
        const headersZh = blk.headers_zh?.length ? blk.headers_zh : blk.headers_en || [];
        const headersEn = blk.headers_en || [];
        const thHtml = headersZh
          .map((h, i) => {
            const subEn = isBilingual && headersEn[i] && headersEn[i] !== h ? `<div class="bi-en" style="margin:0 0 2px;">${escapeHtml(headersEn[i])}</div>` : "";
            return `<th>${subEn}${escapeHtml(h)}</th>`;
          })
          .join("");
        const rows = (blk.rows || [])
          .map((r) => `<tr>${r.map((c) => `<td>${escapeHtml(c)}</td>`).join("")}</tr>`)
          .join("");
        return `
          <div class="sm-section sm-table-sec">
            ${renderSectionTitle(blk.title_zh, blk.title_en)}
            <div class="reflow-table-wrap">
              <table class="reflow-table">
                ${headersZh.length ? `<thead><tr>${thHtml}</tr></thead>` : ""}
                <tbody>${rows}</tbody>
              </table>
            </div>
            ${isBilingual && blk.footnote_en ? `<div class="bi-en" style="margin-top:4px;">${escapeHtml(blk.footnote_en)}</div>` : ""}
            ${blk.footnote_zh ? `<div class="sm-footnote">${escapeHtml(blk.footnote_zh)}</div>` : ""}
          </div>
        `;
      }
      if (blk.type === "steps") {
        const stepsHtml = (blk.steps || [])
          .map(
            (st, i) => `
              <li class="sm-step-item ${isBilingual ? "bi-pair" : ""}">
                <span class="sm-step-num">${i + 1}</span>
                <div class="sm-step-body">
                  ${isBilingual && st.en ? `<div class="bi-en">${escapeHtml(st.en)}</div>` : ""}
                  ${st.zh ? `<div class="bi-zh">${escapeHtml(st.zh)}</div>` : ""}
                </div>
              </li>`
          )
          .join("");
        return `<div class="sm-section">${renderSectionTitle(blk.title_zh, blk.title_en)}<ol class="sm-steps">${stepsHtml}</ol></div>`;
      }
      // prose 默认块：贴合原 PPT 的分层项目符号排版
      const itemsHtml = (blk.items || [])
        .map(
          (it) => `
            <li class="sm-bullet-item ${isBilingual ? "bi-pair" : ""}">
              ${isBilingual && it.en ? `<div class="bi-en">${escapeHtml(it.en)}</div>` : ""}
              ${it.zh ? `<div class="bi-zh">${escapeHtml(it.zh)}</div>` : ""}
            </li>`
        )
        .join("");
      return `<div class="sm-section">${renderSectionTitle(blk.title_zh, blk.title_en)}<ul class="sm-bullets">${itemsHtml}</ul></div>`;
    })
    .join("");

  return `<article class="slide-mirror-sheet ${isBilingual ? "mode-bilingual" : "mode-zh"}">${headHtml}<div class="sm-body">${bodyHtml}</div></article>`;
}

// ==================== P2 课件入口 & P3 课件阅读器 ====================

async function refreshCoursewareDocs() {
  try {
    const res = await apiFetch("/api/docs");
    const docs = res.documents || [];
    const el = document.getElementById("coursewareDocsList");
    if (!docs.length) {
      el.innerHTML = `<div class="empty-card" style="box-shadow:none;border:none;">支持 PPTX / DOCX / PDF，上传解析免费，精译 1 点/页</div>`;
      return;
    }
    el.innerHTML = docs
      .map(
        (d) => `
          <button class="row" data-open-doc="${escapeHtml(d.doc_id)}" type="button">
            <span class="ic ${d.kind === "photo" ? "amber" : ""}">${d.kind === "photo" ? ICO_SVG.photo : ICO_SVG.doc}</span>
            <span class="tx">
              <b>${escapeHtml(d.title || "未命名课件")}</b>
              <span>${fmtLocalDateTime(d.updated_at || d.created_at)} · 已精译 ${d.translated_count || 0}/${d.page_count || 0} 页</span>
            </span>
            <span class="chev">›</span>
          </button>
        `
      )
      .join("");
  } catch (err) {
    showToast(`获取课件列表失败：${err.message}`);
  }
}

async function openDocInReader(docId, { origin = "courseware" } = {}) {
  try {
    const det = await apiFetch(`/api/docs/${encodeURIComponent(docId)}`);
    state.reader = {
      docId,
      doc: det.document,
      pages: det.pages || [],
      pageIdx: 0,
      showOriginal: true,
      mindmap: det.document?.mindmap || null,
      mindmapLoading: false,
      mindmapLoadingText: "",
      batchRunning: false,
      batchAbort: false,
      batchDone: 0,
      batchTotal: 0,
      batchText: "",
    };
    navigateTo("reader", { origin, readerTab: "pages" });
  } catch (err) {
    showToast(`打开课件失败：${err.message}`);
  }
}

function renderReader() {
  const rd = state.reader;
  document.getElementById("readerTitle").textContent = rd.doc?.title || "课件阅读";
  const langBtn = document.getElementById("btnReaderLang");
  if (langBtn) {
    langBtn.textContent = state.readerBilingual ? "仅看中文" : "双语对照";
    langBtn.classList.toggle("on", state.readerBilingual);
  }
  document.getElementById("btnReaderToggleOrig").textContent = rd.showOriginal ? "隐藏原图" : "原图";

  document.querySelectorAll("[data-readertab]").forEach((b) => {
    b.classList.toggle("on", b.dataset.readertab === state.route.readerTab);
  });
  document.getElementById("readerPagesView").classList.toggle("hidden", state.route.readerTab !== "pages");
  document.getElementById("readerMindmapView").classList.toggle("hidden", state.route.readerTab !== "mindmap");

  if (state.route.readerTab === "pages") {
    const total = rd.pages.length || 1;
    const idx = Math.max(0, Math.min(rd.pageIdx, total - 1));
    rd.pageIdx = idx;
    const page = rd.pages[idx];
    document.getElementById("readerPageLabel").textContent = `${idx + 1} / ${total}`;
    const prevBtn = document.getElementById("btnReaderPrev");
    const nextBtn = document.getElementById("btnReaderNext");
    if (prevBtn) prevBtn.disabled = idx <= 0;
    if (nextBtn) nextBtn.disabled = idx >= total - 1;

    const batchBtn = document.getElementById("btnTranslateBatch");
    if (batchBtn) {
      batchBtn.textContent = rd.batchRunning ? "停止翻译" : "译未译页";
      batchBtn.classList.toggle("btn-danger", rd.batchRunning);
      batchBtn.classList.toggle("btn-secondary", !rd.batchRunning);
    }
    const bpEl = document.getElementById("readerBatchProgress");
    if (bpEl) {
      bpEl.classList.toggle("hidden", !rd.batchRunning && !rd.batchText);
      const pct = rd.batchTotal > 0 ? Math.round((rd.batchDone / rd.batchTotal) * 100) : 0;
      document.getElementById("readerBatchProgressText").textContent = rd.batchText || "";
      document.getElementById("readerBatchProgressPct").textContent = `${pct}%`;
      document.getElementById("readerBatchProgressFill").style.width = `${pct}%`;
    }

    const origCol = document.getElementById("readerOrigCol");
    origCol.classList.toggle("folded", !rd.showOriginal);
    origCol.classList.toggle("hidden", !rd.showOriginal && window.innerWidth < 900);
    if (page) {
      const chip = document.getElementById("readerPageStatusChip");
      if (chip) {
        chip.textContent = page.status === "READY" ? `P${page.page_num} 已精译` : `P${page.page_num} 待精译`;
        chip.classList.toggle("ready", page.status === "READY");
      }
      // 有原图时严禁再在下方堆叠未排版 PDF 原始英文串，保持视觉清爽
      origCol.innerHTML = `
        <div class="orig-slide-box">
          <div class="orig-slide-cap">原课件 · P${page.page_num}</div>
          ${
            page.image_data_url
              ? `<img src="${escapeHtml(page.image_data_url)}" alt="原课件页" />`
              : page.raw_text
                ? `<div class="orig-raw-text">${escapeHtml(page.raw_text)}</div>`
                : `<div class="card-sub">无原图预览，点击精译将直接解析本页内容</div>`
          }
        </div>
      `;
      document.getElementById("readerReflowCol").innerHTML = renderSemanticBlocksHtml(
        page,
        state.readerBilingual ? "bilingual" : "zh"
      );
      const transBtn = document.getElementById("btnTranslatePage");
      transBtn.textContent = page.status === "READY" ? "已精译" : "翻译本页 (1 点)";
      transBtn.disabled = page.status === "READY" || rd.batchRunning;
    }
  } else {
    renderMindmapView();
  }
}

function renderMindmapView() {
  const rd = state.reader;
  const mm = rd.mindmap;
  const el = document.getElementById("mindmapContainer");
  if (rd.mindmapLoading) {
    el.innerHTML = renderLoadingSkeletonHtml(
      "正在生成课件知识导图与大纲…",
      rd.mindmapLoadingText || "正在提取全套 PPT 章节结构与页码映射，预计需 5–12 秒"
    );
    return;
  }
  if (!mm) {
    el.innerHTML = `<div class="empty-card">点击右上角「生成导图」，自动梳理全套课件知识树与页码跳转大纲</div>`;
    return;
  }
  const branches = mm.branches || [];
  const branchesHtml = branches
    .map(
      (br, bi) => `
        <div class="mm-branch">
          <button class="mm-branch-btn" data-mm-page="${Number(br.page_num || 1)}" type="button">
            <span style="display:flex;align-items:center;min-width:0;">
              <span class="mm-branch-idx">${bi + 1}</span>
              <span>${escapeHtml(br.title)}</span>
            </span>
            <span class="mm-page-pill">P${Number(br.page_num || 1)} ›</span>
          </button>
          ${(br.children || []).length ? `
            <div class="mm-children">
              ${(br.children || [])
                .map(
                  (c) => `
                    <button class="mm-child-btn" data-mm-page="${Number(c.page_num || br.page_num || 1)}" type="button">
                      <span>${escapeHtml(c.title)}</span>
                      <span style="font-size:11px;color:var(--sub);flex:none;">P${Number(c.page_num || br.page_num || 1)} ›</span>
                    </button>`
                )
                .join("")}
            </div>
          ` : ""}
        </div>
      `
    )
    .join("");
  el.innerHTML = `
    <div class="mm-root">
      <span class="mm-root-title">${escapeHtml(mm.root || "课件知识导图")}</span>
      <span class="mm-root-meta">${branches.length} 大主题</span>
    </div>
    <div class="mm-branches">${branchesHtml}</div>
  `;
}

// ==================== P4 历史记录与安全批删 ====================

async function refreshHistory() {
  try {
    const [sRes, dRes] = await Promise.all([
      apiFetch("/api/sessions").catch(() => ({ sessions: [] })),
      apiFetch("/api/docs").catch(() => ({ documents: [] })),
    ]);
    state.history.sessions = sRes.sessions || [];
    state.history.docs = dRes.documents || [];
    renderHistoryList();
  } catch (err) {
    showToast(`加载历史失败：${err.message}`);
  }
}

function renderHistoryList() {
  document.querySelectorAll("[data-histtab]").forEach((b) => {
    b.classList.toggle("on", b.dataset.histtab === state.route.histTab);
  });
  const isSess = state.route.histTab === "sessions";
  const rows = isSess ? state.history.sessions : state.history.docs;
  const manage = state.history.manageMode;

  document.getElementById("btnHistManage").textContent = manage ? "完成" : "选择";
  document.getElementById("histBatchBar").classList.toggle("hidden", !manage);
  document.getElementById("btnHistSelectAll").textContent = `全选 (${rows.length})`;
  document.getElementById("histSelectedCount").textContent = `已选 ${state.history.selectedIds.size} 条`;

  const el = document.getElementById("historyList");
  if (!rows.length) {
    el.innerHTML = `<div class="empty-card" style="box-shadow:none;border:none;">${isSess ? "暂无听课历史记录" : "暂无课件与拍照记录"}</div>`;
    return;
  }

  el.innerHTML = rows
    .map((r) => {
      const id = isSess ? r.session_id : r.doc_id;
      const checked = state.history.selectedIds.has(id);
      const isLive = isSess && state.liveRun.active && state.liveRun.sessionId === id;
      const sub = isSess
        ? `${fmtLocalDateTime(r.created_at)} · ${fmtMMSS(r.duration_sec)} · ${r.subtitle_count || 0} 段 · ${r.confusion_count || 0} 标记`
        : `${fmtLocalDateTime(r.updated_at || r.created_at)} · 已精译 ${r.translated_count || 0}/${r.page_count || 0} 页`;
      const lead = manage
        ? `<span class="chk ${checked ? "checked" : ""}" aria-hidden="true"></span>`
        : `<span class="ic ${!isSess && r.kind === "photo" ? "amber" : ""}">${isSess ? ICO_SVG.mic : (r.kind === "photo" ? ICO_SVG.photo : ICO_SVG.doc)}</span>`;
      const tail = isLive
        ? `<span class="row-live-badge">录制中</span>`
        : (!manage ? `<button class="iconbtn" data-hist-more="${escapeHtml(id)}" type="button" aria-label="更多" style="color:var(--sub);">${ICO_SVG.more}</button>` : "");
      return `
        <div class="row" data-hist-id="${escapeHtml(id)}" role="button" tabindex="0">
          ${lead}
          <span class="tx">
            <b>${escapeHtml(r.title || "未命名记录")}</b>
            <span>${sub}</span>
          </span>
          ${tail}
        </div>
      `;
    })
    .join("");
}

// ==================== P5 我的、早鸟 5 折充值与订单 ====================

async function renderProfile() {
  const u = state.auth.user;
  document.getElementById("authCard").classList.toggle("hidden", Boolean(u));
  document.getElementById("walletCard").classList.toggle("hidden", !u);
  document.getElementById("ledgerCard").classList.toggle("hidden", !u);

  if (u) {
    document.getElementById("walletEmail").textContent = u.email || "";
    document.getElementById("bucketAvailable").textContent = `${Number(u.balance_points || 0).toFixed(1).replace(/\.0$/, "")}`;
    document.getElementById("bucketHeld").textContent = `${Number(u.held_points || 0).toFixed(1).replace(/\.0$/, "")}`;
    const playSec = Number(u.playable_seconds || Math.floor(((u.balance_points || 0) * 1000) / 50));
    document.getElementById("bucketPlayable").textContent = `${Math.floor(playSec / 60)} 分 ${playSec % 60} 秒`;
    refreshLedgerAndOrders();
  }

  // 早鸟 5 折档位渲染（极简 .pack 卡片：单行点数 / 现价+划线原价 / 时长）
  const fmtYuan = (v) => String(v ?? "").replace(/\.00$/, "");
  const fmtSkuDur = (s) => {
    const pts = Number(s.points || 0);
    if (pts === 500) return "≈ 2.8 小时";
    if (pts === 1300) return "≈ 7 小时";
    if (pts === 2200) return "≈ 12 小时";
    if (pts > 0) return `≈ ${(pts / 180).toFixed(1).replace(/\.0$/, "")} 小时`;
    return s.desc || "";
  };
  const skus = state.catalog?.skus || [
    { sku_id: "tier_5", points: 500, price_cny: "5.00", original_price_cny: "10.00" },
    { sku_id: "tier_12", points: 1300, price_cny: "12.00", original_price_cny: "24.00" },
    { sku_id: "tier_20", points: 2200, price_cny: "20.00", original_price_cny: "40.00" },
  ];
  document.getElementById("skuGrid").innerHTML = skus
    .map(
      (s) => `
        <button class="pack ${s.sku_id === "tier_12" ? "featured" : ""}" data-buy-sku="${escapeHtml(s.sku_id)}" type="button">
          <span class="pts">${Number(s.points).toLocaleString()} 点</span>
          <span class="price-row">
            <span class="now">¥${escapeHtml(fmtYuan(s.price_cny))}</span>
            ${s.original_price_cny ? `<span class="orig">¥${escapeHtml(fmtYuan(s.original_price_cny))}</span>` : ""}
          </span>
          <span class="dur">${escapeHtml(fmtSkuDur(s))}</span>
        </button>
      `
    )
    .join("");

  // Demo 演练模式开关
  const chkDemo = document.getElementById("chkDemoMode");
  chkDemo.checked = state.demoMode;
  chkDemo.disabled = state.liveRun.active;
  document.getElementById("demoCoursePicker").classList.toggle("hidden", !state.demoMode);
  document.querySelectorAll("[data-democourse]").forEach((b) => {
    b.classList.toggle("on", b.dataset.democourse === state.demoCourse);
  });
}

async function refreshLedgerAndOrders() {
  if (!state.auth.user) return;
  try {
    const [lRes, oRes] = await Promise.all([
      apiFetch("/api/billing/ledger").catch(() => ({ ledger: [] })),
      apiFetch("/api/billing/orders").catch(() => ({ orders: [] })),
    ]);
    const listEl = document.getElementById("ledgerList");
    const ledger = lRes.ledger || [];
    listEl.innerHTML = ledger.length
      ? ledger
          .slice(0, 15)
          .map((tx) => {
            const plus = Number(tx.delta_points) >= 0;
            return `
              <div class="kv">
                <div style="min-width:0;padding-right:10px;">
                  <div style="font-weight:600;">${escapeHtml(tx.title)}</div>
                  <div style="font-size:11.5px;color:var(--sub);margin-top:2px;">${fmtLocalDateTime(tx.created_at)} · 余额 ${tx.balance_after_points} 点</div>
                </div>
                <span class="ledger-delta ${plus ? "plus" : "minus"}">${plus ? "+" : ""}${tx.delta_points}</span>
              </div>
            `;
          })
          .join("")
      : `<div class="empty-card" style="box-shadow:none;border:none;">暂无消费或充值流水</div>`;

    const pending = (oRes.orders || []).filter((o) => o.status === "PENDING");
    const pBox = document.getElementById("pendingOrderBox");
    if (pending.length) {
      const top = pending[0];
      pBox.classList.remove("hidden");
      pBox.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
          <div>
            <strong>待确认充值单：${escapeHtml(top.order_id)}</strong>（¥${escapeHtml(top.amount_cny)} / ${top.points} 点）
          </div>
          <button class="btn btn-primary btn-sm" data-sync-order="${escapeHtml(top.order_id)}" type="button">付完未到账？点我刷新</button>
        </div>
      `;
    } else {
      pBox.classList.add("hidden");
    }
  } catch {
    // ignore
  }
}

// ==================== 点词查义弹窗 ====================

async function openWordLookup(word, segIdx) {
  const seg = state.viewSession.segments[Number(segIdx)] || {};
  state.activeWordCtx = {
    word,
    sentence_en: seg.en_text || "",
    sentence_zh: seg.zh_text || "",
    slide_card: state.viewSession.slides[state.viewSession.slideIdx || 0] || null,
  };
  document.getElementById("wmWord").textContent = word;
  document.getElementById("wmPhonetic").textContent = "";
  document.getElementById("wmMeta").textContent = "本地核心词库检索中…";
  document.getElementById("wmMeaning").textContent = "";
  const aiBox = document.getElementById("wmAiBox");
  aiBox.classList.add("hidden");
  aiBox.textContent = "";
  const aiBtn = document.getElementById("btnWordAiExplain");
  if (aiBtn) {
    aiBtn.classList.remove("hidden");
    aiBtn.disabled = false;
    aiBtn.textContent = "AI 语境精讲";
  }
  document.getElementById("wordModal").classList.remove("hidden");

  // 1) 先查本机 2.7 万核心词库（兼容紧凑数组 [phonetic, zh, tags] 与对象格式）
  const key = word.toLowerCase();
  const localHit = state.coreDict?.w?.[key] || state.coreDict?.w?.[state.coreDict?.l?.[key]];
  if (localHit) {
    const locPhonetic = Array.isArray(localHit) ? (localHit[0] || "") : (localHit.p || "");
    const locZh = Array.isArray(localHit) ? (localHit[1] || "") : (localHit.z || "");
    const locTagsRaw = Array.isArray(localHit) ? (localHit[2] || "") : (localHit.t || []);
    const locTags = Array.isArray(locTagsRaw) ? locTagsRaw.join(" / ") : String(locTagsRaw).trim().split(/\s+/).filter(Boolean).join(" / ");
    document.getElementById("wmPhonetic").textContent = locPhonetic ? `/${locPhonetic}/` : "";
    document.getElementById("wmMeta").textContent = `本地核心词库即时响应 · ${locTags || "通用词汇"}`;
    document.getElementById("wmMeaning").textContent = String(locZh).replace(/\\n/g, "\n");
  }

  // 2) 并行请求服务端 77 万 ECDICT + 课件术语匹配
  try {
    const res = await apiFetch("/api/lookup", {
      json: {
        word,
        sentence_en: state.activeWordCtx.sentence_en,
        slide_card: state.activeWordCtx.slide_card,
        fast_only: true,
      },
    });
    if (res.phonetic) document.getElementById("wmPhonetic").textContent = `/${res.phonetic}/`;
    if (res.found_in_dict) {
      document.getElementById("wmMeta").textContent = `${res.is_academic_term ? "学科专业术语" : "ECDICT 77 万词库"} · ${res.pos || ""}`;
      document.getElementById("wmMeaning").textContent = res.zh_meaning || "";
      if (res.context_note) {
        aiBox.classList.remove("hidden");
        aiBox.textContent = res.context_note;
      }
    } else if (!localHit) {
      document.getElementById("wmMeta").textContent = "本地词库未收录";
      document.getElementById("wmMeaning").textContent = "点击下方按钮，由 AI 结合当前句子与 PPT 语境直接解析。";
    }
  } catch (err) {
    if (!localHit) {
      document.getElementById("wmMeta").textContent = "离线或网络异常";
      document.getElementById("wmMeaning").textContent = err.message;
    }
  }
}

// ==================== 全局事件绑定 ====================

function bindEvents() {
  // P0 首页入口
  document.getElementById("homeWalletPill").addEventListener("click", () => navigateTo("profile", { origin: "home" }));
  document.getElementById("btnHomeAvatar").addEventListener("click", () => navigateTo("profile", { origin: "home" }));
  document.getElementById("btnStartLecture").addEventListener("click", handleStartLectureClick);
  document.getElementById("btnGoCourseware").addEventListener("click", () => navigateTo("courseware", { origin: "home" }));
  document.getElementById("btnGoHistory").addEventListener("click", () => navigateTo("history", { origin: "home" }));
  document.getElementById("btnHomeSeeAll").addEventListener("click", () => navigateTo("history", { origin: "home" }));
  const returnToLiveClassroom = () => {
    mirrorLiveToView();
    navigateTo("classroom", { origin: "home", clsTab: "p1" });
  };
  document.getElementById("btnLpbReturn").addEventListener("click", returnToLiveClassroom);
  document.getElementById("btnLpbArrow").addEventListener("click", returnToLiveClassroom);
  document.getElementById("btnLpbStop").addEventListener("click", () => {
    openActionModal({
      title: "结束当前课堂录制？",
      bodyHtml: "可保存本次笔记按实计费，或直接放弃本次录音（不保存记录并退还冻结点数）。",
      buttons: [
        { text: "继续录", cls: "btn-ghost" },
        { text: "放弃录音", cls: "btn-danger", onClick: discardLiveRun },
        { text: "结束并保存", cls: "btn-primary", onClick: stopLiveRun },
      ],
    });
  });
  document.getElementById("btnHomeDisableDemo").addEventListener("click", () => {
    state.demoMode = false;
    localStorage.setItem(STORAGE_KEYS.DEMO_MODE, "0");
    renderHome();
  });

  // 顶部栏返回与个人页入口
  document.getElementById("btnCwBack").addEventListener("click", handleBackNavigation);
  document.getElementById("cwWalletPill").addEventListener("click", () => navigateTo("profile", { origin: "courseware" }));
  document.getElementById("btnHistBack").addEventListener("click", handleBackNavigation);
  document.getElementById("btnProfBack").addEventListener("click", handleBackNavigation);

  // 首页与课件列表点击代理
  document.getElementById("homeRecentList").addEventListener("click", (e) => {
    const sc = e.target.closest("[data-open-session]");
    if (sc) openSessionInClassroom(sc.dataset.openSession, { origin: "home", clsTab: "p1" });
    const dc = e.target.closest("[data-open-doc]");
    if (dc) openDocInReader(dc.dataset.openDoc, { origin: "home" });
  });
  document.getElementById("coursewareDocsList").addEventListener("click", (e) => {
    const dc = e.target.closest("[data-open-doc]");
    if (dc) openDocInReader(dc.dataset.openDoc, { origin: "courseware" });
  });
  document.getElementById("btnRefreshDocs").addEventListener("click", refreshCoursewareDocs);

  // 课堂顶栏与子页签
  document.getElementById("btnClsBack").addEventListener("click", handleBackNavigation);
  document.getElementById("clsTitleBtn").addEventListener("click", () => {
    const sid = state.viewSession.sessionId;
    openActionModal({
      title: "修改课堂标题",
      withInput: true,
      inputValue: state.viewSession.title,
      inputPlaceholder: "输入课程名称或章节",
      buttons: [
        { text: "取消", cls: "btn-ghost" },
        {
          text: "保存",
          cls: "btn-primary",
          onClick: async (val) => {
            const clean = val.trim();
            if (!clean) return;
            state.viewSession.title = clean;
            if (isViewingActiveLive()) state.liveRun.title = clean;
            document.getElementById("clsTitleBtn").textContent = clean;
            if (sid) await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`, { method: "PATCH", json: { title: clean } }).catch(() => {});
          },
        },
      ],
    });
  });

  document.getElementById("btnClsSearch").addEventListener("click", () => {
    const bar = document.getElementById("clsSearchBar");
    bar.classList.toggle("hidden");
    if (!bar.classList.contains("hidden")) {
      document.getElementById("clsSearchInput").focus();
    } else {
      state.searchQuery = "";
      renderClassroomTimeline();
    }
  });
  document.getElementById("clsSearchInput").addEventListener("input", (e) => {
    state.searchQuery = e.target.value;
    renderClassroomTimeline();
  });
  document.getElementById("btnClsSearchClear").addEventListener("click", () => {
    document.getElementById("clsSearchBar").classList.add("hidden");
    document.getElementById("clsSearchInput").value = "";
    state.searchQuery = "";
    renderClassroomTimeline();
  });

  document.getElementById("btnClsLang").addEventListener("click", () => {
    const idx = (LANG_ORDER.indexOf(state.langMode) + 1) % LANG_ORDER.length;
    state.langMode = LANG_ORDER[idx];
    localStorage.setItem(STORAGE_KEYS.LANG_MODE, state.langMode);
    document.getElementById("btnClsLang").textContent = LANG_LABEL[state.langMode];
    renderClassroomTimeline();
  });

  document.getElementById("btnClsMore").addEventListener("click", () => {
    const sid = state.viewSession.sessionId;
    openActionModal({
      title: "课堂更多操作",
      buttons: [
        { text: "导入课前 PPTX/PDF", cls: "btn-secondary", htmlFor: "inputLiveDeck" },
        ...(sid ? [{ text: "导出笔记（PDF / Word / MD）", cls: "btn-primary", closeFirst: false, onClick: () => openExportModal({ kind: "session", id: sid, title: state.viewSession.title }) }] : []),
        { text: "关闭", cls: "btn-ghost" },
      ],
    });
  });

  document.querySelectorAll("[data-clstab]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.route.clsTab = btn.dataset.clstab;
      renderClassroom();
    });
  });

  // PPT 挂载条交互
  document.getElementById("btnSlidePrev").addEventListener("click", () => {
    const vs = state.viewSession;
    if (vs.slideIdx > 0) {
      vs.slideIdx -= 1;
      if (isViewingActiveLive()) state.liveRun.slideIdx = vs.slideIdx;
      renderClassroomSlideDock();
    }
  });
  document.getElementById("btnSlideNext").addEventListener("click", () => {
    const vs = state.viewSession;
    if (vs.slideIdx < (vs.slides?.length || 1) - 1) {
      vs.slideIdx += 1;
      if (isViewingActiveLive()) state.liveRun.slideIdx = vs.slideIdx;
      renderClassroomSlideDock();
    }
  });
  document.getElementById("btnSlideToggle").addEventListener("click", () => {
    state.viewSession.slideDockExpanded = !state.viewSession.slideDockExpanded;
    if (isViewingActiveLive()) state.liveRun.slideDockExpanded = state.viewSession.slideDockExpanded;
    renderClassroomSlideDock();
  });
  document.getElementById("btnSlidePin").addEventListener("click", () => {
    const slide = state.viewSession.slides?.[state.viewSession.slideIdx];
    if (!slide || !isViewingActiveLive()) return;
    state.liveRun.pinnedSlideId = slide.slide_id;
    if (state.liveRun.ws && state.liveRun.ws.readyState === WebSocket.OPEN) {
      state.liveRun.ws.send(JSON.stringify({ action: "select_slide", slide_card: slide }));
    }
    renderClassroomSlideDock();
    showToast(`已将热词切换为「${slide.title}」`);
  });

  // 滚动跟随保护（仅实时听课态展示「回到最新」）
  const tlScroll = document.getElementById("timelineScroll");
  tlScroll.addEventListener("scroll", () => {
    const distFromBottom = tlScroll.scrollHeight - tlScroll.scrollTop - tlScroll.clientHeight;
    if (distFromBottom > 48 && isViewingActiveLive()) {
      state.scrollFollow = false;
      document.getElementById("btnBackToLatest").classList.remove("hidden");
    } else {
      state.scrollFollow = true;
      document.getElementById("btnBackToLatest").classList.add("hidden");
    }
  });
  document.getElementById("btnBackToLatest").addEventListener("click", () => {
    state.scrollFollow = true;
    tlScroll.scrollTop = tlScroll.scrollHeight;
    document.getElementById("btnBackToLatest").classList.add("hidden");
  });

  // 时间轴代理（点击单词 / 跳转播音 / 标小旗 / 拍图精译）
  document.getElementById("timelineList").addEventListener("click", async (e) => {
    const wordEl = e.target.closest("[data-word]");
    if (wordEl) {
      e.stopPropagation();
      openWordLookup(wordEl.dataset.word, wordEl.dataset.seg);
      return;
    }
    const seekEl = e.target.closest("[data-seek-sec]");
    if (seekEl && state.viewSession.isReplay && state.viewSession.audioEl) {
      const sec = Number(seekEl.dataset.seekSec || 0);
      state.viewSession.audioEl.currentTime = sec;
      state.viewSession.audioEl.play().catch(() => {});
      document.getElementById("btnAudioPlayPause").textContent = "暂停";
      return;
    }
    const flagEl = e.target.closest("[data-mark-seg]");
    if (flagEl) {
      const segId = Number(flagEl.dataset.markSeg);
      const seg = state.viewSession.segments.find((s) => Number(s.seg_id) === segId);
      if (seg) await toggleSegmentMark(seg);
      return;
    }
    const photoLangEl = e.target.closest("[data-toggle-photo-lang]");
    if (photoLangEl) {
      state.readerBilingual = !state.readerBilingual;
      renderClassroomTimeline();
      return;
    }
    const reflowEl = e.target.closest("[data-reflow-photo]");
    if (reflowEl) {
      const lid = reflowEl.dataset.reflowPhoto;
      const photo = (state.viewSession.photos || []).find((p) => p.localId === lid);
      if (!photo) return;
      translateLivePhoto(photo);
      return;
    }
    // 点击句子中文行也可快捷选中/取消标记（与英文点词查义互不干扰）
    const zhLineEl = e.target.closest(".zh-line");
    if (zhLineEl) {
      const cardEl = zhLineEl.closest("[data-segid]");
      const segId = Number(cardEl?.dataset.segid);
      const seg = state.viewSession.segments.find((s) => Number(s.seg_id) === segId);
      if (seg) await toggleSegmentMark(seg);
    }
  });

  async function translateLivePhoto(photo) {
    if (!photo || photo.status === "translating") return;
    photo.status = "translating";
    photo.errorMsg = "";
    photo.progressText = "正在识别英文、公式并语义重排（2 点）…";
    renderClassroomTimeline();
    try {
      const res = await apiFetch("/api/photos/translate", {
        json: { image_data_url: photo.image_data_url, title: "课堂拍图" },
      });
      photo.reflow = res.reflow || res.page;
      photo.status = "ready";
      photo.progressText = "";
      renderClassroomTimeline();
      refreshAuthMe();
      showToast("课堂拍图语义重排完成");
    } catch (err) {
      photo.status = "error";
      photo.errorMsg = err.message || "翻译失败";
      photo.progressText = "";
      renderClassroomTimeline();
      showToast(`拍图精译失败：${err.message}`);
    }
  }

  // 实时 4 键底栏（使用 htmlFor 原生 <label> 保证 iOS/iPadOS 相册与相机必弹）
  document.getElementById("btnBarPhoto").addEventListener("click", () => {
    openActionModal({
      title: "拍摄或选择课件照片",
      bodyHtml: `
        <div>拍完自动裁剪拉正投影区域并嵌入当前课堂时间轴。</div>
        <label class="modal-toggle">
          <input id="chkAutoTranslatePhoto" type="checkbox" ${state.autoTranslatePhoto ? "checked" : ""} />
          <span>开启 PPT 英文自动精译（一拍即后台翻译，2 点/张）</span>
        </label>
      `,
      buttons: [
        { text: "从相册选图", cls: "btn-ghost", htmlFor: "inputLiveAlbum" },
        { text: "打开相机拍照", cls: "btn-primary", htmlFor: "inputLiveCam" },
      ],
    });
    const chk = document.getElementById("chkAutoTranslatePhoto");
    if (chk) {
      chk.addEventListener("change", () => {
        state.autoTranslatePhoto = chk.checked;
        localStorage.setItem(STORAGE_KEYS.AUTO_TRANSLATE_PHOTO, chk.checked ? "1" : "0");
      });
    }
  });
  document.getElementById("btnBarMark").addEventListener("click", () => placeBlindMark());
  document.getElementById("btnBarPause").addEventListener("click", () => {
    if (state.liveRun.captureState === "paused") resumeLiveRun();
    else pauseLiveRun();
  });
  document.getElementById("btnBarStop").addEventListener("click", () => {
    openActionModal({
      title: "结束本堂课？",
      bodyHtml: "可保存本次笔记进入课后总结，或直接放弃本次录音（不保存并退还冻结点数）。",
      buttons: [
        { text: "继续听课", cls: "btn-ghost" },
        { text: "放弃录音（不保存）", cls: "btn-danger", onClick: discardLiveRun },
        { text: "结束并保存", cls: "btn-primary", onClick: stopLiveRun },
      ],
    });
  });

  // 课中拍照与传图处理（先客户端压缩适配手机/iPad 大图，再裁切并按开关即拍即译）
  const onLivePhotoFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      const rawUrl = await compressImageFileToDataUrl(file, { maxSide: 1600, quality: 0.84 });
      const photo = {
        localId: genId("ph"),
        timestamp_sec: state.liveRun.active ? state.liveRun.elapsedSec : state.viewSession.durationSec,
        image_data_url: rawUrl,
        source: "camera",
        reflow: null,
        status: state.autoTranslatePhoto ? "cropping" : "idle",
        progressText: state.autoTranslatePhoto ? "1/2 正在毫秒级裁切拉正 PPT 区域…" : "",
        errorMsg: "",
      };
      if (isViewingActiveLive()) {
        state.liveRun.photos.push(photo);
        mirrorLiveToView();
      } else {
        state.viewSession.photos.push(photo);
      }
      renderClassroomTimeline();
      photo.image_data_url = await cropSlideDataUrl(rawUrl);
      if (state.autoTranslatePhoto) {
        // 裁切完毕立即切换状态并重绘拉正后的 PPT，再进入 2/2 语义精译（避免 status==='translating' 自锁！）
        photo.status = "idle";
        renderClassroomTimeline();
        translateLivePhoto(photo);
      } else {
        renderClassroomTimeline();
        showToast("已保存裁剪照片到时间轴");
      }
    } catch (err) {
      showToast(`读取照片失败：${err.message}`);
    }
  };
  document.getElementById("inputLiveCam").addEventListener("change", onLivePhotoFile);
  document.getElementById("inputLiveAlbum").addEventListener("change", onLivePhotoFile);

  // 课中导入课前课件（同样支持 PDF 浏览器端逐页解析）
  document.getElementById("inputLiveDeck").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    try {
      showToast("正在解析课件页面…");
      const det = await uploadDocumentFileSmart(file, () => {});
      const slides = (det.pages || []).map((p) => ({
        slide_id: `${det.document.doc_id}_p${p.page_num}`,
        title: p.title_en || `P${p.page_num}`,
        bullets: p.raw_text ? p.raw_text.split("\n").slice(0, 6) : [],
        image_url: p.image_data_url || "",
      }));
      if (isViewingActiveLive()) {
        state.liveRun.slides = slides;
        state.liveRun.slideIdx = 0;
        mirrorLiveToView();
      } else {
        state.viewSession.slides = slides;
        state.viewSession.slideIdx = 0;
      }
      renderClassroomSlideDock();
      showToast(`已载入 ${slides.length} 页课件热词上下文`);
    } catch (err) {
      showToast(`解析课件失败：${err.message}`);
    }
  });

  // 回放底栏与续录保护
  document.getElementById("btnAudioPlayPause").addEventListener("click", () => {
    if (state.liveRun.active && state.liveRun.captureState === "recording") {
      showToast("当前正在录制另一堂课，为避免麦克风录进回放声音已禁止外放");
      return;
    }
    const el = state.viewSession.audioEl;
    if (!el) return;
    if (el.paused) {
      el.play().catch(() => {});
      document.getElementById("btnAudioPlayPause").textContent = "暂停";
    } else {
      el.pause();
      document.getElementById("btnAudioPlayPause").textContent = "播放";
    }
  });
  document.getElementById("btnAudioBack10").addEventListener("click", () => {
    const el = state.viewSession.audioEl;
    if (el) el.currentTime = Math.max(0, el.currentTime - 10);
  });
  document.getElementById("btnAudioFwd10").addEventListener("click", () => {
    const el = state.viewSession.audioEl;
    if (el) el.currentTime = Math.min(el.duration || 99999, el.currentTime + 10);
  });
  document.getElementById("replaySeekRange").addEventListener("input", (e) => {
    const el = state.viewSession.audioEl;
    if (el && el.duration) el.currentTime = (Number(e.target.value) / 100) * el.duration;
  });
  document.getElementById("btnAudioRate").addEventListener("click", (e) => {
    const rates = [1.0, 1.25, 1.5];
    const next = rates[(rates.indexOf(state.viewSession.audioRate) + 1) % rates.length];
    state.viewSession.audioRate = next;
    if (state.viewSession.audioEl) state.viewSession.audioEl.playbackRate = next;
    e.target.textContent = `${next}×`;
  });
  document.getElementById("btnReplayContinue").addEventListener("click", () => {
    if (state.liveRun.active) {
      showToast("请先结束当前正在录制的课堂，再续录历史课堂");
      return;
    }
    beginLiveSession({
      resumeSessionId: state.viewSession.sessionId,
      baseOffsetSec: state.viewSession.durationSec,
      existingTitle: state.viewSession.title,
    });
  });
  document.getElementById("btnReplayExport").addEventListener("click", () => {
    openExportModal({ kind: "session", id: state.viewSession.sessionId, title: state.viewSession.title });
  });

  // P6 AI 总结（带骨架屏缓冲与步骤提示）
  document.getElementById("btnGenerateSummary").addEventListener("click", async () => {
    const sid = state.viewSession.sessionId;
    if (!sid) {
      showToast("课堂尚未保存，请至少录入一条字幕或结束课堂后生成");
      return;
    }
    const btn = document.getElementById("btnGenerateSummary");
    btn.disabled = true;
    btn.textContent = "生成中…";
    state.viewSession.summaryLoading = true;
    state.viewSession.summaryLoadingText = "1/2 正在通读本节双语字幕与卡顿时间窗…";
    renderSummaryTab();
    const stepTimer = setTimeout(() => {
      if (state.viewSession.summaryLoading) {
        state.viewSession.summaryLoadingText = "2/2 正在提炼核心结论、高频术语与考点提示…";
        renderSummaryTab();
      }
    }, 3200);
    try {
      const res = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}/summary`, { json: {} });
      state.viewSession.summary = res;
    } catch (err) {
      showToast(`生成总结失败：${err.message}`);
    } finally {
      clearTimeout(stepTimer);
      state.viewSession.summaryLoading = false;
      state.viewSession.summaryLoadingText = "";
      renderSummaryTab();
      btn.disabled = false;
      btn.textContent = "刷新总结";
    }
  });

  // P7 标记列表代理
  document.getElementById("marksContent").addEventListener("click", async (e) => {
    const jumpId = e.target.closest("[data-jump-mark]")?.dataset.jumpMark;
    if (jumpId) {
      const m = (state.viewSession.marks || []).find((x) => x.mark_id === jumpId);
      if (m) {
        state.viewSession.highlightSegId = m.bound_seg_id || null;
        state.route.clsTab = "p1";
        renderClassroom();
        if (m.bound_seg_id) {
          setTimeout(() => {
            document.getElementById(`seg-card-${m.bound_seg_id}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
          }, 80);
        }
      }
      return;
    }
    const expBtn = e.target.closest("[data-explain-mark]");
    if (expBtn) {
      const mid = expBtn.dataset.explainMark;
      const m = (state.viewSession.marks || []).find((x) => x.mark_id === mid);
      if (!m) return;
      expBtn.disabled = true;
      expBtn.textContent = "解析中…";
      try {
        const res = await apiFetch("/api/confusion/explain", {
          json: {
            session_id: state.viewSession.sessionId || "",
            mark_id: mid,
            context_en: m.context_en || "",
            context_zh: m.context_zh || "",
            slide_card: state.viewSession.slides?.[state.viewSession.slideIdx || 0] || null,
          },
        });
        m.ai_explanation = res.explanation || "";
        renderMarksTab();
      } catch (err) {
        showToast(err.message);
      } finally {
        expBtn.disabled = false;
        expBtn.textContent = "AI 精讲";
      }
      return;
    }
    const delId = e.target.closest("[data-del-mark]")?.dataset.delMark;
    if (delId) removeMarkById(delId);
  });

  function setCwProgress(text, isError = false) {
    const box = document.getElementById("cwUploadProgress");
    const txt = document.getElementById("cwUploadProgressText");
    if (!box || !txt) return;
    if (!text) {
      box.classList.add("hidden");
      box.classList.remove("error");
      return;
    }
    txt.textContent = text;
    box.classList.toggle("error", isError);
    box.classList.remove("hidden");
  }

  // P2 课件上传与直接拍照（支持 PDF 浏览器端逐页渲染 + 手机/iPad 大图压缩 + 实时进度反馈）
  document.getElementById("inputDocFile").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    if (state.auth.enforceAuth && !state.auth.user) {
      showToast("请先登录再上传课件");
      navigateTo("profile", { origin: "courseware" });
      return;
    }
    try {
      const det = await uploadDocumentFileSmart(file, (msg) => setCwProgress(msg));
      setCwProgress("");
      state.reader = {
        docId: det.document.doc_id,
        doc: det.document,
        pages: det.pages || [],
        pageIdx: 0,
        showOriginal: true,
        mindmap: null,
        mindmapLoading: false,
        mindmapLoadingText: "",
        batchRunning: false,
        batchAbort: false,
        batchDone: 0,
        batchTotal: 0,
        batchText: "",
      };
      navigateTo("reader", { origin: "courseware", readerTab: "pages" });
    } catch (err) {
      setCwProgress(`解析失败：${err.message}`, true);
      showToast(err.message);
    }
  });

  const onCoursewarePhotoFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file) return;
    if (state.auth.enforceAuth && !state.auth.user) {
      showToast("请先登录后使用拍照语义重排");
      navigateTo("profile", { origin: "courseware" });
      return;
    }
    try {
      setCwProgress("1/3 正在读取并自动裁切拉正 PPT 区域…");
      const rawUrl = await compressImageFileToDataUrl(file, { maxSide: 1600, quality: 0.84 });
      const imgUrl = await cropSlideDataUrl(rawUrl);
      setCwProgress("2/3 正在识别英文公式并语义重排（2 点）…");
      const res = await apiFetch("/api/photos/translate", {
        json: { image_data_url: imgUrl, title: file.name || "拍板书笔记" },
      });
      setCwProgress("3/3 重排完成，正在打开阅读器…");
      refreshAuthMe();
      if (res.doc_id) await openDocInReader(res.doc_id, { origin: "courseware" });
      setCwProgress("");
    } catch (err) {
      setCwProgress(`拍照翻译失败：${err.message}`, true);
      showToast(err.message);
    }
  };
  document.getElementById("inputPhotoDirect").addEventListener("change", onCoursewarePhotoFile);
  document.getElementById("inputPhotoCamera").addEventListener("change", onCoursewarePhotoFile);

  // P3 阅读器控件（底部翻页 + 左右滑切页 + 逐页进度翻译 + 导图缓冲）
  function stepReaderPage(delta) {
    const rd = state.reader;
    const nextIdx = rd.pageIdx + delta;
    if (nextIdx < 0 || nextIdx >= rd.pages.length) return;
    rd.pageIdx = nextIdx;
    renderReader();
    const grid = document.getElementById("readerSplitGrid");
    if (grid) grid.scrollTop = 0;
  }

  document.getElementById("btnReaderBack").addEventListener("click", () => {
    state.reader.batchAbort = true;
    handleBackNavigation();
  });
  document.getElementById("btnReaderToggleOrig").addEventListener("click", () => {
    state.reader.showOriginal = !state.reader.showOriginal;
    renderReader();
  });
  document.getElementById("btnReaderLang").addEventListener("click", () => {
    state.readerBilingual = !state.readerBilingual;
    renderReader();
  });
  document.getElementById("btnReaderExport").addEventListener("click", () => {
    openExportModal({ kind: "doc", id: state.reader.docId, title: state.reader.doc?.title || "课件精译笔记" });
  });
  document.querySelectorAll("[data-readertab]").forEach((b) => {
    b.addEventListener("click", () => {
      state.route.readerTab = b.dataset.readertab;
      renderReader();
    });
  });
  document.getElementById("btnReaderPrev").addEventListener("click", () => stepReaderPage(-1));
  document.getElementById("btnReaderNext").addEventListener("click", () => stepReaderPage(1));

  // PPT 内容区左右滑屏翻页（避开公式代码横向滚动区与表格横向滚动区）
  const splitGridEl = document.getElementById("readerSplitGrid");
  let swipeStartX = 0;
  let swipeStartY = 0;
  let swipeIgnore = false;
  splitGridEl.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 1) return;
    swipeIgnore = Boolean(e.target.closest(".formula-code, .reflow-table-wrap"));
    swipeStartX = e.touches[0].clientX;
    swipeStartY = e.touches[0].clientY;
  }, { passive: true });
  splitGridEl.addEventListener("touchend", (e) => {
    if (swipeIgnore || !e.changedTouches.length) return;
    const dx = e.changedTouches[0].clientX - swipeStartX;
    const dy = e.changedTouches[0].clientY - swipeStartY;
    if (Math.abs(dx) >= 48 && Math.abs(dx) > Math.abs(dy) * 1.4) {
      stepReaderPage(dx < 0 ? 1 : -1);
    }
  }, { passive: true });

  document.getElementById("btnTranslatePage").addEventListener("click", async () => {
    const rd = state.reader;
    const page = rd.pages[rd.pageIdx];
    if (!page || !rd.docId) return;
    const btn = document.getElementById("btnTranslatePage");
    btn.disabled = true;
    btn.textContent = "翻译中…";
    try {
      const res = await apiFetch(`/api/docs/${encodeURIComponent(rd.docId)}/pages/${page.page_num}/translate`, { json: {} });
      if (res.page) rd.pages[rd.pageIdx] = res.page;
      refreshAuthMe();
      renderReader();
    } catch (err) {
      showToast(err.message);
      btn.disabled = false;
      btn.textContent = "翻译本页 (1 点)";
    }
  });

  // 逐页顺序翻译未译页 + 实时进度条（支持随时点击「停止翻译」中断）
  document.getElementById("btnTranslateBatch").addEventListener("click", async () => {
    const rd = state.reader;
    if (!rd.docId) return;
    if (rd.batchRunning) {
      rd.batchAbort = true;
      rd.batchText = "正在完成当前页后停止…";
      renderReader();
      return;
    }
    const queue = rd.pages
      .map((p, idx) => ({ p, idx }))
      .filter((x) => x.p.status !== "READY")
      .slice(0, 40);
    if (!queue.length) {
      showToast("全部页面已精译完成");
      return;
    }
    openActionModal({
      title: "逐页翻译未译页面",
      bodyHtml: `将逐页精译 <strong>${queue.length}</strong> 页（1 点/页，已译页自动跳过）。译完一页立即可看，过程中可随时点击「停止翻译」。`,
      buttons: [
        { text: "取消", cls: "btn-ghost" },
        {
          text: "开始逐页翻译",
          cls: "btn-primary",
          onClick: async () => {
            const targetDocId = rd.docId;
            rd.batchRunning = true;
            rd.batchAbort = false;
            rd.batchDone = 0;
            rd.batchTotal = queue.length;
            let failedCount = 0;
            for (let i = 0; i < queue.length; i += 1) {
              if (rd.batchAbort || state.reader.docId !== targetDocId) break;
              const { p, idx } = queue[i];
              rd.batchText = `正在逐页精译 · 第 ${i + 1} / ${queue.length} 页（P${p.page_num}）…`;
              renderReader();
              try {
                const res = await apiFetch(
                  `/api/docs/${encodeURIComponent(targetDocId)}/pages/${p.page_num}/translate`,
                  { json: {} }
                );
                if (res.page && state.reader.docId === targetDocId) {
                  state.reader.pages[idx] = res.page;
                }
                rd.batchDone = i + 1;
                refreshAuthMe();
              } catch (err) {
                failedCount += 1;
                showToast(`第 P${p.page_num} 页精译失败：${err.message}`);
                if (/点数不足|INSUFFICIENT/i.test(err.message || "")) break;
              }
              renderReader();
            }
            const aborted = rd.batchAbort;
            rd.batchRunning = false;
            rd.batchAbort = false;
            rd.batchText = aborted
              ? `已停止 · 完成 ${rd.batchDone} / ${rd.batchTotal} 页`
              : (failedCount
                ? `逐页精译结束 · 成功 ${rd.batchDone} 页，失败 ${failedCount} 页`
                : `全部 ${rd.batchDone} 页精译完成`);
            renderReader();
            setTimeout(() => {
              if (!state.reader.batchRunning && state.reader.docId === targetDocId) {
                state.reader.batchText = "";
                renderReader();
              }
            }, 4000);
          },
        },
      ],
    });
  });

  document.getElementById("btnGenMindmap").addEventListener("click", async () => {
    if (!state.reader.docId) return;
    const btn = document.getElementById("btnGenMindmap");
    btn.disabled = true;
    btn.textContent = "生成中…";
    state.reader.mindmapLoading = true;
    state.reader.mindmapLoadingText = "1/2 正在通读各页标题与核心知识点…";
    renderMindmapView();
    const stepTimer = setTimeout(() => {
      if (state.reader.mindmapLoading) {
        state.reader.mindmapLoadingText = "2/2 正在构建层级知识大纲与页码跳转锚点…";
        renderMindmapView();
      }
    }, 3200);
    try {
      const res = await apiFetch(`/api/docs/${encodeURIComponent(state.reader.docId)}/mindmap`, { json: {} });
      state.reader.mindmap = res.mindmap;
    } catch (err) {
      showToast(`生成导图失败：${err.message}`);
    } finally {
      clearTimeout(stepTimer);
      state.reader.mindmapLoading = false;
      state.reader.mindmapLoadingText = "";
      renderMindmapView();
      btn.disabled = false;
      btn.textContent = "刷新导图";
    }
  });
  document.getElementById("mindmapContainer").addEventListener("click", (e) => {
    const pBtn = e.target.closest("[data-mm-page]");
    if (!pBtn) return;
    const pnum = Math.max(1, Number(pBtn.dataset.mmPage || 1));
    const idx = state.reader.pages.findIndex((p) => Number(p.page_num) === pnum);
    state.reader.pageIdx = idx >= 0 ? idx : 0;
    state.route.readerTab = "pages";
    renderReader();
  });

  // P4 历史记录与批量管理
  document.querySelectorAll("[data-histtab]").forEach((b) => {
    b.addEventListener("click", () => {
      state.route.histTab = b.dataset.histtab;
      state.history.manageMode = false;
      state.history.selectedIds.clear();
      renderHistoryList();
    });
  });
  document.getElementById("btnHistManage").addEventListener("click", () => {
    state.history.manageMode = !state.history.manageMode;
    state.history.selectedIds.clear();
    renderHistoryList();
  });
  document.getElementById("btnHistSelectAll").addEventListener("click", () => {
    const isSess = state.route.histTab === "sessions";
    const rows = isSess ? state.history.sessions : state.history.docs;
    const allIds = rows.map((r) => (isSess ? r.session_id : r.doc_id));
    if (state.history.selectedIds.size === allIds.length) {
      state.history.selectedIds.clear();
    } else {
      state.history.selectedIds = new Set(allIds);
    }
    renderHistoryList();
  });
  document.getElementById("btnHistBatchDelete").addEventListener("click", () => {
    const ids = Array.from(state.history.selectedIds);
    if (!ids.length) {
      showToast("请先勾选要删除的记录");
      return;
    }
    const isSess = state.route.histTab === "sessions";
    openActionModal({
      title: `确认删除已选 ${ids.length} 项？`,
      bodyHtml: "删除后将无法恢复笔记文本与标记（若包含正在录制的课堂将自动跳过保护）。已消耗点数不自动退回。",
      buttons: [
        { text: "取消", cls: "btn-ghost" },
        {
          text: "确认删除",
          cls: "btn-danger",
          onClick: async () => {
            try {
              const endpoint = isSess ? "/api/sessions/batch-delete" : "/api/docs/batch-delete";
              const payload = isSess ? { session_ids: ids } : { doc_ids: ids };
              const res = await apiFetch(endpoint, { json: payload });
              const conflicts = (res.results || []).filter((x) => x.status === "conflict_active");
              if (conflicts.length) {
                showToast(`已跳过 ${conflicts.length} 条正在录制的活动课堂`);
              } else {
                showToast("批量删除完成");
              }
              state.history.manageMode = false;
              state.history.selectedIds.clear();
              await refreshHistory();
            } catch (err) {
              showToast(err.message);
            }
          },
        },
      ],
    });
  });

  document.getElementById("historyList").addEventListener("click", (e) => {
    const moreBtn = e.target.closest("[data-hist-more]");
    const isSess = state.route.histTab === "sessions";
    if (moreBtn) {
      e.stopPropagation();
      const id = moreBtn.dataset.histMore;
      openActionModal({
        title: "管理该记录",
        buttons: [
          {
            text: "重命名",
            cls: "btn-secondary",
            closeFirst: false,
            onClick: () => {
              openActionModal({
                title: "重命名",
                withInput: true,
                inputPlaceholder: "输入新标题",
                buttons: [
                  { text: "取消", cls: "btn-ghost" },
                  {
                    text: "保存",
                    cls: "btn-primary",
                    onClick: async (val) => {
                      if (!val.trim()) return;
                      await apiFetch(isSess ? `/api/sessions/${id}` : `/api/docs/${id}`, { method: "PATCH", json: { title: val.trim() } });
                      refreshHistory();
                    },
                  },
                ],
              });
            },
          },
          {
            text: "删除记录",
            cls: "btn-danger",
            onClick: async () => {
              try {
                await apiFetch(isSess ? `/api/sessions/${id}` : `/api/docs/${id}`, { method: "DELETE" });
                refreshHistory();
              } catch (err) {
                showToast(err.message);
              }
            },
          },
        ],
      });
      return;
    }
    const card = e.target.closest("[data-hist-id]");
    if (!card) return;
    const id = card.dataset.histId;
    if (state.history.manageMode) {
      if (state.history.selectedIds.has(id)) state.history.selectedIds.delete(id);
      else state.history.selectedIds.add(id);
      renderHistoryList();
      return;
    }
    if (isSess) openSessionInClassroom(id, { origin: "history", clsTab: "p1" });
    else openDocInReader(id, { origin: "history" });
  });

  // P5 登录、早鸟充值、兑换码与 Demo 开关
  document.getElementById("btnSendOtp").addEventListener("click", async () => {
    const email = document.getElementById("inputLoginEmail").value.trim();
    if (!email) {
      showToast("请先输入邮箱地址");
      return;
    }
    const btn = document.getElementById("btnSendOtp");
    btn.disabled = true;
    try {
      const res = await apiFetch("/api/auth/send-otp", { json: { email } });
      showToast(res.message || "验证码已发送");
      const hint = document.getElementById("devOtpHint");
      if (res.dev_otp_hint) {
        hint.classList.remove("hidden");
        hint.textContent = `内测免 SMTP 体验验证码：${res.dev_otp_hint}（已自动填入）`;
        document.getElementById("inputLoginOtp").value = res.dev_otp_hint;
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      btn.disabled = false;
    }
  });

  document.getElementById("btnVerifyOtp").addEventListener("click", async () => {
    const email = document.getElementById("inputLoginEmail").value.trim();
    const code = document.getElementById("inputLoginOtp").value.trim();
    try {
      const res = await apiFetch("/api/auth/verify-otp", { json: { email, code } });
      state.auth.token = res.token;
      localStorage.setItem(STORAGE_KEYS.AUTH_TOKEN, res.token);
      await refreshAuthMe();
      renderProfile();
      showToast(res.is_new_user && res.bonus_points > 0 ? `登录成功！已赠送 ${res.bonus_points} 点新人礼包` : "欢迎回来");
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btnLogout").addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    state.auth.token = "";
    state.auth.user = null;
    localStorage.removeItem(STORAGE_KEYS.AUTH_TOKEN);
    renderHomeWalletPill();
    renderProfile();
    showToast("已退出登录");
  });

  document.getElementById("skuGrid").addEventListener("click", async (e) => {
    const card = e.target.closest("[data-buy-sku]");
    if (!card) return;
    if (!state.auth.user) {
      showToast("请先使用上方邮箱登录后创建充值订单");
      return;
    }
    try {
      const ord = await apiFetch("/api/billing/checkout", { json: { sku_id: card.dataset.buySku } });
      refreshLedgerAndOrders();
      openActionModal({
        title: "已创建早鸟 5 折充值订单",
        bodyHtml: `
          <div>订单号：<code>${escapeHtml(ord.order_id)}</code></div>
          <div style="margin-top:6px;">应付金额：<strong>¥${escapeHtml(ord.amount_cny)}</strong>（到账 <strong>${ord.points} 点</strong>）</div>
          <div style="margin-top:8px;font-size:12px;">${escapeHtml(ord.remark_hint || "")}</div>
          <div style="margin-top:6px;font-size:12px;color:var(--sub);">爱发电无自动续费；点数永不过期，不够用随时可再买一次自动叠加。</div>
        `,
        buttons: [
          ...(ord.pay_url ? [{ text: "前往爱发电付款", cls: "btn-primary", onClick: () => window.open(ord.pay_url, "_blank") }] : []),
          {
            text: "我已支付，刷新到账",
            cls: "btn-secondary",
            onClick: async () => {
              const sy = await apiFetch(`/api/billing/orders/${encodeURIComponent(ord.order_id)}/sync`, { method: "POST" });
              showToast(sy.paid ? "点数已自动到账！" : (sy.message || "暂未查询到付款，请稍后再试"));
              await refreshAuthMe();
            },
          },
        ],
      });
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("pendingOrderBox").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-sync-order]");
    if (!btn) return;
    try {
      const sy = await apiFetch(`/api/billing/orders/${encodeURIComponent(btn.dataset.syncOrder)}/sync`, { method: "POST" });
      showToast(sy.paid ? "已到账！" : (sy.message || "暂未到账，请稍后刷新"));
      await refreshAuthMe();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btnRedeem").addEventListener("click", async () => {
    const code = document.getElementById("inputRedeemCode").value.trim();
    if (!code) {
      showToast("请输入兑换码");
      return;
    }
    try {
      const res = await apiFetch("/api/billing/redeem", { json: { code } });
      document.getElementById("inputRedeemCode").value = "";
      showToast(`兑换成功！+${res.points_added} 点，当前余额 ${res.balance_points} 点`);
      await refreshAuthMe();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById("btnRefreshLedger").addEventListener("click", refreshLedgerAndOrders);

  document.getElementById("chkDemoMode").addEventListener("change", (e) => {
    if (state.liveRun.active) {
      e.target.checked = state.demoMode;
      showToast("活动录音进行中不可切换演示模式");
      return;
    }
    state.demoMode = e.target.checked;
    localStorage.setItem(STORAGE_KEYS.DEMO_MODE, state.demoMode ? "1" : "0");
    renderProfile();
  });

  document.getElementById("demoCoursePicker").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-democourse]");
    if (!btn) return;
    state.demoCourse = btn.dataset.democourse;
    localStorage.setItem(STORAGE_KEYS.DEMO_COURSE, state.demoCourse);
    renderProfile();
  });

  // 词典浮层与通用弹层关闭
  document.getElementById("btnCloseWordModal").addEventListener("click", closeWordModal);
  document.getElementById("wordModal").addEventListener("click", (e) => {
    if (e.target.id === "wordModal" || e.target.id === "wordMask") closeWordModal();
  });
  document.getElementById("btnCloseActionModal").addEventListener("click", closeActionModal);
  document.getElementById("actionModal").addEventListener("click", (e) => {
    if (e.target.id === "actionModal" || e.target.id === "actionMask") closeActionModal();
  });

  document.getElementById("btnWordAiExplain").addEventListener("click", async () => {
    if (!state.activeWordCtx) return;
    const btn = document.getElementById("btnWordAiExplain");
    const box = document.getElementById("wmAiBox");
    btn.disabled = true;
    btn.textContent = "AI 解析中…";
    try {
      const res = await apiFetch("/api/lookup", {
        json: {
          word: state.activeWordCtx.word,
          sentence_en: state.activeWordCtx.sentence_en,
          sentence_zh: state.activeWordCtx.sentence_zh,
          slide_card: state.activeWordCtx.slide_card,
          fast_only: false,
        },
      });
      box.classList.remove("hidden");
      box.textContent = res.ai_explanation || res.context_note || res.zh_meaning || "暂无额外解析";
      // 精讲结果已展示后自动隐藏按钮，避免视觉冗余
      btn.classList.add("hidden");
    } catch (err) {
      box.classList.remove("hidden");
      box.textContent = err.message;
      btn.disabled = false;
      btn.textContent = "AI 语境精讲";
    }
  });

  // 桌面快捷键：Esc 关浮层/返回；←/→ 翻页（焦点不在输入框时）
  document.addEventListener("keydown", (e) => {
    const activeTag = document.activeElement?.tagName;
    const editing = activeTag === "INPUT" || activeTag === "TEXTAREA";
    if (e.key === "Escape") {
      handleBackNavigation();
      return;
    }
    if (editing) return;
    if (e.key === "ArrowLeft") {
      if (state.route.page === "reader") document.getElementById("btnReaderPrev").click();
      else if (state.route.page === "classroom") document.getElementById("btnSlidePrev").click();
    } else if (e.key === "ArrowRight") {
      if (state.route.page === "reader") document.getElementById("btnReaderNext").click();
      else if (state.route.page === "classroom") document.getElementById("btnSlideNext").click();
    }
  });

  // 切回页面仅刷新可见态常亮锁与网络状态，绝不自动重启已暂停的麦克风！
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible" && state.liveRun.active && state.liveRun.captureState === "recording") {
      requestWakeLockSafe();
    }
  });
}

// ==================== 启动入口 ====================

async function boot() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }
  bindEvents();
  await loadInitialBootstrap();
  // 检查是否有中断未存草稿可供恢复提醒
  const draft = await loadActiveDraft().catch(() => null);
  if (draft && draft.sessionId && !state.liveRun.active) {
    showToast(`发现上次未完结课堂草稿「${draft.title || "笔记"}」，可在历史记录打开查看`);
  }
}

boot();
