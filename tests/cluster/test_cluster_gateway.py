"""ClusterGateway 集成测试：真 localhost WebSocket，fake 成员客户端。

覆盖（设计文档 §2.3 / §2.5 验收）：握手鉴权、协议版本拒连、防爆破锁定、
同名踢旧留新、心跳超时踢离线、事件扇出、outbound 判重、成员表广播。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest

from endstone_lumenbridge.cluster import ClusterGateway, generate_token, hash_token
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.ecosystem.vendor import import_websockets

websockets = import_websockets()

_LOG = logging.getLogger("gw-test")


def _mk_gateway(
    *,
    token: str | None = None,
    member_timeout: float = 30.0,
    heartbeat_interval: float = 1.0,
    handlers: dict | None = None,
    auth_max_failures: int = 5,
    auth_lock_seconds: float = 600.0,
) -> tuple[ClusterGateway, str]:
    """构造并启动一个监听随机端口的网关，返回 (网关, token 明文)。"""
    if token is None:
        token = generate_token()
    gw = ClusterGateway(
        _LOG,
        host="127.0.0.1",
        port=0,
        token_sha256=hash_token(token),
        server_name="主服",
        heartbeat_interval=heartbeat_interval,
        member_timeout=member_timeout,
        auth_max_failures=auth_max_failures,
        auth_lock_seconds=auth_lock_seconds,
        version="1.1.0-test",
        handlers=handlers or {},
    )
    assert gw.start(), "网关启动失败"
    return gw, token


async def _connect(port: int, token: Any, name: str = "生存服", version: str = "1.1.0-test") -> Any:
    """直连并发送 hello，返回原始 ws（不读 welcome）。"""
    ws = await websockets.asyncio.client.connect(
        f"ws://127.0.0.1:{port}", max_size=4 * 1024 * 1024
    )
    try:
        await ws.send(P.encode(P.MSG_HELLO, {
            "token": token, "server_name": name, "version": version,
            "protocol": P.PROTOCOL_VERSION,
        }))
    except Exception:
        # 锁定态服务端不等 hello 立即 reject+close：hello 的 send 可能与
        # close 帧竞态抛 ConnectionClosed（reject 帧已先行入队，recv 仍可读）。
        # 吞掉 send 异常，由调用方 recv 阶段统一断言回执内容。
        pass
    return ws


async def _recv_until(ws: Any, t: str, timeout: float = 5.0) -> dict:
    """循环收消息直到类型匹配（跳过 member_list 等噪音）。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"等待 {t} 超时"
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = P.decode(raw)
        if msg["t"] == t:
            return msg


def _run(coro: Any, timeout: float = 15.0) -> Any:
    """同步驱动一段 async 测试主体。"""
    async def _main() -> Any:
        return await asyncio.wait_for(coro, timeout)
    return asyncio.run(_main())


def _wait(cond: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    """轮询等待条件成立（同步侧观察网关成员表等）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


@pytest.fixture
def gateway():
    gw, token = _mk_gateway()
    yield gw, token
    gw.stop()


class TestHandshake:
    def test_welcome_on_success(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            welcome = P.decode(await ws.recv())
            assert welcome["t"] == P.MSG_WELCOME
            d = welcome["d"]
            assert d["gateway"] == "主服"
            assert d["protocol"] == P.PROTOCOL_VERSION
            assert "生存服" in d["members"]
            await ws.close()
        _run(main())

    def test_bad_token_rejected(self, gateway):
        gw, _ = gateway
        async def main():
            ws = await _connect(gw.actual_port, "wrong-token-" + "x" * 32)
            msg = P.decode(await ws.recv())
            assert msg["t"] == P.MSG_REJECT
            assert msg["d"]["code"] == P.REJECT_BAD_TOKEN
            # 拒绝后连接被网关关闭
            with pytest.raises(Exception):
                await asyncio.wait_for(ws.recv(), timeout=3)
        _run(main())

    def test_version_mismatch_rejected(self, gateway):
        gw, token = gateway
        async def main():
            ws = await websockets.asyncio.client.connect(
                f"ws://127.0.0.1:{gw.actual_port}", max_size=4 * 1024 * 1024
            )
            # 手动构造信封：encode() 会强制当前版本，无法触发版本拒连
            import json as _json
            await ws.send(_json.dumps({"v": 99, "t": "hello", "d": {
                "token": token, "server_name": "旧版服", "version": "0.9",
            }}))
            msg = P.decode(await ws.recv())
            assert msg["t"] == P.MSG_REJECT
            assert msg["d"]["code"] == P.REJECT_VERSION
        _run(main())

    def test_non_hello_first_message_rejected(self, gateway):
        gw, token = gateway
        async def main():
            ws = await websockets.asyncio.client.connect(
                f"ws://127.0.0.1:{gw.actual_port}", max_size=4 * 1024 * 1024
            )
            await ws.send(P.encode(P.MSG_HEARTBEAT, {"ts": time.time()}))
            msg = P.decode(await ws.recv())
            assert msg["t"] == P.MSG_REJECT
            assert msg["d"]["code"] == P.REJECT_BAD_TOKEN
        _run(main())

    def test_empty_server_name_rejected(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token, name="")
            msg = P.decode(await ws.recv())
            assert msg["t"] == P.MSG_REJECT
            assert msg["d"]["code"] == P.REJECT_BAD_NAME
        _run(main())

    def test_bruteforce_lockout(self):
        gw, token = _mk_gateway()
        try:
            async def main():
                codes = []
                for _ in range(6):
                    ws = await _connect(gw.actual_port, "bad-token-" + "y" * 32, name="爆破")
                    msg = P.decode(await asyncio.wait_for(ws.recv(), timeout=3))
                    assert msg["t"] == P.MSG_REJECT
                    codes.append(msg["d"]["code"])
                    await ws.close()
                # 前 5 次 bad_token，第 6 次 locked（同 IP 127.0.0.1 连续 5 败）
                assert codes[:5] == [P.REJECT_BAD_TOKEN] * 5
                assert codes[5] == P.REJECT_LOCKED
            _run(main())
        finally:
            gw.stop()

    def test_auth_lockout_params_are_configurable(self):
        """防爆破参数可配置：max_failures=2 时第 3 次即锁；reject 带剩余秒数。"""
        gw, token = _mk_gateway(auth_max_failures=2, auth_lock_seconds=600)
        try:
            async def main():
                codes, reasons = [], []
                for _ in range(3):
                    ws = await _connect(gw.actual_port, "bad-" + "z" * 32, name="小阈值")
                    msg = P.decode(await asyncio.wait_for(ws.recv(), timeout=3))
                    codes.append(msg["d"]["code"])
                    reasons.append(str(msg["d"].get("reason") or ""))
                    await ws.close()
                assert codes == [P.REJECT_BAD_TOKEN, P.REJECT_BAD_TOKEN, P.REJECT_LOCKED]
                # 锁定回执携带剩余秒数（member 据此推迟重试）
                assert "retry in" in reasons[2] and "s" in reasons[2], reasons[2]
            _run(main())
        finally:
            gw.stop()

    def test_empty_token_gateway_does_not_start(self):
        """空密钥（分步配置）：gateway 明确报错且不启动，与 member 行为对称。"""
        gw = ClusterGateway(
            _LOG,
            host="127.0.0.1",
            port=0,
            token_sha256="",
            server_name="主服",
            version="1.1.0-test",
        )
        assert gw.start() is False
        assert gw.is_running is False

    def test_correct_token_after_success_not_locked(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            await ws.close()
        _run(main())

    def test_bind_failure_returns_false(self):
        gw, token = _mk_gateway()
        try:
            import socket
            # 先占住一个端口，网关绑定必然失败
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            busy_port = s.getsockname()[1]
            bad = ClusterGateway(
                _LOG, host="127.0.0.1", port=busy_port,
                token_sha256=hash_token(token), server_name="冲突服",
            )
            assert bad.start() is False
            assert bad.is_running is False
            s.close()
        finally:
            gw.stop()


class TestMembership:
    def test_duplicate_name_kicks_old_keeps_new(self, gateway):
        gw, token = gateway
        async def main():
            old_ws = await _connect(gw.actual_port, token)
            assert P.decode(await old_ws.recv())["t"] == P.MSG_WELCOME
            new_ws = await _connect(gw.actual_port, token)  # 同名重连
            welcome = P.decode(await new_ws.recv())
            assert welcome["t"] == P.MSG_WELCOME
            # 旧连接被服务端关闭（先排掉残留 member_list 再等到关闭）
            with pytest.raises(Exception):
                while True:
                    await asyncio.wait_for(old_ws.recv(), timeout=3)
            # 成员表仍只有一条（新连接）
            assert list(gw.members()) == ["生存服"]
            await new_ws.close()
        _run(main())
        assert _wait(lambda: not gw.is_member_online("生存服"))

    def test_heartbeat_timeout_marks_offline(self):
        gw, token = _mk_gateway(member_timeout=1.5)
        try:
            async def main():
                ws = await _connect(gw.actual_port, token)
                assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
                assert gw.is_member_online("生存服")
                # 不发心跳，等 reaper 超时踢除（1s 周期 + 1.5s 超时）
                await asyncio.sleep(3.2)
                await ws.close()
            _run(main())
            assert _wait(lambda: not gw.is_member_online("生存服"), timeout=2.0)
            assert gw.members() == {}
        finally:
            gw.stop()

    def test_heartbeat_updates_member_metrics(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            await ws.send(P.encode(P.MSG_HEARTBEAT, {
                "ts": time.time() - 0.2, "players": 7, "cpu": 0.35, "memory": 512.0,
            }))
            await asyncio.sleep(0.2)
            # 连接存活期间从网关侧读成员快照（跨线程读，安全）
            snap = gw.members()["生存服"]
            assert snap["players"] == 7
            assert snap["cpu"] == 0.35
            assert snap["memory"] == 512.0
            assert 0.1 < snap["latency"] < 5.0
            await ws.close()
        _run(main())

    def test_member_list_broadcast_to_others(self, gateway):
        gw, token = gateway
        async def main():
            ws1 = await _connect(gw.actual_port, token, name="生存服")
            assert P.decode(await ws1.recv())["t"] == P.MSG_WELCOME
            ws2 = await _connect(gw.actual_port, token, name="创造服")
            assert P.decode(await ws2.recv())["t"] == P.MSG_WELCOME
            # ws1 上线时也会广播单成员 member_list，循环直到含两服名的版本
            while True:
                msg = await _recv_until(ws1, P.MSG_MEMBER_LIST)
                names = set(msg["d"]["members"])
                if {"生存服", "创造服"} <= names:
                    break
            await ws1.close()
            await ws2.close()
        _run(main())

    def test_kick_disconnects_member(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            assert gw.kick("生存服") is True
            # 队列里可能残留上线广播的 member_list：循环 recv 直到连接关闭
            with pytest.raises(Exception):
                while True:
                    await asyncio.wait_for(ws.recv(), timeout=3)
        _run(main())
        assert _wait(lambda: not gw.is_member_online("生存服"))
        assert gw.kick("不存在的服") is False


class TestFanoutAndOutbound:
    def test_outbound_dispatch_and_dedup(self):
        seen: list[tuple[str, dict, Any]] = []
        handlers = {P.MSG_OUTBOUND: lambda name, d, mid: seen.append((name, d, mid))}
        gw, token = _mk_gateway(handlers=handlers)
        try:
            async def main():
                ws = await _connect(gw.actual_port, token)
                assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
                payload = {"adapter_id": "a1", "group": 123, "message": "hi"}
                await ws.send(P.encode(P.MSG_OUTBOUND, payload, mid="m1"))
                await ws.send(P.encode(P.MSG_OUTBOUND, payload, mid="m1"))  # 重复
                await asyncio.sleep(0.3)
                await ws.close()
            _run(main())
            assert len(seen) == 1, f"outbound 判重失败: {seen}"
            name, d, mid = seen[0]
            assert name == "生存服"
            assert mid == "m1"
            assert d["source"] == "生存服"      # 注入来源服名
            assert d["adapter_id"] == "a1"
            assert d["group"] == 123
        finally:
            gw.stop()

    def test_outbound_without_mid_dropped(self):
        seen: list[Any] = []
        handlers = {P.MSG_OUTBOUND: lambda *a: seen.append(a)}
        gw, token = _mk_gateway(handlers=handlers)
        try:
            async def main():
                ws = await _connect(gw.actual_port, token)
                assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
                await ws.send(P.encode(P.MSG_OUTBOUND, {"group": 1}))
                await asyncio.sleep(0.2)
                await ws.close()
            _run(main())
            assert seen == []
        finally:
            gw.stop()

    def test_unhandled_type_logged_not_fatal(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            # 未注册 handler 的类型（如 query）：不崩连接
            await ws.send(P.encode(P.MSG_QUERY, {"what": "bind"}))
            await asyncio.sleep(0.2)
            # 连接仍活着（心跳正常更新）
            await ws.send(P.encode(P.MSG_HEARTBEAT, {"ts": time.time()}))
            assert gw.is_member_online("生存服")
            await ws.close()
        _run(main())

    def test_fanout_event_reaches_all_members(self, gateway):
        gw, token = gateway
        async def main():
            ws1 = await _connect(gw.actual_port, token, name="生存服")
            ws2 = await _connect(gw.actual_port, token, name="创造服")
            for ws in (ws1, ws2):
                assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            sent = gw.fanout_event(
                domain="onebot", adapter_id="a1",
                pack={"post_type": "message", "message_id": 42}, message_id=42,
            )
            assert sent == 2
            for ws in (ws1, ws2):
                msg = await _recv_until(ws, P.MSG_EVENT)
                assert msg["mid"] == "42"
                assert msg["d"]["domain"] == "onebot"
                assert msg["d"]["pack"]["message_id"] == 42
            await ws1.close()
            await ws2.close()
        _run(main())

    def test_broadcast_excludes_sender_server(self, gateway):
        gw, token = gateway
        async def main():
            ws1 = await _connect(gw.actual_port, token, name="生存服")
            ws2 = await _connect(gw.actual_port, token, name="创造服")
            for ws in (ws1, ws2):
                assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            got = gw.broadcast_server_chat(
                source="生存服", sender="Steve", text="hello", exclude="生存服",
            )
            assert got == 1
            msg2 = await _recv_until(ws2, P.MSG_SERVER_CHAT)
            assert msg2["d"] == {"from": "生存服", "sender": "Steve", "text": "hello"}
            # ws1 不应收到 server_chat（排除自己），只可能收到 member_list
            try:
                while True:
                    m = P.decode(await asyncio.wait_for(ws1.recv(), timeout=0.5))
                    assert m["t"] != P.MSG_SERVER_CHAT
            except asyncio.TimeoutError:
                pass  # 0.5s 内无 server_chat 即通过
            await ws1.close()
            await ws2.close()
        _run(main())

    def test_send_to_offline_member_fails(self, gateway):
        gw, _ = gateway
        assert gw.send_to("幽灵服", P.MSG_EVENT, {}) is False

    def test_stop_is_idempotent_and_clears_state(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            gw.stop()
            # 循环 recv 排掉残留 member_list，直到连接被网关关闭
            with pytest.raises(Exception):
                while True:
                    await asyncio.wait_for(ws.recv(), timeout=3)
        _run(main())
        gw.stop()  # 二次 stop 不抛
        assert gw.is_running is False
        assert gw.members() == {}
        # 停止后广播静默失败（不抛）
        assert gw.broadcast(P.MSG_EVENT, {}) == 0
        assert gw.fanout_event(domain="x", adapter_id="y", pack={}, message_id=1) == 0

    def test_status_shape(self, gateway):
        gw, token = gateway
        async def main():
            ws = await _connect(gw.actual_port, token)
            assert P.decode(await ws.recv())["t"] == P.MSG_WELCOME
            await ws.send(P.encode(P.MSG_HEARTBEAT, {"ts": time.time(), "players": 3}))
            await asyncio.sleep(0.2)
            st = gw.status()  # 连接存活期间取状态快照
            assert st["role"] == "gateway"
            assert st["server_name"] == "主服"
            assert st["running"] is True
            assert st["protocol"] == P.PROTOCOL_VERSION
            assert st["members"]["生存服"]["players"] == 3
            assert "listen" in st
            await ws.close()
        _run(main())
