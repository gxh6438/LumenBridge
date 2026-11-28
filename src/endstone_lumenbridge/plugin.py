"""LumenBridge 插件主类：Endstone 群服互通框架。"""

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from endstone import ColorFormat
from endstone.command import Command, CommandSender
from endstone.event import (
    BroadcastMessageEvent,
    EventPriority,
    PlayerChatEvent,
    PlayerCommandEvent,
    PlayerDeathEvent,
    PlayerJoinEvent,
    PlayerQuitEvent,
    ServerCommandEvent,
    event_handler,
)
from endstone.plugin import Plugin

from . import __version__
from .config import ConfigManager
from .connections import ConnectionManager
from .event_bus import EventBus
from .i18n import (
    AUTO_DETECT,
    DEFAULT_LANGUAGE,
    _read_server_properties_language,
    detect_endstone_language,
    get_i18n,
    t as _t,
)
from .pip_manager import PipManager
from .modules import (
    AdminCommandModule,
    ChatAbsorptionProbe,
    ChatFilterModule,
    ChatSyncModule,
    GroupBindModule,
    RegexEngineModule,
    WhitelistModule,
)
from .marketplace import MarketplaceClient, network_failure_kind
from .onebot import AdapterHub, EventDispatcher, OneBotAdapter
from .onebot.message import set_local_image_roots
from .subplugin import SubPluginManager
from .subplugin.context import (
    EnvPool,
    merge_command_palette_into,
    plugin_register_command_compat,
)
from .webui import LogBuffer, LoggerTee, WebUIServer

# 由 pyfiglet 生成的等宽 64 列横幅，勿手改
_BANNER_LINES: tuple[str, ...] = (
    " _                                ____       _     _            ",
    "| |   _   _ _ __ ___   ___ _ __  | __ ) _ __(_) __| | __ _  ___ ",
    "| |  | | | | '_ ` _ \\ / _ \\ '_ \\ |  _ \\| '__| |/ _` |/ _` |/ _ \\",
    "| |__| |_| | | | | | |  __/ | | || |_) | |  | | (_| | (_| |  __/",
    "|_____\\__,_|_| |_| |_|\\___|_| |_||____/|_|  |_|\\__,_|\\__, |\\___|",
    "                                                     |___/      ",
)
_BANNER_SPLIT = 33

# reload 意图窗口：窗口内 on_disable 视为 reload 而非真实停服，跳过关服播报
_RELOAD_INTENT_WINDOW = 120.0

# 持久化 start_time：reload 前后不变，用于区分新进程开服与同进程 reload
_SERVER_START_TIME_FILE = ".server_start_time"

# 市场检查默认间隔（6 小时），与 marketplace.py 的 _DEFAULT_CHECK_INTERVAL 对齐
_MARKET_CHECK_INTERVAL = 21600

_LUMEN_ACTIONS = frozenset({"status", "reload", "say", "plugins", "pip", "update", "password", "webui-host"})


class LumenBridgePlugin(Plugin):
    """LumenBridge —— Endstone 群服互通框架。"""

    # Endstone 0.11 元数据：类属性声明（0.11 加载器官方风格）
    version = __version__
    api_version = "0.11"
    VERSION = __version__

    commands = {
        "lumen": {
            "description": "LumenBridge 群服互通管理命令",
            "usages": ["/lumen (status|reload|say|plugins|pip|update|password|webui-host)<action: LumenAction> [message: message]"],
            "permissions": ["lumenbridge.command.lumen"],
        },
    }

    permissions = {
        "lumenbridge.command.lumen": {
            "description": "允许使用 /lumen 管理命令",
            "default": "op",
        },
    }

    def __init__(self) -> None:
        super().__init__()
        self.config_manager: ConfigManager | None = None
        self.connections: ConnectionManager | None = None
        self.bus: EventBus | None = None
        self.hub: AdapterHub | None = None
        self.adapter: AdapterHub | OneBotAdapter | None = None  # 多适配器门面（= hub）
        self.dispatcher: EventDispatcher | None = None
        self.chat_sync_module: ChatSyncModule | None = None
        self.whitelist_module: WhitelistModule | None = None
        self.regex_module: RegexEngineModule | None = None
        self.chat_filter: ChatFilterModule | None = None
        self.group_bind_module: GroupBindModule | None = None
        self.admin_command_module: AdminCommandModule | None = None
        self.env_pool: EnvPool | None = None
        self.subplugin_manager: SubPluginManager | None = None
        self.marketplace: MarketplaceClient | None = None
        self.log_buffer: LogBuffer = LogBuffer()
        self.webui: WebUIServer | None = None
        self._raw_logger: Any = None
        self._tee_logger: Any = None
        self._started = False
        self._bot_profile_lock = threading.Lock()
        self._pip_manager_lock = threading.Lock()
        self._pip_manager: Any = None
        # pip/uv 非线程安全，所有安装/卸载路径共用此串行锁
        self._pip_serial_lock = threading.Lock()
        self._bot_profiles: dict[str, dict[str, Any]] = {}
        self._language: str = DEFAULT_LANGUAGE
        # 主线程上「调度+阻塞等待」会自死锁，须直接调用
        self._main_thread_id: int = threading.get_ident()
        self._reload_requested_at: float = 0.0
        self._market_check_stop = threading.Event()
        self._market_thread: threading.Thread | None = None
        # 聊天吸收探针：识别美化插件取消聊天后重发（见 chat_probe.py）
        self._chat_probe = ChatAbsorptionProbe(window_ms=1000)

    @property
    def _chat_debug(self) -> bool:
        """聊天链路诊断开关（debug: true 时输出 [chatdbg] 日志）。"""
        try:
            cm = getattr(self, "config_manager", None)
            return bool(cm.data.get("debug", False)) if cm else False
        except Exception:
            return False

    @property
    def i18n(self):
        """全局 I18n 实例。"""
        return get_i18n()

    def _cmd_log(self) -> Any:
        """后台线程须用 tee logger（replxx 非主线程写入会崩溃服务端）。"""
        return (
            getattr(self, "_tee_logger", None)
            or getattr(self, "logger", None)
            or logging.getLogger("LumenBridge")
        )

    @property
    def language(self) -> str:
        """当前生效的语言代码（已规范化）。"""
        return self._language

    @property
    def server_name(self) -> str:
        """本实例的服务器标识（多服部署用；空 = 单服模式）。"""
        try:
            cm = getattr(self, "config_manager", None)
            return str(cm.data.get("server_name", "") or "") if cm else ""
        except Exception:
            return ""

    def _init_i18n(self) -> None:
        """根据配置初始化 i18n 语言；"auto" 时检测 Endstone 服务器语言。"""
        log = self._tee_logger or self.logger
        configured = self.config_manager.language if self.config_manager else AUTO_DETECT
        i18n = get_i18n()
        if configured == AUTO_DETECT:
            detected = detect_endstone_language(
                server=self.server, data_folder=self.data_folder
            )
            source = "server.properties"
            try:
                sp = Path(self.data_folder).parent.parent / "server.properties"
                if not (sp.is_file() and _read_server_properties_language(sp)):
                    source = "endstone API/默认"
            except Exception:
                source = "endstone API/默认"
            self._language = i18n.set_language(detected)
            if log:
                log.info(_t("plugin.language_detected", lang=self._language, source=source))
        else:
            self._language = i18n.set_language(configured)
            if log:
                log.info(_t("plugin.language_set", lang=self._language))

        if self.config_manager:
            try:
                self.config_manager.apply_pip_index_by_language(self._language)
            except Exception:
                pass

    def on_load(self) -> None:
        get_i18n().set_language(DEFAULT_LANGUAGE)
        self._print_banner()
        self.logger.info(
            f"{ColorFormat.GOLD}LumenBridge{ColorFormat.RESET} {_t('plugin.loading')}"
        )

    def on_enable(self) -> None:
        try:
            self._main_thread_id = threading.get_ident()
            # 本地图片仅允许读插件数据目录，防任意路径外发服务器文件
            set_local_image_roots([Path(self.data_folder)])
            # 日志三通：后台线程日志调度回主线程，避免与 Windows replxx 竞争崩溃
            self._raw_logger = self.logger
            self._tee_logger = LoggerTee(
                self.logger,
                self.log_buffer,
                main_thread_dispatch=lambda fn: self.server.scheduler.run_task(self, fn, delay=1),
            )

            self.config_manager = ConfigManager(self.data_folder, self._tee_logger)

            self._init_i18n()

            self.bus = EventBus(self._tee_logger)

            self.connections = ConnectionManager(
                self.data_folder,
                self._tee_logger,
                legacy=self.config_manager.legacy_connection or None,
            )
            self.config_manager.attach_connections(self.connections)

            self._rebuild_bot_profiles_baseline()
            self.hub = AdapterHub(self._tee_logger, self.bus, self.connections)
            self.adapter = self.hub

            self.dispatcher = EventDispatcher(self.hub, self.bus, self._tee_logger)

            self.whitelist_module = WhitelistModule(self)
            self.chat_sync_module = ChatSyncModule(self)
            self.regex_module = RegexEngineModule(self)
            self.chat_filter = ChatFilterModule(self)
            self.group_bind_module = GroupBindModule(self)
            self.admin_command_module = AdminCommandModule(self)

            self.bus.on("bot.online", self._on_bot_online)
            self.bus.on("bot.offline", self._on_bot_offline)

            self.register_events(self)

            self.env_pool = EnvPool(self)
            self.dispatcher.env_pool = self.env_pool
            self.subplugin_manager = SubPluginManager(self)
            self.subplugin_manager.load_all()

            # 市场网络检查绝不在游戏主线程执行，也不自动安装
            self.marketplace = MarketplaceClient(self)
            if self._market_tasks_enabled():
                self._ensure_market_thread()

            self._reload_webui()

            self.hub.sync_from_manager()

            mode = self._connection_mode_summary()
            (self._tee_logger or self.logger).info(
                f"{ColorFormat.GREEN}✔ {_t('plugin.enabled', mode=mode)}{ColorFormat.RESET}"
            )
        except Exception as e:
            (self._tee_logger or self.logger).error(_t("plugin.enable_failed", error=e))
            raise

    def _connection_mode_summary(self) -> str:
        """当前启用的连接模式摘要（保持顺序去重）。

        优先取 hub 运行中适配器模式，无实例时退回已启用的卡片名称。
        """
        if self.hub is not None:
            modes = [a.mode_name for a in self.hub.all()]
            if modes:
                return " / ".join(dict.fromkeys(modes))
        if self.connections is not None:
            names = [
                str(a.get("name") or a.get("type") or "").strip()
                for a in self.connections.adapters_view()
                if a.get("enabled")
            ]
            names = [n for n in names if n]
            if names:
                return " / ".join(dict.fromkeys(names))
        return _t("plugin.no_adapter_enabled")

    def _print_banner(self) -> None:
        """加载横幅：LumenBridge ASCII Logo + 版本与标语（on_load 时打印一次）。"""
        for line in _BANNER_LINES:
            left = line[:_BANNER_SPLIT].rstrip()
            right = line[_BANNER_SPLIT:].rstrip()
            colored = f"{ColorFormat.GOLD}{left}"
            if right:
                colored += f"{ColorFormat.AQUA}{right}"
            self.logger.info(f"{colored}{ColorFormat.RESET}")
        self.logger.info(
            f"{ColorFormat.GOLD}➤ LumenBridge {ColorFormat.WHITE}v{self.VERSION} "
            f"{ColorFormat.GRAY}{_t('plugin.tagline')}{ColorFormat.RESET}"
        )

    def on_disable(self) -> None:
        self._market_check_stop.set()
        # 每步独立 try/except，避免单步异常阻断后续清理导致资源泄漏
        log = self._tee_logger or self.logger
        reloading = self._is_reload_pending()
        for cleanup in (
            lambda: self.webui.stop() if self.webui else None,
            lambda: self.subplugin_manager.unload_all() if self.subplugin_manager else None,
            lambda: self.chat_sync_module.on_server_stop() if (self.chat_sync_module and not reloading) else None,
            lambda: self.hub.stop_all() if self.hub else None,
            lambda: self.bus.remove_all() if self.bus else None,
        ):
            try:
                cleanup()
            except Exception as e:
                log.error(_t("plugin.stop_exception", error=e))
        # 与 _on_bot_online 的 check-then-set 原子化，防停用中 bot 上线重置 _started
        with self._bot_profile_lock:
            self._started = False
        self.webui = None
        self.subplugin_manager = None
        self.chat_sync_module = None
        self.hub = None
        self.adapter = None
        self.bus = None
        self.dispatcher = None
        self.env_pool = None
        self.whitelist_module = None
        self.regex_module = None
        self.chat_filter = None
        self.group_bind_module = None
        self.admin_command_module = None
        self.marketplace = None
        # 失效 pip manager 缓存，避免复用旧 config_manager.data
        with self._pip_manager_lock:
            self._pip_manager = None
        self.config_manager = None
        self.connections = None
        with self._bot_profile_lock:
            self._bot_profiles.clear()
        self._tee_logger = None
        self._raw_logger = None
        self.logger.info(_t("plugin.disabled"))

    def _market_tasks_enabled(self) -> bool:
        """市场检查线程是否应运行（市场 check_on_start 或框架自动更新任一开启）。"""
        if not self.config_manager:
            return False
        market_cfg = self.config_manager.data.get("marketplace", {})
        updates_cfg = self.config_manager.data.get("updates", {})
        market_check = isinstance(market_cfg, dict) and bool(market_cfg.get("enable")) and bool(market_cfg.get("check_on_start", True))
        auto_update = isinstance(updates_cfg, dict) and bool(updates_cfg.get("enable", True)) and bool(updates_cfg.get("auto_update", True))
        return market_check or auto_update

    def _check_market_updates_background(self) -> None:
        """周期性市场更新检查（间隔由 marketplace.check_interval_seconds 控制）。

        子插件只记录更新（安装需管理员确认）；框架本体自动下载暂存但不自动
        生效——reload 会重载全服插件且只能在命令上下文安全触发，须管理员
        执行 /lumen update framework -y 确认。
        """
        market_cfg = self.config_manager.data.get("marketplace", {}) if self.config_manager else {}
        interval = _MARKET_CHECK_INTERVAL
        if isinstance(market_cfg, dict):
            try:
                interval = int(market_cfg.get("check_interval_seconds", _MARKET_CHECK_INTERVAL) or _MARKET_CHECK_INTERVAL)
            except (TypeError, ValueError):
                interval = _MARKET_CHECK_INTERVAL
        interval = max(60, min(interval, 7 * 86400))
        while not self._market_check_stop.is_set():
            client = self.marketplace
            if client is None:
                return
            self._run_market_check_once(client)
            if self._market_check_stop.wait(interval):
                return

    def _ensure_market_thread(self) -> None:
        """按需启动市场检查线程（on_enable 与 /lumen reload 共用）。

        幂等：先清停止信号，已有存活线程不重复启动，防止 reload 叠加线程。
        """
        self._market_check_stop.clear()
        thread = self._market_thread
        if thread is not None and thread.is_alive():
            return
        self._market_thread = threading.Thread(
            target=self._check_market_updates_background,
            name="LumenBridge-MarketCheck",
            daemon=True,
        )
        self._market_thread.start()

    def _run_market_check_once(self, client: Any) -> None:
        """执行一轮市场更新检查：子插件记录更新；框架本体自动暂存并提示。"""
        log = self._tee_logger or self.logger
        if client.enabled:
            try:
                updates = client.check_subplugin_updates()
                available = [name for name, info in updates.items() if info.get("available")]
                if available:
                    log.info("[Market] 子插件有可用更新: " + ", ".join(available))
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[Market] 更新检查失败: {exc}")
        updates_cfg = self.config_manager.data.get("updates", {}) if self.config_manager else {}
        if not (isinstance(updates_cfg, dict) and updates_cfg.get("enable", True) and updates_cfg.get("auto_update", True)):
            return
        try:
            info = client.framework_update_info()
            if not info.get("available"):
                return
            version = str((info.get("latest") or {}).get("version") or "?")
            try:
                client.stage_framework_update(log=lambda msg: log.info(f"[Update] {msg}"))
                log.info(
                    f"[Update] LumenBridge v{version} 已下载校验并暂存就绪（不会自动生效）。"
                    f"确认更新请执行 /lumen update framework -y。"
                    f"注意：热重载等同 /reload，会重载服务器内所有插件。"
                )
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[Update] 自动暂存新版本 v{version} 失败: {exc}")
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[Update] 框架更新检查失败: {exc}")

    @staticmethod
    def _qq_avatar_url(qq: int) -> str:
        """返回公开 QQ 头像地址；无有效 QQ 时由前端显示本地占位。"""
        return f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=100" if qq > 0 else ""

    def bot_profiles_snapshot(self) -> list[dict[str, Any]]:
        """供 Web 线程读取全部机器人账号资料（多账号卡片）。"""
        with self._bot_profile_lock:
            return [dict(p) for p in self._bot_profiles.values()]

    def bot_profile_snapshot(self) -> dict[str, Any]:
        """兼容视图：首个机器人账号资料。"""
        profiles = self.bot_profiles_snapshot()
        return profiles[0] if profiles else {}

    def _rebuild_bot_profiles_baseline(self) -> None:
        """按 connections.json 重建各适配器的资料基线（未连接也显示卡片）。"""
        if not self.connections:
            return
        # 持锁快照，避免与 WebUI 并发 CRUD 冲突
        adapters_view = self.connections.adapters_view()
        # hub.get 触及内部锁，须在 _bot_profile_lock 外先收集
        live_states: dict[str, bool] = {}
        if self.hub:
            for cfg in adapters_view:
                if not cfg.get("enabled"):
                    continue
                aid = str(cfg.get("id") or "")
                live = self.hub.get(aid)
                live_states[aid] = bool(live is not None and live.is_connected)
        with self._bot_profile_lock:
            rebuilt: dict[str, dict[str, Any]] = {}
            for cfg in adapters_view:
                if not cfg.get("enabled"):
                    continue
                aid = str(cfg.get("id") or "")
                prev = self._bot_profiles.get(aid) or {}
                is_official = str(cfg.get("type")) == "qqofficial"
                try:
                    qq = int(cfg.get("bot_qq", 0) or 0)
                except (TypeError, ValueError):
                    qq = 0
                rebuilt[aid] = {
                    "adapter_id": aid,
                    "adapter_name": str(cfg.get("name") or ""),
                    "adapter_type": str(cfg.get("type") or ""),
                    "qq": qq,
                    "nickname": str(prev.get("nickname") or ""),
                    "avatar_url": self._qq_avatar_url(qq),
                    "app_id": str(cfg.get("app_id", "") or "") if is_official else "",
                    "connected": live_states.get(aid, False),
                    "source": "config",
                }
            self._bot_profiles = rebuilt

    def _update_bot_profile(self, adapter: Any, data: Any) -> None:
        """``get_login_info`` 回调（运行在 WS 线程）：更新对应适配器的账号资料。"""
        if not isinstance(data, dict) or adapter is None:
            return
        aid = str(getattr(adapter, "adapter_id", "") or "")
        nickname = str(data.get("nickname") or "").strip()
        try:
            qq = int(data.get("user_id") or 0)
        except (TypeError, ValueError):
            qq = 0
        with self._bot_profile_lock:
            prev = self._bot_profiles.get(aid) or {}
            if not qq:
                qq = int(prev.get("qq") or 0)
            self._bot_profiles[aid] = {
                "adapter_id": aid,
                "adapter_name": str(
                    getattr(adapter, "adapter_name", "") or prev.get("adapter_name") or ""
                ),
                "adapter_type": str(
                    getattr(adapter, "adapter_type", "") or prev.get("adapter_type") or ""
                ),
                "qq": qq,
                "nickname": nickname or str(prev.get("nickname") or ""),
                "avatar_url": self._qq_avatar_url(qq),
                "app_id": str(data.get("app_id") or prev.get("app_id") or ""),
                "connected": bool(getattr(adapter, "is_connected", False)),
                "source": "onebot",
            }

    def reload_onebot_connection(self) -> None:
        """按 connections.json 最新状态差量重建适配器。

        未变化的适配器保持连接不中断；事件总线与模块引用不变（门面对象恒为 hub）。
        """
        if not self.connections or not self.hub:
            return
        self.connections.load()
        self.hub.sync_from_manager()

        for module in (self.chat_sync_module, self.whitelist_module, self.regex_module):
            if module:
                module.adapter = self.hub
        if self.subplugin_manager:
            with self.subplugin_manager._lock:
                for subplugin in self.subplugin_manager.subplugins.values():
                    if subplugin.context:
                        subplugin.context.QClient = self.hub

        self._rebuild_bot_profiles_baseline()

        summary = self._connection_mode_summary()
        (self._tee_logger or self.logger).info(
            _t("plugin.connection_reloaded", mode=summary)
        )

    def _reload_webui(self) -> None:
        """按最新配置启停 / 刷新 WebUI（enable、host、port、password、secret 热生效）。

        既有实例仅刷新运行参数（扩展注册表与任务状态保留）；enable 由关到
        开时才补建实例。
        """
        conf = self.config_manager.data.get("webui", {}) if self.config_manager else {}
        if not isinstance(conf, dict):
            conf = {}
        if not conf.get("enable", True):
            if self.webui is not None and self.webui.is_running:
                self.webui.stop()
            return
        if self.webui is None:
            self.webui = WebUIServer(self)
            if self.subplugin_manager is not None:
                # 持锁快照：安装/卸载线程并发增删该 dict，裸迭代会 RuntimeError
                with self.subplugin_manager._lock:
                    pending = [sp for sp in self.subplugin_manager.subplugins.values() if sp.loaded and sp.context]
                for sp in pending:
                    sp.context.web._flush_pending()
            self.webui.start()
            return
        # 曾停掉的实例须显式 start（refresh_config 不重启监听）
        if not self.webui.is_running:
            self.webui.start()
            return
        self.webui.refresh_config()

    def _on_bot_online(self, adapter: Any = None) -> None:
        # WS 线程回调，必须用线程安全的 tee logger
        name = str(getattr(adapter, "display_name", "") or "")
        if not getattr(adapter, "suppress_connection_log", False):
            (self._tee_logger or self.logger).info(_t("plugin.bot_connected", name=name))
        if adapter is not None:
            adapter.get_login_info(
                lambda data, a=adapter: self._update_bot_profile(a, data)
            )
        elif self.hub:
            for online_adapter in self.hub.connected():
                online_adapter.get_login_info(
                    lambda data, a=online_adapter: self._update_bot_profile(a, data)
                )
        # check-then-set 原子化；网络调用留在锁外
        with self._bot_profile_lock:
            if self._started:
                return
            self._started = True
        # 同进程 reload 不是真实开服，跳过开服播报
        if self.chat_sync_module and self._is_new_server_process():
            self.chat_sync_module.on_server_start()

    def note_reload_intent(self) -> None:
        """标记"全服 reload 即将发生"（/reload 命令或框架更新）。

        供 on_disable 判定：窗口内禁用属 reload 流程而非真实停服，
        跳过关服播报；marketplace 框架更新（phase2 server.reload）前调用。
        """
        self._reload_requested_at = time.time()

    def _is_reload_pending(self) -> bool:
        """on_disable 时是否处于 reload 意图窗口内。"""
        try:
            return (time.time() - self._reload_requested_at) < _RELOAD_INTENT_WINDOW
        except (TypeError, ValueError):
            return False

    def _is_new_server_process(self) -> bool:
        """本次启用是否为全新进程开服（False = 同进程 reload 重启）。

        server.start_time 在 reload 前后不变、真重启才变化，与数据目录中
        持久化的上次记录比较即可区分；无法判断时保守返回 True（维持播报）。
        """
        try:
            current = self.server.start_time
            path = Path(self.data_folder) / _SERVER_START_TIME_FILE
            saved = ""
            if path.is_file():
                saved = path.read_text(encoding="utf-8").strip()
            current_str = str(getattr(current, "isoformat", lambda: current)())
            if saved and saved == current_str:
                return False
            path.write_text(current_str, encoding="utf-8")
            return True
        except Exception:
            return True

    def _note_reload_if_reload_command(self, command: Any) -> None:
        """命令为全服 reload 时记录意图（玩家 /reload 与控制台 reload）。"""
        try:
            head = str(command).strip().lstrip("/").split(None, 1)[0].lower()
        except Exception:
            return
        if head == "reload":
            self.note_reload_intent()

    @event_handler
    def _on_player_command_reload_probe(self, event: PlayerCommandEvent) -> None:
        """玩家命令探测：捕获 /reload（仅全服 reload，不含 /lumen reload）。"""
        self._note_reload_if_reload_command(getattr(event, "command", ""))

    @event_handler
    def _on_server_command_reload_probe(self, event: ServerCommandEvent) -> None:
        """控制台命令探测：捕获 reload（含 WebUI 控制台转发的命令）。"""
        self._note_reload_if_reload_command(getattr(event, "command", ""))

    def _on_bot_offline(self, adapter: Any = None) -> None:
        """断线回调（WS 线程）：把对应适配器的资料卡片连接状态置回 False。"""
        aid = str(getattr(adapter, "adapter_id", "") or "")
        if not aid:
            return
        with self._bot_profile_lock:
            profile = self._bot_profiles.get(aid)
            if profile is not None:
                profile["connected"] = False

    def run_on_main(self, func: Callable[[], None], delay: int = 1) -> None:
        """从 WS 线程安全调度回游戏主线程执行。"""
        self.server.scheduler.run_task(self, func, delay=delay)

    def is_on_main_thread(self) -> bool:
        """当前代码是否运行在服务器主线程。

        主线程上「调度+阻塞等待」会自死锁，须改为直接同步调用。
        """
        return threading.get_ident() == self._main_thread_id

    def call_on_main(
        self, func: Callable[[], Any], timeout: float = 5.0, default: Any = None
    ) -> Any:
        """把 func 调度到主线程执行并阻塞等待返回值（同步主线程桥）。

        已在主线程则直接执行（调度会自死锁）；超时/异常返回 default，
        超时后排队任务经 cancelled 标志跳过，避免副作用延迟发生。
        供子插件在 OneBot/WebUI 线程安全触碰 Endstone API。
        """
        if self.is_on_main_thread():
            try:
                return func()
            except Exception:
                return default
        box: list[Any] = [default]
        done = threading.Event()
        cancelled = threading.Event()

        def _run() -> None:
            if cancelled.is_set():
                done.set()
                return
            try:
                box[0] = func()
            except Exception:
                box[0] = default
            finally:
                done.set()

        try:
            self.server.scheduler.run_task(self, _run, delay=0)
        except Exception:
            # 调度失败（插件已停用/调度器不可用）：兑现"异常返回 default"契约
            return default
        if not done.wait(timeout):
            cancelled.set()
            return default
        return box[0]

    def group_allowed(self, pack: dict[str, Any]) -> bool:
        """来源群是否允许处理：属于任一启用适配器的群列表。

        未配置任何群列表时默认放行所有群（AstrBot 群号在其插件端配置、
        QQ 官方 openid 可后置抄录均依赖此行为）；配置了则仅命中列表放行。
        QQ 官方群标识为 group_openid 字符串，统一用字符串比较。
        """
        gid = pack.get("group_id")
        if gid is None:
            return False
        key = str(gid)
        connections = self.connections
        if connections is None:
            return False
        # getattr 兼容测试桩
        key_set = getattr(connections, "group_key_set", None)
        configured = key_set() if callable(key_set) else frozenset(connections.all_group_keys())
        if not configured:
            return True
        if key in configured:
            return True
        adapter_id = str(pack.get("_lumen_adapter_id", "") or "")
        # getattr 兼容只有 get() 的桩
        if adapter_id:
            view = getattr(connections, "get_view", None)
            cfg = view(adapter_id) if callable(view) else connections.get(adapter_id)
        else:
            cfg = None
        if cfg is not None and cfg.get("enabled"):
            groups = connections.parse_groups_loose(cfg.get("main_group"))
            return key in groups or not groups
        return False

    def _forward_cancelled_mode(self) -> str:
        """读取 chat.forward_cancelled 策略（auto/always/never，非法值回退 auto）。"""
        cm = getattr(self, "config_manager", None)
        try:
            cfg = cm.data.get("chat", {}) if cm else {}
            mode = str(cfg.get("forward_cancelled", "auto"))
        except Exception:
            return "auto"
        return mode if mode in ("auto", "always", "never") else "auto"

    @event_handler(priority=EventPriority.MONITOR)
    def on_player_chat(self, event: PlayerChatEvent) -> None:
        # 三态判定（见 modules/chat_probe.py）：已取消但有匹配广播=美化插件重发，照常转发；
        # 已取消且无匹配=被抑制，不转发。chat.forward_cancelled 可覆盖。
        evidence = self._chat_probe.absorb_evidence(event.player.name, event.message)
        mode = self._forward_cancelled_mode()
        if self._chat_debug:
            self.logger.info(
                f"[chatdbg] CHAT player={event.player.name} msg={event.message!r} "
                f"cancelled={event.is_cancelled} evidence={evidence!r} mode={mode} "
                f"thread={threading.get_ident()}"
            )
        if event.is_cancelled and (mode == "never" or (mode == "auto" and not evidence)):
            if self._chat_debug:
                self.logger.info(
                    f"[chatdbg] SUPPRESSED player={event.player.name} msg={event.message!r} "
                    f"mode={mode} probe={self._chat_probe.dump_debug()}"
                )
            return
        name = event.player.name
        message = event.message
        if self.chat_sync_module:
            self.chat_sync_module.on_player_chat(name, message)
        if self.regex_module:
            self.regex_module.on_mc_player_chat(name, message)
        if self.bus:
            self.bus.emit("mc.player_chat", name, message)

    @event_handler(priority=EventPriority.MONITOR)
    def on_broadcast_message(self, event: BroadcastMessageEvent) -> None:
        """记录广播供吸收探针匹配；被取消的广播未送达玩家，不计入。"""
        if event.is_cancelled:
            return
        if self._chat_debug:
            self.logger.info(f"[chatdbg] BROADCAST msg={event.message!r} thread={threading.get_ident()}")
        self._chat_probe.record_broadcast(event.message)

    @event_handler(priority=EventPriority.MONITOR)
    def on_player_join(self, event: PlayerJoinEvent) -> None:
        if getattr(event, "is_cancelled", False):
            return
        name = event.player.name
        if self.chat_sync_module:
            self.chat_sync_module.on_player_join(name)
        if self.regex_module:
            self.regex_module.on_mc_player_join(name)
        if self.bus:
            self.bus.emit("mc.player_join", name)

    @event_handler(priority=EventPriority.MONITOR)
    def on_player_quit(self, event: PlayerQuitEvent) -> None:
        if getattr(event, "is_cancelled", False):
            return
        name = event.player.name
        if self.chat_sync_module:
            self.chat_sync_module.on_player_quit(name)
        if self.regex_module:
            self.regex_module.on_mc_player_left(name)
        if self.bus:
            self.bus.emit("mc.player_left", name)

    @event_handler(priority=EventPriority.MONITOR)
    def on_player_death(self, event: PlayerDeathEvent) -> None:
        if getattr(event, "is_cancelled", False):
            return
        death_message = self._resolve_death_message(event)
        if self.chat_sync_module:
            self.chat_sync_module.on_player_death(death_message)
        if self.bus:
            self.bus.emit("mc.player_death", event.player.name, death_message)

    def _resolve_death_message(self, event: PlayerDeathEvent) -> str:
        """将死亡消息解析为可读文本。

        ``death_message`` 可能是 ``str``/``Translatable``/``None``；后者须用
        ``server.language.translate`` 翻译，直接 ``str()`` 只会得到对象 repr。
        """
        msg = event.death_message
        if not msg:
            return _t("plugin.death_fallback", player=event.player.name)
        if isinstance(msg, str):
            return msg
        try:
            translated = self.server.language.translate(msg, event.player.locale)
            if translated:
                return translated
        except Exception:
            pass
        try:
            text = getattr(msg, "text", "") or ""
            params = [str(p) for p in (getattr(msg, "params", None) or [])]
            if text:
                for p in params:
                    text = text.replace("%s", p, 1)
                return text
        except Exception:
            pass
        return _t("plugin.death_fallback", player=event.player.name)

    def register_command(
        self,
        name: str,
        handler: Callable[[Any, list[str]], bool],
        description: str = "",
        aliases: list[str] | None = None,
        usages: list[str] | None = None,
    ) -> bool:
        """插件对象上的 register_command 兼容入口。

        子插件经 ``lumen.plugin.register_command(...)`` 注册命令；加载期间
        转发给当前上下文（归属与卸载清理同上下文注册）。
        """
        return plugin_register_command_compat(self, name, handler, description, aliases, usages)

    def on_command(self, sender: CommandSender, command: Command, args: list[str]) -> bool:
        if command.name != "lumen":
            entry = getattr(self, "_lumen_sub_commands", {}).get(command.name)
            if entry is None:
                return False
            handler = entry.get("handler")
            try:
                # 贪心 usage 使剩余内容作为单字符串到达，统一展开为 token 列表
                tokens = [tok for arg in args for tok in str(arg).split()]
                return bool(handler(sender, tokens)) if callable(handler) else False
            except Exception as e:  # noqa: BLE001
                self.logger.error(f"/{command.name}: {e}")
                sender.send_message(f"{ColorFormat.RED}/{command.name} execution failed: {e}{ColorFormat.RESET}")
                return False

        action = args[0].lower() if args else "status"

        if action not in _LUMEN_ACTIONS:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.unknown_action', action=action)}{ColorFormat.RESET}")
            return True

        # 密码重置仅限控制台：被盗 OP 不得借此接管 WebUI（可安装子插件=任意代码执行）
        if action == "password":
            return self._handle_password_command(sender, args[1:] if len(args) > 1 else [])

        # 监听地址切换仅限控制台：0.0.0.0 会把面板暴露到公网，属运维决策
        if action == "webui-host":
            return self._handle_webui_host_command(sender, args[1:] if len(args) > 1 else [])

        # config_manager 为 None 时默认拒绝（安全降级）
        if self.config_manager:
            allowed, reason_key = self.config_manager.check_command_permission(sender, action)
            if not allowed:
                sender.send_message(f"{ColorFormat.RED}{_t(reason_key)}{ColorFormat.RESET}")
                return True
        else:
            sender.send_message(f"{ColorFormat.RED}{_t('commands.config_unavailable')}{ColorFormat.RESET}")
            return True

        if action == "pip":
            return self._handle_pip_command(sender, args[1:] if len(args) > 1 else [])

        if action == "update":
            return self._handle_update_command(sender, args[1:] if len(args) > 1 else [])

        if action == "status":
            adapter_lines: list[str] = []
            if self.hub:
                for item in self.hub.status():
                    if not item["enabled"]:
                        state = ColorFormat.GRAY + _t("plugin.command.state_disabled")
                    elif item["connected"]:
                        state = ColorFormat.GREEN + _t("plugin.command.state_connected")
                    else:
                        state = ColorFormat.RED + _t("plugin.command.state_disconnected")
                    groups = ", ".join(str(g) for g in item["groups"]) or _t("plugin.command.status_no_group")
                    adapter_lines.append(
                        f" - {item['name']} [{item['type']}] ({state}{ColorFormat.RESET}) "
                        f"{_t('plugin.command.status_main_group', group=groups)}"
                    )
            rules = len(self.regex_module.rules) if self.regex_module else 0
            bindings = len(self.whitelist_module.snapshot()) if self.whitelist_module else 0
            if self.subplugin_manager:
                # 持锁快照：WebUI 安装/卸载线程并发增删 subplugins dict
                with self.subplugin_manager._lock:
                    sub_count = sum(1 for sp in self.subplugin_manager.subplugins.values() if sp.loaded)
                    sub_total = len(self.subplugin_manager.subplugins)
            else:
                sub_count = sub_total = 0
            webui_state = (
                f"{ColorFormat.GREEN}{self.webui.url}" if self.webui and self.webui.is_running
                else f"{ColorFormat.RED}{_t('plugin.command.state_disabled')}"
            )
            sender.send_message(
                f"{ColorFormat.GOLD}{_t('plugin.command.status_title')}{ColorFormat.RESET}\n"
                + "\n".join(adapter_lines)
                + f"\n{_t('plugin.command.status_rule_count', count=rules)} | "
                f"{_t('plugin.command.status_whitelist', count=bindings)} | "
                f"{_t('plugin.command.status_subplugins', loaded=sub_count, total=sub_total)}\n"
                f"{_t('plugin.command.status_webui', state=webui_state)}{ColorFormat.RESET}"
            )
            return True

        if action == "reload":
            try:
                self.config_manager.load()
                self._init_i18n()
                self.reload_onebot_connection()
                self._reload_webui()
                # 失效 pip 缓存；加锁避免与 _get_pip_manager 双检锁竞态
                with self._pip_manager_lock:
                    self._pip_manager = None
                count = self.regex_module.reload_rules() if self.regex_module else 0
                sub_count = self.subplugin_manager.reload_all() if self.subplugin_manager else 0
                if self.marketplace is not None and self._market_tasks_enabled():
                    self._ensure_market_thread()
                sender.send_message(
                    f"{ColorFormat.GREEN}{_t('plugin.command.reload_success', rules=count, subplugins=sub_count)}"
                    f"{ColorFormat.RESET}"
                )
            except Exception as e:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.reload_failed', error=e)}{ColorFormat.RESET}")
            return True

        if action == "plugins":
            lines = self.subplugin_manager.status_text_lines() if self.subplugin_manager else [_t("plugin.command.plugins_list_empty")]
            sender.send_message(
                f"{ColorFormat.GOLD}{_t('plugin.command.plugins_list_title')}{ColorFormat.RESET}\n"
                + "\n".join(lines)
            )
            return True

        if action == "say":
            if len(args) < 2 or not args[1]:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.say_usage')}{ColorFormat.RESET}")
                return True
            if self.adapter and self.adapter.is_connected:
                text = args[1]
                groups = (
                    self.connections.all_group_keys()
                    if self.connections
                    else [str(g) for g in self.config_manager.main_groups]
                )
                if not groups:
                    sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.say_no_group')}{ColorFormat.RESET}")
                    return True
                line = _t("plugin.command.say_broadcast_format", sender=sender.name, text=text)
                for gid in groups:
                    self.adapter.send_group_msg(gid, line)
                sender.send_message(f"{ColorFormat.GREEN}{_t('plugin.command.say_success', count=len(groups))}{ColorFormat.RESET}")
            else:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.say_failed')}{ColorFormat.RESET}")
            return True

        return True

    def _get_pip_manager(self):
        """获取或懒构造 PipManager（线程安全，双检锁）。"""
        cached = getattr(self, "_pip_manager", None)
        if cached is not None:
            return cached
        if not self.config_manager:
            return None
        log = self._cmd_log()
        with self._pip_manager_lock:
            cached = getattr(self, "_pip_manager", None)
            if cached is not None:
                return cached
            mgr = PipManager(self.config_manager.data, log)
            self._pip_manager = mgr
            return mgr

    def _handle_password_command(self, sender: CommandSender, args: list[str]) -> bool:
        """处理 /lumen password [新密码]：重置 WebUI 管理员密码（仅限控制台）。

        无参数 = 清除并生成随机密码打印到控制台；带参数 = 哈希落盘实时生效。
        两种路径均使已签发 token 失效；WebUI 未启用时仅写配置，下次启动生效。
        """
        from endstone.command import ConsoleCommandSender  # type: ignore

        if not isinstance(sender, ConsoleCommandSender):
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.password_console_only')}{ColorFormat.RESET}")
            return True

        if self.config_manager is None:
            sender.send_message(f"{ColorFormat.RED}{_t('commands.config_unavailable')}{ColorFormat.RESET}")
            return True

        webui = self.webui
        raw = str(args[0]) if args else ""
        pw = raw.strip()
        if raw and not pw:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.password_invalid')}{ColorFormat.RESET}")
            return True

        if webui is None:
            try:
                if pw:
                    from .webui.auth import hash_password
                    self.config_manager.apply_patch({"webui": {"password": hash_password(pw)}})
                else:
                    self.config_manager.apply_patch({"webui": {"password": "*"}})
                sender.send_message(f"{ColorFormat.GREEN}{_t('plugin.command.password_staged')}{ColorFormat.RESET}")
            except Exception as e:  # noqa: BLE001
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.password_failed', error=e)}{ColorFormat.RESET}")
            return True

        if not pw:
            new_pw = webui.clear_webui_password()
            # 随机密码只走 stdout，避免被 WebUI 日志/SSE 回看
            print(f"[WebUI] {_t('plugin.random_password', password=new_pw)}", flush=True)
            sender.send_message(f"{ColorFormat.GREEN}{_t('plugin.command.password_cleared')}{ColorFormat.RESET}")
            return True

        try:
            webui.set_webui_password(pw)
            sender.send_message(f"{ColorFormat.GREEN}{_t('plugin.command.password_set_ok')}{ColorFormat.RESET}")
        except ValueError:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.password_invalid')}{ColorFormat.RESET}")
        except Exception as e:  # noqa: BLE001
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.password_failed', error=e)}{ColorFormat.RESET}")
        return True

    def _handle_webui_host_command(self, sender: CommandSender, args: list[str]) -> bool:
        """处理 /lumen webui-host [local|public|<IP>]：切换 WebUI 监听地址（仅限控制台）。

        local = 127.0.0.1（仅本机），public = 0.0.0.0（所有接口），
        其余参数按具体 IP 校验。写入配置立即生效：运行中则重启监听 socket，
        未运行则写入配置供下次启动使用。
        """
        from endstone.command import ConsoleCommandSender  # type: ignore

        if not isinstance(sender, ConsoleCommandSender):
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.webui_host_console_only')}{ColorFormat.RESET}")
            return True

        if self.config_manager is None:
            sender.send_message(f"{ColorFormat.RED}{_t('commands.config_unavailable')}{ColorFormat.RESET}")
            return True

        tokens = [tok for tok in str(args[0]).split()] if args else []
        webui_conf = self.config_manager.data.get("webui", {})
        current = str(webui_conf.get("host") or "127.0.0.1") if isinstance(webui_conf, dict) else "127.0.0.1"

        if not tokens:
            sender.send_message(
                f"{ColorFormat.GOLD}{_t('plugin.command.webui_host_usage', host=current)}{ColorFormat.RESET}"
            )
            return True

        value = tokens[0]
        lowered = value.lower()
        if lowered == "local":
            host = "127.0.0.1"
        elif lowered == "public":
            host = "0.0.0.0"
        else:
            import ipaddress

            try:
                parsed = ipaddress.ip_address(value)
            except ValueError:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.webui_host_invalid', host=value)}{ColorFormat.RESET}")
                return True
            host = str(parsed)

        if host == current:
            sender.send_message(f"{ColorFormat.YELLOW}{_t('plugin.command.webui_host_same', host=host)}{ColorFormat.RESET}")
            return True

        try:
            self.config_manager.apply_patch({"webui": {"host": host}})
        except Exception as e:  # noqa: BLE001
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.webui_host_failed', error=e)}{ColorFormat.RESET}")
            return True

        webui = self.webui
        if webui is None:
            sender.send_message(f"{ColorFormat.GREEN}{_t('plugin.command.webui_host_staged', host=host)}{ColorFormat.RESET}")
            return True

        try:
            webui.refresh_config()
        except Exception as e:  # noqa: BLE001
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.webui_host_failed', error=e)}{ColorFormat.RESET}")
            return True

        display = f"[{host}]" if ":" in host else host
        suffix = _t("plugin.command.webui_host_all_hint", port=webui.port) if host == "0.0.0.0" else ""
        sender.send_message(
            f"{ColorFormat.GREEN}{_t('plugin.command.webui_host_applied', old=current, host=display)}{ColorFormat.RESET}{suffix}"
        )
        return True

    def _pip_async(self, sender: CommandSender, thread_name: str, work: Callable[[], Any], render: Callable[[Any], None]) -> None:
        """后台线程执行 work，结果调度回主线程 render（pip 子命令公共骨架）。

        work 抛异常时 render 收到 Exception 实例；回发失败只记日志。
        """
        log = self._cmd_log()

        def _run() -> None:
            try:
                payload = work()
            except Exception as exc:  # noqa: BLE001
                log.exception(f"{thread_name} thread error")
                payload = exc

            def _send_result() -> None:
                try:
                    render(payload)
                except Exception:  # noqa: BLE001
                    log.exception(f"{thread_name} result send failed")

            try:
                self.run_on_main(_send_result)
            except Exception:  # noqa: BLE001
                log.exception(f"{thread_name} result dispatch failed")

        threading.Thread(target=_run, name=thread_name, daemon=True).start()

    def _handle_pip_command(self, sender: CommandSender, args: list[str]) -> bool:
        """处理 /lumen pip install|list|uninstall 子命令。

        BDS 的 [message: message] 为贪心参数，"install xxx" 作为单字符串到达，
        须按空白展开再解析。
        """
        tokens = [tok for arg in args for tok in str(arg).split()]
        sub = tokens[0].lower() if tokens else "list"
        mgr = self._get_pip_manager()
        if mgr is None:
            sender.send_message(f"{ColorFormat.RED}{_t('pip.manager_unavailable')}{ColorFormat.RESET}")
            return True
        if not mgr.enable:
            sender.send_message(f"{ColorFormat.RED}{_t('pip.disabled')}{ColorFormat.RESET}")
            return True

        if sub == "install":
            if len(tokens) < 2:
                sender.send_message(f"{ColorFormat.RED}{_t('pip.cmd_install_usage')}{ColorFormat.RESET}")
                return True
            target = tokens[1]
            packages: list[str] = []
            if self.subplugin_manager:
                with self.subplugin_manager._lock:
                    sp = self.subplugin_manager.subplugins.get(target)
                if sp and sp.manifest.get("dependencies"):
                    packages = list(sp.manifest["dependencies"])
            if not packages:
                packages = tokens[1:]

            sender.send_message(f"{ColorFormat.GOLD}{_t('pip.cmd_installing', packages=' '.join(packages))}{ColorFormat.RESET}")

            def _work_install() -> tuple[bool, str, list[str]]:
                lines: list[str] = []
                # 与 WebUI/marketplace 安装路径互斥，防并发写损坏元数据
                with self._pip_serial_lock:
                    ok, msg = mgr.install(packages, on_log=lines.append)
                return ok, msg, lines

            def _render_install(payload: Any) -> None:
                if isinstance(payload, Exception):
                    sender.send_message(f"{ColorFormat.RED}{payload}{ColorFormat.RESET}")
                    return
                ok, msg, lines = payload
                for line in lines:
                    sender.send_message(line)
                color = ColorFormat.GREEN if ok else ColorFormat.RED
                sender.send_message(f"{color}{msg}{ColorFormat.RESET}")
                # reload_one 须在主线程执行
                if ok and self.subplugin_manager and target:
                    with self.subplugin_manager._lock:
                        sp_exists = target in self.subplugin_manager.subplugins
                    if sp_exists:
                        reloaded = self.subplugin_manager.reload_one(target)
                        reload_msg = _t("pip.cmd_reload_success" if reloaded else "pip.cmd_reload_failed", name=target)
                        rcolor = ColorFormat.GREEN if reloaded else ColorFormat.RED
                        sender.send_message(f"{rcolor}{reload_msg}{ColorFormat.RESET}")

            self._pip_async(sender, "LumenBridge-pip-install", _work_install, _render_install)
            return True

        if sub == "uninstall":
            if len(tokens) < 2:
                sender.send_message(f"{ColorFormat.RED}{_t('pip.cmd_uninstall_usage')}{ColorFormat.RESET}")
                return True
            package = tokens[1]

            def _work_uninstall() -> tuple[bool, str]:
                # 与 install 路径互斥，防并发损坏环境
                with self._pip_serial_lock:
                    return mgr.uninstall(package)

            def _render_uninstall(payload: Any) -> None:
                if isinstance(payload, Exception):
                    sender.send_message(f"{ColorFormat.RED}{payload}{ColorFormat.RESET}")
                    return
                ok, msg = payload
                color = ColorFormat.GREEN if ok else ColorFormat.RED
                sender.send_message(f"{color}{msg}{ColorFormat.RESET}")

            self._pip_async(sender, "LumenBridge-pip-uninstall", _work_uninstall, _render_uninstall)
            return True

        if sub == "list":

            def _work_list() -> list[dict[str, str]]:
                return mgr.list_packages()

            def _render_list(payload: Any) -> None:
                if isinstance(payload, Exception):
                    sender.send_message(f"{ColorFormat.RED}{payload}{ColorFormat.RESET}")
                    return
                pkgs = payload
                if not pkgs:
                    sender.send_message(f"{ColorFormat.YELLOW}{_t('pip.cmd_list_empty')}{ColorFormat.RESET}")
                    return
                sender.send_message(f"{ColorFormat.GOLD}{_t('pip.cmd_list_title', count=len(pkgs))}{ColorFormat.RESET}")
                lines = [f"{p.get('name', '?')}=={p.get('version', '?')}" for p in pkgs[:50]]
                sender.send_message("\n".join(lines))
                if len(pkgs) > 50:
                    sender.send_message(f"{ColorFormat.YELLOW}{_t('pip.cmd_list_truncated', total=len(pkgs))}{ColorFormat.RESET}")

            self._pip_async(sender, "LumenBridge-pip-list", _work_list, _render_list)
            return True

        sender.send_message(f"{ColorFormat.RED}{_t('pip.cmd_unknown_sub')}{ColorFormat.RESET}")
        return True

    def _sender_dispatch(self, sender: CommandSender, log_label: str) -> Callable[[str, str], None]:
        """构造后台线程结果回发器：异常只记日志（sender 可能已失效）。"""
        log = self._cmd_log()

        def _dispatch(color: str, text: str) -> None:
            try:
                sender.send_message(f"{color}{text}{ColorFormat.RESET}")
            except Exception:  # noqa: BLE001
                log.exception(f"{log_label} result dispatch failed")

        return _dispatch

    def _handle_update_command(self, sender: CommandSender, args: list[str]) -> bool:
        """处理 /lumen update <子插件名 | -A|--all> 子命令。

        下载安装耗时数秒至数分钟，与 pip 命令一致在后台线程执行、结果回发主线程。
        """
        tokens = [tok for arg in args for tok in str(arg).split()]
        if not tokens:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_usage')}{ColorFormat.RESET}")
            return True

        if tokens[0] in ("framework", "框架"):
            return self._handle_framework_update_command(sender, tokens[1:])

        update_all = tokens[0] in ("-A", "--all")
        target = "" if update_all else tokens[0]

        client = self.marketplace
        if client is None or not client.enabled:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_market_disabled')}{ColorFormat.RESET}")
            return True

        if not update_all:
            if self.subplugin_manager is None:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_manager_unavailable')}{ColorFormat.RESET}")
                return True
            with self.subplugin_manager._lock:
                sp = self.subplugin_manager.subplugins.get(target)
                origin = sp.manifest.get("_market", {}) if sp else None
            if sp is None:
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_unknown_plugin', name=target)}{ColorFormat.RESET}")
                return True
            if not isinstance(origin, dict) or origin.get("source") != "marketplace":
                sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_not_market', name=target)}{ColorFormat.RESET}")
                return True

        sender.send_message(
            f"{ColorFormat.GOLD}{_t('plugin.command.update_starting_all' if update_all else 'plugin.command.update_starting', name=target)}{ColorFormat.RESET}"
        )

        _thread_log = self._cmd_log()
        _dispatch = self._sender_dispatch(sender, "update command")

        def _run() -> None:
            def _log(msg: str) -> None:
                _thread_log.info(f"[Market] {msg}")

            try:
                if update_all:
                    result = client.update_all(log=_log)
                    total = int(result.get("total") or 0)
                    if not total:
                        self.run_on_main(lambda: _dispatch(ColorFormat.YELLOW, _t("plugin.command.update_none_available")))
                        return
                    ok = len(result.get("updated") or [])
                    fail = len(result.get("failed") or [])
                    lines = [
                        _t("plugin.command.update_success", name=str(i.get("name") or "?"), version=str(i.get("to_version") or "?"))
                        for i in result.get("updated") or []
                    ] + [
                        _t("plugin.command.update_failed", name=str(i.get("name") or "?"), error=str(i.get("error") or "?"))
                        for i in result.get("failed") or []
                    ]
                    summary_color = ColorFormat.GREEN if not fail else ColorFormat.YELLOW
                    summary = _t("plugin.command.update_all_result", ok=ok, fail=fail)

                    def _send_batch(summary_color: str = summary_color, summary: str = summary, lines: list[str] = lines) -> None:
                        _dispatch(summary_color, summary)
                        if lines:
                            _dispatch(ColorFormat.RESET, "\n".join(lines))

                    self.run_on_main(_send_batch)
                else:
                    result = client.update(target, "", update_dependencies=True, log=_log)
                    version = str(result.get("version") or "?")
                    self.run_on_main(
                        lambda: _dispatch(ColorFormat.GREEN, _t("plugin.command.update_success", name=target, version=version))
                    )
            except Exception as e:  # noqa: BLE001
                self._network_error_dispatch(
                    e, _dispatch, _thread_log,
                    lambda exc: _t("plugin.command.update_failed", name=target or "-A", error=str(exc)),
                )

        threading.Thread(target=_run, name="LumenBridge-subplugin-update", daemon=True).start()
        return True

    def _network_error_dispatch(self, exc: BaseException, dispatch, thread_log, fallback_msg) -> None:
        """更新类后台线程错误回发：网络失败给简洁提示，其余才带异常详情。

        网络超时/连接失败属于预期内故障，直接提示原因即可；只有真正的
        意外异常才打印堆栈辅助排查。fallback_msg(exc) 生成兜底提示文案。
        """
        kind = network_failure_kind(exc)
        if kind == "timeout":
            self.run_on_main(lambda: dispatch(ColorFormat.RED, _t("plugin.command.network_timeout")))
            return
        if kind == "network":
            self.run_on_main(lambda: dispatch(ColorFormat.RED, _t("plugin.command.network_error")))
            return
        thread_log.exception("update thread error")
        error = fallback_msg(exc)
        self.run_on_main(lambda: dispatch(ColorFormat.RED, error))

    def _handle_framework_update_command(self, sender: CommandSender, args: list[str]) -> bool:
        """处理 /lumen update framework [-y]：-y 一键检查→下载→无需确认自动热重载。

        ⚠ execute_framework_reload 只能在命令执行阶段（主线程命令上下文）
        触发：调度器任务内 reload 会因心跳迭代队列悬垂 SIGSEGV，后台线程
        会触碰 Level/PluginManager。-y 一键流程在后台线程完成下载后经
        safe_framework_reload 的两阶段 ghost 调度安全触发（任意线程可用）。
        """
        client = self.marketplace
        if client is None or not client.enabled:
            sender.send_message(f"{ColorFormat.RED}{_t('plugin.command.update_market_disabled')}{ColorFormat.RESET}")
            return True

        confirm = any(tok in ("-y", "--yes") for tok in args)
        _thread_log = self._cmd_log()
        _dispatch = self._sender_dispatch(sender, "framework update")

        if confirm:
            # 已有暂存：命令执行阶段直接热重载（唯一同步安全触发点）
            receipt = client.staged_framework_update()
            if receipt is not None:
                version = str(receipt.get("to_version") or "?")
                sender.send_message(
                    f"{ColorFormat.GOLD}{_t('plugin.command.framework_reload_start', version=version)}{ColorFormat.RESET}"
                )
                try:
                    result = client.execute_framework_reload(
                        log=lambda msg: _thread_log.info(f"[Update] {msg}")
                    )
                except Exception as e:  # noqa: BLE001
                    result = {"ok": False, "error": str(e)}
                if result.get("ok"):
                    _dispatch(
                        ColorFormat.GREEN,
                        _t("plugin.command.framework_reload_done", version=str(result.get("to_version") or version)),
                    )
                elif result.get("recovered_version"):
                    _dispatch(
                        ColorFormat.YELLOW,
                        _t(
                            "plugin.command.framework_recovered",
                            version=str(result.get("recovered_version")),
                            error=str(result.get("error") or "?"),
                        ),
                    )
                else:
                    _dispatch(
                        ColorFormat.RED,
                        _t("plugin.command.framework_apply_failed", error=str(result.get("error") or "?")),
                    )
                return True

        sender.send_message(f"{ColorFormat.GOLD}{_t('plugin.command.framework_checking')}{ColorFormat.RESET}")

        def _run_stage() -> None:
            try:
                info = client.framework_update_info()
                if not info.get("available"):
                    current = str(info.get("current_version") or "?")
                    self.run_on_main(
                        lambda: _dispatch(ColorFormat.GREEN, _t("plugin.command.framework_latest", version=current))
                    )
                    return
                version = str((info.get("latest") or {}).get("version") or "?")
                staging_key = (
                    "plugin.command.framework_auto_staging" if confirm
                    else "plugin.command.framework_staging"
                )
                self.run_on_main(
                    lambda: _dispatch(
                        ColorFormat.GOLD,
                        _t(staging_key, version=version),
                    )
                )
                client.stage_framework_update(log=lambda msg: _thread_log.info(f"[Update] {msg}"))
                if not confirm:
                    self.run_on_main(
                        lambda: _dispatch(ColorFormat.GOLD, _t("plugin.command.framework_ready", version=version))
                    )
                    return
                # -y 一键流程：下载完成无需确认，直接自动热重载
                result = client.safe_framework_reload(
                    log=lambda msg: _thread_log.info(f"[Update] {msg}")
                )
                if result.get("ok"):
                    self.run_on_main(
                        lambda: _dispatch(
                            ColorFormat.GREEN,
                            _t(
                                "plugin.command.framework_reload_done",
                                version=str(result.get("to_version") or version),
                            ),
                        )
                    )
                elif result.get("recovered_version"):
                    self.run_on_main(
                        lambda: _dispatch(
                            ColorFormat.YELLOW,
                            _t(
                                "plugin.command.framework_recovered",
                                version=str(result.get("recovered_version")),
                                error=str(result.get("error") or "?"),
                            ),
                        )
                    )
                else:
                    self.run_on_main(
                        lambda: _dispatch(
                            ColorFormat.RED,
                            _t("plugin.command.framework_apply_failed", error=str(result.get("error") or "?")),
                        )
                    )
            except Exception as e:  # noqa: BLE001
                self._network_error_dispatch(
                    e, _dispatch, _thread_log,
                    lambda exc: _t("plugin.command.framework_stage_failed", error=str(exc)),
                )

        threading.Thread(target=_run_stage, name="LumenBridge-framework-stage", daemon=True).start()
        return True


def _merge_subplugin_command_palette() -> None:
    """合并须在模块导入期：endstone 加载器导入后立即快照并冻结命令表。"""
    try:
        merge_command_palette_into(LumenBridgePlugin.commands, allowed_permissions=set(LumenBridgePlugin.permissions))
    except Exception:
        pass


_merge_subplugin_command_palette()
