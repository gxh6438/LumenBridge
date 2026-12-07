"""群服互通聊天同步模块：双向同步群服消息并推送游戏事件通知，模板占位符为 %s。

每个适配器卡片拥有独立的群服互通配置：入站消息按来源适配器的配置渲染，
出站广播按各适配器各自的群列表与格式发送；QQ 官方适配器未配置群列表时
发送到动态发现的广播目标。

集群（多服 v2）：成员角色的出站不再直连协议端，改发 outbound 经主服
判重后发群（§2.4 流 2）；主服与成员互收 server_chat 注入本服游戏内
聊天，实现服 ↔ 服互通。
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING, Any

from endstone import ColorFormat

from ..i18n import t as _t
from ..cluster.protocol import truncate_text

if TYPE_CHECKING:
    from ..plugin import LumenBridgePlugin


def replace_placeholders(template: str, *args: Any) -> str:
    """按顺序替换模板中的 %s 占位符"""
    if not isinstance(template, str):
        return ""
    params = list(args)
    index = 0

    def _sub(_match: re.Match) -> str:
        nonlocal index
        if index < len(params):
            value = str(params[index])
            index += 1
            return value
        return ""

    return re.sub(r"%s", _sub, template)


class ChatSyncModule:
    """双向消息同步 + 游戏事件通知（多适配器）"""

    def __init__(self, plugin: "LumenBridgePlugin") -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or plugin.logger
        self.hub = plugin.adapter  # AdapterHub 门面（兼容单适配器 API）
        self.bus = plugin.bus

        self.bus.on("message.group.normal", self._on_group_message)

    def _sync_config(self, pack: dict[str, Any] | None = None) -> dict[str, Any]:
        """群服互通配置（服务器级，v1.2 起存于集群卡片）。

        旧版数据兜底：集群卡无 sync 时读来源适配器（再退主适配器）。
        走 get_view 免深拷贝：每条群消息都调用，配置只在整体替换时变化。
        """
        connections = getattr(self.plugin, "connections", None)
        if connections is not None:
            card = connections.cluster_card()
            if card is not None and isinstance(card.get("sync"), dict):
                return card["sync"]
            # v1.2 前的存量数据：sync 仍挂在 QQ 适配器卡片上
            adapter_id = str((pack or {}).get("_lumen_adapter_id", "") or "")
            if adapter_id:
                cfg = connections.get_view(adapter_id)
                if cfg and isinstance(cfg.get("sync"), dict):
                    return cfg["sync"]
            primary = connections.primary_websocket()
            if primary and isinstance(primary.get("sync"), dict):
                return primary["sync"]
        from ..connections import _default_sync

        return _default_sync()

    def _group_allowed(self, pack: dict[str, Any]) -> bool:
        """来源群是否允许互通：与 plugin.group_allowed 统一口径，
        避免两份分叉实现在同一事件上判定相反。"""
        return self.plugin.group_allowed(pack)

    def _format_segments(
        self, segments: Any, conf: dict[str, Any], pack: dict[str, Any] | None = None
    ) -> str:
        """将 OneBot 消息段数组格式化为纯文本"""
        if isinstance(segments, str):
            return replace_placeholders(conf.get("text_format", "%s"), segments)
        if not isinstance(segments, list):
            return ""

        parts: list[str] = []
        for seg in segments:
            # 协议端畸形消息段（字符串 / null 等）直接跳过，防止 .get 抛异常
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if seg_type == "text":
                parts.append(
                    replace_placeholders(conf.get("text_format", "%s"), data.get("text") or "")
                )
            elif seg_type == "image":
                parts.append(conf.get("image_format", "[图片]"))
            elif seg_type == "face":
                parts.append(conf.get("face_format", "[表情]"))
            elif seg_type == "at":
                qq = str(data.get("qq", ""))
                # 官方域 @ 段携带的是 openid，须查官方域绑定库；个人号域缺省 qq 域
                domain = (
                    "official" if str((pack or {}).get("domain", "") or "") == "official" else "qq"
                )
                bound = (
                    self.plugin.whitelist_module.get_binding_by_qq(qq, domain)
                    if self.plugin.whitelist_module
                    else None
                )
                display = bound["xbox"] if bound else qq
                parts.append(replace_placeholders(conf.get("at_format", "@%s"), display))
            elif seg_type == "reply":
                parts.append(conf.get("reply_format", "[回复]"))
            elif seg_type == "forward":
                parts.append(conf.get("forward_format", "[合并转发]"))
        return "".join(parts)

    def _on_group_message(self, pack: dict[str, Any], _reply: Any) -> None:
        conf = self._sync_config(pack)
        if not conf.get("chat_to_server_enable", True):
            return
        if not self._group_allowed(pack):
            return

        sender = pack.get("sender") if isinstance(pack.get("sender"), dict) else {}
        sender_name = (
            sender.get("card") or sender.get("nickname") or str(pack.get("user_id") or "") or ""
        )
        content = self._format_segments(
            pack.get("message", pack.get("raw_message", "")), conf, pack
        )

        # 聊天屏蔽（QQ → 游戏方向）：block 模式命中时整条丢弃
        chat_filter = getattr(self.plugin, "chat_filter", None)
        if chat_filter is not None and content:
            qq_id = str(pack.get("user_id") or "")
            content, hit = chat_filter.check(content, direction="qq_to_game", qq=qq_id)
            if hit and not content:
                return

        if not content:
            return
        try:
            max_len = int(conf.get("max_message_length", 256))
            if max_len <= 0:
                max_len = 256
        except (TypeError, ValueError):
            max_len = 256
        if len(content) > max_len:
            # 截断含 "..." 后总长不超过 max_len；max_len 过小时退化为硬截断
            content = content[: max_len - 3] + "..." if max_len > 3 else content[:max_len]

        line = replace_placeholders(
            conf.get("chat_to_server_format", "[群聊] %s: %s"), sender_name, content
        )

        def broadcast() -> None:
            self.plugin.server.broadcast_message(
                f"{ColorFormat.AQUA}{line}{ColorFormat.RESET}"
            )

        self.plugin.run_on_main(broadcast)

    def _broadcast(self, enable_key: str, fmt_key: str, fallback: str, *args: Any) -> None:
        """游戏事件出站：成员经集群 outbound 由主服发群；主服直发各适配器。"""
        member = getattr(self.plugin, "cluster_member", None)
        if member is not None:
            # 成员角色（§2.4 流 2）：主服判重后发群并按需跨服扇出。
            # 群服互通配置的唯一事实源是**来源服自己的集群卡片**：开关在此
            # 判定、格式随事件上报，主服按来源服配置渲染（此前主服用自己的
            # sync 渲染成员事件 → 成员关掉通知仍被主服播报，成员面板的
            # 群服互通设置对出站完全无效）。
            sync = self._sync_config()
            if not sync.get(enable_key, True):
                return
            # 开关服播报走可靠外发：开服时连接尚未建立（member.start 异步
            # 握手）、关服时 stop() 紧随其后，直发几乎必然丢失——入队暂存，
            # 连接建立后冲刷 / 停服前限时落盘；其余事件保持直发语义。
            reliable = enable_key in ("server_start_to_group", "server_stop_to_group")
            member.submit_outbound(
                adapter_id="",
                group=None,
                message={
                    "kind": "game_event",
                    "enable_key": enable_key,
                    "fmt_key": fmt_key,
                    "fallback": fallback,
                    "args": [str(a) for a in args],
                    "sync": {
                        enable_key: bool(sync.get(enable_key, True)),
                        fmt_key: str(sync.get(fmt_key) or fallback),
                    },
                },
                mid=uuid.uuid4().hex,
                reliable=reliable,
            )
            return
        self._broadcast_local(enable_key, fmt_key, fallback, *args)
        # 跨服聊天：本服玩家发言扇出给成员注入其游戏内（exclude 缺省=全部成员）
        if (
            enable_key == "chat_to_group_enable"
            and getattr(self.plugin, "cross_server_chat_enabled", False)
        ):
            gateway = getattr(self.plugin, "cluster_gateway", None)
            if gateway is not None:
                gateway.broadcast_server_chat(
                    source=str(getattr(self.plugin, "server_name", "") or ""),
                    sender=str(args[0]) if args else "",
                    text=str(args[1]) if len(args) > 1 else "",
                )

    def _routed_groups(self, server_name: str | None) -> list[str] | None:
        """QQ 群路由（gateway 集群卡片 routing）：来源服务器的消息目标群。

        返回 None = 未配置路由（发往适配器全部群，行为与旧版一致）；
        返回列表（可能为空）= 仅发往这些群（空列表 = 该服务器消息不外发）。
        member 角色无本地外发，此方法仅 gateway/standalone 路径调用。
        """
        connections = getattr(self.plugin, "connections", None)
        if connections is None:
            return None
        routing = connections.cluster_routing()
        if not routing:
            return None
        by_server = routing.get("by_server")
        targets: list[str] | None = None
        if isinstance(by_server, dict):
            configured = by_server.get(str(server_name or ""))
            if isinstance(configured, list) and configured:
                targets = [str(g) for g in configured]
        if targets is None:
            default = routing.get("default_groups")
            if isinstance(default, list) and default:
                targets = [str(g) for g in default]
        # 未匹配任何条目 = 不路由（None）；显式空列表视为"不发"
        return targets

    def _broadcast_local(self, enable_key: str, fmt_key: str, fallback: str, *args: Any, prefix: str | None = None, server_name: str | None = None, sync_override: dict[str, Any] | None = None) -> None:
        """按群服互通配置广播游戏事件（服务器级 sync + 群路由）。

        prefix 缺省注入本服名（"[本服名]\\n"）；集群成员上报的事件传成员服名，
        保证群内每条消息都能看出是哪台服务器。server_name 用于群路由
        （gateway 卡片 routing.by_server），未配置路由时发往全部群。
        sync_override：集群成员事件随包上报的**来源服** sync 快照（缺省用本服
        配置）——群服互通的唯一事实源是来源服自己的集群卡片。
        """
        if prefix is None:
            prefix = self._server_prefix()
        if server_name is None:
            server_name = str(getattr(self.plugin, "server_name", "") or "")
        connections = getattr(self.plugin, "connections", None)
        hub = self.hub
        sync = sync_override if isinstance(sync_override, dict) and sync_override else self._sync_config()
        routed = self._routed_groups(server_name)
        targets: list[tuple[Any, list[Any]]] = []
        if connections is not None:
            # adapters_view() 持锁返回列表快照，避免迭代期间并发 CRUD 修改列表
            for cfg in connections.adapters_view():
                if not cfg.get("enabled"):
                    continue
                adapter = hub.get(str(cfg.get("id"))) if hasattr(hub, "get") else None
                if adapter is None:
                    continue
                groups = list(getattr(adapter, "groups", None) or [])
                if routed is not None:
                    routed_set = {str(g) for g in routed}
                    groups = [g for g in groups if str(g) in routed_set]
                targets.append((adapter, groups))
        else:  # 兼容路径：无连接管理器时退回单适配器
            primary = hub.primary() if hasattr(hub, "primary") else hub
            if primary is not None:
                groups = list(getattr(primary, "groups", None) or [])
                if routed is not None:
                    routed_set = {str(g) for g in routed}
                    groups = [g for g in groups if str(g) in routed_set]
                targets.append((primary, groups))

        for adapter, groups in targets:
            if not sync.get(enable_key, True):
                continue
            line = replace_placeholders(sync.get(fmt_key, fallback), *args)
            if prefix:
                # 开/关服通知模板里的通用 [服务器] 标签由具体服名替代，避免
                # 「[生存服] [服务器] 已启动」双括号（多服下只显示一个服名）
                if fmt_key in ("server_start_format", "server_stop_format"):
                    stripped = line.lstrip()
                    if stripped.startswith("[服务器]"):
                        line = stripped[len("[服务器]"):].lstrip()
                if not line.startswith(prefix):
                    line = prefix + line
            send_groups = groups
            if routed is not None:
                # 路由目标为主：不再依赖 adapter.groups（QQ 官方域群列表是
                # 异步动态发现的，启动早期为空会误丢消息）。优先发给声明了
                # 该群号的适配器，其余适配器不重复发送。
                send_groups = [g for g in routed if str(g) in {str(x) for x in groups}]
                if not send_groups and adapter is self._route_fallback(targets):
                    send_groups = [g for g in routed if not self._route_owned(g, targets)]
            # 单个目标发送失败只记日志，不中断其余适配器/群的广播
            if send_groups:
                for gid in send_groups:
                    try:
                        # 前缀已在此处按来源服注入，禁用适配器层再注入（防双前缀）
                        adapter.send_group_msg(gid, line, no_prefix=True)
                    except Exception as e:  # noqa: BLE001
                        self.logger.warning(f"broadcast to {gid} failed: {e}")
            elif routed is None:
                self._broadcast_without_groups(adapter, line)

    @staticmethod
    def _route_owned(gid: Any, targets: list[tuple[Any, list[Any]]]) -> bool:
        """该群号是否已有适配器声明（避免无用群由多适配器重复发送）。"""
        return any(str(gid) in {str(x) for x in groups} for _adapter, groups in targets)

    @staticmethod
    def _route_fallback(targets: list[tuple[Any, list[Any]]]) -> Any:
        """路由兜底适配器：首个 enabled 实例（通常即主适配器）。"""
        return targets[0][0] if targets else None

    def _server_prefix(self) -> str:
        """消息前置服名（"[本服名]\\n"）：开关关闭 / 空服名返回空串。"""
        try:
            build = getattr(self.plugin, "build_server_prefix", None)
            return build() if callable(build) else ""
        except Exception:
            return ""

    def _server_prefix_of(self, server_name: str) -> str:
        """指定服名的前缀（集群成员事件用其来源服名，开关语义同 _server_prefix）。"""
        try:
            build = getattr(self.plugin, "build_server_prefix", None)
            return build(server_name) if callable(build) else ""
        except Exception:
            return ""

    def _broadcast_without_groups(self, adapter: Any, line: str) -> None:
        """无配置群列表适配器的广播目标选择。"""
        try:
            # 无配置群列表的适配器（如 QQ 官方）：询问其广播目标
            #（动态发现的群）；绝不发往虚拟群（官方侧即 HTTP 400）
            broadcast = getattr(adapter, "broadcast_groups", None)
            discovered = list(broadcast()) if callable(broadcast) else []
            if discovered:
                for gid in discovered:
                    # line 已含前缀，禁用适配器层再注入（防双前缀）
                    adapter.send_group_msg(gid, line, no_prefix=True)
            else:
                self.logger.warning(_t("chatsync.no_broadcast_target", adapter=adapter.display_name))
        except Exception as e:  # noqa: BLE001
            self.logger.warning(f"broadcast via {getattr(adapter, 'display_name', adapter)} failed: {e}")

    # ---- 集群：跨服聊天（§2.4 流 2） ----

    def handle_cluster_game_event(self, source: str, d: dict[str, Any]) -> None:
        """主服侧：成员上报的游戏事件 → 发群 + 跨服聊天注入/扇出。

        渲染配置取**来源成员随包上报的 sync 快照**（成员自己的集群卡片，
        群服互通唯一事实源）；老成员不上报时回退主服配置（向后兼容）。
        聊天事件再注入本服游戏并扇出其余成员。
        """
        enable_key = str(d.get("enable_key") or "")
        fmt_key = str(d.get("fmt_key") or "")
        fallback = str(d.get("fallback") or "")
        args = [str(a) for a in (d.get("args") or [])]
        source_sync = d.get("sync")
        # 成员事件发群注入来源服名（本服事件在 _broadcast 内走缺省本服名前缀）；
        # server_name 供群路由（routing.by_server[成员服名]）解析目标群
        self._broadcast_local(
            enable_key, fmt_key, fallback, *args,
            prefix=self._server_prefix_of(source), server_name=source,
            sync_override=source_sync if isinstance(source_sync, dict) else None,
        )
        if enable_key != "chat_to_group_enable":
            return
        if not getattr(self.plugin, "cross_server_chat_enabled", False):
            return
        sender = args[0] if args else ""
        text = args[1] if len(args) > 1 else ""
        self.inject_cross_server_chat(source, sender, text)
        gateway = getattr(self.plugin, "cluster_gateway", None)
        if gateway is not None:
            gateway.broadcast_server_chat(source=source, sender=sender, text=text, exclude=source)

    def inject_cross_server_chat(self, from_server: str, sender: str, text: str) -> None:
        """跨服聊天注入本服游戏内（格式：[服名] 发送者: 文本）。

        注入同时对子插件广播 ``message.server.chat(from_server, sender,
        text)``（Phase 4a，携带 from_server）；文本统一截断（协议侧
        3500 字符上限）：防超长聊天撑爆注入消息与成员侧转发链路。
        """
        text = truncate_text(text)
        bus = getattr(self.plugin, "bus", None)
        if bus is not None:
            bus.emit("message.server.chat", from_server, sender, text)
        line = _t(
            "cluster.server_chat_format",
            server=from_server,
            sender=sender,
            text=text,
        )

        def broadcast() -> None:
            self.plugin.server.broadcast_message(
                f"{ColorFormat.AQUA}{line}{ColorFormat.RESET}"
            )

        self.plugin.run_on_main(broadcast)

    def on_player_chat(self, player_name: str, message: str) -> None:
        # 聊天屏蔽（游戏 → QQ 方向）：block 模式命中时整条不广播
        chat_filter = getattr(self.plugin, "chat_filter", None)
        if chat_filter is not None:
            message, hit = chat_filter.check(
                message, direction="game_to_qq", player=player_name
            )
            if hit and not message:
                return
        self._broadcast(
            "chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", player_name, message
        )

    def on_player_join(self, player_name: str) -> None:
        self._broadcast("join_to_group_enable", "join_format", "[玩家] %s 进服", player_name)

    def on_player_quit(self, player_name: str) -> None:
        self._broadcast("leave_to_group_enable", "leave_format", "[玩家] %s 退服", player_name)

    def on_player_death(self, death_message: str) -> None:
        self._broadcast("death_to_group_enable", "death_format", "[死亡] %s", death_message)

    def on_server_start(self) -> None:
        self._broadcast("server_start_to_group", "server_start_format", "[服务器] 已启动")

    def on_server_stop(self) -> None:
        self._broadcast("server_stop_to_group", "server_stop_format", "[服务器] 已关闭")
