"""子插件集群接口（``ctx.cluster``，Phase 4a）。

三种角色统一视图：
- ``standalone``（默认）：``enabled=False``，成员表为空，查询走本地白名单；
- ``gateway``：成员表直读内部总线在线连接表（含能力位），查询走网关聚合；
- ``member``：成员表来自最近 ``member_list`` 缓存，查询经 ``query`` 通道
  上交主服聚合（超时回 None 兜底）。

线程说明：``members()`` / ``is_online()`` 任意线程可调（锁保护快照）；
``lookup_xbox`` 的 callback 模式不阻塞调用线程，结果在回调线程到达；
同步便捷版 ``get_xbox_by_qq_number`` 在后台线程调用为宜（跨服时阻塞
至多 timeout 秒，勿在 bus 事件线程内传 timeout）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from ..plugin import LumenBridgePlugin


class ClusterBridge:
    """注入给子插件的集群视图（挂在 :class:`LumenContext`.cluster）。"""

    def __init__(self, plugin: "LumenBridgePlugin") -> None:
        self._plugin = plugin

    # ------------------------------------------------------------------
    # 角色 / 拓扑
    # ------------------------------------------------------------------

    @property
    def role(self) -> str:
        """集群角色："gateway" | "member" | "standalone"。"""
        return str(getattr(self._plugin, "cluster_role", "standalone") or "standalone")

    @property
    def server_name(self) -> str:
        """本服名称（standalone 未配置时为空串）。"""
        return str(getattr(self._plugin, "server_name", "") or "")

    @property
    def enabled(self) -> bool:
        """集群是否启用且处于工作状态（gateway 运行 / member 已连接）。"""
        if self.role == "gateway":
            gateway = getattr(self._plugin, "cluster_gateway", None)
            return bool(gateway is not None and getattr(gateway, "is_running", False))
        if self.role == "member":
            member = getattr(self._plugin, "cluster_member", None)
            return bool(member is not None and getattr(member, "is_connected", False))
        return False

    def members(self) -> list[dict[str, Any]]:
        """成员表快照（不含本服自身；gateway=在线连接表，member=最近缓存）。

        条目字段：server_name / version / ip / online / players / cpu /
        memory / latency / connected_at / last_seen / caps（能力位列表）。
        """
        table = self._plugin.cluster_members_view()
        return [dict(info) for info in table.values() if isinstance(info, dict)]

    def is_online(self, server_name: str) -> bool:
        """指定服务器是否在线（gateway 视角=连接表；member 视角=最近缓存）。"""
        return bool(self._plugin.cluster_members_view().get(str(server_name)))

    def member_caps(self, server_name: str) -> list[str]:
        """成员声明的能力位（不在线或未声明返回空列表；灰态判断用）。"""
        info = self._plugin.cluster_members_view().get(str(server_name))
        caps = info.get("caps") if isinstance(info, dict) else None
        return [str(c) for c in caps] if isinstance(caps, list) else []

    def refresh(self, callback: Callable[[list[dict[str, Any]]], None] | None = None) -> bool:
        """经 query 通道向主服拉取全量成员表（异步，callback(成员列表)）。

        gateway 视角直读即返；member 视角回执后自动更新本地缓存；
        未连接主服返回 False。
        """
        if self.role == "gateway":
            table = self.members()
            if callback is not None:
                try:
                    callback(table)
                except Exception:  # noqa: BLE001
                    pass
            return True
        if self.role != "member":
            return False

        def on_result(result: dict[str, Any]) -> None:
            if callback is None:
                return
            try:
                data = result.get("data") or {}
                callback([
                    dict(info) for info in (data.get("members") or {}).values()
                    if isinstance(info, dict)
                ])
            except Exception:  # noqa: BLE001
                pass

        return bool(self._plugin.submit_cluster_query("member_table", {}, on_result))

    # ------------------------------------------------------------------
    # 跨服查询
    # ------------------------------------------------------------------

    def lookup_xbox(
        self,
        qq: int | str,
        callback: Callable[[str | None, str | None], None],
        timeout: float = 3.0,
    ) -> bool:
        """跨服 Xbox 绑定聚合查询（异步回调 callback(xbox, found_on)）。

        本地命中即时回调；未命中时跨服聚合。返回 False 表示未启用集群
        或未连接主服（此时也会以 (None, None) 回调一次，方便无分支消费）。
        """
        if self.role == "standalone" or not self._number_ok(qq):
            try:
                callback(None, None)
            except Exception:  # noqa: BLE001
                pass
            return False
        self._plugin.cluster_xbox_lookup(qq, timeout=timeout, callback=callback)
        return True

    def get_xbox_by_qq_number(self, qq: int | str, timeout: float | None = None) -> str | None:
        """跨服 Xbox 绑定聚合查询（同步便捷版；语义同 LumenContext 同名方法）。

        timeout=None：仅本地白名单（零开销）；timeout>0：本地未命中时
        跨服聚合，阻塞至多 timeout 秒，超时回 None 兜底。
        """
        if timeout is None:
            wl = getattr(self._plugin, "whitelist_module", None)
            if wl is None or not self._number_ok(qq):
                return None
            try:
                return wl.get_xbox_by_qq_number(qq)
            except Exception:  # noqa: BLE001
                return None
        return self._plugin.cluster_xbox_lookup(qq, timeout=timeout)

    @staticmethod
    def _number_ok(qq: int | str) -> bool:
        text = str(qq).strip()
        return bool(text)
