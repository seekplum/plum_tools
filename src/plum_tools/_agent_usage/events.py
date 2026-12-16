"""将各客户端的日志事件归一化为可统计调用。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from plum_tools._agent_usage.inventory import rule_name
from plum_tools._agent_usage.models import (
    ANTIGRAVITY_SKILL_PATH,
    SKILL_READ,
    Client,
    Kind,
    earlier,
    later,
    timestamp,
)


def iter_events(path: Path, stats: dict) -> Iterator[tuple[int, dict, str | None]]:
    """逐行解析日志，同时维护时间范围和错误计数。"""
    try:
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    event = json.loads(line)
                except ValueError:
                    stats["invalid_lines"] += 1
                    continue
                if not isinstance(event, dict):
                    continue
                when = timestamp(event.get("timestamp") or event.get("created_at"))
                stats["first"] = earlier(stats["first"], when)
                stats["last"] = later(stats["last"], when)
                yield line_number, event, when
    except (OSError, UnicodeError):
        stats["unreadable_files"] += 1


def normalize_call(
    client: Client | str, name: object, call_id: object, tool_input: object
) -> tuple[Kind, str, Any, str | None] | None:
    """将显式工具调用映射为技能、MCP 或规则读取。"""
    if not isinstance(name, str):
        return None
    if client == Client.CLAUDE and name == "Skill":
        kind = Kind.SKILL
        name = tool_input.get("skill") if isinstance(tool_input, dict) else None
        tool = None
    elif client == Client.CLAUDE and name == "Read":
        kind = Kind.RULE
        name = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        tool = None
    elif name.startswith("mcp__") and "__" in name[5:]:
        kind = Kind.MCP
        name, tool = name[5:].split("__", 1)
    else:
        return None
    return (kind, name, call_id, tool) if isinstance(name, str) and name else None


def claude_event(event: dict, session: str) -> tuple[str, Any, list]:
    """提取 Claude 会话归因和明确的 tool_use 调用。"""
    if event.get("type") != "assistant":
        return session, None, []
    if isinstance(event.get("sessionId"), str):
        session = event["sessionId"]
    message = event.get("message") or {}
    if not isinstance(message, dict):
        return session, None, []
    content = message.get("content") or []
    calls = []
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_use":
                call = normalize_call(Client.CLAUDE, item.get("name"), item.get("id"), item.get("input"))
                if call:
                    calls.append(call)
    return session, event.get("attributionSkill"), calls


# pylint: disable=too-many-return-statements
def codex_event(event: dict, session: str) -> tuple[str, None, list]:
    """提取 Codex 会话 ID、MCP 结束事件及技能读取弱信号。"""
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        return session, None, []
    if event.get("type") == "session_meta":
        return payload.get("id") or session, None, []
    if event.get("type") == "event_msg" and payload.get("type") == "mcp_tool_call_end":
        invocation = payload.get("invocation")
        if not isinstance(invocation, dict):
            return session, None, []
        server, tool = invocation.get("server"), invocation.get("tool")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            return session, None, [(Kind.MCP, server, payload.get("call_id"), tool)]
        return session, None, []
    if event.get("type") != "response_item" or payload.get("type") not in (
        "function_call",
        "custom_tool_call",
    ):
        return session, None, []
    call = normalize_call(Client.CODEX, payload.get("name"), payload.get("call_id"), None)
    calls = [call] if call else []
    if payload.get("name") in (
        "exec_command",
        "exec",
        "functions.exec",
    ):
        arguments = payload.get("arguments" if payload["type"] == "function_call" else "input")
        if isinstance(arguments, str):
            names = {
                match.group(1)
                for match in SKILL_READ.finditer(arguments.replace("\\/", "/"))
                if match.group(1) != ".system" and "/.system/" not in arguments
            }
            call_id = payload.get("call_id")
            calls.extend((Kind.SKILL, name, f"{call_id}:{name}" if call_id else None, None) for name in names)
    return session, None, calls


def opencode_mcp_tool(name: str, servers: set[str], configured: bool) -> tuple[str, str] | None:
    """优先按配置名称匹配 MCP 工具，仅配置不可读时按前缀推断。"""
    for server in sorted(servers, key=len, reverse=True):
        for candidate in (server, server.replace("-", "_")):
            prefix = candidate + "_"
            if name.startswith(prefix) and len(name) > len(prefix):
                return server, name[len(prefix) :]
    if not configured and "_" in name:
        server, tool = name.split("_", 1)
        if server and tool:
            return server, tool
    return None


def opencode_call(
    home: Path, name: str, tool_input: dict, servers: set[str], configured: bool
) -> tuple[Kind, str | None, str | None] | None:
    """将 OpenCode 工具名与输入映射为报告类别、名称和 MCP 工具名。"""
    if name.lower() == "skill":
        return Kind.SKILL, tool_input.get("name"), None
    if name.lower() == "read":
        return (
            Kind.RULE,
            rule_name(home, tool_input.get("filePath") or tool_input.get("file_path")),
            None,
        )
    mcp = opencode_mcp_tool(name, servers, configured)
    return (Kind.MCP, *mcp) if mcp else None


def devin_calls(
    home: Path, name: object, tool_input: object, call_id: object
) -> list[tuple[tuple[Kind, Any, Any, str | None], str]]:
    """将 Devin CLI 工具调用映射为技能、MCP 或规则读取，返回调用与证据类型。"""
    if not isinstance(name, str) or not name:
        return []
    args = tool_input if isinstance(tool_input, dict) else {}
    if name == "skill":
        skill = args.get("skill")
        return [((Kind.SKILL, skill, call_id, None), "devin_tool_call")] if isinstance(skill, str) and skill else []
    if name == "read":
        target = rule_name(home, args.get("file_path"))
        return [((Kind.RULE, target, call_id, None), "devin_tool_call")] if target else []
    if name == "exec":
        command = args.get("command")
        if not isinstance(command, str):
            return []
        normalized = command.replace("\\/", "/")
        calls: list[tuple[tuple[Kind, Any, Any, str | None], str]] = []
        for match in SKILL_READ.finditer(normalized):
            skill = match.group(1)
            if skill == ".system" or "/.system/" in normalized:
                continue
            call_key = f"{call_id}:{skill}" if isinstance(call_id, str) and call_id else None
            calls.append(((Kind.SKILL, skill, call_key, None), "devin_skill_file_reference"))
        return calls
    if name == "mcp_call_tool":
        server, tool = args.get("server_name"), args.get("tool_name")
        if isinstance(server, str) and server and isinstance(tool, str) and tool:
            return [((Kind.MCP, server, call_id, tool), "devin_tool_call")]
        return []
    if name.startswith("mcp__") and "__" in name[5:]:
        server, tool = name[5:].split("__", 1)
        return [((Kind.MCP, server, call_id, tool), "devin_tool_call")]
    return []


def _antigravity_arg_text(args: dict, *keys: str) -> str | None:
    """提取 Antigravity 工具参数文本，兼容 compact transcript 中的 JSON 引号字符串。"""
    for key in keys:
        value = args.get(key)
        if not isinstance(value, str) or not value:
            continue
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            try:
                decoded = json.loads(value)
                if isinstance(decoded, str):
                    value = decoded
            except ValueError:
                pass
        if value:
            return value
    return None


def _antigravity_call_id(item: dict, session: str, step_idx: int | None, kind: Kind, name: str) -> str | None:
    """优先使用原始 call id，缺失时按会话与 step 构造与 Hook 对齐的去重键。"""
    raw_id = item.get("id")
    if isinstance(raw_id, str) and raw_id:
        return raw_id
    if step_idx is not None and kind in (Kind.SKILL, Kind.MCP):
        return f"{session}:{step_idx}:{kind}:{name}"
    return None


def _antigravity_mcp_call(
    name: str, args: dict[str, Any], item: dict, session: str, step_idx: int | None
) -> tuple[Kind, str, Any, str | None] | None:
    """解析 Antigravity 的 MCP 工具与资源调用。"""
    if name == "call_mcp_tool":
        server = _antigravity_arg_text(args, "ServerName", "server_name")
        tool = _antigravity_arg_text(args, "ToolName", "tool_name")
    elif name in ("list_resources", "read_resource"):
        server = _antigravity_arg_text(args, "ServerName", "server_name")
        tool = name
    elif name.startswith("mcp__") and "__" in name[5:]:
        server, tool = name[5:].split("__", 1)
    else:
        return None
    if not server:
        return None
    return Kind.MCP, server, _antigravity_call_id(item, session, step_idx, Kind.MCP, server), tool


def _parse_antigravity_tool_call(
    item: dict, session: str, step_idx: int | None
) -> tuple[Kind, str, Any, str | None] | None:
    """将单条 Antigravity tool_call 映射为技能、MCP 或规则读取。"""
    name = item.get("name")
    if not isinstance(name, str) or not name:
        return None
    raw_args = item.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    mcp = _antigravity_mcp_call(name, args, item, session, step_idx)
    if mcp:
        return mcp
    if name not in ("read_file", "view_file"):
        return None
    file_path = _antigravity_arg_text(args, "Path", "AbsolutePath", "file_path")
    if not file_path:
        return None
    normalized = file_path.replace("\\", "/")
    match = ANTIGRAVITY_SKILL_PATH.search(normalized)
    if match and match.group(1) != ".system" and "/.system/" not in normalized:
        skill = match.group(1)
        return Kind.SKILL, skill, _antigravity_call_id(item, session, step_idx, Kind.SKILL, skill), None
    raw_id = item.get("id")
    return Kind.RULE, file_path, raw_id if isinstance(raw_id, str) and raw_id else None, None


def antigravity_event(event: dict, session: str) -> tuple[str, None, list]:
    """提取 Antigravity PLANNER_RESPONSE 中的工具调用。"""
    if event.get("type") != "PLANNER_RESPONSE":
        return session, None, []
    tool_calls = event.get("tool_calls")
    if not isinstance(tool_calls, list):
        return session, None, []
    step_index = event.get("step_index")
    base_step = step_index if isinstance(step_index, int) else None
    calls = []
    for index, item in enumerate(tool_calls):
        if not isinstance(item, dict):
            continue
        step_idx = base_step + 1 + index if base_step is not None else None
        call = _parse_antigravity_tool_call(item, session, step_idx)
        if call:
            calls.append(call)
    return session, None, calls
