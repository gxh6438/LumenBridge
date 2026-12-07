"""集群操作审计日志（Phase 4b，roadmap §二 Phase 4 第 14 条）。

网关侧记录：谁在何时对哪个成员做了 config / rules / subplugin / pip /
白名单 / 连接管理变更（rid 关联）。WebUI 系统页可查看。

写入约定：
- 纯追加写（JSONL，一行一条）；
- 单文件超过 ``_MAX_BYTES``（5MB）轮转一次：``audit.jsonl`` →
  ``audit.jsonl.old``（覆盖旧轮转文件，只保留一代）；
- token 等敏感值不落日志（调用方负责脱敏 detail）；
- 线程安全（append 持锁）；文件 IO 失败静默（审计不阻塞主流程）。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

# 单文件轮转阈值（字节）
_MAX_BYTES = 5 * 1024 * 1024
# 轮转保留代数：audit.jsonl.old（覆盖式，仅一代）
_ROTATED_SUFFIX = ".old"
# 单条审计记录的字段上限（防 detail 载荷异常膨胀）
_DETAIL_MAX_CHARS = 2000


class ClusterAuditLogger:
    """集群操作审计器（仅 gateway 角色创建）。"""

    def __init__(self, path: Path | str, max_bytes: int = _MAX_BYTES) -> None:
        self._path = Path(path)
        self._max_bytes = max(64 * 1024, int(max_bytes))
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def log(
        self,
        action: str,
        target: str,
        *,
        actor: str = "webui",
        detail: Any = None,
        rid: str = "",
        origin_ip: str = "",
    ) -> None:
        """追加一条审计记录。

        action：config.set / rules.save / rules.global.save / subplugin.* /
        pip.* / whitelist.* / cluster.kick / cluster.token 等；
        target：目标成员服名（gateway 自身为 ``gateway``）；
        actor：操作来源（webui / 命令），origin_ip 为发起端 IP；
        rid：关联的 rpc rid（批量操作逐服一条，rid 对应回执）。
        """
        entry = {
            "time": round(time.time(), 3),
            "action": str(action or "")[:64],
            "target": str(target or "")[:64],
            "actor": str(actor or "")[:64],
            "origin_ip": str(origin_ip or "")[:64],
            "rid": str(rid or "")[:64],
            "detail": self._clean_detail(detail),
        }
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        try:
            with self._lock:
                self._rotate_if_needed()
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except OSError:
            # 审计失败不阻塞业务（磁盘满 / 权限问题静默降级）
            pass

    def _rotate_if_needed(self) -> None:
        """超过 max_bytes 时轮转一次（覆盖旧 .old，仅保留一代）。"""
        try:
            if self._path.is_file() and self._path.stat().st_size >= self._max_bytes:
                rotated = self._path.with_name(self._path.name + _ROTATED_SUFFIX)
                rotated.unlink(missing_ok=True)
                self._path.replace(rotated)
        except OSError:
            pass

    @staticmethod
    def _clean_detail(detail: Any) -> Any:
        """detail 规整：字符串截断；其他类型 JSON 化后截断，失败降级 repr。"""
        if detail is None:
            return None
        if isinstance(detail, str):
            text = detail
        else:
            try:
                text = json.dumps(detail, ensure_ascii=False)
            except (TypeError, ValueError):
                text = repr(detail)
        if len(text) > _DETAIL_MAX_CHARS:
            return text[: _DETAIL_MAX_CHARS - 1] + "…"
        return text

    # ------------------------------------------------------------------
    # 读取（WebUI 系统页）
    # ------------------------------------------------------------------

    def tail(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取最近 limit 条记录（新→旧）；解析失败的行跳过。"""
        limit = max(1, min(int(limit), 1000))
        entries: list[dict[str, Any]] = []
        for path in (self._path, self._path.with_name(self._path.name + _ROTATED_SUFFIX)):
            try:
                if not path.is_file():
                    continue
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if len(entries) >= limit:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    entries.append(item)
            if len(entries) >= limit:
                break
        return entries
