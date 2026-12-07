# LumenBridge 1.1.0 集群重构 — 交接文档（第五波：体验与配置架构完善）

> ⚠️ **最新状态见 `HANDOFF_V2.md`（第六波：WebUI v2 分服双面板重构）**——本档保留第五波
> 交付时点的快照与通用坑位清单（§4 仍有效）；v2 重构的需求原文、执行清单与最新实况以
> HANDOFF_V2.md 为准。

> 交接日期：2026-11-30（第五次交接）。历史快照：Phase 2 时点见 `5bbd5e9`、Phase 3 时点见 `57f92f1`、Phase 4a+4b 后端时点见 `0630aa0`、1.1.0 全量交付时点见 `3263600` 的 HANDOFF.md。
> **当前状态：1.1.0 全量交付 + 第五波（a1 配置元数据 / a2+a4 集群卡片化 / a3 服名注入 / a5 写类 RPC kinds / b2 选服页 / b3 全局应用通道）全部完成并提交。无既定待办；可选尾巴见 §3。**
> 权威文件：架构 = `plans/lumenbridge-cluster-design.md`；执行计划与进度 = `plans/lumenbridge-1.1.0-roadmap.md`；本档为当前状态快照 + 坑位清单。

---

## 1. 项目背景（30 秒速读）

- 仓库：本目录，**已 git 化**（17 commits：`5bbd5e9` 基线 → … → `3263600` 1.1.0 交付 → `e9ee424` a1 → `4f8591e` a2+a4 → `fa54a65` a3 → `4763338` a5 → `b2+b3` 选服页与全局应用）。动工前先看 `git log` 与 roadmap §1.6。
- 架构：多服 v2 = Gateway/Member 集群。Gateway 持有全部 QQ bot 连接并对内监听 WS；Member 不配任何 QQ 凭据、只连 Gateway。**拒绝自动选主（静态角色）**。standalone 默认 = 单服行为零改动。
- 平台事实（勿质疑）：QQ 官方网关 shard 是"拆分"非"复制"，同一 AppID 多连接无法收全量事件 → 必须单连接持有者 + 内部分发。
- 协议消息类型命名已冻结（design §2.3），不得改名；新增类型允许（1.1.0 未新增——能力面全复用 rpc_request/rpc_result；写类 kinds 复用既有能力位 CAP_SUBPLUGIN / CAP_PIP，无需新增）。
- **版本号 1.1.0 已发布**；第五波改动记入 CHANGELOG `[未发布]` 段（下个版本号待定）。
- 环境：pyenv Python 3.14.8；endstone 0.11.16；内置 websockets 17.1（`vendor.import_websockets()`）；CI = `.github/workflows/ci.yml`。
- 测试基线：**770 passed + 8 subtests（~112s）**。命令见 §6。
- i18n 校验：`python scripts/audit_config_i18n.py` 三语全过（53 路径，a2 删键后 68→53 属预期）。clusterui 段 105 键三语齐备（b2/b3 +12 键）。

## 2. 当前状态（第五波交付）

| 波次 | 状态 |
|---|---|
| Phase 0 / 0.5 / 1 / 2 / 2.5 / 3 / 4a / 4b / 5（1.1.0 全量） | ✅（见 roadmap §1.2 与 git log 至 `3263600`） |
| a1 配置表单元数据驱动 | ✅ `e9ee424`：`CONFIG_WIDGETS` 下发 select/visible_when；三个硬编码下拉迁入；前端零特判 |
| a2+a4 集群配置卡片化 | ✅ `4f8591e`：cluster 段迁连接卡片（`ADAPTER_TYPES` + `"cluster"`）；`reload_cluster_connection()` 保存即幂等热重载（修复角色切换不生效 bug）；删 config.json cluster 段 / server_name / whitelist.server_names |
| a3 消息前置服务器名 | ✅ `fa54a65`：`chat.prefix_server_name` 默认开；hub 本服名（no_prefix 防双重）+ 中继来源服名 + `_broadcast_local` 前缀参数化 |
| a5 写类 RPC kinds 五件套 | ✅ `4763338`：subplugin.config.set / toggle / uninstall + pip.install / uninstall；成员侧后台线程回执；网关侧 `_normalize_rpc_args` 归一化；7 kind 全入审计 |
| b2 集群选服页 | ✅：`cluster_select.js` 登录门（gateway+在线成员 → 先选服）；主服卡/成员卡（玩家/CPU/内存）；代理模式胶囊「当前管理：X [切换]」 |
| b3 统一全局应用通道 | ✅：`clusterSyncWrite`（cluster_pages.js）挂 5 个本地写操作（子插件启停/卸载/配置保存 + pip 装卸），确认后并行 rpc + 聚合回执 toast |

第五波测试净增：753 → **770**（a5 +15、b2/b3 契约 +2）。

## 2. 当前状态（1.1.0 全量交付）

| Phase | 状态 |
|---|---|
| 0 / 0.5 / 1 / 2 / 2.5 / 3 / 4a | ✅ 全部完成（明细见 roadmap §1.2 与 git log） |
| 4b WebUI 集群管理台 | ✅ 后端（`7bc67db`）+ 前端（`bc5c06b`）+ 测试 32 项（test_cluster_webui_4b.py） |
| 5 文档与发布 | ✅（`dc12f73`）：指南/CHANGELOG/版本号/冒烟脚本/wheel 验证 |

### Phase 4b 前端交付（bc5c06b）

- **新增文件**：`webui/static/cluster.js`（状态轮询 10s / 成员只读横幅 / 服务器选择器（gateway，localStorage 记忆 scope）/ 总览成员表（gateway=全字段+断开按钮；member=member_list 缓存表）/ 接入卡（gateway：成员表+listen+token 重生成；member：连接状态）/ token 一次性弹窗（复制后不可再看）/ `clusterRpc()` 批量工具与回执聚合提示）；`cluster_pages.js`（rules 三模式：本服=现状零改动、global=GET/POST `/api/cluster/rules-global`（成员只读+保存即热推 pushed/offline 回执）、批量=勾选成员 POST rpc kind=rules.save；白名单聚合（带服名列，kind=whitelist.list 逐服+本服）；auto_sync 清单卡（add/remove/push）；配置批量套用（前端过滤禁改键与后端 `_CONFIG_BATCH_FORBIDDEN` 对齐）；pip 跨服清单（只读）；日志合并流（kind=logs.tail 5s 轮询，**末条签名增量法**——环形缓冲恒长下长度对比会漏检，见坑位 21；本服 SSE 不动）；审计表（audit 尾部 100 条））。
- **index.html**：全部挂载点（横幅/选择器/dash-cluster-section/rules 三模式 segment 与面板/auto-sync-section/pip-cluster-box/cluster-audit-box/cluster-join-card/cluster-config-batch-btn/cluster-log-merge）+ 两个 script 引用（app.js 之后）。
- **app.js 最小钩子**（其余不动）：showApp/logout 挂/停轮询；各页 loader 尾部 `loadClusterExtras(page)`；`setRulesMode` 与集群 scope 面板互斥（`syncRulesLocalPanes`）；`nav()` 离开 logs 还原集群视图（`_resetClusterLogViews`）。
- **app.css**：集群样式段（横幅/选择器/成员表/勾选网格/审计列等，响应式 640px）。
- **i18n**：`clusterui` 段 93 键三语（scripts 注入后已删一次性脚本）。
- **事件绑定安全**：一律 `data-*` + dataset 取值或事件委托，勿把变量拼进内联 onclick 字符串（坑位 19）。

### 4b 测试交付（bc5c06b 同提交）

- `tests/test_cluster_webui_4b.py` 32 项：审计器 5（写入/轮转单代/tail 跨 .old/detail 截断/损坏行跳过）、端口重试 2（占用 +1 / 全占用仅禁用不抛）、rules_global 链 5（本地先/block 短路/global 追加/损坏回退/round-trip）、member_rpc kinds 7（禁改键/成功落盘+广播/rules.global.save 落盘/logs.tail 上限/install_sync sha 校验/result_too_large 包装/未知 kind）、cluster_api HTTP 7（state standalone/state member readonly/rpc 403+offline_or_busy+kind 白名单/token 只落 sha256/kick+审计/auto-sync CRUD/rules-global 推送）、新成员就绪补发真 WS 2（global 规则 rpc/auto_sync install_sync）、前端契约 4（文件就位/挂载点/app.js 钩子/clusterui 三语键齐）。
- 修 `test_cluster_gateway.py::_connect` 既有 flaky（锁定态网关立即 close 与客户端 hello send 竞态，~5% 失败率）：send 容错、由 recv 断言回执（30/30 稳定）。
- 基线 713 → **745 passed + 8 subtests**。

### Phase 5 交付（dc12f73）

- `docs/guide/cluster.md`《多服集群》指南（角色表/双机 quickstart 三步/管理台能力表/global 规则冲突语义/auto_sync/token 安全与轮换/SPOF 故障语义/cluster.* 配置一览/FAQ），注册 VitePress sidebar（config.mts）与文档地图（docs/index.md 第 9 项）。
- README：hero 特性加「多服集群」节（能力表）；技术架构 WebUI 页面表更新；文档地图补 cluster.md；版本行 1.1.0。
- docs/index.md：tagline 加「多服集群」、features 加集群卡、guide 地图重编号、版本行 1.1.0。
- CHANGELOG 1.1.0 完整条目（新增/变更/**移除**（AstrBot 适配器 + v1 多服配置，含理由）/修复）。
- 版本号 1.0.16 → 1.1.0：`__init__.py __version__` + pyproject.toml + README 技术规格表。
- `scripts/cluster_smoke.py`：双进程全流程冒烟（主控 spawn 1 gateway + 2 member 真子进程；握手→扇出→跨服聊天→command 单播与 command_result 回执聚合→退出码判定）。**实跑 PASS（exit 0）**。
- wheel 构建验证：`python -m build --wheel` → force-include 无缺（cluster.js/cluster_pages.js/index.html/app.css/qrcode.min.js/三语 locales，共 150 文件）。

### 历史阶段摘要（0.5 / 2.5 / 3 / 4a / 4b 后端，详见 roadmap 与对应 commit）

- **Phase 0.5**：git 化 + .gitignore + GitHub Actions CI。
- **Phase 2.5**：回执/注入 3500 截断；事件 seq 环形缓冲补发（at-least-once，`cluster.replay*`）；成员降级/恢复播报；**gateway 下行为每连接有序发送队列（`_MemberConn.outbox` + drain 协程，welcome 必为首条）——改 gateway 发送路径前先读 gateway.py 顶部 docstring**。
- **Phase 3**：`qq_bind_rate_limit` 默认 3；验证收口 Gateway；`official_qq_bind_mode: avatar|manual`；留痕字段。
- **Phase 4a**：query/rpc 四向通道、ctx.cluster、message.server.chat、跨服 xbox、心跳 cpu/memory、RPC 安全基线。
- **Phase 4b 后端**：能力位 ×7、member_rpc 能力面、rules_global 兜底链、审计器、端口重试、/api/cluster/* 九端点、member_webui 治理、auto_sync 与新成员补发。

## 3. 可选尾巴（无既定待办；接手者按需取用）

1. **发布动作**（若需要正式 release）：git tag `v1.1.0` + GitHub Release 上传 `dist/endstone_lumenbridge-1.1.0-py3-none-any.whl`；CI 已绿。
2. **`/lumen cluster` 的 pending/耗时观测接 WebUI**（原 roadmap 可选项，未做）：gateway 侧 pending rpc 数与耗时已在 router 可观测，可在总览集群卡片加一列。
3. **前端手工冒烟**（双角色）：gateway 连接卡 → 成员上线自动出现选择器 → rules 三模式 → 批量套用 → 日志合并流 → 审计表；member 面板只读横幅。自动化之外建议人工过一遍。
4. 潜在后续版本方向（roadmap §二 Phase 5 之外的设想）：子插件市场集群分发联动、`cluster.*` 配置的 WebUI 集群段表单化（当前走 JSON/表单通用路径已可用）。

## 4. 坑位清单（硬约定，前人踩过）

1. **不要动事件注册顺序**：bus 按注册顺序同步回调——`onebot.pack` 上 dispatcher 先注册、`_fanout_cluster_event` 后注册；`message.group.normal` 上 admin_command 必须先于 regex（`_lumen_cluster_claim` 标记才生效）。
2. **成员不执行白名单命令**（`_on_group_message` role==member 直接 return）：防"扇出事件本地执行"+"command 通道路由"双重执行。
3. **管理员单点鉴权**：router._precheck_admin 在主服判定一次，成员 trust_admin=True 不复检。
4. **`_MemberConn` 有 `__slots__`**：加字段必须同步 slots（漏加曾致 32 个测试雪崩）。
5. **`_submit` 是协程工厂**（`loop.create_task(coro_factory())`）：传普通函数会 TypeError。
6. **`_kick_factory`/`_enqueue_and_kick` 线程安全入队**：外部线程扇出/单播一律走它们，勿直接 `await ws.send`。
7. **i18n 三处同步**：locales 三语 JSON（4 空格缩进）+ `webui/sensitive.py` CONFIG_LABEL_KEYS 映射；漏映射曾致 test_runtime_reload_and_i18n 挂并连锁污染同进程 13 项文案断言。重序列化用 `json.dump(indent=4, ensure_ascii=False)` + 结尾换行，勿手排格式。
8. **线程模型**：asyncio 线程内 handler 必须快返回（重活拆后台线程；先例 verify、member_rpc）；whitelist 命令执行经 run_on_main 异步完成。
9. **单文件 ≤500 行**（Python 源码）；真 WS 测试 fixture 模式参考 test_cluster_gateway.py（port=0 + actual_port、成员 backoff_base=0.2、`_wait` 轮询 8s）。前端 JS 不受此限（app.js 本就 7000+ 行）。
10. **无插件桩测模式**：`LumenBridgePlugin._xxx_method(plugin_ns, args)` + SimpleNamespace 带所需属性。新增兜底：**RegexEngineModule 规则链取 `_active_rules()`（getattr 兜底 rules_global）**；`_on_cluster_conn_state` 的 logger 用 `_log()` 惰性获取、读 config_manager 前判空。
11. **删配置键照抄容忍模式**：connections.py 剥废弃 sync 键 / config.py 剥 multi_server_all_reply（否则用户旧 config.json 整卡重置）。
12. `plans/lumenbridge-cluster-design.md` 是架构权威；实现补全了方案未写死的细节——冲突时以已落地实现优先。
13. **docs/CHANGELOG 历史条目保留不动**；README/docs 的 v1 多服与 AstrBot 表述已清干净（零命中）。
14. **新增 RPC kind 三件套**：member_rpc.py handle 分派表 + cluster_api.py `_KIND_CAPS`（kind→能力位）+ protocol.py MEMBER_CAPABILITIES；漏一环 = 成员不回执 / 网关拒发 / 面板灰态缺失。
15. **批量 config.set 双层防线**：网关 `_CONFIG_BATCH_FORBIDDEN`（含 connections/admin_keys/language）+ 成员 `_CONFIG_SET_FORBIDDEN`（cluster/webui/server_name）——两边都别删；token 明文只出现在生成接口的响应里，不落盘不落日志。
16. **测试环境**：全量收集报 `ModuleNotFoundError: endstone_lumenbridge` → 先 `pip install -e .`（editable 安装失效，踩过两次）；单文件单跑通过、组合跑挂 → 查语言状态串扰（坑位 7 的连锁污染）或真竞态（见坑位 17）。
17. **`payload_too_large` 双口径**：发送前预检 + 回执包装兜底（member_rpc reply）；回执超限回 `result_too_large`，网关侧应提示分批拉取。
18. **锁定态握手竞态（已修，勿回退）**：成员 IP 被锁后网关在 recv hello 前即 close(1008)，客户端 `ws.send(hello)` 可能先收到 close 帧抛 ConnectionClosed——测试客户端容错 send 异常、由 recv 断言 reject 回执（test_cluster_gateway._connect 的 try/except 就干这个）。
19. **桩里改 config 内存绕校验的连带坑**：测试桩把 `data["webui"]["port"]=0`（取随机端口）后**必须恢复合法值**——否则后续任何 `apply_patch`（如 token 端点）全量校验拒绝 0 → 500。先例：test_webui_http.py 同款处理。
20. **`send_rpc` 载荷平铺无 `args` 包装**：gateway `send_to` 发 rpc_request 时 d = `dict(payload) + rid + kind`；消费方（测试/子插件）直接读 `d["rules"]` 而非 `d["args"]["rules"]`。
21. **`LogBuffer.cache` 是 property**（返回拷贝）：桩测不可实例覆盖，直接操纵 `_cache` deque；跨服日志增量的正确做法是**末条签名对比**（长度对比在环形缓冲恒长后永远漏检）。
22. **前端内联事件勿拼变量**：`onclick="fn('${esc(name)}')"` 里的 HTML 实体解码会截断字符串；统一 `data-name` + `this.dataset.name` 或事件委托。`data-i18n` 静态文本不支持 `{param}` 占位（t() 动态调用才支持）。

## 5. 建议工作方式

- 每完成一个独立可回绿的块就 `git commit`（参考现有 10 个提交的粒度与 message 风格：改动明细 + 设计决策 + 测试证据写进 commit message）。
- 测试三件套顺序：`python -m compileall -q src/endstone_lumenbridge` → `python scripts/audit_config_i18n.py`（三语 missing/incomplete 全空）→ `python -m pytest tests/ -q`（基线 **745 passed + 8 subtests**）。
- 修改 gateway/member/protocol 后必跑 5 个 test_cluster_* 文件；动 DEFAULT_CONFIG 后必跑 audit；动 webui 后必跑 test_webui_*；动前端 static 后跑 test_cluster_webui_4b.py::TestFrontendContract（契约锚点）+ 建议手工冒烟双角色 WebUI。
- 冒烟脚本：`python scripts/cluster_smoke.py`（双进程全流程，PASS 退出码 0）。

## 6. 快速核对（接手第一天）

```bash
git log --oneline                     # 17 commits，工作树应干净
python -m compileall -q src/endstone_lumenbridge   # 通过
python scripts/audit_config_i18n.py                 # 53 路径 ×3 语 missing/incomplete 全空
python -m pytest tests/ -q                          # 770 passed + 8 subtests
python scripts/cluster_smoke.py                     # 双进程冒烟 PASS（exit 0）
head -40 HANDOFF.md                                 # 本档（第五波状态）
```

> 已知环境 flaky：`test_cluster_webui_4b.py::TestPortRetry::test_busy_port_moves_to_next` 在沙箱等端口紧张环境偶发（+1 端口恰被占），隔离复跑即过，非代码缺陷。
