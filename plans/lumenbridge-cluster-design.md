# LumenBridge 1.0.16 重构方案（多服 v2 · 集群架构）

> 生成日期：2026-11-28。基于 1.0.16 分支（`refs/heads/1.0.16`，未发布）代码审查 + 平台调研。
> 结论先行：**改名与 QQ 绑定功能保留并打磨；多服 v1（N 实例共群）推翻，重做为 Gateway/Member 集群架构**。

---

## 一、1.0.16 现状盘点

### 1.1 保留项（质量合格，仅需打磨）

| 功能 | 现状 | 评估 |
|---|---|---|
| 「绑定白名单」→「绑定」改名 | 默认关键词改为`绑定`/`解绑`，旧词「绑定白名单」长词优先兼容；三语 i18n + WebUI 预设同步；45 行兼容测试 | ✅ 完成度高，无需重构 |
| QQ 号绑定（官方域） | `official_qq_bind_enable` 开关；双参数格式；管理员代绑 / 成员自助（头像 pHash 防冒）；默认企鹅头像 sha256 识别；Pillow 软依赖；线程模型清晰；43 个新测试 | ✅ 核心可用，5 项打磨点见第五节 |
| `_load` 白名单字段透传修复 | 白名单式透传 `qq/openid/verified/bound_at`，旧数据零改动 | ✅ 保留 |
| 管理员代解绑 / 被动额度对齐 / 单聊借道群凭据 / @全体 / OneBot 元动作 / 子插件查询 API | 均已实现并有测试 | ✅ 保留 |

### 1.2 重做项：多服 v1 的结构性缺陷

当前实现（`server_name` + `server_names` 静态列表 + 服名选择器 + `multi_server_all_reply` + `ignore_user_ids`）本质是 **"N 个独立实例各自连接、靠约定协调"**，有六处不可修补的硬伤：

1. **与"同一个机器人"的诉求直接冲突（致命）**。官方域每实例独立 AppID = 群里出现 N 个机器人；1.0.16 的"独立 AppID"不是设计选择，是被官方网关机制逼出来的——官方网关 WebSocket 的 **shard 分片语义是"拆分"而非"复制"**：`shard:[0,4]` 表示事件被分到 4 个连接各收 1/4，官方文档明确"跨多个网关连接拆分事件，分片完全由用户控制"。即**同一 AppID 无法让多个连接都收全量事件**，多实例共享同一官方机器人走"各连一条"这条路在平台层面就不存在。
2. **回执协调脆弱**：`multi_server_all_reply=false` 时仅 `server_names[0]` 回复——静态列表第一位实例离线则全群沉默，无故障转移；`=true` 时每实例各回一条，刷屏。
3. **配额 N 倍超额**：被动回复额度（群 60 分钟 50 次）按 bot 全局计于腾讯侧，但每实例本地各自计数 → N 实例可发出 N×50 次，随时触发平台限流。
4. **`ignore_user_ids` 手工维护**：过滤"同群其他桥接 bot"靠人工填 QQ 号，增删实例都要人肉同步，漏配即复读机。
5. **无跨服聊天**：A 服玩家发言只进群；B 服游戏内看不到（bot 自身发言不会以事件形式回显）。所谓"互通同一个群"只完成了"群→各服"，没完成"服↔服"。
6. **无全局视图**：绑定数据每实例一份 `whitelist.json`，无法跨服查询；`绑定 all` 靠每实例各自执行，任何一台离线就漏绑，且无感知。

### 1.3 业界先例（调研结论）

- **QQ 官方网关**：分片 LoadBalance 官方文档（bot.q.qq.com）——多连接=分片收事件，不是广播。
- **ChatBridge（TISUnion，高校联盟在用）**：中心 hub 进程 + 各服端客户端连接，跨服聊天经 hub 中转——与本文推荐的集群架构同构。
- **matterbridge**：多平台聊天桥的事实标准，同样"单枢纽持有全部平台账号连接，多 gateway 中转"。
- **AQQBot / MiraiMC / XavierChatSync**：均为单服单 bot，无多服方案，可参考其绑定交互。

**共识：多服共群、共用一个 bot 的成熟解法就是"单连接持有者 + 内部总线的集群架构"。**

---

## 二、多服 v2 架构：Gateway / Member 集群

### 2.1 角色模型

```
                 QQ官方(唯一AppID)   NapCat(OneBot)
                       └──────────┬──────────┘
                              ┌────┴────┐
                              │ Gateway │  ← 唯一持有全部 bot 连接的实例
                              │ (实例A) │     对内开内部 WS 服务
                              └─┬───┬──┬┘
              内部WS+token ┌───┘   │  └──────┐
                    ┌─────┴─┐ ┌───┴──┐ ┌─────┴─┐
                    │生存服 │ │创造服│ │MOD服  │   ← Member：不配任何QQ凭据
                    │(实例B)│ │(实例C)│ │(实例D)│      只连 Gateway，跑本地
                    └───────┘ └──────┘ └───────┘      功能(白名单/聊天/子插件)
```

- `cluster.role = "standalone"`（**默认**）：行为与 1.0.15 单服完全一致，零迁移成本。
- `cluster.role = "gateway"`：本实例持有全部 bot 连接 + 对内监听 `cluster.listen`（默认 `127.0.0.1:8790`）。
- `cluster.role = "member"`：不配置任何 QQ/OneBot/AstrBot 连接，仅连 `cluster.gateway_url`。
- Gateway 本身也是一个完整的 LumenBridge 实例（自带 `server_name`，也执行本服功能），不是独立进程。

### 2.2 配置 schema（冻结，实现不得改名）

```jsonc
// config.json
{
  "server_name": "生存服",              // 集群内唯一，空 = 单服模式
  "cluster": {
    "role": "standalone",               // standalone | gateway | member
    "listen": "127.0.0.1:8790",         // gateway：内部总线监听地址
    "gateway_url": "ws://127.0.0.1:8790", // member：网关地址
    "token": "",                        // ≥32位随机串；member 与 gateway 必须一致
    "heartbeat_interval": 5,            // 秒
    "cross_server_chat": true,          // 跨服聊天（服↔服）
    "member_timeout": 30                // 秒：超过未见心跳视为离线
  }
}
```

`whitelist.server_names` 保留为**显示名映射表**（用于选择器补全），但成员真值以 Gateway 在线成员表为准。

### 2.3 内部总线协议（JSON over WS，复用内置 websockets 库）

消息带 `v`（协议版本 1）、`t`（类型）、`d`（载荷）、`mid`（消息幂等 id = 事件 `message_id`）。

**Member → Gateway：**

| t | 说明 |
|---|---|
| `hello` | 握手：token、server_name、插件版本、能力位 |
| `heartbeat` | 心跳 + 在线玩家数（presence 顺带上报） |
| `outbound` | 成员请求外发消息（游戏聊天/进退服通知/命令回执），载荷含目标 adapter_id、群、消息段、来源 server_name、mid |
| `verify_request` | QQ 绑定头像验证请求（见第五节，验证集中在 Gateway 执行） |
| `query` | 跨服查询（按玩家名/QQ号查绑定、查在线状态） |

**Gateway → Member：**

| t | 说明 |
|---|---|
| `welcome` | 握手回：成员表（server_name → 状态/版本/在线数）、本 mid 起始序 |
| `event` | 扇出的群/单聊事件（OneBot v11 语义包，附 `domain`、`message_id`） |
| `server_chat` | 跨服聊天：`{from: "创造服", sender: "Steve", text}` |
| `verify_result` | 头像验证结果回执 |
| `query_result` | 跨服查询回执 |
| `member_list` | 成员上下线通知 |

**幂等与顺序**：所有外发以 `mid` 判重（Gateway 维护 LRU 去重表），同一事件扇出到所有 Member 至少一次，Member 端命令处理需自带幂等（同 mid 二次到达不重复执行）。

### 2.4 四条核心消息流

1. **群消息 → 各服**：Gateway 收到事件 → 扇出 `event` 给全部在线 Member（含自己）→ 各 Member 本地走原有模块（聊天同步/正则/白名单命令）。
2. **游戏聊天 → 群 + 跨服**：Member 的 `ChatSyncModule` 出站不再直连协议端，改发 `outbound` → Gateway 判重（同 mid 一次）→ ① 发到群 ② 若 `cross_server_chat`，扇出 `server_chat` 给其余 Member 注入本服游戏内聊天，格式 `[创造服] Steve: hello`。
3. **白名单命令路由**：`绑定 [服名|all] Steve` → Gateway 解析选择器 → 路由给目标 Member（`all` = 全部在线成员，跳过离线并在回执中注明）→ Member 执行 `allowlist add` + 落盘 → `outbound` 回执 → Gateway 聚合回执为**单条消息**：`[生存服] Steve 已绑定 / [创造服] Steve 已绑定 / [MOD服] 离线，未执行`。`解绑` 同理。无选择器 = 默认 `all`（语义与 1.0.16 的"每实例各自执行"对齐，但补齐了离线感知）。
4. **被动回复额度**：仅在 Gateway 计数（`passive_group_max_seq` 等全部收口），主动补发栈也只跑在 Gateway。

### 2.5 故障语义

- Member 离线：Gateway 心跳超时 → 标记离线 → `绑定 all` 只发在线成员、回执注明离线名单 → 上线后不自动补执行（管理员可重发）。
- Gateway 离线：全部桥接中断（SPOF，文档明示）。缓解：Gateway 角色可运行于最稳的实例/同机；角色由配置静态指定，**不做自动选主**（Raft 类方案对本场景过度设计，明确拒绝）。提供 `/lumen cluster status` 查看拓扑。
- 网络分区/重复连接：token 鉴权 + 同 `server_name` 重复连接踢旧留新。

### 2.6 安全

- 内部总线仅监听 `127.0.0.1` 或内网地址，强制 token（≥32 位，WebUI 可生成）；拒绝公网监听时弱 token。
- 协议版本不匹配直接拒绝握手（防止老版本 member 误解语义）。
- `webui.sensitive.py` 脱敏表增加 `cluster.token`。

### 2.7 兼容与迁移

- `standalone`（默认）路径**零行为变更**：`server_name` 为空即走旧代码路径，现有单服用户无感。
- 1.0.16 分支未发布 → 多服 v1 代码（`multi_server_all_reply`、`ignore_user_ids`、静态 `server_names` 路由）**直接删除**，不背兼容包袱；`prefix_server_name` 语义并入 `cross_server_chat`。
- 版本号建议 **1.1.0**（架构级变更）。

---

## 三、QQ 绑定功能打磨（在 1.0.16 基础上，5 项）

1. **限速默认值**：`qq_bind_rate_limit` 默认 0（不限）→ 改为 **3 次/10 分钟**（防刷头像下载与 pHash 计算）。
2. **验证收口到 Gateway**：standalone 模式验证器留在本地（现行为）；集群模式 Member 发 `verify_request`，Gateway 统一执行验证（下载/pHash/缓存/限速只在 Gateway 一处生效），结果随 `verify_result` 回执。避免 N 份缓存与 N 倍下载。
3. **昵称比对缺失的说明与补偿**：原提示词要求"昵称及头像比对"，但官方 openid 域**拿不到 QQ 昵称**（官方 API 不提供 openid→QQ 昵称映射，qlogo 只有头像），故昵称比对技术不可行——文档明示原因；补偿方案：新增 `official_qq_bind_mode: "avatar"（默认）| "manual"`，manual 模式下成员自助绑定不验证头像、而是 @机器人 管理员确认后生效（`official_qq_bind_require_admin: false` 时生效），给头像无法比对的场景兜底。
4. **阈值标定**：`qq_bind_avatar_threshold` 默认 6 缺数据支撑 → 在 `tests/test_qq_bind_verify.py` 增加 3 组真实头像对（同人不同尺寸 / 不同人相似头像 / 默认头像）边界断言，README 标注标定方法。
5. **验证记录留痕**：`whitelist_official.json` 条目已存 `verified` 布尔，补 `verified_at` 时间戳与 `verify_distance`（便于事后审计误绑）。

---

## 四、子插件 API 与 WebUI 增量

- Context 新增：`ctx.cluster`（成员表/在线状态/跨服查询）、事件 `message.server.chat`（跨服聊天，携带 `from_server`）。
- 既有 1.0.16 新增的 `get_qq_number_by_pack` / `get_xbox_by_qq_number` / `get_openid_by_qq` 保留；集群模式下 `get_xbox_by_qq_number` 升级为跨服聚合查询。
- WebUI：总览页新增「集群」卡片（角色、成员在线表、Gateway 连接状态）；核心配置页暴露 `cluster` 段；白名单表沿用 1.0.16 新列。

---

## 五、分阶段动工清单（含验收标准）

> 执行顺序严格按 Phase 推进，每阶段结束跑全量测试（当前基线 513 项，全部须通过）后才能进入下一阶段。

**Phase 0 · 基线固化**（半天）
- `pip install -e . && python -m pytest tests/ -q` 全绿；记录用例数。
- 将本方案落入 `plans/lumenbridge-cluster-design.md`（对齐仓库现有 plans/ 惯例）。
- 验收：513 项全过；方案文档入库。

**Phase 1 · 集群核心**（cluster/ 新模块：`__init__.py`、`gateway.py`、`member.py`、`protocol.py`、`auth.py`）
- 实现 §2.2 配置、§2.3 协议（握手/心跳/鉴权/版本协商）、事件扇出、`outbound` 聚合判重。
- standalone 路径零改动；gateway/member 为新增代码。
- 新增 `tests/test_cluster_protocol.py`、`test_cluster_gateway.py`、`test_cluster_member.py`（单进程内 fake WS 对端）。
- 验收：单进程模拟 1 gateway + 2 member，事件扇出/外发判重/心跳离线/重复连接踢旧/协议版本拒连 ≥ 25 项测试全过；standalone 全量回归通过。

**Phase 2 · 多服命令与跨服聊天重构**
- `whitelist.py`：删除 v1 路由（`_wrap_multi_server_reply`/静态 `server_names` 门控/`multi_server_all_reply`），改为 Gateway 侧选择器路由 + 成员执行 + 回执聚合（§2.4 流 3）；离线成员感知进回执。
- `chat_sync.py`：出站改 `outbound`；接收 `server_chat` 注入本服聊天；删除 `ignore_user_ids`/`prefix_server_name`（语义并入跨服聊天）。
- admin 命令（关服/执行）增加服名选择器路由。
- 新增 `tests/test_cluster_commands.py`、`test_cluster_chat.py`；改写 `test_multi_server.py` 为 v2 语义（≥ 12 项）。
- 验收：绑定 all/指定服/离线回执、跨服聊天双向、单服回归全过。

**Phase 3 · QQ 绑定打磨**
- 第三节 5 项逐一落实；`test_qq_bind_verify.py` 补边界断言 ≥ 8 项；集群模式下 `verify_request/verify_result` 链路测试 ≥ 5 项。

**Phase 4 · 子插件 API + WebUI**
- `ctx.cluster`、`message.server.chat` 事件、跨服查询；WebUI 集群卡片 + `cluster.token` 脱敏。
- `test_subplugin.py` 扩展 ≥ 6 项；`test_webui_*` 回归。

**Phase 5 · 文档与发布**
- 三语 i18n 补全（audit_config_i18n.py 过）、docs/ 新增《多服集群》指南 + quickstart 双机部署示例、CHANGELOG、README 技术规格表更新。
- 双进程真机冒烟：`scripts/cluster_smoke.py` 起 1 gateway + 2 member 验证全流程。
- 验收：全套测试 ≥ 570 项通过；单服配置零迁移；CHANGELOG 按现有格式书写。

---

## 六、完善后的提示词（可直接投喂执行模型）

> 以下是对原提示词的重写。原提示词的三大问题：①多服需求被模型自行降级成"N 实例共群"（因为没给架构约束）；②"昵称比对"未说明平台不可行导致实现困惑；③没给验收标准。重写后把架构决策、平台事实、范围边界全部冻结。

---

背景：LumenBridge（Endstone 平台 QQ 群服互通插件，Python，仓库 `src/endstone_lumenbridge/`）当前 1.0.16 分支已实现「绑定」改名与官方域 QQ 号绑定功能（保留，勿动其语义），但多服支持采用"N 个独立实例各自连接"方案，存在结构性缺陷，需按既定架构重构。

平台事实（已核实，不要质疑或绕过）：
1. QQ 官方机器人 WebSocket 网关的分片是"拆分"不是"复制"——同一 AppID 无法多连接收全量事件。因此多实例共享同一官方 bot 唯有"单连接持有者 + 内部分发"一条路。
2. ChatBridge / matterbridge 等成熟项目均采用中心枢纽架构，本方案与之同构。

任务一（重构多服）：实现 Gateway/Member 集群，严格按 `plans/lumenbridge-cluster-design.md`（先读，禁止偏离）：
- `cluster.role`: standalone（默认，行为与旧版完全一致，此路径代码零改动）| gateway | member；
- gateway 持有全部 bot 连接并对内监听 WS（token 鉴权、协议版本协商、心跳超时踢离线）；member 不配任何 QQ 凭据只连 gateway；
- 内部协议与配置键名按设计文档 §2.2/§2.3 冻结命名，不得自行改名；
- 事件扇出全部在线 member（带 mid 幂等）；外发经 gateway 判重后一次发出；`绑定/解绑 [服名|all]` 由 gateway 路由、member 执行 allowlist、回执聚合成单条（含离线成员注明）；被动回复额度与主动补发只在 gateway 计数；
- 跨服聊天：成员游戏发言经 gateway 进群并扇出 `server_chat` 注入其他服游戏内聊天；
- 删除 v1 多服代码（multi_server_all_reply / ignore_user_ids / prefix_server_name / 静态 server_names 路由），分支未发布不留兼容层；
- 明确拒绝自动选主（Raft 类）——静态角色即可。

任务二（打磨 QQ 绑定，勿推翻）：`qq_bind_rate_limit` 默认改 3；集群模式下头像验证经 verify_request 收口到 gateway 执行；新增 `official_qq_bind_mode: avatar|manual`（manual = 不验证头像、@管理员确认后生效）；whitelist_official 条目补 verified_at 与 verify_distance；昵称比对因官方 openid 域无昵称 API 不可行，在文档说明即可，不要找野鸡接口替代。

任务三（统一集群管理台）：Gateway WebUI 升级为集群控制台——每页顶部服务器选择器（全部/单服）；对成员读写经内部总线 RPC（config/rules/subplugin/whitelist/pip/logs/metrics，rid 关联）；正则支持三模式：单服编辑 / scope=global 全局规则（Gateway 权威库 rules_global.json + 保存热推 + 新成员上线自动补发）/ 多服批量写入；子插件支持 auto_sync 标记推送安装、新成员自动补装；白名单聚合表格带服名列；核心配置仅集群无关键允许批量套用并逐服回执；实时日志合并流带 [服名] 前缀；总览集群卡片显示成员在线表（服名/版本/在线数/CPU/内存/心跳延迟，指标由心跳载荷顺带上报）；批量操作逐服回执，离线成员显示离线徽标不排队补发；只在 Gateway 登录一次；Member WebUI 默认关闭（cluster.member_webui 可开），Gateway 为唯一管理入口。

任务四（杂项）：① WebUI 端口绑定失败自动 +1 重试（上限 +10），日志与 /lumen status 报告实际端口，全部失败仅禁用 WebUI 不阻塞开服；② 删除 AstrBot 适配器及全部相关代码、connections 默认值、i18n、WebUI 适配器类型选项、docs、README 表述、测试用例（已确认放弃全平台中继，Phase 2 连接层重构时一并清理，勿保留任何死代码）。

任务五（集群接入卡片）：WebUI 连接配置页新增两种集群适配器卡片（建模为 AdapterHub 新适配器类型，复用卡片/热重载/重连框架，单一数据源写 config.json cluster 段）——主服侧「附属服务器」卡片（角色切换、监听地址、token 生成/复制/重生成、实时成员表）；成员侧「连接主服」卡片（地址/token/服名、连接状态机、保存即热重载）。Token 安全硬性要求：主服只落盘 sha256 哈希（明文仅生成时一次性展示）、WebUI 脱敏显示、不落日志、握手同 IP 5 次失败锁 10 分钟。成员连上后主服 WebUI 实时推送 member_online/member_list：成员表与总览集群卡片实时刷新、各管理页服务器选择器自动出现新成员选项，无需刷新重登；成员自己的 WebUI 转只读横幅模式（cluster.member_webui: false 可彻底关闭）。

质量与验收（硬性）：
- 每阶段结束 `python -m pytest tests/ -q` 全绿，最终 ≥ 570 项；新增 cluster/qq_bind 测试按下述清单补齐（协议 ≥25、命令路由 ≥12、跨服聊天 ≥8、verify 集群 ≥5）；
- standalone 模式回归必须全过——单服用户零迁移、零行为变化；
- 三语 i18n 同步（scripts/audit_config_i18n.py 校验通过）；webui/sensitive.py 增加 cluster.token 脱敏；
- 严禁新增硬依赖（Pillow 保持软依赖）；复用内置 websockets 库实现内部总线；
- 函数体量控制：单文件新增不超过 500 行，超过则拆模块；线程边界必须注释；
- 文档：docs/ 新增多服集群指南 + 部署示例；CHANGELOG 按仓库现有格式逐条记录；版本号 1.1.0。

流程要求：先产出分阶段实现顺序与文件级改动清单（到函数签名粒度），确认后再动工；每个 Phase 一个可独立验收的提交。

---

## 七、风险与缓解

| 风险 | 等级 | 缓解 |
|---|---|---|
| Gateway SPOF | 中 | 文档明示 + 静态角色可手工切换 + 跑在最稳实例；拒绝自动选主 |
| 内部协议被公网扫描 | 低 | 默认 127.0.0.1 监听 + 强制 token + 版本协商 |
| 事件重复投递导致命令重复执行 | 中 | mid 幂等表（gateway LRU + member 端二次幂等） |
| 1.0.16 分支多服 v1 删除引发回归 | 低 | v1 本就未发布；test_multi_server.py 重写为 v2 语义，其余测试无引用 |
| 官方域验证收口后 gateway 压力 | 低 | 验证是低频操作；结果缓存沿用（10 分钟） |
| 双机部署网络抖动 | 低 | 心跳 5s + 30s 超时 + member 自动重连退避（复用现有 adapter 重连策略） |

---

## 八、追加需求（2026-11-28 第二批，并入 1.1.0 范围）

### 8.1 WebUI 端口策略

- 绑定失败自动递增重试（8765 → 8766 → …，最多 +10），实际端口写入日志与 `/lumen status`；全部失败仅禁用 WebUI，不阻塞开服。
- 集群模式下 Member 的 WebUI **引导期保持可用**（成员首次加入需在其 WebUI 配置「连接主服」卡片，见 8.4）；**连接成功后自动转只读 + 顶部横幅「本服已由主服统一管理」**，防止两侧同时配置打架；`cluster.member_webui: false` 可彻底关闭。
- Gateway 的 WebUI 始终启动，作为集群唯一管理入口。

### 8.2 统一集群管理台（Gateway WebUI 升级）

Gateway WebUI 从「本实例面板」升级为「集群控制台」，对 Member 的读写经内部总线 RPC 完成（在 §2.3 协议上扩展，新增 `rpc_request` / `rpc_result` 消息对，rid 关联）。

**RPC 能力面**：`config.get/set`、`rules.list/save`、`subplugin.list/install/toggle/reload`、`whitelist.list`、`pip.list/install/uninstall`、`logs.tail`（流式）、`metrics.query`。

**页面级语义**：

| 页面 | 「全部服」模式 | 「单服」模式 |
|---|---|---|
| 正则 | 规则打 `scope: global` 标记：存 Gateway 权威库 `rules_global.json`，保存即热推所有成员，新成员上线自动补发；另支持多服勾选批量写入 | 编辑该服本地 rules.json |
| 子插件 | `auto_sync` 标记的子插件向全部成员推送安装，新成员上线自动补装缺失项 | 单服安装/启停/热重载/卸载 |
| 白名单 | 聚合表格带服名列，写入按服路由 | 该服视图 |
| 核心配置 | 仅集群无关键（聊天格式、白名单关键词等）允许批量套用，逐服回执 | 该服 config.json |
| 包管理 (pip) | 批量安装/卸载，逐服回执（每服独立 Python 环境） | 该服环境 |
| 实时日志 | 合并流，行首 `[服名]` 前缀 | 该服日志流 |
| 总览 | 集群卡片：成员在线表（服名/版本/在线人数/CPU/内存/心跳延迟） | — |

- 离线成员：页面显示离线徽标；批量操作逐服回执成功/失败，不排队不补发。
- 鉴权：只在 Gateway 登录一次；Member WebUI 关闭后不再暴露管理面。
- 指标来源：Member 心跳载荷顺带上报 CPU/内存/在线人数（复用 `heartbeat`）。
- 动工阶段：并入 Phase 4（子插件 API + WebUI），新增 `tests/test_cluster_rpc.py` ≥ 15 项。

### 8.3 删除 AstrBot 适配器

- **整体移除**：适配器实现与 `astrbot` 连接类型、connections.py 默认值、三语 i18n 文案、WebUI 适配器类型选项、docs（guide/adapters.md 等）、README 三适配器表述、相关测试用例（test_onebot_* 中 astrbot 部分）。
- **后果（已确认接受）**：失去 Telegram / Discord / 微信 / 飞书全平台中继能力；日后若需要，在集群稳定后以「Gateway 侧独立中继适配器」重新立项，不复活旧实现。
- **收益**：协议穿透面收窄为 OneBot v11（NapCat / Lagrange / LLOneBot / go-cqhttp）+ QQ 官方域两个，测试矩阵与文档焦点同步缩小。
- **动工阶段**：并入 Phase 2（连接层重构时一并清理，避免 connections.py 改两遍）。

### 8.4 集群接入适配器卡片（WebUI 连接配置页）

**建模**：集群连接建模为 AdapterHub 中的两种新适配器类型——卡片管理、差量热重载、状态灯、重连退避全部复用现有适配器框架；卡片是 `config.json` 中 `cluster` 段的可视化编辑器，**单一数据源**，手工编辑 config.json 为等价途径。

**主服侧卡片「附属服务器（集群网关）」**：
- 启用开关 = 本服切换 gateway 角色的图形入口；监听地址（默认 `127.0.0.1:8790`）
- Token 管理：一键生成 / 复制 / 重新生成（二次确认提示所有成员将断开）
- 成员表：服名 / IP / 版本 / 在线人数 / 心跳延迟 / 断开按钮，实时上下线
- 「复制加入信息」按钮（仅地址，不含 token）

**附属服侧卡片「连接主服」**：
- 启用开关 = 切换 member 角色；字段：主服地址 / Token / 本服务器名称（server_name）
- 状态机：未连接 → 连接中 → 已连接（主服名、延迟）/ 重试中；保存即热重载

**Token 安全**：
- 主服侧只落盘 sha256(token)——生成时明文一次性展示（+复制），握手时成员发明文、主服哈希比对；配置被窃无法反推或重放加入
- WebUI 配置页脱敏（`••••` + 尾 4 位）；token 永不落日志、不出现在 `/lumen status`
- 握手防爆破：同 IP 连续 5 次失败锁定 10 分钟
- 重新生成 token = 踢掉全部旧成员，需逐个更新

**连接成功后的实时联动**：
- 复用 WebUI 现有实时通道（日志流同款）推送 `member_online` / `member_offline` / `member_list` 事件
- 主服 WebUI：成员表实时插入新行、总览集群卡片实时刷新，**无需手动刷新或重登**
- 管理能力动态解锁：正则/子插件/白名单/pip/日志页的服务器选择器数据源监听成员表，新成员上线即自动多出选项
- 成员 WebUI：收到本服入群事件后自动转只读 + 横幅（见 8.1 修订）
