"""v1.3.2 前缀/作用域/幽灵卡片回归测试（本轮 4 项根因修复）。

- #1 成员市场同步安装：install_from_zip 必须投服务器主线程（与主服
  市场安装同构）；下载失败回 download_failed 细分（不再笼统 error）。
- #2 幽灵 OneBot 卡片：加载时「target 恰为示例占位 ws://127.0.0.1:3001
  且无任何用户痕迹」的卡片停用；OneBotAdapter 构造默认 target 为空。
- #3 子插件 call_action("send_group_msg")：注入服名前缀（独占一行）；
  成员中继把发送类 action 回传主服（此前静默吞掉，消息根本发不出）。
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from endstone_lumenbridge.cluster.member_rpc import MemberRpcHandler
from endstone_lumenbridge.cluster.relay import ClusterRelayAdapter
from endstone_lumenbridge.connections import ConnectionManager

_LOG = logging.getLogger("v16-fix-test")


class _Logger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


# ---------------------------------------------------------------- #1 主线程安装


class _MgrStub:
    """install_from_zip 桩：记录执行线程，返回成功三元组。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.result = (True, "安装成功", "demo")
        self.raise_exc: Exception | None = None

    def install_from_zip(self, zip_path: str):
        self.calls.append((zip_path, threading.get_ident()))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.result


class _PluginMainlineStub:
    """成员 rpc 处理器所需 plugin 桩（主线程判定可切换）。"""

    def __init__(self, *, on_main: bool, delay: float = 0.0) -> None:
        self.subplugin_manager = None
        self.config_manager = SimpleNamespace(data={"webui": {}, "marketplace": {}})
        self.logger = _LOG
        self._on_main = on_main
        self._delay = delay
        self.scheduled: list[threading.Event] = []

    def is_on_main_thread(self) -> bool:
        return self._on_main

    def run_on_main(self, func, delay: int = 1) -> None:
        # 模拟服务器主线程调度（可注入延迟，制造超时场景）
        ev = threading.Event()

        def _wrap() -> None:
            if self._delay:
                import time

                time.sleep(self._delay)
            func()

        threading.Thread(target=_wrap, daemon=True).start()
        self.scheduled.append(ev)


class TestInstallOnMain:
    def test_off_main_scheduled_to_main_thread(self):
        """后台线程调用 → 投服务器主线程执行 install_from_zip。"""
        mgr = _MgrStub()
        plugin = _PluginMainlineStub(on_main=False)
        handler = MemberRpcHandler(plugin)
        out = handler._install_on_main(mgr, "/tmp/x.zip")
        assert out == (True, "安装成功", "demo")
        assert len(mgr.calls) == 1
        # 实际执行线程 != 调用线程（经 run_on_main 调度）
        assert mgr.calls[0][1] != threading.get_ident()
        assert len(plugin.scheduled) == 1

    def test_on_main_direct_sync(self):
        """主线程上直接同步执行（防调度+阻塞自死锁）。"""
        mgr = _MgrStub()
        plugin = _PluginMainlineStub(on_main=True)
        handler = MemberRpcHandler(plugin)
        out = handler._install_on_main(mgr, "/tmp/x.zip")
        assert out == (True, "安装成功", "demo")
        # 同线程直接执行，不调度
        assert not plugin.scheduled

    def test_install_exception_passthrough(self):
        """安装抛异常 → 原样返回（调用方回 install_error 细分回执）。"""
        mgr = _MgrStub()
        mgr.raise_exc = RuntimeError("loader 崩溃")
        plugin = _PluginMainlineStub(on_main=True)
        handler = MemberRpcHandler(plugin)
        out = handler._install_on_main(mgr, "/tmp/x.zip")
        assert isinstance(out, RuntimeError)
        assert "loader 崩溃" in str(out)

    def test_timeout_returns_none(self):
        """主线程排队超时 → None（回执 install_timeout）。"""
        mgr = _MgrStub()
        plugin = _PluginMainlineStub(on_main=False, delay=3.0)
        handler = MemberRpcHandler(plugin)
        out = handler._install_on_main(mgr, "/tmp/x.zip", timeout=0.2)
        assert out is None

    def test_rpc_install_zip_data_uses_main_thread(self):
        """subplugin.install（zip 直传）整链路：回执 ok 且安装发生在
        调度线程（data_b64 + 合法 zip）。"""
        import base64
        import tempfile

        buf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        with zipfile.ZipFile(buf.name, "w") as zf:
            zf.writestr("demo/lumen.json", json.dumps({"name": "demo", "version": "1.0"}))
            zf.writestr("demo/main.py", "def on_load(ctx):\n    pass\n")
        data = base64.b64encode(Path(buf.name).read_bytes()).decode()
        Path(buf.name).unlink(missing_ok=True)

        mgr = _MgrStub()
        plugin = _PluginMainlineStub(on_main=False)
        plugin.subplugin_manager = mgr
        handler = MemberRpcHandler(plugin)
        replies: list[dict] = []
        handler.handle("subplugin.install", {"data_b64": data, "sha256": ""}, replies.append)
        for _ in range(50):
            if replies:
                break
            threading.Event().wait(0.1)
        assert replies and replies[0].get("ok") is True
        assert replies[0].get("name") == "demo"
        assert mgr.calls and mgr.calls[0][1] != threading.get_ident()

    def test_rpc_download_failed_reason(self, monkeypatch):
        """下载异常 → reason=download_failed（含异常类型/消息细节），
        不再是笼统 error。"""
        from endstone_lumenbridge.webui import server as webui_server

        def _boom(url, max_bytes, timeout=30.0, headers=None, on_progress=None):
            raise RuntimeError("下载失败: URLError timeout")

        monkeypatch.setattr(webui_server, "_fetch_url_bytes", _boom)
        plugin = _PluginMainlineStub(on_main=True)
        plugin.subplugin_manager = _MgrStub()
        handler = MemberRpcHandler(plugin)
        replies: list[dict] = []
        handler.handle(
            "subplugin.install", {"url": "https://example.com/a.zip", "sha256": ""},
            replies.append,
        )
        for _ in range(50):
            if replies:
                break
            threading.Event().wait(0.1)
        assert replies and replies[0].get("reason") == "download_failed"
        assert "URLError" in replies[0].get("error", "")

    def _make_zip_b64(self) -> bytes:
        import base64
        import tempfile

        buf = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        with zipfile.ZipFile(buf.name, "w") as zf:
            zf.writestr("demo/lumen.json", json.dumps({"name": "demo", "version": "1.0"}))
            zf.writestr("demo/main.py", "def on_load(ctx):\n    pass\n")
        raw = Path(buf.name).read_bytes()
        Path(buf.name).unlink(missing_ok=True)
        return raw

    def test_rpc_install_with_sha256_ok(self, monkeypatch):
        """带合法 sha256 的远程安装成功（回归：hashlib 无 compare_digest，
        曾致带校验的同步安装必现 AttributeError → reason=error）。"""
        import hashlib

        from endstone_lumenbridge.webui import server as webui_server

        raw = self._make_zip_b64()

        def _fake(url, max_bytes, timeout=30.0, headers=None, on_progress=None):
            return raw

        monkeypatch.setattr(webui_server, "_fetch_url_bytes", _fake)
        mgr = _MgrStub()
        plugin = _PluginMainlineStub(on_main=True)
        plugin.subplugin_manager = mgr
        handler = MemberRpcHandler(plugin)
        replies: list[dict] = []
        handler.handle(
            "subplugin.install",
            {"url": "https://example.com/a.zip", "sha256": hashlib.sha256(raw).hexdigest()},
            replies.append,
        )
        for _ in range(50):
            if replies:
                break
            threading.Event().wait(0.1)
        assert replies and replies[0].get("ok") is True, replies
        assert replies[0].get("name") == "demo"

    def test_rpc_install_sha256_mismatch(self, monkeypatch):
        """sha256 不匹配 → sha256_mismatch（校验语义本身仍生效）。"""
        import hashlib

        from endstone_lumenbridge.webui import server as webui_server

        raw = self._make_zip_b64()
        monkeypatch.setattr(
            webui_server, "_fetch_url_bytes",
            lambda url, max_bytes, timeout=30.0, headers=None, on_progress=None: raw,
        )
        plugin = _PluginMainlineStub(on_main=True)
        plugin.subplugin_manager = _MgrStub()
        handler = MemberRpcHandler(plugin)
        bad = "0" * 64
        assert bad != hashlib.sha256(raw).hexdigest()
        replies: list[dict] = []
        handler.handle(
            "subplugin.install", {"url": "https://example.com/a.zip", "sha256": bad},
            replies.append,
        )
        for _ in range(50):
            if replies:
                break
            threading.Event().wait(0.1)
        assert replies and replies[0].get("reason") == "sha256_mismatch"


# ---------------------------------------------------------------- #2 幽灵卡片


def _write_connections(tmp_path: Path, adapters: list[dict]) -> ConnectionManager:
    # __init__ 自动 load；构造前先落盘存储文件（{"version": 1, "adapters": [...]} 结构）
    conn_dir = tmp_path / "connections"
    conn_dir.mkdir()
    (conn_dir / "websocket.json").write_text(
        json.dumps({"version": 1, "adapters": adapters}), encoding="utf-8"
    )
    return ConnectionManager(tmp_path, _Logger())


class TestGhostAdapterCard:
    def _ghost(self) -> dict:
        return {
            "id": "ws_default",
            "type": "websocket",
            "name": "OneBot",
            "enabled": True,
            "ws_type": 0,
            "target": "ws://127.0.0.1:3001",
            "listen_host": "0.0.0.0",
            "listen_port": 3002,
            "access_token": "",
            "bot_qq": 0,
            "admin_qq": [],
            "main_group": "",
            "sync": {},
        }

    def test_ghost_card_disabled_on_load(self, tmp_path):
        """占位 target + 无用户痕迹 → enabled=False（幽灵重连被阻断）。"""
        cm = _write_connections(tmp_path, [self._ghost()])
        card = cm.adapters[0]
        assert card["target"] == "ws://127.0.0.1:3001"  # 数据保留不丢
        assert card["enabled"] is False  # 但不再建连
        assert not ConnectionManager.is_configured(card) or not card["enabled"]

    def test_real_card_with_user_marks_untouched(self, tmp_path):
        """有用户痕迹（bot_qq/主群）的 3001 卡片是真配置 → 不停用。"""
        card = self._ghost()
        card["bot_qq"] = 123456
        card["main_group"] = "7654321"
        cm = _write_connections(tmp_path, [card])
        assert cm.adapters[0]["enabled"] is True

    def test_disabled_ghost_not_rewritten(self, tmp_path):
        """enabled=False 的占位卡不重复改写（幂等）。"""
        card = self._ghost()
        card["enabled"] = False
        cm = _write_connections(tmp_path, [card])
        assert cm.adapters[0]["enabled"] is False

    def test_adapter_default_target_empty(self):
        """OneBotAdapter 构造默认 target 为空串（防示例地址再回归）。"""
        from endstone_lumenbridge.onebot.adapter import OneBotAdapter

        adapter = OneBotAdapter.__new__(OneBotAdapter)
        import inspect

        sig = inspect.signature(OneBotAdapter.__init__)
        assert sig.parameters["target"].default == ""


# ---------------------------------------------------------------- #3 前缀


class TestContextCallActionPrefix:
    def _ctx(self, prefix: str):
        from endstone_lumenbridge.subplugin.context import LumenContext

        captured: dict = {}

        class QClientStub:
            def call_action(self, action, params, callback=None, timeout=10.0):
                captured["action"] = action
                captured["params"] = params

        qc = QClientStub()
        if prefix:
            qc.server_prefix = lambda: prefix  # 实例属性（绑定语义与真实 hub 一致）

        plugin = SimpleNamespace(adapter=qc, data_folder=".")
        ctx = LumenContext.__new__(LumenContext)
        ctx._plugin = plugin
        ctx.QClient = qc
        return ctx, captured

    def test_send_group_msg_gets_prefix_newline(self):
        """主服：call_action("send_group_msg") 注入前缀且独占一行。"""
        from endstone_lumenbridge.i18n import t as _t

        prefix = _t("chat.prefix_server_name", server="生存123")
        ctx, captured = self._ctx(prefix)
        ctx.call_action("send_group_msg", {"group_id": 1, "message": "公告内容"})
        assert captured["params"]["message"] == prefix.rstrip() + "\n" + "公告内容"
        assert captured["params"]["group_id"] == 1  # 其余参数原样

    def test_segments_message_prefixed(self):
        """消息为段列表时同样注入（text 段拼接形态）。"""
        from endstone_lumenbridge.i18n import t as _t

        prefix = _t("chat.prefix_server_name", server="主服")
        ctx, captured = self._ctx(prefix)
        ctx.call_action("send_group_msg", {"group_id": 2, "message": ["第一条", "第二条"]})
        msg = captured["params"]["message"]
        # apply_server_prefix 列表形态：头部插入 text 段，保留原段
        assert isinstance(msg, list) and len(msg) == 3
        head = msg[0]
        assert head["type"] == "text"
        assert head["data"]["text"].startswith("[主服]")
        assert msg[1:] == ["第一条", "第二条"]

    def test_member_empty_prefix_no_injection(self):
        """成员角色（hub 未装配 prefix provider）→ 原文透传，由主服注入。"""
        ctx, captured = self._ctx("")
        ctx.call_action("send_group_msg", {"group_id": 3, "message": "原文"})
        assert captured["params"]["message"] == "原文"

    def test_non_send_action_untouched(self):
        """非发送类 action 不注入（query 类原样）。"""
        from endstone_lumenbridge.i18n import t as _t

        prefix = _t("chat.prefix_server_name", server="主服")
        ctx, captured = self._ctx(prefix)
        ctx.call_action("get_group_list", {"whatever": 1})
        assert captured["params"] == {"whatever": 1}


class TestRelayCallActionSend:
    def _relay(self):
        outbounds: list[dict] = []

        class MemberStub:
            is_connected = True

            def submit_outbound(self, *, adapter_id, group, message, mid, extra=None,
                               reliable=False):
                outbounds.append(
                    {"adapter_id": adapter_id, "group": group, "message": message,
                     "mid": mid, "extra": extra, "reliable": reliable}
                )
                return True

        return ClusterRelayAdapter(lambda: MemberStub(), "a1", "qq"), outbounds

    def test_send_group_msg_relayed(self):
        """成员：call_action("send_group_msg") 中继回传主服（此前被吞）。"""
        relay, outbounds = self._relay()
        got: list = []
        relay.call_action(
            "send_group_msg", {"group_id": 100, "message": "成员消息"},
            callback=got.append,
        )
        assert len(outbounds) == 1
        assert outbounds[0]["group"] == 100
        assert outbounds[0]["message"] == "成员消息"
        assert outbounds[0]["extra"]["target"] == "group"
        assert got and got[0] == {"message_id": 0, "status": "ok"}

    def test_send_private_msg_relayed(self):
        relay, outbounds = self._relay()
        relay.call_action(
            "send_private_msg", {"user_id": 7, "message": "私聊"},
            callback=lambda d: None,
        )
        assert outbounds[0]["extra"]["target"] == "private"

    def test_query_action_still_none(self):
        """查询类 action 仍然回调 None（无法中继的既有契约不变）。"""
        relay, _ = self._relay()
        got: list = []
        relay.call_action("get_group_list", {}, callback=got.append)
        assert got == [None]

    def test_send_action_bad_params_callback_none(self):
        """发送类 action 缺目标/消息 → 回调 None（不抛异常）。"""
        relay, outbounds = self._relay()
        got: list = []
        relay.call_action("send_group_msg", {"message": "无目标"}, callback=got.append)
        assert got == [None]
        assert not outbounds
