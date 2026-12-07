# LumenBridge 1.2.0 交接文档

> 交接日期：2026-11-30　版本：**1.2.0**　测试基线：**792 passed + 8 subtests**
> 本轮性质：多服集群「9 项用户反馈」修复 + 复核。**核心遗留（节点作用域建模）按用户决定交由下一位开发者完成**，本文档 §5/§6/§7 是重点。
> 历史文档：`HANDOFF.md`（第五波）、`HANDOFF_V2.md`（第六波 v2 双面板）。本文档覆盖 1.2.0 这一轮，与前两者互补。

---

## 1. 交付物

| 文件 | 说明 |
|---|---|
| `dist/endstone_lumenbridge-1.2.0-py3-none-any.whl` | 可安装 wheel（含全部前端静态资源） |
| `lumenbridge-1.2.0-full.zip` | 完整项目源码（src/tests/docs/scripts/plans/本档 + dist） |

安装：把 wheel 放进 Endstone `plugins/` 目录后启动/重载服务器。前端静态资源随 wheel 下发，`no-cache + ETag`，升级后普通刷新即可。

---

## 2. 版本与验证基线

- 版本：`pyproject.toml` / `src/endstone_lumenbridge/__init__.py` 均为 `1.2.0`。
- 测试：`python -m pytest tests -q` → **792 passed, 8 subtests passed**。
- 前端语法：`node --check`（以 `.cjs` 方式校验 `app.js` / `cluster.js` / `cluster_pages.js`）全部通过。
- 新增测试：`tests/cluster/test_v12_cluster_governance.py`（22 例），覆盖真实 `ConnectionManager` 契约、群路由、节点级 RPC、sync 迁移、member 不建连等。

---

## 3. 本轮已修复的 9 项（逐条核对）

| # | 用户诉求 | 状态 | 关键实现 |
|---|---|---|---|
| 1 | 附属服独立面板（连接/子插件/日志） | **部分完成** ⚠ | 读远程 + 核心写远程已做；写操作未统一代理，见 §5。子插件「应用到全局」提示已做（≤180KB）；日志空白已修（首轮回放） |
| 2 | 有选项字段用中文下拉、禁用原生控件、manual 联动+动画 | **源码已具备** ✅ | `webui/sensitive.py` 的 `CONFIG_WIDGETS`（language / chat.forward_cancelled / whitelist.official_qq_bind_mode）+ `visible_when` + `lumen.css` 收放动画。**注意**：该能力是 1.1.0 发布后才进源码的，正式 1.1.0 wheel 没有；装 1.2.0 才有 |
| 3 | 群内「查服/执行」只有主服回应 | **部分完成** ⚠ | 成员侧管理员判定与群白名单已修（成员会执行规则）；`/执行 <服|all>` 经 `ClusterCommandRouter` 扇出聚合。**「查服」仍是各服各回一条，未聚合**，见 §6 |
| 4 | 子插件消息仍为原文（无服务器名前缀） | **完成** ✅ | 前缀下沉到适配器发送层（`OneBotAdapter`/`QQOfficialAdapter.send_group_msg|send_private_msg`），`no_prefix` 仅集群中继用 |
| 5 | 删「只读视图」提示、隐藏多余适配器 | **完成** ✅ | `cluster-readonly-banner` 全库删除；member 连接页只渲染集群卡片、隐藏添加按钮与 QQ 卡 |
| 6 | QQ/OneBot 的「群服互通」移到集群适配器 | **完成** ✅ | `sync` 迁入集群卡片（幂等迁移 `_migrate_sync_to_cluster`）；适配器弹窗改为提示去向 |
| 7 | 新增 QQ 群路由 | **完成（按服维度）** ✅ | 集群卡片 `routing.by_server` + `default_groups`，广播类消息按来源服路由。见 §6 关于「按适配器维度 / 会话回复」的边界 |
| 8 | `不支持的 OneBot 动作: admin_key_set` | **完成** ✅ | 4 处改为 `connections.admin_key_set()`；`AdapterHub.__getattr__` 加 OneBot 动作前缀白名单，从机制上杜绝 |
| 9 | 关闭 onebot 仍反复重连 | **完成** ✅ | 重连上限 30 次；member 角色 `reload_onebot_connection` 强制不建连并 `stop_all` |

复核阶段额外发现并修复：
1. `uploadUpdateZip` / `uploadDepsSpZip` 未走成员中继（会写主服）→ 已加分支。
2. 群路由早期丢消息（QQ 官方域群列表异步发现为空时）→ 改为「声明者优先 + 兜底适配器补发无主目标群」，并补测试。
3. `cluster_pages.js` 一处与实际行为矛盾的注释 → 已修正。
4. **多服消息格式**：`chat.prefix_server_name` 由 `[服名]\\n`（换行）改为 `[服名] `（同一行），开/关服通知里的通用 `[服务器]` 由具体服名替代（只显示一个括号）；并修复游戏事件广播前缀被适配器层二次注入的双前缀隐患（`_broadcast_local` / `_broadcast_without_groups` 统一 `no_prefix=True`，前缀只在 chat_sync 注入一次）。补 2 例测试（`test_server_start_single_bracket`、`test_player_chat_prefix_same_line`）。

---

## 4. 架构现状（务必先读，再读 §5）

- **集群角色**：`gateway` / `member` / `standalone`。gateway 持有全部 QQ 连接并对内监听；member 零 QQ 凭据、只连 gateway。
- **双面板模型**：登录 gateway 后先「选服」→ 进入某个成员的分服代理面板（`CLUSTER_SCOPE` = 成员名，`clusterPanelMember()` 判定）。
- **数据通道**：前端经 `/api/cluster/rpc` → gateway `ClusterApi` → 目标 member 的 `MemberRpcHandler`（`cluster/member_rpc.py` 的 kind 分派表）。
- **当前支持的全部 RPC kind**（19 个，见 `cluster/member_rpc.py` L58-77）：
  `xbox_lookup`、`config.get/set`、`rules.list/save`、`whitelist.list`、`subplugin.list/config.get/config.set/toggle/uninstall/install`、`pip.list/install/uninstall`、`logs.tail`、`node.info.get`、`node.cluster.update`。

---

## 5. 核心缺陷：节点作用域（Node Scope）没有建模 ⚠⚠

> 这是用户直接点出的架构级问题，**本轮未重构，按用户决定交给下一位**。

### 5.1 现状本质

当前是 **「读远程 + 对主流程逐操作补写分支」** 的混合态：

- 已远程读写：配置、正则、子插件列表 + toggle/uninstall/install/config、pip、日志、集群卡片。
- **没有统一数据层**：`clusterPanelMember()` 在 `app.js` / `cluster_pages.js` 中散布数十处手写判断，每处 loader/saver 各自决定走本地还是 rpc。
- **没有资源归属模型**：没有「gateway-global vs node-local」分类表，无法自动判断「该代理还是该禁用」。

### 5.2 可复现的混合态 Bug（真实、未修）

| 位置 | 现象 | 根因 |
|---|---|---|
| 成员面板 → 子插件页 → 「热重载 / 更新依赖 / 安装依赖 / requirements / endstone-dep」 | 列表来自目标成员，但点击后实际重载/安装的是 **主服** 的插件 | `reloadSingleSubplugin`、`reloadSubplugins`、`updateSubpluginDependencies`、`autoInstallDeps`、`dispatchDepsWay` 均无成员分支，直连本地 `/api/...` |
| 成员面板 → 配置页 →「聊天屏蔽」标签 | 读取/保存的是 **主服** 的屏蔽词库 | `loadChatFilter`（GET `/api/chat_filter`）、`cfSave`（PUT `/api/chat_filter`）无成员分支 |
| 成员面板 → 框架更新 / 服务器重载 | 作用于 **主服** | `promptEsReload`、`reloadFrameworkUpdate`、`applyFrameworkUpdate` 无成员分支 |
| 成员面板 → 市场页 | 导航已隐藏（`cluster.js` L127-130），但**无守卫** | 仅靠隐藏，函数本身仍打本地 |
| 成员面板 → 白名单 | 只读，无解绑按钮；`unbind()` 无守卫 | `whitelist.list` 只读；无 `whitelist.unbind` 写 kind |
| 成员面板 → 连接页 | QQ 适配器卡与添加按钮已隐藏；连接增删改无守卫 | 仅靠隐藏 |

对应文件（行号为 1.2.0 时点）：
- `src/endstone_lumenbridge/webui/static/app.js`：`reloadSingleSubplugin` L3762、`reloadSubplugins` L3788、`autoInstallDeps` L4864、`updateSubpluginDependencies` L5896、`dispatchDepsWay` L5998、`loadChatFilter` L7404、`cfSave` L7510、`promptEsReload` L6058、`reloadFrameworkUpdate` L6170、`applyFrameworkUpdate` L6265。
- 后端无对应 kind：`cluster/member_rpc.py` 分派表。

### 5.3 结论

「看着独立、控件全在主服」的体验正是上述残留导致。**仅在主流程页做了写代理，长尾写入口仍是本地。** 本节即用户要求「与节点作用域同类、提出却未处理」的核心。

---

## 6. 同类「提出但未处理 / 只做了一半」清单

> 供下一位开发者逐项接手。按优先级排序。

| 优先级 | 项目 | 现状 | 影响 | 建议 |
|---|---|---|---|---|
| P0 | 节点作用域统一代理 | 见 §5 | 成员面板长尾写操作误伤主服 | 见 §7 |
| P0 | 成员面板子插件热重载/依赖安装 | 写主服 | 数据错位、误操作 | 补 RPC kind：`subplugin.reload`、`subplugin.deps.install/update/requirements`，前端加分支 |
| P0 | 成员面板「聊天屏蔽」 | 读/写主服 | 屏蔽词库错位 | 补 `chat_filter.get/set` kind |
| P1 | 「查服」多服聚合 | 各服各回一条（`regex_engine` 的 `server_status` 仅查本服在线名单，无聚合） | 群内多条重复回复，非「一条汇总」 | 给规则加 `scope`（local/all/aggregate），或让 `server_status` 走 `ClusterQueryCoordinator` 聚合 |
| P1 | 群路由维度 | 按**服名**（`routing.by_server`）+ `default_groups`；**非按适配器**；会话类回复仍回原群 | 多适配器细分、或希望「某服所有消息只去某群」时受限 | 如需按适配器，扩 `routing` 结构为「适配器 → 群」；会话回复是否也重定向需产品定义 |
| P1 | 成员面板框架更新/服务器重载 | 打主服 | 误更新主服 | 明确标记 gateway-global 并在成员面板禁用 + 提示，或补代理 |
| P1 | 成员面板市场 | 导航隐藏、无守卫 | 函数可被间接调用 | 加归属守卫 |
| P2 | 成员白名单管理 | 只读 | 无法在面板管理成员白名单 | 若需要，补 `whitelist.add/remove` kind |
| P2 | 子插件 zip 全服分发 | >180KB 不分发（rpc 帧上限 256KB，base64 膨胀 4/3） | 大包需手动逐服安装 | 可分片上传或走临时 HTTP 通道 |
| P2 | 下拉框覆盖面 | 仅 3 组字段登记为下拉 | 其余枚举语义字段仍是文本框 | 按需在 `webui/sensitive.py` 的 `CONFIG_WIDGETS` 登记即可，前端零改动 |
| P2 | 服内发言转发 | `chat_sync` 已实现双向同步，但**未在真实双服环境验证** | 未知 | 需运行验证（见 §8） |
| — | 共享 `data/plugins` 目录 | 若两服共享同一目录，会互相显示「已安装」 | 部署问题，非代码 | 文档要求各服独立 data 目录 |

---

## 7. 下一位开发建议：NodeScope 设计草案

1. **资源归属表（唯一事实源）**
   - `global`（gateway 本地，永不代理）：QQ/OneBot 连接增删改、cluster token、框架更新（wheel）、服务器重载。
   - `node-local`（成员面板下代理到目标服）：`config`、`rules`、`whitelist`、`subplugins`、`pip`、`chat_filter`、`logs`。
2. **前端单一数据层 `NodeScope`**
   - 暴露 `NodeScope.read(kind, args)` / `NodeScope.write(kind, args)`。
   - 成员面板下：`node-local` 自动转 `clusterRpc`；`global` 强制本地并禁用入口；未登记写操作的默认「禁用 + 提示」，**绝不静默写主服**。
   - 各页面只依赖 `NodeScope`，移除散布的 `clusterPanelMember()` 判断。
3. **后端补齐 RPC kind**（并逐个加能力位 + 归一化 + 审计）
   - `subplugin.reload`、`subplugin.deps.*`
   - `chat_filter.get/set`
   - （可选）`whitelist.add/remove`
4. **归属守卫**
   - 每个写 handler 执行前断言「当前作用域 == 资源归属」，不一致直接 `forbidden`。
5. **测试**
   - 为每个新 kind 加成员侧回执契约；加「成员面板写操作不触达 gateway 本地」的回归测试（可对 `api()` 打桩断言）。

---

## 8. 需真实双服环境验证的项（测试无法覆盖）

- 群内发「查服 / 执行 list」时，两服的实际回应与路由行为（测试仅覆盖逻辑单测）。
- 服内聊天 → 群、群消息 → 服内，双向同步的端到端表现。
- QQ 官方域异步发现群列表后，群路由是否按预期落群。
- onebot 关闭后两服均不再重连（上限 30 次的行为确认）。

---

## 9. 代码地图（本轮涉及）

| 文件 | 职责 |
|---|---|
| `src/endstone_lumenbridge/plugin.py` | 主插件；管理员判定、集群扇出、角色切换、`reload_onebot_connection` |
| `src/endstone_lumenbridge/onebot/hub.py` | `AdapterHub` 门面；`__getattr__` 动作白名单；`start/stop` |
| `src/endstone_lumenbridge/onebot/adapter.py` / `qqofficial_adapter.py` | 发送层前缀注入；`MAX_RECONNECT_ATTEMPTS` |
| `src/endstone_lumenbridge/connections.py` | `connections.json`；集群卡片 `sync`/`routing`；`_migrate_sync_to_cluster`；`cluster_routing` |
| `src/endstone_lumenbridge/modules/chat_sync.py` | 群服互通；`_routed_groups` / `_broadcast_local` / `_route_fallback` |
| `src/endstone_lumenbridge/modules/admin_command.py` | `/执行` 路由入口（`ClusterCommandRouter`） |
| `src/endstone_lumenbridge/cluster/member_rpc.py` | 成员侧 RPC kind 分派表（§4 的 19 个） |
| `src/endstone_lumenbridge/cluster/router.py` | 命令路由与聚合回执 |
| `src/endstone_lumenbridge/cluster/query.py` | `xbox_lookup` 等聚合协调器 |
| `src/endstone_lumenbridge/webui/sensitive.py` | `CONFIG_WIDGETS` / `CONFIG_LABEL_KEYS` / 脱敏 |
| `src/endstone_lumenbridge/webui/routes/cluster_api.py` | RPC 能力位、写类归一化、审计 |
| `src/endstone_lumenbridge/webui/static/app.js` | 主前端逻辑（配置/规则/子插件/pip/连接等） |
| `src/endstone_lumenbridge/webui/static/cluster.js` | 集群状态轮询、选服、scope |
| `src/endstone_lumenbridge/webui/static/cluster_pages.js` | 成员面板远程数据层（`clusterMemberRead/Write`、`clusterSyncWrite`） |

---

## 10. 构建与打包命令

```bash
# 测试
python -m pytest tests -q

# 构建 wheel
rm -f dist/*.whl && python -m build --wheel --no-isolation

# 前端语法（Node 会把 .js 当 ESM，复制为 .cjs 再检查）
cp src/endstone_lumenbridge/webui/static/app.js /tmp/a.cjs && node --check /tmp/a.cjs
cp src/endstone_lumenbridge/webui/static/cluster_pages.js /tmp/c.cjs && node --check /tmp/c.cjs
```

---

## 11. 一句话总结

**9 项反馈已按代码层修复并通过 792 项测试；但「节点角色 + 配置/消息归属」未建模，成员面板仍是「读远程 + 主流程写远程 + 长尾写主服」的混合态。§5 的残留 Bug 与 §6 的清单是下一位的首要工作。**
