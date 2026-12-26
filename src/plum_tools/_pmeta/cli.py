"""解析并校验 pmeta 子命令参数。"""

from __future__ import annotations

import argparse

from plum_tools._pmeta.constants import (
    DEFAULT_EDITOR,
    DEFAULT_LINK_CANDIDATES,
    KEEP_ROOT_ENTRIES,
    WORKSPACE_FILE_NAME,
    Command,
    HookAction,
    WorkspaceMode,
)
from plum_tools.utils.parser import get_base_parser

HELP_EPILOG = """示例:
  pmeta workspace                           # auto 模式（默认）：优先 meta worktree 集，无集/无 .meta.yaml 时回退 git worktree
  pmeta workspace -m meta                   # meta 模式：仅选择 meta git worktree list 的集
  pmeta workspace -m git                    # git 模式：仅选择当前仓库的原生 git worktree
  pmeta workspace -q miniapp                # 带初始关键字进入交互选择
  pmeta workspace fix-miniapp-relaunch -o   # 直接切换并用 code 打开
  pmeta workspace --from-payload            # 从 post-create hook stdin payload 更新
  pmeta remove                              # 交互式模糊搜索并多选删除 worktree（别名 rm）
                                            # 默认优先 meta worktree 集，无集/无 .meta.yaml 时回退 git worktree
  pmeta rm set-a set-b --force              # 强制删除多个指定的 worktree 集，并强制删除主仓库对应分支
  pmeta rm --dry-run                        # 预览将要删除的 worktree 集与分支，不实际执行
  pmeta sync                                # 同步 .vscode/settings.json、.ignore 与 .gitignore（无 .meta.yaml 仅同步单仓配置）
  pmeta link-env < payload.json             # 软链主 checkout 中被 git 忽略的环境文件
  pmeta hook post-create < payload.json     # 执行完整的 post-create hook（软链 + 更新 workspace）
"""


def _add_mode_arguments(parser: argparse.ArgumentParser, *, default_mode: WorkspaceMode = WorkspaceMode.AUTO) -> None:
    """为子命令追加 --mode/--fallback：worktree 来源模式与 meta 模式下的回退开关。"""
    parser.add_argument(
        "--mode",
        "-m",
        choices=[str(item) for item in WorkspaceMode],
        default=str(default_mode),
        help=(
            f"worktree 来源模式（默认 {default_mode}）："
            "auto=优先 meta worktree 集，不存在时回退 git worktree；"
            "meta=仅使用 meta git worktree list 的集（需要 .meta.yaml）；"
            "git=仅使用当前目录所在仓库的 git worktree"
        ),
    )
    parser.add_argument(
        "--fallback",
        action="store_true",
        help="meta 模式下目标不存在时回退到 git worktree（默认报错退出；auto 模式已自动回退）",
    )


def _add_root_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--root",
        "-r",
        default=None,
        metavar="DIR",
        help="meta 工作区根目录（默认从当前目录向上查找 .meta.yaml）",
    )


def _add_workspace_arguments(parser: argparse.ArgumentParser) -> None:
    _add_root_argument(parser)
    parser.add_argument(
        "name",
        nargs="?",
        default=None,
        help="worktree 集名称；省略时进入交互式模糊选择",
    )
    parser.add_argument(
        "--from-payload",
        action="store_true",
        help="从 stdin 读取 meta post-create hook 的 JSON payload",
    )
    parser.add_argument(
        "--query",
        "-q",
        default="",
        metavar="TEXT",
        help="交互模式下的初始模糊搜索关键字",
    )
    parser.add_argument(
        "--open",
        "-o",
        action="store_true",
        help="更新后直接用编辑器打开 workspace（交互模式未指定时默认询问且默认为否）",
    )
    parser.add_argument(
        "--editor",
        default=DEFAULT_EDITOR,
        metavar="CMD",
        help=f"打开 workspace 的编辑器命令（默认 {DEFAULT_EDITOR}）",
    )
    parser.add_argument(
        "--filename",
        default=WORKSPACE_FILE_NAME,
        metavar="NAME",
        help=f"生成的 workspace 文件名（默认 {WORKSPACE_FILE_NAME}）",
    )
    _add_mode_arguments(parser)


def _add_remove_arguments(parser: argparse.ArgumentParser) -> None:
    _add_root_argument(parser)
    parser.add_argument(
        "names",
        nargs="*",
        default=[],
        metavar="NAME",
        help="要删除的一个或多个 worktree 集名称；省略时进入交互式多选模糊搜索",
    )
    parser.add_argument(
        "--query",
        "-q",
        default="",
        metavar="TEXT",
        help="交互模式下的初始模糊搜索关键字",
    )
    parser.add_argument(
        "--force",
        "-f",
        action="store_true",
        help="强制删除包含未提交修改的 worktree 集，并强制删除主仓库中未合并的对应分支"
        "（透传 --force 给 meta，分支删除由 git branch -d 改为 -D）",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="仅预览删除操作，不实际删除 worktree 与主仓库分支",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="跳过删除前的二次确认提示",
    )
    _add_mode_arguments(parser)


def _add_sync_arguments(parser: argparse.ArgumentParser) -> None:
    _add_root_argument(parser)
    parser.add_argument(
        "--keep",
        action="extend",
        nargs="+",
        default=[],
        metavar="ENTRY",
        help=f"追加在侧边栏与 .ignore 中保留的根目录条目（默认保留: {', '.join(KEEP_ROOT_ENTRIES)}）",
    )
    _add_mode_arguments(parser)


def _add_link_env_arguments(parser: argparse.ArgumentParser) -> None:
    _add_root_argument(parser)
    parser.add_argument(
        "--pattern",
        "-p",
        action="extend",
        nargs="+",
        default=[],
        metavar="GLOB",
        help=f"追加需要软链的环境文件通配符（默认: {', '.join(DEFAULT_LINK_CANDIDATES)}）",
    )
    _add_mode_arguments(parser, default_mode=WorkspaceMode.META)


def _add_hook_arguments(parser: argparse.ArgumentParser) -> None:
    _add_root_argument(parser)
    parser.add_argument(
        "action",
        choices=[str(item) for item in HookAction],
        help="要执行的 meta worktree hook 动作",
    )
    parser.add_argument(
        "--pattern",
        "-p",
        action="extend",
        nargs="+",
        default=[],
        metavar="GLOB",
        help="追加需要软链的环境文件通配符",
    )
    parser.add_argument(
        "--filename",
        default=WORKSPACE_FILE_NAME,
        metavar="NAME",
        help=f"生成的 workspace 文件名（默认 {WORKSPACE_FILE_NAME}）",
    )
    _add_mode_arguments(parser, default_mode=WorkspaceMode.META)


def build_parser() -> argparse.ArgumentParser:
    """构建 pmeta 参数解析器。"""
    parser = get_base_parser()
    parser.prog = "pmeta"
    parser.description = "meta 多仓工作区辅助工具：VS Code 配置、worktree 交互切换与 hook 自动化。"
    parser.epilog = HELP_EPILOG

    subparsers = parser.add_subparsers(
        dest="command",
        title="子命令",
        metavar="{" + ",".join(Command) + "}",
        required=True,
    )
    workspace_parser = subparsers.add_parser(
        Command.WORKSPACE,
        help="交互式选择或按名称更新 current.code-workspace",
    )
    remove_parser = subparsers.add_parser(
        Command.REMOVE,
        aliases=["rm"],
        help="交互式多选或按名称批量删除 worktree 集",
    )
    sync_parser = subparsers.add_parser(
        Command.SYNC,
        help="根据 .meta.yaml 同步 .vscode/settings.json、.ignore 与 .gitignore",
    )
    link_env_parser = subparsers.add_parser(
        Command.LINK_ENV,
        help="从 post-create payload 软链本地忽略的环境文件到 worktree",
    )
    hook_parser = subparsers.add_parser(
        Command.HOOK,
        help="执行 meta worktree 生命周期 hook（如 post-create）",
    )

    _add_workspace_arguments(workspace_parser)
    _add_remove_arguments(remove_parser)
    _add_sync_arguments(sync_parser)
    _add_link_env_arguments(link_env_parser)
    _add_hook_arguments(hook_parser)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析并校验 pmeta 命令行参数。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "rm":
        args.command = str(Command.REMOVE)
    if args.command == Command.WORKSPACE:
        if args.from_payload and args.name:
            parser.error("--from-payload 不能与 worktree 集名称同时使用")
        if args.from_payload and args.query:
            parser.error("--from-payload 不能与 --query 同时使用")
        if args.name and args.query:
            parser.error("指定 worktree 集名称时不能同时使用 --query")
    elif args.command == Command.REMOVE and args.names and args.query:
        parser.error("指定 worktree 集名称时不能同时使用 --query")
    if hasattr(args, "mode"):
        args.mode = WorkspaceMode(args.mode)
    if getattr(args, "fallback", False) and getattr(args, "mode", None) != WorkspaceMode.META:
        parser.error("--fallback 仅在 --mode meta 时有效")
    return args
