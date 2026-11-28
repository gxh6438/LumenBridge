"""T2：QQ 号绑定参数解析与双域存储扩展。"""

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from endstone_lumenbridge.modules.whitelist import (
    WhitelistModule,
    parse_bind_arguments,
)

ON = {"official_qq_bind_enable": True}
OFF = {"official_qq_bind_enable": False}


class _Logger:
    def info(self, *args, **kwargs):
        pass

    warning = error = debug = critical = info


def _wl(tmp_path: Path) -> WhitelistModule:
    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(data_folder=str(tmp_path))
    wl.logger = _Logger()
    wl._data_lock = threading.RLock()
    wl.path = tmp_path / "whitelist.json"
    wl.path_official = tmp_path / "whitelist_official.json"
    wl.bindings = []
    wl.bindings_official = []
    return wl


@pytest.mark.parametrize(
    ("text", "domain", "conf", "expected"),
    [
        # QQ 号模式：首 token 5-11 位纯数字 + 至少两个 token
        ("123456789 Steve 123", "official", ON, ("123456789", "Steve 123")),
        ("  12345   Steve 123  ", "official", ON, ("12345", "Steve 123")),
        ('123456789 "Steve 123"', "official", ON, ("123456789", "Steve 123")),
        ("99999999999 Alex", "official", ON, ("99999999999", "Alex")),
        # 非 QQ 号模式：单 token / 长度不符 / 前导 0 / 引号包裹整段
        ("123456789", "official", ON, (None, "123456789")),
        ("1234 Steve", "official", ON, (None, "1234 Steve")),
        ("0123456 Steve", "official", ON, (None, "0123456 Steve")),
        ("123456789012 Steve", "official", ON, (None, "123456789012 Steve")),
        ('"123456789 Steve"', "official", ON, (None, "123456789 Steve")),
        # 个人号域 / 开关关闭：永不进入 QQ 号模式
        ("123456789 Steve", "qq", ON, (None, "123456789 Steve")),
        ("123456789 Steve", "official", OFF, (None, "123456789 Steve")),
        ("", "official", ON, (None, "")),
    ],
)
def test_parse_bind_arguments(text, domain, conf, expected):
    assert parse_bind_arguments(text, domain, conf) == expected


def test_load_preserves_extras_and_dedupes(tmp_path):
    wl = _wl(tmp_path)
    payload = [
        {
            "qid": "openid-1",
            "xbox": "Steve 123",
            "qq": "123456789",
            "openid": "U1",
            "verified": "admin",
            "bound_at": 1790000000,
            "junk": "ignored",
        },
        # 重复 QQ 号：保留先出现者
        {"qid": "openid-2", "xbox": "Alex", "qq": "123456789"},
        # 重复 qid
        {"qid": "openid-1", "xbox": "Bob"},
        # 重复玩家名（大小写不敏感）
        {"qid": "openid-3", "xbox": "STEVE 123"},
        # qq 非法：丢弃字段但保留绑定
        {"qid": "openid-4", "xbox": "Carol", "qq": "0123"},
    ]
    wl.path_official.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    loaded = wl._load(wl.path_official)
    assert loaded == [
        {
            "qid": "openid-1",
            "xbox": "Steve 123",
            "qq": "123456789",
            "openid": "U1",
            "verified": "admin",
            "bound_at": 1790000000,
        },
        {"qid": "openid-4", "xbox": "Carol"},
    ]


def test_add_binding_with_qq_extras_and_uniqueness(tmp_path):
    wl = _wl(tmp_path)
    assert wl.add_binding(
        "openid-1",
        "Steve 123",
        "official",
        {"qq": "123456789", "openid": "U1", "verified": "avatar", "bound_at": 1},
    )
    entry = wl.get_binding_by_qq("openid-1", "official")
    assert entry["qq"] == "123456789" and entry["verified"] == "avatar"

    # 成员级 qid 与用户级 openid 都能查到 QQ 号
    assert wl.get_qq_by_openid("openid-1") == "123456789"
    assert wl.get_qq_by_openid("U1") == "123456789"
    assert wl.qq_taken("123456789") is True
    assert wl.get_openid_by_qq("123456789") == "U1"

    # 官方域 QQ 号唯一 / 非法 QQ 号
    assert wl.add_binding("openid-2", "Alex", "official", {"qq": "123456789"}) is False
    assert wl.add_binding("openid-3", "Bob", "official", {"qq": "0123"}) is False
    # 同域不同 QQ 号可以绑定
    assert wl.add_binding("openid-2", "Alex", "official", {"qq": "223456789"}) is True


def test_extras_persist_roundtrip(tmp_path):
    wl = _wl(tmp_path)
    assert wl.add_binding(
        "openid-1", "Steve", "official", {"qq": "123456789", "verified": "admin"}
    )
    reloaded = wl._load(wl.path_official)
    assert reloaded == [
        {"qid": "openid-1", "xbox": "Steve", "qq": "123456789", "verified": "admin"}
    ]


def test_cross_domain_qq_number_lookup(tmp_path):
    wl = _wl(tmp_path)
    assert wl.add_binding("987654321", "Alex", "qq")
    assert wl.add_binding("openid-1", "Steve", "official", {"qq": "123456789"})

    assert wl.get_xbox_by_qq_number("987654321") == "Alex"
    assert wl.get_xbox_by_qq_number("123456789") == "Steve"
    assert wl.get_xbox_by_qq_number("555555555") is None
    # 个人号域条目不会写入 qq 字段
    assert "qq" not in wl.get_binding_by_qq("987654321", "qq")