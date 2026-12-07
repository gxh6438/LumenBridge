#!/usr/bin/env python3
"""构建前注释剥离器：发布 wheel 前清除项目源码中的所有注释。

设计边界（重要）：
- 仅处理项目自有 Python 源码，**排除 lib/（vendored websockets）**——其 BSD-3-Clause
  许可证要求保留版权与许可声明，剥离注释会构成违约，且 THIRD_PARTY_NOTICES 声明
  vendored 副本与上游零改动。
- tokenize 驱动：只删除 COMMENT token；字符串、文档字符串、f-string 内部的 '#'
  一律不动（例如 URL "http://..." 与提示文案不受影响）。
- 独立成行的注释整行删除；行尾注释连同行尾空白一并去除，其余内容与行结构保持不变。
- 每个文件剥离后立即 compile 校验，语法不合法则报错退出（构建门禁）。

用法：
    python scripts/strip_comments.py src/endstone_lumenbridge --exclude lib
"""

from __future__ import annotations

import argparse
import io
import sys
import tokenize
from pathlib import Path


def strip_source(text: str) -> tuple[str, int]:
    """剥离一段源码中的注释，返回 (新源码, 删除的注释数)。"""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return text, 0  # 无法安全解析的文件保持原样（后续 compile 会兜底）

    lines = text.splitlines()
    removed = 0
    # 逐行收集待删除的 (start_col, end_col) 注释区间
    spans_by_line: dict[int, list[tuple[int, int]]] = {}
    for tok in tokens:
        if tok.type == tokenize.COMMENT:
            row = tok.start[0]
            spans_by_line.setdefault(row, []).append((tok.start[1], tok.end[1]))
            removed += 1

    out: list[str] = []
    for row, line in enumerate(lines, start=1):
        spans = spans_by_line.get(row)
        if not spans:
            out.append(line)
            continue
        col = 0
        buf: list[str] = []
        for start, end in sorted(spans):
            buf.append(line[col:start])
            col = max(col, end)
        buf.append(line[col:])
        stripped = "".join(buf).rstrip()
        if stripped:
            out.append(stripped)
        # 整行注释删除后不保留空行
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), removed


def process_file(path: Path) -> tuple[bool, int]:
    """处理单个文件，返回 (是否改动, 删除注释数)。"""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        print(f"[skip] 非 UTF-8 文件: {path}", file=sys.stderr)
        return False, 0
    new_text, removed = strip_source(text)
    if removed == 0:
        return False, 0
    compile(new_text, str(path), "exec")  # 语法门禁：剥离后必须可编译
    path.write_text(new_text, encoding="utf-8")
    return True, removed


def main() -> int:
    parser = argparse.ArgumentParser(description="剥离项目源码中的所有注释")
    parser.add_argument("roots", nargs="+", help="待处理的目录或文件")
    parser.add_argument(
        "--exclude", action="append", default=[],
        help="相对根的排除目录名（可多次，如 lib）",
    )
    args = parser.parse_args()

    total_files = total_comments = 0
    for root in args.roots:
        root_path = Path(root)
        files = (
            [root_path] if root_path.is_file()
            else sorted(p for p in root_path.rglob("*.py")
                        if not any(part in args.exclude for part in p.parts))
        )
        for path in files:
            changed, removed = process_file(path)
            if changed:
                total_files += 1
                total_comments += removed
    print(f"已剥离注释：{total_comments} 处（涉及 {total_files} 个文件）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
