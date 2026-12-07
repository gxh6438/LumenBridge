"""集群网关：内部总线 WebSocket 服务端（Gateway 角色）。

Gateway 持有全部 bot 连接之外的"内部面"：对内监听 cluster.listen，
管理成员表（握手 / 心跳 / 超时踢除 / 同名踢旧留新），并把 QQ 事件
扇出给全部在线成员。

线程模型（注释为硬性约定）：
- 全部网络 IO 运行在专属 asyncio 线程（_thread / _loop）；
- members 表被 asyncio 线程与外部线程（插件主线程 / WebUI）共同触达，
  一律经 self._lock 读写；
- 外部线程发送（fanout_event / broadcast / send_to / kick）经
  loop.call_soon_threadsafe 投递到 asyncio 线程执行；
- handlers 回调（outbound / verify_request / query / rpc_result）在
  asyncio 线程内同步调用：回调方必须快速返回，重活自行调度。
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any, Callable

from ..ecosystem.vendor import import_websockets
from .auth import AuthThrottle, is_valid_stored_hash, token_matches
from .protocol import (
    HANDSHAKE_TIMEOUT,
    MSG_EVENT,
    MSG_HEARTBEAT,
    MSG_HELLO,
    MSG_MEMBER_LIST,
    MSG_OUTBOUND,
    MSG_REJECT,
    MSG_RPC_REQUEST,
    MSG_SERVER_CHAT,
    MSG_WELCOME,
    PROTOCOL_VERSION,
    REJECT_BAD_NAME,
    REJECT_BAD_TOKEN,
    REJECT_LOCKED,
    REJECT_VERSION,
    RPC_PAYLOAD_LIMIT,
    RPC_PER_MEMBER_INFLIGHT,
    DedupLRU,
    ProtocolError,
    decode,
    encode,
    payload_too_large,
)

websockets = import_websockets()

# 服务端关闭握手等待（秒）
_CLOSE_TIMEOUT = 5.0

# 单成员下行队列上限（条）：慢消费者保护。TCP 零窗口的成员"活着但收不动"，
# 队列只涨不消会让网关内存无界增长；超水位即判定连接失活并断开——成员
# 重连后按 hello.last_seq 从补发缓冲补齐，不丢事件。
OUTBOX_MAX = 512


class _MemberConn:
    """一个已握手成员的在线记录（gateway 侧视图）。"""

    __slots__ = (
        "ws", "server_name", "version", "ip", "connected_at",
        "last_seen", "players", "cpu", "memory", "latency", "ready",
        "outbox", "drain_task", "caps", "rpc_rids",
    )

    def __init__(self, ws: Any, server_name: str, version: str, ip: str,
                 caps: frozenset[str] | None = None) -> None:
        self.ws = ws
        self.server_name = server_name
        self.version = version
        self.ip = ip
        self.connected_at = time.time()
        # 心跳基准用单调时钟：与 wall clock 解耦，防系统改时导致误踢
        self.last_seen = time.monotonic()
        self.players = 0
        self.cpu: float | None = None
        self.memory: float | None = None
        self.latency = 0.0
        # 下行有序发送队列（Phase 2.5）：welcome 在 ready 置位前先入队 →
        # FIFO 保证 welcome 必为该连接首条消息（此后 member_list/事件/
        # 补发按入队顺序送达，无跨线程交错）；drain_task 为排空协程
        self.outbox: deque[str] = deque()
        self.drain_task: "asyncio.Task[None] | None" = None
        # 注册锁内入队 welcome 后置位：外部线程读到 ready=True 时
        # welcome 已在队列里，扇出/单播入队必然排在其后（无竞态窗口）
        self.ready = False
        # 能力位（hello.caps，Phase 4a）：成员声明可下发的 rpc kind
        self.caps: frozenset[str] = caps or frozenset()
        # 在途 rpc_request 的 rid 集合（Phase 4a 安全基线：每成员 ≤4）。
        # 用 set 而非计数：同 rid 重复回执 discard 幂等，天然防双重递减；
        # 连接对象随断连销毁 → 同名重连天然清零，无泄漏
        self.rpc_rids: set[str] = set()

    @property
    def rpc_inflight(self) -> int:
        """在途 rpc_request 数（= rid 集合大小）。"""
        return len(self.rpc_rids)

    def snapshot(self) -> dict[str, Any]:
        """对外只读快照（不含 ws 对象）。"""
        return {
            "server_name": self.server_name,
            "version": self.version,
            "ip": self.ip,
            "online": True,
            "players": self.players,
            "cpu": self.cpu,
            "memory": self.memory,
            "latency": self.latency,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "caps": sorted(self.caps),
            "rpc_inflight": self.rpc_inflight,
        }


class ClusterGateway:
    """内部总线服务端：成员握手、心跳、事件扇出、外发判重。"""

    def __init__(
        self,
        logger: Any,
        *,
        host: str,
        port: int,
        token_sha256: str,
        server_name: str,
        heartbeat_interval: float = 5.0,
        member_timeout: float = 30.0,
        auth_max_failures: int = 5,
        auth_lock_seconds: float = 600.0,
        version: str = "",
        handlers: dict[str, Callable[[str, dict[str, Any], str | None], None]] | None = None,
        replay: bool = True,
        replay_buffer_size: int = 512,
        replay_ttl: float = 60.0,
    ) -> None:
        self.logger = logger
        self.host = host
        self.port = int(port)
        self.token_sha256 = str(token_sha256)
        self.server_name = str(server_name)
        self.heartbeat_interval = float(heartbeat_interval)
        self.member_timeout = float(member_timeout)
        self.version = str(version)
        # 上行消息处理器：t -> handler(server_name, d, mid)
        self.handlers: dict[str, Callable[..., None]] = dict(handlers or {})
        # outbound 判重表（同一 mid 只放行一次）
        self._dedup = DedupLRU(capacity=4096)
        self._throttle = AuthThrottle(max_failures=auth_max_failures, lock_seconds=auth_lock_seconds)
        # ---- 事件补发（Phase 2.5，at-least-once）----
        # 全局事件单调序号 + 有界环形缓冲（seq, 时间戳, 完整报文）；
        # 成员重连时 hello 带 last_seq，网关补发 (last_seq, 当前] 窗口内的
        # 缓存事件。缓冲在 seq 分配的同一临界区内追加/修剪，保证：
        # 已进入缓冲的事件 seq <= 快照点，之后的事件 seq > 快照点且直发成员
        # ——不丢、不重（补发与实时扇出之间可能轻微乱序，事件独立处理）。
        self._replay_enabled = bool(replay)
        self._replay_buffer_size = max(0, int(replay_buffer_size))
        self._replay_ttl = max(1.0, float(replay_ttl))
        self._event_seq = 0
        self._replay_buffer: deque[tuple[int, float, str]] = deque()
        # 下行队列水位：须容纳一次完整的重连补发突发（welcome + 补发窗口），
        # 否则刚握手就会被慢消费者保护误踢。
        self._outbox_max = max(OUTBOX_MAX, self._replay_buffer_size + 64)
        # 下行发送失败计数（asyncio 线程内自增；状态展示用，允许近似值）
        self._send_failures = 0
        self._lock = threading.RLock()
        self._members: dict[str, _MemberConn] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: Any = None
        self._reaper_task: asyncio.Task | None = None
        self._started_event = threading.Event()
        self._bind_error: BaseException | None = None
        self._running = False
        # start() 超时后置位：服务线程绑定完成即自毁，避免"能连上但
        # 什么都收不到"的半启动僵尸网关（_submit 依赖 _running）。
        self._stop_requested = False
        # 端口传 0 时由内核分配，记录实际端口（测试与 /lumen status 用）
        self._actual_port = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def actual_port(self) -> int:
        """实际监听端口（port=0 自动分配后回填）。"""
        return self._actual_port

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> bool:
        """启动服务线程；绑定失败返回 False（不抛出，不阻塞开服）。"""
        if not self.token_sha256.strip():
            # 与 member 对称：空密钥（分步配置）明确报错不启动，不空转
            self.logger.error(
                "[cluster] 未配置 cluster.token（网关侧存 sha256，成员侧填明文），不启动内部总线"
            )
            return False
        if not is_valid_stored_hash(self.token_sha256):
            # 手改配置文件把明文密钥写进网关卡片是最常见的误配：此时成员
            # 永远握手失败且只有 "token mismatch"，这里直接点明。
            self.logger.error(
                "[cluster] cluster.token 不是合法的 sha256（64 位十六进制）："
                "网关侧只存密钥哈希，明文密钥填在成员侧；不启动内部总线"
            )
            return False
        with self._lock:
            if self._running:
                return True
            self._started_event.clear()
            self._bind_error = None
            self._stop_requested = False
            self._thread = threading.Thread(
                target=self._run_loop, name="lumen-cluster-gateway", daemon=True
            )
            self._thread.start()
            # 等待 server 完成绑定（或失败）
            if not self._started_event.wait(timeout=10.0):
                self.logger.error("cluster.gateway", "内部总线启动超时")
                # 超时不能让服务线程继续跑：否则成员能握手（welcome 直发），
                # 但 _submit 因 _running=False 全部静默失败 → 僵尸网关。
                self._stop_requested = True
                self._thread.join(timeout=2.0)
                self._thread = None
                return False
            if self._bind_error is not None:
                self.logger.error("cluster.gateway 绑定失败: %s", self._bind_error)
                return False
            self._running = True
            return True

    def stop(self) -> None:
        """停止服务并断开全部成员（幂等）。"""
        with self._lock:
            self._running = False
            loop = self._loop
            server = self._server
            self._server = None
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._shutdown_async, server)
            # 不等待线程退出：daemon 线程随进程回收，测试侧用 join 断言
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            self._thread = None

    def _shutdown_async(self, server: Any) -> None:
        """asyncio 线程内：关 server、踢全部成员。"""
        async def _close_all() -> None:
            conns = list(self._members.values())
            self._members.clear()
            for conn in conns:
                try:
                    await conn.ws.close(code=1001)
                except Exception:
                    pass
            if server is not None:
                server.close()
                try:
                    await server.wait_closed()
                except Exception:
                    pass
        try:
            asyncio.get_running_loop().create_task(_close_all())
        except Exception:
            pass

    def _run_loop(self) -> None:
        """asyncio 线程主体：serve + 心跳收割任务。"""
        asyncio.run(self._serve_forever())

    async def _serve_forever(self) -> None:
        self._loop = asyncio.get_running_loop()
        # port=0 首次由内核分配后固化：stop() 再 start() 时绑回同一端口
        # （成员按已知地址重连，不能每次重启换端口）
        bind_port = self.port or (self._actual_port if self._actual_port > 0 else 0)
        try:
            async with websockets.asyncio.server.serve(
                self._handle_conn, self.host, bind_port, max_size=4 * 1024 * 1024
            ) as server:
                self._server = server
                socks = getattr(server, "sockets", None)
                if socks:
                    self._actual_port = socks[0].getsockname()[1]
                self._reaper_task = asyncio.get_running_loop().create_task(
                    self._reaper_loop()
                )
                self._started_event.set()
                if self._stop_requested:
                    # start() 已超时放弃：立刻收摊，不留半启动服务
                    server.close()
                    return
                # 服务运行直到 stop() 触发关闭
                await server.wait_closed()
        except OSError as e:
            self._bind_error = e
            self._started_event.set()
        except Exception as e:  # noqa: BLE001
            self._bind_error = e
            self._started_event.set()

    async def _reaper_loop(self) -> None:
        """每秒检查心跳超时成员并踢除。"""
        try:
            while True:
                await asyncio.sleep(1.0)
                cutoff = time.monotonic() - self.member_timeout
                with self._lock:
                    expired = [
                        (name, conn) for name, conn in self._members.items()
                        if conn.last_seen < cutoff
                    ]
                    for name, _ in expired:
                        self._members.pop(name, None)
                for _, conn in expired:
                    self.logger.warning(
                        "[cluster] 成员 %s 心跳超时（>%ss），标记离线",
                        conn.server_name, int(self.member_timeout),
                    )
                    try:
                        await conn.ws.close(code=1000)
                    except Exception:
                        pass
                if expired:
                    await self._broadcast_member_list_async()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # 连接处理（asyncio 线程内）
    # ------------------------------------------------------------------

    def _peer_ip(self, ws: Any) -> str:
        addr = getattr(ws, "remote_address", None)
        return str(addr[0]) if isinstance(addr, tuple) and addr else "unknown"

    async def _reject(self, ws: Any, code: str, reason: str) -> None:
        try:
            await ws.send(encode(MSG_REJECT, {"code": code, "reason": reason}))
        except Exception:
            pass
        try:
            await ws.close(code=1008, reason=code)
        except Exception:
            pass

    async def _handle_conn(self, ws: Any) -> None:
        """单连接生命周期：锁定检查 → hello 鉴权 → welcome → 消息循环。"""
        ip = self._peer_ip(ws)
        if self._throttle.is_locked(ip):
            remain = self._throttle.remaining_lock(ip)
            await self._reject(ws, REJECT_LOCKED, f"too many failures, retry in {remain:.0f}s")
            return
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=HANDSHAKE_TIMEOUT)
        except Exception:
            # 握手超时：可能是慢客户端（正常成员网络抖动），不计失败，
            # 否则成员会把自己锁在门外 10 分钟。
            return
        try:
            msg = decode(raw)
        except ProtocolError:
            # 非法报文是明确的探测行为：计入失败（此前与超时共用一条
            # 静默 return 分支，可被无限次试探）。
            self._throttle.record_failure(ip)
            return
        if msg["t"] != MSG_HELLO:
            self._throttle.record_failure(ip)
            await self._reject(ws, REJECT_BAD_TOKEN, "expected hello")
            return
        d = msg.get("d") or {}
        if not token_matches(d.get("token"), self.token_sha256):
            self._throttle.record_failure(ip)
            await self._reject(ws, REJECT_BAD_TOKEN, "token mismatch")
            return
        if msg.get("v") != PROTOCOL_VERSION:
            self._throttle.record_failure(ip)
            await self._reject(ws, REJECT_VERSION, f"protocol {msg.get('v')} != {PROTOCOL_VERSION}")
            return
        member_name = str(d.get("server_name") or "").strip()
        if not member_name:
            self._throttle.record_failure(ip)
            await self._reject(ws, REJECT_BAD_NAME, "empty server_name")
            return
        self._throttle.record_success(ip)

        # 成员上报的最近事件序号（>0 才补发；0/缺省 = 全新进程，保守不补，
        # 防止重启后重放旧命令事件造成重复执行）
        last_seq = d.get("last_seq")
        replay_ok = (
            self._replay_enabled
            and self._replay_buffer_size > 0
            and isinstance(last_seq, int)
            and not isinstance(last_seq, bool)
            and last_seq > 0
        )

        raw_caps = d.get("caps")
        caps = frozenset(
            str(c) for c in raw_caps if isinstance(raw_caps, (list, tuple))
        ) if isinstance(raw_caps, (list, tuple)) else frozenset()
        conn = _MemberConn(
            ws, member_name, str(d.get("version") or ""), ip, caps
        )
        # 同名踢旧留新 + 注册（welcome / 补发入队与 ready 置位在同一临界区）：
        # welcome 先入队 → FIFO 首条必为 welcome；补发快照 (last_seq, 当前 seq]
        # 与 fanout_event 的 seq 分配共用 self._lock → 不丢不重且完全保序。
        # 外部线程读到 ready=True 时 welcome 已在队列，扇出入队必排其后——
        # 消除「客户端收到 welcome 但 ready 尚未置位」的跨线程竞态窗口。
        replay_count = 0
        with self._lock:
            old = self._members.get(member_name)
            self._members[member_name] = conn
            conn.outbox.append(encode(MSG_WELCOME, {
                "gateway": self.server_name,
                "protocol": PROTOCOL_VERSION,
                "members": self._member_table(),
            }))
            if replay_ok:
                replays = [p for (s, _ts, p) in self._replay_buffer if s > last_seq]
                conn.outbox.extend(replays)
                replay_count = len(replays)
            conn.ready = True
            conn.drain_task = asyncio.get_running_loop().create_task(self._drain(conn))
        if old is not None:
            self.logger.info("[cluster] 成员 %s 重新连接，踢掉旧连接", member_name)
            try:
                await old.ws.close(code=1000)
            except Exception:
                pass
        if replay_count:
            self.logger.info(
                "[cluster] 成员 %s 重连，补发 %d 条窗口内事件（last_seq=%s）",
                member_name, replay_count, last_seq,
            )
        self.logger.info("[cluster] 成员 %s 已连接 (%s)", member_name, ip)
        await self._broadcast_member_list_async()

        try:
            async for raw in ws:
                try:
                    msg = decode(raw)
                except ProtocolError as e:
                    self.logger.warning("[cluster] 成员 %s 发来非法消息: %s", member_name, e)
                    continue
                await self._dispatch(member_name, conn, msg)
        except Exception:
            pass
        finally:
            with self._lock:
                if self._members.get(member_name) is conn:
                    self._members.pop(member_name, None)
            self.logger.info("[cluster] 成员 %s 已断开", member_name)
            await self._broadcast_member_list_async()

    async def _dispatch(self, server_name: str, conn: _MemberConn, msg: dict[str, Any]) -> None:
        """asyncio 线程内分发上行消息（心跳 / outbound / 其余经 handlers）。"""
        t = msg["t"]
        d = msg.get("d") or {}
        mid = msg.get("mid")
        if t == MSG_HEARTBEAT:
            conn.last_seen = time.monotonic()
            try:
                conn.latency = max(0.0, time.time() - float(d.get("ts", 0.0)))
            except (TypeError, ValueError):
                conn.latency = 0.0
            conn.players = int(d.get("players", 0) or 0)
            conn.cpu = d.get("cpu")
            conn.memory = d.get("memory")
            return
        if t == MSG_OUTBOUND:
            if mid is None:
                self.logger.warning("[cluster] 成员 %s 的 outbound 缺少 mid，丢弃", server_name)
                return
            if self._dedup.seen(mid):
                self.logger.info("[cluster] outbound 重复 mid=%s，已丢弃", mid)
                return
            d = dict(d)
            d["source"] = server_name
        handler = self.handlers.get(t)
        if handler is None:
            self.logger.warning("[cluster] 未处理的成员消息类型: %s", t)
            return
        try:
            handler(server_name, d, mid)
        except Exception as e:  # noqa: BLE001
            self.logger.error("[cluster] 处理成员 %s 的 %s 失败: %s", server_name, t, e)

    # ------------------------------------------------------------------
    # 对外 API（任意线程可调）
    # ------------------------------------------------------------------

    async def _drain(self, conn: _MemberConn) -> None:
        """单连接排空协程（每连接单写者 → FIFO 全序）。发送失败即弃余量
        （连接已坏，收尸由读循环负责），并计入失败观测。"""
        while True:
            with self._lock:
                if not conn.outbox:
                    conn.drain_task = None
                    return
                payload = conn.outbox.popleft()
            try:
                await conn.ws.send(payload)
            except Exception:
                self._send_failures += 1
                with self._lock:
                    conn.outbox.clear()
                    conn.drain_task = None
                return

    def _enqueue_locked(self, conn: _MemberConn, payload: str) -> bool:
        """入队一条下行报文（须持 self._lock）；队列超水位返回 False。

        慢消费者保护：TCP 零窗口的成员"活着但收不动"，队列只涨不消 →
        网关内存无界增长。超水位即判定连接失活，由调用方断开，成员重连
        后按 hello.last_seq 从补发缓冲补齐（不丢事件）。
        """
        if len(conn.outbox) >= self._outbox_max:
            return False
        conn.outbox.append(payload)
        return True

    def _drop_slow_member(self, conn: _MemberConn) -> None:
        """踢除下行队列溢出的慢成员（锁外调用）。"""
        self.logger.warning(
            "[cluster] 成员 %s 下行队列超上限（>%d 条），判定失活并断开",
            conn.server_name, self._outbox_max,
        )

        async def _close() -> None:
            try:
                await conn.ws.close(code=1009, reason="outbox overflow")
            except Exception:
                pass

        self._submit(_close)

    def _kick_factory(self, conn: _MemberConn) -> Callable[[], Any]:
        """构造排空任务启动协程工厂（经 _submit 投递到 loop 线程）。"""

        async def kick() -> None:
            with self._lock:
                if conn.drain_task is None or conn.drain_task.done():
                    conn.drain_task = asyncio.get_running_loop().create_task(
                        self._drain(conn)
                    )

        return kick

    def _enqueue_and_kick(self, conns: list[_MemberConn], payload: str) -> bool:
        """线程安全：批量入队 + 确保各连接排空任务启动。"""
        overflow: list[_MemberConn] = []
        with self._lock:
            for conn in conns:
                if not self._enqueue_locked(conn, payload):
                    overflow.append(conn)
        for conn in overflow:
            self._drop_slow_member(conn)
        return all(self._submit(self._kick_factory(conn)) for conn in conns)

    def _member_table(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {name: c.snapshot() for name, c in self._members.items()}

    def members(self) -> dict[str, dict[str, Any]]:
        """成员表快照（server_name -> 只读视图），任意线程可调。"""
        return self._member_table()

    def is_member_online(self, server_name: str) -> bool:
        with self._lock:
            return str(server_name) in self._members

    def _submit(self, coro_factory: Callable[[], Any]) -> bool:
        """把协程工厂投递到 asyncio 线程；loop 未运行返回 False。"""
        loop = self._loop
        if loop is None or not loop.is_running() or not self._running:
            return False
        loop.call_soon_threadsafe(lambda: loop.create_task(coro_factory()))
        return True

    async def _send_async(self, ws: Any, t: str, d: dict[str, Any], mid: str | None) -> None:
        await ws.send(encode(t, d, mid))

    def send_to(self, server_name: str, t: str, d: dict[str, Any], mid: str | None = None) -> bool:
        """发送单播消息给指定成员；离线返回 False（入队 FIFO 保序）。"""
        with self._lock:
            conn = self._members.get(str(server_name))
            if conn is None or not conn.ready:
                return False
            if not self._enqueue_locked(conn, encode(t, d, mid)):
                overflow = True
            else:
                overflow = False
        if overflow:
            self._drop_slow_member(conn)
            return False
        return self._submit(self._kick_factory(conn))

    def member_caps(self, server_name: str) -> frozenset[str]:
        """成员声明的能力位快照（不在线返回空集）。"""
        with self._lock:
            conn = self._members.get(str(server_name))
            return conn.caps if conn is not None else frozenset()

    def send_rpc(self, server_name: str, kind: str, d: dict[str, Any], mid: str,
                 require_cap: str | None = None) -> bool:
        """向成员下发 rpc_request（Phase 4a 安全基线内）。

        检查：在线/ready、能力位（成员未声明 require_cap 时拒绝，面板灰态
        的后端语义）、单成员在途 ≤ RPC_PER_MEMBER_INFLIGHT、载荷 ≤256KB。
        通过后 inflight+1；成员的 rpc_result 到达经 rpc_done() 递减。
        """
        payload = dict(d)
        payload["rid"] = mid
        payload["kind"] = str(kind)
        if payload_too_large(payload, RPC_PAYLOAD_LIMIT):
            self.logger.warning("[cluster] rpc_request 载荷超限（>%dB），拒发成员 %s",
                                RPC_PAYLOAD_LIMIT, server_name)
            return False
        with self._lock:
            conn = self._members.get(str(server_name))
            if conn is None or not conn.ready:
                return False
            if require_cap is not None and require_cap not in conn.caps:
                return False
            if len(conn.rpc_rids) >= RPC_PER_MEMBER_INFLIGHT:
                self.logger.warning("[cluster] 成员 %s 在途 rpc 已满（%d），暂拒新请求",
                                    server_name, len(conn.rpc_rids))
                return False
            if not self._enqueue_locked(conn, encode(MSG_RPC_REQUEST, payload, mid=mid)):
                overflow = True
            else:
                overflow = False
                conn.rpc_rids.add(str(mid))
        if overflow:
            self._drop_slow_member(conn)
            return False
        return self._submit(self._kick_factory(conn))

    def rpc_done(self, server_name: str, rid: str) -> None:
        """成员的一个 rpc_request 完成（rpc_result 到达）时释放额度。

        按 rid discard：同 rid 重复回执幂等，天然防双重递减。
        """
        with self._lock:
            conn = self._members.get(str(server_name))
            if conn is not None:
                conn.rpc_rids.discard(str(rid))

    def broadcast_rpc(self, kind: str, d: dict[str, Any], rid: str,
                      require_cap: str | None = None) -> list[str]:
        """向全部在线成员广播 rpc_request（能力位过滤），返回实际下发名单。"""
        with self._lock:
            names = [
                name for name, c in self._members.items()
                if c.ready and (require_cap is None or require_cap in c.caps)
            ]
        sent: list[str] = []
        for name in names:
            if self.send_rpc(name, kind, d, rid, require_cap=require_cap):
                sent.append(name)
        return sent

    def broadcast(self, t: str, d: dict[str, Any], *, exclude: str | None = None, mid: str | None = None) -> int:
        """广播给全部在线成员（可排除某成员），返回应送达数。"""
        with self._lock:
            targets = [
                c for n, c in self._members.items()
                if c.ready and (exclude is None or n != str(exclude))
            ]
        if not targets:
            return 0
        payload = encode(t, d, mid)
        return len(targets) if self._enqueue_and_kick(targets, payload) else 0

    def _prune_buffer_locked(self) -> None:
        """修剪补发缓冲（须持 self._lock）：容量 + TTL。"""
        now = time.monotonic()
        while self._replay_buffer:
            seq, ts, _ = self._replay_buffer[0]
            if len(self._replay_buffer) <= self._replay_buffer_size and (now - ts) <= self._replay_ttl:
                break
            self._replay_buffer.popleft()

    def fanout_event(
        self,
        *,
        domain: str,
        adapter_id: str,
        pack: dict[str, Any],
        message_id: Any,
    ) -> int:
        """把 QQ 事件扇出给全部在线成员（§2.4 流 1），返回应送达数。

        Phase 2.5：seq 分配 / 缓冲追加 / 目标采集在同一临界区完成——
        保证重连注册（_handle_conn 的补发快照）与实时扇出无缝衔接。
        """
        mid = str(message_id) if message_id is not None else None
        d = {
            "domain": domain,
            "adapter_id": adapter_id,
            "pack": pack,
            "message_id": message_id,
        }
        with self._lock:
            targets = [c for c in self._members.values() if c.ready]
            if self._replay_enabled and self._replay_buffer_size > 0:
                self._event_seq += 1
                payload = encode(MSG_EVENT, d, mid=mid, seq=self._event_seq)
                self._replay_buffer.append((self._event_seq, time.monotonic(), payload))
                self._prune_buffer_locked()
            else:
                payload = encode(MSG_EVENT, d, mid=mid)
        if not targets:
            return 0
        return len(targets) if self._enqueue_and_kick(targets, payload) else 0

    def broadcast_server_chat(self, *, source: str, sender: str, text: str, exclude: str | None = None) -> int:
        """跨服聊天扇出（§2.4 流 2 的第二段）。"""
        return self.broadcast(
            MSG_SERVER_CHAT,
            {"from": source, "sender": sender, "text": text},
            exclude=exclude,
        )

    def kick(self, server_name: str) -> bool:
        """主动断开某成员连接（传输原语：重连路径测试模拟服务端断连用）。"""
        with self._lock:
            conn = self._members.get(str(server_name))
            if conn is None:
                return False
            ws = conn.ws
        async def _kick() -> None:
            try:
                await ws.close(code=1000)
            except Exception:
                pass
        return self._submit(_kick)

    async def _broadcast_member_list_async(self) -> None:
        """asyncio 线程内广播成员表（入队 FIFO，welcome 之后送达）。"""
        with self._lock:
            table = {name: c.snapshot() for name, c in self._members.items()}
            targets = [c for c in self._members.values() if c.ready]
            payload = encode(MSG_MEMBER_LIST, {"members": table})
            for conn in targets:
                conn.outbox.append(payload)
                if conn.drain_task is None or conn.drain_task.done():
                    conn.drain_task = asyncio.get_running_loop().create_task(
                        self._drain(conn)
                    )

    def status(self) -> dict[str, Any]:
        """运行状态（/lumen cluster status 与 WebUI 用）。"""
        with self._lock:
            buffered = len(self._replay_buffer)
        return {
            "role": "gateway",
            "server_name": self.server_name,
            "listen": f"{self.host}:{self._actual_port or self.port}",
            "running": self._running,
            "protocol": PROTOCOL_VERSION,
            "heartbeat_interval": self.heartbeat_interval,
            "member_timeout": self.member_timeout,
            "members": self._member_table(),
            "replay": self._replay_enabled and self._replay_buffer_size > 0,
            "buffered_events": buffered,
            "send_failures": self._send_failures,
        }
