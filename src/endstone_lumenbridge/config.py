"""LumenBridge 配置管理：加载、校验与原子写入，存放在插件数据目录的 config.json。"""

from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from .i18n import t as _t

DEFAULT_CONFIG: dict[str, Any] = {
    # ══════════════ 一、核心：聊天互通 ══════════════
    # connection / admin_qq / main_group / sync 由适配器卡片单独配置（见 connections.ConnectionManager）

    # 聊天转发：
    # - forward_cancelled: 被(其他插件/addon)取消的聊天是否仍转发到 QQ
    #   auto   = 默认，取消但消息经广播重发展示 → 转发；无展示证据（禁言/屏蔽词）→ 不转发
    #   always = 始终转发（兼容无广播信号的重发型插件，代价是禁言消息也会转发）
    #   never  = 取消即不转发（最严格）
    "chat": {
        "forward_cancelled": "auto",
        # 消息前置服务器名（多服）：开启后插件/正则发出的每条 QQ 消息最前面
        # 注入 "[本服名]\n"（换行分隔保持美观）；集群成员消息由主服注入其来源服名。
        # 空服名（单服未配置集群卡片服名）时不注入，行为与关闭一致
        "prefix_server_name": True,
    },

    # ══════════════ 二、核心：白名单与绑定 ══════════════

    "whitelist": {
        "enable": True,
        "auto_add": True,
        "bind_keyword": "绑定",
        "unbind_keyword": "解绑",
        "remove_on_leave": True,
        # QQ 号绑定：仅 QQ 官方域生效（个人号域的 user_id 本身就是 QQ 号）；
        # 成员与管理员同权自助直绑（头像验证）
        "official_qq_bind_enable": False,
        "qq_bind_verify_enable": True,
        "qq_bind_avatar_threshold": 6,   # 头像 pHash 汉明距离阈值（0-16，越小越严）
        "qq_bind_rate_limit": 3,         # 同一 openid 10 分钟内验证次数上限，0=不限（默认 3 防刷头像下载）
        # Phase 3：绑定验证模式。avatar（默认）=头像 pHash 比对；
        # manual = 不验头像，申请人先发起绑定、管理员在窗口内发送确认关键词后生效
        "official_qq_bind_mode": "avatar",
        # manual 模式待确认申请有效期（秒）：超期自动作废
        "official_qq_bind_manual_window": 300,
        # manual 模式管理员确认关键词（前缀匹配，后接 @申请人或 QQ 号）
        "official_qq_bind_confirm_keyword": "确认绑定",
    },

    # ══════════════ 三、核心：正则触发引擎 ══════════════

    "regex_engine": {
        "enable": True,
        "only_on_main": True,
        "admin_debug": False,
        "command_timeout": 5.0,
    },

    # 多服集群已迁移至连接卡片（connections.ConnectionManager 的 cluster
    # 类型卡片）：角色 / 服名 / 监听地址 / 密钥等全部在连接配置页管理。

    # ══════════════ 五、界面语言 ══════════════

    # "auto" = 启动时自动检测 Endstone 服务器语言
    "language": "auto",

    # ══════════════ 六、Web 管理面板 ══════════════

    "webui": {
        "enable": True,
        "host": "127.0.0.1",               # 外网访问改为 0.0.0.0，注意安全
        "port": 8300,
        "password": "*",                   # "*" = 启动时生成随机密码并打印到控制台
        "secret": "",                      # 留空自动生成
    },

    # ══════════════ 七、外观：背景图 ══════════════

    "background": {
        "enable": True,
        "api_url": "https://t.alcy.cc/fj",
        "blur_strength": 0,
        "fallback_to_default": True,
        "cache_seconds": 600,
    },

    # ══════════════ 八、工具：pip 包管理 ══════════════

    "pip": {
        "enable": True,
        "index_url": "",                   # 留空=官方 PyPI；中文环境首次生成默认填腾讯源
        "timeout": 300,
    },

    # ══════════════ 九、扩展：插件市场与更新 ══════════════

    "marketplace": {
        "enable": True,                    # 默认启用；只需填站点根地址，后台自动补全 /api/v1
        "api_url": "https://market.mxcraft.vip",
        "allow_http": False,               # 生产环境应保持 False；仅本地调试可显式开启 HTTP
        "timeout": 30,
        "max_download_bytes": 67108864,
        "check_on_start": True,
        "check_interval_seconds": 21600,
    },

    "updates": {
        "enable": True,
        "api_url": "https://market.mxcraft.vip",  # 只填站点根地址，自动补全 /api/v1/updates/lumenbridge
        "timeout": 30,
        # 发现新版本自动下载校验并暂存，不自动生效（热重载影响全服插件，须 /lumen update 确认触发）
        "auto_update": True,
    },

    # ══════════════ 十、命令权限 ══════════════

    "commands": {
        "allow_in_game": False,
        "status": {"allow_player": False},
        "reload": {"allow_player": False},
        "say": {"allow_player": False},
        "plugins": {"allow_player": False},
        "update": {"allow_player": False},
        "cluster": {"allow_player": False},
        "pip": {
            "allow_in_game": False,
            "allow_player": False,
        },
    },

    # ══════════════ 十一、调试 ══════════════

    "debug": False,
}

class ConfigValidationError(ValueError):
    """配置不符合核心 schema 时抛出。"""


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


# 旧版连接键：加载时迁移到 connections.json 后剥离
LEGACY_CONNECTION_KEYS = ("connection", "admin_qq", "main_group", "sync")


def _validate_patch_shape(patch: dict[str, Any], schema: dict[str, Any], prefix: str = "") -> None:
    """按 DEFAULT_CONFIG 验证补丁键与基本类型，阻止未知键写入磁盘。"""
    for key, value in patch.items():
        path = f"{prefix}.{key}" if prefix else key
        if key not in schema:
            raise ConfigValidationError(f"不支持的配置项：{path}")
        expected = schema[key]
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                raise ConfigValidationError(f"{path} 必须是对象")
            _validate_patch_shape(value, expected, path)
            continue
        if isinstance(expected, bool):
            if type(value) is not bool:
                raise ConfigValidationError(f"{path} 必须是布尔值")
        elif isinstance(expected, int):
            if type(value) is not int:
                raise ConfigValidationError(f"{path} 必须是整数")
        elif isinstance(expected, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigValidationError(f"{path} 必须是数值")
        elif isinstance(expected, list):
            if not isinstance(value, list):
                raise ConfigValidationError(f"{path} 必须是数组")
        elif isinstance(expected, str):
            if not isinstance(value, str):
                raise ConfigValidationError(f"{path} 必须是字符串")


def _require_http_url(path: str, value: Any) -> None:
    """非空值必须是合法 http(s) URL。"""
    text = str(value).strip()
    if not text:
        return
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigValidationError(f"{path} 必须是有效的 http:// 或 https:// 地址")


def _require_range(path: str, value: Any, low: float, high: float, unit: str = "") -> None:
    if not low <= float(value) <= high:
        raise ConfigValidationError(f"{path} 必须位于 {low} 至 {high} {unit}之间".rstrip())


def _validate_effective_config(config: dict[str, Any]) -> None:
    """校验合并后配置的跨字段与范围约束。"""
    _require_range("webui.port", config["webui"]["port"], 1, 65535)
    _require_range("regex_engine.command_timeout", config["regex_engine"]["command_timeout"], 0.1, 60, "秒")
    _require_range("background.blur_strength", config["background"]["blur_strength"], 0, 100)
    _require_range("background.cache_seconds", config["background"]["cache_seconds"], 30, 86400, "秒")
    _require_range("pip.timeout", config["pip"]["timeout"], 10, 3600, "秒")
    _require_range("marketplace.timeout", config["marketplace"]["timeout"], 5, 120, "秒")
    _require_range("marketplace.max_download_bytes", config["marketplace"]["max_download_bytes"], 1024 * 1024, 128 * 1024 * 1024)
    _require_range("marketplace.check_interval_seconds", config["marketplace"]["check_interval_seconds"], 60, 7 * 86400, "秒")
    _require_range("updates.timeout", config["updates"]["timeout"], 5, 120, "秒")
    _require_range(
        "whitelist.qq_bind_avatar_threshold",
        config["whitelist"]["qq_bind_avatar_threshold"],
        0,
        16,
    )
    _require_range(
        "whitelist.qq_bind_rate_limit",
        config["whitelist"]["qq_bind_rate_limit"],
        0,
        1000,
    )
    mode = str(config["whitelist"].get("official_qq_bind_mode") or "avatar")
    if mode not in ("avatar", "manual"):
        raise ConfigValidationError(
            "whitelist.official_qq_bind_mode 只能为 avatar（头像验证，默认）或 manual（管理员确认）"
        )
    _require_range(
        "whitelist.official_qq_bind_manual_window",
        config["whitelist"]["official_qq_bind_manual_window"],
        60,
        86400,
        "秒",
    )

    _require_http_url("background.api_url", config["background"]["api_url"])
    _require_http_url("pip.index_url", config["pip"]["index_url"])
    _require_http_url("marketplace.api_url", config["marketplace"]["api_url"])
    _require_http_url("updates.api_url", config["updates"]["api_url"])

    # 密码仅在 webui 启用时必填：关闭 webui 清空密码不应致校验失败回退默认（会覆写用户文件）
    if config["webui"]["enable"] and not _is_nonempty_string(config["webui"]["password"]):
        raise ConfigValidationError("webui.password 不能为空（webui 启用时）")
    secret = config["webui"]["secret"]
    if not isinstance(secret, str) or len(secret) > 4096:
        raise ConfigValidationError("webui.secret 必须是长度不超过 4096 的字符串")


def _strip_deprecated_pip_fields(config: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """移除已废弃字段：pip.allow_all/allow_list、旧连接键、marketplace.report_api_key
    （匿名会话无需密钥）、多服 v1 的 whitelist.multi_server_all_reply（1.1.0 起回执
    由主服聚合，键不复存在）。旧表单提交仍可能携带；其余未知键仍严格拒绝，
    连接键仅剥离不校验。
    """
    sanitized = copy.deepcopy(config)
    changed = False
    pip_config = sanitized.get("pip")
    if isinstance(pip_config, dict):
        for key in ("allow_all", "allow_list"):
            if key in pip_config:
                pip_config.pop(key, None)
                changed = True
    market_config = sanitized.get("marketplace")
    if isinstance(market_config, dict) and "report_api_key" in market_config:
        market_config.pop("report_api_key", None)
        changed = True
    whitelist_config = sanitized.get("whitelist")
    if isinstance(whitelist_config, dict) and "multi_server_all_reply" in whitelist_config:
        whitelist_config.pop("multi_server_all_reply", None)
        changed = True
    for key in LEGACY_CONNECTION_KEYS:
        if key in sanitized:
            sanitized.pop(key, None)
            changed = True
    return sanitized, changed


def extract_legacy_connection(raw: dict[str, Any]) -> dict[str, Any]:
    """从旧 config.json 原始数据中提取连接相关键（供 connections.json 迁移）。"""
    payload: dict[str, Any] = {}
    for key in LEGACY_CONNECTION_KEYS:
        if key in raw:
            payload[key] = copy.deepcopy(raw[key])
    return payload


def deep_merge(base: dict, override: dict) -> tuple[dict, bool]:
    """递归合并配置，返回 (合并结果, 是否有键被补全)。

    结果键序与 base（DEFAULT_CONFIG）保持一致：override 里的未知键附加尾部。
    补全与嵌套 dict 均 deepcopy，防止 override 的内部引用污染 self.data。
    """
    patched = False
    result: dict = {}
    for key, value in base.items():
        if key not in override:
            result[key] = copy.deepcopy(value)
            patched = True
        elif isinstance(value, dict) and isinstance(override[key], dict):
            merged, sub_patched = deep_merge(value, override[key])
            result[key] = merged
            patched = patched or sub_patched
        else:
            result[key] = copy.deepcopy(override[key])
    for key, value in override.items():
        if key not in base:
            result[key] = copy.deepcopy(value)
    return result, patched


def _strip_unknown_keys(data: dict[str, Any], schema: dict[str, Any], prefix: str = "") -> list[str]:
    """就地剥离 schema 外的未知键（历史遗留/手改笔误），返回被剥键路径列表。

    仅用于 load 场景（对旧文件的宽容迁移）：剥离并记日志而非整份回退默认，
    用户自定义配置得以保留；WebUI 提交仍由 _validate_patch_shape 严格拒绝未知键。
    """
    removed: list[str] = []
    for key in list(data.keys()):
        path = f"{prefix}.{key}" if prefix else key
        if key not in schema:
            removed.append(path)
            data.pop(key)
        elif isinstance(data[key], dict) and isinstance(schema[key], dict):
            removed.extend(_strip_unknown_keys(data[key], schema[key], path))
    return removed


def _order_follows_schema(raw: dict[str, Any], schema: dict[str, Any]) -> bool:
    """检测 raw 键序是否与 schema 一致（忽略未知键，子对象递归）。"""
    raw_keys = [k for k in raw if k in schema]
    schema_keys = [k for k in schema if k in raw]
    if raw_keys != schema_keys:
        return False
    for key in raw_keys:
        if isinstance(raw[key], dict) and isinstance(schema[key], dict):
            if not _order_follows_schema(raw[key], schema[key]):
                return False
    return True


class ConfigManager:
    """插件配置加载器：JSON 持久化 + 缺失键自动补全。"""

    def __init__(self, data_folder: Path, logger: Any) -> None:
        self.logger = logger
        self.path = Path(data_folder) / "config.json"
        self.data: dict[str, Any] = {}
        self._raw: dict[str, Any] = {}
        # 旧版 config.json 中迁移前的连接配置载荷（首次生成 connections.json 时消费）
        self.legacy_connection: dict[str, Any] = {}
        # 连接管理器：connection/sync/main_group/admin_qq 的委托数据源
        self._connections: Any = None
        # 保护 cm.data 的读改写，避免 WebUI 并发 POST 互相覆盖
        self._save_lock = threading.RLock()
        # 避免 reload 时重复按语言覆盖 pip 镜像源
        self._pip_index_applied: bool = False
        # 最近一次由 load/save 记录的文件指纹 (mtime_ns, size)：
        # 用于检测外部手改 config.json（WebUI 据此热重载 + 自动刷新页面）
        self._file_stamp: tuple[int, int] | None = None
        self.load()

    def attach_connections(self, connections: Any) -> None:
        """绑定 ConnectionManager，旧连接属性转为委托视图。"""
        self._connections = connections

    def load(self) -> None:
        # 与 apply_patch / save / apply_pip_index_by_language 互斥，保证 self.data 读改写原子可见
        with self._save_lock:
            self._record_file_stamp()
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
                    self.logger.error(_t("plugin.config_error", error=e))
                    # 手改笔误不应导致整份配置被默认值覆写：备份坏文件；reload 时保留内存现值
                    try:
                        shutil.copy2(self.path, self.path.with_suffix(".json.corrupt"))
                    except OSError:
                        pass
                    if self.data:
                        return
                    raw = {}
            else:
                raw = {}

            raw = raw if isinstance(raw, dict) else {}
            self.legacy_connection = extract_legacy_connection(raw)
            self._raw, migrated = _strip_deprecated_pip_fields(raw)
            self.data, patched = deep_merge(DEFAULT_CONFIG, self._raw)
            # 迁移（对旧文件宽容，而非整份回退默认）：
            # 1) 剥离 schema 外未知键（历史遗留/笔误），剥离后必然通过形状校验；
            # 2) 键序与 DEFAULT_CONFIG 不一致（历史版本排序）→ 重排写盘
            removed = _strip_unknown_keys(self.data, DEFAULT_CONFIG)
            if removed:
                self.logger.warning(_t("plugin.config_unknown_keys_stripped", keys=", ".join(removed)))
                patched = True
            if not _order_follows_schema(self._raw, DEFAULT_CONFIG):
                patched = True
            # 合并后校验跨字段约束（deep_merge 只补键不查值）；失败时回退默认配置并落盘修复
            try:
                _validate_patch_shape(self.data, DEFAULT_CONFIG)
                _validate_effective_config(self.data)
            except (ConfigValidationError, KeyError, TypeError) as e:
                self.logger.error(_t("plugin.config_error", error=e))
                # 覆盖默认前先备份原文件，避免用户自定义配置不可恢复地丢失
                if self.path.is_file():
                    try:
                        shutil.copy2(self.path, self.path.with_suffix(".json.bak"))
                    except OSError:
                        pass
                self.data = copy.deepcopy(DEFAULT_CONFIG)
                patched = True
            patched = patched or migrated
            self._pip_index_applied = False
            if patched or not self.path.is_file():
                self._write_locked()
                self.logger.info(_t("plugin.config_generated", path=self.path))

    def _record_file_stamp(self) -> None:
        """记录当前磁盘文件指纹（mtime_ns + size），供外部修改检测。"""
        try:
            st = self.path.stat()
        except OSError:
            self._file_stamp = None
            return
        self._file_stamp = (st.st_mtime_ns, st.st_size)

    def file_changed_on_disk(self) -> bool:
        """检测 config.json 是否在 load/save 之外被外部修改（手改/其他工具写入）。

        指纹 = (mtime_ns, size)：stat 一次的开销极小，可被 WebUI 轮询调用。
        文件不存在且从未记录过指纹时视为未变化（首次生成场景）。
        """
        try:
            st = self.path.stat()
        except OSError:
            return self._file_stamp is not None
        current = (st.st_mtime_ns, st.st_size)
        if self._file_stamp is None:
            # 从未记录（如文件本不存在，外部新建后出现）
            return True
        return current != self._file_stamp

    def _write_locked(self) -> None:
        """已持有 _save_lock 的内部写入入口。"""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 原子写入：先写临时文件再 os.replace，避免中途崩溃留下半截文件
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=4), encoding="utf-8"
        )
        os.replace(tmp, self.path)
        # 写盘后同步指纹：自己写入不算外部修改，避免轮询误触发重载
        self._record_file_stamp()

    def apply_pip_index_by_language(self, language: str) -> bool:
        """根据界面语言设置 pip 镜像源默认值（中文=腾讯源，英文=官方 PyPI）。

        仅在 index_url 从未被用户设置过时生效；用户一旦显式设置（哪怕设为空字符串）就以用户值为准。
        """
        # 与 apply_patch / load 互斥：避免在 apply_patch 校验前一刻改写 pip 块
        with self._save_lock:
            if self._pip_index_applied:
                return False
            raw_pip = self._raw.get("pip", {}) if isinstance(self._raw.get("pip"), dict) else {}
            # 用户在原始配置中显式写了 index_url 键（无论值是什么），不覆盖
            if "index_url" in raw_pip:
                self._pip_index_applied = True
                return False
            pip_conf = self.data.get("pip", {})
            if pip_conf.get("index_url"):
                self._pip_index_applied = True
                return False
            self._pip_index_applied = True
            if language in ("zh_CN", "zh_TW"):
                pip_conf["index_url"] = "https://mirrors.cloud.tencent.com/pypi/simple"
                self.data["pip"] = pip_conf
                self._write_locked()
                return True
            # 非中文语言保持默认官方源，无需写盘
            return False

    def apply_patch(self, patch: dict[str, Any]) -> dict[str, Any]:
        """校验并原子应用配置补丁，返回更新后的深拷贝快照。

        加锁覆盖整个“读取—合并—校验—保存”窗口，避免并发请求互相覆盖。
        """
        if not isinstance(patch, dict):
            raise ConfigValidationError("配置必须是对象")
        patch, _ = _strip_deprecated_pip_fields(patch)
        _validate_patch_shape(patch, DEFAULT_CONFIG)
        with self._save_lock:
            candidate, _ = deep_merge(self.data, patch)
            _validate_effective_config(candidate)
            self.data = candidate
            self._write_locked()
            return copy.deepcopy(self.data)

    def save(self) -> None:
        """原子写入配置文件。"""
        with self._save_lock:
            self._write_locked()

    @property
    def connection(self) -> dict[str, Any]:
        """委托视图：主 WebSocket 适配器的连接配置（存于 connections.json）。"""
        if self._connections is not None:
            primary = self._connections.primary_websocket()
            if primary:
                return primary
        return {}

    @property
    def sync(self) -> dict[str, Any]:
        """委托视图：主适配器的群服互通配置。"""
        if self._connections is not None:
            return self._connections.primary_sync()
        return {}

    @property
    def whitelist(self) -> dict[str, Any]:
        return self.data["whitelist"]

    @property
    def regex_engine(self) -> dict[str, Any]:
        return self.data["regex_engine"]

    @property
    def main_group(self) -> int:
        """向后兼容：返回第一个主群号（或 0）。"""
        groups = self.main_groups
        return groups[0] if groups else 0

    @property
    def main_groups(self) -> list[int]:
        """全部启用适配器的主群并集（兼容 int 与逗号分隔字符串）。"""
        if self._connections is not None:
            return self._connections.all_groups()
        return []

    @property
    def admin_qq(self) -> list[int]:
        """全部启用适配器的管理员 QQ 并集；逐项跳过非法值。"""
        if self._connections is not None:
            return self._connections.all_admins()
        return []

    @property
    def admin_keys(self) -> frozenset[str]:
        """管理员标识宽松并集（含官方域 openid），供跨域权限判定。

        返回缓存 frozenset，避免每条消息持锁遍历+重新解析 CSV。
        """
        if self._connections is not None:
            return self._connections.admin_key_set()
        return frozenset()

    @property
    def debug(self) -> bool:
        return bool(self.data.get("debug", False))

    @property
    def background(self) -> dict[str, Any]:
        return self.data.get("background", {})

    @property
    def language(self) -> str:
        """界面语言配置值；"auto" 表示自动检测。"""
        return str(self.data.get("language", "auto"))

    @property
    def pip(self) -> dict[str, Any]:
        return self.data.get("pip", {})

    @property
    def commands(self) -> dict[str, Any]:
        return self.data.get("commands", {})

    def check_command_permission(self, sender: Any, subcommand: str) -> tuple[bool, str]:
        """检查命令发送者是否有权执行某子命令，返回 (是否允许, 拒绝原因 i18n key 或空)。

        控制台识别用 isinstance（原生类型），玩家取名 "CONSOLE" 也不会误判。
        """
        from endstone.command import ConsoleCommandSender  # type: ignore

        if isinstance(sender, ConsoleCommandSender):
            return True, ""

        is_op = bool(getattr(sender, "is_op", False))

        cmd_conf = self.commands
        if not bool(cmd_conf.get("allow_in_game", False)):
            return False, "commands.not_allowed_in_game"

        if subcommand == "pip":
            pip_conf = cmd_conf.get("pip", {})
            if not bool(pip_conf.get("allow_in_game", False)):
                return False, "commands.pip_not_allowed_in_game"
            # pip 即使开启游戏内，仍仅限 OP
            if not is_op:
                return False, "commands.op_only"

        sub_conf = cmd_conf.get(subcommand, {})
        if not bool(sub_conf.get("allow_player", False)) and not is_op:
            return False, "commands.op_only"

        return True, ""
