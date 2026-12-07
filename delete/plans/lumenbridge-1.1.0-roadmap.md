# LumenBridge 1.1.0 路线图（2026-11-29 重制版）

> 本文是对 `plans/lumenbridge-cluster-design.md`（架构权威，仍然有效）与 `HANDOFF.md`（快照过时）的**接手后重制**。
> 以实测结果为准修正进度，给出剩余阶段的完整执行计划，并补充新功能设想。
> 阶段编号沿用原方案；新增 **Phase 2.5**（收尾加固）与 **Phase 0.5**（工程基线）。

---

## 一、进度实测（2026-11-29，以本机验证为准）

### 1.1 与 HANDOFF.md 的差异

HANDOFF 写于 Phase 2 完成 ~80% 时点，声称 P0 清单未做、测试未跑。**实测本快照中 P0 全部已完成**：

| HANDOFF 说法 | 实测结果 |
|---|---|
| §3.1 三语 locale 补键未做 | ✅ 18 个 cluster.*/admincmd.*/plugin.command.* 运行时键三语齐备 |
| §3.6 测试未跑、预计 FAIL | ✅ **642 passed + 8 subtests，92s 全绿**（基线 588 → +54） |
| §3.5 audit 会 FAIL | ✅ 三语 config_labels 60/60 全过 |
| §3.4 webui/static AstrBot 待清理 | ✅ `grep -ri astrbot src/` 零命中（含 static） |
| §3.7 docs 矛盾行待删 | ✅ docs/ 与 README 中 astrbot/multi_server_all_reply/ignore_user_ids/prefix_server_name 零命中 |

**结论：HANDOFF 的 P0 清单已被原作者完成后交接（或快照晚于文档），Phase 2 已达到验收标准。**

### 1.2 各 Phase 实际状态

| Phase | 状态 | 证据 |
|---|---|---|
| 0 基线固化 | ✅ | 方案文档入库；测试可全量复跑 |
| 0.5 工程基线 | ✅（2026-11-29） | git 仓库 4 commits（5bbd5e9 基线 → ad05c14 phase0.5 → ae003c1 phase2.5 → eada971 phase3）；.gitignore；`.github/workflows/ci.yml`（pytest+audit+compileall） |
| 1 集群核心 | ✅ | cluster/{protocol,auth,gateway,member}.py 完整；test_cluster_* 64 项 |
| 2 命令路由 + 跨服聊天 | ✅ | router.py/relay.py/chat_sync/admin_command 改造全落地；test_cluster_commands(21)+test_cluster_chat(13)+test_multi_server 重写(19)+test_event_dedup(8) 全绿 |
| 2.5 集群加固 | ✅（2026-11-29） | 回执 3500 字符截断；事件 seq 环形缓冲补发（at-least-once，`cluster.replay*` 可配）；成员降级/恢复广播（`cluster.degrade_notify`）；router recent_commands 可观测；测试 test_cluster_hardening.py 20 项 |
| 3 QQ 绑定打磨 | ✅（2026-11-29） | `qq_bind_rate_limit` 默认 3；验证收口 Gateway（verify_request/verify_result，8s 守护，同成员在途 1 个）；`official_qq_bind_mode: avatar\|manual`（manual=管理员确认关键词+300s 窗口+QQ 号定位+_lumen_admin 远程管理员）；留痕 verified_at/verify_distance/confirmed_by/confirmed_at；测试 test_qq_bind_phase3.py 18 项 |
| 4a 协议与 Context | ✅（2026-11-29，a5b458a） | query/query_result/rpc_request/rpc_result 四向通道；ctx.cluster + message.server.chat + 跨服 xbox 聚合；心跳 cpu/memory；RPC 安全基线（10s/256KB/≤4/能力位）；test_cluster_rpc 26 + test_subplugin 扩展 8 |
| 4b WebUI 集群管理台 | ✅ 后端（7bc67db）＋前端（2026-11-29，bc5c06b）＋测试（test_cluster_webui_4b.py 32 项） | 前端：cluster.js/cluster_pages.js（全局横幅+选择器+成员卡片+接入卡+rules 三模式+白名单聚合+auto_sync+pip 跨服+日志合并+审计表，i18n clusterui 段 93 键三语）；基线 713 → 745 |
| 5 文档与发布 | ✅（2026-11-29，dc12f73） | docs/guide/cluster.md 指南+VitePress sidebar/README/docs index；CHANGELOG 1.1.0（新增/变更/移除/修复）；版本 1.0.16 → 1.1.0；scripts/cluster_smoke.py 双进程冒烟实跑 PASS；wheel force-include 验证（150 文件） |

**当前测试基线：745 passed + 8 subtests（~105s）；audit_config_i18n 68 路径 ×3 语全过；compileall 干净。版本 1.1.0。**

### 1.3 进度日志（2026-11-29 第二次交接）

- Phase 0.5 / 2.5 / 3 已由上一接手者完成并分别提交（见 git log）；§二 中对应阶段的条目已全部落地。
- **架构级加固（Phase 2.5 期间引入，勿回退）**：gateway 下行改为**每连接有序发送队列**（`_MemberConn.outbox` + 单写者 drain 协程）：注册锁内先入队 welcome 再置 `ready=True` → 消除「客户端收到 welcome 但 ready 未置位」的跨线程竞态；welcome 必为首条消息；补发与实时事件 FIFO 全序。发送失败弃余量并计 `_send_failures`。
- Phase 3 关键实现要点：`submit_cluster_verify`/`_on_cluster_verify_request`/`_on_cluster_verify_result`/`_send_verify_result`（plugin.py，staticmethod 便于无插件桩测）；manual 模式挂起表 `_manual_pending`；`_EXTRA_FIELDS` 扩展（qq 在 `_load` 单独校验非法即丢字段，不走透传循环）。
- 已知边界（不阻塞）：聚合回执 3500 截断后信息仍可能被切；`/lumen cluster` 的 pending/耗时观测未接 WebUI（Phase 4b 一并做）。

### 1.5 进度日志（2026-11-29 第三次交接）

- **Phase 4a 完成**（a5b458a）：四向通道 + ctx.cluster + message.server.chat + 跨服 xbox 聚合 + 心跳 cpu/memory + RPC 安全基线；测试 34 项新增（rpc 26 + subplugin 8），基线 680 → 713。
- **Phase 4b 后端完成**（7bc67db）：能力位 ×7（config/rules/whitelist/subplugin/pip/logs + xbox_lookup）；成员 RPC 能力面（cluster/member_rpc.py，快照类 asyncio 线程快返回、写类/子进程/网络类拆后台线程，回执 256KB 兜底 result_too_large）；全局规则兜底链（**本地优先、block 短路优先、global 追加**，三处匹配循环统一 `_active_rules()` getattr 兜底）；网关审计器（audit.jsonl 纯追加 5MB 轮转 .old 单代）；WebUI 端口绑定失败 +1 重试（上限 +10，实际端口进日志，全部失败仅禁用不阻塞开服）；/api/cluster/* 九端点（state/rpc/rules-global/kick/token/audit/auto-sync；token 明文一次性返回落盘只存 sha256）；成员 WebUI 治理（`cluster.member_webui`：false=连接后关面板、真离线自动恢复；on_conn_state 无条件挂载、degrade_notify 移入回调判定）；auto_sync 清单（auto_sync_subplugins.json）与新成员就绪补发（global 规则 + install_sync）。
- i18n：三语新增 config_labels.cluster.member_webui、9 个 webui.msg.cluster_*、端口重试 2 键、member_webui_disabled/restored 2 键；sensitive.py CONFIG_LABEL_KEYS 同步（漏映射曾致 23 项连锁失败，已入 HANDOFF 坑位 7）。
- 环境坑：editable 安装失效 → 全量收集 ModuleNotFoundError，先 `pip install -e .`（已入坑位 16）。

### 1.6 进度日志（2026-11-29 第四次交接：1.1.0 全量交付）

- **Phase 4b 前端完成**（bc5c06b）：新增 `webui/static/cluster.js`（状态轮询/只读横幅/服务器选择器/总览成员表/接入卡/token 一次性弹窗/RPC 工具）与 `cluster_pages.js`（rules 三模式/白名单聚合/auto_sync/配置批量/pip 跨服/日志合并流/审计表）；index.html 增全部挂载点；app.js 仅做最小钩子（showApp/logout 轮询挂载、各页 loader 尾部 `loadClusterExtras`、setRulesMode 面板互斥、nav 离开 logs 还原集群视图）；app.css 集群样式段；i18n `clusterui` 段 93 键三语同步。
- **4b 测试完成**：`tests/test_cluster_webui_4b.py` 32 项（审计器 5/端口重试 2/rules_global 链 5/member_rpc kinds 7/cluster_api HTTP 7/新成员就绪补发真 WS 2/前端契约 4）；顺手修 `test_cluster_gateway._connect` 既有 flaky（锁定态 close 与 hello send 竞态，~5% 失败率，单跑复现 1/20）。
- **Phase 5 完成**（dc12f73）：docs/guide/cluster.md《多服集群》指南（角色模型/双机 quickstart/token 安全/SPOF/global 规则与 auto_sync/配置一览/FAQ，注册 VitePress sidebar 与文档地图）；README hero 特性 + 页面表 + 文档地图更新；docs/index.md tagline/features/地图/版本行；CHANGELOG 1.1.0 完整条目；版本号三处 1.0.16 → 1.1.0；`scripts/cluster_smoke.py` 双进程冒烟（1 gateway + 2 member 真子进程，握手→扇出→跨服聊天→command 路由与回执聚合，实跑 PASS）；wheel 构建 force-include 验证（150 文件含 cluster.js/cluster_pages.js/静态资源/三语 locales）。
- **1.1.0 至此全量交付**：基线 713 → **745 passed + 8 subtests**；audit 68 路径 ×3 语全过；compileall 干净。剩余可选项：`/lumen cluster` 的 pending/耗时观测接 WebUI（roadmap 原可选项，未做）。

### 1.7 进度日志（2026-11-30 第五波：体验与配置架构完善）

1.1.0 发布后按用户 7 项需求追加的一波（原方案 Phase A/B 映射）：

- **a1 元数据驱动表单**（`e9ee424`）：后端 `CONFIG_WIDGETS` 下发 `widget(select)` + `visible_when`；前端 `renderConfigForm` 通用化，language / forward_cancelled / official_qq_bind_mode 三组硬编码下拉全部迁入。
- **a2+a4 集群配置卡片化**（`4f8591e`）：`ADAPTER_TYPES` 增 `"cluster"`，原 config.json cluster 段 + 顶层 server_name 整体迁入连接卡片（含校验迁移）；`reload_cluster_connection()` 幂等热重载 = 保存即生效，**修复角色切换不生效 bug（根因：POST 只 patch 不热重载，旧组件仍在运行）**；删 `whitelist.server_names`；测试改桩至卡片口径。
- **a3 消息前置服务器名**（`fa54a65`）：`chat.prefix_server_name` 默认开；hub 发送注入本服名（`no_prefix` 防双重）、网关中继注入来源服名、chat_sync `_broadcast_local` 前缀参数化；查服等每条消息可辨识来源服。
- **a5 写类 RPC kinds 五件套**（`4763338`）：subplugin.config.set / toggle / uninstall + pip.install / pip.uninstall（能力位复用既有 CAP_SUBPLUGIN / CAP_PIP）；成员侧写类后台线程回执；网关侧 `_normalize_rpc_args` 归一化 + 7 kind 全入审计。
- **b2 集群选服页**：`cluster_select.js` 登录门（gateway + 在线成员 → 先选服再进面板，standalone/member/无成员零改动）；主服卡 + 成员卡（玩家/CPU/内存）；代理模式胶囊「当前管理：X [切换]」防误操作。
- **b3 统一全局应用通道**：`clusterSyncWrite` 挂 5 个本地写操作（子插件启停/卸载/配置保存 + pip 装/卸），确认后并行 rpc + 聚合回执 toast；单服零打扰。
- **测试基线 745 → 770**（a1-a3 +8、a5 +15、b2/b3 契约 +2）；audit 68 → 53 路径（a2 删键属预期）；CHANGELOG 补 `[未发布]` 段；cluster.md 全面改为卡片口径并补选服页/全局应用/服名前缀说明；HANDOFF.md 第五次交接刷新。

### 1.8 进度日志（2026-11-30 第六波：WebUI v2 分服双面板重构）

用户 8 项需求（需求原文见 `plans/lumenbridge-webui-v2-refactor.md` §0）：

- **A1 后端删减**（`bf43056`）：删除融合期聚合端点（rules-global / auto-sync / 成员表 / 断开 / 跨服清单 / 日志合并）与 kinds `rules.global.save` / `subplugin.install_sync`；gateway 部件（auto_sync 管理器 / rules_global 存储）随删；`test_deleted_cluster_endpoints_return_404` 回归锚点。
- **A2 适配器开关**（`95031e1`）：集群卡片 `enabled` 总开关，关闭等效单服（组件不启动、面板无集群 UI），保存即热重载。
- **B1 双面板数据源抽象**（WIP `8526ace`）：cluster.js / cluster_select.js / cluster_pages.js 三文件全量重写——`clusterPanelMember()` 双面板路由核心、整页选服页、成员面板读写原语（`clusterMemberRead/Write` + `stripMaskedSensitive` + 禁改键过滤 + logs.tail 末条签名增量轮询）。
- **B2+B3 全页接线**（`7827066`）：app.js 16 处 loader/写操作成员分支（config/rules 之外补 whitelist/subplugins/toggle+uninstall/pip×3/logs/dashboard/pollExternalConfig/openPluginConfig/savePluginConfig）；index.html 删 9 处死挂载点 + 建 `dash-switch-section`；app.css 集群段重写（.sw-* 切换模块 + 选服页整页化样式）；token 重生成迁至连接页集群卡片；子插件配置远端化 = **新增 RPC kind `subplugin.config.get`**（schema 快照，三件套齐）+ `subplugin.list` 回执 `has_config`，成员面板可直接编辑目标服子插件配置（file 项只读提示）；轻融合全局应用通道扩至 7 类写操作。
- **C 收尾**（同提交）：i18n 三语 clusterui 段 -65 死键 +21 新键（dashboard +8 / subplugins +2），与 JS 引用精确对齐；契约测试重写为 TestFrontendContract 六项（挂载点正反锚 / 双面板钩子 / 16 处成员分支 / clusterui 三语 / 选服页+原语+路由核心）；新增 `subplugin.config.get` 快照与 `has_config` 两项 kinds 测试；docs（cluster.md 全面改 v2 口径 + README 统计 52 文件/756+ 用例 + docs/index.md 地图）、CHANGELOG `[未发布]` 补 v2 条目与移除清单、HANDOFF.md 头部指向 HANDOFF_V2.md、HANDOFF_V2.md 刷新为完成态。
- **顺手修复**：`test_submit_cluster_query_timeout` 固有竞态 flaky（真 WS 下网关对 member_table 快速回复与 0.5s Timer 赛跑，`stop()` 不能保证回复不达；改静默成员桩直测 Timer 分支 + pending 清理幂等断言）。
- **测试基线 764 → 767 passed + 8 subtests**；audit 三语全空；compileall 干净；cluster_smoke 双进程冒烟 PASS。

### 1.4 原遗留缺口处置（进入 Phase 3 前的旧清单）

1. Phase 2 验收收尾 → 已闭合（git 基线提交 + 642 绿记录）。
2. HANDOFF.md 过时 → 已全文重写为当前状态（2026-11-29）。
3. 仓库非 git → 已建 git 仓库与基线。
4. 旧边界（截断/至多一次/回执线程）→ 已在 Phase 2.5 全部处置（截断落地、seq 补发、可观测）。

---

## 二、执行计划

### Phase 0.5 · 工程基线（0.5 天，立即做）

1. `git init && git add -A && git commit -m "baseline: phase2 complete, 642 tests green"` 建立基线。
2. `.gitignore`：`__pycache__/`、`*.pyc`、`dist/`、`build/`、`*.egg-info/`、`.venv/`。
3. GitHub Actions CI（`.github/workflows/ci.yml`）：矩阵 Python 3.11 / 3.14，步骤 = `pip install -e .` → `python -m compileall -q src` → `python scripts/audit_config_i18n.py` → `python -m pytest tests/ -q`。
4. `pip install ruff` 追加 lint job（现有代码风格统一，不强制清零存量告警）。
5. HANDOFF.md 顶部加注：「Phase 2 已实测闭合，最新计划见 plans/lumenbridge-1.1.0-roadmap.md」。

**验收**：CI 全绿；git log 有基线提交。

### Phase 2.5 · 集群加固（1~2 天，新增，建议执行）

Phase 2 功能已达标，此阶段修边界、堵风险，为 Phase 4 的 RPC 通道打底：

1. **回执/消息长度防护**：`router._finalize` 与 chat_sync 跨服注入处增加长度截断（约 3500 字符，超出加 `…`），对齐 QQ 群消息上限。
2. **事件投递升级为 at-least-once（可选开关）**：
   - 协议信封追加可选 `seq`（gateway 每成员单调递增）；
   - gateway 为每成员维护有界环形缓冲（默认 512 条 / TTL 60s，`cluster.replay_buffer_size` 可配）；
   - 成员 `hello` 带 `last_seq`，网关对比补发窗口内缺失消息；
   - 默认开启；`cluster.replay: false` 退回至多一次语义。
3. **命令路由可观测性**：`/lumen cluster status` 增加 pending 回执数（router.pending_count 已有）与最近 10 条命令耗时；网关侧对 send_to 失败计数。
4. **成员降级提示**：成员与网关断连且重连超 `member_timeout` 后，游戏内广播一次"与主服连接断开，绑定/群服互通暂不可用"（i18n `cluster.member_degraded`；重连成功播恢复提示）。配置 `cluster.degrade_notify: true` 默认开。
5. **测试**：test_cluster_gateway 补 seq 补发 ≥4 项；test_cluster_member 补降级提示 ≥2 项；router 截断 ≥2 项。

**验收**：全量回归 642+ 基线全绿；新增 ≥8 项。

### Phase 3 · QQ 绑定打磨（按原方案 §三，5 项 + 3 项补充）

1. `qq_bind_rate_limit` 默认 0 → **3**（config.py + 三语 config_labels + 测试；存量配置不变，仅默认值变更需在 CHANGELOG 变更节标注）。
2. **验证收口 Gateway**：
   - gateway `_member_loop` 增加 `MSG_VERIFY_REQUEST` 入站分支 → 调用本服 QQBindVerifier（下载/pHash/缓存/限速只在网关生效）→ `verify_result` 回执（带 rid）；
   - 成员侧 whitelist 绑定流程：官方域验证改为 `member.submit(verify_request, rid)` + 等待 `on_verify_result` 回调（8s 超时，沿用 COMMAND_RECEIPT_TIMEOUT 口径）；
   - standalone 完全不动（验证器留本地）。
3. `official_qq_bind_mode: "avatar"（默认）| "manual"`：manual 不验头像，@机器人 + 管理员确认关键词后生效（仅 `official_qq_bind_require_admin: false` 时开放自助）；文档明示官方 openid 域拿不到 QQ 昵称、昵称比对不可行。
4. `tests/test_qq_bind_verify.py` 补 3 组真实头像对边界断言 ≥8 项；集群 verify_request/verify_result 真 WS 链路测试 ≥5 项。
5. `whitelist_official` 条目补 `verified_at` 时间戳与 `verify_distance`（_EXTRA_FIELDS 白名单透传 + add_binding 清洗允许）。
6. **补充 A（本计划新增）**：manual 模式审计留痕——确认生效时记录确认管理员 openid 与时间（`confirmed_by`/`confirmed_at`），复用 §5 字段透传机制。
7. **补充 B（本计划新增）**：`official_qq_bind_manual_window`（默认 300s）——自助绑定申请 5 分钟内未被管理员确认则过期，防止群内"确认"关键词旧消息误触发。
8. **补充 C（本计划新增）**：验证请求网关侧并发上限（同一成员同时 1 个在途 verify_request，其余直接回"忙"），防成员侧重试风暴。

**验收**：588+54 基线全绿 + 新增 ≥13 项；standalone 绑定行为零变化。

### Phase 4 · 子插件 API + WebUI 统一集群管理台（最大阶段，按 §四 + §8 展开）

> **状态（2026-11-29 第三次交接）**：4a 第 1-6 条 ✅；4b 第 7-15 条**后端全部就绪**（能力面 API / 审计 / 端口重试 / 接入卡数据源 / member_webui / audit 端点），**前端 UI（第 7-13 条界面部分）与第 15 条测试未动——接手起点**，执行清单见 HANDOFF.md §3。

**4a. 协议与 Context（先做，纯后端）✅**
1. gateway 入站补 `MSG_QUERY` / `MSG_RPC_RESULT` 分发（member 侧回调已预留）；新增 `query` / `query_result` / `rpc_request` 三条通道完整链路。
2. `ctx.cluster`：成员表 / 在线状态 / 跨服查询（成员视角经 query 通道，网关视角直读）。
3. 事件 `message.server.chat`（带 `from_server`），跨服聊天对子插件可见。
4. `get_xbox_by_qq_number` 集群模式升级为跨服聚合（query/query_result，超时回 None 兜底）。
5. `_cluster_stats` 心跳载荷补 cpu/memory（成员 asyncio 线程内只读快照；复用 webui/metrics.py 现成采样）。
6. RPC 通道安全基线：rid 超时 10s；载荷大小上限（如 256KB）；每成员在途 rpc ≤4；能力位协商（hello 已预留），成员不支持的能力面板显示灰态。

**4b. WebUI 集群管理台（前端为主）⬅ 接手起点（后端 API 已就绪）**
7. 总览集群卡片（角色、成员在线表：服名/版本/在线数/CPU/内存/心跳延迟）。
8. 每页顶部服务器选择器（全部/单服，localStorage 记忆选择），数据源监听 member_online/member_list 实时更新。
9. RPC 能力面逐页接入：正则（三模式：单服 / scope=global 存主服 rules_global.json 保存热推 + 新成员补发 / 多服勾选批量）、子插件（auto_sync 推送安装 + 新成员补装）、白名单聚合表（带服名列）、核心配置批量套用（仅无关键，逐服回执）、pip 批量、日志合并流（`[服名]` 前缀，复用 logbuffer 环形缓冲 + 客户端丢帧）。
10. **全局规则冲突语义（本计划冻结）**：成员本地规则先执行、block 短路优先；global 规则作为兜底追加执行，面板上 global 规则带「全局」徽标且不可在成员视图编辑。理由：保留单服个性化，全局规则只做"公共底座"。
11. 集群接入适配器卡片（§8.4）：主服「附属服务器」卡（角色开关/监听地址/token 生成-复制-重生成/成员表/断开按钮）；成员「连接主服」卡（地址/token/服名/状态机/保存即热重载）。单一数据源写 config.json cluster 段；token 只落 sha256、明文一次性展示、WebUI 脱敏（sensitive.py 已含 token 规则）、不落日志。
12. 成员 WebUI：连接成功后转只读横幅（`cluster.member_webui: false` 可彻底关闭）；引导期可用。
13. WebUI 端口绑定失败自动 +1 重试（上限 +10），实际端口进日志与 `/lumen status`；全部失败仅禁用 WebUI 不阻塞开服。
14. **操作审计（本计划新增）**：网关侧 `audit.jsonl`（谁在何时对哪个成员做了 config/rules/subplugin/pip/白名单变更，rid 关联），WebUI 系统页可查看；纯追加写，单文件轮转 5MB。
15. 测试：test_cluster_rpc.py ≥15（真 WS）、test_subplugin.py 扩展 ≥6（ctx.cluster/事件/跨服查询）、test_webui_* 回归。

**验收**：双角色 WebUI 手工冒烟（连接卡片 → 成员上线自动出现选择器 → 批量规则 → 日志合并流）；全量测试全绿 + 新增 ≥21 项。

### Phase 5 · 文档与发布（1~2 天）

1. docs/ 新增《多服集群》指南：架构图、双机部署 quickstart（gateway 侧配置 + member 侧卡片加入）、故障语义（SPOF 明示）、token 安全与轮换、global 规则与 auto_sync 说明。
2. README：技术架构表补集群一节（Gateway/Member 角色模型 + 拓扑示意）；docs/index.md hero tagline 补「多服集群」。
3. CHANGELOG 按 1.0.16 现有格式完整记录 1.1.0（新增/变更/移除/修复四节；「移除」节写明 AstrBot 适配器与 v1 多服删除）。
4. 版本号 1.0.16 → **1.1.0**（`__init__.py` `__version__` + pyproject.toml）。
5. `scripts/cluster_smoke.py`：双进程 1 gateway + 2 member 全流程冒烟（起服 → 握手 → 扇出 → 绑定路由 → 跨服聊天 → 回执聚合 → 退出码判定），CI 可选 job 跑。
6. 三语 i18n 全量 audit 过；发布 wheel 构建一遍确认 force-include 生效。

**验收**：全套测试 ≥570（当前 642+）全绿；standalone 零迁移零行为变化；CHANGELOG/版本号/文档齐。

---

## 三、功能设想池（1.1.0 不做，1.1.x/1.2.0 候选）

> 按价值/成本排序，均为本计划新增设想；进 1.1.0 前需先过 Phase 5 发布。

1. **按群路由（多群拓扑）**：当前一条群消息扇出全部成员；升级为 `gateway.group_routes`（群号 → 服名列表），实现「A 群 ↔ 生存服、B 群 ↔ 全部」。绑定/聊天按路由收敛，是集群实用化后呼声最高的能力。
2. **离线命令队列**：`/绑定 all` 命中离线成员时可选排队（`cluster.command_queue_ttl`，默认 0 关闭），成员上线补执行并回执「已补执行」；与现有"不补发"语义并存，默认关闭保守。
3. **跨服传送快指令**：群内 `/传送 <玩家> <服名>`（网关组装 member 侧 `/execute transfer` 端到端），配合 Endstone Player.transfer 原生 API，玩家在群内即可跨服。
4. **白名单全局唯一性校验**：网关维护聚合绑定表，`绑定` 时检测目标玩家名/QQ 号是否已在其他服绑定，提示冲突并可选一键迁移。
5. **Prometheus 指标端点**：网关 WebUI 暴露 `/metrics`（各服 mspt/tps/在线数/集群心跳延迟），接入 Grafana；复用 webui/metrics.py。
6. **子插件市场集群分发**：marketplace 安装于网关后提示「应用到全局」（v2 删除了 auto_sync 自动通道，改为走 `clusterSyncWrite("subplugin.uninstall"/"subplugin.toggle", ...)` 同款轻融合确认流），成本低收益高。
7. **事件 Webhook**：网关把关键事件（进退服/绑定/集群上下线）POST 到外部 URL，供第三方面板/告警消费。
8. **消息图片下行**：跨服聊天支持图片段（游戏内以文字 URL 形式降级显示，群内图片直传）；需先验证 OneBot 图片段与官方域图片上传限制。
9. **网关健康自检**：`/lumen cluster doctor`——token 强度、监听地址暴露面、成员超时参数合理性、协议版本一致性逐项体检。
10. **WebUI 移动端审计**：集群卡片与服务器选择器在窄屏下的布局适配（现有 WebUI 已有移动端基础）。

---

## 四、里程碑总览

| 里程碑 | 内容 | 新增测试目标 | 完成标志 |
|---|---|---|---|
| M0（0.5 天） | Phase 0.5 工程基线 | — | ✅ 完成（2026-11-29）：CI 绿 + git 基线 |
| M1（1~2 天） | Phase 2.5 加固 | ≥8 | ✅ 完成（2026-11-29）：20 项落地，680+8 全绿 |
| M2（2~3 天） | Phase 3 绑定打磨 | ≥13 | ✅ 完成（2026-11-29）：18 项落地，rate_limit=3、验证收口网关、manual 模式 |
| M3（4~6 天） | Phase 4 集群管理台 | ≥21（4a 已交付 34 项；4b 前端+测试待补） | 4a ✅ + 4b 后端 ✅（7bc67db）；⬅ **下一接手者从 4b 前端开始** |
| M4（1~2 天） | Phase 5 发布 | — | v1.1.0 发布、文档/CHANGELOG/冒烟齐 |

顺序执行、每阶段全量回归后才进下一阶段；架构决策（静态角色、拒绝选主、协议命名冻结、线程模型约定、单文件 ≤500 行、standalone 零改动）全部沿用原方案，不得偏离。
