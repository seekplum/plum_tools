"""将各客户端的日志事件归一化为可统计调用。"""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from plum_tools._agent_usage.inventory import rule_name
from plum_tools._agent_usage.models import (
    ANTIGRAVITY_SKILL_PATH,
    SKILL_FILE_PATH,
    SKILL_READ,
    CallOutcome,
    Client,
    EvidenceKind,
    Kind,
    earlier,
    later,
    timestamp,
)

# 明确读取文件内容的命令行工具。
_READ_CMD_RE = re.compile(r"(?:^|[\s;|&(`\"'])(?:cat|sed|head|tail|rg|grep|egrep|fgrep|awk|bat|less|more|nl|view)\b")
# 目录盘点、元数据检查或文件同步/变更类命令（不视为业务使用技能）。
_INSPECT_CMD_RE = re.compile(
    r"(?:^|[\s;|&(`\"'])(?:ls|find|stat|readlink|realpath|test|\[|file|wc|md5|shasum|sha256sum|"
    r"chezmoi|ln|cp|mv|rm|rsync|diff|git)\b"
)
# 纯文本打印/提及命令（既非读取也非检查，直接排除）。
_ECHO_ONLY_RE = re.compile(r"^\s*(?:echo|printf|#)\b")
# 盘点脚本或归档扫描特征关键字。
_BATCH_INSPECT_HINTS = (
    "plum_tools._agent_usage",
    "agent_usage_report",
    "skills-archive",
    ".orca-skill-digests",
)
# Codex JS 封装中嵌入的子命令抽取模式。
_JS_CMD_RE = re.compile(r'cmd\s*:\s*(["\'])(.*?)\1', re.DOTALL)
# 仅匹配命令头部或框架层面的真实退出码与执行失败，避免误判读取出的文档/代码正文。
_NONZERO_EXIT_RE = re.compile(r"(?:Process exited with code\s+(?!0\b)\d+|Command exited with code\s+(?!0\b)\d+)")
_ZERO_EXIT_RE = re.compile(r"(?:Process exited with code\s+0\b|Command exited with code\s+0\b)")
_JSON_EXIT_CODE_RE = re.compile(r'"exit_code"\s*:\s*(\d+)')
_AG_STEP_ERROR_RE = re.compile(r"Encountered error in step execution:", re.IGNORECASE)
_CODEX_SCRIPT_FAIL_RE = re.compile(r"(?:^|\n)(?:Script failed|Error:|Traceback \(most recent call last\))")
# Antigravity invoke_subagent 返回文本中的子会话 ID。
_AG_SUBAGENT_ID_RE = re.compile(
    r'Created the following subagent:.*?"conversationId"\s*:\s*"([0-9A-Za-z._-]+)"',
    re.DOTALL,
)
# 匹配任意以 /SKILL.md 结尾的路径，提取上级目录作为技能名。
_ANY_SKILL_MD_RE = re.compile(r"(?:^|/)([A-Za-z0-9._-]+)/SKILL\.md$")


class UnsupportedCompressionError(RuntimeError):
    """当前 Python 环境与系统均缺少 zstd 解压能力时抛出。"""


@contextmanager
def _open_zst_stream(path: Path) -> Iterator[IO[str]]:
    """流式打开 .zst 文本文件，兼容 Python 3.14 内置、zstandard 及系统 zstd。"""
    try:
        zstd_mod = importlib.import_module("compression.zstd")
    except ModuleNotFoundError:
        zstd_mod = None
    if zstd_mod is not None:
        with zstd_mod.open(path, "rt", encoding="utf-8") as stream:
            yield stream
        return

    try:
        zstandard_mod = importlib.import_module("zstandard")
    except ModuleNotFoundError:
        zstandard_mod = None
    if zstandard_mod is not None:
        with path.open("rb") as raw:
            decompressor = zstandard_mod.ZstdDecompressor()
            with decompressor.stream_reader(raw) as reader:
                with io.TextIOWrapper(reader, encoding="utf-8") as text_stream:
                    yield text_stream
        return

    zstd_bin = shutil.which("zstd")
    if zstd_bin is None:
        raise UnsupportedCompressionError("缺少 zstd 解压支持")
    proc = subprocess.Popen(  # nosec B603
        [zstd_bin, "-dc", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.stdout is None:
        proc.kill()
        proc.wait()
        raise OSError("zstd stdout 管道初始化失败")
    try:
        with io.TextIOWrapper(proc.stdout, encoding="utf-8") as text_stream:
            yield text_stream
    finally:
        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        if proc.stderr is not None:
            proc.stderr.close()
        returncode = proc.wait()
    if returncode != 0:
        raise OSError(stderr_bytes.decode("utf-8", errors="replace").strip() or f"zstd exited with {returncode}")


@contextmanager
def _open_log_stream(path: Path) -> Iterator[IO[str]]:
    """根据扩展名流式打开 .jsonl 或 .jsonl.zst 日志。"""
    if path.suffix == ".zst":
        with _open_zst_stream(path) as stream:
            yield stream
        return
    with path.open(encoding="utf-8") as stream:
        yield stream


def _is_decompression_error(error: Exception) -> bool:
    """判断异常是否来自 zstd 解压损坏或流中断。"""
    if isinstance(error, (OSError, UnicodeError, EOFError)):
        return True
    return type(error).__name__ in ("ZstdError", "ZstdDecompressorError")


def _parse_event_line(
    stripped: str,
    stats: dict,
    seen_digests: set[bytes] | None,
) -> tuple[dict, str | None] | None:
    """解析单行 JSON 事件并执行可选行级去重与时间边界更新。"""
    if not stripped:
        return None
    if seen_digests is not None:
        digest = hashlib.blake2b(stripped.encode("utf-8"), digest_size=16).digest()
        if digest in seen_digests:
            return None
        seen_digests.add(digest)
    try:
        event = json.loads(stripped)
    except ValueError:
        stats["invalid_lines"] += 1
        return None
    if not isinstance(event, dict):
        return None
    when = timestamp(event.get("timestamp") or event.get("created_at"))
    stats["first"] = earlier(stats["first"], when)
    stats["last"] = later(stats["last"], when)
    return event, when


def _close_log_cm(cm: Any, stats: dict) -> None:
    """安全退出日志流上下文，捕获压缩尾部校验失败并计入不可读文件。"""
    try:
        cm.__exit__(None, None, None)
    except Exception as error:  # pylint: disable=broad-except
        if _is_decompression_error(error):
            stats["unreadable_files"] += 1
            return
        raise


def iter_events(
    path: Path,
    stats: dict,
    seen_digests: set[bytes] | None = None,
) -> Iterator[tuple[int, dict, str | None]]:
    """逐行流式解析 .jsonl / .jsonl.zst 日志，维护时间范围、错误与去重状态。"""
    cm = _open_log_stream(path)
    try:
        stream = cm.__enter__()
    except UnsupportedCompressionError:
        stats["unsupported_zst_files"] = stats.get("unsupported_zst_files", 0) + 1
        return
    except Exception as error:  # pylint: disable=broad-except
        if _is_decompression_error(error):
            stats["unreadable_files"] += 1
            return
        raise
    try:
        for line_number, line in enumerate(stream, 1):
            parsed = _parse_event_line(line.strip(), stats, seen_digests)
            if parsed is not None:
                yield line_number, parsed[0], parsed[1]
    except UnsupportedCompressionError:
        stats["unsupported_zst_files"] = stats.get("unsupported_zst_files", 0) + 1
    except Exception as error:  # pylint: disable=broad-except
        if _is_decompression_error(error):
            stats["unreadable_files"] += 1
            return
        raise
    finally:
        _close_log_cm(cm, stats)


def _split_command_segments(command: str) -> list[str]:
    """拆分复合 shell 命令或 Codex JS exec 参数中的子命令片段。"""
    normalized = command.replace("\\/", "/")
    js_cmds = [match.group(2) for match in _JS_CMD_RE.finditer(normalized)]
    sources = js_cmds if js_cmds else [normalized]
    segments: list[str] = []
    for source in sources:
        for part in re.split(r"(?:\r?\n|&&|\|\||;)", source):
            text = part.strip()
            if text:
                segments.append(text)
    return segments


def _extract_paths_in_segment(segment: str) -> list[tuple[str, str | None]]:
    """从单个命令片段中提取 (技能名, 原始路径) 列表，排除 .system。"""
    found: list[tuple[str, str | None]] = []
    seen_names: set[str] = set()
    for match in SKILL_FILE_PATH.finditer(segment):
        raw_path, skill = match.group(1), match.group(2)
        if skill == ".system" or "/.system/" in raw_path:
            continue
        if skill not in seen_names:
            seen_names.add(skill)
            found.append((skill, raw_path))
    for match in SKILL_READ.finditer(segment):
        skill = match.group(1)
        if skill == ".system" or "/.system/" in segment:
            continue
        if skill not in seen_names:
            seen_names.add(skill)
            found.append((skill, None))
    return found


def _classify_segment(segment: str) -> EvidenceKind | None:
    """将含 SKILL.md 的子命令归类为推断读取、检查/盘点或忽略的无关提及。"""
    if _ECHO_ONLY_RE.match(segment):
        return None
    if any(hint in segment for hint in _BATCH_INSPECT_HINTS):
        return EvidenceKind.INSPECTION
    if _READ_CMD_RE.search(segment):
        return EvidenceKind.INFERRED
    if _INSPECT_CMD_RE.search(segment):
        return EvidenceKind.INSPECTION
    return None


def extract_command_skill_refs(command: str) -> list[tuple[str, str | None, EvidenceKind]]:
    """从 shell/exec 命令中提取技能引用并区分推断读取与目录盘点/安装检查。"""
    if not command or "SKILL.md" not in command:
        return []
    normalized = command.replace("\\/", "/")
    is_batch_hint = any(hint in normalized for hint in _BATCH_INSPECT_HINTS)
    extracted: list[tuple[str, str | None, EvidenceKind]] = []
    unique_skills: set[str] = set()
    for segment in _split_command_segments(normalized):
        if "SKILL.md" not in segment:
            continue
        refs = _extract_paths_in_segment(segment)
        if not refs:
            continue
        kind = EvidenceKind.INSPECTION if is_batch_hint or len(refs) >= 3 else _classify_segment(segment)
        if kind is None:
            continue
        for skill, raw_path in refs:
            unique_skills.add(skill)
            extracted.append((skill, raw_path, kind))
    if len(unique_skills) >= 3:
        extracted = [(skill, raw_path, EvidenceKind.INSPECTION) for skill, raw_path, _ in extracted]
    deduped: dict[str, tuple[str, str | None, EvidenceKind]] = {}
    for skill, raw_path, kind in extracted:
        existing = deduped.get(skill)
        if existing is None or (existing[2] == EvidenceKind.INSPECTION and kind == EvidenceKind.INFERRED):
            deduped[skill] = (skill, raw_path or (existing[1] if existing else None), kind)
    return list(deduped.values())


def skill_name_from_path(file_path: str) -> str | None:
    """从绝对或相对 SKILL.md 路径提取技能名，排除 .system。"""
    normalized = file_path.replace("\\", "/")
    if "/.system/" in normalized:
        return None
    match = ANTIGRAVITY_SKILL_PATH.search(normalized) or _ANY_SKILL_MD_RE.search(normalized)
    if not match or match.group(1) == ".system":
        return None
    return match.group(1)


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
        file_path = tool_input.get("file_path") if isinstance(tool_input, dict) else None
        if isinstance(file_path, str) and file_path.endswith("/SKILL.md"):
            skill = skill_name_from_path(file_path)
            if skill:
                return Kind.SKILL, skill, call_id, None
        kind = Kind.RULE
        name = file_path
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


def _claude_tool_use_skill_calls(item: dict) -> list[tuple[str, str | None, str | None, EvidenceKind, str | None]]:
    """提取单条 Claude tool_use（Bash/Read）中的技能读取或检查证据。"""
    tool_name = item.get("name")
    raw_input = item.get("input")
    tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
    raw_id = item.get("id")
    call_id: str | None = raw_id if isinstance(raw_id, str) and raw_id else None
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            return []
        return [
            (skill, f"{call_id}:{skill}" if call_id else None, raw_path, evidence_kind, call_id)
            for skill, raw_path, evidence_kind in extract_command_skill_refs(command)
        ]
    if tool_name == "Read":
        file_path = tool_input.get("file_path")
        if isinstance(file_path, str) and file_path.endswith("/SKILL.md"):
            skill_name = skill_name_from_path(file_path)
            if skill_name:
                return [(skill_name, call_id, file_path, EvidenceKind.EXPLICIT, call_id)]
    return []


def claude_extra_skill_calls(event: dict) -> list[tuple[str, str | None, str | None, EvidenceKind, str | None]]:
    """提取 Claude Bash 明确读取/检查 SKILL.md，以及 Read 对应的原始路径。"""
    if event.get("type") != "assistant":
        return []
    message = event.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    results: list[tuple[str, str | None, str | None, EvidenceKind, str | None]] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "tool_use":
            results.extend(_claude_tool_use_skill_calls(item))
    return results


def claude_tool_outcomes(event: dict) -> dict[str, CallOutcome]:
    """从 Claude user 消息中的 tool_result 提取各 tool_use_id 的执行结果。"""
    if event.get("type") != "user":
        return {}
    message = event.get("message") or {}
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return {}
    outcomes: dict[str, CallOutcome] = {}
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "tool_result":
            continue
        tool_use_id = item.get("tool_use_id")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            continue
        is_error = item.get("is_error")
        outcomes[tool_use_id] = CallOutcome.FAILED if is_error is True else CallOutcome.SUCCEEDED
    return outcomes


def codex_session_parent(event: dict) -> tuple[str | None, str | None]:
    """从 Codex session_meta 提取当前会话 ID 与父会话 ID。"""
    if event.get("type") != "session_meta":
        return None, None
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return None, None
    session_id = payload.get("id") if isinstance(payload.get("id"), str) and payload.get("id") else None
    parent_id: str | None = None
    source = payload.get("source")
    if isinstance(source, dict):
        subagent = source.get("subagent")
        if isinstance(subagent, dict):
            spawn = subagent.get("thread_spawn")
            if isinstance(spawn, dict):
                candidate = spawn.get("parent_thread_id")
                if isinstance(candidate, str) and candidate:
                    parent_id = candidate
    if parent_id is None:
        forked = payload.get("forked_from_id")
        if isinstance(forked, str) and forked:
            parent_id = forked
    return session_id, parent_id


def _output_text(output: object) -> str:
    """将 Codex function_call_output 的输出规范为纯文本用于结果判定。"""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        parts = [
            item.get("text", "") for item in output if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts)
    return ""


def _classify_codex_output_text(text: str) -> CallOutcome:
    """根据命令框架输出推断执行成功、已知失败或未知状态，避免误判文件正文。"""
    if not text:
        return CallOutcome.UNKNOWN
    header = text.split("\nOutput:\n", 1)[0]
    if _NONZERO_EXIT_RE.search(header) or _CODEX_SCRIPT_FAIL_RE.search(header):
        return CallOutcome.FAILED
    if _ZERO_EXIT_RE.search(header):
        return CallOutcome.SUCCEEDED
    exit_codes = [int(code) for code in _JSON_EXIT_CODE_RE.findall(text)]
    if exit_codes:
        # 并行 exec 批量调用中若所有子命令均非 0 退出则判失败；含 0 退出则不误伤成功的读取。
        return CallOutcome.FAILED if all(code != 0 for code in exit_codes) else CallOutcome.SUCCEEDED
    return CallOutcome.SUCCEEDED if "Script completed" in header else CallOutcome.UNKNOWN


def codex_call_outcome(event: dict) -> tuple[str, CallOutcome] | None:
    """解析 Codex 工具输出事件，识别成功、已知失败或未知结果。"""
    if event.get("type") != "response_item":
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in ("function_call_output", "custom_tool_call_output"):
        return None
    call_id = payload.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return None
    return call_id, _classify_codex_output_text(_output_text(payload.get("output")))


def codex_skill_calls_detailed(event: dict) -> list[tuple[str, str | None, str | None, EvidenceKind, str | None]]:
    """提取 Codex exec 命令中的技能引用、路径、证据类型与原始 call_id。"""
    if event.get("type") != "response_item":
        return []
    payload = event.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in ("function_call", "custom_tool_call"):
        return []
    if payload.get("name") not in ("exec_command", "exec", "functions.exec"):
        return []
    arguments = payload.get("arguments" if payload["type"] == "function_call" else "input")
    if not isinstance(arguments, str):
        return []
    call_id = payload.get("call_id") if isinstance(payload.get("call_id"), str) and payload.get("call_id") else None
    results: list[tuple[str, str | None, str | None, EvidenceKind, str | None]] = []
    for skill, raw_path, evidence_kind in extract_command_skill_refs(arguments):
        call_key = f"{call_id}:{skill}" if call_id else None
        results.append((skill, call_key, raw_path, evidence_kind, call_id))
    return results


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
        file_path = tool_input.get("filePath") or tool_input.get("file_path")
        if isinstance(file_path, str) and file_path.endswith("/SKILL.md"):
            skill = skill_name_from_path(file_path)
            if skill:
                return Kind.SKILL, skill, None
        return (
            Kind.RULE,
            rule_name(home, file_path),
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
        file_path = args.get("file_path")
        if isinstance(file_path, str) and file_path.endswith("/SKILL.md"):
            skill = skill_name_from_path(file_path)
            if skill:
                return [((Kind.SKILL, skill, call_id, None), "devin_tool_call")]
        target = rule_name(home, file_path)
        return [((Kind.RULE, target, call_id, None), "devin_tool_call")] if target else []
    if name == "exec":
        command = args.get("command")
        if not isinstance(command, str):
            return []
        calls: list[tuple[tuple[Kind, Any, Any, str | None], str]] = []
        for skill, _, evidence_kind in extract_command_skill_refs(command):
            call_key = f"{call_id}:{skill}" if isinstance(call_id, str) and call_id else None
            ev_name = (
                "devin_skill_inspection" if evidence_kind == EvidenceKind.INSPECTION else "devin_skill_file_reference"
            )
            calls.append(((Kind.SKILL, skill, call_key, None), ev_name))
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


def _antigravity_item_details(
    item: dict, session: str, step_idx: int | None
) -> list[tuple[tuple[Kind, str, Any, str | None], int | None, str | None, EvidenceKind]]:
    """解析单条 Antigravity tool_call 的完整证据明细。"""
    raw_args = item.get("args")
    args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
    if item.get("name") == "run_command":
        cmd = _antigravity_arg_text(args, "CommandLine", "command")
        if not cmd:
            return []
        return [
            (
                (Kind.SKILL, skill, _antigravity_call_id(item, session, step_idx, Kind.SKILL, skill), None),
                step_idx,
                raw_path,
                ev_kind,
            )
            for skill, raw_path, ev_kind in extract_command_skill_refs(cmd)
        ]
    call = _parse_antigravity_tool_call(item, session, step_idx)
    if not call:
        return []
    raw_path = _antigravity_arg_text(args, "Path", "AbsolutePath", "file_path")
    if call[0] == Kind.RULE and raw_path and raw_path.replace("\\", "/").endswith("/SKILL.md"):
        skill_name = skill_name_from_path(raw_path)
        if skill_name:
            call_id = _antigravity_call_id(item, session, step_idx, Kind.SKILL, skill_name)
            return [((Kind.SKILL, skill_name, call_id, None), step_idx, raw_path, EvidenceKind.EXPLICIT)]
    return [(call, step_idx, raw_path, EvidenceKind.EXPLICIT)]


def antigravity_step_details(
    event: dict, session: str
) -> list[tuple[tuple[Kind, str, Any, str | None], int | None, str | None, EvidenceKind]]:
    """提取 Antigravity 工具调用及其 step_index、原始路径与证据类型。"""
    if event.get("type") != "PLANNER_RESPONSE":
        return []
    tool_calls = event.get("tool_calls")
    if not isinstance(tool_calls, list):
        return []
    step_index = event.get("step_index")
    base_step = step_index if isinstance(step_index, int) else None
    details: list[tuple[tuple[Kind, str, Any, str | None], int | None, str | None, EvidenceKind]] = []
    for index, item in enumerate(tool_calls):
        if not isinstance(item, dict):
            continue
        step_idx = base_step + 1 + index if base_step is not None else None
        details.extend(_antigravity_item_details(item, session, step_idx))
    return details


def antigravity_generic_info(event: dict) -> tuple[int | None, CallOutcome, str | None]:
    """从 Antigravity GENERIC 步骤中提取 step_index、执行结果与子会话 ID。"""
    if event.get("type") != "GENERIC":
        return None, CallOutcome.UNKNOWN, None
    step_index = event.get("step_index")
    step_idx = step_index if isinstance(step_index, int) else None
    content = event.get("content")
    text = content if isinstance(content, str) else ""
    child_match = _AG_SUBAGENT_ID_RE.search(text)
    child_id = child_match.group(1) if child_match else None
    status = event.get("status")
    if status and status not in ("DONE", "COMPLETED"):
        return step_idx, CallOutcome.FAILED, child_id
    # 只检查步骤元数据头（Command output: 之前），避免文件/命令正文里的字样触发误判。
    header = text.split("Command output:", 1)[0]
    if _AG_STEP_ERROR_RE.search(header) or _NONZERO_EXIT_RE.search(header):
        return step_idx, CallOutcome.FAILED, child_id
    if status == "DONE" or _ZERO_EXIT_RE.search(header):
        return step_idx, CallOutcome.SUCCEEDED, child_id
    return step_idx, CallOutcome.UNKNOWN, child_id
