# LumenBridge WebUI v2 重构方案（分服双面板架构）

> 创建：2026-11-30。来源：用户 8 项需求（原对话交付 a1-a5/b2/b3/c3 之后的新一轮）。
> 执行前必读：`HANDOFF.md`（坑位清单）、`plans/lumenbridge-1.1.0-roadmap.md` §1.7（上一波交付）。

## 0. 需求原文（逐条，勿偏离）

1. webui 最上面的服务器切换模块窗口删除
2. 分服管理按原方案架构：进入 webui → 登录 → **服务器选择页面（独立页面，非弹窗）** → 选择一个服务器 → 进入**该服务器的单独管理面板**，不是现在的多面板融合。预想：单独两个面板（同一端口），两面板间轻融合兼容（保存配置时提示"是否应用到全局"、安装子插件前提示"是否应用至全局"等）。总览界面的服务器管理切换模块重构、美观，选择切换后跳转到服务器选择页面；服务器选择页面也要重构、美观（第二大点 = 完全重构）
3. 总览页面的集群成员板块删除
4. 连接配置里面的附属服务器卡片删除（**不是**指多服集群适配器卡片）
5. 子插件页面的集群自动分发删除
6. 包管理页面的跨服包清单删除
7. 删除的所有东西，后端接口也要删除
8. 多服集群适配器要添加开关

## 1. 目标架构

### 双面板（同端口）

```
登录 → [选服页（独立页面视图）]
         ├─ 选「主服」→ 网关面板（现有面板本地形态，本地 API 数据源）
         └─ 选「成员服」→ 成员面板（同一 UI 骨架，数据源 = 集群 RPC kinds）
```

- **数据源抽象（正式化，原优化建议 4）**：`localApi` / `memberRpcApi` 同接口。成员面板读走 rpc 只读 kinds，写走写类 kinds。
- **面板间轻融合**：写操作成功后的"应用到全局"确认弹窗（保留现有 `clusterSyncWrite`，扩展到 config 保存、rules 保存场景）。
- **member 角色自身 webui**：维持只读横幅（不变）。
- **总览**：新增"服务器管理/切换"模块卡片（美观）→ 点击跳选服页；顶部 picker 条删除。

### 成员面板数据源（全部已有 kinds，无需新增协议）

| 页面 | 读 | 写 |
|---|---|---|
| 总览 | `state` 成员快照（版本/玩家/CPU/内存） | — |
| 核心配置 | `config.get`（脱敏） | `config.set`（patch） |
| 正则 | `rules.list` | `rules.save` |
| 白名单 | `whitelist.list` | —（查询走 xbox_lookup） |
| 子插件 | `subplugin.list` | `subplugin.toggle/uninstall/config.set` |
| 包管理 | `pip.list` | `pip.install/uninstall` |
| 实时日志 | `logs.tail` 轮询 | — |

## 2. 删除清单（前端 UI + 对应后端，需求 7）

| # | 删除目标 | 前端 | 后端 |
|---|---|---|---|
| D1 | 顶部服务器切换条 | index.html `#cluster-picker-bar`；cluster.js `renderClusterPicker`/`updateClusterPicker` + scope 联动重载 | — |
| D2 | 总览集群成员卡（含断开按钮） | cluster_pages.js `renderClusterDashboardCard` | `POST /api/cluster/members/<name>/disconnect`（两处 UI 均删→死代码）；gateway `disconnect_member()` 若无他用一并删 |
| D3 | 附属服务器卡（连接配置页） | app.js 配置页成员表+token 重生成卡 | `GET /api/cluster/members`（若选服页只用 `/state` 则删）。**注意**：token 重生成 `/api/cluster/token` 保留但迁入多服集群适配器卡（网关侧生成 token 给成员粘贴，功能必须留） |
| D4 | 集群自动分发 | cluster_pages.js `renderSyncCard` + auto_sync 注册 UI | `GET/POST/DELETE /api/cluster/subplugins`（注册表三端点）；gateway auto_sync 存储 + 成员上线补装推送；member_rpc `subplugin.install_sync` kind + `_KIND_CAPS` 条目 + gateway 装载 auto_sync 字段逻辑 |
| D5 | 跨服包清单 | cluster_pages.js `renderPipListCard` | `GET /api/cluster/pip`（聚合端点）。**保留** `pip.list` kind（成员面板包页数据源） |
| D6 | 白名单聚合视图 | 白名单页多服表+服务器列+scope 拉取 | `GET /api/cluster/whitelist`（聚合端点）。保留 `whitelist.list` kind |
| D7 | 正则三模式 UI | rules 页 本服/全局/批量 模式切换器 | `GET /api/cluster/rules`、`POST /api/cluster/config/batch`（批量套用按钮后端，由保存时全局提示替代）；`rules.global.save` kind + gateway 全局规则存储 + 成员上线 `push_global_rules` 补发。**保留** `rules.list/rules.save` kinds（成员面板） |
| D8 | 日志"合并成员日志" | logs 页合并开关+跨服前缀流 | `GET /api/cluster/logs`（聚合端点）。保留 `logs.tail` kind |
| D9 | config"批量套用到成员"按钮卡 | 配置页批量按钮+进度 | 同 D7 `/api/cluster/config/batch`；替代 = 保存成功后 `clusterSyncWrite("config.set", {patch})` |

**保留**：`/api/cluster/state`（选服页成员清单+指标必需）、`POST /api/cluster/rpc`（B3 全局提示 + 成员面板写通道）、`GET /api/cluster/audit`（集群审计，B3 仍写审计）。`xbox_lookup` kind 保留。

## 3. 适配器开关（需求 8）

- cluster 连接卡片新增字段 `enabled`（bool，默认 true）。
- false = 保存后热重载停用全部集群组件（等效 standalone 行为：不出选服页、不连/不监听），配置保留可随时再开。
- 实现：`reload_cluster_connection()` 已有 stop→start 幂等底座，按 enabled 分支跳过 start；`/api/cluster/state` 增加 `cluster_enabled` 反映；`api_cluster_state` 前端据此判定是否展示选服页。
- connections.py 卡片模板 + app.js 卡片渲染加开关控件（widget 元数据机制可用 `visible_when` 均不涉及——直接卡片字段渲染）。

## 4. 涉及文件与预期改动量

- `webui/static/cluster.js`（大删减：picker/成员表/断开；保留 state 轮询供选服页与胶囊）
- `webui/static/cluster_select.js`（重构为真正页面视图 + 成员面板路由入口）
- `webui/static/cluster_pages.js`（大删减：D2/D4/D5/D6/D7/D8/D9 前端；保留 `clusterSyncWrite`）
- `webui/static/app.js`（showApp 选服门改为页面流；各页 loader 加数据源分支；总览切换模块卡；附属卡删除）
- `webui/static/index.html`（挂载点：picker 删、选服页视图化）
- `webui/static/app.css`（样式）
- `connections.py`（cluster 卡 enabled 字段 + 校验迁移）
- `webui/routes/cluster_api.py`（删端点；`_KIND_CAPS` 删 install_sync/rules.global.save）
- `cluster/gateway.py`（删 auto_sync/全局规则/聚合 rpc/断开；state 补 cluster_enabled）
- `cluster/member_rpc.py`（删 install_sync/rules.global.save 两 kind）
- `plugin.py`（删 glue：_rpc_batch_config、成员表视图调用点）
- 测试 `tests/test_cluster_webui_4b.py` 等（删对应测试组；新增：选服页路由契约、双面板数据源契约、适配器开关、删除端点回归 404）
- i18n 三语（删键 + 新键：选服页/切换模块/开关）
- docs（webui.md/cluster.md）、CHANGELOG、HANDOFF、roadmap

## 5. 实施顺序（每步三件套回绿再提交）

- **A1** 后端删减 D2-D9（member_rpc kinds 删两条 + 端点删除 + gateway 部件删）+ 测试同步删改
- **A2** 适配器 enabled 开关（connections.py + state + 卡片渲染 + 测试）
- **B1** 选服页独立视图化 + 双面板路由 + 数据源抽象骨架
- **B2** 各页接双数据源（config/rules/whitelist/subplugins/pip/logs/总览切换模块）
- **B3** 融合提示扩展（config 保存/rules 保存接 clusterSyncWrite）+ 删融合 UI 收尾
- **C** i18n 三语 + 测试补齐 + docs/CHANGELOG/HANDOFF/roadmap + 冒烟

## 6. 纪律

- 单文件 ≤500 行；i18n 三语同步；`python scripts/audit_config_i18n.py` 必须全空；测试基线当前 **770 passed + 8 subtests**（删测试属预期下降，需在 commit 说明净变化）；`python -m compileall -q src/endstone_lumenbridge`。
- 已知环境 flaky：`TestPortRetry::test_busy_port_moves_to_next`（沙箱端口紧张，隔离复跑即过）。
- 交互按独立 commit：A1 / A2 / B1+B2 / B3 / C。
