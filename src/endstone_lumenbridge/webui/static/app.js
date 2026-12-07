"use strict";

let TOKEN = localStorage.getItem("lumen_token") || "";
let configMode = "form"; // form | json
let configData = null;
let configLabels = {};
let logSource = null;
let logGeneration = 0;
let configGeneration = 0;
let currentPage = "";
let editingPlugin = "";
let editingPluginConfig = "";
let editingPluginSchema = null;
let editingPluginPendingFiles = {}; // key → File 对象（选了但尚未上传，点保存才提交，点取消丢弃）
let pluginConfigNames = new Set();
let rulesMode = "gui"; // gui | json
let rulesData = [];
let editingRuleIndex = -1;
let bgConfigured = null;
let configLabelsLoading = false;
let configEditorBound = false;
let configDirty = false;        // 配置页有未保存编辑（外部变更时不自动覆盖，仅提示）
let configExternalTimer = null; // 外部手改 config.json 检测轮询句柄
let configExternalNotified = ""; // 已提示过的外部变更签名（避免重复弹 toast）

let metricsTimer = null;
let metricsGeneration = 0;
const GAUGE_CIRC = 2 * Math.PI * 52; // 环形仪表盘周长（r=52）

let pipTaskState = null;       // { taskId, done, success, subpluginName, status, msg, doneHandled, reloadShown }
let pipPollTimer = null;
let reloadPromptState = null;  // { subpluginName, isConfig }
let subpluginDepsCache = {};   // 子插件名 -> 缺失依赖列表
let subpluginErrorCache = {}; // 子插件名 -> 错误信息全文
let subpluginMarketCache = {}; // 子插件名 -> { market, version, hasError, hasMissing }，更新流程复用
let editingDepsPlugin = "";
let subpluginsGeneration = 0;  // 并发刷新守卫：晚到的旧响应不再覆盖新数据
let marketplaceGeneration = 0; // 同上（市场列表搜索/排序快速切换）
let configNavObserver = null;
let spMoreMenuState = null;    // { name, btn } 当前打开的 ⋯ 菜单
let marketUpdateState = null;  // { name, marketId, detail, currentVersion, selectedVersion } 市场更新流程状态
const CONFIG_RELOAD_PREFIXES = ["connection.", "pip.", "commands."];
// language 不在此列：WebUI 保存后由后端热生效，无需提示重载
const CONFIG_RELOAD_EXACT = ["webui.enable", "webui.host", "webui.port"];

let I18N = {};
let CURRENT_LANG = localStorage.getItem("lumen_lang") || "auto";  // "auto" 或具体语言
let i18nReady = false;

async function loadI18n(lang) {
  let targetLang = lang;
  if (lang === "auto" || !lang) {
    try {
      const res = await api("GET", "/api/i18n/current");
      targetLang = (res.data && res.data.language) || "zh_CN";
    } catch (e) {
      targetLang = "zh_CN";
    }
  }
  try {
    const res = await api("GET", "/api/i18n/" + targetLang);
    I18N = res.data || {};
    CURRENT_LANG = targetLang;
    localStorage.setItem("lumen_lang", lang || "auto");
    document.documentElement.lang = targetLang.replace("_", "-");
    mergeConfigLabelsFromI18n();
    i18nReady = true;
    applyI18n();
    updateLangButtons();
    if (currentPage === "config" && configData) renderConfigForm();
  } catch (e) {
    console.error("i18n load failed:", e);
  }
}

function t(key, params) {
  if (!I18N || !key) return key;
  const parts = key.split(".");
  let val = I18N;
  for (const p of parts) {
    if (val && typeof val === "object" && p in val) {
      val = val[p];
    } else {
      return key;
    }
  }
  if (typeof val !== "string") return key;
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      const kEsc = k.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      val = val.replace(new RegExp("\\{" + kEsc + "(?::[^}]*)?\\}", "g"), () => String(v));
    }
  }
  return val;
}

function applyI18n() {
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    const text = t(key);
    if (text && text !== key) el.textContent = text;
  });
  document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
    const key = el.getAttribute("data-i18n-placeholder");
    const text = t(key);
    if (text && text !== key) el.placeholder = text;
  });
  document.querySelectorAll("[data-i18n-value]").forEach((el) => {
    const key = el.getAttribute("data-i18n-value");
    const text = t(key);
    if (text && text !== key) el.value = text;
  });
  document.querySelectorAll("[data-i18n-title]").forEach((el) => {
    const key = el.getAttribute("data-i18n-title");
    const text = t(key);
    if (text && text !== key) el.title = text;
  });
}

function updateLangButtons() {
  const stored = localStorage.getItem("lumen_lang") || "auto";
  document.querySelectorAll(".lang-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.lang === stored);
  });
}

function mergeConfigLabelsFromI18n() {
  const labels = I18N && I18N.config_labels;
  if (!labels || typeof labels !== "object") return;

  // 配置 schema 包含 commands.status.allow_player 等三层以上路径。旧实现
  // 只合并两层，导致页面末尾的命令权限字段在切换语言后退回英文键名。
  const mergeNode = (node, path) => {
    if (!node || typeof node !== "object" || !path) return;
    const current = configLabels[path] || {};
    if (typeof node.section === "string") current._ = node.section;
    if (typeof node.label === "string") {
      current.label = node.label;
      current.desc = typeof node.desc === "string" ? node.desc : "";
    }
    if (Object.keys(current).length) configLabels[path] = current;

    for (const [key, value] of Object.entries(node)) {
      if (key === "section" || key === "label" || key === "desc") continue;
      if (value && typeof value === "object") {
        mergeNode(value, path + "." + key);
      }
    }
  };

  for (const [key, value] of Object.entries(labels)) mergeNode(value, key);
}

document.addEventListener("click", async (e) => {
  const btn = e.target.closest(".lang-btn");
  if (!btn) return;
  const lang = btn.dataset.lang;
  await loadI18n(lang);
  // 持久化到 config.json 并让插件后端语言热生效；未登录（登录页）时仅切界面
  if (TOKEN) {
    try {
      await api("POST", "/api/config", { language: lang });
    } catch (err) {
      toast(err.message || t("config.save_failed", { error: "" }), true);
    }
  }
});

function customConfirm(message, title) {
  return new Promise((resolve) => {
    const modal = document.getElementById("confirm-modal");
    const msgEl = document.getElementById("confirm-modal-message");
    const titleEl = document.getElementById("confirm-modal-title");
    const okBtn = document.getElementById("confirm-modal-ok");
    const cancelBtn = document.getElementById("confirm-modal-cancel");
    if (!modal || !okBtn || !cancelBtn) {
      // DOM 未就绪时返回 false，绝不降级到浏览器原生 confirm()
      resolve(false);
      return;
    }
    msgEl.textContent = message;
    titleEl.textContent = title || t("modal.confirm_title");
    modal.classList.add("show");

    const cleanup = () => {
      modal.classList.remove("show");
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      modal.removeEventListener("click", onMask);
    };
    const onOk = () => { cleanup(); resolve(true); };
    const onCancel = () => { cleanup(); resolve(false); };
    const onMask = (e) => { if (e.target === modal) { cleanup(); resolve(false); } };

    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    modal.addEventListener("click", onMask);
  });
}

/** 自定义信息弹窗（单“确定”按钮，不使用浏览器原生 alert） */
function customAlert(message, title) {
  return new Promise((resolve) => {
    const modal = document.getElementById("alert-modal");
    const msgEl = document.getElementById("alert-modal-message");
    const titleEl = document.getElementById("alert-modal-title");
    const okBtn = document.getElementById("alert-modal-ok");
    if (!modal || !okBtn || !msgEl || !titleEl) {
      // DOM 未就绪时直接放行，绝不降级到浏览器原生 alert()
      resolve();
      return;
    }
    msgEl.textContent = message;
    titleEl.textContent = title || t("modal.alert_title");
    modal.classList.add("show");

    const cleanup = () => {
      modal.classList.remove("show");
      okBtn.removeEventListener("click", onOk);
      modal.removeEventListener("click", onMask);
    };
    const onOk = () => { cleanup(); resolve(); };
    const onMask = (e) => { if (e.target === modal) { cleanup(); resolve(); } };

    okBtn.addEventListener("click", onOk);
    modal.addEventListener("click", onMask);
  });
}

function toast(msg, isErr) {
  const el = document.getElementById("toast");
  document.getElementById("toast-text").textContent = msg;
  el.className = isErr ? "err show" : "show";
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove("show"), 4000);
}

function dismissToast() {
  const el = document.getElementById("toast");
  el.classList.remove("show");
  clearTimeout(el._t);
}

function maskClick(ev, id) {
  if (ev.target === ev.currentTarget) closeModal(id);
}

async function api(method, path, body) {
  const opts = {
    method,
    headers: {
      "Content-Type": "application/json",
      Authorization: "Bearer " + TOKEN,
      // 节点作用域声明（v1.3 NodeScope）：成员代理面板下带 member:<名字>，
      // 后端据此对 gateway-global 写路由回 403（绝不静默写主服）。
      // 成员名必须百分号编码：HTTP 头只允许 ISO-8859-1，中文服名直接进头
      // 会让 fetch 直接抛 "String contains non ISO-8859-1 code point"，
      // 表现为成员面板「配置加载失败」且整页请求全挂。
      "X-Lumen-Panel": (typeof clusterPanelMember === "function" && clusterPanelMember())
        ? "member:" + encodeURIComponent(clusterPanelMember()) : "local",
    },
  };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    logout(true);
    const err = new Error(data.msg || t("errors.login_expired"));
    err.status = 401;
    throw err;
  }
  if (data.code && data.code !== 200) {
    const err = new Error(data.msg || t("errors.request_failed"));
    err.status = res.status;
    throw err;
  }
  return data;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function cssEscape(s) {
  return window.CSS && CSS.escape ? CSS.escape(String(s ?? "")) : String(s ?? "").replace(/[^a-zA-Z0-9_-]/g, "");
}

document.addEventListener("click", (e) => {
  if (!e.target.closest(".custom-select")) closeAllCustomSelects();
});

function toggleCustomSelect(btn) {
  const list = btn.nextElementSibling;
  const isOpen = list && list.classList.contains("show");
  closeAllCustomSelects();
  if (!isOpen && list) {
    list.classList.add("show");
    btn.classList.add("open");
  }
}

function closeAllCustomSelects() {
  document.querySelectorAll(".custom-select-list.show").forEach((l) => l.classList.remove("show"));
  document.querySelectorAll(".custom-select-btn.open").forEach((b) => b.classList.remove("open"));
}

function selectMarketplaceSort(el, value) {
  const wrap = el.closest(".custom-select");
  if (!wrap) return;
  wrap.querySelectorAll(".custom-select-option").forEach((o) => o.classList.remove("selected"));
  el.classList.add("selected");
  const label = wrap.querySelector(".cs-label");
  if (label) label.textContent = el.textContent;
  closeAllCustomSelects();
  wrap.dataset.value = value;
  loadMarketplace();
}

function fmtUptime(sec) {
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600),
        m = Math.floor((sec % 3600) / 60);
  return (d ? d + " " : "") + h + ":" + String(m).padStart(2, "0");
}

function fmtSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + " KB";
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + " MB";
  return (bytes / 1073741824).toFixed(2) + " GB";
}

function closeModal(id) {
  // 关闭子插件配置弹窗时丢弃暂存文件（取消 = 不上传）并释放预览 blob
  if (id === "plugin-config-modal") {
    editingPluginPendingFiles = {};
    document.querySelectorAll("#plugin-config-modal img[data-blob-src]").forEach((img) => {
      try { URL.revokeObjectURL(img.dataset.blobSrc); } catch (e) {}
      delete img.dataset.blobSrc;
    });
  }
  // 关闭文件弹窗时解除编辑器 live 标记，恢复外层玻璃模糊
  if (id === "files-modal") setEditorLive("file-editor-host", false);
  const el = document.getElementById(id);
  if (el) el.classList.remove("show");
}

/** 复制文本到剪贴板，返回 Promise<boolean> 表示是否成功（旧调用方可忽略返回值） */
function copyToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).then(
      () => true,
      () => fallbackCopy(text)
    );
  }
  return Promise.resolve(fallbackCopy(text));
}

function fallbackCopy(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  document.body.removeChild(ta);
  return ok;
}

function closeLogStream() {
  logGeneration += 1;
  if (logSource) {
    logSource.onmessage = null;
    logSource.onerror = null;
    logSource.close();
    logSource = null;
  }
}


async function login() {
  const pwd = document.getElementById("login-password").value;
  const errEl = document.getElementById("login-err");
  errEl.textContent = "";
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: pwd }),
    });
    const data = await res.json();
    if (data.code !== 200) throw new Error(data.msg || t("login.failed"));
    TOKEN = data.data.token;
    localStorage.setItem("lumen_token", TOKEN);
    await loadI18n(localStorage.getItem("lumen_lang") || "auto");
    showApp();
    if (localStorage.getItem("lumen_pending_reload")) {
      localStorage.removeItem("lumen_pending_reload");
      showReloadPrompt("reload_prompt.message_config", "");
    }
  } catch (e) {
    errEl.textContent = e.message;
  }
}

function logout(silent) {
  TOKEN = "";
  localStorage.removeItem("lumen_token");
  closeLogStream();
  stopMetricsPolling();
  if (typeof stopClusterPolling === "function") stopClusterPolling();  // 集群状态轮询（Phase 4b）
  if (pipPollTimer) { clearInterval(pipPollTimer); pipPollTimer = null; }
  pipTaskState = null;
  if (typeof configNavObserver !== "undefined" && configNavObserver) { configNavObserver.disconnect(); configNavObserver = null; }
  if (marketTaskTimer) { clearInterval(marketTaskTimer); marketTaskTimer = null; }
  if (frameworkUpdateTimer) { clearInterval(frameworkUpdateTimer); frameworkUpdateTimer = null; }
  closeTaskLogModal();
  if (dashboardRefreshTimer) { clearInterval(dashboardRefreshTimer); dashboardRefreshTimer = null; }
  if (typeof stopQrBindPoll === "function") stopQrBindPoll();
  document.getElementById("app-view").style.display = "none";
  document.getElementById("login-view").style.display = "flex";
  if (!silent) toast(t("login.logged_out"));
}

function showApp() {
  document.getElementById("login-view").style.display = "none";
  document.getElementById("app-view").style.display = "block";
  startDashboardRefresh();
  if (typeof startClusterPolling === "function") startClusterPolling();  // 集群状态轮询（Phase 4b；standalone 亦无害）
  // B2 选服门：gateway + 在线成员 → 先选服再进面板；其余角色直接进（cluster_select.js 缺省时亦直接进）
  if (typeof clusterSelectGate === "function") clusterSelectGate(() => nav("dashboard"));
  else nav("dashboard");
  loadCustomPages();
  loadBackground();
}


async function loadBackground() {
  try {
    const res = await fetch("/api/public/background");
    const data = await res.json();
    if (data.code === 200) {
      bgConfigured = data.data;
      applyBackground(bgConfigured);
      return;
    }
  } catch (e) {}

  if (TOKEN) {
    try {
      const { data } = await api("GET", "/api/config");
      const bg = (data && data.background) || {};
      bgConfigured = bg;
      applyBackground(bg);
    } catch (e) {
      bgConfigured = null;
      applyBackground(null);
    }
  }
}

function applyBackground(bg) {
  const layer = document.getElementById("bg-layer");
  const body = document.body;
  if (!layer) return;
  if (!bg || !bg.enable || !bg.api_url) {
    layer.classList.remove("show");
    body.classList.remove("has-bg");
    layer.style.backgroundImage = "";
    return;
  }
  const blur = parseInt(bg.blur_strength, 10);
  if (!isNaN(blur)) {
    document.documentElement.style.setProperty("--bg-blur", blur + "px");
  } else {
    document.documentElement.style.setProperty("--bg-blur", "18px");
  }
  // 加 cache_seconds 避免浏览器无限缓存导致切换不及时
  const sep = bg.api_url.includes("?") ? "&" : "?";
  const url = bg.api_url + sep + "_t=" + Math.floor(Date.now() / ((bg.cache_seconds || 600) * 1000));
  const probe = new Image();
  probe.onload = () => {
    layer.style.backgroundImage = `url("${url}")`;
    layer.classList.add("show");
    body.classList.add("has-bg");
  };
  probe.onerror = () => {
    if (bg.fallback_to_default !== false) {
      layer.classList.remove("show");
      body.classList.remove("has-bg");
      layer.style.backgroundImage = "";
    }
  };
  probe.src = url;
}


/* 移动端可滚动 tab 条：激活 tab 平滑滚动居中（scrollIntoView 居中变体，
   参考 Android TabLayout scrollable / Chrome 标签条交互）*/
function centerActiveTab(page) {
  const bar = document.getElementById("tabbar");
  const scroller = document.getElementById("tabbar-scroll");
  // 桌面端 tabbar 隐藏（display:none）时无需滚动；不能用 offsetParent
  // 判断——position:fixed 元素的 offsetParent 恒为 null
  if (!bar || !scroller || getComputedStyle(bar).display === "none") return;
  const el = scroller.querySelector(`.tab-item[data-page="${cssEscape(page)}"]`);
  if (!el) return;
  const target = el.offsetLeft - (scroller.clientWidth - el.offsetWidth) / 2;
  scroller.scrollTo({ left: Math.max(0, target), behavior: "smooth" });
}

/* 两侧渐隐提示：仅该侧还有未滚入视野的 tab 时亮起 */
function syncTabbarEdges() {
  const bar = document.getElementById("tabbar");
  const scroller = document.getElementById("tabbar-scroll");
  if (!bar || !scroller) return;
  const max = scroller.scrollWidth - scroller.clientWidth;
  bar.classList.toggle("edge-left", scroller.scrollLeft > 1);
  bar.classList.toggle("edge-right", scroller.scrollLeft < max - 1);
}

/* 子插件 iframe 全宽铺开：
   - 移动端（≤860px，侧栏隐藏）：负 margin 抵消 layout 的左右 padding，
     内容区横向铺满整个视口，与底部导航栏同宽，去掉“方框”束缚感；
   - 桌面端：保持与普通页面一致的 .main 内容宽度，不铺到侧栏底下。
   幂等性：本函数会被反复调用（nav 切换 + iframe load + resize），
   必须先清掉旧负 margin 再测量——若上次已把 wrap 推到视口边缘，
   直接测量会得到 left=0，把 margin 错误重置为 0。清除后读取
   getBoundingClientRect 会强制同步重排，拿到的是无负 margin 的
   原始位置，重复调用结果稳定。
   守卫条件：wrap 正常位于视口内（r.left ≥ 0 且 r.right ≤ 视口宽），
   即 ml/mr 均为非正数（负 margin 把它推到视口边缘），且偏移量在
   一个视口宽以内（防御 display:none 时的全零矩形等异常值）。 */
function expandCustomFrame() {
  const wrap = document.querySelector("#page-custom .iframe-wrap");
  if (!wrap) return;
  if (!window.matchMedia("(max-width: 860px)").matches) {
    // 桌面端不铺开：清掉可能在移动端留下的负 margin，恢复 .main 宽度
    wrap.style.marginLeft = "";
    wrap.style.marginRight = "";
    return;
  }
  wrap.style.marginLeft = "";
  wrap.style.marginRight = "";
  const r = wrap.getBoundingClientRect();
  const ml = -Math.round(r.left);
  const mr = -Math.round(window.innerWidth - r.right);
  if (ml <= 0 && mr <= 0 && -ml < window.innerWidth && -mr < window.innerWidth) {
    wrap.style.marginLeft = ml + "px";
    wrap.style.marginRight = mr + "px";
  }
}
window.addEventListener("resize", () => {
  if (document.getElementById("page-custom").style.display !== "none") {
    expandCustomFrame();
  }
});

/* 子插件（iframe 内）委托主面板顶层显示确认弹窗：
   iframe 内部的 fixed 弹窗无法超出 iframe 边界，转发到父页面才能真正置顶。 */
window.addEventListener("message", async (e) => {
  const d = e.data;
  if (!d || typeof d !== "object") return;
  if (e.origin !== window.location.origin) return;
  if (d.type === "lumen-confirm") {
    const ok = await customConfirm(String(d.message || ""), d.title ? String(d.title) : undefined);
    if (e.source) e.source.postMessage({ type: "lumen-confirm-result", id: String(d.id || ""), ok: !!ok }, e.origin);
  }
  /* 子插件页面内容高度上报：iframe 高度随内容自适应，
     页面随主面板一起滚动，不再是被固定高度方框框住的“嵌入式网页”。
     seq 校验：仅采纳当前加载序号的上报——切换页面时旧文档的 800ms
     轮询在卸载前仍可能发来上一个页面（更高）的高度，丢弃以免新页面
     继承旧高度而出现大片空白滚动区。
     满屏下限：短内容/满屏型（height:100%）页面的上报偏小甚至只有
     标题高度（内容不在文档流里），若照单全收 iframe 会“截断”在底栏
     上方一段距离处。下限 = 视口高 - iframe 顶部位置，保证页面至少
     铺满到视口底部；配合 .layout 的 padding-bottom，滚动时内容从
     底部导航栏下面穿过（导航栏悬浮其上）。 */
  if (d.type === "lumen-page-height") {
    const frame = document.getElementById("custom-frame");
    const h = Math.ceil(Number(d.height) || 0);
    if (!frame || h <= 0) return;
    if (e.source !== frame.contentWindow) return;
    if (String(d.seq || "") !== String(frame.dataset.seq || "")) return;
    const absTop = frame.getBoundingClientRect().top + (window.pageYOffset || 0);
    const minFull = Math.max(0, Math.ceil(window.innerHeight - absTop));
    frame.style.height = Math.max(h, minFull) + "px";
  }
  /* 子插件页面（iframe 内）的 toast 委托：iframe 自适应高度后其内部
     fixed 定位的 toast 会漂到文档底部，统一由主面板顶部 toast 呈现。
     处理后回执（lumen-toast-ack）：子插件据此判断主面板已显示，
     否则 350ms 后回退本地顶部显示（兼容未更新的旧主面板） */
  if (d.type === "lumen-toast") {
    toast(String(d.message || ""), !!d.err);
    try {
      if (e.source) e.source.postMessage({ type: "lumen-toast-ack", id: String(d.id || "") }, e.origin);
    } catch (err) { /* ignore */ }
  }
  /* 子插件弹窗打开/关闭（注入脚本 CUSTOM_MODAL_SCRIPT 检测后代发；子插件
     手动发送同一协议亦兼容）：切换 body.subplugin-modal——唯一全屏遮罩显现 +
     iframe 抬升为全屏 fixed 层（见 app.css「子插件弹窗（接管模式）」）。 */
  if (d.type === "lumen-modal-open") subpluginModalOpen();
  if (d.type === "lumen-modal-close") subpluginModalClose();
});

/* 子插件弹窗：接管模式
   架构（v2 重写）：弹窗打开时 iframe 整体转为全屏 fixed 层，主面板渲染唯一
   一层全屏遮罩。此前“iframe 内遮罩 + iframe 外四条遮罩”的拼接方案中，
   iframe 内的 backdrop-filter 采样不到主页面内容（浏览器按 iframe 划分
   合成层），两层遮罩的模糊对象不同，交界处必然色差与分割线——无论参数
   如何对齐都不可修；围绕遮罩条的一系列补丁（布局 clamp、滚动对齐、
   tabbar 隐藏、可视区广播）也因此全部撤除。v2 分工：
   - 注入脚本（CUSTOM_MODAL_SCRIPT）：检测弹窗开/关 → 给 <html> 挂
     lumen-modal-takeover（注入 CSS 随之生效：body 一刀切 visibility:hidden
     隐去全页内容与不透明外壳，唯弹窗子树强制可见；页面内遮罩被固定为
     全屏透明的点击层，卡片随 flex 居中于屏幕）→ postMessage 通知主面板；
   - 主面板（本组函数）：校验 iframe 内已挂 lumen-modal-takeover（注入
     未生效绝不抬升，防不透明页面盖满全屏）→ body.subplugin-modal
     （遮罩显现 + .layout/.main 两级层级抬升压过侧栏/tabbar）+
     .iframe-wrap 等高占位（iframe 脱离文档流期间防页面塌缩与滚动
     位置丢失）+ 锁背景滚动。 */
let _subModalOpen = false;
let customPageSeq = 0;  // 自定义页面加载序号：标识 #custom-frame 当前文档，过期高度上报据此作废
function subpluginModalOpen() {
  if (_subModalOpen) return;
  const frame = document.getElementById("custom-frame");
  const page = document.getElementById("page-custom");
  if (!frame || !page || page.style.display === "none") return;  // 已离开自定义页（延迟打开的弹窗）
  /* 接管就绪校验：只有 iframe 内 <html> 已挂上 lumen-modal-takeover（由注入
     脚本设置，意味着页面内遮罩已被压成全屏透明层、不透明外壳已被隐藏），
     才把 iframe 抬升为全屏层。校验失败短暂重试（手动发 lumen-modal-open
     的页面可能早于注入脚本的观察器一拍）；始终未就绪则放弃接管——弹窗
     保持页面原生行为渲染在 iframe 内，绝不能让不透明遮罩铺满全屏
     盖住导航栏（注入脚本失效时的灾难态）。 */
  let tries = 0;
  const ready = () => {
    try {
      return !!frame.contentDocument.documentElement.classList.contains("lumen-modal-takeover");
    } catch (e) { return false; }
  };
  const go = () => {
    if (_subModalOpen) return;
    if (page.style.display === "none") return;  // 重试期间已离开自定义页
    if (!ready() && tries++ < 8) { setTimeout(go, 30); return; }
    if (!ready()) return;
    _subModalOpen = true;
    const wrap = frame.parentElement;
    if (wrap) wrap.style.height = frame.offsetHeight + "px";  // 等高占位
    document.body.classList.add("subplugin-modal");
    /* 锁背景滚动：全屏 iframe 拦截了指针，但滚轮/触摸仍可能链式滚动底层文档 */
    const doc = document.documentElement;
    const sbw = window.innerWidth - doc.clientWidth;
    doc.style.overflow = "hidden";
    doc.style.paddingRight = sbw > 0 ? sbw + "px" : "";
  };
  go();
}
function subpluginModalClose() {
  if (!_subModalOpen) return;
  _subModalOpen = false;
  document.body.classList.remove("subplugin-modal");
  const frame = document.getElementById("custom-frame");
  const wrap = frame && frame.parentElement;
  if (wrap) wrap.style.height = "";
  const doc = document.documentElement;
  doc.style.overflow = "";
  doc.style.paddingRight = "";
}

/* 注入到子插件页面（同源 iframe）的自适应高度上报脚本：
   内容尺寸变化（ResizeObserver）+ 结构变化兜底轮询，实时把文档高度
   postMessage 给主面板；脚本自身幂等，重复注入无副作用。
   高度测量：以 body 末尾哨兵元素的位置为准——documentElement 的
   scrollHeight/offsetHeight 永远不小于 iframe 视口（即 iframe 元素当前
   高度），会导致“只增不减”：页面切到更矮的内容后高度收不回来；
   body{min-height:100vh} 的页面同理被视口撑住。哨兵位于正文流末尾，
   其文档坐标即真实内容高度，与 iframe 当前多高无关。__LUMEN_SEQ__ 由
   主面板注入时替换为本次加载序号，过期文档的上报会被主面板丢弃。
   幂等标志用 __lumenAutoHeightSentinel 而非 __lumenAutoHeight：
   旧版子插件页面自带一份旧上报脚本（scrollHeight 测量、无 seq），
   会先抢占 __lumenAutoHeight 导致本脚本被“幂等”挡住、从未安装——
   高度上报整体失效，iframe 卡在 CSS 兜底高度上。使用独立标志后，
   新旧脚本互不干扰：旧脚本的上报无 seq，会被主面板的 seq 校验丢弃，
   无副作用。 */
const CUSTOM_AUTOHEIGHT_SCRIPT =
  "(function(){if(window.__lumenAutoHeightSentinel)return;window.__lumenAutoHeightSentinel=1;" +
  "var SEQ='__LUMEN_SEQ__',last=0,sentinel=null;" +
  "function measure(){var b=document.body;if(!b)return 0;" +
  "if(!sentinel||sentinel.parentNode!==b){" +
  "sentinel=document.createElement('div');sentinel.setAttribute('aria-hidden','true');" +
  "sentinel.style.cssText='display:block;height:0;padding:0;margin:0;border:0;clear:both;visibility:hidden;pointer-events:none;';" +
  "b.appendChild(sentinel);}" +
  /* 哨兵位于 body 最后一个子元素之后，但 body 自身的 padding-bottom /
     border-bottom 在哨兵之后，不计入哨兵位置——差值会让 iframe 比内容
     矮（如 body{padding-bottom:28px}），body 形成微型内部滚动区：
     移动端 iframe 手势在内部滚动耗尽后不会链式传播到主文档（需松手
     再滑），呈现“两段式滚动”的嵌入感。故必须补上 body 的下边距。 */
  "var h=sentinel.getBoundingClientRect().top+(window.pageYOffset||0);" +
  "try{var cs=window.getComputedStyle(b);" +
  "h+=(parseFloat(cs.paddingBottom)||0)+(parseFloat(cs.borderBottomWidth)||0);}catch(e){}" +
  "h=Math.ceil(h);" +
  "if(!(h>0))h=Math.max(b.scrollHeight,b.offsetHeight||0);" +
  "return h;}" +
  "function report(){try{var h=measure();if(!h)return;" +
  "if(Math.abs(h-last)<1)return;last=h;" +
  "parent.postMessage({type:'lumen-page-height',height:h,seq:SEQ},location.origin);}catch(e){}}" +
  "window.addEventListener('load',report);window.addEventListener('resize',report);" +
  "if(window.ResizeObserver){try{var ro=new ResizeObserver(report);" +
  "ro.observe(document.body);ro.observe(document.documentElement);}catch(e){}}" +
  "setInterval(report,800);report();})();";

/* 注入到子插件页面的弹窗接管脚本（与自适应高度脚本并列，幂等标志独立）：
   检测弹窗（.modal-mask / .modal-overlay 可见）开/关 →
   - 开：给 <html> 挂 lumen-modal-takeover 即可——页面其余内容的隐藏由
     注入 CSS 完成（body 一刀切 visibility:hidden，唯 .modal-mask/
     .modal-overlay 强制 visibility:visible 抢回弹窗子树，见
     CUSTOM_BASE_STYLE），脚本不再逐元素收拢（prune 方案存在死局：
     不透明外壳常是弹窗的祖先，visibility 无法隐藏祖先而不连弹窗
     一起藏）。→ postMessage 通知主面板接管；
   - 关：摘类（CSS 隐身随之解除）+ 通知主面板释放；
   - 兜底关闭：遮罩带 data-closable（非 "false"）但页面自身 250ms 内未
     处理遮罩点击时，代为收掉（移除 .show + 内联 display:none）。
     强制收掉会记入 forced 名单：页面之后重加 .show 重开时，sync 先清掉
     我们的内联 display:none 再判定——否则类驱动 display 的弹窗被内联
     样式压死后永远打不开；
   - lumen-modal-force-close：主面板导航离开自定义页时要求强制关闭，
     先对遮罩派发点击让页面自身处理器正常收尾，200ms 后仍开着的强收。
   独立打开（非 iframe 嵌入）时跳过——原生行为本就正确。
   弹窗可见性判定用 computed display（兼容 .show 类 / 内联 display:flex /
   动态创建删除等各种页面写法）。 */
const CUSTOM_MODAL_SCRIPT = `
(function(){
if(window.__lumenModalSync)return;window.__lumenModalSync=1;
if(window.self===window.top)return;
var TK='lumen-modal-takeover',active=false,cur=[],forced=[];
function opens(){
  var o=[],l=document.querySelectorAll('.modal-mask,.modal-overlay');
  for(var i=0;i<l.length;i++){
    if(l[i].style.display==='none')continue;
    if(document.defaultView.getComputedStyle(l[i]).display!=='none')o.push(l[i]);
  }
  return o;
}
function revive(list){
  for(var i=forced.length-1;i>=0;i--){
    var el=forced[i];
    if(list.indexOf(el)>=0)continue;
    if(el.style.display!=='none'){forced.splice(i,1);continue;}
    if(el.classList.contains('show')){el.style.display='';forced.splice(i,1);}
  }
}
function forceShut(ov){
  ov.classList.remove('show');
  if(forced.indexOf(ov)<0)forced.push(ov);
  ov.style.display='none';
}
function onOvClick(e){
  var ov=e.currentTarget;
  if(e.target!==ov)return;
  if(!ov.hasAttribute('data-closable'))return;
  if((ov.getAttribute('data-closable')||'').toLowerCase()==='false')return;
  setTimeout(function(){
    if(opens().indexOf(ov)>=0){forceShut(ov);sync();}
  },250);
}
function takeover(list){
  active=true;cur=list.slice();
  document.documentElement.classList.add(TK);
  for(var i=0;i<list.length;i++)list[i].addEventListener('click',onOvClick);
  try{parent.postMessage({type:'lumen-modal-open'},location.origin);}catch(e){}
}
function release(){
  active=false;cur=[];
  document.documentElement.classList.remove(TK);
  try{parent.postMessage({type:'lumen-modal-close'},location.origin);}catch(e){}
}
function sync(){
  var list=opens();
  revive(list);
  if(list.length&&!active)takeover(list);
  else if(!list.length&&active)release();
  else if(list.length&&active){
    for(var i=0;i<list.length;i++)
      if(cur.indexOf(list[i])<0){list[i].addEventListener('click',onOvClick);cur.push(list[i]);}
    var live=[];
    for(var j=0;j<cur.length;j++)if(list.indexOf(cur[j])>=0)live.push(cur[j]);
    cur=live;
  }
}
function start(){
  if(!document.body){requestAnimationFrame(start);return;}
  if(window.MutationObserver){
    new MutationObserver(sync).observe(document.body,
      {childList:true,subtree:true,attributes:true,attributeFilter:['class','style']});
  }
  setInterval(sync,800);
  sync();
}
window.addEventListener('message',function(e){
  if(e.origin!==location.origin)return;
  if(e.data&&e.data.type==='lumen-modal-force-close'){
    var l=opens();
    for(var i=0;i<l.length;i++)l[i].click();
    setTimeout(function(){
      var r=opens();
      for(var j=0;j<r.length;j++)forceShut(r[j]);
      sync();
    },200);
  }
});
start();
})();`;

/* 子插件页面加载完成后注入三样东西（同源可写 contentDocument；
   万一注入失败则保持 CSS 兜底高度，行为回退为原固定高度内滚动）：
   1. 融合基础样式：画布透明（与主面板背景无缝衔接，不再是一块自带底色的
      “嵌入网页方框”）。注意不能注入 height:auto——满屏型页面
      （html,body{height:100%} + absolute 内容）会因 body 塌缩导致
      absolute 内容区高度归零、内容全被裁掉；这类页面应保持
      height:100%，由主面板的满屏下限把 iframe 撑到视口底部。
      需要自定义页面背景的子插件可用内联样式覆盖（内联 !important
      优先级最高）：<body style="background:#fff !important">。
   2. 自适应高度上报脚本。注入在子插件自己的 <style> 之后，等优先级下后者胜出。
   每次加载把 frame.dataset.seq 烘入脚本：主面板据此区分新旧文档的上报。
   3. 弹窗同步脚本（CUSTOM_MODAL_SCRIPT）。 */
const CUSTOM_BASE_STYLE =
  "html,body{background:transparent!important}" +
  /* 隐藏 iframe 内页面按 lumen.css 自绘的光斑（body::before）：自适应高度后
     iframe 文档盒可达数千 px，光斑按该尺寸拉伸渲染，与主面板按窗口尺寸渲染
     的光斑叠加，iframe 边缘会出现明显的颜色断层。透明背景下主面板光斑本就
     透出可见，无需 iframe 自绘。 */
  "body::before{display:none!important}" +
  /* 弹窗接管模式（html.lumen-modal-takeover，注入脚本随弹窗开/关切换）
     弹窗打开时主面板把 iframe 抬升为全屏 fixed 层并渲染唯一一层全屏遮罩，
     页面内遮罩因此退化为纯定位/点击容器：fixed 全屏铺满（= 屏幕可视区，
     卡片随之恒居中）、透明、无滤镜（否则与主面板遮罩叠加变黑出界差）。
     !important 用于压过页面自身给遮罩写的内联定位样式。
     全页隐身：body 一刀切 visibility:hidden——visibility 可继承亦可被
     后代覆盖，配合下一条「弹窗强制可见」，一条规则即可隐去整页内容
     与不透明外壳的底色（prune 式逐元素收拢存在死局：不透明外壳常是
     弹窗的祖先，藏祖先必然连弹窗一起藏）。卡片作为弹窗后代继承
     visible，正常显示。 */
  "html.lumen-modal-takeover .modal-mask," +
  "html.lumen-modal-takeover .modal-overlay{" +
  "position:fixed!important;inset:0!important;" +
  "top:0!important;left:0!important;right:0!important;bottom:0!important;" +
  "width:auto!important;height:auto!important;" +
  "visibility:visible!important;" +
  "background:transparent!important;" +
  "-webkit-backdrop-filter:none!important;backdrop-filter:none!important}" +
  "html.lumen-modal-takeover{overflow:hidden!important}" +
  "html.lumen-modal-takeover body{visibility:hidden!important;" +
  "overflow:hidden!important;overscroll-behavior:contain!important}";
(function initCustomFrameAutoHeight() {
  document.addEventListener("DOMContentLoaded", () => {
    const frame = document.getElementById("custom-frame");
    if (!frame) return;
    frame.addEventListener("load", function () {
      expandCustomFrame();
      /* 兜底：子插件页面重载（如保存后刷新）时弹窗已不复存在，撤掉外围遮罩 */
      if (_subModalOpen) subpluginModalClose();
      try {
        const doc = this.contentDocument;
        if (!doc || !doc.body) return;
        const base = doc.createElement("style");
        base.textContent = CUSTOM_BASE_STYLE;
        (doc.head || doc.documentElement).appendChild(base);
        const s = doc.createElement("script");
        s.textContent = CUSTOM_AUTOHEIGHT_SCRIPT.replace(/__LUMEN_SEQ__/g, this.dataset.seq || "");
        (doc.head || doc.documentElement).appendChild(s);
        const m = doc.createElement("script");
        m.textContent = CUSTOM_MODAL_SCRIPT;
        (doc.head || doc.documentElement).appendChild(m);
      } catch (e) { /* 跨域等异常：维持 CSS 兜底固定高度 */ }
    });
  });
})();

function nav(page, customUrl, customTitle) {
  const target = customUrl ? "custom" : page;
  if (currentPage === target && !customUrl) return;
  const pageEl = document.getElementById("page-" + target);
  if (!pageEl) {
    toast(t("errors.page_not_found", { target }), true);
    return;
  }

  if (currentPage === "logs" && page !== "logs") closeLogStream();
  // 集群视图态还原（Phase 4b）：离开日志页时关审计视图、停跨服合并轮询
  if (currentPage === "logs" && page !== "logs") {
    if (typeof _resetClusterLogViews === "function") _resetClusterLogViews();
  }
  if (currentPage === "dashboard" && target !== "dashboard") stopMetricsPolling();
  if (currentPage === "config" && target !== "config") stopConfigExternalPolling();
  if (currentPage === "marketplace" && target !== "marketplace") {
    if (marketTaskTimer) { clearInterval(marketTaskTimer); marketTaskTimer = null; }
    if (frameworkUpdateTimer) { clearInterval(frameworkUpdateTimer); frameworkUpdateTimer = null; }
    closeTaskLogModal();
  }
  /* 离开自定义页时若子插件弹窗仍开着：页面 display:none 会连同遮罩与全屏
     iframe 一起隐藏，但 body.subplugin-modal 的层级抬升与滚动锁还挂着——
     在此释放主面板状态，并让 iframe 内注入脚本强制关闭弹窗（否则返回该页
     时弹窗还开着而主面板已释放，接管状态不一致） */
  if (currentPage === "custom" && target !== "custom" && _subModalOpen) {
    subpluginModalClose();
    try {
      const f = document.getElementById("custom-frame");
      if (f && f.contentWindow) {
        f.contentWindow.postMessage({ type: "lumen-modal-force-close" }, window.location.origin);
      }
    } catch (e) { /* ignore */ }
  }
  // 离开任意页面时停掉扫码绑定轮询：模态框固定定位不随导航消失，
  // 不清理会一直轮询 /api/qqofficial/qr/poll 并在成功后弹出编辑框
  if (typeof stopQrBindPoll === "function") stopQrBindPoll();
  currentPage = target;
  document.querySelectorAll(".page").forEach((p) => (p.style.display = "none"));
  document.querySelectorAll(".nav-item, .tab-item").forEach((n) => n.classList.remove("active"));
  pageEl.style.display = "block";
  document.querySelectorAll(`.nav-item[data-page="${page}"], .tab-item[data-page="${page}"]`)
    .forEach((el) => el.classList.add("active"));
  centerActiveTab(page);
  requestAnimationFrame(syncTabbarEdges);

  if (customUrl) {
    // 成员面板禁开主服本地自定义页面：customUrl 始终指向主服本地文件
    // （残留按钮 / 直改 URL 都拦下，各服管理页面完全分开）
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      toast(t("clusterui.member_page_forbidden"), true);
      return;
    }
    document.getElementById("custom-title").textContent = customTitle || t("subplugins.custom_page_default_title");
    const frame = document.getElementById("custom-frame");
    frame.dataset.seq = String(++customPageSeq);  // 新加载序号：旧页面的高度上报一律作废
    frame.style.height = "";  // 清除旧页面的自适应高度，加载前先用 CSS 兜底高度
    frame.src = customUrl + (customUrl.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(TOKEN);
    expandCustomFrame();
    return;
  }
  if (page === "dashboard") { loadDashboard(); startMetricsPolling(); }
  if (page === "config") {
    loadConfig();
    startConfigExternalPolling();
    if (configPane === "connections") loadConnections();
  }
  if (page === "rules") loadRules();
  if (page === "whitelist") loadWhitelist();
  if (page === "subplugins") loadSubplugins();
  if (page === "marketplace") loadMarketplacePage();
  if (page === "packages") loadPipPackages();
  if (page === "logs") initLogs();
  window.scrollTo({ top: 0 });
}


async function loadDashboard() {
  try {
    /* 双面板数据源（v2）：成员面板用集群心跳快照渲染（数据粒度 10s） */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      renderMemberDashboard();
      renderMemberMetrics();
      return;
    }
    const { data: rawData } = await api("GET", "/api/overview");
    const d = rawData || {};
    document.getElementById("dash-version").textContent = t("dashboard.subtitle", { version: d.version });
    // 多账号：每个启用的适配器一条小资料行（最多显示 3 行，超出省略）
    const profiles = Array.isArray(d.bot_profiles) && d.bot_profiles.length
      ? d.bot_profiles
      : (d.bot_profile ? [d.bot_profile] : []);
    const profileRow = (p) => {
      const qq = p.qq || 0;
      const name = p.nickname || (p.connected || d.connected
        ? t("dashboard.bot_nickname_loading")
        : t("dashboard.bot_nickname_offline"));
      const avatar = p.avatar_url
        ? `<img class="bot-avatar sm" src="${esc(p.avatar_url)}" alt="${esc(t("dashboard.qq_avatar_alt"))}" referrerpolicy="no-referrer" onerror="this.hidden=true;this.nextElementSibling.hidden=false"><span class="bot-avatar fallback sm" hidden>QQ</span>`
        : `<span class="bot-avatar fallback sm">QQ</span>`;
      const tag = p.adapter_name ? `<i class="bot-profile-tag" title="${esc(p.adapter_name)}">${esc(p.adapter_name)}</i>` : "";
      return `<span class="bot-profile-inline">${avatar}<span><b>${esc(name)} ${tag}</b><small>${esc(t("dashboard.qq_prefix"))}${esc(qq || t("common.not_set"))}</small></span></span>`;
    };
    const botProfile = profiles.length
      ? `<span class="bot-profile-list">${profiles.map(profileRow).join("")}</span>`
      : "";
    const mainGroups = Array.isArray(d.main_groups) ? d.main_groups : [];
    // 主群：群号渲染为小芯片，单行横向滑动查看（多群号不再把卡片撑高）
    const groupsHtml = mainGroups.length
      ? '<span class="group-chips">' + mainGroups.map((g) =>
          '<i class="group-chip">' + esc(g) + "</i>").join("") + "</span>"
      : esc(d.main_group ? String(d.main_group) : t("common.not_set"));
    const modeLabel = d.mode_name || (d.mode === 0 || d.mode === "0"
      ? t("dashboard.forward_ws")
      : d.mode === 1 || d.mode === "1"
        ? t("dashboard.reverse_ws")
        : t("common.not_set"));
    const onlinePlayers = Array.isArray(d.online_players) ? d.online_players : [];
    // OneBot 连接卡片：按启用的适配器类型分别显示（QQ个人号 / QQ官方bot）
    const adapters = Array.isArray(d.adapters) ? d.adapters : [];
    const connSeg = (label, ok) =>
      `<span class="conn-seg"><span class="status-dot ${ok ? "ok" : "bad"}"></span>${esc(label)} ${ok ? esc(t("dashboard.connected")) : esc(t("dashboard.disconnected"))}</span>`;
    const typeOf = (a) => String(a.type || "websocket");
    const enabledList = adapters.filter((a) => a.enabled);
    const segs = [];
    const qqList = enabledList.filter((a) => typeOf(a) !== "qqofficial");
    const officialList = enabledList.filter((a) => typeOf(a) === "qqofficial");
    if (qqList.length) segs.push(connSeg(t("dashboard.conn_type_onebot"), qqList.some((a) => a.connected)));
    if (officialList.length) segs.push(connSeg(t("dashboard.conn_type_qqofficial"), officialList.some((a) => a.connected)));
    const connValue = segs.length
      ? segs.join("")
      : `<span class="status-dot ${d.connected ? "ok" : "bad"}"></span>${d.connected ? t("dashboard.connected") : t("dashboard.disconnected")}`;
    const cards = [
      [t("dashboard.onebot_connection"), connValue],
      [t("dashboard.connection_mode"), esc(modeLabel)],
      [t("dashboard.main_group"), groupsHtml],
      [t("dashboard.bot_profile"), botProfile],
      [t("dashboard.online_players"), onlinePlayers.length + " " + t("dashboard.players_unit")],
      [t("dashboard.whitelist_count"), d.whitelist_count + " " + t("dashboard.count_unit")],
      [t("dashboard.rules_count"), d.rules_count + " " + t("dashboard.count_unit")],
      [t("dashboard.subplugin_count"), d.subplugin_count + " " + t("dashboard.count_unit")],
    ];
    document.getElementById("dash-cards").innerHTML = cards
      .map(([k, v]) => `<div class="card glass interactive"><div class="k">${k}</div><div class="v small">${v}</div></div>`)
      .join("");
    document.getElementById("dash-players").textContent =
      onlinePlayers.length ? onlinePlayers.join("、") : t("dashboard.no_players_online");
    document.getElementById("dash-env").innerHTML = `
      <tr><td style="color:var(--muted)">${esc(t("dashboard.uptime"))}</td><td>${fmtUptime(d.uptime)}</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.python_version"))}</td><td>${esc(d.python_version)}</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.os_version"))}</td><td>${esc(d.os_version)} (${esc(d.arch)})</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.pid"))}</td><td>${d.pid}</td></tr>`;
  } catch (e) { toast(t("dashboard.load_failed", { error: e.message }), true); }
}


function setGauge(ringId, valId, subId, footId, percent, sub, foot) {
  const ring = document.getElementById(ringId);
  const val = document.getElementById(valId);
  const subEl = document.getElementById(subId);
  const footEl = document.getElementById(footId);
  const p = Math.max(0, Math.min(100, Number(percent) || 0));
  if (ring) {
    ring.setAttribute("stroke-dasharray", GAUGE_CIRC.toFixed(2));
    ring.setAttribute("stroke-dashoffset", (GAUGE_CIRC * (1 - p / 100)).toFixed(2));
    ring.classList.remove("warn", "danger");
    if (p >= 90) ring.classList.add("danger");
    else if (p >= 70) ring.classList.add("warn");
  }
  if (val) val.textContent = p.toFixed(1);
  if (subEl && sub !== undefined) subEl.textContent = sub;
  if (footEl && foot !== undefined) footEl.innerHTML = foot;
}

function showMetricsUnavailable(reason) {
  setGauge("gauge-cpu-ring", "gauge-cpu-val", "gauge-cpu-sub", "gauge-cpu-foot", 0, t("common.unavailable"), "—");
  setGauge("gauge-mem-ring", "gauge-mem-val", "gauge-mem-sub", "gauge-mem-foot", 0, t("common.unavailable"), "—");
  document.getElementById("metric-cpu-card").classList.add("unavailable");
  document.getElementById("metric-mem-card").classList.add("unavailable");
  const val = document.getElementById("gauge-cpu-val");
  if (val) val.textContent = t("common.unavailable");
  const mval = document.getElementById("gauge-mem-val");
  if (mval) mval.textContent = t("common.unavailable");
  if (reason) {
    const foot = document.getElementById("gauge-cpu-foot");
    if (foot) foot.textContent = t("dashboard.reason_prefix", { reason });
  }
}

async function loadServerMetrics() {
  const gen = metricsGeneration;
  try {
    /* 成员面板：仪表来自集群心跳快照（CLUSTER_STATE，10s 轮询刷新） */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      if (gen !== metricsGeneration) return;
      renderMemberMetrics();
      return;
    }
    const { data: m } = await api("GET", "/api/server/metrics");
    if (gen !== metricsGeneration) return;
    const cpuCard = document.getElementById("metric-cpu-card");
    const memCard = document.getElementById("metric-mem-card");
    if (!m || !m.available) {
      showMetricsUnavailable(m && m.reason ? m.reason : "");
      return;
    }
    if (cpuCard) cpuCard.classList.remove("unavailable");
    if (memCard) memCard.classList.remove("unavailable");
    const cpuSub = m.cpu_count ? t("dashboard.cpu_cores", { n: m.cpu_count }) : "";
    setGauge(
      "gauge-cpu-ring", "gauge-cpu-val", "gauge-cpu-sub", "gauge-cpu-foot",
      m.cpu_percent, cpuSub, t("dashboard.cpu_realtime")
    );
    const memSub = m.mem_total ? fmtSize(m.mem_used) + " / " + fmtSize(m.mem_total) : "";
    setGauge(
      "gauge-mem-ring", "gauge-mem-val", "gauge-mem-sub", "gauge-mem-foot",
      m.mem_percent, memSub, t("dashboard.mem_used_total")
    );
  } catch (e) {
    if (gen !== metricsGeneration) return;
  }
}

function startMetricsPolling() {
  stopMetricsPolling();
  metricsGeneration += 1;
  loadServerMetrics();
  metricsTimer = setInterval(() => {
    const dash = document.getElementById("page-dashboard");
    if (!TOKEN || !dash || dash.style.display === "none" ||
        document.getElementById("app-view").style.display === "none" ||
        document.hidden) return;
    loadServerMetrics();
  }, 3000);
}

function stopMetricsPolling() {
  metricsGeneration += 1;
  if (metricsTimer) {
    clearInterval(metricsTimer);
    metricsTimer = null;
  }
}


async function loadConfig() {
  const generation = ++configGeneration;
  const form = document.getElementById("config-form");
  if (form) form.innerHTML = '<div class="empty-state">' + esc(t("common.loading_config")) + '</div>';
  configDirty = false;
  configExternalNotified = "";
  try {
    if (!Object.keys(configLabels).length && !configLabelsLoading) {
      configLabelsLoading = true;
      try {
        const { data: labels } = await api("GET", "/api/config/labels");
        if (generation !== configGeneration) { configLabelsLoading = false; return; }
        configLabels = labels || {};
        configLabelsLoading = false;
      } catch (e) {
        configLabelsLoading = false;
        if (generation !== configGeneration) return;
        configLabels = {};
      }
    }
    if (i18nReady) mergeConfigLabelsFromI18n();
    /* 双面板数据源（v2）：成员面板走 rpc config.get（脱敏快照） */
    let cfgData;
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      const results = await clusterRpc("config.get", [clusterPanelMember()], {}, 10);
      const r = (results && results[clusterPanelMember()]) || {};
      if (!r || !r.ok) throw new Error(clusterReasonText(r && (r.reason || r.error)) || t("config.load_failed", { error: "rpc" }));
      cfgData = r.config && typeof r.config === "object" ? r.config : {};
    } else {
      ({ data: cfgData } = await api("GET", "/api/config"));
    }
    if (generation !== configGeneration || currentPage !== "config") return;
    configData = cfgData;
    renderConfigForm();
    const ta = document.getElementById("config-json");
    const text = JSON.stringify(configData, null, 4);
    ta.value = text;
    const code = document.getElementById("config-code");
    if (code) code.innerHTML = highlightCode(text, "json");
  } catch (e) {
    if (generation !== configGeneration) return;
    if (form) form.innerHTML = `<div class="empty-state error">${esc(t("config.load_failed", { error: e.message }))}</div>`;
    toast(t("config.load_failed", { error: e.message }), true);
  }
}

// 配置页任意编辑（表单控件 / JSON 编辑器）即视为脏：外部变更不自动覆盖，仅提示
document.addEventListener("input", (e) => {
  const el = e.target;
  if (!el || !currentPage) return;
  if (el.closest && (el.closest("#config-form") || el.id === "config-json")) configDirty = true;
});
document.addEventListener("change", (e) => {
  const el = e.target;
  if (!el || !currentPage) return;
  if (el.closest && (el.closest("#config-form") || el.id === "config-json")) configDirty = true;
});

/** 轮询外部手改：后端 GET /api/config 检测到指纹变化会先热重载再返回最新值。 */
async function pollExternalConfig() {
  if (currentPage !== "config" || !TOKEN) { stopConfigExternalPolling(); return; }
  // 成员面板：本地 /api/config 是本服数据，轮询会覆盖成员表单——直接跳过
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) return;
  try {
    const { data } = await api("GET", "/api/config");
    if (!data || typeof data !== "object") return;
    const sig = JSON.stringify(data);
    if (sig === JSON.stringify(configData)) return;
    if (configDirty) {
      // 用户正在编辑：不覆盖表单，只提示一次（签名变化才再次提示）
      if (configExternalNotified !== sig) {
        configExternalNotified = sig;
        toast(t("config.external_changed_dirty"), true);
      }
      return;
    }
    configExternalNotified = "";
    toast(t("config.external_refreshed"));
    loadConfig();
  } catch (e) {
    // 网络抖动 / 监听地址切换重启中：静默，下一轮再试
  }
}

function startConfigExternalPolling() {
  stopConfigExternalPolling();
  configExternalTimer = setInterval(pollExternalConfig, 10000);
}

function stopConfigExternalPolling() {
  if (configExternalTimer) {
    clearInterval(configExternalTimer);
    configExternalTimer = null;
  }
}

function labelOf(path, key) {
  const info = configLabels[path];
  if (info && info.label) return { label: info.label, desc: info.desc || "" };
  return { label: key, desc: "" };
}

function sectionTitleOf(key) {
  const info = configLabels[key];
  return (info && info._) ? info._ : key;
}

// 与服务端 SENSITIVE_KEYS 对齐：配置表单中这些字段渲染为密码框（带眼睛按钮）
const SENSITIVE_FIELD_KEYS = new Set(["password", "secret", "access_token", "app_secret", "client_secret", "api_key", "token", "private_key"]);

function renderConfigForm() {
  const container = document.getElementById("config-form");
  if (!container || !configData || typeof configData !== "object") return;
  // 表单分区顺序与 config.py DEFAULT_CONFIG 的分组排序保持一致
  const TOP_ORDER = ["chat", "whitelist", "regex_engine", "language", "webui", "background", "pip", "marketplace", "updates", "commands", "debug"];
  const ordered = {};
  for (const k of TOP_ORDER) {
    if (k in configData) ordered[k] = configData[k];
  }
  for (const [k, v] of Object.entries(configData)) {
    if (!(k in ordered)) ordered[k] = v;
  }
  const walk = (obj, prefix) => {
    let html = "";
    for (const [key, val] of Object.entries(obj)) {
      const path = prefix ? prefix + "." + key : key;
      if (val !== null && typeof val === "object" && !Array.isArray(val)) {
        const sectionId = prefix ? "" : ` id="config-section-${esc(path)}"`;
        html += `<div class="section"${sectionId}><h3>${esc(sectionTitleOf(path))}</h3>${walk(val, path)}</div>`;
      } else {
        const { label, desc } = labelOf(path, key);
        const descHtml = desc ? `<span class="desc">${esc(desc)}</span>` : "";
        // 控件元数据（后端 CONFIG_WIDGETS 下发）：select 多选项 / visible_when 条件显隐
        const widget = configLabels[path] && configLabels[path].widget;
        let ctrl;
        if (widget && widget.select && Array.isArray(widget.select.options) && widget.select.options.length) {
          // 元数据驱动的多选项下拉：选项文案按界面语言 t() 解析，不硬编码
          const options = widget.select.options.map((o) => {
            const text = t(o.label_key);
            return { value: String(o.value), label: text !== o.label_key ? text : String(o.value) };
          });
          const cur = options.some((o) => o.value === String(val)) ? String(val) : String(options[0].value);
          ctrl = `<div class="ctrl">${buildSelect("cf-" + path, options, cur)}</div>`;
        } else if (typeof val === "boolean") {
          ctrl = `<div class="switch"><input type="checkbox" id="cf-${path}" ${val ? "checked" : ""}>
                  <label class="track" for="cf-${path}"></label></div>`;
        } else if (typeof val === "number" && path !== "main_group") {
          ctrl = `<div class="ctrl"><input type="number" id="cf-${path}" value="${esc(val)}"></div>`;
        } else if (Array.isArray(val)) {
          ctrl = `<div class="ctrl"><input type="text" id="cf-${path}" value="${esc(val.join(", "))}" data-array="1"></div>`;
        } else if (typeof val === "string" && SENSITIVE_FIELD_KEYS.has(key)) {
          // 敏感字段（webui.password 等）：密码框 + 本地明文切换眼睛（点击经全局事件委托分发）
          ctrl = `<div class="ctrl"><div class="secret-field">
            <input type="password" id="cf-${path}" value="${esc(val)}" autocomplete="new-password" spellcheck="false">
            <button type="button" class="secret-eye" data-shown="0" aria-pressed="false"
                    data-i18n-title="login.show_password" title="${esc(t("login.show_password"))}">${EYE_SHOW_SVG}${EYE_HIDE_SVG}</button>
          </div></div>`;
        } else {
          ctrl = `<div class="ctrl"><input type="text" id="cf-${path}" value="${esc(val)}"></div>`;
        }
        // 条件显隐行：携带前置条件（字段路径 + 期望值），applyConfigFieldVisibility 联动
        let condAttrs = "";
        if (widget && widget.visible_when && widget.visible_when.path) {
          condAttrs = ` data-cond-path="${esc(widget.visible_when.path)}" data-cond-value="${esc(String(widget.visible_when.equals))}"`;
        }
        let rowHtml = `<div class="form-row" data-path="${esc(path)}"${condAttrs}><label>${esc(label)}${descHtml}</label>${ctrl}</div>`;
        const hasSection = !prefix && configLabels[key] && configLabels[key]._;
        if (hasSection && val !== null && typeof val !== "object") {
          html += `<div class="section" id="config-section-${esc(key)}"><h3>${esc(sectionTitleOf(key))}</h3>${rowHtml}</div>`;
        } else {
          html += rowHtml;
        }
      }
    }
    return html;
  };
  container.innerHTML = walk(ordered, "");
  buildConfigNav();
  // 首帧禁用过渡：初次渲染直接呈现折叠态，避免“先展开再收起”闪烁
  container.classList.add("no-anim");
  applyConfigFieldVisibility();
  requestAnimationFrame(() => requestAnimationFrame(() => container.classList.remove("no-anim")));
  initConfigNavSpy();
}

/** 条件显隐（元数据驱动）：前置字段当前值不匹配的行收起（借鉴集群角色联动逻辑） */
function applyConfigFieldVisibility() {
  document.querySelectorAll("#config-form .form-row[data-cond-path]").forEach((row) => {
    const ctrl = document.getElementById("cf-" + row.dataset.condPath);
    const cur = ctrl ? String(ctrl.value || "") : "";
    row.classList.toggle("cond-collapsed", cur !== String(row.dataset.condValue || ""));
  });
}

function collectConfigForm() {
  const result = JSON.parse(JSON.stringify(configData));
  const walk = (obj, prefix) => {
    for (const [key, val] of Object.entries(obj)) {
      const path = prefix ? prefix + "." + key : key;
      if (val !== null && typeof val === "object" && !Array.isArray(val)) { walk(val, path); continue; }
      const el = document.getElementById("cf-" + path);
      if (!el) continue;
      if (typeof val === "boolean") obj[key] = el.checked;
      else if (typeof val === "number" && path !== "main_group") obj[key] = Number(el.value) || 0;
      else if (Array.isArray(val) || (path === "main_group" && el.value.includes(",")))
        obj[key] = el.value.split(",").map((s) => s.trim()).filter(Boolean)
          .map((s) => (/^\d+$/.test(s) ? Number(s) : s));
      else if (path === "main_group" && typeof val === "number") obj[key] = Number(el.value) || 0;
      else obj[key] = el.value;
    }
  };
  walk(result, "");
  return result;
}

async function saveConfig() {
  try {
    const oldConfig = configData ? JSON.parse(JSON.stringify(configData)) : null;
    let body;
    if (configMode === "form") {
      if (!configData || typeof configData !== "object") {
        toast(t("config.no_data"), true);
        return;
      }
      body = collectConfigForm();
    } else {
      body = JSON.parse(document.getElementById("config-json").value);
    }
    /* 成员面板：写走 rpc config.set（禁改键过滤 + 剔掩码） */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      const ok = await clusterRemoteSaveConfig(body);
      if (ok) loadConfig();
      return;
    }
    const res = await api("POST", "/api/config", body);
    toast(res.msg || t("config.save_success"));
    /* 双面板轻融合（v2 B3）：本地保存成功后询问是否应用到全部在线成员 */
    if (typeof clusterSyncWrite === "function") {
      const { patch } = clusterRemoteConfigPatch(body);
      if (Object.keys(patch).length) {
        await clusterSyncWrite("config.set", { patch }, t("config.title"));
      }
    }
    if (oldConfig && configNeedsReload(oldConfig, body)) {
      showReloadPrompt("reload_prompt.message_config", "");
    }
    loadConfig();
    loadBackground();
  } catch (e) { toast(t("config.save_failed", { error: e.message }), true); }
}

function setConfigMode(mode) {
  configMode = mode;
  document.getElementById("seg-form").classList.toggle("active", mode === "form");
  document.getElementById("seg-json").classList.toggle("active", mode === "json");
  document.getElementById("config-form").style.display = mode === "form" ? "block" : "none";
  document.getElementById("config-json-wrap").style.display = mode === "json" ? "block" : "none";
  setEditorLive("config-code-host", mode === "json");
  const configNav = document.getElementById("config-nav");
  if (configNav) configNav.style.display = mode === "form" ? "flex" : "none";
  if (mode === "json") {
    const ta = document.getElementById("config-json");
    const code = document.getElementById("config-code");
    if (ta && code) code.innerHTML = highlightCode(ta.value, "json");
    if (!configEditorBound) {
      bindCodeEditor(
        "config-code-host", "config-code", "config-json", "json",
        () => document.getElementById("config-json").value,
        () => {},
      );
      configEditorBound = true;
    }
  }
  if (mode === "form") {
    try {
      const ta = document.getElementById("config-json");
      if (ta && ta.value.trim()) {
        const parsed = JSON.parse(ta.value);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          configData = parsed;
          renderConfigForm();
        }
      }
    } catch (e) {
      // JSON 解析失败时保留旧 configData，表单仍显示旧数据，用户切回 JSON 可继续修复
      toast(t("config.json_parse_error"), true);
    }
  }
}


function highlightCode(text, language) {
  if (typeof Prism === "undefined" || !Prism.languages[language]) {
    return esc(text);
  }
  try {
    return Prism.highlight(text, Prism.languages[language], language);
  } catch (e) {
    return esc(text);
  }
}

function detectLanguage(filename) {
  const ext = (filename || "").split(".").pop().toLowerCase();
  if (ext === "json") return "json";
  if (ext === "py") return "python";
  if (ext === "js") return "javascript";
  if (ext === "yml" || ext === "yaml") return "yaml";
  if (ext === "html" || ext === "htm" || ext === "xml" || ext === "svg") return "markup";
  if (ext === "css") return "css";
  return "none";
}

function bindCodeEditor(hostId, codeId, textareaId, language, getValue, setValue) {
  const host = document.getElementById(hostId);
  const code = document.getElementById(codeId);
  const ta = document.getElementById(textareaId);
  if (!host || !code || !ta) return;
  host.classList.add("editable");
  ta.style.display = "block";
  code.className = "language-" + language;

  // 行号槽：行数或位数变化时才重建，滚动时仅同步 scrollTop
  const gutter = host.querySelector(".code-gutter");
  let gutterLines = 0;
  const syncGutter = (text) => {
    if (!gutter) return;
    const n = text ? text.split("\n").length : 1;
    if (n !== gutterLines) {
      gutterLines = n;
      const nums = new Array(n);
      for (let i = 1; i <= n; i++) nums[i - 1] = i;
      gutter.textContent = nums.join("\n");
    }
    // 宽度按行号位数随等宽字体 ch 计算，位数变化才写 style
    const digits = Math.max(2, String(n).length);
    const w = `calc(${digits}ch + 20px)`;
    if (host.style.getPropertyValue("--gutter-w") !== w) host.style.setProperty("--gutter-w", w);
    host.classList.add("has-gutter");
  };

  const sync = () => {
    const text = getValue();
    code.innerHTML = highlightCode(text, language);
    syncGutter(text);
  };
  ta.value = getValue();
  sync();

  // 高亮调度：小文档跟帧重绘（<60k 字符，Prism 耗时 <1 帧），输入/删除即时可见，
  // 光标与可见文字不再脱节；大文档退化为 300ms 防抖，避免全量高亮阻塞输入。
  // timer 挂在宿主元素上，重绑定时 openFileEditor 可清理旧任务避免竞态
  host._lumenHlTimer = null;
  let rafScheduled = false;
  const scheduleHighlight = () => {
    if (ta.value.length < 60000) {
      if (rafScheduled) return;
      rafScheduled = true;
      requestAnimationFrame(() => {
        rafScheduled = false;
        if (host._lumenHlTimer) { clearTimeout(host._lumenHlTimer); host._lumenHlTimer = null; }
        sync();
      });
    } else {
      if (host._lumenHlTimer) clearTimeout(host._lumenHlTimer);
      host._lumenHlTimer = setTimeout(() => {
        host._lumenHlTimer = null;
        sync();
      }, 300);
    }
  };

  ta.addEventListener("input", () => {
    setValue(ta.value);
    scheduleHighlight();
  });
  // Tab 键在编辑器内插入两个空格（YAML 不允许 tab 字符），不再跳出焦点
  ta.addEventListener("keydown", (e) => {
    if (e.key !== "Tab") return;
    e.preventDefault();
    ta.setRangeText("  ", ta.selectionStart, ta.selectionEnd, "end");
    setValue(ta.value);
    scheduleHighlight();
  });
  ta.addEventListener("scroll", () => {
    const pre = host.querySelector("pre");
    if (pre) {
      pre.scrollTop = ta.scrollTop;
      pre.scrollLeft = ta.scrollLeft;
    }
    if (gutter) gutter.scrollTop = ta.scrollTop;
  }, { passive: true });
  return { refresh: sync };
}

/* 标记代码编辑器是否正在显示：可见时外层玻璃容器禁用 backdrop-filter（性能），
   隐藏时恢复毛玻璃质感。 */
function setEditorLive(hostId, live) {
  const host = document.getElementById(hostId);
  if (host) host.classList.toggle("editor-live", !!live);
}


/* 子插件配置面板 */
/* 布局：左信息右控件的两列行式 + 分组嵌套卡片；特性：搜索过滤、单项恢复默认、
   secret 密码遮罩、数字滑块、chips 列表编辑器（批量导入）、多选复选框组、
   textarea 全屏编辑、未保存拦截、Ctrl/Cmd+S 快捷保存 */
let pcDirty = false;            // 未保存更改标记
let pcInitialValues = null;     // 打开配置时的初始值快照（key → value），用于还原检测
let pcEditorSourceId = "";      // 全屏编辑器回写目标控件 id

const PC_RESTORE_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></svg>';
const PC_EYE_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
const PC_EYE_OFF_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
const PC_EXPAND_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3"/></svg>';
const PC_SECTION_SVG = '<svg class="pc-section-folder" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>';
const PC_CHEVRON_SVG = '<svg class="pc-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>';
const PC_PLUS_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>';
const PC_LIST_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 6h13M8 12h13M8 18h13"/><path d="M3.01 6h.01M3.01 12h.01M3.01 18h.01"/></svg>';

function renderPluginConfig(schema) {
  const box = document.getElementById("plugin-config-body");
  const items = Array.isArray(schema && schema.items) ? schema.items : [];
  const countEl = document.getElementById("plugin-config-count");
  const fields = items.filter((it) => it.type !== "section");
  if (countEl) countEl.textContent = String(fields.length);
  if (!items.length) {
    box.innerHTML = '<div class="empty-state">' + esc(t("subplugins.config_empty")) + '</div>';
    return;
  }
  // 分组渲染：section 标记开启可折叠分组卡片，后续字段归属该组
  let html = "";
  let open = false;
  let secFields = 0;
  const closeSection = () => {
    if (!open) return;
    html += `</div></div></div>`;
    // 回填分组字段计数（占位符替换，避免二次遍历）
    html = html.replace("@@SEC_COUNT@@", String(secFields));
    secFields = 0;
  };
  items.forEach((item, index) => {
    if (item.type === "section") {
      closeSection();
      html += `<div class="pc-section">` +
        `<div class="pc-section-head" onclick="pcToggleSection(this)" role="button" tabindex="0"` +
        ` onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();pcToggleSection(this)}">` +
        `${PC_SECTION_SVG}<span class="pc-section-name">${esc(item.title || item.label || "")}</span>` +
        `<span class="pc-section-count">@@SEC_COUNT@@</span>${PC_CHEVRON_SVG}</div>` +
        `<div class="pc-section-collapse"><div class="pc-section-body">` +
        (item.desc ? `<div class="pc-section-desc">${esc(item.desc)}</div>` : "");
      open = true;
    } else {
      if (open) secFields++;
      html += pcRenderRow(item, index);
    }
  });
  closeSection();
  box.innerHTML = html;
  // 数组字段渲染 chips
  items.forEach((item, index) => {
    if (item.type === "array") pcRenderArrayChips(index);
  });
  // 滑块初始化：写入 --fill 与气泡初值（否则 WebKit 轨道填充为 0%）
  box.querySelectorAll("input[type=range]").forEach((r) => pcSliderSync(r));
  // 初始值快照：脏检测改为「当前值 vs 快照」对比，改回去（4→8→4）能正确清除标记
  pcInitialValues = pcSnapshotValues();
  // 事件委托：任意输入后按值对比刷新脏标记 + 恢复默认按钮可见性
  box.oninput = () => { pcRefreshDirty(); pcUpdateRestoreButtons(); };
  box.onchange = () => { pcRefreshDirty(); pcUpdateRestoreButtons(); };
  pcSetDirty(false);
  pcUpdateRestoreButtons();
}

/* 收集全部控件当前值（section/file 跳过）作为快照 */
function pcSnapshotValues() {
  const schema = editingPluginSchema;
  const out = {};
  if (!schema || !Array.isArray(schema.items)) return out;
  schema.items.forEach((item, index) => {
    if (item.type === "file" || item.type === "section") return;
    const v = pcControlValue(item, index);
    if (v !== undefined) out[item.key] = JSON.stringify(v);
  });
  return out;
}

/* 按值对比刷新脏标记：有任一字段 ≠ 初始快照，或存在待上传文件 → 脏 */
function pcRefreshDirty() {
  if (!pcInitialValues) return;
  const cur = pcSnapshotValues();
  let dirty = Object.keys(editingPluginPendingFiles || {}).length > 0;
  for (const k in pcInitialValues) {
    if (pcInitialValues[k] !== cur[k]) { dirty = true; break; }
  }
  pcSetDirty(dirty);
}

function pcRenderRow(item, index) {
  const id = `plugin-config-${index}`;
  const label = item.label || item.key;
  const searchText = `${label} ${item.key} ${item.desc || ""}`.toLowerCase();
  const keyTag = item.show_key ? `<span class="pc-key">(${esc(item.key)})</span>` : "";
  const obvious = item.obvious_hint ? `<span class="pc-obvious" title="${esc(t("subplugins.config_obvious_hint"))}">‼️</span>` : "";
  let ctrl = "";
  if (item.type === "switch") {
    ctrl = `<div class="switch"><input type="checkbox" id="${id}" ${item.val ? "checked" : ""}>` +
      `<label class="track" for="${id}"></label></div>`;
  } else if (item.type === "number") {
    if (item.min != null && item.max != null) {
      // 滑块 + 数字框联动：加粗药丸轨道 + 拖拽数值气泡（气泡文案/位置由 pcSliderSync 写入 --fill 驱动）
      ctrl = `<div class="pc-slider">` +
        `<div class="pc-slider-track-wrap">` +
        `<input type="range" id="${id}-range" min="${esc(item.min)}" max="${esc(item.max)}" step="${esc(item.step || 1)}" value="${esc(item.val)}" oninput="pcSliderSync(this)">` +
        `<span class="pc-slider-bubble" aria-hidden="true"></span>` +
        `</div>` +
        `<input type="number" id="${id}" value="${esc(item.val)}" onchange="pcSliderSync(this)">` +
        `</div>`;
    } else {
      ctrl = `<input type="number" id="${id}" value="${esc(item.val)}">`;
    }
  } else if (item.type === "select") {
    /* select 字段使用自定义下拉组件 .lumen-select 替代原生 <select>。
       options 已被后端 configform.py 规范化为 [{value, label}]；
       兼容旧 schema 里可能残留的纯值列表 [1, 2, 3]。 */
    const rawOpts = Array.isArray(item.options) ? item.options : [];
    const opts = rawOpts.map((o) => {
      if (o !== null && typeof o === "object" && "value" in o) {
        return { value: String(o.value), label: String(o.label != null ? o.label : o.value) };
      }
      return { value: String(o), label: String(o) };
    });
    ctrl = buildSelect(id, opts, String(item.val), t("common.search"));
  } else if (item.type === "multiselect") {
    // 多选复选框组：data-value 存 JSON 序列化的原始值（保留类型）
    const opts = Array.isArray(item.options) ? item.options : [];
    ctrl = `<div class="pc-multi" id="${id}">` + opts.map((o) => {
      const v = o !== null && typeof o === "object" && "value" in o ? o.value : o;
      const lb = o !== null && typeof o === "object" && "label" in o ? o.label : String(o);
      const checked = Array.isArray(item.val) && item.val.some((x) => String(x) === String(v));
      return `<label class="pc-multi-item"><input type="checkbox" data-value="${esc(JSON.stringify(v))}" ${checked ? "checked" : ""}>${esc(String(lb))}</label>`;
    }).join("") + `</div>`;
  } else if (item.type === "array") {
    // chips 列表编辑器：逐项增删 + 批量导入（按行解析）
    const val = Array.isArray(item.val) ? item.val : [];
    ctrl = `<div class="pc-array">` +
      `<div class="pc-array-chips" id="${id}-chips"></div>` +
      `<div class="pc-array-add">` +
      `<div class="pc-array-add-input">` +
      `<input type="text" id="${id}-add" placeholder="${esc(t("subplugins.config_array_add_ph"))}" onkeydown="if(event.key==='Enter'){event.preventDefault();pcArrayAdd(${index})}">` +
      `<button type="button" class="pc-array-add-btn" onclick="pcArrayAdd(${index})" title="${esc(t("subplugins.config_array_add_btn"))}">${PC_PLUS_SVG}</button>` +
      `</div>` +
      `<button type="button" class="pc-array-batch-btn" id="${id}-batch-btn" onclick="pcArrayBatchToggle(${index})">${PC_LIST_SVG}<span>${esc(t("subplugins.config_batch_import"))}</span></button>` +
      `</div>` +
      `<div class="pc-array-batch-wrap" id="${id}-batch-wrap">` +
      `<textarea id="${id}-batch" class="pc-array-batch" placeholder="${esc(t("subplugins.config_batch_ph"))}"></textarea>` +
      `<div style="margin-top:8px;display:flex;gap:8px;justify-content:flex-end">` +
      `<button type="button" class="btn small" onclick="pcArrayBatchApply(${index})">${esc(t("subplugins.config_batch_apply"))}</button>` +
      `</div></div>` +
      `<input type="hidden" id="${id}" value="${esc(JSON.stringify(val))}">` +
      `</div>`;
  } else if (item.type === "textarea") {
    ctrl = `<div class="pc-textarea-wrap">` +
      `<textarea id="${id}" rows="4">${esc(item.val)}</textarea>` +
      `<button type="button" class="pc-fullscreen-btn" onclick="pcOpenEditor(${index})" title="${esc(t("subplugins.config_editor_title"))}">${PC_EXPAND_SVG}</button>` +
      `</div>`;
  } else if (item.type === "file") {
    // 成员面板：upload_url 指向成员本机，网关无法代传文件——只读提示
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      const hasVal = !!(item.val && String(item.val).trim());
      ctrl =
        `<div class="file-upload-preview" ` +
        `style="min-height:56px;display:flex;align-items:center;justify-content:center;gap:8px;padding:10px 14px;` +
        `border:1px dashed var(--divider);border-radius:var(--radius-sm);background:var(--input-bg);` +
        `font-size:.85rem;color:var(--muted);cursor:not-allowed">` +
        `<span class="file-upload-hint">${hasVal ? esc(String(item.val)) : esc(t("subplugins.config_file_remote_disabled"))}</span></div>`;
    } else {
      const accept = esc(item.accept || "image/*");
      const uploadUrl = esc(item.upload_url || "");
      const key = esc(item.key);
      const hasVal = !!(item.val && String(item.val).trim());
      const hint = hasVal ? esc(String(item.val)) : "点击选择图片上传";
      ctrl =
        `<div id="${id}-preview" class="file-upload-preview" ` +
        `style="min-height:56px;display:flex;align-items:center;justify-content:center;gap:8px;padding:10px 14px;` +
        `border:1px dashed var(--divider);border-radius:var(--radius-sm);background:var(--input-bg);cursor:pointer;` +
        `font-size:.85rem;color:var(--muted);transition:border-color .18s,background .18s" ` +
        `onclick="document.getElementById('${id}').click()" ` +
        `onmouseover="this.style.borderColor='var(--accent)'" ` +
        `onmouseout="this.style.borderColor='var(--divider)'">` +
        `<span class="file-upload-hint">${hint}</span></div>` +
        `<input type="file" id="${id}" accept="${accept}" data-upload-url="${uploadUrl}" data-key="${key}" ` +
        `data-preview-id="${id}-preview" style="display:none">`;
    }
  } else {
    // text：secret=True 渲染为密码框 + 明文切换
    const inputType = item.secret ? "password" : "text";
    if (item.secret) {
      ctrl = `<div class="pc-secret">` +
        `<input type="${inputType}" id="${id}" value="${esc(item.val)}" autocomplete="new-password">` +
        `<button type="button" class="pc-eye" onclick="pcToggleSecret(this)" title="${esc(t("subplugins.config_secret_toggle"))}">${PC_EYE_SVG}</button>` +
        `</div>`;
    } else {
      ctrl = `<input type="${inputType}" id="${id}" value="${esc(item.val)}">`;
    }
  }
  const restore = `<button type="button" class="pc-restore" id="${id}-restore" onclick="pcRestoreDefault(${index})" title="${esc(t("subplugins.config_restore_default"))}">${PC_RESTORE_SVG}</button>`;
  return `<div class="pc-row" data-search="${esc(searchText)}" data-pc-index="${index}">` +
    `<div class="pc-info"><div class="pc-name">${esc(label)}${keyTag}${obvious}</div>` +
    (item.desc ? `<div class="pc-hint">${esc(item.desc)}</div>` : "") + `</div>` +
    `<div class="pc-ctrl"><div class="pc-ctrl-inner">${ctrl}</div>${restore}</div>` +
    `</div>`;
}

/* 按 schema 类型读取控件当前值（保留原始类型：select/multiselect 映射回 option 原值） */
function pcControlValue(item, index) {
  const el = document.getElementById(`plugin-config-${index}`);
  if (!el) return undefined;
  if (item.type === "switch") return el.checked;
  if (item.type === "number") return Number(el.value) || 0;
  if (item.type === "select") {
    const raw = el.value;
    const opts = Array.isArray(item.options) ? item.options : [];
    const found = opts.find((o) =>
      o !== null && typeof o === "object" ? String(o.value) === String(raw) : String(o) === String(raw));
    if (found === undefined) return raw;
    return typeof found === "object" ? found.value : found;
  }
  if (item.type === "multiselect") {
    return Array.from(el.querySelectorAll("input:checked")).map((c) => {
      try { return JSON.parse(c.dataset.value); } catch (e) { return c.dataset.value; }
    });
  }
  if (item.type === "array") return pcArrayGet(index);
  return el.value;
}

/* 按 schema 类型把控件值设为指定值（用于恢复默认） */
function pcSetControlValue(item, index, value) {
  const el = document.getElementById(`plugin-config-${index}`);
  if (!el) return;
  if (item.type === "switch") {
    el.checked = !!value;
  } else if (item.type === "number") {
    el.value = value;
    const range = document.getElementById(`plugin-config-${index}-range`);
    if (range) {
      range.value = value;
      pcSliderSync(range); // 同步轨道填充与数值气泡
    }
  } else if (item.type === "select") {
    const host = el.closest(".lumen-select");
    if (host) {
      const opts = Array.isArray(item.options) ? item.options : [];
      const found = opts.find((o) =>
        o !== null && typeof o === "object" ? String(o.value) === String(value) : String(o) === String(value));
      const label = found === undefined ? String(value)
        : typeof found === "object" ? String(found.label != null ? found.label : found.value) : String(found);
      selectOption(host, String(value), label);
    }
  } else if (item.type === "multiselect") {
    el.querySelectorAll("input").forEach((c) => {
      let v;
      try { v = JSON.parse(c.dataset.value); } catch (e) { v = c.dataset.value; }
      c.checked = Array.isArray(value) && value.some((x) => String(x) === String(v));
    });
  } else if (item.type === "array") {
    pcArraySet(index, Array.isArray(value) ? value : []);
  } else {
    el.value = value == null ? "" : String(value);
  }
}

function pcValueEquals(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

/* 刷新全部"恢复默认"按钮可见性：当前值 ≠ 默认值时显示 */
function pcUpdateRestoreButtons() {
  const schema = editingPluginSchema;
  if (!schema || !Array.isArray(schema.items)) return;
  schema.items.forEach((item, index) => {
    if (item.type === "section" || item.type === "file" || item.default === undefined) return;
    const btn = document.getElementById(`plugin-config-${index}-restore`);
    if (!btn) return;
    const cur = pcControlValue(item, index);
    btn.classList.toggle("show", cur !== undefined && !pcValueEquals(cur, item.default));
  });
}

function pcRestoreDefault(index) {
  const schema = editingPluginSchema;
  if (!schema || !schema.items[index]) return;
  const item = schema.items[index];
  pcSetControlValue(item, index, item.default);
  pcRefreshDirty();
  pcUpdateRestoreButtons();
}

async function pcResetAll() {
  const schema = editingPluginSchema;
  if (!schema || !Array.isArray(schema.items)) return;
  if (!await customConfirm(t("subplugins.config_reset_all_confirm"))) return;
  schema.items.forEach((item, index) => {
    if (item.type === "section" || item.type === "file" || item.default === undefined) return;
    pcSetControlValue(item, index, item.default);
  });
  pcRefreshDirty();
  pcUpdateRestoreButtons();
}

function pcSetDirty(dirty) {
  pcDirty = dirty;
  const badge = document.getElementById("pc-dirty-badge");
  if (badge) badge.style.display = dirty ? "" : "none";
}

/* 搜索过滤：按 key/label/desc 模糊匹配；无命中行的分组整组隐藏；
   搜索时强制展开全部分组并显示命中计数 */
function pcFilterItems() {
  const box = document.getElementById("plugin-config-body");
  const input = document.getElementById("pc-search");
  if (!box || !input) return;
  const q = (input.value || "").toLowerCase().trim();
  // has-value 驱动清除按钮/快捷键提示的显隐（CSS 过渡接管，不再直接改 style.display）
  const wrap = document.getElementById("pc-search-wrap");
  if (wrap) wrap.classList.toggle("has-value", !!q);
  box.classList.toggle("pc-filtering", !!q);
  let hits = 0;
  box.querySelectorAll(".pc-row").forEach((row) => {
    const show = !q || (row.dataset.search || "").includes(q);
    row.style.display = show ? "" : "none";
    if (show && q) hits++;
  });
  box.querySelectorAll(".pc-section").forEach((sec) => {
    const visible = Array.from(sec.querySelectorAll(".pc-row")).some((r) => r.style.display !== "none");
    sec.style.display = visible ? "" : "none";
  });
  const countEl = document.getElementById("pc-match-count");
  if (countEl) countEl.textContent = q ? t("subplugins.config_matches", { n: hits }) : "";
  const any = Array.from(box.querySelectorAll(".pc-row")).some((r) => r.style.display !== "none");
  let emptyEl = box.querySelector(".pc-no-results");
  if (q && !any) {
    if (!emptyEl) {
      emptyEl = document.createElement("div");
      emptyEl.className = "empty-state pc-no-results";
      box.appendChild(emptyEl);
    }
    emptyEl.textContent = t("subplugins.config_no_results");
  } else if (emptyEl) {
    emptyEl.remove();
  }
}

/* 清空搜索框并恢复列表 */
function pcClearSearch() {
  const input = document.getElementById("pc-search");
  if (!input) return;
  input.value = "";
  pcFilterItems();
  input.focus();
}

/* 分组折叠/展开 */
function pcToggleSection(head) {
  const sec = head && head.closest(".pc-section");
  if (sec) sec.classList.toggle("collapsed");
}

/* 带未保存拦截的关闭 */
async function pcRequestClose() {
  if (pcDirty && !await customConfirm(t("subplugins.config_close_confirm"))) return;
  closeModal("plugin-config-modal");
}

function pcMaskClick(ev) {
  if (ev.target === ev.currentTarget) pcRequestClose();
}

/* secret 明文/密文切换 */
function pcToggleSecret(btn) {
  const input = btn.parentElement.querySelector("input");
  if (!input) return;
  const show = input.type === "password";
  input.type = show ? "text" : "password";
  btn.innerHTML = show ? PC_EYE_OFF_SVG : PC_EYE_SVG;
}

/* 滑块 ↔ 数字框联动 + 轨道填充/数值气泡刷新
   --fill 百分比同时驱动 WebKit 轨道渐变填充与气泡水平定位；
   之前从未写入 --fill，WebKit 下轨道填充一直是 0%（Firefox 走 -moz-range-progress 不受影响）。 */
function pcSliderSync(el) {
  const index = el.id.replace("plugin-config-", "").replace("-range", "");
  const num = document.getElementById(`plugin-config-${index}`);
  const range = document.getElementById(`plugin-config-${index}-range`);
  if (el.type === "range" && num) num.value = el.value;
  if (el.type === "number" && range) range.value = el.value;
  if (!range) return;
  const min = Number(range.min), max = Number(range.max);
  const v = Number(range.value);
  const pct = max > min ? Math.min(1, Math.max(0, (v - min) / (max - min))) : 0;
  const fill = (pct * 100).toFixed(2) + "%";
  range.style.setProperty("--fill", fill);
  const bubble = range.parentElement ? range.parentElement.querySelector(".pc-slider-bubble") : null;
  if (bubble) {
    bubble.textContent = Number.isFinite(v) ? v.toLocaleString() : "";
    bubble.style.setProperty("--fill", fill);
  }
}

/* 数组字段：chips 读写 */
function pcArrayGet(index) {
  const el = document.getElementById(`plugin-config-${index}`);
  if (!el) return [];
  try { return JSON.parse(el.value || "[]"); } catch (e) { return []; }
}

function pcArraySet(index, arr) {
  const el = document.getElementById(`plugin-config-${index}`);
  if (el) el.value = JSON.stringify(arr);
  pcRenderArrayChips(index);
  pcRefreshDirty();
  pcUpdateRestoreButtons();
}

function pcRenderArrayChips(index) {
  const chipsEl = document.getElementById(`plugin-config-${index}-chips`);
  if (!chipsEl) return;
  const arr = pcArrayGet(index);
  chipsEl.innerHTML = arr.map((v, i) =>
    `<span class="pc-array-chip"><span title="${esc(String(v))}">${esc(String(v))}</span>` +
    `<button type="button" onclick="pcArrayRemove(${index},${i})">✕</button></span>`
  ).join("");
}

function pcArrayAdd(index) {
  const input = document.getElementById(`plugin-config-${index}-add`);
  if (!input) return;
  const v = (input.value || "").trim();
  if (!v) return;
  const arr = pcArrayGet(index);
  if (!arr.some((x) => String(x) === v)) arr.push(v);
  input.value = "";
  pcArraySet(index, arr);
}

function pcArrayRemove(index, i) {
  const arr = pcArrayGet(index);
  arr.splice(i, 1);
  pcArraySet(index, arr);
}

function pcArrayBatchToggle(index) {
  const wrap = document.getElementById(`plugin-config-${index}-batch-wrap`);
  const btn = document.getElementById(`plugin-config-${index}-batch-btn`);
  if (wrap) {
    const show = wrap.classList.toggle("show");
    if (btn) btn.classList.toggle("active", show);
    const ta = document.getElementById(`plugin-config-${index}-batch`);
    if (show && ta) ta.focus();
  }
}

function pcArrayBatchApply(index) {
  const ta = document.getElementById(`plugin-config-${index}-batch`);
  const wrap = document.getElementById(`plugin-config-${index}-batch-wrap`);
  const btn = document.getElementById(`plugin-config-${index}-batch-btn`);
  if (!ta) return;
  const lines = (ta.value || "").split("\n").map((s) => s.trim()).filter(Boolean);
  if (wrap) wrap.classList.remove("show");
  if (btn) btn.classList.remove("active");
  if (!lines.length) return;
  const arr = pcArrayGet(index);
  lines.forEach((ln) => { if (!arr.some((x) => String(x) === ln)) arr.push(ln); });
  ta.value = "";
  pcArraySet(index, arr);
}

/* textarea 全屏编辑 */
function pcOpenEditor(index) {
  const schema = editingPluginSchema;
  const item = schema && schema.items ? schema.items[index] : null;
  const el = document.getElementById(`plugin-config-${index}`);
  if (!item || !el) return;
  pcEditorSourceId = `plugin-config-${index}`;
  document.getElementById("pc-editor-title").textContent =
    t("subplugins.config_editor_title") + " · " + (item.label || item.key);
  document.getElementById("pc-editor-textarea").value = el.value;
  document.getElementById("pc-editor-modal").classList.add("show");
}

function pcEditorApply() {
  const el = document.getElementById(pcEditorSourceId);
  if (el) el.value = document.getElementById("pc-editor-textarea").value;
  closeModal("pc-editor-modal");
  pcRefreshDirty();
  pcUpdateRestoreButtons();
}

/* Ctrl/Cmd+S 快捷保存（配置弹窗打开时） */
document.addEventListener("keydown", (e) => {
  const modal = document.getElementById("plugin-config-modal");
  const modalOpen = modal && modal.classList.contains("show");
  if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) {
    if (modalOpen) {
      e.preventDefault();
      savePluginConfig();
    }
    return;
  }
  if (!modalOpen) return;
  const search = document.getElementById("pc-search");
  if (!search) return;
  const tag = (document.activeElement && document.activeElement.tagName) || "";
  // “/” 快速聚焦搜索（输入类控件内不拦截）；Esc 在搜索框内优先清空而非关弹窗
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(tag) && !e.ctrlKey && !e.metaKey && !e.altKey) {
    e.preventDefault();
    search.focus();
    search.select();
  } else if (e.key === "Escape" && document.activeElement === search && search.value) {
    e.preventDefault();
    pcClearSearch();
  }
});

async function openPluginConfig(name) {
  editingPluginConfig = name;
  editingPluginSchema = null;
  editingPluginPendingFiles = {}; // 清空暂存文件
  pcInitialValues = null;         // 清空旧快照（加载失败时不误用上一个插件的快照）
  pcSetDirty(false);
  const searchEl = document.getElementById("pc-search");
  if (searchEl) searchEl.value = "";
  const searchWrap = document.getElementById("pc-search-wrap");
  if (searchWrap) searchWrap.classList.remove("has-value");
  const matchCount = document.getElementById("pc-match-count");
  if (matchCount) matchCount.textContent = "";
  document.getElementById("plugin-config-title").textContent = name + t("subplugins.config_title_suffix");
  document.getElementById("plugin-config-body").innerHTML = '<div class="empty-state">' + esc(t("subplugins.config_loading")) + '</div>';
  document.getElementById("plugin-config-modal").classList.add("show");
  // 成员面板：schema 经 subplugin.config.get 快照取回（file 项渲染时禁用）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      const schema = await clusterRemoteLoadPluginConfig(name);
      if (editingPluginConfig !== name) return;
      if (!schema) {
        document.getElementById("plugin-config-body").innerHTML =
          `<div class="empty-state error">${esc(t("subplugins.config_no_config"))}</div>`;
        return;
      }
      editingPluginSchema = schema;
      renderPluginConfig(schema);
    } catch (e) {
      document.getElementById("plugin-config-body").innerHTML =
        `<div class="empty-state error">${esc(t("subplugins.config_load_failed", { error: e.message }))}</div>`;
    }
    return;
  }
  try {
    const { data: schema } = await api("GET", "/api/plugins/config/" + encodeURIComponent(name));
    if (editingPluginConfig !== name) return;
    editingPluginSchema = schema;
    renderPluginConfig(schema);
  } catch (e) {
    document.getElementById("plugin-config-body").innerHTML =
      `<div class="empty-state error">${esc(t("subplugins.config_load_failed", { error: e.message }))}</div>`;
  }
}

let savePluginConfigInflight = false; // 防重复提交：保存/上传进行中忽略再次点击
async function savePluginConfig() {
  if (savePluginConfigInflight) return;
  const name = editingPluginConfig;
  const schema = editingPluginSchema;
  if (!name || !schema || !Array.isArray(schema.items)) return;
  savePluginConfigInflight = true;
  // 收集普通配置字段（file/section 类型跳过，file 由独立端点处理）
  const body = {};
  schema.items.forEach((item, index) => {
    if (item.type === "file" || item.type === "section") return;
    const value = pcControlValue(item, index);
    if (value !== undefined) body[item.key] = value;
  });
  try {
    // 成员面板：写目标成员（file 项已在渲染层禁用，无暂存文件）；成功后全局应用（排除自身）
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      const ok = await clusterRemoteSavePluginConfig(name, body);
      if (ok) {
        pcSetDirty(false);
        closeModal("plugin-config-modal");
        await clusterSyncWrite("subplugin.config.set", { name, values: body }, name, { exclude: [clusterPanelMember()] });
      }
      return;
    }
    // 1) 先保存普通配置字段（file/section 类型跳过，file 由独立端点处理）
    const res = await api("POST", "/api/plugins/config/" + encodeURIComponent(name), body);

    // 2) 上传暂存的文件（用户点了保存才真正提交，取消则丢弃）
    const pendingKeys = Object.keys(editingPluginPendingFiles);
    if (pendingKeys.length) {
      toast(t("subplugins.uploading_files") || "正在上传文件…");
      for (const itemKey of pendingKeys) {
        const file = editingPluginPendingFiles[itemKey];
        // 从 schema 找到该 key 对应的 upload_url
        const fileItem = schema.items.find((it) => it.key === itemKey && it.type === "file");
        const uploadUrl = fileItem ? fileItem.upload_url : "";
        if (!uploadUrl) continue;
        // 上传端点必须同源：upload_url 来自子插件 schema，外链会把 token 发给第三方
        const resolved = new URL(uploadUrl, location.href);
        if (resolved.origin !== location.origin) {
          toast(t("subplugins.upload_url_rejected", { url: uploadUrl }), true);
          return;
        }
        const form = new FormData();
        form.append("file", file);
        const token = localStorage.getItem("lumen_token") || "";
        const resp = await fetch(resolved.pathname + resolved.search, {
          method: "POST",
          headers: token ? { Authorization: "Bearer " + token } : {},
          body: form,
        });
        const data = await resp.json().catch(() => ({}));
        if (data.code !== 200 || (data.data && data.data.ok === false)) {
          const msg = (data.data && data.data.msg) || data.msg || "文件上传失败";
          toast(msg, true);
          return; // 上传失败不关闭弹窗，让用户重试
        }
      }
      editingPluginPendingFiles = {};
    }

    toast(res.msg || t("subplugins.config_save_success"));
    pcSetDirty(false);
    closeModal("plugin-config-modal");
    if (typeof clusterSyncWrite === "function") await clusterSyncWrite("subplugin.config.set", { name, values: body }, name);  // B3 全局应用通道
  } catch (e) { toast(t("subplugins.config_save_failed", { error: e.message }), true); }
  finally { savePluginConfigInflight = false; }
}

// 文件配置项：选择文件后只做本地预览，暂存 File 对象，等保存按钮才上传
function handlePluginConfigFileChange(inputEl) {
  const file = inputEl.files && inputEl.files[0];
  if (!file) return;
  const previewEl = document.getElementById(inputEl.dataset.previewId);
  const key = inputEl.dataset.key;
  // 暂存 File 对象：点保存才上传，点取消则丢弃
  editingPluginPendingFiles[key] = file;
  pcRefreshDirty(); // 选择文件即视为有未保存更改
  // 本地预览（不上传）
  if (previewEl) {
    // 覆盖前释放上一张预览图的 blob URL，防重复选择时内存泄漏
    const prevImg = previewEl.querySelector("img[data-blob-src]");
    if (prevImg) {
      try { URL.revokeObjectURL(prevImg.dataset.blobSrc); } catch (e) {}
    }
    if (file.type.startsWith("image/")) {
      const url = URL.createObjectURL(file);
      previewEl.innerHTML = `<img src="${url}" data-blob-src="${url}" style="max-width:100%;max-height:80px;border-radius:6px;object-fit:contain">`;
    } else {
      previewEl.innerHTML = `<span class="file-upload-hint">${esc(file.name)}</span>`;
    }
  }
  inputEl.value = ""; // 重置以允许重复选择同一文件
}

// 绑定 file input 的 change 事件（使用事件委托）
document.addEventListener("change", (e) => {
  if (e.target && e.target.type === "file" && e.target.dataset.uploadUrl !== undefined && e.target.dataset.key) {
    handlePluginConfigFileChange(e.target);
  }
});


const RULE_EVENT_TYPES = [
  { value: "group.member_join", labelKey: "rules.event_types.group_join" },
  { value: "group.member_leave", labelKey: "rules.event_types.group_leave" },
  { value: "server.player_join", labelKey: "rules.event_types.player_join" },
  { value: "server.player_left", labelKey: "rules.event_types.player_left" },
  { value: "server.player_chat", labelKey: "rules.event_types.player_chat" },
];
const RULE_ACTION_TYPES = [
  { value: "replyText", labelKey: "rules.action_types.reply_text" },
  { value: "replyAtText", labelKey: "rules.action_types.reply_at_text" },
  { value: "replyImage", labelKey: "rules.action_types.reply_image" },
  { value: "deleteMessage", labelKey: "rules.action_types.recall" },
  { value: "muteUser", labelKey: "rules.action_types.mute" },
  { value: "executeCommand", labelKey: "rules.action_types.runcmd" },
  { value: "callPluginCommand", labelKey: "rules.action_types.plugin" },
];
/* 每种动作的说明与参数输入提示：小白不看文档也能明白参数填什么 */
const RULE_ACTION_META = {
  replyText: { descKey: "rules.action_descs.reply_text", phKey: "rules.action_params_placeholders.reply_text" },
  replyAtText: { descKey: "rules.action_descs.reply_at_text", phKey: "rules.action_params_placeholders.reply_at_text" },
  replyImage: { descKey: "rules.action_descs.reply_image", phKey: "rules.action_params_placeholders.reply_image" },
  deleteMessage: { descKey: "rules.action_descs.delete_message", phKey: "rules.action_params_placeholders.delete_message" },
  muteUser: { descKey: "rules.action_descs.mute_user", phKey: "rules.action_params_placeholders.mute_user" },
  executeCommand: { descKey: "rules.action_descs.execute_command", phKey: "rules.action_params_placeholders.execute_command" },
  callPluginCommand: { descKey: "rules.action_descs.call_plugin_command", phKey: "rules.action_params_placeholders.call_plugin_command" },
};
/* userRole 条件的可选身份（后端比较值） */
const RULE_ROLE_OPTIONS = [
  { value: "owner", labelKey: "rules.condition_roles.owner" },
  { value: "admin", labelKey: "rules.condition_roles.admin" },
  { value: "member", labelKey: "rules.condition_roles.member" },
];
/* 各条件字段的一行说明 + 比较值输入提示 */
const RULE_CONDITION_META = {
  userRole: { hintKey: "rules.condition_field_hints.user_role", phKey: "rules.condition_value_placeholders.user_role" },
  userId: { hintKey: "rules.condition_field_hints.user_id", phKey: "rules.condition_value_placeholders.user_id" },
  groupId: { hintKey: "rules.condition_field_hints.group_id", phKey: "rules.condition_value_placeholders.group_id" },
};
const RULE_CONDITION_FIELDS = [
  { value: "userRole", labelKey: "rules.condition_fields.user_id" },
  { value: "userId", labelKey: "rules.condition_fields.qq" },
  { value: "groupId", labelKey: "rules.condition_fields.group_id" },
];
const RULE_CONDITION_OPERATORS = [
  { value: "==", labelKey: "rules.condition_operators.eq" },
  { value: "!=", labelKey: "rules.condition_operators.ne" },
  { value: "includes", labelKey: "rules.condition_operators.contains" },
  { value: "matches", labelKey: "rules.condition_operators.regex" },
];
const RULE_PATTERN_PRESETS = [
  { labelKey: "rules.pattern_presets.exact_query", value: "^查服$" },
  { labelKey: "rules.pattern_presets.exact_word", value: "^关键词$" },
  { labelKey: "rules.pattern_presets.contains_word", value: "关键词" },
  { labelKey: "rules.pattern_presets.starts_with", value: "^你好" },
  { labelKey: "rules.pattern_presets.bind_whitelist", value: "^绑定(.+)$" },
  { labelKey: "rules.pattern_presets.number_cmd", value: "^#(\\d+)$" },
];
/* 完整规则模板：选择后自动填入整条规则（触发方式/关键词/条件/动作），
   文案（规则名/动作参数）经 i18n key 渲染，随界面语言变化 */
const RULE_TEMPLATES = [
  { value: "keyword_reply", labelKey: "rules.templates.keyword_reply" },
  { value: "welcome", labelKey: "rules.templates.welcome" },
  { value: "leave_notice", labelKey: "rules.templates.leave_notice" },
  { value: "player_join", labelKey: "rules.templates.player_join" },
  { value: "admin_cmd", labelKey: "rules.templates.admin_cmd" },
  { value: "server_status", labelKey: "rules.templates.server_status" },
  { value: "banned_word", labelKey: "rules.templates.banned_word" },
];
const RULE_TEMPLATE_DATA = {
  keyword_reply: {
    nameKey: "rules.templates.keyword_reply",
    triggerType: "message", pattern: "^你好$", flags: "i", eventType: "",
    conditions: [],
    actions: [{ type: "replyText", paramsKey: "rules.templates.keyword_reply_params" }],
    block: true,
  },
  welcome: {
    nameKey: "rules.templates.welcome",
    triggerType: "event", pattern: "", flags: "", eventType: "group.member_join",
    conditions: [],
    actions: [{ type: "replyAtText", paramsKey: "rules.templates.welcome_params" }],
    block: false,
  },
  leave_notice: {
    nameKey: "rules.templates.leave_notice",
    triggerType: "event", pattern: "", flags: "", eventType: "group.member_leave",
    conditions: [],
    actions: [{ type: "replyText", paramsKey: "rules.templates.leave_notice_params" }],
    block: false,
  },
  player_join: {
    nameKey: "rules.templates.player_join",
    triggerType: "event", pattern: "", flags: "", eventType: "server.player_join",
    conditions: [],
    actions: [{ type: "replyText", paramsKey: "rules.templates.player_join_params" }],
    block: false,
  },
  admin_cmd: {
    nameKey: "rules.templates.admin_cmd",
    triggerType: "message", pattern: "^执行(.+)$", flags: "", eventType: "",
    conditions: [{ field: "userRole", operator: "==", value: "admin" }],
    actions: [
      { type: "executeCommand", paramsKey: "rules.templates.admin_cmd_params" },
      { type: "replyText", paramsKey: "rules.templates.admin_cmd_reply_params" },
    ],
    block: true,
  },
  server_status: {
    nameKey: "rules.templates.server_status",
    triggerType: "message", pattern: "^查服$", flags: "i", eventType: "",
    conditions: [],
    actions: [
      { type: "executeCommand", params: "list" },
      { type: "replyText", paramsKey: "rules.templates.server_status_params" },
    ],
    block: true,
  },
  banned_word: {
    nameKey: "rules.templates.banned_word",
    triggerType: "message", pattern: "违禁词", flags: "i", eventType: "",
    conditions: [],
    actions: [
      { type: "deleteMessage", params: "" },
      { type: "muteUser", params: "600" },
      { type: "replyText", paramsKey: "rules.templates.banned_word_params" },
    ],
    block: true,
  },
};

function ruleOptions(arr) {
  return arr.map((e) => ({ value: e.value, label: t(e.labelKey) }));
}

let rulesEditorBound = false;

function buildSelect(id, options, current, placeholder) {
  const opts = options.map((o) => {
    const sel = o.value === current ? " selected" : "";
    const emptyCls = o.value === "" ? " empty" : "";
    return `<div class="ls-option${sel}${emptyCls}" data-value="${esc(o.value)}" data-label="${esc(o.label)}" onclick="onSelectOption(this)">${esc(o.label)}</div>`;
  }).join("");
  const cur = options.find((o) => o.value === current);
  const label = cur ? cur.label : (placeholder || t("common.search"));
  return `<div class="lumen-select" data-select="${id}">
    <div class="ls-trigger" onclick="toggleSelect(this.parentElement)">
      <span class="ls-label">${esc(label)}</span>
      <svg class="ls-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
    </div>
    <div class="ls-list">${opts}</div>
    <input type="hidden" id="${esc(id)}" value="${esc(current)}">
  </div>`;
}

function onSelectOption(optEl) {
  const host = optEl.closest(".lumen-select");
  const id = host.getAttribute("data-select");
  const value = optEl.dataset.value;
  const label = optEl.dataset.label;
  selectOption(host, value, label);
  // 子插件配置弹窗内的下拉：隐藏 input 改值不发原生 change 事件，需手动刷新脏标记
  if (id && id.indexOf("plugin-config-") === 0) {
    pcRefreshDirty();
    pcUpdateRestoreButtons();
  }
  if (id && id.indexOf("cf-") === 0) {
    applyConfigFieldVisibility();
    return;
  }
  if (id === "rule-preset" && value) {
    const input = document.getElementById("rule-pattern");
    if (input) input.value = value;
    setTimeout(() => {
      host.querySelector(".ls-label").textContent = t("rules.form.template_placeholder");
      host.querySelector('input[type="hidden"]').value = "";
      host.querySelectorAll(".ls-option").forEach((o) =>
        o.classList.toggle("selected", o.dataset.value === ""));
    }, 0);
    return;
  }
  if (id === "rule-template" && value) {
    // 完整规则模板：自动填入整条规则（名称/触发方式/关键词/条件/动作）
    applyRuleTemplate(value);
    setTimeout(() => {
      host.querySelector(".ls-label").textContent = t("rules.form.template_row_placeholder");
      host.querySelector('input[type="hidden"]').value = "";
      host.querySelectorAll(".ls-option").forEach((o) =>
        o.classList.toggle("selected", o.dataset.value === ""));
    }, 0);
    return;
  }
  // 动作类型切换：说明文字与输入区随类型变化（如回复图片出现上传按钮）
  if (id && id.startsWith("rule-action-type-")) {
    rerenderEditorLists({ conditions: collectEditorConditions(), actions: collectEditorActions() });
    return;
  }
  // 条件字段切换：userRole 显示身份下拉，其他字段显示文本输入
  if (id && id.startsWith("rule-cond-field-")) {
    rerenderEditorLists({ conditions: collectEditorConditions(), actions: collectEditorActions() });
  }
}

/* ---------- 自定义下拉：边界感知定位 ----------
   旧实现 absolute 向下展开，被弹窗 overflow 裁切也不自知：靠近弹窗底部时
   列表溢出可视区几十像素、撑大滚动区（Windows 经典滚动条一出现内容就横跳），
   用户还得手动滚动才能发现被藏起来的选项。
   新实现：打开时测量滚动容器 / 视口的上下可用空间，不够就上翻展开，
   高度按可用空间收缩，列表永远留在可视区内；弹窗滚动时实时重定位。 */
function findSelectScrollport(el) {
  let node = el.parentElement;
  while (node && node !== document.body) {
    const oy = getComputedStyle(node).overflowY;
    if (oy === "auto" || oy === "scroll") return node;
    node = node.parentElement;
  }
  return null;
}

let _openSelectState = null; // { host, scrollport, onScroll }

function updateSelectFade(list) {
  const scrollable = list.scrollHeight > list.clientHeight + 1;
  list.classList.toggle("can-up", scrollable && list.scrollTop > 2);
  list.classList.toggle("can-down", scrollable && list.scrollTop < list.scrollHeight - list.clientHeight - 2);
}

function positionOpenSelect(host) {
  const list = host.querySelector(".ls-list");
  if (!list) return;
  const tr = host.getBoundingClientRect();
  const port = _openSelectState && _openSelectState.scrollport
    ? _openSelectState.scrollport.getBoundingClientRect() : null;
  const topBound = port ? Math.max(port.top, 0) : 0;
  const bottomBound = port ? Math.min(port.bottom, window.innerHeight) : window.innerHeight;
  const gap = 6, footroom = 8;
  const spaceBelow = bottomBound - tr.bottom - gap - footroom;
  const spaceAbove = tr.top - topBound - gap - footroom;
  // 先解除高度限制测出内容自然高度，再按可用空间收缩
  list.style.maxHeight = "none";
  const natH = Math.min(list.scrollHeight, 260);
  const dropUp = spaceBelow < Math.min(natH, 160) && spaceAbove > spaceBelow;
  const avail = dropUp ? spaceAbove : spaceBelow;
  // 下限 110：极窄空间也强制保留可读高度，但比旧的 140 更不容易顶出视口
  list.style.maxHeight = Math.max(110, Math.min(natH, avail)) + "px";
  host.classList.toggle("drop-up", dropUp);
  const sel = list.querySelector(".ls-option.selected");
  if (sel) sel.scrollIntoView({ block: "nearest" });
  updateSelectFade(list);
}

function openSelect(host) {
  const scrollport = findSelectScrollport(host);
  _openSelectState = {
    host, scrollport,
    onScroll: () => {
      if (!host.classList.contains("open")) return;
      requestAnimationFrame(() => positionOpenSelect(host));
    },
  };
  host.classList.add("open");
  if (scrollport) scrollport.addEventListener("scroll", _openSelectState.onScroll, { passive: true });
  positionOpenSelect(host);
}

function closeSelect(host) {
  host.classList.remove("open", "drop-up");
  const list = host.querySelector(".ls-list");
  if (list) {
    list.classList.remove("can-up", "can-down");
    list.style.maxHeight = "";
  }
  if (_openSelectState && _openSelectState.host === host) {
    if (_openSelectState.scrollport && _openSelectState.onScroll)
      _openSelectState.scrollport.removeEventListener("scroll", _openSelectState.onScroll);
    _openSelectState = null;
  }
}

function closeAllSelects() {
  document.querySelectorAll(".lumen-select.open").forEach(closeSelect);
}

function toggleSelect(host) {
  const isOpen = host.classList.contains("open");
  closeAllSelects();
  if (!isOpen) openSelect(host);
}

function selectOption(host, value, label) {
  host.querySelector(".ls-label").textContent = label;
  host.querySelector('input[type="hidden"]').value = value;
  host.querySelectorAll(".ls-option").forEach((o) => {
    o.classList.toggle("selected", o.dataset.value === value);
    o.classList.toggle("empty", o.dataset.value === "" );
  });
  closeSelect(host);
}

/* 下拉列表自身滚动时刷新上下渐隐提示（scroll 不冒泡，用捕获） */
document.addEventListener("scroll", (e) => {
  const t = e.target;
  if (t && t.classList && t.classList.contains("ls-list")) updateSelectFade(t);
}, true);

/* 视口尺寸变化时直接收起（重开成本低，避免错位） */
window.addEventListener("resize", closeAllSelects);

document.addEventListener("click", (e) => {
  if (!e.target.closest(".lumen-select")) {
    closeAllSelects();
  }
});

/* 事件委托：处理原本以 esc 字符串拼接进 onclick 的按钮，避免 XSS */
document.addEventListener("click", (e) => {
  /* 子插件 ⋯ 更多菜单项：先于其它处理（菜单在卡片外层，不命中卡片选择器） */
  const spMenuItem = e.target.closest(".sp-menu-item[data-action]");
  if (spMenuItem) {
    const action = spMenuItem.dataset.action || "";
    const name = spMenuItem.dataset.name || "";
    closeSpMoreMenu();
    dispatchSpAction(action, name);
    return;
  }
  /* ⋯ 按钮本身：切换菜单开合；点击后立即 return，避免下方"点外部关闭"逻辑误关 */
  const spMoreBtn = e.target.closest(".sp-more-btn[data-name]");
  if (spMoreBtn) {
    toggleSpMoreMenu(spMoreBtn);
    return;
  }
  /* 子插件描述「展开」按钮：滑出浮层显示全文（不撑大卡片） */
  const spDescBtn = e.target.closest(".sp-desc-expand[data-sp-name]");
  if (spDescBtn) {
    toggleSpDescPopover(spDescBtn);
    return;
  }
  /* 点击菜单与按钮之外的任意位置：收起菜单 */
  if (spMoreMenuState) closeSpMoreMenu();
  if (spDescPopoverState) closeSpDescPopover();
  const pipBtn = e.target.closest(".pip-uninstall-btn");
  if (pipBtn) { pipUninstall(pipBtn.dataset.name || ""); return; }
  const wlBtn = e.target.closest(".wl-unbind-btn");
  if (wlBtn) { unbind(wlBtn.dataset.qid || ""); return; }
  const fileBtn = e.target.closest(".file-edit-btn");
  if (fileBtn) { openFileEditor(fileBtn.dataset.path || ""); return; }
  const customNavBtn = e.target.closest(".custom-nav-btn");
  if (customNavBtn) {
    nav(customNavBtn.dataset.page || "",
      customNavBtn.dataset.customUrl || "",
      customNavBtn.dataset.customTitle || "");
    return;
  }
  /* 子插件注册到底栏的自定义页面 tab：与侧栏按钮同构（data-* 属性驱动） */
  const customTabBtn = e.target.closest(".custom-tab-btn");
  if (customTabBtn) {
    nav(customTabBtn.dataset.page || "",
      customTabBtn.dataset.customUrl || "",
      customTabBtn.dataset.customTitle || "");
    return;
  }
  const customMoreBtn = e.target.closest(".custom-more-btn");
  if (customMoreBtn) {
    closeMoreSheet();
    nav(customMoreBtn.dataset.page || "",
      customMoreBtn.dataset.customUrl || "",
      customMoreBtn.dataset.customTitle || "");
    return;
  }
  /* 适配器卡片/弹窗：data-* 属性替代 onclick 字符串拼接 */
  const adapterGearBtn = e.target.closest(".adapter-gear[data-id]");
  if (adapterGearBtn) { openEditAdapterModal(adapterGearBtn.dataset.id || ""); return; }
  const adapterQrBtn = e.target.closest(".ae-qr-btn[data-id]");
  if (adapterQrBtn) { openQrBindModal(adapterQrBtn.dataset.id || ""); return; }
  const adapterDelBtn = e.target.closest(".adapter-delete-btn[data-id]");
  if (adapterDelBtn) { deleteAdapter(adapterDelBtn.dataset.id || ""); return; }
  /* 本地明文切换眼睛（登录页/配置页密码框，无 data-input-id）：切换输入框 type */
  const localEyeBtn = e.target.closest(".secret-eye:not([data-input-id])");
  if (localEyeBtn) { togglePwVisibility(localEyeBtn); return; }
  /* 适配器密钥眼睛（带 data-input-id）：明文经服务端 reveal 接口获取 */
  const secretEyeBtn = e.target.closest(".secret-eye[data-input-id]");
  if (secretEyeBtn) {
    toggleSecretReveal(secretEyeBtn,
      secretEyeBtn.dataset.inputId || "",
      secretEyeBtn.dataset.adapterId || "",
      secretEyeBtn.dataset.key || "");
    return;
  }
  /* 子插件卡片操作按钮：data-action + data-name 分发到原处理函数 */
  const spActionBtn = e.target.closest(".sp-action-btn[data-action]");
  if (spActionBtn) {
    dispatchSpAction(spActionBtn.dataset.action || "", spActionBtn.dataset.name || "");
    return;
  }
  /* 依赖补全弹窗按钮：方式选择（market/link/upload）+ 依赖类型 */
  const depsWayBtn = e.target.closest(".deps-way-btn[data-way]");
  if (depsWayBtn) {
    dispatchDepsWay(
      depsWayBtn.dataset.way || "",
      depsWayBtn.dataset.kind || "",
      depsWayBtn.dataset.dep || "",
      depsWayBtn.dataset.url || "",
      depsWayBtn
    );
    return;
  }
  /* 更新中心卡片：单独更新按钮 */
  const spuUpdateBtn = e.target.closest("[data-spu-update]");
  if (spuUpdateBtn) { updateSpuFromCard(spuUpdateBtn); return; }
  /* 市场卡片：更新按钮优先于安装按钮与卡片整体点击 */
  const marketUpdateBtn = e.target.closest(".market-update-btn[data-id]");
  if (marketUpdateBtn) { updateFromMarketCard(marketUpdateBtn.dataset.id || ""); return; }
  /* 市场卡片：安装按钮优先于卡片整体点击（原 stopPropagation 语义） */
  const marketInstallBtn = e.target.closest(".market-install-btn[data-id]");
  if (marketInstallBtn) { installMarketPlugin(marketInstallBtn.dataset.id || ""); return; }
  const marketVerBtn = e.target.closest(".market-ver-install-btn[data-id]");
  if (marketVerBtn) {
    installMarketPlugin(marketVerBtn.dataset.id || "", marketVerBtn.dataset.version || "");
    return;
  }
  /* 点赞按钮优先于卡片/弹窗整体点击 */
  const marketLikeBtn = e.target.closest(".market-like-btn[data-id]");
  if (marketLikeBtn) { toggleMarketLike(marketLikeBtn); return; }
  /* 市场更新弹窗：版本条目点击切换选中 */
  const marketVerItem = e.target.closest("#market-update-content .market-ver-item[data-version]");
  if (marketVerItem) { selectMarketVersion(marketVerItem.dataset.version || ""); return; }
  const marketCard = e.target.closest(".market-card[data-id]");
  if (marketCard) { openMarketDetail(marketCard.dataset.id || ""); return; }
});

/* 子插件启用开关：change 事件委托（原 onchange 拼接） */
document.addEventListener("change", (e) => {
  const spToggle = e.target.closest(".sp-toggle[data-name]");
  if (spToggle) toggleSubplugin(spToggle.dataset.name || "", spToggle.checked);
});

async function loadRules() {
  try {
    /* 双面板数据源（v2）：成员面板走 rpc rules.list */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      await clusterRemoteLoadRules();
      return;
    }
    const { data } = await api("GET", "/api/rules");
    rulesData = Array.isArray(data) ? data : [];
    renderRulesList();
    syncRulesJson();
  } catch (e) { toast(t("rules.load_failed", { error: e.message }), true); }
}

function syncRulesJson() {
  const ta = document.getElementById("rules-json");
  if (!ta) return;
  const text = JSON.stringify(rulesData, null, 4);
  ta.value = text;
  const code = document.getElementById("rules-code");
  if (code) code.innerHTML = highlightCode(text, "json");
}

function setRulesMode(mode) {
  rulesMode = mode;
  document.getElementById("seg-rules-gui").classList.toggle("active", mode === "gui");
  document.getElementById("seg-rules-json").classList.toggle("active", mode === "json");
  document.getElementById("rules-gui-wrap").style.display = mode === "gui" ? "block" : "none";
  document.getElementById("rules-json-wrap").style.display = mode === "json" ? "block" : "none";
  setEditorLive("rules-code-host", mode === "json");
  if (mode === "json") {
    syncRulesJson();
    if (!rulesEditorBound) {
      bindCodeEditor(
        "rules-code-host", "rules-code", "rules-json", "json",
        () => document.getElementById("rules-json").value,
        () => {},
      );
      rulesEditorBound = true;
    }
  }
  if (mode === "gui") {
    try {
      const ta = document.getElementById("rules-json");
      if (ta && ta.value.trim()) {
        const parsed = JSON.parse(ta.value);
        if (Array.isArray(parsed)) {
          rulesData = parsed;
          renderRulesList();
        }
      }
    } catch (e) {
      // JSON 解析失败时保留旧 rulesData，GUI 仍显示旧数据，用户切回 JSON 可继续修复
      toast(t("rules.json_parse_error"), true);
    }
  }
}

async function saveRules() {
  try {
    let rules;
    if (rulesMode === "json") {
      rules = JSON.parse(document.getElementById("rules-json").value);
      if (!Array.isArray(rules)) throw new Error(t("rules.must_be_array"));
      rulesData = rules;
    } else {
      rules = rulesData;
    }
    /* 成员面板：写走 rpc rules.save；主服面板：本地保存后询问全局应用 */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      const ok = await clusterRemoteSaveRules(rules);
      if (ok) {
        rulesData = rules;
        renderRulesList();
        syncRulesJson();
        /* 成员面板同样提供"应用到其余成员"（与主服面板口径一致；
           排除刚写入的成员，避免重复写） */
        if (typeof clusterSyncWrite === "function") {
          await clusterSyncWrite("rules.save", { rules }, t("nav.rules"),
            { exclude: [clusterPanelMember()] });
        }
      }
      return;
    }
    const res = await api("POST", "/api/rules", rules);
    toast(res.msg || t("rules.save_success"));
    rulesData = Array.isArray(res.data) ? res.data : rules;
    renderRulesList();
    syncRulesJson();
    /* 双面板轻融合（v2 B3）：本地保存成功后询问是否应用到全部在线成员 */
    if (typeof clusterSyncWrite === "function") {
      await clusterSyncWrite("rules.save", { rules }, t("nav.rules"));
    }
  } catch (e) { toast(t("rules.save_failed", { error: e.message }), true); }
}

/* ---------- 自动保存并热加载 ----------
   图形模式的每次改动（新增/编辑/复制/删除/排序）自动提交到后端并立即热加载，
   不再要求用户手动点「保存并热加载」。JSON 源码模式仍保留手动保存。 */
let _rulesAutoSaveTimer = null;

function scheduleRulesAutoSave() {
  if (rulesMode !== "gui") return;
  clearTimeout(_rulesAutoSaveTimer);
  _rulesAutoSaveTimer = setTimeout(() => {
    rulesAutoSaveNow(false).catch(() => {});
  }, 800);
}

/* silent=true：不弹成功提示（调用方自带提示语） */
async function rulesAutoSaveNow(silent) {
  if (rulesMode !== "gui") throw new Error("json mode");
  try {
    /* 成员面板：自动保存静默写成员（rpc），不弹全局应用询问（防高频打扰） */
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      await clusterRemoteSaveRules(rulesData);
      return;
    }
    const res = await api("POST", "/api/rules", rulesData);
    if (Array.isArray(res.data)) {
      rulesData = res.data;
      renderRulesList();
      syncRulesJson();
    }
    if (!silent) toast(t("rules.auto_saved"));
  } catch (e) {
    toast(t("rules.auto_save_failed", { error: e.message }), true);
    throw e;
  }
}


function renderRulesList() {
  const box = document.getElementById("rules-list");
  if (!box) return;
  if (!rulesData.length) {
    box.innerHTML = '<div class="empty-state">' + esc(t("rules.empty")) + '</div>';
    return;
  }
  box.innerHTML = rulesData.map((rule, idx) => {
    const enabled = rule.enabled !== false;
    const tag = enabled
      ? '<span class="tag green">' + esc(t("rules.status_enabled")) + '</span>'
      : '<span class="tag gray">' + esc(t("rules.status_disabled")) + '</span>';
    const isEvt = rule.triggerType === "event";
    const tt = isEvt ? t("rules.trigger_event") : t("rules.trigger_message");
    const patternText = rule.pattern
      ? `<code>${esc(rule.pattern)}</code>` + (rule.flags ? ` <span style="color:var(--muted);font-size:11px">/${rule.flags}/</span>` : "")
      : '<span style="color:var(--muted)">' + esc(t("rules.match_all")) + '</span>';
    const evtMatch = RULE_EVENT_TYPES.find((e) => e.value === rule.eventType);
    const evtLabel = isEvt
      ? (evtMatch ? t(evtMatch.labelKey) : (rule.eventType || t("rules.event_unspecified")))
      : "";
    const evt = isEvt ? `<span class="tag blue">${esc(evtLabel)}</span>` : "";
    const condCount = Array.isArray(rule.conditions) ? rule.conditions.length : 0;
    const actionCount = Array.isArray(rule.actions) ? rule.actions.length : 0;
    const blockTag = rule.block
      ? '<span class="tag red">' + esc(t("rules.block_next")) + '</span>' : '';
    return `<div class="rule-card glass interactive" onclick="if(event.target===this||event.target.closest('.rule-head'))highlightRule(this)">
      <div class="rule-head">
        <span class="name">${esc(rule.name || t("rules.unnamed"))}</span>
        <span class="rule-badges">
          ${tag}
          <span class="tag gray">${esc(tt)}</span>
          ${evt}
          ${blockTag}
          <span class="id">#${esc(rule.id || idx)}</span>
        </span>
      </div>
      <div class="rule-meta">${patternText}<br>
        ${esc(t("rules.conditions_count"))} ${condCount} ${esc(t("rules.count_suffix"))} · ${esc(t("rules.actions_count"))} ${actionCount} ${esc(t("rules.count_suffix"))}
      </div>
      <div class="rule-actions">
        <button class="btn small ghost" onclick="openRuleEditor(${idx})">${esc(t("common.edit"))}</button>
        <button class="btn small ghost" onclick="moveRule(${idx}, -1)">${esc(t("common.move_up"))}</button>
        <button class="btn small ghost" onclick="moveRule(${idx}, 1)">${esc(t("common.move_down"))}</button>
        <button class="btn small ghost" onclick="duplicateRule(${idx})">${esc(t("common.copy"))}</button>
        <button class="btn small danger" onclick="deleteRule(${idx})">${esc(t("common.delete"))}</button>
      </div>
    </div>`;
  }).join("");
}

function highlightRule(el) {
  const wasActive = el.classList.contains("is-active");
  document.querySelectorAll(".rule-card.is-active").forEach((n) => n.classList.remove("is-active"));
  if (!wasActive) {
    el.classList.add("is-active");
    setTimeout(() => el.classList.remove("is-active"), 1600);
  }
}

function moveRule(idx, dir) {
  const newIdx = idx + dir;
  if (newIdx < 0 || newIdx >= rulesData.length) return;
  const tmp = rulesData[idx];
  rulesData[idx] = rulesData[newIdx];
  rulesData[newIdx] = tmp;
  renderRulesList();
  syncRulesJson();
  scheduleRulesAutoSave();
}

function duplicateRule(idx) {
  const copy = JSON.parse(JSON.stringify(rulesData[idx]));
  copy.id = (copy.id || "rule") + "_copy_" + Date.now();
  copy.name = (copy.name || t("rules.new_rule")) + t("rules.rule_copy_suffix");
  rulesData.splice(idx + 1, 0, copy);
  renderRulesList();
  syncRulesJson();
  toast(t("rules.copied_hint"));
  scheduleRulesAutoSave();
}

async function deleteRule(idx) {
  if (!await customConfirm(t("rules.delete_confirm", { name: rulesData[idx].name || idx }))) return;
  rulesData.splice(idx, 1);
  renderRulesList();
  syncRulesJson();
  scheduleRulesAutoSave();
}

function addRuleTemplate() {
  openRuleEditor(-1);
}


function newRuleTemplate() {
  return {
    id: "rule_" + Date.now(),
    name: t("rules.new_rule"),
    enabled: true,
    triggerType: "message",
    pattern: "^关键字$",
    flags: "i",
    eventType: "",
    conditions: [],
    actions: [{ type: "replyText", params: t("rules.reply_trigger_default") }],
    block: true,
  };
}

function openRuleEditor(idx) {
  editingRuleIndex = idx;
  const rule = idx < 0 ? newRuleTemplate() : JSON.parse(JSON.stringify(rulesData[idx]));
  document.getElementById("rule-editor-title").textContent =
    idx < 0 ? t("rules.editor_new_title") : t("rules.editor_edit_title", { name: rule.name || idx });
  document.getElementById("rule-editor-body").innerHTML = renderRuleForm(rule);
  updateRulePatternStatus();
  document.getElementById("rule-editor-modal").classList.add("show");
}

function renderRuleForm(rule) {
  const isMsg = rule.triggerType !== "event";

  const presetOpts = [
    { value: "", label: t("rules.form.template_first_option") },
    ...RULE_PATTERN_PRESETS.map((p) => ({ value: p.value, label: t(p.labelKey) })),
  ];
  const presetSelect = buildSelect("rule-preset", presetOpts, "", t("rules.form.template_placeholder"));
  const templateOpts = [
    { value: "", label: t("rules.form.template_row_first_option") },
    ...RULE_TEMPLATES.map((p) => ({ value: p.value, label: t(p.labelKey) })),
  ];
  const templateSelect = buildSelect("rule-template", templateOpts, "", t("rules.form.template_row_placeholder"));

  return `<div class="form-row">
    <label>${esc(t("rules.form.template_row"))}<span class="desc">${esc(t("rules.form.template_row_desc"))}</span></label>
    <div class="ctrl">${templateSelect}</div>
  </div>
  <div class="form-row">
    <label>${esc(t("rules.form.rule_name"))}<span class="desc">${esc(t("rules.form.rule_name_desc"))}</span></label>
    <div class="ctrl"><input type="text" id="rule-name" value="${esc(rule.name || "")}" placeholder="${esc(t("rules.form.rule_name_placeholder"))}"></div>
  </div>
  <div class="form-row">
    <label>${esc(t("rules.form.enabled"))}<span class="desc">${esc(t("rules.form.enabled_desc"))}</span></label>
    <div class="switch"><input type="checkbox" id="rule-enabled" ${rule.enabled !== false ? "checked" : ""}>
      <label class="track" for="rule-enabled"></label></div>
  </div>
  <div class="form-row">
    <label>${esc(t("rules.form.trigger_mode"))}<span class="desc">${esc(t("rules.form.trigger_mode_desc"))}</span></label>
    <div class="ctrl">
      <div class="segment">
        <button type="button" id="rule-tt-msg" class="${isMsg ? "active" : ""}" onclick="setRuleTriggerType('message')">${esc(t("rules.form.message_trigger"))}</button>
        <button type="button" id="rule-tt-evt" class="${!isMsg ? "active" : ""}" onclick="setRuleTriggerType('event')">${esc(t("rules.form.event_trigger"))}</button>
      </div>
    </div>
  </div>
  <div class="form-row" id="rule-pattern-row" style="${isMsg ? "" : "display:none"}">
    <label>${esc(t("rules.form.keyword"))}<span class="desc">${esc(t("rules.form.keyword_desc"))}</span></label>
    <div class="ctrl">
      <input type="text" id="rule-pattern" value="${esc(rule.pattern || "")}" placeholder="${esc(t("rules.form.keyword_placeholder"))}">
      <div style="margin-top:8px">${presetSelect}</div>
      <div id="rule-pattern-status" class="rule-check-line"></div>
    </div>
  </div>
  <div class="form-row" id="rule-flags-row" style="${isMsg ? "" : "display:none"}">
    <label>${esc(t("rules.form.case_sensitive"))}<span class="desc">${esc(t("rules.form.case_sensitive_desc"))}</span></label>
    <div class="switch"><input type="checkbox" id="rule-flag-ignorecase" ${(rule.flags || "i").includes("i") ? "checked" : ""}>
      <label class="track" for="rule-flag-ignorecase"></label>
      <span style="margin-left:8px;font-size:13px;color:var(--muted)">${esc(t("rules.form.ignore_case"))}</span></div>
  </div>
  <div class="form-row" id="rule-event-row" style="${!isMsg ? "" : "display:none"}">
    <label>${esc(t("rules.form.event_type"))}<span class="desc">${esc(t("rules.form.event_type_desc"))}</span></label>
    <div class="ctrl">${buildSelect("rule-eventType", ruleOptions(RULE_EVENT_TYPES), rule.eventType || "", t("rules.form.event_type_placeholder"))}</div>
  </div>
  <div class="form-row">
    <label>${esc(t("rules.form.block_next"))}<span class="desc">${esc(t("rules.form.block_next_desc"))}</span></label>
    <div class="switch"><input type="checkbox" id="rule-block" ${rule.block ? "checked" : ""}>
      <label class="track" for="rule-block"></label></div>
  </div>
  <div class="section">
    <h3 style="display:flex;justify-content:space-between;align-items:center">
      <span>${esc(t("rules.form.conditions"))}</span>
      <button type="button" class="btn small ghost" onclick="addEditorCondition()">${esc(t("rules.form.add_condition"))}</button>
    </h3>
    <p class="desc" style="margin:0 0 10px">${esc(t("rules.form.conditions_hint"))}</p>
    <div id="rule-conditions-list">${renderConditionsList(rule.conditions)}</div>
  </div>
  <div class="section">
    <h3 style="display:flex;justify-content:space-between;align-items:center">
      <span>${esc(t("rules.form.actions"))}</span>
      <button type="button" class="btn small ghost" onclick="addEditorAction()">${esc(t("rules.form.add_action"))}</button>
    </h3>
    <p class="desc" style="margin:0 0 10px">${esc(t("rules.form.actions_hint"))}</p>
    <div id="rule-actions-list">${renderActionsList(rule.actions)}</div>
  </div>`;
}

function setRuleTriggerType(type) {
  const isMsg = type === "message";
  document.getElementById("rule-tt-msg").classList.toggle("active", isMsg);
  document.getElementById("rule-tt-evt").classList.toggle("active", !isMsg);
  document.getElementById("rule-pattern-row").style.display = isMsg ? "" : "none";
  document.getElementById("rule-flags-row").style.display = isMsg ? "" : "none";
  document.getElementById("rule-event-row").style.display = isMsg ? "none" : "";
}

/* ---------- 正则实时校验（小白不看文档也能配对规则） ----------
   纯前端实现：JS RegExp 即时校验语法、提示 ReDoS 风险写法（与后端
   _is_risky_pattern 同源启发式）。完整匹配测试见规则测试页（openRuleTester）。 */
const _RULE_RISKY_REPEAT_RE = /\{\d{4,}/;           // 超大有界重复 a{100000}
const _RULE_RISKY_NESTED_RE = /[+*}]\s*\)\s*[+*{]/;  // 嵌套量词 (a+)+

function editorPatternFlags() {
  const ic = document.getElementById("rule-flag-ignorecase");
  return ic && ic.checked ? "i" : "";
}

function updateRulePatternStatus() {
  const box = document.getElementById("rule-pattern-status");
  if (!box) return;
  const el = document.getElementById("rule-pattern");
  const p = el ? el.value.trim() : "";
  if (!p) { box.innerHTML = ""; return; }
  if (p.length > 512) { box.innerHTML = `<span class="re-warn">${esc(t("rules.check.too_long"))}</span>`; return; }
  if (_RULE_RISKY_REPEAT_RE.test(p) || _RULE_RISKY_NESTED_RE.test(p)) {
    box.innerHTML = `<span class="re-warn">${esc(t("rules.check.risky"))}</span>`;
    return;
  }
  try {
    new RegExp(p, editorPatternFlags());
    box.innerHTML = `<span class="re-ok">${esc(t("rules.check.valid"))}</span>`;
  } catch (err) {
    box.innerHTML = `<span class="re-bad">${esc(t("rules.check.invalid"))}${err && err.message ? "：" + esc(err.message) : ""}</span>`;
  }
}

/* 事件委托：编辑器表单重渲染（模板套用/类型切换）后依然生效 */
document.addEventListener("input", (e) => {
  if (e.target.id === "rule-pattern") updateRulePatternStatus();
});
document.addEventListener("change", (e) => {
  if (e.target.id === "rule-flag-ignorecase") updateRulePatternStatus();
});

function collectEditorConditions() {
  const list = document.getElementById("rule-conditions-list");
  if (!list) return [];
  const items = list.querySelectorAll(".file-item");
  const out = [];
  items.forEach((item) => {
    const field = item.querySelector('input[id^="rule-cond-field-"]');
    const op = item.querySelector('input[id^="rule-cond-op-"]');
    const val = item.querySelector('input[id^="rule-cond-val-"]');
    if (field && op && val) out.push({ field: field.value, operator: op.value, value: val.value });
  });
  return out;
}

function collectEditorActions() {
  const list = document.getElementById("rule-actions-list");
  if (!list) return [];
  const items = list.querySelectorAll(".file-item");
  const out = [];
  items.forEach((item) => {
    const type = item.querySelector('input[id^="rule-action-type-"]');
    const params = item.querySelector("textarea");
    if (type && params) out.push({ type: type.value, params: params.value });
  });
  return out;
}

function addEditorCondition() {
  const conds = collectEditorConditions();
  // 默认一条可用的身份条件（管理员），用户添加后无需手填即可理解用法
  conds.push({ field: "userRole", operator: "==", value: "admin" });
  rerenderEditorLists({ conditions: conds, actions: collectEditorActions() });
}

function addEditorAction() {
  const acts = collectEditorActions();
  acts.push({ type: "replyText", params: "" });
  rerenderEditorLists({ conditions: collectEditorConditions(), actions: acts });
}

function removeEditorItem(kind, idx) {
  if (kind === "cond") {
    const conds = collectEditorConditions();
    conds.splice(idx, 1);
    rerenderEditorLists({ conditions: conds, actions: collectEditorActions() });
  } else {
    const acts = collectEditorActions();
    acts.splice(idx, 1);
    rerenderEditorLists({ conditions: collectEditorConditions(), actions: acts });
  }
}

function rerenderEditorLists({ conditions, actions }) {
  const condBox = document.getElementById("rule-conditions-list");
  const actBox = document.getElementById("rule-actions-list");
  if (condBox) condBox.innerHTML = renderConditionsList(conditions);
  if (actBox) actBox.innerHTML = renderActionsList(actions);
}

function renderConditionsList(conditions) {
  if (!conditions || !conditions.length)
    return '<div class="empty-state" style="padding:14px">' + esc(t("rules.form.no_conditions")) + '</div>';
  return conditions.map((c, i) => {
    const meta = RULE_CONDITION_META[c.field] || {};
    const hint = meta.hintKey ? t(meta.hintKey) : "";
    const ph = meta.phKey ? t(meta.phKey) : t("rules.form.value_placeholder");
    // userRole 用身份下拉选择，普通用户无需手填英文身份值
    const valueHtml = c.field === "userRole"
      ? buildSelect("rule-cond-val-" + i, ruleOptions(RULE_ROLE_OPTIONS), c.value, t("rules.form.value_placeholder"))
      : `<input type="text" id="rule-cond-val-${i}" value="${esc(c.value)}" placeholder="${esc(ph)}" style="flex:2;min-width:140px">`;
    // userRole 后端仅支持等于/不等于，其余运算符恒不匹配——下拉里直接隐藏
    const ops = c.field === "userRole"
      ? RULE_CONDITION_OPERATORS.filter((o) => o.value === "==" || o.value === "!=")
      : RULE_CONDITION_OPERATORS;
    return `<div class="file-item" style="flex-direction:column;align-items:stretch;gap:8px">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong style="font-size:13px">${esc(t("rules.form.condition_title", { n: i + 1 }))}</strong>
        <button class="btn small danger" onclick="removeEditorItem('cond', ${i})">${esc(t("common.remove"))}</button>
      </div>
      ${hint ? `<div class="desc" style="font-size:12px;line-height:1.5">${esc(hint)}</div>` : ""}
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <div style="flex:1;min-width:120px">${buildSelect("rule-cond-field-" + i, ruleOptions(RULE_CONDITION_FIELDS), c.field, t("rules.form.field_placeholder"))}</div>
        <div style="flex:1;min-width:100px">${buildSelect("rule-cond-op-" + i, ruleOptions(ops), c.operator, t("rules.form.operator_placeholder"))}</div>
        <div style="flex:2;min-width:140px">${valueHtml}</div>
      </div>
    </div>`;
  }).join("");
}

function renderActionsList(actions) {
  if (!actions || !actions.length)
    return '<div class="empty-state" style="padding:14px">' + esc(t("rules.form.no_actions")) + '</div>';
  return actions.map((a, i) => {
    const meta = RULE_ACTION_META[a.type] || {};
    const desc = meta.descKey ? t(meta.descKey) : "";
    const ph = meta.phKey ? t(meta.phKey) : t("rules.form.action_params_placeholder");
    let paramsHtml = "";
    if (a.type === "deleteMessage") {
      // 撤回消息无需参数：只读说明，不误导用户填内容
      paramsHtml = `<textarea id="rule-action-params-${i}" rows="1" readonly placeholder="${esc(ph)}" style="width:100%;opacity:.75"></textarea>`;
    } else if (a.type === "replyImage") {
      // 回复图片：可直接上传本地图片（自动填入路径），也可手填图片链接
      paramsHtml = `<textarea id="rule-action-params-${i}" rows="2" placeholder="${esc(ph)}" style="width:100%">${esc(a.params ?? "")}</textarea>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
        <button type="button" class="btn small ghost" onclick="document.getElementById('rule-image-file-${i}').click()">${esc(t("rules.form.image_upload_button"))}</button>
        <input type="file" id="rule-image-file-${i}" accept="image/png,image/jpeg,image/gif,image/webp" style="display:none" onchange="uploadRuleImage(this, ${i})">
        <span id="rule-image-name-${i}" class="desc" style="font-size:12px"></span>
      </div>`;
    } else {
      paramsHtml = `<textarea id="rule-action-params-${i}" rows="2" placeholder="${esc(ph)}" style="width:100%">${esc(a.params ?? "")}</textarea>`;
    }
    return `<div class="file-item" style="flex-direction:column;align-items:stretch;gap:8px">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong style="font-size:13px">${esc(t("rules.form.action_title", { n: i + 1 }))}</strong>
        <button class="btn small danger" onclick="removeEditorItem('action', ${i})">${esc(t("common.remove"))}</button>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <div style="flex:1;min-width:140px">${buildSelect("rule-action-type-" + i, ruleOptions(RULE_ACTION_TYPES), a.type, t("rules.form.action_type_placeholder"))}</div>
      </div>
      ${desc ? `<div class="desc" style="font-size:12px;line-height:1.5">${esc(desc)}</div>` : ""}
      ${paramsHtml}
    </div>`;
  }).join("");
}

function applyRuleTemplate(value) {
  const tpl = RULE_TEMPLATE_DATA[value];
  if (!tpl) return;
  const rule = {
    id: editingRuleIndex >= 0 && rulesData[editingRuleIndex]
      ? rulesData[editingRuleIndex].id
      : "rule_" + Date.now(),
    name: t(tpl.nameKey),
    enabled: true,
    triggerType: tpl.triggerType,
    pattern: tpl.pattern,
    flags: tpl.flags,
    eventType: tpl.eventType || "",
    conditions: (tpl.conditions || []).map((c) => ({ field: c.field, operator: c.operator, value: c.value })),
    actions: (tpl.actions || []).map((a) => ({
      type: a.type,
      params: a.paramsKey ? t(a.paramsKey) : (a.params || ""),
    })),
    block: tpl.block !== false,
  };
  document.getElementById("rule-editor-body").innerHTML = renderRuleForm(rule);
  updateRulePatternStatus();
  toast(t("rules.form.template_applied", { name: rule.name }));
}

async function uploadRuleImage(input, idx) {
  const file = input.files && input.files[0];
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  try {
    const res = await fetch("/api/rules/image", {
      method: "POST",
      headers: { Authorization: "Bearer " + TOKEN },
      body: form,
    });
    if (res.status === 401) { logout(true); return; }
    const data = await res.json();
    if (data.code !== 200) { toast(data.msg || t("rules.form.image_upload_failed", { error: "" }), true); return; }
    const ta = document.getElementById("rule-action-params-" + idx);
    if (ta) ta.value = data.data.path;
    const nameEl = document.getElementById("rule-image-name-" + idx);
    if (nameEl) nameEl.textContent = data.data.name || "";
    toast(t("rules.form.image_uploaded"));
  } catch (e) {
    toast(t("rules.form.image_upload_failed", { error: e.message }), true);
  }
  input.value = "";
}

async function saveRuleEditor() {
  const id = "rule_" + Date.now();
  const name = document.getElementById("rule-name").value.trim() || t("rules.unnamed_save");
  const enabled = document.getElementById("rule-enabled").checked;
  const triggerType = document.getElementById("rule-tt-evt").classList.contains("active") ? "event" : "message";
  const pattern = document.getElementById("rule-pattern") ? document.getElementById("rule-pattern").value : "";
  const ignoreCase = document.getElementById("rule-flag-ignorecase") ? document.getElementById("rule-flag-ignorecase").checked : true;
  const flags = ignoreCase ? "i" : "";
  const eventTypeEl = document.getElementById("rule-eventType");
  const eventType = eventTypeEl ? eventTypeEl.value : "";
  const block = document.getElementById("rule-block").checked;
  const conditions = collectEditorConditions();
  const actions = collectEditorActions();
  const rule = { id, name, enabled, triggerType, pattern, flags, eventType, conditions, actions, block };

  if (editingRuleIndex < 0) {
    rulesData.push(rule);
  } else {
    rule.id = rulesData[editingRuleIndex].id || id;
    rulesData[editingRuleIndex] = rule;
  }
  renderRulesList();
  syncRulesJson();
  closeModal("rule-editor-modal");
  /* 编辑器保存立即提交并热加载；成功后再确认，失败时 rulesAutoSaveNow 已弹错误提示 */
  try {
    await rulesAutoSaveNow(true);
    toast(t("rules.saved_toast", { action: t(editingRuleIndex < 0 ? "rules.saved_new" : "rules.saved_updated") }));
  } catch { /* 已提示 */ }
}

/* ================= 规则测试（聊天式沙盒页） =================
   工具栏「测试规则」打开独立对话页：发送消息 → 后端按当前规则库真实匹配
   （Python re、条件判断、block 阻断语义），返回命中的规则与动作预览，
   以聊天气泡呈现。执行类动作只预览不真实执行。
   机器人头像：恰好配置一个机器人 QQ → QQ 企鹅；多个 / 未配置 → LumenBridge logo。 */

const RT_ROLES = [
  { value: "member", labelKey: "rules.tester_roles.member" },
  { value: "admin", labelKey: "rules.tester_roles.admin" },
  { value: "owner", labelKey: "rules.tester_roles.owner" },
  { value: "lumenadmin", labelKey: "rules.tester_roles.lumenadmin" },
];

let rtHistory = [];          // { who: "user"|"bot"|"sys", name, html }
let rtAvatarMode = "lumen";  // "qq" | "lumen"
let rtAvatarChecked = false;
let rtBusy = false;

/* QQ 企鹅头像（内联 SVG） */
function rtQqAvatarSvg(size) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 48 48" role="img" aria-label="QQ">
  <circle cx="24" cy="24" r="24" fill="#12B7F5"/>
  <ellipse cx="24" cy="27.5" rx="12.5" ry="14" fill="#fff"/>
  <ellipse cx="12.8" cy="26.5" rx="3.2" ry="7" fill="#1a1a1a" transform="rotate(18 12.8 26.5)"/>
  <ellipse cx="35.2" cy="26.5" rx="3.2" ry="7" fill="#1a1a1a" transform="rotate(-18 35.2 26.5)"/>
  <circle cx="20" cy="21.5" r="1.7" fill="#1a1a1a"/>
  <circle cx="28" cy="21.5" r="1.7" fill="#1a1a1a"/>
  <path d="M21.6 24.6 h4.8 l-2.4 3 z" fill="#ffa000"/>
  <path d="M15 33.4 q9 4.6 18 0 l1.4 3.2 q-10.4 5 -20.8 0 z" fill="#ff4f4f"/>
  <ellipse cx="19.2" cy="42" rx="2.8" ry="1.5" fill="#ffa000"/>
  <ellipse cx="28.8" cy="42" rx="2.8" ry="1.5" fill="#ffa000"/>
</svg>`;
}

/* LumenBridge 头像（项目自带 logo.png） */
function rtLumenAvatarHtml(size) {
  return `<img src="/logo.png" width="${size}" height="${size}" alt="LumenBridge" draggable="false">`;
}

function rtAvatarHtml(size) {
  return rtAvatarMode === "qq" ? rtQqAvatarSvg(size) : rtLumenAvatarHtml(size);
}

/* 恰好一个启用的个人号机器人（配置了 QQ 号）→ 用 QQ 头像；其余情况 LumenBridge */
async function rtDetectAvatar() {
  try {
    const { data } = await api("GET", "/api/connections");
    const bots = (data.adapters || []).filter(
      (a) => a && a.enabled !== false && (a.type || "onebot") !== "qqofficial" && Number(a.bot_qq) > 0
    );
    rtAvatarMode = bots.length === 1 ? "qq" : "lumen";
  } catch { rtAvatarMode = "lumen"; }
  rtAvatarChecked = true;
}

function rtApplyAvatar() {
  const logo = document.getElementById("rt-title-logo");
  if (logo) logo.innerHTML = rtAvatarHtml(26);
  document.querySelectorAll("#rt-chat .rt-avatar").forEach((el) => { el.innerHTML = rtAvatarHtml(36); });
}

function openRuleTester() {
  document.getElementById("rule-tester-modal").classList.add("show");
  if (!document.getElementById("rt-role")) {
    document.getElementById("rt-role-host").innerHTML =
      buildSelect("rt-role", ruleOptions(RT_ROLES), "member", "");
  }
  if (!rtAvatarChecked) {
    rtDetectAvatar().then(rtApplyAvatar);
  } else {
    rtApplyAvatar();
  }
  if (!rtHistory.length) rtPush({ who: "sys", html: esc(t("rules.tester_greet")) });
  rtRender();
  const inp = document.getElementById("rt-input");
  if (inp) inp.focus();
}

function rtClearHistory() {
  rtHistory = [];
  rtPush({ who: "sys", html: esc(t("rules.tester_greet")) });
  rtRender();
}

function rtPush(msg) {
  rtHistory.push(msg);
  rtRender();
}

function rtScrollBottom() {
  const chat = document.getElementById("rt-chat");
  if (chat) chat.scrollTop = chat.scrollHeight;
}

function rtRender() {
  const chat = document.getElementById("rt-chat");
  if (!chat) return;
  chat.innerHTML = rtHistory.map((m) => {
    if (m.who === "sys") return `<div class="rt-msg sys"><div class="rt-bubble sys">${m.html}</div></div>`;
    // 发送者气泡：不带头像与昵称，仅右侧消息气泡
    if (m.who === "user") {
      return `<div class="rt-msg user"><div class="rt-bubble user">${m.html}</div></div>`;
    }
    if (m.typing) {
      return `<div class="rt-msg bot">
        <div class="rt-avatar">${rtAvatarHtml(36)}</div>
        <div class="rt-bubblewrap"><div class="rt-sender">${esc(t("rules.tester_bot_name"))}</div><div class="rt-bubble bot typing"><span></span><span></span><span></span></div></div>
      </div>`;
    }
    return `<div class="rt-msg bot">
      <div class="rt-avatar">${rtAvatarHtml(36)}</div>
      <div class="rt-bubblewrap"><div class="rt-sender">${esc(t("rules.tester_bot_name"))}</div><div class="rt-bubble bot">${m.html}</div></div>
    </div>`;
  }).join("");
  rtScrollBottom();
}

async function rtSend() {
  if (rtBusy) return;
  const inp = document.getElementById("rt-input");
  const text = (inp?.value || "").trim();
  if (!text) return;
  inp.value = "";
  const role = document.getElementById("rt-role")?.value || "member";
  // 发送者不设昵称输入：动作预览里的 $nickname / @目标 用默认昵称代入
  const nick = t("rules.tester_default_nick");
  rtPush({ who: "user", name: nick, html: esc(text) });
  rtBusy = true;
  rtPush({ who: "bot", typing: true, html: "" });
  try {
    const res = await api("POST", "/api/rules/test", { message: text, nickname: nick, role });
    rtHistory[rtHistory.length - 1] = { who: "bot", html: rtResultHtml(res.data) };
    rtRender();
  } catch (e) {
    rtHistory[rtHistory.length - 1] = { who: "bot", html: `<span class="re-bad">${esc(t("rules.tester_request_failed", { error: e.message }))}</span>` };
    rtRender();
  } finally {
    rtBusy = false;
  }
}

function rtActionLine(a) {
  const labels = {
    replyText: "rules.tester_act_reply",
    replyAtText: "rules.tester_act_reply_at",
    replyImage: "rules.tester_act_reply_image",
    deleteMessage: "rules.tester_act_recall",
    muteUser: "rules.tester_act_mute",
    executeCommand: "rules.tester_act_command",
    callPluginCommand: "rules.tester_act_plugin",
  };
  const key = labels[a.type];
  if (!key) return `<div class="rt-act"><span class="k">${esc(a.type)}</span><span class="v">${esc(a.preview ?? "")}</span></div>`;
  let val = a.preview || "";
  if (a.type === "muteUser") val = t("rules.tester_mute_for", { n: a.duration || 600 });
  if (a.type === "deleteMessage") val = "";
  if (a.type === "executeCommand" || a.type === "callPluginCommand") {
    return `<div class="rt-act"><span class="k">${esc(t(key))}</span><span class="v"><code>${esc(val)}</code><i class="rt-act-note">${esc(t("rules.tester_not_executed"))}</i></span></div>`;
  }
  return `<div class="rt-act"><span class="k">${esc(t(key))}</span><span class="v">${esc(val)}</span></div>`;
}

function rtResultHtml(d) {
  if (!d || !d.matched) {
    return `<div class="rt-res miss">${esc(t("rules.tester_no_match"))}</div>`;
  }
  let html = `<div class="rt-res-head hit">${esc(t("rules.tester_hit", { n: d.results.length }))}</div>`;
  html += d.results.map((r) => `<div class="rt-rule">
    <div class="rt-rule-top">
      <b>${esc(r.name || r.id)}</b>
      ${r.block ? `<span class="rt-block-tag">${esc(t("rules.block_next"))}</span>` : ""}
    </div>
    <div class="rt-rule-pattern"><code>/${esc(r.pattern)}/${esc(r.flags || "")}</code></div>
    ${r.groups && r.groups.length > 1 ? `<div class="rt-groups">${r.groups.slice(1).map((g, i) =>
      `<span class="re-group">$${i + 1} = ${esc(g || "")}</span>`).join("")}</div>` : ""}
    ${r.actions && r.actions.length ? `<div class="rt-acts">${r.actions.map(rtActionLine).join("")}</div>` : ""}
  </div>`).join("");
  if (d.blocked_after) html += `<div class="rt-blocked">${esc(t("rules.tester_blocked_note"))}</div>`;
  if (d.admin_note === "no_lumenadmin") html += `<div class="rt-blocked">${esc(t("rules.tester_no_lumenadmin"))}</div>`;
  html += `<div class="rt-note">${esc(t("rules.tester_exec_note"))}</div>`;
  return html;
}


let wlDomain = "qq";          // 当前白名单展示域：qq（个人号）/ official（QQ 官方 bot）
let wlDomainInit = false;     // 是否已按适配器连接状态初始化默认域


function _renderWhitelistDomainSwitch(meta) {
  const wrap = document.getElementById("wl-domain-switch");
  if (!wrap) return;
  const showSwitch = !!(meta && (meta.has_qq && meta.has_official));
  wrap.style.display = showSwitch ? "" : "none";
  const btnQq = document.getElementById("wl-domain-qq");
  const btnOfficial = document.getElementById("wl-domain-official");
  if (btnQq) btnQq.classList.toggle("active", wlDomain === "qq");
  if (btnOfficial) btnOfficial.classList.toggle("active", wlDomain === "official");
  const th = document.querySelector("#wl-table thead th");
  if (th) th.textContent = t(wlDomain === "official" ? "whitelist.openid" : "whitelist.qq");
}


async function switchWhitelistDomain(domain) {
  if (domain !== "qq" && domain !== "official") return;
  wlDomain = domain;
  wlDomainInit = true; // 手动切换后不再自动跟随连接状态
  loadWhitelist();
}


async function loadWhitelist() {
  // 成员面板：白名单走 whitelist.list 只读视图（操作列提示去成员本机操作）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      await clusterRemoteLoadWhitelist();
    } catch (e) { toast(t("whitelist.load_failed", { error: e.message }), true); }
    return;
  }
  try {
    // 默认域：仅官方适配器 → official；仅个人号或双开 → qq（双开时即使官方已连接也默认 qq）
    if (!wlDomainInit) {
      try {
        const { data: meta } = await api("GET", "/api/whitelist/domains");
        if (meta && meta.default) wlDomain = meta.default;
      } catch (_) { /* 保持缺省 */ }
      wlDomainInit = true;
    }
    const { data: rawData } = await api("GET", "/api/whitelist?domain=" + wlDomain);
    const data = Array.isArray(rawData) ? rawData : [];
    const tbody = document.querySelector("#wl-table tbody");
    tbody.innerHTML = data.length
      ? data.map((b) => `<tr><td>${esc(b.qid)}</td><td>${esc(b.xbox)}</td><td>${esc(b.qq || "")}</td><td>${esc(b.verified || "")}</td>
          <td><button class="btn small danger wl-unbind-btn" data-qid="${esc(b.qid)}">${esc(t("whitelist.unbind_button"))}</button></td></tr>`).join("")
      : `<tr><td colspan="5" style="color:var(--muted)">${esc(t("whitelist.empty"))}</td></tr>`;
    api("GET", "/api/whitelist/domains").then(({ data: meta }) => _renderWhitelistDomainSwitch(meta)).catch(() => _renderWhitelistDomainSwitch(null));
  } catch (e) { toast(t("whitelist.load_failed", { error: e.message }), true); }
}

async function unbind(qq) {
  // 成员面板：解绑走 whitelist.unbind rpc（成员本机同步事务）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (!await customConfirm(t("whitelist.unbind_confirm", { qq }))) return;
    await clusterRemoteUnbindWhitelist(qq);
    return;
  }
  if (!await customConfirm(t("whitelist.unbind_confirm", { qq }))) return;
  try {
    const res = await api("DELETE", "/api/whitelist/" + encodeURIComponent(qq) + "?domain=" + wlDomain);
    toast(res.msg || t("whitelist.unbind_success"));
    loadWhitelist();
  } catch (e) { toast(t("whitelist.unbind_failed", { error: e.message }), true); }
}


/* 子插件卡片操作分发：主按钮与 ⋯ 菜单项共用*/
function dispatchSpAction(action, name) {
  switch (action) {
    case "reload": reloadSingleSubplugin(name); break;
    case "config": openPluginConfig(name); break;
    case "update": openUpdateFlow(name); break;
    case "update-deps": updateSubpluginDependencies(name); break;
    case "install-deps": installSubpluginDeps(name); break;
    case "install-requirements": installSubpluginRequirements(name); break;
    case "files": openFilesModal(name); break;
    case "copy-error": copySubpluginError(name); break;
    case "error-detail": toggleSubpluginErrorDetail(name); break;
    case "uninstall": uninstallPlugin(name); break;
  }
}

/* 子插件 ⋯ 更多菜单（fixed 定位浮层，z-index:400 置于一切之上）*/
const SP_MENU_ICONS = {
  files: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>',
  "update-deps": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>',
  "copy-error": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  "error-detail": '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/></svg>',
  uninstall: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
};

function buildSpMoreMenuItems(name) {
  const cached = subpluginMarketCache[name] || {};
  const items = [];
  const item = (action, label, danger) =>
    `<button type="button" class="sp-menu-item menu-item${danger ? " danger" : ""}" data-action="${esc(action)}" data-name="${esc(name)}" role="menuitem">
      ${SP_MENU_ICONS[action] || ""}<span>${esc(label)}</span>
    </button>`;
  items.push(item("files", t("subplugins.files_button")));
  // 仅声明了依赖的子插件才提供「更新依赖」，无依赖不显示
  if ((cached.dependencies || []).length) items.push(item("update-deps", t("marketplace.update_deps_button")));
  if (cached.hasError || cached.hasMissing) items.push(item("copy-error", t("subplugins.copy_error")));
  if (cached.hasError) items.push(item("error-detail", t("subplugins.view_error_detail")));
  items.push('<div class="menu-sep"></div>');
  items.push(item("uninstall", t("subplugins.uninstall_button"), true));
  return items.join("");
}

function positionSpMoreMenu(menu, btn) {
  // fixed 定位跟随按钮；视口边缘自动翻转/收窄，滚动或缩放时直接收起
  const rect = btn.getBoundingClientRect();
  menu.style.visibility = "hidden";
  menu.classList.add("show");
  const mw = menu.offsetWidth;
  const mh = menu.offsetHeight;
  let left = Math.min(rect.right - mw, window.innerWidth - mw - 8);
  left = Math.max(8, left);
  let top = rect.bottom + 6;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, rect.top - mh - 6);
  menu.style.left = left + "px";
  menu.style.top = top + "px";
  menu.style.visibility = "";
}

function toggleSpMoreMenu(btn) {
  const menu = document.getElementById("sp-more-menu");
  if (!menu || !btn) return;
  const name = btn.dataset.name || "";
  if (spMoreMenuState && spMoreMenuState.name === name) {
    closeSpMoreMenu();
    return;
  }
  closeSpMoreMenu();
  menu.innerHTML = buildSpMoreMenuItems(name);
  spMoreMenuState = { name, btn };
  btn.classList.add("active");
  positionSpMoreMenu(menu, btn);
}

function closeSpMoreMenu() {
  const menu = document.getElementById("sp-more-menu");
  if (menu) menu.classList.remove("show");
  if (spMoreMenuState && spMoreMenuState.btn) spMoreMenuState.btn.classList.remove("active");
  spMoreMenuState = null;
}

/* 滚动 / 缩放 / ESC 时收起 ⋯ 菜单（fixed 浮层不随内容滚动，留在原地会错位） */
window.addEventListener("scroll", closeSpMoreMenu, { passive: true, capture: true });
window.addEventListener("resize", closeSpMoreMenu);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && spMoreMenuState) closeSpMoreMenu();
});

/* 移动端 tab 条：滚动 / 缩放时刷新两侧渐隐提示 */
(function initTabbarScrollHints() {
  document.addEventListener("DOMContentLoaded", () => {
    const scroller = document.getElementById("tabbar-scroll");
    if (!scroller) return;
    scroller.addEventListener("scroll", syncTabbarEdges, { passive: true });
    window.addEventListener("resize", syncTabbarEdges);
    // 初始（tabbar 随移动布局显示后）与字体/语言切换后都刷新一次
    requestAnimationFrame(syncTabbarEdges);
    setTimeout(syncTabbarEdges, 300);
  });
})();

/* 子插件描述展开浮层：卡片内固定两行截断，全文以滑动浮层展示*/
let spDescPopoverState = null;

function toggleSpDescPopover(btn) {
  const pop = document.getElementById("sp-desc-popover");
  if (!pop || !btn) return;
  const name = btn.dataset.spName || "";
  if (spDescPopoverState && spDescPopoverState.name === name) {
    closeSpDescPopover();
    return;
  }
  closeSpDescPopover();
  const desc = btn.closest(".sp-desc-row")?.querySelector(".sp-desc");
  pop.textContent = (desc && desc.textContent) || "";
  spDescPopoverState = { name, btn };
  btn.classList.add("active");
  // fixed 定位跟随按钮，视口边缘自动翻转
  pop.classList.add("show");
  const rect = btn.getBoundingClientRect();
  pop.style.visibility = "hidden";
  const pw = pop.offsetWidth;
  const ph = pop.offsetHeight;
  let left = Math.min(rect.left, window.innerWidth - pw - 8);
  left = Math.max(8, left);
  let top = rect.bottom + 6;
  if (top + ph > window.innerHeight - 8) top = Math.max(8, rect.top - ph - 6);
  pop.style.left = left + "px";
  pop.style.top = top + "px";
  pop.style.visibility = "";
}

function closeSpDescPopover() {
  const pop = document.getElementById("sp-desc-popover");
  if (pop) pop.classList.remove("show");
  if (spDescPopoverState && spDescPopoverState.btn) spDescPopoverState.btn.classList.remove("active");
  spDescPopoverState = null;
}

window.addEventListener("scroll", closeSpDescPopover, { passive: true, capture: true });
window.addEventListener("resize", closeSpDescPopover);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && spDescPopoverState) closeSpDescPopover();
});

/* 渲染后检测描述是否被截断：溢出才显示「展开」小按钮 */
function markOverflowSpDescs() {
  document.querySelectorAll("#sp-list .sp-desc-row").forEach((row) => {
    const desc = row.querySelector(".sp-desc");
    if (!desc) return;
    row.classList.toggle("overflow", desc.scrollHeight > desc.clientHeight + 2);
  });
}

async function loadSubplugins(opts) {
  const feedback = !!(opts && opts.feedback);
  if (feedback) toast(t("subplugins.refreshing"));
  // 成员面板：精简卡片（启停/卸载/配置），数据走 subplugin.list rpc
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      await clusterRemoteLoadSubplugins();
    } catch (e) {
      toast(t("subplugins.load_failed", { error: e.message }), true);
      const box = document.getElementById("sp-list");
      if (box) box.innerHTML = `<div class="card glass empty-state error">${esc(t("subplugins.load_failed", { error: e.message }))}</div>`;
    }
    return;
  }
  const generation = ++subpluginsGeneration;
  try {
    const [pluginsResult, configsResult] = await Promise.all([
      api("GET", "/api/subplugins"),
      api("GET", "/api/plugins/configs").catch(() => ({ data: [] })),
    ]);
    if (generation !== subpluginsGeneration) return;
    const data = Array.isArray(pluginsResult.data) ? pluginsResult.data : [];
    pluginConfigNames = new Set(Array.isArray(configsResult.data) ? configsResult.data : []);
    const box = document.getElementById("sp-list");
    if (!data.length) {
      box.innerHTML = `<div class="card glass empty-state">${esc(t("subplugins.empty"))}</div>`;
      return;
    }
    box.innerHTML = data.map((p) => {
      const status = p.loaded
        ? '<span class="tag green">' + esc(t("subplugins.loaded")) + '</span>'
        : p.error
          ? `<span class="tag red" title="${esc(p.error)}">${esc(t("subplugins.failed"))}</span>`
          : '<span class="tag gray">' + esc(t("subplugins.disabled")) + '</span>';
      const encodedName = encodeURIComponent(p.name);
      const hasConfig = pluginConfigNames.has(p.name);
      const marketOrigin = p.market && p.market.source === "marketplace" ? p.market : null;
      const marketUpdate = p.market_update || {};
      const marketBadge = marketOrigin
        ? `<span class="tag blue">${esc(t("marketplace.installed_badge"))}</span>`
        : "";
      const updateBadge = marketUpdate.available
        ? `<span class="tag orange">${esc(t("marketplace.update_available_badge", { version: marketUpdate.latest_version || "?" }))}</span>`
        : "";

      const missingDeps = Array.isArray(p.missing_deps) ? p.missing_deps : [];
      const missingModules = Array.isArray(p.missing_modules) ? p.missing_modules : [];
      const hasMissing = missingDeps.length > 0 || missingModules.length > 0;
      const depsList = missingDeps.length ? missingDeps : missingModules;
      // 插件级强制依赖（requires）：声明徽章 + 未满足时的补装入口
      const requires = p.requires || {};
      const reqSub = Array.isArray(requires.subplugins) ? requires.subplugins : [];
      const reqEs = Array.isArray(requires.endstone) ? requires.endstone : [];
      const missingRequirements = Array.isArray(p.missing_requirements) ? p.missing_requirements : [];
      const hasMissingRequirements = missingRequirements.length > 0;
      delete subpluginDepsCache[p.name];
      delete subpluginErrorCache[p.name];
      if (hasMissing) subpluginDepsCache[p.name] = depsList;
      if (p.error) subpluginErrorCache[p.name] = p.error;
      // 缓存市场来源与版本信息，更新流程（市场/手动选择）直接复用，避免再次请求列表
      subpluginMarketCache[p.name] = {
        market: marketOrigin,
        version: String(p.version || ""),
        dependencies: Array.isArray(p.dependencies) ? p.dependencies : [],
        requires: [].concat(reqSub, reqEs),
        hasError: !!p.error,
        hasMissing,
        hasMissingRequirements,
      };

      const missingBadge = hasMissing
        ? `<span class="tag red">${esc(t("subplugins.missing_deps_badge"))}</span>`
        : "";
      const requiresBadge = (reqSub.length || reqEs.length)
        ? `<span class="tag cyan" title="${esc([].concat(reqSub, reqEs).join("、"))}">${esc(t("subplugins.requires_badge"))}: ${reqSub.length + reqEs.length}</span>`
        : "";
      const missingReqBadge = hasMissingRequirements
        ? `<span class="tag red" title="${esc(missingRequirements.join("、"))}">${esc(t("subplugins.missing_requirements_badge"))}</span>`
        : "";

      const errorDetail = p.error
        ? `<div class="error-detail" style="display:none;margin-top:10px;color:var(--red);font-family:monospace;font-size:12px;white-space:pre-wrap;max-height:260px;overflow:auto">${esc(p.error)}</div>`
        : "";

      // 主操作只保留「重载 / 更新 / 配置 / 装依赖」，其余收进 ⋯ 菜单，避免按钮过载
      // data-* 属性 + 全局事件委托，避免把插件名拼进 onclick 导致 JS 字符串逃逸
      const actions = [];
      const spAction = (label, action, cls = "white") =>
        `<button class="btn small ${cls} sp-action-btn" data-action="${esc(action)}" data-name="${esc(p.name)}">${esc(label)}</button>`;
      actions.push(spAction(t("subplugins.reload_one_button"), "reload", ""));
      // 有新版本时给「更新」按钮右上角加小红点（CSS .has-update::after）
      actions.push(spAction(t("subplugins.update_button"), "update", marketUpdate.available ? "white has-update" : "white"));
      if (hasConfig) actions.push(spAction(t("subplugins.config_button"), "config"));
      if (hasMissing) actions.push(spAction(t("pip_page.subplugin_install_deps"), "install-deps"));
      if (hasMissingRequirements) actions.push(spAction(t("subplugins.install_requirements_button"), "install-requirements"));

      // 图标槽位：所有卡片统一渲染（保证卡片布局/大小一致），首字母作为占位；
      // 市场来源的卡片渲染后由 hydrateSubpluginIcons 按 market id 异步换成封面图
      const spMarketId = marketOrigin ? String(marketOrigin.id || "") : "";
      const spIcon = `<span class="sp-icon"${spMarketId ? ` data-market-icon="${esc(spMarketId)}"` : ""}>${esc((p.name || "?").trim().charAt(0).toUpperCase() || "?")}</span>`;

      return `<div class="subplugin-card glass" data-sp-name="${esc(p.name)}">
        <div class="sp-head">
          ${spIcon}
          <span class="name" title="${esc(p.name)}">${esc(p.name)}</span>
          <span class="tag blue">v${esc(p.version)}</span>
          <span class="tag gray">${esc(t("subplugins.priority"))}: ${esc(p.priority)}</span>
          ${status}
          ${marketBadge}
          ${updateBadge}
          ${missingBadge}
          ${requiresBadge}
          ${missingReqBadge}
        </div>
        <div class="sp-desc-row">
          <div class="sp-desc">${esc(p.description || t("subplugins.no_description"))}</div>
          <button class="sp-desc-expand" type="button" data-sp-name="${esc(p.name)}" title="${esc(t("subplugins.show_full_desc"))}" aria-label="${esc(t("subplugins.show_full_desc"))}">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>
          </button>
        </div>
        ${errorDetail}
        <div class="sp-actions">
          <span class="spacer"></span>
          ${actions.join("")}
          <button class="sp-more-btn" type="button" data-name="${esc(p.name)}" title="${esc(t("subplugins.more_actions"))}" aria-label="${esc(t("subplugins.more_actions"))}">
            <svg viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>
          </button>
          <div class="switch"><input type="checkbox" id="sp-${esc(encodedName)}" class="sp-toggle" data-name="${esc(p.name)}" ${p.load ? "checked" : ""}>
            <label class="track" for="sp-${esc(encodedName)}"></label></div>
        </div>
      </div>`;
    }).join("");
    hydrateSubpluginIcons(box);
    requestAnimationFrame(markOverflowSpDescs);
    if (feedback) toast(t("subplugins.refresh_success"));
  } catch (e) { toast(t("subplugins.load_failed", { error: e.message }), true); }
}

// 子插件卡片图标补水：市场来源的卡片先渲染首字母占位，这里按 market id
// 异步拉取市场详情拿到封面图后替换。每个 market id 只请求一次；拉取失败、
// 无封面或元素已因列表刷新脱离文档时保留首字母占位，不影响卡片布局。
function hydrateSubpluginIcons(box) {
  if (!box) return;
  const slots = box.querySelectorAll("[data-market-icon]");
  if (!slots.length) return;
  const byIds = {};
  slots.forEach((el) => {
    const id = el.getAttribute("data-market-icon") || "";
    if (!id) return;
    (byIds[id] = byIds[id] || []).push(el);
  });
  Object.keys(byIds).forEach((id) => {
    api("GET", `/api/market/plugin/${encodeURIComponent(id)}`)
      .then((res) => {
        const cover = res && res.data && res.data.cover_url;
        if (!cover) return;
        const src = `/api/market/cover?url=${encodeURIComponent(cover)}&token=${encodeURIComponent(TOKEN)}`;
        byIds[id].forEach((el) => {
          if (!el.isConnected) return;
          el.textContent = "";
          const img = document.createElement("img");
          img.src = src;
          img.alt = "";
          img.loading = "lazy";
          img.referrerPolicy = "no-referrer";
          img.onerror = () => img.remove();
          el.appendChild(img);
        });
      })
      .catch(() => {});
  });
}

async function reloadSingleSubplugin(name) {
  // 成员面板：热重载目标成员（subplugin.reload rpc；本地 /reload 会打主服）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (!await customConfirm(t("subplugins.reload_one_confirm", { name }))) return;
    await clusterRemoteReloadSubplugin(name);
    return;
  }
  if (!await customConfirm(t("subplugins.reload_one_confirm", { name }))) return;
  try {
    const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/reload`);
    toast(res.msg || t("subplugins.reload_one_success", { name }));
    loadSubplugins();
  } catch (e) {
    toast(t("subplugins.reload_one_failed", { name, error: e.message }), true);
    loadSubplugins();
  }
}

async function toggleSubplugin(name, enable) {
  // 成员面板：写目标成员 + 全局应用（排除自身）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemoteToggleSubplugin(name, enable);
    return;
  }
  try {
    const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/toggle`, { enable });
    toast(res.msg || t("subplugins.op_success"));
    loadSubplugins();
    if (typeof clusterSyncWrite === "function") await clusterSyncWrite("subplugin.toggle", { name, enable }, name);  // B3 全局应用通道
  } catch (e) { toast(t("subplugins.op_failed", { error: e.message }), true); loadSubplugins(); }
}

async function reloadSubplugins() {
  // 成员面板：全部热重载走 subplugin.reload（空 name）rpc
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemoteReloadSubplugin("");
    return;
  }
  try {
    const res = await api("POST", "/api/subplugins/reload");
    toast(res.msg || t("subplugins.reload_complete"));
    loadSubplugins();
    loadCustomPages();
  } catch (e) { toast(t("subplugins.reload_failed", { error: e.message }), true); }
}

async function uninstallPlugin(name) {
  // 成员面板：远端卸载（预检/确认/全局应用由 cluster_pages 统一处理）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemoteUninstallSubplugin(name);
    return;
  }
  // 预检依赖：有可一并卸载的依赖时，弹窗询问是否连同卸载（列出具体依赖名）；
  // 存在反向依赖（其它子插件 requires 本插件）时警告其将无法加载
  let withDeps = false;
  try {
    const res = await api("GET", `/api/subplugins/${encodeURIComponent(name)}/uninstall-preview`);
    const d = res.data || {};
    const deps = Array.isArray(d.deps) ? d.deps : [];
    const kept = Array.isArray(d.kept_deps) ? d.kept_deps : [];
    const dependents = Array.isArray(d.dependents) ? d.dependents : [];
    let msg = t("subplugins.uninstall_confirm", { name });
    if (dependents.length) {
      const names = dependents.map((x) => (x && x.name) || "").filter(Boolean);
      msg += "\n\n" + t("subplugins.uninstall_dependents_warning", { deps: names.join("、") });
    }
    if (kept.length) msg += "\n\n" + t("subplugins.uninstall_deps_kept", { deps: kept.join("、") });
    if (!await customConfirm(msg)) return;
    if (deps.length) {
      withDeps = await customConfirm(
        t("subplugins.uninstall_deps_question", { deps: deps.join("、") }),
        t("subplugins.uninstall_deps_title")
      );
    }
  } catch (e) {
    // 预检失败时退回普通确认，不阻塞卸载
    if (!await customConfirm(t("subplugins.uninstall_confirm", { name }))) return;
  }
  try {
    const res = await api("DELETE", "/api/subplugins/" + encodeURIComponent(name) + (withDeps ? "?with_deps=1" : ""));
    toast(res.msg || t("subplugins.uninstall_success"));
    loadSubplugins();
    loadCustomPages();
    if (typeof clusterSyncWrite === "function") await clusterSyncWrite("subplugin.uninstall", { name }, name);  // B3 全局应用通道
  } catch (e) { toast(t("subplugins.uninstall_failed", { error: e.message }), true); }
}


function openInstallModal() {
  // 成员面板：zip 中继受 rpc 载荷上限约束，安装提示随面板目标切换
  const dropHint = document.getElementById("install-drop-desc");
  if (dropHint) {
    const member = (typeof clusterPanelMember === "function") ? clusterPanelMember() : "";
    dropHint.textContent = member
      ? t("subplugins.install_drop_desc_member", { server: member })
      : t("subplugins.install_drop_desc");
  }
  document.getElementById("install-modal").classList.add("show");
}

function uploadZip(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".zip")) { toast(t("subplugins.install_zip_only"), true); return; }
  // 成员面板：zip 经 rpc 中继到目标成员安装（受 256KB 载荷上限约束）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    clusterRemoteInstallUpload(file);
    return;
  }
  const track = document.getElementById("up-progress-track");
  const bar = document.getElementById("up-progress-bar");
  track.style.display = "block";
  bar.style.width = "0%";

  const form = new FormData();
  form.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/subplugins/install/upload");
  xhr.setRequestHeader("Authorization", "Bearer " + TOKEN);
  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) bar.style.width = Math.round((ev.loaded / ev.total) * 100) + "%";
  };
  xhr.onload = () => {
    track.style.display = "none";
    document.getElementById("zip-input").value = "";
    if (xhr.status === 401) { logout(true); return; }
    try {
      const data = JSON.parse(xhr.responseText);
      if (data.code === 200 && data.data && data.data.task_id) {
        // 上传完成 → 安装转后台任务（依赖补全/热重载由任务窗展示进度）
        closeModal("install-modal");
        watchMarketTask(data.data.task_id, t("subplugins.install_success"), async (ok, task) => {
          const loaded = ok && task && task.result && task.result.loaded !== false;
          if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
          if (ok) await offerSubpluginInstallToCluster(file);
        });
      } else {
        toast(data.msg || t("subplugins.install_failed"), true);
      }
    } catch (e) { toast(t("subplugins.install_failed_response"), true); }
  };
  xhr.onerror = () => { track.style.display = "none"; toast(t("subplugins.install_failed_network"), true); };
  xhr.send(form);
}

/** 主服安装成功后询问"应用到全局"：把同一 zip 分发到其余在线成员 */
async function offerSubpluginInstallToCluster(file) {
  try {
    if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return;
    if (typeof clusterSyncWrite !== "function") return;
    if (!file || !(file instanceof File)) return;
    // rpc 载荷上限 256KB（JSON+base64 后）：超限的大包不提供全局分发
    if (file.size > 180 * 1024) {
      toast(t("subplugins.install_global_too_large"), false);
      return;
    }
    const dataB64 = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const b64 = String(reader.result || "").split(",")[1] || "";
        resolve(b64);
      };
      reader.onerror = () => reject(new Error("read failed"));
      reader.readAsDataURL(file);
    });
    await clusterSyncWrite("subplugin.install", { data_b64: dataB64 }, file.name);
    loadSubplugins();
  } catch (e) { /* 全局分发失败不回滚本机安装 */ }
}

async function installFromUrl() {
  const url = document.getElementById("install-url").value.trim();
  if (!url) { toast(t("subplugins.install_url_required"), true); return; }
  // 成员面板：URL 直装经 rpc 中继到目标成员
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    const ok = await clusterMemberWrite("subplugin.install", { url }, t("subplugins.install_button"));
    if (ok) {
      closeModal("install-modal");
      document.getElementById("install-url").value = "";
      await clusterSyncWrite("subplugin.install", { url }, url, { exclude: [clusterPanelMember()] });
      loadSubplugins();
    }
    return;
  }
  try {
    const res = await api("POST", "/api/subplugins/install/url", { url });
    closeModal("install-modal");
    document.getElementById("install-url").value = "";
    // URL 下载 + 安装 + 依赖补全全在任务窗展示进度
    watchMarketTask(res.data.task_id, t("subplugins.install_success"), async (ok, task) => {
      const loaded = ok && task && task.result && task.result.loaded !== false;
      if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
      if (ok) await clusterSyncWrite("subplugin.install", { url }, url);
    });
  } catch (e) { toast(t("subplugins.install_failed", { error: e.message }), true); }
}

function openUpdateModal(name) {
  const nameEl = document.getElementById("update-plugin-name");
  if (nameEl) nameEl.textContent = name;
  const modal = document.getElementById("update-modal");
  if (modal) {
    modal.dataset.pluginName = name;
    modal.classList.add("show");
    const urlInput = document.getElementById("update-url");
    if (urlInput) urlInput.value = "";
    const track = document.getElementById("update-progress-track");
    if (track) track.style.display = "none";
  }
}

function updateModalPluginName() {
  const modal = document.getElementById("update-modal");
  return (modal && modal.dataset.pluginName) || "";
}

function uploadUpdateZip(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".zip")) { toast(t("subplugins.install_zip_only"), true); return; }
  // 成员面板：更新包同样必须中继到目标服，严禁写本地
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    clusterRemoteInstallUpload(file);
    return;
  }
  const track = document.getElementById("update-progress-track");
  const bar = document.getElementById("update-progress-bar");
  track.style.display = "block";
  bar.style.width = "0%";
  const form = new FormData();
  form.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/subplugins/install/upload");
  xhr.setRequestHeader("Authorization", "Bearer " + TOKEN);
  xhr.upload.onprogress = (ev) => {
    if (ev.lengthComputable) bar.style.width = Math.round((ev.loaded / ev.total) * 100) + "%";
  };
  xhr.onload = () => {
    track.style.display = "none";
    document.getElementById("update-zip-input").value = "";
    if (xhr.status === 401) { logout(true); return; }
    try {
      const data = JSON.parse(xhr.responseText);
      if (data.code === 200 && data.data && data.data.task_id) {
        // 上传完成 → 安装转后台任务（依赖补全/热重载由任务窗展示进度）
        closeModal("update-modal");
        // 模板含 {name} 占位符，必须传参，否则 toast 显示字面量 {name}
        watchMarketTask(data.data.task_id, t("subplugins.update_success", { name: updateModalPluginName() }), (ok, task) => {
          const loaded = ok && task && task.result && task.result.loaded !== false;
          if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
        });
      } else {
        toast(data.msg || t("subplugins.update_failed", { name: updateModalPluginName() }), true);
      }
    } catch (e) { toast(t("subplugins.install_failed_response"), true); }
  };
  xhr.onerror = () => { track.style.display = "none"; toast(t("subplugins.install_failed_network"), true); };
  xhr.send(form);
}

async function updateFromUrl() {
  const url = document.getElementById("update-url").value.trim();
  if (!url) { toast(t("subplugins.install_url_required"), true); return; }
  // 成员面板：URL 更新包中继到目标成员安装（subplugin.install rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      const ok = await clusterMemberWrite("subplugin.install", { url }, updateModalPluginName() || url, 30);
      if (ok) {
        closeModal("update-modal");
        document.getElementById("update-url").value = "";
        loadSubplugins();
      }
    } catch (e) { toast(t("subplugins.update_failed", { name: updateModalPluginName() }) + " (" + (e.message || "") + ")", true); }
    return;
  }
  try {
    const res = await api("POST", "/api/subplugins/install/url", { url });
    closeModal("update-modal");
    document.getElementById("update-url").value = "";
    // URL 下载 + 安装 + 依赖补全全在任务窗展示进度
    watchMarketTask(res.data.task_id, t("subplugins.update_success", { name: updateModalPluginName() }), (ok, task) => {
      const loaded = ok && task && task.result && task.result.loaded !== false;
      if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
    });
  } catch (e) { toast(t("subplugins.update_failed", { name: updateModalPluginName() }) + " (" + (e.message || "") + ")", true); }
}

(function initDropzone() {
  document.addEventListener("DOMContentLoaded", () => {
    const dz = document.getElementById("dropzone");
    if (dz) {
      ["dragenter", "dragover"].forEach((ev) =>
        dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("dragover"); }));
      ["dragleave", "drop"].forEach((ev) =>
        dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("dragover"); }));
      dz.addEventListener("drop", (e) => {
        const file = e.dataTransfer.files && e.dataTransfer.files[0];
        if (file) uploadZip(file);
      });
    }
    const udz = document.getElementById("update-dropzone");
    if (udz) {
      ["dragenter", "dragover"].forEach((ev) =>
        udz.addEventListener(ev, (e) => { e.preventDefault(); udz.classList.add("dragover"); }));
      ["dragleave", "drop"].forEach((ev) =>
        udz.addEventListener(ev, (e) => { e.preventDefault(); udz.classList.remove("dragover"); }));
      udz.addEventListener("drop", (e) => {
        const file = e.dataTransfer.files && e.dataTransfer.files[0];
        if (file) uploadUpdateZip(file);
      });
    }
  });
})();


async function openFilesModal(name) {
  editingPlugin = name;
  document.getElementById("files-title").textContent = name + t("subplugins.files_title_suffix");
  document.getElementById("files-modal").classList.add("show");
  backToFileList();
  await refreshFileList();
}

async function refreshFileList() {
  const box = document.getElementById("file-browser");
  box.innerHTML = `<div style="color:var(--muted);padding:12px">${esc(t("subplugins.files_loading"))}</div>`;
  // 成员面板：文件清单来自目标成员（subplugin.files rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      const data = await clusterRemoteLoadFiles(editingPlugin);
      box.innerHTML = data.length
        ? data.map((f) => `<div class="file-item">
          <span class="fname">${esc(f.path)}</span>
          <span style="display:flex;align-items:center;gap:10px;flex-shrink:0">
            <span class="fsize">${fmtSize(f.size)}</span>
            ${f.editable
              ? `<button class="btn small ghost file-edit-btn" data-path="${esc(f.path)}">${esc(t("subplugins.files_edit_button"))}</button>`
              : `<span class="tag gray">${esc(t("subplugins.files_not_editable"))}</span>`}
          </span>
        </div>`).join("")
        : `<div style="color:var(--muted);padding:12px">${esc(t("subplugins.files_empty"))}</div>`;
    } catch (e) {
      box.innerHTML = `<div style="color:var(--red);padding:12px">${esc(e.message)}</div>`;
    }
    return;
  }
  try {
    const { data: rawData } = await api("GET", `/api/subplugins/${encodeURIComponent(editingPlugin)}/files`);
    const data = Array.isArray(rawData) ? rawData : [];
    box.innerHTML = data.length
      ? data.map((f) => `<div class="file-item">
          <span class="fname">${esc(f.path)}</span>
          <span style="display:flex;align-items:center;gap:10px;flex-shrink:0">
            <span class="fsize">${fmtSize(f.size)}</span>
            ${f.editable
              ? `<button class="btn small ghost file-edit-btn" data-path="${esc(f.path)}">${esc(t("subplugins.files_edit_button"))}</button>`
              : `<span class="tag gray">${esc(t("subplugins.files_not_editable"))}</span>`}
          </span>
        </div>`).join("")
      : `<div style="color:var(--muted);padding:12px">${esc(t("subplugins.files_empty"))}</div>`;
  } catch (e) {
    box.innerHTML = `<div style="color:var(--red);padding:12px">${esc(e.message)}</div>`;
  }
}

function backToFileList() {
  document.getElementById("file-editor-wrap").style.display = "none";
  document.getElementById("file-browser").style.display = "flex";
  setEditorLive("file-editor-host", false);
}

async function openFileEditor(path) {
  let data;
  try {
    // 成员面板：文件内容来自目标成员（subplugin.file.get rpc，≤180KB）
    if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
      data = await clusterRemoteReadFile(editingPlugin, path);
    } else {
      const res = await api("GET",
        `/api/subplugins/${encodeURIComponent(editingPlugin)}/file?path=${encodeURIComponent(path)}`);
      data = res.data;
    }
    if (!data || typeof data.content !== "string") throw new Error("no content");
    document.getElementById("file-browser").style.display = "none";
    document.getElementById("file-editor-wrap").style.display = "block";
    setEditorLive("file-editor-host", true);
    document.getElementById("editing-path").textContent = data.path;
    const lang = detectLanguage(data.path);
    let cur = data.content;
    const editorHost = document.getElementById("file-editor-host");
    if (editorHost && editorHost._lumenHlTimer) {
      clearTimeout(editorHost._lumenHlTimer);
      editorHost._lumenHlTimer = null;
    }
    const oldTa = document.getElementById("file-editor");
    if (oldTa && oldTa.parentNode) {
      oldTa.parentNode.replaceChild(oldTa.cloneNode(false), oldTa);
    }
    bindCodeEditor(
      "file-editor-host", "file-editor-code", "file-editor", lang,
      () => cur, (v) => { cur = v; }
    );
    document.getElementById("file-editor").value = data.content;
  } catch (e) { toast(t("subplugins.files_read_failed", { error: e.message }), true); }
}

async function saveEditingFile() {
  const path = document.getElementById("editing-path").textContent;
  const content = document.getElementById("file-editor").value;
  // 成员面板：保存到目标成员（subplugin.file.set rpc，≤180KB）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      const ok = await clusterRemoteSaveFile(editingPlugin, path, content);
      if (ok) toast(t("subplugins.files_save_success"));
    } catch (e) { toast(t("subplugins.files_save_failed", { error: e.message }), true); }
    return;
  }
  try {
    const res = await api("POST",
      `/api/subplugins/${encodeURIComponent(editingPlugin)}/file?path=${encodeURIComponent(path)}`, { content });
    toast(res.msg || t("subplugins.files_save_success"));
  } catch (e) { toast(t("subplugins.files_save_failed", { error: e.message }), true); }
}


/* 子插件注册到底栏 tab 的自定义页面默认图标（registerPage 未传 icon 时使用） */
const CUSTOM_TAB_ICON_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><path d="M17.5 14v7M14 17.5h7"/></svg>';

/* 子插件 registerPage(icon=) 可用的命名 SVG 图标（与主面板 tab 同一套描边风格）。
   命名表查询用 hasOwnProperty：防 "constructor" 等原型链键名误命中。
   子插件只能传名字查表、不能传 SVG 本身，避免向主面板注入任意标记 */
const CUSTOM_TAB_ICONS = {
  model: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="7" y="7" width="10" height="10" rx="2"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M19 5l-2 2M7 17l-2 2"/></svg>',
  bot: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 8V4M9 4h6"/><path d="M9 13v2M15 13v2"/></svg>',
  chat: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
  shield: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
  spark: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/><path d="M19 15l.9 2.1L22 18l-2.1.9L19 21l-.9-2.1L16 18l2.1-.9L19 15z"/></svg>',
  gear: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h0a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h0a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v0a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>',
  chart: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M7 15v-4M12 15V8M17 15v-6"/></svg>',
  home: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 22V12h6v10"/></svg>',
  user: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>',
  users: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
  server: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><path d="M6 6h.01M6 18h.01"/></svg>',
  database: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>',
  map: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M1 6v16l7-4 8 4 7-4V2l-7 4-8-4-7 4z"/><path d="M8 2v16M16 6v16"/></svg>',
  box: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="m3.3 7 8.7 5 8.7-5M12 22V12"/></svg>',
  gift: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13"/><path d="M19 12v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7"/><path d="M7.5 8a2.5 2.5 0 0 1 0-5C11 3 12 8 12 8s1-5 4.5-5a2.5 2.5 0 0 1 0 5"/></svg>',
  trophy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6"/><path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18"/><path d="M4 22h16"/><path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22"/><path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22"/><path d="M18 2H6v7a6 6 0 0 0 12 0V2Z"/></svg>',
  crown: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="m3 7 4 4 5-6 5 6 4-4v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>',
  coin: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M16 8h-6a2 2 0 1 0 0 4h4a2 2 0 1 1 0 4H8"/><path d="M12 18V6"/></svg>',
  fire: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"/></svg>',
  zap: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/></svg>',
  heart: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>',
  star: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="m12 2 3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01z"/></svg>',
  bell: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
  clock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/></svg>',
  calendar: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/></svg>',
  music: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>',
  image: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>',
  link: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>',
  lock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>',
  book: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/></svg>',
  code: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="m16 18 6-6-6-6"/><path d="m8 6-6 6 6 6"/></svg>',
  terminal: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="m4 17 6-6-6-6"/><path d="M12 19h8"/></svg>',
  globe: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M2 12h20"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>'
};

/** 子插件页面图标 HTML（侧栏 / 底栏 tab / 「其它」面板三处共用）：
    1. 命中命名表 → 与主面板同风格的 SVG（子插件只能传名字查表，不能传 SVG 本身）；
    2. 含 emoji / 非 ASCII 字符 → span.icon-text 按系统 emoji 字体渲染字符
       （esc() 转义防注入；纯 ASCII 文本不落此分支，传错图标名时不会显示难看的错误文本）；
    3. 其它（未传 / 纯 ASCII 未知值）→ 默认四方块 SVG。 */
function customIconHtml(icon) {
  if (icon && Object.prototype.hasOwnProperty.call(CUSTOM_TAB_ICONS, icon)) {
    return CUSTOM_TAB_ICONS[icon];
  }
  if (icon && /[^\u0000-\u007F]/.test(icon)) {
    return `<span class="icon-text">${esc(String(icon))}</span>`;
  }
  return CUSTOM_TAB_ICON_SVG;
}

async function loadCustomPages() {
  let pages = [];
  // 成员面板：自定义页面来自子插件本机注册且其 API 无法代理——一律清空
  // （显示主服页面会导致「看着是成员、实际操作主服」的错位）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    pages = [];
  } else {
    try {
      const { data } = await api("GET", "/api/custom_pages");
      pages = Array.isArray(data) ? data : [];
    } catch (e) { pages = []; }
  }

  const nav_ = document.getElementById("custom-nav");
  if (nav_) {
    // 桌面侧栏空间充足：无论注册到 tab 还是「其它」，全部展示。
    // 图标与底栏 tab / 「其它」面板同源（customIconHtml）：命名 SVG / 字符图标 / 默认 SVG
    nav_.innerHTML = pages.map((p) =>
      `<button class="nav-item custom-nav-btn" data-page="custom-${esc(p.id)}"
        data-custom-url="${esc(p.url)}" data-custom-title="${esc(p.title)}">
        ${customIconHtml(p.icon)}
        ${esc(p.title)}</button>`).join("");
  }

  /* 「其它」按钮仅在该面板确实有页面时才显示，避免空入口撑稀底栏 */
  const tabMore = document.getElementById("tab-more");
  if (tabMore) tabMore.style.display = pages.some((p) => !p.tab) ? "" : "none";

  /* tab=True 的页面注册为底栏 tab（插到「其它」之前）；其余进「其它」面板。
     重新加载时先移除旧按钮，避免子插件热重载后重复堆积 */
  const tabBar = document.getElementById("tabbar-scroll");
  if (tabBar) {
    tabBar.querySelectorAll(".custom-tab-btn").forEach((b) => b.remove());
    pages.filter((p) => p.tab).forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "tab-item custom-tab-btn";
      btn.dataset.page = "custom-" + p.id;
      btn.dataset.customUrl = p.url || "";
      btn.dataset.customTitle = p.title || "";
      btn.title = p.title || "";
      // 图标渲染与桌面侧栏 / 「其它」面板同源（customIconHtml）
      btn.innerHTML = customIconHtml(p.icon);
      const lbl = document.createElement("span");
      lbl.textContent = p.title || "";
      btn.appendChild(lbl);
      tabBar.insertBefore(btn, tabMore);
    });
  }
  requestAnimationFrame(syncTabbarEdges);

  const moreList = document.getElementById("more-sheet-list");
  const sheetPages = pages.filter((p) => !p.tab);
  if (moreList) {
    moreList.innerHTML = sheetPages.length
      ? sheetPages.map((p) =>
          `<button class="more-item custom-more-btn" data-page="custom-${esc(p.id)}"
            data-custom-url="${esc(p.url)}" data-custom-title="${esc(p.title)}">
            ${customIconHtml(p.icon)}<span>${esc(p.title)}</span></button>`).join("")
      : "";
  }
  const moreCustom = document.getElementById("more-sheet-custom");
  if (moreCustom) moreCustom.style.display = sheetPages.length ? "" : "none";
}

function openMoreSheet() {
  const mask = document.getElementById("more-sheet-mask");
  if (mask) mask.classList.add("show");
}

function closeMoreSheet() {
  const mask = document.getElementById("more-sheet-mask");
  if (mask) mask.classList.remove("show");
}


/* 实时日志（SSE 流 + 级别/关键词筛选）*/
const LOG_LV_META = {
  info: ["INFO", "#30d158"],
  warn: ["WARN", "#ff9f0a"],
  error: ["ERROR", "#ff453a"],
  debug: ["DEBUG", "#64d2ff"],
};
const logView = {
  entries: [],      // 最近 500 条全量（含被筛掉的行，改筛选时全量重放）
  levels: new Set(Object.keys(LOG_LV_META)),
  terms: [],        // 关键词（空格分隔 AND，小写）
  paused: false,
  counts: { info: 0, warn: 0, error: 0, debug: 0 },
};

function normLogLevel(lv) {
  lv = (lv || "").toLowerCase();
  if (lv === "warn" || lv === "warning") return "warn";
  if (lv === "error" || lv === "critical" || lv === "fatal") return "error";
  if (lv === "debug" || lv === "trace") return "debug";
  return "info";
}

function logPassFilter(e) {
  if (!logView.levels.has(e.lv)) return false;
  if (logView.terms.length) {
    const hay = (String(e.msg || "") + "\n" + String(e.plugin || "")).toLowerCase();
    if (!logView.terms.every((w) => hay.includes(w))) return false;
  }
  return true;
}

function logMsgHtml(msg) {
  let s = esc(msg);
  for (const term of logView.terms) {
    try {
      s = s.replace(new RegExp("(" + term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + ")", "gi"),
        '<mark class="log-mark">$1</mark>');
    } catch (e) { /* 忽略非法正则 */ }
  }
  return s;
}

function logLineHtml(e) {
  const time = String(e.time || "").slice(11) || e.time || "";
  return `<span class="t">${esc(time)}</span>` +
    `<span class="lv lv-${e.lv}">${LOG_LV_META[e.lv][0]}</span>` +
    `<span class="src">[${esc(e.plugin || "?")}]</span>${logMsgHtml(e.msg || "")}`;
}

function logUpdateCounts() {
  const box = document.getElementById("log-box");
  document.querySelectorAll("#log-lvchips .log-lvn").forEach((n) => {
    n.textContent = String(logView.counts[n.dataset.lv] || 0);
  });
  const meta = document.getElementById("log-meta");
  if (meta) {
    meta.textContent = t("logs.meta", {
      shown: box ? box.childNodes.length : 0,
      total: logView.entries.length,
    });
  }
}

function renderLogChips() {
  const el = document.getElementById("log-lvchips");
  if (!el) return;
  el.innerHTML = Object.entries(LOG_LV_META).map(([lv, [label, color]]) => {
    const on = logView.levels.has(lv);
    const style = on ? `border-color:${color}66;background:${color}1a;color:${color}` : "";
    return `<button class="log-lvchip" data-lv="${lv}" style="${style}" title="${esc(t("logs.level_toggle_hint"))}">` +
      `${label}<span class="log-lvn" data-lv="${lv}">0</span></button>`;
  }).join("");
}

function appendLog(entry) {
  const e = {
    time: entry.time, plugin: entry.plugin, msg: entry.msg,
    lv: normLogLevel(entry.level),
  };
  logView.entries.push(e);
  logView.counts[e.lv] = (logView.counts[e.lv] || 0) + 1;
  while (logView.entries.length > 500) {
    const dropped = logView.entries.shift();
    logView.counts[dropped.lv] = Math.max(0, (logView.counts[dropped.lv] || 0) - 1);
  }
  const box = document.getElementById("log-box");
  if (box && logPassFilter(e)) {
    const line = document.createElement("div");
    line.className = "log-line";
    line.innerHTML = logLineHtml(e);
    box.appendChild(line);
    while (box.childNodes.length > 800) box.removeChild(box.firstChild);
    const cb = document.getElementById("log-autoscroll");
    if (cb && cb.checked) box.scrollTop = box.scrollHeight;
  }
  logUpdateCounts();
}

function renderLogAll() {
  const box = document.getElementById("log-box");
  if (!box) return;
  box.innerHTML = logView.entries.filter(logPassFilter)
    .map((e) => `<div class="log-line">${logLineHtml(e)}</div>`).join("")
    || `<div class="log-empty">${esc(t("logs.empty_filtered"))}</div>`;
  const cb = document.getElementById("log-autoscroll");
  if (cb && cb.checked) box.scrollTop = box.scrollHeight;
  logUpdateCounts();
}

function resetLogView() {
  logView.entries = [];
  logView.counts = { info: 0, warn: 0, error: 0, debug: 0 };
  const box = document.getElementById("log-box");
  if (box) box.innerHTML = "";
  logUpdateCounts();
}

function setLogPaused(paused) {
  logView.paused = paused;
  const btn = document.getElementById("log-pause-btn");
  if (btn) {
    // data-i18n 跟随语言切换刷新按钮文案
    btn.setAttribute("data-i18n", paused ? "logs.resume" : "logs.pause");
    btn.textContent = t(paused ? "logs.resume" : "logs.pause");
  }
  const dot = document.getElementById("log-dot");
  if (dot) dot.classList.toggle("paused", paused);
  if (paused) {
    closeLogStream();
    const status = document.getElementById("log-status");
    if (status) status.textContent = t("logs.status_paused");
  }
}

async function initLogs() {
  closeLogStream();
  if (typeof stopMemberLogPolling === "function") stopMemberLogPolling();
  const generation = logGeneration;
  resetLogView();
  renderLogChips();
  const status = document.getElementById("log-status");
  if (status) status.textContent = t("logs.status_connecting");
  // 成员面板：SSE 仅本服；改走 logs.tail 轮询（末条签名增量，5s 一轮）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await startMemberLogPolling();
    return;
  }
  try {
    const { data } = await api("GET", "/api/logs");
    if (generation !== logGeneration || currentPage !== "logs") return;
    (data || []).forEach(appendLog);
  } catch (e) {
    if (generation !== logGeneration) return;
    if (status) status.textContent = t("logs.status_load_failed");
  }
  if (generation !== logGeneration || currentPage !== "logs" || document.hidden || logView.paused) return;
  const source = new EventSource("/api/logs/stream?token=" + encodeURIComponent(TOKEN));
  logSource = source;
  source.onopen = () => {
    if (logSource === source && status) status.textContent = t("logs.status_connected");
  };
  source.onmessage = (ev) => {
    if (logSource !== source || currentPage !== "logs") return;
    try { appendLog(JSON.parse(ev.data)); } catch (e) { /* 忽略无效事件 */ }
  };
  source.onerror = () => {
    if (logSource === source && status) status.textContent = t("logs.status_reconnecting");
  };
}

window.addEventListener("beforeunload", () => {
  closeLogStream();
  stopMetricsPolling();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    closeLogStream();
    stopMetricsPolling();
  } else if (TOKEN) {
    if (currentPage === "logs" && !logView.paused) initLogs();
    if (currentPage === "dashboard") startMetricsPolling();
  }
});

function clearLogView() {
  resetLogView();
}

// 级别筛选 chips
document.getElementById("log-lvchips").addEventListener("click", (e) => {
  const btn = e.target.closest(".log-lvchip");
  if (!btn) return;
  const lv = btn.dataset.lv;
  if (logView.levels.has(lv)) logView.levels.delete(lv); else logView.levels.add(lv);
  if (logView.levels.size === 0) logView.levels = new Set(Object.keys(LOG_LV_META));
  renderLogChips();
  renderLogAll();
});

// 关键词过滤（防抖）
let logFilterTimer = null;
document.getElementById("log-filter").addEventListener("input", (e) => {
  logView.terms = e.target.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  clearTimeout(logFilterTimer);
  logFilterTimer = setTimeout(renderLogAll, 180);
});

// 暂停 / 继续
document.getElementById("log-pause-btn").addEventListener("click", () => {
  if (logView.paused) {
    setLogPaused(false);
    initLogs();
  } else {
    setLogPaused(true);
  }
});




let pipPackagesCache = [];
let pipPackageFilterTimer = null;
let pipLastRenderedQuery = null;

async function loadPipPackages() {
  const cfgBox = document.getElementById("pip-config-box");
  const grid = document.getElementById("pip-packages-grid");
  if (cfgBox) cfgBox.innerHTML = '<div class="empty-state">' + esc(t("common.loading_config")) + '</div>';
  if (grid) grid.innerHTML = '<div class="empty-state">' + esc(t("common.loading_config")) + '</div>';

  // 成员面板：包清单走 pip.list rpc；本服 pip 配置卡不适用（禁改键含 pip 段）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (cfgBox) cfgBox.innerHTML = "";
    try {
      await clusterRemoteLoadPip();
    } catch (e) {
      pipPackagesCache = [];
      renderPipTable([]);
      toast(t("pip_page.config_load_failed", { error: e.message }), true);
    }
    return;
  }

  try {
    const { data: cfg } = await api("GET", "/api/pip/config");
    renderPipConfig(cfg);
  } catch (e) {
    if (cfgBox) cfgBox.innerHTML = '<div class="empty-state error">' + esc(t("pip_page.config_load_failed", { error: e.message })) + '</div>';
  }

  try {
    const { data: pkgs } = await api("GET", "/api/pip/list");
    pipPackagesCache = Array.isArray(pkgs) ? pkgs : [];
    pipLastRenderedQuery = null;
    filterPipPackages(true);
  } catch (e) {
    pipPackagesCache = [];
    renderPipTable([]);
  }
}

function renderPipConfig(cfg) {
  const box = document.getElementById("pip-config-box");
  if (!box) return;
  if (!cfg) { box.innerHTML = ""; return; }
  const enableTag = cfg.enable
    ? '<span class="tag green">' + esc(t("common.enabled")) + '</span>'
    : '<span class="tag gray">' + esc(t("common.disabled")) + '</span>';
  box.innerHTML =
    '<div class="form-row" style="border:none;padding:6px 0">' +
      '<label>' + esc(t("pip_page.index_url")) + '<span class="desc">' + esc(t("pip_page.config_tip")) + '</span></label>' +
      '<div class="ctrl"><div style="padding:10px 0;font-family:monospace;font-size:13px;word-break:break-all">' + esc(cfg.index_url || t("common.not_set")) + '</div></div>' +
    '</div>' +
    '<div class="form-row" style="border:none;padding:6px 0">' +
      '<label>' + esc(t("common.status")) + '</label>' +
      '<div class="ctrl"><div style="padding:10px 0">' + enableTag + '</div></div>' +
    '</div>';
}

function renderPipTable(pkgs) {
  const grid = document.getElementById("pip-packages-grid");
  if (!grid) return;
  if (!pkgs || !pkgs.length) {
    grid.innerHTML = '<div class="empty-state">' + esc(t("pip_page.no_packages")) + '</div>';
    return;
  }
  grid.innerHTML = pkgs.map((p) => {
    const protectedTag = p.protected
      ? ' <span class="tag gray">' + esc(t("pip_page.protected")) + '</span>'
      : "";
    const uninstallBtn = p.protected
      ? '<button class="btn small ghost" disabled>' + esc(t("pip_page.protected")) + '</button>'
      : '<button class="btn small danger pip-uninstall-btn" data-name="' + esc(p.name) + '">' + esc(t("pip_page.uninstall")) + '</button>';
    return '<div class="pip-pkg-card">' +
      '<span class="pkg-marker" aria-hidden="true"></span>' +
      '<div class="pkg-info">' +
        '<div class="pkg-name">' + esc(p.name) + protectedTag + '</div>' +
        '<div class="pkg-meta">' +
          '<span class="pkg-version">' + esc(p.version || "unknown") + '</span>' +
          uninstallBtn +
        '</div>' +
      '</div>' +
    '</div>';
  }).join("");
}

function queuePipPackageFilter() {
  if (pipPackageFilterTimer) clearTimeout(pipPackageFilterTimer);
  pipPackageFilterTimer = setTimeout(() => {
    pipPackageFilterTimer = null;
    filterPipPackages();
  }, 140);
}

function filterPipPackages(force = false) {
  const input = document.getElementById("pip-search-input");
  const query = (input ? input.value : "").trim().toLowerCase();
  if (!force && query === pipLastRenderedQuery) return;
  pipLastRenderedQuery = query;
  const filtered = !query ? pipPackagesCache : pipPackagesCache.filter((p) =>
    (p.name || "").toLowerCase().includes(query) ||
    (p.version || "").toLowerCase().includes(query)
  );
  requestAnimationFrame(() => {
    if (query === pipLastRenderedQuery) renderPipTable(filtered);
  });
}

async function pipInstall() {
  const input = document.getElementById("pip-install-input");
  const val = (input ? input.value : "").trim();
  if (!val) { toast(t("pip_page.input_empty"), true); return; }
  const packages = val.split(/[\s,]+/).filter(Boolean);
  if (!packages.length) { toast(t("pip_page.input_empty"), true); return; }
  if (input) input.value = "";
  // 成员面板：安装到目标成员（rpc 后台执行，回执超时属预期，以清单为准）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemotePipInstall(packages);
    return;
  }
  // B3 全局应用通道：先询问是否同步成员（成员侧各自后台线程安装，与本地任务并行；
  // 成员安装耗时可能超过 rpc 窗口，回执超时属预期，最终以 pip 跨服清单为准）
  if (typeof clusterSyncWrite === "function") await clusterSyncWrite("pip.install", { packages }, packages.join("、"));
  try {
    const { data } = await api("POST", "/api/pip/install", { packages });
    if (data && data.task_id) {
      openPipLogModal(data.task_id);
    } else {
      toast(t("pip_page.install_started"));
      loadPipPackages();
    }
  } catch (e) { toast(t("pip_page.install_failed", { error: e.message }), true); }
}

async function pipUninstall(name) {
  if (!await customConfirm(t("pip_page.uninstall_confirm", { package: name }))) return;
  // 成员面板：从目标成员卸载
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemotePipUninstall(name);
    return;
  }
  try {
    const res = await api("POST", "/api/pip/uninstall", { package: name });
    toast(res.msg || t("pip_page.uninstall_success"));
    loadPipPackages();
    if (typeof clusterSyncWrite === "function") await clusterSyncWrite("pip.uninstall", { package: name }, name);  // B3 全局应用通道
  } catch (e) { toast(t("pip_page.uninstall_failed", { error: e.message }), true); }
}


function openPipLogModal(taskId) {
  const pre = document.getElementById("pip-log-pre");
  if (pre) pre.textContent = "";
  document.getElementById("pip-log-modal").classList.add("show");
  hideBgRunningIndicator();
  startPipTaskPolling(taskId);
}

function startPipTaskPolling(taskId) {
  if (pipPollTimer) { clearInterval(pipPollTimer); pipPollTimer = null; }
  pipTaskState = {
    taskId, done: false, success: false, subpluginName: "",
    status: "running", msg: "", doneHandled: false, reloadShown: false,
    reloadRequired: false, failCount: 0,
  };
  updatePipLogStatus();
  pollPipTask();
  pipPollTimer = setInterval(pollPipTask, 800);
}

async function pollPipTask() {
  if (!pipTaskState) return;
  /* 入口捕获任务身份，await 期间若 pipTaskState 被新任务覆盖则放弃本次结果 */
  const myState = pipTaskState;
  const myTaskId = pipTaskState.taskId;
  try {
    const { data } = await api("GET", "/api/pip/task/" + myTaskId);
    if (!pipTaskState || pipTaskState !== myState) return;
    myState.failCount = 0;
    const lines = Array.isArray(data.log_lines) ? data.log_lines : [];
    const pre = document.getElementById("pip-log-pre");
    if (pre) {
      pre.textContent = lines.join("\n");
      const isNearBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 50;
      if (isNearBottom) pre.scrollTop = pre.scrollHeight;
    }
    /* pip 任务可选进度条：后端返回 progress 字段时显示，否则隐藏 */
    const pwrap = document.getElementById("pip-progress-wrap");
    if (pwrap) {
      const pct = data.progress || 0;
      if (pct > 0 || data.progress_label) {
        pwrap.style.display = "";
        const bar = document.getElementById("pip-progress-bar");
        if (bar) bar.style.width = (pct || 0) + "%";
        const lbl = document.getElementById("pip-progress-label");
        if (lbl) lbl.textContent = data.progress_label || "";
        const pctEl = document.getElementById("pip-progress-pct");
        if (pctEl) pctEl.textContent = pct > 0 ? pct + "%" : "";
      }
    }
    myState.status = data.status || "running";
    myState.done = !!data.done;
    myState.success = !!data.success;
    myState.subpluginName = data.subplugin_name || "";
    myState.installationSuccess = !!data.installation_success;
    myState.reloadSuccess = data.reload_success;
    myState.reloadRequired = !!data.reload_required;
    myState.msg = data.msg || "";
    updatePipLogStatus();
    if (data.done && !myState.doneHandled) {
      myState.doneHandled = true;
      if (pipPollTimer) { clearInterval(pipPollTimer); pipPollTimer = null; }
      onPipTaskDone();
    }
  } catch (e) {
    if (!pipTaskState || pipTaskState !== myState) return;
    const emsg = String((e && e.message) || "");
    /* 鉴权失败：清理轮询，避免在 logout 后形成无限循环（TOKEN 已被 logout 清空即为鉴权失败） */
    if (!TOKEN || emsg.indexOf("login_expired") !== -1 || emsg.indexOf("401") !== -1) {
      if (pipPollTimer) { clearInterval(pipPollTimer); pipPollTimer = null; }
      return;
    }
    myState.failCount = (myState.failCount || 0) + 1;
    if (myState.failCount > 10) {
      if (pipPollTimer) { clearInterval(pipPollTimer); pipPollTimer = null; }
      toast(t("pip_log_modal.poll_failed"), true);
    }
  }
}

function updatePipLogStatus() {
  const statusEl = document.getElementById("pip-log-status");
  const bgBtn = document.getElementById("pip-log-bg-btn");
  if (!pipTaskState || !statusEl) return;
  if (!pipTaskState.done) {
    statusEl.textContent = t("pip_log_modal.installing");
    statusEl.className = "tag blue";
    if (bgBtn) bgBtn.style.display = "";
  } else if (pipTaskState.success) {
    statusEl.textContent = t("pip_log_modal.success");
    statusEl.className = "tag green";
    if (bgBtn) bgBtn.style.display = "none";
  } else {
    statusEl.textContent = t("pip_log_modal.failed");
    statusEl.className = "tag red";
    if (bgBtn) bgBtn.style.display = "none";
  }
}

function onPipTaskDone() {
  const modal = document.getElementById("pip-log-modal");
  const myState = pipTaskState;
  if (currentPage === "packages") loadPipPackages();
  if (modal.classList.contains("show")) {
    if (myState && myState.success) {
      setTimeout(() => {
        if (pipTaskState === myState && pipTaskState.done && pipTaskState.success &&
            document.getElementById("pip-log-modal").classList.contains("show")) {
          closePipLogModal();
        }
      }, 3000);
    }
  } else {
    if (pipTaskState) {
      toast(pipTaskState.success ? t("pip_log_modal.success") : t("pip_log_modal.failed"), !pipTaskState.success);
      hideBgRunningIndicator();
      if (pipTaskState.success && pipTaskState.subpluginName && pipTaskState.reloadRequired && !pipTaskState.reloadShown) {
        pipTaskState.reloadShown = true;
        showReloadPrompt("reload_prompt.dependencies_installed", pipTaskState.subpluginName);
      }
    }
  }
}

function closePipLogModal() {
  const modal = document.getElementById("pip-log-modal");
  modal.classList.remove("show");
  if (!pipTaskState) return;
  if (!pipTaskState.done) {
    showBgRunningIndicator();
  } else {
    hideBgRunningIndicator();
    if (pipTaskState.success && pipTaskState.subpluginName && pipTaskState.reloadRequired && !pipTaskState.reloadShown) {
      pipTaskState.reloadShown = true;
      showReloadPrompt("reload_prompt.dependencies_installed", pipTaskState.subpluginName);
    }
  }
}

function backgroundPipLog() {
  closePipLogModal();
}

function reopenPipLog() {
  if (!pipTaskState) return;
  const pre = document.getElementById("pip-log-pre");
  if (pre) pre.textContent = "";
  document.getElementById("pip-log-modal").classList.add("show");
  hideBgRunningIndicator();
  pollPipTask();
  if (pipTaskState && !pipTaskState.done && !pipPollTimer) {
    pipPollTimer = setInterval(pollPipTask, 800);
  }
}

function showBgRunningIndicator() {
  const btn = document.getElementById("bg-running-btn");
  if (btn) btn.style.display = "flex";
}

function hideBgRunningIndicator() {
  const btn = document.getElementById("bg-running-btn");
  if (btn) btn.style.display = "none";
}


function showReloadPrompt(messageKey, subpluginName) {
  reloadPromptState = {
    subpluginName: subpluginName || "",
    isConfig: messageKey === "reload_prompt.message_config",
  };
  const msgEl = document.getElementById("reload-prompt-message");
  if (subpluginName) {
    msgEl.textContent = t(messageKey, { name: subpluginName });
  } else {
    msgEl.textContent = t(messageKey);
  }
  const nowBtn = document.getElementById("reload-prompt-now");
  nowBtn.textContent = t("reload_prompt.execute_now");
  nowBtn.disabled = false;
  document.getElementById("reload-prompt-later").disabled = false;
  document.getElementById("reload-prompt-modal").classList.add("show");
}

function closeReloadPrompt() {
  document.getElementById("reload-prompt-modal").classList.remove("show");
}

function reloadPromptLater() {
  if (reloadPromptState && reloadPromptState.isConfig) {
    localStorage.setItem("lumen_pending_reload", "1");
  }
  closeReloadPrompt();
}

async function executeReloadNow() {
  if (!reloadPromptState) return;
  const nowBtn = document.getElementById("reload-prompt-now");
  const laterBtn = document.getElementById("reload-prompt-later");
  // 成员面板：子插件重载走 rpc；全服重载是 gateway-global，禁用
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (!reloadPromptState.subpluginName) {
      closeReloadPrompt();
      toast(t("clusterui.nodescope_global_forbidden"), true);
      return;
    }
    nowBtn.textContent = t("reload_prompt.reloading");
    nowBtn.disabled = true;
    laterBtn.disabled = true;
    const ok = await clusterRemoteReloadSubplugin(reloadPromptState.subpluginName);
    nowBtn.textContent = ok ? t("reload_prompt.reload_success") : t("reload_prompt.reload_failed");
    if (ok) localStorage.removeItem("lumen_pending_reload");
    setTimeout(() => {
      closeReloadPrompt();
      nowBtn.disabled = false;
      laterBtn.disabled = false;
    }, 1200);
    return;
  }
  nowBtn.textContent = t("reload_prompt.reloading");
  nowBtn.disabled = true;
  laterBtn.disabled = true;
  try {
    let res;
    if (reloadPromptState.subpluginName) {
      res = await api("POST", "/api/subplugins/" + encodeURIComponent(reloadPromptState.subpluginName) + "/reload");
    } else {
      res = await api("POST", "/api/reload");
    }
    nowBtn.textContent = t("reload_prompt.reload_success");
    toast(res.msg || t("reload_prompt.reload_success"));
    localStorage.removeItem("lumen_pending_reload");
    setTimeout(() => {
      closeReloadPrompt();
      nowBtn.disabled = false;
      laterBtn.disabled = false;
      if (reloadPromptState && reloadPromptState.subpluginName && currentPage === "subplugins") loadSubplugins();
    }, 1200);
  } catch (e) {
    nowBtn.textContent = t("reload_prompt.reload_failed");
    toast(t("reload_prompt.reload_failed", { error: e.message }), true);
    setTimeout(() => {
      nowBtn.textContent = t("reload_prompt.execute_now");
      nowBtn.disabled = false;
      laterBtn.disabled = false;
    }, 1500);
  }
}


function installSubpluginDeps(name) {
  editingDepsPlugin = name;
  const deps = subpluginDepsCache[name] || [];
  const msgEl = document.getElementById("install-deps-message");
  msgEl.textContent = t("subplugins.install_deps_question", { name, deps: deps.join(" ") });
  document.getElementById("manual-install-wrap").style.display = "none";
  document.getElementById("install-deps-modal").classList.add("show");
}

async function autoInstallDeps() {
  const name = editingDepsPlugin;
  if (!name) return;
  closeModal("install-deps-modal");
  // 成员面板：依赖装到目标成员（subplugin.deps.install rpc，后台执行）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    await clusterRemoteInstallDeps(name);
    return;
  }
  try {
    const { data } = await api("POST", "/api/subplugins/" + encodeURIComponent(name) + "/install-deps");
    if (data && data.task_id) {
      openPipLogModal(data.task_id);
    } else {
      toast(t("pip_page.install_started"));
      loadSubplugins();
    }
  } catch (e) { toast(t("pip_page.install_failed", { error: e.message }), true); }
}

function showManualInstall() {
  const name = editingDepsPlugin;
  const deps = subpluginDepsCache[name] || [];
  // Endstone Python 通常由 uv 管理；采用与自动安装相同的 PEP 668 兼容命令。
  const cmd = "uv pip install --system --break-system-packages -- " + deps.join(" ");
  document.getElementById("manual-install-desc").textContent = t("subplugins.manual_install_next_step", { name });
  document.getElementById("manual-install-cmd").textContent = cmd;
  document.getElementById("manual-install-wrap").style.display = "block";
}

function copyManualInstallCmd() {
  const cmd = document.getElementById("manual-install-cmd").textContent;
  copyToClipboard(cmd);
  toast(t("subplugins.manual_command_copied"));
}

function copySubpluginError(name) {
  const err = subpluginErrorCache[name] || "";
  copyToClipboard(err);
  toast(t("subplugins.error_copied"));
}

function toggleSubpluginErrorDetail(name) {
  // 通过 data-sp-name 定位卡片（⋯ 菜单在卡片外部，不能再用 closest）
  const card = document.querySelector(`.subplugin-card[data-sp-name="${cssEscape(name)}"]`);
  if (!card) return;
  const detail = card.querySelector(".error-detail");
  if (!detail) return;
  const isHidden = detail.style.display === "none";
  detail.style.display = isHidden ? "block" : "none";
}


function scrollToConfigSection(key) {
  const el = document.getElementById("config-section-" + key);
  if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
}

/* 配置分区导航：按表单实际渲染出的分区动态生成（含标题，来自 config_labels.*.section），
   不再硬编码分区清单——新增/删除配置分区时导航自动跟随 */
function buildConfigNav() {
  const nav = document.getElementById("config-nav");
  if (!nav) return;
  nav.innerHTML = "";
  document.querySelectorAll("#config-form > .section[id^='config-section-']").forEach((sec) => {
    const key = sec.id.slice("config-section-".length);
    const heading = sec.querySelector("h3");
    const btn = document.createElement("button");
    btn.className = "config-nav-btn";
    btn.dataset.target = key;
    btn.textContent = heading ? heading.textContent : key;
    btn.addEventListener("click", () => scrollToConfigSection(key));
    nav.appendChild(btn);
  });
}

function initConfigNavSpy() {
  if (configNavObserver) { configNavObserver.disconnect(); configNavObserver = null; }
  const nav = document.getElementById("config-nav");
  if (!nav) return;
  const buttons = nav.querySelectorAll(".config-nav-btn");
  const keys = Array.from(buttons).map((b) => b.dataset.target).filter(Boolean);
  const sections = keys
    .map((k) => document.getElementById("config-section-" + k))
    .filter(Boolean);
  if (!sections.length) return;
  configNavObserver = new IntersectionObserver((entries) => {
    entries.forEach((entry) => {
      if (entry.isIntersecting) {
        const id = entry.target.id.replace("config-section-", "");
        buttons.forEach((b) => {
          const isActive = b.dataset.target === id;
          b.classList.toggle("active", isActive);
          if (isActive) b.scrollIntoView({ behavior: "smooth", block: "nearest", inline: "center" });
        });
      }
    });
  }, { rootMargin: "-80px 0px -70% 0px", threshold: 0 });
  sections.forEach((s) => configNavObserver.observe(s));
}


function flattenConfig(obj, prefix, out) {
  out = out || {};
  for (const [k, v] of Object.entries(obj || {})) {
    const path = prefix ? prefix + "." + k : k;
    if (v !== null && typeof v === "object" && !Array.isArray(v)) {
      flattenConfig(v, path, out);
    } else {
      out[path] = v;
    }
  }
  return out;
}

function configNeedsReload(oldCfg, newCfg) {
  const oldFlat = flattenConfig(oldCfg);
  const newFlat = flattenConfig(newCfg);
  const allPaths = new Set([...Object.keys(oldFlat), ...Object.keys(newFlat)]);
  for (const path of allPaths) {
    if (JSON.stringify(oldFlat[path]) === JSON.stringify(newFlat[path])) continue;
    for (const prefix of CONFIG_RELOAD_PREFIXES) {
      if (path.startsWith(prefix)) return true;
    }
    if (CONFIG_RELOAD_EXACT.includes(path)) return true;
  }
  return false;
}


(async function init() {
  loadBackground();
  await loadI18n(localStorage.getItem("lumen_lang") || "auto");
  if (TOKEN) {
    try {
      await api("GET", "/api/overview");
      showApp();
      if (localStorage.getItem("lumen_pending_reload")) {
        localStorage.removeItem("lumen_pending_reload");
        showReloadPrompt("reload_prompt.message_config", "");
      }
      return;
    } catch (e) { /* token 失效，走登录 */ }
  }
  document.getElementById("login-view").style.display = "flex";
})();

let dashboardRefreshTimer = null;
function startDashboardRefresh() {
  if (dashboardRefreshTimer) return;
  dashboardRefreshTimer = setInterval(() => {
    const dash = document.getElementById("page-dashboard");
    if (TOKEN && dash && dash.style.display !== "none" &&
        document.getElementById("app-view").style.display !== "none" &&
        !document.hidden) {
      loadDashboard();
    }
  }, 10000);
}
startDashboardRefresh();

// 返回顶部按钮：滚动超过 300px 显示，点击平滑回顶。
// 显隐核心约束：回顶动画途中 scrollY 仍会经历 >300px 的区间，若仅按
// scrollY>300 判显，动画中途的 scroll 事件会把刚隐藏的按钮重新唤出
//（表现为"点击回顶后按钮不消失，要点第二次"）；固定时长的抑制窗口
// 在移动端长页面（平滑滚动可远超 1.5s）过期后同样误显。
// 改为状态驱动：_returningToTop 标记回顶进行中，期间只允许隐藏不允许
// 唤出；进入顶部区间（≤300px）或用户主动滚动交互（滚轮/触摸/按键，
// 含打断平滑滚动的场景）即清除标记；scrollend 事件与 4s 兜底超时双
// 保险，防标记悬挂导致按钮长时间不出。
let _returningToTop = false;
let _returningTopTimer = null;

window.addEventListener("scroll", () => {
  const btn = document.getElementById("back-to-top");
  if (!btn) return;
  if (window.scrollY <= 300) {
    // 已进入顶部区间：无论是否回顶中，直接隐藏并结束回顶状态
    _returningToTop = false;
    btn.classList.remove("show");
    return;
  }
  if (_returningToTop) return; // 回顶途中（scrollY 仍 >300）：不重新唤出
  btn.classList.add("show");
}, { passive: true });

// 用户主动滚动交互：立即结束"回顶中"状态（触摸打断平滑滚动是常见操作）
["wheel", "touchstart", "keydown"].forEach((evt) =>
  window.addEventListener(evt, () => { _returningToTop = false; }, { passive: true })
);
// 动画正式结束的权威事件（Chrome 114+）：结束回顶状态并按最终位置校准
if ("onscrollend" in window) {
  window.addEventListener("scrollend", () => {
    _returningToTop = false;
    const btn = document.getElementById("back-to-top");
    if (btn) btn.classList.toggle("show", window.scrollY > 300);
  });
}

function scrollToTop() {
  const btn = document.getElementById("back-to-top");
  if (btn) btn.classList.remove("show");
  _returningToTop = true;
  clearTimeout(_returningTopTimer);
  // 兜底：个别浏览器既不触发 scrollend、scroll 事件也未到达 ≤300 区间
  //（如动画被布局变化打断），超时清除标记防按钮永久失效
  _returningTopTimer = setTimeout(() => { _returningToTop = false; }, 4000);
  try {
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (e) {
    // 极旧浏览器不支持 scrollTo options：直接跳顶
    window.scrollTo(0, 0);
  }
}


let marketTaskTimer = null;
let frameworkUpdateTimer = null;
let marketInstalled = {}; // 市场 ID -> {name, version, update_available, latest_version}

async function loadMarketInstalled() {
  try {
    const res = await api("GET", "/api/market/installed");
    marketInstalled = (res.data && typeof res.data === "object" && !Array.isArray(res.data)) ? res.data : {};
  } catch (e) { marketInstalled = {}; }
  updateMarketInstalledBadges();
}

/* 已装按钮状态：已安装徽章 + 按需更新按钮（安装/更新完成后局部刷新，不重载列表） */
function applyMarketInstallBtnState(btn) {
  if (!btn) return;
  const info = marketInstalled[btn.dataset.id || ""];
  if (info) {
    btn.textContent = t("marketplace.installed_state");
    btn.disabled = true;
    btn.classList.add("installed");
  } else {
    btn.textContent = t("marketplace.install_button");
    btn.disabled = false;
    btn.classList.remove("installed");
  }
}

function updateMarketInstalledBadges() {
  document.querySelectorAll(".market-install-btn[data-id]").forEach(applyMarketInstallBtnState);
  document.querySelectorAll(".market-update-btn[data-id]").forEach((btn) => {
    const info = marketInstalled[btn.dataset.id || ""];
    btn.style.display = info && info.update_available ? "" : "none";
  });
  const detailBtn = document.getElementById("market-detail-install-btn");
  if (detailBtn && marketDetailCurrent) applyMarketDetailBtnState(detailBtn, marketDetailCurrent.id);
}

/* 市场详情弹窗底部按钮：未安装→安全安装；已装有更新→更新插件；已装无更新→已安装（禁用） */
function applyMarketDetailBtnState(btn, marketId) {
  if (!btn) return;
  const info = marketInstalled[marketId || ""];
  if (info && info.update_available) {
    btn.textContent = t("marketplace.update_button");
    btn.disabled = false;
    btn.classList.remove("installed");
  } else if (info) {
    btn.textContent = t("marketplace.installed_state");
    btn.disabled = true;
    btn.classList.add("installed");
  } else {
    btn.textContent = t("marketplace.install_button");
    btn.disabled = false;
    btn.classList.remove("installed");
  }
}

/* 市场卡片「更新」按钮：进入与子插件页面一致的市场更新流程（选版本→应用） */
async function updateFromMarketCard(marketId) {
  const info = marketInstalled[marketId];
  if (!info || !info.name) return;
  if (!subpluginMarketCache[info.name]) await loadSubplugins();
  startMarketUpdateFlow(info.name);
}

async function loadMarketplacePage() {
  // 市场安装落在本服 = gateway-global：导航已隐藏，此处兜底防直达路由
  if (typeof nodeScopeGuard === "function" && nodeScopeGuard("marketplace")) return;
  const status = document.getElementById("marketplace-status");
  const list = document.getElementById("marketplace-list");
  status.textContent = t("marketplace.loading_config");
  list.innerHTML = "";
  try {
    const res = await api("GET", "/api/market/config");
    const cfg = res.data || {};
    if (!cfg.enabled) {
      status.textContent = cfg.configured
        ? t("marketplace.disabled_hint")
        : t("marketplace.unconfigured_hint");
      return;
    }
    status.textContent = t("marketplace.secure_hint");
    await loadMarketplace();
  } catch (e) {
    status.textContent = t("marketplace.secure_hint");
    toast(e.message || t("marketplace.load_failed"), true);
  }
}

async function loadMarketplace() {
  const list = document.getElementById("marketplace-list");
  const status = document.getElementById("marketplace-status");
  const query = document.getElementById("marketplace-search").value.trim();
  const sortWrap = document.getElementById("marketplace-sort-wrap");
  const sort = (sortWrap && sortWrap.dataset.value) || "score";
  const generation = ++marketplaceGeneration;
  status.textContent = t("marketplace.loading");
  list.innerHTML = `<div style="color:var(--muted);padding:12px">${esc(t("marketplace.loading"))}</div>`;
  try {
    const [res] = await Promise.all([
      api("GET", `/api/market/plugins?limit=48&q=${encodeURIComponent(query)}&sort=${encodeURIComponent(sort)}`),
      loadMarketInstalled(),
    ]);
    if (generation !== marketplaceGeneration) return;
    const data = res.data || {};
    const items = Array.isArray(data.items) ? data.items : [];
    status.textContent = t("marketplace.results", { count: data.total || items.length });
    if (!items.length) {
      list.innerHTML = `<div style="color:var(--muted);padding:12px">${esc(t("marketplace.empty"))}</div>`;
      return;
    }
    list.innerHTML = items.map((item) => {
      const title = item.title || item.id || "";
      const inst = marketInstalled[item.id || ""] || null;
      const initial = String(title).trim().charAt(0).toUpperCase() || "?";
      // 封面走后端代理：浏览器直连市场站点会因混合内容/防盗链 Cookie 失败
      const cover = item.cover_url
        ? `<img src="/api/market/cover?url=${encodeURIComponent(item.cover_url)}&token=${encodeURIComponent(TOKEN)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">`
        : "";
      const tags = Array.isArray(item.tags) ? item.tags.slice(0, 4).map((tag) => `<span class="tag gray">${esc(tag)}</span>`).join("") : "";
      return `<div class="market-card glass" data-id="${esc(item.id || "")}" style="cursor:pointer">
        <div class="market-avatar">${cover || esc(initial)}</div>
        <div class="market-main">
          <div class="market-title-row">
            <div class="market-name" title="${esc(title)}">${esc(title)}</div>
          </div>
          <div class="market-meta">${esc(item.author || "")} · v${esc(item.latest_version || "?")}</div>
          <div class="market-desc">${esc(item.summary || "")}</div>
          ${tags ? `<div class="market-tags">${tags}</div>` : ""}
          <div class="market-footer">
            <div class="market-stats">
              <span class="stat">↓ ${esc(item.download_count || 0)}</span>
              <button class="stat market-like-btn${item.liked ? " liked" : ""}" data-id="${esc(item.id || "")}" data-liked="${item.liked ? "1" : "0"}" title="${esc(t("marketplace.like_button"))}">♥ <span class="like-count">${esc(item.like_count || 0)}</span></button>
              <span class="stat">${esc(t("marketplace.score_label"))} ${esc(item.score || 0)}</span>
            </div>
            <div class="market-actions">
              <button class="btn small ghost" data-id="${esc(item.id || "")}">${esc(t("marketplace.detail_button"))}</button>
              <button class="btn small market-update-btn" data-id="${esc(item.id || "")}" style="${inst && inst.update_available ? "" : "display:none"}">${esc(t("marketplace.update_card_button"))}</button>
              <button class="btn small market-install-btn${inst ? " installed" : ""}" data-id="${esc(item.id || "")}"${inst ? " disabled" : ""}>${esc(inst ? t("marketplace.installed_state") : t("marketplace.install_button"))}</button>
            </div>
          </div>
        </div>
      </div>`;
    }).join("");
  } catch (e) {
    status.textContent = t("marketplace.secure_hint");
    list.innerHTML = "";
    toast(e.message || t("marketplace.load_failed"), true);
  }
}

/* 统一任务日志弹窗（市场任务 / 框架更新共用）*/
let taskLogState = null;

function openTaskLogModal(taskId, title) {
  const pre = document.getElementById("task-log-pre");
  if (pre) pre.textContent = "";
  const bar = document.getElementById("task-progress-bar");
  if (bar) bar.style.width = "0%";
  const label = document.getElementById("task-progress-label");
  if (label) label.textContent = "";
  const pct = document.getElementById("task-progress-pct");
  if (pct) pct.textContent = "";
  const titleEl = document.getElementById("task-log-title");
  if (titleEl && title) titleEl.textContent = title;
  const status = document.getElementById("task-log-status");
  if (status) { status.textContent = t("task_log_modal.running"); status.className = "tag blue"; }
  document.getElementById("task-log-modal").classList.add("show");
  taskLogState = { taskId, done: false, success: false, msg: "", doneHandled: false };
}

function closeTaskLogModal() {
  document.getElementById("task-log-modal").classList.remove("show");
}

function updateTaskLogModal(task) {
  const pre = document.getElementById("task-log-pre");
  if (pre && Array.isArray(task.log_lines)) {
    pre.textContent = task.log_lines.join("\n");
    const isNearBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 50;
    if (isNearBottom) pre.scrollTop = pre.scrollHeight;
  }
  const bar = document.getElementById("task-progress-bar");
  const label = document.getElementById("task-progress-label");
  const pct = document.getElementById("task-progress-pct");
  const progress = task.progress || 0;
  if (bar) bar.style.width = progress + "%";
  if (pct) pct.textContent = progress > 0 ? progress + "%" : "";
  if (label) label.textContent = task.progress_label || "";
  const status = document.getElementById("task-log-status");
  if (status) {
    if (task.done) {
      if (task.success) {
        status.textContent = t("task_log_modal.success");
        status.className = "tag green";
        if (bar) bar.style.width = "100%";
        if (pct) pct.textContent = "100%";
      } else {
        status.textContent = t("task_log_modal.failed");
        status.className = "tag red";
      }
    } else {
      status.textContent = t("task_log_modal.running");
      status.className = "tag blue";
    }
  }
}

function watchMarketTask(taskId, successMessage, onDone) {
  if (marketTaskTimer) clearInterval(marketTaskTimer);
  openTaskLogModal(taskId, t("task_log_modal.market_task"));
  let running = false;
  const poll = async () => {
    if (running) return;
    running = true;
    try {
      const res = await api("GET", "/api/market/task/" + encodeURIComponent(taskId));
      const task = res.data || {};
      updateTaskLogModal(task);
      if (!task.done) return;
      clearInterval(marketTaskTimer); marketTaskTimer = null;
      if (task.success) {
        toast(successMessage || task.msg || t("marketplace.task_success"));
        loadSubplugins(); loadCustomPages(); loadMarketInstalled();
        setTimeout(() => { if (taskLogState && !taskLogState.doneHandled) closeTaskLogModal(); }, 2000);
      } else {
        toast(task.msg || t("marketplace.task_failed"), true);
      }
      if (taskLogState) taskLogState.doneHandled = true;
      if (typeof onDone === "function") { try { onDone(!!task.success, task); } catch (_) { /* 回调异常不影响任务流程 */ } }
    } catch (e) {
      clearInterval(marketTaskTimer); marketTaskTimer = null;
      toast(e.message || t("marketplace.task_failed"), true);
      if (typeof onDone === "function") { try { onDone(false, null); } catch (_) { /* ignore */ } }
    } finally { running = false; }
  };
  marketTaskTimer = setInterval(poll, 800);
  poll();
}

async function installMarketPlugin(marketId, version) {
  if (nodeScopeGuard("marketplace")) return;   // 市场任务无 rpc 通道 = gateway-global
  if (!await customConfirm(t("marketplace.install_confirm", { id: marketId }))) return;
  try {
    toast(t("marketplace.installing"));
    const payload = { id: marketId };
    if (version) payload.version = version;
    const res = await api("POST", "/api/market/install", payload);
    watchMarketTask(res.data.task_id, t("marketplace.install_success"), (ok, task) => {
      if (ok) marketOfferClusterApply(task);
    });
  } catch (e) { toast(e.message || t("marketplace.install_failed"), true); }
}

/* 市场安装成功后：询问是否同步安装到选定成员。
   成员各自按同一 download_url 下载并校验 sha256（不重传字节，绕开
   rpc 256KB 载荷上限）；多服时弹多选，单服退化为确认框。 */
async function marketOfferClusterApply(task) {
  if (typeof clusterApplyToMembers !== "function") return;
  const result = (task && task.result) || {};
  const url = result.download_url || "";
  if (!url) return;   // 老后端 / 依赖递归安装无 URL：静默跳过
  const label = result.name || result.market_id || "subplugin";
  await clusterApplyToMembers("subplugin.install", { url, sha256: result.sha256 || "" }, label);
}

let marketDetailCurrent = null;

function currentMarketDetailId() {
  return marketDetailCurrent ? marketDetailCurrent.id : "";
}

function installFromMarketDetail() {
  const detail = marketDetailCurrent;
  if (!detail) return;
  // 已装有更新：详情按钮即更新入口（与子插件页面更新流程一致）；未安装走安装
  const info = marketInstalled[detail.id || ""];
  if (info && info.update_available) { updateFromMarketCard(detail.id || ""); return; }
  installMarketPlugin(detail.id, "");
}

async function openMarketDetail(marketId) {
  const modal = document.getElementById("market-detail-modal");
  const content = document.getElementById("market-detail-content");
  const installBtn = document.getElementById("market-detail-install-btn");
  if (!modal || !content) return;
  marketDetailCurrent = null;
  content.innerHTML = `<div style="color:var(--muted);padding:12px 0">${esc(t("marketplace.detail_loading"))}</div>`;
  if (installBtn) installBtn.disabled = true;
  modal.classList.add("show");
  try {
    const res = await api("GET", "/api/market/plugin/" + encodeURIComponent(marketId));
    const detail = res.data || {};
    marketDetailCurrent = detail;
    renderMarketDetail(detail);
    applyMarketDetailBtnState(installBtn, detail.id);
  } catch (e) {
    content.innerHTML = `<div style="color:var(--muted);padding:12px 0">${esc(e.message || t("marketplace.detail_failed"))}</div>`;
  }
}

function formatRequiresMeta(v) {
  // 市场版本的插件级强制依赖：子插件依赖安装时自动装齐，Endstone 插件需自行安装
  const requires = (v && v.requires) || {};
  const sub = Array.isArray(requires.subplugins) ? requires.subplugins : [];
  const es = Array.isArray(requires.endstone) ? requires.endstone : [];
  if (!sub.length && !es.length) return "";
  const parts = [];
  if (sub.length) parts.push(`${esc(t("marketplace.detail_requires_subplugins"))}: ${esc(sub.join(", "))}`);
  if (es.length) parts.push(`${esc(t("marketplace.detail_requires_endstone"))}: ${esc(es.join(", "))}`);
  return `<div class="ver-meta">${parts.join(" · ")}</div>`;
}

function renderMarketDetail(detail) {
  const content = document.getElementById("market-detail-content");
  if (!content) return;
  const title = detail.title || detail.id || "";
  const initial = String(title).trim().charAt(0).toUpperCase() || "?";
  const cover = detail.cover_url
    ? `<img src="/api/market/cover?url=${encodeURIComponent(detail.cover_url)}&token=${encodeURIComponent(TOKEN)}" alt="" referrerpolicy="no-referrer" onerror="this.remove()">`
    : "";
  const tags = Array.isArray(detail.tags) && detail.tags.length
    ? `<div class="market-tags">${detail.tags.map((tag) => `<span class="tag gray">${esc(tag)}</span>`).join("")}</div>`
    : "";
  const versions = Array.isArray(detail.versions) ? detail.versions : [];
  const versionHtml = versions.map((v) => {
    const deps = Array.isArray(v.dependencies) && v.dependencies.length
      ? `<div class="ver-meta">${esc(t("marketplace.detail_dependencies"))}: ${esc(v.dependencies.join(", "))}</div>`
      : "";
    const reqs = formatRequiresMeta(v);
    const minLb = v.min_lumenbridge ? `<div class="ver-meta">${esc(t("marketplace.detail_min_lb"))}: ${esc(v.min_lumenbridge)}</div>` : "";
    const date = v.published_at ? String(v.published_at).replace("T", " ").slice(0, 16) : "";
    return `<div class="market-version-item">
      <div style="flex:1;min-width:0">
        <span class="ver">v${esc(v.version || "?")}</span>
        ${date ? ` <span class="ver-meta">${esc(date)}</span>` : ""}
        ${deps}${reqs}${minLb}
        ${v.changelog ? `<div class="ver-changelog">${esc(v.changelog)}</div>` : ""}
      </div>
      <div class="ver-install">
        <button class="btn small market-ver-install-btn" data-id="${esc(detail.id || "")}" data-version="${esc(v.version || "")}">${esc(t("marketplace.install_button"))}</button>
      </div>
    </div>`;
  }).join("");
  content.innerHTML = `
    <div class="market-detail-head">
      <div class="market-detail-cover">${cover || esc(initial)}</div>
      <div class="market-detail-info">
        <h4>${esc(title)}</h4>
        <div class="market-meta">${esc(detail.author || "")} · v${esc(detail.latest_version || "?")}${detail.category ? " · " + esc(detail.category) : ""}</div>
        <div class="market-stats">
          <span class="stat">↓ ${esc(detail.download_count || 0)}</span>
          <button class="stat market-like-btn${detail.liked ? " liked" : ""}" data-id="${esc(detail.id || "")}" data-liked="${detail.liked ? "1" : "0"}" title="${esc(t("marketplace.like_button"))}">♥ <span class="like-count">${esc(detail.like_count || 0)}</span></button>
          <span class="stat">${esc(t("marketplace.score_label"))} ${esc(detail.score || 0)}</span>
        </div>
        ${tags}
      </div>
    </div>
    <div class="market-detail-section">
      <h5>${esc(t("marketplace.detail_description"))}</h5>
      <div class="market-detail-desc">${esc(detail.description || detail.summary || "")}</div>
    </div>
    ${versions.length ? `<div class="market-detail-section">
      <h5>${esc(t("marketplace.detail_versions"))}</h5>
      <div class="market-version-list">${versionHtml}</div>
    </div>` : ""}`;
}

async function toggleMarketLike(btn) {
  const id = btn.dataset.id || "";
  if (!id || btn.disabled) return;
  const wanted = btn.dataset.liked !== "1";
  btn.disabled = true;
  try {
    const res = await api("POST", "/api/market/like", { id, liked: wanted });
    const data = res.data || {};
    updateMarketLikeButtons(id, data.liked === true || data.liked === "true", data.like_count);
  } catch (e) {
    toast(e.message || t("marketplace.like_failed"), true);
  } finally {
    btn.disabled = false;
  }
}

function updateMarketLikeButtons(id, liked, count) {
  if (!id) return;
  document.querySelectorAll(`.market-like-btn[data-id="${cssEscape(id)}"]`).forEach((b) => {
    b.dataset.liked = liked ? "1" : "0";
    b.classList.toggle("liked", liked);
    const c = b.querySelector(".like-count");
    if (c && count !== undefined && count !== null) c.textContent = count;
  });
  if (marketDetailCurrent && marketDetailCurrent.id === id) {
    marketDetailCurrent.liked = liked;
    if (count !== undefined && count !== null) marketDetailCurrent.like_count = count;
  }
}

async function reportMarketPlugin(marketId) {
  if (!marketId) return;
  const modal = document.getElementById("report-modal");
  const reasonEl = document.getElementById("report-reason");
  const contactEl = document.getElementById("report-contact");
  const submitBtn = document.getElementById("report-submit-btn");
  if (!modal || !reasonEl || !contactEl || !submitBtn) return;
  reasonEl.parentElement.parentElement.style.display = "";
  contactEl.parentElement.parentElement.style.display = "";
  reasonEl.value = "";
  contactEl.value = "";
  const labels = modal.querySelectorAll(".form-row label");
  if (labels[0]) labels[0].textContent = t("marketplace.report_reason_prompt");
  if (labels[1]) labels[1].textContent = t("marketplace.report_contact_prompt");
  modal.classList.add("show");
  reasonEl.focus();

  // close-x 与取消按钮走同一 cleanup 路径（内联 closeModal 保留，二者共存靠 removed 标志幂等），
  // 避免每次打开弹窗都给 submitBtn 累积新监听器导致重复提交
  const closeX = modal.querySelector(".close-x");
  const cancelBtn = modal.querySelector(".toolbar .btn.ghost");
  let removed = false;
  const onCancel = () => cleanup();
  const cleanup = () => {
    if (removed) return;
    removed = true;
    modal.classList.remove("show");
    submitBtn.removeEventListener("click", onOk);
    modal.removeEventListener("click", onMask);
    if (closeX) closeX.removeEventListener("click", onCancel);
    if (cancelBtn) cancelBtn.removeEventListener("click", onCancel);
  };
  const onOk = () => {
    const reason = reasonEl.value.trim();
    const contact = contactEl.value.trim();
    if (!reason) { reasonEl.focus(); return; }
    cleanup();
    submitReport(marketId, reason, contact);
  };
  const onMask = (e) => { if (e.target === modal) { cleanup(); } };
  submitBtn.addEventListener("click", onOk);
  modal.addEventListener("click", onMask);
  if (closeX) closeX.addEventListener("click", onCancel);
  if (cancelBtn) cancelBtn.addEventListener("click", onCancel);
}

async function submitReport(marketId, reason, contact) {
  try {
    await api("POST", "/api/market/report", { id: marketId, reason, contact });
    toast(t("marketplace.report_success"));
  } catch (e) { toast(e.message || t("marketplace.report_failed"), true); }
}

async function checkMarketUpdates() {
  if (nodeScopeGuard("marketplace")) return;   // 市场任务 = gateway-global
  try {
    toast(t("marketplace.checking"));
    const res = await api("POST", "/api/market/check", {});
    watchMarketCheckTask(res.data.task_id);
  } catch (e) { toast(e.message || t("marketplace.check_failed"), true); }
}

/* 检查更新任务：轮询进度 → 有更新弹"可更新子插件"卡片，无更新弹"均为最新版" */
let marketCheckTimer = null;

function watchMarketCheckTask(taskId) {
  if (marketCheckTimer) clearInterval(marketCheckTimer);
  openTaskLogModal(taskId, t("task_log_modal.market_task"));
  let running = false;
  const poll = async () => {
    if (running) return;
    running = true;
    try {
      const res = await api("GET", "/api/market/task/" + encodeURIComponent(taskId));
      const task = res.data || {};
      updateTaskLogModal(task);
      if (!task.done) return;
      clearInterval(marketCheckTimer); marketCheckTimer = null;
      if (taskLogState) taskLogState.doneHandled = true;
      closeTaskLogModal();
      if (!task.success) {
        toast(task.msg || t("marketplace.check_failed"), true);
        return;
      }
      const updates = (task.result && task.result.updates) || {};
      const pending = Object.entries(updates)
        .filter(([, info]) => info && info.available && info.market_id)
        .sort((a, b) => String(a[0]).localeCompare(String(b[0])));
      if (!pending.length) {
        showAllUpToDateModal(Object.keys(updates).length);
        return;
      }
      openUpdateCenter(pending);
    } catch (e) {
      clearInterval(marketCheckTimer); marketCheckTimer = null;
      toast(e.message || t("marketplace.check_failed"), true);
    } finally { running = false; }
  };
  marketCheckTimer = setInterval(poll, 800);
  poll();
}

/* 全部最新版提示：复用"已是最新版"弹窗（我知道了按钮居右） */
function showAllUpToDateModal(count) {
  const titleEl = document.querySelector("#latest-version-modal .latest-version-title");
  const desc = document.getElementById("latest-version-desc");
  const chip = document.getElementById("latest-version-chip");
  if (titleEl) titleEl.textContent = t("marketplace.all_up_to_date_title");
  if (desc) desc.textContent = t("marketplace.all_up_to_date_desc", { count: Number(count) || 0 });
  if (chip) chip.textContent = "✓ " + t("marketplace.all_up_to_date_chip");
  const modal = document.getElementById("latest-version-modal");
  if (modal) modal.classList.add("show");
}

/* 更新中心：可更新子插件卡片 + 单独更新 + 一键更新全部 */
let updateCenterState = null; // { pending: [[name, info], ...] }

function openUpdateCenter(pending) {
  updateCenterState = { pending: pending.map((entry) => [entry[0], entry[1]]) };
  const list = document.getElementById("update-center-list");
  const summary = document.getElementById("update-center-summary");
  if (summary) summary.textContent = t("marketplace.update_center_summary", { count: pending.length });
  refreshUpdateCenterApplyBtn();
  if (list) {
    list.innerHTML = pending.map(([name, info]) => {
      const current = String((info && info.local_version) || "?");
      const latest = String((info && info.latest_version) || "?");
      return `<div class="spu-card" data-spu-name="${esc(name)}">
        <div class="spu-head-row">
          <span class="spu-name" title="${esc(name)}">${esc(name)}</span>
          <span class="tag gray">v${esc(current)}</span>
          <span class="spu-arrow">→</span>
          <span class="tag blue">v${esc(latest)}</span>
        </div>
        <div class="spu-changelog">${esc(t("marketplace.update_loading_versions"))}</div>
        <div class="spu-actions-row">
          <div class="spu-version-select loading" data-spu-version>${buildSelect("spu-ver-" + esc(name), [{ value: latest, label: "v" + esc(latest) }], latest)}</div>
          <button class="btn small" data-spu-update data-name="${esc(name)}">${esc(t("marketplace.update_card_button"))}</button>
        </div>
      </div>`;
    }).join("");
    // 并行拉取每个插件的可更新版本列表（仅高于当前版本），填充下拉与更新日志
    pending.forEach(([name, info]) => loadSpuVersions(name, info));
  }
  const modal = document.getElementById("update-center-modal");
  if (modal) modal.classList.add("show");
}

function refreshUpdateCenterApplyBtn() {
  const applyBtn = document.getElementById("update-center-apply-btn");
  if (!applyBtn) return;
  const count = updateCenterState ? updateCenterState.pending.length : 0;
  applyBtn.textContent = t("marketplace.update_all_button") + (count ? " (" + count + ")" : "");
  applyBtn.disabled = !count;
}

async function loadSpuVersions(name, info) {
  const marketId = String((info && info.market_id) || "");
  const current = String((info && info.local_version) || "");
  let detail = null;
  try {
    const res = await api("GET", "/api/market/plugin/" + encodeURIComponent(marketId));
    detail = res.data || {};
  } catch (e) { detail = null; }
  const cards = document.querySelectorAll("#update-center-list .spu-card[data-spu-name]");
  const card = Array.from(cards).find((el) => el.dataset.spuName === name);
  if (!card || !updateCenterState) return;
  const changelogEl = card.querySelector(".spu-changelog");
  const select = card.querySelector("[data-spu-version]");
  const versions = detail && Array.isArray(detail.versions) ? detail.versions : [];
  // 只保留版本号大于当前版本的选项（与市场更新弹窗同规则）
  const newer = versions
    .filter((v) => v && typeof v === "object" && compareVersions(String(v.version || ""), current) > 0)
    .sort((a, b) => compareVersions(String(b.version || ""), String(a.version || "")));
  if (changelogEl) {
    const latestEntry = newer[0] || null;
    const text = latestEntry && latestEntry.changelog
      ? String(latestEntry.changelog)
      : (detail && (detail.summary || detail.description)) || "";
    changelogEl.textContent = text || t("marketplace.no_changelog");
  }
  if (select) {
    let opts;
    if (newer.length) {
      opts = newer.map((v) => ({ value: String(v.version || ""), label: "v" + String(v.version || "") }));
    } else {
      // 版本列表拉取失败：至少保留"更新到检查到的最新版"
      const fallback = String((info && info.latest_version) || "");
      opts = [{ value: fallback, label: "v" + (fallback || "?") }];
    }
    // 重建自定义下拉（.lumen-select），替代原生 <select>
    const inner = select.querySelector(".lumen-select");
    const selId = inner ? String(inner.getAttribute("data-select") || "") : "spu-ver";
    select.innerHTML = buildSelect(selId, opts, opts[0].value);
    select.classList.remove("loading");
  }
}

function removeUpdateCenterCard(name) {
  const list = document.getElementById("update-center-list");
  if (list) {
    const cards = list.querySelectorAll(".spu-card[data-spu-name]");
    Array.from(cards).forEach((el) => { if (el.dataset.spuName === name) el.remove(); });
  }
  if (updateCenterState) {
    updateCenterState.pending = updateCenterState.pending.filter(([n]) => n !== name);
    const summary = document.getElementById("update-center-summary");
    if (summary) summary.textContent = t("marketplace.update_center_summary", { count: updateCenterState.pending.length });
    if (!updateCenterState.pending.length) {
      closeModal("update-center-modal");
      updateCenterState = null;
      showAllUpToDateModal(0);
    } else {
      refreshUpdateCenterApplyBtn();
    }
  }
}

async function updateSpuFromCard(btn) {
  const card = btn.closest(".spu-card");
  if (!card) return;
  const name = card.dataset.spuName || "";
  const select = card.querySelector("[data-spu-version] input[type=hidden]");
  const version = select ? String(select.value || "") : "";
  if (!name) return;
  if (!await customConfirm(t("marketplace.update_confirm", { name }))) return;
  card.classList.add("updating");
  btn.disabled = true;
  try {
    const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/market-update`, { version });
    watchMarketTask(res.data.task_id, t("marketplace.update_success", { name }), (ok) => {
      if (ok) {
        removeUpdateCenterCard(name);
      } else {
        card.classList.remove("updating");
        btn.disabled = false;
      }
    });
  } catch (e) {
    card.classList.remove("updating");
    btn.disabled = false;
    toast(e.message || t("marketplace.update_failed", { name }), true);
  }
}

async function updateAllSubplugins() {
  if (nodeScopeGuard("marketplace")) return;   // 市场任务 = gateway-global
  if (!updateCenterState || !updateCenterState.pending.length) return;
  const count = updateCenterState.pending.length;
  if (!await customConfirm(t("marketplace.update_all_confirm", { count }))) return;
  const applyBtn = document.getElementById("update-center-apply-btn");
  if (applyBtn) applyBtn.disabled = true;
  document.querySelectorAll("#update-center-list .spu-card").forEach((el) => el.classList.add("updating"));
  try {
    const res = await api("POST", "/api/market/update-all", {});
    watchMarketTask(res.data.task_id, t("marketplace.update_all_success"), () => {
      closeModal("update-center-modal");
      updateCenterState = null;
    });
  } catch (e) {
    if (applyBtn) applyBtn.disabled = false;
    document.querySelectorAll("#update-center-list .spu-card").forEach((el) => el.classList.remove("updating"));
    toast(e.message || t("marketplace.update_all_failed"), true);
  }
}

/* 更新流程：单一更新按钮 → 市场更新 / 手动更新*/
function compareVersions(a, b) {
  const pa = String(a || "").split(".").map((x) => parseInt(x, 10) || 0);
  const pb = String(b || "").split(".").map((x) => parseInt(x, 10) || 0);
  const len = Math.max(pa.length, pb.length);
  for (let i = 0; i < len; i++) {
    const da = pa[i] || 0;
    const db = pb[i] || 0;
    if (da !== db) return da - db;
  }
  return 0;
}

function openUpdateFlow(name) {
  const cached = subpluginMarketCache[name] || {};
  // 非市场来源没有市场更新可选：直接进入手动更新弹窗
  if (!cached.market) { openUpdateModal(name); return; }
  // 市场更新 = gateway-global：成员面板下不进入市场更新流程（手动更新仍可用）
  if (typeof nodeScopeGuard === "function" && nodeScopeGuard("marketplace")) { openUpdateModal(name); return; }
  const modal = document.getElementById("update-choice-modal");
  if (modal) {
    modal.dataset.pluginName = name;
    modal.classList.add("show");
  }
}

function updateChoicePluginName() {
  const modal = document.getElementById("update-choice-modal");
  return (modal && modal.dataset.pluginName) || "";
}

function updateChoiceMarket() {
  const name = updateChoicePluginName();
  if (name) startMarketUpdateFlow(name);
}

function updateChoiceManual() {
  const name = updateChoicePluginName();
  closeModal("update-choice-modal");
  if (name) openUpdateModal(name);
}

async function startMarketUpdateFlow(name) {
  const cached = subpluginMarketCache[name] || {};
  const market = cached.market || {};
  const marketId = String(market.id || "");
  const currentVersion = String(cached.version || "");
  const content = document.getElementById("market-update-content");
  const applyBtn = document.getElementById("market-update-apply-btn");
  marketUpdateState = null;
  if (!marketId) { toast(t("marketplace.update_check_failed"), true); return; }
  if (applyBtn) applyBtn.disabled = true;
  if (content) content.innerHTML = `<div style="color:var(--muted);padding:12px 0">${esc(t("marketplace.update_checking"))}</div>`;
  closeModal("update-choice-modal");
  const modal = document.getElementById("market-update-modal");
  if (modal) modal.classList.add("show");
  try {
    const res = await api("GET", "/api/market/plugin/" + encodeURIComponent(marketId));
    const detail = res.data || {};
    const versions = Array.isArray(detail.versions) ? detail.versions : [];
    // 仅保留版本号大于当前版本的选项（可更新到最新或任一更高的历史版本）
    const newer = versions
      .filter((v) => v && typeof v === "object" && compareVersions(String(v.version || ""), currentVersion) > 0)
      .sort((a, b) => compareVersions(String(b.version || ""), String(a.version || "")));
    if (!newer.length) {
      closeModal("market-update-modal");
      showLatestVersionModal(name, currentVersion || String(detail.latest_version || "?"));
      return;
    }
    marketUpdateState = {
      name, marketId, detail, currentVersion,
      selectedVersion: String(newer[0].version || ""),
    };
    renderMarketUpdateContent(detail, currentVersion, newer);
  } catch (e) {
    closeModal("market-update-modal");
    toast(e.message || t("marketplace.update_check_failed"), true);
  }
}

function showLatestVersionModal(name, version) {
  const desc = document.getElementById("latest-version-desc");
  const chip = document.getElementById("latest-version-chip");
  if (desc) {
    // 插件名以占位符注入模板后统一转义，再替换为高亮 span（防 XSS 且保留样式）
    const placeholder = "\u0001";
    const text = t("marketplace.already_latest_desc", { name: placeholder, version: String(version || "?") });
    desc.innerHTML = esc(text).split(placeholder).join(`<span class="lv-name">${esc(name)}</span>`);
  }
  if (chip) chip.textContent = "v" + String(version || "?");
  const modal = document.getElementById("latest-version-modal");
  if (modal) modal.classList.add("show");
}

function renderMarketUpdateContent(detail, currentVersion, newerVersions) {
  const content = document.getElementById("market-update-content");
  const applyBtn = document.getElementById("market-update-apply-btn");
  if (!content) return;
  const title = detail.title || detail.id || "";
  const initial = String(title).trim().charAt(0).toUpperCase() || "?";
  const cover = detail.cover_url
    ? `<img src="/api/market/cover?url=${encodeURIComponent(detail.cover_url)}&token=${encodeURIComponent(TOKEN)}" alt="" referrerpolicy="no-referrer" onerror="this.remove()">`
    : "";
  const tags = Array.isArray(detail.tags) && detail.tags.length
    ? `<div class="market-tags">${detail.tags.map((tag) => `<span class="tag gray">${esc(tag)}</span>`).join("")}</div>`
    : "";
  const versionHtml = newerVersions.map((v, idx) => {
    const selected = idx === 0 ? " selected" : "";
    const deps = Array.isArray(v.dependencies) && v.dependencies.length
      ? `<div class="ver-meta">${esc(t("marketplace.detail_dependencies"))}: ${esc(v.dependencies.join(", "))}</div>`
      : "";
    const reqs = formatRequiresMeta(v);
    const minLb = v.min_lumenbridge ? `<div class="ver-meta">${esc(t("marketplace.detail_min_lb"))}: ${esc(v.min_lumenbridge)}</div>` : "";
    const date = v.published_at ? String(v.published_at).replace("T", " ").slice(0, 16) : "";
    return `<div class="market-ver-item${selected}" data-version="${esc(v.version || "")}">
      <span class="ver-radio"></span>
      <div class="ver-body">
        <span class="ver">v${esc(v.version || "?")}</span>
        ${date ? ` <span class="ver-meta">${esc(date)}</span>` : ""}
        ${deps}${reqs}${minLb}
        ${v.changelog ? `<div class="ver-changelog">${esc(v.changelog)}</div>` : ""}
      </div>
    </div>`;
  }).join("");
  content.innerHTML = `
    <div class="market-detail-head">
      <div class="market-detail-cover">${cover || esc(initial)}</div>
      <div class="market-detail-info">
        <h4>${esc(title)}</h4>
        <div class="market-update-current">
          <span>${esc(t("marketplace.update_current_version"))}</span>
          <span class="tag gray">v${esc(currentVersion || "?")}</span>
          <span>→</span>
          <span>${esc(t("marketplace.update_target_version"))}</span>
          <span class="tag blue" id="market-update-target-ver">v${esc(marketUpdateState ? marketUpdateState.selectedVersion : "")}</span>
        </div>
        <div class="market-stats">
          <span class="stat">↓ ${esc(detail.download_count || 0)}</span>
          <button class="stat market-like-btn${detail.liked ? " liked" : ""}" data-id="${esc(detail.id || "")}" data-liked="${detail.liked ? "1" : "0"}" title="${esc(t("marketplace.like_button"))}">♥ <span class="like-count">${esc(detail.like_count || 0)}</span></button>
          <span class="stat">${esc(t("marketplace.score_label"))} ${esc(detail.score || 0)}</span>
        </div>
        ${tags}
      </div>
    </div>
    <div class="market-detail-section">
      <h5>${esc(t("marketplace.detail_description"))}</h5>
      <div class="market-detail-desc">${esc(detail.description || detail.summary || "")}</div>
    </div>
    <div class="market-detail-section">
      <h5>${esc(t("marketplace.update_pick_version"))}</h5>
      <div class="market-version-list">${versionHtml}</div>
    </div>`;
  if (applyBtn) applyBtn.disabled = !marketUpdateState || !marketUpdateState.selectedVersion;
}

function selectMarketVersion(version) {
  if (!marketUpdateState) return;
  marketUpdateState.selectedVersion = version;
  document.querySelectorAll("#market-update-content .market-ver-item").forEach((el) => {
    el.classList.toggle("selected", el.dataset.version === version);
  });
  const target = document.getElementById("market-update-target-ver");
  if (target) target.textContent = "v" + version;
  const applyBtn = document.getElementById("market-update-apply-btn");
  if (applyBtn) applyBtn.disabled = !version;
}

async function applyMarketUpdate() {
  if (nodeScopeGuard("marketplace")) return;   // 市场更新任务 = gateway-global
  if (!marketUpdateState || !marketUpdateState.selectedVersion) return;
  const name = marketUpdateState.name;
  const version = marketUpdateState.selectedVersion;
  try {
    const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/market-update`, { version });
    closeModal("market-update-modal");
    marketUpdateState = null;
    watchMarketTask(res.data.task_id, t("marketplace.update_success", { name }));
  } catch (e) { toast(e.message || t("marketplace.update_failed", { name }), true); }
}

async function updateSubpluginDependencies(name) {
  if (nodeScopeGuard("marketplace")) return;   // 市场更新依赖任务 = gateway-global
  if (!await customConfirm(t("marketplace.deps_update_confirm", { name }))) return;
  try {
    const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/update-deps`, {});
    watchMarketTask(res.data.task_id, t("marketplace.deps_update_success", { name }));
  } catch (e) { toast(e.message || t("marketplace.deps_update_failed", { name }), true); }
}

/* ===== 依赖补全（requires 缺失）：分类弹窗 + 按依赖选择补全方式 =====
   子插件依赖：市场（已在售才显示）/ requirements.txt 链接 / 手动上传 zip；
   Endstone 插件依赖：requirements.txt 链接 / 手动上传 whl|zip（落盘到
   服务器 plugins 目录）→ 落盘后询问是否全服热重载（页面自动刷新恢复） */
let depsModalPlugin = "";

async function installSubpluginRequirements(name) {
  if (nodeScopeGuard("marketplace")) return;   // 市场依赖补装任务 = gateway-global
  depsModalPlugin = name;
  document.getElementById("deps-sources-modal").classList.add("show");
  await refreshDepsSources(name);
}

function closeDepsModal() {
  closeModal("deps-sources-modal");
  if (depsModalPlugin) {
    depsModalPlugin = "";
    loadSubplugins();
    loadCustomPages();
  }
}

async function refreshDepsSources(name) {
  const body = document.getElementById("deps-sources-body");
  if (!body) return;
  body.innerHTML = `<p style="margin:0;color:var(--muted)">${esc(t("subplugins.deps_loading"))}</p>`;
  let data;
  // 成员面板：探测目标成员的依赖来源（subplugin.deps.sources rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      data = await clusterRemoteLoadDepsSources(name) || {};
    } catch (e) {
      body.innerHTML = `<p style="margin:0;color:var(--red)">${esc(e.message || t("subplugins.deps_load_failed"))}</p>`;
      return;
    }
  } else {
    try {
      const res = await api("GET", `/api/subplugins/${encodeURIComponent(name)}/deps-sources`);
      data = res.data || {};
    } catch (e) {
      body.innerHTML = `<p style="margin:0;color:var(--red)">${esc(e.message || t("subplugins.deps_load_failed"))}</p>`;
      return;
    }
  }
  if (depsModalPlugin !== name) return;
  const spDeps = Array.isArray(data.subplugins) ? data.subplugins : [];
  const esDeps = Array.isArray(data.endstone) ? data.endstone : [];
  const html = [];
  if (data.unverified) {
    html.push(`<p style="margin:0 0 14px;color:var(--muted);font-size:13px">${esc(t("subplugins.deps_unverified"))}</p>`);
  }
  if (!spDeps.length && !esDeps.length) {
    html.push(`<p style="margin:0;line-height:1.7">${esc(t("subplugins.deps_all_satisfied", { name }))}</p>`);
  }
  if (spDeps.length) {
    html.push(`<h4 style="margin:0 0 4px">${esc(t("subplugins.deps_subplugin_section"))}</h4>`);
    html.push(`<p style="margin:0 0 12px;color:var(--muted);font-size:13px">${esc(t("subplugins.deps_subplugin_hint"))}</p>`);
    spDeps.forEach((d) => html.push(renderDepsRow(d, "subplugin")));
  }
  if (esDeps.length) {
    html.push(`<h4 style="margin:18px 0 4px">${esc(t("subplugins.deps_endstone_section"))}</h4>`);
    html.push(`<p style="margin:0 0 12px;color:var(--muted);font-size:13px">${esc(t("subplugins.deps_endstone_hint"))}</p>`);
    esDeps.forEach((d) => html.push(renderDepsRow(d, "endstone")));
  }
  body.innerHTML = html.join("");
}

/* 补全方式卡片图标（与「选择更新方式」弹窗同风格：彩色渐变圆底 + 白描边图标） */
const DEPS_SVG_MARKET = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 9 4 4h16l1 5"/><path d="M5 9v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9"/><path d="M9 20v-6h6v6"/></svg>';
const DEPS_SVG_LINK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>';
const DEPS_SVG_UPLOAD = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>';

function renderDepsRow(dep, kind) {
  const card = (way, icon, svg, label, desc) =>
    `<button class="update-choice-option deps-way-btn" data-way="${esc(way)}" data-kind="${esc(kind)}" data-dep="${esc(dep.name || "")}" data-url="${esc(dep.url || "")}">` +
    `<span class="update-choice-icon ${icon}">${svg}</span>` +
    `<span class="update-choice-info"><span class="update-choice-name">${esc(label)}</span>` +
    `<span class="update-choice-desc">${esc(desc)}</span></span></button>`;
  const ways = [];
  // 成员面板：市场安装任务无 rpc 通道，不提供市场方式卡（防止「看着是成员、装到主服」）
  const memberPanel = (typeof clusterPanelMember === "function" && clusterPanelMember());
  if (kind === "subplugin" && dep.in_market && !memberPanel) {
    ways.push(card("market", "market", DEPS_SVG_MARKET,
      t("subplugins.deps_via_market"), t("subplugins.deps_via_market_desc")));
  }
  if (dep.url) {
    ways.push(card("link", "link", DEPS_SVG_LINK,
      t("subplugins.deps_via_link"), t("subplugins.deps_via_link_desc")));
  }
  ways.push(card("upload", "manual", DEPS_SVG_UPLOAD,
    t("subplugins.deps_via_upload"), t("subplugins.deps_via_upload_desc")));
  // 状态徽标：未安装（红）/ 已装未加载（灰）/ 已加载（绿）
  let chip;
  if (kind === "subplugin" && !dep.installed) {
    chip = `<span class="deps-chip missing">${esc(t("subplugins.deps_status_missing"))}</span>`;
  } else if (kind === "subplugin" && !dep.loaded) {
    chip = `<span class="deps-chip muted">${esc(t("subplugins.deps_status_not_loaded", { version: dep.local_version || "?" }))}</span>`;
  } else if (kind === "endstone" && !dep.local_version) {
    chip = `<span class="deps-chip missing">${esc(t("subplugins.deps_status_missing"))}</span>`;
  } else {
    chip = `<span class="deps-chip ok">${esc(t("subplugins.deps_status_version", { version: dep.local_version || "?" }))}</span>`;
  }
  return `<div class="deps-item">` +
    `<div class="deps-item-head"><span class="deps-item-name">${esc(dep.display || dep.name || "?")}</span>${chip}</div>` +
    `${ways.join("")}</div>`;
}

async function dispatchDepsWay(way, kind, dep, url, btnEl) {
  const name = depsModalPlugin;
  if (!name) return;
  // 成员面板：link（子插件 zip）走 subplugin.install rpc；endstone 依赖走
  // subplugin.deps.endstone rpc；market 方式无 rpc 通道（renderDepsRow 已隐藏）
  const memberPanel = (typeof clusterPanelMember === "function" && clusterPanelMember());
  if (way === "market") {
    if (nodeScopeGuard("marketplace")) { btnEl.disabled = false; return; }
    // 市场方式走 install-requirements：自动补装全部可从市场获取的依赖并
    // 热重载；onDone 校验任务 result，部分缺失时如实警示（修复假成功）
    try {
      btnEl.disabled = true;
      const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/install-requirements`, {});
      watchMarketTask(res.data.task_id, null, (ok, task) => {
        const r = (task && task.result) || {};
        if (ok && r.ok === false) toast(r.message || t("subplugins.deps_partial"), true);
        refreshDepsSources(name);
      });
    } catch (e) {
      toast(e.message || t("subplugins.install_requirements_failed", { name, error: e.message }), true);
      btnEl.disabled = false;
    }
    return;
  }
  if (way === "link") {
    if (!url) return;
    if (kind === "endstone") {
      if (memberPanel) {
        try {
          btnEl.disabled = true;
          toast(t("subplugins.deps_downloading"));
          const ok = await clusterRemoteEndstoneDep({ url });
          if (ok) await refreshDepsSources(name);
        } catch (e) { toast(e.message || t("subplugins.es_save_failed"), true); }
        btnEl.disabled = false;
        return;
      }
      try {
        btnEl.disabled = true;
        toast(t("subplugins.deps_downloading"));
        const res = await api("POST", `/api/subplugins/${encodeURIComponent(name)}/endstone-dep/url`, { url });
        toast(res.msg || t("subplugins.es_saved"), false);
        await promptEsReload();
        await refreshDepsSources(name);
      } catch (e) { toast(e.message || t("subplugins.es_save_failed"), true); }
      btnEl.disabled = false;
    } else {
      if (memberPanel) {
        try {
          btnEl.disabled = true;
          const ok = await clusterMemberWrite("subplugin.install", { url }, dep && dep.display || url, 30);
          if (ok) await refreshDepsSources(name);
        } catch (e) { toast(e.message || t("subplugins.install_failed", { error: e.message }), true); }
        btnEl.disabled = false;
        return;
      }
      try {
        btnEl.disabled = true;
        // URL 下载 + 安装 + 依赖补全走任务进度窗（与其他安装入口一致）
        const res = await api("POST", "/api/subplugins/install/url", { url });
        watchMarketTask(res.data.task_id, t("subplugins.install_success"), (ok, task) => {
          const loaded = ok && task && task.result && task.result.loaded !== false;
          if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
          refreshDepsSources(name);
        });
      } catch (e) { toast(e.message || t("subplugins.install_failed", { error: e.message }), true); }
      btnEl.disabled = false;
    }
    return;
  }
  if (way === "upload") {
    const input = document.getElementById(kind === "endstone" ? "deps-es-file" : "deps-sp-file");
    if (!input) return;
    input.dataset.plugin = name;
    input.dataset.dep = dep;
    input.value = "";
    input.click();
    return;
  }
}

/* Endstone 依赖落盘成功后：询问是否立即全服热重载（等同 /reload）。
   确认 → 后台执行 + waitForWebuiRecovery 轮询恢复并自动刷新页面 */
async function promptEsReload() {
  // 服务器重载 = gateway-global（HANDOVER §7.1）：成员面板下禁用，
  // Endstone 依赖已落盘到成员，重载请到成员本机或主服面板操作
  if (nodeScopeGuard("serverReload")) return;
  const yes = await customConfirm(t("subplugins.es_reload_prompt"));
  if (!yes) { toast(t("subplugins.es_reload_later"), false); return; }
  try {
    const res = await api("POST", "/api/server/reload", {});
    waitForWebuiRecovery(res.data && res.data.task_id);
  } catch (e) {
    toast(e.message || t("subplugins.es_reload_failed"), true);
  }
}

function uploadDepsSpZip(file) {
  if (!file) return;
  if (!file.name.toLowerCase().endsWith(".zip")) { toast(t("subplugins.install_zip_only"), true); return; }
  // 成员面板：依赖补全包也须在目标服安装（否则会装到主服）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    clusterRemoteInstallUpload(file);
    return;
  }
  const form = new FormData();
  form.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/subplugins/install/upload");
  xhr.setRequestHeader("Authorization", "Bearer " + TOKEN);
  xhr.onload = () => {
    if (xhr.status === 401) { logout(true); return; }
    try {
      const data = JSON.parse(xhr.responseText);
      if (data.code === 200 && data.data && data.data.task_id) {
        // 上传完成 → 安装转后台任务（依赖补全/热重载由任务窗展示进度）
        watchMarketTask(data.data.task_id, t("subplugins.install_success"), (ok, task) => {
          const loaded = ok && task && task.result && task.result.loaded !== false;
          if (ok && !loaded) toast(t("subplugins.install_reload_hint"), true);
          if (depsModalPlugin) refreshDepsSources(depsModalPlugin);
        });
      } else {
        toast(data.msg || t("subplugins.install_failed", { error: "" }), true);
      }
    } catch (_) { toast(t("subplugins.install_failed_response"), true); }
  };
  xhr.onerror = () => toast(t("subplugins.install_failed_network"), true);
  xhr.send(form);
}

function uploadDepsEsFile(file) {
  if (!file) return;
  const lower = file.name.toLowerCase();
  if (!lower.endsWith(".whl") && !lower.endsWith(".zip")) { toast(t("subplugins.es_file_only"), true); return; }
  const name = depsModalPlugin;
  if (!name) return;
  // 成员面板：Endstone 依赖落盘到目标成员（subplugin.deps.endstone rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (file.size > 180 * 1024) {
      toast(t("subplugins.install_remote_zip_too_large", { server: clusterPanelMember() }), true);
      return;
    }
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const dataB64 = String(reader.result || "").split(",")[1] || "";
        const ok = await clusterRemoteEndstoneDep({ data_b64: dataB64, filename: file.name });
        if (ok) await refreshDepsSources(name);
      } catch (e) { toast(e.message || t("subplugins.es_save_failed"), true); }
    };
    reader.onerror = () => toast(t("subplugins.es_save_failed"), true);
    reader.readAsDataURL(file);
    return;
  }
  const form = new FormData();
  form.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", `/api/subplugins/${encodeURIComponent(name)}/endstone-dep/upload`);
  xhr.setRequestHeader("Authorization", "Bearer " + TOKEN);
  xhr.onload = async () => {
    if (xhr.status === 401) { logout(true); return; }
    try {
      const data = JSON.parse(xhr.responseText);
      if (data.code === 200) {
        toast(data.msg || t("subplugins.es_saved"), false);
        await promptEsReload();
        await refreshDepsSources(name);
      } else {
        toast(data.msg || t("subplugins.es_save_failed"), true);
      }
    } catch (_) { toast(t("subplugins.es_save_failed"), true); }
  };
  xhr.onerror = () => toast(t("subplugins.es_save_failed"), true);
  xhr.send(form);
}

/* 隐藏文件选择控件的 change 分发（data-plugin 标记当前弹窗目标） */
document.addEventListener("change", (e) => {
  if (e.target && e.target.id === "deps-sp-file") { uploadDepsSpZip(e.target.files && e.target.files[0]); return; }
  if (e.target && e.target.id === "deps-es-file") { uploadDepsEsFile(e.target.files && e.target.files[0]); }
});

async function checkFrameworkUpdate() {
  const content = document.getElementById("framework-update-content");
  if (!content) return;
  // 框架更新 = gateway-global：成员代理面板下直接禁用（不打主服接口）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    content.textContent = t("clusterui.nodescope_framework_hint");
    return;
  }
  content.textContent = t("marketplace.framework_checking");
  try {
    const res = await api("GET", "/api/updates/check");
    const data = res.data || {};
    if (!data.configured) {
      content.textContent = t("marketplace.framework_unconfigured");
      return;
    }
    if (!data.available) {
      content.textContent = t("marketplace.framework_latest", { version: data.current_version || "?" });
      return;
    }
    const staged = data.staged || {};
    if (staged.to_version) {
      // 已有下载校验完毕的暂存更新：不再显示下载按钮，
      // 提供 WebUI 一键安全热重载（等同 /reload，面板短暂下线后自动恢复）
      frameworkStagedVersion = staged.to_version;
      content.innerHTML = `${esc(t("marketplace.framework_available", { version: staged.to_version }))} <button class="btn small" style="margin-left:8px" onclick="reloadFrameworkUpdate()">${esc(t("marketplace.framework_reload_button"))}</button><div style="margin-top:7px;color:var(--muted)">${esc(t("marketplace.framework_staged_ready"))}</div>`;
      return;
    }
    frameworkStagedVersion = "";
    const latest = data.latest || {};
    const version = latest.version || "?";
    content.innerHTML = `${esc(t("marketplace.framework_available", { version }))} <button class="btn small" style="margin-left:8px" onclick="applyFrameworkUpdate()">${esc(t("marketplace.framework_apply_button"))}</button><div style="margin-top:7px;color:var(--muted)">${esc(t("marketplace.framework_reload_note"))}</div>`;
  } catch (e) {
    content.textContent = e.message || t("marketplace.framework_check_failed");
  }
}

let frameworkStagedVersion = ""; // 已暂存待热重载的目标版本（用于恢复判定与确认文案）

async function reloadFrameworkUpdate() {
  if (nodeScopeGuard("frameworkUpdate")) return;   // 框架热重载 = gateway-global
  const version = frameworkStagedVersion || "?";
  if (!await customConfirm(t("marketplace.framework_reload_confirm", { version }))) return;
  try {
    const res = await api("POST", "/api/updates/reload", {});
    waitForWebuiRecovery(res.data && res.data.task_id);
  } catch (e) {
    toast(e.message || t("marketplace.framework_reload_failed"), true);
  }
}

// 等待面板恢复：热重载期间旧 WebUI 实例停用、新实例随插件重载启动。
// 轮询无需鉴权的 /api/health：先观察到旧实例下线（sawDown），再等到
// 恢复在线即视为重载完成，自动刷新页面（无缝刷新）。若轮询一直没等到
// 下线（前置阶段失败），借助任务状态接口取回错误提示。
function waitForWebuiRecovery(taskId) {
  const overlay = document.createElement("div");
  overlay.id = "framework-reload-overlay";
  overlay.style.cssText = "position:fixed;inset:0;z-index:9999;background:rgba(15,18,25,.94);display:flex;align-items:center;justify-content:center;";
  overlay.innerHTML = `<div style="text-align:center;color:#e8eaf0;max-width:460px;padding:24px;line-height:1.8">
    <div style="font-size:17px;font-weight:600;margin-bottom:10px">${esc(t("marketplace.reload_overlay_title"))}</div>
    <div id="framework-reload-overlay-body" style="color:#9aa3b2;white-space:pre-line">${esc(t("marketplace.reload_overlay_body"))}</div></div>`;
  document.body.appendChild(overlay);

  let sawDown = false;
  let upStreak = 0;
  let busy = false;
  const timer = setInterval(async () => {
    if (busy) return;
    busy = true;
    try {
      // 1) 存活探测（无需鉴权，面板下线期间必然失败）。
      //    必须带超时：热重载瞬间旧服务器的 listen socket 关闭，已进入
      //    backlog 的连接可能永远无人处理，无超时的 fetch 会永久挂起，
      //    busy 永远为 true，轮询与超时兜底全部失效（页面卡死）。
      let up = false;
      let version = "";
      try {
        const ctrl = new AbortController();
        const abortTimer = setTimeout(() => ctrl.abort(), 3000);
        try {
          const res = await fetch("/api/health", { cache: "no-store", signal: ctrl.signal });
          if (res.ok) {
            const data = (await res.json()).data || {};
            up = true;
            version = data.version || "";
          }
        } finally { clearTimeout(abortTimer); }
      } catch (e) { up = false; }
      if (!up) { sawDown = true; upStreak = 0; return; }
      // 2) 恢复判定：曾观察到下线后重新在线；或在线版本已变成目标版本
      //    （下线窗口极短被轮询错过时兜底）
      if (sawDown || (frameworkStagedVersion && version === frameworkStagedVersion)) {
        upStreak += 1;
        if (upStreak >= 2) { clearInterval(timer); location.reload(); return; }
        return;
      }
      // 3) 一直在线且从未下线：可能任务尚未进入停用阶段，也可能前置失败
      //    （同样加超时，防止在 up 探测后面板恰好下线时挂起）
      if (taskId) {
        try {
          const res = await Promise.race([
            api("GET", "/api/market/task/" + encodeURIComponent(taskId)),
            new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), 5000)),
          ]);
          const task = res.data || {};
          if (task.done && !task.success) {
            clearInterval(timer);
            overlay.remove();
            toast(task.msg || t("marketplace.framework_reload_failed"), true);
            checkFrameworkUpdate();
            return;
          }
        } catch (e) { /* 面板下线/任务被清理/超时时忽略 */ }
      }
    } finally { busy = false; }
  }, 1500);
  // 4) 总超时兜底（5 分钟）：独立于轮询 tick，即使轮询因挂起失效也会触发，
  //    提示手动检查并提供刷新按钮
  setTimeout(() => {
    clearInterval(timer);
    const body = document.getElementById("framework-reload-overlay-body");
    if (body && document.getElementById("framework-reload-overlay")) {
      body.textContent = t("marketplace.reload_overlay_timeout");
      const btn = document.createElement("button");
      btn.className = "btn small";
      btn.style.cssText = "margin-top:14px";
      btn.textContent = t("marketplace.reload_overlay_refresh");
      btn.onclick = () => location.reload();
      body.appendChild(document.createElement("br"));
      body.appendChild(btn);
    }
  }, 300000);
}

async function applyFrameworkUpdate() {
  if (nodeScopeGuard("frameworkUpdate")) return;   // 框架更新 = gateway-global
  if (!await customConfirm(t("marketplace.framework_apply_confirm"))) return;
  const content = document.getElementById("framework-update-content");
  if (content) content.textContent = t("marketplace.framework_applying");
  try {
    const res = await api("POST", "/api/updates/apply", {});
    watchFrameworkApplyTask(res.data.task_id);
  } catch (e) {
    if (content) content.textContent = "";
    toast(e.message || t("marketplace.framework_apply_failed"), true);
  }
}

// 轮询暂存任务：任务完成 = 新 wheel 已下载校验并暂存就绪（不触发热重载）。
// 热重载不能在后台任务内直接执行（Server.reload() 会取消调度器任务导致
// 悬垂引用 → SIGSEGV 崩服），需经"幽灵所有者"两阶段安全通道触发：
// 完成后刷新框架更新状态，由「立即热重载」按钮或服务器控制台命令
// /lumen update framework -y 生效。
function watchFrameworkApplyTask(taskId) {
  if (frameworkUpdateTimer) clearInterval(frameworkUpdateTimer);
  openTaskLogModal(taskId, t("task_log_modal.framework_update"));
  let running = false;
  frameworkUpdateTimer = setInterval(async () => {
    if (running) return;
    running = true;
    try {
      const res = await api("GET", "/api/market/task/" + encodeURIComponent(taskId));
      const task = res.data || {};
      updateTaskLogModal(task);
      if (!task.done) return;
      clearInterval(frameworkUpdateTimer); frameworkUpdateTimer = null;
      if (!task.success) {
        toast(task.msg || t("marketplace.framework_apply_failed"), true);
        checkFrameworkUpdate();
        return;
      }
      toast(t("marketplace.framework_staged_ready"));
      checkFrameworkUpdate();
    } catch (e) {
      clearInterval(frameworkUpdateTimer); frameworkUpdateTimer = null;
      toast(e.message || t("marketplace.framework_apply_failed"), true);
    } finally { running = false; }
  }, 1500);
  // 兜底：任务轮询异常卡死时 120 秒后停止，避免定时器泄漏
  setTimeout(() => {
    if (frameworkUpdateTimer) { clearInterval(frameworkUpdateTimer); frameworkUpdateTimer = null; }
  }, 120000);
}

/* 连接配置：适配器卡片（v1.2.0）*/

let connectionsData = [];   // /api/connections 返回的适配器快照
let connectionsStatus = []; // 各适配器运行状态
let editingAdapterId = "";  // 编辑弹窗当前适配器 id
let configPane = "basic";   // basic | connections | filter

const ADAPTER_WIFI_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><circle cx="12" cy="20" r="1" fill="currentColor"/></svg>';
const ADAPTER_BOT_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 8V4"/><circle cx="12" cy="3" r="1" fill="currentColor"/><circle cx="9" cy="14" r="1" fill="currentColor"/><circle cx="15" cy="14" r="1" fill="currentColor"/></svg>';
const ADAPTER_CLUSTER_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="7" rx="2"/><path d="M2 12h20"/><rect x="2" y="15" width="20" height="7" rx="2"/><circle cx="6" cy="5.5" r="0.5" fill="currentColor"/><circle cx="6" cy="18.5" r="0.5" fill="currentColor"/></svg>';
const ADAPTER_GEAR_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.01a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.01a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.01a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>';
const ADAPTER_PEN_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>';

function setConfigPane(pane) {
  configPane = pane;
  const panes = [
    ["basic", "cpane-basic", "config-basic-pane"],
    ["connections", "cpane-connections", "config-connections-pane"],
    ["filter", "cpane-filter", "config-filter-pane"],
  ];
  for (const [name, btnId, paneId] of panes) {
    const btn = document.getElementById(btnId);
    const paneEl = document.getElementById(paneId);
    if (!btn || !paneEl) continue;
    btn.classList.toggle("active", pane === name);
    paneEl.style.display = pane === name ? "" : "none";
  }
  if (pane === "connections") loadConnections();
  if (pane === "filter") loadChatFilter();
}

async function loadConnections() {
  // 成员面板（gateway 选中成员）：连接页渲染该成员的"集群设置"远程视图，
  // 不再误显主服本地的连接配置（读远程、写远程，均经 node.* rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (typeof clusterRemoteLoadConnections === "function") {
      await clusterRemoteLoadConnections();
      return;
    }
  }
  try {
    const res = await api("GET", "/api/connections");
    const d = res.data || {};
    connectionsData = d.adapters || [];
    connectionsStatus = d.status || [];
    renderAdapterCards();
  } catch (e) {
    toast(e.message || t("connections.load_failed"), true);
  }
}

function adapterStatusOf(id) {
  return connectionsStatus.find((s) => String(s.id) === String(id)) || {};
}

/** 卡片右下角端点信息：集群卡片显示角色与服名，qqofficial 显示 AppID 等 */
function adapterEndpointInfo(a) {
  if (a.type === "cluster") {
    const role = String(a.role || "standalone");
    const sn = String(a.server_name || "").trim();
    if (role === "standalone") return { configured: false, text: t("connections.cluster_card_role_standalone") };
    if (!sn) return { configured: false, text: t("connections.unconfigured") };
    return { configured: true, text: (role === "gateway" ? t("connections.cluster_card_role_gateway") : t("connections.cluster_card_role_member")) + " · " + sn };
  }
  if (a.type === "qqofficial") {
    const appId = String(a.app_id || "").trim();
    const secret = String(a.app_secret || "").trim();
    if (!appId || !secret) return { configured: false, text: t("connections.unconfigured") };
    return { configured: true, text: "AppID " + appId + (a.sandbox ? " (" + t("connections.qq_sandbox_short") + ")" : "") };
  }
  const forward = Number(a.ws_type || 0) === 0;
  const target = String(a.target || "").trim();
  const port = Number(a.listen_port || 0);
  if (forward) {
    if (!target) return { configured: false, text: t("connections.unconfigured") };
    try { return { configured: true, text: t("connections.port_label") + new URL(target).port }; }
    catch { return { configured: true, text: target }; }
  }
  if (!port) return { configured: false, text: t("connections.unconfigured") };
  return { configured: true, text: "URL: ws://" + (a.listen_host || "0.0.0.0") + ":" + port };
}

function renderAdapterCards() {
  const wrap = document.getElementById("adapter-cards");
  if (!wrap) return;
  // member 角色（本服面板）：QQ 收发统一由主服中继，隐藏 QQ 适配器卡片与
  // 添加入口，仅显示多服集群卡片（其余多余适配器不再出现）
  const memberRole = typeof clusterIsMember === "function" && clusterIsMember();
  const addBtn = document.getElementById("adapter-add-btn");
  if (addBtn) addBtn.style.display = memberRole ? "none" : "";
  const visible = memberRole
    ? connectionsData.filter((a) => String(a.type) === "cluster")
    : connectionsData;
  if (!visible.length) {
    wrap.innerHTML = `<div class="empty-state">${esc(memberRole ? t("connections.member_role_empty") : t("connections.empty"))}</div>`;
    return;
  }
  wrap.innerHTML = visible.map((a) => {
    const st = adapterStatusOf(a.id);
    const isQQOfficial = a.type === "qqofficial";
    const isCluster = a.type === "cluster";
    const forward = Number(a.ws_type || 0) === 0;
    const ep = adapterEndpointInfo(a);
    let typeLabel, tagText, iconCls, iconSvg, statusCls, statusText;
    if (isCluster) {
      // 集群卡片：无 bot 连接，运行态取 /api/cluster/state 轮询快照
      const role = String(a.role || "standalone");
      tagText = role === "gateway" ? t("connections.cluster_card_role_gateway")
        : role === "member" ? t("connections.cluster_card_role_member")
        : t("connections.cluster_card_role_standalone");
      typeLabel = " · " + t("connections.type_cluster");
      const clusterConnected = !!(CLUSTER_STATE && CLUSTER_STATE.connected);
      if (a.enabled === false) {
        statusCls = "off"; statusText = t("connections.disabled");
      } else if (role === "standalone") {
        statusCls = "off"; statusText = t("connections.cluster_card_role_standalone");
      } else if (clusterConnected) {
        statusCls = "on"; statusText = t("connections.connected");
      } else {
        statusCls = "on"; statusText = t("connections.enabled");
      }
      iconCls = "cluster";
      iconSvg = ADAPTER_CLUSTER_SVG;
    } else {
      typeLabel = isQQOfficial ? " · " + t("dashboard.conn_type_qqofficial") : "";
      tagText = ep.configured
        ? (isQQOfficial ? t("connections.type_qqofficial") : (forward ? t("connections.ws_forward") : t("connections.ws_reverse")))
        : t("connections.unconfigured");
      if (!a.enabled) { statusCls = "off"; statusText = t("connections.disabled"); }
      else if (st.connected) { statusCls = "on"; statusText = t("connections.connected"); }
      else { statusCls = "on"; statusText = t("connections.enabled"); }
      iconCls = isQQOfficial ? "qq" : "wifi";
      iconSvg = isQQOfficial ? ADAPTER_BOT_SVG : ADAPTER_WIFI_SVG;
    }
    const cardDisabled = isCluster ? a.enabled === false : !a.enabled;
    // gateway 角色的集群卡片提供 token 重生成入口（v2：原接入卡迁移至此）
    const clusterTokenBtn = (isCluster && a.enabled !== false && String(a.role) === "gateway")
      ? `<button class="btn small ghost adapter-cluster-token-btn" onclick="clusterRegenToken()">${esc(t("clusterui.token_regen_button"))}</button>`
      : "";
    return `
<div class="adapter-card ${cardDisabled ? "disabled" : ""}">
  <div class="adapter-card-top">
    <span class="adapter-icon ${iconCls}">${iconSvg}</span>
    <span class="adapter-title">
      <span class="adapter-name" title="${esc(a.name)}">${esc(a.name)}</span>
      <span class="adapter-type-tag ${ep.configured ? "" : "unconfigured"}">${esc(tagText)}${esc(typeLabel)}</span>
    </span>
    <button class="adapter-gear" title="${esc(t("connections.settings"))}" data-id="${esc(a.id)}">${ADAPTER_GEAR_SVG}</button>
  </div>
  <div class="adapter-card-divider"></div>
  <div class="adapter-card-bottom">
    <span class="adapter-status ${statusCls}">${esc(statusText)}</span>
    <span class="adapter-endpoint ${ep.configured ? "" : "unconfigured"}" title="${esc(ep.text)}">${esc(ep.text)}</span>
    ${clusterTokenBtn}
  </div>
</div>`;
  }).join("");
}

function openAddAdapterModal() {
  document.getElementById("adapter-add-modal").classList.add("show");
}

async function createAdapter(type) {
  if (nodeScopeGuard("connectionsWrite")) return;  // 连接增删改 = gateway-global
  try {
    const res = await api("POST", "/api/connections", { type });
    const created = (res.data || {});
    closeModal("adapter-add-modal");
    toast(res.msg || t("connections.created"));
    await loadConnections();
    if (created.id) openEditAdapterModal(created.id);
  } catch (e) {
    toast(e.message || t("connections.create_failed"), true);
  }
}

/* 编辑弹窗（v1.2.1 重构：标签上置 / 自定义下拉 / 折叠面板）*/

const AE_CARET_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>';
const AE_ARROW_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>';
const AE_CHECK_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>';

/** 字段：小号加粗标签置于控件上方（不与输入框同行） */
function aeField(label, controlHtml, opts) {
  const o = opts || {};
  const optHtml = o.optional ? `<span class="ae-opt">${esc(o.optional)}</span>` : "";
  const hintHtml = o.hint ? `<div class="hint">${esc(o.hint)}</div>` : "";
  const cls = ["ae-field", o.cls, o.id].filter(Boolean).join(" ");
  return `<div class="${cls}"${o.id ? ` id="${esc(o.id)}"` : ""}>
  <label>${esc(label)}${optHtml}</label>${controlHtml}${hintHtml}
</div>`;
}

/* 自定义下拉选择器（不使用浏览器原生 select）*/
const aeSelectRegistry = {};

function aeSelectHtml(id, options, selected) {
  aeSelectRegistry[id] = options;
  const cur = options.find((o) => String(o.value) === String(selected)) || options[0] || { value: "", name: "" };
  const items = options.map((o) => {
    const active = String(o.value) === String(cur.value);
    return `<div class="ae-select-item${active ? " active" : ""}" data-value="${esc(o.value)}" onclick="pickAeSelect(this)">
      <span class="ae-item-name">${esc(o.name)}${active ? `<span class="ae-item-check">${AE_CHECK_SVG}</span>` : ""}</span>
      ${o.desc ? `<span class="ae-item-desc">${esc(o.desc)}</span>` : ""}
    </div>`;
  }).join("");
  return `<div class="ae-select" id="${esc(id)}" data-value="${esc(cur.value)}">
  <button type="button" class="ae-select-btn" onclick="toggleAeSelect(this, event)">
    <span class="ae-select-value">${esc(cur.name)}</span>
    <span class="ae-select-caret">${AE_CARET_SVG}</span>
  </button>
  <div class="ae-select-menu">${items}</div>
</div>`;
}

function toggleAeSelect(btn, ev) {
  if (ev) ev.stopPropagation();
  const el = btn.closest(".ae-select");
  if (!el) return;
  document.querySelectorAll(".ae-select.open").forEach((s) => { if (s !== el) s.classList.remove("open"); });
  el.classList.toggle("open");
}

function closeAllAeSelects() {
  document.querySelectorAll(".ae-select.open").forEach((s) => s.classList.remove("open"));
}

function pickAeSelect(item) {
  const el = item.closest(".ae-select");
  if (!el) return;
  const id = el.id;
  const value = item.dataset.value;
  el.dataset.value = value;
  el.classList.remove("open");
  // 重渲染以更新按钮文案与选中态
  const options = aeSelectRegistry[id] || [];
  const cur = options.find((o) => String(o.value) === String(value));
  const valEl = el.querySelector(".ae-select-value");
  if (valEl && cur) valEl.textContent = cur.name;
  el.querySelectorAll(".ae-select-item").forEach((it) => {
    const active = it.dataset.value === String(value);
    it.classList.toggle("active", active);
    const name = it.querySelector(".ae-item-name");
    if (name) {
      let check = name.querySelector(".ae-item-check");
      if (active && !check) {
        check = document.createElement("span");
        check.className = "ae-item-check";
        check.innerHTML = AE_CHECK_SVG;
        name.appendChild(check);
      } else if (!active && check) check.remove();
    }
  });
  if (id === "ae-ws-type") onAdapterWsTypeChange();
  if (id === "ae-host") onAdapterHostChange();
  if (id === "ae-role") onAdapterRoleChange();
}

// 点击空白处 / Esc 关闭全部自定义下拉
document.addEventListener("click", (e) => {
  if (!e.target.closest(".ae-select")) closeAllAeSelects();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeAllAeSelects();
});

/* 表单行渲染*/

function syncFieldRow(key, val) {
  const label = t("connections.sync_" + key);
  if (typeof val === "boolean") {
    return `<div class="ae-toggle-row">
  <span class="ae-switch-label">${esc(label)}</span>
  <div class="switch"><input type="checkbox" id="ae-sync-${esc(key)}" ${val ? "checked" : ""}>
  <label class="track" for="ae-sync-${esc(key)}"></label></div>
</div>`;
  }
  if (key === "max_message_length") {
    return aeField(label, `<input type="number" min="1" max="4096" id="ae-sync-${esc(key)}" value="${esc(val)}">`);
  }
  return aeField(label, `<input type="text" id="ae-sync-${esc(key)}" value="${esc(val)}">`);
}

function showAeField(id, show) {
  const el = document.getElementById(id);
  if (el) el.classList.toggle("show", !!show);
}

function onAdapterWsTypeChange() {
  const sel = document.getElementById("ae-ws-type");
  if (!sel) return;
  const forward = sel.dataset.value === "0";
  showAeField("ae-target-row", forward);
  showAeField("ae-host-row", !forward);
  showAeField("ae-port-row", !forward);
  const hostSel = document.getElementById("ae-host");
  showAeField("ae-host-custom-row", !forward && hostSel !== null && hostSel.dataset.value === "custom");
}

function onAdapterHostChange() {
  const sel = document.getElementById("ae-host");
  if (!sel) return;
  const custom = sel.dataset.value === "custom";
  showAeField("ae-host-custom-row", custom);
  if (custom) {
    const inp = document.getElementById("ae-host-custom");
    if (inp) inp.focus();
  }
}

/* 集群卡片编辑弹窗：role 下拉驱动字段联动显隐（gateway/member 各见其位） */
function clusterRoleOptions() {
  return [
    { value: "standalone", name: t("config.cluster_role_options.standalone") },
    { value: "gateway", name: t("config.cluster_role_options.gateway") },
    { value: "member", name: t("config.cluster_role_options.member") },
  ];
}

function onAdapterRoleChange() {
  const sel = document.getElementById("ae-role");
  if (!sel) return;
  const role = String(sel.dataset.value || "standalone");
  showAeField("ae-cluster-listen-row", role === "gateway");
  showAeField("ae-cluster-member-timeout-row", role === "gateway");
  showAeField("ae-cluster-gateway-url-row", role === "member");
  showAeField("ae-cluster-degrade-row", role === "member");
  showAeField("ae-cluster-member-webui-row", role === "member");
  // 群路由仅 gateway 角色生效（出站扇出在主服侧解析），其余角色隐藏
  showAeField("ae-cluster-routing-row", role === "gateway");
}

/* 群路由按服行编辑（gateway 集群卡片）：状态存 clusterRoutingRows，DOM 增删行 */
let clusterRoutingRows = [];

function addRoutingRow() {
  clusterRoutingRows.push({ server: "", groups: "" });
  renderRoutingRows();
}

function removeRoutingRow(btn) {
  const row = btn.closest(".ae-routing-row");
  const idx = Number(row.dataset.idx);
  if (Number.isFinite(idx)) clusterRoutingRows.splice(idx, 1);
  renderRoutingRows();
}

/* 输入即同步回状态（切行增删不丢已填内容） */
function syncRoutingRowsFromDom() {
  document.querySelectorAll("#ae-routing-rows .ae-routing-row").forEach((row) => {
    const idx = Number(row.dataset.idx);
    if (!Number.isFinite(idx) || !clusterRoutingRows[idx]) return;
    clusterRoutingRows[idx].server = row.querySelector(".ae-routing-server").value;
    clusterRoutingRows[idx].groups = row.querySelector(".ae-routing-groups").value;
  });
}

function renderRoutingRows() {
  const box = document.getElementById("ae-routing-rows");
  if (!box) return;
  box.innerHTML = clusterRoutingRows.map((r, i) => `
    <div class="ae-routing-row" data-idx="${i}">
      <input type="text" class="ae-routing-server" placeholder="${esc(t("connections.routing_server_ph"))}" value="${esc(r.server)}" oninput="syncRoutingRowsFromDom()">
      <span class="ae-routing-arrow">→</span>
      <input type="text" class="ae-routing-groups" placeholder="${esc(t("connections.routing_groups_ph"))}" value="${esc(r.groups)}" oninput="syncRoutingRowsFromDom()">
      <button type="button" class="btn small ghost ae-routing-del" onclick="removeRoutingRow(this)">✕</button>
    </div>`).join("");
}

function aeSwitchRow(labelText, inputId, checked, hint) {
  const hintHtml = hint ? `<div class="ae-switch-sub">${esc(hint)}</div>` : "";
  return `<div class="ae-switch-row">
  <div class="ae-switch-info">
    <div class="ae-switch-label">${esc(labelText)}</div>${hintHtml}
  </div>
  <div class="switch"><input type="checkbox" id="${esc(inputId)}" ${checked ? "checked" : ""}>
  <label class="track" for="${esc(inputId)}"></label></div>
</div>`;
}

function openEditClusterModal(a) {
  const role = String(a.role || "standalone");
  const roleName = clusterRoleOptions().find((o) => o.value === role);
  // 后端返回等长 * 掩码；提交时后端识别掩码并保留原值
  const tokenMasked = a.token || "";
  // v1.2：群服互通（服务器级）从 QQ 适配器卡片迁入集群卡片；群路由（gateway 专属）
  const sync = a.sync || {};
  const syncRows = Object.keys(sync).map((k) => syncFieldRow(k, sync[k])).join("");
  const routing = (a.routing && typeof a.routing === "object") ? a.routing : {};
  const byServer = (routing.by_server && typeof routing.by_server === "object") ? routing.by_server : {};
  clusterRoutingRows = Object.keys(byServer).map((sname) => ({ server: sname, groups: Array.isArray(byServer[sname]) ? byServer[sname].join(",") : String(byServer[sname] || "") }));
  document.getElementById("adapter-edit-body").innerHTML = `
<div class="ae-head">
  <span class="adapter-icon cluster">${ADAPTER_CLUSTER_SVG}</span>
  <div class="ae-head-main">
    <div class="ae-head-title">
      <span class="ae-head-name" id="ae-name-text" title="${esc(a.name)}">${esc(a.name)}</span>
      <button class="adapter-pen" title="${esc(t("connections.rename"))}" onclick="adapterNameEdit()">${ADAPTER_PEN_SVG}</button>
      <span class="ae-name-edit" id="ae-name-edit">
        <input type="text" id="ae-name-input" maxlength="64" placeholder="${esc(t("connections.name_placeholder"))}" value="${esc(a.name)}"
               onkeydown="if(event.key==='Enter')adapterNameConfirm();if(event.key==='Escape')adapterNameCancel()">
        <button class="btn small" onclick="adapterNameConfirm()">${esc(t("connections.name_ok"))}</button>
        <button class="btn small ghost" onclick="adapterNameCancel()">${esc(t("connections.name_cancel"))}</button>
      </span>
    </div>
    <div class="ae-badges">
      <span class="ae-badge plain">${esc(t("connections.type_cluster"))}</span>
      <span class="ae-badge">${esc(roleName ? roleName.name : role)}</span>
    </div>
  </div>
</div>
<div class="hint" style="margin:10px 2px 0">${esc(t("connections.type_cluster_desc"))}</div>

<div class="ae-section-title">${esc(t("connections.cluster_section_basic"))}</div>

${aeSwitchRow(t("connections.cluster_enabled"), "ae-cluster-enabled", a.enabled !== false, t("connections.cluster_enabled_hint"))}
${aeField(t("connections.cluster_role"), aeSelectHtml("ae-role", clusterRoleOptions(), role), { hint: t("connections.cluster_role_hint") })}
${aeField(t("connections.cluster_server_name"), `<input type="text" id="ae-cluster-server-name" placeholder="survival" value="${esc(a.server_name || "")}">`, { hint: t("connections.cluster_server_name_hint") })}

<div class="ae-section-title">${esc(t("connections.cluster_section_connection"))}</div>

${aeField(t("connections.cluster_listen"), `<input type="text" id="ae-cluster-listen" placeholder="127.0.0.1:8790" value="${esc(a.listen || "127.0.0.1:8790")}">`, { id: "ae-cluster-listen-row", cls: "ae-field-cond", hint: t("connections.cluster_listen_hint") })}
${aeField(t("connections.cluster_gateway_url"), `<input type="text" id="ae-cluster-gateway-url" placeholder="ws://127.0.0.1:8790" value="${esc(a.gateway_url || "")}">`, { id: "ae-cluster-gateway-url-row", cls: "ae-field-cond", hint: t("connections.cluster_gateway_url_hint") })}
${aeField(t("connections.cluster_token"), secretFieldHtml("ae-cluster-token", t("connections.cluster_token_hint"), tokenMasked, a.id, "token"))}
${aeField(t("connections.cluster_heartbeat"), `<input type="number" min="1" max="300" step="1" id="ae-cluster-heartbeat" value="${esc(a.heartbeat_interval ?? 5)}">`)}
${aeField(t("connections.cluster_member_timeout"), `<input type="number" min="3" max="1800" step="1" id="ae-cluster-member-timeout" value="${esc(a.member_timeout ?? 30)}">`, { id: "ae-cluster-member-timeout-row", cls: "ae-field-cond" })}

${aeSwitchRow(t("connections.cluster_cross_server_chat"), "ae-cluster-cross-chat", a.cross_server_chat !== false)}

<div class="adapter-collapse" id="ae-collapse-sync">
  <button class="adapter-collapse-header" type="button" onclick="toggleAdapterCollapse(this)">
    <span class="adapter-collapse-arrow">${AE_ARROW_SVG}</span>
    <span>${esc(t("connections.sync_section"))}</span>
    <span class="adapter-collapse-count">${esc(t("connections.item_count", { n: Object.keys(sync).length }))}</span>
  </button>
  <div class="adapter-collapse-body"><div class="adapter-collapse-inner">${syncRows}
    <div class="hint">${esc(t("connections.sync_server_level_hint"))}</div>
  </div></div>
</div>

<div class="ae-field-cond" id="ae-cluster-routing-row">
  <div class="ae-section-title">${esc(t("connections.routing_section"))}</div>
  <div class="hint">${esc(t("connections.routing_hint"))}</div>
  <div class="ae-field">
    <label>${esc(t("connections.routing_default_groups"))}</label>
    <input type="text" id="ae-routing-default" placeholder="${esc(t("connections.routing_groups_ph"))}" value="${esc(Array.isArray(routing.default_groups) ? routing.default_groups.join(",") : "")}">
    <div class="hint">${esc(t("connections.routing_default_hint"))}</div>
  </div>
  <div id="ae-routing-rows"></div>
  <button type="button" class="btn small ghost" onclick="addRoutingRow()">${esc(t("connections.routing_add_server"))}</button>
</div>

<div class="ae-section-title">${esc(t("connections.cluster_section_advanced"))}</div>

<div class="ae-field-cond" id="ae-cluster-degrade-row">${aeSwitchRow(t("connections.cluster_degrade_notify"), "ae-cluster-degrade-notify", a.degrade_notify !== false)}</div>
<div class="ae-field-cond" id="ae-cluster-member-webui-row">${aeSwitchRow(t("connections.cluster_member_webui"), "ae-cluster-member-webui", a.member_webui !== false)}</div>

<div class="adapter-collapse" id="ae-collapse-cluster-advanced">
  <button class="adapter-collapse-header" type="button" onclick="toggleAdapterCollapse(this)">
    <span class="adapter-collapse-arrow">${AE_ARROW_SVG}</span>
    <span>${esc(t("connections.cluster_section_advanced"))}</span>
    <span class="adapter-collapse-count">${esc(t("connections.item_count", { n: 5 }))}</span>
  </button>
  <div class="adapter-collapse-body"><div class="adapter-collapse-inner">
    ${aeField(t("connections.cluster_auth_max_failures"), `<input type="number" min="1" max="1000" step="1" id="ae-cluster-auth-failures" value="${esc(a.auth_max_failures ?? 5)}">`)}
    ${aeField(t("connections.cluster_auth_lock_seconds"), `<input type="number" min="5" max="86400" step="1" id="ae-cluster-auth-lock" value="${esc(a.auth_lock_seconds ?? 600)}">`)}
    ${aeSwitchRow(t("connections.cluster_replay"), "ae-cluster-replay", a.replay !== false)}
    ${aeField(t("connections.cluster_replay_buffer_size"), `<input type="number" min="0" max="10000" step="1" id="ae-cluster-replay-size" value="${esc(a.replay_buffer_size ?? 512)}">`)}
    ${aeField(t("connections.cluster_replay_ttl"), `<input type="number" min="5" max="600" step="1" id="ae-cluster-replay-ttl" value="${esc(a.replay_ttl ?? 60)}">`)}
  </div></div>
</div>

<div class="hint">${esc(t("connections.cluster_token_hint"))}</div>

<div class="adapter-edit-footer">
  <button class="btn small danger adapter-delete-btn" data-id="${esc(a.id)}">${esc(t("connections.delete"))}</button>
  <button class="btn small ghost" onclick="closeModal('adapter-edit-modal')">${esc(t("connections.cancel"))}</button>
  <button class="btn small" onclick="saveAdapter()">${esc(t("connections.save"))}</button>
</div>`;

  onAdapterRoleChange();
  renderRoutingRows();
  document.getElementById("adapter-edit-modal").classList.add("show");
}

function toggleAdapterCollapse(btn) {
  closeAllAeSelects();
  btn.closest(".adapter-collapse").classList.toggle("open");
}

function openEditAdapterModal(id) {
  const a = connectionsData.find((x) => String(x.id) === String(id));
  if (!a) { toast(t("connections.not_found", { id }), true); return; }
  editingAdapterId = String(id);
  if (a.type === "cluster") {
    openEditClusterModal(a);
    return;
  }
  const isQQOfficial = a.type === "qqofficial";
  const forward = Number(a.ws_type || 0) === 0;
  const host = String(a.listen_host || "0.0.0.0");
  const hostPreset = (host === "0.0.0.0" || host === "::") ? host : (host === "127.0.0.1" ? host : "custom");
  // 后端返回等长 * 掩码（长度与真实密钥一致）；提交时后端识别掩码并保留原值
  const tokenMasked = a.access_token || "";
  const secretMasked = a.app_secret || "";
  const typeName = isQQOfficial ? t("connections.type_qqofficial") : t("connections.type_websocket");
  const typeDesc = isQQOfficial ? t("connections.type_qqofficial_desc") : t("connections.type_websocket_desc");
  const modeBadge = isQQOfficial ? t("connections.qqofficial_ws_mode")
    : (forward ? t("connections.ws_forward") : t("connections.ws_reverse"));

  document.getElementById("adapter-edit-body").innerHTML = `
<div class="ae-head">
  <span class="adapter-icon ${isQQOfficial ? "bot" : "wifi"}">${isQQOfficial ? ADAPTER_BOT_SVG : ADAPTER_WIFI_SVG}</span>
  <div class="ae-head-main">
    <div class="ae-head-title">
      <span class="ae-head-name" id="ae-name-text" title="${esc(a.name)}">${esc(a.name)}</span>
      <button class="adapter-pen" title="${esc(t("connections.rename"))}" onclick="adapterNameEdit()">${ADAPTER_PEN_SVG}</button>
      <span class="ae-name-edit" id="ae-name-edit">
        <input type="text" id="ae-name-input" maxlength="64" placeholder="${esc(t("connections.name_placeholder"))}" value="${esc(a.name)}"
               onkeydown="if(event.key==='Enter')adapterNameConfirm();if(event.key==='Escape')adapterNameCancel()">
        <button class="btn small" onclick="adapterNameConfirm()">${esc(t("connections.name_ok"))}</button>
        <button class="btn small ghost" onclick="adapterNameCancel()">${esc(t("connections.name_cancel"))}</button>
      </span>
    </div>
    <div class="ae-badges">
      <span class="ae-badge plain">${esc(typeName)}</span>
      <span class="ae-badge">${esc(modeBadge)}</span>
      <span class="ae-badge ${a.enabled ? "green" : "red"}" id="ae-enabled-badge">${esc(a.enabled ? t("connections.enabled") : t("connections.disabled"))}</span>
    </div>
  </div>
</div>
<div class="hint" style="margin:10px 2px 0">${esc(typeDesc)}</div>

<div class="ae-section-title">${esc(t("connections.section_connection"))}</div>

<div class="ae-switch-row">
  <div class="ae-switch-info">
    <div class="ae-switch-label">${esc(t("connections.enable"))}</div>
    <div class="ae-switch-sub">${esc(t("connections.enable_hint"))}</div>
  </div>
  <div class="switch"><input type="checkbox" id="ae-enabled" ${a.enabled ? "checked" : ""} onchange="adapterToggleEnabled(this)">
  <label class="track" for="ae-enabled"></label></div>
</div>

${isQQOfficial ? `
<div class="ae-qr-row">
  <button type="button" class="btn small ghost ae-qr-btn" data-id="${esc(a.id)}">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM21 14v.01M14 21v.01M17.5 17.5h.01M21 21h.01"/></svg>
    ${esc(t("connections.qr_login"))}
  </button>
  <span class="ae-qr-hint">${esc(t("connections.qr_login_hint"))}</span>
</div>
${aeField(t("connections.qq_app_id"), `<input type="text" id="ae-app-id" placeholder="102345678" value="${esc(a.app_id || "")}">`)}
${aeField(t("connections.qq_app_secret"), secretFieldHtml("ae-app-secret", t("connections.qq_app_secret_ph"), secretMasked, a.id, "app_secret"))}
${aeField(t("connections.qq_connect_interval"), `<input type="number" min="0" max="86400000" step="500" id="ae-connect-interval" value="${esc(a.connect_interval ?? 60000)}">`, { hint: t("connections.qq_connect_interval_hint") })}
${aeField(t("connections.qq_extra_intents"), `<input type="number" min="0" max="2147483647" step="1" id="ae-extra-intents" value="${esc(a.extra_intents ?? 0)}">`, { hint: t("connections.qq_extra_intents_hint") })}
<div class="ae-switch-row">
  <div class="ae-switch-info">
    <div class="ae-switch-label">${esc(t("connections.qq_sandbox"))}</div>
    <div class="ae-switch-sub">${esc(t("connections.qq_sandbox_hint"))}</div>
  </div>
  <div class="switch"><input type="checkbox" id="ae-sandbox" ${a.sandbox ? "checked" : ""}>
  <label class="track" for="ae-sandbox"></label></div>
</div>
<div class="ae-switch-row">
  <div class="ae-switch-info">
    <div class="ae-switch-label">${esc(t("connections.qq_suppress_log"))}</div>
    <div class="ae-switch-sub">${esc(t("connections.qq_suppress_log_hint"))}</div>
  </div>
  <div class="switch"><input type="checkbox" id="ae-suppress-log" ${(a.suppress_connection_log ?? true) ? "checked" : ""}>
  <label class="track" for="ae-suppress-log"></label></div>
</div>
<div class="hint">${esc(t("connections.qqofficial_hint"))}</div>
` : `
${aeField(t("connections.ws_type"), aeSelectHtml("ae-ws-type", [
    { value: "0", name: t("connections.ws_forward"), desc: t("connections.ws_forward_desc") },
    { value: "1", name: t("connections.ws_reverse"), desc: t("connections.ws_reverse_desc") },
  ], forward ? "0" : "1"), { id: "ae-wstype-field" })}

${aeField(t("connections.target"), `<input type="text" id="ae-target" placeholder="ws://127.0.0.1:3001" value="${esc(a.target || "")}">`, { id: "ae-target-row", cls: "ae-field-cond" })}
${aeField(t("connections.listen_host"), aeSelectHtml("ae-host", [
    { value: "0.0.0.0", name: t("connections.host_all") },
    { value: "127.0.0.1", name: t("connections.host_local") },
    { value: "custom", name: t("connections.host_custom") },
  ], hostPreset), { id: "ae-host-row", cls: "ae-field-cond" })}
${aeField(t("connections.host_custom_ip"), `<input type="text" id="ae-host-custom" placeholder="192.168.1.10" value="${hostPreset === "custom" ? esc(host) : ""}">`, { id: "ae-host-custom-row", cls: "ae-field-cond" })}
${aeField(t("connections.listen_port"), `<input type="number" min="1" max="65535" id="ae-port" value="${esc(a.listen_port ?? 3002)}">`, { id: "ae-port-row", cls: "ae-field-cond" })}
${aeField(t("connections.access_token"), secretFieldHtml("ae-token", t("connections.token_optional"), tokenMasked, a.id, "access_token"))}
`}

<div class="ae-section-title">${esc(t("connections.section_advanced"))}</div>

<div class="adapter-collapse" id="ae-collapse-identity">
  <button class="adapter-collapse-header" type="button" onclick="toggleAdapterCollapse(this)">
    <span class="adapter-collapse-arrow">${AE_ARROW_SVG}</span>
    <span>${esc(t("connections.identity_section"))}</span>
    <span class="adapter-collapse-count">${esc(t("connections.item_count", { n: isQQOfficial ? 2 : 3 }))}</span>
  </button>
  <div class="adapter-collapse-body"><div class="adapter-collapse-inner">
    ${aeField(t("connections.bot_qq"), `<input type="number" id="ae-bot-qq" placeholder="${isQQOfficial ? "123456789" : ""}" value="${esc(a.bot_qq || 0)}">`,
      isQQOfficial ? { hint: t("connections.bot_qq_qqofficial_hint") } : {})}
    ${aeField(isQQOfficial ? t("connections.admin_openid") : t("connections.admin_qq"), `<input type="text" id="ae-admin-qq" placeholder="${isQQOfficial ? "OPENID1,OPENID2" : "10001,10002"}" value="${esc(Array.isArray(a.admin_qq) ? a.admin_qq.join(",") : (a.admin_qq || ""))}">`)}
    ${aeField(isQQOfficial ? t("connections.main_group_openid") : t("connections.main_group"),
          `<input type="text" id="ae-main-group" placeholder="${isQQOfficial ? "OPENID1,OPENID2" : "111,222,333"}" value="${esc(Array.isArray(a.main_group) ? a.main_group.join(",") : (a.main_group || ""))}">`,
          isQQOfficial ? { hint: t("connections.main_group_openid_hint") } : {})}
    <div class="bindkey-launch">
      <button type="button" class="bindkey-launch-btn" onclick="openBindKeyModal('${esc(a.id)}')">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"/><circle cx="16.5" cy="7.5" r=".5" fill="currentColor"/></svg>
        <span>${esc(t("connections.bindkey_button"))}</span>
      </button>
      <div class="bindkey-launch-hint">${esc(t("connections.bindkey_button_hint"))}</div>
    </div>
  </div></div>
</div>

<div class="hint">${esc(t("connections.sync_moved_hint"))}</div>

<div class="adapter-edit-footer">
  <button class="btn small danger adapter-delete-btn" data-id="${esc(a.id)}">${esc(t("connections.delete"))}</button>
  <button class="btn small ghost" onclick="closeModal('adapter-edit-modal')">${esc(t("connections.cancel"))}</button>
  <button class="btn small" onclick="saveAdapter()">${esc(t("connections.save"))}</button>
</div>`;

  // 按当前连接方式显隐条件字段
  onAdapterWsTypeChange();
  document.getElementById("adapter-edit-modal").classList.add("show");
}

function adapterNameEdit() {
  document.getElementById("ae-name-text").style.display = "none";
  document.getElementById("ae-name-edit").classList.add("show");
  const input = document.getElementById("ae-name-input");
  input.focus();
  input.select();
}

function adapterNameConfirm() {
  const input = document.getElementById("ae-name-input");
  const name = (input.value || "").trim();
  if (name) document.getElementById("ae-name-text").textContent = name;
  document.getElementById("ae-name-edit").classList.remove("show");
  document.getElementById("ae-name-text").style.display = "";
}

function adapterNameCancel() {
  document.getElementById("ae-name-edit").classList.remove("show");
  document.getElementById("ae-name-text").style.display = "";
}

/* 密钥二次查看（眼睛按钮）*/

/* 双图标常驻按钮内（.ico-eye / .ico-eye-off），CSS 按 data-shown 交叉过渡。
   切换只改属性、不重建 DOM——innerHTML 瞬间替换图标会有生硬的闪变 */
const EYE_SHOW_SVG = '<svg class="ico-eye" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
const EYE_HIDE_SVG = '<svg class="ico-eye-off" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

/** 同步眼睛按钮的展示状态属性（data-shown 驱动 CSS 图标过渡，aria-pressed 供读屏） */
function setEyeState(btn, show) {
  btn.dataset.shown = show ? "1" : "0";
  btn.setAttribute("aria-pressed", show ? "true" : "false");
}

/** 本地明文切换（登录页/配置页密码框）：仅切换输入框自身可见性，不请求服务端 */
function togglePwVisibility(btn) {
  const field = btn.closest(".secret-field");
  const input = field && field.querySelector("input");
  if (!input || !btn) return;
  const show = btn.dataset.shown !== "1";
  input.type = show ? "text" : "password";
  setEyeState(btn, show);
  // 同步 data-i18n-title：语言切换时 applyI18n 能重挂正确的提示
  const titleKey = show ? "login.hide_password" : "login.show_password";
  btn.setAttribute("data-i18n-title", titleKey);
  btn.title = t(titleKey);
}

/* 眼睛按钮按下时不抢走输入框焦点：焦点环不消失、光标位置保留，click 照常触发 */
document.addEventListener("mousedown", (e) => {
  if (e.target.closest(".secret-eye")) e.preventDefault();
});

/* 登录页密码框：Enter 直接登录（不再用内联 onkeydown） */
document.getElementById("login-password").addEventListener("keydown", (e) => {
  if (e.key === "Enter") login();
});

/** 密钥输入框：带明文/掩码切换的眼睛按钮（明文经 /api/connections/reveal 获取） */
function secretFieldHtml(inputId, placeholder, maskedValue, adapterId, key) {
  return `<div class="secret-field">
  <input type="password" id="${esc(inputId)}" placeholder="${esc(placeholder)}" value="${esc(maskedValue)}"
         autocomplete="new-password" data-masked="${esc(maskedValue)}" spellcheck="false">
  <button type="button" class="secret-eye" data-shown="0" aria-pressed="false"
          title="${esc(t("connections.reveal_secret"))}"
          data-input-id="${esc(inputId)}" data-adapter-id="${esc(adapterId)}" data-key="${esc(key)}">${EYE_SHOW_SVG}${EYE_HIDE_SVG}</button>
</div>`;
}

async function toggleSecretReveal(btn, inputId, adapterId, key) {
  const input = document.getElementById(inputId);
  if (!input || !btn) return;
  if (btn.dataset.shown === "1") {
    // 切回掩码
    input.type = "password";
    input.value = input.dataset.masked || "";
    setEyeState(btn, false);
    btn.title = t("connections.reveal_secret");
    return;
  }
  try {
    const res = await api("POST", "/api/connections/reveal", { id: adapterId, key });
    input.type = "text";
    input.value = (res.data && res.data.value) || "";
    input.dataset.masked = input.dataset.masked || "";
    setEyeState(btn, true);
    btn.title = t("connections.hide_secret");
  } catch (e) {
    toast(e.message || t("connections.reveal_failed"), true);
  }
}

/* 群绑定密钥（身份设置一键绑定群与管理员）*/

let bindKeyTimer = null;   // 倒计时 setTimeout 句柄
let bindKeyDeadline = 0;   // 到期时刻（Date.now() 毫秒），驱动倒计时免疫定时器漂移
let bindKeyTotalMs = 1;    // 总时长（毫秒），用于进度条百分比换算

/** 打开绑定密钥弹窗：每次打开都重新签发（新密钥生成即焚毁旧密钥），明文仅本次展示 */
async function openBindKeyModal(adapterId) {
  const modal = document.getElementById("bindkey-modal");
  resetBindKeyUi();
  modal.classList.add("show");
  try {
    const res = await api("POST", "/api/connections/bindkey", { id: String(adapterId || "") });
    const info = (res && res.data) || {};
    document.getElementById("bindkey-command").textContent = String(info.command || "");
    document.getElementById("bindkey-copy-btn").disabled = false;
    startBindKeyCountdown(Math.max(1, Number(info.expires_in) || 300));
  } catch (e) {
    closeBindKeyModal();
    toast(e.message || t("connections.bindkey_generate_failed"), true);
  }
}

function closeBindKeyModal() {
  resetBindKeyUi();
  document.getElementById("bindkey-modal").classList.remove("show");
}

/** 重置弹窗为初始加载态（打开与关闭时均调用，杜绝上一次密钥残留） */
function resetBindKeyUi() {
  stopBindKeyTimer();
  const copyBtn = document.getElementById("bindkey-copy-btn");
  document.getElementById("bindkey-command").textContent = "…";
  copyBtn.disabled = true;
  copyBtn.classList.remove("copied");
  clearTimeout(copyBtn._t);
  document.getElementById("bindkey-copy-label").textContent = t("connections.bindkey_copy");
  document.getElementById("bindkey-countdown-bar").style.width = "100%";
  document.getElementById("bindkey-countdown-text").textContent = "5:00";
  const modal = document.getElementById("bindkey-modal");
  modal.querySelector(".bindkey-cmd-card").classList.remove("expired");
  modal.querySelector(".bindkey-countdown").classList.remove("low");
}

function stopBindKeyTimer() {
  if (bindKeyTimer) { clearTimeout(bindKeyTimer); bindKeyTimer = null; }
}

/** 倒计时：进度条 + mm:ss 文案，最后 60 秒切换警示配色 */
function startBindKeyCountdown(totalSeconds) {
  stopBindKeyTimer();
  bindKeyTotalMs = totalSeconds * 1000;
  bindKeyDeadline = Date.now() + bindKeyTotalMs;
  const bar = document.getElementById("bindkey-countdown-bar");
  const text = document.getElementById("bindkey-countdown-text");
  const wrap = document.querySelector("#bindkey-modal .bindkey-countdown");
  const tick = () => {
    const remain = bindKeyDeadline - Date.now();
    if (remain <= 0) {
      stopBindKeyTimer();
      bar.style.width = "0%";
      markBindKeyExpired();
      return;
    }
    bar.style.width = Math.max(0, (remain / bindKeyTotalMs) * 100).toFixed(3) + "%";
    wrap.classList.toggle("low", remain <= 60000);
    const sec = Math.ceil(remain / 1000);
    text.textContent =
      String(Math.floor(sec / 60)).padStart(2, "0") + ":" +
      String(sec % 60).padStart(2, "0") + " " +
      t("connections.bindkey_expires_suffix");
    bindKeyTimer = setTimeout(tick, 250);
  };
  tick();
}

/** 过期：模糊指令防继续复制、禁用按钮并轻提示（弹窗保留供用户阅读状态） */
function markBindKeyExpired() {
  document.querySelector("#bindkey-modal .bindkey-cmd-card").classList.add("expired");
  document.getElementById("bindkey-copy-btn").disabled = true;
  document.getElementById("bindkey-countdown-text").textContent = t("connections.bindkey_expired");
  toast(t("connections.bindkey_expired"), true);
}

/** 一键复制绑定指令：clipboard API + execCommand 双回退，成功后按钮变绿反馈 */
async function copyBindKeyCommand() {
  const cmd = (document.getElementById("bindkey-command").textContent || "").trim();
  if (!cmd || cmd === "…") return;
  const ok = await copyToClipboard(cmd);
  if (!ok) { toast(t("connections.bindkey_copy_failed"), true); return; }
  const btn = document.getElementById("bindkey-copy-btn");
  const label = document.getElementById("bindkey-copy-label");
  btn.classList.add("copied");
  label.textContent = t("connections.bindkey_copied");
  clearTimeout(btn._t);
  btn._t = setTimeout(() => {
    btn.classList.remove("copied");
    label.textContent = t("connections.bindkey_copy");
  }, 2600);
}

/* QQ 官方机器人扫码登录*/

let qrBindTimer = null;

async function openQrBindModal(adapterId) {
  // 已登录（已配置 AppID + AppSecret）时先自定义确认弹窗，避免直接覆盖现有凭据
  const a = connectionsData.find((x) => String(x.id) === String(adapterId));
  const appId = String((a && a.app_id) || "").trim();
  const secret = String((a && a.app_secret) || "").trim();
  if (appId && secret) {
    const ok = await customConfirm(
      t("connections.qr_relogin_confirm"),
      t("connections.qr_relogin_title")
    );
    if (!ok) return;
  }
  const modal = document.getElementById("qr-bind-modal");
  const box = document.getElementById("qr-bind-code");
  const statusEl = document.getElementById("qr-bind-status");
  if (!modal || !box || !statusEl) return;
  box.innerHTML = `<div class="qr-loading">…</div>`;
  statusEl.textContent = t("connections.qr_creating");
  statusEl.className = "qr-bind-status";
  modal.classList.add("show");
  try {
    const res = await api("POST", "/api/qqofficial/qr/create", {});
    // 注意：解构变量必须重命名，否则局部字符串 qrcode 会遮蔽全局
    // qrcode() 渲染函数，调用即抛 TypeError，二维码退化为纯链接文本
    const { task_id: taskId, qrcode: qrUrl, interval } = res.data || {};
    // qrcode-generator (qrcode.min.js)：本地渲染，typeNumber 0 = 自动
    box.innerHTML = "";
    const holder = document.createElement("div");
    holder.className = "qr-bind-img";
    box.appendChild(holder);
    try {
      const qr = qrcode(0, "M");
      qr.addData(String(qrUrl || ""));
      qr.make();
      holder.innerHTML = qr.createSvgTag({ cellSize: 5, margin: 2, scalable: true });
    } catch (e) {
      holder.textContent = String(qrUrl || "");
    }
    statusEl.textContent = t("connections.qr_scan_hint");
    pollQrBind(String(taskId), String(adapterId), Math.max(1, Number(interval) || 3) * 1000);
  } catch (e) {
    box.innerHTML = "";
    statusEl.textContent = e.message || t("connections.qr_create_failed_short");
    statusEl.className = "qr-bind-status err";
  }
}

function pollQrBind(taskId, adapterId, intervalMs) {
  stopQrBindPoll();
  qrBindTimer = setInterval(async () => {
    let res;
    try {
      res = await api("POST", "/api/qqofficial/qr/poll", { task_id: taskId, adapter_id: adapterId });
    } catch (e) {
      stopQrBindPoll();
      const statusEl = document.getElementById("qr-bind-status");
      if (statusEl) { statusEl.textContent = e.message || t("connections.qr_poll_failed_short"); statusEl.className = "qr-bind-status err"; }
      return;
    }
    const data = res.data || {};
    const statusEl = document.getElementById("qr-bind-status");
    if (data.status === "created") {
      stopQrBindPoll();
      // 不再在二维码下方绘制绿色横框：直接关窗并弹自定义“登录成功”提示
      if (statusEl) { statusEl.textContent = ""; statusEl.className = "qr-bind-status"; }
      const appIdInput = document.getElementById("ae-app-id");
      if (appIdInput && data.appid) appIdInput.value = String(data.appid);
      const secretInput = document.getElementById("ae-app-secret");
      if (secretInput) {
        // Secret 由后端直接写入配置，前端刷新为最新等长掩码
        const len = Number(data.secret_len) || 32;
        secretInput.value = "*".repeat(len);
        secretInput.dataset.masked = "*".repeat(len);
        secretInput.type = "password";
      }
      closeModal("qr-bind-modal");
      await customAlert(
        t("connections.qr_bind_success", { appid: data.appid || "" }),
        t("connections.qr_bind_success_title")
      );
      await loadConnections();
      openEditAdapterModal(adapterId);
    } else if (data.status === "expired") {
      stopQrBindPoll();
      if (statusEl) { statusEl.textContent = t("connections.qr_expired"); statusEl.className = "qr-bind-status err"; }
    } else if (statusEl && data.message) {
      statusEl.textContent = String(data.message);
    }
  }, intervalMs);
}

function stopQrBindPoll() {
  if (qrBindTimer) { clearInterval(qrBindTimer); qrBindTimer = null; }
}

function closeQrBindModal() {
  stopQrBindPoll();
  closeModal("qr-bind-modal");
}

function collectAdapterForm() {
  const a = connectionsData.find((x) => String(x.id) === editingAdapterId);
  if (!a) return null;
  const isQQOfficial = a.type === "qqofficial";
  const isCluster = a.type === "cluster";
  const name = (document.getElementById("ae-name-text").textContent || a.name || "").trim();
  const toIntList = (v) => String(v || "").split(",").map((s) => s.trim()).filter(Boolean)
    .map((s) => (/^\d+$/.test(s) ? Number(s) : s));
  const num = (id, fallback) => {
    const v = Number(document.getElementById(id).value);
    return Number.isFinite(v) ? v : fallback;
  };
  if (isCluster) {
    // 集群卡片：总开关 enabled（关闭=等效单服），role 另行选择；
    // v1.2 新增服务器级 sync（群服互通）与 routing（gateway 群路由）
    const patch = {
      name,
      enabled: document.getElementById("ae-cluster-enabled").checked,
      role: String(document.getElementById("ae-role").dataset.value || "standalone"),
    };
    patch.server_name = (document.getElementById("ae-cluster-server-name").value || "").trim();
    patch.listen = (document.getElementById("ae-cluster-listen").value || "").trim();
    patch.gateway_url = (document.getElementById("ae-cluster-gateway-url").value || "").trim();
    const token = document.getElementById("ae-cluster-token").value || "";
    // 纯 * 掩码 = 未修改：不提交该键，后端保留原值
    if (token && !/^\*+$/.test(token)) patch.token = token;
    patch.heartbeat_interval = Math.min(300, Math.max(1, Math.floor(num("ae-cluster-heartbeat", 5))));
    patch.member_timeout = Math.min(1800, Math.max(3, Math.floor(num("ae-cluster-member-timeout", 30))));
    patch.cross_server_chat = document.getElementById("ae-cluster-cross-chat").checked;
    patch.auth_max_failures = Math.min(1000, Math.max(1, Math.floor(num("ae-cluster-auth-failures", 5))));
    patch.auth_lock_seconds = Math.min(86400, Math.max(5, Math.floor(num("ae-cluster-auth-lock", 600))));
    patch.replay = document.getElementById("ae-cluster-replay").checked;
    patch.replay_buffer_size = Math.min(10000, Math.max(0, Math.floor(num("ae-cluster-replay-size", 512))));
    patch.replay_ttl = Math.min(600, Math.max(5, Math.floor(num("ae-cluster-replay-ttl", 60))));
    patch.degrade_notify = document.getElementById("ae-cluster-degrade-notify").checked;
    patch.member_webui = document.getElementById("ae-cluster-member-webui").checked;
    // 群服互通（服务器级）：与旧 QQ 适配器表单同口径采集
    patch.sync = {};
    const syncKeys = Object.keys(a.sync || {});
    for (const key of syncKeys) {
      const el = document.getElementById("ae-sync-" + key);
      if (!el) continue;
      if (typeof a.sync[key] === "boolean") patch.sync[key] = el.checked;
      else if (key === "max_message_length") patch.sync[key] = Number(el.value) || 256;
      else patch.sync[key] = el.value;
    }
    // 群路由（gateway）：行编辑器 → by_server 映射 + 默认目标群
    if (String(patch.role) === "gateway") {
      syncRoutingRowsFromDom();
      const byServer = {};
      for (const r of clusterRoutingRows) {
        const sname = String(r.server || "").trim();
        const groups = String(r.groups || "").split(",").map((s) => s.trim()).filter(Boolean);
        if (sname && groups.length) byServer[sname] = groups;
      }
      patch.routing = {
        default_groups: String(document.getElementById("ae-routing-default").value || "")
          .split(",").map((s) => s.trim()).filter(Boolean),
        by_server: byServer,
      };
    }
    return patch;
  }
  const patch = {
    name,
    enabled: document.getElementById("ae-enabled").checked,
    admin_qq: toIntList(document.getElementById("ae-admin-qq").value),
  };
  // v1.2：群服互通已迁至多服集群适配器卡片（服务器级配置），QQ 适配器不再采集 sync
  if (isQQOfficial) {
    const secret = document.getElementById("ae-app-secret").value || "";
    patch.app_id = (document.getElementById("ae-app-id").value || "").trim();
    if (secret && !/^\*+$/.test(secret)) patch.app_secret = secret;
    patch.sandbox = document.getElementById("ae-sandbox").checked;
    patch.suppress_connection_log = document.getElementById("ae-suppress-log").checked;
    const intervalRaw = Number(document.getElementById("ae-connect-interval").value);
    patch.connect_interval = Number.isFinite(intervalRaw)
      ? Math.min(86400000, Math.max(0, Math.floor(intervalRaw)))
      : 60000;
    const intentsRaw = Number(document.getElementById("ae-extra-intents").value);
    patch.extra_intents = Number.isFinite(intentsRaw)
      ? Math.min(2147483647, Math.max(0, Math.floor(intentsRaw)))
      : 0;
    patch.main_group = toIntList(document.getElementById("ae-main-group").value);
    patch.bot_qq = Number(document.getElementById("ae-bot-qq").value) || 0;
    // 官方机器人卡片不含 WebSocket 连接字段（ws_type/target 等）：
    // 后端按类型校验，官方域只走 AppID/Secret 网关鉴权
    return patch;
  }
  const forward = document.getElementById("ae-ws-type").dataset.value === "0";
  const hostSel = document.getElementById("ae-host").dataset.value;
  const host = hostSel === "custom"
    ? (document.getElementById("ae-host-custom").value || "").trim() || "0.0.0.0"
    : hostSel;
  patch.ws_type = forward ? 0 : 1;
  patch.listen_host = host;
  patch.listen_port = Number(document.getElementById("ae-port").value) || 0;
  patch.access_token = document.getElementById("ae-token").value || "";
  patch.bot_qq = Number(document.getElementById("ae-bot-qq").value) || 0;
  if (forward) patch.target = (document.getElementById("ae-target").value || "").trim();
  else patch.target = "";
  patch.main_group = toIntList(document.getElementById("ae-main-group").value);
  return patch;
}

/** "启用"开关即时保存：单字段 PUT，避免用户切开关后直接关弹窗导致更改丢失 */
async function adapterToggleEnabled(el) {
  if (nodeScopeGuard("connectionsWrite")) { el.checked = !el.checked; return; }
  const enabled = el.checked;
  try {
    await api("PUT", "/api/connections/" + encodeURIComponent(editingAdapterId), { enabled });
    const badge = document.getElementById("ae-enabled-badge");
    if (badge) {
      badge.className = "ae-badge " + (enabled ? "green" : "red");
      badge.textContent = t(enabled ? "connections.enabled" : "connections.disabled");
    }
    await loadConnections();
  } catch (e) {
    el.checked = !enabled; // 保存失败回滚开关视觉状态
    toast(e.message || t("connections.save_failed"), true);
  }
}

async function saveAdapter() {
  if (nodeScopeGuard("connectionsWrite")) return;  // 连接增删改 = gateway-global
  let patch;
  try {
    patch = collectAdapterForm();
  } catch (e) {
    // collectAdapterForm 读取 DOM 失败若无捕获会静默中断保存（无提示、弹窗不关）
    toast(e.message || t("connections.save_failed"), true);
    return;
  }
  if (!patch) return;
  try {
    const res = await api("PUT", "/api/connections/" + encodeURIComponent(editingAdapterId), patch);
    closeModal("adapter-edit-modal");
    toast(res.msg || t("connections.saved"));
    // member 角色切换需完整 /lumen reload（hub 形态无法热换血），提示用户
    if (res.needs_reload || (res.data && res.data.needs_reload)) {
      showReloadPrompt("reload_prompt.message_config", "");
    }
    await loadConnections();
    // 集群卡片保存后立即刷新集群状态（角色/连接态变化反映到面板）
    if (typeof pollClusterState === "function" && !clusterPollInFlight) pollClusterState();
  } catch (e) {
    toast(e.message || t("connections.save_failed"), true);
  }
}

async function deleteAdapter(id) {
  if (nodeScopeGuard("connectionsWrite")) return;  // 连接增删改 = gateway-global
  const a = connectionsData.find((x) => String(x.id) === String(id));
  if (!await customConfirm(t("connections.delete_confirm", { name: (a && a.name) || id }))) return;
  try {
    const res = await api("DELETE", "/api/connections/" + encodeURIComponent(id));
    closeModal("adapter-edit-modal");
    toast(res.msg || t("connections.deleted"));
    await loadConnections();
  } catch (e) {
    toast(e.message || t("connections.delete_failed"), true);
  }
}

/* 聊天屏蔽（双向敏感词过滤）*/
let chatFilterData = null;   // { config, words, wordbanks }
let chatFilterSaving = false;

async function loadChatFilter() {
  // 成员面板：词库快照来自目标成员（chat_filter.get rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      await clusterRemoteLoadChatFilter();
    } catch (e) {
      toast(e.message || t("chatfilter.load_failed"), true);
    }
    return;
  }
  try {
    const res = await api("GET", "/api/chat_filter");
    chatFilterData = res.data || { config: {}, words: [], wordbanks: [] };
    renderChatFilter();
  } catch (e) {
    toast(e.message || t("chatfilter.load_failed"), true);
  }
}

function cfConfig() {
  return chatFilterData.config || {};
}

function renderChatFilter() {
  if (!chatFilterData) return;
  const cfg = cfConfig();
  const words = chatFilterData.words || [];
  const set = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
  const check = (id, val) => { const el = document.getElementById(id); if (el) el.checked = !!val; };

  check("cf-master", cfg.enabled);
  check("cf-dir-g2q", cfg.game_to_qq);
  check("cf-dir-q2g", cfg.qq_to_game);
  set("cf-mask-input", cfg.mask_text || "*");
  renderCfMode(cfg.mode || "mask");

  const plainCount = words.filter((w) => w.type !== "regex").length;
  const regexCount = words.filter((w) => w.type === "regex").length;
  const setText = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
  setText("cf-st-words", String(plainCount));
  setText("cf-st-regex", String(regexCount));
  setText("cf-st-mode", (cfg.mode || "mask") === "mask" ? t("chatfilter.mode_mask") : t("chatfilter.mode_block"));

  renderCfBanks();
  renderCfWords();
  renderCfExempt("players", cfg.exempt_players || []);
  renderCfExempt("qq", cfg.exempt_qq || []);
}

function renderCfMode(mode) {
  const maskBtn = document.getElementById("cf-mode-mask");
  const blockBtn = document.getElementById("cf-mode-block");
  if (maskBtn) maskBtn.classList.toggle("active", mode === "mask");
  if (blockBtn) blockBtn.classList.toggle("active", mode === "block");
  const maskRow = document.getElementById("cf-mask-row");
  if (maskRow) maskRow.style.display = mode === "mask" ? "" : "none";
}

function renderCfBanks() {
  const host = document.getElementById("cf-banks");
  if (!host) return;
  const banks = (chatFilterData && chatFilterData.wordbanks) || [];
  if (!banks.length) {
    host.innerHTML = `<div class="empty-state">${esc(t("chatfilter.banks_empty"))}</div>`;
    return;
  }
  host.innerHTML = banks.map((b, i) => `
    <div class="cf-bank${b.imported ? " imported" : ""}">
      <div class="cf-bank-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>
      </div>
      <div class="cf-bank-info">
        <div class="cf-bank-name">${esc(b.name || b.file)}${b.imported ? `<span class="tag green">${esc(t("chatfilter.bank_imported"))}</span>` : ""}</div>
        <div class="cf-bank-count">${esc(t("chatfilter.bank_count", { count: b.count || 0 }))}</div>
      </div>
      <button class="btn small ${b.imported ? "ghost" : ""}" onclick="cfImportBank(${i})">${esc(t("chatfilter.bank_import"))}</button>
    </div>
  `).join("");
}

function renderCfWords() {
  const host = document.getElementById("cf-words");
  const countEl = document.getElementById("cf-words-count");
  if (!host) return;
  const words = (chatFilterData && chatFilterData.words) || [];
  if (countEl) countEl.textContent = String(words.length);
  if (!words.length) {
    host.innerHTML = `<div class="empty-state" style="width:100%">${esc(t("chatfilter.words_empty"))}</div>`;
    return;
  }
  host.innerHTML = words.map((w, i) => `
    <span class="cf-word${w.type === "regex" ? " regex" : ""}" title="${esc(w.word || "")}">
      ${w.type === "regex" ? `<i class="cf-word-re">RE</i>` : ""}
      ${esc(w.word || "")}
      ${w.source && w.source !== "custom" ? `<span class="cf-word-src">${esc(w.source)}</span>` : ""}
      <button onclick="cfDelWord(${i})" title="${esc(t("chatfilter.word_delete"))}">✕</button>
    </span>
  `).join("");
}

function renderCfExempt(kind, list) {
  const host = document.getElementById("cf-exempt-" + kind);
  if (!host) return;
  const chips = list.map((v, i) => `
    <span class="cf-word">${esc(v)}<button onclick="cfRemoveExempt('${kind}', ${i})" title="${esc(t("chatfilter.word_delete"))}">✕</button></span>
  `).join("");
  host.innerHTML = chips + `
    <span class="cf-chip-add">
      <input type="text" id="cf-exempt-input-${kind}" placeholder="${esc(t("chatfilter.exempt_input_ph"))}" onkeydown="if(event.key==='Enter')cfAddExempt('${kind}')">
      <button class="btn small ghost" onclick="cfAddExempt('${kind}')">${esc(t("chatfilter.exempt_add"))}</button>
    </span>
  `;
}

/* 收集表单当前值 → PUT 保存（改动即时生效） */
/* 词库持久化统一入口：成员面板走 chat_filter.set rpc，本地走 PUT（v1.3 NodeScope） */
async function cfPersist() {
  if (!chatFilterData) return false;
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    return clusterRemoteSaveChatFilter();
  }
  try {
    await api("PUT", "/api/chat_filter", { config: cfConfig(), words: chatFilterData.words || [] });
    return true;
  } catch (e) {
    toast(e.message || t("chatfilter.save_failed"), true);
    return false;
  }
}

async function cfSave() {
  if (!chatFilterData) return;
  const cfg = cfConfig();
  const read = (id) => { const el = document.getElementById(id); return el ? el.checked : undefined; };
  if (read("cf-master") !== undefined) cfg.enabled = read("cf-master");
  if (read("cf-dir-g2q") !== undefined) cfg.game_to_qq = read("cf-dir-g2q");
  if (read("cf-dir-q2g") !== undefined) cfg.qq_to_game = read("cf-dir-q2g");
  const maskInput = document.getElementById("cf-mask-input");
  if (maskInput) cfg.mask_text = (maskInput.value || "*").slice(0, 3);
  const ok = await cfPersist();
  if (ok) renderChatFilter();
}

function cfSetMode(mode) {
  if (!chatFilterData) return;
  cfConfig().mode = mode;
  renderCfMode(mode);
  cfSave();
}

async function cfAddWord() {
  const input = document.getElementById("cf-word-input");
  const regexBox = document.getElementById("cf-word-regex");
  if (!input || !chatFilterData) return;
  const word = (input.value || "").trim();
  if (!word) return;
  const isRegex = !!(regexBox && regexBox.checked);
  /* 正则词条前端预校验：非法 pattern 后端会静默跳过（仅记日志），
     在添加前即时反馈，避免“保存成功却不生效”的困惑 */
  if (isRegex) {
    try { new RegExp(word); } catch (e) {
      toast(t("chatfilter.word_regex_invalid"), true);
      return;
    }
  }
  chatFilterData.words = chatFilterData.words || [];
  /* 与后端去重口径一致（全角→半角 + 小写归一化），重复添加直接拦截，
     避免 UI 显示两条而后端只存一条的前后不一致 */
  const normCf = (s) => String(s || "")
    .replace(/[！-～]/g, (c) => String.fromCharCode(c.charCodeAt(0) - 0xFEE0))
    .replace(/　/g, " ").toLowerCase();
  if (chatFilterData.words.some((w) => normCf(w.word) === normCf(word))) {
    toast(t("chatfilter.word_exists"), true);
    return;
  }
  chatFilterData.words.push({ word, type: isRegex ? "regex" : "plain", source: "custom" });
  input.value = "";
  if (regexBox) {
    regexBox.checked = false;
    const pill = document.getElementById("cf-regex-check");
    if (pill) pill.classList.remove("active");
  }
  const ok = await cfPersist();
  if (ok) renderChatFilter();
}

async function cfDelWord(index) {
  if (!chatFilterData || !chatFilterData.words) return;
  chatFilterData.words.splice(index, 1);
  const ok = await cfPersist();
  if (ok) renderChatFilter();
}

async function cfImportBank(index) {
  const banks = (chatFilterData && chatFilterData.wordbanks) || [];
  const bank = banks[index];
  const file = bank && bank.file;
  if (!file) return;
  // 成员面板：导入目标成员的本机词库（chat_filter.import rpc）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    try {
      await clusterRemoteImportChatFilter({ file });
    } catch (e) {
      toast(e.message || t("chatfilter.save_failed"), true);
    }
    return;
  }
  try {
    const res = await api("POST", "/api/chat_filter/import", { file });
    if (res.data) chatFilterData = res.data;
    renderChatFilter();
    toast(res.msg || t("chatfilter.bank_imported_ok"));
  } catch (e) {
    toast(e.message || t("chatfilter.save_failed"), true);
  }
}

/* 一键导入第三方 .txt 词库：前端读文件文本提交后端解析
   （兼容“每行一个”与“中英文逗号分隔”两种格式，自动去重） */
async function cfImportTextFile(input) {
  const file = input.files && input.files[0];
  input.value = "";  // 允许重复选择同一文件
  if (!file) return;
  // 成员面板：文本经 rpc 中继（180KB 上限，超过提示本地导入）
  if (typeof clusterPanelMember === "function" && clusterPanelMember()) {
    if (file.size > 180 * 1024) {
      toast(t("chatfilter.upload_too_large"), true);
      return;
    }
    let text = "";
    try {
      text = await file.text();
    } catch (e) {
      toast(t("chatfilter.upload_read_failed"), true);
      return;
    }
    try {
      await clusterRemoteImportChatFilter({ text, name: file.name });
    } catch (e) {
      toast(e.message || t("chatfilter.save_failed"), true);
    }
    return;
  }
  if (file.size > 8 * 1024 * 1024) {
    toast(t("chatfilter.upload_too_large"), true);
    return;
  }
  let text = "";
  try {
    text = await file.text();
  } catch (e) {
    toast(t("chatfilter.upload_read_failed"), true);
    return;
  }
  try {
    const res = await api("POST", "/api/chat_filter/import_text", { text, name: file.name });
    if (res.data) chatFilterData = res.data;
    renderChatFilter();
    toast(res.msg || t("chatfilter.bank_imported_ok"));
  } catch (e) {
    toast(e.message || t("chatfilter.save_failed"), true);
  }
}

async function cfAddExempt(kind) {
  const input = document.getElementById("cf-exempt-input-" + kind);
  if (!input || !chatFilterData) return;
  const val = (input.value || "").trim();
  if (!val) return;
  const key = kind === "players" ? "exempt_players" : "exempt_qq";
  const cfg = cfConfig();
  const list = cfg[key] || [];
  if (list.map(String).some((x) => x.toLowerCase() === val.toLowerCase())) { input.value = ""; return; }
  list.push(val);
  cfg[key] = list;
  input.value = "";
  await cfSave();
}

async function cfRemoveExempt(kind, index) {
  if (!chatFilterData) return;
  const key = kind === "players" ? "exempt_players" : "exempt_qq";
  const cfg = cfConfig();
  const list = cfg[key] || [];
  list.splice(index, 1);
  await cfSave();
}
