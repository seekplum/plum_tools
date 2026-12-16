"""meta 多仓工作区辅助命令行工具入口。"""

from __future__ import annotations

import sys

from plum_tools._pmeta.cli import parse_args
from plum_tools._pmeta.config import MetaError
from plum_tools._pmeta.constants import ExitCode
from plum_tools._pmeta.service import run
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.printer import AnsiStyle, display_path_text, print_styled


@cli_entry
def main(argv: list[str] | None = None) -> int:
    """解析参数并调度 pmeta 子命令。"""
    args = parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, MetaError) as exc:
        print_styled(f"错误: {display_path_text(str(exc))}", AnsiStyle.ERROR, file=sys.stderr)
        return int(ExitCode.FAILURE)
    except EOFError:
        print_styled("\n已取消。", AnsiStyle.WARN, file=sys.stderr)
        return int(ExitCode.CANCELLED)


if __name__ == "__main__":
    raise SystemExit(main())
