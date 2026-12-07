"""集群成员：内部总线 WebSocket 客户端（Member 角色）。

Member 不配置任何 QQ 凭据，仅连接 Gateway：握手（hello/welcome）、
定时心跳（顺带上报在线玩家数等指标）、接收事件扇出与 RPC 请求，
断线后按指数退避自动重连。

线程模型（硬性约定）：
- 全部网络 IO 运行在专属 asyncio 线程（_thread / _loop）；
- submit_outbound / send 可从任意线程调用，经 loop 投递；
- on_* 回调在 asyncio 线程内同步调用：回调方必须快速返回，
  需要回到游戏主线程的工作由回调方自行调度；
- stats_provider 在 asyncio 线程内调用，实现方自行保证线程安全。
"""

from __future__ import annotations

import asyncio
import random
import re
import threading
import time
from collections import deque
from typing import Any, Callable

from ..ecosystem.vendor import import_websockets
from .protocol import (
    HANDSHAKE_TIMEOUT,
    MSG_COMMAND,
    MSG_EVENT,
    MSG_HEARTBEAT,
    MSG_HELLO,
    MSG_MEMBER_LIST,
    MSG_OUTBOUND,
    MSG_QUERY_RESULT,
    MSG_REJECT,
    MSG_RPC_REQUEST,
    MSG_SERVER_CHAT,
    MSG_VERIFY_RESULT,
    MSG_WELCOME,
    PROTOCOL_VERSION,
    ProtocolError,
    decode,
    encode,
)

websockets = import_websockets()

# 重连退避参数（秒）：5 起步 ×1.5 封顶 60，±20% 抖动防雪崩
RECONNECT_BACKOFF_BASE = 5.0
RECONNECT_BACKOFF_MAX = 60.0

# 可靠外发队列上限与停服冲刷时限（秒）：超出丢最旧并告警；stop() 限时
# 等待在途消息落盘再断开，超时照常停机不阻塞关服
RELIABLE_PENDING_MAX = 64
STOP_FLUSH_TIMEOUT = 2.0


class ClusterMember:
    """内部总线客户端：连接 Gateway 并维持会话。"""

    def __init__(
        self,
        logger: Any,
        *,
        gateway_url: str,
        token: str,
        server_name: str,
        heartbeat_interval: float = 5.0,
        version: str = "",
        stats_provider: Callable[[], dict[str, Any]] | None = None,
        on_event: Callable[..., None] | None = None,
        on_server_chat: Callable[..., None] | None = None,
        on_member_list: Callable[..., None] | None = None,
        on_rpc_request: Callable[..., None] | None = None,
        on_verify_result: Callable[..., None] | None = None,
        on_query_result: Callable[..., None] | None = None,
        on_command: Callable[..., None] | None = None,
        on_conn_state: Callable[[bool], None] | None = None,
        backoff_base: float = RECONNECT_BACKOFF_BASE,
        backoff_max: float = RECONNECT_BACKOFF_MAX,
        capabilities: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.logger = logger
        self.gateway_url = str(gateway_url)
        self.token = str(token)
        self.server_name = str(server_name)
        self.heartbeat_interval = max(1.0, float(heartbeat_interval))
        self.version = str(version)
        self.stats_provider = stats_provider
        # 能力位（hello.caps）：声明本成员支持的 rpc kind；网关据此灰态过滤
        self.capabilities = tuple(str(c) for c in (capabilities or ()))
        self._handlers: dict[str, Callable[..., None]] = {}
        if on_event is not None:
            self._handlers[MSG_EVENT] = on_event
        if on_server_chat is not None:
            self._handlers[MSG_SERVER_CHAT] = on_server_chat
        if on_member_list is not None:
            self._handlers[MSG_MEMBER_LIST] = on_member_list
        if on_rpc_request is not None:
            self._handlers[MSG_RPC_REQUEST] = on_rpc_request
        if on_verify_result is not None:
            self._handlers[MSG_VERIFY_RESULT] = on_verify_result
        if on_query_result is not None:
            self._handlers[MSG_QUERY_RESULT] = on_query_result
        if on_command is not None:
            self._handlers[MSG_COMMAND] = on_command
        # 连接状态回调（降级提示用）：connected=True/False，asyncio 线程调用
        self._on_conn_state = on_conn_state
        # 最近收到的事件序号（Phase 2.5 补发基线）：hello 上报，>0 才触发
        # 网关补发；进程重启从 0 开始 → 不补发（防旧命令事件重放重复执行）。
        # 取 max 而非最后值：补发与实时事件可能轻微乱序，取高位保证不漏。
        self._last_seq = 0
        # 退避参数可注入（测试用小值加速；生产默认 5s 起步 / 60s 封顶）
        self._backoff_base = max(0.05, float(backoff_base))
        self._backoff_max = max(self._backoff_base, float(backoff_max))
        # 锁定保持：主服 reject 带 "retry in Ns" 时填充，下次重试推迟到解锁后
        self._hold_seconds = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._main_task: asyncio.Task | None = None
        self._ws: Any = None
        self._heartbeat_task: asyncio.Task | None = None
        self._stop_event = threading.Event()
        self._conn_lock = threading.Lock()
        self._connected = False
        self._gateway_name = ""
        self._last_error = ""
        self._connected_at = 0.0
        # 可靠外发队列（开关服播报等）：未连接时暂存（上限防无界增长），
        # 连接建立后按序冲刷；stop() 时限时等待在途消息落盘再断开。
        # 此前的 submit_outbound 在未连接时直接返回 False 丢弃——成员
        # on_enable 后连接尚未建立、关服时 stop() 紧随其后，开关服播报
        # 几乎必然丢失（附服开关服群内无通知的根因）。
        self._pending_lock = threading.Lock()
        self._pending: deque[tuple[str, dict[str, Any], str | None]] = deque()
        self._pending_max = RELIABLE_PENDING_MAX
        self._flush_task: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        """启动连接线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="lumen-cluster-member", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """停止连接线程并断开（幂等）。

        先限时冲刷可靠外发队列（关服播报等）：在途发送任务被 cancel 会
        静默丢消息，队列有积压时等冲刷收尾再断开；超时照常停机。
        """
        self._flush_pending_before_stop()
        self._stop_event.set()
        loop = self._loop
        task = self._main_task
        if loop is not None and loop.is_running() and task is not None:
            loop.call_soon_threadsafe(task.cancel)
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            self._thread = None

    def _run_loop(self) -> None:
        asyncio.run(self._run())

    async def _run(self) -> None:
        if not self.token.strip():
            # 空密钥不再空转重连：明确报错并停止（配置允许空值以便分步保存）
            self.logger.error(
                "[cluster] 未配置 cluster.token（member 角色需填主服一侧的明文密钥），不启动连接"
            )
            self._last_error = "cluster.token 未配置"
            return
        self._loop = asyncio.get_running_loop()
        # 记录主任务引用：stop() 经它 cancel 整个会话循环
        self._main_task = asyncio.current_task()
        backoff = self._backoff_base
        while not self._stop_event.is_set():
            had_error = False
            try:
                await self._session()
                backoff = self._backoff_base
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                had_error = True
                self._last_error = str(e)
            if self._stop_event.is_set():
                break
            # 退避 + 抖动；被锁定时按主服告知的剩余锁定时间等待（避免无效重试刷日志）
            delay = backoff * (0.8 + 0.4 * random.random())
            if self._hold_seconds > 0.0:
                delay = max(delay, self._hold_seconds + 2.0)
                self._hold_seconds = 0.0
            if had_error:
                self.logger.warning(
                    "[cluster] 连接主服失败: %s（%.1fs 后重试）", self._last_error, delay
                )
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break
            backoff = min(backoff * 1.5, self._backoff_max)

    async def _session(self) -> None:
        """一次完整会话：连接 → hello → welcome → 消息循环 + 心跳。"""
        async with websockets.asyncio.client.connect(
            self.gateway_url,
            max_size=4 * 1024 * 1024,
            open_timeout=HANDSHAKE_TIMEOUT,
        ) as ws:
            self._ws = ws
            hello_d: dict[str, Any] = {
                "token": self.token,
                "server_name": self.server_name,
                "version": self.version,
                "protocol": PROTOCOL_VERSION,
            }
            if self.capabilities:
                hello_d["caps"] = list(self.capabilities)
            if self._last_seq > 0:
                hello_d["last_seq"] = self._last_seq
            await ws.send(encode(MSG_HELLO, hello_d))
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT)
            msg = decode(raw)
            if msg.get("t") == MSG_REJECT:
                code = str((msg.get("d") or {}).get("code") or "")
                reason = str((msg.get("d") or {}).get("reason") or "")
                self._last_error = f"{code}: {reason}"
                # 锁定：解析主服告知的剩余秒数，把下次重试推迟到解锁之后
                held = re.search(r"retry in (\d+(?:\.\d+)?)s", reason)
                if held:
                    self._hold_seconds = float(held.group(1))
                self.logger.error("[cluster] 主服拒绝连接（%s）: %s", code, reason)
                raise ConnectionRefusedError(f"rejected: {code}")
            if msg.get("t") != MSG_WELCOME:
                raise ProtocolError(f"期望 welcome，收到 {msg.get('t')!r}")
            d = msg.get("d") or {}
            self._gateway_name = str(d.get("gateway") or "")
            # welcome 附带的成员表立即投给 on_member_list（首表；此后
            # 上下线经 member_list 增量广播），成员侧缓存从握手起即完整
            welcome_members = d.get("members")
            if isinstance(welcome_members, dict):
                cb = self._handlers.get(MSG_MEMBER_LIST)
                if cb is not None:
                    try:
                        cb({"members": welcome_members}, None)
                    except Exception as e:  # noqa: BLE001
                        self.logger.warning("[cluster] 处理 welcome 成员表失败: %s", e)
            with self._conn_lock:
                self._connected = True
            self._connected_at = time.time()
            self._last_error = ""
            self._fire_conn_state(True)
            self.logger.info(
                "[cluster] 已连接主服 %s（%s）", self._gateway_name, self.gateway_url
            )
            # 连接建立即冲刷积压的可靠外发（开服播报等在连接建立前入队）
            self._schedule_flush()
            self._heartbeat_task = asyncio.get_running_loop().create_task(
                self._heartbeat_loop()
            )
            try:
                async for raw in ws:
                    await self._dispatch(raw)
            finally:
                self._heartbeat_task.cancel()
                with self._conn_lock:
                    self._connected = False
                self._fire_conn_state(False)
                self.logger.info("[cluster] 与主服的连接已断开")

    async def _heartbeat_loop(self) -> None:
        """按 heartbeat_interval 上报心跳（玩家数等指标顺带）。"""
        try:
            while True:
                await asyncio.sleep(self.heartbeat_interval)
                stats: dict[str, Any] = {}
                if self.stats_provider is not None:
                    try:
                        stats = self.stats_provider() or {}
                    except Exception as e:  # noqa: BLE001
                        self.logger.warning("[cluster] 采集指标失败: %s", e)
                stats["ts"] = time.time()
                await self._ws.send(encode(MSG_HEARTBEAT, stats))
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            # 连接在心跳间隙断开会抛 ConnectionClosed：此前未捕获 → 协程带
            # 异常结束刷 "Task exception was never retrieved"。收尾由读循环
            # 的 finally 负责，这里安静退出即可。
            self.logger.info("[cluster] 心跳发送失败（连接已断开）: %s", e)

    async def _dispatch(self, raw: Any) -> None:
        """asyncio 线程内分发网关下行消息。"""
        try:
            msg = decode(raw)
        except ProtocolError as e:
            self.logger.warning("[cluster] 主服发来非法消息: %s", e)
            return
        seq = msg.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq > 0:
            self._last_seq = max(self._last_seq, seq)
        handler = self._handlers.get(msg.get("t"))
        if handler is None:
            return
        d = msg.get("d") or {}
        try:
            handler(d, msg.get("mid"))
        except Exception as e:  # noqa: BLE001
            self.logger.error(
                "[cluster] 处理主服 %s 消息失败: %s", msg.get("t"), e
            )

    def _fire_conn_state(self, connected: bool) -> None:
        """触发连接状态回调（异常只记日志，不影响会话循环）。"""
        cb = self._on_conn_state
        if cb is None:
            return
        try:
            cb(connected)
        except Exception as e:  # noqa: BLE001
            self.logger.warning("[cluster] 连接状态回调失败: %s", e)

    # ------------------------------------------------------------------
    # 对外 API（任意线程可调）
    # ------------------------------------------------------------------

    def _submit(self, coro_factory: Callable[[], Any]) -> bool:
        loop = self._loop
        if loop is None or not loop.is_running() or not self._connected:
            return False
        loop.call_soon_threadsafe(lambda: loop.create_task(coro_factory()))
        return True

    def send(self, t: str, d: dict[str, Any], mid: str | None = None) -> bool:
        """发送任意类型消息给主服；未连接返回 False。"""
        if not self._connected or self._ws is None:
            return False
        ws = self._ws
        payload = encode(t, d, mid)

        async def _do() -> None:
            await ws.send(payload)
        return self._submit(_do)

    def submit_outbound(
        self,
        *,
        adapter_id: str,
        group: Any,
        message: Any,
        mid: Any,
        extra: dict[str, Any] | None = None,
        reliable: bool = False,
    ) -> bool:
        """成员外发消息（§2.4 流 2）：主服判重后发往 QQ 群。

        chat_sync / 白名单回执等模块的游戏侧出站都走这里。

        reliable=True：入可靠队列（未连接暂存、连接后按序冲刷、停服前
        限时落盘）——开关服播报等"丢了就永远没了"的状态通知用它；
        实时性消息（聊天/进退服）保持原直发语义，避免断线期间积压后
        重连时向群里倾倒陈旧消息。
        """
        payload: dict[str, Any] = {
            "adapter_id": adapter_id,
            "group": group,
            "message": message,
        }
        if extra:
            payload.update(extra)
        if reliable:
            self._enqueue_reliable(MSG_OUTBOUND, payload, str(mid))
            return True
        return self.send(MSG_OUTBOUND, payload, mid=str(mid))

    # ------------------------------------------------------------------
    # 可靠外发队列（开关服播报等）
    # ------------------------------------------------------------------

    def _enqueue_reliable(self, t: str, d: dict[str, Any], mid: str | None) -> None:
        """入队并尝试冲刷（任意线程可调）。"""
        with self._pending_lock:
            if len(self._pending) >= self._pending_max:
                dropped = self._pending.popleft()
                self._log_warning(
                    "[cluster] 可靠外发队列溢出（上限 %d），丢弃最旧: %s",
                    self._pending_max, dropped[0],
                )
            self._pending.append((t, d, mid))
        self._try_schedule_flush()

    def _try_schedule_flush(self) -> None:
        """已连接时把冲刷调度投递到循环线程（未连接由连接建立时兜底）。"""
        loop = self._loop
        with self._conn_lock:
            connected = self._connected
        if loop is None or not loop.is_running() or not connected:
            return
        try:
            loop.call_soon_threadsafe(self._schedule_flush)
        except RuntimeError:
            # 循环恰在关闭中（停服竞态）：消息留在队列，随下次连接冲刷
            pass

    def _schedule_flush(self) -> None:
        """循环线程内：确保有一个冲刷协程在跑（幂等，已存在则复用）。"""
        if self._flush_task is not None and not self._flush_task.done():
            return
        if self._ws is None:
            return
        self._flush_task = asyncio.get_running_loop().create_task(self._flush_pending())

    async def _flush_pending(self) -> None:
        """循环线程内：FIFO 排空可靠外发队列（连接建立 / 新消息入队时触发）。"""
        while True:
            with self._pending_lock:
                if not self._pending:
                    return
                t, d, mid = self._pending.popleft()
            try:
                await self._ws.send(encode(t, d, mid))
            except Exception:  # noqa: BLE001
                # 发送失败（连接断开）：放回队首，待重连后再次冲刷
                with self._pending_lock:
                    self._pending.appendleft((t, d, mid))
                return

    def _flush_pending_before_stop(self, timeout: float = STOP_FLUSH_TIMEOUT) -> None:
        """断开前限时冲刷可靠外发队列（任意线程调用，超时照常停机）。"""
        with self._pending_lock:
            pending = len(self._pending)
        if not pending:
            return
        with self._conn_lock:
            connected = self._connected
        if not connected:
            # 未连接无法送达：清空并告警（停服中无从补发）
            with self._pending_lock:
                dropped = len(self._pending)
                self._pending.clear()
            self._log_warning(
                "[cluster] 成员停服时未连接主服，%d 条可靠外发（开关服播报）无法送达", dropped
            )
            return
        self._try_schedule_flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._pending_lock:
                if not self._pending:
                    return
            time.sleep(0.02)
        self._log_warning(
            "[cluster] 停服冲刷可靠外发超时（%.1fs），剩余 %d 条未送达",
            timeout, len(self._pending),
        )

    def _log_warning(self, msg: str, *args: Any) -> None:
        """logger 可能缺 warning（测试桩）：容错输出。"""
        try:
            self.logger.warning(msg, *args)
        except Exception:
            try:
                self.logger.info(msg % args if args else msg)
            except Exception:
                pass

    def status(self) -> dict[str, Any]:
        """运行状态（/lumen cluster status 用）。"""
        with self._conn_lock:
            connected = self._connected
        return {
            "role": "member",
            "server_name": self.server_name,
            "gateway_url": self.gateway_url,
            "connected": connected,
            "gateway_name": self._gateway_name,
            "error": self._last_error,
            "connected_at": self._connected_at,
            "last_seq": self._last_seq,
        }
