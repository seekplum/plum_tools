"""统一时间展示，并渲染终端统计报告。"""

from __future__ import annotations

from datetime import datetime
from functools import partial

from rich import box
from rich.console import Console
from rich.table import Table

from plum_tools._agent_usage.models import (
    CLIENTS,
    Client,
    Kind,
    SkillStatus,
    display_time,
    later,
    observed,
)
from plum_tools.utils.sorting import SortField, sort_items

# count 与 time 使用各类别实际展示的次数和时间，其余字段保留原始统计口径。
SORT_FIELDS = {
    "name": "名称",
    "kind": "类别",
    "count": "使用次数",
    "time": "最近证据时间",
    "calls": "调用数",
    "sessions": "独立会话数",
    "status": "状态",
    "failed_calls": "失败数",
    "inspection_calls": "检查数",
    "expansions": "展开数",
    "reads": "读取数",
    "attributed_sessions": "归因会话数",
    "hook_calls": "钩子调用数",
    "last_used": "最后调用",
    "last_expanded": "最后展开",
    "last_attributed": "最后归因",
    "last_read": "最后读取",
}

_STATUS_SORT_ORDER = {
    SkillStatus.ACTIVE: 4,
    SkillStatus.BROKEN: 3,
    SkillStatus.PROJECT: 2,
    SkillStatus.ARCHIVED: 1,
    SkillStatus.HISTORY_ONLY: 0,
}


def usage_sort_value(row: dict, name: str) -> str | int | float | None:
    """返回排序指标，规则按读取数、命令按展开数、技能与 MCP 按调用数。"""
    if name == "count":
        name = {Kind.RULE: "reads", Kind.COMMAND: "expansions"}.get(row["kind"], "calls")
    if name == "status":
        raw_status = row.get("status")
        if raw_status is None:
            return None
        try:
            return _STATUS_SORT_ORDER.get(SkillStatus(raw_status), -1)
        except ValueError:
            return -1
    if name == "time":
        fields = {
            Kind.SKILL: ("last_used", "last_expanded", "last_attributed"),
            Kind.RULE: ("last_read",),
            Kind.COMMAND: ("last_expanded",),
        }.get(row["kind"], ("last_used",))
        return max(
            (
                datetime.fromisoformat(row[field].replace("Z", "+00:00")).timestamp()
                for field in fields
                if row.get(field)
            ),
            default=None,
        )
    value = row.get(name)
    if name.startswith("last_"):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None
    return value


def sort_usage_rows(rows: list[dict], sort: list[SortField] | None) -> list[dict]:
    """按统一指标排序统计记录，默认使用次数降序，同值保留原顺序。"""
    return sort_items(
        rows, sort or [SortField("count")], {name: partial(usage_sort_value, name=name) for name in SORT_FIELDS}
    )


def _skill_status_label(row: dict) -> str:
    """生成技能状态展示文案，同时提示有效技能下的局部断链。"""
    raw_status = row.get("status")
    if raw_status is None:
        return "-"
    try:
        status = SkillStatus(raw_status)
    except ValueError:
        return str(raw_status)
    has_broken = any(entry.get("state") == SkillStatus.BROKEN for entry in row.get("entries", ()))
    if status == SkillStatus.ACTIVE and has_broken:
        return f"{status.desc}(含断链)"
    return status.desc


def _evidence_summary(row: dict) -> str:
    """紧凑展示显式调用、推断读取、盘点检查与已知失败计数。"""
    counts = row.get("evidence_counts") or {}
    parts: list[str] = []
    explicit = counts.get("explicit", row.get("explicit_calls", 0))
    inferred = counts.get("inferred", row.get("inferred_calls", 0))
    inspection = counts.get("inspection", row.get("inspection_calls", 0))
    failed = counts.get("failed", row.get("failed_calls", 0))
    if explicit:
        parts.append(f"显{explicit}")
    if inferred:
        parts.append(f"推{inferred}")
    if inspection:
        parts.append(f"检{inspection}")
    if failed:
        parts.append(f"败{failed}")
    return "/".join(parts) if parts else "-"


def rich_cells(kind: Kind, row: dict, clients: tuple[Client, ...]) -> tuple:
    """按类别选择 Rich 表格的展示字段。"""
    calls_by_client = tuple(row["calls_by_client"].get(client, 0) for client in clients)
    if kind == Kind.SKILL:
        recent = later(later(row["last_used"], row["last_expanded"]), row["last_attributed"])
        return (
            row["name"],
            row["calls"],
            *calls_by_client,
            row["expansions"],
            row["attributed_sessions"],
            row.get("sessions", 0),
            _skill_status_label(row),
            _evidence_summary(row),
            display_time(recent),
        )
    if kind == Kind.MCP:
        return (
            row["name"],
            row["calls"],
            *calls_by_client,
            row["hook_calls"],
            display_time(row["last_used"]),
        )
    if kind == Kind.RULE:
        return (row["name"], row["reads"], display_time(row["last_read"]))
    return (row["name"], row["expansions"], display_time(row["last_expanded"]))


def _format_log_extras(stats: dict) -> str:
    """拼接压缩日志、共存去重、缺解压器、无时间与缺会话 ID 等补充提示。"""
    extras: list[str] = []
    if stats.get("compressed_files"):
        extras.append(f"含压缩 {stats['compressed_files']}")
    if stats.get("coexisting_pairs"):
        extras.append(f"共存去重 {stats['coexisting_pairs']}")
    if stats.get("unsupported_zst_files"):
        extras.append(f"缺少 zstd 解压跳过 {stats['unsupported_zst_files']}")
    if stats.get("untimed_events"):
        extras.append(f"无可靠时间 {stats['untimed_events']}")
    if stats.get("missing_session_id"):
        extras.append(f"缺会话ID {stats['missing_session_id']}")
    return f" · {' · '.join(extras)}" if extras else ""


def _print_broken_entries(console: Console, items: list[dict]) -> None:
    """汇总展示技能目录中的失效软链接，便于快速定位修复。"""
    broken_lines: list[str] = []
    for row in items:
        if row.get("kind") != Kind.SKILL:
            continue
        for entry in row.get("entries", ()):
            if entry.get("state") == SkillStatus.BROKEN:
                target = entry.get("target") or "?"
                broken_lines.append(f"  {row['name']}: {entry['path']} -> {target}")
    if broken_lines:
        console.print(f"失效技能入口 ({len(broken_lines)}):", style="yellow")
        for line in broken_lines:
            console.print(line, style="yellow")
        console.print()


def print_rich_coverage(console: Console, report: dict) -> None:
    """显示时间窗口、各日志来源的时间覆盖、异常入口与统计限制。"""
    window = report.get("time_window")
    if isinstance(window, dict) and window.get("mode") in ("days", "since") and window.get("since"):
        suffix = f"（最近 {window['days']} 天，含当天）" if window.get("mode") == "days" else ""
        console.print(f"时间窗口（北京）: {display_time(window['since'])} 起{suffix}")
        console.print()
    for client, stats in report["coverage"].items():
        if client == "hooks":
            if stats["exists"]:
                extra = _format_log_extras(stats)
                console.print(f"Hook: {stats['events']} 个事件{extra}")
                console.print(f"  时间（北京）: {display_time(stats['first'])} 至 {display_time(stats['last'])}")
            else:
                console.print("Hook: 尚无本地数据库")
        elif client in (Client.OPENCODE, Client.DEVIN):
            client_enum = client if isinstance(client, Client) else Client(client)
            if stats["exists"]:
                extra = _format_log_extras(stats)
                console.print(f"{client_enum.desc}: {stats['events']} 个工具事件 · 坏行 {stats['invalid_rows']}{extra}")
                console.print(f"  时间（北京）: {display_time(stats['first'])} 至 {display_time(stats['last'])}")
                if stats["error"]:
                    console.print(f"  读取失败: {stats['error']}", style="yellow")
            else:
                console.print(f"{client_enum.desc}: 尚无本地数据库")
        else:
            client_enum = client if isinstance(client, Client) else Client(client)
            extra = _format_log_extras(stats)
            console.print(
                f"{client_enum.desc}：{stats['files']} 个日志 · 无效行 {stats['invalid_lines']} · "
                f"不可读 {stats['unreadable_files']}{extra}"
            )
            console.print(f"  时间（北京）: {display_time(stats['first'])} 至 {display_time(stats['last'])}")
        console.print()
    _print_broken_entries(console, report.get("items", []))
    if report["missing_sources"]:
        console.print("缺失来源: " + ", ".join(report["missing_sources"]), style="yellow")
        console.print()
    for note in report["limitations"]:
        console.print("注意: " + note, style="yellow")


def print_mcp_tools(console: Console, rows: list[dict], sort: list[SortField] | None = None) -> None:
    """展示 MCP 服务下各工具的调用次数。"""
    tools = sorted(
        ((row["name"], tool, calls) for row in rows for tool, calls in row["tool_calls"].items()),
        key=lambda item: (-item[2], item[0], item[1]),
    )
    if sort:
        by_name = {row["name"]: row for row in rows}
        # fmt: off
        keys = {
            name: lambda item, name=name: (
                f"{item[0]}/{item[1]}"
                if name == "name"
                else (
                    item[2]
                    if name in {"count", "calls"}
                    else usage_sort_value(by_name[item[0]], name) if name in {"kind", "time", "last_used"} else None
                )
            )
            for name in SORT_FIELDS
        }
        # fmt: on
        tools = sort_items(tools, sort, keys)
    if not tools:
        return
    detail = Table(
        title="MCP 工具",
        box=box.SQUARE,
        title_style="bold black on cyan",
        header_style="bold cyan",
    )
    detail.add_column("服务")
    detail.add_column("工具")
    detail.add_column("调用", justify="right")
    for server, tool, calls in tools:
        detail.add_row(server, tool, str(calls))
    console.print(detail)
    console.print()


# pylint: disable=too-many-locals
def print_rich(report: dict, sort: list[SortField] | None = None) -> None:
    """按技能、MCP、规则和命令分组展示使用证据。"""
    console = Console()
    # report 可能来自 display_paths 之类的路径归一化，先把客户端字符串还原成枚举才能取展示名
    clients = tuple(Client(client) for client in report["clients"])
    client_columns = {
        Kind.SKILL: tuple("Codex 推断" if client == Client.CODEX else client.desc for client in clients),
        Kind.MCP: tuple(client.desc for client in clients),
    }
    groups = (
        (
            Kind.SKILL,
            "技能",
            (
                "名称",
                "调用",
                *client_columns[Kind.SKILL],
                "展开",
                "归因会话",
                "独立会话",
                "状态",
                "证据(显/推/检/败)",
                "最近证据",
            ),
        ),
        (
            Kind.MCP,
            "MCP",
            ("名称", "调用", *client_columns[Kind.MCP], "钩子调用", "最后调用"),
        ),
        (Kind.RULE, "规则文件", ("名称", "显式读取", "最后读取")),
        (Kind.COMMAND, "斜杠命令", ("名称", "展开", "最后展开")),
    )
    numeric_columns = {
        "调用",
        *(client.desc for client in CLIENTS),
        "Codex 推断",
        "展开",
        "归因会话",
        "独立会话",
        "钩子调用",
        "显式读取",
    }
    for kind, title, columns in groups:
        rows = sort_usage_rows([row for row in report["items"] if row["kind"] == kind], sort)
        if not rows:
            continue
        table = Table(
            title=f"{title} · {len(rows)}",
            box=box.SQUARE,
            title_style="bold black on cyan",
            header_style="bold cyan",
        )
        for column in columns:
            numeric = column in numeric_columns
            table.add_column(
                column,
                justify="right" if numeric else "left",
                overflow="fold" if not numeric else "ellipsis",
            )
        for index, row in enumerate(rows):
            next_row = rows[index + 1] if index + 1 < len(rows) else None
            table.add_row(
                *(str(cell) for cell in rich_cells(kind, row, clients)),
                end_section=not observed(row) and bool(next_row and observed(next_row)),
            )
        console.print(table)
        console.print()
        if kind == Kind.MCP:
            print_mcp_tools(console, rows, sort)
    if not report["items"]:
        console.print("当前筛选条件下没有可显示的使用记录。")
        console.print()
    print_rich_coverage(console, report)
