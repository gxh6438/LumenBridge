"""日志缓冲模块：环形缓冲 + 订阅推送 + LoggerTee 包装器。"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable

MAX_CACHE = 500
MAX_SUBSCRIBERS = 8

LogEntry = dict[str, Any]


class LogBuffer:
    """线程安全的日志环形缓冲区 + 订阅推送"""

    def __init__(
        self,
        max_size: int = MAX_CACHE,
        max_subscribers: int = MAX_SUBSCRIBERS,
    ) -> None:
        self._cache: deque[LogEntry] = deque(maxlen=max_size)
        self._subscribers: list[Callable[[LogEntry], None]] = []
        self._max_subscribers = max(1, int(max_subscribers))
        self._lock = threading.RLock()

    def push(self, level: str, source: str, msg: str) -> None:
        entry: LogEntry = {
            "level": level,
            "plugin": source,
            "msg": str(msg),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._cache.append(entry)
            subscribers = list(self._subscribers)
        for cb in subscribers:
            try:
                cb(entry)
            except Exception:
                pass

    @property
    def cache(self) -> list[LogEntry]:
        with self._lock:
            return list(self._cache)

    def subscribe(self, cb: Callable[[LogEntry], None]) -> bool:
        """注册实时日志订阅；达到连接上限时返回 ``False``。"""
        with self._lock:
            if cb in self._subscribers:
                return True
            if len(self._subscribers) >= self._max_subscribers:
                return False
            self._subscribers.append(cb)
            return True

    def unsubscribe(self, cb: Callable[[LogEntry], None]) -> None:
        with self._lock:
            if cb in self._subscribers:
                self._subscribers.remove(cb)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


class LoggerTee:
    """线程安全的 logger 包装器：转发到原 logger 的同时写入 LogBuffer

    Endstone logger 底层经 replxx 写 Windows 控制台，非主线程直接调用会与
    输入线程竞争导致崩溃；后台线程日志经 scheduler 调回主线程再输出。
    """

    def __init__(
        self,
        logger: Any,
        buffer: LogBuffer,
        source: str = "LumenBridge",
        main_thread_dispatch: "Callable[[Callable[[], None]], None] | None" = None,
    ) -> None:
        self._logger = logger
        self._buffer = buffer
        self._source = source
        self._dispatch = main_thread_dispatch
        self._main_thread_id = threading.get_ident()

    def _emit(self, level: str, msg: Any, forward_level: str | None = None) -> None:
        text = str(msg)
        # 缓冲区只保留前端兼容的级别（critical 归并为 error），原始级别经转发保留
        self._buffer.push("warn" if level == "warning" else level, self._source, text)
        forward = forward_level or level

        def write() -> None:
            try:
                # getattr 带默认值兜底：logger 缺目标属性时不抛错，保住转发
                fn = getattr(self._logger, forward, None)
                if not callable(fn):
                    fn = getattr(self._logger, "info", None)
                if callable(fn):
                    fn(text)
            except Exception:
                pass

        if threading.get_ident() == self._main_thread_id or self._dispatch is None:
            write()
        else:
            try:
                self._dispatch(write)
            except Exception:
                pass

    def _printf(self, msg: Any, args: tuple) -> str:
        """兼容 stdlib printf-style 调用：logger.warning("... %s", e) → 预格式化。"""
        if not args:
            return str(msg)
        try:
            return str(msg) % args
        except (TypeError, ValueError):
            return str(msg)

    def info(self, msg: Any, *args: Any) -> None:
        self._emit("info", self._printf(msg, args))

    def warning(self, msg: Any, *args: Any) -> None:
        self._emit("warning", self._printf(msg, args))

    def error(self, msg: Any, *args: Any) -> None:
        self._emit("error", self._printf(msg, args))

    def debug(self, msg: Any, *args: Any) -> None:
        self._emit("debug", self._printf(msg, args))

    def exception(self, msg: Any, *args: Any) -> None:
        # 调用现场捕获堆栈：转发到主线程后 sys.exc_info() 已丢失
        import traceback

        text = self._printf(msg, args)
        tb = traceback.format_exc()
        if tb and tb.strip() != "NoneType: None":
            text = f"{text}\n{tb}"
        self._emit("error", text)

    def critical(self, msg: Any, *args: Any) -> None:
        self._emit("error", self._printf(msg, args), "critical")

    def __getattr__(self, name: str) -> Any:
        # 直接读 __dict__ 避免在 _logger 尚未设置时触发自身递归。
        if name.startswith("_"):
            raise AttributeError(name)
        logger = self.__dict__.get("_logger")
        if logger is None:
            raise AttributeError(name)
        return getattr(logger, name)
