/* LumenBridge 成员面板数据源 + 全局应用通道（v2 分服双面板架构）
 *
 * 依赖：app.js（api / t / esc / toast / customConfirm / appendLog 等）与
 * cluster.js（CLUSTER_STATE / clusterRpc / toastRpcResults / clusterPanelMember）。
 *
 * 职责：
 * 1. 成员面板（CLUSTER_SCOPE=成员名）各页读写全部经 /api/cluster/rpc
 *    kinds（config.get/set、rules.list/save、whitelist.list、subplugin.*、
 *    pip.*、logs.tail）——由 app.js 各 loader 的分支调用本文件函数；
 * 2. 统一全局应用通道 clusterSyncWrite：任一面板写操作成功后询问
 *    「应用到全局」（并行 rpc + 聚合回执 toast）。
 */

/* ---------------------------------------------------------------- *
 * 统一全局应用通道：写操作成功后询问是否同步到在线成员（可排除已写服）
 * ---------------------------------------------------------------- */

async function clusterSyncWrite(kind, args, label, opts) {
  try {
    if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return false;
    const exclude = (opts && opts.exclude) || [];
    const members = clusterOnlineMemberNames().filter((n) => !exclude.includes(n));
    if (!members.length) return false;
    const ok = await customConfirm(t("clusterui.apply_global_confirm", { n: members.length, op: label }));
    if (!ok) return false;
    const results = await clusterRpc(kind, members, args, 30);
    toastRpcResults(
      results,
      t("clusterui.apply_global_ok", { op: label }),
      t("clusterui.apply_global_fail", { op: label }),
    );
    return true;
  } catch (e) {
    toast(t("clusterui.apply_global_fail", { op: label, error: e.message }), true);
    return false;
  }
}

/* ---------------------------------------------------------------- *
 * 成员多选弹窗（市场安装分发等"选服"写操作）
 * 返回选中的成员名数组；取消返回 null（Promise）
 * ---------------------------------------------------------------- */
function clusterPickMembers(label, opts) {
  if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return Promise.resolve(null);
  const exclude = (opts && opts.exclude) || [];
  const members = clusterOnlineMemberNames().filter((n) => !exclude.includes(n));
  if (!members.length) return Promise.resolve(null);
  return new Promise((resolve) => {
    let mask = document.getElementById("cluster-pick-mask");
    if (mask) mask.remove();
    mask = document.createElement("div");
    mask.id = "cluster-pick-mask";
    mask.className = "modal-mask show";   // .modal-mask 默认 display:none，必须带 show
    const rows = members.map((n) =>
      `<label class="cluster-pick-row"><input type="checkbox" class="cluster-pick-cb" value="${esc(n)}" checked>` +
      `<span>${esc(n)}</span></label>`).join("");
    mask.innerHTML =
      `<div class="modal glass cluster-pick-modal">` +
      `<h3>${esc(t("clusterui.pick_members_title", { op: label }))}</h3>` +
      `<div class="hint">${esc(t("clusterui.pick_members_hint", { n: members.length }))}</div>` +
      `<div class="cluster-pick-list">${rows}</div>` +
      `<div class="modal-actions">` +
      `<button class="btn small ghost" id="cluster-pick-cancel">${esc(t("common.close"))}</button>` +
      `<button class="btn small" id="cluster-pick-apply">${esc(t("clusterui.pick_members_apply"))}</button>` +
      `</div></div>`;
    document.body.appendChild(mask);
    const done = (val) => { mask.remove(); resolve(val); };
    mask.querySelector("#cluster-pick-cancel").addEventListener("click", () => done(null));
    mask.querySelector("#cluster-pick-apply").addEventListener("click", () => {
      const picked = Array.from(mask.querySelectorAll(".cluster-pick-cb"))
        .filter((cb) => cb.checked).map((cb) => cb.value);
      if (!picked.length) { toast(t("clusterui.pick_members_empty"), true); return; }
      done(picked);
    });
    mask.addEventListener("click", (e) => { if (e.target === mask) done(null); });
  });
}

/* 选服后批量下发：单成员退化为确认框，多成员弹多选（市场安装分发等） */
async function clusterApplyToMembers(kind, args, label, opts) {
  try {
    if (typeof clusterIsGateway !== "function" || !clusterIsGateway()) return false;
    const exclude = (opts && opts.exclude) || [];
    const online = clusterOnlineMemberNames().filter((n) => !exclude.includes(n));
    if (!online.length) return false;
    let servers;
    if (online.length === 1) {
      if (!await customConfirm(t("clusterui.apply_global_confirm", { n: 1, op: label }))) return false;
      servers = online;
    } else {
      servers = await clusterPickMembers(label, { exclude });
      if (!servers || !servers.length) return false;
    }
    const results = await clusterRpc(kind, servers, args, 30);
    toastRpcResults(
      results,
      t("clusterui.apply_global_ok", { op: label }),
      t("clusterui.apply_global_fail", { op: label }),
    );
    return true;
  } catch (e) {
    toast(t("clusterui.apply_global_fail", { op: label, error: e.message }), true);
    return false;
  }
}

/* ---------------------------------------------------------------- *
 * 成员面板配置读写（config.get 脱敏快照 / config.set patch）
 * ---------------------------------------------------------------- */

/* 网关侧 config.set 禁改键（与后端 _CONFIG_BATCH_FORBIDDEN 对齐，双层防线） */
const CLUSTER_CONFIG_REMOTE_FORBIDDEN = new Set([
  "cluster", "webui", "connections", "server_name", "language", "admin_keys",
]);

/* 深度剔除脱敏占位值（纯星串 "******"）：成员 config.get 返回的是脱敏快照，
 * 未改动的敏感项不能回写（会把掩码星号存成真实密钥） */
function stripMaskedSensitive(obj) {
  if (Array.isArray(obj)) {
    return obj.map((x) => stripMaskedSensitive(x));
  }
  if (obj && typeof obj === "object") {
    const out = {};
    for (const [k, v] of Object.entries(obj)) {
      if (typeof v === "string" && /^\*{3,}$/.test(v)) continue;
      out[k] = stripMaskedSensitive(v);
    }
    return out;
  }
  return obj;
}

/* 单成员 rpc 读（返回回执 dict；失败抛 Error 供调用方 toast） */
async function clusterMemberRead(kind, args, timeout) {
  const name = clusterPanelMember();
  const results = await clusterRpc(kind, [name], args || {}, timeout || 10);
  const r = (results && results[name]) || {};
  if (!r || !r.ok) {
    throw new Error(clusterReasonText(r && (r.reason || r.error)) || t("clusterui.member_read_failed"));
  }
  return r;
}

/* 单成员 rpc 写（聚合回执 toast；返回是否成功） */
async function clusterMemberWrite(kind, args, label, timeout) {
  const name = clusterPanelMember();
  const results = await clusterRpc(kind, [name], args, timeout || 30);
  const r = (results && results[name]) || {};
  const ok = !!(r && r.ok);
  if (ok) toast(t("clusterui.member_write_ok", { server: name, op: label }));
  else toast(t("clusterui.member_write_fail", {
    server: name, op: label,
    error: clusterReasonText(r && (r.reason || r.error || r.msg)) || "?",
  }), true);
  return ok;
}

/* 成员面板配置保存：body（表单收集或 JSON 全量）→ 过滤禁改键 + 剔掩码 → patch */
function clusterRemoteConfigPatch(body) {
  const patch = stripMaskedSensitive(body);
  const dropped = Object.keys(patch).filter((k) => CLUSTER_CONFIG_REMOTE_FORBIDDEN.has(k));
  dropped.forEach((k) => delete patch[k]);
  return { patch, dropped };
}

async function clusterRemoteSaveConfig(body) {
  const { patch, dropped } = clusterRemoteConfigPatch(body);
  if (!Object.keys(patch).length) {
    toast(t("clusterui.config_batch_empty"), true);
    return false;
  }
  const ok = await clusterMemberWrite("config.set", { patch }, t("config.title"));
  if (ok && dropped.length) toast(t("clusterui.config_batch_skipped", { keys: dropped.join("、") }));
  return ok;
}

/* ---------------------------------------------------------------- *
 * 成员面板正则读写（rules.list / rules.save）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadRules() {
  const r = await clusterMemberRead("rules.list");
  rulesData = Array.isArray(r.rules) ? r.rules : [];
  renderRulesList();
  syncRulesJson();
}

async function clusterRemoteSaveRules(rules) {
  return clusterMemberWrite("rules.save", { rules }, t("nav.rules"));
}

/* ---------------------------------------------------------------- *
 * 成员面板白名单（whitelist.list；只读视图）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadWhitelist() {
  const domain = (typeof wlDomain !== "undefined" && wlDomain) ? wlDomain : "qq";
  const r = await clusterMemberRead("whitelist.list", { domain });
  const entries = Array.isArray(r.entries) ? r.entries : [];
  const tbody = document.querySelector("#wl-table tbody");
  if (!tbody) return;
  // 与主服面板同列：操作列提供远程解绑（whitelist.unbind kind，成员本机事务）
  const thead = document.querySelector("#wl-table thead");
  if (thead) thead.innerHTML = `<tr><th>${esc(t("whitelist.qq"))}</th><th>${esc(t("whitelist.xbox_id"))}</th><th>${esc(t("whitelist.bound_qq"))}</th><th>${esc(t("whitelist.verified"))}</th><th style="width:110px">${esc(t("common.operations"))}</th></tr>`;
  tbody.innerHTML = entries.length
    ? entries.map((b) => `<tr><td>${esc(b.qid)}</td><td>${esc(b.xbox)}</td><td>${esc(b.qq || "")}</td><td>${esc(b.verified || "")}</td>` +
        `<td><button class="btn small danger wl-unbind-btn" data-qid="${esc(b.qid)}">${esc(t("whitelist.unbind_button"))}</button></td></tr>`).join("")
    : `<tr><td colspan="5" style="color:var(--muted)">${esc(t("whitelist.empty"))}</td></tr>`;
}

/* ---------------------------------------------------------------- *
 * 成员面板"集群设置"（node.info.get / node.cluster.update）
 *
 * 替代旧版误显主服本地连接配置的问题：成员面板连接页只渲染该成员的
 * 集群卡片（sync / 跨服聊天 / 降级提示可改，身份字段只读）与 QQ 适配器
 * 状态摘要（成员侧 QQ 连接由主服统一管理，不可在此增删改）。
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadConnections() {
  const box = document.getElementById("adapter-cards");
  if (!box) return;
  // 添加适配器入口隐藏：成员面板不提供 QQ 适配器增删
  const addBtn = document.getElementById("adapter-add-btn");
  if (addBtn) addBtn.style.display = "none";
  box.innerHTML = `<div class="empty-state">${esc(t("common.loading_config"))}</div>`;
  const member = clusterPanelMember();
  let r;
  try {
    r = await clusterMemberRead("node.info.get", {}, 15);
  } catch (e) {
    box.innerHTML = `<div class="card glass empty-state error">${esc(t("connections.member_view_load_failed", { error: e.message }))}</div>`;
    return;
  }
  const card = r.cluster || {};
  const adapters = Array.isArray(r.adapters) ? r.adapters : [];
  const sync = card.sync || {};
  const syncRows = Object.keys(sync).map((k) => syncFieldRow(k, sync[k])).join("");
  const adapterRows = adapters.map((a) =>
    `<tr><td>${esc(a.name || a.id)}</td><td>${esc(a.type || "")}</td>` +
    `<td><span class="tag ${a.connected ? "green" : "gray"}">${esc(a.connected ? t("connections.connected") : t("connections.disabled"))}</span></td>` +
    `<td style="color:var(--muted)">${esc(t("connections.member_view_adapter_managed"))}</td></tr>`
  ).join("");

  box.innerHTML = `
  <div class="subplugin-card glass" id="member-cluster-view">
    <div class="sp-head">
      <span class="sp-icon">${esc((member || "?").charAt(0).toUpperCase())}</span>
      <span class="name">${esc(member)}</span>
      <span class="tag cyan">${esc(t("connections.cluster_card_role_" + (String(card.role || "member"))))}</span>
      <span class="tag blue">${esc(t("connections.member_view_server_name"))}: ${esc(card.server_name || member)}</span>
    </div>
    <div class="hint" style="margin:8px 0">${esc(t("connections.member_view_hint"))}</div>
    ${adapterRows ? `
    <div class="adapter-collapse open" id="mrc-adapter-collapse">
      <button class="adapter-collapse-header" type="button" onclick="toggleAdapterCollapse(this)">
        <span class="adapter-collapse-arrow">${"↦"}</span>
        <span>${esc(t("connections.member_view_adapters_title"))}</span>
        <span class="adapter-collapse-count">${esc(t("connections.item_count", { n: adapters.length }))}</span>
      </button>
      <div class="adapter-collapse-body"><div class="adapter-collapse-inner">
        <div class="table-wrap"><table class="cluster-table"><thead><tr>
          <th>${esc(t("connections.member_view_adapter_name"))}</th><th>${esc(t("connections.member_view_adapter_type"))}</th>
          <th>${esc(t("connections.member_view_adapter_status"))}</th><th>${esc(t("connections.member_view_adapter_note"))}</th>
        </tr></thead><tbody>${adapterRows}</tbody></table></div>
      </div></div>
    </div>` : `<div class="hint">${esc(t("connections.member_view_no_adapters"))}</div>`}
    ${aeSwitchRow(t("connections.cluster_cross_server_chat"), "mrc-cross-chat", card.cross_server_chat !== false)}
    ${aeSwitchRow(t("connections.cluster_degrade_notify"), "mrc-degrade", card.degrade_notify !== false)}
    <div class="adapter-collapse" id="mrc-sync-collapse">
      <button class="adapter-collapse-header" type="button" onclick="toggleAdapterCollapse(this)">
        <span class="adapter-collapse-arrow">${"↦"}</span>
        <span>${esc(t("connections.sync_section"))}</span>
        <span class="adapter-collapse-count">${esc(t("connections.item_count", { n: Object.keys(sync).length }))}</span>
      </button>
      <div class="adapter-collapse-body"><div class="adapter-collapse-inner">${syncRows}
        <div class="hint">${esc(t("connections.sync_server_level_hint"))}</div>
      </div></div>
    </div>
    <div class="sp-actions">
      <span class="hint" style="flex:1">${esc(t("connections.member_view_save_hint"))}</span>
      <button class="btn small" id="mrc-save">${esc(t("connections.save"))}</button>
    </div>
  </div>`;

  const saveBtn = document.getElementById("mrc-save");
  if (saveBtn) saveBtn.addEventListener("click", async () => {
    const patch = {};
    const crossEl = document.getElementById("mrc-cross-chat");
    if (crossEl) patch.cross_server_chat = crossEl.checked;
    const degradeEl = document.getElementById("mrc-degrade");
    if (degradeEl) patch.degrade_notify = degradeEl.checked;
    const syncPatch = {};
    for (const key of Object.keys(sync)) {
      const el = document.getElementById("ae-sync-" + key);
      if (!el) continue;
      if (typeof sync[key] === "boolean") syncPatch[key] = el.checked;
      else if (key === "max_message_length") syncPatch[key] = Number(el.value) || 256;
      else syncPatch[key] = el.value;
    }
    if (Object.keys(syncPatch).length) patch.sync = syncPatch;
    const ok = await clusterMemberWrite("node.cluster.update", { patch }, t("connections.sync_section"));
    if (ok) await clusterRemoteLoadConnections();
  });
}

/* ---------------------------------------------------------------- *
 * 成员面板子插件（subplugin.list / toggle / uninstall）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadSubplugins() {
  const r = await clusterMemberRead("subplugin.list");
  const data = Array.isArray(r.subplugins) ? r.subplugins : [];
  const box = document.getElementById("sp-list");
  if (!box) return;
  if (!data.length) {
    box.innerHTML = `<div class="card glass empty-state">${esc(t("subplugins.empty"))}</div>`;
    return;
  }
  const member = clusterPanelMember();
  box.innerHTML = data.map((p) => {
    const status = p.loaded
      ? '<span class="tag green">' + esc(t("subplugins.loaded")) + '</span>'
      : p.error
        ? `<span class="tag red" title="${esc(p.error)}">${esc(t("subplugins.failed"))}</span>`
        : '<span class="tag gray">' + esc(t("subplugins.disabled")) + '</span>';
    const encodedName = encodeURIComponent(p.name);
    const configBtn = p.has_config
      ? `<button class="btn small white sp-action-btn" data-action="config" data-name="${esc(p.name)}">${esc(t("subplugins.config_button"))}</button>`
      : "";
    return `<div class="subplugin-card glass" data-sp-name="${esc(p.name)}">
        <div class="sp-head">
          <span class="sp-icon">${esc((p.name || "?").trim().charAt(0).toUpperCase() || "?")}</span>
          <span class="name" title="${esc(p.name)}">${esc(p.name)}</span>
          <span class="tag blue">v${esc(p.version)}</span>
          ${status}
        </div>
        <div class="sp-desc-row">
          <div class="sp-desc">${esc(p.description || t("subplugins.no_description"))}</div>
        </div>
        ${p.error ? `<div class="error-detail" style="color:var(--red);font-family:monospace;font-size:12px;white-space:pre-wrap;max-height:160px;overflow:auto">${esc(p.error)}</div>` : ""}
        <div class="sp-actions">
          <span class="tag cyan" title="${esc(member)}">${esc(member)}</span>
          <span class="spacer"></span>
          ${configBtn}
          <button class="btn small danger sp-action-btn" data-action="uninstall" data-name="${esc(p.name)}">${esc(t("subplugins.uninstall_button"))}</button>
          <div class="switch"><input type="checkbox" id="sp-${esc(encodedName)}" class="sp-toggle" data-name="${esc(p.name)}" ${p.load ? "checked" : ""}>
          <label class="track" for="sp-${esc(encodedName)}"></label></div>
        </div>
      </div>`;
  }).join("");
}

async function clusterRemoteToggleSubplugin(name, enable) {
  const ok = await clusterMemberWrite("subplugin.toggle", { name, enable }, name);
  if (ok) await clusterSyncWrite("subplugin.toggle", { name, enable }, name, { exclude: [clusterPanelMember()] });
  loadSubplugins();
}

async function clusterRemoteUninstallSubplugin(name) {
  if (!await customConfirm(t("subplugins.uninstall_confirm", { name }))) return;
  const ok = await clusterMemberWrite("subplugin.uninstall", { name }, name);
  if (ok) await clusterSyncWrite("subplugin.uninstall", { name }, name, { exclude: [clusterPanelMember()] });
  loadSubplugins();
}

/* 成员面板 zip 上传安装：转 base64 经 rpc 中继（≤180KB），超限提示改用 URL 直装 */
async function clusterRemoteInstallUpload(file) {
  const member = clusterPanelMember();
  if (file.size > 180 * 1024) {
    toast(t("subplugins.install_remote_zip_too_large", { server: member }), true);
    return;
  }
  try {
    const dataB64 = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || "").split(",")[1] || "");
      reader.onerror = () => reject(new Error("read failed"));
      reader.readAsDataURL(file);
    });
    const ok = await clusterMemberWrite("subplugin.install", { data_b64: dataB64 }, file.name, 30);
    if (ok) {
      closeModal("install-modal");
      document.getElementById("zip-input").value = "";
      await clusterSyncWrite("subplugin.install", { data_b64: dataB64 }, file.name, { exclude: [member] });
      loadSubplugins();
    }
  } catch (e) {
    toast(t("subplugins.install_failed", { error: e.message }), true);
  }
}

/* 成员面板子插件配置弹窗：schema 经 subplugin.config.get 快照取回；
 * file 类型项的 upload_url 指向成员本机，网关无法代传文件——渲染层禁用 */
async function clusterRemoteLoadPluginConfig(name) {
  const r = await clusterMemberRead("subplugin.config.get", { name });
  return (r && r.schema) || null;
}

async function clusterRemoteSavePluginConfig(name, values) {
  return clusterMemberWrite("subplugin.config.set", { name, values }, name);
}

/* ---------------------------------------------------------------- *
 * 成员面板 pip（pip.list / pip.install / pip.uninstall）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadPip() {
  const r = await clusterMemberRead("pip.list", {}, 30);
  pipPackagesCache = Array.isArray(r.packages) ? r.packages : [];
  pipLastRenderedQuery = null;
  filterPipPackages(true);
}

async function clusterRemotePipInstall(packages) {
  const ok = await clusterMemberWrite("pip.install", { packages }, packages.join("、"));
  if (ok) await clusterSyncWrite("pip.install", { packages }, packages.join("、"), { exclude: [clusterPanelMember()] });
  loadPipPackages();
}

async function clusterRemotePipUninstall(package) {
  const ok = await clusterMemberWrite("pip.uninstall", { package }, package);
  if (ok) await clusterSyncWrite("pip.uninstall", { package }, package, { exclude: [clusterPanelMember()] });
  loadPipPackages();
}

/* ---------------------------------------------------------------- *
 * 成员面板总览（dashboard）：CLUSTER_STATE 心跳快照渲染
 * ---------------------------------------------------------------- */

function renderMemberDashboard() {
  const member = clusterPanelMember();
  const m = (clusterStateMembers() || {})[member] || {};
  const st = CLUSTER_STATE || {};
  const ver = document.getElementById("dash-version");
  if (ver) ver.textContent = t("dashboard.subtitle", { version: st.version });

  const cards = [
    [t("clusterui.panel_target"), `<span class="tag cyan">${esc(member)}</span>`],
    [t("dashboard.online_players"), (m.players != null ? m.players : "—") + " " + t("dashboard.players_unit")],
    [t("clusterui.col_latency"), m.latency != null ? esc(m.latency) + " ms" : "—"],
    [t("dashboard.member_version"), esc(m.version || "—")],
    [t("dashboard.member_ip"), esc(m.ip || "—")],
    [t("dashboard.member_caps"), (m.caps || []).length + " " + t("dashboard.count_unit")],
    [t("dashboard.member_rpc_inflight"), m.rpc_inflight != null ? m.rpc_inflight : "—"],
    [t("dashboard.member_last_seen"), m.last_seen ? esc(String(m.last_seen)) : "—"],
  ];
  const dashCards = document.getElementById("dash-cards");
  if (dashCards) {
    dashCards.innerHTML = cards
      .map(([k, v]) => `<div class="card glass interactive"><div class="k">${k}</div><div class="v small">${v}</div></div>`)
      .join("");
  }
  const players = document.getElementById("dash-players");
  if (players) players.textContent = t("dashboard.member_players_hint", { n: m.players != null ? m.players : "—" });
  const env = document.getElementById("dash-env");
  if (env) {
    env.innerHTML = `
      <tr><td style="color:var(--muted)">${esc(t("clusterui.panel_target"))}</td><td>${esc(member)}</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.member_version"))}</td><td>${esc(m.version || "—")}</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.member_ip"))}</td><td>${esc(m.ip || "—")}</td></tr>
      <tr><td style="color:var(--muted)">${esc(t("dashboard.member_connected_at"))}</td><td>${esc(m.connected_at || "—")}</td></tr>`;
  }
}

/* 成员面板资源仪表：心跳 cpu/memory 百分比（无核数/总量明细，sub 显示来源） */
function renderMemberMetrics() {
  const member = clusterPanelMember();
  const m = (clusterStateMembers() || {})[member] || {};
  const cpu = typeof m.cpu === "number" ? m.cpu : 0;
  const mem = typeof m.memory === "number" ? m.memory : 0;
  const cpuCard = document.getElementById("metric-cpu-card");
  const memCard = document.getElementById("metric-mem-card");
  if (cpuCard) cpuCard.classList.remove("unavailable");
  if (memCard) memCard.classList.remove("unavailable");
  setGauge("gauge-cpu-ring", "gauge-cpu-val", "gauge-cpu-sub", "gauge-cpu-foot",
    cpu, member, t("dashboard.metric_from_heartbeat"));
  setGauge("gauge-mem-ring", "gauge-mem-val", "gauge-mem-sub", "gauge-mem-foot",
    mem, member, t("dashboard.metric_from_heartbeat"));
}

/* ---------------------------------------------------------------- *
 * 成员面板日志（logs.tail 轮询；本服 SSE 不适用远端）
 * ---------------------------------------------------------------- */

let memberLogTimer = null;
let memberLogLastSig = null;   // 上轮末条签名（time+msg+plugin；缓冲回绕后重建基线）

function _memberLogSig(e) {
  return (e && e.time || "") + "\u0000" + (e && e.msg || "") + "\u0000" + (e && e.plugin || "");
}

async function startMemberLogPolling() {
  stopMemberLogPolling();
  const member = clusterPanelMember();
  if (!member) return;
  const status = document.getElementById("log-status");
  if (status) status.textContent = t("logs.status_connected");
  await pollMemberLogs(member);   // 首轮回放缓冲尾部，避免进入页面空白
  memberLogTimer = setInterval(() => {
    if (currentPage === "logs" && !document.hidden && !(typeof logView !== "undefined" && logView.paused)) pollMemberLogs(member);
  }, 5000);
}

function stopMemberLogPolling() {
  if (memberLogTimer) { clearInterval(memberLogTimer); memberLogTimer = null; }
  memberLogLastSig = null;
}

async function pollMemberLogs(member) {
  try {
    const results = await clusterRpc("logs.tail", [member], { limit: 100 });
    const r = (results && results[member]) || {};
    if (!r || !r.ok || !Array.isArray(r.logs) || !r.logs.length) {
      // 空缓冲：仅在首轮提示一次（不反复覆盖用户滚动位置）
      if (memberLogLastSig === null) {
        const status = document.getElementById("log-status");
        if (status) status.textContent = t("logs.status_member_empty", { server: member });
      }
      return;
    }
    const logs = r.logs;
    let fresh = [];
    if (memberLogLastSig !== null) {
      let idx = -1;
      for (let i = logs.length - 1; i >= 0; i--) {   // 从尾部找上轮末条
        if (_memberLogSig(logs[i]) === memberLogLastSig) { idx = i; break; }
      }
      if (idx >= 0) fresh = logs.slice(idx + 1);     // 常态：基线之后的增量
      // idx<0：缓冲已回绕或末条被挤出——本轮丢弃，仅重置基线（客户端丢帧）
    } else {
      fresh = logs;   // 首轮：回放缓冲尾部（修复进入页面长时间空白）
    }
    memberLogLastSig = _memberLogSig(logs[logs.length - 1]);
    for (const entry of fresh) {
      appendLog({
        time: entry.time, plugin: member, msg: entry.msg, level: entry.level,
      });
    }
  } catch (e) { /* 单轮失败静默（下轮重试） */ }
}

/* ================================================================== *
 * NodeScope 节点作用域（v1.3，HANDOVER §7）
 *
 * 资源归属表是唯一事实源：node-local 资源在成员代理面板下自动转
 * clusterRpc；gateway-global 资源在成员面板下一律禁用并提示（绝
 * 不静默写主服）。后端的对应防线：/api/cluster/rpc 的 kind 白名单
 * （cluster_api._KIND_CAPS）+ 本地写路由的 X-Lumen-Panel 作用域
 * 断言（base.forbid_member_panel_scope）——前端 api() 统一带该头。
 * ================================================================== */

/* 资源 → { scope: "node"|"global", read/write: rpc kind } */
const NODE_SCOPE = {
  config:          { scope: "node", read: "config.get", write: "config.set" },
  rules:           { scope: "node", read: "rules.list", write: "rules.save" },
  whitelist:       { scope: "node", read: "whitelist.list", write: "whitelist.unbind" },
  subplugins:      { scope: "node", read: "subplugin.list", write: "subplugin.reload" },
  subpluginConfig: { scope: "node", read: "subplugin.config.get", write: "subplugin.config.set" },
  subpluginDeps:   { scope: "node", read: "subplugin.deps.sources", write: "subplugin.deps.install" },
  subpluginFiles:  { scope: "node", read: "subplugin.file.get", write: "subplugin.file.set" },
  pip:             { scope: "node", read: "pip.list", write: "pip.install" },
  chatFilter:      { scope: "node", read: "chat_filter.get", write: "chat_filter.set" },
  logs:            { scope: "node", read: "logs.tail" },
  nodeInfo:        { scope: "node", read: "node.info.get", write: "node.cluster.update" },
  /* gateway-global：成员面板禁用 + 提示 */
  connectionsWrite: { scope: "global" },
  marketplace:      { scope: "global" },
  frameworkUpdate:  { scope: "global" },
  serverReload:     { scope: "global" },
  customPages:      { scope: "global" },
  clusterToken:     { scope: "global" },
};

/* 当前是否处于成员代理面板（cluster.js clusterPanelMember 非空） */
function nodeScopeMemberPanel() {
  return (typeof clusterPanelMember === "function" && clusterPanelMember()) || "";
}

/* 归属守卫：global 资源在成员面板下拦截并提示；返回 true = 已拦截 */
function nodeScopeGuard(resource, opts) {
  const res = NODE_SCOPE[resource];
  if (!res) {
    // 未登记资源按保守处理：成员面板下一律禁用（绝不静默写主服）
    if (nodeScopeMemberPanel()) {
      toast(t("clusterui.nodescope_global_forbidden"), true);
      return true;
    }
    return false;
  }
  if (res.scope !== "global" || !nodeScopeMemberPanel()) return false;
  if (opts && opts.silent) return true;   // 仅拦截不出提示（入口已隐藏场景）
  toast(t("clusterui.nodescope_global_forbidden"), true);
  return true;
}

/* ---------------------------------------------------------------- *
 * 成员面板子插件：热重载 / 声明依赖安装（node-local）
 * ---------------------------------------------------------------- */

/* name 为空 = 全部热重载（subplugin.reload 的成员侧同口径） */
async function clusterRemoteReloadSubplugin(name) {
  const args = name ? { name } : {};
  const label = name || t("subplugins.reload_button");
  const ok = await clusterMemberWrite("subplugin.reload", args, label, 30);
  await loadSubplugins();
  // 单个与全部重载都提供"应用到其余成员"（此前仅单个有，全部重载缺失，
  // 用户在成员面板全部重载后无法一键同步到其他服）
  if (ok) await clusterSyncWrite("subplugin.reload", args, label, { exclude: [clusterPanelMember()] });
  return ok;
}

/* 声明依赖自动补装：成员侧无任务进度窗，回执后刷新列表为准 */
async function clusterRemoteInstallDeps(name) {
  const member = clusterPanelMember();
  toast(t("clusterui.member_task_note", { server: member }));
  const ok = await clusterMemberWrite("subplugin.deps.install", { name }, name, 30);
  if (ok) await loadSubplugins();
  return ok;
}

/* 依赖补全方式探测（成员本机清单 + 成员自己的市场配置） */
async function clusterRemoteLoadDepsSources(name) {
  const r = await clusterMemberRead("subplugin.deps.sources", { name });
  return (r && {
    name, market_enabled: !!r.market_enabled,
    subplugins: Array.isArray(r.subplugins) ? r.subplugins : [],
    endstone: Array.isArray(r.endstone) ? r.endstone : [],
    unverified: !!r.unverified,
  }) || null;
}

/* Endstone 插件依赖落盘到成员（URL 直下或 base64 字节流） */
async function clusterRemoteEndstoneDep(args) {
  const label = args && (args.filename || args.url) || "";
  const ok = await clusterMemberWrite("subplugin.deps.endstone", args, label, 30);
  if (ok) toast(t("subplugins.es_saved") + " → " + clusterPanelMember());
  return ok;
}

/* ---------------------------------------------------------------- *
 * 成员面板子插件文件浏览与在线编辑（node-local，≤180KB）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadFiles(name) {
  const r = await clusterMemberRead("subplugin.files", { name });
  return (r && Array.isArray(r.files)) ? r.files : [];
}

async function clusterRemoteReadFile(name, path) {
  const r = await clusterMemberRead("subplugin.file.get", { name, path }, 15);
  return (r && { path: r.path, content: r.content }) || null;
}

async function clusterRemoteSaveFile(name, path, content) {
  return clusterMemberWrite("subplugin.file.set", { name, path, content }, path, 30);
}

/* ---------------------------------------------------------------- *
 * 成员面板聊天屏蔽词库（node-local）
 * ---------------------------------------------------------------- */

async function clusterRemoteLoadChatFilter() {
  const r = await clusterMemberRead("chat_filter.get", {}, 15);
  const data = (r && r.data) || { config: {}, words: [], wordbanks: [] };
  chatFilterData = data;
  renderChatFilter();
}

async function clusterRemoteSaveChatFilter() {
  if (!chatFilterData) return false;
  const args = { config: chatFilterData.config || {}, words: chatFilterData.words || [] };
  // 不弹"应用到其余成员"：词库是每次开关/增删词即时持久化（cfPersist），
  // 逐次弹确认会打断操作；跨服统一词库应走主服面板的导入/保存流程。
  return clusterMemberWrite("chat_filter.set", args, t("nav.chatfilter") || "chat_filter", 30);
}

/* 词库导入：file = 成员本机内置词库；text+name = 文本直传（≤180KB） */
async function clusterRemoteImportChatFilter(args) {
  const r = await clusterMemberRead("chat_filter.import", args, 30);
  if (r && r.ok && r.data) {
    chatFilterData = r.data;
    renderChatFilter();
    toast(t("chatfilter.bank_imported_ok") + " (" + (r.added != null ? r.added : "?") + ")");
    return true;
  }
  return false;
}

/* ---------------------------------------------------------------- *
 * 成员面板白名单解绑（node-local 同步事务；代替旧只读视图）
 * ---------------------------------------------------------------- */

async function clusterRemoteUnbindWhitelist(qq) {
  const domain = (typeof wlDomain !== "undefined" && wlDomain) ? wlDomain : "qq";
  const results = await clusterRpc("whitelist.unbind", [clusterPanelMember()], { qq, domain }, 30);
  const r = (results && results[clusterPanelMember()]) || {};
  if (r && r.ok) {
    toast(r.msg || t("whitelist.unbind_success"));
  } else {
    toast((r && (r.msg || r.reason || r.error)) || t("whitelist.unbind_failed"), true);
  }
  await loadWhitelist();
}
