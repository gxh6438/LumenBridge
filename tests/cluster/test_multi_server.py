"""T7（v2）：多服白名单——选择器解析、本地执行门控、角色分发与成员集群命令。

v2 语义：绑定/解绑在 gateway 角色经 ClusterCommandRouter 路由（本服 + 在线成员 +
回执聚合）；member 角色本地跳过（仅经 command 通道执行）；standalone 直接本地执行。
multi_server_all_reply / [服名] 前缀 / prefix_server_name / ignore_user_ids 已随 v1 删除。
"""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.modules.whitelist import WhitelistModule


class _Logger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


def _wl(tmp_path: Path, server_name: str = "", members: list[str] | None = None, **conf) -> WhitelistModule:
    """构造白名单模块桩。members：网关在线成员表（v1.2.0 起已知服名 =
    在线成员表 ∪ 本服，静态 server_names 配置已删除）。"""
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        data_folder=str(tmp_path),
        server_name=server_name,
        cluster_role="standalone",
        cluster_router=None,
        cluster_gateway=(
            SimpleNamespace(members=lambda: list(members)) if members is not None else None
        ),
        group_allowed=lambda pack: True,
        hub=SimpleNamespace(),
        connections=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
        config_manager=SimpleNamespace(
            whitelist={
                "bind_keyword": "绑定",
                "unbind_keyword": "解绑",
                **conf,
            }
        ),
    )
    wl.logger = _Logger()
    wl._data_lock = threading.RLock()
    wl.path = tmp_path / "whitelist.json"
    wl.path_official = tmp_path / "whitelist_official.json"
    wl.bindings = []
    wl.bindings_official = []
    return wl


# ---- 选择器解析 ----


def test_known_servers_own_name_only():
    """单服（无网关）：已知服名只剩本服名。"""
    wl = _wl(Path("/tmp"), server_name="生存服")
    assert wl._known_servers() == ["生存服"]


def test_known_servers_merges_gateway_online_members():
    """v2：已知服名 = 网关在线成员表 ∪ 本服。"""
    wl = _wl(Path("/tmp"), server_name="主服", members=["生存服", "创造服"])
    assert wl._known_servers() == ["生存服", "创造服", "主服"]


def test_match_server_selector():
    wl = _wl(Path("/tmp"), server_name="生存服", members=["创造服"])
    assert wl._match_server_selector("all Steve", wl._known_servers()) == "all"
    assert wl._match_server_selector("生存服 Steve", wl._known_servers()) == "生存服"
    assert wl._match_server_selector("创造服 Steve", wl._known_servers()) == "创造服"
    assert wl._match_server_selector("Steve", wl._known_servers()) is None
    assert wl._match_server_selector('"生存服"', wl._known_servers()) is None  # 引号强制当名字
    assert wl._match_server_selector("", wl._known_servers()) is None


def test_selector_targets_self():
    wl = _wl(Path("/tmp"), server_name="生存服")
    assert wl._selector_targets_self(None) is True       # 无选择器=每实例执行
    assert wl._selector_targets_self("all") is True
    assert wl._selector_targets_self("生存服") is True
    assert wl._selector_targets_self("创造服") is False


def test_parse_bind_flow_strips_selector():
    """绑定参数先剥服名选择器，再走 QQ 号解析。"""
    wl = _wl(
        Path("/tmp"),
        server_name="生存服",
        members=["创造服"],
        official_qq_bind_enable=True,
    )
    # 服名 + 名字
    assert wl._parse_bind_flow("生存服 Steve", "official") == (None, "Steve")
    # 服名 + QQ 号 + 名字
    assert wl._parse_bind_flow("创造服 123456789 Steve 123", "official") == (
        "123456789",
        "Steve 123",
    )
    # all + 名字
    assert wl._parse_bind_flow("all Steve", "official") == (None, "Steve")
    # 无选择器
    assert wl._parse_bind_flow("123456789 Steve", "official") == ("123456789", "Steve")
    # 引号包裹的服名视为名字（整段被引号包裹时才剥引号）
    assert wl._parse_bind_flow('"生存服"', "official") == (None, "生存服")


# ---- 本地执行（standalone / 成员命令通道共用）----


def _group_pack(raw: str, uid: str = "USER1", domain: str = "qq") -> dict:
    return {
        "raw_message": raw,
        "domain": domain,
        "user_id": uid,
        "sender": {"user_id": uid},
        "self_id": "10000",
        "message": [],
    }


def test_bind_selector_gates_execution(tmp_path):
    """绑定带服名选择器：非目标实例静默忽略，目标实例执行。"""
    wl = _wl(tmp_path, server_name="生存服", members=["创造服"])
    started: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    replies: list[str] = []
    reply = lambda msg, quote=False: replies.append(msg)
    wl._on_group_message(_group_pack("绑定 创造服 Steve"), reply)
    assert started == [] and replies == []
    wl._on_group_message(_group_pack("绑定 生存服 Steve"), reply)
    assert started == ["Steve"]


def test_execute_local_bind_selector_gate(tmp_path):
    """_execute_local_bind：选择器非本服时静默跳过（含路由后到达的带选择器 args）。"""
    wl = _wl(tmp_path, server_name="生存服", members=["创造服"])
    started: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    pack = _group_pack("绑定 创造服 Steve")
    wl._execute_local_bind(pack, lambda msg, quote=False: None, "USER1", "qq", "创造服 Steve")
    assert started == []


def test_admin_unbind_by_name(tmp_path):
    """管理员代解绑：解绑 <名字>（跨域按玩家名）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: replies.append(entry["xbox"])
    wl._execute_local_unbind(
        _group_pack("解绑 Steve", uid="ADMIN1"),
        lambda msg, quote=False: None,
        "ADMIN1",
        "qq",
        "Steve",
    )
    assert replies == ["Steve"]


def test_admin_unbind_non_admin_rejected(tmp_path):
    """非管理员带参数解绑被拒（trust_admin=False 时管理员复检）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    wl._execute_local_unbind(
        _group_pack("解绑 Steve", uid="USER1"),
        lambda msg, quote=False: replies.append(msg),
        "USER1",
        "qq",
        "Steve",
    )
    assert len(replies) == 1
    assert "管理员" in replies[0] or "admin" in replies[0].lower()


def test_trusted_unbind_skips_admin_check(tmp_path):
    """trust_admin=True（主服已预检）：普通用户带参代解绑不再复检管理员。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    removed: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry["xbox"])
    wl._execute_local_unbind(
        _group_pack("解绑 Steve", uid="USER1"),
        lambda msg, quote=False: None,
        "USER1",
        "qq",
        "Steve",
        trust_admin=True,
    )
    assert removed == ["Steve"]


def test_admin_unbind_by_at(tmp_path):
    """管理员代解绑：解绑 @成员。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("111222333", "Alex", "qq")
    removed: list = []
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry["qid"])
    pack = {
        "sender": {"user_id": "ADMIN1"},
        "user_id": "ADMIN1",
        "self_id": "10000",
        "message": [{"type": "at", "data": {"qq": "111222333"}}],
    }
    wl._execute_local_unbind(pack, lambda msg, quote=False: None, "ADMIN1", "qq", "@xx")
    assert removed == ["111222333"]


def test_unbind_missing_entry_reply(tmp_path):
    """解绑不存在的玩家：回执未绑定提示。"""
    wl = _wl(tmp_path)
    replies: list[str] = []
    wl._execute_local_unbind(
        _group_pack("解绑 Steve", uid="ADMIN1"),
        lambda msg, quote=False: replies.append(msg),
        "ADMIN1",
        "qq",
        "Steve",
    )
    assert len(replies) == 1 and ("未绑定" in replies[0] or "not bound" in replies[0].lower())


def test_unbind_self_no_args(tmp_path):
    """无参数解绑仍是本人解绑（现状不变）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: replies.append(entry["xbox"])
    wl._execute_local_unbind(
        {"sender": {"user_id": "987654321"}, "user_id": "987654321"},
        lambda msg, quote=False: None,
        "987654321",
        "qq",
        "",
    )
    assert replies == ["Steve"]


def test_unbind_with_args_dispatches(tmp_path):
    """解绑带参数（管理员代解绑）经 _on_group_message 分发到 _execute_local_unbind。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    removed: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry["xbox"])
    wl._on_group_message(
        _group_pack("解绑 Steve", uid="ADMIN1"), lambda msg, quote=False: None
    )
    assert removed == ["Steve"]


# ---- 角色分发（v2 核心行为）----


def test_member_role_skips_local_execution(tmp_path):
    """member 角色：绑定/解绑本地均跳过（仅经集群 command 通道执行）。"""
    wl = _wl(tmp_path, server_name="成员服")
    wl.plugin.cluster_role = "member"
    started: list[str] = []
    removed: list[str] = []
    wl._start_bind = lambda *a, **k: started.append(a)
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry)
    wl._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: None)
    wl._on_group_message(_group_pack("解绑 Steve", uid="ADMIN1"), lambda msg, quote=False: None)
    assert started == [] and removed == []


def test_gateway_role_routes_via_router(tmp_path):
    """gateway 角色：绑定/解绑经 ClusterCommandRouter 路由，本地不直接执行。"""
    wl = _wl(tmp_path, server_name="主服")
    wl.plugin.cluster_role = "gateway"
    routed: list[tuple] = []

    def fake_route(kind, args, pack, reply, local_executor):
        routed.append((kind, args))

    wl.plugin.cluster_router = SimpleNamespace(route=fake_route)
    started: list[str] = []
    wl._start_bind = lambda *a, **k: started.append(a)
    wl._on_group_message(_group_pack("绑定 all Steve"), lambda msg, quote=False: None)
    wl._on_group_message(_group_pack("解绑 Steve", uid="ADMIN1"), lambda msg, quote=False: None)
    assert routed == [("bind", "all Steve"), ("unbind", "Steve")]
    assert started == []


def test_router_absent_gateway_falls_back_local(tmp_path):
    """gateway 但 router 未就绪（内部总线未启动）：回退本地执行，行为与单服一致。"""
    wl = _wl(tmp_path, server_name="生存服")
    wl.plugin.cluster_role = "gateway"
    wl.plugin.cluster_router = None  # _cluster_router() 返回 None
    started: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    wl._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: None)
    assert started == ["Steve"]


def test_member_execute_cluster_command(tmp_path):
    """execute_cluster_command：成员侧入口，bind/unbind 以 trust_admin=True 执行。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    started: list[str] = []
    removed: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry["xbox"])

    # bind：普通用户 + 主服已预检 → 直接执行，不再要求本地管理员
    wl.execute_cluster_command("bind", "Alex", _group_pack("绑定 Alex", uid="USER1"), lambda msg, quote=False: None)
    assert started == ["Alex"]
    # unbind：同上
    wl.execute_cluster_command("unbind", "Steve", _group_pack("解绑 Steve", uid="USER1"), lambda msg, quote=False: None)
    assert removed == ["Steve"]


def test_gateway_dispatches_local_executor_on_route(tmp_path):
    """主服 route 回调的 local_executor 闭包正确接线 _execute_local_bind。"""
    wl = _wl(tmp_path, server_name="主服")
    wl.plugin.cluster_role = "gateway"
    captured_exec = {}

    def fake_route(kind, args, pack, reply, local_executor):
        captured_exec["bind" if kind == "bind" else "unbind"] = local_executor

    wl.plugin.cluster_router = SimpleNamespace(route=fake_route)
    started: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    wl._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: None)
    # 模拟 router 对本服执行：闭包捕获的 pack/uid/domain 正确传递
    captured_exec["bind"]("Steve", lambda msg, quote=False: None)
    assert started == ["Steve"]
