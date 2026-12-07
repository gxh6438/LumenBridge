"""ClusterMember 集成测试：真 gateway 线程 + 真 member 线程。

覆盖（设计文档 §2.3 / §2.4 验收）：双成员握手、心跳指标上报、事件扇出
接收、server_chat 接收、member_list 回调、outbound 上行、断线自动重连、
错误 token 不崩溃、stop 幂等。全部走真实 localhost WebSocket。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import pytest

from endstone_lumenbridge.cluster import (
    ClusterGateway,
    ClusterMember,
    generate_token,
    hash_token,
)
from endstone_lumenbridge.cluster import protocol as P

_LOG = logging.getLogger("member-test")

# 等待上限（秒）：握手 / 心跳 / 重连等异步事件的轮询窗口
_WAIT_TIMEOUT = 8.0


class _Collector:
    """线程安全的事件收集器（on_* 回调在 member asyncio 线程内触发）。"""

    def __init__(self) -> None:
        self.items: list[Any] = []
        self._lock = threading.Lock()
        self._events: dict[int, threading.Event] = {}

    def add(self, item: Any) -> None:
        with self._lock:
            self.items.append(item)

    def snapshot(self) -> list[Any]:
        with self._lock:
            return list(self.items)

    def event(self, index: int) -> threading.Event:
        with self._lock:
            ev = self._events.get(index)
            if ev is None:
                ev = threading.Event()
                self._events[index] = ev
            return ev

    def wait_for(self, count: int, timeout: float = _WAIT_TIMEOUT) -> list[Any]:
        """阻塞直到收集到 count 条（或超时返回当前快照）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.items) >= count:
                    return list(self.items)
            time.sleep(0.02)
        with self._lock:
            return list(self.items)

    def wait_for_kind(self, kind: str, timeout: float = _WAIT_TIMEOUT) -> list[Any]:
        """阻塞直到收集到指定类型的一条（跳过 member_list 等噪音）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                matched = [x for x in self.items if x[0] == kind]
            if matched:
                return matched
            time.sleep(0.02)
        with self._lock:
            return [x for x in self.items if x[0] == kind]


def _wait(cond: Any, timeout: float = _WAIT_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


@pytest.fixture
def cluster():
    """1 网关 + 网关地址 + token；测试自建若干 member。"""
    token = generate_token()
    gw = ClusterGateway(
        _LOG,
        host="127.0.0.1",
        port=0,
        token_sha256=hash_token(token),
        server_name="主服",
        heartbeat_interval=0.5,
        member_timeout=30.0,
        version="1.1.0-test",
    )
    assert gw.start()
    members: list[ClusterMember] = []

    def make_member(
        name: str,
        *,
        token_value: Any = None,
        stats: Any = None,
        **kwargs: Any,
    ) -> tuple[ClusterMember, _Collector]:
        got = _Collector()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token_value if token_value is not None else token,
            server_name=name,
            heartbeat_interval=0.5,
            version="1.1.0-test",
            stats_provider=stats,
            on_event=lambda d, mid=None: got.add(("event", d, mid)),
            on_server_chat=lambda d, mid=None: got.add(("chat", d, mid)),
            on_member_list=lambda d, mid=None: got.add(("members", d, mid)),
            backoff_base=0.2,
            backoff_max=0.5,
            **kwargs,
        )
        member.start()
        members.append(member)
        return member, got

    yield gw, token, make_member

    for m in members:
        m.stop()
    gw.stop()


class TestMemberConnection:
    def test_handshake_and_gateway_membership(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服")
        assert _wait(lambda: member.is_connected), "握手超时"
        assert gw.is_member_online("生存服")
        snap = gw.members()["生存服"]
        assert snap["version"] == "1.1.0-test"

    def test_two_members_join(self, cluster):
        gw, token, make = cluster
        m1, _ = make("生存服")
        m2, _ = make("创造服")
        assert _wait(lambda: m1.is_connected and m2.is_connected)
        names = set(gw.members())
        assert {"生存服", "创造服"} <= names

    def test_wrong_token_rejected_no_crash(self, cluster):
        gw, token, make = cluster
        member, _ = make("坏钥匙服", token_value="wrong-" + "z" * 32)
        # 被拒后 member 不断重试但不崩溃；is_connected 恒为 False
        time.sleep(1.0)
        assert not member.is_connected
        st = member.status()
        assert "bad_token" in st["error"]
        # 网关侧从未注册该成员
        assert not gw.is_member_online("坏钥匙服")

    def test_empty_token_does_not_start_connecting(self, cluster):
        """空密钥（分步配置场景）：不启动连接、不空转重连，状态给出明确错误。"""
        gw, token, make = cluster
        member, _ = make("未配置服", token_value="")
        time.sleep(0.6)
        assert not member.is_connected
        assert "未配置" in member.status()["error"]
        # 网关侧从未收到任何连接
        assert not gw.is_member_online("未配置服")

    def test_short_token_handshake_works_end_to_end(self):
        """短密钥（<32 位）端到端连通：握手只按 sha256 比对，无长度门槛——
        member 填短明文、gateway 存其哈希，两侧一致即可加入集群。"""
        gw2 = ClusterGateway(
            _LOG,
            host="127.0.0.1",
            port=0,
            token_sha256=hash_token("abc"),
            server_name="短钥主服",
            heartbeat_interval=0.5,
            member_timeout=30.0,
            version="1.1.0-test",
        )
        try:
            assert gw2.start()
            member = ClusterMember(
                _LOG,
                gateway_url=f"ws://127.0.0.1:{gw2.actual_port}",
                token="abc",
                server_name="短钥成员",
                heartbeat_interval=0.5,
                version="1.1.0-test",
                backoff_base=0.2,
                backoff_max=0.5,
            )
            try:
                member.start()
                assert _wait(lambda: member.is_connected), "短密钥握手超时"
                assert gw2.is_member_online("短钥成员")
            finally:
                member.stop()
        finally:
            gw2.stop()

    def test_member_status_shape(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服")
        assert _wait(lambda: member.is_connected)
        st = member.status()
        assert st["role"] == "member"
        assert st["server_name"] == "生存服"
        assert st["connected"] is True
        assert st["gateway_name"] == "主服"
        assert st["error"] == ""
        assert st["connected_at"] > 0


class TestHeartbeatAndFanout:
    def test_stats_reported_via_heartbeat(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服", stats=lambda: {"players": 9, "cpu": 0.42, "memory": 300.0})
        assert _wait(lambda: member.is_connected)
        assert _wait(lambda: gw.members().get("生存服", {}).get("players") == 9)
        snap = gw.members()["生存服"]
        assert snap["cpu"] == 0.42
        assert snap["memory"] == 300.0

    def test_fanout_event_reaches_all_members(self, cluster):
        gw, token, make = cluster
        m1, got1 = make("生存服")
        m2, got2 = make("创造服")
        assert _wait(lambda: m1.is_connected and m2.is_connected)
        pack = {"post_type": "message", "message_id": 77, "raw_message": "hi"}
        assert gw.fanout_event(domain="onebot", adapter_id="a1", pack=pack, message_id=77) == 2
        events1 = got1.wait_for_kind("event")
        events2 = got2.wait_for_kind("event")
        assert events1 and events1[0][1]["pack"]["message_id"] == 77
        assert events1[0][2] == "77"
        assert events2 and events2[0][1]["domain"] == "onebot"

    def test_server_chat_broadcast(self, cluster):
        gw, token, make = cluster
        m1, got1 = make("生存服")
        m2, got2 = make("创造服")
        assert _wait(lambda: m1.is_connected and m2.is_connected)
        assert gw.broadcast_server_chat(
            source="创造服", sender="Alex", text="大家好", exclude="创造服",
        ) == 1
        items = got1.wait_for_kind("chat")
        assert items and items[0][1] == {"from": "创造服", "sender": "Alex", "text": "大家好"}
        assert not [x for x in got2.snapshot() if x[0] == "chat"]

    def test_member_list_callback(self, cluster):
        gw, token, make = cluster
        m1, got1 = make("生存服")
        assert _wait(lambda: m1.is_connected)
        # 第二个成员上线后，第一个成员应收到 member_list 回调
        m2, _ = make("MOD服")
        assert _wait(lambda: m2.is_connected)
        got_list = got1.wait_for(1)
        assert got_list, "未收到 member_list 回调"
        names = set(got_list[-1][1]["members"])
        assert {"生存服", "MOD服"} <= names

    def test_submit_outbound_reaches_gateway(self, cluster):
        got: list[Any] = []
        ready = threading.Event()
        token = generate_token()
        gw = ClusterGateway(
            _LOG, host="127.0.0.1", port=0, token_sha256=hash_token(token),
            server_name="主服", heartbeat_interval=0.5, member_timeout=30.0,
            version="t", handlers={P.MSG_OUTBOUND: lambda n, d, mid: got.append((n, d, mid))},
        )
        assert gw.start()
        try:
            member = ClusterMember(
                _LOG,
                gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
                token=token,
                server_name="生存服",
                heartbeat_interval=0.5,
                backoff_base=0.2,
            )
            member.start()
            try:
                assert _wait(lambda: member.is_connected)
                assert member.submit_outbound(
                    adapter_id="a1", group=123, message="hello from game", mid="evt-1",
                ) is True
                deadline = time.monotonic() + _WAIT_TIMEOUT
                while time.monotonic() < deadline and not got:
                    time.sleep(0.02)
                assert got, "gateway 未收到 outbound"
                name, d, mid = got[0]
                assert name == "生存服"
                assert mid == "evt-1"
                assert d["source"] == "生存服"
                assert d["message"] == "hello from game"
            finally:
                member.stop()
        finally:
            gw.stop()

    def test_send_fails_when_disconnected(self, cluster):
        gw, token, make = cluster
        # 不 start 的 member：无 loop，发送必须静默失败
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="离线服",
        )
        assert member.send(P.MSG_QUERY, {"x": 1}) is False
        assert member.submit_outbound(adapter_id="a", group=1, message="m", mid="x") is False
        assert member.is_connected is False


class TestReliableOutbound:
    """可靠外发队列：未连接暂存、连接后冲刷、停服前限时落盘。

    此前 submit_outbound 在未连接时直接返回 False——成员 on_enable 后连接
    尚未建立（异步握手）、关服时 stop() 紧随其后，开关服播报几乎必然丢失。
    """

    def _gateway_with_collector(self):
        got: list[Any] = []
        token = generate_token()
        gw = ClusterGateway(
            _LOG, host="127.0.0.1", port=0, token_sha256=hash_token(token),
            server_name="主服", heartbeat_interval=0.5, member_timeout=30.0,
            version="t", handlers={P.MSG_OUTBOUND: lambda n, d, mid: got.append((n, d, mid))},
        )
        return gw, token, got

    def test_reliable_outbound_queued_until_connected(self):
        """未连接时入队暂存；网关上线、成员重连后按序冲刷送达。"""
        gw, token, got = self._gateway_with_collector()
        # 先启动拿固定端口，再停掉模拟「网关晚于成员上线」
        assert gw.start()
        port = gw.actual_port
        gw.stop()
        try:
            member = ClusterMember(
                _LOG,
                gateway_url=f"ws://127.0.0.1:{port}",
                token=token,
                server_name="生存服",
                heartbeat_interval=0.5,
                backoff_base=0.2,
                backoff_max=0.5,
            )
            member.start()
            try:
                # 网关尚未启动：直发失败，可靠外发入队成功
                assert not member.is_connected
                assert member.submit_outbound(
                    adapter_id="", group=None, message={"kind": "game_event", "args": ["开服"]},
                    mid="boot-1", reliable=True,
                ) is True
                # 网关上线，成员重连后冲刷积压
                assert gw.start()
                assert _wait(lambda: member.is_connected), "成员未在网关上线后重连"
                deadline = time.monotonic() + _WAIT_TIMEOUT
                while time.monotonic() < deadline and not got:
                    time.sleep(0.02)
                assert got, "连接建立后可靠外发未冲刷送达"
                name, d, mid = got[0]
                assert name == "生存服" and mid == "boot-1"
                assert d["message"]["args"] == ["开服"]
            finally:
                member.stop()
        finally:
            gw.stop()

    def test_reliable_outbound_flushed_before_stop(self):
        """已连接时 stop()：先限时冲刷可靠外发再断开（关服播报不丢）。"""
        gw, token, got = self._gateway_with_collector()
        assert gw.start()
        try:
            member = ClusterMember(
                _LOG,
                gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
                token=token,
                server_name="生存服",
                heartbeat_interval=0.5,
                backoff_base=0.2,
            )
            member.start()
            try:
                assert _wait(lambda: member.is_connected)
                assert member.submit_outbound(
                    adapter_id="", group=None, message={"kind": "game_event", "args": ["关服"]},
                    mid="bye-1", reliable=True,
                ) is True
                member.stop()  # 紧随其后的停服：冲刷须在断开前完成
                deadline = time.monotonic() + _WAIT_TIMEOUT
                while time.monotonic() < deadline and not got:
                    time.sleep(0.02)
                assert got, "stop() 前可靠外发未送达"
                name, d, mid = got[0]
                assert name == "生存服" and mid == "bye-1"
                assert d["message"]["args"] == ["关服"]
            finally:
                member.stop()
        finally:
            gw.stop()

    def test_reliable_queue_bounded_and_drops_oldest(self):
        """队列上限：超出丢最旧并继续收 newest（防无界增长）。"""
        gw, token, got = self._gateway_with_collector()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="离线服",
        )
        cap = member._pending_max
        for i in range(cap + 10):
            member.submit_outbound(
                adapter_id="", group=None, message={"i": i}, mid=f"m{i}", reliable=True,
            )
        with member._pending_lock:
            pending = list(member._pending)
        assert len(pending) == cap
        # 最旧的 10 条被挤掉，队列尾部是最新的
        mids = [str(p[2]) for p in pending]
        assert mids[-1] == f"m{cap + 9}"
        assert "m0" not in mids

    def test_reliable_outbound_dropped_with_warning_when_never_connected_on_stop(self):
        """未连接且停服：队列清空丢弃（无从送达），不抛异常。"""
        gw, token, got = self._gateway_with_collector()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="离线服",
        )
        member.submit_outbound(adapter_id="", group=None, message="x", mid="m", reliable=True)
        member.stop()  # 未连接直接停：静默丢弃，不阻塞不抛
        with member._pending_lock:
            assert not member._pending


class TestReconnect:
    def test_auto_reconnect_after_kick(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服")
        assert _wait(lambda: member.is_connected)
        # 网关踢掉该成员：客户端应感知断线并自动重连（退避 0.2s 加速）
        assert gw.kick("生存服")
        assert _wait(lambda: not member.is_connected, timeout=5.0)
        assert _wait(lambda: member.is_connected, timeout=6.0)
        assert gw.is_member_online("生存服")

    def test_reconnect_after_gateway_restart(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服")
        assert _wait(lambda: member.is_connected)
        # 网关整体重启：member 应在网关回来后重新入表
        gw.stop()
        assert _wait(lambda: not member.is_connected, timeout=5.0)
        time.sleep(0.3)
        assert gw.start()
        assert _wait(lambda: member.is_connected, timeout=8.0)
        assert gw.is_member_online("生存服")

    def test_stop_is_idempotent(self, cluster):
        gw, token, make = cluster
        member, _ = make("生存服")
        assert _wait(lambda: member.is_connected)
        member.stop()
        member.stop()  # 二次 stop 不抛
        # cancel 经 loop 调度，断连状态需短暂轮询
        assert _wait(lambda: not member.is_connected)
        assert _wait(lambda: not gw.is_member_online("生存服"))
