"""QQ 官方机器人适配器专项测试

覆盖 qqofficial 落地后的关键路径（不依赖真实网络 / endstone）：
1. 入站翻译：群消息（全量 GROUP_MESSAGE_CREATE / @ 消息）与 C2C → OneBot v11 包
   （domain="official"、self_id=app_id、openid 字符串标识、附件转媒体段）
2. 被动回复凭据：窗口内递增 msg_seq，过期返回 None
3. 出站富媒体提取：url 段 / 本地文件段 / 纯文本；_upload_media 请求体
4. notice 翻译：机器人入群 / 被移出 / 好友增删
5. connections：qqofficial 校验矩阵（openid 宽松 / 数字严格 / 掩码回填）
6. hub 双域路由：数字群号→非官方适配器，openid→官方适配器，专属群命中优先
7. 白名单双域存储：qq / official 分文件、跨域 xbox 唯一、解绑走对应域
8. get_group_list / get_group_info 本地兜底
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        PASSED.append(name)
        print(f"  [PASS] {name}")
    else:
        FAILED.append(name)
        print(f"  [FAIL] {name} {detail}")
        # pytest 收集 test_ 函数直接调用本 check：失败必须抛错才是真实 FAIL，
        # 不再"只打印不抛错"（结构性假绿修复）
        raise AssertionError(f"{name} {detail}".strip())


class FakeLogger:
    def __init__(self) -> None:
        self.logs: list[tuple[str, str]] = []

    def _log(self, level: str, msg: str) -> None:
        self.logs.append((level, str(msg)))

    def debug(self, msg: str, *a: Any) -> None:
        self._log("debug", msg)

    def info(self, msg: str, *a: Any) -> None:
        self._log("info", msg)

    def warning(self, msg: str, *a: Any) -> None:
        self._log("warning", msg)

    def error(self, msg: str, *a: Any) -> None:
        self._log("error", msg)

    def exception(self, msg: str, *a: Any) -> None:
        self._log("error", msg)


class FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    def emit(self, event: str, payload: Any = None) -> None:
        self.events.append((event, payload))


def make_adapter(**overrides: Any) -> Any:
    from endstone_lumenbridge.onebot.qqofficial_adapter import QQOfficialAdapter

    kwargs: dict[str, Any] = dict(
        app_id="102000001",
        app_secret="test-secret",
        groups=["GRPOPENID1"],
        adapter_id="qo_test",
        adapter_name="官方测试",
    )
    kwargs.update(overrides)
    return QQOfficialAdapter(FakeLogger(), FakeBus(), **kwargs)


def run_async(coro: Any) -> Any:
    return asyncio.new_event_loop().run_until_complete(coro)


def test_inbound_group_message() -> None:
    ad = make_adapter()
    data = {
        "id": "MSG1",
        "group_openid": "GRPOPENID1",
        "content": "<@!102000001> 你好服务器",
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
    }
    run_async(ad.translator._emit_group_message(data))
    packs = [p for e, p in ad.bus.events if e == "onebot.pack"]
    check("群消息生成 onebot.pack", len(packs) == 1)
    pack = packs[0]
    check(
        "群消息字段翻译",
        pack["message_type"] == "group"
        and pack["group_id"] == "GRPOPENID1"
        and pack["user_id"] == "MEMBER1"
        and pack["sender"]["nickname"] == "Steve",
    )
    check("domain 标记 official", pack.get("domain") == "official")
    check("self_id 为 app_id", str(pack.get("self_id")) == "102000001")
    check("@ 前缀被剥离", pack["raw_message"] == "你好服务器")
    check("适配器 id 注入", pack.get("_lumen_adapter_id") == "qo_test")
    # OneBot v11 群消息标准字段完整性（post_type/message_type/sub_type/message_id/
    # group_id/user_id/anonymous/message/raw_message/font/sender/time/self_id）
    required = ["post_type", "message_type", "sub_type", "message_id", "group_id",
                "user_id", "anonymous", "message", "raw_message", "font", "sender",
                "time", "self_id"]
    check("群消息 OneBot v11 标准字段齐全", all(k in pack for k in required)
          and pack["post_type"] == "message" and pack["sub_type"] == "normal"
          and pack["anonymous"] is None and isinstance(pack["message"], list))
    check(
        "被动凭据已入池",
        "GRPOPENID1" in ad.credentials.passive and ad.credentials.passive["GRPOPENID1"][0][0] == "MSG1",
    )


def test_inbound_c2c_message() -> None:
    ad = make_adapter()
    data = {
        "id": "MSG2",
        "content": "私聊你好",
        "author": {"user_openid": "USEROPEN1", "username": "Alex"},
    }
    run_async(ad.translator._emit_c2c_message(data))
    packs = [p for e, p in ad.bus.events if e == "onebot.pack"]
    check("C2C 生成消息包", len(packs) == 1 and packs[0]["message_type"] == "private")
    check(
        "C2C openid 翻译",
        packs[0]["user_id"] == "USEROPEN1" and packs[0]["sub_type"] == "friend",
    )
    # OneBot v11 私聊消息标准字段（私聊无 anonymous：标准即无此字段）
    required = ["post_type", "message_type", "sub_type", "message_id", "user_id",
                "message", "raw_message", "font", "sender", "time", "self_id"]
    check("C2C OneBot v11 标准字段齐全", all(k in packs[0] for k in required))


def test_inbound_attachments() -> None:
    ad = make_adapter()
    data = {
        "id": "MSG3",
        "group_openid": "GRPOPENID1",
        "content": "看图",
        "author": {"member_openid": "MEMBER1"},
        "attachments": [
            {"content_type": "image/png", "filename": "shot.png", "url": "https://cdn.example.com/a.png"},
            {"content_type": "video/mp4", "filename": "clip.mp4"},
        ],
    }
    # 劫持 media 接口：视频缺 url 时应被调用换取
    calls: list[str] = []

    async def fake_api(method: str, path: str, body: dict | None = None) -> Any:
        calls.append(path)
        return {"file_info": "https://dl.example.com/video.mp4"}

    ad._api_request = fake_api  # type: ignore[method-assign]
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check("附件转 image 段", segs[1]["type"] == "image" and segs[1]["data"]["url"].startswith("https://cdn"))
    check("缺 url 附件经 media 接口补取", "/media" in calls[-1] and segs[2]["data"]["url"] == "https://dl.example.com/video.mp4")


def test_inbound_mention_position() -> None:
    """回归：@其他成员 的 at 段保持在原始位置（修复转发成"你好你好呀@xxx"）。"""
    ad = make_adapter()
    data = {
        "id": "MSG4",
        "group_openid": "GRPOPENID1",
        # 官方群消息固定以 <@!bot> 触发，成员 @ 在文本中间
        "content": "<@!102000001> 你好<@!MEMBER2>你好呀",
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check(
        "at 段保持原始位置",
        [s["type"] for s in segs] == ["text", "at", "text"]
        and segs[0]["data"]["text"] == "你好"
        and segs[1]["data"]["qq"] == "MEMBER2"
        and segs[2]["data"]["text"] == "你好呀",
        str(segs),
    )
    check(
        "bot 自身 @ 不产生 at 段",
        all(s["type"] != "at" or s["data"]["qq"] != "102000001" for s in segs),
    )
    check("raw_message 不含 @ 标记", pack["raw_message"] == "你好你好呀")

    # 表情标记转 [表情] 文本；@ 后间距保留
    data2 = {
        "id": "MSG5",
        "group_openid": "GRPOPENID1",
        "content": "<@!102000001>嗨 <@!MEMBER2> 早<faceType=1,id=4,ext=\"{}\">",
        "author": {"member_openid": "MEMBER1"},
    }
    run_async(ad.translator._emit_group_message(data2))
    segs2 = [p for e, p in ad.bus.events if e == "onebot.pack"][-1]["message"]
    check(
        "@ 间距保留 / 表情转文本",
        [s["type"] for s in segs2] == ["text", "at", "text"]
        and segs2[0]["data"]["text"] == "嗨 "
        and segs2[2]["data"]["text"] == " 早[表情]",
        str(segs2),
    )


def test_passive_seq() -> None:
    from endstone_lumenbridge.onebot.qqofficial.constants import PASSIVE_WINDOW_GROUP as _PASSIVE_WINDOW_GROUP

    ad = make_adapter()
    ad.credentials.cache_passive("GRP1", "MSG_X", _PASSIVE_WINDOW_GROUP)
    first = ad.credentials.take_passive("GRP1")
    second = ad.credentials.take_passive("GRP1")
    check("被动凭据 msg_seq 递增", first == ("MSG_X", 1) and second == ("MSG_X", 2))
    ad.credentials.cache_passive("GRP2", "MSG_Y", -1.0)
    check("过期凭据返回 None", ad.credentials.take_passive("GRP2") is None)


def test_passive_pool() -> None:
    """凭据池（Gensokyo 懒池）：优先未用过的最新条目、5 次上限、池容量上限。"""
    from endstone_lumenbridge.onebot.qqofficial.constants import (
        PASSIVE_MAX_SEQ_GROUP as _PASSIVE_MAX_SEQ,
        PASSIVE_POOL_MAX as _PASSIVE_POOL_MAX,
        PASSIVE_WINDOW_GROUP as _PASSIVE_WINDOW_GROUP,
    )

    ad = make_adapter()
    # 两条凭据入池：旧 msg_id 已用 1 次，新 msg_id 未用
    ad.credentials.cache_passive("GRP", "OLD", _PASSIVE_WINDOW_GROUP)
    ad.credentials.take_passive("GRP")  # OLD 消耗一次
    ad.credentials.cache_passive("GRP", "NEW", _PASSIVE_WINDOW_GROUP)
    taken = ad.credentials.take_passive("GRP")
    check("池优先取未用过的最新凭据", taken == ("NEW", 1), str(taken))
    # NEW 用尽全部额度后回落到仍有额度的 OLD
    for _ in range(_PASSIVE_MAX_SEQ - 1):
        ad.credentials.take_passive("GRP")
    fallback = ad.credentials.take_passive("GRP")
    check("最新凭据用尽后回落旧凭据", fallback == ("OLD", 2), str(fallback))
    # OLD 再用 _PASSIVE_MAX_SEQ - 2 次（共 _PASSIVE_MAX_SEQ 次）后池内全部耗尽 → None
    for _ in range(_PASSIVE_MAX_SEQ - 2):
        ad.credentials.take_passive("GRP")
    check("池内凭据全部用尽返回 None", ad.credentials.take_passive("GRP") is None)
    # 同一 msg_id 重复入池去重
    ad.credentials.cache_passive("DEDUP", "M1", _PASSIVE_WINDOW_GROUP)
    ad.credentials.cache_passive("DEDUP", "M1", _PASSIVE_WINDOW_GROUP)
    check("同一 msg_id 入池去重", len(ad.credentials.passive["DEDUP"]) == 1)
    # 池容量上限
    for i in range(_PASSIVE_POOL_MAX + 3):
        ad.credentials.cache_passive("CAP", f"M{i}", _PASSIVE_WINDOW_GROUP)
    check("凭据池容量上限", len(ad.credentials.passive["CAP"]) == _PASSIVE_POOL_MAX)


def test_event_id_credential() -> None:
    """入群 event_id：缓存→复用→过期。"""
    from endstone_lumenbridge.onebot.qqofficial.constants import EVENT_ID_WINDOW as _EVENT_ID_WINDOW

    ad = make_adapter()
    ad.translator._emit_robot_added({
        "group_openid": "GRPOPENID1",
        "op_member_openid": "ADMIN1",
        "event_id": "EVT_JOIN_1",
    })
    check("入群 event_id 已缓存", ad.credentials.take_event_id("GRPOPENID1") == "EVT_JOIN_1")
    check("event_id 窗口内可复用", ad.credentials.take_event_id("GRPOPENID1") == "EVT_JOIN_1")
    check("无 event_id 的目标返回空串", ad.credentials.take_event_id("NOPE") == "")
    ad.credentials.event_ids["GRPOPENID1"] = ("EVT_JOIN_1", time.time() + _EVENT_ID_WINDOW - 1e9)
    check("过期 event_id 返回空串", ad.credentials.take_event_id("GRPOPENID1") == "")


def test_biz_code() -> None:
    from endstone_lumenbridge.onebot.qqofficial.utils import ApiHTTPError, biz_code

    check("解析业务码 22009", biz_code(ApiHTTPError(400, '{"code": 22009, "message": "x"}')) == 22009)
    check("解析业务码 40034025", biz_code(ApiHTTPError(400, '{"code":40034025}')) == 40034025)
    check("无业务码返回 0", biz_code(ApiHTTPError(500, "oops")) == 0)


def test_post_message_matrix() -> None:
    """重试矩阵：超时重试递增 msg_seq / 22009 直接入栈 / 40034025 清 event_id 重发。"""
    import endstone_lumenbridge.onebot.qqofficial_adapter as qm

    old_text, old_media = qm.SEND_RETRY_DELAY_TEXT, qm.SEND_RETRY_DELAY_MEDIA
    qm.SEND_RETRY_DELAY_TEXT = qm.SEND_RETRY_DELAY_MEDIA = 0.01
    try:
        # 1) 超时重试：前两次网络异常，第三次成功；msg_seq 随重试递增
        ad = make_adapter()
        calls: list[dict[str, Any]] = []

        async def flaky(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            calls.append({"path": path, "body": dict(body or {})})
            if len(calls) < 3:
                raise TimeoutError("gateway timeout")
            return {}

        ad._api_request = flaky  # type: ignore[assignment]
        result = run_async(ad.sender.post_message("group", "GRP1", {"content": "hi", "msg_seq": 1, "msg_id": "M"}, False))
        check("超时重试后成功", result == "ok" and len(calls) == 3)
        check("重试时 msg_seq 递增", calls[0]["body"]["msg_seq"] == 1 and calls[2]["body"]["msg_seq"] == 3)
        check("群路径正确", calls[0]["path"] == "/v2/groups/GRP1/messages")

        # 2) 22009：主动消息被拒 → rejected，不重试
        ad2 = make_adapter()
        rejected_calls: list[int] = []

        async def reject(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            rejected_calls.append(1)
            raise qm.ApiHTTPError(400, '{"code": 22009, "message": "active limit"}')

        ad2._api_request = reject  # type: ignore[assignment]
        result2 = run_async(ad2.sender.post_message("private", "USER1", {"content": "hi"}, False))
        check("22009 判定 rejected 不重试", result2 == "rejected" and len(rejected_calls) == 1)

        # 3) 40034025：event_id 无效 → 清除后重发一次成功
        ad3 = make_adapter()
        event_calls: list[dict[str, Any]] = []

        async def bad_event(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            event_calls.append(dict(body or {}))
            if "event_id" in (body or {}):
                raise qm.ApiHTTPError(400, '{"code": 40034025, "message": "invalid event"}')
            return {}

        ad3._api_request = bad_event  # type: ignore[assignment]
        result3 = run_async(ad3.sender.post_message("group", "GRP1", {"content": "hi", "event_id": "EVT"}, False))
        check("40034025 清 event_id 重发成功", result3 == "ok" and len(event_calls) == 2)
        check("重发时 event_id 已清除", "event_id" not in event_calls[1])

        # 4) 重试耗尽 → failed
        ad4 = make_adapter()

        async def always_timeout(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
            raise TimeoutError("down")

        ad4._api_request = always_timeout  # type: ignore[assignment]
        result4 = run_async(ad4.sender.post_message("group", "GRP1", {"content": "hi"}, False))
        check("重试耗尽判定 failed", result4 == "failed")
    finally:
        qm.SEND_RETRY_DELAY_TEXT, qm.SEND_RETRY_DELAY_MEDIA = old_text, old_media


def test_active_stack() -> None:
    """22009 补发栈：入栈上限、被动回复后借额度补发、每次上限、凭据耗尽即止。"""
    from endstone_lumenbridge.onebot.qqofficial.constants import (
        ACTIVE_STACK_FLUSH as _ACTIVE_STACK_FLUSH,
        ACTIVE_STACK_MAX as _ACTIVE_STACK_MAX,
        PASSIVE_WINDOW_GROUP as _PASSIVE_WINDOW_GROUP,
    )

    ad = make_adapter()
    for i in range(_ACTIVE_STACK_MAX + 2):
        ad.credentials.push_active(("group", "GRP1", f"msg{i}", None))
    check("补发栈每目标上限", len(ad.credentials.active_stack["GRP1"]) == _ACTIVE_STACK_MAX)
    check("栈按入队顺序排列", ad.credentials.active_stack["GRP1"][0][2] == "msg0")

    # 被动凭据入池（1 条 msg_id = _PASSIVE_MAX_SEQ_GROUP 次额度），栈内 5 条待补发
    ad.credentials.cache_passive("GRP1", "FRESH", _PASSIVE_WINDOW_GROUP)
    sent: list[dict[str, Any]] = []

    async def ok_api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        sent.append(dict(body or {}))
        return {}

    ad._api_request = ok_api  # type: ignore[assignment]
    # 第一次 flush：每次至多 _ACTIVE_STACK_FLUSH 条
    run_async(ad.sender.flush_active_stack("GRP1"))
    check(
        "首次补发条数受每次上限约束",
        len(sent) == _ACTIVE_STACK_FLUSH and len(ad.credentials.active_stack["GRP1"]) == _ACTIVE_STACK_MAX - _ACTIVE_STACK_FLUSH,
        f"sent={len(sent)} left={len(ad.credentials.active_stack.get('GRP1', []))}",
    )
    check("补发均携带被动凭据", all(b.get("msg_id") == "FRESH" for b in sent))
    seqs = [b["msg_seq"] for b in sent]
    check("补发 msg_seq 递增不重复", seqs == sorted(set(seqs)), str(seqs))

    # 第二次 flush：清空剩余栈（栈内共 5 条，凭据额度充足）
    run_async(ad.sender.flush_active_stack("GRP1"))
    check("第二次补发清空栈内剩余", len(ad.credentials.active_stack.get("GRP1", [])) == 0)
    total_seqs = [b["msg_seq"] for b in sent]
    check("累计补发 5 条且 seq 不重复", sorted(total_seqs) == sorted(set(total_seqs)) and len(total_seqs) == 5, str(total_seqs))

    # 凭据耗尽后 flush 直接返回，不再发送
    sent.clear()
    run_async(ad.sender.flush_active_stack("GRP1"))
    check("无凭据时不补发", len(sent) == 0)


def test_extract_payload() -> None:
    from endstone_lumenbridge.onebot.qqofficial.utils import extract_payload as _extract_payload

    text, media = _extract_payload("纯文本")
    check("纯文本无媒体", text == "纯文本" and media is None)
    text, media = _extract_payload(
        [{"type": "text", "data": {"text": "看图:"}}, {"type": "image", "data": {"url": "https://x/i.png"}}]
    )
    check("url 图片段提取", text == "看图:" and media == {"type": "image", "url": "https://x/i.png", "data": None})
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fp:
        fp.write(b"\x89PNG-fake")
        local = fp.name
    text, media = _extract_payload([{"type": "image", "data": {"file": local}}])
    check("本地文件读为 bytes", media is not None and media["data"] == b"\x89PNG-fake" and media["url"] is None)
    Path(local).unlink()
    # base64:// 内联图片（msgbuilder.image(bytes) 生成）：官 bot 域必须本地解码，
    # 否则媒体被静默丢弃（"我的统计"卡片无响应无日志的根因）
    import base64 as _b64

    inline = "base64://" + _b64.b64encode(b"\x89PNG-fake-card").decode()
    text, media = _extract_payload([{"type": "image", "data": {"file": inline}}])
    check(
        "base64 图片解码为 bytes",
        text == "" and media is not None and media["data"] == b"\x89PNG-fake-card" and media["url"] is None,
    )
    # 非法 base64 不致命：丢弃媒体但不出错
    text, media = _extract_payload([{"type": "image", "data": {"file": "base64://@@@not-b64@@@@"}}])
    check("非法 base64 安全丢弃", media is None and text == "")


def test_keyboard_segments() -> None:
    """按钮键盘消息段构造：keyboard 三形态 + button 便捷构造（官方必填字段自动补全）。"""
    from endstone_lumenbridge.onebot.message import button, keyboard

    # 官方模板键盘键名为 id（非 template）
    seg = keyboard("tpl_123")
    check("模板键盘段", seg == {"type": "keyboard", "data": {"id": "tpl_123"}})

    rows = [[button("A", "ans_a"), button("跳过", "skip", permission=1)]]
    seg = keyboard(rows)
    content = seg["data"]["content"]
    row = content["rows"][0]["buttons"]
    # 官方必填：visited_label / data / permission / unsupport_tips 均自动补全
    check(
        "按钮必填字段自动补全",
        row[0]["render_data"]["label"] == "A"
        and row[0]["render_data"]["visited_label"] == "A"
        and row[0]["action"]["data"] == "ans_a"
        and row[0]["action"]["permission"] == {"type": 2}
        and row[0]["action"]["unsupport_tips"],
    )
    check("管理员按钮 permission=1", row[1]["action"]["permission"] == {"type": 1})
    check(
        "visited_label 显式指定优先",
        button("B", "b", visited_label="已作答")["render_data"]["visited_label"] == "已作答",
    )
    # 指令按钮专属增强（官方 8983+）：enter 直接发送 / reply 引用本消息
    cmd = button("查绑定", "/bind", action_type=2, enter=True, reply=True)
    check(
        "指令按钮 enter/reply",
        cmd["action"]["type"] == 2 and cmd["action"]["enter"] is True and cmd["action"]["reply"] is True,
    )
    # 跳转按钮：url 透传
    jump = button("打开面板", "", action_type=0, url="https://example.com")
    check("跳转按钮 url", jump["action"]["type"] == 0 and jump["action"]["url"] == "https://example.com")

    seg = keyboard({"rows": [{"buttons": []}]})
    check("dict 原样透传", seg["data"]["content"] == {"rows": [{"buttons": []}]})


def test_extract_keyboard() -> None:
    """keyboard 段提取：模板（id 键）/ inline、与富媒体互斥、纯键盘无正文。"""
    from endstone_lumenbridge.onebot.qqofficial.utils import extract_payload as _extract_payload
    from endstone_lumenbridge.onebot.message import button, keyboard

    text, att = _extract_payload([keyboard("tpl_9")])
    check("模板键盘附件", text == "" and att == {"type": "keyboard", "id": "tpl_9"})

    kb = keyboard([[button("A", "a")]])
    text, att = _extract_payload([{"type": "text", "data": {"text": "请作答"}}, kb])
    check(
        "inline 键盘附件",
        text == "请作答" and att == {"type": "keyboard", "content": kb["data"]["content"]},
    )

    # 富媒体与键盘互斥：首个命中生效，第二个忽略
    mixed = [
        {"type": "image", "data": {"url": "https://x/i.png"}},
        keyboard([[button("A", "a")]]),
    ]
    text, att = _extract_payload(mixed)
    check("媒体优先忽略键盘", att is not None and att["type"] == "image")

    # 空模板 / 空内容：无效键盘忽略
    text, att = _extract_payload([{"type": "keyboard", "data": {"id": "  "}}])
    check("空模板键盘忽略", text == "" and att is None)


def test_keyboard_body() -> None:
    """键盘载体组装：msg_type=2 + markdown + keyboard；降级丢键盘保正文。"""
    from endstone_lumenbridge.onebot.qqofficial.sender import _payload_body

    kb_inline = {"type": "keyboard", "content": {"rows": []}}
    body = _payload_body("请选择", "", kb_inline)
    check(
        "inline 键盘载体",
        body["msg_type"] == 2
        and body["keyboard"] == {"content": {"rows": []}}
        and body["markdown"]["content"] == "请选择",
    )

    kb_tpl = {"type": "keyboard", "id": "tpl_1"}
    body = _payload_body("", "", kb_tpl)
    check(
        "模板键盘空正文给空白 markdown",
        body["msg_type"] == 2 and body["keyboard"] == {"id": "tpl_1"} and body["markdown"]["content"],
    )

    # markdown 特殊字符正文被转义（防客户端误解析）
    body = _payload_body("选 *1* 还是 #2", "", kb_inline)
    check("键盘正文 markdown 转义", body["markdown"]["content"] == "选 \\*1\\* 还是 \\#2")

    # 降级路径（post_message 内 md 被拒时）：键盘随 markdown 一并丢弃
    body = _payload_body("请选择", "", kb_inline)
    body["content"] = "请选择"
    body.pop("markdown", None)
    body.pop("keyboard", None)
    body["msg_type"] = 0
    check(
        "降级后为纯文本无键盘",
        body == {"msg_type": 0, "content": "请选择"},
    )


def test_interaction_event() -> None:
    """互动事件：event_id 凭据注册 + 兜底回应调度 + notice 原样转发；回应去重。"""
    ad = make_adapter()
    acks: list[str] = []
    ad.schedule_interaction_ack = lambda iid, delay=2.5: acks.append(iid)

    # 群聊按钮点击（type=11，官方 2026-07 载荷结构）
    data = {
        "id": "06915133-7aef-46ed-94f7-c50939e285ae",
        "type": 11,
        "scene": "group",
        "chat_type": 1,
        "group_openid": "GRPOPENID1",
        "group_member_openid": "MEMBER9",
        "data": {"type": 11, "resolved": {"button_data": "ans_creeper", "button_id": "btn1"}},
        "timestamp": "2026-10-11T07:00:00+08:00",
        "version": 1,
    }
    run_async(ad.translator.on_dispatch({"t": "INTERACTION_CREATE", "d": data}))
    check("按钮点击注册 event_id 凭据", ad.credentials.take_event_id("GRPOPENID1") == data["id"])
    check("按钮点击调度兜底回应", acks == [data["id"]])
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][-1]
    check(
        "互动事件 notice 转发",
        pack["notice_type"] == "interaction_create"
        and pack["group_id"] == "GRPOPENID1"
        and pack["user_id"] == "MEMBER9"
        and pack["raw"]["data"]["resolved"]["button_data"] == "ans_creeper",
    )

    # 单聊快捷菜单（type=12）：凭据目标为 user_openid
    acks.clear()
    c2c = {
        "id": "c2c-iid",
        "type": 12,
        "scene": "c2c",
        "user_openid": "USER2",
        "data": {"type": 12, "resolved": {"feature_id": "menu1"}},
    }
    run_async(ad.translator.on_dispatch({"t": "INTERACTION_CREATE", "d": c2c}))
    check(
        "单聊互动凭据目标 user_openid",
        ad.credentials.take_event_id("USER2") == "c2c-iid" and acks == ["c2c-iid"],
    )

    # 消息反馈（type=13）官方无需回应：不注册凭据、不调度，事件仍转发
    ad.bus.events.clear()
    acks.clear()
    feedback = {
        "id": "fb-1",
        "type": 13,
        "scene": "c2c",
        "user_openid": "USER1",
        "data": {"type": 13, "resolved": {"feedback_opt": "LIKE"}},
    }
    run_async(ad.translator.on_dispatch({"t": "INTERACTION_CREATE", "d": feedback}))
    check("非按钮互动不回应", acks == [] and ad.credentials.take_event_id("USER1") == "")
    packs = [p for e, p in ad.bus.events if e == "onebot.pack"]
    check("反馈事件仍转发", bool(packs) and packs[-1]["notice_type"] == "interaction_create")

    # 回应去重：同一 interaction_id 仅一次；历史前缀剥离后归一
    check("首次回应受理", ad.respond_interaction("INTERACTION_CREATE:abc-1", 0) is True)
    check("重复回应拒绝", ad.respond_interaction("abc-1", 0) is False)
    check("前缀剥离归一记录", "abc-1" in ad._acked_interactions)


def test_mention_markdown_body() -> None:
    """官方 @ 出站：at 段 → 官方文本链 → 切 markdown 载体（Gensokyo 实测组合）。

    markdown（msg_type=2）+ <qqbot-at-user id="openid" /> 是 Gensokyo-ForSpark
    实测可渲染真实 @ 的组合（官方开发者实测 markdown 消息可渲染真 at）；
    纯文本 + 文本链、markdown + <at id=""> 均实测显示原文。
    其余文本同步做 markdown 转义（防 * # < 被客户端误解析）。
    """
    from endstone_lumenbridge.onebot.qqofficial.sender import _payload_body
    from endstone_lumenbridge.onebot.qqofficial.utils import extract_payload as _extract_payload

    text, media = _extract_payload(
        [{"type": "at", "data": {"qq": "ABC123OPENID"}}, {"type": "text", "data": {"text": " 欢迎新成员！"}}]
    )
    check(
        "at 段渲染官方文本链",
        text == '<qqbot-at-user id="ABC123OPENID" /> 欢迎新成员！' and media is None,
        text,
    )
    body = _payload_body(text, "")
    check("含 @ 切 markdown 载体", body == {"msg_type": 2, "markdown": {"content": text}})
    check("纯文本载体不变", _payload_body("普通文本", "") == {"msg_type": 0, "content": "普通文本"})
    check("富媒体载体不变", _payload_body(text, "FI1") == {"msg_type": 7, "content": text})
    check("@all 丢弃不出标记", "<qqbot-at-user" not in _extract_payload([{"type": "at", "data": {"qq": "all"}}])[0])

    # markdown 转义：特殊字符加反斜杠前缀，@ 标记保持原样
    from endstone_lumenbridge.onebot.qqofficial.utils import escape_markdown_text

    check(
        "markdown 转义保护特殊字符",
        escape_markdown_text("发 绑定白名单<你的游戏ID> #1 *重要*") ==
        "发 绑定白名单\\<你的游戏ID\\> \\#1 \\*重要\\*",
    )
    check(
        "markdown 转义不动 @ 标记",
        escape_markdown_text('<qqbot-at-user id="U1" /> hi') == '<qqbot-at-user id="U1" /> hi',
    )


def test_at_marker_converter() -> None:
    """出站格式转换器：任意风格的 @ 标记统一转为官方文本链标准格式。

    <qqbot-at-user id="id" /> + markdown 载体是 Gensokyo-ForSpark 实测可渲染
    组合；旧协议 <@!id> / <@id>（已弃用）与旧社区写法 <at id="id"></at>
    一并归一化为官方格式；id 原样保留（openid / unionid 均可）。
    覆盖 at 段、text 段字面量、纯字符串消息（子插件直拼字符串）三条路径。
    """
    from endstone_lumenbridge.onebot.qqofficial.utils import extract_payload as _extract_payload
    from endstone_lumenbridge.onebot.qqofficial.sender import _payload_body

    # at 段 → 官方文本链
    text, media = _extract_payload(
        [{"type": "at", "data": {"qq": "ABC123OPENID"}}, {"type": "text", "data": {"text": " 欢迎新成员！"}}]
    )
    check(
        "at 段渲染官方文本链",
        text == '<qqbot-at-user id="ABC123OPENID" /> 欢迎新成员！' and media is None,
    )
    # text 段字面量：无空格自闭合变体 → 归一化为标准官方格式
    text2, _ = _extract_payload([{"type": "text", "data": {"text": '<qqbot-at-user id="U1"/> 你好'}}])
    check("官方文本链变体归一化", text2 == '<qqbot-at-user id="U1" /> 你好', text2)
    # 旧协议字面量（含 / 不含感叹号），id 原样保留（unionid 同样处理）
    text3, _ = _extract_payload(
        [{"type": "text", "data": {"text": "叫 <@!U2> 和 <@UNION9> 一下"}}]
    )
    check(
        "旧协议字面量转换（id 原样）",
        text3 == '叫 <qqbot-at-user id="U2" /> 和 <qqbot-at-user id="UNION9" /> 一下',
        text3,
    )
    # 纯字符串消息（子插件直拼字符串场景）
    text4, _ = _extract_payload('<qqbot-at-user id="U4"/>收到')
    check("纯字符串标记转换", text4 == '<qqbot-at-user id="U4" />收到', text4)
    # 空列表 str 段同样归一化
    text5, _ = _extract_payload(["str 段 <@!U5>"])
    check("str 段标记转换", text5 == 'str 段 <qqbot-at-user id="U5" />', text5)
    # 旧社区写法 <at id=""></at>（频道模板语法，实测不渲染）也转换为官方格式
    text6, _ = _extract_payload('<at id="U6"></at>保持')
    check("旧社区写法转换", text6 == '<qqbot-at-user id="U6" />保持', text6)
    # 已是标准官方格式的不受影响（幂等）
    text7, _ = _extract_payload('<qqbot-at-user id="U6" />保持')
    check("标准格式幂等", text7 == '<qqbot-at-user id="U6" />保持', text7)
    # 转换后切 markdown 载体；无标记纯文本载体不变
    check("转换结果切 markdown 载体", _payload_body(text3, "") == {"msg_type": 2, "markdown": {"content": text3}})
    check("无标记纯文本载体不变", _payload_body("普通文本", "") == {"msg_type": 0, "content": "普通文本"})
    check("富媒体载体优先", _payload_body(text3, "FI1") == {"msg_type": 7, "content": text3})
    # @all 丢弃；空 id 官方占位标记整体丢弃不留残壳
    check("@all 丢弃不出标记", "<qqbot-at-user" not in _extract_payload([{"type": "at", "data": {"qq": "all"}}])[0])
    check(
        "空 id 官方标记丢弃",
        _extract_payload([{"type": "text", "data": {"text": 'a<qqbot-at-user id="" />b'}}])[0] == "ab",
    )
    # 转换不吞标记后随空白
    check(
        "转换保留后随空白",
        _extract_payload([{"type": "text", "data": {"text": "<@!U7> 早"}}])[0] == '<qqbot-at-user id="U7" /> 早',
    )


def test_markdown_fallback_conversion() -> None:
    """markdown 被拒降级通路：官方文本链 → @Openid前8位，并反转义 markdown 转义。"""
    from endstone_lumenbridge.onebot.qqofficial.utils import (
        escape_markdown_text,
        markdown_to_plain_text,
        normalize_target,
    )

    # @ 标记还原为 @Openid前8位 + 转义字符还原（不带反斜杠）；
    # 真实 openid 为 32 位 hex，测试用 32 位桩验证；短 id 标记直接移除
    md = escape_markdown_text('<qqbot-at-user id="E1B33508D3DAA286235A838A6C6D9EAD" /> 发 绑定白名单<你的游戏ID>')
    plain = markdown_to_plain_text(md)
    check(
        "降级还原为可读文本并反转义",
        plain == "@OpenidE1B33508 发 绑定白名单<你的游戏ID>",
        plain,
    )
    check("短 id 标记移除", markdown_to_plain_text('<qqbot-at-user id="U1" /> hi') == " hi")
    # 目标规范化：带备注前缀 / 空白的 openid 提取合法片段
    check(
        "目标带备注前缀提取 openid",
        normalize_target("BBC E1B33508D3DAA286235A838A6C6D9EAD") == "E1B33508D3DAA286235A838A6C6D9EAD",
    )
    check("标准 openid 原样", normalize_target(" E1B33508D3DAA286235A838A6C6D9EAD ") == "E1B33508D3DAA286235A838A6C6D9EAD")

    # 存量 connections.json 含已移除的 at_format 字段：加载无害（多余键忽略）
    from endstone_lumenbridge.connections import ConnectionManager

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "connections.json"
        p.write_text(
            json.dumps(
                {
                    "version": 1,
                    "adapters": [
                        {
                            "id": "qo_old",
                            "type": "qqofficial",
                            "name": "旧卡",
                            "enabled": False,
                            "app_id": "102000011",
                            "app_secret": "s",
                            "at_format": "official",
                            "main_group": "",
                            "admin_qq": [],
                            "sync": {},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cm = ConnectionManager(Path(td), FakeLogger())
        check(
            "存量 at_format 字段加载无害",
            len(cm.adapters) == 1 and cm.adapters[0].get("app_id") == "102000011",
            str(cm.adapters),
        )


def test_inbound_qqbot_at() -> None:
    """入站：新官方文本链 <qqbot-at-user id=""/> 与旧 <@!openid> 同等解析。

    腾讯若按弃用公告迁移推送格式，@ 解析 / bot 触发剥离 / raw_message 均不失效。
    """
    ad = make_adapter()
    data = {
        "id": "MSG6",
        "group_openid": "GRPOPENID1",
        # 新格式 bot 触发标记 + 成员 @ 在文本中间（自闭合空格风格与紧凑风格各一）
        "content": '<qqbot-at-user id="102000001" /> 你好<qqbot-at-user id="MEMBER9"/>在吗',
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check(
        "新格式 at 段保持原始位置",
        [s["type"] for s in segs] == ["text", "at", "text"]
        and segs[0]["data"]["text"] == "你好"
        and segs[1]["data"]["qq"] == "MEMBER9"
        and segs[2]["data"]["text"] == "在吗",
        str(segs),
    )
    check(
        "新格式 bot 自身 @ 不产生 at 段",
        all(s["type"] != "at" or s["data"]["qq"] != "102000001" for s in segs),
    )
    check("raw_message 不含新格式标记", pack["raw_message"] == "你好在吗")

    from endstone_lumenbridge.onebot.qqofficial.utils import mention_segments, plain_content

    check(
        "mention_segments 新旧格式并提",
        mention_segments('<qqbot-at-user id="U1" /> 和 <@!U2>')
        == [{"type": "at", "data": {"qq": "U1"}}, {"type": "at", "data": {"qq": "U2"}}],
    )
    check(
        "plain_content 剥离新旧标记",
        plain_content('<qqbot-at-user id="U1"/> hi <@!U2>') == "hi",
    )


def test_upload_media_body() -> None:
    ad = make_adapter()
    captured: list[tuple[str, Any]] = []

    async def fake_api(method: str, path: str, body: dict | None = None) -> Any:
        captured.append((path, body))
        return {"file_info": "FILEINFO1", "file_uuid": "UUID1"}

    ad._api_request = fake_api  # type: ignore[method-assign]
    fi = run_async(ad.sender.upload_media("group", "GRP1", {"type": "image", "url": "https://x/i.png", "data": None}))
    path, body = captured[0]
    check("files 接口路径", path == "/v2/groups/GRP1/files")
    check("url 上传请求体", body == {"file_type": 1, "srv_send_msg": False, "url": "https://x/i.png"})
    check("file_info 返回", fi == "FILEINFO1")
    run_async(
        ad.sender.upload_media("private", "USER1", {"type": "record", "url": None, "data": b"abc"})
    )
    path2, body2 = captured[1]
    check("C2C files 路径", path2 == "/v2/users/USER1/files")
    check("base64 上传请求体", body2["file_type"] == 3 and body2["file_data"] == "YWJj")


def test_notice_events() -> None:
    ad = make_adapter()
    ad.translator._emit_robot_added({"group_openid": "GRP9", "op_member_openid": "OP1"})
    ad.translator._emit_robot_removed({"group_openid": "GRP9", "op_member_openid": "OP2"})
    ad.translator._emit_friend_change({"openid": "USER77"}, "friend_add")
    ad.translator._emit_friend_change({"openid": "USER77"}, "friend_del")
    # 管理员 关闭/开启 机器人主动消息（GROUP_MSG_REJECT / GROUP_MSG_RECEIVE）
    asyncio.run(
        ad.translator.on_dispatch({"t": "GROUP_MSG_REJECT", "d": {"group_openid": "GRP9", "op_member_openid": "OP3"}})
    )
    asyncio.run(
        ad.translator.on_dispatch({"t": "GROUP_MSG_RECEIVE", "d": {"group_openid": "GRP9", "op_member_openid": "OP3"}})
    )
    # 用户 关闭/开启 机器人主动消息推送（C2C_MSG_REJECT / C2C_MSG_RECEIVE）
    asyncio.run(
        ad.translator.on_dispatch({"t": "C2C_MSG_REJECT", "d": {"openid": "USER77"}})
    )
    asyncio.run(
        ad.translator.on_dispatch({"t": "C2C_MSG_RECEIVE", "d": {"openid": "USER77"}})
    )
    packs = [p for e, p in ad.bus.events if e == "onebot.pack"]
    check("notice 事件共 8 条", len(packs) == 8)
    check(
        "机器人入群→group_increase",
        packs[0]["notice_type"] == "group_increase"
        and packs[0]["group_id"] == "GRP9"
        and str(packs[0]["user_id"]) == "102000001"  # OneBot 语义：user_id=加入者（机器人自身）
        and str(packs[0]["operator_id"]) == "OP1",   # operator_id=操作者
    )
    check(
        "机器人被移出→kick_me",
        packs[1]["notice_type"] == "group_decrease"
        and packs[1]["sub_type"] == "kick_me"
        and str(packs[1]["user_id"]) == "102000001",
    )
    check("好友增删翻译", packs[2]["notice_type"] == "friend_add" and packs[3]["notice_type"] == "friend_del")
    check(
        "关闭主动消息→group_msg_switch/reject（OneBot 无对应标准事件，用扩展类型不污染 group_ban 语义）",
        packs[4]["notice_type"] == "group_msg_switch"
        and packs[4]["sub_type"] == "reject"
        and packs[4]["group_id"] == "GRP9"
        and str(packs[4]["operator_id"]) == "OP3",
    )
    check(
        "重新开启主动消息→group_msg_switch/receive",
        packs[5]["notice_type"] == "group_msg_switch" and packs[5]["sub_type"] == "receive",
    )
    check(
        "用户关闭主动推送→friend_msg_switch/reject",
        packs[6]["notice_type"] == "friend_msg_switch"
        and packs[6]["sub_type"] == "reject"
        and packs[6]["user_id"] == "USER77",
    )
    check(
        "用户重新开启主动推送→friend_msg_switch/receive",
        packs[7]["notice_type"] == "friend_msg_switch" and packs[7]["sub_type"] == "receive",
    )


def test_robot_removed_cleanup() -> None:
    """移群清理：动态发现记录 + 被动池 / event_id / 补发栈全部清空。"""
    ad = make_adapter(groups=[])
    ad.translator._emit_robot_added({"group_openid": "GRPX", "op_member_openid": "OP1", "event_id": "EVT1"})
    ad.credentials.cache_passive("GRPX", "M1", 300.0)
    ad.credentials.push_active(("group", "GRPX", "hello", None))
    check(
        "移群前凭据就绪",
        "GRPX" in ad._discovered_groups
        and ad.credentials.take_event_id("GRPX") == "EVT1"
        and ad.credentials.active_size("GRPX") == 1,
    )
    ad.translator._emit_robot_removed({"group_openid": "GRPX", "op_member_openid": "OP2"})
    check("移群清空动态发现记录", "GRPX" not in ad._discovered_groups)
    check(
        "移群清空全部回复凭据",
        ad.credentials.take_passive("GRPX") is None
        and ad.credentials.take_event_id("GRPX") == ""
        and ad.credentials.active_size("GRPX") == 0,
    )
    # 配置群：凭据同样清理（移群后必失效），但 groups 配置本身不动
    ad2 = make_adapter()
    ad2.credentials.cache_passive("GRPOPENID1", "M2", 300.0)
    ad2.translator._emit_robot_removed({"group_openid": "GRPOPENID1", "op_member_openid": "OP3"})
    check("配置群凭据同样清理", ad2.credentials.take_passive("GRPOPENID1") is None)
    check("配置 groups 不被移群改动", list(ad2.groups) == ["GRPOPENID1"])


def test_full_event_dispatch() -> None:
    """官方全事件矩阵：OneBot 有语义的翻译，无语义的按官方名（小写）扩展转发。"""
    ad = make_adapter()

    async def dispatch(event: str, data: dict[str, Any]) -> None:
        await ad.translator.on_dispatch({"t": event, "d": data})

    # 频道消息（1<<30）
    asyncio.run(dispatch("AT_MESSAGE_CREATE", {
        "id": "GM1", "channel_id": "CH1", "guild_id": "GD1",
        "content": "频道你好", "author": {"id": "U1", "username": "Alex"},
    }))
    # 频道私信（1<<12）
    asyncio.run(dispatch("DIRECT_MESSAGE_CREATE", {
        "id": "DM1", "guild_id": "GD1", "src_guild_id": "SGD1",
        "content": "私信你好", "author": {"id": "U2", "username": "Bob"},
    }))
    # 频道撤回：公开消息 / 私信（OneBot v11：user_id=发送者 operator_id=操作者）
    asyncio.run(dispatch("PUBLIC_MESSAGE_DELETE", {
        "channel_id": "CH1",
        "message": {"id": "GM1", "author": {"id": "U9"}},
        "operator": {"id": "U1"},
    }))
    asyncio.run(dispatch("DIRECT_MESSAGE_DELETE", {
        "message": {"id": "DM1", "author": {"id": "U2"}}, "operator": {"id": "U2"},
    }))
    # QQ 群成员进退群（1<<24，需 extra_intents 开启）
    asyncio.run(dispatch("GROUP_MEMBER_ADD", {"group_openid": "GRP1", "member_openid": "M1"}))
    asyncio.run(dispatch("GROUP_MEMBER_REMOVE", {"group_openid": "GRP1", "member_openid": "M1"}))
    # 频道成员进退 / 资料变更（1<<1 特权）
    asyncio.run(dispatch("GUILD_MEMBER_ADD", {"guild_id": "GD1", "user": {"id": "U3"}}))
    asyncio.run(dispatch("GUILD_MEMBER_REMOVE", {"guild_id": "GD1", "user": {"id": "U3"}}))
    asyncio.run(dispatch("GUILD_MEMBER_UPDATE", {"guild_id": "GD1", "user": {"id": "U3"}}))
    # OneBot 无对应语义的官方事件：互动回调 / 消息审核 / 论坛 / 语音房 / 表情表态 / 频道变更
    asyncio.run(dispatch("INTERACTION_CREATE", {"group_openid": "GRP1", "openid": "M2", "data": {"resolved": {}}}))
    asyncio.run(dispatch("MESSAGE_AUDIT_PASS", {"audit_id": "A1", "group_openid": "GRP1"}))
    asyncio.run(dispatch("OPEN_FORUM_THREAD_CREATE", {"guild_id": "GD1", "thread_info": {}}))
    asyncio.run(dispatch("AUDIO_START", {"guild_id": "GD1", "channel_id": "CH2"}))
    asyncio.run(dispatch("ADD_REACTION", {"guild_id": "GD1", "user_id": "U1"}))
    asyncio.run(dispatch("GUILD_CREATE", {"id": "GD2", "name": "NewGuild"}))
    # 官方新增 / 未枚举事件：兜底同样转发
    asyncio.run(dispatch("SOME_FUTURE_EVENT", {"group_openid": "GRP1", "openid": "M9"}))

    packs = [p for e, p in ad.bus.events if e == "onebot.pack"]
    check("全事件分发共 16 条包", len(packs) == 16, f"got {len(packs)}")
    guild_msg, guild_dm = packs[0], packs[1]
    check(
        "频道@消息→guild 域群消息",
        guild_msg["post_type"] == "message" and guild_msg["message_type"] == "group"
        and guild_msg["group_id"] == "CH1" and guild_msg["domain"] == "guild"
        and guild_msg["guild_id"] == "GD1" and guild_msg["user_id"] == "U1",
    )
    check(
        "频道私信→guild 域私聊",
        guild_dm["post_type"] == "message" and guild_dm["message_type"] == "private"
        and guild_dm["user_id"] == "U2" and guild_dm["domain"] == "guild",
    )
    check(
        "频道公开撤回→group_recall（user_id=发送者 operator_id=操作者）",
        packs[2]["notice_type"] == "group_recall" and packs[2]["group_id"] == "CH1"
        and packs[2]["message_id"] == "GM1" and packs[2]["user_id"] == "U9"
        and packs[2]["operator_id"] == "U1",
    )
    check(
        "频道私信撤回→friend_recall（user_id=好友）",
        packs[3]["notice_type"] == "friend_recall" and packs[3]["message_id"] == "DM1"
        and packs[3]["user_id"] == "U2",
    )
    check(
        "群成员进群→group_increase",
        packs[4]["notice_type"] == "group_increase" and packs[4]["sub_type"] == "approve"
        and packs[4]["group_id"] == "GRP1" and packs[4]["user_id"] == "M1"
        and packs[4]["domain"] == "official",
    )
    check(
        "群成员退群→group_decrease/leave",
        packs[5]["notice_type"] == "group_decrease" and packs[5]["sub_type"] == "leave",
    )
    check(
        "频道成员进退→guild 域 group_increase/decrease",
        packs[6]["notice_type"] == "group_increase" and packs[6]["group_id"] == "GD1"
        and packs[6]["domain"] == "guild"
        and packs[7]["notice_type"] == "group_decrease",
    )
    check(
        "频道成员资料变更→扩展转发 guild_member_update",
        packs[8]["notice_type"] == "guild_member_update"
        and packs[8]["official_event"] == "GUILD_MEMBER_UPDATE"
        and packs[8]["raw"]["guild_id"] == "GD1",
    )
    raw_names = [p["notice_type"] for p in packs[9:15]]
    check(
        "官方专属事件按官方名（小写）转发",
        raw_names == [
            "interaction_create", "message_audit_pass", "open_forum_thread_create",
            "audio_start", "add_reaction", "guild_create",
        ],
        str(raw_names),
    )
    interaction = packs[9]
    check(
        "扩展事件附 raw 原始载荷与官方事件名",
        interaction["post_type"] == "notice"
        and interaction["official_event"] == "INTERACTION_CREATE"
        and interaction["raw"] == {"group_openid": "GRP1", "openid": "M2", "data": {"resolved": {}}}
        and interaction["user_id"] == "M2" and interaction["group_id"] == "GRP1",
    )
    future = packs[15]
    check(
        "未知事件兜底转发",
        future["notice_type"] == "some_future_event"
        and future["official_event"] == "SOME_FUTURE_EVENT",
    )
    check(
        "未知事件打 DEBUG 日志",
        any(level == "debug" for level, msg in ad.logger.logs),
    )


def test_extra_intents() -> None:
    """extra_intents：构造参数钳制 + Identify 位合并 + connections 校验。"""
    from endstone_lumenbridge.onebot.qqofficial.constants import DEFAULT_INTENTS as _DEFAULT_INTENTS

    # 构造参数：合法值保留，非法值回退 0
    ad = make_adapter(extra_intents=(1 << 24) | (1 << 1))
    check("extra_intents 构造合法值保留", ad.extra_intents == (1 << 24) | (1 << 1))
    ad_bad = make_adapter(extra_intents="not-a-number")
    check("extra_intents 非法值回退 0", ad_bad.extra_intents == 0)

    # Identify 载荷：默认订阅位 | 附加订阅位
    import json as _json

    sent: list[str] = []

    class FakeWS:
        async def send(self, data: str) -> None:
            sent.append(data)

    async def fake_token() -> str:
        return "token123"

    ad._ws = FakeWS()
    ad._access_token_async = fake_token  # 避免真实 HTTP 取 token
    ad._session_id = ""  # 走 Identify 分支
    asyncio.run(ad._identify_or_resume())
    identify = _json.loads(sent[0])
    check(
        "Identify intents = 默认 | extra",
        identify["op"] == 2 and identify["d"]["intents"] == (_DEFAULT_INTENTS | (1 << 24) | (1 << 1)),
        f"got {identify['d'].get('intents')}",
    )

    # connections 校验：合法 / 越界 / 布尔
    from endstone_lumenbridge.connections import ConnectionManager, ConnectionValidationError

    with tempfile.TemporaryDirectory() as td:
        cm = ConnectionManager(Path(td), FakeLogger())
        try:
            cm.create({
                "type": "qqofficial", "name": "官方位", "enabled": False,
                "app_id": "102000009", "app_secret": "s",
                "extra_intents": 1 << 30,
            })
            check("extra_intents 合法值通过校验", True)
        except ConnectionValidationError as e:
            check("extra_intents 合法值通过校验", False, str(e))
        try:
            cm.create({
                "type": "qqofficial", "name": "越界", "enabled": False,
                "app_id": "102000010", "app_secret": "s",
                "extra_intents": 1 << 31,
            })
            check("extra_intents 越界被拒", False)
        except ConnectionValidationError:
            check("extra_intents 越界被拒", True)
        try:
            target_id = next(a["id"] for a in cm.adapters if a.get("type") == "qqofficial")
            cm.update(target_id, {"extra_intents": True})
            check("extra_intents 布尔被拒", False)
        except ConnectionValidationError:
            check("extra_intents 布尔被拒", True)


def test_local_fallbacks() -> None:
    ad = make_adapter()
    box: list[Any] = []
    ad.get_group_list(box.append)
    check("get_group_list 本地兜底", box == [[{"group_id": "GRPOPENID1", "group_name": "GRPOPENID1"}]])
    box.clear()
    ad.get_group_info("GRPOPENID1", box.append)
    check("get_group_info 命中", box and box[0]["group_id"] == "GRPOPENID1")
    box.clear()
    ad.get_group_info("UNKNOWN", box.append)
    check("get_group_info 未命中返回 None", box == [None])


def test_connections_validation() -> None:
    from endstone_lumenbridge.connections import ConnectionManager, ConnectionValidationError

    with tempfile.TemporaryDirectory() as td:
        cm = ConnectionManager(Path(td), FakeLogger())
        # 官方域：openid 合法
        try:
            cm.create(
                {
                    "type": "qqofficial",
                    "name": "官方",
                    "enabled": True,
                    "app_id": "102000001",
                    "app_secret": "sec",
                    "main_group": ["GRPOPENID_X"],
                    "admin_qq": ["ADMINOPENID_Y"],
                }
            )
            check("官方域 openid 校验通过", True)
        except ConnectionValidationError as e:
            check("官方域 openid 校验通过", False, str(e))
        # 官方域：非法 openid 被拒
        try:
            cm.create(
                {
                    "type": "qqofficial",
                    "name": "官方2",
                    "enabled": False,
                    "app_id": "102000002",
                    "app_secret": "sec",
                    "main_group": ["bad openid!"],
                }
            )
            check("官方域非法 openid 被拒", False)
        except ConnectionValidationError:
            check("官方域非法 openid 被拒", True)
        # 个人号域：字符串群号仍被拒
        try:
            cm.create(
                {
                    "type": "websocket",
                    "name": "个人",
                    "enabled": False,
                    "main_group": ["NOT_A_NUMBER"],
                }
            )
            check("个人号域字符串群号被拒", False)
        except ConnectionValidationError:
            check("个人号域字符串群号被拒", True)
        # 管理员宽松并集含官方 openid
        keys = cm.all_admin_keys()
        check("all_admin_keys 含官方 openid", "ADMINOPENID_Y" in keys)


class FakeAdapter:
    def __init__(self, adapter_type: str, groups: list[str], connected: bool = True) -> None:
        self.adapter_type = adapter_type
        self.groups = groups
        self.is_connected = connected
        self.sent: list[tuple[str, Any]] = []

    def send_group_msg(self, group_id: Any, message: Any, *, no_prefix: bool = False) -> None:
        self.sent.append(("group", group_id))

    def send_private_msg(self, user_id: Any, message: Any, *, no_prefix: bool = False) -> None:
        self.sent.append(("private", user_id))


def test_hub_dual_domain_routing() -> None:
    from endstone_lumenbridge.onebot.hub import AdapterHub

    hub = AdapterHub.__new__(AdapterHub)  # 绕过 __init__ 依赖
    hub._lock = __import__("threading").Lock()  # type: ignore[attr-defined]
    ws = FakeAdapter("websocket", ["12345"])
    official = FakeAdapter("qqofficial", ["GRPOPENID1"])
    hub._adapters = {"a1": ws, "a2": official}  # type: ignore[attr-defined]

    hub.send_group_msg(12345, "hi")  # type: ignore[attr-defined]
    hub.send_group_msg("GRPOPENID1", "hi")  # type: ignore[attr-defined]
    check("数字群号只发个人号域", ws.sent == [("group", 12345)] and official.sent == [("group", "GRPOPENID1")])

    ws2 = FakeAdapter("websocket", [], connected=False)
    ws.is_connected = False
    hub._adapters["a3"] = ws2  # type: ignore[attr-defined]
    ws.sent.clear()
    official.sent.clear()
    hub.send_group_msg(67890, "hi")  # type: ignore[attr-defined]
    check("未命中数字群只发已连接个人号", ws.sent == [] and official.sent == [])
    ws.is_connected = True

    ws.sent.clear()
    official.sent.clear()
    hub.send_private_msg(10001, "hi")  # type: ignore[attr-defined]
    hub.send_private_msg("USEROPENID9", "hi")  # type: ignore[attr-defined]
    check(
        "私聊双域过滤",
        ws.sent == [("private", 10001)] and official.sent == [("private", "USEROPENID9")],
    )


def test_whitelist_dual_store() -> None:
    from endstone_lumenbridge.modules.whitelist import WhitelistModule

    class FakePlugin:
        data_folder = ""
        # conf 已改为实时读取 config_manager 的 property，注入带 whitelist 的配置管理器
        class _CM:
            whitelist = {}
        config_manager = _CM()
        bus = None
        adapter = None

    with tempfile.TemporaryDirectory() as td:
        FakePlugin.data_folder = td
        wl = WhitelistModule.__new__(WhitelistModule)
        wl.plugin = FakePlugin()
        wl.logger = FakeLogger()
        wl._data_lock = __import__("threading").RLock()
        wl._pending_qq = set()
        wl._pending_xbox = set()
        wl.path = Path(td) / "whitelist.json"
        wl.path_official = Path(td) / "whitelist_official.json"
        wl.bindings = []
        wl.bindings_official = []

        check("QQ 域绑定", wl.add_binding(10001, "Steve", "qq"))
        check("官方域 openid 绑定", wl.add_binding("USEROPENID1", "Alex", "official"))
        check("xbox 跨域唯一", not wl.add_binding("USEROPENID2", "steve", "official"))
        check(
            "双文件分离",
            wl.path.is_file() and wl.path_official.is_file()
            and json.loads(wl.path.read_text()) == [{"qid": "10001", "xbox": "Steve"}],
        )
        check("跨域 xbox 查询", wl.get_qq_by_xbox("Alex") == "USEROPENID1")
        merged = wl.snapshot()
        check("合并快照含 domain 字段", {b["domain"] for b in merged} == {"qq", "official"})
        check("官方域解绑", wl.remove_binding_by_qq("USEROPENID1", "official") is not None)
        check("解绑后官方域为空", wl.snapshot("official") == [])
        check("QQ 域不受影响", wl.snapshot("qq") == [{"qid": "10001", "xbox": "Steve"}])


def test_inbound_reference_reply() -> None:
    """引用消息（message_type=103）：被引用内容在 msg_elements，须转 reply 段。"""
    ad = make_adapter()
    # C2C 引用回复：content=新消息，msg_elements[0]=被引用原文
    data = {
        "id": "MSG_REF1",
        "content": "这个建议很有帮助，谢谢你！",
        "message_type": 103,
        "author": {"user_openid": "USEROPEN1", "username": "Alex"},
        "msg_elements": [
            {
                "msg_idx": "REFIDX_aaa==",
                "message_type": 103,
                "content": "每天坚持阅读半小时，一个月后你会发现自己的变化",
            }
        ],
        "message_scene": {
            "source": "default",
            "ext": ["ref_msg_idx=REFIDX_aaa==", "msg_idx=REFIDX_zzz=="],
        },
    }
    run_async(ad.translator._emit_c2c_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check("C2C 引用生成 reply 段", segs and segs[0]["type"] == "reply")
    reply_data = segs[0]["data"]
    check(
        "reply 段 id 取官方引用索引",
        reply_data["id"] == "REFIDX_aaa==",
    )
    check("reply 段携带被引用文本", "每天坚持阅读半小时" in reply_data.get("text", ""))
    check("新消息正文保留", segs[1]["type"] == "text" and segs[1]["data"]["text"] == "这个建议很有帮助，谢谢你！")
    check("raw_message 仍为新消息正文", pack["raw_message"] == "这个建议很有帮助，谢谢你！")

    # 群聊引用回复：reply 段 + 被引用者昵称
    ad2 = make_adapter()
    data2 = {
        "id": "MSG_REF2",
        "group_openid": "GRPOPENID1",
        "content": "收到，这就改",
        "message_type": 103,
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "msg_elements": [
            {
                "msg_idx": "REFIDX_bbb==",
                "message_type": 103,
                "content": "服务器几点维护？",
                "author": {"member_openid": "MEMBER2", "username": "Alex"},
            }
        ],
        "message_scene": {"source": "default", "ext": ["ref_msg_idx=REFIDX_bbb=="]},
    }
    run_async(ad2.translator._emit_group_message(data2))
    pack2 = [p for e, p in ad2.bus.events if e == "onebot.pack"][0]
    segs2 = pack2["message"]
    check("群引用生成 reply 段", segs2[0]["type"] == "reply")
    check(
        "reply 段附被引用者昵称与 openid",
        segs2[0]["data"].get("sender") == "Alex" and segs2[0]["data"].get("user_id") == "MEMBER2",
    )
    check("群引用正文保留", segs2[1]["type"] == "text" and segs2[1]["data"]["text"] == "收到，这就改")


def test_inbound_reference_blank_content() -> None:
    """纯引用（content 为空）：元素正文兜底，游戏侧不再显示为空。"""
    ad = make_adapter()
    data = {
        "id": "MSG_REF3",
        "group_openid": "GRPOPENID1",
        "content": " ",
        "message_type": 103,
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "msg_elements": [{"msg_idx": "REFIDX_ccc==", "content": "=== 消息 1 ===\n[消息内容] 今天的学习计划已完成"}],
        "message_scene": {"source": "default", "ext": ["ref_msg_idx=REFIDX_ccc=="]},
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check("纯引用 reply 段在前", segs[0]["type"] == "reply")
    check(
        "元素正文兜底 text 段",
        segs[1]["type"] == "text" and "今天的学习计划已完成" in segs[1]["data"]["text"],
    )
    check("raw_message 用元素正文兜底", "今天的学习计划已完成" in pack["raw_message"])


def test_inbound_chat_record_forward() -> None:
    """聊天记录（message_type=102）：转 OneBot forward 段（合并转发）。"""
    ad = make_adapter()
    data = {
        "id": "MSG_FWD1",
        "group_openid": "GRPOPENID1",
        "content": " ",
        "message_type": 102,
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "msg_elements": [{"msg_idx": "REFIDX_ddd==", "content": "=== 消息 1 ===\n[消息内容] 合并的聊天记录"}],
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    check("聊天记录转 forward 段", segs and segs[0]["type"] == "forward")
    check("forward 段 id", segs[0]["data"].get("id") == "REFIDX_ddd==")
    check("聊天记录正文兜底", segs[1]["type"] == "text" and "合并的聊天记录" in segs[1]["data"]["text"])


def test_inbound_mentions_field() -> None:
    """mentions 数组（2026-09 载荷）：补昵称 + 补齐 content 已剥离的 @。"""
    ad = make_adapter()
    # 场景1：content 无内联标记（新载荷把 @ 剥离到 mentions）
    data = {
        "id": "MSG_MEN1",
        "group_openid": "GRPOPENID1",
        "content": "晚上一起玩",
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "mentions": [{"member_openid": "MEMBER2", "username": "Alex"}],
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    ats = [s for s in pack["message"] if s["type"] == "at"]
    check("mentions 补齐 at 段", len(ats) == 1 and ats[0]["data"]["qq"] == "MEMBER2")
    check("at 段带昵称", ats[0]["data"].get("nickname") == "Alex")

    # 场景2：content 仍含旧内联标记 → 就地补昵称且不重复
    ad2 = make_adapter()
    data2 = {
        "id": "MSG_MEN2",
        "group_openid": "GRPOPENID1",
        "content": "<@!MEMBER2> 看看这个",
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "mentions": [{"member_openid": "MEMBER2", "username": "Alex"}],
    }
    run_async(ad2.translator._emit_group_message(data2))
    pack2 = [p for e, p in ad2.bus.events if e == "onebot.pack"][0]
    ats2 = [s for s in pack2["message"] if s["type"] == "at"]
    check("内联 at 不重复", len(ats2) == 1)
    check("内联 at 补昵称", ats2[0]["data"].get("nickname") == "Alex")


def test_inbound_voice_asr() -> None:
    """语音附件（2026-09 载荷）：WAV 直链与 ASR 识别文本。"""
    ad = make_adapter()
    data = {
        "id": "MSG_VOICE1",
        "group_openid": "GRPOPENID1",
        "content": "听我说",
        "author": {"member_openid": "MEMBER1", "username": "Steve"},
        "attachments": [
            {
                "content_type": "voice",
                "filename": "voice.silk",
                "url": "https://dl.example.com/voice.silk",
                "voice_wav_url": "https://dl.example.com/voice.wav",
                "asr_refer_text": "帮我把这个箱子搬到门口",
            }
        ],
    }
    run_async(ad.translator._emit_group_message(data))
    pack = [p for e, p in ad.bus.events if e == "onebot.pack"][0]
    segs = pack["message"]
    record = [s for s in segs if s["type"] == "record"]
    check("语音转 record 段", len(record) == 1)
    check("record 段附 WAV 直链", record[0]["data"].get("wav_url") == "https://dl.example.com/voice.wav")
    check("record 段 url 保留原链", record[0]["data"].get("url") == "https://dl.example.com/voice.silk")
    texts = [s for s in segs if s["type"] == "text"]
    check(
        "ASR 识别文本随段附送",
        any("帮我把这个箱子搬到门口" in s["data"]["text"] for s in texts),
    )


def test_delete_msg_private() -> None:
    """delete_msg 单聊路径：官方 2026-07 起支持撤回机器人发给用户的消息。"""
    ad = make_adapter()
    calls: list[tuple[str, str]] = []

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path))
        return {}

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        # 单聊消息：入站记录归属后撤回 → /v2/users/{openid}/messages/{id}
        data = {
            "id": "MSG_DEL1",
            "content": "你好",
            "author": {"user_openid": "USEROPEN9", "username": "Alex"},
        }
        run_async(ad.translator._emit_c2c_message(data))
        results: list[Any] = []
        ad.delete_msg("MSG_DEL1", results.append)
        for _ in range(50):
            if results:
                break
            time.sleep(0.02)
        check("单聊撤回成功回调", results and results[0].get("ok") is True)
        check(
            "单聊撤回走 users 路径",
            calls and calls[0] == ("DELETE", "/v2/users/USEROPEN9/messages/MSG_DEL1"),
        )
        # 群聊路径回归
        calls.clear()
        ad.remember_msg_scope("MSG_DEL2", "group", "GRPOPENID1")
        ad.delete_msg("MSG_DEL2", lambda _: None)
        for _ in range(50):
            if calls:
                break
            time.sleep(0.02)
        check(
            "群聊撤回仍走 groups 路径",
            calls and calls[0] == ("DELETE", "/v2/groups/GRPOPENID1/messages/MSG_DEL2"),
        )
    finally:
        loop.call_soon_threadsafe(loop.stop())


def main() -> int:
    tests = [
        test_inbound_group_message,
        test_inbound_c2c_message,
        test_inbound_attachments,
        test_inbound_mention_position,
        test_passive_seq,
        test_passive_pool,
        test_event_id_credential,
        test_biz_code,
        test_post_message_matrix,
        test_active_stack,
        test_extract_payload,
        test_mention_markdown_body,
        test_at_marker_converter,
        test_inbound_qqbot_at,
        test_upload_media_body,
        test_notice_events,
        test_full_event_dispatch,
        test_extra_intents,
        test_local_fallbacks,
        test_connections_validation,
        test_hub_dual_domain_routing,
        test_whitelist_dual_store,
        test_set_group_ban_bodies,
        test_set_group_ban_batch_limit,
        test_call_action_dispatch,
        test_member_and_blacklist_actions,
        test_subscribe_message_status_event,
        test_get_group_info_official_fallback,
        test_inbound_reference_reply,
        test_inbound_reference_blank_content,
        test_inbound_chat_record_forward,
        test_inbound_mentions_field,
        test_inbound_voice_asr,
        test_delete_msg_private,
    ]
    for fn in tests:
        print(f"\n== {fn.__name__} ==")
        try:
            fn()
        except AssertionError:
            # check 失败已抛 AssertionError 并打印详情；吞掉以继续跑完其余
            # 用例，最终仍以 FAILED 非空 → 返回码 1 结束（手动运行语义保留）
            pass
    print(f"\n{'=' * 46}\nQQOfficial 测试: {len(PASSED)} 通过, {len(FAILED)} 失败")
    if FAILED:
        print("失败项:", ", ".join(FAILED))
    return 1 if FAILED else 0


def _start_bg_loop() -> tuple[Any, Any]:
    """后台线程运行事件循环，供 _run_official_api 提交协程。返回 (loop, thread)。"""
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    return loop, t


def test_set_group_ban_bodies() -> None:
    """禁言 body 构造：add / del（duration=0 解禁）/ 超 30 天截断 / 负数拒绝。"""
    ad = make_adapter()
    calls: list[tuple[str, str, Any]] = []

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path, body))
        return {}

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        results: list[Any] = []
        ad.set_group_ban("GRP1", "MEM1", 600, results.append)
        for _ in range(50):
            if results:
                break
            time.sleep(0.02)
        check("ban.add 调用一次", len(calls) == 1)
        method, path, body = calls[0]
        check("ban.add 方法+路径", method == "POST" and path == "/v2/groups/GRP1/restrict_chat_setting")
        m = (body or {}).get("members", [{}])[0]
        check("ban.add op", m.get("op") == "add" and m.get("member_openid") == "MEM1")
        check("ban.add 到期格式", bool(m.get("mute_expire_at")) and "+08:00" in m.get("mute_expire_at", ""))

        calls.clear()
        results.clear()
        ad.set_group_ban("GRP1", "MEM1", 0, results.append)
        for _ in range(50):
            if results:
                break
            time.sleep(0.02)
        m = (calls[0][2] or {}).get("members", [{}])[0]
        check("ban.del 解禁", m.get("op") == "del" and m.get("mute_expire_at") == "")

        calls.clear()
        results.clear()
        ad.set_group_ban("GRP1", "MEM1", 40 * 86400, results.append)
        for _ in range(50):
            if results:
                break
            time.sleep(0.02)
        check("ban 超30天仍执行", len(calls) == 1)

        calls.clear()
        results.clear()
        ad.set_group_ban("GRP1", "MEM1", -5, results.append)
        check("ban 负数拒绝且不调 API", len(calls) == 0 and results == [None])
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_set_group_ban_batch_limit() -> None:
    """批量禁言：>10 人截断为前 10 人。"""
    ad = make_adapter()
    calls: list[Any] = []

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        calls.append(body)
        return {}

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        ad.set_group_ban_batch("GRP1", [f"M{i}" for i in range(13)], 60, lambda _: None)
        for _ in range(50):
            if calls:
                break
            time.sleep(0.02)
        members = (calls[0] or {}).get("members", [])
        check("批量截断为10人", len(members) == 10 and members[0]["member_openid"] == "M0")
    finally:
        loop.call_soon_threadsafe(loop.stop())


def test_call_action_dispatch() -> None:
    """call_action 分发：标准/扩展 action 转发官方端点，未知 action 降级回调 None。"""
    import threading as _threading_local  # noqa: F401  # 确保已导入

    ad = make_adapter()
    calls: list[tuple[str, str, Any]] = []

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path, body))
        if path.endswith("/info"):
            return {"group_openid": "GRP1", "group_name": "测试群", "group_member_num": 42}
        return {}

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        # 未知 action → 回调 None
        got: list[Any] = []
        ad.call_action("does_not_exist", {"x": 1}, got.append)
        check("未知 action 回调 None", got == [None])
        # set_group_kick → 官方 batch_remove_members（内邀白名单端点）
        calls.clear()
        kicked: list[Any] = []
        ad.call_action(
            "set_group_kick",
            {"group_id": "GRP1", "user_id": "MEM1", "reject_add_request": True},
            kicked.append,
        )
        for _ in range(50):
            if kicked:
                break
            time.sleep(0.02)
        check(
            "set_group_kick 端点",
            any(p == "/v2/groups/GRP1/batch_remove_members" for _, p, _ in calls),
        )
        kick_body = next((b for _, p, b in calls if p.endswith("batch_remove_members")), {})
        check(
            "set_group_kick body（拉黑映射）",
            kick_body.get("member_openids") == ["MEM1"]
            and kick_body.get("add_to_member_blacklist") is True,
        )
        # get_group_info → 官方端点优先
        info: list[Any] = []
        ad.call_action("get_group_info", {"group_id": "GRP1"}, info.append)
        for _ in range(50):
            if info:
                break
            time.sleep(0.02)
        check("get_group_info 走官方端点", any(p.endswith("/GRP1/info") for _, p, _ in calls))
        check(
            "get_group_info 官方字段",
            info and info[0].get("group_name") == "测试群" and info[0].get("member_count") == 42,
        )
        # get_group_restrict_chat_setting 扩展查询
        calls.clear()
        ad.call_action("get_group_restrict_chat_setting", {"group_id": "GRP1"}, lambda _: None)
        for _ in range(50):
            if calls:
                break
            time.sleep(0.02)
        check(
            "restrict_chat_setting 查询",
            calls and calls[0][1] == "/v2/groups/GRP1/restrict_chat_setting" and calls[0][0] == "GET",
        )
    finally:
        loop.call_soon_threadsafe(loop.stop())


def test_member_and_blacklist_actions() -> None:
    """群成员/黑名单动作（官方内邀白名单接口组）：端点、body、分页聚合、分批。"""
    ad = make_adapter()
    calls: list[tuple[str, str, Any]] = []

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        calls.append((method, path, body))
        if path.endswith("/members/MEM1"):
            return {
                "member_openid": "MEM1", "username": "阳光小助手",
                "member_role": "admin", "bot": False,
                "joined_at": "2025-08-20T09:15:00+08:00", "union_openid": "UNION1",
            }
        if path.endswith("/members") and method == "GET":
            cur = str((body or {}).get("cursor") or "")
            # 两页：第一页 2 人带 next_cursor，第二页 1 人收尾
            if cur == "PAGE2":
                return {"members": [{"member_openid": "M3"}], "next_cursor": ""}
            return {
                "members": [{"member_openid": "M1"}, {"member_openid": "M2"}],
                "next_cursor": "PAGE2",
            }
        if path.endswith("/member_blacklist") and method == "GET":
            return {"users": [{"member_openid": "B1"}], "next_cursor": ""}
        return {}

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        # 成员信息：OneBot 风格映射 + raw 保留
        got_info: list[Any] = []
        ad.get_group_member_info("GRP1", "MEM1", got_info.append)
        for _ in range(50):
            if got_info:
                break
            time.sleep(0.02)
        mi = got_info[0] if got_info else {}
        check(
            "成员信息映射",
            mi.get("user_id") == "MEM1" and mi.get("nickname") == "阳光小助手"
            and mi.get("role") == "admin" and mi.get("is_bot") is False,
        )
        check("成员信息保留 raw", mi.get("raw", {}).get("union_openid") == "UNION1")

        # 成员列表：不传 cursor 自动翻页聚合两页
        got_list: list[Any] = []
        ad.get_group_member_list("GRP1", "", got_list.append)
        for _ in range(50):
            if got_list:
                break
            time.sleep(0.02)
        check(
            "成员列表翻页聚合",
            got_list and [m.get("member_openid") for m in got_list[0]] == ["M1", "M2", "M3"],
            str(got_list),
        )

        # 成员列表：传 cursor 单页（返回官方原始结构）
        calls.clear()
        got_page: list[Any] = []
        ad.get_group_member_list("GRP1", "PAGE2", got_page.append)
        for _ in range(50):
            if got_page:
                break
            time.sleep(0.02)
        check(
            "成员列表 cursor 单页",
            got_page and isinstance(got_page[0], dict) and "next_cursor" in got_page[0],
        )

        # 黑名单查询：聚合
        got_bl: list[Any] = []
        ad.get_group_blacklist("GRP1", "", got_bl.append)
        for _ in range(50):
            if got_bl:
                break
            time.sleep(0.02)
        check(
            "黑名单查询聚合",
            got_bl and got_bl[0] == [{"member_openid": "B1"}],
        )

        # 黑名单操作：25 人自动分 2 批（官方单批限 20）
        calls.clear()
        ad.set_group_blacklist("GRP1", [f"B{i}" for i in range(25)], True, lambda _: None)
        for _ in range(50):
            if len(calls) >= 2:
                break
            time.sleep(0.02)
        bl_calls = [c for c in calls if c[1].endswith("/member_blacklist")]
        check("黑名单分批 2 次", len(bl_calls) == 2, str(calls))
        if len(bl_calls) == 2:
            check(
                "黑名单批次切分 20+5",
                len(bl_calls[0][2].get("member_openids")) == 20
                and len(bl_calls[1][2].get("member_openids")) == 5
                and bl_calls[0][2].get("op") == "add",
            )

        # 黑名单移出：op=del
        calls.clear()
        ad.set_group_blacklist("GRP1", ["B9"], False, lambda _: None)
        for _ in range(50):
            if calls:
                break
            time.sleep(0.02)
        check(
            "黑名单 del op",
            calls and calls[0][2].get("op") == "del" and calls[0][2].get("member_openids") == ["B9"],
        )

        # 空参数拒绝且不调 API
        calls.clear()
        noop: list[Any] = []
        ad.set_group_blacklist("GRP1", [], True, noop.append)
        ad.set_group_kick("", "MEM1", False, noop.append)
        ad.get_group_member_list("", "", noop.append)
        check("空参数拒绝且不调 API", calls == [] and noop == [None, None, None])
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_subscribe_message_status_event() -> None:
    """SUBSCRIBE_MESSAGE_STATUS：已枚举的 raw 转发事件（不再走 unknown 兜底）。"""
    from endstone_lumenbridge.onebot.qqofficial.constants import OFFICIAL_RAW_EVENTS

    check(
        "SUBSCRIBE_MESSAGE_STATUS 已枚举",
        "SUBSCRIBE_MESSAGE_STATUS" in OFFICIAL_RAW_EVENTS,
    )
    # 事件分发层：枚举事件走 _emit_official_raw（notice.subscribe_message_status）
    ad = make_adapter()
    before = len(PASSED) + len(FAILED)  # noqa: F841 —— 快照计数仅用于日志定位

    async def dispatch() -> None:
        await ad.translator.on_dispatch({
            "t": "SUBSCRIBE_MESSAGE_STATUS",
            "d": {
                "openid": "USER1",
                "result": [
                    {"template_id": 10001, "op": 1, "subscribe_id": "SUB1",
                     "subscribe_ts": 1784276820, "update_ts": 1784276820}
                ],
            },
        })

    emitted = run_async(dispatch())
    # 翻译层 emit 事件名为 onebot.pack，由分发器拆包后广播为 notice.subscribe_message_status
    packs = [p for e, p in ad.bus.events
             if p.get("notice_type") == "subscribe_message_status"]
    check(
        "事件原样 raw 转发",
        bool(packs) and packs[0].get("user_id") == "USER1"
        and packs[0].get("official_event") == "SUBSCRIBE_MESSAGE_STATUS",
        str(ad.bus.events[-3:]),
    )


def test_get_group_info_official_fallback() -> None:
    """get_group_info 官方端点失败（白名单限制）时回退本地兜底。"""
    ad = make_adapter(groups=["GRP1"])

    async def fake_api(method: str, path: str, body: Any = None) -> Any:
        raise RuntimeError("whitelist denied")

    ad._api_request = fake_api  # type: ignore[method-assign]
    loop, _t = _start_bg_loop()
    try:
        ad._loop = loop
        info: list[Any] = []
        ad.call_action("get_group_info", {"group_id": "GRP1"}, info.append)
        for _ in range(50):
            if info:
                break
            time.sleep(0.02)
        check(
            "官方失败回退本地",
            info and info[0].get("group_id") == "GRP1" and info[0].get("member_count") == 0,
        )
    finally:
        loop.call_soon_threadsafe(loop.stop())


class OfficialDocAlignmentTests(unittest.TestCase):
    """QQ 官方文档对齐：被动回复窗口与次数（bot.q.qq.com 发送消息页）。

    - 群聊被动消息有效期 5 分钟、每条消息最多回复 5 次；
    - 单聊被动消息有效期 60 分钟、最多回复 4 次（2026/01/10 由 5 次调整为 4 次）；
    - msg_seq 不填默认 1：序号从 1 起、相同 (msg_id, msg_seq) 重复发送失败。
    """

    def test_passive_limits_match_official(self) -> None:
        from endstone_lumenbridge.onebot.qqofficial.constants import (
            PASSIVE_MAX_SEQ_C2C,
            PASSIVE_MAX_SEQ_GROUP,
            PASSIVE_WINDOW_C2C,
            PASSIVE_WINDOW_GROUP,
        )

        # 官方 2026-11-17：群聊 60 分钟 / 50 次（管理员身份）；单聊 60 分钟 / 4 次
        assert PASSIVE_MAX_SEQ_GROUP == 50
        assert PASSIVE_MAX_SEQ_C2C == 4
        # 本地窗口略短于官方上限，留安全余量（59min / 55min）
        assert PASSIVE_WINDOW_GROUP < 60 * 60
        assert PASSIVE_WINDOW_C2C < 60 * 60

    def test_msg_seq_starts_at_one_and_exhausts(self) -> None:
        from endstone_lumenbridge.onebot.qqofficial.credentials import CredentialsStore

        cs = CredentialsStore()
        cs.cache_passive("g", "mid", window=60, max_seq=5)
        seqs = [cs.take_passive("g") for _ in range(5)]
        assert [s[1] for s in seqs] == [1, 2, 3, 4, 5]
        assert cs.take_passive("g") is None


class ResumeReplayDedupTests(unittest.TestCase):
    """网关 Resume 重放已处理 seq 必须丢弃，防消息重复下发。"""

    def test_replayed_dispatch_filtered_by_seq(self) -> None:
        ad = make_adapter(adapter_id="qo_dedup", adapter_name="dedup")
        dispatched: list[int] = []

        async def fake_dispatch(msg: dict) -> None:
            dispatched.append(msg["s"])

        ad.translator.on_dispatch = fake_dispatch  # type: ignore[method-assign]

        def feed(seq: int) -> None:
            raw = json.dumps({"op": 0, "s": seq, "t": "GROUP_MESSAGE_CREATE", "d": {}})
            run_async(ad._on_gateway_message(raw))

        feed(1)
        feed(2)
        feed(3)
        self.assertEqual(dispatched, [1, 2, 3])
        feed(2)
        feed(1)
        self.assertEqual(dispatched, [1, 2, 3])
        feed(4)
        self.assertEqual(dispatched, [1, 2, 3, 4])

    def test_invalid_session_resets_seq(self) -> None:
        ad = make_adapter(adapter_id="qo_reset", adapter_name="reset")
        ad._last_seq = 42
        ad._session_id = "sess"

        # op=OP_INVALID_SESSION(9)：会话失效，seq 归零后重连走全新 Identify
        ad._last_seq = 42
        raw = json.dumps({"op": 9, "d": {}})
        result = run_async(ad._on_gateway_message(raw))
        self.assertTrue(result)
        self.assertEqual(ad._last_seq, 0)
        self.assertEqual(ad._session_id, "")


class MsgIdExpiredTests(unittest.TestCase):
    """msg_id 过期（40034005）：剥离凭据改走主动通道并清理池条目。"""

    def test_purge_passive_removes_entry(self) -> None:
        from endstone_lumenbridge.onebot.qqofficial.constants import PASSIVE_MAX_SEQ_GROUP
        from endstone_lumenbridge.onebot.qqofficial.credentials import CredentialsStore

        store = CredentialsStore()
        store.cache_passive("T1", "m1", window=60.0)
        store.cache_passive("T1", "m2", window=60.0)

        store.purge_passive("T1", "m1")
        ids = set()
        for _ in range(PASSIVE_MAX_SEQ_GROUP):
            entry = store.take_passive("T1")
            if entry:
                ids.add(entry[0])
        self.assertEqual(ids, {"m2"})

        # 清空后池条目整体移除
        store.purge_passive("T1", "m2")
        self.assertIsNone(store.take_passive("T1"))
        self.assertNotIn("T1", store.passive)

    def test_sender_expired_msg_id_retries_without_credential(self) -> None:
        from endstone_lumenbridge.onebot.qqofficial.credentials import CredentialsStore
        from endstone_lumenbridge.onebot.qqofficial.sender import MessageSender
        from endstone_lumenbridge.onebot.qqofficial.utils import ApiHTTPError

        store = CredentialsStore()
        store.cache_passive("T1", "m1", window=60.0)

        requests: list[dict] = []

        class FakeAdapter:
            logger = FakeLogger()
            credentials = store
            suppress_connection_log = True

            def _retry_params(self):
                return (3, 0.0, 0.0)

            def remember_msg_scope(self, message_id, kind, target) -> None:
                pass

            async def _api_request(self, method: str, path: str, body: dict) -> dict:
                requests.append(dict(body))
                if len(requests) == 1:
                    # 首次：官方判定 msg_id 已过期
                    raise ApiHTTPError(400, '{"code":40034005}')
                return {"id": "OK"}

        sender = MessageSender(FakeAdapter())
        body = {"msg_type": 0, "content": "hi", "msg_id": "m1", "msg_seq": 1}
        result = run_async(sender.post_message("group", "T1", body, False))

        self.assertEqual(result, "ok")
        # 第二次请求必须已剥离过期凭据字段（改走主动通道）
        self.assertIn("msg_id", requests[0])
        self.assertNotIn("msg_id", requests[1])
        self.assertNotIn("msg_seq", requests[1])
        # 池中过期凭据必须被清理，后续消息不再反复取到
        self.assertIsNone(store.take_passive("T1"))

    def test_session_reset_codes_constants(self) -> None:
        from endstone_lumenbridge.onebot.qqofficial.constants import (
            AUTH_FAIL_CODES,
            SESSION_RESET_CODES,
        )

        # 会话失效（需全新 Identify）：4006 seq 无效 / 4009 会话过期 /
        # 9001 心跳超时 / 9005 服务端强制断开
        for code in (4006, 4009, 9001, 9005):
            self.assertIn(code, SESSION_RESET_CODES, f"missing reset code {code}")
        # 4004 鉴权失败：需重取 token，与会话重置集区分
        self.assertIn(4004, AUTH_FAIL_CODES)
        # 可 Resume 的常规重连码不得误入重置集（否则每次断线都丢会话）
        for code in (4000, 4001, 4003, 4007):
            self.assertNotIn(code, SESSION_RESET_CODES)


def test_qr_bind_crypto() -> None:
    """扫码绑定 AES-256-GCM 解密：NIST 测试向量 + 篡改拒绝 + 密钥与链接生成。"""
    from endstone_lumenbridge.onebot.qqofficial_bind import (
        aes256_gcm_decrypt, generate_bind_key, connect_url,
    )

    # NIST GCM 测试向量（AES-256）：key=0^32, IV=0^12, 空 AAD
    key = bytes(32)
    nonce = bytes(12)
    plain = bytes(16)
    ct = bytes.fromhex("cea7403d4d606b6e074ec5d3baf39d18")
    tag = bytes.fromhex("d0d1c8a799996bf0265b98b5d48ab919")
    assert aes256_gcm_decrypt(key, nonce, ct, tag) == plain

    # 错误 tag 必须被校验拒绝
    try:
        aes256_gcm_decrypt(key, nonce, ct, bytes(16))
    except Exception:
        pass
    else:
        raise AssertionError("篡改 tag 必须被拒绝")

    bk = generate_bind_key()
    assert isinstance(bk, str) and len(bk) >= 40
    url = connect_url("task123")
    assert "task123" in url and url.startswith("http")


if __name__ == "__main__":
    sys.exit(main())
