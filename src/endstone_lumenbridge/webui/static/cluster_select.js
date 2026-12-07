/* LumenBridge 集群服务器选择页（v2 分服双面板架构）
 *
 * 登录后（仅 gateway 且存在在线成员）展示**独立选服页面**（整页替换
 * app-view，非弹窗）；选择目标后进入对应面板：
 *   - 选「主服」→ 主服面板（本地数据源；CLUSTER_SCOPE="all"）
 *   - 选「成员服」→ 成员面板（同一 UI 骨架，读写走 /api/cluster/rpc）
 * 任意时刻可经胶囊「切换」或总览服务器切换模块跳回选服页。
 *   - standalone / member / 无在线成员 → 零改动直接进面板（现状哲学）
 *
 * 依赖 cluster.js 先加载（CLUSTER_STATE / clusterStateMembers /
 * clusterIsGateway / setClusterScope 均为其全局）。
 */

let clusterSelectOnEnter = null;   // 选服页在显时暂存的「进入面板」回调

/* 登录门：等首个集群状态（最多 ~3s），gateway+在线成员 → 选服页；否则直接进面板 */
async function clusterSelectGate(onEnter) {
  try {
    const deadline = Date.now() + 3000;
    while (!(typeof CLUSTER_STATE !== "undefined" && CLUSTER_STATE) && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 120));
    }
  } catch (e) { /* 状态不可得 → 按普通面板进 */ }
  const enter = () => { onEnter(); };
  if (typeof CLUSTER_STATE === "undefined" || !CLUSTER_STATE) { enter(); return; }
  if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) { enter(); return; }
  if (!clusterOnlineMemberNames().length) { enter(); return; }
  showClusterSelectPage(enter);
}

/* 渲染选服页（独立页面：隐藏 app-view，整页呈现；选完调 onEnter 进面板） */
function showClusterSelectPage(onEnter) {
  clusterSelectOnEnter = onEnter;
  const view = document.getElementById("cluster-select-view");
  if (!view) { onEnter(); return; }
  renderClusterSelectView();
  document.getElementById("app-view").style.display = "none";
  view.style.display = "flex";
}

/* 状态轮询刷新（cluster.js pollClusterState 每轮调用）：选服页在显时重绘
 * （保留 onEnter 回调；metrics 实时更新） */
function refreshClusterSelectView() {
  const view = document.getElementById("cluster-select-view");
  if (!view || view.style.display === "none") return;
  if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return;
  renderClusterSelectView();
}

/* 选服页主体（页头 + 主服卡 + 成员卡网格） */
function renderClusterSelectView() {
  const view = document.getElementById("cluster-select-view");
  if (!view) return;
  const st = CLUSTER_STATE || {};
  const members = clusterStateMembers();
  const names = clusterOnlineMemberNames();
  const localName = st.server_name || t("clusterui.select_local_badge");
  const panelMember = (typeof clusterPanelMember === "function" && clusterPanelMember()) || "";

  const stat = (label, v, unit) =>
    `<span class="cluster-select-stat"><b>${esc(v)}</b><i>${esc(label)}${unit || ""}</i></span>`;

  const localCard =
    `<button class="cluster-select-card card glass local${panelMember ? "" : " current"}" id="cluster-select-local">` +
    `<span class="cluster-select-badge tag blue">${esc(t("clusterui.select_local_badge"))}</span>` +
    `<div class="cluster-select-name">${esc(localName)}</div>` +
    `<div class="cluster-select-stats">` +
    stat(t("clusterui.col_players"), t("clusterui.select_local_self")) +
    `</div>` +
    `<div class="cluster-select-desc">${esc(t("clusterui.select_local_desc"))}</div>` +
    `<span class="cluster-select-enter">${esc(t("clusterui.select_enter"))} →</span>` +
    `</button>`;

  const memberCards = names.map((n) => {
    const m = members[n] || {};
    return (
      `<button class="cluster-select-card card glass${n === panelMember ? " current" : ""}" data-name="${esc(n)}">` +
      `<span class="cluster-select-badge tag cyan">${esc(t("clusterui.select_member_badge"))}</span>` +
      `<div class="cluster-select-name">${esc(n)}</div>` +
      `<div class="cluster-select-stats">` +
      stat(t("clusterui.col_players"), m.players != null ? m.players : "—") +
      stat(t("clusterui.col_cpu"), m.cpu != null ? m.cpu : "—", "%") +
      stat(t("clusterui.col_memory"), m.memory != null ? m.memory : "—", "%") +
      `</div>` +
      `<div class="cluster-select-desc">${esc(t("clusterui.select_member_desc"))}</div>` +
      `<span class="cluster-select-enter">${esc(t("clusterui.select_enter"))} →</span>` +
      `</button>`
    );
  }).join("");

  view.innerHTML =
    `<div class="cluster-select-wrap">` +
    `<div class="cluster-select-head">` +
    `<div class="cluster-select-logo"><img src="logo.png" alt="Logo" decoding="async"></div>` +
    `<h2>${esc(t("clusterui.select_title"))}</h2>` +
    `<p>${esc(t("clusterui.select_subtitle"))}</p>` +
    `<div class="cluster-select-meta">` +
    `<span class="status-dot ok"></span><code>${esc(st.listen || "—")}</code>` +
    `<span class="tag gray">${names.length + 1} ${esc(t("clusterui.members_unit"))}</span>` +
    `</div>` +
    `</div>` +
    `<div class="cluster-select-grid">` + localCard + memberCards + `</div>` +
    `<p class="cluster-select-foot">${esc(t("clusterui.select_foot_hint"))}</p>` +
    `</div>`;

  view.querySelector("#cluster-select-local").addEventListener("click", () => enterPanelFromSelect("all"));
  view.querySelectorAll(".cluster-select-card[data-name]").forEach((el) => {
    el.addEventListener("click", () => enterPanelFromSelect(el.dataset.name));
  });
}

/* 从选服页进入面板：设定 scope → 显示 app-view → 执行暂存的进入回调 */
function enterPanelFromSelect(scope) {
  const view = document.getElementById("cluster-select-view");
  if (view) view.style.display = "none";
  document.getElementById("app-view").style.display = "block";
  if (typeof setClusterScope === "function" && CLUSTER_SCOPE !== scope) setClusterScope(scope);
  const onEnter = clusterSelectOnEnter;
  clusterSelectOnEnter = null;
  if (onEnter) onEnter();
  else if (typeof nav === "function") nav(currentPage || "dashboard");
  else if (typeof reloadCurrentPageData === "function") reloadCurrentPageData();
}

/* 任意时刻重开选服页（胶囊「切换」/ 总览切换模块用）：面板暂隐，选服后回到原页 */
function openClusterSelect() {
  const view = document.getElementById("cluster-select-view");
  if (!view || !CLUSTER_STATE || typeof clusterIsGateway !== "function" || !clusterIsGateway()) return;
  showClusterSelectPage(() => {
    document.getElementById("app-view").style.display = "block";
    if (typeof reloadCurrentPageData === "function") reloadCurrentPageData();
  });
}

/* 顶部"当前管理：X"胶囊：成员面板（scope=具体成员）时常驻，防误把成员数据当本服改 */
function updateClusterCapsule() {
  const capsule = document.getElementById("cluster-server-capsule");
  if (!capsule) return;
  const members = (typeof clusterStateMembers === "function" && clusterStateMembers()) || {};
  const scoped = typeof CLUSTER_SCOPE !== "undefined" && CLUSTER_SCOPE !== "all" && members[CLUSTER_SCOPE];
  if (!scoped) { capsule.style.display = "none"; return; }
  capsule.style.display = "inline-flex";
  // 状态点跟随成员真实在线态（此前恒绿：成员心跳已超时被网关踢除时，
  // 面板仍显示"在线"，用户以为操作失败是别的原因）
  const online = scoped.online !== false;
  capsule.innerHTML =
    `<span class="status-dot ${online ? "ok" : "bad"}"></span>` +
    `<span class="cluster-capsule-text">${esc(t("clusterui.capsule_current", { server: CLUSTER_SCOPE }))}` +
    (online ? "" : ` · ${esc(t("clusterui.offline_tag"))}`) + `</span>` +
    `<button class="btn small ghost" onclick="openClusterSelect()">${esc(t("clusterui.capsule_switch"))}</button>`;
}
