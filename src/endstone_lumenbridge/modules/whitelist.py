"""QQ <-> XboxID 白名单绑定管理（双域存储）。

- 个人号域（domain="qq"）：绑定存于 whitelist.json，qid 为 QQ 号；
- QQ 官方域（domain="official"）：绑定存于 whitelist_official.json，qid 为 openid；
游戏侧命令成功后才提交本地数据，避免"提示成功但玩家仍在白名单"的错配。
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..i18n import t as _t
from .qq_bind_verify import reason_text as qq_bind_reason_text

if TYPE_CHECKING:
    from ..plugin import LumenBridgePlugin

CommandResult = dict[str, Any]

# BDS 白名单命令输出特征：新版本输出本地化 key，旧版本 / 已装语言包输出文本，两类都要识别。
_ADD_DUPLICATE_MARKERS = (
    "commands.allowlist.add.failed",
    "already in allow list",
    "already in the allow list",
    "already in allowlist",
    "already allowlisted",
    "已在白名单",
    "已在白名單",
    "已经在白名单",
    "重複的白名單",
    "重复的白名单",
)
_REMOVE_MISSING_MARKERS = (
    "commands.allowlist.remove.failed",
    "not in allow list",
    "not in the allow list",
    "not in allowlist",
    "not on the whitelist",
    "not in the whitelist",
    "不在白名单",
    "不在白名單",
    "未在白名单",
    "未在白名單",
)
_ADD_SUCCESS_MARKERS = (
    "commands.allowlist.add.success",
    "added",
    "已添加",
    "添加到白名单",
    "加入白名单",
)
_REMOVE_SUCCESS_MARKERS = (
    "commands.allowlist.remove.success",
    "removed",
    "已移除",
    "已从白名单",
    "已從白名單",
)
# pending 超时自愈：回调丢失（run_on_main 任务被丢弃）时防止用户被"操作进行中"永久锁死
_PENDING_TIMEOUT = 60.0

# Xbox 玩家名合法字符集：字母、数字、空格、下划线、连字符、点号，1-32 位。
# 名称拼入 whitelist 命令，入口处拒绝非法字符防破坏命令语法
_XBOX_NAME_RE = re.compile(r"^[A-Za-z0-9_. -]{1,32}$")

# QQ 号：5-11 位十进制、不以 0 开头（官方域「绑定 <QQ号> <名字>」识别用）
_QQ_NUMBER_RE = re.compile(r"^[1-9]\d{4,10}$")
# 官方域条目可携带的扩展字段；旧数据缺失时照常加载
_EXTRA_FIELDS = ("qq", "openid", "verified", "bound_at")


def _strip_outer_quotes(value: Any) -> str:
    """去掉外层引号并保留玩家名内部空格。"""
    name = str(value or "").strip()
    if len(name) >= 2 and name[0] == name[-1] == '"':
        name = name[1:-1].strip()
    return name


def parse_bind_arguments(
    text: Any, domain: str, conf: dict[str, Any]
) -> tuple[str | None, str]:
    """拆分「绑定」参数，返回 (QQ 号 | None, XboxID)。

    仅官方域且开关开启时才识别 QQ 号：至少两个 token、首 token 未加引号
    且为 5-11 位十进制数（不以 0 开头）；否则整段视为玩家名（可含空格）。
    """
    source = str(text or "").strip()
    name = _strip_outer_quotes(source)
    if domain != "official" or not conf.get("official_qq_bind_enable"):
        return None, name
    if source.startswith('"'):
        return None, name
    parts = name.split(None, 1)
    if len(parts) < 2 or not _QQ_NUMBER_RE.match(parts[0]):
        return None, name
    return parts[0], _strip_outer_quotes(parts[1])


class WhitelistModule:
    """QQ <-> XboxID 白名单绑定管理。"""

    def __init__(self, plugin: "LumenBridgePlugin") -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or plugin.logger
        self.bus = plugin.bus
        self.adapter = getattr(plugin, "adapter", None)

        # 运行数据统一存放于 data/ 子目录（见迁移脚本 migrate_storage.py）
        self.path = Path(plugin.data_folder) / "data" / "whitelist.json"
        self.path_official = Path(plugin.data_folder) / "data" / "whitelist_official.json"
        self._data_lock = threading.RLock()
        # pending 操作记录（key → 开始时刻）：带时间戳以便超时自愈
        self._pending_qq: dict[str, float] = {}
        self._pending_xbox: dict[str, float] = {}
        self.bindings: list[dict[str, Any]] = self._load(self.path)
        self.bindings_official: list[dict[str, Any]] = self._load(self.path_official)

        # 无条件注册事件，开关在 handler 内实时检查，/lumen reload 后立即生效
        self.bus.on("message.group.normal", self._on_group_message)
        self.bus.on("notice.group_decrease", self._on_group_decrease)

    @property
    def conf(self) -> dict[str, Any]:
        """白名单配置（实时读取，缓存旧引用会导致 /lumen reload 后不生效）。"""
        return self.plugin.config_manager.whitelist

    @staticmethod
    def _domain_of(pack: dict[str, Any]) -> str:
        """事件包所属域：官方适配器标记 domain="official"，个人号域缺省 "qq"。"""
        return "official" if str(pack.get("domain", "")) == "official" else "qq"

    @staticmethod
    def _normalize_xbox(xbox: Any) -> str:
        """去掉用户输入的外层引号并保留玩家名内部空格。"""
        return _strip_outer_quotes(xbox)

    def _load(self, path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            # 损坏时先备份 .corrupt 再返回空，防下次落盘覆写导致绑定永久丢失
            try:
                shutil.copy2(path, path.with_name(path.name + ".corrupt"))
            except OSError:
                pass
            self.logger.error(_t("whitelist.log.parse_error"))
            return []
        if not isinstance(data, list):
            try:
                shutil.copy2(path, path.with_name(path.name + ".corrupt"))
            except OSError:
                pass
            self.logger.error(_t("whitelist.log.not_array"))
            return []

        cleaned: list[dict[str, Any]] = []
        seen_qid: set[str] = set()
        seen_qq: set[str] = set()
        seen_xbox: set[str] = set()
        for item in data:
            if not isinstance(item, dict):
                continue
            qid = str(item.get("qid", "")).strip()
            xbox = _strip_outer_quotes(item.get("xbox"))
            xbox_key = xbox.casefold()
            if not qid or not xbox or qid in seen_qid or xbox_key in seen_xbox:
                continue
            qq_number = str(item.get("qq") or "").strip()
            if qq_number and not _QQ_NUMBER_RE.match(qq_number):
                qq_number = ""
            # 官方域 QQ 号唯一：同一 QQ 号被多条记录引用时保留先出现者
            if qq_number and qq_number in seen_qq:
                continue
            entry: dict[str, Any] = {"qid": qid, "xbox": xbox}
            if qq_number:
                entry["qq"] = qq_number
            for key in ("openid", "verified", "bound_at"):
                value = item.get(key)
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    entry[key] = value
            cleaned.append(entry)
            seen_qid.add(qid)
            seen_xbox.add(xbox_key)
            if qq_number:
                seen_qq.add(qq_number)
        return cleaned

    def _save_list_locked(self, path: Path, bindings: list[dict[str, Any]]) -> None:
        """在持锁状态下原子替换 JSON，防止进程中断留下半个文件。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(
            json.dumps(bindings, ensure_ascii=False, indent=4),
            encoding="utf-8",
        )
        temp.replace(path)

    def _store(self, domain: str) -> tuple[Path, list[dict[str, Any]]]:
        """按域取 (存储路径, 绑定列表)。"""
        if domain == "official":
            return self.path_official, self.bindings_official
        return self.path, self.bindings

    def get_binding_by_qq(self, qq: int | str, domain: str = "qq") -> dict[str, Any] | None:
        qid = str(qq)
        with self._data_lock:
            _path, bindings = self._store(domain)
            entry = next((b for b in bindings if str(b.get("qid")) == qid), None)
            return dict(entry) if entry else None

    def snapshot(self, domain: str | None = None) -> list[dict[str, Any]]:
        """返回绑定列表的线程安全副本；domain=None 时合并双域并附 domain 字段。"""
        with self._data_lock:
            if domain is not None:
                _path, bindings = self._store(domain)
                return [dict(b) for b in bindings]
            merged = [dict(b, domain="qq") for b in self.bindings]
            merged += [dict(b, domain="official") for b in self.bindings_official]
            return merged

    def get_qq_by_xbox(self, xbox: str, domain: str | None = None) -> str | None:
        """按玩家名查绑定标识；domain=None 时跨双域查询。"""
        xbox_key = self._normalize_xbox(xbox).casefold()
        with self._data_lock:
            stores = [self._store(domain)] if domain else [self._store("qq"), self._store("official")]
            for _path, bindings in stores:
                entry = next(
                    (b for b in bindings if str(b.get("xbox", "")).casefold() == xbox_key),
                    None,
                )
                if entry:
                    return str(entry["qid"])
        return None

    def get_binding_by_openid(
        self, openid: int | str, domain: str = "official"
    ) -> dict[str, Any] | None:
        """按 openid 查绑定：同时匹配成员级 qid 与用户级 openid 字段。"""
        oid = str(openid).strip()
        if not oid:
            return None
        with self._data_lock:
            _path, bindings = self._store(domain)
            entry = next(
                (
                    b
                    for b in bindings
                    if str(b.get("qid")) == oid or str(b.get("openid") or "") == oid
                ),
                None,
            )
            return dict(entry) if entry else None

    def get_qq_by_openid(self, openid: int | str) -> str | None:
        """openid（成员级或用户级）→ 绑定的 QQ 号。"""
        entry = self.get_binding_by_openid(openid)
        if entry and entry.get("qq"):
            return str(entry["qq"])
        return None

    def qq_taken(self, qq: int | str) -> bool:
        """官方域该 QQ 号是否已被绑定。"""
        number = str(qq).strip()
        if not number:
            return False
        with self._data_lock:
            return any(
                str(b.get("qq") or "") == number for b in self.bindings_official
            )

    def get_openid_by_qq(self, qq: int | str) -> str | None:
        """官方域 QQ 号 → 用户级 openid（缺省回退成员级 qid）。"""
        number = str(qq).strip()
        if not number:
            return None
        with self._data_lock:
            entry = next(
                (b for b in self.bindings_official if str(b.get("qq") or "") == number),
                None,
            )
            if not entry:
                return None
            return str(entry.get("openid") or entry.get("qid") or "") or None

    def get_xbox_by_qq_number(self, qq: int | str) -> str | None:
        """QQ 号 → XboxID：先查个人号域（qid 即 QQ 号），再查官方域 qq 字段。"""
        number = str(qq).strip()
        if not number:
            return None
        with self._data_lock:
            for dom in ("qq", "official"):
                _path, bindings = self._store(dom)
                for b in bindings:
                    hit = (
                        str(b.get("qid")) == number
                        if dom == "qq"
                        else str(b.get("qq") or "") == number
                    )
                    if hit:
                        xbox = str(b.get("xbox") or "").strip()
                        return xbox or None
        return None

    def xbox_exists(self, xbox: str) -> bool:
        return self.get_qq_by_xbox(xbox) is not None

    def add_binding(
        self,
        qq: int | str,
        xbox: str,
        domain: str = "qq",
        extra: dict[str, Any] | None = None,
    ) -> bool:
        qid = str(qq)
        name = _strip_outer_quotes(xbox)
        if not qid or not _XBOX_NAME_RE.match(name):
            return False
        clean_extra: dict[str, Any] = {}
        for key in _EXTRA_FIELDS:
            value = (extra or {}).get(key)
            if value is not None and isinstance(value, (str, int, float)) and not isinstance(value, bool):
                clean_extra[key] = value
        qq_number = ""
        if "qq" in clean_extra:
            qq_number = str(clean_extra["qq"]).strip()
            if not _QQ_NUMBER_RE.match(qq_number):
                return False
        with self._data_lock:
            path, bindings = self._store(domain)
            if any(str(b.get("qid")) == qid for b in bindings):
                return False
            # 官方域 QQ 号唯一（个人号域 qid 本身就是 QQ 号，不参与该检查）
            if qq_number and domain == "official" and any(
                str(b.get("qq") or "") == qq_number for b in bindings
            ):
                return False
            # xbox 全域唯一：同一玩家名不允许在两个域重复绑定
            for other in (*self.bindings, *self.bindings_official):
                if str(other.get("xbox", "")).casefold() == name.casefold():
                    return False
            entry: dict[str, Any] = {"qid": qid, "xbox": name}
            entry.update(clean_extra)
            if qq_number:
                entry["qq"] = qq_number
            bindings.append(entry)
            try:
                self._save_list_locked(path, bindings)
            except OSError as exc:
                # 写盘失败回滚内存态，保持内存与磁盘一致
                bindings.remove(entry)
                self.logger.error(_t("whitelist.log.save_failed", path=path, exc=exc))
                return False
            return True

    def remove_binding_by_qq(self, qq: int | str, domain: str = "qq") -> dict[str, Any] | None:
        qid = str(qq)
        with self._data_lock:
            path, bindings = self._store(domain)
            entry = next((b for b in bindings if str(b.get("qid")) == qid), None)
            if not entry:
                return None
            index = bindings.index(entry)
            bindings.remove(entry)
            try:
                self._save_list_locked(path, bindings)
            except OSError as exc:
                # 同 add_binding：写盘失败恢复内存条目，保持内存与磁盘一致
                bindings.insert(index, entry)
                self.logger.error(_t("whitelist.log.save_failed", path=path, exc=exc))
                return None
            return dict(entry)

    def remove_binding_by_xbox(self, xbox: str) -> dict[str, Any] | None:
        """跨域按玩家名解绑：优先个人号域，再查官方域。"""
        for domain in ("qq", "official"):
            qid = self.get_qq_by_xbox(xbox, domain)
            if qid:
                return self.remove_binding_by_qq(qid, domain)
        return None

    def _begin_operation(self, qq: int | str, xbox: str) -> bool:
        qid = str(qq)
        xbox_key = self._normalize_xbox(xbox).casefold()
        now = time.monotonic()
        with self._data_lock:
            # 超时自愈：回调丢失时残留 pending 会让用户所有请求永远"操作进行中"
            expired_qq = [k for k, t in self._pending_qq.items() if now - t > _PENDING_TIMEOUT]
            for k in expired_qq:
                self._pending_qq.pop(k, None)
            expired_xbox = [k for k, t in self._pending_xbox.items() if now - t > _PENDING_TIMEOUT]
            for k in expired_xbox:
                self._pending_xbox.pop(k, None)
            if qid in self._pending_qq or xbox_key in self._pending_xbox:
                return False
            self._pending_qq[qid] = now
            self._pending_xbox[xbox_key] = now
            return True

    def _end_operation(self, qq: int | str, xbox: str) -> None:
        with self._data_lock:
            self._pending_qq.pop(str(qq), None)
            self._pending_xbox.pop(self._normalize_xbox(xbox).casefold(), None)

    @staticmethod
    def _classify_allowlist_output(action: str, output: str) -> str:
        """识别 BDS 白名单命令输出。

        返回 ``success`` / ``duplicate``（add：玩家已在白名单）/ ``missing``
        （remove：玩家不在白名单）/ 空字符串（无法识别，回退通用启发式）。
        """
        normalized = re.sub(r"§.", "", str(output or "")).casefold()
        if not normalized:
            return ""
        if action == "add":
            if any(marker in normalized for marker in _ADD_DUPLICATE_MARKERS):
                return "duplicate"
            if any(marker in normalized for marker in _ADD_SUCCESS_MARKERS):
                return "success"
        else:
            if any(marker in normalized for marker in _REMOVE_MISSING_MARKERS):
                return "missing"
            if any(marker in normalized for marker in _REMOVE_SUCCESS_MARKERS):
                return "success"
        return ""

    @classmethod
    def _command_succeeded(cls, dispatched: bool, output: str, action: str = "add") -> bool:
        outcome = cls._classify_allowlist_output(action, output)
        if outcome == "success":
            return True
        if outcome == "duplicate":
            return False
        if outcome == "missing":
            # remove 语义是"让玩家不在白名单中"：本就不在时视为幂等成功
            return True
        normalized = output.casefold()
        failure_markers = (
            "failed", "failure", "could not", "cannot", "not found",
            "not on the whitelist", "not in the whitelist",
            "失败", "失敗", "无法", "無法", "不能", "不存在", "未在白名单", "未在白名單",
        )
        if any(marker in normalized for marker in failure_markers):
            return False
        success_markers = (
            "success", "added", "removed",
            "成功", "已添加", "已移除",
        )
        if any(marker in normalized for marker in success_markers):
            return True
        return bool(dispatched)

    @staticmethod
    def _format_command_error(result: CommandResult) -> str:
        outcome = str(result.get("outcome") or "")
        if outcome == "duplicate":
            return _t("whitelist.reply.duplicate_detail")
        if outcome == "missing":
            return _t("whitelist.reply.missing_detail")
        detail = str(result.get("output") or result.get("error") or _t("whitelist.log.server_rejected"))
        detail = re.sub(r"§.", "", detail).strip().replace("\n", "；")
        return detail[:300]

    def _run_allowlist_command(
        self,
        action: str,
        xbox: str,
        callback: Callable[[CommandResult], None] | None = None,
    ) -> tuple[threading.Event, CommandResult]:
        """调度 ``/whitelist add|remove`` 并返回可等待的结果容器。"""
        if action not in {"add", "remove"}:
            raise ValueError(_t("whitelist.log.unsupported_action", action=action))
        name = self._normalize_xbox(xbox)
        # JSON 的字符串转义与 Bedrock 双引号参数语法兼容，可安全覆盖空格名称。
        target = json.dumps(name, ensure_ascii=False) if any(ch.isspace() for ch in name) else name
        cmd = f"whitelist {action} {target}"
        done = threading.Event()
        result: CommandResult = {
            "success": False,
            "dispatched": False,
            "output": "",
            "error": "",
            "outcome": "",
            "command": cmd,
            "xbox": name,
        }

        def finish() -> None:
            done.set()
            if callback:
                try:
                    callback(dict(result))
                except Exception as exc:
                    self.logger.error(_t("whitelist.log.command_error", exc=exc))

        def run() -> None:
            outputs: list[str] = []
            try:
                def capture(msg: Any) -> None:
                    try:
                        value = msg if isinstance(msg, str) else getattr(msg, "text", str(msg))
                        outputs.append(str(value))
                    except Exception:
                        pass

                from endstone.command import CommandSenderWrapper

                # Endstone 0.11：on_message / on_error 双回调捕获正常与错误输出
                sender = CommandSenderWrapper(
                    self.plugin.server.command_sender,
                    on_message=capture,
                    on_error=capture,
                )
                dispatched = bool(self.plugin.server.dispatch_command(sender, cmd))
                output = re.sub(r"§.", "", "\n".join(outputs)).strip()
                outcome = self._classify_allowlist_output(action, output)
                result["dispatched"] = dispatched
                result["output"] = output
                result["outcome"] = outcome
                result["success"] = self._command_succeeded(dispatched, output, action)
                if not result["success"]:
                    self.logger.warning(
                        _t("whitelist.log.command_failed", cmd=cmd, output=(output or _t("whitelist.log.no_output")))
                    )
            except Exception as exc:
                result["error"] = str(exc)
                self.logger.error(_t("whitelist.log.command_exception", cmd=cmd, exc=exc))
            finally:
                finish()

        try:
            self.plugin.run_on_main(run)
        except Exception as exc:
            result["error"] = str(exc)
            finish()
        return done, result

    def run_allowlist_command_wait(
        self, action: str, xbox: str, timeout: float = 6.0
    ) -> CommandResult:
        """供 Web 请求线程使用：等待命令完成，但不阻塞游戏主线程。"""
        done, result = self._run_allowlist_command(action, xbox)
        if not done.wait(timeout=max(0.1, timeout)):
            return {
                **result,
                "success": False,
                "error": _t("whitelist.log.wait_timeout", timeout=timeout),
            }
        return dict(result)

    def unbind_sync(
        self, qq: int | str, timeout: float = 6.0, domain: str = "qq"
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Web/API 使用的同步解绑事务；游戏侧成功后才删除本地绑定。"""
        entry = self.get_binding_by_qq(qq, domain)
        if not entry:
            return False, _t("whitelist.log.record_not_exist"), None
        xbox = entry["xbox"]
        if not self._begin_operation(qq, xbox):
            return False, _t("whitelist.reply.operation_in_progress"), entry
        try:
            result = self.run_allowlist_command_wait("remove", xbox, timeout)
            if not result.get("success"):
                return False, self._format_command_error(result), entry
            current = self.get_binding_by_qq(qq, domain)
            if not current or current.get("xbox") != xbox:
                return False, _t("whitelist.log.record_modified"), entry
            self.remove_binding_by_qq(qq, domain)
            self.logger.info(_t("whitelist.log.webui_unbind", qq=qq, xbox=xbox))
            return True, _t("whitelist.log.unbind_sync_success", xbox=xbox), entry
        finally:
            self._end_operation(qq, xbox)

    # 新版默认关键词 + 旧版内置关键词（存量用户习惯保留，长词优先匹配）
    _BIND_KEYWORDS = ("绑定", "绑定白名单")
    _UNBIND_KEYWORDS = ("解绑", "解绑白名单")

    def _keyword_candidates(self, kind: str) -> list[str]:
        """返回关键词候选（长词优先）：配置值 + 同族内置兼容词。"""
        current = str(self.conf.get(f"{kind}_keyword") or "").strip()
        defaults = self._BIND_KEYWORDS if kind == "bind" else self._UNBIND_KEYWORDS
        if not current:
            current = defaults[0]
        keys = [current]
        if current in defaults:
            keys.extend(defaults)
        return sorted(set(keys), key=len, reverse=True)

    def _on_group_message(self, pack: dict[str, Any], reply: Any) -> None:
        if not self.conf.get("enable", True):
            return
        if not self.plugin.group_allowed(pack):
            return

        domain = self._domain_of(pack)
        raw = str(pack.get("raw_message", "")).strip()
        sender = pack.get("sender")
        if not isinstance(sender, dict):
            sender = {}
        user_id = sender.get("user_id") or pack.get("user_id")
        # 畸形包（user_id=None）忽略，防写入 qid="None" 脏数据
        if user_id is None or str(user_id) == "None":
            return
        # 空关键词 startswith("") 恒为 True，回退默认关键词
        bind_kw = next((k for k in self._keyword_candidates("bind") if raw.startswith(k)), None)
        unbind_keys = self._keyword_candidates("unbind")
        unbind_kw = next((k for k in unbind_keys if raw.startswith(k)), None)

        if bind_kw:
            args = raw[len(bind_kw):].strip()
            selector = self._bind_selector(args)
            if not self._selector_targets_self(selector):
                return  # 其他实例的服：静默忽略（debug 日志由调用方统一处理）
            reply = self._wrap_multi_server_reply(reply, selector)
            existing = self.get_binding_by_qq(user_id, domain)
            if existing:
                reply(_t("whitelist.reply.already_bound", xbox=existing['xbox']), True)
                return
            qq_number, xbox = self._parse_bind_flow(args, domain)
            if not xbox:
                reply(_t("whitelist.reply.invalid_format", keyword=bind_kw), True)
                return
            if not _XBOX_NAME_RE.match(xbox):
                reply(_t("whitelist.reply.invalid_name"), True)
                return
            if self.xbox_exists(xbox):
                reply(_t("whitelist.reply.xbox_taken"), True)
                return
            if qq_number:
                # QQ 号模式：机器人自身 / 已被占用 / 权限与验证分支
                if qq_number == str(getattr(self.adapter, "app_id", "") or ""):
                    reply(_t("whitelist.reply.qq_self"), True)
                    return
                if self.qq_taken(qq_number):
                    reply(_t("whitelist.reply.qq_taken"), True)
                    return
                if self.conf.get("official_qq_bind_require_admin", True):
                    if not self._is_admin(pack):
                        reply(_t("whitelist.reply.qq_bind_need_admin", qq=qq_number, xbox=xbox), True)
                        return
                    self._start_bind(pack, reply, user_id, xbox, domain, qq_number, "admin")
                    return
                if not self.conf.get("qq_bind_verify_enable", True):
                    # 配置校验已阻止该组合，双保险回退管理员代绑
                    reply(_t("whitelist.reply.qq_bind_need_admin", qq=qq_number, xbox=xbox), True)
                    return
                reply(_t("whitelist.reply.qq_bind_verify_pending"), True)
                self._verify_and_bind(pack, reply, user_id, xbox, domain, qq_number)
                return
            self._start_bind(pack, reply, user_id, xbox, domain, None, None)
            return

        if unbind_kw:
            args = raw[len(unbind_kw):].strip()
            selector = self._match_server_selector(args, self._known_servers())
            if not self._selector_targets_self(selector):
                return  # 其他实例的服：静默忽略
            reply = self._wrap_multi_server_reply(reply, selector)
            self._handle_unbind(pack, reply, user_id, domain, raw, unbind_keys)

    def _is_admin(self, pack: dict[str, Any]) -> bool:
        """发送者是否机器人管理员（admin_qq 集合，官方域为 openid）。"""
        try:
            user_id = str((pack.get("sender") or {}).get("user_id") or pack.get("user_id") or "")
            return user_id in self.plugin.hub.admin_key_set()
        except Exception:
            return False

    def _parse_bind_flow(self, text: str, domain: str) -> tuple[str | None, str]:
        """绑定参数解析：先剥可选服名选择器，再走 parse_bind_arguments。"""
        rest = text
        if self._bind_selector(text) is not None:
            parts = text.split(None, 1)
            rest = parts[1] if len(parts) > 1 else ""
        return parse_bind_arguments(rest, domain, self.conf)

    # ---- 多服：选择器解析（v3 冻结：无选择器=每实例各自执行）----

    def _known_servers(self) -> list[str]:
        raw = str(self.conf.get("server_names") or "")
        names = [s.strip() for s in re.split(r"[,，]", raw) if s.strip()]
        own = str(getattr(self.plugin, "server_name", "") or "")
        if own and own not in names:
            names.append(own)
        return names

    def _bind_selector(self, text: str) -> str | None:
        """绑定参数中的服名选择器（None=无/all=全服/服名=指定服）。"""
        return self._match_server_selector(str(text or "").strip(), self._known_servers())

    def _wrap_multi_server_reply(self, reply: Any, selector: str | None) -> Any:
        """多服回执包装（设计文档 C3 第 370 行）。

        - 单服/指定服：执行实例原样回复。
        - all/无选择器 + multi_server_all_reply=True：每实例回复加 [服名] 前缀。
        - all/无选择器 + multi_server_all_reply=False：仅 known_servers[0] 回复，
          其余静默执行（不保证汇总真实结果，文档已写明）。
        """
        own = str(getattr(self.plugin, "server_name", "") or "").strip()
        if not own or (selector is not None and selector != "all"):
            return reply
        if not self.conf.get("multi_server_all_reply", True):
            known = self._known_servers()
            if own != known[0]:
                return lambda msg, quote=False: None
            return reply
        prefix = f"[{own}] "
        def _prefixed(msg: Any, quote: bool = False) -> None:
            reply(f"{prefix}{msg}", quote)
        return _prefixed

    def _match_server_selector(self, text: str, known: list[str]) -> str | None:
        """返回 'all' / 服名 / None（无选择器）。引号包裹强制视为名字。"""
        raw = str(text or "").strip()
        if not raw or raw.startswith('"'):
            return None
        head = raw.split(None, 1)[0]
        if head == "all":
            return "all"
        if head in known:
            return head
        return None

    def _selector_targets_self(self, selector: str | None) -> bool:
        """该选择器下本实例是否执行。None=all=执行；服名=仅匹配实例执行。"""
        if selector is None or selector == "all":
            return True
        return selector == str(getattr(self.plugin, "server_name", "") or "")

    def _handle_unbind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        domain: str,
        raw: str,
        unbind_keys: list[str],
    ) -> None:
        """解绑：无参数=本人；带参数=管理员代解绑（可选服名选择器）。"""
        arg = ""
        for kw in unbind_keys:
            if raw.startswith(kw):
                arg = raw[len(kw):].strip()
                break
        if not arg:
            self._unbind_self(reply, user_id, domain)
            return
        if not self._is_admin(pack):
            reply(_t("whitelist.reply.unbind_admin_only"), True)
            return
        selector = self._match_server_selector(arg, self._known_servers())
        if selector is not None:
            arg = arg.split(None, 1)[1] if len(arg.split(None, 1)) > 1 else ""
        if not arg:
            reply(_t("whitelist.reply.unbind_admin_only"), True)
            return
        if not self._selector_targets_self(selector):
            return  # 其他实例的服：静默忽略
        # @成员 → 按成员 openid 解绑；否则按玩家名跨域解绑
        target_id = self._at_target(pack)
        entry = None
        if target_id:
            entry = self.get_binding_by_qq(target_id, domain)
        else:
            name = self._normalize_xbox(arg)
            for dom in ("qq", "official"):
                qid = self.get_qq_by_xbox(name, dom)
                if qid:
                    entry = self.get_binding_by_qq(qid, dom)
                    domain = dom
                    break
        if not entry:
            reply(_t("whitelist.reply.not_bound"), True)
            return
        self._unbind_entry(reply, entry, domain)

    def _at_target(self, pack: dict[str, Any]) -> str | None:
        """提取消息中第一个 @ 段的 id（排除 @机器人自身）。"""
        try:
            self_id = str(pack.get("self_id") or "")
            for seg in pack.get("message") or []:
                if isinstance(seg, dict) and seg.get("type") == "at":
                    qq = str((seg.get("data") or {}).get("qq") or "")
                    if qq and qq != self_id:
                        return qq
        except Exception:
            pass
        return None

    def _unbind_self(self, reply: Any, user_id: Any, domain: str) -> None:
        entry = self.get_binding_by_qq(user_id, domain)
        if not entry:
            reply(_t("whitelist.reply.not_bound"), True)
            return
        self._unbind_entry(reply, entry, domain)

    def _unbind_entry(self, reply: Any, entry: dict[str, Any], domain: str) -> None:
        qid = entry["qid"]
        xbox = entry["xbox"]
        if not self._begin_operation(qid, xbox):
            reply(_t("whitelist.reply.unbind_in_progress"), True)
            return

        def complete_unbind(result: CommandResult) -> None:
            try:
                if not result.get("success"):
                    reply(
                        _t("whitelist.reply.unbind_failed", detail=self._format_command_error(result)),
                        True,
                    )
                    return
                current = self.get_binding_by_qq(qid, domain)
                if not current or current.get("xbox") != xbox:
                    reply(_t("whitelist.reply.unbind_failed_modified"), True)
                    return
                self.remove_binding_by_qq(qid, domain)
                reply(_t("whitelist.reply.unbind_success", xbox=xbox), True)
                self.logger.info(_t("whitelist.log.unbind_success", user_id=qid, xbox=xbox))
            finally:
                self._end_operation(qid, xbox)

        if self.conf.get("auto_add", True):
            self._run_allowlist_command("remove", xbox, complete_unbind)
        else:
            complete_unbind({"success": True, "output": ""})

    # ---- QQ 号绑定：验证与提交 ----

    def _verify_and_bind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        xbox: str,
        domain: str,
        qq_number: str,
    ) -> None:
        """头像验证通过后再走绑定事务（验证在线程池，不阻塞网关）。"""
        from .qq_bind_verify import QQBindVerifier, VerifyInput

        sender = pack.get("sender") or {}
        verifier = getattr(self, "_qq_verifier", None)
        if verifier is None:
            verifier = QQBindVerifier(self.logger)
            self._qq_verifier = verifier
        data = VerifyInput(
            app_id=str(getattr(self.adapter, "app_id", "") or ""),
            openid=str(user_id),
            global_openid=str(sender.get("openid") or ""),
            avatar_url=str(sender.get("avatar") or ""),
            qq=qq_number,
            threshold=int(self.conf.get("qq_bind_avatar_threshold", 6)),
        )

        def on_verified(result) -> None:
            def apply() -> None:
                if not result.ok:
                    if result.reason == "no_pillow":
                        reply(_t("whitelist.reply.qq_bind_no_pillow"), True)
                    else:
                        reply(_t("whitelist.reply.qq_bind_verify_failed", reason=qq_bind_reason_text(result.reason)), True)
                    self.logger.info(
                        _t("whitelist.log.qq_bind_rejected", user_id=user_id, qq=qq_number, reason=result.reason)
                    )
                    return
                self._start_bind(pack, reply, user_id, xbox, domain, qq_number, "avatar")

            # 回游戏主线程执行（reply 与白名单命令都要求主线程）
            try:
                self.plugin.run_on_main(apply)
            except Exception:
                apply()

        verifier.verify(
            data,
            on_verified,
            rate_limit=int(self.conf.get("qq_bind_rate_limit", 0)),
        )

    def _start_bind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        xbox: str,
        domain: str,
        qq_number: str | None,
        verified: str | None,
    ) -> None:
        """绑定事务：游戏侧加白成功后提交本地记录（含可选 qq 扩展字段）。"""
        if not self._begin_operation(user_id, xbox):
            reply(_t("whitelist.reply.operation_in_progress"), True)
            return

        def complete_bind(result: CommandResult) -> None:
            try:
                if not result.get("success"):
                    if str(result.get("outcome") or "") == "duplicate":
                        reply(_t("whitelist.reply.bind_failed_duplicate"), True)
                    else:
                        reply(_t("whitelist.reply.bind_failed_server", detail=self._format_command_error(result)), True)
                    return
                extra: dict[str, Any] | None = None
                if qq_number:
                    sender = pack.get("sender") or {}
                    extra = {
                        "qq": qq_number,
                        "openid": str(sender.get("openid") or ""),
                        "verified": verified or "",
                        "bound_at": int(time.time()),
                    }
                if not self.add_binding(user_id, xbox, domain, extra):
                    # 极少数并发冲突：回滚刚刚添加的游戏白名单，避免孤儿记录。
                    self._run_allowlist_command("remove", xbox)
                    reply(_t("whitelist.reply.bind_failed_busy"), True)
                    return
                if qq_number:
                    reply(_t("whitelist.reply.bind_success_qq", xbox=xbox, qq=qq_number), True)
                else:
                    reply(_t("whitelist.reply.bind_success", xbox=xbox), True)
                self.logger.info(_t("whitelist.log.bind_success", user_id=user_id, xbox=xbox))
            finally:
                self._end_operation(user_id, xbox)

        if self.conf.get("auto_add", True):
            self._run_allowlist_command("add", xbox, complete_bind)
        else:
            complete_bind({"success": True, "output": ""})

    def _resolve_member_name(self, pack: dict[str, Any], fallback: str, then: Any) -> None:
        """解析群成员显示名：个人号域异步查 QQ 昵称（失败兜底），官方域无反查接口直接用兜底值。"""
        sender = pack.get("sender")
        if not isinstance(sender, dict):
            sender = {}
        inline = str(sender.get("card") or sender.get("nickname") or "").strip()
        if inline:
            then(inline)
            return
        if self._domain_of(pack) == "official":
            then(fallback)
            return
        try:
            def _cb(info: Any) -> None:
                name = ""
                if isinstance(info, dict):
                    name = str(info.get("card") or info.get("nickname") or "").strip()
                then(name or fallback)

            self.adapter.get_stranger_info(pack.get("user_id"), _cb)
        except Exception:
            then(fallback)

    def _on_group_decrease(self, pack: dict[str, Any]) -> None:
        if not self.conf.get("enable", True) or not self.conf.get("remove_on_leave", True):
            return
        group_id = pack.get("group_id")
        user_id = pack.get("user_id")
        self_id = pack.get("self_id")
        if not self.plugin.group_allowed(pack) or str(user_id) == str(self_id):
            return

        domain = self._domain_of(pack)
        entry = self.get_binding_by_qq(user_id, domain)
        if not entry:
            return
        xbox = entry["xbox"]
        if not self._begin_operation(user_id, xbox):
            return

        def complete(result: CommandResult) -> None:
            try:
                if result.get("success"):
                    self.remove_binding_by_qq(user_id, domain)

                    def announce(name: str) -> None:
                        self.adapter.send_group_msg(
                            group_id, _t("whitelist.reply.left_group_removed", name=name, xbox=xbox)
                        )

                    self._resolve_member_name(pack, xbox, announce)
                    self.logger.info(_t("whitelist.log.left_group_removed", user_id=user_id, xbox=xbox))
                else:
                    detail = self._format_command_error(result)

                    def announce_failed(name: str) -> None:
                        self.adapter.send_group_msg(
                            group_id,
                            _t("whitelist.reply.left_group_remove_failed", name=name, xbox=xbox, detail=detail),
                        )

                    self._resolve_member_name(pack, xbox, announce_failed)
                    self.logger.warning(_t("whitelist.log.left_group_remove_failed", user_id=user_id, xbox=xbox, detail=detail))
            finally:
                self._end_operation(user_id, xbox)

        self._run_allowlist_command("remove", xbox, complete)
