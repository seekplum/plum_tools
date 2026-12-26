"""定义客户端、记录类别及统一统计记录。"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from plum_tools.utils.compat import StrEnum
from plum_tools.utils.enums import DocStrEnum


class Client(DocStrEnum):
    """报告支持的客户端标识、全选参数及展示名称。"""

    ALL = "all", "全部"
    CLAUDE = "claude", "Claude"
    CODEX = "codex", "Codex"
    OPENCODE = "opencode", "OpenCode"
    ANTIGRAVITY = "antigravity", "Antigravity"
    DEVIN = "devin", "Devin"


class Kind(StrEnum):
    """报告支持的记录类别及全选参数。"""

    ALL = "all"
    SKILL = "skill"
    MCP = "mcp"
    RULE = "rule"
    COMMAND = "command"


class OutputFormat(StrEnum):
    """报告支持的终端表格与 JSON 输出格式。"""

    TABLE = "table"
    JSON = "json"


class ReportMode(StrEnum):
    """控制报告是否显示没有使用记录的条目。"""

    CONCISE = "concise"
    FULL = "full"  # noqa


class SkillStatus(DocStrEnum):
    """技能在磁盘入口与历史记录中的存在状态。"""

    ACTIVE = "active", "有效"
    BROKEN = "broken", "失效链接"
    ARCHIVED = "archived", "已归档"
    PROJECT = "project", "项目技能"
    HISTORY_ONLY = "history_only", "仅历史"


class EvidenceKind(DocStrEnum):
    """技能或工具访问证据的来源分类。"""

    EXPLICIT = "explicit", "显式调用"
    INFERRED = "inferred", "推断读取"
    INSPECTION = "inspection", "检查/盘点"


class CallOutcome(DocStrEnum):
    """工具或技能调用的可观察执行结果。"""

    SUCCEEDED = "succeeded", "成功"
    FAILED = "failed", "失败"
    UNKNOWN = "unknown", "未知"


# 支持的客户端及默认选择。
CLIENTS = tuple(client for client in Client if client != Client.ALL)
# 默认统计 Claude、Codex、Antigravity 和 Devin。
DEFAULT_CLIENTS = (Client.CLAUDE, Client.CODEX, Client.ANTIGRAVITY, Client.DEVIN)
# 共享技能与归档目录。
SHARED_SKILLS_DIR = ".agents/skills"
SKILLS_ARCHIVE_DIR = ".agents/skills-archive"
# 各客户端独有的技能目录。
SKILL_DIRS = {
    Client.CLAUDE: ".claude/skills",
    Client.CODEX: ".codex/skills",
    Client.OPENCODE: ".config/opencode/skills",
    Client.ANTIGRAVITY: ".gemini/config/skills",
    Client.DEVIN: ".config/devin/skills",
}
# 额外需要排查断链与入口状态的客户端技能目录（缺失时不计入 missing_sources）。
EXTRA_SKILL_DIRS: dict[Client, tuple[tuple[str, str], ...]] = {
    Client.ANTIGRAVITY: (
        (".gemini/antigravity-cli/skills", "antigravity_cli"),
        (".gemini/skills", "gemini"),
    ),
}
# 跨客户端辅助分发目录（缺失或无权限时忽略，仅在可读时纳入入口状态排查）。
AUXILIARY_SKILL_DIRS: tuple[tuple[str, str], ...] = ((".cc-switch/skills", "cc_switch"),)
# 各客户端的会话日志目录。
LOG_DIRS = {
    Client.CLAUDE: (".claude/projects",),
    Client.CODEX: (".codex/sessions", ".codex/archived_sessions"),
    Client.ANTIGRAVITY: (
        ".gemini/antigravity/brain",
        ".gemini/antigravity-cli/brain",
        ".gemini/antigravity-ide/brain",
    ),
}
# Hook 事件数据库保留在 chezmoi 忽略的本机状态目录。
HOOK_DB = ".local/state/agent-usage/usage.sqlite3"
# OpenCode 的工具调用保存在本机 SQLite 数据库中。
OPENCODE_DB = ".local/share/opencode/opencode.db"
# Devin CLI 的会话与工具调用保存在本机 SQLite 数据库中。
DEVIN_DB = ".local/share/devin/cli/sessions.db"
# 只把明确的技能文件路径当作技能读取的弱信号。
SKILL_READ = re.compile(r"(?:^|/)skills/([A-Za-z0-9._-]+)/SKILL\.md\b")
# 匹配独立参数位置的绝对或 ~ 路径下的技能文件（避免从相对路径中间截断出伪绝对路径）。
SKILL_FILE_PATH = re.compile(r"(?:^|[\s'\"`(=:])((?:~|/)[^\s'\"`<>|;()]*?/([A-Za-z0-9._-]+)/SKILL\.md)\b")
# 匹配 Antigravity 显式读取 SKILL.md 的完整路径。
ANTIGRAVITY_SKILL_PATH = re.compile(r"(?:^|/)skills/([A-Za-z0-9._-]+)/SKILL\.md$")
# 可明确归类的用户规则目录和文件。
RULE_ROOTS = {
    Client.CLAUDE: ".claude/rules",
    Client.CODEX: ".codex/rules",
    Client.ANTIGRAVITY: ".gemini/config/rules",
    Client.DEVIN: ".devin/rules",
}
RULE_FILES = {
    Client.CLAUDE: (".claude/CLAUDE.md",),
    Client.CODEX: (".codex/AGENTS.md",),
    Client.OPENCODE: (".config/opencode/AGENTS.md",),
    Client.ANTIGRAVITY: (".gemini/GEMINI.md", ".gemini/config/AGENTS.md", ".gemini/config/GEMINI.md"),
    Client.DEVIN: (".config/devin/AGENTS.md", ".config/devin/AGENTS.local.md", ".devin/global_rules.md"),
}
# 项目级规则仅在工具明确读取时纳入统计，不遍历整个用户目录。
RULE_BASENAMES = ("AGENTS.md", "AGENTS.local.md", "CLAUDE.md", "GEMINI.md")
# 报告统一使用北京时间，底层日志仍保留 UTC。
BEIJING_TIMEZONE = timezone(timedelta(hours=8))


def timestamp(value: object) -> str | None:
    """将日志时间转为 UTC ISO 格式，无效值返回 None。"""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_since_date(value: str) -> date:
    """按 YYYY-MM-DD 解析起始日期，非法格式抛出 ValueError。"""
    if len(value) != 10:
        raise ValueError(f"日期格式应为 YYYY-MM-DD: {value}")
    return date.fromisoformat(value)


def build_time_window(
    days: int | None = None,
    since: str | None = None,
    now: datetime | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """按北京时间零点计算时间筛选下界（UTC ISO）及展示元信息。"""
    if days is not None and since is not None:
        raise ValueError("--days 与 --since 互斥，不能同时指定")
    current_bj = (now or datetime.now(BEIJING_TIMEZONE)).astimezone(BEIJING_TIMEZONE)
    if days is None and since is None:
        return None, {"mode": "all", "days": None, "since": None, "timezone": "+08:00"}
    if days is not None:
        if days < 1:
            raise ValueError("--days 必须为正整数")
        start_date = current_bj.date() - timedelta(days=days - 1)
        mode = "days"
    elif since is not None:
        start_date = parse_since_date(since)
        mode = "since"
    else:
        return None, {"mode": "all", "days": None, "since": None, "timezone": "+08:00"}
    start_bj = datetime(start_date.year, start_date.month, start_date.day, tzinfo=BEIJING_TIMEZONE)
    since_utc = start_bj.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return since_utc, {
        "mode": mode,
        "days": days,
        "since": start_bj.isoformat(timespec="seconds"),
        "timezone": "+08:00",
    }


def later(first: str | None, second: str | None) -> str | None:
    """返回两个标准化时间中的较晚值。"""
    return max(value for value in (first, second) if value) if first or second else None


def earlier(first: str | None, second: str | None) -> str | None:
    """返回两个标准化时间中的较早值。"""
    return min(value for value in (first, second) if value) if first or second else None


def record(records: dict, kind: Kind | str, name: str) -> dict:
    """获取一项技能、MCP、规则或命令的统计记录。"""
    key = (kind, name)
    if key not in records:
        records[key] = {
            "kind": kind,
            "name": name,
            "calls": None if kind == Kind.RULE else 0,
            "calls_by_client": {},
            "tool_calls": {},
            "explicit_calls": 0,
            "inferred_calls": 0,
            "inspection_calls": 0,
            "failed_calls": 0,
            "hook_calls": 0,
            "sessions": 0,
            "sessions_by_client": {},
            "raw_sessions": 0,
            "status": SkillStatus.HISTORY_ONLY if kind == Kind.SKILL else None,
            "entries": [],
            "project_paths": [],
            "evidence_counts": {
                "explicit": 0,
                "inferred": 0,
                "inspection": 0,
                "failed": 0,
                "unknown_outcome": 0,
            },
            "last_used": None,
            "expansions": 0,
            "last_expanded": None,
            "attributed_sessions": 0,
            "last_attributed": None,
            "reads": 0,
            "last_read": None,
            "installed_paths": [],
            "configured_clients": [],
            "evidence": [],
        }
    return records[key]


def observed(row: dict) -> bool:
    """判断一项是否有可展示的有效调用、展开、归因或读取证据。"""
    return any(row.get(field) for field in ("calls", "expansions", "attributed_sessions", "reads"))


def beijing_time(value: str | None) -> str | None:
    """将 UTC 时间转成带 +08:00 偏移的北京时间。"""
    if value is None:
        return None
    return (
        datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(BEIJING_TIMEZONE).isoformat(timespec="seconds")
    )


def localize_report(report: dict) -> None:
    """转换报告的时间字段，供表格和 JSON 共用。"""
    for row in report["items"]:
        for field in ("last_used", "last_expanded", "last_attributed", "last_read"):
            row[field] = beijing_time(row[field])
    for stats in report["coverage"].values():
        for field in ("first", "last"):
            if field in stats:
                stats[field] = beijing_time(stats[field])


def display_time(value: str | None) -> str:
    """以紧凑的北京时间显示终端报告。"""
    return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S") if value else "-"
