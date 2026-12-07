"""成员代理面板请求头 / 集群状态轮询健壮性回归测试。

修的三个真实现缺陷（用户实测复现）：

1. ``X-Lumen-Panel: member:<服名>`` 裸塞成员名：HTTP 头只允许 ISO-8859-1，
   中文服名会让浏览器 fetch 直接抛
   ``Failed to read the 'headers' property from 'RequestInit':
   String contains non ISO-8859-1 code point``
   → 成员面板「配置加载失败」、日志首次进入空白。
   修法：前端 ``encodeURIComponent`` + 后端 ``panel_scope_member`` 侧 ``unquote``。

2. ``pollClusterState`` 任何失败都 ``CLUSTER_STATE = null``：一次网络抖动 /
   5xx / 非 JSON 错误页（``api()`` 会把非 JSON 响应当成 ``{}`` 返回，role 变
   standalone）就让「服务器管理」卡片与选服页整块消失，下一次轮询成功又出现
   → 卡片时隐时现。修法：载荷校验 + 瞬时失败保留上一份快照只标脏。

3. ``renderClusterChrome`` 在成员暂时查不到时静默 ``setClusterScope("all")``：
   后续写操作会悄悄落到主服（NodeScope 要防的正是这个）。修法：仅在快照新鲜
   时判定掉线，并给出提示。
"""

from __future__ import annotations

import json
from pathlib import Path

from endstone_lumenbridge.webui.routes.base import RouteMixin

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "endstone_lumenbridge" / "webui" / "static"


class _GuardHandler(RouteMixin):
    def __init__(self, header: str | None) -> None:
        self.headers = {"X-Lumen-Panel": header} if header is not None else {}
        self.sent: list[tuple[dict, int | None]] = []

    def _send_json(self, payload: dict, status: int | None = None) -> None:
        self.sent.append((payload, status))


class TestPanelScopeHeaderEncoding:
    def test_percent_encoded_chinese_name_decoded(self) -> None:
        # 前端 encodeURIComponent("生存服")
        h = _GuardHandler("member:%E7%94%9F%E5%AD%98%E6%9C%8D")
        assert h.panel_scope_member() == "生存服"
        assert h.forbid_member_panel_scope() is True
        payload, status = h.sent[0]
        assert payload["code"] == 403 and status == 403
        assert "生存服" in payload["msg"]

    def test_ascii_name_still_works(self) -> None:
        h = _GuardHandler("member:srv-a")
        assert h.panel_scope_member() == "srv-a"

    def test_local_and_missing_unchanged(self) -> None:
        assert _GuardHandler("local").panel_scope_member() == ""
        assert _GuardHandler(None).panel_scope_member() == ""

    def test_encoded_name_with_colon_and_space(self) -> None:
        h = _GuardHandler("member:%E6%9C%8D%20A%3AB")
        assert h.panel_scope_member() == "服 A:B"


class TestFrontendHeaderContract:
    def test_app_js_encodes_member_name(self) -> None:
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        assert '"X-Lumen-Panel"' in app
        assert 'member:" + encodeURIComponent(clusterPanelMember())' in app
        # 裸拼成员名的旧写法必须已经消失
        assert 'member:" + clusterPanelMember()' not in app

    def test_api_error_carries_status(self) -> None:
        app = (STATIC / "app.js").read_text(encoding="utf-8")
        start = app.index("async function api(")
        window = app[start:start + 1500]
        # 轮询要靠 status 区分「真无集群（404/403）」与「瞬时失败」
        assert "err.status = res.status" in window


class TestClusterStatePollingRobustness:
    def test_poll_validates_payload_and_keeps_snapshot(self) -> None:
        core = (STATIC / "cluster.js").read_text(encoding="utf-8")
        assert "let CLUSTER_STATE_STALE" in core
        start = core.index("async function pollClusterState()")
        window = core[start:start + 2200]
        # 载荷校验：非 JSON 错误页 / 空对象不得被采信为 standalone
        assert 'typeof data.role !== "string"' in window
        # 真·无集群才清空；瞬时失败保留快照只标脏
        assert "status === 404 || status === 403" in window
        assert "CLUSTER_STATE_STALE = true" in window
        assert "CLUSTER_STATE_STALE = false" in window

    def test_offline_fallback_requires_fresh_snapshot(self) -> None:
        core = (STATIC / "cluster.js").read_text(encoding="utf-8")
        start = core.index("function renderClusterChrome()")
        window = core[start:start + 1200]
        assert "!CLUSTER_STATE_STALE" in window
        assert "clusterui.member_offline_fallback" in window

    def test_stop_polling_resets_stale_flag(self) -> None:
        core = (STATIC / "cluster.js").read_text(encoding="utf-8")
        start = core.index("function stopClusterPolling()")
        window = core[start:start + 600]
        assert "CLUSTER_STATE_STALE = false" in window


class TestI18nKeys:
    def test_member_offline_fallback_three_langs(self) -> None:
        locales = ROOT / "src" / "endstone_lumenbridge" / "locales"
        for lang in ("zh_CN", "zh_TW", "en"):
            data = json.loads((locales / f"{lang}.json").read_text(encoding="utf-8"))
            assert "member_offline_fallback" in data["clusterui"], lang
            assert "{server}" in data["clusterui"]["member_offline_fallback"], lang
