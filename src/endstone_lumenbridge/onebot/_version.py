"""轻量版本工具：避免适配器层直接 import 包根（防循环依赖）。"""

from __future__ import annotations


def adapter_version() -> str:
    try:
        from endstone_lumenbridge import __version__

        return str(__version__)
    except Exception:  # pragma: no cover
        return "0.0.0"
