"""Agent 配置同步适配器基类、路径解析与词法安全工具。"""

from __future__ import annotations

import difflib
import json
import re
import shlex
import shutil
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, TypeVar, cast

from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName
from plum_tools._porder.formats import detect_format, process_content
from plum_tools.utils.printer import AnsiStyle, emit, print_styled

TEMPLATE_EXPR_RE = re.compile(r"\{\{.*?\}\}")
_MOCK_ABS_RE = re.compile(r"/mock/([a-z0-9_]+)")
_MOCK_REL_RE = re.compile(r"(?<![\w/.-])mock-([a-z0-9_]+_relative)\b")


def dedupe(items: list[str]) -> list[str]:
    """按首次出现顺序去重。"""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def resolve_commands(config: dict[str, Any]) -> tuple[list[str], list[str], list[str], list[str]]:
    """按 deny > ask > allow 优先级消解命令冲突并返回去重后的列表。"""
    cmds = config.get("commands", {})
    deny = dedupe(list(cmds.get("deny", [])))
    deny_set = set(deny)
    ask = [c for c in dedupe(list(cmds.get("ask", []))) if c not in deny_set]
    blocked = deny_set | set(ask)
    allow = [c for c in dedupe(list(cmds.get("allow", []))) if c not in blocked]
    glob_allow = dedupe(list(cmds.get("glob_allow", [])))
    return deny, ask, allow, glob_allow


def exact_allow_commands(config: dict[str, Any]) -> set[str]:
    """返回需要同时生成无参数与带参数通配规则的命令集合。"""
    configured = config.get("commands", {}).get("exact_allow")
    if configured is not None:
        return set(configured)
    return {
        "unlink .venv",
        "pnpm build:h5",
        "pnpm build:weapp",
        "uv run poe test",
        "uv run poe format",
        "uv run poe lint",
    }


def all_urls(config: dict[str, Any]) -> list[str]:
    """返回读写与执行域名的去重并集。"""
    urls = config.get("urls", {})
    return dedupe(list(urls.get("read", [])) + list(urls.get("execute", [])))


def active_mcp_servers(config: dict[str, Any], agent_name: str) -> dict[str, dict[str, Any]]:
    """筛选适用于指定 Agent 的通用 MCP Server 定义。"""
    result: dict[str, dict[str, Any]] = {}
    for name, spec in config.get("mcp_servers", {}).items():
        if agent_name in spec.get("skip_agents", []):
            continue
        result[name] = spec
    return result


def split_shell_tokens(cmd: str) -> list[str]:
    """按 shell 词法拆分命令，同时保护 {{ ... }} 模板表达式不被内部空白拆断。"""
    placeholders: dict[str, str] = {}

    def _protect(match: re.Match[str]) -> str:
        token = f"__TMPL_PLACEHOLDER_{len(placeholders)}__"
        placeholders[token] = match.group(0)
        return token

    protected = TEMPLATE_EXPR_RE.sub(_protect, cmd)
    try:
        tokens = shlex.split(protected)
    except ValueError as exc:
        raise ValueError(f"命令无法按 shell 词法拆分: {cmd}") from exc
    restored: list[str] = []
    for tok in tokens:
        for placeholder, original in placeholders.items():
            tok = tok.replace(placeholder, original)
        restored.append(tok)
    return restored


def render_template_mock(text: str) -> str:
    """用通用占位符渲染 Go/chezmoi 模板，仅用于语法校验。"""
    out = re.sub(r"\{\{\s*`([^`]*)`\s*\}\}", lambda m: m.group(1), text)

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        return f"mock-{key.lower()}" if key.endswith("_RELATIVE") else f"/mock/{key.lower()}"

    return re.sub(r"\{\{\s*\.([A-Z0-9_]+)\s*\}\}", _repl, out)


T = TypeVar("T")


def _unmock_repl(match: re.Match[str]) -> str:
    return "{{ .%s }}" % match.group(1).upper()


def unmock_template_value(value: T) -> T:
    """把 render_template_mock 的占位符还原为 {{ .VAR }}，供 extract 回读模板源文件后使用。"""
    if isinstance(value, str):
        return cast(T, _MOCK_REL_RE.sub(_unmock_repl, _MOCK_ABS_RE.sub(_unmock_repl, value)))
    if isinstance(value, list):
        return cast(T, [unmock_template_value(item) for item in value])
    if isinstance(value, dict):
        return cast(T, {key: unmock_template_value(item) for key, item in value.items()})
    return value


def is_mock_placeholder(text: str) -> bool:
    """判断字符串是否仍含 render_template_mock 产生的占位符。"""
    return bool(_MOCK_ABS_RE.search(text) or _MOCK_REL_RE.search(text))


def drop_mock_entries(items: list[str]) -> list[str]:
    """丢弃含 mock 占位符的条目，用于清理历史 merge 写入的 /mock/... 残留。"""
    return [item for item in items if not is_mock_placeholder(item)]


def _strip_jsonc_comments(text: str) -> str:
    """词法级去除 JSONC 的 // 行注释与 /* */ 块注释，绝不改写字符串内容。"""
    out: list[str] = []
    in_str = False
    escaped = False
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_str:
            out.append(ch)
            escaped, in_str = (False, True) if escaped else (ch == "\\", ch != '"')
            i += 1
        elif ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < length and text[i + 1] == "/":
            i += 2
            while i < length and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < length and text[i + 1] == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_trailing_commas(text: str) -> str:
    """词法级去除字符串外部的尾逗号，绝不改写字符串内部的 ', }' 或 ', ]'。"""
    out: list[str] = []
    in_str = False
    escaped = False
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_str:
            out.append(ch)
            escaped, in_str = (False, True) if escaped else (ch == "\\", ch != '"')
            i += 1
        elif ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == ",":
            j = i + 1
            while j < length and text[j] in " \t\r\n":
                j += 1
            if j < length and text[j] in "}]":
                i += 1
                continue
            out.append(ch)
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def strip_jsonc(text: str) -> str:
    """去除 JSONC 注释与尾逗号，便于标准 json.loads 解析且不破坏字符串字面量。"""
    return _strip_trailing_commas(_strip_jsonc_comments(text))


def _skip_ws_and_comments(text: str, pos: int) -> int:
    """跳过空白以及 //、/* */ 注释，返回下一个有效字符位置。"""
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch in " \t\r\n":
            pos += 1
        elif ch == "/" and pos + 1 < length and text[pos + 1] == "/":
            pos += 2
            while pos < length and text[pos] != "\n":
                pos += 1
        elif ch == "/" and pos + 1 < length and text[pos + 1] == "*":
            pos += 2
            while pos + 1 < length and not (text[pos] == "*" and text[pos + 1] == "/"):
                pos += 1
            pos += 2
        else:
            break
    return pos


def _scan_string_end(text: str, start: int) -> int:
    """给定引号起始位置，返回闭合引号之后的位置。"""
    i = start + 1
    escaped = False
    length = len(text)
    while i < length:
        ch = text[i]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            return i + 1
        i += 1
    raise ValueError("JSON 字符串未闭合")


def _scan_value_end(text: str, start: int) -> int:
    """给定 JSON 值起始位置，返回该值结束之后的位置。"""
    length = len(text)
    if start >= length:
        raise ValueError("JSON 值缺失")
    ch = text[start]
    if ch == '"':
        return _scan_string_end(text, start)
    if ch in "{[":
        closer = "}" if ch == "{" else "]"
        depth = 0
        i = start
        while i < length:
            i = _skip_ws_and_comments(text, i)
            if i >= length:
                break
            cur = text[i]
            if cur == '"':
                i = _scan_string_end(text, i)
            elif cur == ch:
                depth += 1
                i += 1
            elif cur == closer:
                depth -= 1
                i += 1
                if depth == 0:
                    return i
            else:
                i += 1
        raise ValueError("JSON 括号未闭合")
    i = start
    while i < length and text[i] not in ",}] \t\r\n":
        i += 1
    return i


def _find_top_level_property(text: str, prop_name: str) -> tuple[int, int, str] | None:
    """仅在顶层对象（depth == 1）中定位属性的值起止区间与行缩进。"""
    pos = _skip_ws_and_comments(text, 0)
    if pos >= len(text) or text[pos] != "{":
        raise ValueError("JSON 根元素必须为对象")
    pos += 1
    length = len(text)
    while pos < length:
        pos = _skip_ws_and_comments(text, pos)
        if pos >= length or text[pos] == "}":
            return None
        if text[pos] == ",":
            pos += 1
            continue
        if text[pos] != '"':
            raise ValueError(f"无法解析顶层属性键（位置 {pos}）")
        key_start = pos
        key_end = _scan_string_end(text, key_start)
        key = json.loads(text[key_start:key_end])
        colon_pos = _skip_ws_and_comments(text, key_end)
        if colon_pos >= length or text[colon_pos] != ":":
            raise ValueError(f"属性 {key} 缺少冒号")
        val_start = _skip_ws_and_comments(text, colon_pos + 1)
        val_end = _scan_value_end(text, val_start)
        if key == prop_name:
            line_start = text.rfind("\n", 0, key_start) + 1
            indent = text[line_start:key_start]
            if not indent.strip():
                return val_start, val_end, indent
            return val_start, val_end, "  "
        pos = val_end
    return None


def _find_root_close_brace(text: str) -> int:
    """按词法扫描定位顶层对象闭合大括号的位置（跳过字符串与注释）。"""
    pos = _skip_ws_and_comments(text, 0)
    if pos >= len(text) or text[pos] != "{":
        raise ValueError("JSON 根元素必须为对象")
    depth = 0
    i = pos
    length = len(text)
    while i < length:
        i = _skip_ws_and_comments(text, i)
        if i >= length:
            break
        ch = text[i]
        if ch == '"':
            i = _scan_string_end(text, i)
        elif ch == "{":
            depth += 1
            i += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
            i += 1
        else:
            i += 1
    raise ValueError("JSON 根对象缺少闭合大括号")


def _last_significant_end(text: str, end: int) -> tuple[int, str]:
    """返回 [0, end) 区间内最后一个有效 token 的结束位置与其首字符，无内容时返回 (-1, "")。"""
    i = 0
    last_end = -1
    last_ch = ""
    while i < end:
        i = _skip_ws_and_comments(text, i)
        if i >= end:
            break
        ch = text[i]
        if ch == '"':
            i = _scan_string_end(text, i)
            last_ch = '"'
        else:
            i += 1
            last_ch = ch
        last_end = i
    return last_end, last_ch


def _detect_top_level_indent(text: str, close_idx: int) -> str:
    """取顶层首个属性的行缩进，缺失时回退为两个空格。"""
    pos = _skip_ws_and_comments(text, 0)
    pos = _skip_ws_and_comments(text, pos + 1)
    if pos < close_idx and text[pos] == '"':
        line_start = text.rfind("\n", 0, pos) + 1
        indent = text[line_start:pos]
        if not indent.strip():
            return indent
    return "  "


def _insert_top_level_property(text: str, prop_name: str, new_value: Any) -> str:
    """在顶层 JSON 对象闭合大括号前插入新属性，保留原有注释与格式。"""
    close_idx = _find_root_close_brace(text)
    indent = _detect_top_level_indent(text, close_idx)
    formatted = json.dumps(new_value, indent=2, ensure_ascii=False)
    body = "\n".join(indent + line if idx > 0 else line for idx, line in enumerate(formatted.splitlines()))
    entry = f"{indent}{json.dumps(prop_name, ensure_ascii=False)}: {body}"

    last_end, last_ch = _last_significant_end(text, close_idx)
    if last_ch in ("{", ","):
        # 根对象为空或末位已有逗号：直接换行追加即可。
        head = text[:close_idx].rstrip()
        return f"{head}\n{entry}\n{text[close_idx:]}"

    # 末位是某个属性值：逗号必须紧跟该值，避免被插进尾随注释里。
    middle = text[last_end:close_idx].rstrip()
    head = f"{text[:last_end]},"
    if middle:
        return f"{head}{middle}\n{entry}\n{text[close_idx:]}"
    return f"{head}\n{entry}\n{text[close_idx:]}"


def replace_json_property(text: str, prop_name: str, new_value: Any) -> str:
    """在保留注释的 JSON/JSONC 文本中精确替换（或插入）指定顶层键的值。"""
    found = _find_top_level_property(text, prop_name)
    if found is None:
        return _insert_top_level_property(text, prop_name, new_value)

    val_start, val_end, indent_prefix = found
    formatted = json.dumps(new_value, indent=2, ensure_ascii=False)
    indented = "\n".join(indent_prefix + line if idx > 0 else line for idx, line in enumerate(formatted.splitlines()))
    return text[:val_start] + indented + text[val_end:]


def _reorder_by_baseline(path: Path, new_text: str, baseline_text: str) -> str:
    """以上一版本内容为基准按 porder 规则重排键序；无法识别格式或解析失败时原样返回。"""
    if not baseline_text:
        return new_text
    config_format = detect_format(path)
    if config_format is None:
        return new_text
    try:
        return process_content(new_text, baseline_text, config_format)
    except Exception:
        return new_text


def write_or_diff(path: Path, new_text: str, dry_run: bool, root: Path) -> bool:
    """对比新旧内容；dry_run 输出 unified diff，否则写入文件。返回是否有变更。"""
    old_text = path.read_text(encoding="utf-8") if path.exists() else ""
    new_text = _reorder_by_baseline(path, new_text, old_text)
    if old_text == new_text:
        return False

    rel = str(path.relative_to(root)) if path.is_relative_to(root) else str(path)
    if dry_run:
        diff = difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
            n=2,
        )
        emit("".join(diff), newline=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_text, encoding="utf-8")
        print_styled(f"updated: {rel}", AnsiStyle.OK)
    return True


def _chezmoi_segment_variants(segment: str, is_last: bool) -> list[str]:
    """生成单个路径段在 chezmoi 源目录中的可能命名变体。"""
    base_names = [f"dot_{segment[1:]}", segment] if segment.startswith(".") else [segment]
    variants: list[str] = []
    for base in base_names:
        for prefix in ("", "private_", "readonly_", "empty_", "executable_"):
            name = f"{prefix}{base}"
            variants.append(name)
            if is_last:
                variants.append(f"{name}.tmpl")
    return dedupe(variants)


def _fallback_chezmoi_source(root: Path, rel_target: str) -> Path | None:
    """无 chezmoi CLI 或测试目录时，在 root 下按 chezmoi 命名规则匹配源文件。"""
    parts = Path(rel_target).parts
    candidates: list[Path] = [root]
    for idx, seg in enumerate(parts):
        is_last = idx == len(parts) - 1
        next_candidates: list[Path] = []
        for parent in candidates:
            for variant in _chezmoi_segment_variants(seg, is_last):
                probe = parent / variant
                if probe.exists():
                    next_candidates.append(probe)
        if not next_candidates:
            return None
        candidates = next_candidates
    return candidates[0]


def _default_chezmoi_source_path(root: Path, rel_target: str, is_template: bool = True) -> Path:
    """当目标文件尚未存在于 chezmoi 源目录时，推算默认的新建源路径。"""
    parts = list(Path(rel_target).parts)
    mapped = [f"dot_{p[1:]}" if p.startswith(".") else p for p in parts]
    if is_template and not mapped[-1].endswith(".tmpl"):
        mapped[-1] = f"{mapped[-1]}.tmpl"
    return root.joinpath(*mapped)


class PathResolver:
    """将标准 Home 相对目标路径（如 .claude/settings.json）解析为实际读写路径。"""

    def __init__(
        self,
        root: Path,
        mode: str = "chezmoi",
        home: Path | None = None,
        allow_create: bool = False,
    ) -> None:
        self.root = root.resolve()
        self.mode = mode
        self.home = (home or Path.home()).resolve()
        self.allow_create = allow_create
        self._cache: dict[str, Path] = {}

    def _query_chezmoi_cli(self, target: Path) -> Path | None:
        chezmoi_bin = shutil.which("chezmoi")
        if not chezmoi_bin:
            return None
        try:
            proc = subprocess.run(  # nosec B603
                [chezmoi_bin, "source-path", str(target)],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        resolved = Path(proc.stdout.strip())
        if resolved.is_relative_to(self.root):
            return resolved
        return None

    def resolve(self, rel_target: str, *, default_template: bool = True) -> Path:
        """解析 Home 相对目标路径到实际文件（chezmoi 源文件或 direct 目标文件）。

        chezmoi 模式下若源目录里找不到对应文件，默认不做猜测（返回推算路径但标记未落盘，
        由调用方决定是否创建）；只有 allow_create 为真时才按 chezmoi 命名规则新建。
        """
        if rel_target in self._cache:
            return self._cache[rel_target]

        if self.mode == "direct":
            resolved = self.home / rel_target
            self._cache[rel_target] = resolved
            return resolved

        target = self.home / rel_target
        # 先走根目录内的命名匹配：结果与 chezmoi CLI 一致但无需起子进程。
        found = _fallback_chezmoi_source(self.root, rel_target) or self._query_chezmoi_cli(target)
        resolved = found or _default_chezmoi_source_path(self.root, rel_target, is_template=default_template)
        self._cache[rel_target] = resolved
        return resolved

    def display_path(self, path: Path) -> str:
        """返回用于日志与错误提示的相对路径。"""
        base = self.home if self.mode == "direct" else self.root
        return str(path.relative_to(base)) if path.is_relative_to(base) else str(path)


class AgentAdapter(ABC):
    """单个 Agent 配置同步适配器接口。"""

    name: AgentName
    targets: tuple[AgentConfigTarget, ...]
    non_template_targets: frozenset[AgentConfigTarget] = frozenset()

    def resolve_targets(self, resolver: PathResolver) -> list[tuple[AgentConfigTarget, Path]]:
        """解析该 Agent 会更新的所有配置目标及其实际文件路径。"""
        return [
            (target, resolver.resolve(str(target), default_template=target not in self.non_template_targets))
            for target in self.targets
        ]

    @abstractmethod
    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        """将统一配置同步到该 Agent 的配置文件，返回发生变更的相对路径列表。"""

    @abstractmethod
    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        """从该 Agent 现有配置中提取权限，用于 merge 反向并集。"""

    @abstractmethod
    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        """校验该 Agent 配置语法及与统一配置的一致性，返回可读错误列表（不抛未捕获异常）。"""
