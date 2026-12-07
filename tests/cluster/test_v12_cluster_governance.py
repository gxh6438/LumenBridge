"""v1.2 多服治理回归测试：管理员判定数据源、群白名单透传、节点级 RPC、群路由、sync 迁移。

这些用例覆盖本轮修复的真实故障链（此前测试用 SimpleNamespace 桩伪造 hub
上的 admin_key_set，掩盖了"把 ConnectionManager 方法错挂到 hub 上"的缺陷）。
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from endstone_lumenbridge.onebot.hub import AdapterHub


# ---------------------------------------------------------------------------
# #8 / #3：AdapterHub 不再把未知属性广播成 OneBot 动作
# ---------------------------------------------------------------------------

def _bare_hub() -> AdapterHub:
    hub = AdapterHub.__new__(AdapterHub)
    hub._lock = threading.Lock()
    hub._adapters = {}
    hub.server_prefix = None
    return hub


def test_hub_rejects_non_onebot_attribute() -> None:
    """admin_key_set 这类管理器方法必须直接 AttributeError，不能广播成协议动作。"""
    hub = _bare_hub()
    with pytest.raises(AttributeError):
        hub.admin_key_set()


def test_hub_still_proxies_onebot_action_names() -> None:
    """合法 OneBot 动作命名仍走代理（不破坏既有适配器广播语义）。"""
    hub = _bare_hub()
    called: list[tuple[str, int]] = []

    class _A:
        is_connected = True

        def send_forward_msg(self, payload: int) -> None:
            called.append(("send_forward_msg", payload))

    hub._adapters = {"a": _A()}  # type: ignore[assignment]
    hub.send_forward_msg(7)
    assert called == [("send_forward_msg", 7)]


def test_group_allowed_trusts_gateway_fanout_decision() -> None:
    """成员不连 QQ：本地群列表必然与主服不一致，必须采信扇出包的判定。"""
    from endstone_lumenbridge.plugin import LumenBridgePlugin

    plugin = SimpleNamespace(
        connections=SimpleNamespace(
            admin_key_set=lambda: frozenset(),
            group_key_set=lambda: frozenset(),      # 成员本地无任何群
            parse_groups_loose=lambda v: [],
        ),
    )
    pack = {"group_id": "G1", "_lumen_cluster": True, "_lumen_group_allowed": True}
    assert LumenBridgePlugin.group_allowed(plugin, pack) is True
    pack["_lumen_group_allowed"] = False
    assert LumenBridgePlugin.group_allowed(plugin, pack) is False


# ---------------------------------------------------------------------------
# #7：QQ 群路由解析
# ---------------------------------------------------------------------------

def _cs_with_routing(routing: dict) -> SimpleNamespace:
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    return SimpleNamespace(
        plugin=SimpleNamespace(
            connections=SimpleNamespace(cluster_routing=lambda: routing),
        ),
        logger=SimpleNamespace(warning=lambda *a, **k: None),
        _routed_groups=ChatSyncModule._routed_groups.__get__(None, ChatSyncModule),
    )


def test_routing_by_server_and_default() -> None:
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    cs = SimpleNamespace(
        plugin=SimpleNamespace(
            connections=SimpleNamespace(
                cluster_routing=lambda: {
                    "by_server": {"1服": ["111", "222"], "2服": ["222"]},
                    "default_groups": ["999"],
                }
            )
        )
    )
    resolve = ChatSyncModule._routed_groups.__get__(cs, ChatSyncModule)
    assert resolve("1服") == ["111", "222"]
    assert resolve("2服") == ["222"]
    assert resolve("3服") == ["999"]      # 未列出 → 默认目标
    assert resolve("") == ["999"]


def test_routing_absent_means_all_groups() -> None:
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    cs = SimpleNamespace(
        plugin=SimpleNamespace(connections=SimpleNamespace(cluster_routing=lambda: {})),
    )
    resolve = ChatSyncModule._routed_groups.__get__(cs, ChatSyncModule)
    assert resolve("1服") is None         # None = 不路由，发往全部群（旧行为）


def test_routing_sends_even_if_adapter_groups_empty() -> None:
    """QQ 官方域群列表异步发现，启动早期为空；路由目标不得因此被丢弃。"""
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    sent: list[tuple[str, str]] = []

    class _A:
        groups: list[str] = []

        def send_group_msg(self, gid: str, line: str, *, no_prefix: bool = False) -> None:
            sent.append((gid, line))

    adapter = _A()
    cs = SimpleNamespace(
        plugin=SimpleNamespace(
            server_name="1服",
            connections=SimpleNamespace(
                cluster_routing=lambda: {"by_server": {"1服": ["111", "222"]}},
                adapters_view=lambda: [{"id": "qq", "enabled": True}],
            ),
            build_server_prefix=lambda: "",
        ),
        hub=SimpleNamespace(get=lambda _id: adapter),
        logger=SimpleNamespace(warning=lambda *a, **k: None),
        _sync_config=lambda: {"chat_to_group_enable": True, "chat_to_group_format": "%s"},
    )
    cs._routed_groups = ChatSyncModule._routed_groups.__get__(cs, ChatSyncModule)
    cs._route_fallback = ChatSyncModule._route_fallback
    cs._route_owned = ChatSyncModule._route_owned
    ChatSyncModule._broadcast_local(
        cs, "chat_to_group_enable", "chat_to_group_format", "%s", "hello", prefix=""
    )
    assert sent == [("111", "hello"), ("222", "hello")]


def test_routing_skips_groups_owned_by_other_adapter() -> None:
    """同一群号被某适配器声明时，兜底适配器不重复发送。"""
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    sent: list[tuple[str, str, str]] = []

    class _A:
        def __init__(self, name: str, groups: list[str]) -> None:
            self.name = name
            self.groups = groups

        def send_group_msg(self, gid: str, line: str, *, no_prefix: bool = False) -> None:
            sent.append((self.name, gid, line))

    a1 = _A("a1", [])
    a2 = _A("a2", ["111"])
    cs = SimpleNamespace(
        plugin=SimpleNamespace(
            server_name="1服",
            connections=SimpleNamespace(
                cluster_routing=lambda: {"by_server": {"1服": ["111", "222"]}},
                adapters_view=lambda: [{"id": "a1", "enabled": True}, {"id": "a2", "enabled": True}],
            ),
            build_server_prefix=lambda: "",
        ),
        hub=SimpleNamespace(get=lambda i: {"a1": a1, "a2": a2}[i]),
        logger=SimpleNamespace(warning=lambda *a, **k: None),
        _sync_config=lambda: {"chat_to_group_enable": True, "chat_to_group_format": "%s"},
    )
    cs._routed_groups = ChatSyncModule._routed_groups.__get__(cs, ChatSyncModule)
    cs._route_fallback = ChatSyncModule._route_fallback
    cs._route_owned = ChatSyncModule._route_owned
    ChatSyncModule._broadcast_local(
        cs, "chat_to_group_enable", "chat_to_group_format", "%s", "hi", prefix=""
    )
    assert ("a2", "111", "hi") in sent          # 声明者发送
    assert ("a1", "222", "hi") in sent          # 无主目标由兜底发送
    assert ("a1", "111", "hi") not in sent      # 不重复


# ---------------------------------------------------------------------------
# #1a：节点级 RPC（node.cluster.update 白名单 / node.info.get 脱敏）
# ---------------------------------------------------------------------------

def _rpc_plugin() -> SimpleNamespace:
    card = {
        "id": "cluster_default",
        "type": "cluster",
        "role": "member",
        "server_name": "2服",
        "token": "deadbeef" * 8,
        "sync": {"chat_to_group_enable": True},
    }
    updates: list[tuple[str, dict]] = []

    connections = SimpleNamespace(
        cluster_card=lambda: card,
        adapters_view=lambda: [card, {"id": "ws", "type": "websocket", "enabled": False}],
        update=lambda aid, patch: updates.append((aid, patch)),
    )
    hub = SimpleNamespace(status=lambda: [{"id": "ws", "connected": False}])
    return SimpleNamespace(
        connections=connections,
        hub=hub,
        cluster_role="member",
        server_name="2服",
        updates=updates,
    )


def _call(plugin: SimpleNamespace, kind: str, payload: dict) -> dict:
    from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler

    out: list[dict] = []
    done = threading.Event()

    def reply(res: dict) -> None:
        out.append(res)
        done.set()

    MemberRpcHandler(plugin).handle(kind, payload, reply)
    done.wait(5)
    assert out, f"no reply for {kind}"
    return out[0]


def test_node_info_masks_token_and_hides_credentials() -> None:
    plugin = _rpc_plugin()
    res = _call(plugin, "node.info.get", {})
    assert res["ok"] is True
    assert res["cluster"]["token"] == "******"
    assert res["cluster"]["sync"] == {"chat_to_group_enable": True}
    # 适配器只回状态摘要，不带 sync/token 等配置
    adapter = [a for a in res["adapters"] if a["id"] == "ws"][0]
    assert set(adapter) == {"id", "name", "type", "enabled", "connected", "managed_by_gateway"}


def test_node_cluster_update_allows_sync_only() -> None:
    plugin = _rpc_plugin()
    ok = _call(plugin, "node.cluster.update", {"patch": {"sync": {"chat_to_group_enable": False}}})
    assert ok["ok"] is True
    assert plugin.updates == [("cluster_default", {"sync": {"chat_to_group_enable": False}})]


@pytest.mark.parametrize("key", ["role", "token", "listen", "gateway_url", "server_name"])
def test_node_cluster_update_rejects_identity_fields(key: str) -> None:
    plugin = _rpc_plugin()
    res = _call(plugin, "node.cluster.update", {"patch": {key: "x"}})
    assert res["ok"] is False and res["reason"] == "forbidden_keys"
    assert plugin.updates == []


def test_node_cluster_update_rejects_empty_patch() -> None:
    plugin = _rpc_plugin()
    res = _call(plugin, "node.cluster.update", {"patch": {}})
    assert res["ok"] is False and res["reason"] == "bad_request"


# ---------------------------------------------------------------------------
# 真实对象契约：用真实 ConnectionManager 跑 node RPC（防"桩方法名对不上"）
# ---------------------------------------------------------------------------

def _real_plugin(tmp_path) -> SimpleNamespace:
    from endstone_lumenbridge.connections import ConnectionManager

    log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    mgr = ConnectionManager(tmp_path, log)
    mgr.load()
    return SimpleNamespace(
        connections=mgr,
        hub=SimpleNamespace(status=lambda: []),
        cluster_role="member",
        server_name="2服",
    )


def test_real_manager_node_info_get(tmp_path) -> None:
    plugin = _real_plugin(tmp_path)
    cid = plugin.connections.cluster_card()["id"]
    plugin.connections.update(cid, {"token": "s3cret-token"})
    res = _call(plugin, "node.info.get", {})
    assert res["ok"] is True
    card = res["cluster"]
    assert card["id"] == cid
    assert card["token"] == "******"                   # 真 token 不外泄
    # 适配器摘要来自真实 connections.adapters_view()
    assert res["adapters"] and all("token" not in a for a in res["adapters"])


def test_real_manager_node_cluster_update_persists_sync(tmp_path) -> None:
    plugin = _real_plugin(tmp_path)
    res = _call(plugin, "node.cluster.update", {"patch": {"sync": {"chat_to_group_enable": False}}})
    assert res["ok"] is True
    assert plugin.connections.cluster_card()["sync"]["chat_to_group_enable"] is False

    # 重新加载仍生效（真实落盘）
    from endstone_lumenbridge.connections import ConnectionManager

    log = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    again = ConnectionManager(tmp_path, log)
    again.load()
    assert again.cluster_card()["sync"]["chat_to_group_enable"] is False


def test_real_manager_node_update_blocks_identity(tmp_path) -> None:
    plugin = _real_plugin(tmp_path)
    before = plugin.connections.cluster_card()["token"]
    res = _call(plugin, "node.cluster.update", {"patch": {"token": "hijack", "sync": {}}})
    assert res["ok"] is False
    assert plugin.connections.cluster_card()["token"] == before


# ---------------------------------------------------------------------------
# #6：sync 从 QQ 适配器卡片迁移到集群卡片
# ---------------------------------------------------------------------------

def _mgr(tmp_path):
    from endstone_lumenbridge.connections import ConnectionManager

    logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)
    return ConnectionManager(tmp_path, logger)


def test_sync_migrates_from_qq_card_to_cluster(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    custom = {"chat_to_server_enable": False, "chat_to_group_enable": True, "max_message_length": 128}
    for a in mgr.adapters:
        if a.get("type") == "websocket":
            a["sync"] = dict(custom)
    mgr._migrate_sync_to_cluster()
    cluster = mgr.cluster_card()
    assert cluster["sync"]["chat_to_server_enable"] is False
    assert cluster["sync"]["max_message_length"] == 128


def test_sync_migration_idempotent_when_cluster_edited(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    cluster = mgr.cluster_card()
    cluster["sync"]["max_message_length"] = 200
    for a in mgr.adapters:
        if a.get("type") == "websocket":
            a["sync"]["max_message_length"] = 128
    mgr._migrate_sync_to_cluster()
    assert mgr.cluster_card()["sync"]["max_message_length"] == 200  # 不覆盖用户已编辑值


def test_primary_sync_prefers_cluster_card(tmp_path) -> None:
    mgr = _mgr(tmp_path)
    mgr.cluster_card()["sync"]["chat_to_group_enable"] = False
    assert mgr.primary_sync()["chat_to_group_enable"] is False


# ---------------------------------------------------------------------------
# #9：成员角色下 reload 不建立本地 QQ 连接
# ---------------------------------------------------------------------------

def test_reload_skips_local_adapters_in_member_role() -> None:
    from endstone_lumenbridge.plugin import LumenBridgePlugin

    synced: list[bool] = []
    stopped: list[bool] = []
    plugin = SimpleNamespace(
        connections=SimpleNamespace(load=lambda: None),
        hub=SimpleNamespace(
            sync_from_manager=lambda: synced.append(True),
            stop_all=lambda: stopped.append(True),
        ),
        chat_sync_module=None,
        whitelist_module=None,
        regex_module=None,
        subplugin_manager=None,
        _rebuild_bot_profiles_baseline=lambda: None,
        _connection_mode_summary=lambda: "",
        _tee_logger=None,
        logger=SimpleNamespace(info=lambda *a, **k: None),
    )
    plugin.cluster_role = "member"
    LumenBridgePlugin.reload_onebot_connection(plugin)
    assert synced == [] and stopped == [True]

    plugin.cluster_role = "gateway"
    LumenBridgePlugin.reload_onebot_connection(plugin)
    assert synced == [True]
