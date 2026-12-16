"""按基准文件或 Git 基准版本的 key 顺序递归重排配置文件。"""

from __future__ import annotations

import sys

from plum_tools._porder.cli import parse_args
from plum_tools._porder.constants import ExitCode
from plum_tools._porder.git_ops import GitError
from plum_tools._porder.service import run
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.printer import AnsiStyle, display_path_text, print_styled


@cli_entry
def main(argv: list[str] | None = None) -> int:
    """解析参数并执行配置文件重排流程。"""
    args = parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, GitError) as exc:
        print_styled(f"错误: {display_path_text(str(exc))}", AnsiStyle.ERROR, file=sys.stderr)
        return int(ExitCode.FAILURE)


if __name__ == "__main__":
    raise SystemExit(main())
