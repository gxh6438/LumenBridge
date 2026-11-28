"""T3：QQ 号绑定端到端流程（官方域消息 → 权限/验证分支 → 存储）。"""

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


def _wl(tmp_path: Path, **conf) -> WhitelistModule:
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        data_folder=str(tmp_path),
        server_name="",
        hub=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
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


def _run(wl: WhitelistModule, raw: str, pack: dict) -> list[str]:
    replies: list[str] = []

    def reply(msg, quote=False):
        replies.append(str(msg))

    pack = {**pack, "raw_message": raw}
    wl._on_group_message(pack, reply)
    return replies


def test_admin_binds_with_qq_number(tmp_path):
    """管理员带 QQ 号绑定：直接成功，verified=admin。"""
    wl = _wl(tmp_path, official_qq_bind_enable=True, official_qq_bind_require_admin=True)
    replies = _run(wl, "绑定 123456789 Steve 123", _pack("ADMIN1"))
    assert any("成功" in r or "bound" in r.lower() for r in replies)
    entry = wl.get_binding_by_qq("ADMIN1", "official")
    assert entry and entry["xbox"] == "Steve 123"
    assert entry["qq"] == "123456789" and entry["verified"] == "admin"
    assert "bound_at" in entry


def test_non_admin_with_qq_number_needs_admin(tmp_path):
    """非管理员带 QQ 号绑定：被拒并提示需管理员代绑。"""
    wl = _wl(tmp_path, official_qq_bind_enable=True, official_qq_bind_require_admin=True)
    replies = _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    assert any("管理员" in r or "admin" in r.lower() for r in replies)
    assert wl.get_binding_by_qq("OPENID1", "official") is None


def test_qq_number_taken_rejected(tmp_path):
    wl = _wl(tmp_path, official_qq_bind_enable=True, official_qq_bind_require_admin=True)
    assert wl.add_binding("OTHER", "Alex", "official", {"qq": "123456789"})
    replies = _run(wl, "绑定 123456789 Steve", _pack("ADMIN1"))
    assert any("已被" in r or "already" in r.lower() for r in replies)


def test_bot_self_qq_rejected(tmp_path):
    wl = _wl(tmp_path, official_qq_bind_enable=True, official_qq_bind_require_admin=True)
    replies = _run(wl, "绑定 102000001 Steve", _pack("ADMIN1"))
    assert any("自身" in r or "own" in r.lower() for r in replies)


def test_switch_off_no_qq_mode(tmp_path):
    """开关关闭：整段视为玩家名（与旧行为一致）。"""
    wl = _wl(tmp_path, official_qq_bind_enable=False)
    _run(wl, "绑定 123456789 Steve", _pack("OPENID1"))
    entry = wl.get_binding_by_qq("OPENID1", "official")
    assert entry and entry["xbox"] == "123456789 Steve"
    assert "qq" not in entry


def test_verify_then_bind_flow(tmp_path):
    """require_admin=False：先回 pending，验证通过后绑定成功。"""
    wl = _wl(
        tmp_path,
        official_qq_bind_enable=True,
        official_qq_bind_require_admin=False,
        qq_bind_verify_enable=True,
    )
    # 注入验证器桩：直接回调 ok
    from endstone_lumenbridge.modules.qq_bind_verify import VerifyResult

    class _StubVerifier:
        def __init__(self):
            self.seen = []

        def verify(self, data, callback, **kwargs):
            self.seen.append(data)
            callback(VerifyResult(ok=True, reason="", distance=0, method="avatar"))

    stub = _StubVerifier()
    replies: list[str] = []

    def reply(msg, quote=False):
        replies.append(str(msg))

    pack = _pack("OPENID1", avatar="https://x/a.jpg", openid="U1")
    wl._qq_verifier = stub
    wl._on_group_message({**pack, "raw_message": "绑定 123456789 Steve"}, reply)
    assert any("稍候" in r or "wait" in r.lower() or "Verifying" in r for r in replies)
    assert any("成功" in r or "bound" in r.lower() for r in replies)
    entry = wl.get_binding_by_qq("OPENID1", "official")
    assert entry and entry["qq"] == "123456789" and entry["verified"] == "avatar"
    # 验证器拿到事件头像
    assert stub.seen[0].avatar_url == "https://x/a.jpg"
    assert stub.seen[0].qq == "123456789"


def test_verify_failed_replies_reason(tmp_path):
    """验证失败：回复失败原因，不产生绑定。"""
    from endstone_lumenbridge.modules.qq_bind_verify import VerifyResult

    wl = _wl(
        tmp_path,
        official_qq_bind_enable=True,
        official_qq_bind_require_admin=False,
        qq_bind_verify_enable=True,
    )

    class _StubVerifier:
        def verify(self, data, callback, **kwargs):
            callback(VerifyResult(ok=False, reason="mismatch"))

    wl._qq_verifier = _StubVerifier()
    replies: list[str] = []
    wl._on_group_message(
        {**_pack("OPENID1"), "raw_message": "绑定 123456789 Steve"},
        lambda msg, quote=False: replies.append(str(msg)),
    )
    assert any("验证未通过" in r or "failed" in r.lower() for r in replies)
    assert wl.get_binding_by_qq("OPENID1", "official") is None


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