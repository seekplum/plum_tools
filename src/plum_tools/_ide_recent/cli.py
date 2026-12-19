"""解析并校验 pide_recent 的 scan/show/run 子命令参数。"""

from __future__ import annotations

import argparse

from plum_tools._ide_recent.constants import (
    BACKUP_SUFFIX,
    CONFIRM_WORD,
    DEFAULT_PLAN_FILENAME,
    AppName,
    Command,
)
from plum_tools.utils.parser import get_base_parser

HELP_EPILOG = f"""示例:
  pide_recent scan --app all \\
    --map ~/PythonProjects=~/projects ~/GolangProjects/src=~/projects ~/WebProjects=~/projects ~/JavaProjects=~/projects
  pide_recent scan --app vscode cursor --map ~/PythonProjects=~/projects --save-plan /tmp/ide-plan.json
  pide_recent show
  pide_recent show --from-plan /tmp/ide-plan.json --json
  pide_recent run
  pide_recent run --from-plan /tmp/ide-plan.json --yes

规则:
  必须先运行 scan 扫描预览并保存计划文件（默认当前目录 {DEFAULT_PLAN_FILENAME}），再运行 run 执行。
  show 直接读取已有计划秒级预览；run 仅处理计划中已命中的目标，无需二次全盘扫描。
  --map 与 --app 均支持用空格一次传入多个值。
  --replace OLD=NEW 支持命令/任意文本的字面替换（以最后一个 = 分隔，OLD 可含 =，NEW 不可），
  作用于 atuin command 与 AI 工具的纯文本目标；scan 时 --map 与 --replace 至少提供一项。
  IDE（vscode / vscode-insiders / cursor / devin）：自动处理 sharedStorage、globalStorage（含信任列表）、
  storage.json 以及单文件夹工作区哈希目录（workspaceStorage/<hash>）迁移。
  AI 工具（claude / codex / antigravity / devin）：自动扫描非二进制 UTF-8 文本文件（自动避开 .pb、
  图片、压缩包、软链接与备份文件），按路径边界替换并校验 JSON/TOML 语法；同时支持 Codex SQLite
  文本列更新与 Claude Code ~/.claude/projects/<encoded-path> 目录重命名。
  Orca（orca）：自动处理 profiles/*/profile-state.db（含 documents/parts 路径重写、part_key 主键更新与
  content_hash 重算）、白名单会话 SQLite 与配置文件，自动跳过内置备份库与 FTS5 索引缓存。
  Shell 历史（atuin）：自动替换 ~/.local/share/atuin/history.db 中 history 表的 cwd 与 command
  路径；若存在 Sync v2 records.db，备份后调用 atuin history init-store 重建本地 store 并输出远端同步指引。
  run 执行前默认检测目标 IDE / Orca / Atuin daemon 是否仍在运行（可用 --force 覆盖），交互确认需输入 {CONFIRM_WORD}（或 --yes）。
  写入前默认生成一次性 {BACKUP_SUFFIX} 备份（可用 --no-backup 跳过）；全部完成后自动移除计划文件。
"""


def _add_scan_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--map",
        "-m",
        dest="mappings",
        nargs="+",
        metavar="OLD=NEW",
        help="一组或多组路径前缀映射（空格分隔），如 ~/PythonProjects=~/projects ~/WebProjects=~/projects",
    )
    parser.add_argument(
        "--replace",
        "-r",
        dest="replacements",
        nargs="+",
        metavar="OLD=NEW",
        help="一组或多组字面文本替换（空格分隔），如 'ansible-playbook ~/x/site.yml'=myansible-playbook",
    )
    parser.add_argument(
        "--app",
        "-a",
        dest="apps",
        nargs="+",
        choices=[str(item) for item in AppName],
        default=[str(AppName.VSCODE)],
        help="目标应用（空格分隔，默认 vscode；all 表示全部 IDE、AI 工具与 Atuin）",
    )
    parser.add_argument(
        "--skip-workspace-hash",
        action="store_true",
        help="跳过 workspaceStorage/<hash> 单项目状态目录迁移（仅替换最近列表与信任记录）",
    )
    parser.add_argument(
        "--save-plan",
        default=None,
        metavar="FILE",
        help=f"计划文件保存路径（默认当前目录 {DEFAULT_PLAN_FILENAME}；显式路径不覆盖已有文件）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出预览结果",
    )


def _add_show_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--from-plan",
        default=None,
        metavar="FILE",
        help=f"已有计划文件路径（默认当前目录 {DEFAULT_PLAN_FILENAME}）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出预览结果",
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
        "--force",
        action="store_true",
        help="跳过目标 IDE 仍在运行的进程检查（不建议在编辑器打开时写入）",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help=f"写入前不创建 {BACKUP_SUFFIX} 备份",
    )


def build_parser() -> argparse.ArgumentParser:
    """构建 pide_recent 参数解析器。"""
    parser = get_base_parser()
    parser.prog = "pide_recent"
    parser.description = (
        "批量替换 VS Code / Cursor / Devin / Claude / Codex / Antigravity / Orca / Atuin 历史与配置中的迁移路径，"
        "先 scan 保存计划再 show/run。"
    )
    parser.epilog = HELP_EPILOG

    subparsers = parser.add_subparsers(
        dest="command",
        title="子命令",
        metavar="{" + ",".join(Command) + "}",
        required=True,
    )
    scan_parser = subparsers.add_parser(Command.SCAN, help="扫描并预览待替换项，保存替换计划")
    show_parser = subparsers.add_parser(Command.SHOW, help="加载并预览已有替换计划（不重新扫描）")
    run_parser = subparsers.add_parser(Command.RUN, help="按已有替换计划直接执行写入（无需二次扫描）")

    _add_scan_arguments(scan_parser)
    _add_show_arguments(show_parser)
    _add_run_arguments(run_parser)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == Command.SCAN:
        args.app_names = [AppName(item) for item in args.apps]
        if not args.mappings and not args.replacements:
            parser.error("scan 需要 --map 或 --replace 至少提供一项")
    return args
