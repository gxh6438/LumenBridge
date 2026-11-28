"""T7：多服支持（server_name 选择器、解绑管理员代解、chat_sync 前缀与忽略）。"""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from endstone_lumenbridge.modules.whitelist import WhitelistModule


class _Logger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


def _wl(tmp_path: Path, server_name: str = "", server_names: str = "", **conf) -> WhitelistModule:
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        data_folder=str(tmp_path),
        server_name=server_name,
        group_allowed=lambda pack: True,
        hub=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
        config_manager=SimpleNamespace(
            whitelist={
                "bind_keyword": "绑定",
                "unbind_keyword": "解绑",
                "server_names": server_names,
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


def test_known_servers_merges_config_and_own():
    wl = _wl(Path("/tmp"), server_name="生存服", server_names="创造服, 生存服")
    assert set(wl._known_servers()) == {"创造服", "生存服"}


def test_match_server_selector():
    wl = _wl(Path("/tmp"), server_name="生存服", server_names="创造服")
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
        server_names="创造服",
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


def test_admin_unbind_by_name(tmp_path):
    """管理员代解绑：解绑 <名字>（跨域按玩家名）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: replies.append(entry["xbox"])
    pack = {
        "sender": {"user_id": "ADMIN1"},
        "user_id": "ADMIN1",
        "message": [],
    }
    wl._handle_unbind(pack, lambda msg, quote=False: None, "ADMIN1", "qq", "解绑 Steve", ["解绑"])
    assert replies == ["Steve"]


def test_admin_unbind_non_admin_rejected(tmp_path):
    """非管理员带参数解绑被拒。"""
    from endstone_lumenbridge.i18n import t as _t

    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    pack = {"sender": {"user_id": "USER1"}, "user_id": "USER1", "message": []}
    wl._handle_unbind(
        pack, lambda msg, quote=False: replies.append(msg), "USER1", "qq", "解绑 Steve", ["解绑"]
    )
    assert len(replies) == 1
    assert "管理员" in replies[0] or "admin" in replies[0].lower()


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
    wl._handle_unbind(pack, lambda msg, quote=False: None, "ADMIN1", "qq", "解绑 @xx", ["解绑"])
    assert removed == ["111222333"]


def test_unbind_self_no_args(tmp_path):
    """无参数解绑仍是本人解绑（现状不变）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    replies: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: replies.append(entry["xbox"])
    wl._handle_unbind(
        {"sender": {"user_id": "987654321"}, "user_id": "987654321"},
        lambda msg, quote=False: None,
        "987654321",
        "qq",
        "解绑",
        ["解绑"],
    )
    assert replies == ["Steve"]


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
    wl = _wl(tmp_path, server_name="生存服", server_names="创造服,生存服")
    started: list[str] = []
    wl._start_bind = lambda pack, reply, uid, xbox, domain, qq, verified: started.append(xbox)
    replies: list[str] = []
    reply = lambda msg, quote=False: replies.append(msg)
    wl._on_group_message(_group_pack("绑定 创造服 Steve"), reply)
    assert started == [] and replies == []
    wl._on_group_message(_group_pack("绑定 生存服 Steve"), reply)
    assert started == ["Steve"]


def test_unbind_with_args_dispatches(tmp_path):
    """解绑带参数（管理员代解绑）应经 _on_group_message 分发到 _handle_unbind。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Steve", "qq")
    removed: list[str] = []
    wl._unbind_entry = lambda reply, entry, domain: removed.append(entry["xbox"])
    wl._on_group_message(
        _group_pack("解绑 Steve", uid="ADMIN1"), lambda msg, quote=False: None
    )
    assert removed == ["Steve"]


def test_multi_server_all_reply_prefix(tmp_path):
    """all/无选择器 + 多服默认：每实例回复带 [服名] 前缀。"""
    wl = _wl(
        tmp_path,
        server_name="生存服",
        server_names="生存服,创造服",
        multi_server_all_reply=True,
    )
    def fake_start(pack, reply, uid, xbox, domain, qq, verified):
        reply(f"bound {xbox}", True)
    wl._start_bind = fake_start
    replies: list[str] = []
    wl._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: replies.append(msg))
    assert replies == ["[生存服] bound Steve"]


def test_multi_server_all_reply_false_suppresses_non_primary(tmp_path):
    """multi_server_all_reply=False：仅 known_servers[0] 回复，其余静默执行。"""
    def make(folder: Path, name: str):
        wl = _wl(
            folder,
            server_name=name,
            server_names="生存服,创造服",
            multi_server_all_reply=False,
        )
        def fake_start(pack, reply, uid, xbox, domain, qq, verified):
            reply(f"bound {xbox}", True)
        wl._start_bind = fake_start
        out: list[str] = []
        return wl, out

    primary, out1 = make(tmp_path / "a", "生存服")
    secondary, out2 = make(tmp_path / "b", "创造服")
    primary._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: out1.append(msg))
    secondary._on_group_message(_group_pack("绑定 Steve"), lambda msg, quote=False: out2.append(msg))
    assert out1 == ["bound Steve"]
    assert out2 == []
    # 指定本服选择器即使关掉全服回执也应正常回复
    secondary._on_group_message(
        _group_pack("绑定 创造服 Steve"), lambda msg, quote=False: out2.append(msg)
    )
    assert out2 == ["bound Steve"]


def test_chat_sync_prefix_and_ignore(tmp_path):
    """chat_sync：prefix_server_name 前缀 + ignore_user_ids 过滤。"""
    from endstone_lumenbridge.modules.chat_sync import ChatSyncModule

    broadcasted: list[str] = []

    plugin = SimpleNamespace(
        server_name="生存服",
        group_allowed=lambda pack: True,
        run_on_main=lambda fn: fn(),
        server=SimpleNamespace(broadcast_message=broadcasted.append),
    )
    cs = object.__new__(ChatSyncModule)
    cs.plugin = plugin
    cs.logger = _Logger()

    def sync_conf(pack):
        return {
            "chat_to_server_enable": True,
            "max_message_length": 256,
            "chat_to_server_format": "[群聊] %s: %s",
            "prefix_server_name": True,
            "ignore_user_ids": "88888888",
        }

    cs._sync_config = sync_conf

    def make_pack(uid: str) -> dict:
        return {
            "user_id": uid,
            "sender": {"nickname": "Steve"},
            "message": [{"type": "text", "data": {"text": "hello"}}],
            "raw_message": "hello",
        }

    cs._on_group_message(make_pack("12345"), None)
    assert broadcasted and "[生存服]" in broadcasted[-1] and "hello" in broadcasted[-1]

    n = len(broadcasted)
    cs._on_group_message(make_pack("88888888"), None)  # 被忽略
    assert len(broadcasted) == n
