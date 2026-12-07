"""集群管理 API（WebUI v2 分服双面板架构）。

端点总览：
- ``GET  /api/cluster/state``        角色状态 + 成员表（任意角色；选服页、
  总览切换模块、成员只读横幅共用）
- ``POST /api/cluster/rpc``          批量 rpc（gateway 限定；kind 白名单，
  config.set 过滤无关键；写类逐服写审计）——成员面板读写的唯一通道
- ``POST /api/cluster/token``        生成新 token（gateway；明文一次性返回，
  落盘只存 sha256；多服集群适配器卡片使用）
- ``GET  /api/cluster/audit``        审计日志尾部（gateway；系统页展示）

线程模型：rpc 批量等待在 HTTP 线程阻塞（每连接一线程），逐服回执聚合
至多 ``timeout + 2s``；审计写入独立锁内追加，不阻塞响应。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from typing import Any

from ...cluster.protocol import (
    CAP_CHAT_FILTER,
    CAP_CONFIG,
    CAP_LOGS,
    CAP_NODE,
    CAP_PIP,
    CAP_RULES,
    CAP_SUBPLUGIN,
    CAP_WHITELIST,
    CAP_XBOX_LOOKUP,
    RPC_PER_MEMBER_INFLIGHT,
    payload_too_large,
)
from .base import RouteMixin


def _rpc_reject_reason(plugin: Any, name: str, cap: str | None) -> str:
    """submit_cluster_rpc 失败时的细分原因。

    此前统一报 ``offline_or_busy``：离线、在途满（4）、能力位不符三种情况
    前端无法区分（老成员未声明能力位时表现为"明明在线却一直失败"）。
    """
    gateway = getattr(plugin, "cluster_gateway", None)
    if gateway is None:
        return "no_gateway"
    try:
        if not gateway.is_member_online(name):
            return "offline"
    except Exception:
        return "offline"
    try:
        if cap and cap not in gateway.member_caps(name):
            return "no_capability"
        snap = (gateway.members() or {}).get(name) or {}
        if int(snap.get("rpc_inflight") or 0) >= RPC_PER_MEMBER_INFLIGHT:
            return "inflight_full"
    except Exception:
        pass
    return "busy"

# WebUI 批量 rpc 可用 kind 白名单（能力位由 kind 前缀推断）。
# NodeScope 后端唯一事实源（HANDOVER §7.1）：只有 node-local 资源可经本
# 通道下发；gateway-global 资源（连接增删改 / 框架更新 / 服务器重载 /
# 市场任务 / token）绝不进此表——其本地路由由 forbid_member_panel_scope
# 守卫（X-Lumen-Panel 作用域断言）保护。
_KIND_CAPS: dict[str, str] = {
    "config.get": CAP_CONFIG,
    "config.set": CAP_CONFIG,
    "rules.list": CAP_RULES,
    "rules.save": CAP_RULES,
    "whitelist.list": CAP_WHITELIST,
    "whitelist.unbind": CAP_WHITELIST,
    "subplugin.list": CAP_SUBPLUGIN,
    "subplugin.config.get": CAP_SUBPLUGIN,
    "subplugin.config.set": CAP_SUBPLUGIN,
    "subplugin.toggle": CAP_SUBPLUGIN,
    "subplugin.uninstall": CAP_SUBPLUGIN,
    "subplugin.install": CAP_SUBPLUGIN,
    "subplugin.reload": CAP_SUBPLUGIN,
    "subplugin.deps.install": CAP_SUBPLUGIN,
    "subplugin.deps.sources": CAP_SUBPLUGIN,
    "subplugin.deps.endstone": CAP_SUBPLUGIN,
    "subplugin.files": CAP_SUBPLUGIN,
    "subplugin.file.get": CAP_SUBPLUGIN,
    "subplugin.file.set": CAP_SUBPLUGIN,
    "pip.list": CAP_PIP,
    "pip.install": CAP_PIP,
    "pip.uninstall": CAP_PIP,
    "logs.tail": CAP_LOGS,
    "chat_filter.get": CAP_CHAT_FILTER,
    "chat_filter.set": CAP_CHAT_FILTER,
    "chat_filter.import": CAP_CHAT_FILTER,
    "xbox_lookup": CAP_XBOX_LOOKUP,
    "node.info.get": CAP_NODE,
    "node.cluster.update": CAP_NODE,
}

# 写类 kind：逐服回执后写操作审计
_WRITE_KINDS = frozenset({
    "config.set", "rules.save",
    "subplugin.config.set", "subplugin.toggle", "subplugin.uninstall",
    "subplugin.install", "subplugin.reload",
    "subplugin.deps.install", "subplugin.deps.endstone",
    "subplugin.file.set",
    "pip.install", "pip.uninstall",
    "chat_filter.set", "chat_filter.import",
    "whitelist.unbind",
    "node.cluster.update",
})

# config.set 批量套用禁改键（无关键过滤：成员身份/面板安全/连接凭据）
_CONFIG_BATCH_FORBIDDEN = frozenset({
    "cluster", "webui", "connections", "server_name", "language", "admin_keys",
})

# 批量 rpc 单次上限（防一次请求打满成员在途配额 RPC_PER_MEMBER_INFLIGHT=4）
_MAX_BATCH_SERVERS = 16

# 单服 rpc 默认超时（秒）；WebUI 可传 1..30
_RPC_TIMEOUT_DEFAULT = 10.0
_RPC_TIMEOUT_MAX = 30.0


def _normalize_rpc_args(kind: str, args: dict[str, Any]) -> dict[str, Any] | None:
    """写类 kind 的网关侧参数归一化：不合法返回 None（回 400）。

    只保留该 kind 需要的键，成员侧仍会按各自口径二次校验（双层防线）。
    """
    name = str(args.get("name") or "").strip()
    if kind == "subplugin.config.get":
        if not name:
            return None
        return {"name": name}
    if kind == "subplugin.config.set":
        values = args.get("values")
        if not name or not isinstance(values, dict) or not values:
            return None
        return {"name": name, "values": values}
    if kind == "subplugin.toggle":
        enable = args.get("enable")
        if not name or not isinstance(enable, bool):
            return None
        return {"name": name, "enable": enable}
    if kind == "subplugin.uninstall":
        if not name:
            return None
        return {"name": name}
    if kind == "subplugin.install":
        url = str(args.get("url") or "").strip()
        data_b64 = str(args.get("data_b64") or "")
        sha256 = str(args.get("sha256") or "").strip().lower()
        if bool(url) == bool(data_b64):  # 二选一
            return None
        if url and not url.startswith(("http://", "https://")):
            return None
        if sha256 and len(sha256) != 64:
            return None
        if url:
            return {"url": url, "sha256": sha256}
        # zip 数据直传：大小交 payload_too_large 统一上限（256KB）
        return {"data_b64": data_b64, "sha256": sha256}
    if kind == "node.cluster.update":
        patch = args.get("patch")
        if not isinstance(patch, dict) or not patch:
            return None
        allowed = {"sync", "cross_server_chat", "degrade_notify"}
        if not all(str(k) in allowed for k in patch):
            return None
        return {"patch": patch}
    if kind == "pip.install":
        packages = args.get("packages")
        if (
            not isinstance(packages, list)
            or not packages
            or not all(isinstance(p, str) and p.strip() for p in packages)
        ):
            return None
        from ...ecosystem.pip_manager import PipManager

        if not all(PipManager._is_valid_package_arg(p) for p in packages):
            return None
        return {"packages": packages}
    if kind == "pip.uninstall":
        package = args.get("package")
        if not isinstance(package, str) or not package.strip():
            return None
        return {"package": package.strip()}
    if kind == "subplugin.reload":
        name = str(args.get("name") or "").strip()
        return {"name": name}  # 空 name = 全部重载（成员侧同口径）
    if kind == "subplugin.deps.install":
        if not name:
            return None
        return {"name": name}
    if kind == "subplugin.deps.sources":
        if not name:
            return None
        return {"name": name}
    if kind == "subplugin.deps.endstone":
        url = str(args.get("url") or "").strip()
        data_b64 = str(args.get("data_b64") or "")
        filename = str(args.get("filename") or "").strip()
        sha256 = str(args.get("sha256") or "").strip().lower()
        if bool(url) == bool(data_b64):  # 二选一
            return None
        if data_b64 and not filename:
            return None
        if sha256 and len(sha256) != 64:
            return None
        if url:
            if not url.startswith(("http://", "https://")):
                return None
            return {"url": url, "sha256": sha256}
        return {"data_b64": data_b64, "filename": filename, "sha256": sha256}
    if kind == "subplugin.files":
        if not name:
            return None
        return {"name": name}
    if kind == "subplugin.file.get":
        path = str(args.get("path") or "").strip()
        if not name or not path:
            return None
        return {"name": name, "path": path}
    if kind == "subplugin.file.set":
        path = str(args.get("path") or "").strip()
        content = args.get("content")
        # 空串合法（清空文件）：与本地 subplugin.file.post 口径一致，
        # 此前成员面板无法把文件清空。
        if not name or not path or not isinstance(content, str):
            return None
        if len(content) > 200_000:  # 载荷安全余量（成员侧另有 180K 硬限）
            return None
        return {"name": name, "path": path, "content": content}
    if kind == "chat_filter.set":
        cfg = args.get("config")
        words = args.get("words")
        if not isinstance(cfg, dict) and not isinstance(words, list):
            return None
        out: dict[str, Any] = {}
        if isinstance(cfg, dict):
            out["config"] = cfg
        if isinstance(words, list):
            out["words"] = words
        return out
    if kind == "chat_filter.import":
        file = str(args.get("file") or "").strip()
        text = str(args.get("text") or "")
        name_in = str(args.get("name") or "import.txt")
        if bool(file) == bool(text):  # 二选一
            return None
        if file:
            return {"file": file}
        if len(text) > 200_000:  # 载荷安全余量（成员侧另有 180K 硬限）
            return None
        return {"text": text, "name": name_in}
    if kind == "whitelist.unbind":
        qq = str(args.get("qq") or "").strip()
        domain = str(args.get("domain") or "qq")
        if not qq or domain not in ("qq", "official"):
            return None
        return {"qq": qq, "domain": domain}
    return args


class ClusterApi(RouteMixin):
    """集群管理端点（standalone 角色返回空态，页面自动隐藏集群 UI）。"""

    # ------------------------------------------------------------------
    # 角色状态（任意角色）
    # ------------------------------------------------------------------

    def api_cluster_state(self, m: re.Match, query: dict[str, str]) -> None:
        plugin = self.plugin
        role = plugin.cluster_role
        data: dict[str, Any] = {
            "role": role,
            "cluster_enabled": bool(getattr(plugin, "cluster_enabled", True)),
            "server_name": plugin.server_name,
            "connected": False,
            "members": {},
        }
        gateway = plugin.cluster_gateway
        member = plugin.cluster_member
        if gateway is not None:
            data["connected"] = gateway.is_running
            data["listen"] = f"{gateway.host}:{gateway.actual_port or gateway.port}"
        elif member is not None:
            data["connected"] = bool(member.is_connected)
            data["gateway_url"] = member.gateway_url
            data["member_webui"] = bool(plugin.cluster_config.get("member_webui", True))
        if role != "standalone":
            data["members"] = plugin.cluster_members_view()
            data["member_count"] = len(data["members"])
        self._send_json({"code": 200, "data": data})

    # ------------------------------------------------------------------
    # 批量 rpc（gateway 限定）
    # ------------------------------------------------------------------

    def api_cluster_rpc(self, m: re.Match, query: dict[str, str]) -> None:
        plugin = self.plugin
        if plugin.cluster_gateway is None:
            self.api_error(403, "webui.msg.cluster_gateway_only")
            return
        body = self.read_json_dict()
        if body is None:
            return
        kind = str(body.get("kind") or "")
        cap = _KIND_CAPS.get(kind)
        if cap is None:
            self.api_error(400, "webui.msg.cluster_rpc_kind_rejected", kind=kind[:64])
            return
        servers = body.get("servers")
        if (
            not isinstance(servers, list)
            or not servers
            or not all(isinstance(s, str) and s.strip() for s in servers)
        ):
            self.api_error(400, "webui.msg.cluster_servers_required")
            return
        servers = [s.strip() for s in servers]
        # 去重（保序）：重复服名会让 results 键碰撞、同一成员在途额度翻倍
        servers = list(dict.fromkeys(servers))
        if len(servers) > _MAX_BATCH_SERVERS:
            self.api_error(400, "webui.msg.cluster_batch_limit", limit=_MAX_BATCH_SERVERS)
            return
        args = body.get("args")
        if not isinstance(args, dict):
            args = {}
        if kind == "config.set":
            patch = args.get("patch")
            if not isinstance(patch, dict) or not patch:
                self.api_error(400, "webui.msg.invalid_body")
                return
            forbidden = {k for k in patch if str(k) in _CONFIG_BATCH_FORBIDDEN}
            if forbidden:
                self.api_error(403, "webui.msg.cluster_config_forbidden",
                               keys=", ".join(sorted(forbidden))[:200])
                return
            args = {"patch": patch}
        else:
            # 写类 kind 参数归一化（不合法直接 400，不打到成员）
            normalized = _normalize_rpc_args(kind, args)
            if normalized is None:
                self.api_error(400, "webui.msg.invalid_body")
                return
            args = normalized
        if payload_too_large(dict(args, kind=kind, servers=servers)):
            self.api_error(413, "webui.msg.cluster_payload_too_large")
            return
        try:
            timeout = float(body.get("timeout") or _RPC_TIMEOUT_DEFAULT)
        except (TypeError, ValueError):
            timeout = _RPC_TIMEOUT_DEFAULT
        timeout = max(1.0, min(timeout, _RPC_TIMEOUT_MAX))

        results: dict[str, dict[str, Any]] = {}
        events: dict[str, threading.Event] = {}
        origin_ip = self.client_ip()
        audit = getattr(plugin, "_cluster_audit", None)

        for name in servers:
            event = threading.Event()
            box: dict[str, Any] = {"ok": False, "reason": "pending"}
            results[name] = box
            events[name] = event

            def on_result(payload: dict[str, Any], _box: dict = box, _event: threading.Event = event) -> None:
                _box.clear()
                _box.update(payload)
                _event.set()

            if not plugin.submit_cluster_rpc(
                name, kind, args, on_result, timeout=timeout, require_cap=cap
            ):
                box.clear()
                box.update({"ok": False, "reason": _rpc_reject_reason(plugin, name, cap)})
                event.set()

        deadline = time.monotonic() + timeout + 2.0
        for name, event in events.items():
            if event.is_set():
                continue
            remain = max(0.0, deadline - time.monotonic())
            if not event.wait(timeout=remain):
                results[name].clear()
                results[name].update({"ok": False, "reason": "rpc_timeout"})
        if kind in _WRITE_KINDS and audit is not None:
            rid_base = uuid.uuid4().hex[:8]
            for name in servers:
                outcome = results.get(name) or {}
                audit.log(
                    kind, name, actor="webui", origin_ip=origin_ip,
                    rid=f"{rid_base}-{name[:32]}",
                    detail={"ok": bool(outcome.get("ok")),
                            "reason": str(outcome.get("reason") or "")[:120]},
                )
        self._send_json({"code": 200, "data": {"results": results, "kind": kind}})

    # ------------------------------------------------------------------
    # 连接管理（gateway）
    # ------------------------------------------------------------------

    def api_cluster_token(self, m: re.Match, query: dict[str, str]) -> None:
        """生成新集群 token：明文一次性返回；落盘只存 sha256，不写日志。"""
        plugin = self.plugin
        if self.forbid_member_panel_scope():  # token 治理 = gateway-global
            return
        if plugin.cluster_gateway is None:
            self.api_error(403, "webui.msg.cluster_gateway_only")
            return
        connections = getattr(plugin, "connections", None)
        card = connections.cluster_card() if connections else None
        if card is None:
            self.api_error(403, "webui.msg.cluster_gateway_only")
            return
        import secrets

        token = secrets.token_urlsafe(32)
        try:
            # 写入集群卡片（gateway 角色下 update 归一化存 sha256）并热重载网关生效
            connections.update(str(card.get("id") or ""), {
                "token": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            })
            plugin.reload_cluster_connection()
        except Exception as e:  # noqa: BLE001
            self.api_error(500, "webui.msg.config_save_failed", error=str(e)[:200])
            return
        audit = getattr(plugin, "_cluster_audit", None)
        if audit is not None:
            audit.log("cluster.token.regenerate", "gateway",
                      actor="webui", origin_ip=self.client_ip())
        # 明文只出现在本次响应（不落日志 / 不落盘）
        self._send_json({"code": 200, "data": {"token": token}})

    # ------------------------------------------------------------------
    # 审计（gateway）
    # ------------------------------------------------------------------

    def api_cluster_audit(self, m: re.Match, query: dict[str, str]) -> None:
        audit = getattr(self.plugin, "_cluster_audit", None)
        if audit is None:
            self.api_error(403, "webui.msg.cluster_gateway_only")
            return
        try:
            limit = int(query.get("limit") or 100)
        except (TypeError, ValueError):
            limit = 100
        self._send_json({"code": 200, "data": audit.tail(limit)})
