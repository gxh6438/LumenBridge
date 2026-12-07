"""审计修复回归测试（v1.3.0 之后）：覆盖本轮修掉的多服集群缺陷。

- relay 与真实适配器的 no_prefix 契约（成员 hub 直发路径 TypeError）
- 成员出站按**来源服自己**的群服互通配置开关 / 渲染（此前主服配置代渲染）
- query 协调器迟到回执的在途额度泄漏
- 网关 outbox 慢消费者水位 / 明文 token 误配拒启动
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.cluster.gateway import ClusterGateway, OUTBOX_MAX
from endstone_lumenbridge.cluster.query import ClusterQueryCoordinator
from endstone_lumenbridge.cluster.relay import ClusterRelayAdapter
from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

_LOG = logging.getLogger("audit-fix-test")


class _Logger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


# ---------------------------------------------------------------- relay 契约


class _MemberStub:
    def __init__(self) -> None:
        self.outbounds: list[dict[str, Any]] = []
        self.is_connected = True

    def submit_outbound(self, adapter_id: str, group, message, mid: str,
                        extra: dict[str, Any] | None = None,
                        reliable: bool = False) -> bool:
        self.outbounds.append(
            {"adapter_id": adapter_id, "group": group, "message": message,
             "mid": mid, "extra": extra, "reliable": reliable}
        )
        return True


class TestRelayNoPrefixContract:
    def test_send_group_msg_accepts_no_prefix(self):
        """hub 门面总是转发 no_prefix 关键字：中继缺它 → 成员正则 replyText 崩。"""
        member = _MemberStub()
        relay = ClusterRelayAdapter(lambda: member, "a1", "qq")
        assert relay.send_group_msg(123, "hi", no_prefix=True) is True
        assert relay.send_group_msg(123, "hi") is True
        assert member.outbounds[0]["message"] == "hi"
        assert member.outbounds[0]["extra"]["target"] == "group"

    def test_send_private_msg_accepts_no_prefix(self):
        member = _MemberStub()
        relay = ClusterRelayAdapter(lambda: member, "a1", "qq")
        assert relay.send_private_msg(456, "hi", no_prefix=False) is True
        assert member.outbounds[-1]["group"] == 456

    def test_send_pack_accepts_no_prefix(self):
        member = _MemberStub()
        relay = ClusterRelayAdapter(lambda: member, "a1", "qq")
        assert relay.send_pack({"group_id": 1, "message": "x"}, no_prefix=True) is True


# ---------------------------------------------------------------- 成员出站 sync 归属


class _RecordingAdapter:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, str, bool]] = []
        self.groups = [4321]

    def get(self, adapter_id: str) -> "_RecordingAdapter":
        return self

    def primary(self) -> "_RecordingAdapter":
        return self

    def send_group_msg(self, gid, text, *, no_prefix: bool = False) -> None:
        self.sent.append((gid, text, no_prefix))


class _ConnectionsStub:
    def __init__(self, sync: dict[str, Any]) -> None:
        self._card = {"sync": sync}

    def cluster_card(self) -> dict[str, Any]:
        return self._card

    def adapters_view(self) -> list[dict[str, Any]]:
        return [{"id": "a1", "enabled": True}]

    def cluster_routing(self) -> dict[str, Any]:
        return {}


def _cs(*, member: Any = None, gateway: Any = None, sync: dict[str, Any] | None = None,
        adapter: _RecordingAdapter | None = None, server_name: str = "主服") -> ChatSyncModule:
    adapter = adapter or _RecordingAdapter()
    plugin = SimpleNamespace(
        server_name=server_name,
        cluster_member=member,
        cluster_gateway=gateway,
        cross_server_chat_enabled=False,
        connections=_ConnectionsStub(sync or {}),
        adapter=adapter,
        run_on_main=lambda fn: fn(),
        server=SimpleNamespace(broadcast_message=lambda msg: None),
        logger=_Logger(),
        build_server_prefix=lambda name=None: f"[{name or server_name}] ",
    )
    cs = object.__new__(ChatSyncModule)
    cs.plugin = plugin
    cs.logger = _Logger()
    cs.hub = adapter
    return cs


class TestMemberSyncAuthority:
    def test_member_disabled_event_not_submitted(self):
        """成员自己关掉该事件 → 不再上报（此前主服照播报，成员设置无效）。"""
        member = _MemberStub()
        cs = _cs(member=member, sync={"join_notify_enable": False})
        cs._broadcast("join_notify_enable", "join_notify_format", "%s 加入", "Steve")
        assert member.outbounds == []

    def test_member_enabled_event_carries_own_sync(self):
        """成员上报时附带自己的 sync 快照（主服按来源服渲染）。"""
        member = _MemberStub()
        cs = _cs(member=member, sync={
            "join_notify_enable": True,
            "join_notify_format": "【{0}】进服啦",
        })
        cs._broadcast("join_notify_enable", "join_notify_format", "%s 加入", "Steve")
        assert len(member.outbounds) == 1
        sync = member.outbounds[0]["message"]["sync"]
        assert sync["join_notify_enable"] is True
        assert sync["join_notify_format"] == "【{0}】进服啦"

    def test_gateway_renders_with_source_sync(self):
        """主服收到成员事件：按来源服上报的格式渲染，而非主服自己的配置。"""
        adapter = _RecordingAdapter()
        cs = _cs(adapter=adapter, sync={"join_notify_format": "主服格式 %s"})
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "join_notify_enable",
            "fmt_key": "join_notify_format",
            "fallback": "%s 加入",
            "args": ["Steve"],
            "sync": {"join_notify_enable": True, "join_notify_format": "成员格式 %s"},
        })
        assert adapter.sent
        _gid, line, no_prefix = adapter.sent[0]
        assert "成员格式 Steve" in line
        assert "主服格式" not in line
        assert no_prefix is True

    def test_gateway_falls_back_to_own_sync_for_old_member(self):
        """老成员不上报 sync → 回退主服配置（向后兼容）。"""
        adapter = _RecordingAdapter()
        cs = _cs(adapter=adapter, sync={"join_notify_format": "主服格式 %s"})
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "join_notify_enable",
            "fmt_key": "join_notify_format",
            "fallback": "%s 加入",
            "args": ["Steve"],
        })
        assert adapter.sent
        assert "主服格式 Steve" in adapter.sent[0][1]

    def test_gateway_respects_source_disable(self):
        """来源服快照里关掉该事件 → 主服不发群。"""
        adapter = _RecordingAdapter()
        cs = _cs(adapter=adapter, sync={"join_notify_enable": True})
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "join_notify_enable",
            "fmt_key": "join_notify_format",
            "fallback": "%s 加入",
            "args": ["Steve"],
            "sync": {"join_notify_enable": False, "join_notify_format": "%s 加入"},
        })
        assert adapter.sent == []


# ---------------------------------------------------------------- query 在途额度


class TestQueryInflightLeak:
    def test_late_rpc_result_still_frees_inflight(self):
        """聚合已超时终结（_rpc_map 被 pop）后到达的回执仍须释放成员在途额度。"""
        done: list[tuple[str, str]] = []
        gateway = SimpleNamespace(rpc_done=lambda name, rid: done.append((name, rid)))
        plugin = SimpleNamespace(cluster_gateway=gateway, logger=_Logger(),
                                 _tee_logger=None, whitelist_module=None)
        coord = ClusterQueryCoordinator(plugin)
        # 模拟：_finalize 已把 rpc_rid 从路由表摘除
        coord._rpc_map.pop("rid-late", None)
        coord.on_rpc_result("m1", {"rid": "rid-late", "ok": True, "xbox": "Steve"})
        assert done == [("m1", "rid-late")]

    def test_duplicate_rpc_result_is_idempotent(self):
        """同 rid 重复回执：rpc_done 按 rid discard，重复调用无副作用。"""
        calls: list[tuple[str, str]] = []
        gateway = SimpleNamespace(rpc_done=lambda name, rid: calls.append((name, rid)))
        plugin = SimpleNamespace(cluster_gateway=gateway, logger=_Logger(),
                                 _tee_logger=None, whitelist_module=None)
        coord = ClusterQueryCoordinator(plugin)
        coord._rpc_map["rid-1"] = "q1"
        coord._pending["q1"] = {"targets": {}, "origin": "local", "callback": None,
                               "event": None, "kind": "xbox_lookup"}
        coord.on_rpc_result("m1", {"rid": "rid-1", "ok": True, "xbox": "Steve"})
        coord.on_rpc_result("m1", {"rid": "rid-1", "ok": True, "xbox": "Steve"})
        assert calls == [("m1", "rid-1"), ("m1", "rid-1")]  # 第二次 discard 幂等


# ---------------------------------------------------------------- 网关防护


def _gateway(**kw: Any) -> ClusterGateway:
    params: dict[str, Any] = dict(
        host="127.0.0.1", port=0, token_sha256="a" * 64, server_name="主服",
    )
    params.update(kw)
    return ClusterGateway(_Logger(), **params)


class TestGatewayGuards:
    def test_plaintext_token_rejected_with_clear_error(self):
        """网关侧填了明文密钥（非 sha256）→ 明确报错不启动。"""
        gw = _gateway(token_sha256="my-plaintext-token")
        assert gw.start() is False
        assert gw.is_running is False

    def test_empty_token_rejected(self):
        gw = _gateway(token_sha256="   ")
        assert gw.start() is False

    def test_outbox_overflow_drops_slow_member(self):
        """慢消费者（TCP 零窗口）队列超水位 → 不再入队并断开该成员。"""
        gw = _gateway()
        gw._running = True
        conn = SimpleNamespace(
            server_name="m1", ready=True, caps=frozenset(), rpc_rids=set(),
            outbox=__import__("collections").deque(["x"] * gw._outbox_max),
            ws=SimpleNamespace(close=lambda **kw: None),
        )
        gw._members["m1"] = conn
        assert gw.send_to("m1", P.MSG_EVENT, {"a": 1}, mid="m") is False
        assert len(conn.outbox) == gw._outbox_max  # 未继续增长

    def test_outbox_max_covers_replay_burst(self):
        """水位须容纳一次完整重连补发（welcome + 补发窗口），否则刚握手就被踢。"""
        gw = _gateway(replay_buffer_size=2000)
        assert gw._outbox_max >= 2000 + 64
        assert gw._outbox_max >= OUTBOX_MAX
