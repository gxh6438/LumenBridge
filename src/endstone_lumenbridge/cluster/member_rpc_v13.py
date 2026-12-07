"""v1.3 NodeScope 新增 rpc kinds（成员侧第二分派表）。

本模块按 HANDOFF 坑位 9（单文件 ≤500 行）从 member_rpc.py 拆出，承载
节点作用域建模（HANDOVER-1.2.0 §7）补齐的全部长尾能力面：

- ``subplugin.reload``        热重载单个（``name``）或全部（省略 name）
- ``subplugin.deps.install`` 安装子插件声明的 pip 依赖并热重载
- ``subplugin.deps.sources`` 依赖补全方式探测（与本地 deps-sources 同口径）
- ``subplugin.deps.endstone`` Endstone 插件依赖落盘（URL 直下或 zip 字节流）
- ``subplugin.files`` / ``subplugin.file.get`` / ``subplugin.file.set``
  子插件文件浏览与在线编辑（内容受 RPC 载荷上限约束）
- ``chat_filter.get`` / ``set`` / ``import``  聊天屏蔽词库读写与词库导入
- ``whitelist.unbind``       成员白名单解绑（同步事务，成员本机执行）

安全口径与既有 kinds 一致：名称走 loader ``_is_safe_name``（防路径穿越）；
文件读写仅限白名单后缀且必须在子插件目录内；pip 参数复用
``PipManager._is_valid_package_arg``；文本导入受 256KB 载荷上限预检；
回执统一过 ``payload_too_large`` 兜底（member.reply 侧包装）。

线程模型（坑位 8）：只读类在 asyncio 线程直接回执；pip 安装 / 解绑事务 /
文件写盘 / 词库导入拆后台线程完成后回执，与既有写类同口径。
"""

from __future__ import annotations

import threading
from typing import Any, Callable

# 与本地 API 同口径的在线编辑后缀白名单（subplugins_api.EDITABLE_SUFFIXES）
_EDITABLE_SUFFIXES = {".json", ".py", ".txt", ".md", ".yml", ".yaml", ".cfg",
                      ".ini", ".html", ".css", ".js"}

# 文件内容经 rpc 中继的大小上限（字符）：回执载荷上限 256KB 的安全余量
_FILE_TEXT_LIMIT = 180_000
# 文本词库导入大小上限（字符）：同上
_IMPORT_TEXT_LIMIT = 180_000

ReplyFn = Callable[[dict[str, Any]], None]


class MemberRpcExtension:
    """v1.3 NodeScope kinds 分派表（由 MemberRpcHandler 组合委托）。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def table(self) -> dict[str, Callable[[dict[str, Any], ReplyFn], None]]:
        return {
            "subplugin.reload": self._kind_subplugin_reload,
            "subplugin.deps.install": self._kind_subplugin_deps_install,
            "subplugin.deps.sources": self._kind_subplugin_deps_sources,
            "subplugin.deps.endstone": self._kind_subplugin_deps_endstone,
            "subplugin.files": self._kind_subplugin_files,
            "subplugin.file.get": self._kind_subplugin_file_get,
            "subplugin.file.set": self._kind_subplugin_file_set,
            "chat_filter.get": self._kind_chat_filter_get,
            "chat_filter.set": self._kind_chat_filter_set,
            "chat_filter.import": self._kind_chat_filter_import,
            "whitelist.unbind": self._kind_whitelist_unbind,
        }

    # ------------------------------------------------------------------
    # 子插件：热重载 / 依赖
    # ------------------------------------------------------------------

    def _kind_subplugin_reload(self, d: dict[str, Any], reply: ReplyFn) -> None:
        name = str(d.get("name") or "").strip()

        def run() -> None:
            mgr = self.plugin.subplugin_manager
            if mgr is None:
                reply({"ok": False, "reason": "no_subplugin_manager"})
                return
            try:
                if name:
                    ok = bool(mgr.reload_one(name))
                    reply({"ok": ok, "name": name})
                else:
                    count = int(mgr.reload_all())
                    reply({"ok": True, "count": count})
            except Exception as e:  # noqa: BLE001 - 单 kind 失败不炸连接
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-reload", daemon=True).start()

    def _kind_subplugin_deps_install(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """安装子插件 manifest 声明的 pip 依赖，成功后热重载（对齐本地
        ``install-deps`` 的 ``reload_after_install=True`` 口径）。安装耗时
        可能超 rpc 窗口，结果以 subplugin.list 聚合为准。"""
        name = str(d.get("name") or "").strip()
        if not name:
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            mgr = self.plugin.subplugin_manager
            if mgr is None:
                reply({"ok": False, "reason": "no_subplugin_manager"})
                return
            with mgr._lock:
                sp = mgr.subplugins.get(name)
                deps = list(sp.manifest.get("dependencies", []) or []) if sp else []
            if sp is None:
                reply({"ok": False, "reason": "no_such_subplugin", "name": name})
                return
            if not deps:
                reply({"ok": False, "reason": "no_declared_deps", "name": name})
                return
            try:
                with self.plugin._pip_manager_lock:
                    pip_mgr = self.plugin._pip_manager
                    if pip_mgr is None:
                        from ..ecosystem.pip_manager import PipManager

                        pip_mgr = PipManager(self.plugin.config_manager.data,
                                             self.plugin.logger)
                        self.plugin._pip_manager = pip_mgr
                if not getattr(pip_mgr, "enable", True):
                    reply({"ok": False, "reason": "pip_disabled"})
                    return
                ok, msg = pip_mgr.install(deps)
                reloaded = int(mgr.reload_all()) if ok else 0
                reply({"ok": bool(ok), "msg": str(msg)[:500],
                       "reloaded": reloaded, "name": name})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-deps", daemon=True).start()

    def _kind_subplugin_deps_sources(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """依赖补全方式探测（与本地 ``deps-sources`` 同口径）。

        成员侧市场未配置时 ``in_market`` 恒 false，前端自然只显示
        链接/上传方式——市场安装任务无 rpc 通道，由前端隐藏入口。
        """
        name = str(d.get("name") or "").strip()
        if not name:
            reply({"ok": False, "reason": "bad_request"})
            return
        mgr = self.plugin.subplugin_manager
        if mgr is None:
            reply({"ok": False, "reason": "no_subplugin_manager"})
            return
        from ..subplugin.requires import (
            check_endstone_requirements,
            parse_requires_from_manifest,
        )

        with mgr._lock:
            sp = mgr.subplugins.get(name)
            manifest = dict(sp.manifest) if sp is not None else None
        if manifest is None:
            reply({"ok": False, "reason": "no_such_subplugin", "name": name})
            return
        declaration = parse_requires_from_manifest(manifest)
        try:
            from ..subplugin.loader import parse_requirements_links

            links = parse_requirements_links(mgr.plugins_dir / name)
        except Exception:  # noqa: BLE001 - 解析失败按无链接处理
            links = {"subplugins": {}, "endstone": {}}
        market_client = getattr(self.plugin, "marketplace", None)
        market_enabled = bool(market_client is not None and market_client.enabled)

        subplugin_deps: list[dict[str, Any]] = []
        with mgr._lock:
            for req in declaration.subplugins:
                if req.name == name:
                    continue
                dep = mgr.subplugins.get(req.name)
                local_version = str(dep.manifest.get("version") or "") if dep is not None else ""
                if dep is not None and dep.loaded and req.satisfied_by(local_version):
                    continue
                in_market = False
                if market_enabled:
                    try:
                        in_market = market_client._find_market_plugin_by_manifest_name(
                            req.name) is not None
                    except Exception:  # noqa: BLE001 - 市场查询失败按未命中处理
                        in_market = False
                subplugin_deps.append({
                    "name": req.name,
                    "display": req.display(),
                    "installed": dep is not None,
                    "loaded": bool(dep is not None and dep.loaded),
                    "local_version": local_version,
                    "in_market": in_market,
                    "url": links["subplugins"].get(req.name.lower(), ""),
                })

        endstone_deps: list[dict[str, Any]] = []
        unverified = False
        if declaration.endstone:
            try:
                installed_es = mgr._installed_endstone_plugins()
            except Exception:  # noqa: BLE001 - 服务器 API 不可用时无法核实
                installed_es = None
            if installed_es is None:
                unverified = True
                unmet_es = [(req, "") for req in declaration.endstone]
            else:
                unmet_es = check_endstone_requirements(declaration.endstone, installed_es)
            for req, actual in unmet_es:
                endstone_deps.append({
                    "name": req.name,
                    "display": req.display(),
                    "local_version": actual,
                    "url": links["endstone"].get(req.name.lower(), ""),
                })

        reply({"ok": True, "name": name, "market_enabled": market_enabled,
               "subplugins": subplugin_deps, "endstone": endstone_deps,
               "unverified": unverified})

    def _kind_subplugin_deps_endstone(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """Endstone 插件依赖落盘到成员服务器的 plugins/ 目录。

        与本地面板同校验：仅 .whl/.zip；URL 走 http/https + 主机白名单
        （成员自身配置），可选 sha256 比对；字节流走 base64（≤ 载荷上限）。
        落盘不触发热重载（成员服务器 reload 属 gateway-global，由其本机操作）。
        """
        import base64 as _b64
        import binascii
        import os as _os
        import urllib.parse

        url = str(d.get("url") or "").strip()
        data_b64 = str(d.get("data_b64") or "")
        filename = str(d.get("filename") or "").strip()
        sha256 = str(d.get("sha256") or "").strip().lower()
        if bool(url) == bool(data_b64):  # 二选一
            reply({"ok": False, "reason": "bad_request"})
            return
        if data_b64 and not filename:
            reply({"ok": False, "reason": "bad_request"})
            return
        if sha256 and len(sha256) != 64:
            reply({"ok": False, "reason": "bad_request"})
            return
        if data_b64 and len(data_b64) > 260_000:  # base64 膨胀后兜底
            reply({"ok": False, "reason": "payload_too_large"})
            return
        # 文件名：URL 取末段；字节流取显式 filename；均须 .whl/.zip
        if url:
            filename = _os.path.basename(
                (urllib.parse.urlparse(url).path or "").rstrip("/")) or ""

        def _fetch_remote(u: str) -> tuple[bool, str]:
            if not u.startswith(("http://", "https://")):
                return False, "invalid_url"
            parsed = urllib.parse.urlparse(u)
            if not parsed.hostname:
                return False, "invalid_hostname"
            try:
                allow_raw = (
                    self.plugin.config_manager.data.get("webui", {}).get(
                        "install_url_allow_hosts", []
                    )
                    if self.plugin.config_manager else []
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
                    return False, "host_not_allowed"
            return True, ""

        def _save(base: str, data: bytes) -> tuple[bool, str]:
            base = _os.path.basename(base.replace("\\", "/")).strip()
            if not base or base.startswith(".") or base != filename:
                return False, "invalid_filename"
            if not base.lower().endswith((".whl", ".zip")):
                return False, "invalid_filename"
            from pathlib import Path as _P

            plugins_dir = _P(self.plugin.data_folder).parent
            try:
                plugins_dir.mkdir(parents=True, exist_ok=True)
                (plugins_dir / base).write_bytes(data)
            except OSError as exc:
                return False, f"write_failed:{exc}"[:200]
            return True, base

        def run() -> None:
            try:
                if url:
                    ok, err = _fetch_remote(url)
                    if not ok:
                        reply({"ok": False, "reason": err})
                        return
                    from ..webui import server as _server

                    data = _server._fetch_url_bytes(
                        url, _server._MAX_UPLOAD_BYTES, timeout=30)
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
                ok, saved = _save(filename, data)
                if not ok:
                    reply({"ok": False, "reason": saved})
                    return
                reply({"ok": True, "saved": saved})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-es-dep", daemon=True).start()

    # ------------------------------------------------------------------
    # 子插件：文件浏览与在线编辑
    # ------------------------------------------------------------------

    def _resolve_folder(self, name: str) -> Any:
        """解析子插件目录并防符号链接绕过；非法返回 None。"""
        from ..subplugin.loader import _ensure_under, _is_safe_name

        mgr = self.plugin.subplugin_manager
        if mgr is None or not _is_safe_name(name):
            return None
        base = mgr.plugins_dir.resolve()
        folder = (mgr.plugins_dir / name).resolve()
        try:
            folder.relative_to(base)
        except ValueError:
            return None
        return folder

    @staticmethod
    def _resolve_target(folder: Any, rel: str) -> Any:
        """解析目录内文件路径；越界返回 None。"""
        if not rel:
            return None
        try:
            target = (folder / rel).resolve()
            target.relative_to(folder)
        except (ValueError, OSError):
            return None
        return target

    def _kind_subplugin_files(self, d: dict[str, Any], reply: ReplyFn) -> None:
        import json as _json

        name = str(d.get("name") or "").strip()
        folder = self._resolve_folder(name) if name else None
        if folder is None or not folder.is_dir():
            reply({"ok": False, "reason": "no_such_subplugin", "name": name})
            return
        files: list[dict[str, Any]] = []
        for p in sorted(folder.rglob("*")):
            if p.is_symlink():
                continue
            if p.is_file() and "__pycache__" not in p.parts:
                try:
                    stat = p.stat()
                except OSError:
                    continue
                files.append({
                    "path": p.relative_to(folder).as_posix(),
                    "size": stat.st_size,
                    "editable": p.suffix.lower() in _EDITABLE_SUFFIXES
                    and stat.st_size <= _FILE_TEXT_LIMIT,
                })
        try:
            # 大目录兜底：快照后立即按载荷上限自检（超限由 reply 包装兜底）
            _json.dumps(files)
        except (TypeError, ValueError):
            reply({"ok": False, "reason": "error", "error": "files snapshot failed"})
            return
        reply({"ok": True, "files": files, "name": name})

    def _kind_subplugin_file_get(self, d: dict[str, Any], reply: ReplyFn) -> None:
        name = str(d.get("name") or "").strip()
        rel = str(d.get("path") or "")
        folder = self._resolve_folder(name) if name else None
        if folder is None:
            reply({"ok": False, "reason": "no_such_subplugin", "name": name})
            return
        target = self._resolve_target(folder, rel)
        if target is None:
            reply({"ok": False, "reason": "forbidden_path"})
            return
        if not target.is_file():
            reply({"ok": False, "reason": "file_not_exist"})
            return
        if target.suffix.lower() not in _EDITABLE_SUFFIXES:
            reply({"ok": False, "reason": "file_type_unsupported"})
            return
        try:
            stat = target.stat()
        except OSError as e:
            reply({"ok": False, "reason": "error", "error": str(e)[:200]})
            return
        if stat.st_size > _FILE_TEXT_LIMIT:
            reply({"ok": False, "reason": "file_too_large_remote"})
            return
        try:
            content = target.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as e:
            reply({"ok": False, "reason": "read_failed", "error": str(e)[:200]})
            return
        reply({"ok": True, "path": rel, "content": content, "name": name})

    def _kind_subplugin_file_set(self, d: dict[str, Any], reply: ReplyFn) -> None:
        name = str(d.get("name") or "").strip()
        rel = str(d.get("path") or "")
        content = d.get("content")
        if not name or not rel or not isinstance(content, str):
            reply({"ok": False, "reason": "bad_request"})
            return
        if len(content) > _FILE_TEXT_LIMIT:
            reply({"ok": False, "reason": "file_too_large_remote"})
            return
        folder = self._resolve_folder(name)
        if folder is None:
            reply({"ok": False, "reason": "no_such_subplugin", "name": name})
            return
        target = self._resolve_target(folder, rel)
        if target is None:
            reply({"ok": False, "reason": "forbidden_path"})
            return
        if target.suffix.lower() not in _EDITABLE_SUFFIXES:
            reply({"ok": False, "reason": "file_type_unsupported"})
            return

        def run() -> None:
            import json as _json

            if target.suffix.lower() == ".json":
                try:
                    _json.loads(content)
                except _json.JSONDecodeError as e:
                    reply({"ok": False, "reason": "json_format_error",
                           "error": str(e)[:200]})
                    return
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                reply({"ok": True, "path": rel, "name": name})
            except OSError as e:
                reply({"ok": False, "reason": "write_failed", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-sp-file", daemon=True).start()

    # ------------------------------------------------------------------
    # 聊天屏蔽词库（node-local）
    # ------------------------------------------------------------------

    def _kind_chat_filter_get(self, d: dict[str, Any], reply: ReplyFn) -> None:
        import copy as _copy

        chat_filter = getattr(self.plugin, "chat_filter", None)
        if chat_filter is None:
            reply({"ok": False, "reason": "module_unavailable"})
            return
        reply({"ok": True, "data": _copy.deepcopy(chat_filter.snapshot())})

    def _kind_chat_filter_set(self, d: dict[str, Any], reply: ReplyFn) -> None:
        payload = {"config": d.get("config"), "words": d.get("words")}
        if not isinstance(payload["config"], dict) and not isinstance(payload["words"], list):
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            chat_filter = getattr(self.plugin, "chat_filter", None)
            if chat_filter is None:
                reply({"ok": False, "reason": "module_unavailable"})
                return
            try:
                chat_filter.update(payload)
                reply({"ok": True})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-cf-set", daemon=True).start()

    def _kind_chat_filter_import(self, d: dict[str, Any], reply: ReplyFn) -> None:
        """导入词库：``file``（成员本机内置词库）或 ``text``+``name``（文本
        直传，受 180KB 上限——与 zip 中继同一安全边界）。二者互斥。"""
        import copy as _copy
        from pathlib import Path as _P

        file = str(d.get("file") or "").strip()
        text = str(d.get("text") or "")
        name = str(d.get("name") or "import.txt")
        if bool(file) == bool(text):
            reply({"ok": False, "reason": "bad_request"})
            return
        if text and len(text) > _IMPORT_TEXT_LIMIT:
            reply({"ok": False, "reason": "payload_too_large"})
            return
        # 防路径穿越：与本地 import_wordbank 同口径（只取 basename）
        if file:
            file = _P(file).name

        def run() -> None:
            chat_filter = getattr(self.plugin, "chat_filter", None)
            if chat_filter is None:
                reply({"ok": False, "reason": "module_unavailable"})
                return
            try:
                if file:
                    added = chat_filter.import_wordbank(file)
                else:
                    added = chat_filter.import_words_text(text, source=_P(name).name)
                reply({"ok": True, "added": int(added),
                       "data": _copy.deepcopy(chat_filter.snapshot())})
            except FileNotFoundError:
                reply({"ok": False, "reason": "no_such_wordbank"})
            except OSError as e:
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-cf-import", daemon=True).start()

    # ------------------------------------------------------------------
    # 白名单解绑（node-local 同步事务）
    # ------------------------------------------------------------------

    def _kind_whitelist_unbind(self, d: dict[str, Any], reply: ReplyFn) -> None:
        qq = str(d.get("qq") or "").strip()
        domain = str(d.get("domain") or "qq")
        if not qq or domain not in ("qq", "official"):
            reply({"ok": False, "reason": "bad_request"})
            return

        def run() -> None:
            wl = getattr(self.plugin, "whitelist_module", None)
            if wl is None:
                reply({"ok": False, "reason": "module_unavailable"})
                return
            try:
                # 同步事务含游戏侧命令等待（默认 6s）；rpc 超时窗口由前端放宽
                ok, msg, entry = wl.unbind_sync(qq, domain=domain)
                reply({"ok": bool(ok), "msg": str(msg)[:500],
                       "entry": entry, "qq": qq, "domain": domain})
            except Exception as e:  # noqa: BLE001
                reply({"ok": False, "reason": "error", "error": str(e)[:200]})

        threading.Thread(target=run, name="lumen-rpc-wl-unbind", daemon=True).start()
