"""QQ 号绑定防冒验证：头像 pHash 比对（Pillow 软依赖）。

数据源（2026-11-28 实测定稿，见 plans/lumenbridge-detailed-design.md 第八节）：
- openid 侧：消息事件 ``author.avatar``（主，随事件下发无需请求）；
  缺失时回退 ``https://thirdqq.qlogo.cn/qqapp/{appid}/{openid}/640``；
- QQ 号侧：``https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640``（主），
  ``https://q2.qlogo.cn/headimg_dl?dst_uin={qq}&spec=640``（兜底）；
- 不存在的 QQ 号返回逐字节一致的默认企鹅图（40×40 PNG），
  以 sha256 常量精确识别（顺带等价于「QQ 号不存在」检测）。

线程模型：verify() 起后台线程做下载与比对，回调在完成后于同线程触发；
调用方（whitelist）负责把结果回写主线程。全程不碰网关事件循环。
"""

from __future__ import annotations

import hashlib
import io
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from ..i18n import t as _t

# 下载器主机白名单：比对两侧固定 QQ 头像域 + 官方 openid 头像域
_ALLOWED_HOSTS = frozenset({"q1.qlogo.cn", "q2.qlogo.cn", "thirdqq.qlogo.cn"})

# 默认企鹅头像（q1/q2 对不存在 QQ 号的响应，40×40 PNG 971 字节，实测逐字节一致）
_DEFAULT_QQ_AVATAR_SHA256 = "f4da77884bee3c5ce0306fc787c3fe4600ef6fe96a4aa5eba0c711d414c2dda7"
# thirdqq 占位头像（无效 openid 同样返回 200 占位图，实测 1512 字节）
_DEFAULT_OPENID_AVATAR_SHA256 = "d3b86c828178ce7a598e86eb74c8dc1b1c3948f9cbd01aece8eeb3915a7dcc06"

_HTTP_TIMEOUT = 8.0
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_AVATAR_CACHE_TTL = 600.0        # openid 头像缓存 10 分钟
_QQ_AVATAR_CACHE_TTL = 1800.0    # QQ 号头像缓存 30 分钟
_RESULT_CACHE_OK_TTL = 600.0     # 验证通过结果缓存 10 分钟
_RESULT_CACHE_FAIL_TTL = 120.0   # 失败结果缓存 2 分钟（防刷）
_CACHE_MAX = 512
_RATE_WINDOW = 600.0             # 限速窗口 10 分钟


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def _download(url: str) -> bytes:
    """下载头像（8s 超时、≤2MB、Content-Type 必须 image/*、主机白名单）。"""
    req = urllib.request.Request(url, headers={"User-Agent": "LumenBridge/1.0"})
    with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
        host = (resp.url or url).split("//", 1)[-1].split("/", 1)[0].lower()
        if host not in _ALLOWED_HOSTS:
            raise ValueError(f"host not allowed: {host}")
        ctype = str(resp.headers.get("Content-Type") or "").lower()
        if not ctype.startswith("image/"):
            raise ValueError(f"not an image: {ctype}")
        data = resp.read(_MAX_IMAGE_BYTES + 1)
        if len(data) > _MAX_IMAGE_BYTES:
            raise ValueError("image too large")
        return data


def _load_image(data: bytes) -> Any:
    """解码图片字节（Pillow 软依赖：缺失抛 ImportError 由上层降级）。"""
    from PIL import Image  # noqa: PLC0415

    return Image.open(io.BytesIO(data))


def _phash_64(img: Any) -> int:
    """64 位感知哈希：32×32 灰度 → 二维 DCT-II → 左上 8×8（去 DC）→ 中值比较。"""
    import math

    resample = None
    try:
        from PIL.Image import Resampling  # noqa: PLC0415

        resample = Resampling.LANCZOS
    except ImportError:
        pass
    g = (
        img.convert("L").resize((32, 32), resample)
        if resample is not None
        else img.convert("L").resize((32, 32))
    )
    # Pillow ≥11.3 用 get_flattened_data（getdata 将于 Pillow 14 移除）；旧版回退 getdata
    px = list(
        g.get_flattened_data()
        if hasattr(g, "get_flattened_data")
        else g.getdata()
    )
    # 预计算余弦表（32 点 DCT-II）：cos_t[u][x]
    cos_t = [[math.cos((2 * x + 1) * u * math.pi / 64) for x in range(32)] for u in range(9)]
    # 行变换 → 列变换，只保留左上 8×8
    rows = []
    for y in range(8):
        row = []
        for u in range(8):
            s = 0.0
            for x in range(32):
                s += px[y * 32 + x] * cos_t[u][x]
            row.append(s)
        rows.append(row)
    low = []
    for v in range(1, 9):  # 去 DC（v=0）
        for u in range(8):
            s = 0.0
            for y in range(8):
                s += rows[y][u] * cos_t[v][y]
            low.append(s)
    # 中位数取自排序副本，但位序必须按原始 (v,u) 顺序（否则所有图哈希同形）
    med = sorted(low)[len(low) // 2]
    bits = 0
    for i, v in enumerate(low):
        if v > med:
            bits |= 1 << i
    return bits


@dataclass
class VerifyInput:
    app_id: str
    openid: str            # 成员级 openid（当前绑定主体）
    global_openid: str     # author.id 用户级 openid
    avatar_url: str        # 事件 author.avatar
    qq: str
    threshold: int


@dataclass
class VerifyResult:
    ok: bool
    reason: str            # "" | "no_pillow" | "no_avatar" | "default_avatar" | "mismatch" | "api_error" | "rate_limited"
    distance: int | None = None
    method: str = "avatar"


class QQBindVerifier:
    """头像比对验证器（线程安全；结果缓存 + 限速）。"""

    def __init__(self, logger: Any = None) -> None:
        self.logger = logger
        self._lock = threading.Lock()
        self._avatar_cache: dict[str, tuple[float, Any]] = {}
        self._result_cache: dict[tuple[str, str], tuple[float, bool, str]] = {}
        self._rate: dict[str, list[float]] = {}

    # ---- 缓存与限速 ----

    def _cache_get_avatar(self, key: str, ttl: float) -> Any | None:
        with self._lock:
            hit = self._avatar_cache.get(key)
            if hit and time.monotonic() - hit[0] <= ttl:
                return hit[1]
            self._avatar_cache.pop(key, None)
            return None

    def _cache_put_avatar(self, key: str, img: Any) -> None:
        with self._lock:
            if len(self._avatar_cache) >= _CACHE_MAX:
                oldest = min(self._avatar_cache, key=lambda k: self._avatar_cache[k][0])
                self._avatar_cache.pop(oldest, None)
            self._avatar_cache[key] = (time.monotonic(), img)

    def _result_cached(self, openid: str, qq: str) -> VerifyResult | None:
        with self._lock:
            hit = self._result_cache.get((openid, qq))
            if not hit:
                return None
            ts, ok, reason = hit
            ttl = _RESULT_CACHE_OK_TTL if ok else _RESULT_CACHE_FAIL_TTL
            if time.monotonic() - ts <= ttl:
                return VerifyResult(ok=ok, reason=reason)
            self._result_cache.pop((openid, qq), None)
            return None

    def _result_put(self, openid: str, qq: str, ok: bool, reason: str) -> None:
        with self._lock:
            if len(self._result_cache) >= _CACHE_MAX:
                oldest = min(self._result_cache, key=lambda k: self._result_cache[k][0])
                self._result_cache.pop(oldest, None)
            self._result_cache[(openid, qq)] = (time.monotonic(), ok, reason)

    def _rate_allow(self, openid: str, limit: int) -> bool:
        """limit<=0 不限；否则窗口内次数超限拒绝。"""
        if limit <= 0:
            return True
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._rate.get(openid, []) if now - t <= _RATE_WINDOW]
            if len(hits) >= limit:
                self._rate[openid] = hits
                return False
            hits.append(now)
            self._rate[openid] = hits
            return True

    # ---- 头像获取 ----

    def _openid_avatar(
        self, data: VerifyInput, http_get: Callable[[str], bytes], loader: Callable[[bytes], Any]
    ) -> Any | None:
        cache_key = f"o:{data.openid}"
        cached = self._cache_get_avatar(cache_key, _AVATAR_CACHE_TTL)
        if cached is not None:
            return cached
        url = data.avatar_url or (
            f"https://thirdqq.qlogo.cn/qqapp/{data.app_id}/{data.openid}/640"
        )
        raw = http_get(url)
        if _sha256_hex(raw) == _DEFAULT_OPENID_AVATAR_SHA256:
            return "default"
        img = loader(raw)
        self._cache_put_avatar(cache_key, img)
        return img

    def _qq_avatar(
        self, qq: str, http_get: Callable[[str], bytes], loader: Callable[[bytes], Any]
    ) -> Any | None:
        cache_key = f"q:{qq}"
        cached = self._cache_get_avatar(cache_key, _QQ_AVATAR_CACHE_TTL)
        if cached is not None:
            return cached
        raw = None
        try:
            raw = http_get(f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640")
        except Exception:
            raw = http_get(f"https://q2.qlogo.cn/headimg_dl?dst_uin={qq}&spec=640")
        if _sha256_hex(raw) == _DEFAULT_QQ_AVATAR_SHA256:
            return "default"
        img = loader(raw)
        self._cache_put_avatar(cache_key, img)
        return img

    # ---- 主流程 ----

    def verify_sync(
        self,
        data: VerifyInput,
        http_get: Callable[[str], bytes] | None = None,
        image_loader: Callable[[bytes], Any] | None = None,
        rate_limit: int = 0,
    ) -> VerifyResult:
        """同步执行验证（调用方负责线程）。http_get/image_loader 供测试注入。"""
        fetch = http_get or _download
        loader = image_loader or _load_image
        cached = self._result_cached(data.openid, data.qq)
        if cached is not None:
            return cached
        if not self._rate_allow(data.openid, rate_limit):
            return VerifyResult(ok=False, reason="rate_limited")
        try:
            try:
                left = self._openid_avatar(data, fetch, loader)
                right = self._qq_avatar(data.qq, fetch, loader)
            except ImportError:
                return VerifyResult(ok=False, reason="no_pillow")
            except Exception:
                return VerifyResult(ok=False, reason="api_error")
            if left == "default" or right == "default":
                self._result_put(data.openid, data.qq, False, "default_avatar")
                return VerifyResult(ok=False, reason="default_avatar")
            if left is None or right is None:
                self._result_put(data.openid, data.qq, False, "no_avatar")
                return VerifyResult(ok=False, reason="no_avatar")
            distance = _hamming(_phash_64(left), _phash_64(right))
            ok = distance <= max(0, data.threshold)
            reason = "" if ok else "mismatch"
            self._result_put(data.openid, data.qq, ok, reason)
            return VerifyResult(ok=ok, reason=reason, distance=distance)
        except ImportError:
            # Pillow 在 pHash 阶段才被导入：此处兜底（loader 默认实现）
            return VerifyResult(ok=False, reason="no_pillow")
        except Exception:
            return VerifyResult(ok=False, reason="api_error")

    def verify(
        self,
        data: VerifyInput,
        callback: Callable[[VerifyResult], None],
        http_get: Callable[[str], bytes] | None = None,
        image_loader: Callable[[bytes], Any] | None = None,
        rate_limit: int = 0,
    ) -> None:
        """异步验证：后台线程执行，完成后回调（回调线程即工作线程）。"""

        def run() -> None:
            try:
                result = self.verify_sync(data, http_get, image_loader, rate_limit)
            except Exception as exc:  # pragma: no cover - 兜底
                result = VerifyResult(ok=False, reason="api_error")
                if self.logger:
                    try:
                        self.logger.warning(f"[qq_bind] verify error: {exc}")
                    except Exception:
                        pass
            try:
                callback(result)
            except Exception:
                pass

        threading.Thread(target=run, daemon=True, name="lumen-qq-bind-verify").start()


def reason_text(reason: str) -> str:
    """把 reason 翻译为用户可读文案（i18n）。"""
    key = f"whitelist.reply.qq_bind_reason_{reason}" if reason else ""
    if reason:
        return _t(key)
    return ""
