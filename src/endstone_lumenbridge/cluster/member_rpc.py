"""成员侧 rpc_request 处理器集合（分服双面板架构能力面）。

能力面（capability → kind）：

- ``config``   ：``config.get``（脱敏快照）/ ``config.set``（白名单键批量套用）
- ``rules``    ：``rules.list`` / ``rules.save``（本地规则，成员面板正则页）
- ``whitelist``：``whitelist.list``（绑定表快照）
- ``subplugin``：``subplugin.list``（清单快照）/ ``subplugin.config.get``
                （配置表单 schema 快照）/ ``subplugin.config.set``
                （配置表单套用）/ ``subplugin.toggle``（启停）/
                ``subplugin.uninstall``（卸载）/ ``subplugin.install``
                （远程安装：URL 直装或 zip 字节流）
- ``pip``      ：``pip.list``（已装包清单）/ ``pip.install`` / ``pip.uninstall``
- ``logs``     ：``logs.tail``（logbuffer 环形缓冲尾部 N 条）
- ``node``     ：``node.info.get``（本节点集群卡片脱敏快照 + 适配器状态
                摘要，供主服面板成员视图渲染"集群设置"页）/
                ``node.cluster.update``（窄白名单写：sync / 跨服聊天 /
                降级提示；身份与安全字段一律拒改）

v1.3 NodeScope 长尾 kinds（``member_rpc_v13.py`` 的 ``MemberRpcExtension``，
经 ``handle`` 委托分派）：``subplugin.reload`` / ``subplugin.deps.*`` /
``subplugin.files`` / ``subplugin.file.get|set`` / ``chat_filter.*`` /
``whitelist.unbind``——详见扩展模块 docstring。

线程模型（HANDOFF 坑位 8）：``handle`` 在成员 asyncio 线程调用，只读快照
类直接回执（快）；pip.list（子进程）与写类（config.set / rules.save）拆
后台线程完成后回执——``member.send`` 持连接锁，线程安全。

安全：``config.set`` 拒绝 ``cluster`` / ``webui`` 段与 ``server_name``
（防经网关批量通道降级成员的集群身份与面板安全）；``subplugin.*`` 名称经
loader 的 ``_is_safe_name`` 二次校验（防路径穿越）；``pip.*`` 复用
``PipManager._is_valid_package_arg``（防选项注入 / VCS URL 投毒，受保护包
由 manager 自身拒绝）；回执载荷统一过 ``payload_too_large``（超限回
``result_too_large``，网关侧提示分批拉取）。
"""

from __future__ import annotations

import threading
from typing import Any, Callable

# config.set 禁改段（成员身份与安全边界；网关侧另有无关键过滤，双层防线）
_CONFIG_SET_FORBIDDEN = frozenset({"cluster", "webui", "server_name"})

# logs.tail 单次返回条数上限（防载荷超限）
_LOGS_TAIL_MAX = 200

ReplyFn = Callable[[dict[str, Any]], None]


class MemberRpcHandler:
    """成员 rpc_request 分派器（member 角色创建）。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        # v1.3 NodeScope 长尾能力面（member_rpc_v13）：组合而非继承，保持
        # 本文件原有 19 个 kind 分派不动；新 kind 全部在扩展表分发
        from .member_rpc_v13 import MemberRpcExtension

        self._ext = MemberRpcExtension(plugin)

    # ------------------------------------------------------------------
    # 入口（成员 asyncio 线程调用）
    # ------------------------------------------------------------------

    def handle(self, kind: str, d: dict[str, Any], reply: ReplyFn) -> None:
        """按 kind 分派；未知 kind 回 unknown_kind。"""
        table = {
            "xbox_lookup": self._kind_xbox_lookup,
            "config.get": self._kind_config_get,
            "config.set": self._kind_config_set,
            "rules.list": self._kind_rules_list,
            "rules.save": self._kind_rules_save,
            "whitelist.list": self._kind_whitelist_list,
            "subplugin.list": self._kind_subplugin_list,
            "subplugin.config.get": self._kind_subplugin_config_get,
            "subplugin.config.set": self._kind_subplugin_config_set,
            "subplugin.toggle": self._kind_subplugin_toggle,
            "subplugin.uninstall": self._kind_subplugin_uninstall,
            "subplugin.install": self._kind_subplugin_install,
            "pip.list": self._kind_pip_list,
            "pip.install": self._kind_pip_install,
            "pip.uninstall": self._kind_pip_uninstall,
            "logs.tail": self._kind_logs_tail,
            "node.info.get": self._kind_node_info_get,
            "node.cluster.update": self._kind_node_cluster_update,
        }
        fn = table.get(kind)
        if fn is None and self._ext is not None:
            fn = self._ext.table().get(kind)
        if fn is None:
            reply({"ok": False, "reason": "unknown_kind"})
            return
        try:
            fn(d, reply)
        except Exception as e:  # noqa: BLE001 - 单 kind 失败不炸连接
            reply({"ok": False, "reason": "error", "error": str(e)[:200]})

    # ------------------------------------------------------------------
    # 只读快照类（asyncio 线程内直接执行，快返回）
    # ------------------------------------------------------------------

    def _kind_xbox_lookup(self, d: dict[str, Any], reply: ReplyFn) -> None:
        number = str(d.get("qq") or "").strip()
        xbox = ""
        wl = self.plugin.whitelist_module
        if number and wl is not None:
            try:
                xbox = wl.get_xbox_by_qq_number(number) or ""
            except Exception:  # noqa: BLE001
                xbox = ""
        reply({"ok": True, "xbox": xbox})

    def _kind_config_get(self, d: dict[str, Any], reply: ReplyFn) -> None:
        import json as _json

        from ..webui.sensitive import mask_sensitive

        cm = self.plugin.config_manager
        if cm is None:
            reply({"ok": False, "reason": "no_config"})
            return
        try:
            snapshot = cm.snapshot() if hasattr(cm, "snapshot") else cm.data
            data = _json.loads(_json.dumps(snapshot))
        except Exception as e:  # noqa: BLE001
            reply({"ok": False, "reason": "error", "error": str(e)[:200]})
            return
        mask_sensitive(data)
        reply({"ok": True, "config": data})

    def _kind_rules_list(self, d: dict[str, Any], reply: ReplyFn) -> None:
        import copy as _copy

        regex = self.plugin.regex_module
        if regex is None:
            reply({"ok": True, "rules": []})
            return
        rules = getattr(regex, "snapshot_rules", None)
        rules = rules() if callable(rules) else _copy.deepcopy(regex.rules)
        reply({"ok": True, "rules": rules})

    def _kind_whitelist_list(self, d: dict[str, Any], reply: ReplyFn) -> None:
        wl = self.plugin.whitelist_module
        if wl is None:
            reply({"ok": True, "entries": []})
            return
        entries = wl.snapshot(None) if d.get("all_domains") else wl.snapshot(
            str(d.get("domain") or "") if d.get("domain") in ("qq", "official") else None
        )
        reply({"ok": True, "entries": entries})

    def _kind_subplugin_list(self, d: dict[str, Any], reply: ReplyFn) -> None:
        mgr = self.plugin.subplugin_manager
        if mgr is None:
            reply({"ok": True, "subplugins": []})
            return
        webui = getattr(self.plugin, "webui", None)
        schemas = getattr(webui, "plugins_config_schema", None)
        items: list[dict[str, Any]] = []
        # 锁内转纯 dict，避免锁外被并发改写（对齐 subplugins_api）
        with mgr._lock:
            for name, sp in mgr.subplugins.items():
                manifest = sp.manifest if isinstance(sp.manifest, dict) else {}
                items.append({
                    "name": name,
                    "version": manifest.get("version", "?"),
                    "description": manifest.get("desc", ""),
                    "load": manifest.get("load", True),
                    "loaded": sp.loaded,
                    "error": sp.error,
                    "has_config": bool(isinstance(schemas, dict) and name in schemas),
                })
        reply({"ok": True, "subplugins": items})

    def _kind_logs_tail(self, d: dict[str, Any], reply: ReplyFn) -> None:
        try:
            limit = int(d.get("limit") or 100)
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, _LOGS_TAIL_MAX))
        cache = self.plugin.log_buffer.cache
        reply({"ok": True, "logs": cache[-limit:]})

    # ------------------------------------------------------------------
    # 后台线程类（子进程 / 写盘）
    # ------------------------------------------------------------------

    def _kind_pip_list(self, d: dict[str, Any], reply: ReplyFn) -> None:
        def run() -> None:
            try:
                with self.plugin._pip_manager_lock:
                    mgr = self.plugin._pip_manager
                    if mgr is None:
                        from ..ecosystem.pip_manager import PipManager

                        mgr = PipManager(self.plugin.config_manager.data, self.plugin.logger)
                        self.plugin._pip_manager = mgr
                if not getattr(mgr, "enable", True):
                    reply({"ok": False, "reason": "pip_disabled"})
                    return
                packages = mgr.list_packages()
                reply({"ok": True, "packages": packages})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-pip-list", daemon=True).start()

    def _kind_config_set(self, d: dict[str, Any], reply: ReplyFn) -> None:
        patch = d.get("patch")
        if not isinstance(patch, dict) or not patch:
            reply({"ok": False, "reason": "bad_request"})
            return
        # 双层防线：网关侧已过滤关键段，成员侧再拒一次（防伪造 rpc）
        blocked = {k for k in patch if str(k) in _CONFIG_SET_FORBIDDEN}
        if blocked:
            reply({"ok": False, "reason": "forbidden_keys", "keys": sorted(blocked)})
            return

        def run() -> None:
            try:
                self.plugin.config_manager.apply_patch(patch)
                self.plugin.bus.emit("config.update.core", patch)
                reply({"ok": True, "applied": sorted(patch.keys())})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "apply_failed", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-config-set", daemon=True).start()

    def _kind_rules_save(self, d: dict[str, Any], reply: ReplyFn) -> None:
        rules = d.get("rules")
        if not isinstance(rules, list):
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            regex = self.plugin.regex_module
            if regex is None:
                reply({"ok": False, "reason": "no_regex_module"})
                return
            try:
                regex.save_rules(rules)
                reply({"ok": True, "count": len(rules)})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "save_failed", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-rules-save", daemon=True).start()

    # ------------------------------------------------------------------
    # 写类 kinds（A5）：子插件配置套用 / 启停 / 卸载 + pip 安装卸载
    # ------------------------------------------------------------------

    def _kind_subplugin_config_get(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """成员面板打开子插件配置弹窗的数据源：返回 schema 深拷贝快照
        （与本地 ``api_plugin_config_get`` 同口径；file 类型项的 upload_url
        指向成员本机，网关前端识别后禁用该类项）。"""
        import json as _json

        name = str(d.get("name") or "").strip()
        if not name:
            reply({"ok": False, "reason": "bad_request"})
            return
        webui = getattr(self.plugin, "webui", None)
        schemas = getattr(webui, "plugins_config_schema", None)
        schema = schemas.get(name) if isinstance(schemas, dict) else None
        if not schema:
            reply({"ok": False, "reason": "no_such_config", "name": name})
            return
        try:
            snapshot = _json.loads(_json.dumps(schema))
        except Exception as e:  # noqa: BLE001
            reply({"ok": False, "reason": "error", "error": str(e)[:200]})
            return
        reply({"ok": True, "schema": snapshot, "name": name})

    def _kind_subplugin_config_set(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """按网关侧同名表单的值套用本成员的子插件配置（与本地
        ``api_plugin_config_post`` 同一校验与事件口径）。未安装该子插件
        （或未注册配置表单）的成员回 ``no_such_config``，由网关聚合展示。
        """
        name = str(d.get("name") or "").strip()
        values = d.get("values")
        if not name or not isinstance(values, dict) or not values:
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            webui = getattr(self.plugin, "webui", None)
            schemas = getattr(webui, "plugins_config_schema", None)
            schema = schemas.get(name) if isinstance(schemas, dict) else None
            if not schema:
                reply({"ok": False, "reason": "no_such_config", "name": name})
                return
            from ..webui.routes.config_api import _schema_value_ok

            applied: list[str] = []
            with webui._ext_lock:
                for item in list(schema.get("items", [])):
                    if item.get("type") == "section":
                        continue
                    if item.get("key") in values and _schema_value_ok(item, values[item["key"]]):
                        item["val"] = values[item["key"]]
                        applied.append(item["key"])
            # 只广播真正写入的键值（与本地保存口径一致）
            for key in applied:
                self.plugin.bus.emit(f"config.update.{name}", key, values[key])
            reply({"ok": True, "applied": applied, "name": name})

        threading.Thread(target=run, name="lumen-rpc-sp-config", daemon=True).start()

    def _kind_subplugin_toggle(self, d: dict[str, Any], reply: ReplyFn) -> None:
        name = str(d.get("name") or "").strip()
        enable = d.get("enable")
        if not name or not isinstance(enable, bool):
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            mgr = self.plugin.subplugin_manager
            if mgr is None:
                reply({"ok": False, "reason": "no_subplugin_manager"})
                return
            try:
                # loader 侧 _is_safe_name + 目录边界校验；写清单后自动加载/卸载
                ok = bool(mgr.set_enabled(name, enable))
                if ok:
                    reply({"ok": True, "name": name, "enable": enable})
                else:
                    # 失败原因对端可见（子插件不存在 / 清单损坏 / 写盘失败），
                    # 此前只回 ok=false，面板只能显示 "?"
                    reply({"ok": False, "name": name, "enable": enable,
                           "reason": "toggle_failed"})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-toggle", daemon=True).start()

    def _kind_subplugin_uninstall(self, d: dict[str, Any], reply: ReplyFn) -> None:
        name = str(d.get("name") or "").strip()
        if not name:
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            mgr = self.plugin.subplugin_manager
            if mgr is None:
                reply({"ok": False, "reason": "no_subplugin_manager"})
                return
            try:
                ok, msg = mgr.uninstall(name)
                reply({"ok": bool(ok), "msg": str(msg)[:500], "name": name})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-uninstall", daemon=True).start()

    def _install_on_main(self, mgr: Any, zip_path: str, timeout: float = 45.0) -> Any:
        """把 install_from_zip 投到服务器主线程执行（与主服市场安装同构）。

        返回 (ok, msg, name) 元组；抛出的异常原样返回（调用方回细分回执）；
        超时返回 None（主线程卡顿/排队过久，安装可能仍在后台完成）。
        """
        import threading as _th

        done = _th.Event()
        box: dict[str, Any] = {}

        def wrapped() -> None:
            try:
                box["value"] = mgr.install_from_zip(zip_path)
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()

        _on_main = getattr(self.plugin, "is_on_main_thread", None)
        try:
            if callable(_on_main) and _on_main():
                wrapped()
            else:
                self.plugin.run_on_main(wrapped)
        except Exception as e:  # noqa: BLE001 - 调度失败（server 不可用等）
            return e
        if not done.wait(timeout=timeout):
            return None
        if "error" in box:
            return box["error"]
        return box.get("value")

    def _kind_subplugin_install(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """远程安装子插件：URL 直装或 zip 字节流（base64，≤ RPC 载荷上限）。

        与本地面板同校验：URL 走 http/https + 主机白名单（成员自身配置），
        可选 sha256 比对；zip 数据须为合法压缩包（loader 解包校验兜底）。
        安装耗时可能超 rpc 超时窗口，结果以 subplugin.list 聚合为准。
        """
        import base64 as _b64
        import binascii
        import tempfile
        import urllib.parse

        url = str(d.get("url") or "").strip()
        data_b64 = str(d.get("data_b64") or "")
        if not url and not data_b64:
            reply({"ok": False, "reason": "bad_request"})
            return
        if url and data_b64:
            reply({"ok": False, "reason": "bad_request"})
            return
        sha256 = str(d.get("sha256") or "").strip().lower()
        if sha256 and not len(sha256) == 64:
            reply({"ok": False, "reason": "bad_request"})
            return
        # 载荷上限兜底（网关侧已按 256KB 拦截；此处再挡 base64 膨胀后的超大包）
        if len(data_b64) > 260_000:
            reply({"ok": False, "reason": "payload_too_large"})
            return

        def _url_check(u: str) -> str | None:
            if not u.startswith(("http://", "https://")):
                return "invalid_url"
            parsed = urllib.parse.urlparse(u)
            if not parsed.hostname:
                return "invalid_hostname"
            try:
                allow_raw = (
                    self.plugin.config_manager.data.get("webui", {}).get(
                        "install_url_allow_hosts", []
                    )
                    if self.plugin.config_manager
                    else []
                )
            except Exception:  # noqa: BLE001
                allow_raw = []
            allow = {
                str(h).strip().lower()
                for h in (allow_raw if isinstance(allow_raw, (list, tuple, set)) else [])
                if str(h).strip()
            }
            if allow:
                # 市场站点主机恒允许：主服市场安装后分发到成员走同一下载 URL，
                # 用户配了白名单却没写市场域名时成员会 host_not_allowed。
                try:
                    market_url = str(
                        (self.plugin.config_manager.data.get("marketplace", {}) or {}).get("api_url")
                        or ""
                    ) if self.plugin.config_manager else ""
                    mh = (urllib.parse.urlparse(market_url).hostname or "").lower()
                    if mh:
                        allow.add(mh)
                except Exception:  # noqa: BLE001
                    pass
                if (parsed.hostname or "").lower() not in allow:
                    return "host_not_allowed"
            return None

        def run() -> None:
            mgr = self.plugin.subplugin_manager
            if mgr is None:
                reply({"ok": False, "reason": "no_subplugin_manager"})
                return
            try:
                if url:
                    check = _url_check(url)
                    if check:
                        reply({"ok": False, "reason": check})
                        return
                    from ..webui import server as _server

                    try:
                        data = _server._fetch_url_bytes(
                            url, _server._MAX_UPLOAD_BYTES, timeout=30
                        )
                    except Exception as e:  # noqa: BLE001
                        # 下载失败细分回传（DNS/SSL/超时等原文），不再笼统
                        # error——成员面板/主服聚合 toast 均可看到具体原因
                        reply({
                            "ok": False, "reason": "download_failed",
                            "error": f"{type(e).__name__}: {e}"[:200],
                        })
                        return
                    if sha256:
                        import hashlib as _hl
                        import hmac as _hmac

                        # compare_digest 在 hmac（hashlib 无此成员——曾致
                        # 带校验的远程安装必现 AttributeError）
                        if not _hmac.compare_digest(_hl.sha256(data).hexdigest(), sha256):
                            reply({"ok": False, "reason": "sha256_mismatch"})
                            return
                else:
                    try:
                        data = _b64.b64decode(data_b64, validate=True)
                    except (binascii.Error, ValueError):
                        reply({"ok": False, "reason": "bad_zip_data"})
                        return
                    if not data:
                        reply({"ok": False, "reason": "bad_zip_data"})
                        return
                import io as _io
                import zipfile as _zf

                if not _zf.is_zipfile(_io.BytesIO(data)):
                    reply({"ok": False, "reason": "not_a_zip"})
                    return
                tmp = tempfile.NamedTemporaryFile(
                    prefix="lumen_rpc_install_", suffix=".zip", delete=False
                )
                try:
                    tmp.write(data)
                    tmp.flush()
                    tmp.close()
                    # install_from_zip → _load_one → 子插件 on_load 会调用
                    # register_events / register_command 等 Endstone API，
                    # 与主服市场安装同构须在服务器主线程执行（此前在 rpc 后台
                    # 线程直接跑，注册路径异常被吞成 reason="error"）。
                    outcome = self._install_on_main(mgr, tmp.name)
                    if isinstance(outcome, Exception):
                        reply({
                            "ok": False, "reason": "install_error",
                            "error": str(outcome)[:200],
                        })
                        return
                    if outcome is None:
                        reply({"ok": False, "reason": "install_timeout"})
                        return
                    ok, msg, name = outcome
                    reply({"ok": bool(ok), "msg": str(msg)[:500], "name": name})
                finally:
                    import os as _os

                    try:
                        _os.unlink(tmp.name)
                    except OSError:
                        pass
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": f"{type(e).__name__}: {e}"[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-install", daemon=True).start()

    # ------------------------------------------------------------------
    # 节点级治理（v1.2：成员独立面板的数据面）
    # ------------------------------------------------------------------

    # node.cluster.update 允许写入的集群卡片键（服务器级字段）；
    # 角色/token/监听/网关地址等身份与安全字段一律拒绝（防经网关通道改身份）
    _NODE_UPDATE_ALLOWED = frozenset({"sync", "cross_server_chat", "degrade_notify"})

    def _kind_node_info_get(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """本节点视图：集群卡片（token 脱敏）+ QQ 适配器状态摘要（无凭据）。

        供主服面板在选中成员时渲染"集群设置"页——替代旧版误显主服本地
        连接配置的问题（连接页读远程、写本地）。
        """
        import copy as _copy

        connections = getattr(self.plugin, "connections", None)
        if connections is None:
            reply({"ok": False, "reason": "no_connections"})
            return
        card = connections.cluster_card()
        if card is None:
            reply({"ok": False, "reason": "no_cluster_card"})
            return
        card_view = _copy.deepcopy(card)
        card_view["token"] = "******" if str(card.get("token") or "") else ""
        adapters = []
        hub = getattr(self.plugin, "hub", None)
        status = hub.status() if hub is not None and hasattr(hub, "status") else []
        status_map = {str(s.get("id")): s for s in status if isinstance(s, dict)}
        for cfg in connections.adapters_view():
            if str(cfg.get("type", "")) == "cluster":
                continue
            aid = str(cfg.get("id") or "")
            st = status_map.get(aid, {})
            # 只回执状态摘要，不带任何凭据/密钥字段
            adapters.append({
                "id": aid,
                "name": cfg.get("name"),
                "type": cfg.get("type"),
                "enabled": bool(cfg.get("enabled")),
                "connected": bool(st.get("connected")),
                "managed_by_gateway": True,
            })
        reply({
            "ok": True,
            "cluster": card_view,
            "adapters": adapters,
            "role": self.plugin.cluster_role,
            "server_name": self.plugin.server_name,
        })

    def _kind_node_cluster_update(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """主服面板远程改成员的集群卡片白名单字段（sync / 跨服聊天 / 降级提示）。

        身份字段（role/token/listen/gateway_url/server_name）拒改——成员
        身份变更必须在其本地面板或配置文件进行，防经网关通道降级治理。
        """
        patch = d.get("patch")
        if not isinstance(patch, dict) or not patch:
            reply({"ok": False, "reason": "bad_request"})
            return
        blocked = {k for k in patch if str(k) not in self._NODE_UPDATE_ALLOWED}
        if blocked:
            reply({"ok": False, "reason": "forbidden_keys", "keys": sorted(blocked)})
            return

        def run() -> None:
            connections = getattr(self.plugin, "connections", None)
            if connections is None:
                reply({"ok": False, "reason": "no_connections"})
                return
            card = connections.cluster_card()
            if card is None:
                reply({"ok": False, "reason": "no_cluster_card"})
                return
            try:
                connections.update(str(card.get("id") or ""), patch)
                reply({"ok": True, "applied": sorted(patch.keys())})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "apply_failed", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-node-update", daemon=True).start()

    def _acquire_pip_manager(self, reply: ReplyFn) -> Any | None:
        """取（或惰性创建）pip 管理器；禁用 / 构造失败时回执并返回 None。"""
        with self.plugin._pip_manager_lock:
            mgr = self.plugin._pip_manager
            if mgr is None:
                from ..ecosystem.pip_manager import PipManager

                mgr = PipManager(self.plugin.config_manager.data, self.plugin.logger)
                self.plugin._pip_manager = mgr
        if not getattr(mgr, "enable", True):
            reply({"ok": False, "reason": "pip_disabled"})
            return None
        return mgr

    def _kind_pip_install(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """安装耗时可能超过 rpc 超时窗口：网关侧超时后回执仍会送达（rid
        清理幂等），结果以 pip.list 聚合视图为准。"""
        packages = d.get("packages")
        if (
            not isinstance(packages, list)
            or not packages
            or not all(isinstance(p, str) and p.strip() for p in packages)
        ):
            reply({"ok": False, "reason": "bad_request"})
            return
        from ..ecosystem.pip_manager import PipManager

        invalid = [p for p in packages if not PipManager._is_valid_package_arg(p)]
        if invalid:
            reply({"ok": False, "reason": "invalid_package", "packages": invalid[:10]})
            return

        def run() -> None:
            mgr = self._acquire_pip_manager(reply)
            if mgr is None:
                return
            try:
                ok, msg = mgr.install(packages)
                reply({"ok": bool(ok), "msg": str(msg)[:500]})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-pip-install", daemon=True).start()

    def _kind_pip_uninstall(self, d: dict[str, Any], reply: ReplyFn) -> None:
        package = d.get("package")
        if not isinstance(package, str) or not package.strip():
            reply({"ok": False, "reason": "bad_request"})
            return
        from ..ecosystem.pip_manager import PipManager

        if not PipManager._is_valid_package_arg(package):
            reply({"ok": False, "reason": "invalid_package"})
            return

        def run() -> None:
            mgr = self._acquire_pip_manager(reply)
            if mgr is None:
                return
            try:
                # 受保护包由 manager 拒绝（PipManager.uninstall 自校验）
                ok, msg = mgr.uninstall(package)
                reply({"ok": bool(ok), "msg": str(msg)[:500]})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-pip-uninstall", daemon=True).start()
