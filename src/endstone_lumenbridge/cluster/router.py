"""主服侧集群命令路由器（§2.4 流 3）。

绑定 / 解绑 / 执行命令的多服路由：选择器解析 → 本服立即执行 + 在线成员
经 ``command`` 通道路由 → ``command_result`` 回执（带超时）→ **逐服单独
回复**（每条回执一条消息：``[生存服] 绑定成功``），不再聚合为单条多行
消息——与单服回执及其它群消息的发送形态一致。

管理员预检：带参解绑与官方域 QQ 号代绑在主服统一判定一次，成员按
trust_admin 语义执行、不再重复鉴权——否则"仅路由到成员"的选择器会绕过
权限检查。

线程模型：``route()`` 在事件线程调用（本服执行与成员回执均异步到达）；
每条命令起一个短命守护线程轮询超时，仍在途未回执的目标到点后逐服
补发超时回执（reply 底层经适配器发送队列，线程安全）。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

from ..i18n import t as _t
from .protocol import MSG_COMMAND, truncate_text

# 成员回执等待上限（秒）：覆盖 run_on_main 调度 + allowlist 命令执行
COMMAND_RECEIPT_TIMEOUT = 8.0

# 结果轮询间隔（秒）
_POLL_INTERVAL = 0.05

# 本服显示名（server_name 为空时的兜底，gateway 角色校验已要求非空）
_FALLBACK_OWN_NAME = "gateway"

# 最近命令观测记录条数（/lumen cluster status 展示）
_RECENT_MAX = 10


class ClusterCommandRouter:
    """绑定/解绑/执行命令的多服路由（仅 gateway 角色创建）。"""

    def __init__(self, plugin: Any, timeout: float = COMMAND_RECEIPT_TIMEOUT) -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or getattr(plugin, "logger", None)
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        # rid -> {"targets": {服名: 回执文本|None}, "reply": callable}
        self._pending: dict[str, dict[str, Any]] = {}
        # 最近完成的命令（观测用）：(kind, 耗时秒, 服数, ok 服数)
        self._recent: deque[tuple[str, float, int, int]] = deque(maxlen=_RECENT_MAX)

    # ------------------------------------------------------------------
    # 路由入口
    # ------------------------------------------------------------------

    def route(
        self,
        *,
        kind: str,
        args: str,
        pack: dict[str, Any],
        reply: Any,
        local_executor: Callable[[str, Any], None],
    ) -> None:
        """解析选择器并把命令路由到本服 + 在线成员。

        kind: bind | unbind | exec
        args: 关键词之后的原文（可带 <服名|all> 选择器前缀）
        local_executor(rest, reply): 本服执行（rest 为剥掉选择器后的参数）
        """
        if kind not in ("bind", "unbind", "exec"):
            return
        wm = getattr(self.plugin, "whitelist_module", None)
        if wm is None:
            return
        known = wm._known_servers()
        selector = wm._match_server_selector(args, known)
        rest = args
        if selector is not None:
            parts = str(args).split(None, 1)
            rest = parts[1] if len(parts) > 1 else ""

        # 管理员预检（成员按 trust_admin 执行，不重复鉴权）
        if not self._precheck_admin(kind, rest, pack, wm, reply):
            return

        own = str(getattr(self.plugin, "server_name", "") or "") or _FALLBACK_OWN_NAME
        gateway = getattr(self.plugin, "cluster_gateway", None)
        online: list[str] = []
        if gateway is not None:
            online = [str(n) for n, info in (gateway.members() or {}).items() if info.get("online")]

        if selector is None or selector == "all":
            member_targets = online
            run_local = True
        elif selector == own:
            member_targets = []
            run_local = True
        elif selector in online:
            member_targets = [selector]
            run_local = False
        else:
            # 选择器命中已知服名但该服不在线：仅离线回执
            member_targets = []
            run_local = False

        # 快路径：无成员目标 → 本服直接执行、原样回复（与单服行为一致）
        if not member_targets and run_local:
            local_executor(rest, reply)
            return
        if not member_targets and not run_local:
            self._reply_no_prefix(reply, f"[{selector}] {_t('cluster.receipt_offline')}", True)
            return

        rid = uuid.uuid4().hex
        targets: dict[str, str | None] = {}
        if run_local:
            targets[own] = None
        for name in member_targets:
            targets[name] = None

        with self._lock:
            self._pending[rid] = {
                "targets": targets,
                "reply": reply,
                "kind": kind,
                "created": time.monotonic(),
            }

        if run_local:
            def capture(text: Any, quote: bool = False, *, _rid: str = rid, _own: str = own) -> None:
                self._store(_rid, _own, str(text))
            local_executor(rest, capture)

        for name in member_targets:
            sent = False
            if gateway is not None:
                sent = gateway.send_to(
                    name,
                    MSG_COMMAND,
                    {"rid": rid, "kind": kind, "args": rest, "pack": pack},
                    mid=rid,
                )
            if not sent:
                self._store(rid, name, _t("cluster.receipt_offline"))

        self._spawn_waiter(rid)

    # ------------------------------------------------------------------
    # 回执
    # ------------------------------------------------------------------

    def on_command_result(self, server_name: str, d: dict[str, Any]) -> None:
        """成员回执（gateway asyncio 线程调用）：到达即单独回复。"""
        rid = str(d.get("rid") or "")
        if not rid:
            return
        self._store(rid, str(server_name), str(d.get("message") or ""))

    def _store(self, rid: str, name: str, text: str) -> None:
        """写入回执并立即逐服单独回复（重复回执幂等忽略）。"""
        with self._lock:
            pending = self._pending.get(rid)
            if pending is None:
                return
            if pending["targets"].get(name) is not None:
                return
            pending["targets"][name] = text
            reply = pending["reply"]
        self._send_receipt(reply, name, text)

    def _send_receipt(self, reply: Any, name: str, text: str) -> None:
        """单条回执：``[服名] 文本`` 单独发送（不聚合、不合并多行）。"""
        try:
            # 每段已自带来源服名，跳过适配器层本服前缀注入（防双前缀），
            # 与其余群消息的「[服名] 内容」形态一致，只是不再等待聚合
            self._reply_no_prefix(reply, truncate_text(f"[{name}] {text}"), True)
        except Exception as e:  # noqa: BLE001 - 回执失败只记日志
            if self.logger:
                self.logger.error("[cluster] 回执发送失败: %s", e)

    def _spawn_waiter(self, rid: str) -> None:
        deadline = time.monotonic() + self.timeout

        def _wait() -> None:
            while time.monotonic() < deadline:
                with self._lock:
                    pending = self._pending.get(rid)
                    if pending is None:
                        return
                    if all(value is not None for value in pending["targets"].values()):
                        break
                time.sleep(_POLL_INTERVAL)
            self._finalize(rid)

        threading.Thread(target=_wait, name=f"lumen-cluster-cmd-{rid[:6]}", daemon=True).start()

    def _finalize(self, rid: str) -> None:
        """到点收尾：仍在途未回执的目标逐服单独补发超时回执。"""
        with self._lock:
            pending = self._pending.pop(rid, None)
            if pending is None:
                return
            elapsed = time.monotonic() - float(pending.get("created", time.monotonic()))
            texts = list(pending["targets"].items())
            reply = pending["reply"]
        # 观测记录（锁外组装，避免持有锁做 i18n 渲染）
        ok = sum(1 for _, text in texts if text is not None)
        with self._lock:
            self._recent.append((str(pending.get("kind") or ""), elapsed, len(texts), ok))
        for name, text in texts:
            if text is None:
                self._send_receipt(reply, name, _t("cluster.receipt_timeout"))

    @staticmethod
    def _reply_no_prefix(reply: Callable[..., Any], text: str, quote: bool) -> None:
        """经 reply 发群但跳过适配器层服名前缀注入。

        reply 由 dispatcher._build_reply 提供（支持 no_prefix 关键字）；旧式
        两参 reply（子插件/测试桩）回退为普通调用，保证不因签名差异炸掉回执。
        """
        try:
            reply(text, quote, no_prefix=True)
        except TypeError:
            reply(text, quote)

    # ------------------------------------------------------------------
    # 管理员预检
    # ------------------------------------------------------------------

    def _precheck_admin(self, kind: str, rest: str, pack: dict[str, Any], wm: Any, reply: Any) -> bool:
        """主服侧统一鉴权；通过返回 True，拒绝时已回执并返回 False。"""
        if kind == "unbind" and rest:
            if not wm._is_admin(pack):
                reply(_t("whitelist.reply.unbind_admin_only"), True)
                return False
        # bind 无需预检：QQ 号绑定成员与管理员同权直绑（主服/成员行为一致）
        return True

    def pending_count(self) -> int:
        """等待回执的命令数（测试与状态展示用）。"""
        with self._lock:
            return len(self._pending)

    def recent_commands(self) -> list[tuple[str, float, int, int]]:
        """最近完成的命令观测记录：(kind, 耗时秒, 目标服数, 回执服数)。"""
        with self._lock:
            return list(self._recent)
