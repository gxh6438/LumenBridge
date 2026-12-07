"""群内管理员命令：@ 批量添加管理员 + 集群管理命令（执行/关服）。

命令一：``/添加管理员 @甲 @乙 @丙``（繁体 / 英文变体同样接受，不区分
大小写）。仅现有管理员可用；被 @ 的用户写入**来源适配器**的管理员列表
（自动去重）：个人号域写入 QQ 号，官方域写入成员 openid（@ 提及由官方
翻译层统一转成 OneBot at 段）。

命令二（仅主服角色）：``/执行 [服名|all] <命令>`` 与 ``/关服 [服名|all]``
——按选择器路由到目标服务器执行并聚合单条回执（§2.4 流 3）。认领的
消息带 ``_lumen_cluster_claim`` 标记，正则引擎据此跳过，防止二次执行；
无有效选择器的 ``/执行`` 不认领，交由正则引擎按单服语义处理（与旧版
行为一致）。

权限边界：发送者必须已是该适配器管理员——普通群员无法自我提权或
远程执行命令；上限与合法性由 ConnectionManager 校验。写入即时生效
（update 自动失效管理员键缓存），无需重载连接。
"""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any

from ..i18n import t as _t
from .textutil import match_command_prefix, message_text

if TYPE_CHECKING:
    from ..plugin import LumenBridgePlugin

# 添加管理员命令前缀：全语言变体常驻接受；匹配不区分大小写
_ADD_ADMIN_COMMANDS = ("/添加管理员", "/添加管理員", "/addadmin")

# 集群执行/关服命令前缀（主服角色专用；/执行 无选择器时交给正则引擎）
_EXEC_COMMANDS = ("/执行", "/執行")
_STOP_COMMANDS = ("/关服", "/關服")

# raw_message 中的 @ CQ 码（兜底解析：协议端只给字符串消息时用）
_CQ_AT_QQ_RE = re.compile(r"\[CQ:at,qq=([^\],\s&#]+)\]")

# OneBot at 段的“全体成员”特殊值，不作为可添加的标识
_AT_ALL = "all"


def extract_at_ids(pack: dict[str, Any]) -> list[str]:
    """提取消息中被 @ 的用户标识（QQ 号 / openid），保序去重。

    优先走 message 段列表，回退解析 @ CQ 码；排除“全体成员”与机器人自身。
    """
    self_id = str(pack.get("self_id") or "")
    found: list[str] = []
    segments = pack.get("message")
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict) and seg.get("type") == "at":
                qq = str((seg.get("data") or {}).get("qq") or "").strip()
                if qq and qq != _AT_ALL and qq != self_id:
                    found.append(qq)
    if not found:
        raw = str(pack.get("raw_message", "") or "")
        for match in _CQ_AT_QQ_RE.finditer(raw):
            qq = match.group(1).strip()
            if qq and qq != _AT_ALL and qq != self_id:
                found.append(qq)
    return list(dict.fromkeys(found))


class AdminCommandModule:
    """群内管理员命令处理（/添加管理员 @…）。"""

    def __init__(self, plugin: "LumenBridgePlugin") -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or plugin.logger
        self.bus = plugin.bus
        # 不叠加群过滤：group_allowed 对未配置群列表的适配器放行任意群，
        # 权限由发送者是否为该适配器管理员兜底
        self.bus.on("message.group.normal", self._on_group_message)

    def _on_group_message(self, pack: dict[str, Any], reply: Any) -> None:
        text = message_text(pack)
        if match_command_prefix(text, _ADD_ADMIN_COMMANDS):
            self._handle_add_admin(pack, reply)
            return
        self._handle_cluster_exec(pack, reply, text)

    # ---- 集群管理命令（仅主服角色）：/执行 [服名|all] <命令>、/关服 [服名|all] ----

    def _handle_cluster_exec(self, pack: dict[str, Any], reply: Any, text: str) -> None:
        """按选择器把执行/关服路由到目标服务器（§2.4 流 3 扩展）。

        认领（_lumen_cluster_claim）后正则引擎整条跳过，防止同一消息被
        本地规则二次执行；标记随事件扇出同步给成员。无有效选择器的
        ``/执行`` 不认领，交由正则引擎按单服语义处理。
        """
        if getattr(self.plugin, "cluster_role", "standalone") != "gateway":
            return
        router = getattr(self.plugin, "cluster_router", None)
        if router is None:
            return
        stripped = str(text or "").strip()
        head = next((c for c in (*_EXEC_COMMANDS, *_STOP_COMMANDS) if stripped.startswith(c)), None)
        if head is None:
            return
        rest = stripped[len(head):].strip()

        if head in _STOP_COMMANDS:
            # /关服：无选择器=仅本服（安全默认，全服须显式 /关服 all）
            args = f"{rest} stop".strip() if rest else "stop"
        else:
            wm = getattr(self.plugin, "whitelist_module", None)
            if wm is None:
                return
            selector = wm._match_server_selector(rest, wm._known_servers())
            if selector is None:
                return  # 无有效选择器：不认领，交由正则引擎（单服语义）
            remainder = rest.split(None, 1)
            if len(remainder) < 2 or not remainder[1].strip():
                pack["_lumen_cluster_claim"] = "exec"
                reply(_t("admincmd.reply.exec_usage", command=_t("admincmd.exec_command_word")), True)
                return
            args = rest

        if not self._is_admin_sender(pack):
            reply(_t("admincmd.reply.permission_denied"), True)
            return
        pack["_lumen_cluster_claim"] = "exec"
        router.route(kind="exec", args=args, pack=pack, reply=reply, local_executor=self._exec_local)

    def _exec_local(self, rest: str, capture: Any) -> None:
        """本服执行路由命令（rest=命令文本），回执经 capture 聚合。

        命令执行阻塞至多 command_timeout 秒，放后台线程避免卡事件线程。
        """
        cmd = str(rest or "").strip()

        def _run() -> None:
            regex = getattr(self.plugin, "regex_module", None)
            if regex is None or not cmd:
                capture(_t("admincmd.reply.exec_unavailable"), False)
                return
            capture(regex.run_command_capture(cmd) or _t("cluster.exec_done"), False)

        threading.Thread(target=_run, name="lumen-cluster-exec", daemon=True).start()

    def _is_admin_sender(self, pack: dict[str, Any]) -> bool:
        """发送者是否机器人管理员（admin_qq 集合，官方域为 openid）。"""
        try:
            user_id = str((pack.get("sender") or {}).get("user_id") or pack.get("user_id") or "")
            return user_id in self.plugin.connections.admin_key_set()
        except Exception:
            return False

    def _handle_add_admin(self, pack: dict[str, Any], reply: Any) -> None:
        adapter_id = str(pack.get("_lumen_adapter_id", "") or "")
        if not adapter_id:
            return
        connections = getattr(self.plugin, "connections", None)
        adapter = connections.get(adapter_id) if connections is not None else None
        if adapter is None:
            return

        # 权限：发送者必须已是该适配器的管理员（普通群员无法提权）
        sender = pack.get("sender")
        if not isinstance(sender, dict):
            sender = {}
        user_key = str(sender.get("user_id") or pack.get("user_id") or "").strip()
        admins = connections.parse_groups_loose(adapter.get("admin_qq"))
        if not user_key or user_key not in admins:
            self.logger.warning(
                _t(
                    "admincmd.log.denied",
                    user=user_key or "?",
                    name=adapter.get("name") or adapter_id,
                )
            )
            reply(_t("admincmd.reply.permission_denied"), True)
            return

        targets = extract_at_ids(pack)
        if not targets:
            reply(_t("admincmd.reply.format_hint", command=_t("admincmd.command_word")), True)
            return

        added = [qq for qq in targets if qq not in admins]
        if not added:
            reply(_t("admincmd.reply.already_admin"), True)
            return
        try:
            connections.update(adapter_id, {"admin_qq": admins + added})
        except Exception as exc:  # noqa: BLE001 - 校验失败（如超上限）原样回执
            reply(_t("admincmd.reply.add_failed", error=exc), True)
            return
        self.logger.info(
            _t(
                "admincmd.log.added",
                name=adapter.get("name") or adapter_id,
                users=", ".join(added),
            )
        )
        reply(_t("admincmd.reply.add_success", count=len(added), users=", ".join(added)), True)
