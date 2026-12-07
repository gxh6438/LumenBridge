"""成员侧集群中继：把发送类调用回传主服，提供"无本地连接"的适配器视图。

Gateway 持有全部真实 bot 连接；成员的 QQ 侧收发全部经内部总线中转：

- 发送（群 / 私聊）→ ``outbound(kind="msg")`` → 主服按群路由真实适配器；
- 查询类 API（get_stranger_info 等）无法中继 → 回调 None，调用方按既有
  约定兜底（如白名单模块回退玩家名）；
- 其余未知方法统一静默空操作（回调收到 None），保证子插件与模块在成员
  角色下不抛异常。

线程模型：``_send`` 可从任意线程调用（dispatcher 回复 / 模块广播 / 子插件），
内部经 ClusterMember.submit_outbound 投递到集群 asyncio 线程。
"""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from ..i18n import t as _t
from ..onebot.hub import AdapterHub


def _find_callback(args: tuple, kwargs: dict) -> Callable[..., None] | None:
    """按位置扫描参数找到查询回调（与 AdapterHub._fail_callback 同款约定）。"""
    callback = next((a for a in args if callable(a) and not isinstance(a, type)), None)
    if callback is None:
        callback = next((v for v in kwargs.values() if callable(v) and not isinstance(v, type)), None)
    return callback


class ClusterRelayAdapter:
    """成员侧对主服某适配器的中继视图（发送经 outbound 回传主服）。"""

    def __init__(
        self,
        member_getter: Callable[[], Any],
        adapter_id: str,
        domain: str = "qq",
    ) -> None:
        self._member_getter = member_getter
        self.adapter_id = str(adapter_id or "")
        self.domain = "official" if str(domain) == "official" else "qq"
        # 路由域标记：主服按目标类型重路由，这里仅保证成员侧路由不丢消息
        self.adapter_type = "qqofficial" if self.domain == "official" else "websocket"
        self.adapter_name = self.display_name
        self.groups: list[Any] = []  # 成员不知道主服的群列表，路由交由主服

    # ---- 基本属性 ----

    @property
    def display_name(self) -> str:
        return _t("cluster.relay_name", id=self.adapter_id) if self.adapter_id else _t("cluster.relay_default_name")

    @property
    def mode_name(self) -> str:
        return _t("cluster.relay_mode_name")

    @property
    def is_connected(self) -> bool:
        member = self._member_getter()
        return bool(member is not None and getattr(member, "is_connected", False))

    @property
    def suppress_connection_log(self) -> bool:
        return True

    def broadcast_groups(self) -> list[Any]:
        """广播目标：交由主服决定，成员侧不掌握群列表。"""
        return []

    # ---- 发送（回传主服） ----

    def _send(self, target: str, target_id: Any, message: Any) -> bool:
        member = self._member_getter()
        if member is None:
            return False
        return bool(member.submit_outbound(
            adapter_id=self.adapter_id,
            group=target_id,
            message=message,
            mid=uuid.uuid4().hex,
            extra={"kind": "msg", "target": target},
        ))

    def send_group_msg(self, group_id: Any, message: Any, *, no_prefix: bool = False) -> bool:
        """中继发群消息。

        ``no_prefix`` 必须与真实适配器签名保持一致（hub 门面总是转发该
        关键字）：成员侧前缀由主服按来源服名注入（见 plugin._on_cluster_outbound），
        中继一律忽略此参数——缺它会让 hub 直发路径（正则 replyText 等）
        在成员角色上抛 TypeError。
        """
        return self._send("group", group_id, message)

    def send_private_msg(self, user_id: Any, message: Any, *, no_prefix: bool = False) -> bool:
        """中继发私聊消息（``no_prefix`` 语义同 send_group_msg）。"""
        return self._send("private", user_id, message)

    def send_pack(self, pack: dict[str, Any], *, no_prefix: bool = False) -> bool:
        """原始包发送：按包内目标降级为群/私聊中继。"""
        if not isinstance(pack, dict):
            return False
        message = pack.get("message")
        if pack.get("group_id") is not None:
            return self._send("group", pack.get("group_id"), message)
        if pack.get("user_id") is not None:
            return self._send("private", pack.get("user_id"), message)
        return False

    # ---- 查询（无法中继，回调 None） ----

    # 发送类 action：中继回传主服（此前静默吞掉——子插件在成员上
    # call_action("send_group_msg") 的消息根本发不出去且无告警）
    _SEND_ACTIONS = {"send_group_msg": "group", "send_private_msg": "private"}

    def call_action(self, action: str, params: dict[str, Any] | None = None,
                    callback: Callable[..., None] | None = None, timeout: float = 10.0) -> None:
        target_kind = self._SEND_ACTIONS.get(str(action or ""))
        if target_kind is not None and isinstance(params, dict):
            target = params.get("group_id") if target_kind == "group" else params.get("user_id")
            message = params.get("message")
            if target is None or message is None:
                if callback is not None:
                    callback(None)
                return
            ok = self._send(target_kind, target, message)
            # OneBot 回执为 {"message_id": ...}；中继无回执通道，发送入队
            # 成功即按已受理回执（message_id 缺省 0，与协议端兜底一致）
            if callback is not None:
                callback({"message_id": 0, "status": "ok"} if ok else None)
            return
        if callback is not None:
            callback(None)

    def call_api(self, pack: dict[str, Any], callback: Callable[..., None] | None = None,
                 timeout: float = 10.0) -> None:
        if callback is not None:
            callback(None)

    def get_login_info(self, callback: Callable[..., None] | None = None) -> None:
        if callback is not None:
            callback(None)

    def get_stranger_info(self, user_id: Any, callback: Callable[..., None] | None = None) -> None:
        if callback is not None:
            callback(None)

    def __getattr__(self, name: str) -> Any:
        """其余 OneBot API（禁言/撤回/踢人等）：静默空操作，回调收到 None。"""
        if name.startswith("_"):
            raise AttributeError(name)

        def _unsupported(*args: Any, **kwargs: Any) -> Any:
            callback = _find_callback(args, kwargs)
            if callback is not None:
                try:
                    callback(None)
                except Exception:
                    pass
            return None

        return _unsupported


class ClusterMemberHub(AdapterHub):
    """成员角色专用适配器枢纽：真实适配器缺席时以中继视图顶替（§2.1）。

    成员不配置任何 QQ 凭据——``sync_from_manager`` / ``stop_all`` 为空
    操作，防止误配的连接卡片在成员侧建连（凭据只在主服生效）；所有发送
    调用经中继视图回传主服，由主服的真实适配器发出。
    """

    def __init__(
        self,
        logger: Any,
        event_bus: Any,
        connections: Any,
        member_getter: Callable[[], Any],
    ) -> None:
        super().__init__(logger, event_bus, connections)
        self._member_getter = member_getter
        self._relay_lock = threading.Lock()
        self._relays: dict[str, ClusterRelayAdapter] = {}
        # 主服适配器域记录（事件注入时登记），及最近一条事件的适配器
        self._relay_domains: dict[str, str] = {}
        self._last_relay_id = ""

    # ---- 集群注入辅助 ----

    def note_remote_adapter(self, adapter_id: str, domain: Any) -> None:
        """记录主服适配器的域信息（事件注入时调用，供中继路由用）。"""
        aid = str(adapter_id or "")
        dom = "official" if str(domain or "") == "official" else "qq"
        with self._relay_lock:
            self._relay_domains[aid] = dom
            self._last_relay_id = aid

    def _relay(self, adapter_id: str) -> ClusterRelayAdapter:
        aid = str(adapter_id or "")
        with self._relay_lock:
            domain = self._relay_domains.get(aid, "qq")
            key = f"{domain}:{aid}"
            relay = self._relays.get(key)
            if relay is None:
                relay = ClusterRelayAdapter(self._member_getter, aid, domain)
                self._relays[key] = relay
            return relay

    # ---- AdapterHub 覆写：无真实连接的中继语义 ----

    def sync_from_manager(self) -> None:
        """空操作：成员角色不按连接卡片建连（凭据只在主服生效）。"""

    def stop_all(self) -> None:
        """空操作：同 sync_from_manager。"""

    def restart_all(self) -> None:
        """空操作：同 sync_from_manager。"""

    def get(self, adapter_id: str) -> Any:
        real = super().get(adapter_id)
        if real is not None:
            return real
        return self._relay(str(adapter_id))

    def primary(self) -> Any:
        real = super().primary()
        if real is not None and real.is_connected:
            return real
        return self._relay(self._last_relay_id)

    def connected(self) -> list[Any]:
        real = super().connected()
        if real:
            return real
        member = self._member_getter()
        if member is not None and getattr(member, "is_connected", False):
            # 只返回单个中继：多中继会让一次发送裂成多条 outbound（重复消息）
            return [self._relay(self._last_relay_id)]
        return []

    def all(self) -> list[Any]:
        real = super().all()
        if real:
            return real
        member = self._member_getter()
        if member is not None and getattr(member, "is_connected", False):
            return [self._relay(self._last_relay_id)]
        return []

    @property
    def is_connected(self) -> bool:
        if super().is_connected:
            return True
        member = self._member_getter()
        return bool(member is not None and getattr(member, "is_connected", False))
