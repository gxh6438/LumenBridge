/* LumenBridge 集群 WebUI 前端核心（v2 分服双面板架构）
 *
 * 依赖 app.js 先加载（api / t / esc / toast / customConfirm 均为其全局函数）。
 * 一切集群 UI 显隐由 GET /api/cluster/state 驱动：
 *   - standalone / 适配器关闭：无任何集群 UI（单服行为零改动）
 *   - gateway：登录 → 选服页（cluster_select.js）→ 主服面板（本地数据源）
 *     或成员面板（CLUSTER_SCOPE=成员名，各页读写走 /api/cluster/rpc）
 *   - member 自身面板：维持只读横幅（不变）
 *
 * 状态轮询独立于 dashboard 的 10s 轮询：进入面板即开始，登出即停止。
 */

let CLUSTER_STATE = null;            // /api/cluster/state 最新快照（null = 尚未取到）
let CLUSTER_STATE_STALE = false;     // 上一次轮询失败：快照可能是旧的（UI 不闪断）
let clusterPollTimer = null;         // 10s 轮询句柄
let clusterPollInFlight = false;     // 在途守卫（上一次未返回不叠加）
// 双面板路由核心：CLUSTER_SCOPE = "all"（主服面板） | 成员服名（成员面板）
let CLUSTER_SCOPE = localStorage.getItem("lumen_cluster_scope") || "all";

function clusterRole() { return CLUSTER_STATE && CLUSTER_STATE.role || "standalone"; }
function clusterIsGateway() { return clusterRole() === "gateway"; }
function clusterIsMember() { return clusterRole() === "member"; }
function clusterActive() { return clusterRole() !== "standalone"; }

/* 当前成员面板的目标成员（gateway + scope 指向在线成员时非空，否则 ""） */
function clusterPanelMember() {
  if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return "";
  const members = clusterStateMembers();
  const name = CLUSTER_SCOPE !== "all" && members[CLUSTER_SCOPE] ? CLUSTER_SCOPE : "";
  return name;
}

/* ---------------------------------------------------------------- *
 * 状态轮询（登录后启动；standalone 请求也只走一次即隐藏全部 UI）
 * ---------------------------------------------------------------- */

async function pollClusterState() {
  if (!TOKEN || clusterPollInFlight) return;
  clusterPollInFlight = true;
  try {
    const { data } = await api("GET", "/api/cluster/state");
    /* 载荷校验：非 JSON 错误页 / 空对象会被 api() 当成 {} 返回，
       若直接采信 role 会变成 standalone → 集群 UI 整块消失再出现 */
    if (!data || typeof data.role !== "string") {
      throw new Error("bad cluster state payload");
    }
    CLUSTER_STATE = data;
    CLUSTER_STATE_STALE = false;
    renderClusterChrome();
    renderDashboardSwitchCard();
    refreshClusterSelectView();
  } catch (e) {
    const status = e && e.status;
    if (status === 404 || status === 403) {
      /* 接口不可用（旧版本后端 / 无权限）：真·无集群，降级隐藏全部集群 UI */
      CLUSTER_STATE = null;
      CLUSTER_STATE_STALE = false;
      renderClusterChrome();
      renderDashboardSwitchCard();
      refreshClusterSelectView();
    } else {
      /* 瞬时失败（网络抖动 / 5xx / 载荷异常）：保留上一份快照只标脏。
         绝不能因为一次失败就把「服务器管理」卡片和选服页整块摘掉，
         也不能把成员作用域静默切回主服。 */
      CLUSTER_STATE_STALE = true;
      if (typeof updateClusterCapsule === "function") updateClusterCapsule();
    }
  }
  clusterPollInFlight = false;
}

function startClusterPolling() {
  if (!TOKEN || clusterPollTimer) return;
  pollClusterState();
  clusterPollTimer = setInterval(pollClusterState, 10000);
}

function stopClusterPolling() {
  if (clusterPollTimer) { clearInterval(clusterPollTimer); clusterPollTimer = null; }
  CLUSTER_STATE = null;
  CLUSTER_STATE_STALE = false;
  renderClusterChrome();
  renderDashboardSwitchCard();
  refreshClusterSelectView();
}

/* ---------------------------------------------------------------- *
 * 全局组件：成员只读横幅 + 面板身份胶囊（仅 member 自身面板出横幅）
 * ---------------------------------------------------------------- */

function renderClusterChrome() {
  if (typeof updateClusterCapsule === "function") updateClusterCapsule();  // 胶囊随状态刷新
  // 成员面板下离线/掉线时自动回落主服面板（capsule 同步隐藏）。
  // 只在「快照新鲜」时才判定掉线：轮询瞬时失败（CLUSTER_STATE_STALE）时
  // 成员只是暂时查不到，绝不能静默切回主服——那会让后续写操作悄悄落到
  // 主服，正是 NodeScope 要防的事。回落时给出提示，避免用户以为面板坏了。
  const target = clusterPanelMember();
  if (!target && CLUSTER_SCOPE !== "all" && clusterIsGateway() && !CLUSTER_STATE_STALE) {
    const gone = CLUSTER_SCOPE;
    setClusterScope("all");
    if (typeof toast === "function") {
      toast(t("clusterui.member_offline_fallback", { server: gone }), false);
    }
  }
  // 审计入口（gateway 面板专属；成员面板不出）
  const auditBtn = document.getElementById("cluster-audit-btn");
  if (auditBtn) auditBtn.style.display = clusterIsGateway() ? "" : "none";
  applyPanelNavGating();
}

function clusterStateMembers() {
  const m = (CLUSTER_STATE && CLUSTER_STATE.members) || {};
  return (m && typeof m === "object" && !Array.isArray(m)) ? m : {};
}

/* 在线成员名单（gateway 视角成员表恒在线；异常时兜底空表） */
function clusterOnlineMemberNames() {
  if (typeof clusterStateMembers !== "function" || typeof clusterIsGateway !== "function") return [];
  if (!clusterIsGateway()) return [];
  const m = clusterStateMembers();
  return Object.keys(m).filter((n) => m[n] && m[n].online !== false).sort();
}

/* 在线成员名：cluster_select.js 选服页复用 */
function clusterServerNames() {
  return Object.keys(clusterStateMembers()).sort();
}

/* ---------------------------------------------------------------- *
 * 双面板切换（选服页选择目标后调用；页面按需重载）
 * ---------------------------------------------------------------- */

function setClusterScope(scope) {
  CLUSTER_SCOPE = scope || "all";
  localStorage.setItem("lumen_cluster_scope", CLUSTER_SCOPE);
  if (typeof updateClusterCapsule === "function") updateClusterCapsule();
  applyPanelNavGating();
  reloadCurrentPageData();
}

/* 面板切换后当前页数据重载（nav() 对同页 return，需手动触发 loader） */
function reloadCurrentPageData() {
  const page = currentPage || "dashboard";
  // 自定义页面导航必须重载：主服面板的按钮在切到成员面板后残留会
  // 导致「进入附服管理页仍显示主服的自定义页面」（loadCustomPages
  // 内部在成员面板时会清空列表——各服管理页面完全分开）
  if (typeof loadCustomPages === "function") loadCustomPages();
  if (page === "dashboard") loadDashboard();
  else if (page === "config") loadConfig();
  else if (page === "rules") loadRules();
  else if (page === "whitelist") loadWhitelist();
  else if (page === "subplugins") loadSubplugins();
  else if (page === "packages") loadPipPackages();
  else if (page === "logs") initLogs();
}

/* 成员面板隐藏网关专属导航（市场安装落在本服，避免误装） */
function applyPanelNavGating() {
  const navItem = document.querySelector('.nav-item[data-page="marketplace"]');
  if (navItem) navItem.style.display = clusterPanelMember() ? "none" : "";
}

/* ---------------------------------------------------------------- *
 * 总览服务器切换模块（gateway；美观卡片：当前面板 + 全服一览 → 跳选服页）
 * ---------------------------------------------------------------- */

function renderDashboardSwitchCard() {
  const section = document.getElementById("dash-switch-section");
  if (!section) return;
  if (!clusterIsGateway()) { section.style.display = "none"; return; }
  section.style.display = "";
  const body = document.getElementById("dash-switch-body");
  if (!body) return;
  const st = CLUSTER_STATE || {};
  const members = clusterStateMembers();
  const names = Object.keys(members).sort();
  const panelMember = clusterPanelMember();
  const currentName = panelMember || (st.server_name || t("clusterui.self_server"));
  const currentBadge = panelMember
    ? '<span class="tag cyan">' + esc(t("clusterui.select_member_badge")) + '</span>'
    : '<span class="tag blue">' + esc(t("clusterui.select_local_badge")) + '</span>';

  const stat = (label, v, unit) =>
    `<span class="sw-stat"><b>${esc(v)}</b><i>${esc(label)}${unit || ""}</i></span>`;

  const currentCard =
    `<div class="sw-card current" onclick="openClusterSelect()" role="button" tabindex="0">
      <span class="sw-badge">${currentBadge}</span>
      <div class="sw-name">${esc(currentName)}</div>
      <div class="sw-stats">` +
    stat(t("clusterui.col_players"), panelMember && members[panelMember] && members[panelMember].players != null ? members[panelMember].players : "—") +
    stat(t("clusterui.col_cpu"), panelMember && members[panelMember] && members[panelMember].cpu != null ? members[panelMember].cpu : "—", "%") +
    stat(t("clusterui.col_memory"), panelMember && members[panelMember] && members[panelMember].memory != null ? members[panelMember].memory : "—", "%") +
    `</div>
      <span class="sw-switch">${esc(t("clusterui.switch_open"))} →</span>
    </div>`;

  const memberCards = names.map((n) => {
    const m = members[n] || {};
    const active = n === panelMember ? " current" : "";
    return `<div class="sw-card${active}" onclick="openClusterSelect()" role="button" tabindex="0">
      <span class="sw-badge"><span class="tag cyan">${esc(t("clusterui.select_member_badge"))}</span></span>
      <div class="sw-name">${esc(n)}</div>
      <div class="sw-stats">` +
      stat(t("clusterui.col_players"), m.players != null ? m.players : "—") +
      stat(t("clusterui.col_cpu"), m.cpu != null ? m.cpu : "—", "%") +
      stat(t("clusterui.col_memory"), m.memory != null ? m.memory : "—", "%") +
      `</div>
      <span class="sw-latency"><span class="status-dot ${m.online === false ? "bad" : "ok"}"></span>` +
      esc(m.latency != null ? m.latency + " ms" : t("clusterui.offline_tag")) +
      `</span>
    </div>`;
  }).join("");

  body.innerHTML =
    `<div class="sw-head">` +
    `<span class="sw-title">${esc(t("clusterui.switch_title"))} <span class="tag blue">${esc(t("clusterui.role_gateway"))}</span></span>` +
    `<span class="sw-link"><span class="status-dot ${st.connected ? "ok" : "bad"}"></span>` +
    (st.connected ? esc(t("clusterui.link_ok")) : esc(t("clusterui.link_down"))) +
    (st.listen ? ` · <code>${esc(st.listen)}</code>` : "") +
    ` · <button class="btn small" onclick="openClusterSelect()">${esc(t("clusterui.switch_open"))}</button>` +
    `</span></div>` +
    `<div class="sw-grid">${currentCard}${memberCards}</div>` +
    `<div class="hint" style="margin:10px 2px 0">${esc(t("clusterui.switch_hint"))}</div>`;
}

/* ---------------------------------------------------------------- *
 * 集群密钥重生成（适配器卡片；明文一次性弹窗，落盘只存 sha256）
 * ---------------------------------------------------------------- */

async function clusterRegenToken() {
  // token 治理 = gateway-global：成员代理面板下禁用（v1.3 NodeScope）
  if (typeof nodeScopeGuard === "function" && nodeScopeGuard("clusterToken")) return;
  if (!await customConfirm(t("clusterui.token_confirm"))) return;
  try {
    const { data } = await api("POST", "/api/cluster/token");
    const token = (data && data.token) || "";
    if (!token) throw new Error("empty token");
    showClusterTokenModal(token);
  } catch (e) { toast(t("clusterui.token_failed", { error: e.message }), true); }
}

function showClusterTokenModal(token) {
  let mask = document.getElementById("cluster-token-mask");
  if (mask) mask.remove();
  mask = document.createElement("div");
  mask.id = "cluster-token-mask";
  // 必须带 show：.modal-mask 默认 display:none（lumen.css），缺它弹窗不显示，
  // 而明文密钥只此一次展示——用户将拿不到 token。
  mask.className = "modal-mask show";
  mask.innerHTML =
    `<div class="modal glass cluster-token-modal">` +
    `<h3>${esc(t("clusterui.token_modal_title"))}</h3>` +
    `<div class="cluster-token-warn">${esc(t("clusterui.token_once_warning"))}</div>` +
    `<div class="secret-field cluster-token-field">` +
    `<input type="text" id="cluster-token-value" readonly value="${esc(token)}" onclick="this.select()">` +
    `</div>` +
    `<div class="modal-actions">` +
    `<button class="btn small" id="cluster-token-copy">${esc(t("common.copy"))}</button>` +
    `<button class="btn small ghost" id="cluster-token-close">${esc(t("common.close"))}</button>` +
    `</div></div>`;
  document.body.appendChild(mask);
  mask.querySelector("#cluster-token-copy").addEventListener("click", async () => {
    const ok = await copyToClipboard(token);
    toast(ok ? t("clusterui.token_copied") : t("clusterui.token_copy_failed"));
  });
  mask.querySelector("#cluster-token-close").addEventListener("click", () => mask.remove());
  mask.addEventListener("click", (e) => { if (e.target === mask) mask.remove(); });
}

/* ---------------------------------------------------------------- *
 * 批量 rpc 工具（gateway 限定；api_cluster_rpc 白名单 kind）
 * ---------------------------------------------------------------- */

async function clusterRpc(kind, servers, args, timeout) {
  const res = await api("POST", "/api/cluster/rpc", {
    kind, servers, args: args || {}, timeout: timeout || 10,
  });
  return (res && res.data && res.data.results) || {};
}

/* rpc 失败原因 → 可读文案（后端细分 offline / inflight_full / no_capability 等；
   未知原因码原样回显，避免吞掉后端新增的语义） */
function clusterReasonText(reason) {
  if (!reason) return "?";
  const key = "clusterui.reason_" + String(reason);
  const text = t(key);
  return text === key ? String(reason) : text;
}

/* 逐服回执提示：成功数 / 失败数与原因（写类操作后统一弹一次） */
function toastRpcResults(results, okMsg, failMsg) {
  const entries = Object.entries(results || {});
  if (!entries.length) return;
  const failed = entries.filter(([, r]) => !r || !r.ok);
  if (!failed.length) {
    toast(okMsg + "（" + entries.length + "）");
    return;
  }
  const detail = failed
    .map(([n, r]) => {
      // 原因码 + 后端透传的细节（下载失败/安装异常原文），不再只显示一个 "error"
      const reason = clusterReasonText(r && (r.reason || r.error));
      const extra = r && r.error && r.reason ? String(r.error) : "";
      return n + ": " + reason + (extra ? "（" + extra + "）" : "");
    })
    .join("；");
  toast(failMsg + " — " + detail, true);
}

/* ---------------------------------------------------------------- *
 * 集群审计（gateway；logs 页切换视图查看 audit.jsonl 尾部）
 * ---------------------------------------------------------------- */

let clusterAuditVisible = false;

/* 离开日志页时还原（app.js nav() 调用）：审计视图关闭、成员日志轮询停止 */
function _resetClusterLogViews() {
  if (clusterAuditVisible) toggleClusterAuditView();
  if (typeof stopMemberLogPolling === "function") stopMemberLogPolling();
}

function toggleClusterAuditView() {
  clusterAuditVisible = !clusterAuditVisible;
  const auditBox = document.getElementById("cluster-audit-box");
  const logBox = document.getElementById("log-box");
  const btn = document.getElementById("cluster-audit-btn");
  if (auditBox) auditBox.style.display = clusterAuditVisible ? "block" : "none";
  if (logBox) logBox.style.display = clusterAuditVisible ? "none" : "block";
  if (btn) btn.classList.toggle("active", clusterAuditVisible);
  if (clusterAuditVisible) loadClusterAudit();
}

async function loadClusterAudit() {
  const box = document.getElementById("cluster-audit-box");
  if (!box) return;
  if (!clusterIsGateway()) { box.innerHTML = '<div class="empty-state">' + esc(t("clusterui.gateway_only_hint")) + '</div>'; return; }
  box.innerHTML = '<div class="empty-state">' + esc(t("common.loading_config")) + '</div>';
  try {
    const { data } = await api("GET", "/api/cluster/audit?limit=100");
    const entries = Array.isArray(data) ? data : [];
    const rows = entries.map((e) => {
      const detail = e.detail ? (typeof e.detail === "object" ? JSON.stringify(e.detail) : String(e.detail)) : "";
      return `<tr><td>${esc(e.time || "")}</td><td><span class="tag blue">${esc(e.action || "")}</span></td><td>${esc(e.target || "")}</td>` +
        `<td>${esc(e.actor || "")}</td><td>${esc(e.origin_ip || "")}</td><td><code>${esc(e.rid || "")}</code></td>` +
        `<td class="audit-detail-cell" title="${esc(detail)}">${esc(detail.length > 120 ? detail.slice(0, 120) + "…" : detail)}</td></tr>`;
    }).join("");
    box.innerHTML = rows
      ? `<div class="card glass table-wrap"><table class="cluster-table"><thead><tr>` +
        `<th>${esc(t("clusterui.audit_time"))}</th><th>${esc(t("clusterui.audit_action"))}</th><th>${esc(t("clusterui.audit_target"))}</th>` +
        `<th>${esc(t("clusterui.audit_actor"))}</th><th>IP</th><th>rid</th><th>${esc(t("clusterui.audit_detail"))}</th></tr></thead><tbody>${rows}</tbody></table></div>`
      : '<div class="empty-state">' + esc(t("clusterui.audit_empty")) + '</div>';
  } catch (e) {
    box.innerHTML = '<div class="empty-state error">' + esc(t("clusterui.audit_load_failed", { error: e.message })) + '</div>';
  }
}
