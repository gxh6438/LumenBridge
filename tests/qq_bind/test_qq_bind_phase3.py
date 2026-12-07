"""Phase 3：QQ 绑定打磨测试。

覆盖（plans/lumenbridge-1.1.0-roadmap.md §Phase 3 验收）：
- 头像验证真实图像边界（Pillow 生成：同人异尺寸 / 重编码 / 异人 / 扰动）
- manual 模式（挂起申请 / 管理员确认 / 窗口过期 / QQ 号定位 / 非管理员拒绝）
- 留痕字段（verified_at / verify_distance / confirmed_by / confirmed_at）
- 集群验证收口（verify_request/result 真 WS 往返 / 超时 / 在途上限 / 未连接兜底）
"""

from __future__ import annotations

import io
import logging
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from endstone_lumenbridge.cluster import ClusterGateway, ClusterMember, generate_token, hash_token
from endstone_lumenbridge.cluster import protocol as P
from endstone_lumenbridge.modules.qq_bind_verify import QQBindVerifier, VerifyInput, VerifyResult
from endstone_lumenbridge.plugin import LumenBridgePlugin
from endstone_lumenbridge.ecosystem.vendor import import_websockets

websockets = import_websockets()

_LOG = logging.getLogger("phase3-test")


# ---------------------------------------------------------------------------
# Pillow 真实图像边界
# ---------------------------------------------------------------------------


def _make_avatar(variant: int = 0, size: int = 128, *, noise: int = 0) -> bytes:
    """生成可复现的 PNG 头像：variant 决定图案、noise 叠加像素扰动。"""
    from PIL import Image, ImageDraw

    rng = __import__("random").Random(1000 + variant)
    img = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(img)
    base = (variant * 47 % 256, variant * 89 % 256, variant * 131 % 256)
    for i in range(6):
        r = size // 6
        x = rng.randint(0, size - r)
        y = rng.randint(0, size - r)
        color = ((base[0] + i * 29) % 256, (base[1] + i * 53) % 256, (base[2] + i * 97) % 256)
        draw.ellipse([x, y, x + r, y + r], fill=color)
    if noise:
        px = img.load()
        nrng = __import__("random").Random(7 + noise)
        for _ in range(noise * 200):
            x, y = nrng.randint(0, size - 1), nrng.randint(0, size - 1)
            r, g, b = px[x, y]
            px[x, y] = ((r + nrng.randint(-120, 120)) % 256, (g + 60) % 256, b)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _http_with(urls: dict[str, bytes]):
    def fake_http_get(url: str, timeout: float = 10.0) -> bytes:
        if url in urls:
            return urls[url]
        raise OSError(f"unexpected url: {url}")

    return fake_http_get


_QQ_URL = "https://q1.qlogo.cn/g?b=qq&nk=123456789&s=640"


class TestAvatarBoundary:
    """真实图像边界：同人异尺寸 / 重编码 / 异人 / 扰动（Pillow 真跑 pHash）。"""

    _seq = 0

    def _run_verify(self, left: bytes, right: bytes, threshold: int = 6) -> VerifyResult:
        TestAvatarBoundary._seq += 1
        verifier = QQBindVerifier(_LOG)
        http = _http_with({"http://a/me": left, _QQ_URL: right})
        data = VerifyInput(
            app_id="1", openid=f"oid-b{TestAvatarBoundary._seq}", global_openid="",
            avatar_url="http://a/me", qq="123456789", threshold=threshold,
        )
        return verifier.verify_sync(data, http_get=http, rate_limit=0)

    def test_same_person_different_size_within_threshold(self):
        """同人头像（128 vs 512 渲染）距离 ≤ 阈值 → 绑定通过。"""
        left = _make_avatar(variant=3, size=128)
        right = _make_avatar(variant=3, size=512)
        result = self._run_verify(left, right)
        assert result.ok, f"同人异尺寸应通过（distance={result.distance}）"
        assert result.distance <= 6

    def test_reencoded_same_image_within_threshold(self):
        """同人头像 JPEG 重编码（质量 70）仍在阈值内。"""
        from PIL import Image

        left = _make_avatar(variant=5, size=128)
        img = Image.open(io.BytesIO(left))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70)
        result = self._run_verify(left, buf.getvalue())
        assert result.ok, f"重编码同人应通过（distance={result.distance}）"

    def test_different_persons_exceed_threshold(self):
        """异人头像距离 > 阈值 → mismatch 拒绝。"""
        from endstone_lumenbridge.modules.qq_bind_verify import _hamming, _load_image, _phash_64

        left = _make_avatar(variant=1, size=128)
        right = _make_avatar(variant=9, size=128)
        distance = _hamming(_phash_64(_load_image(left)), _phash_64(_load_image(right)))
        assert distance > 6, f"构造的异人头像应显著不同（distance={distance}）"
        result = self._run_verify(left, right)
        assert not result.ok
        assert result.reason == "mismatch"
        assert result.distance == distance

    def test_mild_noise_passes_heavy_noise_fails(self):
        """同人头像：轻度像素扰动仍过、结构性遮挡（半幅黑块）拒绝。"""
        clean = _make_avatar(variant=7, size=128)
        mild = _make_avatar(variant=7, size=128, noise=1)
        # 重度变化 = 结构性遮挡：pHash 对散点噪声鲁棒，但对大面积结构敏感
        from PIL import Image, ImageDraw

        img = Image.open(io.BytesIO(clean))
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, 128, 70], fill=(0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        heavy = buf.getvalue()
        assert self._run_verify(clean, mild).ok, "轻度扰动应通过"
        assert not self._run_verify(clean, heavy).ok, "结构性遮挡应拒绝"


# ---------------------------------------------------------------------------
# manual 模式（whitelist 模块级桩测，走完整 _on_group_message 路径）
# ---------------------------------------------------------------------------


class _QuietLogger:
    def info(self, *a, **k):
        pass

    warning = error = debug = critical = info


def _wl(tmp_path, **conf) -> Any:
    from endstone_lumenbridge.modules.whitelist import WhitelistModule

    wl = object.__new__(WhitelistModule)
    wl.plugin = SimpleNamespace(
        data_folder=str(tmp_path),
        server_name="",
        hub=SimpleNamespace(),
        connections=SimpleNamespace(admin_key_set=lambda: frozenset({"ADMIN1"})),
        group_allowed=lambda pack: True,
        run_on_main=lambda fn: fn(),
        config_manager=SimpleNamespace(
            whitelist={
                "bind_keyword": "绑定",
                "unbind_keyword": "解绑",
                "enable": True,
                "auto_add": False,
                "official_qq_bind_enable": True,
                "qq_bind_verify_enable": True,
                "qq_bind_rate_limit": 3,
                "official_qq_bind_mode": "manual",
                "official_qq_bind_manual_window": 300,
                "official_qq_bind_confirm_keyword": "确认绑定",
                **conf,
            }
        ),
    )
    wl.logger = _QuietLogger()
    wl._data_lock = threading.RLock()
    wl._pending_qq = {}
    wl._pending_xbox = {}
    wl._manual_pending = {}
    wl.path = tmp_path / "whitelist.json"
    wl.path_official = tmp_path / "whitelist_official.json"
    wl.bindings = []
    wl.bindings_official = []
    wl.adapter = SimpleNamespace(app_id="102000001")
    wl._run_allowlist_command = lambda *a, **k: True  # type: ignore[method-assign]
    return wl


class _Reply:
    def __init__(self) -> None:
        self.items: list[str] = []

    def __call__(self, text: Any, quote: bool = False) -> None:
        self.items.append(str(text))


def _pack(user_id: str, at: str | None = None, raw: str = "") -> dict:
    msg: list[dict] = [{"type": "text", "data": {"text": raw}}]
    if at:
        msg.append({"type": "at", "data": {"qq": at}})
    return {
        "domain": "official",
        "group_id": "GRP1",
        "user_id": user_id,
        "self_id": "102000001",
        "raw_message": raw,
        "sender": {"user_id": user_id, "nickname": "Nick", "card": "", "avatar": "http://a/me"},
        "message": msg,
    }


def _run(wl: Any, pack: dict, replies: list | None = None) -> list[str]:
    replies = [] if replies is None else replies
    wl._on_group_message(pack, lambda msg, quote=False: replies.append(str(msg)))
    return replies


def _get(wl: Any, qid: str) -> dict | None:
    for b in wl.bindings_official:
        if b.get("qid") == qid:
            return b
    return None


class TestManualMode:
    def test_manual_pending_then_admin_confirm_binds(self, tmp_path):
        """申请挂起回执提示 → 管理员 @确认 → 落库含 manual 留痕。"""
        wl = _wl(tmp_path)
        r1 = _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        assert len(r1) == 1
        assert "123456789" in r1[0] and "Steve" in r1[0] and "确认绑定" in r1[0]
        assert wl._manual_pending.get("USERA") is not None

        r2 = _run(wl, _pack("ADMIN1", at="USERA", raw="确认绑定"))
        assert len(r2) == 1
        assert "123456789" in r2[0]

        entry = _get(wl, "USERA")
        assert entry is not None and entry["xbox"] == "Steve"
        assert entry["qq"] == "123456789" and entry["verified"] == "manual"
        assert entry["confirmed_by"] == "ADMIN1"
        assert entry["confirmed_at"] > 0
        assert wl._manual_pending == {}

    def test_manual_confirm_non_admin_rejected(self, tmp_path):
        wl = _wl(tmp_path)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        r = _run(wl, _pack("USERB", at="USERA", raw="确认绑定"))
        assert "管理员" in r[0]
        assert wl.bindings_official == []

    def test_manual_pending_expires_after_window(self, tmp_path):
        wl = _wl(tmp_path, official_qq_bind_manual_window=60)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        wl._manual_pending["USERA"]["created"] -= 120.0  # 拨回过期区间
        r = _run(wl, _pack("ADMIN1", at="USERA", raw="确认绑定"))
        assert "没有匹配" in r[0]
        assert wl.bindings_official == []
        assert wl._manual_pending == {}  # 过期条目被顺带清理

    def test_manual_confirm_by_qq_number_arg(self, tmp_path):
        wl = _wl(tmp_path)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        r = _run(wl, _pack("ADMIN1", raw="确认绑定 123456789"))
        assert len(r) == 1
        entry = _get(wl, "USERA")
        assert entry is not None and entry["qq"] == "123456789"

    def test_manual_pending_replaced_by_new_request(self, tmp_path):
        wl = _wl(tmp_path)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        _run(wl, _pack("USERA", raw="绑定 987654321 Alex"))
        entry = wl._manual_pending["USERA"]
        assert entry["xbox"] == "Alex" and entry["qq"] == "987654321"
        _run(wl, _pack("ADMIN1", at="USERA", raw="确认绑定"))
        bound = _get(wl, "USERA")
        assert bound["xbox"] == "Alex" and bound["qq"] == "987654321"

    def test_manual_confirm_remote_admin_flag(self, tmp_path):
        """集群成员侧管理员表为空：靠主服扇出的 _lumen_admin 标记确认。"""
        wl = _wl(tmp_path)
        wl.plugin.connections = SimpleNamespace(admin_key_set=lambda: frozenset())
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        pack = _pack("ADMIN1", at="USERA", raw="确认绑定")
        pack["_lumen_admin"] = True
        r = _run(wl, pack)
        assert _get(wl, "USERA") is not None
        assert len(r) == 1

    def test_manual_confirm_taken_qq_rejected_on_confirm(self, tmp_path):
        """窗口期内 QQ 被他人占用：确认时重新校验拒绝。"""
        wl = _wl(tmp_path)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        _run(wl, _pack("USERB", raw="绑定 123456789 Alex"))
        _run(wl, _pack("ADMIN1", at="USERB", raw="确认绑定"))  # 先确认 USERB 占用
        r = _run(wl, _pack("ADMIN1", at="USERA", raw="确认绑定"))
        assert "已被" in r[0]
        assert _get(wl, "USERA") is None
        assert _get(wl, "USERB") is not None


class TestBindAuditFields:
    def test_avatar_bind_records_verified_at_and_distance(self, tmp_path):
        """avatar 模式留痕：verified_at / verify_distance（经 _start_bind 直入）。"""
        from endstone_lumenbridge.modules.whitelist import WhitelistModule

        wl = _wl(tmp_path, official_qq_bind_mode="avatar")
        r = _Reply()
        WhitelistModule._start_bind(
            wl, _pack("USERA", raw="绑定"), r, "USERA", "Steve", "official",
            "123456789", "avatar", verify_distance=3,
        )
        entry = _get(wl, "USERA")
        assert entry is not None
        assert entry["verified_at"] > 0
        assert entry["verify_distance"] == 3
        assert "confirmed_by" not in entry

    def test_manual_fields_persisted_and_reloaded(self, tmp_path):
        """留痕字段落盘与回读（_load 透传扩展字段）。"""
        import json as _json

        wl = _wl(tmp_path)
        _run(wl, _pack("USERA", raw="绑定 123456789 Steve"))
        _run(wl, _pack("ADMIN1", at="USERA", raw="确认绑定"))
        raw = _json.loads(wl.path_official.read_text(encoding="utf-8"))
        assert raw[0]["confirmed_by"] == "ADMIN1"
        assert raw[0]["confirmed_at"] > 0
        wl2 = _wl(tmp_path)  # 同一 conf/path 复用加载逻辑
        loaded = wl2._load(wl2.path_official)
        entry = next(b for b in loaded if b.get("qid") == "USERA")
        assert entry["confirmed_by"] == "ADMIN1"
        assert entry["confirmed_at"] > 0
        assert entry["verified"] == "manual"


# ---------------------------------------------------------------------------
# 集群验证收口（verify_request / verify_result，真 WS）
# ---------------------------------------------------------------------------


class _FakeVerifier:
    """同步假验证器：按 openid 决定结果，可注入延迟。"""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls: list[VerifyInput] = []

    def verify_sync(self, data: VerifyInput, rate_limit: int = 0) -> VerifyResult:
        self.calls.append(data)
        if self.delay:
            time.sleep(self.delay)
        if data.openid.endswith("-ok"):
            return VerifyResult(ok=True, reason="", distance=2)
        return VerifyResult(ok=False, reason="mismatch", distance=12)


def _mk_gateway() -> tuple[ClusterGateway, str]:
    token = generate_token()
    gw = ClusterGateway(
        _LOG,
        host="127.0.0.1", port=0,
        token_sha256=hash_token(token), server_name="主服",
        heartbeat_interval=0.5, member_timeout=30.0, version="1.1.0-test",
    )
    assert gw.start()
    return gw, token


def _wait(cond: Any, timeout: float = 8.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


class TestClusterVerify:
    def _plugin_ns(self, **attrs: Any) -> SimpleNamespace:
        ns = SimpleNamespace(
            cluster_member=None, cluster_gateway=None,
            _tee_logger=_LOG, logger=_LOG,
            _VERIFY_RECEIPT_TIMEOUT=8.0,
            _cluster_verify_pending={}, _cluster_verify_pending_lock=threading.Lock(),
            _cluster_verify_busy=set(), _cluster_verify_busy_lock=threading.Lock(),
            _qq_verifier_gateway=None,
        )
        for k, v in attrs.items():
            setattr(ns, k, v)
        return ns

    def test_verify_roundtrip_via_gateway(self):
        """member → verify_request → gateway 假验证器 → verify_result → 回调。"""
        gw, token = _mk_gateway()
        results: list[dict[str, Any]] = []
        rlock = threading.Lock()

        def on_result(r: dict[str, Any]) -> None:
            with rlock:
                results.append(dict(r))

        gw_plugin = self._plugin_ns(cluster_gateway=gw, _qq_verifier_gateway=_FakeVerifier())
        gw.handlers[P.MSG_VERIFY_REQUEST] = lambda name, d, mid: LumenBridgePlugin._on_cluster_verify_request(gw_plugin, name, d, mid)

        ns = self._plugin_ns()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}", token=token,
            server_name="生存服", heartbeat_interval=0.5, version="1.1.0-test",
            backoff_base=0.2, backoff_max=0.5,
            on_verify_result=lambda d, mid=None: LumenBridgePlugin._on_cluster_verify_result(ns, d, mid),
        )
        ns.cluster_member = member
        try:
            member.start()
            assert _wait(lambda: member.is_connected), "成员连接超时"
            payload = {
                "app_id": "1", "openid": "oid-ok", "global_openid": "",
                "avatar_url": "http://a/me", "qq": "123456789",
                "threshold": 6, "rate_limit": 3,
            }
            ok = LumenBridgePlugin.submit_cluster_verify(ns, payload, on_result)
            assert ok, "提交应成功"
            assert _wait(lambda: len(results) == 1), f"回执未到达: {results}"
            assert results[0]["ok"] is True
            assert results[0]["distance"] == 2
            assert gw_plugin._qq_verifier_gateway.calls[0].openid == "oid-ok"
        finally:
            member.stop()
            gw.stop()

    def test_verify_timeout_fires_without_gateway_handler(self):
        """主服不回执 → 8s（测试显式 0.5s）超时回调 verify_timeout。"""
        gw, token = _mk_gateway()
        results: list[dict[str, Any]] = []

        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}", token=token,
            server_name="生存服", heartbeat_interval=0.5, version="1.1.0-test",
            backoff_base=0.2, backoff_max=0.5,
        )
        ns = self._plugin_ns(cluster_member=member)
        try:
            member.start()
            assert _wait(lambda: member.is_connected)
            payload = {"app_id": "1", "openid": "oid-x", "qq": "1", "threshold": 6, "rate_limit": 0}
            LumenBridgePlugin.submit_cluster_verify(ns, payload, results.append, timeout=0.5)
            assert _wait(lambda: len(results) == 1, timeout=3), "超时回调未触发"
            assert results[0] == {"ok": False, "reason": "verify_timeout"}
            assert ns._cluster_verify_pending == {}
        finally:
            member.stop()
            gw.stop()

    def test_verify_inflight_limit_replies_rate_limited(self):
        """同一成员同时只跑 1 个在途验证：第二个立即回 rate_limited。"""
        gw, token = _mk_gateway()
        results: list[dict[str, Any]] = []
        rlock = threading.Lock()

        def on_result(r: dict[str, Any]) -> None:
            with rlock:
                results.append(dict(r))

        gw_plugin = self._plugin_ns(
            cluster_gateway=gw, _qq_verifier_gateway=_FakeVerifier(delay=1.2),
        )
        gw.handlers[P.MSG_VERIFY_REQUEST] = lambda name, d, mid: LumenBridgePlugin._on_cluster_verify_request(gw_plugin, name, d, mid)

        ns = self._plugin_ns()
        member = ClusterMember(
            _LOG,
            gateway_url=f"ws://127.0.0.1:{gw.actual_port}", token=token,
            server_name="生存服", heartbeat_interval=0.5, version="1.1.0-test",
            backoff_base=0.2, backoff_max=0.5,
            on_verify_result=lambda d, mid=None: LumenBridgePlugin._on_cluster_verify_result(ns, d, mid),
        )
        ns.cluster_member = member
        try:
            member.start()
            assert _wait(lambda: member.is_connected)
            payload = {"app_id": "1", "openid": "oid-ok", "qq": "1", "threshold": 6, "rate_limit": 0}
            LumenBridgePlugin.submit_cluster_verify(ns, payload, on_result)
            LumenBridgePlugin.submit_cluster_verify(ns, payload, on_result)
            assert _wait(lambda: len(results) == 2, timeout=6), f"两笔回执未齐: {results}"
            reasons = sorted(r["reason"] for r in results)
            assert "rate_limited" in reasons, f"第二笔应 rate_limited: {results}"
            assert any(r["ok"] for r in results if r["reason"] != "rate_limited")
        finally:
            member.stop()
            gw.stop()

    def test_submit_fails_when_member_not_connected(self):
        ns = self._plugin_ns(cluster_member=None)
        assert LumenBridgePlugin.submit_cluster_verify(ns, {}, lambda r: None) is False
        member = SimpleNamespace(is_connected=False, send=lambda *a, **k: False)
        ns.cluster_member = member
        assert LumenBridgePlugin.submit_cluster_verify(ns, {}, lambda r: None) is False

    def test_send_failure_returns_false_and_cleans_pending(self):
        member = SimpleNamespace(is_connected=True, send=lambda *a, **k: False)
        ns = self._plugin_ns(cluster_member=member)
        assert LumenBridgePlugin.submit_cluster_verify(ns, {}, lambda r: None) is False
        assert ns._cluster_verify_pending == {}
