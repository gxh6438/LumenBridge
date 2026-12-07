"""集群内部总线协议：JSON over WebSocket（复用内置 websockets 库）。

消息信封：``{"v": 1, "t": "hello", "d": {...}, "mid": "..."}``。
- v：协议版本（不匹配直接拒绝握手，防止老版本成员误解语义）
- t：消息类型（见下方常量）
- d：载荷
- mid：消息幂等 id（外发/扇出场景用事件 message_id，判重依据）
- seq：可选，事件扇出的单调序号（Phase 2.5 补发用；老成员不识别该字段
  也不受影响——decode 只校验形状，未知字段透传忽略）

类型总表（设计文档 §2.3 冻结命名，不得改名；Phase 2 追加 command 对）：

Member → Gateway:
    hello / heartbeat / outbound / verify_request / query / rpc_result /
    command_result
Gateway → Member:
    welcome / event / server_chat / verify_result / query_result /
    member_list / rpc_request / command / reject
"""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from typing import Any

# 协议版本：握手时双方必须一致，主版本升级即拒连
PROTOCOL_VERSION = 1

# 单条总线文本的建议截断上限（字符数）：对齐 QQ 群消息长度限制的保守值，
# 超出部分以省略号收尾（回执聚合 / 跨服注入等长文本统一走这里）
TEXT_LIMIT = 3500


def truncate_text(text: str, limit: int = TEXT_LIMIT) -> str:
    """超出 limit 的文本截断为 limit-1 字符 + 省略号；limit<=1 时硬截断。"""
    s = str(text)
    limit = int(limit)
    if limit <= 1:
        return s[:limit] if limit >= 0 else s
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"

# ---- Member → Gateway -----------------------------------------------------
MSG_HELLO = "hello"
MSG_HEARTBEAT = "heartbeat"
MSG_OUTBOUND = "outbound"
MSG_VERIFY_REQUEST = "verify_request"
MSG_QUERY = "query"
MSG_RPC_RESULT = "rpc_result"
# 命令回执：主服聚合多服结果后单条发群（§2.4 流 3）
MSG_COMMAND_RESULT = "command_result"

# ---- Gateway → Member ------------------------------------------------------
MSG_WELCOME = "welcome"
MSG_EVENT = "event"
MSG_SERVER_CHAT = "server_chat"
MSG_VERIFY_RESULT = "verify_result"
MSG_QUERY_RESULT = "query_result"
MSG_MEMBER_LIST = "member_list"
MSG_RPC_REQUEST = "rpc_request"
# 命令下发：{rid, kind(bind|unbind|exec), args, pack}，成员本地执行后经
# command_result（同 rid）回执；mid=rid 供成员二次幂等
MSG_COMMAND = "command"
MSG_REJECT = "reject"

# reject 载荷中的拒绝码
REJECT_BAD_TOKEN = "bad_token"
REJECT_VERSION = "version_mismatch"
REJECT_LOCKED = "locked"
REJECT_BAD_NAME = "bad_name"

# 握手等待超时（秒）：hello/welcome 必须在窗口内完成
HANDSHAKE_TIMEOUT = 10.0

# ---- RPC / query 通道安全基线（Phase 4a）--------------------------------------
# rid 关联的 pending 等待上限（秒）：超时按 reason=*_timeout 兜底并清理在途
RPC_PENDING_TIMEOUT = 10.0
# 网关聚合 xbox_lookup 时等待成员 rpc 回执的窗口（秒）
RPC_AGGREGATE_TIMEOUT = 2.0
# 单条 query / rpc 载荷的应用层大小上限（字节，JSON 编码后）
RPC_PAYLOAD_LIMIT = 256 * 1024
# 网关对单个成员的在途 rpc_request 上限（防慢成员占满发送队列）
RPC_PER_MEMBER_INFLIGHT = 4

# 能力位（hello.caps 协商）：成员声明自身支持的 rpc kind；网关只向声明
# 该能力的成员下发对应 rpc_request，未声明的在面板上显示灰态（Phase 4b）
CAP_XBOX_LOOKUP = "xbox_lookup"
# Phase 4b WebUI 集群管理台能力面：config=核心配置批量 / rules=正则规则
# （含 global 推送）/ whitelist=白名单聚合 / subplugin=子插件批量 /
# pip=包管理批量 / logs=日志合并流
CAP_CONFIG = "config"
CAP_RULES = "rules"
CAP_WHITELIST = "whitelist"
CAP_SUBPLUGIN = "subplugin"
CAP_PIP = "pip"
CAP_LOGS = "logs"
# 节点级治理：node.info.get（本节点连接/集群卡片脱敏快照）/
# node.cluster.update（窄白名单写：sync 等服务器级字段）
CAP_NODE = "node"
# 聊天屏蔽词库（v1.3 NodeScope）：chat_filter.get / set / import
CAP_CHAT_FILTER = "chat_filter"
# 当前成员实现的能力位全集（随功能迭代扩充；老版本成员不带 caps = 无能力）
MEMBER_CAPABILITIES = (
    CAP_XBOX_LOOKUP,
    CAP_CONFIG,
    CAP_RULES,
    CAP_WHITELIST,
    CAP_SUBPLUGIN,
    CAP_PIP,
    CAP_LOGS,
    CAP_NODE,
    CAP_CHAT_FILTER,
)


def payload_too_large(d: dict[str, Any], limit: int = RPC_PAYLOAD_LIMIT) -> bool:
    """载荷 JSON 编码后是否超过应用层上限（发送前 / 入站处理前统一口径）。"""
    try:
        return len(json.dumps(d, ensure_ascii=False).encode("utf-8")) > limit
    except (TypeError, ValueError):
        return True


class ProtocolError(ValueError):
    """消息不符合协议信封时抛出。"""


def encode(t: str, d: dict[str, Any] | None = None, mid: str | None = None,
           seq: int | None = None) -> str:
    """封装出一条总线消息（JSON 文本）。

    seq 为可选的事件单调序号（仅 event 扇出携带，供补发窗口过滤）。
    """
    if not isinstance(t, str) or not t:
        raise ProtocolError("消息类型 t 必须是非空字符串")
    if d is None:
        d = {}
    if not isinstance(d, dict):
        raise ProtocolError("载荷 d 必须是对象")
    msg: dict[str, Any] = {"v": PROTOCOL_VERSION, "t": t, "d": d}
    if mid is not None:
        msg["mid"] = str(mid)
    if seq is not None:
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ProtocolError("事件序号 seq 必须是整数")
        msg["seq"] = seq
    return json.dumps(msg, ensure_ascii=False)


def decode(raw: str | bytes) -> dict[str, Any]:
    """解析一条总线消息并校验信封，返回完整消息 dict。

    坏 JSON / 非对象 / 缺 v 或 t / 版本不为整数时抛 ProtocolError。
    版本号数值比较由握手逻辑处理（decode 只保证形状合法）。
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        msg = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise ProtocolError(f"消息不是合法 JSON: {e}") from e
    if not isinstance(msg, dict):
        raise ProtocolError("消息必须是 JSON 对象")
    if "v" not in msg or "t" not in msg:
        raise ProtocolError("消息缺少 v/t 信封字段")
    version = msg["v"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ProtocolError("协议版本 v 必须是整数")
    if not isinstance(msg["t"], str) or not msg["t"]:
        raise ProtocolError("消息类型 t 必须是非空字符串")
    d = msg.get("d")
    if d is not None and not isinstance(d, dict):
        raise ProtocolError("载荷 d 必须是对象")
    return msg


class DedupLRU:
    """mid 幂等判重表：容量上限内记录最近见过的 mid。

    Gateway 对 outbound 判重（同一事件只外发一次）、Member 对命令
    二次幂等（同 mid 重复到达不重复执行）均用它。线程安全。

    seen()：首次见到该 mid 返回 False 并记录；重复见到返回 True。
    """

    def __init__(self, capacity: int = 4096) -> None:
        if capacity < 1:
            raise ValueError("capacity 必须为正")
        self._capacity = capacity
        # OrderedDict 实现 O(1) LRU：满时弹最旧
        self._table: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def seen(self, mid: Any) -> bool:
        """mid 是否已出现过；首次调用会登记。"""
        key = str(mid)
        with self._lock:
            if key in self._table:
                self._table.move_to_end(key)
                return True
            self._table[key] = None
            if len(self._table) > self._capacity:
                self._table.popitem(last=False)
            return False

    def __len__(self) -> int:
        with self._lock:
            return len(self._table)
