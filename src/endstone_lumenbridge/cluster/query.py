"""网关侧 query / rpc 通道协调器（Phase 4a）。

三条通道的网关侧逻辑：
- ``query``（成员 → 网关）：kind=member_table 直读成员表回执；
  kind=xbox_lookup 先查网关本地绑定，未命中再广播 ``rpc_request`` 聚合
  在线成员结果（能力位过滤），窗口内任一命中即回，超时回 None 兜底。
- ``rpc_request``（网关 → 成员）：聚合用 ``rpc_rid`` 与成员的 ``query rid``
  分离；成员 ``rpc_result``（带 rpc_rid）经 ``_rpc_map`` 路由回聚合上下文。
- 网关本进程查询（``gateway_lookup``）：任意线程阻塞至多 timeout 秒，
  本地命中即返；供 ctx.cluster 与内部跨服聚合复用。

线程模型：``handle_member_query`` / ``on_rpc_result`` 在网关 asyncio 线程
调用（内部只做锁保护下的登记 + 快查询，等待由短命 waiter 线程承担）；
``gateway_lookup`` 可在任意线程阻塞等待。
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable

from .protocol import (
    CAP_XBOX_LOOKUP,
    MSG_QUERY_RESULT,
    RPC_AGGREGATE_TIMEOUT,
    payload_too_large,
    truncate_text,
)

# 结果轮询间隔（秒，对齐 router 的 waiter 模式）
_POLL_INTERVAL = 0.05

# 网关本地命中时回执中的来源标记
_ORIGIN_GATEWAY = "gateway"


class ClusterQueryCoordinator:
    """query / rpc 聚合协调器（仅 gateway 角色创建）。"""

    def __init__(self, plugin: Any, aggregate_timeout: float = RPC_AGGREGATE_TIMEOUT) -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or getattr(plugin, "logger", None)
        self.aggregate_timeout = max(0.5, float(aggregate_timeout))
        self._lock = threading.Lock()
        # rpc_rid -> query_rid：成员 rpc 回执路由回聚合上下文
        self._rpc_map: dict[str, str] = {}
        # query_rid -> 聚合上下文（成员查询与网关本进程查询共用）
        self._pending: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 入口：成员 query（gateway asyncio 线程调用）
    # ------------------------------------------------------------------

    def handle_member_query(self, server_name: str, d: dict[str, Any], mid: Any) -> None:
        """处理成员的 query：kind=member_table / xbox_lookup。"""
        gateway = getattr(self.plugin, "cluster_gateway", None)
        if gateway is None:
            return
        rid = str(d.get("rid") or "")
        kind = str(d.get("kind") or "")
        origin = str(server_name)
        if not rid or not kind:
            self._reply(gateway, origin, rid, {"ok": False, "reason": "bad_request"})
            return
        if payload_too_large(d):
            self._reply(gateway, origin, rid, {"ok": False, "reason": "payload_too_large"})
            return
        if kind == "member_table":
            self._reply(gateway, origin, rid, {
                "ok": True, "data": {"members": gateway.members()},
            })
            return
        if kind == "xbox_lookup":
            number = str(d.get("qq") or "").strip()
            if not number:
                self._reply(gateway, origin, rid, {"ok": False, "reason": "bad_request"})
                return
            self._lookup_and_reply(gateway, origin, rid, number)
            return
        self._reply(gateway, origin, rid, {"ok": False, "reason": "unknown_kind"})

    # ------------------------------------------------------------------
    # 成员 rpc 回执路由（gateway asyncio 线程调用）
    # ------------------------------------------------------------------

    def handles(self, rid: str) -> bool:
        """该 rid 是否属于聚合器在途的 rpc（外部 rpc pending 分流用）。"""
        with self._lock:
            return str(rid) in self._rpc_map

    def on_rpc_result(self, server_name: str, d: dict[str, Any]) -> None:
        """成员的 rpc_result：递减在途、路由回聚合上下文。"""
        rid = str(d.get("rid") or "")
        if not rid:
            return
        with self._lock:
            query_rid = self._rpc_map.pop(rid, None)
        # 在途额度必须无条件释放：聚合已超时终结（_finalize 先 pop 了
        # _rpc_map）时 query_rid 为 None，早退会漏掉 rpc_done → 该成员
        # 4 个在途额度被慢慢耗尽，直到重连才能再收 rpc。rpc_done 按 rid
        # discard，重复回执幂等，不会双重递减。
        gateway = getattr(self.plugin, "cluster_gateway", None)
        if gateway is not None:
            gateway.rpc_done(server_name, rid)
        if query_rid is None:
            return  # 重复/迟到的回执：额度已释放，无需再路由
        with self._lock:
            pending = self._pending.get(query_rid)
            if pending is None:
                return
            pending["targets"][str(server_name)] = {
                "ok": bool(d.get("ok")), "xbox": d.get("xbox"),
            }

    # ------------------------------------------------------------------
    # 网关本进程查询（任意线程，阻塞至多 timeout 秒）
    # ------------------------------------------------------------------

    def gateway_lookup(self, qq: int | str, timeout: float | None = None) -> tuple[str | None, str | None]:
        """网关本地 + 在线成员的绑定聚合，返回 (xbox, found_on)。"""
        local = self._local_lookup(str(qq))
        if local:
            return local, _ORIGIN_GATEWAY
        gateway = getattr(self.plugin, "cluster_gateway", None)
        if gateway is None:
            return None, None
        timeout = self.aggregate_timeout if timeout is None else max(0.5, float(timeout))
        query_rid = uuid.uuid4().hex
        event = threading.Event()
        box: list[tuple[str | None, str | None]] = [(None, None)]

        def on_done(xbox: str | None, found_on: str | None) -> None:
            box[0] = (xbox, found_on)
            event.set()

        with self._lock:
            self._pending[query_rid] = {
                "kind": "xbox_lookup", "origin": "local",
                "callback": on_done, "event": event,
                "targets": {}, "created": time.monotonic(),
            }
        sent = self._fanout_lookup_rpc(gateway, query_rid, str(qq))
        if not sent:
            self._finalize(gateway, query_rid, None, None)
            return None, None
        # waiter 线程在窗口内轮询命中/齐回执/超时并 finalize（回调+set event）
        self._spawn_waiter(gateway, query_rid)
        if not event.wait(timeout=timeout + 1.0):
            self._finalize(gateway, query_rid, None, None)
        return box[0]

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _local_lookup(self, number: str) -> str | None:
        wl = getattr(self.plugin, "whitelist_module", None)
        if wl is None:
            return None
        try:
            return wl.get_xbox_by_qq_number(number)
        except Exception:  # noqa: BLE001
            return None

    def _fanout_lookup_rpc(self, gateway: Any, query_rid: str, number: str) -> list[str]:
        """广播 xbox_lookup rpc 给有能力的在线成员，登记路由表。

        竞态防护：必须**先**登记 ``_rpc_map[rpc_rid]`` 再广播——本地回环下
        成员的 rpc_result 可能早于本线程完成登记，后登记会把早到的回执当
        未知 rid 丢弃，聚合只能等满超时窗口返回 None。
        """
        rpc_rid = uuid.uuid4().hex
        with self._lock:
            pending = self._pending.get(query_rid)
            if pending is None:
                return []
            pending["rpc_rid"] = rpc_rid
            self._rpc_map[rpc_rid] = query_rid
        sent = gateway.broadcast_rpc(
            CAP_XBOX_LOOKUP, {"qq": number}, rpc_rid, require_cap=CAP_XBOX_LOOKUP
        )
        with self._lock:
            pending = self._pending.get(query_rid)
            if pending is None or not sent:
                # 查询已终结或无人可发：回滚路由登记，防 rid 泄漏
                self._rpc_map.pop(rpc_rid, None)
                return []
            pending["rpc_members"] = list(sent)
            # 早到回执可能已写入 targets（on_rpc_result 跑在 gateway asyncio
            # 线程，本地回环下可先于本线程拿到锁）——仅补齐缺失成员的 None
            # 占位，绝不覆盖已收到的回执
            for name in sent:
                pending["targets"].setdefault(name, None)
        return sent

    def _lookup_and_reply(self, gateway: Any, origin: str, rid: str, number: str) -> None:
        """成员发起的 xbox_lookup：本地查 → 未命中广播聚合 → 回 query_result。"""
        local = self._local_lookup(number)
        if local:
            self._reply(gateway, origin, rid, {
                "ok": True, "xbox": local, "found_on": _ORIGIN_GATEWAY,
            })
            return
        query_rid = rid  # 成员的 query rid 原样用于回执关联
        with self._lock:
            self._pending[query_rid] = {
                "kind": "xbox_lookup", "origin": origin,
                "callback": None, "event": None,
                "targets": {}, "created": time.monotonic(),
            }
        sent = self._fanout_lookup_rpc(gateway, query_rid, number)
        if not sent:
            self._finalize(gateway, query_rid, None, None)
            return
        self._spawn_waiter(gateway, query_rid)

    def _spawn_waiter(self, gateway: Any, query_rid: str) -> None:
        deadline = time.monotonic() + self.aggregate_timeout

        def _wait() -> None:
            while True:
                with self._lock:
                    pending = self._pending.get(query_rid)
                    if pending is None:
                        return
                    hit = next(
                        (name for name, r in pending["targets"].items()
                         if r is not None and r.get("ok") and r.get("xbox")),
                        None,
                    )
                    if hit is not None:
                        xbox = str(pending["targets"][hit]["xbox"])
                        break
                    if all(r is not None for r in pending["targets"].values()):
                        xbox = None
                        hit = None
                        break
                if time.monotonic() >= deadline:
                    xbox = None
                    hit = None
                    break
                time.sleep(_POLL_INTERVAL)
            self._finalize(gateway, query_rid, xbox, hit)

        threading.Thread(target=_wait, name=f"lumen-query-{query_rid[:6]}", daemon=True).start()

    def _finalize(self, gateway: Any, query_rid: str, xbox: str | None, found_on: str | None) -> None:
        with self._lock:
            pending = self._pending.pop(query_rid, None)
            rpc_rid = (pending or {}).get("rpc_rid")
            if rpc_rid:
                self._rpc_map.pop(rpc_rid, None)
            if pending is None:
                return
            origin = pending["origin"]
            callback = pending["callback"]
            event = pending["event"]
        if callback is not None:
            try:
                callback(xbox, found_on)
            except Exception:  # noqa: BLE001
                pass
        if event is not None:
            event.set()
        # origin="local" 是网关本进程查询，无 query_result 可回
        if origin != "local":
            self._reply(gateway, origin, query_rid, {
                "ok": True, "xbox": xbox, "found_on": found_on,
            })

    def _reply(self, gateway: Any, origin: str, rid: str, payload: dict[str, Any]) -> None:
        try:
            data = dict(payload)
            data["rid"] = rid
            if "xbox" in data and data["xbox"]:
                data["xbox"] = truncate_text(str(data["xbox"]), 128)
            gateway.send_to(origin, MSG_QUERY_RESULT, data, mid=rid)
        except Exception:  # noqa: BLE001
            pass

    def pending_count(self) -> int:
        """在途聚合数（测试与状态展示用）。"""
        with self._lock:
            return len(self._pending)
