"""Phase 4a query / rpc 通道测试（真 localhost WebSocket）。

覆盖（roadmap §二 Phase 4 第 1-6 条）：
- query 三 kind 往返：member_table / xbox_lookup / unknown_kind，含坏载荷；
- rpc 聚合：网关本地命中、成员回执命中、无能力成员、超时 None 兜底；
- 安全基线：rid 超时、载荷 ≤256KB、每成员在途 ≤4、能力位灰态过滤；
- 成员侧：rpc_request 幂等与 xbox_lookup 执行、welcome 首表、
  member_list 增量缓存、submit_cluster_query 超时/离线、
  cluster_xbox_lookup 三角色、心跳 cpu/memory。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.cluster import (
    ClusterGateway,
    ClusterMember,
    ClusterQueryCoordinator,
    generate_token,
    hash_token,
)
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler
from endstone_lumenbridge.cluster.query import _ORIGIN_GATEWAY
from endstone_lumenbridge.plugin import LumenBridgePlugin
from endstone_lumenbridge.ecosystem.vendor import import_websockets

websockets = import_websockets()

_LOG = logging.getLogger("rpc-test")


# ---------------------------------------------------------------------------
# 桩：网关侧 plugin（坑位 10 模式：LumenBridgePlugin 未绑方法 + SimplePlugin）
# ---------------------------------------------------------------------------


class _FakeWhitelist:
    """内存绑定表桩：qq → xbox，含查询计数。"""

    def __init__(self, bindings: dict[str, str] | None = None) -> None:
        self._bindings = dict(bindings or {})
        self.lookups = 0

    def get_xbox_by_qq_number(self, qq: Any) -> str | None:
        self.lookups += 1
        return self._bindings.get(str(qq))


class _StubPlugin:
    """绑 LumenBridgePlugin 集群方法的桩（携带所需属性）。"""

    def __init__(self, *, role: str = "gateway", bindings: dict[str, str] | None = None,
                 name: str = "主服") -> None:
        self.logger = _LOG
        self._tee_logger = None
        self.server_name = name
        self.cluster_role = role
        self.whitelist_module = _FakeWhitelist(bindings)
        self.cluster_gateway: ClusterGateway | None = None
        self.cluster_member: ClusterMember | None = None
        self._cluster_query_coordinator: ClusterQueryCoordinator | None = None
        self._cluster_query_pending: dict[str, Any] = {}
        self._cluster_query_pending_lock = threading.Lock()
        self._cluster_rpc_pending: dict[str, Any] = {}
        self._cluster_rpc_pending_lock = threading.Lock()
        self._cluster_member_list: dict[str, dict[str, Any]] = {}
        self._cluster_member_list_lock = threading.Lock()
        self._cluster_command_dedup = P.DedupLRU(capacity=1024)
        self._cluster_metrics = None
        # Phase 4b：member 侧 rpc 分派器（真实 handler；构造只持引用）
        self._cluster_member_rpc = MemberRpcHandler(self)
        self.server = type("S", (), {"online_players": []})()

    # ---- LumenBridgePlugin 未绑方法（绑到本桩）----
    on_cluster_query = LumenBridgePlugin._on_cluster_query
    on_cluster_rpc_result = LumenBridgePlugin._on_cluster_rpc_result
    submit_cluster_query = LumenBridgePlugin.submit_cluster_query
    on_cluster_query_result = LumenBridgePlugin._on_cluster_query_result
    on_cluster_rpc_request = LumenBridgePlugin._on_cluster_rpc_request
    on_cluster_member_list = LumenBridgePlugin._on_cluster_member_list
    submit_cluster_rpc = LumenBridgePlugin.submit_cluster_rpc
    cluster_xbox_lookup = LumenBridgePlugin.cluster_xbox_lookup
    cluster_members_view = LumenBridgePlugin.cluster_members_view
    cluster_stats = LumenBridgePlugin._cluster_stats
    ensure_cluster_metrics = LumenBridgePlugin._ensure_cluster_metrics


def _mk_gateway(plugin: _StubPlugin, *, token: str | None = None,
                member_timeout: float = 30.0) -> tuple[ClusterGateway, str]:
    if token is None:
        token = generate_token()
    gw = ClusterGateway(
        _LOG,
        host="127.0.0.1",
        port=0,
        token_sha256=hash_token(token),
        server_name=plugin.server_name,
        heartbeat_interval=1.0,
        member_timeout=member_timeout,
        version="1.1.0-test",
        handlers={
            P.MSG_QUERY: LumenBridgePlugin._on_cluster_query.__get__(plugin),
            P.MSG_RPC_RESULT: LumenBridgePlugin._on_cluster_rpc_result.__get__(plugin),
        },
    )
    assert gw.start(), "网关启动失败"
    plugin.cluster_gateway = gw
    plugin._cluster_query_coordinator = ClusterQueryCoordinator(plugin, aggregate_timeout=1.0)
    return gw, token


async def _connect(port: int, token: str, name: str = "生存服",
                   caps: list[str] | None = None) -> Any:
    ws = await websockets.asyncio.client.connect(
        f"ws://127.0.0.1:{port}", max_size=4 * 1024 * 1024
    )
    hello: dict[str, Any] = {
        "token": token, "server_name": name, "version": "1.1.0-test",
        "protocol": P.PROTOCOL_VERSION,
    }
    if caps is not None:
        hello["caps"] = caps
    await ws.send(P.encode(P.MSG_HELLO, hello))
    return ws


async def _recv_until(ws: Any, t: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"等待 {t} 超时"
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = P.decode(raw)
        if msg["t"] == t:
            return msg


async def _recv_none(ws: Any, t: str, timeout: float = 0.8) -> bool:
    """断言在窗口内收不到指定类型（噪音消息跳过）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=deadline - time.monotonic())
        except asyncio.TimeoutError:
            return True
        if P.decode(raw)["t"] == t:
            return False
    return True


def _run(coro: Any, timeout: float = 15.0) -> Any:
    async def _main() -> Any:
        return await asyncio.wait_for(coro, timeout)
    return asyncio.run(_main())


def _wait(cond: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


# ---------------------------------------------------------------------------
# query 通道（fake 成员客户端直接打协议）
# ---------------------------------------------------------------------------

def test_member_table_query_roundtrip():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=["xbox_lookup"])
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q1", "kind": "member_table",
            }, mid="q1"))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["rid"] == "q1"
            assert result["d"]["ok"] is True
            members = result["d"]["data"]["members"]
            assert isinstance(members, dict) and "生存服" in members
            assert members["生存服"]["caps"] == ["xbox_lookup"]
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_query_bad_request_rejected():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token)
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {"kind": "member_table"}, mid="q2"))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["reason"] == "bad_request"
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_query_payload_too_large_rejected():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token)
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q3", "kind": "member_table",
                "blob": "x" * (P.RPC_PAYLOAD_LIMIT + 1024),
            }, mid="q3"))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["reason"] == "payload_too_large"
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_query_unknown_kind():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token)
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {"rid": "q4", "kind": "nonsense"}, mid="q4"))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["reason"] == "unknown_kind"
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_xbox_lookup_gateway_local_hit_no_rpc():
    """网关本地命中即回，成员不应收到任何 rpc_request。"""
    plugin = _StubPlugin(bindings={"10001": "SteveXbox"})
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=["xbox_lookup"])
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q5", "kind": "xbox_lookup", "qq": "10001",
            }, mid="q5"))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["ok"] is True
            assert result["d"]["xbox"] == "SteveXbox"
            assert result["d"]["found_on"] == _ORIGIN_GATEWAY
            assert await _recv_none(ws, P.MSG_RPC_REQUEST)
            await ws.close()
        _run(_flow())
        assert plugin.whitelist_module.lookups >= 1
    finally:
        gw.stop()


def test_xbox_lookup_rpc_aggregate_hit():
    """网关无绑定 → 广播 rpc → 成员回执命中 → query_result 聚合。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, name="创造服", caps=["xbox_lookup"])
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q6", "kind": "xbox_lookup", "qq": "10002",
            }, mid="q6"))
            rpc = await _recv_until(ws, P.MSG_RPC_REQUEST)
            assert rpc["d"]["kind"] == P.CAP_XBOX_LOOKUP
            assert rpc["d"]["qq"] == "10002"
            await ws.send(P.encode(P.MSG_RPC_RESULT, {
                "rid": rpc["d"]["rid"], "ok": True, "xbox": "AlexBox",
            }, mid=rpc["d"]["rid"]))
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["ok"] is True
            assert result["d"]["xbox"] == "AlexBox"
            assert result["d"]["found_on"] == "创造服"
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_xbox_lookup_member_without_capability_skipped():
    """未声明 xbox_lookup 能力的成员不下发 rpc（灰态后端语义），回 None。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, name="无能力服", caps=["other_cap"])
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q7", "kind": "xbox_lookup", "qq": "10003",
            }, mid="q7"))
            # 无能力成员：无 rpc 下发，query_result 立即兜底返回
            result = await _recv_until(ws, P.MSG_QUERY_RESULT)
            assert result["d"]["ok"] is True
            assert result["d"]["xbox"] is None
            # 请求已终结，此后也不应再收到 rpc_request
            assert await _recv_none(ws, P.MSG_RPC_REQUEST)
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_xbox_lookup_timeout_returns_none():
    """成员收到 rpc 但不回 → 聚合窗口超时 → None 兜底（不抛错）。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            await ws.send(P.encode(P.MSG_QUERY, {
                "rid": "q8", "kind": "xbox_lookup", "qq": "10004",
            }, mid="q8"))
            await _recv_until(ws, P.MSG_RPC_REQUEST)  # 收到但不回
            result = await _recv_until(ws, P.MSG_QUERY_RESULT, timeout=6.0)
            assert result["d"]["ok"] is True
            assert result["d"]["xbox"] is None
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_gateway_lookup_local_hit():
    """网关本进程查询：本地命中即返（不广播）。"""
    plugin = _StubPlugin(bindings={"20001": "LocalBox"})
    gw, token = _mk_gateway(plugin)
    try:
        xbox, found_on = plugin._cluster_query_coordinator.gateway_lookup("20001")
        assert xbox == "LocalBox" and found_on == _ORIGIN_GATEWAY
    finally:
        gw.stop()


def test_gateway_lookup_rpc_hit_blocking():
    """网关本进程查询：本地未命中 → 阻塞聚合成员回执。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, name="远程服", caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)

            async def _responder() -> None:
                rpc = await _recv_until(ws, P.MSG_RPC_REQUEST, timeout=8.0)
                await ws.send(P.encode(P.MSG_RPC_RESULT, {
                    "rid": rpc["d"]["rid"], "ok": True, "xbox": "RemoteBox",
                }, mid=rpc["d"]["rid"]))
            asyncio.get_running_loop().create_task(_responder())
            await asyncio.sleep(0.05)

            def _lookup() -> Any:
                return plugin._cluster_query_coordinator.gateway_lookup("20002")

            xbox, found_on = await asyncio.get_running_loop().run_in_executor(None, _lookup)
            assert xbox == "RemoteBox" and found_on == "远程服"
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_gateway_lookup_timeout_none():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)

            async def _silence() -> None:
                await _recv_until(ws, P.MSG_RPC_REQUEST, timeout=8.0)
            asyncio.get_running_loop().create_task(_silence())
            await asyncio.sleep(0.05)

            def _lookup() -> Any:
                return plugin._cluster_query_coordinator.gateway_lookup("20003")
            xbox, found_on = await asyncio.get_running_loop().run_in_executor(None, _lookup)
            assert xbox is None and found_on is None
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


# ---------------------------------------------------------------------------
# 安全基线（rid 超时 / 载荷上限 / 在途上限 / 能力位）
# ---------------------------------------------------------------------------

def test_rpc_capability_gate():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, name="老成员")  # 无 caps
            await _recv_until(ws, P.MSG_WELCOME)
            assert not gw.send_rpc("老成员", "xbox_lookup", {"qq": "1"}, "r-cap",
                                   require_cap=P.CAP_XBOX_LOOKUP)
            assert gw.send_rpc("老成员", "xbox_lookup", {"qq": "1"}, "r-cap2",
                               require_cap=None)  # 不要求能力时可下发
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_rpc_inflight_limit_and_release():
    """每成员在途 ≤4；rpc_done 递减后可继续下发。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            for i in range(P.RPC_PER_MEMBER_INFLIGHT):
                assert gw.send_rpc("生存服", "xbox_lookup", {"qq": str(i)}, f"r{i}")
            assert not gw.send_rpc("生存服", "xbox_lookup", {"qq": "x"}, "r-over")
            gw.rpc_done("生存服", "r0")  # 一次回执释放该 rid 额度
            assert gw.send_rpc("生存服", "xbox_lookup", {"qq": "x"}, "r-after")
            # 快照含在途计数（r1..r4 中已释放 r0，补发 r-after → 4 个在途）
            assert gw.members()["生存服"]["rpc_inflight"] == P.RPC_PER_MEMBER_INFLIGHT
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_rpc_payload_limit():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            assert not gw.send_rpc("生存服", "xbox_lookup",
                                   {"qq": "y" * (P.RPC_PAYLOAD_LIMIT + 512)}, "r-big")
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_submit_cluster_rpc_external_pending_roundtrip():
    """外部 rpc（4b WebUI 通道）：send → 回执路由回外部分支回调。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            got: list[dict] = []
            ok = LumenBridgePlugin.submit_cluster_rpc(
                plugin, "生存服", "some_op", {"k": 1}, got.append, timeout=5.0,
                require_cap=None,
            )
            assert ok
            rpc = await _recv_until(ws, P.MSG_RPC_REQUEST)
            await ws.send(P.encode(P.MSG_RPC_RESULT, {
                "rid": rpc["d"]["rid"], "ok": True, "data": {"k": 1},
            }, mid=rpc["d"]["rid"]))
            assert _wait(lambda: got and got[0].get("ok") is True)
            # 在途已释放（rpc_done）
            assert _wait(lambda: gw.members()["生存服"]["rpc_inflight"] == 0)
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_submit_cluster_rpc_timeout():
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            got: list[dict] = []
            ok = LumenBridgePlugin.submit_cluster_rpc(
                plugin, "生存服", "some_op", {}, got.append, timeout=0.5,
                require_cap=None,
            )
            assert ok
            assert _wait(lambda: got and got[0].get("reason") == "rpc_timeout", timeout=4.0)
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


def test_rpc_result_duplicate_no_double_release():
    """同一 rid 重复回执不二次递减在途。"""
    plugin = _StubPlugin()
    gw, token = _mk_gateway(plugin)
    try:
        async def _flow() -> None:
            ws = await _connect(gw.actual_port, token, caps=[P.CAP_XBOX_LOOKUP])
            await _recv_until(ws, P.MSG_WELCOME)
            assert gw.send_rpc("生存服", "xbox_lookup", {"qq": "1"}, "r-dup")
            for _ in range(2):
                await ws.send(P.encode(P.MSG_RPC_RESULT, {
                    "rid": "r-dup", "ok": True, "xbox": "X",
                }, mid="r-dup"))
                await asyncio.sleep(0.1)
            assert _wait(lambda: gw.members()["生存服"]["rpc_inflight"] == 0)
            await ws.close()
        _run(_flow())
    finally:
        gw.stop()


# ---------------------------------------------------------------------------
# 成员侧（真 ClusterMember + 桩 plugin）
# ---------------------------------------------------------------------------

def _mk_member(plugin: _StubPlugin, port: int, token: str, name: str = "成员服",
               **kwargs: Any) -> ClusterMember:
    member = ClusterMember(
        _LOG,
        gateway_url=f"ws://127.0.0.1:{port}",
        token=token,
        server_name=name,
        heartbeat_interval=1.0,
        version="1.1.0-test",
        on_rpc_request=LumenBridgePlugin._on_cluster_rpc_request.__get__(plugin),
        on_query_result=LumenBridgePlugin._on_cluster_query_result.__get__(plugin),
        on_member_list=LumenBridgePlugin._on_cluster_member_list.__get__(plugin),
        capabilities=list(P.MEMBER_CAPABILITIES),
        backoff_base=0.2,
        **kwargs,
    )
    plugin.cluster_member = member
    return member


def test_member_rpc_request_xbox_lookup_and_idempotent():
    """成员执行 xbox_lookup 并回执；同 rid 二次到达不重复执行。"""
    plugin = _StubPlugin(role="member", bindings={"30001": "MemberBox"})
    gw, token = _mk_gateway(plugin)
    member = None
    try:
        member = _mk_member(plugin, gw.actual_port, token)
        member.start()
        assert _wait(lambda: member.is_connected)

        # 网关向成员下发同一 rid 两次
        assert gw.send_rpc("成员服", "xbox_lookup", {"qq": "30001"}, "r-m1",
                           require_cap=P.CAP_XBOX_LOOKUP)
        assert gw.send_rpc("成员服", "xbox_lookup", {"qq": "30001"}, "r-m1",
                           require_cap=P.CAP_XBOX_LOOKUP)
        assert _wait(lambda: plugin.whitelist_module.lookups == 1)
        # 回执已送达网关（外部 pending 无匹配即由外部分支吞掉；在途归零）
        assert _wait(lambda: gw.members()["成员服"]["rpc_inflight"] == 0)
    finally:
        if member is not None:
            member.stop()
        gw.stop()


def test_member_rpc_request_unknown_kind():
    """成员收到未知 kind → 回 unknown_kind；额度经外部分支释放。"""
    plugin = _StubPlugin(role="member")
    plugin_gw = _StubPlugin()
    token = generate_token()
    gw, _ = _mk_gateway(plugin_gw, token=token)
    member = None
    try:
        member = _mk_member(plugin, gw.actual_port, token)
        member.start()
        assert _wait(lambda: member.is_connected)
        got: list[dict] = []
        with plugin_gw._cluster_rpc_pending_lock:
            plugin_gw._cluster_rpc_pending["r-unk"] = got.append
        assert gw.send_rpc("成员服", "nonsense", {}, "r-unk", require_cap=None)
        assert _wait(lambda: got and got[0].get("reason") == "unknown_kind")
        assert _wait(lambda: gw.members()["成员服"]["rpc_inflight"] == 0)
    finally:
        if member is not None:
            member.stop()
        gw.stop()


def test_welcome_members_first_table_and_incremental_update():
    """welcome 首表立即入缓存；新成员上线后增量广播刷新缓存。"""
    plugin = _StubPlugin(role="member")
    gw, token = _mk_gateway(plugin)
    m1 = m2 = None
    try:
        m1 = _mk_member(plugin, gw.actual_port, token, name="成员A")
        m1.start()
        assert _wait(lambda: m1.is_connected)
        # welcome 首表：至少含自己
        assert _wait(lambda: "成员A" in plugin.cluster_members_view())
        m2 = _mk_member(plugin, gw.actual_port, token, name="成员B")
        m2.start()
        assert _wait(lambda: m2.is_connected)
        # 增量 member_list 到达 → A 的缓存里出现 B
        assert _wait(lambda: "成员B" in plugin.cluster_members_view())
        assert plugin.cluster_members_view()["成员B"]["online"] is True
    finally:
        if m1 is not None:
            m1.stop()
        if m2 is not None:
            m2.stop()
        gw.stop()


def test_submit_cluster_query_timeout():
    """成员侧 query 超时兜底回调（Timer 分支）。

    用静默成员桩（send 成功但网关永不回执）直测：真 WS 端到端下网关
    对 member_table 会快速回复，0.5s 计时器与回执赛跑存在固有竞态
    （stop() 不能保证回复不达），高负载下必 flaky。
    """
    plugin = _StubPlugin(role="member")

    class _SilentMember:
        """入队成功、永不回执的成员连接（模拟网关处理hang住/回复丢失）。"""

        is_connected = True

        def send(self, t, d, mid=None):
            return True

    plugin.cluster_member = _SilentMember()
    got: list[dict] = []
    ok = LumenBridgePlugin.submit_cluster_query(
        plugin, "member_table", {}, got.append, timeout=0.2
    )
    assert ok
    assert _wait(lambda: got and got[0].get("reason") == "query_timeout", timeout=5.0)
    # 回执后 pending 已清理（幂等：真实回复迟到不会再触发回调）
    with plugin._cluster_query_pending_lock:
        assert not plugin._cluster_query_pending


def test_submit_cluster_query_offline_returns_false():
    plugin = _StubPlugin(role="member")
    ok = LumenBridgePlugin.submit_cluster_query(plugin, "member_table", {}, lambda d: None)
    assert ok is False  # 未连接主服


def test_cluster_xbox_lookup_member_roundtrip_via_gateway():
    """端到端：成员 cluster_xbox_lookup → query → 网关本地命中 → 回执。"""
    plugin_member = _StubPlugin(role="member")
    plugin_gw = _StubPlugin(bindings={"40001": "E2EBox"})
    # 网关桩与成员桩共用 cluster_gateway/coordinator 视角：
    # 真正的网关由 plugin_gw 持有
    gw = None
    member = None
    try:
        token = generate_token()
        gw, _ = _mk_gateway(plugin_gw, token=token)
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="端到端成员",
            heartbeat_interval=1.0,
            version="1.1.0-test",
            on_query_result=LumenBridgePlugin._on_cluster_query_result.__get__(plugin_member),
            capabilities=list(P.MEMBER_CAPABILITIES),
            backoff_base=0.2,
        )
        plugin_member.cluster_member = member
        member.start()
        assert _wait(lambda: member.is_connected)
        xbox = LumenBridgePlugin.cluster_xbox_lookup(plugin_member, "40001", timeout=5.0)
        assert xbox == "E2EBox"
    finally:
        if member is not None:
            member.stop()
        if gw is not None:
            gw.stop()


def test_cluster_xbox_lookup_local_only_and_standalone():
    """timeout=None 仅本地；standalone 未命中回 None（零网络）。"""
    plugin = _StubPlugin(role="standalone", bindings={"50001": "SoloBox"})
    assert LumenBridgePlugin.cluster_xbox_lookup(plugin, "50001") == "SoloBox"
    assert LumenBridgePlugin.cluster_xbox_lookup(plugin, "50002") is None
    # 本地未命中 + timeout>0 但 standalone → None 兜底
    assert LumenBridgePlugin.cluster_xbox_lookup(plugin, "50002", timeout=1.0) is None


def test_cluster_stats_reports_cpu_memory():
    """成员心跳载荷含 cpu/memory（Linux /proc 采样，asyncio 线程只读快照）。"""
    plugin = _StubPlugin(role="member")
    plugin.ensure_cluster_metrics()
    assert plugin._cluster_metrics is not None
    payload = plugin.cluster_stats()
    assert "players" in payload
    assert "cpu" in payload and "memory" in payload
    # Linux 沙箱下采集应可用
    assert payload["cpu"] >= 0.0 and payload["memory"] >= 0.0
    plugin._cluster_metrics.stop()


def test_payload_too_large_unit():
    assert not P.payload_too_large({"a": 1})
    assert P.payload_too_large({"a": "x" * (P.RPC_PAYLOAD_LIMIT + 1024)})
    # 不可序列化对象视为超限（保守拒绝）
    assert P.payload_too_large({"a": object()})
