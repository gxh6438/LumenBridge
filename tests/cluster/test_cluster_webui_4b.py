"""WebUI 集群后端能力面测试（分服双面板架构）。

覆盖：
- 审计器 ≥4：写入 / 轮转单代 / tail 跨 .old / detail 截断；
- 端口重试 ≥2：占用 +1 成功 / 全部失败仅禁用不抛；
- member_rpc kinds ≥6：config.set 禁改键与成功 / logs.tail 上限 /
  result_too_large / 未知 kind（复跑）+ A5 写类五件套；
- cluster_api ≥5：state readonly / rpc 聚合 / token 只落 sha256 /
  已删端点回归 404（rules-global / kick / auto-sync）；
- 前端契约：cluster.js / cluster_pages.js / index.html 静态资源就位。
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.cluster.audit import ClusterAuditLogger, _DETAIL_MAX_CHARS
from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler
from endstone_lumenbridge.plugin import LumenBridgePlugin
from endstone_lumenbridge.webui.logbuffer import LogBuffer

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "endstone_lumenbridge" / "webui" / "static"


class _NilLogger:
    def info(self, _m: object) -> None: pass
    def warning(self, _m: object) -> None: pass
    def error(self, _m: object) -> None: pass
    def debug(self, _m: object) -> None: pass
    def exception(self, _m: object) -> None: pass


# ---------------------------------------------------------------------------
# 审计器
# ---------------------------------------------------------------------------


class TestClusterAudit:
    def _mk(self, tmp_path: Path, max_bytes: int = 5 * 1024 * 1024) -> ClusterAuditLogger:
        return ClusterAuditLogger(tmp_path / "audit.jsonl", max_bytes=max_bytes)

    def test_log_append_and_tail_newest_first(self, tmp_path: Path) -> None:
        audit = self._mk(tmp_path)
        audit.log("config.set", "member-1", actor="webui", origin_ip="127.0.0.1", rid="r1")
        audit.log("rules.save", "member-2", actor="webui", origin_ip="127.0.0.2", rid="r2")
        entries = audit.tail(10)
        assert len(entries) == 2
        assert entries[0]["action"] == "rules.save"      # 新 → 旧
        assert entries[1]["rid"] == "r1"
        assert entries[0]["origin_ip"] == "127.0.0.2"
        assert isinstance(entries[0]["time"], float)

    def test_rotation_keeps_single_generation(self, tmp_path: Path) -> None:
        audit = self._mk(tmp_path, max_bytes=64 * 1024)   # 下限 64KB
        payload = "x" * 1024
        for i in range(200):                               # ~200KB > 64KB，必轮转
            audit.log("bulk", f"t{i}", detail=payload)
        old = tmp_path / "audit.jsonl.old"
        cur = tmp_path / "audit.jsonl"
        assert old.is_file() and cur.is_file()              # 轮转发生且保留单代
        assert old.stat().st_size >= 64 * 1024

    def test_tail_crosses_rotated_file(self, tmp_path: Path) -> None:
        audit = self._mk(tmp_path)
        for i in range(3):
            audit.log("old-gen", f"o{i}")
        # 手工模拟轮转：现文件挪到 .old，再写新代
        (tmp_path / "audit.jsonl").replace(tmp_path / "audit.jsonl.old")
        audit.log("new-gen", "n0")
        entries = audit.tail(10)
        actions = [e["action"] for e in entries]
        assert actions == ["new-gen", "old-gen", "old-gen", "old-gen"]

    def test_detail_truncated_with_ellipsis(self, tmp_path: Path) -> None:
        audit = self._mk(tmp_path)
        big = "x" * (_DETAIL_MAX_CHARS + 500)
        audit.log("big.detail", "t", detail=big)
        entry = audit.tail(1)[0]
        assert isinstance(entry["detail"], str)
        assert len(entry["detail"]) == _DETAIL_MAX_CHARS
        assert entry["detail"].endswith("…")

    def test_corrupt_lines_skipped_in_tail(self, tmp_path: Path) -> None:
        audit = self._mk(tmp_path)
        audit.log("valid", "t")
        with (tmp_path / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write("{not json}\n")
        entries = audit.tail(5)
        assert [e["action"] for e in entries] == ["valid"]


# ---------------------------------------------------------------------------
# WebUI 端口重试
# ---------------------------------------------------------------------------


def _busy_socket() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s


class TestPortRetry:
    def _mk_webui(self, tmp_path: Path, port: int):
        from endstone_lumenbridge.config import ConfigManager
        from endstone_lumenbridge.event_bus import EventBus
        from endstone_lumenbridge.webui.server import WebUIServer

        plugin = SimpleNamespace(
            logger=_NilLogger(), _tee_logger=None,
            config_manager=ConfigManager(tmp_path, _NilLogger()),
            log_buffer=LogBuffer(), bus=EventBus(_NilLogger()),
            _pip_manager_lock=threading.RLock(), _pip_manager=None,
            _pip_serial_lock=threading.Lock(),
            server=SimpleNamespace(online_players=[]),
        )
        plugin.config_manager.apply_patch({
            "webui": {"password": "pw-4b-test", "secret": "s-4b", "port": port},
        })
        return WebUIServer(plugin)

    def test_busy_port_moves_to_next(self, tmp_path: Path) -> None:
        busy = _busy_socket()
        port = busy.getsockname()[1]
        try:
            webui = self._mk_webui(tmp_path, port)
            webui.start()
            try:
                assert webui._httpd is not None
                assert webui.port == port + 1        # 占用 +1 重试成功
            finally:
                webui.stop()
        finally:
            busy.close()

    def test_all_ports_failed_disables_without_raising(self, tmp_path: Path) -> None:
        from endstone_lumenbridge.webui import server as server_mod

        first = _busy_socket()
        base = first.getsockname()[1]
        second = socket.socket(socket.AF_INET, socket.SOCK_STREAM)   # 显式占住 base+1
        second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        second.bind(("127.0.0.1", base + 1))
        second.listen(1)
        hold = [first, second]
        try:
            webui = self._mk_webui(tmp_path, base)
            with patch.object(server_mod, "_PORT_RETRY_MAX", 1):
                webui.start()                         # base 与 base+1 全占用 → 不得抛出
            assert webui._httpd is None               # 仅禁用（不阻塞开服）
        finally:
            for s in hold:
                s.close()


# ---------------------------------------------------------------------------
# member_rpc kinds
# ---------------------------------------------------------------------------


class _RpcStubPlugin:
    """MemberRpcHandler 直接分派的最小桩（持真实 ConfigManager / LogBuffer）。"""

    def __init__(self, tmp_path: Path) -> None:
        from endstone_lumenbridge.config import ConfigManager
        from endstone_lumenbridge.event_bus import EventBus

        self.logger = _NilLogger()
        self.data_folder = tmp_path
        self.config_manager = ConfigManager(tmp_path, _NilLogger())
        self.bus = EventBus(_NilLogger())
        self.log_buffer = LogBuffer()
        self.regex_module = None
        self.whitelist_module = None
        self.subplugin_manager = None
        self.webui = None
        self._pip_manager_lock = threading.RLock()
        self._pip_manager = None
        self._pip_serial_lock = threading.Lock()


def _call_rpc(plugin: _RpcStubPlugin, kind: str, args: dict, timeout: float = 5.0) -> dict:
    handler = MemberRpcHandler(plugin)
    box: dict = {}

    def reply(payload: dict) -> None:
        box.update(payload)

    handler.handle(kind, args, reply)
    deadline = time.monotonic() + timeout
    while not box and time.monotonic() < deadline:
        time.sleep(0.01)
    return box


class TestMemberRpcKinds:
    def test_config_set_forbidden_keys_rejected(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "config.set", {"patch": {"cluster": {"role": "member"}}})
        assert out["ok"] is False
        assert out["reason"] == "forbidden_keys"
        assert "cluster" in out["keys"]

    def test_config_set_applies_patch_and_broadcasts(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        seen: list = []
        plugin.bus.on("config.update.core", lambda p: seen.append(p))
        out = _call_rpc(plugin, "config.set", {"patch": {"chat": {"forward_cancelled": "never"}}})
        assert out["ok"] is True
        assert out["applied"] == ["chat"]
        assert plugin.config_manager.data["chat"]["forward_cancelled"] == "never"
        assert seen and seen[0]["chat"]["forward_cancelled"] == "never"

    def test_logs_tail_caps_at_200(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        entries = [{"time": f"2026-01-01 00:00:{i:02d}", "plugin": "p",
                    "msg": f"m{i}", "level": "INFO"} for i in range(300)]
        plugin.log_buffer._cache.extend(entries)
        out = _call_rpc(plugin, "logs.tail", {"limit": 999})
        assert out["ok"] is True
        assert len(out["logs"]) == 200              # 单次返回上限 200
        out100 = _call_rpc(plugin, "logs.tail", {"limit": 100})
        assert len(out100["logs"]) == 100

    def test_subplugin_config_get_returns_schema_snapshot(self, tmp_path: Path) -> None:
        """成员面板配置弹窗数据源：schema 深拷贝快照 + 未注册回 no_such_config。"""
        plugin = _RpcStubPlugin(tmp_path)
        schema = {"items": [{"key": "greet", "type": "text", "val": "hi"}]}
        plugin.webui = SimpleNamespace(plugins_config_schema={"demo": schema})
        out = _call_rpc(plugin, "subplugin.config.get", {"name": "demo"})
        assert out["ok"] is True
        assert out["schema"]["items"][0]["val"] == "hi"
        out["schema"]["items"][0]["val"] = "mutated"      # 快照可安全改动
        assert schema["items"][0]["val"] == "hi"          # 原 schema 不受影响
        # 空名 / 未注册名
        assert _call_rpc(plugin, "subplugin.config.get", {"name": ""})["reason"] == "bad_request"
        assert _call_rpc(plugin, "subplugin.config.get", {"name": "ghost"})["reason"] == "no_such_config"
        # 无 webui（桩缺属性）同样回 no_such_config 而非异常
        plugin.webui = None
        assert _call_rpc(plugin, "subplugin.config.get", {"name": "demo"})["reason"] == "no_such_config"

    def test_subplugin_list_includes_has_config_flag(self, tmp_path: Path) -> None:
        """subplugin.list 回执带 has_config（成员面板渲染配置按钮的数据依据）。"""
        plugin = _RpcStubPlugin(tmp_path)

        class _Sp:
            manifest = {"version": "1.0", "desc": "d", "load": True}
            loaded, error = True, ""

        class _Mgr:
            _lock = threading.Lock()
            subplugins = {"with_cfg": _Sp(), "no_cfg": _Sp()}

        plugin.subplugin_manager = _Mgr()
        plugin.webui = SimpleNamespace(plugins_config_schema={"with_cfg": {"items": []}})
        out = _call_rpc(plugin, "subplugin.list", {})
        assert out["ok"] is True
        flags = {sp["name"]: sp["has_config"] for sp in out["subplugins"]}
        assert flags == {"with_cfg": True, "no_cfg": False}

    def test_rpc_result_too_large_reply_wrapped(self) -> None:
        """_on_cluster_rpc_request 回执包装：超 RPC_PAYLOAD_LIMIT → result_too_large。"""
        sent: list = []
        member = SimpleNamespace(send=lambda t, d, mid=None: sent.append((t, d)))

        class _Huge:
            def handle(self, kind: str, d: dict, reply: Any) -> None:
                reply({"ok": True, "logs": [{"msg": "x" * 300_000}]})

        plugin = SimpleNamespace(
            cluster_member=member,
            _cluster_command_dedup=P.DedupLRU(capacity=64),
            _cluster_member_rpc=_Huge(),
        )
        LumenBridgePlugin._on_cluster_rpc_request(
            plugin, {"rid": "rid-x", "kind": "logs.tail"}, "mid-x")
        assert len(sent) == 1
        body = sent[0][1]
        assert body["ok"] is False
        assert body["reason"] == "result_too_large"
        assert body["rid"] == "rid-x"

    def test_unknown_kind_replies_unknown(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "no.such.kind", {})
        assert out["ok"] is False
        assert out["reason"] == "unknown_kind"


# ---------------------------------------------------------------------------
# A5 写类 kinds：subplugin.config.set / toggle / uninstall + pip.install / uninstall
# ---------------------------------------------------------------------------


class TestMemberRpcWriteKinds:

    def test_write_kinds_registered_in_caps(self) -> None:
        """三件套契约：kind → 能力位映射齐全，写类全部入审计集合。"""
        from endstone_lumenbridge.webui.routes.cluster_api import _KIND_CAPS, _WRITE_KINDS

        for kind in ("subplugin.config.set", "subplugin.toggle", "subplugin.uninstall"):
            assert _KIND_CAPS[kind] == "subplugin"
        for kind in ("pip.install", "pip.uninstall"):
            assert _KIND_CAPS[kind] == "pip"
        assert _WRITE_KINDS >= {
            "subplugin.config.set", "subplugin.toggle", "subplugin.uninstall",
            "pip.install", "pip.uninstall",
        }

    # ---- subplugin.config.set ----

    def test_sp_config_set_without_webui_replies_no_such_config(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "subplugin.config.set", {"name": "sp1", "values": {"k": "v"}})
        assert out["ok"] is False
        assert out["reason"] == "no_such_config"

    def test_sp_config_set_applies_and_emits(self, tmp_path: Path) -> None:
        """与本地 api_plugin_config_post 同口径：类型校验过滤 + 只广播写入键。"""
        plugin = _RpcStubPlugin(tmp_path)
        schema = {"items": [
            {"key": "greet", "type": "text", "val": ""},
            {"key": "limit", "type": "number", "val": 1, "min": 0, "max": 9},
            {"type": "section"},
        ]}
        plugin.webui = SimpleNamespace(
            plugins_config_schema={"sp1": schema}, _ext_lock=threading.RLock())
        seen: list = []
        plugin.bus.on("config.update.sp1", lambda k, v: seen.append((k, v)))
        # limit_bad=True 对 number 非法（bool 显式排除）、bad 键不在表单 → 均跳过
        out = _call_rpc(plugin, "subplugin.config.set", {
            "name": "sp1",
            "values": {"greet": "hi", "limit": 5, "limit_bad": True, "bad": "x"},
        })
        assert out["ok"] is True
        assert sorted(out["applied"]) == ["greet", "limit"]
        assert schema["items"][0]["val"] == "hi"
        assert schema["items"][1]["val"] == 5
        assert ("greet", "hi") in seen and ("limit", 5) in seen

    def test_sp_config_set_bad_request(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "subplugin.config.set", {"name": "", "values": {"k": 1}})
        assert out["ok"] is False
        assert out["reason"] == "bad_request"

    # ---- subplugin.toggle / uninstall ----

    def test_sp_toggle_calls_manager(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        calls: list = []
        plugin.subplugin_manager = SimpleNamespace(
            set_enabled=lambda n, e: calls.append((n, e)) or True)
        out = _call_rpc(plugin, "subplugin.toggle", {"name": "sp1", "enable": False})
        assert out["ok"] is True and out["enable"] is False
        assert calls == [("sp1", False)]

    def test_sp_toggle_missing_enable_rejected(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "subplugin.toggle", {"name": "sp1"})
        assert out["ok"] is False
        assert out["reason"] == "bad_request"

    def test_sp_toggle_manager_rejects(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        plugin.subplugin_manager = SimpleNamespace(set_enabled=lambda n, e: False)
        out = _call_rpc(plugin, "subplugin.toggle", {"name": "nope", "enable": True})
        assert out["ok"] is False                    # 成员侧 set_enabled=False（不存在）

    def test_sp_uninstall_calls_manager(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        calls: list = []
        plugin.subplugin_manager = SimpleNamespace(
            uninstall=lambda n: calls.append(n) or (True, "ok"))
        out = _call_rpc(plugin, "subplugin.uninstall", {"name": "sp1"})
        assert out["ok"] is True and out["msg"] == "ok"
        assert calls == ["sp1"]

    def test_sp_uninstall_no_manager(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "subplugin.uninstall", {"name": "sp1"})
        assert out["ok"] is False
        assert out["reason"] == "no_subplugin_manager"

    # ---- pip.install / pip.uninstall ----

    def test_pip_install_rejects_injection_arg(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "pip.install", {"packages": ["requests", "-i http://evil"]})
        assert out["ok"] is False
        assert out["reason"] == "invalid_package"
        assert "-i http://evil" in out["packages"]

    def test_pip_install_runs_manager(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        calls: list = []
        plugin._pip_manager = SimpleNamespace(
            enable=True, install=lambda pkgs: calls.append(pkgs) or (True, "installed"))
        out = _call_rpc(plugin, "pip.install", {"packages": ["requests>=2.0"]})
        assert out["ok"] is True and out["msg"] == "installed"
        assert calls == [["requests>=2.0"]]

    def test_pip_install_disabled(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        plugin._pip_manager = SimpleNamespace(enable=False)
        out = _call_rpc(plugin, "pip.install", {"packages": ["requests"]})
        assert out["ok"] is False
        assert out["reason"] == "pip_disabled"

    def test_pip_uninstall_rejects_vcs_url(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        out = _call_rpc(plugin, "pip.uninstall", {"package": "git+http://x"})
        assert out["ok"] is False
        assert out["reason"] == "invalid_package"

    def test_pip_uninstall_runs_manager(self, tmp_path: Path) -> None:
        plugin = _RpcStubPlugin(tmp_path)
        calls: list = []
        plugin._pip_manager = SimpleNamespace(
            enable=True, uninstall=lambda p: calls.append(p) or (True, "gone"))
        out = _call_rpc(plugin, "pip.uninstall", {"package": "requests"})
        assert out["ok"] is True
        assert calls == ["requests"]


# ---------------------------------------------------------------------------
# cluster_api（HTTP 层）
# ---------------------------------------------------------------------------


class TestClusterApiHttp:
    def _setup(self, tmp_path: Path):
        from endstone_lumenbridge.config import ConfigManager
        from endstone_lumenbridge.connections import ConnectionManager
        from endstone_lumenbridge.event_bus import EventBus
        from endstone_lumenbridge.webui.server import WebUIServer

        plugin = SimpleNamespace(
            logger=_NilLogger(), _tee_logger=None,
            config_manager=ConfigManager(tmp_path, _NilLogger()),
            connections=ConnectionManager(tmp_path, _NilLogger()),
            log_buffer=LogBuffer(), bus=EventBus(_NilLogger()),
            whitelist_module=None, regex_module=None, subplugin_manager=None,
            _pip_manager_lock=threading.RLock(), _pip_manager=None,
            _pip_serial_lock=threading.Lock(),
            data_folder=tmp_path,
        )
        plugin.config_manager.apply_patch({
            "webui": {"password": "pw-4b", "secret": "sec-4b", "port": 10240},
        })
        # port=0 让 start() 取临时空闲端口；启动后恢复合法值——后续 token 端点
        # 的 apply_patch 全量校验会拒绝 0（同 test_webui_http 的先例处理）
        plugin.config_manager.data["webui"]["port"] = 0
        webui = WebUIServer(plugin)
        webui.start()
        assert webui._httpd is not None
        plugin.config_manager.data["webui"]["port"] = 10240
        plugin.cluster_role = "standalone"
        plugin.cluster_gateway = None
        plugin.cluster_member = None
        plugin.cluster_config = {}
        plugin._cluster_audit = None
        plugin.cluster_members_view = lambda: {}
        plugin.submit_cluster_rpc = lambda *a, **k: False
        plugin.server_name = "主服"
        port = webui._httpd.server_address[1]
        return plugin, webui, f"http://127.0.0.1:{port}"

    def _req(self, base: str, method: str, path: str, body: dict | None = None, token: str = ""):
        import http.client
        from urllib.parse import urlparse

        u = urlparse(base)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body)
        if token:
            headers["Authorization"] = "Bearer " + token
        conn.request(method, path, payload, headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def _login(self, base: str) -> str:
        status, data = self._req(base, "POST", "/api/auth/login", {"password": "pw-4b"})
        assert status == 200
        return data["data"]["token"]

    def test_state_standalone_hidden_members(self, tmp_path: Path) -> None:
        _p, webui, base = self._setup(tmp_path)
        try:
            token = self._login(base)
            status, data = self._req(base, "GET", "/api/cluster/state", token=token)
            assert status == 200
            assert data["data"]["role"] == "standalone"
            assert data["data"]["members"] == {}
            assert "readonly" not in data["data"]  # v1.2 移除只读横幅语义
        finally:
            webui.stop()

    def test_state_member_connected_reports_gateway(self, tmp_path: Path) -> None:
        plugin, webui, base = self._setup(tmp_path)
        try:
            plugin.cluster_role = "member"
            plugin.cluster_member = SimpleNamespace(is_connected=True, gateway_url="ws://gw:9301")
            plugin.cluster_members_view = lambda: {"m1": {"online": True}}
            token = self._login(base)
            status, data = self._req(base, "GET", "/api/cluster/state", token=token)
            assert "readonly" not in data["data"]  # v1.2 移除只读横幅语义
            assert data["data"]["gateway_url"] == "ws://gw:9301"
            assert "m1" in data["data"]["members"]
        finally:
            webui.stop()

    def test_rpc_gateway_only_and_offline_result(self, tmp_path: Path) -> None:
        plugin, webui, base = self._setup(tmp_path)
        try:
            plugin.cluster_role = "member"
            token = self._login(base)
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                                     {"kind": "config.get", "servers": ["m1"]}, token)
            assert status == 403                               # 网关限定

            plugin.cluster_role = "gateway"
            plugin.cluster_gateway = SimpleNamespace()
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                                     {"kind": "config.get", "servers": ["m1"]}, token)
            assert status == 200
            assert data["data"]["results"]["m1"]["reason"] == "offline"
            # kind 白名单拒绝
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                                     {"kind": "evil.kind", "servers": ["m1"]}, token)
            assert status == 400
        finally:
            webui.stop()

    def test_rpc_write_kinds_args_validated(self, tmp_path: Path) -> None:
        """A5 写类 kind：网关侧参数归一化（非法 400 / 合法但成员离线 → offline）。"""
        plugin, webui, base = self._setup(tmp_path)
        try:
            plugin.cluster_role = "gateway"
            plugin.cluster_gateway = SimpleNamespace()
            token = self._login(base)
            # pip.install 选项注入 → 400（不打到成员）
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                {"kind": "pip.install", "servers": ["m1"],
                 "args": {"packages": ["-i http://evil"]}}, token)
            assert status == 400
            # subplugin.toggle 缺 enable → 400
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                {"kind": "subplugin.toggle", "servers": ["m1"], "args": {"name": "sp1"}}, token)
            assert status == 400
            # subplugin.config.set values 非对象 → 400
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                {"kind": "subplugin.config.set", "servers": ["m1"],
                 "args": {"name": "sp1", "values": "x"}}, token)
            assert status == 400
            # 合法参数 + 成员离线 → 200 + offline（submit 桩返回 False）
            status, data = self._req(base, "POST", "/api/cluster/rpc",
                {"kind": "pip.uninstall", "servers": ["m1"],
                 "args": {"package": "requests"}}, token)
            assert status == 200
            assert data["data"]["results"]["m1"]["reason"] == "offline"
            assert data["data"]["kind"] == "pip.uninstall"
        finally:
            webui.stop()

    def test_token_plaintext_once_only_hash_persisted(self, tmp_path: Path) -> None:
        plugin, webui, base = self._setup(tmp_path)
        try:
            import hashlib
            # 集群卡片切到 gateway 角色（token 归档为 sha256 存储的载体）
            card_id = plugin.connections.cluster_card()["id"]
            plugin.connections.update(card_id, {"role": "gateway", "server_name": "gw-main"})
            plugin.cluster_role = "gateway"
            plugin.cluster_gateway = SimpleNamespace()
            plugin.reload_cluster_connection = lambda: False
            token = self._login(base)
            status, data = self._req(base, "POST", "/api/cluster/token", token=token)
            assert status == 200
            plaintext = data["data"]["token"]
            stored = plugin.connections.cluster_card()["token"]
            assert stored != plaintext                        # 落盘只存哈希
            assert len(stored) == 64
            assert hashlib.sha256(plaintext.encode()).hexdigest() == stored
        finally:
            webui.stop()

    def test_state_reports_cluster_enabled(self, tmp_path: Path) -> None:
        """A2 开关：state 端点透出 cluster_enabled（属性归读逻辑见单测）。"""
        plugin, webui, base = self._setup(tmp_path)
        try:
            plugin.cluster_role = "gateway"
            plugin.cluster_enabled = False
            token = self._login(base)
            status, data = self._req(base, "GET", "/api/cluster/state", token=token)
            assert status == 200
            assert data["data"]["cluster_enabled"] is False
            assert data["data"]["role"] == "gateway"
        finally:
            webui.stop()

    def test_deleted_cluster_endpoints_return_404(self, tmp_path: Path) -> None:
        """v2 重构删除的端点回归：rules-global / kick / auto-sync 一律 404。"""
        _p, webui, base = self._setup(tmp_path)
        try:
            token = self._login(base)
            for method, path in (
                ("GET", "/api/cluster/rules-global"),
                ("POST", "/api/cluster/rules-global"),
                ("POST", "/api/cluster/kick"),
                ("GET", "/api/cluster/auto-sync"),
                ("POST", "/api/cluster/auto-sync"),
            ):
                status, _data = self._req(base, method, path, {} if method == "POST" else None, token)
                assert status == 404, (method, path, status)
            # 保留端点仍可用
            status, _data = self._req(base, "GET", "/api/cluster/state", token=token)
            assert status == 200
        finally:
            webui.stop()


# ---------------------------------------------------------------------------
# 前端契约：静态资源就位（Phase 4b 前端交付的回归锚点）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A2 集群适配器总开关（enabled）
# ---------------------------------------------------------------------------


class TestClusterAdapterSwitch:
    def _mk_cm(self, tmp_path: Path, enabled: Any) -> Any:
        from endstone_lumenbridge.connections import ConnectionManager

        cm = ConnectionManager(tmp_path, _NilLogger())
        card = cm.cluster_card()
        assert card is not None
        if enabled is not True:
            cm.update(str(card["id"]), {"enabled": enabled})
        return cm

    def test_default_and_persisted_switch(self, tmp_path: Path) -> None:
        cm = self._mk_cm(tmp_path, True)
        card = cm.cluster_card()
        assert card["enabled"] is True                     # 默认开
        cm.update(str(card["id"]), {"role": "gateway", "server_name": "gw", "enabled": False})
        card = cm.cluster_card()
        assert card["enabled"] is False                     # 落盘保留可再开
        assert card["role"] == "gateway"                    # 其余配置不动

    def test_legacy_card_without_enabled_merges_true(self, tmp_path: Path) -> None:
        from endstone_lumenbridge.connections import ConnectionManager

        conn_dir = tmp_path / "connections"
        conn_dir.mkdir(parents=True)
        (conn_dir / "cluster.json").write_text(json.dumps({
            "version": 1,
            "adapters": [{"id": "cl_x", "type": "cluster", "name": "多服集群",
                          "role": "gateway", "server_name": "gw",
                          "listen": "127.0.0.1:8790", "token": ""}],
        }, ensure_ascii=False), encoding="utf-8")
        cm = ConnectionManager(tmp_path, _NilLogger())
        assert cm.cluster_card()["enabled"] is True         # 存量卡默认开

    def test_non_bool_enabled_rejected(self, tmp_path: Path) -> None:
        from endstone_lumenbridge.connections import (
            ConnectionManager, ConnectionValidationError,
        )

        cm = ConnectionManager(tmp_path, _NilLogger())
        card = cm.cluster_card()
        with pytest.raises(ConnectionValidationError):
            cm.update(str(card["id"]), {"enabled": "yes"})

    def test_role_gated_by_enabled(self, tmp_path: Path) -> None:
        """enabled=false → cluster_role 归读 standalone（等效单服）。"""
        cm = self._mk_cm(tmp_path, False)
        cm.update(str(cm.cluster_card()["id"]),
                  {"role": "gateway", "server_name": "gw"})
        plugin = SimpleNamespace(connections=cm)
        assert LumenBridgePlugin.cluster_role.fget(plugin) == "standalone"
        assert LumenBridgePlugin.cluster_enabled.fget(plugin) is False
        cm.update(str(cm.cluster_card()["id"]), {"enabled": True})
        assert LumenBridgePlugin.cluster_role.fget(plugin) == "gateway"
        assert LumenBridgePlugin.cluster_enabled.fget(plugin) is True


class TestFrontendContract:
    """v2 分服双面板前端契约：挂载点锚定 + 成员面板分支锚定 + 删除项回归锚点。"""

    def test_cluster_frontend_files_exist(self) -> None:
        for name in ("cluster.js", "cluster_pages.js", "cluster_select.js"):
            text = (STATIC / name).read_text(encoding="utf-8")
            assert "cluster" in text
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for script in ("cluster.js", "cluster_pages.js", "cluster_select.js"):
            assert f'src="{script}"' in html, script

    def test_index_html_has_cluster_mount_points(self) -> None:
        """v2 保留挂载点必须存在；已删除的融合期挂载点必须不存在（回归锚点）。"""
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for must in (
            "cluster-server-capsule", "cluster-select-view",
            "cluster-audit-btn", "cluster-audit-box",
            "dash-switch-section", "dash-switch-body",
        ):
            assert must in html, must
        # v1.2 移除"成员模式只读视图"横幅（与实际可写本地面板自相矛盾）
        assert "cluster-readonly-banner" not in html
        # 需求 1/3/4/5/6/7：picker 条 / 成员表 / 附属卡 / 批量按钮 / 三模式 / auto_sync / 跨服清单 / 合并流
        for gone in (
            "cluster-picker-bar", "dash-cluster-section", "cluster-join-card",
            "cluster-config-batch-btn", "cluster-rules-seg", "cluster-rules-global",
            "cluster-rules-batch", "auto-sync-section", "pip-cluster-box",
            "cluster-log-merge", "loadClusterExtras", "pushConfigBatch",
            "setRulesScopeMode", "autoSyncAdd", "toggleClusterLogs",
        ):
            assert gone not in html, gone

    def test_app_js_hooks_cluster_polling(self) -> None:
        """app.js 双面板钩子：轮询挂载/清理 + 集群数据源分流 + 全局应用通道。"""
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        for must in (
            "startClusterPolling",          # showApp 挂载
            "stopClusterPolling",           # logout 清理
            "clusterPanelMember",           # 双面板路由核心（各 loader 分流）
            "clusterRemoteSaveConfig",      # 成员面板配置保存
            "clusterRemoteLoadRules",       # 成员面板规则加载
        ):
            assert must in app, must
        # B3 融合提示：本地保存成功后的全局应用通道
        assert 'clusterSyncWrite("config.set"' in app
        assert 'clusterSyncWrite("rules.save"' in app
        # 已删除的融合期钩子不得回潮
        for gone in ("loadClusterExtras", "applyClusterWhitelistView", "syncRulesLocalPanes"):
            assert gone not in app, gone

    def test_app_js_member_panel_branches(self) -> None:
        """成员面板分支契约：八处 loader 均须有 clusterPanelMember() 分流。"""
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        for loader in (
            "loadConfig", "saveConfig", "loadRules", "saveRules",
            "loadWhitelist", "loadSubplugins", "loadPipPackages", "initLogs",
            "loadDashboard", "toggleSubplugin", "uninstallPlugin", "pipInstall",
            "pipUninstall", "openPluginConfig", "savePluginConfig", "pollExternalConfig",
        ):
            start = app.index(f"function {loader}")
            # 函数体粗界：到下一个顶层 function（截 3000 字符足够覆盖函数头部分支）
            window = app[start:start + 3000]
            assert "clusterPanelMember()" in window, f"{loader} 缺成员面板分支"

    def test_clusterui_i18n_keys_present_in_three_langs(self) -> None:
        locales = ROOT / "src" / "endstone_lumenbridge" / "locales"
        zh = json.loads((locales / "zh_CN.json").read_text(encoding="utf-8"))["clusterui"]
        for lang in ("zh_TW", "en"):
            other = json.loads((locales / f"{lang}.json").read_text(encoding="utf-8"))["clusterui"]
            assert set(other.keys()) == set(zh.keys())
        for must in (
            "switch_title", "switch_open", "switch_hint",
            "select_foot_hint", "select_local_self", "panel_target",
            "member_read_failed", "member_write_ok", "member_write_fail",
            "member_whitelist_readonly", "token_regen_button", "token_once_warning",
            "audit_button",
        ):
            assert must in zh, must
        # v2 删除项的 clusterui 死键不得回潮
        for gone in ("dashboard_title", "rules_local", "rules_global", "rules_batch",
                     "sync_title", "config_batch_button", "log_merge_label",
                     "kick_button", "join_member_title"):
            assert gone not in zh, gone

    def test_cluster_select_frontend_contract(self) -> None:
        """B2 选服页契约：整页替换 + 进入面板 + 胶囊。"""
        text = (STATIC / "cluster_select.js").read_text(encoding="utf-8")
        for must in ("clusterSelectGate", "showClusterSelectPage", "enterPanelFromSelect",
                     "renderClusterSelectView", "updateClusterCapsule", "openClusterSelect"):
            assert must in text, must
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        assert 'src="cluster_select.js"' in html
        assert 'id="cluster-select-view"' in html
        assert 'id="cluster-server-capsule"' in html
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        assert "clusterSelectGate" in app          # showApp 登录门钩子
        # B3 全局应用通道：本地写操作的成功路径均挂 clusterSyncWrite
        for must in ("clusterSyncWrite", "subplugin.toggle", "subplugin.uninstall",
                     "subplugin.config.set", "pip.uninstall", "pip.install"):
            assert must in app, must
        pages = (STATIC / "cluster_pages.js").read_text(encoding="utf-8")
        assert "clusterSyncWrite" in pages
        # 成员面板读写原语齐备（子插件配置弹窗远端化）
        for must in ("clusterMemberRead", "clusterMemberWrite", "stripMaskedSensitive",
                     "clusterRemoteLoadPluginConfig", "clusterRemoteSavePluginConfig",
                     "startMemberLogPolling", "stopMemberLogPolling"):
            assert must in pages, must
        # cluster.js 双面板路由核心与总览切换模块
        core = (STATIC / "cluster.js").read_text(encoding="utf-8")
        for must in ("clusterPanelMember", "renderDashboardSwitchCard", "setClusterScope",
                     "reloadCurrentPageData", "applyPanelNavGating", "clusterRegenToken"):
            assert must in core, must
        assert "apply_global_confirm" in pages      # 弹窗文案键

    def test_cluster_select_i18n_keys(self) -> None:
        """B2/B3 新增 i18n 键三语齐备。"""
        locales = ROOT / "src" / "endstone_lumenbridge" / "locales"
        zh = json.loads((locales / "zh_CN.json").read_text(encoding="utf-8"))["clusterui"]
        for must in ("select_title", "select_subtitle", "select_local_badge", "select_local_desc",
                     "select_member_badge", "select_member_desc", "select_enter",
                     "capsule_current", "capsule_switch",
                     "apply_global_confirm", "apply_global_ok", "apply_global_fail"):
            assert must in zh, must
        for lang in ("zh_TW", "en"):
            other = json.loads((locales / f"{lang}.json").read_text(encoding="utf-8"))["clusterui"]
            assert set(other.keys()) == set(zh.keys())
