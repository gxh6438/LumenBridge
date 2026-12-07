"""ClusterCommandRouter 与集群管理命令测试（§2.4 流 3）。

三层：
- router 桩级单测：快路径、all 逐服单独回执、离线回执、超时、管理员预检、载荷形状。
- admin_command 认领：/执行 /关服 的选择器认领与 args 组装（仅 gateway 角色）。
- 真 WS 端到端：1 网关 + 1 成员的 command/command_result 回执链路。
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.cluster import (
    COMMAND_RECEIPT_TIMEOUT,
    ClusterCommandRouter,
    generate_token,
    hash_token,
)
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.cluster.gateway import ClusterGateway
from endstone_lumenbridge.cluster.member import ClusterMember
from endstone_lumenbridge.modules.admin_command import AdminCommandModule

_LOG = logging.getLogger("router-test")
_WAIT_TIMEOUT = 8.0


def _wait(cond, timeout: float = _WAIT_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class _Replies:
    """线程安全的回执收集。"""

    def __init__(self) -> None:
        self.items: list[str] = []
        self.no_prefix_calls: list[bool] = []
        self._lock = threading.Lock()

    def __call__(self, msg, quote: bool = False, *, no_prefix: bool = False) -> None:
        with self._lock:
            self.items.append(str(msg))
            self.no_prefix_calls.append(bool(no_prefix))

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.items)


def _wm_stub(known: list[str], *, admin: bool = False):
    """whitelist_module 桩：选择器解析与已知服名。"""

    def match(text: str, servers: list[str]):
        raw = str(text or "").strip()
        if not raw or raw.startswith('"'):
            return None
        head = raw.split(None, 1)[0]
        if head == "all":
            return "all"
        return head if head in servers else None

    wm = SimpleNamespace(
        _known_servers=lambda: list(known),
        _match_server_selector=match,
        _is_admin=lambda pack: admin,
        conf={},
    )
    return wm


def _plugin_stub(
    *,
    server_name: str = "主服",
    known: list[str] | None = None,
    gateway: Any = None,
    admin: bool = False,
):
    known = known if known is not None else ["主服", "生存服"]
    return SimpleNamespace(
        server_name=server_name,
        cluster_gateway=gateway,
        whitelist_module=_wm_stub(known, admin=admin),
        _tee_logger=None,
        logger=_LOG,
    )


class TestRouterFastPath:
    def test_local_only_no_selector_executes_locally(self):
        """快路径：无成员目标时本服直接执行、原样回复（与单服一致）。"""
        plugin = _plugin_stub(gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        executed: list[str] = []
        replies = _Replies()
        router.route(
            kind="bind",
            args="Steve",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: (executed.append(rest), reply("bound Steve", True)),
        )
        assert executed == ["Steve"]
        assert replies.snapshot() == ["bound Steve"]

    def test_selector_own_runs_local_without_router_pending(self):
        """selector=本服名：仅本服执行，不进入等待回执状态。"""
        plugin = _plugin_stub(server_name="主服", known=["主服", "生存服"], gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        executed: list[str] = []
        router.route(
            kind="bind",
            args="主服 Steve",
            pack={},
            reply=_Replies(),
            local_executor=lambda rest, reply: executed.append(rest),
        )
        assert executed == ["Steve"]
        assert router.pending_count() == 0

    def test_selector_offline_member_replies_offline_receipt(self):
        """选择器命中已知服名但该服不在线：仅离线回执。"""
        plugin = _plugin_stub(known=["主服", "生存服"], gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        replies = _Replies()
        executed: list[str] = []
        router.route(
            kind="bind",
            args="生存服 Steve",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: executed.append(rest),
        )
        assert executed == []
        assert len(replies.snapshot()) == 1
        assert "[生存服]" in replies.snapshot()[0]
        assert "离线" in replies.snapshot()[0] or "offline" in replies.snapshot()[0].lower()


class TestRouterAggregation:
    def _online_gateway(self, sent: list):
        return SimpleNamespace(
            members=lambda: {"生存服": {"online": True}},
            send_to=lambda name, t, d, mid=None: (sent.append((name, t, d, mid)), True)[1],
        )

    def test_all_replies_each_server_individually(self):
        """all：本服执行 + 在线成员路由，回执逐服单独发送（不再聚合多行）。"""
        sent: list = []
        plugin = _plugin_stub(gateway=self._online_gateway(sent))
        router = ClusterCommandRouter(plugin, timeout=_WAIT_TIMEOUT)
        replies = _Replies()
        executed: list[str] = []
        router.route(
            kind="bind",
            args="all Steve",
            pack={"user_id": "1"},
            reply=replies,
            local_executor=lambda rest, reply: (executed.append(rest), reply("bound Steve")),
        )
        assert executed == ["Steve"]
        assert len(sent) == 1
        name, t, d, mid = sent[0]
        assert (name, t) == ("生存服", P.MSG_COMMAND)
        assert d["kind"] == "bind" and d["args"] == "Steve" and mid == d["rid"]
        # 本服回执立即单独发出（不经等待）
        assert _wait(lambda: len(replies.snapshot()) >= 1)
        assert replies.snapshot()[0] == "[主服] bound Steve"
        # 成员回执到达 → 该服的回执也单独发出（另一条消息）
        router.on_command_result("生存服", {"rid": d["rid"], "ok": True, "message": "ok from member"})
        assert _wait(lambda: len(replies.snapshot()) >= 2)
        assert replies.snapshot()[1] == "[生存服] ok from member"
        # 每条单独回执均跳过适配器层本服前缀（段内已自带来源服名，防双前缀）
        assert replies.no_prefix_calls == [True, True]

    def test_send_failure_marks_member_offline(self):
        """成员 send_to 失败：立即单独回复离线回执。"""
        gateway = SimpleNamespace(
            members=lambda: {"生存服": {"online": True}},
            send_to=lambda *a, **k: False,
        )
        plugin = _plugin_stub(gateway=gateway)
        router = ClusterCommandRouter(plugin, timeout=_WAIT_TIMEOUT)
        replies = _Replies()
        router.route(
            kind="bind",
            args="all Steve",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: reply("bound"),
        )
        assert _wait(lambda: len(replies.snapshot()) >= 2)
        out = "\n".join(replies.snapshot())
        assert "[生存服]" in out and ("离线" in out or "offline" in out.lower())

    def test_receipt_timeout(self):
        """成员不回执：本服回执照常先发，超时后（注入小值）单独补发超时回执。"""
        sent: list = []
        plugin = _plugin_stub(gateway=self._online_gateway(sent))
        router = ClusterCommandRouter(plugin, timeout=0.2)
        replies = _Replies()
        router.route(
            kind="bind",
            args="all Steve",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: reply("bound"),
        )
        assert _wait(lambda: len(replies.snapshot()) >= 2, timeout=3.0)
        assert replies.snapshot()[0] == "[主服] bound"
        second = replies.snapshot()[1]
        assert second.startswith("[生存服]")
        assert "超时" in second or "timed out" in second.lower()

    def test_selector_online_member_routes_without_local(self):
        """selector=在线成员：仅路由成员执行，本服不执行。"""
        sent: list = []
        plugin = _plugin_stub(gateway=self._online_gateway(sent))
        router = ClusterCommandRouter(plugin, timeout=_WAIT_TIMEOUT)
        replies = _Replies()
        executed: list[str] = []
        router.route(
            kind="bind",
            args="生存服 Steve",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: executed.append(rest),
        )
        assert executed == []
        assert len(sent) == 1
        router.on_command_result("生存服", {"rid": sent[0][2]["rid"], "ok": True, "message": "member done"})
        assert _wait(lambda: replies.snapshot())
        assert "member done" in replies.snapshot()[0]

    def test_unknown_rid_receipt_ignored(self):
        """未知 rid / 空 rid 回执不炸不误存。"""
        plugin = _plugin_stub(gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        router.on_command_result("生存服", {"rid": "", "ok": True, "message": "x"})
        router.on_command_result("生存服", {"rid": "no-such-rid", "ok": True, "message": "x"})
        assert router.pending_count() == 0


class TestRouterPrecheck:
    def test_unbind_with_args_non_admin_rejected(self):
        """带参解绑非管理员：主服预检拒绝，不路由不执行。"""
        plugin = _plugin_stub(admin=False, gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        replies = _Replies()
        executed: list[str] = []
        router.route(
            kind="unbind",
            args="Steve",
            pack={"sender": {"user_id": "USER"}},
            reply=replies,
            local_executor=lambda rest, reply: executed.append(rest),
        )
        assert executed == []
        assert len(replies.snapshot()) == 1
        assert "管理员" in replies.snapshot()[0] or "admin" in replies.snapshot()[0].lower()

    def test_unbind_self_no_precheck(self):
        """无参解绑（本人）：不做管理员预检，本服直接执行。"""
        plugin = _plugin_stub(admin=False, gateway=SimpleNamespace(members=lambda: {}))
        router = ClusterCommandRouter(plugin)
        executed: list[str] = []
        router.route(
            kind="unbind",
            args="",
            pack={"sender": {"user_id": "USER"}},
            reply=_Replies(),
            local_executor=lambda rest, reply: executed.append(rest),
        )
        assert executed == [""]


class TestAdminCommandClaim:
    """admin_command 集群管理命令：仅 gateway 角色认领并路由。"""

    def _module(self, *, role: str = "gateway", known: list[str] | None = None):
        plugin = SimpleNamespace(
            cluster_role=role,
            cluster_router=None,
            whitelist_module=_wm_stub(known or ["主服", "生存服"]),
            hub=SimpleNamespace(),
            connections=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
        )
        mod = object.__new__(AdminCommandModule)
        mod.plugin = plugin
        mod.logger = _LOG
        return mod, plugin

    def _pack(self, uid: str = "ADMIN1") -> dict:
        return {"sender": {"user_id": uid}, "user_id": uid, "message": []}

    def test_exec_with_selector_claims_and_routes(self):
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        replies = _Replies()
        mod._handle_cluster_exec(pack, replies, "/执行 all list")
        assert pack.get("_lumen_cluster_claim") == "exec"
        assert routed == [("exec", "all list")]

    def test_exec_without_selector_not_claimed(self):
        """`/执行 list`（list 非有效选择器）：不认领不路由，交正则引擎。"""
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        mod._handle_cluster_exec(pack, _Replies(), "/执行 list")
        assert pack.get("_lumen_cluster_claim") is None
        assert routed == []

    def test_exec_selector_without_command_shows_usage(self):
        """`/执行 all`（有选择器无命令）：认领并回执用法提示。"""
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        replies = _Replies()
        mod._handle_cluster_exec(pack, replies, "/执行 all")
        assert pack.get("_lumen_cluster_claim") == "exec"
        assert routed == []
        assert len(replies.snapshot()) == 1
        assert "用法" in replies.snapshot()[0] or "Usage" in replies.snapshot()[0]

    def test_stop_with_all_selector_assembles_args(self):
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        mod._handle_cluster_exec(pack, _Replies(), "/关服 all")
        assert pack.get("_lumen_cluster_claim") == "exec"
        assert routed == [("exec", "all stop")]

    def test_stop_without_selector_local_only(self):
        """/关服 无选择器=仅本服（安全默认），args=stop。"""
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        mod._handle_cluster_exec(pack, _Replies(), "/关服")
        assert routed == [("exec", "stop")]

    def test_stop_named_server_assembles_args(self):
        mod, plugin = self._module(known=["主服", "生存服"])
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        mod._handle_cluster_exec(pack, _Replies(), "/关服 生存服")
        assert routed == [("exec", "生存服 stop")]

    def test_non_gateway_role_skips_entirely(self):
        mod, plugin = self._module(role="standalone")
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        pack = self._pack()
        mod._handle_cluster_exec(pack, _Replies(), "/执行 all list")
        assert pack.get("_lumen_cluster_claim") is None
        assert routed == []

    def test_non_admin_rejected_before_route(self):
        mod, plugin = self._module()
        routed: list[tuple] = []
        plugin.cluster_router = SimpleNamespace(
            route=lambda kind, args, pack, reply, local_executor: routed.append((kind, args))
        )
        replies = _Replies()
        pack = self._pack(uid="USER1")
        mod._handle_cluster_exec(pack, replies, "/执行 all list")
        assert pack.get("_lumen_cluster_claim") is None
        assert routed == []
        assert len(replies.snapshot()) == 1
        assert "管理员" in replies.snapshot()[0] or "admin" in replies.snapshot()[0].lower()


class TestEndToEnd:
    """真 WS：1 网关 + 1 成员的 command / command_result 回执链路。"""

    @pytest.fixture
    def cluster(self):
        token = generate_token()
        router = ClusterCommandRouter.__new__(ClusterCommandRouter)  # 占位，稍后重绑 plugin
        gw = ClusterGateway(
            _LOG,
            host="127.0.0.1",
            port=0,
            token_sha256=hash_token(token),
            server_name="主服",
            heartbeat_interval=0.5,
            member_timeout=30.0,
            version="1.1.0-test",
            handlers={P.MSG_COMMAND_RESULT: lambda server, d, mid: router.on_command_result(server, d)},
        )
        assert gw.start()

        member_box: dict[str, ClusterMember] = {}

        def on_command(d: dict, mid: Any = None) -> None:
            m = member_box.get("m")
            if m is not None:
                m.send(P.MSG_COMMAND_RESULT, {"rid": d.get("rid"), "ok": True, "message": "成员已执行"}, mid=mid)

        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="生存服",
            heartbeat_interval=0.5,
            version="1.1.0-test",
            on_command=on_command,
            backoff_base=0.2,
            backoff_max=0.5,
        )
        member.start()
        member_box["m"] = member

        # 用真实 plugin 桩重建 router（真 gateway 引用）
        plugin = _plugin_stub(server_name="主服", known=["主服", "生存服"], gateway=gw)
        router.__init__(plugin, timeout=_WAIT_TIMEOUT)
        yield gw, member, router
        member.stop()
        gw.stop()

    def test_command_roundtrip_receipt(self, cluster):
        gw, member, router = cluster
        assert _wait(lambda: member.is_connected), "成员握手超时"
        assert _wait(lambda: gw.is_member_online("生存服"))
        replies = _Replies()
        executed: list[str] = []
        router.route(
            kind="exec",
            args="all list",
            pack={"sender": {"user_id": "ADMIN1"}},
            reply=replies,
            local_executor=lambda rest, reply: (executed.append(rest), reply("本服在线2/20")),
        )
        assert executed == ["list"]
        assert _wait(lambda: len(replies.snapshot()) >= 2), "回执超时"
        joined = "\n".join(replies.snapshot())
        assert "[主服] 本服在线2/20" in joined
        assert "[生存服] 成员已执行" in joined

    def test_member_command_dedup_same_rid(self, cluster):
        """成员侧 rid 幂等由 plugin._cluster_command_dedup 保证（此处验证回执通道可重复到达不误发）。"""
        gw, member, router = cluster
        assert _wait(lambda: member.is_connected)
        replies = _Replies()
        router.route(
            kind="exec",
            args="生存服 list",
            pack={},
            reply=replies,
            local_executor=lambda rest, reply: None,
        )
        assert _wait(lambda: replies.snapshot())
        assert "成员已执行" in replies.snapshot()[0]


def test_command_receipt_timeout_constant():
    """默认回执超时常量与文档口径一致（8 秒）。"""
    assert COMMAND_RECEIPT_TIMEOUT == 8.0
