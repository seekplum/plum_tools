"""批量替换 IDE（VS Code / Insiders / Cursor）最近打开记录中的路径前缀。"""

from __future__ import annotations

import sqlite3
import sys

from plum_tools._ide_recent.cli import parse_args
from plum_tools._ide_recent.constants import ExitCode
from plum_tools._ide_recent.service import run
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.printer import display_path_text, emit


@cli_entry
def main(argv: list[str] | None = None) -> int:
    """解析参数并调度 IDE 最近打开记录替换流程。"""
    args = parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, sqlite3.Error) as exc:
        emit(f"已停止: {display_path_text(str(exc))}", file=sys.stderr)
        return ExitCode.FAILURE
    except EOFError:
        emit("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
