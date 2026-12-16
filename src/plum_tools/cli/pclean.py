"""通过显式子命令预览和清理可重建文件或工具缓存。"""

import shlex
import shutil
import subprocess
import sys

from plum_tools._cleanup.cli import parse_args
from plum_tools._cleanup.constants import PROJECT_CATEGORIES, Command
from plum_tools._cleanup.filesystem import Trash
from plum_tools._cleanup.service import run
from plum_tools.utils.cli import cli_entry
from plum_tools.utils.printer import display_path_text, emit


@cli_entry
def main() -> int:
    """分流文件计划与原生工具流程，仅在显式执行模式下进入清理。"""
    if sys.platform not in {"darwin", "linux"}:
        emit("需要 macOS/Linux。", file=sys.stderr)
        return 2

    args = parse_args()
    try:
        trash = Trash() if args.command != Command.PRUNE else None
    except ImportError as exc:
        command = shlex.join([sys.executable, "-m", "pip", "install", "trash-cli"])
        emit(
            f"无法加载 trash-cli（{exc}），请在当前 Python 环境安装：{command}",
            file=sys.stderr,
        )
        return 2
    if args.categories & PROJECT_CATEGORIES and not shutil.which("git"):
        emit("项目扫描需要安装 Git；不会退回不检查忽略规则的模式。", file=sys.stderr)
        return 2
    try:
        return run(args, trash)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        emit(f"已停止: {display_path_text(str(exc))}", file=sys.stderr)
        return 1
    except EOFError:
        emit("\n已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
