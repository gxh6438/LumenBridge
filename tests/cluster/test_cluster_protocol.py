"""集群协议与鉴权单元测试（纯逻辑，无网络）。

覆盖：信封编解码、协议错误、DedupLRU 幂等表、token 生成/哈希/比对、
AuthThrottle 防爆破锁定（设计文档 §2.3 / §8.4）。
"""

from __future__ import annotations

import json
import time

import pytest

from endstone_lumenbridge.cluster.auth import (
    AuthThrottle,
    generate_token,
    hash_token,
    is_valid_plaintext_token,
    is_valid_stored_hash,
    token_matches,
)
from endstone_lumenbridge.cluster.protocol import (
    PROTOCOL_VERSION,
    DedupLRU,
    ProtocolError,
    decode,
    encode,
)


# ---------------------------------------------------------------------------
# 信封编解码
# ---------------------------------------------------------------------------

class TestEncode:
    def test_basic_envelope(self):
        raw = encode("hello", {"a": 1}, mid="m42")
        msg = json.loads(raw)
        assert msg == {"v": PROTOCOL_VERSION, "t": "hello", "d": {"a": 1}, "mid": "m42"}

    def test_mid_optional(self):
        msg = json.loads(encode("heartbeat", {"ts": 1}))
        assert "mid" not in msg

    def test_empty_payload_defaults(self):
        msg = json.loads(encode("welcome"))
        assert msg["d"] == {}

    def test_blank_type_rejected(self):
        with pytest.raises(ProtocolError):
            encode("")

    def test_non_dict_payload_rejected(self):
        with pytest.raises(ProtocolError):
            encode("hello", ["not", "a", "dict"])


class TestDecode:
    def test_roundtrip(self):
        raw = encode("event", {"pack": {"x": 1}}, mid="7")
        msg = decode(raw)
        assert msg["t"] == "event" and msg["d"]["pack"]["x"] == 1 and msg["mid"] == "7"

    def test_decode_bytes(self):
        msg = decode(encode("welcome", {"ok": True}).encode("utf-8"))
        assert msg["t"] == "welcome"

    def test_bad_json_rejected(self):
        with pytest.raises(ProtocolError):
            decode("{not json")

    def test_non_object_rejected(self):
        with pytest.raises(ProtocolError):
            decode(json.dumps([1, 2]))

    def test_missing_envelope_rejected(self):
        with pytest.raises(ProtocolError):
            decode(json.dumps({"d": {}}))

    def test_non_int_version_rejected(self):
        for bad in ("1", 1.0, True):
            with pytest.raises(ProtocolError):
                decode(json.dumps({"v": bad, "t": "hello"}))

    def test_non_dict_payload_rejected(self):
        with pytest.raises(ProtocolError):
            decode(json.dumps({"v": 1, "t": "hello", "d": [1]}))

    def test_mismatched_version_still_decodes(self):
        # 版本协商在握手层做；decode 只保证形状合法（数值版本原样透出）
        msg = decode(json.dumps({"v": 99, "t": "hello"}))
        assert msg["v"] == 99


class TestDedupLRU:
    def test_first_seen_false_repeat_true(self):
        lru = DedupLRU()
        assert lru.seen("m1") is False
        assert lru.seen("m1") is True
        assert lru.seen("m1") is True

    def test_distinct_mids_independent(self):
        lru = DedupLRU()
        assert lru.seen("a") is False
        assert lru.seen("b") is False
        assert lru.seen("a") is True

    def test_capacity_evicts_oldest(self):
        lru = DedupLRU(capacity=3)
        for mid in ("a", "b", "c"):
            lru.seen(mid)
        assert len(lru) == 3
        lru.seen("d")  # 挤掉 a
        assert len(lru) == 3
        assert lru.seen("b") is True   # b 未被淘汰
        assert lru.seen("c") is True
        assert lru.seen("a") is False  # a 已被淘汰，可再次登记

    def test_touch_refreshes_recency(self):
        lru = DedupLRU(capacity=2)
        lru.seen("a")
        lru.seen("b")
        lru.seen("a")  # a 变最新，淘汰的是 b
        lru.seen("c")
        assert lru.seen("a") is True
        assert lru.seen("b") is False

    def test_invalid_capacity(self):
        with pytest.raises(ValueError):
            DedupLRU(capacity=0)


# ---------------------------------------------------------------------------
# token 生成 / 哈希 / 比对
# ---------------------------------------------------------------------------

class TestToken:
    def test_generate_length_and_randomness(self):
        a, b = generate_token(), generate_token()
        assert len(a) >= 32 and len(b) >= 32
        assert a != b

    def test_hash_is_sha256_hex(self):
        import hashlib
        token = "lumenbridge-cluster-token-0123456789"
        assert hash_token(token) == hashlib.sha256(token.encode()).hexdigest()

    def test_matches_valid(self):
        token = generate_token()
        assert token_matches(token, hash_token(token)) is True

    def test_matches_invalid(self):
        assert token_matches("wrong-token", hash_token("right-token")) is False

    def test_matches_non_string_rejected(self):
        assert token_matches(None, "a" * 64) is False
        assert token_matches(123, "a" * 64) is False

    def test_plaintext_validation(self):
        assert is_valid_plaintext_token(generate_token()) is True
        assert is_valid_plaintext_token("short") is False
        assert is_valid_plaintext_token(12345) is False
        assert is_valid_plaintext_token("x" * 32) is True

    def test_stored_hash_validation(self):
        assert is_valid_stored_hash(hash_token("whatever")) is True
        # 明文 token（哪怕足够长）不能当网关落盘值
        assert is_valid_stored_hash(generate_token()) is False
        assert is_valid_stored_hash("xyz") is False
        assert is_valid_stored_hash("z" * 64) is False  # 非十六进制


# ---------------------------------------------------------------------------
# AuthThrottle 防爆破锁定
# ---------------------------------------------------------------------------

class TestAuthThrottle:
    def test_locks_after_max_failures(self):
        t = AuthThrottle(max_failures=3, lock_seconds=60)
        ip = "10.0.0.1"
        for _ in range(3):
            t.record_failure(ip)
        assert t.is_locked(ip) is True
        assert t.remaining_lock(ip) > 0

    def test_success_resets_counter(self):
        t = AuthThrottle(max_failures=3, lock_seconds=60)
        ip = "10.0.0.2"
        t.record_failure(ip)
        t.record_failure(ip)
        t.record_success(ip)
        t.record_failure(ip)
        assert t.is_locked(ip) is False  # 成功后清零，未达 3 连败

    def test_unlocked_before_threshold(self):
        t = AuthThrottle(max_failures=5)
        for _ in range(4):
            t.record_failure("10.0.0.3")
        assert t.is_locked("10.0.0.3") is False

    def test_locked_window_failures_do_not_extend_lock(self):
        """锁定窗口内的重试失败不刷新锁定：持续重试的对端不会把自己永久锁死。"""
        import time as _time

        t = AuthThrottle(max_failures=2, lock_seconds=0.3)
        ip = "10.0.0.4"
        t.record_failure(ip)
        t.record_failure(ip)
        assert t.is_locked(ip) is True
        # 窗口内继续失败（重试方仍在敲门）
        t.record_failure(ip)
        t.record_failure(ip)
        # 到原锁定窗口结束时自然解锁（未刷新）；若刷新则此处仍锁着
        _time.sleep(0.35)
        assert t.is_locked(ip) is False
        # 解锁后新的失败从零计数，重新累计满阈值才再锁
        t.record_failure(ip)
        assert t.is_locked(ip) is False

    def test_distinct_ips_independent(self):
        t = AuthThrottle(max_failures=2)
        t.record_failure("10.0.0.4")
        t.record_failure("10.0.0.4")
        assert t.is_locked("10.0.0.4") is True
        assert t.is_locked("10.0.0.5") is False

    def test_lock_expires(self):
        t = AuthThrottle(max_failures=1, lock_seconds=0.05)
        t.record_failure("10.0.0.6")
        assert t.is_locked("10.0.0.6") is True
        time.sleep(0.08)
        assert t.is_locked("10.0.0.6") is False  # 窗口过后清零重来
