"""T4：QQ 号绑定头像验证流程（注入式离线测试，不打真实网络）。"""

import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.modules.qq_bind_verify import (
    QQBindVerifier,
    VerifyInput,
    _hamming,
    _phash_64,
)

DEFAULT_SHA = "f4da77884bee3c5ce0306fc787c3fe4600ef6fe96a4aa5eba0c711d414c2dda7"


class _FakeImage:
    """最小图片桩：getdata 返回 32x32 灰度值。"""

    def __init__(self, values: list[int]) -> None:
        self.values = values

    def convert(self, _mode: str) -> "_FakeImage":
        return self

    def resize(self, _size, _resample=None) -> "_FakeImage":
        return self

    def getdata(self) -> list[int]:
        return self.values

    def get_flattened_data(self) -> list[int]:
        """Pillow ≥11.3 弃用 getdata 后的替代 API（与 getdata 同形扁平序列）。"""
        return self.values


def _solid_image(value: int) -> _FakeImage:
    return _FakeImage([value] * 1024)


def _gradient_image(seed: int) -> _FakeImage:
    """seed 控制的确定性伪随机图（同 seed 同图，不同 seed 差异大）。"""
    values = []
    state = seed * 2654435761 % (2**32)
    for _ in range(1024):
        state = (1103515245 * state + 12345) % (2**31)
        values.append(state % 256)
    return _FakeImage(values)


def _input(qq: str = "123456789", threshold: int = 6, avatar: str = "https://x/a.jpg") -> VerifyInput:
    return VerifyInput(
        app_id="102000001",
        openid="OPENID1",
        global_openid="U1",
        avatar_url=avatar,
        qq=qq,
        threshold=threshold,
    )


def test_phash_same_image_zero_distance():
    img = _gradient_image(0)
    assert _hamming(_phash_64(img), _phash_64(_gradient_image(0))) <= 2


def test_phash_different_images_far():
    assert _hamming(_phash_64(_gradient_image(0)), _phash_64(_gradient_image(99))) > 10


def test_verify_pass_same_avatar():
    """同图（同字节）→ 距离 0 → 通过。"""
    raw = b"jpegbytes-same"
    verifier = QQBindVerifier()
    result = verifier.verify_sync(
        _input(),
        http_get=lambda url: raw,
        image_loader=lambda data: _gradient_image(0),
    )
    assert result.ok and result.distance is not None and result.distance <= 2


def test_verify_fail_different_avatar():
    """差异巨大 → mismatch。"""
    verifier = QQBindVerifier()
    result = verifier.verify_sync(
        _input(),
        http_get=lambda url: b"a" if "q1" in url else b"b",
        image_loader=lambda data: (
            _gradient_image(0) if data == b"a" else _gradient_image(99)
        ),
    )
    assert not result.ok and result.reason == "mismatch"


def test_verify_default_avatar_rejected():
    """QQ 号不存在（默认企鹅图 sha256 命中）→ default_avatar。"""
    import hashlib

    import endstone_lumenbridge.modules.qq_bind_verify as mod

    default_bytes = b"default-penguin-placeholder"
    old = mod._DEFAULT_QQ_AVATAR_SHA256
    mod._DEFAULT_QQ_AVATAR_SHA256 = hashlib.sha256(default_bytes).hexdigest()
    try:
        verifier = QQBindVerifier()
        result = verifier.verify_sync(
            _input(),
            http_get=lambda url: default_bytes,
            image_loader=lambda data: _gradient_image(0),
        )
        assert not result.ok and result.reason == "default_avatar"
    finally:
        mod._DEFAULT_QQ_AVATAR_SHA256 = old


def test_verify_default_avatar_exact_sha():
    """注入与常量 sha256 一致的字节 → 直接判 default_avatar。"""
    import hashlib

    default_bytes = bytes.fromhex(
        # 任意内容：其 sha256 需等于常量；直接构造 sha256 冲突不可行，
        # 改为 monkeypatch 常量后注入同内容字节。
        "00"
    )
    import endstone_lumenbridge.modules.qq_bind_verify as mod

    digest = hashlib.sha256(default_bytes).hexdigest()
    old = mod._DEFAULT_QQ_AVATAR_SHA256
    mod._DEFAULT_QQ_AVATAR_SHA256 = digest
    try:
        verifier = QQBindVerifier()
        result = verifier.verify_sync(
            _input(),
            http_get=lambda url: default_bytes,
            image_loader=lambda data: _gradient_image(0),
        )
        assert not result.ok and result.reason == "default_avatar"
    finally:
        mod._DEFAULT_QQ_AVATAR_SHA256 = old


def test_verify_no_pillow():
    """image_loader 抛 ImportError → no_pillow。"""
    def boom(data):
        raise ImportError("No module named 'PIL'")

    verifier = QQBindVerifier()
    result = verifier.verify_sync(
        _input(),
        http_get=lambda url: b"img",
        image_loader=boom,
    )
    assert not result.ok and result.reason == "no_pillow"


def test_verify_api_error():
    verifier = QQBindVerifier()
    result = verifier.verify_sync(
        _input(),
        http_get=lambda url: (_ for _ in ()).throw(OSError("network")),
        image_loader=lambda data: _gradient_image(0),
    )
    assert not result.ok and result.reason == "api_error"


def test_verify_rate_limit():
    verifier = QQBindVerifier()
    for i in range(3):
        result = verifier.verify_sync(
            _input(qq=f"22345678{i}"),
            http_get=lambda url: b"x",
            image_loader=lambda data: _gradient_image(0),
            rate_limit=3,
        )
        assert result.ok, result
    result = verifier.verify_sync(
        _input(qq="323456789"),
        http_get=lambda url: b"x",
        image_loader=lambda data: _gradient_image(0),
        rate_limit=3,
    )
    assert not result.ok and result.reason == "rate_limited"


def test_verify_rate_limit_zero_unlimited():
    """0 = 不限次。"""
    verifier = QQBindVerifier()
    for i in range(5):
        # 每次换 qq 避开结果缓存
        result = verifier.verify_sync(
            _input(qq=f"22345678{i}"),
            http_get=lambda url: b"x",
            image_loader=lambda data: _gradient_image(0),
            rate_limit=0,
        )
        assert result.ok


def test_verify_async_callback():
    done = threading.Event()
    holder: dict = {}

    def cb(result):
        holder["r"] = result
        done.set()

    verifier = QQBindVerifier()
    verifier.verify(
        _input(),
        cb,
        http_get=lambda url: b"x",
        image_loader=lambda data: _gradient_image(0),
    )
    assert done.wait(5)
    assert holder["r"].ok


def test_result_cache():
    """同 (openid, qq) 二次验证命中缓存（http_get 不再被调用）。"""
    calls = []

    def counting_get(url):
        calls.append(url)
        return b"x"

    verifier = QQBindVerifier()
    r1 = verifier.verify_sync(
        _input(), http_get=counting_get, image_loader=lambda d: _gradient_image(0)
    )
    r2 = verifier.verify_sync(
        _input(), http_get=counting_get, image_loader=lambda d: _gradient_image(0)
    )
    assert r1.ok and r2.ok
    assert len(calls) == 2  # 首次 2 次下载（双侧），缓存后 0 次