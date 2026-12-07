"""集群鉴权：token 生成 / sha256 落盘 / 握手比对 / 防爆破锁定。

Token 安全模型（设计文档 §8.4 冻结）：
- Gateway 侧只落盘 sha256(token)（64 位 hex）；明文仅在生成时一次性展示；
- Member 侧持有明文，握手时发送明文，Gateway 哈希后与落盘值比对；
- 配置被窃也无法反推明文或重放加入；
- 同 IP 连续 5 次握手失败锁定 10 分钟。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Any

# token 明文最小长度（≥32 位随机串）
MIN_TOKEN_LENGTH = 32
# sha256 hex 长度
SHA256_HEX_LENGTH = 64

# 防爆破：同 IP 连续失败次数上限与锁定时长
MAX_AUTH_FAILURES = 5
AUTH_LOCK_SECONDS = 600.0


def generate_token() -> str:
    """生成一个足够长的随机 token（43 字符，URL 安全）。"""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """计算 token 的 sha256 hex（Gateway 落盘与比对都用它）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_valid_plaintext_token(token: Any) -> bool:
    """成员侧 token 明文是否满足长度与字符集要求。"""
    if not isinstance(token, str):
        return False
    return len(token) >= MIN_TOKEN_LENGTH


def is_valid_stored_hash(token: Any) -> bool:
    """网关侧落盘值是否为合法 sha256 hex（成员侧明文会被拒绝）。"""
    if not isinstance(token, str) or len(token) != SHA256_HEX_LENGTH:
        return False
    try:
        int(token, 16)
    except ValueError:
        return False
    return True


def token_matches(plaintext: Any, stored_sha256: str) -> bool:
    """握手时比对：成员发明文，网关与落盘 sha256 比对（常数时间）。"""
    if not isinstance(plaintext, str) or not isinstance(stored_sha256, str):
        return False
    return hmac.compare_digest(hash_token(plaintext), stored_sha256)


class AuthThrottle:
    """同 IP 握手失败锁定：连续 MAX_AUTH_FAILURES 次失败后锁定 AUTH_LOCK_SECONDS。

    线程安全（Gateway 的 asyncio 线程与外部线程都会触达）。
    """

    def __init__(
        self,
        max_failures: int = MAX_AUTH_FAILURES,
        lock_seconds: float = AUTH_LOCK_SECONDS,
    ) -> None:
        self._max_failures = max(1, int(max_failures))
        self._lock_seconds = float(lock_seconds)
        self._lock = threading.Lock()
        # ip -> (连续失败次数, 锁定截止时间戳)；0.0 表示未锁
        self._failures: dict[str, tuple[int, float]] = {}

    def is_locked(self, ip: str) -> bool:
        """该 IP 当前是否处于锁定窗口内。"""
        now = time.monotonic()
        with self._lock:
            entry = self._failures.get(ip)
            if entry is None:
                return False
            count, locked_until = entry
            if locked_until > 0.0 and now >= locked_until:
                # 锁定窗口已过：清零重来
                del self._failures[ip]
                return False
            return locked_until > 0.0

    def _record(self, ip: str, success: bool) -> None:
        now = time.monotonic()
        with self._lock:
            if success:
                self._failures.pop(ip, None)
                return
            count, locked_until = self._failures.get(ip, (0, 0.0))
            if locked_until > 0.0:
                if now < locked_until:
                    # 锁定窗口内的失败不刷新锁定：持续重试的对端会把
                    # 10 分钟锁自我续期成永久锁死，解锁窗口永远到不了
                    return
                count = 0  # 窗口已过：清零后按本次失败重新计数
            count += 1
            if count >= self._max_failures:
                self._failures[ip] = (count, now + self._lock_seconds)
            else:
                self._failures[ip] = (count, 0.0)

    def record_failure(self, ip: str) -> None:
        """登记一次握手失败；达到上限后进入锁定。"""
        self._record(ip, success=False)

    def record_success(self, ip: str) -> None:
        """握手成功：清空该 IP 的失败计数。"""
        self._record(ip, success=True)

    def remaining_lock(self, ip: str) -> float:
        """该 IP 剩余锁定秒数（未锁返回 0）。"""
        with self._lock:
            entry = self._failures.get(ip)
            if entry is None:
                return 0.0
            _, locked_until = entry
            if locked_until <= 0.0:
                return 0.0
            return max(0.0, locked_until - time.monotonic())
