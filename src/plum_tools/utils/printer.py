"""
#=============================================================================
#  ProjectName: plum-tools
#     FileName: printer
#         Desc: 按指定颜色打印信息
#       Author: seekplum
#        Email: 1131909224m@sina.cn
#     HomePage: seekplum.github.io
#       Create: 2019-04-03 22:50
#=============================================================================
"""

import json
import os
import re
import sys
from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, TextIO

from rich.columns import Columns
from rich.console import Console
from rich.table import Table
from rich.text import Text


class ReportStyle(StrEnum):
    """统一仓库扫描与文件比较报告的终端配色。"""

    TITLE = "bold cyan"
    PATH = "bold"
    COMMIT = "cyan"
    CLEAN = "green"
    ISSUE = "yellow"
    ERROR = "red"


class AnsiStyle(StrEnum):
    """基础终端文本配色，值为 ANSI SGR 样式码。"""

    TITLE = "36"
    PATH = "1"
    OK = "32"
    WARN = "33"
    ERROR = "31"
    DIM = "2"


def _supports_color(stream: TextIO) -> bool:
    """判断输出流是否支持 ANSI 颜色输出。"""
    if os.environ.get("NO_COLOR") is not None or os.environ.get("TERM") == "dumb":
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty is not None and isatty())


def paint(value: Any, style: AnsiStyle, *, stream: TextIO | None = None) -> str:
    """按语义风格为文本着色，输出流不支持颜色时返回原文本。

    :param value 需要着色的内容
    :param style 语义风格，决定颜色
    :param stream 目标输出流，默认标准输出
    """
    text = str(value)
    target = sys.stdout if stream is None else stream
    if not _supports_color(target):
        return text
    return f"\033[{style}m{text}\033[0m"


def emit(text: Any, *, file: TextIO | None = None, newline: bool = True) -> None:
    """统一输出纯文本到指定流，默认标准输出。

    :param text 要输出的内容
    :param file 目标输出流，默认标准输出
    :param newline 是否在末尾追加换行
    """
    stream = sys.stdout if file is None else file
    end = "\n" if newline else ""
    print(text, end=end, file=stream)


def emit_json(payload: Any, *, file: TextIO | None = None, indent: int = 2) -> None:
    """以 UTF-8 中文不转义的 JSON 形式输出数据，末尾追加换行。

    :param payload 可 JSON 序列化的数据
    :param file 目标输出流，默认标准输出
    :param indent 缩进空格数
    """
    emit(json.dumps(payload, ensure_ascii=False, indent=indent), file=file)


def print_styled(text: Any, style: AnsiStyle, *, file: TextIO | None = None) -> None:
    """按语义风格着色后输出一行，输出流不支持颜色时输出原文本。

    :param text 要输出的内容
    :param style 语义风格，决定颜色
    :param file 目标输出流，默认标准输出
    """
    stream = sys.stdout if file is None else file
    emit(paint(text, style, stream=stream), file=stream)


def display_path(path: str | Path) -> str:
    """返回展示用路径，将当前用户主目录及其子路径的前缀缩写为 ~。"""
    value = str(path)
    home = str(Path.home())
    if value == home or value.startswith(f"{home}/"):
        return f"~{value[len(home) :]}"
    return value


def display_path_text(text: str) -> str:
    """缩短说明或错误消息中的 Home 路径，按路径边界匹配并保留远程地址。"""
    home = re.escape(str(Path.home()))
    return re.sub(rf"(?<![\w/.:@-]){home}(?=/|$|[\s\"'，。：；、）)\]}}])", "~", text)


def display_paths(value: Any) -> Any:
    """复制报告容器，缩短路径及消息中的 Home 前缀，供输出使用。"""
    if isinstance(value, str):
        return display_path_text(value)
    if isinstance(value, dict):
        return {key: display_paths(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [display_paths(item) for item in value]
    return value


def compact_table(table: Table) -> None:
    """将 table 调整为无边框的全宽紧凑表格，保留全部单元格内容。"""
    table.box = None
    table.pad_edge = False
    table.collapse_padding = True
    table.padding = (0, 1)
    table.expand = True


def print_columns(console: Console, items: Sequence[Text]) -> None:
    """将 items 按 console 宽度分栏，从左到右排列，过长内容自动换行。"""
    console.print(Columns(items, padding=(0, 2), equal=True, expand=True))


def get_color(c: int, s: Any) -> str:
    """获取带背景色的字符串

    :param c 前背景色
    :example c 1

    :param s 需要获取背景色的字符串
    :example s ok

    :return: 带颜色的字符串
    """
    return f"\033[3{c}m{s}\033[0m"


def get_red(s: Any) -> str:
    """获取红颜色字符串

    :param s 需要获取背景色的字符串
    :example s ok

    :return: 红色的字符串
    """
    return get_color(1, s)


def get_green(s: Any) -> str:
    """获取绿颜色字符串

    :param s 需要获取背景色的字符串
    :example s ok

    :return: 绿色的字符串
    """
    return get_color(2, s)


def get_yellow(s: Any) -> str:
    """获取黄颜色字符串

    :param s 需要获取背景色的字符串
    :example s ok

    :return: 黄色的字符串
    """
    return get_color(3, s)


def print_text(text: Any) -> None:
    """打印普通信息

    :param text 要打印的信息
    :example text "ok"
    """
    emit(text)


def print_ok(text: Any) -> None:
    """打印正确信息,绿色

    :param text 要打印的信息
    :example text "ok"
    """
    fmt = get_green(display_path_text(str(text)))
    print_text(fmt)


def print_warn(text: Any) -> None:
    """打印警告信息,黄色

    :param text 要打印的信息
    :example text "warn"
    """
    fmt = get_yellow(display_path_text(str(text)))
    print_text(fmt)


def print_error(text: Any) -> None:
    """打印错误信息,红色

    :param text 要打印的信息
    :example text "error"
    """
    fmt = get_red(display_path_text(str(text)))
    print_text(fmt)
