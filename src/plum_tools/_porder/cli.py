"""解析并校验 porder CLI 参数。"""

from __future__ import annotations

import argparse

from plum_tools._porder.constants import ConfigFormat
from plum_tools.utils.parser import get_base_parser

HELP_EPILOG = """示例:
  # 普通多文件模式：以第 1 个文件为基准，重排后续所有文件
  porder base.json target1.json target2.json
  porder old.toml new.toml
  porder template.yaml.tmpl current.yaml.tmpl

  # Git 模式：以 HEAD 为基准，自动重排当前仓库所有已变更的配置文件
  porder -g

  # Git 模式：以 HEAD 为基准，分别重排指定文件的工作区与暂存区（互不污染未暂存改动）
  porder -g -s .claude/settings.json

  # Git 模式：仅重排暂存区内容，不改动工作区
  porder -g --staged-only .claude/settings.json

  # Git 模式：指定自定义基准（如上一提交或暂存区）
  porder -g --ref HEAD~1 config.toml
  porder -g --ref : .claude/settings.json

  # 预览变更 / CI 检查模式（发现需要重排时退出码为 1）
  porder -g --dry-run
  porder -g --check

支持的配置格式（自动剥离 .tmpl / .bak / .example / .j2 等后缀）:
  json  (.json, .jsonc；含注释或尾随逗号的 JSONC 走无损重排，保留注释与原始缩进)
  jsonl (.jsonl，每行一个 JSON 值，按基准文件各行合并的键序重排对象)
  toml  (.toml，基于 tomlkit 无损保留注释与表结构)
  yaml  (.yaml, .yml)
  ini   (.ini, .cfg, .conf, .cnf, .gitconfig，行级无损保留注释)
  env   (.env, .env.*, .properties，行级无损保留注释)
"""


def build_parser() -> argparse.ArgumentParser:
    """构建 porder 参数解析器。"""
    parser = get_base_parser()
    parser.description = "按基准文件（或 Git 基准版本）的 key 顺序递归重排配置文件。"
    parser.epilog = HELP_EPILOG

    parser.add_argument(
        "files",
        nargs="*",
        metavar="文件",
        help="文件路径。普通模式下第 1 个为基准文件，其余为待重排文件；配合 -g/--git 时均作为待重排文件",
    )
    parser.add_argument(
        "-g",
        "--git",
        action="store_true",
        help="Git 模式：以 --ref（默认 HEAD）为基准重排文件；不传文件时自动扫描仓库中已变更的受支持配置文件",
    )
    parser.add_argument(
        "-s",
        "--staged",
        action="store_true",
        help="配合 -g 使用：除工作区外，同时按基准独立重排暂存区内容（通过 git update-index 更新，不误暂存未提交改动）",
    )
    parser.add_argument(
        "--staged-only",
        action="store_true",
        help="配合 -g 使用：仅按基准重排暂存区内容，不修改工作区文件",
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        metavar="REF",
        help="配合 -g 使用：指定 Git 基准版本（默认 HEAD；传入 ':' 表示以暂存区为基准）",
    )
    parser.add_argument(
        "-f",
        "--format",
        dest="config_format",
        choices=[str(fmt) for fmt in ConfigFormat],
        default=None,
        help="显式指定文件格式，覆盖按文件名自动识别的结果",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=None,
        metavar="空格数",
        help="指定 JSON 输出缩进空格数（默认自动检测原文件缩进，检测不到时为 2）",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="仅预览将要重排的文件，不写入磁盘或暂存区",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="检查模式（不写入）：若存在需要重排的文件，以退出码 1 退出",
    )
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析并校验命令行参数。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.indent is not None and args.indent < 0:
        parser.error("--indent 必须是大于等于 0 的整数")

    if not args.git and (args.staged or args.staged_only or args.ref != "HEAD"):
        parser.error("--staged、--staged-only 和 --ref 只能与 -g/--git 一起使用")

    if args.git and args.ref == ":" and (args.staged or args.staged_only):
        parser.error("当 --ref 为 ':'（以暂存区为基准）时，不能同时重排暂存区")

    return args
