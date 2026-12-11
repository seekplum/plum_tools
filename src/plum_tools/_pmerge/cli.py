"""解析并校验 pmerge 子命令参数。"""

from __future__ import annotations

import argparse

from plum_tools._pmerge.constants import (
    CONFIRM_WORD,
    DEFAULT_IGNORE_NAMES,
    DEFAULT_PLAN_FILENAME,
    Command,
    OutputFormat,
    ShowStatus,
)
from plum_tools.utils.parser import get_base_parser

HELP_EPILOG = f"""示例:
  pmerge scan --src ~/PythonProjects ~/GolangProjects/src ~/WebProjects ~/JavaProjects \\
              --dest ~/projects --depth 3
  pmerge scan --src ~/PythonProjects ~/WebProjects --dest ~/projects --depth 3 --ignore '._*'
  pmerge scan --src ~/PythonProjects --dest ~/projects --depth 3 --save-plan /tmp/merge.json
  pmerge normalize --src ~/WebProjects ~/PythonProjects
  pmerge normalize --src ~/WebProjects/woqutech.com --remote origin --save-plan /tmp/normalize.json
  pmerge show
  pmerge show --status merged
  pmerge show --path meideng.net/doudian
  pmerge show --status errors
  pmerge show --path meideng.net/doudian --format shell > merge.sh
  pmerge show --from-plan /tmp/merge.json --json
  pmerge run
  pmerge run --from-plan /tmp/merge.json --yes

规则:
  必须先运行 scan 或 normalize 预览并生成计划文件（默认当前目录 {DEFAULT_PLAN_FILENAME}），再运行 run 执行。
  scan：第 1 .. depth-1 级目录作为可合并的容器目录；第 depth 级条目作为整体迁移单元。
  scan：深度小于 depth 的普通文件或软链接按原相对路径迁移，同样参与重复冲突检测。
  scan：深度小于 depth 的目录若包含 .git（浅层 Git 仓库），默认报错拦截，避免拆散仓库。
  normalize：递归扫描指定目录下的 Git 仓库，按远端完整 owner（含多级 subgroup）规范目录结构并保留当前仓库目录名。
  检测到任意冲突（多源重名、目标已存在、父路径冲突、路径重叠、浅层 Git 仓库）时拒绝保存计划。
  默认忽略条目: {", ".join(DEFAULT_IGNORE_NAMES)}；可用 --ignore 追加或 --no-default-ignore 禁用。
  run 执行前整批复核源身份与目标状态；交互确认需输入 {CONFIRM_WORD}（或使用 --yes）。
  全部迁移成功后默认清理源端已变空的中间父目录（保留源根目录本身），并移除计划文件。
"""


def _add_common_preview_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ignore",
        "-i",
        action="extend",
        nargs="+",
        default=[],
        metavar="PATTERN",
        help="追加忽略的文件/目录名模式（支持通配符，如 '._*'），不迁移也不参与冲突检查",
    )
    parser.add_argument(
        "--no-default-ignore",
        action="store_true",
        help=f"禁用默认忽略列表（默认忽略: {', '.join(DEFAULT_IGNORE_NAMES)}）",
    )
    parser.add_argument(
        "--save-plan",
        default=None,
        metavar="FILE",
        help=f"计划文件保存路径（默认当前目录 {DEFAULT_PLAN_FILENAME}；显式路径不覆盖已有文件）",
    )
    parser.add_argument(
        "--format",
        choices=[str(item) for item in OutputFormat],
        default=None,
        help="输出格式：tree（默认树形）、json（结构化 JSON）、shell（可审查执行的 bash 迁移脚本）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出预览结果（等价于 --format json）",
    )


def _add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--src",
        "-s",
        nargs="+",
        required=True,
        metavar="DIR",
        help="待合并迁移的一个或多个源根目录",
    )
    parser.add_argument(
        "--dest",
        "-d",
        required=True,
        metavar="DIR",
        help="合并后的目标根目录",
    )
    parser.add_argument(
        "--depth",
        "-l",
        type=int,
        required=True,
        metavar="N",
        help="迁移层级（>= 1）；前 N-1 级目录合并，第 N 级条目整体迁移",
    )
    _add_common_preview_arguments(parser)


def _add_normalize_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--src",
        "-s",
        nargs="+",
        required=True,
        metavar="DIR",
        help="待扫描规范化 Git 仓库的一个或多个根目录",
    )
    parser.add_argument(
        "--remote",
        "-r",
        default=None,
        metavar="NAME",
        help="优先解析的 Git remote 名称（默认优先 origin，不存在时回退 upstream 及其他 remote）",
    )
    _add_common_preview_arguments(parser)


def _add_show_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from-plan",
        default=None,
        metavar="FILE",
        help=f"已有计划文件路径（默认当前目录 {DEFAULT_PLAN_FILENAME}）",
    )
    parser.add_argument(
        "--path",
        "-p",
        action="extend",
        nargs="+",
        default=[],
        metavar="SUBPATH",
        help="按目标相对路径前缀筛选指定目录的合并情况（如 meideng.net/doudian）",
    )
    parser.add_argument(
        "--status",
        choices=[str(item) for item in ShowStatus],
        default=str(ShowStatus.ALL),
        help="按状态筛选展示内容：all（全部，默认）、merged（仅合并目录）、errors（仅异常）",
    )
    parser.add_argument(
        "--format",
        choices=[str(item) for item in OutputFormat],
        default=None,
        help="输出格式：tree（默认树形）、json（结构化 JSON）、shell（可审查执行的 bash 迁移脚本）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出预览结果（等价于 --format json）",
    )


def _add_run_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from-plan",
        default=None,
        metavar="FILE",
        help=f"已有计划文件路径（默认当前目录 {DEFAULT_PLAN_FILENAME}）",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help=f"跳过输入 {CONFIRM_WORD} 的交互确认",
    )
    parser.add_argument(
        "--keep-empty-dirs",
        action="store_true",
        help="迁移完成后保留源端变空的中间父目录（默认自动清理）",
    )


def build_parser() -> argparse.ArgumentParser:
    """构建 pmerge 参数解析器。"""
    parser = get_base_parser()
    parser.prog = "pmerge"
    parser.description = "按指定层级合并多个目录树到目标目录，必须先预览生成计划后再执行。"
    parser.epilog = HELP_EPILOG

    subparsers = parser.add_subparsers(
        dest="command",
        title="子命令",
        metavar="{" + ",".join(Command) + "}",
        required=True,
    )
    scan_parser = subparsers.add_parser(Command.SCAN, help="扫描目录、检测冲突、预览并保存迁移计划")
    normalize_parser = subparsers.add_parser(
        Command.NORMALIZE,
        help="扫描 Git 仓库，按远端 owner/repo 规范目录结构并生成计划",
    )
    show_parser = subparsers.add_parser(Command.SHOW, help="加载并复核已有迁移计划，仅预览")
    run_parser = subparsers.add_parser(Command.RUN, help="加载、复核并执行已有迁移计划")

    _add_scan_arguments(scan_parser)
    _add_normalize_arguments(normalize_parser)
    _add_show_arguments(show_parser)
    _add_run_arguments(run_parser)
    return parser


def resolve_ignore_patterns(args: argparse.Namespace) -> tuple[str, ...]:
    """合并默认忽略列表与用户自定义 --ignore 模式，保持顺序并去重。"""
    patterns: list[str] = []
    if not args.no_default_ignore:
        patterns.extend(DEFAULT_IGNORE_NAMES)
    patterns.extend(args.ignore)
    seen: set[str] = set()
    unique: list[str] = []
    for pattern in patterns:
        if pattern not in seen:
            seen.add(pattern)
            unique.append(pattern)
    return tuple(unique)


def _resolve_output_format(parser: argparse.ArgumentParser, args: argparse.Namespace) -> OutputFormat:
    if args.json and args.format not in (None, str(OutputFormat.JSON)):
        parser.error("--json 不能与非 json 的 --format 同时使用")
    return OutputFormat.JSON if args.json else OutputFormat(args.format or OutputFormat.TREE)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析并校验命令行参数。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in {Command.SCAN, Command.NORMALIZE}:
        if args.command == Command.SCAN and args.depth < 1:
            parser.error("--depth 必须大于等于 1")
        for pattern in args.ignore:
            if not pattern or "/" in pattern or pattern in {".", ".."}:
                parser.error(f"无效的忽略模式: {pattern!r}")
        args.ignore_patterns = resolve_ignore_patterns(args)
        args.output_format = _resolve_output_format(parser, args)
    elif args.command == Command.SHOW:
        output_format = _resolve_output_format(parser, args)
        if output_format == OutputFormat.SHELL and args.status == str(ShowStatus.ERRORS):
            parser.error("--format shell 不能与 --status errors 同时使用")
        args.output_format = output_format
    return args
