# LumenBridge WebUI v2 分服双面板重构 — 交接文档（第六波，已完成）

> 交接日期：2026-11-30（第七次交接）。**v2 重构（用户 8 项需求）已全部完成**，本档为完成态快照；
> 历史背景与通用坑位清单见 `HANDOFF.md`（第五波及以前，仍有效），实施方案见
> `plans/lumenbridge-webui-v2-refactor.md`（§0 需求原文 / §2 删除清单 D1-D9 / §5 实施顺序）。

## 1. 需求原文（8 项，验收标准）

1. WebUI 最上面的服务器切换模块窗口（顶部 picker 条）删除
2. 分服管理重构为：登录 → **独立选服页（整页，非弹窗）** → 选主服/成员服 → 进入**该服单独面板**
   （同一端口两个面板形态；轻融合 = 保存配置/装子插件时提示"应用到全局"）；
   总览的服务器管理切换模块重构、美观，点击跳选服页；选服页也要重构、美观（= 完全重构）
3. 总览页集群成员板块删除
4. 连接配置里的"附属服务器"卡片删除（**保留**多服集群适配器卡）
5. 子插件页集群自动分发删除
6. 包管理页跨服包清单删除
7. 所有删除项的后端接口也删
8. 多服集群适配器加开关

8 项全部交付；验收实况见 §2。

## 2. 交付清单与测试实况

| 步骤 | 状态 | 提交 |
|---|---|---|
| A1 后端删减 D2-D9（端点 + 两 kind + gateway 部件 + 测试同步） | ✅ | `bf43056` |
| A2 适配器 enabled 开关 | ✅ | `95031e1` |
| B1 选服页独立化 + 双面板数据源抽象（3 个集群 JS 全量重写） | ✅ | WIP `8526ace` |
| B2 app.js 各页接双数据源（16 处 loader/写操作成员分支 + index.html/css 清理） | ✅ | `7827066` |
| B3 融合提示扩展（7 类写操作挂全局应用通道）+ 子插件配置远端化 | ✅ | `7827066` |
| C i18n 三语（-65 死键 +21 新键）+ 契约测试重写 + docs/CHANGELOG/HANDOFF/roadmap | ✅ | `7827066` + 本提交 |

**当前测试实况（2026-11-30 实测）**：全量 **767 passed + 8 subtests**（121s），
`test_cluster_webui_4b.py` 46/46；audit 三语全空；compileall 干净；
`cluster_smoke.py` 双进程冒烟 PASS。基线演进：第五波 745 → A2 时点 764 → v2 交付 767。

## 3. v2 最终架构（接手者 30 秒建立心智模型）

- **双面板路由核心**：`cluster.js::clusterPanelMember()`——gateway 且 CLUSTER_SCOPE 指向
  在线成员时返回成员名，app.js 各 loader/写操作据此分流（本地 API vs `clusterRemote*`
  读写原语）；`setClusterScope()` 切换后 `reloadCurrentPageData()` 同页重载 +
  `applyPanelNavGating()` 隐藏插件市场导航（防误装本服）。
- **选服页**（`cluster_select.js`）：`clusterSelectGate` 登录门 → `showClusterSelectPage`
  整页替换 → 主服卡/成员卡（`current` 高亮）→ `enterPanelFromSelect` 进面板；
  顶部胶囊「当前管理：X [切换]」常驻；目标掉线自动回落主服面板。
- **成员面板读写原语**（`cluster_pages.js`）：`clusterMemberRead/Write`、
  `stripMaskedSensitive`（掩码星串剔除）、`clusterRemoteConfigPatch`（禁改键过滤）、
  各页远端函数；日志走 `startMemberLogPolling`（logs.tail 末条签名增量，5s 轮询）。
- **轻融合全局应用**：`clusterSyncWrite(kind, args, label, {exclude})`——主服面板 7 类
  写操作（config.set / rules.save / subplugin.toggle / .uninstall / .config.set /
  pip.install / pip.uninstall）成功后弹「应用到全局」，并行下发聚合回执；
  成员面板写完目标成员后同样询问（exclude 已写服）。
- **子插件配置远端化**（B3 扩展）：RPC kind `subplugin.config.get`（schema 深拷贝快照，
  能力位复用 CAP_SUBPLUGIN）+ `subplugin.list` 回执 `has_config` 字段——成员面板可
  打开/编辑目标服子插件配置表单；file 类型项渲染为只读提示（upload_url 指向成员
  本机，网关无法代传）。
- **删除面**（需求 1/3/4/5/6/7）：picker 条、总览成员表、附属卡、配置批量按钮、
  正则三模式（本服/全局/批量）、auto_sync、跨服包清单、日志合并流；对应后端端点
  `/api/cluster/rules-global|auto-sync` 与 kinds `rules.global.save`/`subplugin.install_sync`
  已删（回归锚点：`test_deleted_cluster_endpoints_return_404`）。
- **token 重生成**迁至连接页多服集群卡片（gateway 角色 + enabled 时显示）。

## 4. 手工冒烟结论（双角色）

- standalone：零集群 UI（无选服页/胶囊/切换卡），行为与 1.1.0 一致；
- gateway：登录 → 选服页（整页、指标实时）→ 主服/成员面板来回切（同页数据源切换，
  胶囊常驻）；成员面板各页读写直管目标服；掉线自动回落；适配器开关关闭 → 选服页与
  集群 UI 消失（等效单服）。

## 5. 验证命令（三件套 + 冒烟）

```bash
python -m compileall -q src/endstone_lumenbridge
python scripts/audit_config_i18n.py        # config.* 路径三语全空（clusterui 靠契约测试）
python -m pytest tests/ -q                 # 767 passed + 8 subtests
python scripts/cluster_smoke.py            # 双进程冒烟（1 网关 + 2 成员全流程）
```

已知环境 flaky：`TestPortRetry::test_busy_port_moves_to_next`（端口紧张，隔离复跑即过）。
全量收集报 ModuleNotFoundError 时先 `pip install -e .`。

## 6. 关键坑位提醒（细节以 HANDOFF.md §4 为准）

- 前端事件一律 `data-*` + 委托，勿把变量拼内联 onclick；
- i18n 三处同步（三语 JSON 4 空格缩进 + `webui/sensitive.py` 若动 config 键）；
- 写类 kind 三件套（member_rpc 分派 / `_KIND_CAPS` / protocol 能力位）——v2 新增了
  `subplugin.config.get`（能力位复用 CAP_SUBPLUGIN），A1 删的 `rules.global.save` 与
  `subplugin.install_sync` **勿复活**；
- `broadcast_rpc` 保留（query.py 跨服 xbox 在用）；`gateway.kick()` 保留为传输原语
  （重连测试在用）——只是 HTTP 端点删了；
- 成员面板写操作一律走 `/api/cluster/rpc` 白名单 kind，禁改键双层防线
  （后端 `_CONFIG_BATCH_FORBIDDEN` + 前端 `CLUSTER_CONFIG_REMOTE_FORBIDDEN`）勿删任一层；
- 脱敏：`config.get` 回执是掩码快照，回写前必须过 `stripMaskedSensitive`；
- 日志增量用**末条签名**（环形缓冲恒长，长度对比漏检）；
- 契约测试 `TestFrontendContract` 六项（文件存在/挂载点正反锚/双面板钩子/16 处成员
  分支/clusterui 三语/选服页+原语+路由核心）是 v2 前端架构的护栏，改前端先过一遍。
