# 白名单绑定

LumenBridge 把 QQ 与 Xbox 玩家名双向绑定，群成员自助完成游戏白名单的申请与移除，退群自动清理。配置在主配置 `whitelist` 节，详见[配置详解](configuration.md#whitelist-白名单)。

## 使用流程

### 绑定

1. 群成员在已绑定的群里发送：

   ```
   绑定 我的Xbox名字
   ```

2. 机器人自动执行游戏命令 `allowlist add 我的Xbox名字`，成功后回复确认并记录绑定关系。

### 解绑

群内发送：

```
解绑
```

机器人执行 `allowlist remove 玩家名`，成功后删除本地绑定记录。

管理员可代解绑他人（可选服名选择器，见「多服支持」）：

```
解绑 Steve          # 按玩家名解绑（跨域查找）
解绑 @某成员        # 按群成员解绑
解绑 生存服 Steve   # 仅 server_name=生存服 的实例执行
```

### QQ 号绑定（仅 QQ 官方机器人）

QQ 官方域默认只记录 openid（平台不下发 QQ 号）。开启后可把 QQ 号一并绑定，供子插件查询与防冒验证：

```
绑定 123456789 Steve 123
```

- 仅 `official_qq_bind_enable: true` 时识别「QQ号 + 玩家名」双参数格式（5-11 位数字开头 + 空格 + 玩家名）；关闭时整段视为玩家名，与旧行为一致
- `official_qq_bind_require_admin: true`（默认）：仅机器人管理员可带 QQ 号绑定（代绑）
- `official_qq_bind_require_admin: false`：普通成员可自助绑定，但必须通过头像验证（`qq_bind_verify_enable`，需安装 Pillow）：比对消息事件 `author.avatar` 与 `https://q1.qlogo.cn/g?b=qq&nk={QQ号}&s=640` 的感知哈希（pHash）距离，`qq_bind_avatar_threshold`（默认 6，0-16）内判定通过
- 验证失败关闭：QQ 号不存在（默认企鹅头像）、头像不匹配、Pillow 缺失均拒绝并提示原因
- **局限**：头像比对只能防随手乱绑，无法防刻意仿冒（对方可把头像改成目标一致）；强需求请用管理员代绑
- 同一 QQ 号在官方域内唯一；绑定记录写入 `whitelist_official.json` 的 `qq`/`openid`/`verified`/`bound_at` 扩展字段（旧数据无这些字段照常加载）

### 多服支持

多个服务器实例（各自独立 server 目录、独立 LumenBridge、独立机器人 AppID）转发到同一个群时：

```
绑定 Steve            # 每个实例各自执行 = 全服生效
绑定 all Steve        # 同上（显式写法）
绑定 生存服 Steve     # 仅 server_name=生存服 的实例执行
```

- 顶层配置 `server_name` 标识本实例（留空 = 单服模式，行为与旧版完全一致）；`whitelist.server_names` 填全部服名（逗号分隔）
- 无选择器 = 每实例各自执行（等价全服）；指定服名 = 仅匹配实例执行，其余实例静默忽略
- 全服模式回执默认每实例各回一条并带 `[服名]` 前缀；`multi_server_all_reply: false` 时仅 `server_names` 第一项对应实例回复，其余实例静默执行（不保证汇总真实结果）
- 玩家名与服名同名时用引号转义：`绑定 "生存服"`
- 适配器 sync 配置 `prefix_server_name: true` 可给转发消息加 `[服名]` 前缀；`ignore_user_ids` 过滤同群其他桥接 bot 的发言
- 同一群建议每服一个独立 AppID；同一 AppID 多实例连接会各自收到相同群事件导致重复回复，不支持

### 退群自动移除

群成员退群时（`notice.group_decrease` 事件），若其有绑定记录且 `remove_on_leave` 开启，自动执行 `allowlist remove` 并在群里公告，移除失败也会公告失败详情。

## 配置项

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `enable` | bool | `true` | 白名单功能总开关（`/lumen reload` 后立即生效） |
| `auto_add` | bool | `true` | 绑定后是否自动执行游戏 `allowlist add`；关闭则只记录绑定关系，不操作游戏白名单 |
| `bind_keyword` | string | `"绑定"` | 触发绑定的消息前缀，绑定名跟在关键词后面（兼容旧版「绑定白名单」） |
| `unbind_keyword` | string | `"解绑"` | 触发解绑的消息前缀（兼容旧版「解绑白名单」）；无参数=本人解绑，带参数=管理员代解绑 |
| `remove_on_leave` | bool | `true` | 玩家退群时自动移除游戏白名单 |
| `official_qq_bind_enable` | bool | `false` | 允许官方域「绑定 <QQ号> <玩家名>」双参数格式（仅 QQ 官方机器人） |
| `official_qq_bind_require_admin` | bool | `true` | 带 QQ 号绑定仅限机器人管理员；关闭则普通成员可自助绑定（须过头像验证） |
| `qq_bind_verify_enable` | bool | `true` | 自助 QQ 号绑定的头像验证开关（`require_admin=false` 时强制生效） |
| `qq_bind_avatar_threshold` | int | `6` | 头像 pHash 汉明距离阈值（0-16，越小越严） |
| `qq_bind_rate_limit` | int | `0` | 同一 openid 10 分钟内最多验证次数，0 = 不限 |
| `server_names` | string | `""` | 已知服名列表（逗号分隔），供绑定/解绑识别服名选择器 |
| `multi_server_all_reply` | bool | `true` | 全服模式回执：每实例各回一条并带 `[服名]` 前缀；关闭则仅 `server_names` 第一项对应的实例回复，其余静默执行（不保证汇总真实结果） |

顶层另有 `server_name`（本实例服名，留空 = 单服模式）。

## 双域存储

个人号（QQ 号）与 QQ 官方（openid）身份体系不同，绑定关系**分域存储**：

| 域 | 存储文件 | 身份标识 |
|----|----------|----------|
| 个人号域（`qq`） | `data/whitelist.json` | QQ 号 |
| 官方域（`official`） | `data/whitelist_official.json` | 成员 openid |

同一 QQ 号/openid 在两个域各可绑定一条记录；但 **Xbox 玩家名全域唯一**——同一个玩家名不允许在两个域分别绑定（防止两个 QQ 共用同一游戏身份）。

- QQ 群消息默认进个人号域；QQ 官方机器人产生的事件自动标记 `domain="official"` 进官方域，用户无需关心
- WebUI 白名单页展示合并双域的列表并标注来源

## 数据一致性与安全设计

白名单操作横跨「本地 JSON」与「游戏内命令」两个存储，LumenBridge 用事务式流程保证一致：

- **游戏侧成功才提交本地数据**：绑定/解绑先执行游戏命令，解析命令输出确认成功后，才写入/删除本地记录。避免出现「提示成功但玩家仍在白名单」的错配
- **命令输出识别**：兼容 BDS 新版本本地化 key（`commands.allowlist.add.failed` 等）与旧版本/语言包文本（中英文），识别成功/重复/不存在三种结果。解绑时「玩家本就不在白名单」视为幂等成功
- **pending 互斥**：同一 QQ 或同一 Xbox 名的并发操作会被拒绝（回复「操作进行中」），60 秒超时自愈防止回调丢失把用户永久锁死
- **并发冲突回滚**：极少数并发绑定冲突时，自动回滚刚刚添加的游戏白名单，避免孤儿记录
- **写盘失败回滚**：本地 JSON 写入失败时回滚内存状态，保持内存与磁盘一致
- **损坏自保护**：绑定文件损坏时先备份为 `.corrupt` 再按空列表处理，防止下次落盘把数据永久覆写

## Xbox 玩家名校验

合法字符集：字母、数字、空格、下划线、连字符、点号，1–32 位。名称拼入白名单命令，入口处拒绝非法字符防破坏命令语法；含空格的名称自动加引号包裹。输入外层的引号会被剥除（内部空格保留）。

## WebUI 与 API

WebUI 白名单页支持查看/添加/解绑（合并双域展示）。Web 侧操作使用同步事务 `run_allowlist_command_wait`：等待游戏命令完成（默认 6 秒超时）再返回结果，不阻塞游戏主线程。

## 相关文档

- **下一步**：[游戏内命令](commands.md)
- [群服互通与聊天](chat.md)——互通与白名单的关系
- [游戏内命令](commands.md)——下一步
