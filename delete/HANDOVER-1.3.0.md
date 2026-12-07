# HANDOVER-1.3.0 — 节点作用域建模（NodeScope）交付

> 本文档承接 `HANDOVER-1.2.0.md` §7（NodeScope 设计草案）——**该计划已全量落地**。
> 读完本文即可接管 1.3.0 的全部上下文；历史背景（v1.2 双面板 / 九项修复）见 1.2.0 版文档，不再重复。

## 1. 本轮范围与完成状态

HANDOVER-1.2.0 §7 五步草案 → 实际交付对照：

| 计划步骤 | 交付状态 |
| --- | --- |
| ① 资源归属表（global vs node-local 唯一事实源） | ✅ 前端 `cluster_pages.js` 的 `NODE_SCOPE` 表（§2.1）；后端 `_KIND_CAPS` 白名单即 node-local 后端面（global 资源绝不进表，且有防回归测试锁定） |
| ② 前端单一数据层 `NodeScope.read/write` | ✅ `nodeScopeGuard()` + `clusterRemote*` 系列函数（成员面板单一读写执行层）；`api()` 统一带 `X-Lumen-Panel` 作用域头 |
| ③ 补 RPC kinds（`subplugin.reload`、`subplugin.deps.*`、`chat_filter.*`、`whitelist.add/remove`） | ✅ 实际交付 11 个 kind（§2.2），比计划多出文件编辑三件套（1.2.0 §5.2 未列但属同类混合态）；`whitelist.unbind` 替代 `add/remove`（绑定走游戏内验证流程，面板 add 无本地 API 对应，产品上不成立） |
| ④ 归属守卫（不一致 → forbidden） | ✅ 三层防线（§3）：前端 guard / 后端 `forbid_member_panel_scope()` 403 / rpc kind 白名单 + 归一化 |
| ⑤ 回归测试（新 kind 回执契约 + 写操作不触达本地） | ✅ `tests/cluster/test_v13_node_scope.py` 25 例；测试基线 792 → **817 passed + 8 subtests**，零回归 |

1.2.0 §5.2 列出的 6 组混合态 Bug 全部修复（前端 34 处锚点断言防回潮，见 §6）。
1.2.0 §6 优先级清单更新：**P0 全清**（节点作用域统一代理 / 子插件热重载与依赖安装 / 聊天屏蔽）；P1 的守卫类（框架更新 / 市场守卫）随归属守卫一并完成。

## 2. 架构现状（v1.3 增量）

### 2.1 NodeScope 资源归属表（前端唯一事实源）

`webui/static/cluster_pages.js` 尾部：

- `NODE_SCOPE`：资源 → `{ scope: "node"|"global", read/write: rpc kind }`。
  node-local：config / rules / whitelist / subplugins / subpluginConfig / subpluginDeps / subpluginFiles / pip / chatFilter / logs / nodeInfo。
  global：connectionsWrite / marketplace / frameworkUpdate / serverReload / customPages / clusterToken。
- `nodeScopeGuard(resource, opts)`：成员面板下 global 资源 → toast 拦截；**未登记资源默认禁用**（保守策略）；`opts.silent` 用于入口已隐藏的兜底场景。
- `nodeScopeMemberPanel()`：`clusterPanelMember()` 的空安全包装。

**给下一位的规则**：新功能落成员面板时，**先查 `NODE_SCOPE` 表**——node-local 补 rpc kind 三件套（§4），global 直接不渲染入口或挂 guard。不要在 `app.js` 里新写裸 `api("POST", ...)`。

### 2.2 RPC kind 清单（19 → 30）

新增 11 个（实现全部在 `cluster/member_rpc_v13.py` 的 `MemberRpcExtension`，经 `member_rpc.handle` 组合委托分派）：

| kind | 语义 | 线程模型 | 关键防线 |
| --- | --- | --- | --- |
| `subplugin.reload` | 热重载单个（`name`）/ 全部（空 name） | 后台线程 | 名称走 loader 校验 |
| `subplugin.deps.install` | 装 manifest 声明 pip 依赖 + reload_all | 后台线程 | 无声明依赖 `no_declared_deps`；pip 参数复用 `PipManager` 校验 |
| `subplugin.deps.sources` | 依赖补全方式探测（与本地 deps-sources 同口径） | 直接回执 | 只读；成员市场未配置时 `in_market` 恒 false |
| `subplugin.deps.endstone` | Endstone 依赖落盘（url 或 data_b64+filename，sha256 可选） | 后台线程 | url/data 互斥；仅 .whl/.zip；URL 走成员自身 `install_url_allow_hosts`；落盘后**不**触发成员重载 |
| `subplugin.files` | 子插件文件清单（含 editable 标注） | 直接回执 | 目录 resolve 防符号链接绕过 |
| `subplugin.file.get` | 读文件（≤180K，编辑后缀白名单） | 直接回执 | 越界 `forbidden_path`；`data.bin` 类 `file_type_unsupported` |
| `subplugin.file.set` | 写文件（≤180K） | 后台线程 | `.json` 语法校验与本地同口径 |
| `chat_filter.get` | 词库快照 | 直接回执 | 新能力位 `CAP_CHAT_FILTER`（老成员灰态拒发） |
| `chat_filter.set` | 词库写（config/words 至少一项） | 后台线程 | 对齐本地 `update()` |
| `chat_filter.import` | 导入本机内置词库（file）或文本（text+name，≤180K） | 后台线程 | file/text 互斥；file 取 basename 防穿越 |
| `whitelist.unbind` | 成员白名单解绑（qq + domain∈{qq,official}） | 后台线程 | 同步事务默认 6s，前端 rpc timeout 放宽 30s |

网关侧：`_KIND_CAPS` 30 项（subplugin.* → CAP_SUBPLUGIN；chat_filter.* → CAP_CHAT_FILTER；whitelist.unbind → CAP_WHITELIST）；写类全部进 `_WRITE_KINDS` 审计；`_normalize_rpc_args` 逐 kind 归一化（file.set/import 内容上限 200K 网关侧预检 + 成员侧 180K 硬限双保险）。

### 2.3 灰态与兼容

- 老 member（1.2.0）未声明 `chat_filter` 能力位 → 网关拒发该 kind（回 offline_or_busy），升级成员后自愈。
- 老 gateway + 新前端：`X-Lumen-Panel` 头被忽略（不解析即不拦），行为同旧版。
- 新前端 + 旧后端脚本直调 API 不带该头 → 视为本地面板，不拦（安全边界仍是登录鉴权；断言防的是 UI 误操作打穿，不是攻击面）。

## 3. 归属守卫三层防线（1.2.0 §7.4 的落地）

1. **前端**（第一层）：`nodeScopeGuard()` 挡 UI 入口 + 未登记资源默认禁用；成员面板 loader 分支走 `clusterRemote*`。
2. **后端路由**（第二层）：`webui/routes/base.py` 新增 `panel_scope_member()` / `forbid_member_panel_scope()`；gateway 全部本地写路由（约 30 个 handler：连接增删改/重载/揭示/绑key/扫码、token、市场安装/检查/全量/依赖任务、子插件全部本地写、框架更新 staging/apply/reload、server/reload、/api/reload、config/rules/chat_filter/whitelist/pip/plugin_config 本地写）执行前断言——成员面板作用域一律 403 `webui.msg.nodescope_global_forbidden`。
3. **rpc 通道**（第三层）：`_KIND_CAPS` 白名单 = node-local 后端事实源，global 资源无 kind 可发；`_normalize_rpc_args` 防伪造载荷。

## 4. 新增 RPC kind 三件套坑位（更新）

新增 kind 仍是三件套 + 本轮新增第四件（member_rpc_v13 分派表）：

1. `cluster/member_rpc_v13.py`：`MemberRpcExtension.table()` 加 handler（≤500 行约束，满了再拆 v14 文件）；
2. `webui/routes/cluster_api.py`：`_KIND_CAPS` + 写类进 `_WRITE_KINDS` + `_normalize_rpc_args`；
3. `cluster/protocol.py`：能力位（新域才加，已有前缀复用）；
4. `tests/cluster/test_v13_node_scope.py`：回执契约 + `NEW_LOCAL_KINDS` 元组同步 + 前端锚点。

## 5. 遗留事项与优先级（v1.3 后）

- **P1（未做，需真实环境）**：
  - 查服多服聚合：规则加 `scope`（local/all/aggregate）或 `server_status` 走 `ClusterQueryCoordinator` 聚合（1.2.0 §6 P1 原样保留；涉及规则 schema 变更 + i18n + 前端规则编辑器，改动面大，建议单独立项）
  - 群路由维度扩展（`routing.by_server` 之外的维度需求尚无真实用户输入）
- **P2（未做，按需）**：
  - zip 分片中继（>180KB 子插件经面板装到成员仍受限；方案：256KB 分片 + 成员侧重组 + sha256 总校验）
  - `chat_sync` 验证、面板与成员的端到端双服实测（见 §7）
  - 配置页下拉框覆盖面按需登记（机制已就绪，纯登记工作）
- **已知权衡**（刻意为之，非遗漏）：
  - `subplugin.deps.install` 无实时进度窗（成员侧无任务系统）——回执后以 `subplugin.list` 为准，toast 已提示
  - 成员面板市场方式卡不渲染——市场任务无 rpc 通道，做了就是「看着是成员、装到主服」的反例
  - 白名单绑定（add）无面板入口——绑定本来就走游戏内命令 + 验证流程

## 6. 测试与验证

- 基线：**817 passed + 8 subtests**（`python -m pytest tests -q`，~110s）；1.2.0 的 792 全保留，新增 25 例零回归
- 前端三文件 `node --check` 通过；i18n 三语键齐（`clusterui.nodescope_*` / `member_task_note` / `webui.msg.nodescope_global_forbidden`）
- 前端契约：`test_v13_node_scope.py::TestNodeScopeFrontendContract` 锁定 18 个成员分支函数 + 16 个 global guard 函数 + `api()` 请求头 + 归属表结构——**改前端时若断言失败，说明你绕过了 NodeScope 层，请回到 §2.1 的规则**
- wheel：`endstone_lumenbridge-1.3.0-py3-none-any.whl`（~2.9MB），`member_rpc_v13.py` / 新 `cluster_pages.js` 均已入包

## 7. 需真实双服验证项（下一位的开工清单）

单测覆盖不了运行时行为，上线前请在真双服（gateway + ≥1 member）过一遍：

1. 成员面板：子插件重载 / 全部重载 / 依赖自动安装 / 依赖弹窗三方式（market 卡应不出现）/ 文件浏览编辑保存 / 词库增删改导入 / 白名单解绑——每步确认**目标成员**的 `plugins/`、`config/`、日志实际变化，gateway 本机无变化
2. 成员面板打开连接页：集群卡片远程视图正常；用 curl 带 `X-Lumen-Panel: member:x` 头打 `PUT /api/connections/<id>` 应得 403
3. 老 member（1.2.0）混合集群：成员面板词库入口的失败提示是否友好（能力位灰态）
4. `chat_sync` 跨服消息在双服下的前缀 / 路由 / 屏蔽词联动（1.2.0 遗留验证项，一并做）

## 8. 代码地图（v1.3 增量）

- `cluster/member_rpc_v13.py`（~420 行，新）：11 个 NodeScope kind handler；**注意** `MemberRpcExtension` 是组合不是继承，`member_rpc.handle` 先查本地表再查扩展表
- `cluster/member_rpc.py`：`__init__` 挂 `self._ext`；`handle` 二级分派；原 19 kind 未动
- `cluster/protocol.py`：`CAP_CHAT_FILTER` + `MEMBER_CAPABILITIES` 九项
- `webui/routes/base.py`：`panel_scope_member()` / `forbid_member_panel_scope()`（`getattr(self, "headers", None)` 防桩直调炸）
- `webui/routes/*.py`：~30 个写 handler 开头一行断言（模式：`if self.forbid_member_panel_scope(): return`）
- `webui/static/cluster_pages.js`（~720 行）：文件尾部 NodeScope 段（归属表 / guard / 11 个 clusterRemote 函数 / 白名单解绑按钮渲染）
- `webui/static/app.js`：`api()` 请求头；18 函数成员分支；16 函数 global guard；`cfPersist()` 统一词库持久化入口
- `webui/static/cluster.js`：`clusterRegenToken` guard
- `tests/cluster/test_v13_node_scope.py`（~470 行，新）：§6 全部断言

## 9. 构建与发布

```bash
cd lumenbridge-src
python -m pip install -e .          # 开发安装
python -m pytest tests -q           # 全量：817 passed + 8 subtests
python -m build --wheel              # dist/endstone_lumenbridge-1.3.0-py3-none-any.whl
```

版本三处同步已完成：`pyproject.toml` / `src/endstone_lumenbridge/__init__.py` / `CHANGELOG.md`。1.2.0 的二十二条硬约定坑位（`HANDOFF.md` §4）继续全部有效。
