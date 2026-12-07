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
# Phase 3 留痕：verified_at / verify_distance（头像验证）、confirmed_by / confirmed_at（manual 确认）
_EXTRA_FIELDS = (
    "qq", "openid", "verified", "bound_at",
    "verified_at", "verify_distance", "confirmed_by", "confirmed_at",
)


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
        # manual 模式待确认绑定申请（openid → {qq, xbox, pack, reply, created}）
        self._manual_pending: dict[str, dict[str, Any]] = {}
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
            for key in _EXTRA_FIELDS:
                if key == "qq":
                    # qq 单独走上方合法性校验（非法丢弃字段），不在透传循环内
                    continue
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

        # manual 模式管理员确认：「<确认关键词> @申请人 | <QQ号>」。
        # 确认在各服本地执行（与绑定扇出语义一致：各服确认各自挂起的申请）；
        # 成员侧管理员判定用主服扇出的 _lumen_admin 标记（设计决策 5）。
        if (
            domain == "official"
            and self.conf.get("official_qq_bind_enable")
            and str(self.conf.get("official_qq_bind_mode") or "avatar") == "manual"
        ):
            confirm_kw = self._manual_confirm_keyword()
            if confirm_kw and raw.startswith(confirm_kw):
                arg = raw[len(confirm_kw):].strip()
                self._on_manual_confirm(pack, reply, arg)
                return

        if bind_kw:
            args = raw[len(bind_kw):].strip()
            router = self._cluster_router()
            if router is not None:
                # 主服：选择器路由 + 成员执行 + 回执聚合（§2.4 流 3）
                def _exec_bind(rest: str, capture: Any, *, _pack=pack, _uid=user_id, _dom=domain) -> None:
                    self._execute_local_bind(_pack, capture, _uid, _dom, rest, trust_admin=True)

                router.route(kind="bind", args=args, pack=pack, reply=reply, local_executor=_exec_bind)
                return
            if getattr(self.plugin, "cluster_role", "standalone") == "member":
                return  # 成员：白名单命令仅经集群 command 通道执行
            self._execute_local_bind(pack, reply, user_id, domain, args)
            return

        if unbind_kw:
            args = raw[len(unbind_kw):].strip()
            router = self._cluster_router()
            if router is not None:
                def _exec_unbind(rest: str, capture: Any, *, _pack=pack, _uid=user_id, _dom=domain) -> None:
                    self._execute_local_unbind(_pack, capture, _uid, _dom, rest, trust_admin=True)

                router.route(kind="unbind", args=args, pack=pack, reply=reply, local_executor=_exec_unbind)
                return
            if getattr(self.plugin, "cluster_role", "standalone") == "member":
                return
            selector = self._match_server_selector(args, self._known_servers())
            if not self._selector_targets_self(selector):
                return  # 其他实例的服：静默忽略
            arg = args
            if selector is not None:
                parts = args.split(None, 1)
                arg = parts[1] if len(parts) > 1 else ""
            self._execute_local_unbind(pack, reply, user_id, domain, arg)

    def _cluster_router(self) -> Any:
        """主服命令路由器（gateway 角色且内部总线已启动时可用，否则 None）。"""
        if getattr(self.plugin, "cluster_role", "standalone") != "gateway":
            return None
        return getattr(self.plugin, "cluster_router", None)

    def _is_admin(self, pack: dict[str, Any]) -> bool:
        """发送者是否机器人管理员（admin_qq 集合，官方域为 openid）。"""
        try:
            user_id = str((pack.get("sender") or {}).get("user_id") or pack.get("user_id") or "")
            return user_id in self.plugin.connections.admin_key_set()
        except Exception:
            return False

    def _parse_bind_flow(self, text: str, domain: str) -> tuple[str | None, str]:
        """绑定参数解析：先剥可选服名选择器，再走 parse_bind_arguments。"""
        rest = text
        if self._bind_selector(text) is not None:
            parts = text.split(None, 1)
            rest = parts[1] if len(parts) > 1 else ""
        return parse_bind_arguments(rest, domain, self.conf)

    # ---- 多服：选择器解析（v2：无选择器=all=本服+全部在线成员）----

    def _known_servers(self) -> list[str]:
        """已知服名：主服在线成员表 ∪ 本服。

        集群下成员真值以主服在线表为准（设计文档 §2.2）；单服时仅剩本服。
        旧的静态 server_names 配置已删除（在线表即真值，无需手工维护）。
        """
        names: list[str] = []
        gateway = getattr(self.plugin, "cluster_gateway", None)
        if gateway is not None:
            names.extend(str(n) for n in gateway.members())
        own = str(getattr(self.plugin, "server_name", "") or "")
        if own and own not in names:
            names.append(own)
        return list(dict.fromkeys(names))

    def _bind_selector(self, text: str) -> str | None:
        """绑定参数中的服名选择器（None=无/all=全服/服名=指定服）。"""
        return self._match_server_selector(str(text or "").strip(), self._known_servers())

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

    def _execute_local_bind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        domain: str,
        args: str,
        *,
        trust_admin: bool = False,
    ) -> None:
        """本服执行绑定（args 可含服名选择器）。

        成员经集群 command 通道执行时 trust_admin=True（主服已预检管理员）；
        本地路径 trust_admin=False，鉴权行为与旧版一致。
        """
        selector = self._bind_selector(args)
        if not self._selector_targets_self(selector):
            return  # 其他实例的服：静默忽略
        existing = self.get_binding_by_qq(user_id, domain)
        if existing:
            reply(_t("whitelist.reply.already_bound", xbox=existing["xbox"]), True)
            return
        qq_number, xbox = self._parse_bind_flow(args, domain)
        if not xbox:
            keyword = str(self.conf.get("bind_keyword") or "绑定")
            reply(_t("whitelist.reply.invalid_format", keyword=keyword), True)
            return
        if not _XBOX_NAME_RE.match(xbox):
            reply(_t("whitelist.reply.invalid_name"), True)
            return
        if self.xbox_exists(xbox):
            reply(_t("whitelist.reply.xbox_taken"), True)
            return
        if qq_number:
            # QQ 号模式：机器人自身 / 已被占用校验后，成员与管理员同权走验证自助绑定
            if qq_number == str(getattr(self.adapter, "app_id", "") or ""):
                reply(_t("whitelist.reply.qq_self"), True)
                return
            if self.qq_taken(qq_number):
                reply(_t("whitelist.reply.qq_taken"), True)
                return
            if not self.conf.get("qq_bind_verify_enable", True):
                # 管理员代绑路径已移除：验证关闭时拒绝带 QQ 号绑定，防止免验证冒绑
                reply(_t("whitelist.reply.qq_bind_verify_disabled"), True)
                return
            if str(self.conf.get("official_qq_bind_mode") or "avatar") == "manual":
                # manual 模式：不验头像，先挂待确认申请、管理员窗口内确认后生效
                self._manual_pending_bind(pack, reply, user_id, xbox, domain, qq_number)
                return
            self._verify_and_bind(pack, reply, user_id, xbox, domain, qq_number)
            return
        self._start_bind(pack, reply, user_id, xbox, domain, None, None)

    def execute_cluster_command(self, kind: str, args: str, pack: dict[str, Any], reply: Any) -> None:
        """成员侧执行主服路由的命令（§2.4 流 3）。

        args 已剥选择器；管理员预检已在主服完成（trust_admin）。
        reply 可能异步调用（allowlist 命令在游戏主线程完成后回调），由
        调用方负责把文本经 command_result 回传主服。
        """
        sender = pack.get("sender") if isinstance(pack.get("sender"), dict) else {}
        user_id = sender.get("user_id") or pack.get("user_id")
        if user_id is None or str(user_id) == "None":
            return
        domain = self._domain_of(pack)
        if kind == "bind":
            self._execute_local_bind(pack, reply, user_id, domain, args, trust_admin=True)
        elif kind == "unbind":
            self._execute_local_unbind(pack, reply, user_id, domain, args, trust_admin=True)

    def _execute_local_unbind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        domain: str,
        arg: str,
        *,
        trust_admin: bool = False,
    ) -> None:
        """本服执行解绑：无参数=本人；带参数=管理员代解绑（arg 已剥选择器）。"""
        if not arg:
            self._unbind_self(reply, user_id, domain)
            return
        if not trust_admin and not self._is_admin(pack):
            reply(_t("whitelist.reply.unbind_admin_only"), True)
            return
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

    # ---- manual 模式：待确认绑定（管理员确认后生效）----

    def _manual_window(self) -> float:
        """待确认申请有效期（秒）。"""
        try:
            return max(60.0, float(self.conf.get("official_qq_bind_manual_window", 300) or 300))
        except (TypeError, ValueError):
            return 300.0

    def _manual_confirm_keyword(self) -> str:
        """管理员确认关键词（空回退默认，保证 startswith 不恒真）。"""
        kw = str(self.conf.get("official_qq_bind_confirm_keyword") or "").strip()
        return kw or "确认绑定"

    def _manual_pending_bind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        xbox: str,
        domain: str,
        qq_number: str,
    ) -> None:
        """manual 模式：挂起待确认申请（同人重发起覆盖旧申请）。

        仅暂存申请人 pack（openid/头像等绑定落库要用）；确认回执走
        确认消息自身的 reply（集群下挂起时的 reply 对应已完成的路由
        rid，再次调用会被丢弃）。
        """
        qid = str(user_id)
        self._manual_pending[qid] = {
            "qq": qq_number,
            "xbox": xbox,
            "pack": pack,
            "created": time.monotonic(),
        }
        reply(
            _t(
                "whitelist.reply.qq_bind_manual_pending",
                qq=qq_number,
                xbox=xbox,
                window=int(self._manual_window()),
                keyword=self._manual_confirm_keyword(),
            ),
            True,
        )

    def _manual_lookup(self, target: str) -> tuple[str, dict[str, Any]] | None:
        """按 openid（@）或 QQ 号定位未过期申请；过期顺带清理。"""
        window = self._manual_window()
        now = time.monotonic()
        expired: list[str] = []
        hit: tuple[str, dict[str, Any]] | None = None
        for qid, entry in self._manual_pending.items():
            if now - float(entry.get("created", 0.0)) > window:
                expired.append(qid)
                continue
            if qid == target or str(entry.get("qq") or "") == target:
                hit = (qid, entry)
        for qid in expired:
            self._manual_pending.pop(qid, None)
        return hit

    def _on_manual_confirm(self, pack: dict[str, Any], reply: Any, arg: str) -> None:
        """管理员确认待绑定申请：「<确认关键词> @申请人」或「<确认关键词> <QQ号>」。"""
        # 集群成员侧管理员表为空：主服扇出包带 _lumen_admin 标记（§2.2 设计决策 5）
        if not self._is_admin(pack) and not bool(pack.get("_lumen_admin")):
            reply(_t("whitelist.reply.qq_bind_manual_admin_only"), True)
            return
        target = self._at_target(pack) or str(arg or "").strip()
        if target:
            hit = self._manual_lookup(target)
        else:
            hit = None
        if hit is None:
            reply(_t("whitelist.reply.qq_bind_manual_bad_target"), True)
            return
        qid, entry = hit
        self._manual_pending.pop(qid, None)
        # 重新做一遍占用校验（窗口期内状态可能已变化）
        if self.qq_taken(entry["qq"]):
            reply(_t("whitelist.reply.qq_taken"), True)
            return
        if self.xbox_exists(entry["xbox"]):
            reply(_t("whitelist.reply.xbox_taken"), True)
            return
        # 确认者是群消息发送者：官方域 user_id 即 openid（跨群通用），可作留痕；
        # 绑定回执走确认消息的 reply（见 _manual_pending_bind docstring）
        sender = pack.get("sender") if isinstance(pack.get("sender"), dict) else {}
        admin_id = str(sender.get("user_id") or pack.get("user_id") or "")
        self._start_bind(
            entry["pack"],
            reply,
            qid,
            entry["xbox"],
            self._domain_of(entry["pack"]) if isinstance(entry["pack"], dict) else "official",
            entry["qq"],
            "manual",
            confirmed_by=admin_id,
        )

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
        """头像验证通过后再走绑定事务（验证在线程池，不阻塞网关）。

        集群 member 角色：验证收口到主服（§五-2）——经 verify_request
        上交主服统一执行（下载/pHash/缓存/限速只在主服生效），结果回执
        后继续绑定；standalone / gateway 在本地执行（原路径不变）。
        """
        from .qq_bind_verify import QQBindVerifier, VerifyInput

        sender = pack.get("sender") or {}
        data = VerifyInput(
            app_id=str(getattr(self.adapter, "app_id", "") or ""),
            openid=str(user_id),
            global_openid=str(sender.get("openid") or ""),
            avatar_url=str(sender.get("avatar") or ""),
            qq=qq_number,
            threshold=int(self.conf.get("qq_bind_avatar_threshold", 6)),
        )
        rate_limit = int(self.conf.get("qq_bind_rate_limit", 3) or 0)

        member = getattr(self.plugin, "cluster_member", None)
        if member is not None:
            self._verify_via_gateway(pack, reply, user_id, xbox, domain, qq_number, data, rate_limit)
            return

        verifier = getattr(self, "_qq_verifier", None)
        if verifier is None:
            verifier = QQBindVerifier(self.logger)
            self._qq_verifier = verifier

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
                self._start_bind(
                    pack, reply, user_id, xbox, domain, qq_number, "avatar",
                    verify_distance=result.distance,
                )

            # 回游戏主线程执行（reply 与白名单命令都要求主线程）
            try:
                self.plugin.run_on_main(apply)
            except Exception:
                apply()

        verifier.verify(data, on_verified, rate_limit=rate_limit)

    def _verify_via_gateway(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        xbox: str,
        domain: str,
        qq_number: str,
        data: Any,
        rate_limit: int,
    ) -> None:
        """member 角色：头像验证经内部总线上交主服执行（verify_request/result）。"""
        from .qq_bind_verify import VerifyResult

        def on_verified(result: Any) -> None:
            def apply() -> None:
                if not result.ok:
                    if result.reason == "no_pillow":
                        reply(_t("whitelist.reply.qq_bind_no_pillow"), True)
                    else:
                        reply(
                            _t("whitelist.reply.qq_bind_verify_failed", reason=qq_bind_reason_text(result.reason)),
                            True,
                        )
                    self.logger.info(
                        _t("whitelist.log.qq_bind_rejected", user_id=user_id, qq=qq_number, reason=result.reason)
                    )
                    return
                self._start_bind(
                    pack, reply, user_id, xbox, domain, qq_number, "avatar",
                    verify_distance=result.distance,
                )

            try:
                self.plugin.run_on_main(apply)
            except Exception:
                apply()

        submit = getattr(self.plugin, "submit_cluster_verify", None)
        payload = {
            "app_id": data.app_id,
            "openid": data.openid,
            "global_openid": data.global_openid,
            "avatar_url": data.avatar_url,
            "qq": data.qq,
            "threshold": data.threshold,
            "rate_limit": rate_limit,
        }
        sent = bool(
            callable(submit)
            and submit(payload=payload, on_result=lambda r: on_verified(VerifyResult(
                ok=bool(r.get("ok")),
                reason=str(r.get("reason") or ""),
                distance=r.get("distance") if isinstance(r.get("distance"), int) else None,
            )))
        )
        if not sent:
            # 主服连接已断（或插件未接线）：按验证超时处理，不允许免验证直绑
            on_verified(VerifyResult(ok=False, reason="verify_timeout"))

    def _start_bind(
        self,
        pack: dict[str, Any],
        reply: Any,
        user_id: Any,
        xbox: str,
        domain: str,
        qq_number: str | None,
        verified: str | None,
        verify_distance: int | None = None,
        confirmed_by: str | None = None,
    ) -> None:
        """绑定事务：游戏侧加白成功后提交本地记录（含可选 qq 扩展字段与留痕）。

        留痕字段：avatar 模式 verified_at / verify_distance；manual 模式
        confirmed_by（确认者 openid）/ confirmed_at。
        """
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
                    now = int(time.time())
                    extra = {
                        "qq": qq_number,
                        "openid": str(sender.get("openid") or ""),
                        "verified": verified or "",
                        "bound_at": now,
                    }
                    if verified == "avatar":
                        extra["verified_at"] = now
                        if verify_distance is not None:
                            extra["verify_distance"] = int(verify_distance)
                    if confirmed_by:
                        extra["confirmed_by"] = str(confirmed_by)
                        extra["confirmed_at"] = now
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
