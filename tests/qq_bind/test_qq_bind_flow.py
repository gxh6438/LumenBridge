"""T3：QQ 号绑定端到端流程（官方域消息 → 成员自助头像验证 → 存储）。"""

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


def _wl(tmp_path: Path, **conf) -> WhitelistModule:
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        data_folder=str(tmp_path),
        server_name="",
        hub=SimpleNamespace(),
        connections=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
        group_allowed=lambda pack: True,
        run_on_main=lambda fn: fn(),
        config_manager=SimpleNamespace(
            whitelist={
                "bind_keyword": "绑定",
                "unbind_keyword": "解绑",
                "enable": True,
                "auto_add": False,
                **conf,
            }
        ),
    )
    wl.logger = _Logger()
    wl._data_lock = threading.RLock()
    wl._pending_qq = {}
    wl._pending_xbox = {}
    wl.path = tmp_path / "whitelist.json"
    wl.path_official = tmp_path / "whitelist_official.json"
    wl.bindings = []
    wl.bindings_official = []
    wl.adapter = SimpleNamespace(app_id="102000001")
    return wl


def _pack(user_id: str = "OPENID1", **sender_extra) -> dict:
    return {
        "domain": "official",
        "group_id": "GRP1",
        "user_id": user_id,
        "self_id": "102000001",
        "raw_message": "",
        "sender": {"user_id": user_id, "nickname": "Steve", "card": "", **sender_extra},
        "message": [],
    }


def _run(wl: WhitelistModule, raw: str, pack: dict, replies=None) -> list[str]:
    if replies is None:
        replies = []

    def reply(msg, quote=False):
        replies.append(str(msg))

    pack = {**pack, "raw_message": raw}
    wl._on_group_message(pack, reply)
    return replies


def _ok_verifier():
    from endstone_lumenbridge.modules.qq_bind_verify import VerifyResult

    class _Stub:
        def __init__(self):
            self.seen = []

        def verify(self, data, callback, **kwargs):
            self.seen.append(data)
            callback(VerifyResult(ok=True, reason="", distance=0, method="avatar"))

    return _Stub()


def test_member_self_binds_after_avatar_verify(tmp_path):
    """成员带 QQ 号自助绑定：验证通过后成功，verified=avatar。"""
    wl = _wl(tmp_path, official_qq_bind_enable=True)
    stub = _ok_verifier()
    wl._qq_verifier = stub
    replies = _run(wl, "绑定 123456789 Steve 123", _pack("OPENID1", avatar="https://x/a.jpg"))
    # 验证静默进行：不再有“正在核对…稍候”类过程提示，只回最终结果
    assert not any("稍候" in r or "wait" in r.lower() for r in replies)
    assert any("成功" in r or "bound" in r.lower() for r in replies)
    entry = wl.get_binding_by_qq("OPENID1", "official")
    assert entry and entry["xbox"] == "Steve 123"
    assert entry["qq"] == "123456789" and entry["verified"] == "avatar"
    assert stub.seen[0].avatar_url == "https://x/a.jpg"


def test_admin_same_avatar_verify_path(tmp_path):
    """管理员带 QQ 号绑定走同一条头像验证路径（不再有管理员免验分支）。"""
    wl = _wl(tmp_path, official_qq_bind_enable=True)
    stub = _ok_verifier()
    wl._qq_verifier = stub
    replies = _run(wl, "绑定 123456789 Steve", _pack("ADMIN1"))
    assert any("成功" in r or "bound" in r.lower() for r in replies)
    entry = wl.get_binding_by_qq("ADMIN1", "official")
    assert entry and entry["qq"] == "123456789" and entry["verified"] == "avatar"


def test_verify_failed_replies_reason(tmp_path):
    """验证失败：回复失败原因，不产生绑定。"""
    from endstone_lumenbridge.modules.qq_bind_verify import VerifyResult

    wl = _wl(tmp_path, official_qq_bind_enable=True)

    class _Stub:
        def verify(self, data, callback, **kwargs):
            callback(VerifyResult(ok=False, reason="mismatch"))

    wl._qq_verifier = _Stub()
    replies = _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    assert any("验证未通过" in r or "failed" in r.lower() for r in replies)
    assert wl.get_binding_by_qq("OPENID1", "official") is None


def test_verify_disabled_rejects_qq_binding(tmp_path):
    """qq_bind_verify_enable=false：拒绝带 QQ 号绑定（无管理员代绑回退）。"""
    wl = _wl(tmp_path, official_qq_bind_enable=True, qq_bind_verify_enable=False)
    replies = _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    assert any("验证" in r or "verif" in r.lower() for r in replies)
    assert wl.get_binding_by_qq("OPENID1", "official") is None


def test_qq_number_taken_rejected(tmp_path):
    wl = _wl(tmp_path, official_qq_bind_enable=True)
    assert wl.add_binding("OTHER", "Alex", "official", {"qq": "123456789"})
    replies = _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    assert any("已被" in r or "already" in r.lower() for r in replies)


def test_bot_self_qq_rejected(tmp_path):
    wl = _wl(tmp_path, official_qq_bind_enable=True)
    replies = _run(wl, "绑定 102000001 Steve", _pack("OPENID1"))
    assert any("自身" in r or "own" in r.lower() for r in replies)


def test_switch_off_no_qq_mode(tmp_path):
    """开关关闭：整段视为玩家名（与旧行为一致）。"""
    wl = _wl(tmp_path, official_qq_bind_enable=False)
    _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    entry = wl.get_binding_by_qq("OPENID1", "official")
    assert entry and entry["xbox"] == "123456789 Steve"
    assert "qq" not in entry


def test_legacy_keyword_still_binds(tmp_path):
    """存量关键词「绑定白名单」继续可用。"""
    wl = _wl(tmp_path, bind_keyword="绑定白名单")
    _run(wl, "绑定白名单SteveXbox", _pack("OPENID1"))
    entry = wl.get_binding_by_qq("OPENID1", "official")
    assert entry and entry["xbox"] == "SteveXbox"


def test_rebind_rejected_until_unbind(tmp_path):
    """决策 1A：已绑定再发绑定 → 提示已绑定（不自动换绑）。"""
    wl = _wl(tmp_path)
    assert wl.add_binding("OPENID1", "Steve", "official")
    replies = _run(wl, "绑定 Alex", _pack("OPENID1"))
    assert any("已绑定" in r or "already" in r.lower() for r in replies)
    assert wl.get_binding_by_qq("OPENID1", "official")["xbox"] == "Steve"
