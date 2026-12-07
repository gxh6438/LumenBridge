"""连接配置管理：适配器卡片列表的加载、校验与持久化（存储布局见 ConnectionManager）。

每个适配器拥有独立的身份（机器人 QQ / 管理员 / 主群）与群服互通设置。
多服集群（cluster 卡片）与 OneBot / QQ 官方机器人同级，也是一张连接卡片。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .i18n import t as _t

ADAPTER_TYPES = ("websocket", "qqofficial", "cluster")

ADAPTER_DEFAULT_NAMES = {
    "websocket": "OneBot",
    "qqofficial": "QQ 官方机器人",
    "cluster": "多服集群",
}


def _default_cluster() -> dict[str, Any]:
    """集群卡片字段（原 config.json cluster 段整体迁入；语义不变）。

    - role=standalone（默认）：单服，卡片其余字段不生效
    - gateway：主服，内部总线监听 listen；token 落盘 sha256（保存时自动转换）
    - member：附属服，仅连 gateway_url；token 存明文
    """
    return {
        # 适配器总开关：false = 等效 standalone（不连不监听不出选服页），
        # 配置保留可随时再开（保存即热重载）
        "enabled": True,
        "role": "standalone",
        # 本实例的集群内唯一标识（原顶层 server_name）
        "server_name": "",
        # gateway：内部总线监听地址 host:port
        "listen": "127.0.0.1:8790",
        # member：网关地址 ws:// 或 wss://
        "gateway_url": "",
        # 集群握手密钥：表单统一填明文，gateway 侧保存时自动转 sha256 落盘
        "token": "",
        # 心跳间隔（秒）
        "heartbeat_interval": 5,
        # 成员心跳超时（秒），gateway 侧生效
        "member_timeout": 30,
        # 跨服聊天（服 ↔ 服游戏内互通）
        "cross_server_chat": True,
        # 防爆破锁定：同 IP 连续 auth_max_failures 次握手失败锁定 auth_lock_seconds 秒
        "auth_max_failures": 5,
        "auth_lock_seconds": 600,
        # 事件补发（gateway 侧有界环形缓冲，at-least-once）
        "replay": True,
        "replay_buffer_size": 512,
        "replay_ttl": 60,
        # 成员断连降级提示（member 侧）
        "degrade_notify": True,
        # 成员 WebUI 治理：true=保留本服面板，false=彻底关闭面板（member 侧）
        "member_webui": True,
        # 群服互通（v1.2 从 QQ 适配器卡片迁入：服务器级设置，各节点自己的
        # cluster 卡片各存一份；QQ 收发统一走主服，此项归集群卡片语义更准）
        "sync": _default_sync(),
        # QQ 群路由（gateway 侧生效）：按来源服名指定消息发往哪些群。
        # by_server: {服名: [群号/openid]}；default_groups: 未列出的服的
        # 兜底目标。两者皆空 = 不路由（发往适配器配置的全部群，行为不变）
        "routing": {"default_groups": [], "by_server": {}},
    }


def _default_sync() -> dict[str, Any]:
    """单个适配器的群服互通默认配置。"""
    return {
        "chat_to_server_enable": True,
        "chat_to_group_enable": True,
        "join_to_group_enable": True,
        "leave_to_group_enable": True,
        "death_to_group_enable": True,
        "server_start_to_group": True,
        "server_stop_to_group": True,
        "text_format": "%s",
        "face_format": "[表情]",
        "image_format": "[图片]",
        "at_format": "@%s",
        "reply_format": "[回复]",
        "forward_format": "[合并转发]",
        "join_format": "[玩家] %s 进服",
        "leave_format": "[玩家] %s 退服",
        "death_format": "[死亡] %s",
        "chat_to_group_format": "[玩家] %s: %s",
        "chat_to_server_format": "[群聊] %s: %s",
        "server_start_format": "[服务器] 已启动",
        "server_stop_format": "[服务器] 已关闭",
        "max_message_length": 256,
    }


# 默认展示两张卡片：QQ 个人号（OneBot 直连）+ QQ 官方机器人（均未启用、未配置）
DEFAULT_ADAPTERS: list[dict[str, Any]] = [
    {
        "id": "ws_default",
        "type": "websocket",
        "name": "OneBot",
        "enabled": False,
        "ws_type": 0,
        "target": "",
        "listen_host": "0.0.0.0",
        "listen_port": 3002,
        "access_token": "",
        "bot_qq": 0,
        "admin_qq": [],
        "main_group": "",
        "sync": _default_sync(),
    },
    {
        "id": "qqofficial_default",
        "type": "qqofficial",
        "name": "QQ 官方机器人",
        "enabled": False,
        "app_id": "",
        "app_secret": "",
        "sandbox": False,
        # 静默连接/断连/凭据降级等高频运行日志（防刷屏，默认开）；关闭后打印全部便于排障
        "suppress_connection_log": True,
        # 连接间隔（毫秒）：两次网关连接尝试之间的最小等待时间，0 表示按指数退避自动重连
        "connect_interval": 60000,
        # 附加事件订阅位（按位或叠加到默认 Intents）：
        # 1<<0 频道变更 / 1<<1 频道成员 / 1<<3 语音房 / 1<<9 私域频道消息 /
        # 1<<10 表情表态 / 1<<24 群成员进退群 / 1<<26 互动 / 1<<27 审核 / 1<<28 论坛
        "extra_intents": 0,
        # 被动回复额度（官方 2026-11-17：群聊 60min/50 次，管理员身份）；
        # 非管理员身份官方仍限 5 次，超限由主动补发栈兜底
        "passive_group_max_seq": 50,
        "passive_group_window": 3540.0,
        "bot_qq": 0,
        "admin_qq": [],
        # QQ 官方适配器此处填 group_openid（逗号分隔字符串）
        "main_group": "",
        "sync": _default_sync(),
    },
    {
        "id": "cluster_default",
        "type": "cluster",
        "name": "多服集群",
        **_default_cluster(),
    },
]


# 全类型空白模板；深拷贝避免与 DEFAULT_ADAPTERS 共享内部引用
ADAPTER_TEMPLATES: dict[str, dict[str, Any]] = {
    a["type"]: copy.deepcopy(a) for a in DEFAULT_ADAPTERS
}


class ConnectionValidationError(ValueError):
    """连接配置不符合 schema 时抛出。"""


_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

# 集群 token / 服名校验（原 config.json cluster 段校验原样迁移，语义不变）
_CLUSTER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CLUSTER_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fa5]{1,32}$")


def _require_cluster_range(path: str, value: Any, low: float, high: float, unit: str = "") -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not low <= float(value) <= high:
        raise ConnectionValidationError(f"{path} 必须位于 {low} 至 {high} {unit}之间".rstrip())


def _validate_cluster_card(adapter: dict[str, Any]) -> None:
    """校验集群卡片（gateway/member 角色约束，§2.2 冻结 schema）。

    standalone 角色下其余字段一律不校验——单服用户零迁移、零行为变化。
    """
    role = str(adapter.get("role") or "standalone")
    if role not in ("standalone", "gateway", "member"):
        raise ConnectionValidationError("cluster.role 只能为 standalone、gateway 或 member")
    enabled = adapter.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ConnectionValidationError("cluster.enabled 只能为布尔值")
    server_name = str(adapter.get("server_name") or "").strip()
    if server_name and not _CLUSTER_SERVER_NAME_RE.match(server_name):
        raise ConnectionValidationError(
            "集群服名只能为 1-32 位字母/数字/下划线/连字符/中文（不含空格）"
        )
    if role == "standalone":
        return
    if not server_name:
        raise ConnectionValidationError(
            "集群模式（role != standalone）必须配置集群服名作为集群内唯一标识"
        )

    heartbeat = adapter.get("heartbeat_interval", 5)
    _require_cluster_range("cluster.heartbeat_interval", heartbeat, 1, 300, "秒")
    timeout = adapter.get("member_timeout", 30)
    if float(timeout) < 3.0 * float(heartbeat):
        raise ConnectionValidationError(
            "member_timeout 至少为 3 倍心跳间隔（防单次丢包即误判离线）"
        )
    _require_cluster_range("cluster.member_timeout", timeout, 3, 1800, "秒")
    _require_cluster_range("cluster.auth_max_failures", adapter.get("auth_max_failures", 5), 1, 1000, "次")
    _require_cluster_range("cluster.auth_lock_seconds", adapter.get("auth_lock_seconds", 600), 5, 86400, "秒")
    # 补发与降级提示（replay_buffer_size=0 为合法关闭态）
    _require_cluster_range("cluster.replay_buffer_size", adapter.get("replay_buffer_size", 512), 0, 10000, "条")
    _require_cluster_range("cluster.replay_ttl", adapter.get("replay_ttl", 60), 5, 600, "秒")

    token = str(adapter.get("token") or "")
    if role == "gateway":
        listen = str(adapter.get("listen") or "").strip()
        host, _, port_text = listen.rpartition(":")
        if not host or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ConnectionValidationError(
                "listen 必须是合法的 host:port 监听地址（如 127.0.0.1:8790）"
            )
        # 允许空值（分步配置）；非空经归一化必为 64 位 hex，此校验仅拦异常值
        if token and not _CLUSTER_SHA256_RE.match(token):
            raise ConnectionValidationError(
                "token 在 gateway 角色下自动存 sha256：请填明文（保存时自动转换）或 64 位十六进制哈希"
            )
        # 群路由：仅做形状校验（群号/openid 混排，语义由出站路由解析）
        routing = adapter.get("routing")
        if routing is not None:
            if not isinstance(routing, dict):
                raise ConnectionValidationError("cluster.routing 必须是对象")
            by_server = routing.get("by_server", {})
            if not isinstance(by_server, dict):
                raise ConnectionValidationError("cluster.routing.by_server 必须是对象（服名 → 群列表）")
            for sname, groups in by_server.items():
                if not isinstance(sname, str) or not sname.strip():
                    raise ConnectionValidationError("cluster.routing.by_server 的服名必须是非空字符串")
                if not isinstance(groups, list) or len(groups) > 100:
                    raise ConnectionValidationError(
                        f"cluster.routing.by_server[{sname}] 必须是最多 100 个群的列表"
                    )
            default_groups = routing.get("default_groups", [])
            if not isinstance(default_groups, list) or len(default_groups) > 100:
                raise ConnectionValidationError("cluster.routing.default_groups 必须是最多 100 个群的列表")
    else:  # member
        url = str(adapter.get("gateway_url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
            raise ConnectionValidationError("gateway_url 必须是有效的 ws:// 或 wss:// 地址")
        # token 空值放行（分步配置）；非空不限长度（握手按 sha256 比对）


def _normalize_cluster_token(adapter: dict[str, Any]) -> bool:
    """gateway 角色下把明文 token 自动转为 sha256 落盘（member 存明文不变）。

    表单与手改文件统一体验：token 字段永远填明文，gateway 侧自动哈希、
    明文不落盘不写日志。返回是否发生改写。
    """
    if str(adapter.get("type") or "") != "cluster":
        return False
    if str(adapter.get("role") or "standalone") != "gateway":
        return False
    token = str(adapter.get("token") or "")
    if not token or _CLUSTER_SHA256_RE.match(token):
        return False
    adapter["token"] = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return True


def _norm_id_list(value: Any) -> list[Any]:
    """把 int / csv 字符串 / 列表统一为列表（元素保持原样，交由上层解析）。"""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value] if value not in (None, "") else []


def _validate_adapter(adapter: dict[str, Any]) -> None:
    """校验完整的适配器配置对象。"""
    if not isinstance(adapter, dict):
        raise ConnectionValidationError("adapter 必须是对象")

    def _get(key: str, default: Any) -> Any:
        return adapter[key] if key in adapter else default

    if _get("type", "") not in ADAPTER_TYPES:
        raise ConnectionValidationError("adapter.type 只能为 websocket、qqofficial 或 cluster")

    adapter_type = str(_get("type", ""))

    # 集群卡片：走专属校验（无 bot_qq/群/管理员/sync 等通用字段）
    if adapter_type == "cluster":
        _validate_cluster_card(adapter)
        return

    # qqofficial 专属字段：AppID / AppSecret / 沙箱开关
    app_id = str(_get("app_id", "")).strip()
    if not re.fullmatch(r"[0-9A-Za-z]{0,32}", app_id):
        raise ConnectionValidationError("adapter.app_id 只能是不超过 32 位的字母数字")

    secret = _get("app_secret", "")
    if not isinstance(secret, str) or not (0 <= len(secret) <= 128):
        raise ConnectionValidationError("adapter.app_secret 必须是长度不超过 128 的字符串")

    if type(_get("sandbox", False)) is not bool:
        raise ConnectionValidationError("adapter.sandbox 必须是布尔值")

    # qqofficial 专属字段：连接间隔（毫秒）
    interval = _get("connect_interval", 60000)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
            or not 0 <= float(interval) <= 86400000:
        raise ConnectionValidationError("adapter.connect_interval 必须是 0 至 86400000 之间的毫秒数")

    # qqofficial 专属：附加事件订阅位（按位或叠加到默认 Intents；非法位会导致网关拒连）
    intents = _get("extra_intents", 0)
    if isinstance(intents, bool) or not isinstance(intents, int) \
            or not 0 <= intents <= (1 << 31) - 1:
        raise ConnectionValidationError("adapter.extra_intents 必须是 0 至 2^31-1 之间的整数")

    # qqofficial 专属：被动回复额度（2026-11-17 规则：群聊 60min/50 次，管理员身份）。
    # 次数与窗口可调（默认留余量防边界失效）；非管理员身份官方仍限 5 次，超限由补发栈兜底
    max_seq = _get("passive_group_max_seq", 50)
    if isinstance(max_seq, bool) or not isinstance(max_seq, int) or not 1 <= max_seq <= 200:
        raise ConnectionValidationError("adapter.passive_group_max_seq 必须是 1 至 200 之间的整数")
    window = _get("passive_group_window", 3540.0)
    if isinstance(window, bool) or not isinstance(window, (int, float)) \
            or not 60.0 <= float(window) <= 3600.0:
        raise ConnectionValidationError("adapter.passive_group_window 必须是 60 至 3600 之间的秒数")

    name = str(_get("name", "")).strip()
    if not name or len(name) > 64:
        raise ConnectionValidationError("adapter.name 必须是 1 至 64 个字符")

    if type(_get("enabled", False)) is not bool:
        raise ConnectionValidationError("adapter.enabled 必须是布尔值")

    # WebSocket 五项仅 websocket 适用（qqofficial 走网关鉴权，多余键 load 时剔除）
    if adapter_type == "websocket":
        ws = _get("ws_type", 0)
        # bool 是 int 子类：True/False 会通过 in (0,1) 检查，须显式排除
        if isinstance(ws, bool) or ws not in (0, 1):
            raise ConnectionValidationError("adapter.ws_type 只能为 0（正向）或 1（反向）")

        # target：反向 WS 时必填且必须是 ws:// 或 wss://
        target = str(_get("target", "") or "").strip()
        if target:
            parsed = urlparse(target)
            if parsed.scheme not in {"ws", "wss"} or not parsed.netloc:
                raise ConnectionValidationError("adapter.target 必须是有效的 ws:// 或 wss:// 地址")

        host = str(_get("listen_host", "")).strip()
        if not host or "://" in host:
            raise ConnectionValidationError("adapter.listen_host 必须是有效监听地址")

        port = _get("listen_port", 0)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ConnectionValidationError("adapter.listen_port 必须位于 1 至 65535 之间")

        token = _get("access_token", "")
        if not isinstance(token, str) or len(token) > 4096:
            raise ConnectionValidationError("adapter.access_token 必须是长度不超过 4096 的字符串")

    qq = _get("bot_qq", 0)
    if isinstance(qq, bool) or not isinstance(qq, int) or not 0 <= qq <= 999999999999999:
        raise ConnectionValidationError("adapter.bot_qq 必须是非负整数")

    # qqofficial 的 main_group / admin_qq 是 openid 字符串（字母数字），仅做字符集校验
    qq_official = adapter_type == "qqofficial"
    for key in ("admin_qq", "main_group"):
        items = _norm_id_list(_get(key, []))
        if len(items) > 100:
            raise ConnectionValidationError(f"adapter.{key} 最多包含 100 个号码")
        if qq_official:
            for item in items:
                if isinstance(item, bool) or not re.fullmatch(
                    r"[0-9A-Za-z_-]{4,64}", str(item).strip()
                ):
                    raise ConnectionValidationError(
                        f"adapter.{key} 中包含无效的 openid"
                    )
            continue
        for item in items:
            if isinstance(item, bool):
                raise ConnectionValidationError(f"adapter.{key} 中不能包含布尔值")
            try:
                number = int(str(item).strip())
            except (TypeError, ValueError) as exc:
                raise ConnectionValidationError(f"adapter.{key} 中包含无效号码") from exc
            if number <= 0 or number > 999999999999999:
                raise ConnectionValidationError(f"adapter.{key} 中包含超出范围的号码")

    sync = _get("sync", {})
    if not isinstance(sync, dict):
        raise ConnectionValidationError("adapter.sync 必须是对象")
    merged = copy.deepcopy(_default_sync())
    for key, value in sync.items():
        if key not in merged:
            raise ConnectionValidationError(f"adapter.sync 不支持的配置项：{key}")
        expected = merged[key]
        if isinstance(expected, bool) and type(value) is not bool:
            raise ConnectionValidationError(f"adapter.sync.{key} 必须是布尔值")
        if isinstance(expected, int) and not isinstance(expected, bool):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConnectionValidationError(f"adapter.sync.{key} 必须是整数")
        if isinstance(expected, str) and not isinstance(value, str):
            raise ConnectionValidationError(f"adapter.sync.{key} 必须是字符串")
    if "max_message_length" in sync:
        length = int(sync["max_message_length"])
        if not 1 <= length <= 4096:
            raise ConnectionValidationError("adapter.sync.max_message_length 必须位于 1 至 4096 之间")


def _merge_adapter(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """深合并适配器补丁（sync 子对象递归合并）。"""
    result = copy.deepcopy(base)
    for key, value in patch.items():
        if key == "sync" and isinstance(value, dict) and isinstance(result.get("sync"), dict):
            result["sync"].update(copy.deepcopy(value))
        else:
            result[key] = copy.deepcopy(value)
    return result


# 适配器卡片按类型分文件存于 connections/ 目录（{"version": 1, "adapters": [...]}）
ADAPTER_FILES: dict[str, str] = {
    "websocket": "websocket.json",
    "qqofficial": "qqofficial.json",
    "cluster": "cluster.json",
}
# WebSocket 专属连接字段：qqofficial 卡片不含，加载归一化时剔除存量残留键
_WS_ONLY_FIELDS = ("ws_type", "target", "listen_host", "listen_port", "access_token")


class ConnectionManager:
    """适配器连接配置加载器：connections/ 目录分类型持久化 + 旧版配置迁移。

    存储布局::

        plugins/lumenbridge/
        ├── config.json              # 主配置
        ├── connections/             # 适配器卡片（按类型分文件）
        │   ├── websocket.json
        │   └── qqofficial.json
        └── data/                    # 运行数据（规则/白名单等）

    兼容：目录不存在时回退读取旧版单文件 connections.json（功能不断），
    下次写盘自动切换为新结构并把旧文件改名 connections.json.migrated；
    完整迁移（含数据文件搬移与官方卡片字段清理）由独立脚本
    migrate_storage.py 完成，用户手动放入插件目录运行。
    """

    def __init__(self, data_folder: Path, logger: Any, legacy: dict[str, Any] | None = None) -> None:
        self.logger = logger
        self.dir = Path(data_folder) / "connections"
        # 旧版单文件路径：目录缺失时回退读取；写盘切换新结构后改名 .migrated
        self.path = Path(data_folder) / "connections.json"
        self.adapters: list[dict[str, Any]] = []
        # 当前是否处于“旧单文件回退”模式（写盘时据此改名旧文件）
        self._legacy_layout = False
        self._lock = threading.RLock()
        # 群/管理员并集缓存：消息热路径 O(1) 判定（不缓存则每条消息持锁遍历+解析 CSV）；
        # CRUD 时失效；读取端竞态最坏多算一次，结果仍正确
        self._group_keys_cache: frozenset[str] | None = None
        self._admin_keys_cache: frozenset[str] | None = None
        self.load(legacy=legacy)

    def _invalidate_key_caches(self) -> None:
        """适配器列表变化后失效群/管理员并集缓存。"""
        self._group_keys_cache = None
        self._admin_keys_cache = None

    def _read_items(self, fpath: Path) -> list[Any]:
        """读取单个存储文件里的 adapters 列表；损坏/缺失返回空列表。"""
        if not fpath.is_file():
            return []
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            self.logger.error(_t("connections.load_error", error=e))
            # 文件损坏前先备份原文件，便于用户手动恢复
            self._backup_file(fpath)
            return []
        items = data.get("adapters") if isinstance(data, dict) else None
        return items if isinstance(items, list) else []

    def load(self, *, legacy: dict[str, Any] | None = None) -> None:
        """加载 connections/ 目录（旧版单文件回退）；首次生成时迁移旧 config.json。"""
        with self._lock:
            self._legacy_layout = False
            fresh = not any((self.dir / name).is_file() for name in ADAPTER_FILES.values())
            # (来源文件, 卡片) 对：剔除卡片时按来源备份对应文件
            sourced: list[tuple[Path | None, Any]] = []
            if fresh and self.path.is_file():
                self._legacy_layout = True
                sourced.extend((self.path, item) for item in self._read_items(self.path))
                self.logger.warning(_t("connections.legacy_layout_hint"))
            else:
                for name in ADAPTER_FILES.values():
                    fpath = self.dir / name
                    sourced.extend((fpath, item) for item in self._read_items(fpath))
            original_adapters = [item for _, item in sourced]
            adapters = original_adapters
            if not adapters:
                adapters = copy.deepcopy(DEFAULT_ADAPTERS)
                # 旧版 config.json 存在连接信息时，迁移进首张 WebSocket 卡片
                if legacy and fresh:
                    adapters[0] = self._migrate_legacy(adapters[0], legacy)
            else:
                # 补全缺失字段并按默认顺序排列已知键
                normalized: list[dict[str, Any]] = []
                dropped_sources: set[Path] = set()
                for source, item in sourced:
                    if not isinstance(item, dict) or item.get("type") not in ADAPTER_TYPES:
                        if source is not None:
                            dropped_sources.add(source)
                        continue
                    merged = _merge_adapter(self._blank(item.get("type", "websocket")), item)
                    # 幽灵 OneBot 卡片治理（历史事故）：早期版本的 hub 曾把空
                    # target 回退成示例地址 ws://127.0.0.1:3001，且旧 config.json
                    # 迁移也会把示例默认值原样落盘——"从未配置过 OneBot"的部署
                    # 因此每分钟重连 127.0.0.1:3001。此处对「target 恰为示例
                    # 占位值且无任何用户痕迹」的 websocket 卡片停用（enabled=False）；
                    # 不清空 target（用户若真想连 3001，在连接页重新启用即可）。
                    if (
                        merged.get("type") == "websocket"
                        and str(merged.get("target", "") or "").strip() == "ws://127.0.0.1:3001"
                        and not int(merged.get("bot_qq", 0) or 0)
                        and not (merged.get("admin_qq") or [])
                        and not str(merged.get("main_group", "") or "").strip()
                        and not str(merged.get("access_token", "") or "").strip()
                        and bool(merged.get("enabled"))
                    ):
                        merged["enabled"] = False
                    # qqofficial 卡片剔除 ws 五项（官方域无此概念）
                    if merged.get("type") == "qqofficial":
                        for key in _WS_ONLY_FIELDS:
                            merged.pop(key, None)
                    # 集群卡片剔除模板外残留键（历史/手改残留），gateway 明文 token 转哈希
                    if merged.get("type") == "cluster":
                        allowed = set(_default_cluster()) | {"id", "type", "name"}
                        for key in list(merged.keys()):
                            if key not in allowed:
                                merged.pop(key, None)
                        _normalize_cluster_token(merged)
                    # 存量卡片中的已废弃 sync 键（v1 多服）静默剔除，
                    # 避免旧数据卡死整张卡片校验
                    sync = merged.get("sync")
                    if isinstance(sync, dict):
                        merged["sync"] = {k: v for k, v in sync.items() if k in _default_sync()}
                    if not str(merged.get("id") or "") or not _ID_RE.match(str(merged["id"])):
                        merged["id"] = self._gen_id(str(merged.get("type")))
                    else:
                        # id 归一化为字符串，避免手改成数字后 get/update/delete 永远失配
                        merged["id"] = str(merged["id"])
                    # 合并后逐个校验：单个适配器非法仅告警跳过，不中断其余适配器加载
                    try:
                        _validate_adapter(merged)
                    except ConnectionValidationError as e:
                        self.logger.warning(
                            _t(
                                "connections.adapter_invalid",
                                name=merged.get("name"),
                                id=merged.get("id"),
                                error=e,
                            )
                        )
                        if source is not None:
                            dropped_sources.add(source)
                        continue
                    normalized.append(merged)
                # 有卡片被剔除时先备份来源文件，避免用户配置不可恢复地丢失
                for source in dropped_sources:
                    if source is not None:
                        self._backup_file(source)
                adapters = normalized or copy.deepcopy(DEFAULT_ADAPTERS)
            self.adapters = adapters
            self._migrate_sync_to_cluster()
            self._invalidate_key_caches()
            # 内容有变化才落盘（reload 高频路径避免无谓写盘）；旧单文件借此自动切换新结构
            if fresh or original_adapters != self.adapters:
                self._write_locked()

    def _migrate_sync_to_cluster(self) -> None:
        """v1.2 迁移：群服互通从 QQ 适配器卡片上移到集群卡片（服务器级）。

        仅当集群卡片 sync 仍为默认值、而某 QQ 适配器卡片存在自定义 sync
        时复制一次（幂等：集群卡一旦被单独编辑即不再覆盖）。旧字段在
        适配器卡片中原样保留但不再被读取（向前兼容由 primary_sync 兜底）。
        """
        try:
            cluster = self.cluster_card()
            if cluster is None or not isinstance(cluster.get("sync"), dict):
                return
            if cluster["sync"] != _default_sync():
                return
            defaults = _default_sync()
            for adapter in self.adapters:
                sync = adapter.get("sync")
                if (
                    str(adapter.get("type", "")) in ("websocket", "qqofficial")
                    and isinstance(sync, dict)
                    and sync != defaults
                ):
                    cluster["sync"] = copy.deepcopy(sync)
                    self.logger.info(_t("connections.sync_migrated", name=adapter.get("name")))
                    return
        except Exception:
            pass

    def _backup_file(self, fpath: Path) -> None:
        """把指定存储文件备份为 .bak（剔除卡片或文件损坏时调用）。"""
        if not fpath.is_file():
            return
        try:
            shutil.copy2(fpath, fpath.with_suffix(".json.bak"))
        except OSError:
            pass

    def _blank(self, adapter_type: str) -> dict[str, Any]:
        """按类型生成空白适配器模板。"""
        template = ADAPTER_TEMPLATES.get(adapter_type)
        if template is None:
            raise ConnectionValidationError(f"未知适配器类型：{adapter_type}")
        result = copy.deepcopy(template)
        result["id"] = self._gen_id(adapter_type)
        result["name"] = ADAPTER_DEFAULT_NAMES.get(adapter_type, adapter_type)
        return result

    @staticmethod
    def _gen_id(adapter_type: str) -> str:
        prefix = {"websocket": "ws", "qqofficial": "qo", "cluster": "cl"}.get(adapter_type, "ad")
        return f"{prefix}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _migrate_legacy(blank: dict[str, Any], legacy: dict[str, Any]) -> dict[str, Any]:
        """把旧 config.json 的 connection/admin_qq/main_group/sync 迁移进适配器。"""

        def _to_int(value: Any, default: int) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        result = copy.deepcopy(blank)
        conn = legacy.get("connection") or {}
        if isinstance(conn, dict):
            result["ws_type"] = _to_int(conn.get("ws_type", 0) or 0, 0)
            result["target"] = str(conn.get("target", "") or "")
            # 旧版 config.json 的 connection.target 默认值就是文档示例
            # ws://127.0.0.1:3001（并非用户真实配置）。若原样迁移，第 656 行
            # is_configured() 会因 target 非空判 True 而 enabled=True → 用户
            # "从没配置过 OneBot" 也会幽灵连接 127.0.0.1:3001。占位值清空视为未配置。
            if result["target"].strip() == "ws://127.0.0.1:3001":
                result["target"] = ""
            result["listen_host"] = str(conn.get("listen_host", "0.0.0.0") or "0.0.0.0")
            result["listen_port"] = _to_int(conn.get("listen_port", 3002) or 3002, 3002)
            result["access_token"] = str(conn.get("access_token", "") or "")
            result["bot_qq"] = _to_int(conn.get("bot_qq", 0) or 0, 0)
        if legacy.get("admin_qq"):
            # 旧配置可能为 int/csv/列表；list(str) 会把 csv 拆成单字符，统一走 parse_groups
            result["admin_qq"] = ConnectionManager.parse_groups(legacy["admin_qq"])
        if legacy.get("main_group") not in (None, "", 0):
            # 归一化为列表，与新卡片保存格式一致（parse_groups 亦兼容 int/csv）
            result["main_group"] = ConnectionManager.parse_groups(legacy["main_group"])
        sync = legacy.get("sync")
        if isinstance(sync, dict):
            merged = copy.deepcopy(result["sync"])
            for key, value in sync.items():
                if key in merged:
                    merged[key] = copy.deepcopy(value)
            result["sync"] = merged
        # 旧版连接默认生效：迁移出完整连接信息后自动启用，避免升级后静默掉线
        if ConnectionManager.is_configured(result):
            result["enabled"] = True
        return result

    def _write_locked(self) -> None:
        """按适配器类型分文件写盘（原子替换），三类互不混杂。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        groups: dict[str, list[dict[str, Any]]] = {t: [] for t in ADAPTER_FILES}
        for adapter in self.adapters:
            groups.setdefault(str(adapter.get("type", "websocket")), []).append(adapter)
        for atype, fname in ADAPTER_FILES.items():
            fpath = self.dir / fname
            tmp = fpath.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {"version": 1, "adapters": groups.get(atype, [])},
                    ensure_ascii=False,
                    indent=4,
                ),
                encoding="utf-8",
            )
            os.replace(tmp, fpath)
        # 旧版单文件回退模式下完成首次写盘：改名旧文件，避免下次加载再走回退分支
        if self._legacy_layout and self.path.is_file():
            try:
                self.path.rename(self.path.with_suffix(".json.migrated"))
            except OSError:
                pass
            self._legacy_layout = False

    @staticmethod
    def is_masked(value: Any) -> bool:
        """值是否为密钥掩码（纯 * 字符串，长度与原值一致）。"""
        return isinstance(value, str) and len(value) > 0 and set(value) == {"*"}

    def snapshot(self, *, mask: bool = True) -> list[dict[str, Any]]:
        """返回适配器列表深拷贝；mask=True 时以等长 * 隐藏密钥。"""
        with self._lock:
            data = copy.deepcopy(self.adapters)
        if mask:
            for adapter in data:
                for key in ("access_token", "app_secret", "token"):
                    value = adapter.get(key)
                    if value:
                        adapter[key] = "*" * len(str(value))
        return data

    def get(self, adapter_id: str) -> dict[str, Any] | None:
        with self._lock:
            for adapter in self.adapters:
                if adapter.get("id") == adapter_id:
                    return copy.deepcopy(adapter)
        return None

    def get_view(self, adapter_id: str) -> dict[str, Any] | None:
        """按 id 返回适配器内部字典的只读引用（不拷贝，供消息热路径）。

        update()/create() 均整字典替换而非原地修改，旧引用只见一致快照；修改必须走 update()。
        """
        with self._lock:
            for adapter in self.adapters:
                if adapter.get("id") == adapter_id:
                    return adapter
        return None

    def create(self, patch: dict[str, Any]) -> dict[str, Any]:
        """新建适配器；patch 至少包含 type，其余字段取默认值。"""
        if not isinstance(patch, dict):
            raise ConnectionValidationError("adapter 必须是对象")
        adapter_type = str(patch.get("type", "")).strip()
        if adapter_type not in ADAPTER_TYPES:
            raise ConnectionValidationError("adapter.type 只能为 websocket、qqofficial 或 cluster")
        # 集群卡片全局唯一：多套集群并存没有意义且歧义（server_name 唯一标识）
        if adapter_type == "cluster":
            with self._lock:
                if any(a.get("type") == "cluster" for a in self.adapters):
                    raise ConnectionValidationError(_t("connections.cluster_card_exists"))
        created = self._blank(adapter_type)
        # 新建卡片默认启用：未配置完成前 hub 因 is_configured() 不通过不会实际建连；
        # 集群卡片无启用开关（role=standalone 即未启用）
        if adapter_type != "cluster":
            created["enabled"] = True
        with self._lock:
            same = [a for a in self.adapters if a.get("type") == adapter_type]
            base_name = ADAPTER_DEFAULT_NAMES.get(adapter_type, "Adapter")
            created["name"] = base_name if not same else f"{base_name} {len(same) + 1}"
        patch = {k: v for k, v in patch.items() if k not in ("id",)}
        patch = self._unmask_patch(patch, created)
        created = _merge_adapter(created, patch)
        _normalize_cluster_token(created)
        _validate_adapter(created)
        with self._lock:
            self._ensure_unique_name(created, exclude=None)
            self._ensure_unique_listen_port(created, exclude=None)
            self.adapters.append(created)
            self._invalidate_key_caches()
            self._write_locked()
            return copy.deepcopy(created)

    def update(self, adapter_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """按 id 增量更新适配器配置。"""
        if not isinstance(patch, dict):
            raise ConnectionValidationError("adapter 必须是对象")
        patch = {k: v for k, v in patch.items() if k not in ("id", "type")}
        with self._lock:
            # 按 id 定位而非 list.index：后者按 == 匹配整个字典，同内容卡片会错位
            current: dict[str, Any] | None = None
            current_index = -1
            for index, adapter in enumerate(self.adapters):
                if adapter.get("id") == adapter_id:
                    current, current_index = adapter, index
                    break
            if current is None:
                raise ConnectionValidationError(_t("connections.not_found", id=adapter_id))
            patch = self._unmask_patch(patch, current)
            merged = _merge_adapter(current, patch)
            _normalize_cluster_token(merged)
            _validate_adapter(merged)
            self._ensure_unique_name(merged, exclude=adapter_id)
            self._ensure_unique_listen_port(merged, exclude=adapter_id)
            self.adapters[current_index] = merged
            self._invalidate_key_caches()
            self._write_locked()
            return copy.deepcopy(merged)

    def delete(self, adapter_id: str) -> bool:
        with self._lock:
            for adapter in self.adapters:
                if adapter.get("id") == adapter_id:
                    if len(self.adapters) <= 1:
                        raise ConnectionValidationError(_t("connections.keep_one"))
                    self.adapters.remove(adapter)
                    self._invalidate_key_caches()
                    self._write_locked()
                    return True
        return False

    def _unmask_patch(self, patch: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
        """密钥掩码回填：前端提交等长 * 掩码时保留原值。"""
        masked_keys = ("access_token", "app_secret", "token")
        if any(self.is_masked(patch.get(key)) for key in masked_keys):
            patch = dict(patch)
            for key in masked_keys:
                if self.is_masked(patch.get(key)):
                    patch[key] = str(current.get(key, "") or "")
        return patch

    def _ensure_unique_name(self, adapter: dict[str, Any], *, exclude: str | None) -> None:
        """卡片名去重：重名自动追加序号；基名先截断以不超 64 字符校验上限。"""
        names = {
            str(a.get("name"))
            for a in self.adapters
            if a.get("id") != exclude and a is not adapter
        }
        name = str(adapter.get("name", "")).strip()
        if name not in names:
            adapter["name"] = name
            return
        for i in range(2, 100):
            suffix = f" {i}"
            candidate = f"{name[: 64 - len(suffix)]}{suffix}"
            if candidate not in names:
                adapter["name"] = candidate
                return
        suffix = f" {uuid.uuid4().hex[:4]}"
        adapter["name"] = f"{name[: 64 - len(suffix)]}{suffix}"

    def _ensure_unique_listen_port(self, adapter: dict[str, Any], *, exclude: str | None) -> None:
        """反向适配器的监听端口不得与其他适配器冲突（0.0.0.0 会抢占全部网卡，仅按端口判断）。"""
        if int(adapter.get("ws_type", 0) or 0) != 1:
            return
        port = int(adapter.get("listen_port", 0) or 0)
        for other in self.adapters:
            if other is adapter or (exclude is not None and str(other.get("id")) == str(exclude)):
                continue
            if int(other.get("ws_type", 0) or 0) == 1 and int(other.get("listen_port", 0) or 0) == port:
                raise ConnectionValidationError(
                    _t("connections.port_conflict", name=other.get("name"), port=port)
                )

    def adapters_view(self) -> list[dict[str, Any]]:
        """持锁返回适配器列表浅拷贝，供外部安全迭代（防并发 CRUD 变更列表）。"""
        with self._lock:
            return list(self.adapters)

    @property
    def websocket_adapters(self) -> list[dict[str, Any]]:
        with self._lock:
            return [a for a in self.adapters if a.get("type") == "websocket"]

    def cluster_card(self) -> dict[str, Any] | None:
        """集群卡片只读引用（无卡片返回 None；修改必须走 update()）。"""
        with self._lock:
            for adapter in self.adapters:
                if adapter.get("type") == "cluster":
                    return adapter
        return None

    def primary_websocket(self) -> dict[str, Any] | None:
        """主 WebSocket 适配器（第一个启用且配置完整的，否则第一个）。

        深拷贝防止污染内部列表；持久化修改请走 update()。
        """
        candidates = self.websocket_adapters
        if not candidates:
            return None
        for adapter in candidates:
            if adapter.get("enabled") and self.is_configured(adapter):
                return copy.deepcopy(adapter)
        return copy.deepcopy(candidates[0])

    @staticmethod
    def is_configured(adapter: dict[str, Any]) -> bool:
        """适配器是否已填写有效连接信息。

        正向(ws_type=0) 需填 target，反向(ws_type=1) 需填监听端口；qqofficial 需 AppID/Secret；
        集群卡片需角色 + 服名 + 角色对应地址（listen / gateway_url）。
        """
        adapter_type = str(adapter.get("type", ""))
        if adapter_type == "qqofficial":
            return bool(
                str(adapter.get("app_id", "") or "").strip()
                and str(adapter.get("app_secret", "") or "").strip()
            )
        if adapter_type == "cluster":
            role = str(adapter.get("role") or "standalone")
            if role == "standalone":
                return False
            if not str(adapter.get("server_name", "") or "").strip():
                return False
            if role == "gateway":
                return bool(str(adapter.get("listen") or "").strip())
            return bool(str(adapter.get("gateway_url", "") or "").strip())
        if int(adapter.get("ws_type", 0) or 0) == 0:
            return bool(str(adapter.get("target", "") or "").strip())
        return int(adapter.get("listen_port", 0) or 0) > 0

    @staticmethod
    def parse_groups(value: Any) -> list[int]:
        """解析 main_group（int / csv / list）为群号列表。"""
        result: list[int] = []
        for item in _norm_id_list(value):
            try:
                number = int(str(item).strip())
            except (TypeError, ValueError):
                continue
            if number > 0:
                result.append(number)
        return result

    @staticmethod
    def parse_groups_loose(value: Any) -> list[str]:
        """宽松解析 main_group：保留原始 token（QQ 官方适配器的 group_openid）。"""
        result: list[str] = []
        for item in _norm_id_list(value):
            token = str(item).strip()
            if token and token not in result:
                result.append(token)
        return result

    def all_groups(self) -> list[int]:
        """所有 WebSocket 适配器的群号并集（保持出现顺序）。"""
        seen: dict[int, None] = {}
        for adapter in self.websocket_adapters:
            for gid in self.parse_groups(adapter.get("main_group")):
                seen.setdefault(gid, None)
        return list(seen.keys())

    def all_group_keys(self) -> list[str]:
        """所有适配器群标识的宽松并集（含 QQ 官方的 group_openid 字符串）。"""
        return list(self.group_key_set())

    def _key_set_cached(self, field: str, cache: str) -> frozenset[str]:
        """按适配器字段构建宽松标识集合并缓存；无锁读缓存、锁内双检写缓存。"""
        cached = getattr(self, cache)
        if cached is not None:
            return cached
        with self._lock:
            if getattr(self, cache) is not None:
                return getattr(self, cache)
            keys: set[str] = set()
            for adapter in self.adapters:
                keys.update(self.parse_groups_loose(adapter.get(field)))
            frozen = frozenset(keys)
            setattr(self, cache, frozen)
            return frozen

    def group_key_set(self) -> frozenset[str]:
        """all_group_keys 的集合视图（缓存）：消息热路径 O(1) 成员判定用。"""
        return self._key_set_cached("main_group", "_group_keys_cache")

    def admin_key_set(self) -> frozenset[str]:
        """all_admin_keys 的集合视图（缓存）：管理员判定 O(1) 成员判定用。"""
        return self._key_set_cached("admin_qq", "_admin_keys_cache")

    def all_admins(self) -> list[int]:
        """所有 WebSocket 适配器管理员的并集。"""
        seen: dict[int, None] = {}
        for adapter in self.websocket_adapters:
            for qq in self.parse_groups(adapter.get("admin_qq")):
                seen.setdefault(qq, None)
        return list(seen.keys())

    def all_admin_keys(self) -> list[str]:
        """全部适配器管理员的宽松并集（含 QQ 官方域的 openid 字符串）。"""
        seen: dict[str, None] = {}
        with self._lock:
            for adapter in self.adapters:
                for key in self.parse_groups_loose(adapter.get("admin_qq")):
                    seen.setdefault(key, None)
        return list(seen.keys())

    def adapter_for_group(self, group_id: int) -> dict[str, Any] | None:
        """按群号查找所属的 WebSocket 适配器。"""
        for adapter in self.websocket_adapters:
            if group_id in self.parse_groups(adapter.get("main_group")):
                return adapter
        return None

    def primary_sync(self) -> dict[str, Any]:
        """群服互通配置（服务器级，深拷贝兼容视图）。

        v1.2 起归属于集群卡片；旧版数据（仅存于 QQ 适配器卡片）兜底读取。
        """
        card = self.cluster_card()
        if card is not None and isinstance(card.get("sync"), dict):
            return copy.deepcopy(card["sync"])
        primary = self.primary_websocket()
        if primary and isinstance(primary.get("sync"), dict):
            return copy.deepcopy(primary["sync"])
        return _default_sync()

    def effective_sync(self) -> dict[str, Any]:
        """与 primary_sync 同义（显式命名：集群卡片的群服互通配置）。"""
        return self.primary_sync()

    def cluster_routing(self) -> dict[str, Any]:
        """gateway 集群卡片的 QQ 群路由配置（无效返回空 dict）。"""
        card = self.cluster_card()
        routing = card.get("routing") if card is not None else None
        return routing if isinstance(routing, dict) else {}
