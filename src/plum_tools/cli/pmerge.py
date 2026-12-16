"""通过显式子命令按层级预览并合并迁移目录。"""

from __future__ import annotations

import sys

from plum_tools._pmerge.cli import parse_args
from plum_tools._pmerge.constants import ExitCode
from plum_tools._pmerge.service import run
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.printer import display_path_text, emit


@cli_entry
def main(argv: list[str] | None = None) -> int:
    """解析参数并调度 scan/normalize/show/run 流程，统一格式化错误与取消退出码。"""
    args = parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError) as exc:
        emit(f"已停止: {display_path_text(str(exc))}", file=sys.stderr)
        return ExitCode.FAILURE
    except EOFError:
        emit("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
