"""T1：绑定关键词改名后的存量兼容匹配。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from types import SimpleNamespace

from endstone_lumenbridge.modules.whitelist import WhitelistModule


def _module(**conf):
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        config_manager=SimpleNamespace(
            whitelist={"bind_keyword": "绑定", "unbind_keyword": "解绑", **conf}
        )
    )
    return wl


def test_default_bind_candidates_prefer_legacy_long_keyword():
    wl = _module()
    assert wl._keyword_candidates("bind") == ["绑定白名单", "绑定"]
    assert wl._keyword_candidates("unbind") == ["解绑白名单", "解绑"]


def test_legacy_stored_config_still_works():
    """存量配置里仍是「绑定白名单」时，新旧两种写法都可用。"""
    wl = _module(bind_keyword="绑定白名单", unbind_keyword="解绑白名单")
    assert wl._keyword_candidates("bind") == ["绑定白名单", "绑定"]
    assert wl._keyword_candidates("unbind") == ["解绑白名单", "解绑"]


def test_custom_keyword_is_exclusive():
    """用户自定义关键词时不再接受内置词，避免歧义。"""
    wl = _module(bind_keyword="申请白名单", unbind_keyword="取消白名单")
    assert wl._keyword_candidates("bind") == ["申请白名单"]
    assert wl._keyword_candidates("unbind") == ["取消白名单"]


def test_empty_keyword_falls_back_to_new_default():
    wl = _module(bind_keyword="", unbind_keyword="")
    assert wl._keyword_candidates("bind") == ["绑定白名单", "绑定"]
    assert wl._keyword_candidates("unbind") == ["解绑白名单", "解绑"]