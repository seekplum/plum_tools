"""只读采集本机日志和数据库，合并去重后的使用记录。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from plum_tools._agent_usage.events import (
    antigravity_generic_info,
    antigravity_step_details,
    claude_event,
    claude_extra_skill_calls,
    claude_tool_outcomes,
    codex_call_outcome,
    codex_event,
    codex_session_parent,
    codex_skill_calls_detailed,
    devin_calls,
    iter_events,
    normalize_call,
    opencode_call,
)
from plum_tools._agent_usage.inventory import (
    finalize_skill_statuses,
    inventory,
    opencode_mcp_names,
    register_project_skill_path,
    rule_name,
)
from plum_tools._agent_usage.models import (
    DEFAULT_CLIENTS,
    DEVIN_DB,
    HOOK_DB,
    LOG_DIRS,
    OPENCODE_DB,
    CallOutcome,
    Client,
    EvidenceKind,
    Kind,
    build_time_window,
    earlier,
    later,
    observed,
    record,
    timestamp,
)


@dataclass
class SessionTracker:
    """汇总父子会话关系与每项技能/MCP 对应的独立会话集合。"""

    parent_map: dict[tuple[Client, str], str] = field(default_factory=dict)
    item_sessions: dict[tuple[Kind | str, str], set[tuple[Client, str]]] = field(default_factory=dict)
    missing_session_events: dict[str, int] = field(default_factory=dict)

    def link_parent(self, client: Client, child_id: str | None, parent_id: str | None) -> None:
        """记录一条可靠的父子会话关系。"""
        if child_id and parent_id and child_id != parent_id:
            self.parent_map[(client, child_id)] = parent_id

    def add_session(self, kind: Kind | str, name: str, client: Client | str, session_id: str | None) -> None:
        """登记一次有效访问对应的会话标识，缺失时记入覆盖缺口。"""
        if not isinstance(client, Client):
            try:
                client = Client(client)
            except ValueError:
                return
        if session_id:
            self.item_sessions.setdefault((kind, name), set()).add((client, session_id))
        else:
            self.missing_session_events[str(client)] = self.missing_session_events.get(str(client), 0) + 1

    def resolve_root(self, client: Client, session_id: str) -> str:
        """沿父子映射追溯根会话 ID，带环路保护。"""
        current = session_id
        visited = {current}
        while (client, current) in self.parent_map:
            parent = self.parent_map[(client, current)]
            if parent in visited:
                break
            visited.add(parent)
            current = parent
        return current

    def apply_to_records(self, records: dict) -> None:
        """按根会话合并并回填每条记录的独立会话统计。"""
        for key, raw_sessions in self.item_sessions.items():
            row = records.get(key)
            if row is None:
                continue
            row["raw_sessions"] = len(raw_sessions)
            root_by_client: dict[Client, set[str]] = {}
            for client, sid in raw_sessions:
                root_id = self.resolve_root(client, sid)
                root_by_client.setdefault(client, set()).add(root_id)
            row["sessions_by_client"] = {client: len(sids) for client, sids in root_by_client.items()}
            row["sessions"] = sum(row["sessions_by_client"].values())


def _infer_evidence_kind(evidence: str) -> EvidenceKind:
    """兼容旧调用方未显式传入 EvidenceKind 时的证据分类推断。"""
    if evidence.endswith("_inspection") or evidence == "inspection":
        return EvidenceKind.INSPECTION
    if evidence in (
        "codex_skill_file_reference",
        "devin_skill_file_reference",
        "claude_bash_skill_read",
        "antigravity_command_skill_read",
    ):
        return EvidenceKind.INFERRED
    return EvidenceKind.EXPLICIT


def _hook_outcome(outcome: object) -> CallOutcome:
    """将 Hook 数据库 outcome 字段归一化为 CallOutcome。"""
    if outcome == "failed":
        return CallOutcome.FAILED
    if outcome in ("completed", "ok", "succeeded"):
        return CallOutcome.SUCCEEDED
    return CallOutcome.UNKNOWN


def _passes_time_window(when: str | None, since_utc: str | None, stats: dict) -> bool:
    """按时间下界判断事件是否应纳入统计，并记录无可靠时间事件数。"""
    if when is None:
        stats["untimed_events"] = stats.get("untimed_events", 0) + 1
        return since_utc is None
    if since_utc is not None and when < since_utc:
        return False
    return True


def _record_window_bounds(stats: dict, when: str | None) -> None:
    """更新覆盖区间起止时间。"""
    if when is None:
        return
    stats["first"] = earlier(stats.get("first"), when)
    stats["last"] = later(stats.get("last"), when)


def count_call(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    records: dict,
    seen_calls: set,
    key: tuple,
    kind: Kind | str,
    name: str,
    client: Client | str,
    when: str | None,
    evidence: str,
    tool: str | None = None,
    *,
    evidence_kind: EvidenceKind | None = None,
    outcome: CallOutcome = CallOutcome.UNKNOWN,
    session_id: str | None = None,
    tracker: SessionTracker | None = None,
    raw_path: str | None = None,
    home: Path | None = None,
) -> bool:
    """按事件键去重计数，并区分显式/推断/检查/失败证据与独立会话。"""
    if key in seen_calls:
        # 即使调用已由 Hook 去重，也补充日志中的项目路径，避免误判项目技能为仅历史。
        if kind == Kind.SKILL and raw_path and home is not None and (kind, name) in records:
            register_project_skill_path(home, records[(kind, name)], raw_path)
        return False
    seen_calls.add(key)
    row = record(records, kind, name)
    if kind == Kind.SKILL and raw_path and home is not None:
        register_project_skill_path(home, row, raw_path)
    if evidence not in row["evidence"]:
        row["evidence"].append(evidence)
    if kind == Kind.RULE:
        row["reads"] += 1
        row["last_read"] = later(row["last_read"], when)
        return True

    resolved_kind = evidence_kind or _infer_evidence_kind(evidence)
    if resolved_kind == EvidenceKind.INSPECTION:
        row["inspection_calls"] += 1
        row["evidence_counts"]["inspection"] += 1
        return True
    if outcome == CallOutcome.FAILED:
        row["failed_calls"] += 1
        row["evidence_counts"]["failed"] += 1
        return True

    row["calls"] += 1
    row["calls_by_client"][client] = row["calls_by_client"].get(client, 0) + 1
    if resolved_kind == EvidenceKind.INFERRED:
        row["inferred_calls"] += 1
        row["evidence_counts"]["inferred"] += 1
    else:
        row["explicit_calls"] += 1
        row["evidence_counts"]["explicit"] += 1
    if outcome == CallOutcome.UNKNOWN:
        row["evidence_counts"]["unknown_outcome"] += 1
    if kind == Kind.MCP and tool:
        row["tool_calls"][tool] = row["tool_calls"].get(tool, 0) + 1
    row["last_used"] = later(row["last_used"], when)
    if tracker is not None:
        tracker.add_session(kind, name, client, session_id)
    return True


@dataclass
class _ScanContext:
    """封装单次日志扫描共享的只读配置与状态容器。"""

    home: Path
    records: dict
    seen_calls: set
    stats: dict
    since_utc: str | None
    tracker: SessionTracker | None


# pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
def record_call(
    records: dict,
    seen_calls: set,
    client: Client | str,
    call: tuple,
    path: Path,
    line_number: int,
    when: str | None,
    home: Path,
    *,
    evidence: str | None = None,
    evidence_kind: EvidenceKind | None = None,
    outcome: CallOutcome = CallOutcome.UNKNOWN,
    session_id: str | None = None,
    tracker: SessionTracker | None = None,
    raw_path: str | None = None,
) -> None:
    """将历史日志调用映射为统一事件键并入账。"""
    kind, name, call_id, tool = call
    if kind == Kind.RULE:
        name = rule_name(home, name)
        if name is None:
            return
    key = (client, call_id) if isinstance(call_id, str) and call_id else (client, str(path), line_number, kind, name)
    resolved_evidence = evidence or (
        "codex_skill_file_reference" if client == Client.CODEX and kind == Kind.SKILL else str(client) + "_tool_call"
    )
    count_call(
        records,
        seen_calls,
        key,
        kind,
        name,
        client,
        when,
        resolved_evidence,
        tool,
        evidence_kind=evidence_kind,
        outcome=outcome,
        session_id=session_id,
        tracker=tracker,
        raw_path=raw_path,
        home=home,
    )


def _hook_mcp_tool(client: Client | str, tool_name: object, call_id: object) -> str | None:
    """从 Hook 的 tool_name 中提取 MCP 工具名。"""
    parsed = normalize_call(client, tool_name, call_id, None)
    if parsed and parsed[0] == Kind.MCP:
        return parsed[3]
    if client == Client.ANTIGRAVITY and isinstance(tool_name, str) and tool_name and tool_name != "call_mcp_tool":
        return tool_name
    return None


def _is_migration_backup(path: Path) -> bool:
    """排除 .migrate.bak / .bak 等迁移备份文件。"""
    name = path.name
    return name.endswith(".bak") or ".migrate.bak" in name


def _iter_log_sources(root: Path, client: Client) -> Iterator[tuple[Path, list[Path]]]:
    """按客户端布局枚举逻辑会话日志文件，配对共存的 .jsonl.zst 与 .jsonl。"""
    if client == Client.ANTIGRAVITY:
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            logs_dir = entry / ".system_generated" / "logs"
            for stem in ("transcript_full.jsonl", "transcript.jsonl"):
                plain = logs_dir / stem
                zst = logs_dir / f"{stem}.zst"
                files = [p for p in (zst, plain) if p.is_file()]
                if files:
                    yield plain, files
                    break
        return

    grouped: dict[Path, dict[str, Path]] = {}
    for pattern, slot in (("*.jsonl.zst", "zst"), ("*.jsonl", "plain")):
        for path in root.rglob(pattern):
            if not path.is_file() or _is_migration_backup(path):
                continue
            logical = path.with_suffix("") if slot == "zst" else path
            grouped.setdefault(logical, {})[slot] = path
    for logical in sorted(grouped):
        pair = grouped[logical]
        # 压缩快照与活跃原文件共存时先读 .zst 再读 .jsonl，保留尾部新增事件并去重。
        ordered = [pair[slot] for slot in ("zst", "plain") if slot in pair]
        yield logical, ordered


def _log_session_id(path: Path, client: Client) -> tuple[str, bool]:
    """提取默认会话标识，同时返回该标识是否为可靠会话 ID。"""
    if (
        client == Client.ANTIGRAVITY
        and len(path.parents) >= 3
        and path.parent.name == "logs"
        and path.parent.parent.name == ".system_generated"
    ):
        return path.parents[2].name, True
    return str(path), False


# pylint: disable=too-many-locals
def scan_hooks(
    home: Path,
    records: dict,
    clients: tuple[Client, ...],
    *,
    since_utc: str | None = None,
    tracker: SessionTracker | None = None,
) -> tuple[dict, set]:
    """读取 Hook 事件，返回覆盖信息和用于历史日志去重的事件键。"""
    database = home / HOOK_DB
    stats: dict[str, Any] = {
        "exists": database.is_file(),
        "events": 0,
        "untimed_events": 0,
        "missing_session_id": 0,
        "first": None,
        "last": None,
    }
    seen_calls: set[tuple] = set()
    if not stats["exists"]:
        return stats, seen_calls
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        events = connection.execute("""SELECT event_id, observed_at, client, kind, name, outcome,
               tool_use_id, tool_name, session_id, turn_id
               FROM usage_events ORDER BY observed_at""")
        for raw_row in events:
            event_id, raw_when, client, kind, name, outcome, call_id, tool_name = raw_row[:8]
            session_id = raw_row[8] if len(raw_row) > 8 and isinstance(raw_row[8], str) and raw_row[8] else None
            turn_id = raw_row[9] if len(raw_row) > 9 and isinstance(raw_row[9], str) and raw_row[9] else None
            if client not in clients:
                continue
            when = timestamp(raw_when)
            if not _passes_time_window(when, since_utc, stats):
                continue
            stats["events"] += 1
            _record_window_bounds(stats, when)
            if not session_id:
                stats["missing_session_id"] += 1
            if kind == Kind.COMMAND:
                target = Kind.SKILL if (Kind.SKILL, name) in records else Kind.COMMAND
                row = record(records, target, name)
                row["expansions"] += 1
                row["last_expanded"] = later(row["last_expanded"], when)
                if "claude_command_expansion" not in row["evidence"]:
                    row["evidence"].append("claude_command_expansion")
            elif kind in (Kind.SKILL, Kind.MCP):
                key = (client, call_id) if call_id else ("hook", event_id)
                tool = _hook_mcp_tool(client, tool_name, call_id) if kind == Kind.MCP else None
                call_outcome = _hook_outcome(outcome)
                counted = count_call(
                    records,
                    seen_calls,
                    key,
                    kind,
                    name,
                    client,
                    when,
                    "hook_" + str(outcome),
                    tool,
                    evidence_kind=EvidenceKind.EXPLICIT,
                    outcome=call_outcome,
                    session_id=session_id,
                    tracker=tracker,
                )
                if client == Client.ANTIGRAVITY and session_id and turn_id:
                    seen_calls.add((Client.ANTIGRAVITY, f"{session_id}:{turn_id}:{kind}:{name}"))
                if counted and call_outcome != CallOutcome.FAILED:
                    record(records, kind, name)["hook_calls"] += 1
    return stats, seen_calls


def _new_log_stats() -> dict[str, Any]:
    """初始化单个日志客户端的覆盖统计字典。"""
    return {
        "files": 0,
        "compressed_files": 0,
        "coexisting_pairs": 0,
        "invalid_lines": 0,
        "unreadable_files": 0,
        "unsupported_zst_files": 0,
        "untimed_events": 0,
        "missing_session_id": 0,
        "first": None,
        "last": None,
    }


def _iter_session_events(
    files: list[Path],
    stats: dict,
    since_utc: str | None,
) -> Iterator[tuple[Path, int, dict, str | None]]:
    """流式遍历单个逻辑会话关联的 1 或 2 个日志文件，并处理共存行去重。"""
    seen_digests: set[bytes] | None = set() if len(files) > 1 else None
    if len(files) > 1:
        stats["coexisting_pairs"] = stats.get("coexisting_pairs", 0) + 1
    file_bounds: dict[str, str | None] = {"first": None, "last": None}
    for path in files:
        if path.suffix == ".zst":
            stats["compressed_files"] = stats.get("compressed_files", 0) + 1
        file_stats: dict[str, Any] = {
            "first": None,
            "last": None,
            "invalid_lines": 0,
            "unreadable_files": 0,
            "unsupported_zst_files": 0,
        }
        for line_number, event, when in iter_events(path, file_stats, seen_digests):
            if since_utc is None:
                file_bounds["first"] = earlier(file_bounds["first"], when)
                file_bounds["last"] = later(file_bounds["last"], when)
            yield path, line_number, event, when
        stats["invalid_lines"] += file_stats["invalid_lines"]
        stats["unreadable_files"] += file_stats["unreadable_files"]
        stats["unsupported_zst_files"] += file_stats["unsupported_zst_files"]
    if since_utc is None:
        stats["first"] = earlier(stats["first"], file_bounds["first"])
        stats["last"] = later(stats["last"], file_bounds["last"])


# pylint: disable=too-many-locals
def _scan_claude_session(
    ctx: _ScanContext,
    logical_path: Path,
    files: list[Path],
    attributed: dict[str, set[str]],
) -> None:
    """扫描单个 Claude 会话，支持 Skill、Read、Bash 技能读取、归因与结果关联。"""
    session, reliable_session = _log_session_id(logical_path, Client.CLAUDE)
    outcomes: dict[str, CallOutcome] = {}
    pending_calls: list[tuple] = []
    for path, line_number, event, when in _iter_session_events(files, ctx.stats, ctx.since_utc):
        outcomes.update(claude_tool_outcomes(event))
        if isinstance(event.get("sessionId"), str) and event["sessionId"]:
            session = event["sessionId"]
            reliable_session = True
        session, skill, calls = claude_event(event, session)
        extra_skills = claude_extra_skill_calls(event)
        if not calls and not extra_skills and not (isinstance(skill, str) and skill):
            continue
        if not _passes_time_window(when, ctx.since_utc, ctx.stats):
            continue
        _record_window_bounds(ctx.stats, when)
        sid = session if reliable_session else None
        if isinstance(skill, str) and skill:
            row = record(ctx.records, Kind.SKILL, skill)
            attributed.setdefault(skill, set()).add(session)
            row["last_attributed"] = later(row["last_attributed"], when)
            if "claude_attribution" not in row["evidence"]:
                row["evidence"].append("claude_attribution")
        extra_read_ids = {base_id for _, _, _, ev_kind, base_id in extra_skills if ev_kind == EvidenceKind.EXPLICIT}
        for call in calls:
            if call[0] == Kind.SKILL and call[2] in extra_read_ids:
                continue
            pending_calls.append(
                (call, path, line_number, when, "claude_tool_call", EvidenceKind.EXPLICIT, None, call[2], sid)
            )
        for skill_name, call_key, raw_path, ev_kind, base_id in extra_skills:
            ev_name = (
                "claude_bash_skill_inspection"
                if ev_kind == EvidenceKind.INSPECTION
                else ("claude_bash_skill_read" if ev_kind == EvidenceKind.INFERRED else "claude_tool_call")
            )
            call_tuple = (Kind.SKILL, skill_name, call_key, None)
            pending_calls.append((call_tuple, path, line_number, when, ev_name, ev_kind, raw_path, base_id, sid))

    for call, path, line_number, when, ev_name, ev_kind, raw_path, base_id, sid in pending_calls:
        outcome = outcomes.get(base_id, CallOutcome.UNKNOWN) if isinstance(base_id, str) else CallOutcome.UNKNOWN
        record_call(
            ctx.records,
            ctx.seen_calls,
            Client.CLAUDE,
            call,
            path,
            line_number,
            when,
            ctx.home,
            evidence=ev_name,
            evidence_kind=ev_kind,
            outcome=outcome,
            session_id=sid,
            tracker=ctx.tracker,
            raw_path=raw_path,
        )


# pylint: disable=too-many-locals
def _scan_codex_session(ctx: _ScanContext, logical_path: Path, files: list[Path]) -> None:
    """扫描单个 Codex 会话，支持 .jsonl.zst、父子会话、MCP 优先级与命令结果分类。"""
    session, reliable_session = _log_session_id(logical_path, Client.CODEX)
    outcomes: dict[str, CallOutcome] = {}
    codex_functions: list[tuple] = []
    codex_ends: list[tuple] = []
    skill_calls: list[tuple] = []
    for path, line_number, event, when in _iter_session_events(files, ctx.stats, ctx.since_utc):
        meta_sid, parent_sid = codex_session_parent(event)
        if meta_sid:
            session = meta_sid
            reliable_session = True
            if ctx.tracker is not None:
                ctx.tracker.link_parent(Client.CODEX, meta_sid, parent_sid)
        outcome_pair = codex_call_outcome(event)
        if outcome_pair:
            outcomes[outcome_pair[0]] = outcome_pair[1]
            continue
        session, _, calls = codex_event(event, session)
        detailed_skills = codex_skill_calls_detailed(event)
        mcp_calls = [call for call in calls if call[0] == Kind.MCP]
        if not mcp_calls and not detailed_skills:
            continue
        if not _passes_time_window(when, ctx.since_utc, ctx.stats):
            continue
        _record_window_bounds(ctx.stats, when)
        sid = session if reliable_session else None
        for call in mcp_calls:
            target = codex_ends if event.get("type") == "event_msg" else codex_functions
            target.append((call, path, line_number, when, sid))
        for skill_name, call_key, raw_path, ev_kind, base_id in detailed_skills:
            ev_name = "codex_skill_inspection" if ev_kind == EvidenceKind.INSPECTION else "codex_skill_file_reference"
            item_tuple = (
                (Kind.SKILL, skill_name, call_key, None),
                path,
                line_number,
                when,
                ev_name,
                ev_kind,
                raw_path,
                base_id,
                sid,
            )
            skill_calls.append(item_tuple)

    for call, path, line_number, when, sid in codex_functions or codex_ends:
        base_id = call[2]
        outcome = outcomes.get(base_id, CallOutcome.UNKNOWN) if isinstance(base_id, str) else CallOutcome.UNKNOWN
        record_call(
            ctx.records,
            ctx.seen_calls,
            Client.CODEX,
            call,
            path,
            line_number,
            when,
            ctx.home,
            evidence="codex_tool_call",
            evidence_kind=EvidenceKind.EXPLICIT,
            outcome=outcome,
            session_id=sid,
            tracker=ctx.tracker,
        )
    for call, path, line_number, when, ev_name, ev_kind, raw_path, base_id, sid in skill_calls:
        outcome = outcomes.get(base_id, CallOutcome.UNKNOWN) if isinstance(base_id, str) else CallOutcome.UNKNOWN
        record_call(
            ctx.records,
            ctx.seen_calls,
            Client.CODEX,
            call,
            path,
            line_number,
            when,
            ctx.home,
            evidence=ev_name,
            evidence_kind=ev_kind,
            outcome=outcome,
            session_id=sid,
            tracker=ctx.tracker,
            raw_path=raw_path,
        )


# pylint: disable=too-many-locals
def _scan_antigravity_session(ctx: _ScanContext, logical_path: Path, files: list[Path]) -> None:
    """扫描单个 Antigravity 会话，关联步骤结果与 invoke_subagent 父子关系。"""
    session, reliable_session = _log_session_id(logical_path, Client.ANTIGRAVITY)
    step_outcomes: dict[int, CallOutcome] = {}
    pending: list[tuple] = []
    for path, line_number, event, when in _iter_session_events(files, ctx.stats, ctx.since_utc):
        step_idx, outcome, child_id = antigravity_generic_info(event)
        if step_idx is not None:
            step_outcomes[step_idx] = outcome
        if child_id and reliable_session and ctx.tracker is not None:
            ctx.tracker.link_parent(Client.ANTIGRAVITY, child_id, session)
        details = antigravity_step_details(event, session)
        if not details:
            continue
        if not _passes_time_window(when, ctx.since_utc, ctx.stats):
            continue
        _record_window_bounds(ctx.stats, when)
        sid = session if reliable_session else None
        for call, call_step, raw_path, ev_kind in details:
            pending.append((call, path, line_number, when, call_step, raw_path, ev_kind, sid))

    for call, path, line_number, when, call_step, raw_path, ev_kind, sid in pending:
        outcome = step_outcomes.get(call_step, CallOutcome.UNKNOWN) if call_step is not None else CallOutcome.UNKNOWN
        ev_name = (
            "antigravity_skill_inspection"
            if ev_kind == EvidenceKind.INSPECTION
            else ("antigravity_command_skill_read" if ev_kind == EvidenceKind.INFERRED else "antigravity_tool_call")
        )
        record_call(
            ctx.records,
            ctx.seen_calls,
            Client.ANTIGRAVITY,
            call,
            path,
            line_number,
            when,
            ctx.home,
            evidence=ev_name,
            evidence_kind=ev_kind,
            outcome=outcome,
            session_id=sid,
            tracker=ctx.tracker,
            raw_path=raw_path,
        )


def scan_logs(
    home: Path,
    records: dict,
    seen_calls: set,
    clients: tuple[Client, ...],
    *,
    since_utc: str | None = None,
    tracker: SessionTracker | None = None,
) -> dict:
    """逐行扫描会话日志，支持压缩日志、共存去重、时间窗口与证据分类。"""
    coverage = {}
    attributed: dict[str, set[str]] = {}
    for client in clients:
        if client not in LOG_DIRS:
            continue
        stats = _new_log_stats()
        coverage[client] = stats
        ctx = _ScanContext(home, records, seen_calls, stats, since_utc, tracker)
        for relative in LOG_DIRS[client]:
            root = home / relative
            if not root.is_dir():
                continue
            for logical_path, files in _iter_log_sources(root, client):
                stats["files"] += 1
                if client == Client.CLAUDE:
                    _scan_claude_session(ctx, logical_path, files, attributed)
                elif client == Client.CODEX:
                    _scan_codex_session(ctx, logical_path, files)
                elif client == Client.ANTIGRAVITY:
                    _scan_antigravity_session(ctx, logical_path, files)
    for name, sessions in attributed.items():
        record(records, Kind.SKILL, name)["attributed_sessions"] = len(sessions)
    return coverage


# pylint: disable=too-many-locals
def scan_opencode(
    home: Path,
    records: dict,
    seen_calls: set,
    *,
    since_utc: str | None = None,
    tracker: SessionTracker | None = None,
) -> dict:
    """只读扫描 OpenCode 工具记录，按 part ID 统计一次调用。"""
    database = home / OPENCODE_DB
    stats: dict[str, Any] = {
        "exists": database.is_file(),
        "events": 0,
        "invalid_rows": 0,
        "untimed_events": 0,
        "missing_session_id": 0,
        "error": None,
        "first": None,
        "last": None,
    }
    if not stats["exists"]:
        return stats
    servers, configured = opencode_mcp_names(home)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                "SELECT id, time_created, data FROM part WHERE json_extract(data, '$.type') = 'tool'"
            )
            for part_id, created, raw in rows:
                try:
                    item = json.loads(raw)
                    name = item.get("tool")
                    when = (
                        datetime.fromtimestamp(created / 1000, timezone.utc)
                        .isoformat(timespec="seconds")
                        .replace("+00:00", "Z")
                    )
                except (ValueError, TypeError, OverflowError, AttributeError):
                    stats["invalid_rows"] += 1
                    continue
                if not isinstance(name, str) or not name:
                    continue
                if not _passes_time_window(when, since_utc, stats):
                    continue
                stats["events"] += 1
                _record_window_bounds(stats, when)
                state = item.get("state") or {}
                tool_input = state.get("input") if isinstance(state, dict) else None
                tool_input = tool_input if isinstance(tool_input, dict) else {}
                status_text = state.get("status") if isinstance(state, dict) else None
                outcome = (
                    CallOutcome.FAILED
                    if status_text == "error"
                    else (CallOutcome.SUCCEEDED if status_text == "completed" else CallOutcome.UNKNOWN)
                )
                session_id = item.get("sessionID") or item.get("session_id")
                session_id = session_id if isinstance(session_id, str) and session_id else None
                if not session_id:
                    stats["missing_session_id"] += 1
                call = opencode_call(home, name, tool_input, servers, configured)
                if call and isinstance(call[1], str) and call[1]:
                    kind, target, tool = call
                    if target is None:
                        continue
                    evidence = "opencode_read" if kind == Kind.RULE else "opencode_part"
                    raw_path = tool_input.get("filePath") or tool_input.get("file_path")
                    count_call(
                        records,
                        seen_calls,
                        (Client.OPENCODE, part_id),
                        kind,
                        target,
                        Client.OPENCODE,
                        when,
                        evidence,
                        tool,
                        evidence_kind=EvidenceKind.EXPLICIT,
                        outcome=outcome,
                        session_id=session_id,
                        tracker=tracker,
                        raw_path=raw_path if isinstance(raw_path, str) else None,
                        home=home,
                    )
    except (OSError, sqlite3.Error) as error:
        stats["error"] = type(error).__name__
    return stats


def _record_devin_tool_calls(
    ctx: _ScanContext,
    tool_calls: list[Any],
    session_id: object,
    created_at: object,
    when: str | None,
) -> None:
    """将 Devin 单条 assistant 消息的 tool_calls 入账。"""
    sid = session_id if isinstance(session_id, str) and session_id else None
    if not sid:
        ctx.stats["missing_session_id"] += 1
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        raw_args = item.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        raw_path = args.get("file_path") if isinstance(args.get("file_path"), str) else None
        for (kind, target, call_id, tool), evidence in devin_calls(
            ctx.home, item.get("name"), raw_args, item.get("id")
        ):
            if not isinstance(target, str) or not target:
                continue
            ctx.stats["events"] += 1
            key = (
                (Client.DEVIN, call_id)
                if isinstance(call_id, str) and call_id
                else (Client.DEVIN, session_id, str(created_at), kind, target)
            )
            count_call(
                ctx.records,
                ctx.seen_calls,
                key,
                kind,
                target,
                Client.DEVIN,
                when,
                evidence,
                tool,
                session_id=sid,
                tracker=ctx.tracker,
                raw_path=raw_path,
                home=ctx.home,
            )


def _devin_timestamp(created_at: object) -> str | None:
    """将 Devin Unix 秒级时间戳转为 UTC ISO 字符串。"""
    if not isinstance(created_at, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(created_at, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError):
        return None


def scan_devin(
    home: Path,
    records: dict,
    seen_calls: set,
    *,
    since_utc: str | None = None,
    tracker: SessionTracker | None = None,
) -> dict:
    """只读扫描 Devin CLI 会话库 message_nodes 中的 assistant 工具调用。"""
    database = home / DEVIN_DB
    stats: dict[str, Any] = {
        "exists": database.is_file(),
        "events": 0,
        "invalid_rows": 0,
        "untimed_events": 0,
        "missing_session_id": 0,
        "error": None,
        "first": None,
        "last": None,
    }
    if not stats["exists"]:
        return stats
    ctx = _ScanContext(home, records, seen_calls, stats, since_utc, tracker)
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute("SELECT session_id, created_at, chat_message FROM message_nodes")
            for session_id, created_at, raw in rows:
                try:
                    message = json.loads(raw)
                except ValueError:
                    stats["invalid_rows"] += 1
                    continue
                if not isinstance(message, dict) or message.get("role") != "assistant":
                    continue
                tool_calls = message.get("tool_calls")
                if not isinstance(tool_calls, list) or not tool_calls:
                    continue
                when = _devin_timestamp(created_at)
                if not _passes_time_window(when, since_utc, stats):
                    continue
                _record_window_bounds(stats, when)
                _record_devin_tool_calls(ctx, tool_calls, session_id, created_at, when)
    except (OSError, sqlite3.Error) as error:
        stats["error"] = type(error).__name__
    return stats


_CLIENT_LIMITATIONS = {
    Client.CLAUDE: "Claude 的归因会话数不是调用次数；斜杠命令展开与工具调用分别计数；已包含 Bash 明确读取 SKILL.md。",
    Client.CODEX: "Codex 技能读取 SKILL.md 仅是推断信号；已覆盖 .jsonl 与 .jsonl.zst 压缩会话，启用 Hook 前的嵌套 MCP 调用仍可能遗漏。",
    Client.OPENCODE: "OpenCode 配置不可读时，MCP 名称按工具前缀推断。",
    Client.ANTIGRAVITY: "Antigravity 技能按读取 SKILL.md 统计；未启用 Hook 时仅覆盖现存会话 transcript。",
    Client.DEVIN: "Devin 仅统计 CLI 会话库中的明确工具调用；exec 内 SKILL.md 路径为推断信号。",
}


def _build_limitations(
    clients: tuple[Client, ...],
    coverage: dict[Any, dict[str, Any]],
    since_utc: str | None,
    tracker: SessionTracker,
) -> list[str]:
    """根据采集结果与覆盖缺口生成报告说明。"""
    limitations = [
        "0 次表示当前窗口的现存日志中未观察到有效调用，不代表从未使用或可以删除。",
        "调用总数（calls）仅计入显式调用与推断读取（含执行结果未知），目录盘点/安装检查与已知失败单独统计不计入总数。",
    ]
    limitations.extend(_CLIENT_LIMITATIONS[client] for client in clients if client in _CLIENT_LIMITATIONS)
    limitations.append("规则只统计所选客户端明确读取的文件；自动注入和 Codex 规则触发没有逐条事件。")

    unsupported = sum(stats.get("unsupported_zst_files", 0) for stats in coverage.values())
    if unsupported:
        limitations.append(f"当前环境缺少 zstd 解压能力，已跳过 {unsupported} 个 .jsonl.zst 压缩日志文件。")
    untimed = sum(stats.get("untimed_events", 0) for stats in coverage.values())
    if untimed:
        suffix = "未纳入当前时间窗口" if since_utc is not None else "已按无时间事件保留"
        limitations.append(f"共有 {untimed} 条事件缺少可靠时间戳（{suffix}）。")
    missing_sid_total = sum(tracker.missing_session_events.values())
    if missing_sid_total:
        limitations.append(f"共有 {missing_sid_total} 次有效调用缺少可靠会话标识，独立会话数仅覆盖具备会话 ID 的记录。")
    return limitations


def collect(
    home: Path,
    clients: tuple[Client, ...] = DEFAULT_CLIENTS,
    *,
    days: int | None = None,
    since: str | None = None,
    now: datetime | None = None,
) -> dict:
    """收集清单、调用记录、独立会话、状态分类及日志覆盖说明。"""
    since_utc, time_window = build_time_window(days=days, since=since, now=now)
    records: dict = {}
    missing = inventory(home, records, clients)
    coverage: dict[Any, dict[str, Any]] = {}
    seen_calls: set[tuple] = set()
    tracker = SessionTracker()
    log_clients = tuple(client for client in clients if client in LOG_DIRS)
    if log_clients:
        hook_coverage, seen_calls = scan_hooks(home, records, clients, since_utc=since_utc, tracker=tracker)
        coverage.update(scan_logs(home, records, seen_calls, log_clients, since_utc=since_utc, tracker=tracker))
        coverage["hooks"] = hook_coverage
    if Client.OPENCODE in clients:
        coverage[Client.OPENCODE] = scan_opencode(home, records, seen_calls, since_utc=since_utc, tracker=tracker)
    if Client.DEVIN in clients:
        coverage[Client.DEVIN] = scan_devin(home, records, seen_calls, since_utc=since_utc, tracker=tracker)

    tracker.apply_to_records(records)
    finalize_skill_statuses(home, records)
    for client_key, missing_count in tracker.missing_session_events.items():
        if client_key in coverage:
            coverage[client_key]["missing_session_id"] = (
                coverage[client_key].get("missing_session_id", 0) + missing_count
            )

    limitations = _build_limitations(clients, coverage, since_utc, tracker)
    return {
        "clients": list(clients),
        "time_window": time_window,
        "coverage": coverage,
        "missing_sources": missing,
        "limitations": limitations,
        "items": sorted(
            records.values(),
            key=lambda row: (
                observed(row),
                row["calls"] or 0,
                row["sessions"],
                row["expansions"],
                row["attributed_sessions"],
                row["reads"],
                row["kind"],
                row["name"],
            ),
        ),
    }
