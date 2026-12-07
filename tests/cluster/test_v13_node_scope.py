"""v1.3 NodeScope（节点作用域建模）回归测试。

覆盖面（HANDOVER-1.2.0 §7 计划的验收）：
1. member_rpc_v13 新增 kinds 的成员侧回执契约（subplugin.reload /
   deps.install / deps.sources / deps.endstone / files / file.get / file.set /
   chat_filter.get|set|import / whitelist.unbind）
2. 网关侧三件套一致性：_KIND_CAPS 白名单 + _WRITE_KINDS 审计集 +
   _normalize_rpc_args 归一化 + MEMBER_CAPABILITIES 能力位
3. X-Lumen-Panel 归属守卫（forbid_member_panel_scope）：
   成员代理面板作用域下的 gateway-global 写路由一律 403
4. 前端契约锚点：NodeScope 资源归属表 / 长尾函数成员分支 / guard /
   i18n 三语键齐备（防止 1.2.0 §5.2 的混合态 Bug 回潮）
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler
from endstone_lumenbridge.cluster.protocol import MEMBER_CAPABILITIES
from endstone_lumenbridge.webui.routes.base import RouteMixin
from endstone_lumenbridge.webui.routes.cluster_api import (
    _KIND_CAPS,
    _WRITE_KINDS,
    _normalize_rpc_args,
)

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "endstone_lumenbridge" / "webui" / "static"


# ---------------------------------------------------------------------------
# 桩与工具
# ---------------------------------------------------------------------------


class _NilLogger:
    def _noop(self, *a, **k) -> None:  # noqa: ANN001
        pass

    info = warning = error = debug = critical = exception = _noop


def _call_rpc(plugin: SimpleNamespace, kind: str, args: dict,
              timeout: float = 5.0) -> dict:
    """直接分派（与 test_cluster_webui_4b 同款轮询等待，适配后台线程回执）。"""
    handler = MemberRpcHandler(plugin)
    box: dict = {}

    def reply(payload: dict) -> None:
        box.update(payload)

    handler.handle(kind, args, reply)
    deadline = time.monotonic() + timeout
    while not box and time.monotonic() < deadline:
        time.sleep(0.01)
    return box


def _stub_plugin(tmp_path: Path) -> SimpleNamespace:
    from endstone_lumenbridge.config import ConfigManager
    from endstone_lumenbridge.event_bus import EventBus
    from endstone_lumenbridge.webui.logbuffer import LogBuffer

    return SimpleNamespace(
        logger=_NilLogger(),
        data_folder=tmp_path,
        config_manager=ConfigManager(tmp_path, _NilLogger()),
        bus=EventBus(_NilLogger()),
        log_buffer=LogBuffer(),
        regex_module=None,
        whitelist_module=None,
        subplugin_manager=None,
        webui=None,
        chat_filter=None,
        _pip_manager_lock=threading.RLock(),
        _pip_manager=None,
        _pip_serial_lock=threading.Lock(),
    )


class _SpStub:
    def __init__(self, manifest: dict) -> None:
        self.manifest = manifest
        self.loaded, self.error = True, ""


class _MgrStub:
    """subplugin_manager 最小桩：锁 + 清单 + reload/依赖查询口径。"""

    def __init__(self, plugins_dir: Path, subplugins: dict | None = None) -> None:
        self._lock = threading.Lock()
        self.subplugins = subplugins or {}
        self.plugins_dir = plugins_dir
        self.reload_one_calls: list[str] = []
        self.reload_all_calls = 0

    def reload_one(self, name: str) -> bool:
        self.reload_one_calls.append(name)
        return name in self.subplugins

    def reload_all(self) -> int:
        self.reload_all_calls += 1
        return len(self.subplugins)

    def dependents_of(self, name: str) -> list[dict]:
        return []

    def _installed_endstone_plugins(self) -> dict[str, str]:
        return {}


class _ChatFilterStub:
    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.import_calls: list[tuple] = []

    def snapshot(self) -> dict:
        return {"config": {"enabled": True, "mode": "mask"},
                "words": [{"word": "x", "type": "plain", "source": "custom"}],
                "wordbanks": [{"name": "bank", "file": "bank.txt", "count": 1}]}

    def update(self, payload: dict) -> None:
        self.updates.append(payload)

    def import_wordbank(self, filename: str) -> int:
        if filename == "missing.txt":
            raise FileNotFoundError(filename)
        self.import_calls.append(("file", filename))
        return 3

    def import_words_text(self, text: str, source: str = "import") -> int:
        self.import_calls.append(("text", source))
        return 5


# ---------------------------------------------------------------------------
# 1. member_rpc_v13 新增 kinds 契约
# ---------------------------------------------------------------------------


class TestSubpluginReloadKinds:
    def test_reload_one_and_all(self, tmp_path: Path) -> None:
        plugin = _stub_plugin(tmp_path)
        mgr = _MgrStub(tmp_path / "plugins", {"demo": _SpStub({"version": "1"})})
        plugin.subplugin_manager = mgr
        out = _call_rpc(plugin, "subplugin.reload", {"name": "demo"})
        assert out["ok"] is True and out["name"] == "demo"
        assert mgr.reload_one_calls == ["demo"]
        out_all = _call_rpc(plugin, "subplugin.reload", {})
        assert out_all["ok"] is True and out_all["count"] == 1
        assert mgr.reload_all_calls == 1
        # 不存在的子插件：reload_one 返回 False → ok=False（不抛异常）
        out_missing = _call_rpc(plugin, "subplugin.reload", {"name": "ghost"})
        assert out_missing["ok"] is False
        # 无管理器
        plugin.subplugin_manager = None
        assert _call_rpc(plugin, "subplugin.reload", {})["reason"] == "no_subplugin_manager"


class TestSubpluginDepsKinds:
    def _plugin(self, tmp_path: Path, deps: list | None) -> tuple[SimpleNamespace, _MgrStub]:
        plugin = _stub_plugin(tmp_path)
        manifest = {"version": "1", "dependencies": deps if deps is not None else []}
        mgr = _MgrStub(tmp_path / "plugins", {"demo": _SpStub(manifest)})
        plugin.subplugin_manager = mgr
        return plugin, mgr

    def test_deps_install_missing_or_empty(self, tmp_path: Path) -> None:
        plugin, _ = self._plugin(tmp_path, None)
        out = _call_rpc(plugin, "subplugin.deps.install", {"name": "ghost"})
        assert out["ok"] is False and out["reason"] == "no_such_subplugin"
        plugin2, _ = self._plugin(tmp_path, [])
        out2 = _call_rpc(plugin2, "subplugin.deps.install", {"name": "demo"})
        assert out2["ok"] is False and out2["reason"] == "no_declared_deps"
        assert _call_rpc(plugin2, "subplugin.deps.install", {"name": ""})["reason"] == "bad_request"

    def test_deps_install_runs_pip_and_reloads(self, tmp_path: Path) -> None:
        plugin, mgr = self._plugin(tmp_path, ["pkg-a"])
        plugin._pip_manager = SimpleNamespace(
            enable=True,
            install=lambda pkgs: (True, f"installed {pkgs}"),
        )
        out = _call_rpc(plugin, "subplugin.deps.install", {"name": "demo"}, timeout=8)
        assert out["ok"] is True and out["reloaded"] == 1
        assert mgr.reload_all_calls == 1

    def test_deps_install_pip_disabled(self, tmp_path: Path) -> None:
        plugin, _ = self._plugin(tmp_path, ["pkg-a"])
        plugin._pip_manager = SimpleNamespace(enable=False, install=lambda p: (False, ""))
        out = _call_rpc(plugin, "subplugin.deps.install", {"name": "demo"})
        assert out["ok"] is False and out["reason"] == "pip_disabled"

    def test_deps_sources_shape(self, tmp_path: Path) -> None:
        plugin, _ = self._plugin(tmp_path, ["pip-dep"])
        manifest = plugin.subplugin_manager.subplugins["demo"].manifest
        manifest["requires"] = {"subplugins": ["helper>=1.0"],
                                "endstone": ["endstone-x"]}
        plugin.marketplace = None
        out = _call_rpc(plugin, "subplugin.deps.sources", {"name": "demo"})
        assert out["ok"] is True
        assert out["market_enabled"] is False
        assert [d["name"] for d in out["subplugins"]] == ["helper"]
        assert out["subplugins"][0]["in_market"] is False
        assert [d["name"] for d in out["endstone"]] == ["endstone-x"]
        assert out["unverified"] is False
        # 未知子插件
        assert _call_rpc(plugin, "subplugin.deps.sources",
                         {"name": "ghost"})["reason"] == "no_such_subplugin"


class TestSubpluginEndstoneDepKind:
    def test_args_validation(self, tmp_path: Path) -> None:
        plugin = _stub_plugin(tmp_path)
        # url 与 data_b64 互斥；data_b64 缺 filename
        assert _call_rpc(plugin, "subplugin.deps.endstone",
                         {"url": "https://x/y.whl", "data_b64": "AA=="})["reason"] == "bad_request"
        assert _call_rpc(plugin, "subplugin.deps.endstone",
                         {"data_b64": "AA=="})["reason"] == "bad_request"
        assert _call_rpc(plugin, "subplugin.deps.endstone",
                         {"data_b64": "AA==", "filename": "a.whl",
                          "sha256": "short"})["reason"] == "bad_request"

    def test_data_b64_saved_to_plugins_dir(self, tmp_path: Path) -> None:
        plugin = _stub_plugin(tmp_path)
        import base64
        import zipfile

        buf = Path(str(tmp_path) + "_pkg")
        buf.mkdir(exist_ok=True)
        with zipfile.ZipFile(buf / "inner.zip", "w") as zf:
            zf.writestr("marker.txt", "hi")
        data = (buf / "inner.zip").read_bytes()
        out = _call_rpc(plugin, "subplugin.deps.endstone",
                        {"data_b64": base64.b64encode(data).decode(),
                         "filename": "dep-x.whl"}, timeout=8)
        assert out["ok"] is True and out["saved"] == "dep-x.whl"
        saved = tmp_path.parent / "dep-x.whl"
        assert saved.exists() and saved.read_bytes() == data
        # 非白名单后缀拒绝
        out_bad = _call_rpc(plugin, "subplugin.deps.endstone",
                            {"data_b64": base64.b64encode(b"x").decode(),
                             "filename": "evil.exe"}, timeout=8)
        assert out_bad["ok"] is False


class TestSubpluginFileKinds:
    @pytest.fixture()
    def _tree(self, tmp_path: Path) -> tuple[SimpleNamespace, _MgrStub]:
        plugin = _stub_plugin(tmp_path)
        plugins = tmp_path / "plugins"
        demo = plugins / "demo"
        demo.mkdir(parents=True)
        (demo / "main.py").write_text("print('hi')\n", encoding="utf-8")
        (demo / "data.bin").write_bytes(b"\x00\x01")
        mgr = _MgrStub(plugins)
        plugin.subplugin_manager = mgr
        return plugin, mgr

    def test_files_listing(self, tmp_path: Path, _tree) -> None:
        plugin, _ = _tree
        out = _call_rpc(plugin, "subplugin.files", {"name": "demo"})
        assert out["ok"] is True
        paths = {f["path"]: f for f in out["files"]}
        assert "main.py" in paths and paths["main.py"]["editable"] is True
        assert paths["data.bin"]["editable"] is False
        assert _call_rpc(plugin, "subplugin.files",
                         {"name": "ghost"})["reason"] == "no_such_subplugin"

    def test_file_get_and_traversal_guard(self, tmp_path: Path, _tree) -> None:
        plugin, _ = _tree
        out = _call_rpc(plugin, "subplugin.file.get", {"name": "demo", "path": "main.py"})
        assert out["ok"] is True and "print" in out["content"]
        # 越界路径 / 只读后缀
        assert _call_rpc(plugin, "subplugin.file.get",
                         {"name": "demo", "path": "../secret.py"})["reason"] == "forbidden_path"
        assert _call_rpc(plugin, "subplugin.file.get",
                         {"name": "demo", "path": "data.bin"})["reason"] == "file_type_unsupported"

    def test_file_set_roundtrip_and_size_limit(self, tmp_path: Path, _tree) -> None:
        plugin, _ = _tree
        out = _call_rpc(plugin, "subplugin.file.set",
                        {"name": "demo", "path": "main.py", "content": "x = 1\n"},
                        timeout=8)
        assert out["ok"] is True
        assert (tmp_path / "plugins/demo/main.py").read_text(encoding="utf-8") == "x = 1\n"
        # 非法 JSON 内容拒绝（对齐本地 file_post 口径）
        out_json = _call_rpc(plugin, "subplugin.file.set",
                             {"name": "demo", "path": "cfg.json", "content": "{bad"},
                             timeout=8)
        assert out_json["ok"] is False and out_json["reason"] == "json_format_error"
        # 超过 180K 拒绝
        out_big = _call_rpc(plugin, "subplugin.file.set",
                            {"name": "demo", "path": "main.py", "content": "x" * 200_001})
        assert out_big["reason"] == "file_too_large_remote"


class TestChatFilterKinds:
    def test_get_set_import(self, tmp_path: Path) -> None:
        plugin = _stub_plugin(tmp_path)
        cf = _ChatFilterStub()
        plugin.chat_filter = cf
        out = _call_rpc(plugin, "chat_filter.get", {})
        assert out["ok"] is True and out["data"]["config"]["mode"] == "mask"
        # set：config/words 至少一项
        assert _call_rpc(plugin, "chat_filter.set", {})["reason"] == "bad_request"
        out_set = _call_rpc(plugin, "chat_filter.set",
                            {"config": {"mode": "block"}}, timeout=8)
        assert out_set["ok"] is True
        assert cf.updates and cf.updates[-1]["config"] == {"mode": "block"}
        # import：file（成员本机词库）与 text 互斥；text 超 180K 拒绝
        assert _call_rpc(plugin, "chat_filter.import",
                         {"file": "a.txt", "text": "b"})["reason"] == "bad_request"
        out_imp = _call_rpc(plugin, "chat_filter.import",
                            {"file": "bank.txt"}, timeout=8)
        assert out_imp["ok"] is True and out_imp["added"] == 3
        out_txt = _call_rpc(plugin, "chat_filter.import",
                            {"text": "w1,w2", "name": "mine.txt"}, timeout=8)
        assert out_txt["ok"] is True and out_txt["added"] == 5
        assert _call_rpc(plugin, "chat_filter.import",
                         {"text": "x" * 200_001, "name": "a"})["reason"] == "payload_too_large"
        out_miss = _call_rpc(plugin, "chat_filter.import",
                             {"file": "missing.txt"}, timeout=8)
        assert out_miss["reason"] == "no_such_wordbank"
        # 模块缺失
        plugin.chat_filter = None
        assert _call_rpc(plugin, "chat_filter.get", {})["reason"] == "module_unavailable"

    def test_unbind(self, tmp_path: Path) -> None:
        plugin = _stub_plugin(tmp_path)
        plugin.whitelist_module = SimpleNamespace(
            unbind_sync=lambda qq, timeout=6.0, domain="qq": (
                True, "ok", {"xbox": "X"})
        )
        out = _call_rpc(plugin, "whitelist.unbind",
                        {"qq": "10001", "domain": "official"}, timeout=8)
        assert out["ok"] is True and out["entry"]["xbox"] == "X"
        # 参数校验：空 qq / 非法 domain
        assert _call_rpc(plugin, "whitelist.unbind", {"qq": ""})["reason"] == "bad_request"
        assert _call_rpc(plugin, "whitelist.unbind",
                         {"qq": "1", "domain": "other"})["reason"] == "bad_request"


# ---------------------------------------------------------------------------
# 2. 网关侧三件套一致性
# ---------------------------------------------------------------------------


class TestGatewayKindRegistry:
    NEW_LOCAL_KINDS = (
        "subplugin.reload", "subplugin.deps.install", "subplugin.deps.sources",
        "subplugin.deps.endstone", "subplugin.files", "subplugin.file.get",
        "subplugin.file.set", "chat_filter.get", "chat_filter.set",
        "chat_filter.import", "whitelist.unbind",
    )

    def test_member_side_dispatch_covers_new_kinds(self) -> None:
        """分派表全集 = 网关白名单（漏一环 = 成员不回执 / 网关拒发）。"""
        from endstone_lumenbridge.cluster.member_rpc_v13 import MemberRpcExtension
        plugin = SimpleNamespace()
        ext_table = set(MemberRpcExtension(plugin).table().keys())
        from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler
        base = MemberRpcHandler(plugin)
        assert ext_table == set(self.NEW_LOCAL_KINDS)
        for kind in self.NEW_LOCAL_KINDS:
            assert base._ext is not None
            assert kind in base._ext.table()

    def test_kind_caps_and_write_kinds_registered(self) -> None:
        for kind in self.NEW_LOCAL_KINDS:
            assert kind in _KIND_CAPS, kind
        for kind in ("subplugin.reload", "subplugin.deps.install",
                     "subplugin.deps.endstone", "subplugin.file.set",
                     "chat_filter.set", "chat_filter.import", "whitelist.unbind"):
            assert kind in _WRITE_KINDS, kind          # 写类必须进审计
        # global 资源绝不进 rpc 白名单（归属表后端面）
        for forbidden in ("server.reload", "framework.update", "market.install",
                          "cluster.token", "connections.update"):
            assert forbidden not in _KIND_CAPS

    def test_member_capabilities_include_chat_filter(self) -> None:
        assert "chat_filter" in MEMBER_CAPABILITIES

    def test_normalize_args_new_kinds(self) -> None:
        # subplugin.reload：空 name = 全部重载（透传）
        assert _normalize_rpc_args("subplugin.reload", {"name": ""}) == {"name": ""}
        assert _normalize_rpc_args("subplugin.deps.install", {"name": "demo"}) == {"name": "demo"}
        assert _normalize_rpc_args("subplugin.deps.install", {"name": ""}) is None
        # deps.endstone：url 直下 / 字节流 + filename
        assert _normalize_rpc_args("subplugin.deps.endstone",
                                   {"url": "https://h/x.whl", "sha256": ""}) == {
            "url": "https://h/x.whl", "sha256": ""}
        assert _normalize_rpc_args("subplugin.deps.endstone",
                                   {"data_b64": "AA==", "filename": "a.whl"}) == {
            "data_b64": "AA==", "filename": "a.whl", "sha256": ""}
        assert _normalize_rpc_args("subplugin.deps.endstone", {"data_b64": "AA=="}) is None
        # file.set：内容必填（允许空串 = 清空文件，与本地 file.post 口径一致）且 ≤200K
        assert _normalize_rpc_args("subplugin.file.set",
                                   {"name": "d", "path": "a.py", "content": "x"}) == {
            "name": "d", "path": "a.py", "content": "x"}
        assert _normalize_rpc_args("subplugin.file.set",
                                   {"name": "d", "path": "a.py", "content": ""}) == {
            "name": "d", "path": "a.py", "content": ""}
        assert _normalize_rpc_args("subplugin.file.set",
                                   {"name": "d", "path": "a.py", "content": "x" * 200_001}) is None
        assert _normalize_rpc_args("subplugin.file.set",
                                   {"name": "d", "path": "a.py", "content": 123}) is None
        # chat_filter.set：config/words 二选一
        assert _normalize_rpc_args("chat_filter.set", {"config": {"mode": "mask"}}) == {
            "config": {"mode": "mask"}}
        assert _normalize_rpc_args("chat_filter.set", {"words": []}) == {"words": []}
        assert _normalize_rpc_args("chat_filter.set", {}) is None
        # chat_filter.import：file 与 text 互斥；text ≤200K
        assert _normalize_rpc_args("chat_filter.import", {"file": "b.txt"}) == {"file": "b.txt"}
        assert _normalize_rpc_args("chat_filter.import", {"file": "a", "text": "b"}) is None
        assert _normalize_rpc_args("chat_filter.import", {"text": "x" * 200_001}) is None
        # whitelist.unbind：qq 必填 + domain 白名单
        assert _normalize_rpc_args("whitelist.unbind",
                                   {"qq": "10001", "domain": "qq"}) == {
            "qq": "10001", "domain": "qq"}
        assert _normalize_rpc_args("whitelist.unbind", {"qq": "1", "domain": "bad"}) is None


# ---------------------------------------------------------------------------
# 3. X-Lumen-Panel 归属守卫
# ---------------------------------------------------------------------------


class _GuardHandler(RouteMixin):
    def __init__(self, header: str | None) -> None:
        self.headers = {"X-Lumen-Panel": header} if header is not None else {}
        self.sent: list[tuple[dict, int | None]] = []

    def _send_json(self, payload: dict, status: int | None = None) -> None:
        self.sent.append((payload, status))


class TestPanelScopeGuard:
    def test_member_panel_scope_forbidden(self) -> None:
        h = _GuardHandler("member:srv-a")
        assert h.panel_scope_member() == "srv-a"
        assert h.forbid_member_panel_scope() is True
        payload, status = h.sent[0]
        assert payload["code"] == 403 and status == 403
        assert "srv-a" in payload["msg"]

    def test_local_scope_passes(self) -> None:
        h = _GuardHandler("local")
        assert h.panel_scope_member() == ""
        assert h.forbid_member_panel_scope() is False
        assert not h.sent

    def test_missing_header_passes(self) -> None:
        h = _GuardHandler(None)
        assert h.panel_scope_member() == ""
        assert h.forbid_member_panel_scope() is False
        # headers 属性缺失（桩直调场景）也不炸、不拦
        h2 = _GuardHandler("local")
        del h2.headers
        assert h2.forbid_member_panel_scope() is False


# ---------------------------------------------------------------------------
# 4. 前端契约锚点（NodeScope 资源归属表 / 分支 / guard / i18n）
# ---------------------------------------------------------------------------


class TestNodeScopeFrontendContract:
    MEMBER_BRANCHED = (
        "reloadSingleSubplugin", "reloadSubplugins", "autoInstallDeps",
        "refreshDepsSources", "uploadDepsEsFile", "updateFromUrl",
        "loadChatFilter", "cfSave", "cfAddWord", "cfDelWord",
        "cfImportBank", "cfImportTextFile", "unbind", "executeReloadNow",
        "refreshFileList", "openFileEditor", "saveEditingFile", "loadCustomPages",
    )
    GLOBAL_GUARDED = (
        "promptEsReload", "reloadFrameworkUpdate", "applyFrameworkUpdate",
        "checkFrameworkUpdate", "saveAdapter", "deleteAdapter", "createAdapter",
        "adapterToggleEnabled", "installMarketPlugin", "updateSubpluginDependencies",
        "installSubpluginRequirements", "applyMarketUpdate", "checkMarketUpdates",
        "updateAllSubplugins", "loadMarketplacePage",
    )

    @staticmethod
    def _fn_window(app: str, name: str, size: int = 4000) -> str:
        start = app.index(f"function {name}")
        return app[start:start + size]

    def test_cluster_pages_has_nodescope_layer(self) -> None:
        pages = (STATIC / "cluster_pages.js").read_text(encoding="utf-8")
        for must in ("NODE_SCOPE", "nodeScopeGuard", "nodeScopeMemberPanel",
                     "clusterRemoteReloadSubplugin", "clusterRemoteInstallDeps",
                     "clusterRemoteLoadDepsSources", "clusterRemoteEndstoneDep",
                     "clusterRemoteLoadFiles", "clusterRemoteReadFile",
                     "clusterRemoteSaveFile", "clusterRemoteLoadChatFilter",
                     "clusterRemoteSaveChatFilter", "clusterRemoteImportChatFilter",
                     "clusterRemoteUnbindWhitelist"):
            assert must in pages, must
        # 归属表同时含 node-local 与 global 两类资源（唯一事实源）
        assert '"node"' in pages and '"global"' in pages
        assert "chat_filter.get" in pages and "whitelist.unbind" in pages
        assert "connectionsWrite" in pages and "marketplace" in pages

    def test_app_js_member_branches_present(self) -> None:
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        for fn in self.MEMBER_BRANCHED:
            window = self._fn_window(app, fn)
            assert "clusterPanelMember()" in window or "nodeScopeGuard(" in window, \
                f"{fn} 缺成员面板分支/守卫"

    def test_app_js_global_guards_present(self) -> None:
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        for fn in self.GLOBAL_GUARDED:
            window = self._fn_window(app, fn)
            assert "nodeScopeGuard(" in window, f"{fn} 缺 gateway-global 守卫"

    def test_api_sends_panel_scope_header(self) -> None:
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        assert '"X-Lumen-Panel"' in app
        # 成员名必须百分号编码：HTTP 头只允许 ISO-8859-1，中文服名裸进头
        # 会让 fetch 抛 "non ISO-8859-1 code point"（成员面板整页请求全挂）
        assert 'member:" + encodeURIComponent(clusterPanelMember())' in app

    def test_cluster_js_token_guard_and_whitelist_unbind(self) -> None:
        core = (STATIC / "cluster.js").read_text(encoding="utf-8")
        assert 'nodeScopeGuard("clusterToken")' in core
        pages = (STATIC / "cluster_pages.js").read_text(encoding="utf-8")
        # 成员白名单行从只读占位升级为远程解绑按钮
        assert "wl-unbind-btn" in pages
        assert "member_whitelist_readonly" not in pages

    def test_nodescope_i18n_keys_three_langs(self) -> None:
        locales = ROOT / "src" / "endstone_lumenbridge" / "locales"
        for lang in ("zh_CN", "zh_TW", "en"):
            data = json.loads((locales / f"{lang}.json").read_text(encoding="utf-8"))
            clusterui = data["clusterui"]
            for key in ("nodescope_global_forbidden", "nodescope_framework_hint",
                        "member_task_note"):
                assert key in clusterui, f"{lang}.{key}"
            assert "nodescope_global_forbidden" in data["webui"]["msg"], lang
