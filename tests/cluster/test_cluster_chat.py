"""集群聊天链路测试（§2.4 流 2）：成员 outbound、主服 game_event 处理、跨服聊天注入、事件扇出标记。"""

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

from endstone_lumenbridge.cluster import ClusterGateway, ClusterMember, generate_token, hash_token
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

_LOG = logging.getLogger("chat-test")
_WAIT_TIMEOUT = 8.0


def _wait(cond, timeout: float = _WAIT_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


class _Logger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


class _RecordingAdapter:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, bool]] = []
        self.groups = [4321]

    def send_group_msg(self, gid: int, text: str, *, no_prefix: bool = False) -> None:
        self.sent.append((gid, text, no_prefix))


def _cs(
    *,
    member: Any = None,
    gateway: Any = None,
    cross_chat: bool = False,
    server_name: str = "主服",
    adapter: _RecordingAdapter | None = None,
) -> tuple[ChatSyncModule, SimpleNamespace]:
    adapter = adapter or _RecordingAdapter()
    plugin = SimpleNamespace(
        server_name=server_name,
        cluster_member=member,
        cluster_gateway=gateway,
        cross_server_chat_enabled=cross_chat,
        connections=None,
        adapter=adapter,
        run_on_main=lambda fn: fn(),
        server=SimpleNamespace(broadcast_message=lambda msg: adapter.sent.append(("BCAST", msg))),
        logger=_Logger(),
    )
    cs = object.__new__(ChatSyncModule)
    cs.plugin = plugin
    cs.logger = _Logger()
    cs.hub = adapter  # 无 connections 路径：hub.primary() 兼容单适配器
    return cs, plugin


class _MemberStub:
    def __init__(self) -> None:
        self.outbounds: list[dict] = []

    def submit_outbound(self, adapter_id: str, group, message: dict, mid: str,
                        reliable: bool = False) -> None:
        self.outbounds.append({"adapter_id": adapter_id, "group": group, "message": message, "mid": mid,
                               "reliable": reliable})


class TestMemberOutbound:
    def test_member_broadcast_submits_game_event(self):
        """成员 chat_sync._broadcast：全部游戏事件经 outbound 上行（主服发群）。"""
        member = _MemberStub()
        cs, _ = _cs(member=member)
        cs._broadcast("chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", "Steve", "hi")
        assert len(member.outbounds) == 1
        out = member.outbounds[0]
        assert out["message"]["kind"] == "game_event"
        assert out["message"]["enable_key"] == "chat_to_group_enable"
        assert out["message"]["fmt_key"] == "chat_to_group_format"
        assert out["message"]["args"] == ["Steve", "hi"]
        assert out["mid"]  # 幂等 mid

    def test_member_broadcast_does_not_touch_local_adapters(self):
        """成员角色：本地适配器不直接发群（由主服代发）。"""
        adapter = _RecordingAdapter()
        member = _MemberStub()
        cs, _ = _cs(member=member, adapter=adapter)
        cs._broadcast("chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", "Steve", "hi")
        assert adapter.sent == []

    def test_member_server_start_stop_use_reliable_outbound(self):
        """成员开关服播报走可靠外发（暂存冲刷），其余事件保持直发。"""
        member = _MemberStub()
        cs, _ = _cs(member=member)
        cs.on_server_start()
        cs.on_server_stop()
        cs.on_player_join("Steve")
        cs.on_player_chat("Steve", "hi")
        reliable_flags = [o["reliable"] for o in member.outbounds]
        assert reliable_flags == [True, True, False, False]
        assert member.outbounds[0]["message"]["enable_key"] == "server_start_to_group"
        assert member.outbounds[1]["message"]["enable_key"] == "server_stop_to_group"


class TestGatewayFanout:
    def test_local_chat_fans_out_cross_server(self):
        """主服聊天广播 + 跨服聊天开：broadcast_server_chat 扇出（source=本服）。"""
        adapter = _RecordingAdapter()
        sent: list[dict] = []
        gateway = SimpleNamespace(
            broadcast_server_chat=lambda **kw: (sent.append(kw), 1)[1]
        )
        cs, _ = _cs(gateway=gateway, cross_chat=True, server_name="主服", adapter=adapter)
        cs._broadcast("chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", "Steve", "hi")
        assert adapter.sent  # 本地发群
        assert len(sent) == 1
        assert sent[0]["source"] == "主服"
        assert sent[0]["sender"] == "Steve" and sent[0]["text"] == "hi"

    def test_local_chat_cross_disabled_no_fanout(self):
        """跨服聊天关：本地照常发群，不扇出。"""
        adapter = _RecordingAdapter()
        sent: list[dict] = []
        gateway = SimpleNamespace(broadcast_server_chat=lambda **kw: sent.append(kw))
        cs, _ = _cs(gateway=gateway, cross_chat=False, adapter=adapter)
        cs._broadcast("chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", "Steve", "hi")
        assert adapter.sent and sent == []

    def test_non_chat_event_no_cross_server_fanout(self):
        """进服等非聊天事件：不触发跨服扇出。"""
        adapter = _RecordingAdapter()
        sent: list[dict] = []
        gateway = SimpleNamespace(broadcast_server_chat=lambda **kw: sent.append(kw))
        cs, _ = _cs(gateway=gateway, cross_chat=True, adapter=adapter)
        cs._broadcast("join_to_group_enable", "join_format", "[玩家] %s 进服", "Steve")
        assert adapter.sent and sent == []


class TestHandleGameEvent:
    def test_member_game_event_broadcasts_local_only(self):
        """主服收成员非聊天事件：仅本地发群，不注入不扇出。"""
        adapter = _RecordingAdapter()
        injects: list[tuple] = []
        sent: list[dict] = []
        gateway = SimpleNamespace(broadcast_server_chat=lambda **kw: sent.append(kw))
        cs, _ = _cs(gateway=gateway, cross_chat=True, adapter=adapter)
        cs.inject_cross_server_chat = lambda *a: injects.append(a)
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "join_to_group_enable",
            "fmt_key": "join_format",
            "fallback": "[玩家] %s 进服",
            "args": ["Steve"],
        })
        assert adapter.sent and injects == [] and sent == []

    def test_member_chat_event_injects_and_excludes_source(self):
        """主服收成员聊天：本地发群 + 注入本服 + 扇出其余成员（exclude=来源）。"""
        adapter = _RecordingAdapter()
        injects: list[tuple] = []
        sent: list[dict] = []
        gateway = SimpleNamespace(broadcast_server_chat=lambda **kw: sent.append(kw))
        cs, _ = _cs(gateway=gateway, cross_chat=True, adapter=adapter)
        cs.inject_cross_server_chat = lambda s, u, t: injects.append((s, u, t))
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "chat_to_group_enable",
            "fmt_key": "chat_to_group_format",
            "fallback": "[玩家] %s: %s",
            "args": ["Alex", "大家好"],
        })
        assert adapter.sent
        assert injects == [("生存服", "Alex", "大家好")]
        assert len(sent) == 1 and sent[0]["exclude"] == "生存服"

    def test_member_chat_event_cross_disabled(self):
        """跨服聊天关：成员聊天只发群，不注入不扇出。"""
        adapter = _RecordingAdapter()
        injects: list[tuple] = []
        sent: list[dict] = []
        gateway = SimpleNamespace(broadcast_server_chat=lambda **kw: sent.append(kw))
        cs, _ = _cs(gateway=gateway, cross_chat=False, adapter=adapter)
        cs.inject_cross_server_chat = lambda *a: injects.append(a)
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "chat_to_group_enable",
            "fmt_key": "chat_to_group_format",
            "fallback": "[玩家] %s: %s",
            "args": ["Alex", "大家好"],
        })
        assert adapter.sent and injects == [] and sent == []


class TestInjectCrossServerChat:
    def test_inject_renders_and_broadcasts_on_main(self):
        """注入跨服聊天：server_chat_format 渲染 + 经 run_on_main 广播。"""
        broadcasted: list[str] = []
        plugin = SimpleNamespace(
            server=SimpleNamespace(broadcast_message=broadcasted.append),
            run_on_main=lambda fn: fn(),
        )
        cs = object.__new__(ChatSyncModule)
        cs.plugin = plugin
        cs.logger = _Logger()
        cs.inject_cross_server_chat("生存服", "Alex", "大家好")
        assert len(broadcasted) == 1
        line = broadcasted[0]
        assert "生存服" in line and "Alex" in line and "大家好" in line


class TestFanoutMarks:
    def _fake_plugin(self, fanouts: list) -> SimpleNamespace:
        gw = SimpleNamespace(fanout_event=lambda **kw: fanouts.append(kw))
        return SimpleNamespace(
            cluster_gateway=gw,
            hub=SimpleNamespace(),
            connections=SimpleNamespace(
                admin_key_set=lambda: frozenset({"ADMIN1"}),
                group_key_set=lambda: frozenset({"123456"}),
                parse_groups_loose=lambda v: [],
            ),
        )

    def test_fanout_marks_admin_and_cluster(self):
        """主服扇出包附 _lumen_admin / _lumen_cluster 标记。"""
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        fanouts: list[dict] = []
        p = self._fake_plugin(fanouts)
        pack = {
            "post_type": "message",
            "message_id": 42,
            "sender": {"user_id": "ADMIN1"},
            "domain": "qq",
        }
        LumenBridgePlugin._fanout_cluster_event(p, pack)
        assert len(fanouts) == 1
        sent_pack = fanouts[0]["pack"]
        assert sent_pack["_lumen_admin"] is True
        assert sent_pack["_lumen_cluster"] is True
        assert fanouts[0]["message_id"] == 42

    def test_fanout_marks_non_admin_false(self):
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        fanouts: list[dict] = []
        p = self._fake_plugin(fanouts)
        LumenBridgePlugin._fanout_cluster_event(p, {"post_type": "message", "sender": {"user_id": "USER1"}})
        assert fanouts[0]["pack"]["_lumen_admin"] is False

    def test_fanout_ignores_meta_event(self):
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        fanouts: list[dict] = []
        p = self._fake_plugin(fanouts)
        LumenBridgePlugin._fanout_cluster_event(p, {"post_type": "meta_event"})
        assert fanouts == []


class TestServerPrefix:
    """消息前置服名注入（chat.prefix_server_name 开关，A3）。

    语义：开关开 + 服名非空 → 每条外发 QQ 消息最前面注入 "[服名] "（同一行，空格分隔）；
    成员中继消息由主服注入来源服名，且不再叠加本服名（防双重前缀）。
    """

    def test_apply_server_prefix_str_and_segments(self):
        from endstone_lumenbridge.onebot.hub import apply_server_prefix
        assert apply_server_prefix("hello", "") == "hello"
        assert apply_server_prefix("hello", "[主服]\n") == "[主服]\nhello"
        segs = apply_server_prefix([{"type": "at", "data": {"qq": 1}}], "[主服]\n")
        assert segs[0] == {"type": "text", "data": {"text": "[主服]\n"}}
        assert segs[1] == {"type": "at", "data": {"qq": 1}}

    def test_build_server_prefix_respects_switch_and_name(self):
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        # SimpleNamespace 桩：server_name / server_prefix_enabled 直接走实例属性
        p = SimpleNamespace(server_name="主服", server_prefix_enabled=True)
        assert LumenBridgePlugin.build_server_prefix(p) == "[主服] "
        assert LumenBridgePlugin.build_server_prefix(p, "生存服") == "[生存服] "
        # 开关关闭 → 不注入
        p2 = SimpleNamespace(server_name="主服", server_prefix_enabled=False)
        assert LumenBridgePlugin.build_server_prefix(p2) == ""
        assert LumenBridgePlugin.build_server_prefix(p2, "生存服") == ""
        # 服名为空（单服未配置集群卡片服名）→ 不注入
        p3 = SimpleNamespace(server_name="", server_prefix_enabled=True)
        assert LumenBridgePlugin.build_server_prefix(p3) == ""

    def test_hub_forwards_no_prefix_flag_to_adapter(self):
        """前缀已下沉到适配器层：hub 只透传文本与 no_prefix，不再自行拼接。

        这是"子插件 reply() 无前缀、正则却有前缀"分叉的修复：所有出口
        （hub 门面 / dispatcher reply / 子插件 QClient / 集群中继）最终
        都经 adapter.send_*，前缀在那里唯一注入。
        """
        from endstone_lumenbridge.onebot.hub import AdapterHub

        adapter = _RecordingAdapter()
        hub = object.__new__(AdapterHub)
        hub.server_prefix = lambda: "[主服]\n"
        hub._route_by_group = lambda gid: [adapter]
        hub.send_group_msg(4321, "hi")
        assert adapter.sent == [(4321, "hi", False)]
        hub.send_group_msg(4321, "hi", no_prefix=True)
        assert adapter.sent[-1] == (4321, "hi", True)

    def test_real_adapter_applies_prefix_in_send(self):
        """真实适配器实例在 send_group_msg 内注入前缀（子插件/正则共同出口）。"""
        from endstone_lumenbridge.onebot.adapter import OneBotAdapter

        adapter = object.__new__(OneBotAdapter)
        adapter.server_prefix = lambda: "[2服]\n"
        captured = []
        adapter.send_pack = lambda pack: captured.append(pack["params"]["message"])
        adapter.send_group_msg(4321, "hi")
        # format_message 会把文本规范化为消息段数组：前缀即首段 text
        assert captured[-1][0]["data"]["text"] == "[2服]\nhi"
        adapter.send_group_msg(4321, "hi", no_prefix=True)
        assert captured[-1][0]["data"]["text"] == "hi"
        # 未装配提供器：原样发送
        adapter.server_prefix = None
        adapter.send_group_msg(4321, "raw")
        assert captured[-1][0]["data"]["text"] == "raw"

    def test_on_cluster_outbound_injects_member_name(self):
        """主服中继成员消息：注入来源服名且 no_prefix（不叠加本服名）。"""
        from endstone_lumenbridge.plugin import LumenBridgePlugin

        adapter = _RecordingAdapter()
        plugin = SimpleNamespace(
            hub=SimpleNamespace(
                send_group_msg=lambda g, m, **k: adapter.send_group_msg(g, m),
                send_private_msg=lambda u, m, **k: adapter.send_group_msg(u, m),
            ),
            chat_sync_module=None,
            build_server_prefix=lambda server_name=None: f"[{server_name}]\n" if server_name else "",
        )
        LumenBridgePlugin._on_cluster_outbound(plugin, "生存服", {
            "kind": "msg", "group": 4321, "message": "查服结果",
        }, "mid-x")
        assert adapter.sent == [(4321, "[生存服]\n查服结果", False)]

    def test_broadcast_local_prefixes_own_server_name(self):
        adapter = _RecordingAdapter()
        cs, plugin = _cs(adapter=adapter)
        plugin.build_server_prefix = lambda server_name=None: "[主服] "
        cs._broadcast("join_to_group_enable", "join_format", "[玩家] %s 进服", "Steve")
        assert adapter.sent and adapter.sent[0][1].startswith("[主服] ")
        assert adapter.sent[0][2] is True  # 前缀已在 chat_sync 注入，禁用适配器重复注入

    def test_member_game_event_prefixes_source_name(self):
        """成员上报的游戏事件发群时注入成员服名（不是主服名）。"""
        adapter = _RecordingAdapter()
        cs, plugin = _cs(adapter=adapter)
        plugin.build_server_prefix = lambda server_name=None: f"[{server_name}] " if server_name else ""
        cs.handle_cluster_game_event("生存服", {
            "enable_key": "join_to_group_enable",
            "fmt_key": "join_format",
            "fallback": "[玩家] %s 进服",
            "args": ["Steve"],
        })
        assert adapter.sent and adapter.sent[0][1].startswith("[生存服] ")

    def test_prefix_disabled_no_injection(self):
        adapter = _RecordingAdapter()
        cs, plugin = _cs(adapter=adapter)
        plugin.build_server_prefix = lambda server_name=None: ""
        cs._broadcast("join_to_group_enable", "join_format", "[玩家] %s 进服", "Steve")
        assert adapter.sent == [(4321, "[玩家] Steve 进服", True)]

    def test_server_start_single_bracket(self):
        """多服开服通知：通用 [服务器] 标签被具体服名替代，只显示一个括号、同一行。"""
        adapter = _RecordingAdapter()
        cs, plugin = _cs(adapter=adapter)
        plugin.build_server_prefix = lambda server_name=None: "[生存服] "
        cs._broadcast("server_start_to_group", "server_start_format", "[服务器] 已启动")
        assert adapter.sent and adapter.sent[0][1] == "[生存服] 已启动"
        assert "\n" not in adapter.sent[0][1]

    def test_player_chat_prefix_same_line(self):
        """玩家发言：服名前缀在最前且不换行。"""
        adapter = _RecordingAdapter()
        cs, plugin = _cs(adapter=adapter)
        plugin.build_server_prefix = lambda server_name=None: "[生存服] "
        cs._broadcast("chat_to_group_enable", "chat_to_group_format", "[玩家] %s: %s", "Steve", "hi")
        assert adapter.sent and adapter.sent[0][1] == "[生存服] [玩家] Steve: hi"
        assert "\n" not in adapter.sent[0][1]


class TestRealWsOutbound:
    """真 WS：成员 game_event outbound → 网关收 MSG_OUTBOUND 载荷。"""

    def test_game_event_outbound_reaches_gateway(self):
        token = generate_token()
        got: list[tuple[str, dict, Any]] = []
        ready = threading.Event()

        gw = ClusterGateway(
            _LOG,
            host="127.0.0.1",
            port=0,
            token_sha256=hash_token(token),
            server_name="主服",
            heartbeat_interval=0.5,
            member_timeout=30.0,
            version="1.1.0-test",
            handlers={P.MSG_OUTBOUND: lambda server, d, mid: (got.append((server, d, mid)), ready.set())[1]},
        )
        assert gw.start()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}",
            token=token,
            server_name="生存服",
            heartbeat_interval=0.5,
            version="1.1.0-test",
            backoff_base=0.2,
            backoff_max=0.5,
        )
        try:
            member.start()
            assert _wait(lambda: member.is_connected), "成员握手超时"
            member.submit_outbound(
                adapter_id="",
                group=None,
                message={
                    "kind": "game_event",
                    "enable_key": "chat_to_group_enable",
                    "fmt_key": "chat_to_group_format",
                    "fallback": "[玩家] %s: %s",
                    "args": ["Steve", "hello"],
                },
                mid="mid-chat-1",
            )
            assert _wait(lambda: bool(got)), "outbound 未到达网关"
            server, d, mid = got[0]
            message = d["message"]  # 网关侧包装：{adapter_id, group, message}
            assert server == "生存服"
            assert message["kind"] == "game_event"
            assert message["enable_key"] == "chat_to_group_enable"
            assert mid == "mid-chat-1"
        finally:
            member.stop()
            gw.stop()
