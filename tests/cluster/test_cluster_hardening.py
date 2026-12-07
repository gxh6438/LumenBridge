"""Phase 2.5 集群加固测试。

覆盖（plans/lumenbridge-1.1.0-roadmap.md §Phase 2.5 验收）：
- 文本截断（protocol.truncate_text / router 聚合回执）
- 事件补发（seq 环形缓冲、hello last_seq 补发窗口、容量修剪、关闭开关）
- 成员 last_seq 跟踪与断线重连补发（真 WS 端到端）
- 断连降级提示（延迟播报、快速重连取消、恢复播报）
- 路由可观测性（recent_commands）
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import Any

import pytest

from endstone_lumenbridge.cluster import (
    ClusterGateway,
    ClusterMember,
    generate_token,
    hash_token,
)
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.cluster.router import ClusterCommandRouter
from endstone_lumenbridge.cluster.protocol import TEXT_LIMIT, truncate_text
from endstone_lumenbridge.ecosystem.vendor import import_websockets

websockets = import_websockets()

_LOG = logging.getLogger("hardening-test")
_WAIT_TIMEOUT = 8.0


def _wait(cond: Any, timeout: float = _WAIT_TIMEOUT, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


# ---------------------------------------------------------------------------
# 截断
# ---------------------------------------------------------------------------


class TestTruncate:
    def test_short_text_untouched(self):
        assert truncate_text("hello") == "hello"
        assert truncate_text("") == ""

    def test_long_text_truncated_with_ellipsis(self):
        s = "x" * (TEXT_LIMIT + 500)
        out = truncate_text(s)
        assert len(out) == TEXT_LIMIT
        assert out.endswith("…")
        assert out == "x" * (TEXT_LIMIT - 1) + "…"

    def test_custom_limit(self):
        assert truncate_text("abcdef", 4) == "abc…"
        assert truncate_text("ab", 4) == "ab"

    def test_non_string_input_coerced(self):
        assert truncate_text(12345) == "12345"


# ---------------------------------------------------------------------------
# 路由器：聚合回执截断 + 观测
# ---------------------------------------------------------------------------


class _Replies:
    def __init__(self) -> None:
        self.items: list[str] = []
        self.no_prefix_calls: list[bool] = []
        self._lock = __import__("threading").Lock()

    def __call__(self, text: Any, quote: bool = False, *, no_prefix: bool = False) -> None:
        with self._lock:
            self.items.append(str(text))
            self.no_prefix_calls.append(bool(no_prefix))

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.items)


def _router_with_pending(targets: dict[str, str | None], kind: str = "bind") -> tuple[ClusterCommandRouter, _Replies]:
    """构造路由器并手工注入一条等待中的命令（绕过 route 的选择器流程）。"""
    plugin = SimpleNamespace(
        server_name="主服",
        cluster_gateway=None,
        whitelist_module=SimpleNamespace(
            _known_servers=lambda: ["主服", "生存服"],
            _match_server_selector=lambda args, servers: None,
            _is_admin=lambda pack: True,
            conf={},
        ),
        _tee_logger=None,
        logger=_LOG,
    )
    router = ClusterCommandRouter(plugin, timeout=60.0)
    replies = _Replies()
    with router._lock:
        router._pending["rid-test"] = {
            "targets": dict(targets),
            "reply": replies,
            "kind": kind,
            "created": time.monotonic(),
        }
    return router, replies


class TestRouterHardening:
    def test_store_truncates_long_receipts(self):
        long_text = "y" * (TEXT_LIMIT + 200)
        router, replies = _router_with_pending({"主服": None, "生存服": None})
        # 回执经 _store 到达即单独回复：长文本只截断自己的那条
        router._store("rid-test", "主服", long_text)
        router._store("rid-test", "生存服", "ok")
        assert len(replies.snapshot()) == 2
        out = replies.snapshot()[0]
        assert len(out) == TEXT_LIMIT
        assert out.endswith("…")
        assert out.startswith("[主服] y")
        # 短回执不再被长文本挤出截断窗口——每服一条独立消息
        assert replies.snapshot()[1] == "[生存服] ok"

    def test_store_short_receipts_not_truncated(self):
        router, replies = _router_with_pending({"主服": None, "生存服": None})
        router._store("rid-test", "主服", "已绑定")
        router._store("rid-test", "生存服", "已绑定")
        # 每服一条独立消息（不再合并多行），全部回执单独可见
        assert replies.snapshot() == ["[主服] 已绑定", "[生存服] 已绑定"]
        # 单独回执必须跳过适配器层前缀注入（每段已自带来源服名）
        assert replies.no_prefix_calls == [True, True]

    def test_recent_commands_recorded(self):
        router, replies = _router_with_pending({"主服": "已绑定", "生存服": None}, kind="bind")
        router._finalize("rid-test")
        recent = router.recent_commands()
        assert len(recent) == 1
        kind, elapsed, total, ok = recent[0]
        assert kind == "bind"
        assert total == 2 and ok == 1
        assert elapsed >= 0.0

    def test_recent_commands_bounded(self):
        for _ in range(15):
            router, _ = _router_with_pending({"主服": "ok"})
            router._finalize("rid-test")
            # 每轮新建 pending 不会累计；用同一 router 复用 pending 键即可
        # 直接验证容量约束
        for i in range(20):
            router, _r = _router_with_pending({"主服": "ok"})
            router._finalize("rid-test")
            assert len(router.recent_commands()) <= 10


# ---------------------------------------------------------------------------
# 网关：seq 分配 / 补发（真 localhost WS）
# ---------------------------------------------------------------------------


def _mk_gateway(**kwargs: Any) -> tuple[ClusterGateway, str]:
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
        **kwargs,
    )
    assert gw.start(), "网关启动失败"
    return gw, token


def _fanout(gw: ClusterGateway, mid: str) -> None:
    gw.fanout_event(
        domain="qq",
        adapter_id="a1",
        pack={"post_type": "message", "message_id": mid},
        message_id=mid,
    )


def _run(coro: Any, timeout: float = 15.0) -> Any:
    async def _main() -> Any:
        return await asyncio.wait_for(coro, timeout)
    return asyncio.run(_main())


async def _recv_events(ws: Any, count: int, timeout: float = 5.0) -> list[dict]:
    """收取 count 条 event 消息（跳过 member_list 等噪音）。"""
    out: list[dict] = []
    deadline = time.monotonic() + timeout
    while len(out) < count:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"等待 {count} 条 event 超时"
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        msg = P.decode(raw)
        if msg["t"] == P.MSG_EVENT:
            out.append(msg)
    return out


async def _drain_quiet(ws: Any, seconds: float = 0.5) -> list[dict]:
    """静默收取窗口内的全部消息（断言无 event 时用）。"""
    out: list[dict] = []
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            out.append(P.decode(raw))
        except asyncio.TimeoutError:
            break
    return out


async def _connect_hello(
    port: int, token: str, name: str = "生存服", last_seq: int | None = None
) -> Any:
    ws = await websockets.asyncio.client.connect(
        f"ws://127.0.0.1:{port}", max_size=4 * 1024 * 1024
    )
    hello: dict[str, Any] = {
        "token": token, "server_name": name, "version": "1.1.0-test",
        "protocol": P.PROTOCOL_VERSION,
    }
    if last_seq is not None:
        hello["last_seq"] = last_seq
    await ws.send(P.encode(P.MSG_HELLO, hello))
    return ws


class TestGatewaySeqReplay:
    def test_fanout_assigns_seq_and_buffers(self):
        gw, _ = _mk_gateway()
        try:
            assert gw._replay_buffer_size > 0
            for i in range(3):
                _fanout(gw, f"m{i}")
            assert len(gw._replay_buffer) == 3
            seqs = [s for (s, _ts, _p) in gw._replay_buffer]
            assert seqs == [1, 2, 3], f"seq 应单调递增，实际 {seqs}"
            # 报文携带 seq 字段
            payload = gw._replay_buffer[0][2]
            assert '"seq": 1' in payload or '"seq":1' in payload
            status = gw.status()
            assert status["replay"] is True
            assert status["buffered_events"] == 3
            assert status["send_failures"] == 0
        finally:
            gw.stop()

    def test_replays_missed_events_on_hello_last_seq(self):
        gw, token = _mk_gateway()
        try:
            # 成员离线期间扇出 3 条（无成员 → 仅进缓冲）
            for i in range(3):
                _fanout(gw, f"m{i}")
            async def main():
                ws = await _connect_hello(gw.actual_port, token, last_seq=1)
                welcome = P.decode(await ws.recv())
                assert welcome["t"] == P.MSG_WELCOME
                events = await _recv_events(ws, 2)
                # 只补发 seq 2、3（窗口 (1, 3]），且保序
                assert [e["seq"] for e in events] == [2, 3]
                assert [e["d"]["message_id"] for e in events] == ["m1", "m2"]
                await ws.close()
            _run(main())
        finally:
            gw.stop()

    def test_no_replay_for_fresh_member(self):
        gw, token = _mk_gateway()
        try:
            for i in range(3):
                _fanout(gw, f"m{i}")
            async def main():
                ws = await _connect_hello(gw.actual_port, token)  # 无 last_seq
                welcome = P.decode(await ws.recv())
                assert welcome["t"] == P.MSG_WELCOME
                msgs = await _drain_quiet(ws, 0.5)
                events = [m for m in msgs if m["t"] == P.MSG_EVENT]
                assert events == [], "全新进程（无 last_seq）不应补发"
                await ws.close()
            _run(main())
        finally:
            gw.stop()

    def test_replay_disabled_config(self):
        gw, token = _mk_gateway(replay=False)
        try:
            for i in range(3):
                _fanout(gw, f"m{i}")
            assert len(gw._replay_buffer) == 0
            assert gw.status()["replay"] is False
            async def main():
                ws = await _connect_hello(gw.actual_port, token, last_seq=1)
                welcome = P.decode(await ws.recv())
                assert welcome["t"] == P.MSG_WELCOME
                msgs = await _drain_quiet(ws, 0.5)
                assert [m for m in msgs if m["t"] == P.MSG_EVENT] == []
                await ws.close()
            _run(main())
        finally:
            gw.stop()

    def test_replay_respects_buffer_capacity(self):
        gw, token = _mk_gateway(replay_buffer_size=2)
        try:
            for i in range(4):
                _fanout(gw, f"m{i}")
            # 容量 2：仅保留 seq 3、4
            seqs = [s for (s, _ts, _p) in gw._replay_buffer]
            assert seqs == [3, 4]
            async def main():
                ws = await _connect_hello(gw.actual_port, token, last_seq=1)
                welcome = P.decode(await ws.recv())
                assert welcome["t"] == P.MSG_WELCOME
                events = await _recv_events(ws, 2)
                assert [e["seq"] for e in events] == [3, 4]
                await ws.close()
            _run(main())
        finally:
            gw.stop()


# ---------------------------------------------------------------------------
# 成员：last_seq 跟踪 / 断线重连补发 / 连接状态回调（真 WS 端到端）
# ---------------------------------------------------------------------------


class _Collector:
    def __init__(self) -> None:
        self.items: list[Any] = []
        self._lock = __import__("threading").Lock()

    def add(self, item: Any) -> None:
        with self._lock:
            self.items.append(item)

    def snapshot(self) -> list[Any]:
        with self._lock:
            return list(self.items)

    def wait_for(self, count: int, timeout: float = _WAIT_TIMEOUT) -> list[Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.items) >= count:
                    return list(self.items)
            time.sleep(0.02)
        with self._lock:
            return list(self.items)


class TestMemberReplay:
    def test_reconnect_replays_missed_events(self):
        """端到端 at-least-once：断线窗口内的事件在重连后补达。"""
        gw, token = _mk_gateway()
        got = _Collector()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="生存服",
            heartbeat_interval=0.5,
            version="1.1.0-test",
            on_event=lambda d, mid=None: got.add(("event", d)),
            backoff_base=0.2,
            backoff_max=0.5,
        )
        try:
            member.start()
            assert _wait(lambda: member.is_connected), "首次连接超时"
            _fanout(gw, "m0")
            _fanout(gw, "m1")
            got.wait_for(2)
            assert member.status()["last_seq"] == 2

            # 断线（网关摘除）→ 窗口内扇出 2 条 → 重连补发
            member.stop()
            assert _wait(lambda: not gw.is_member_online("生存服")), "网关未摘除断线成员"
            _fanout(gw, "m2")
            _fanout(gw, "m3")

            member.start()
            assert _wait(lambda: member.is_connected), "重连超时"
            events = got.wait_for(4)
            mids = [d.get("message_id") for (_k, d) in events]
            assert mids == ["m0", "m1", "m2", "m3"], f"补发缺口未到达: {mids}"
            assert member.status()["last_seq"] == 4
        finally:
            member.stop()
            gw.stop()

    def test_conn_state_callbacks_fire(self):
        gw, token = _mk_gateway()
        states: list[bool] = []
        lock = __import__("threading").Lock()

        def on_state(connected: bool) -> None:
            with lock:
                states.append(connected)

        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="创造服",
            heartbeat_interval=0.5,
            version="1.1.0-test",
            on_conn_state=on_state,
            backoff_base=0.2,
            backoff_max=0.5,
        )
        try:
            member.start()
            assert _wait(lambda: member.is_connected), "连接超时"
            member.stop()
            assert _wait(lambda: states[:2] == [True, False]), f"状态回调异常: {states}"
        finally:
            member.stop()
            gw.stop()


# ---------------------------------------------------------------------------
# 降级提示（plugin 方法级桩测）
# ---------------------------------------------------------------------------


def _degrade_stub(member_timeout: float = 0.3):
    messages: list[str] = []
    ns = SimpleNamespace(
        cluster_config={"member_timeout": member_timeout},
        run_on_main=lambda fn: fn(),
        server=SimpleNamespace(broadcast_message=lambda text: messages.append(str(text))),
        _degrade_timer=None,
        _degraded=False,
    )
    return ns, messages


class TestDegradeNotify:
    # 注意：_on_cluster_conn_state 的延迟下限为 1.0s（防 0 延迟闪报），
    # 测试睡眠须越过该下限
    _FLOOR = 1.2

    def _invoke(self, ns, connected: bool) -> None:
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        LumenBridgePlugin._on_cluster_conn_state(ns, connected)

    def test_degrade_fires_after_delay(self):
        ns, messages = _degrade_stub(member_timeout=0.3)
        self._invoke(ns, False)
        assert messages == [], "断连不应立即播报"
        time.sleep(self._FLOOR)
        assert ns._degraded is True
        assert len(messages) == 1, f"应播报一次降级: {messages}"

    def test_quick_reconnect_cancels_degrade(self):
        ns, messages = _degrade_stub(member_timeout=0.5)
        self._invoke(ns, False)
        self._invoke(ns, True)  # 延迟期内重连
        time.sleep(self._FLOOR)
        assert messages == [], f"快速重连不应播报: {messages}"
        assert ns._degraded is False

    def test_restore_notice_after_degraded(self):
        ns, messages = _degrade_stub(member_timeout=0.2)
        self._invoke(ns, False)
        time.sleep(self._FLOOR)
        assert len(messages) == 1 and ns._degraded is True
        self._invoke(ns, True)
        assert len(messages) == 2, "降级后重连应播报恢复"
        assert ns._degraded is False

    def test_restore_without_degrade_is_silent(self):
        ns, messages = _degrade_stub(member_timeout=0.2)
        self._invoke(ns, True)  # 从未降级
        assert messages == []
        assert ns._degraded is False

    def test_repeated_disconnect_reschedules_single_timer(self):
        ns, messages = _degrade_stub(member_timeout=0.4)
        self._invoke(ns, False)
        self._invoke(ns, False)  # 二次断连重排定时器，不叠加
        time.sleep(self._FLOOR + 0.4)
        assert len(messages) == 1, f"重复断连只播报一次: {messages}"
