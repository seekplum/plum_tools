"""多格式配置文件识别、递归 key 重排与无损序列化。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomlkit
import yaml
from tomlkit.container import Container, OutOfOrderTableProxy
from tomlkit.items import AoT, Array, Comment, InlineTable, Item, Key, Null, Table, Whitespace

from plum_tools._porder.constants import (
    DEFAULT_JSON_INDENT,
    EXTENSION_FORMAT_MAP,
    SPECIAL_NAME_FORMAT_MAP,
    STRIPPABLE_SUFFIXES,
    ConfigFormat,
)
from plum_tools._porder.jsonc import reorder_jsonc

_INI_SECTION_RE = re.compile(r"^\s*\[(.+?)\]\s*(?:[#;].*)?$")
_INI_KV_RE = re.compile(r"^\s*([^=:\s][^=:]*?)\s*[=:]")
_ENV_KV_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*[=:]")
_JSON_INDENT_RE = re.compile(r'^([ \t]+)"')


def strip_template_suffixes(filepath: Path) -> Path:
    """递归剥离末尾的模板/备份后缀（如 .tmpl、.bak、.example），返回真实配置路径名。"""
    current = filepath
    while current.suffix.lower() in STRIPPABLE_SUFFIXES and current.stem:
        current = current.with_name(current.stem)
    return current


def detect_format(filepath: Path, explicit_format: str | None = None) -> ConfigFormat | None:
    """识别配置文件格式；显式指定时优先使用指定值。"""
    if explicit_format:
        return ConfigFormat(explicit_format.lower())

    stripped = strip_template_suffixes(filepath)
    name_lower = stripped.name.lower()

    if name_lower in SPECIAL_NAME_FORMAT_MAP:
        return SPECIAL_NAME_FORMAT_MAP[name_lower]

    if name_lower.startswith((".env.", "dot_env.")):
        return ConfigFormat.ENV

    suffix_lower = stripped.suffix.lower()
    if suffix_lower in EXTENSION_FORMAT_MAP:
        return EXTENSION_FORMAT_MAP[suffix_lower]

    return None


def detect_json_indent(text: str) -> int | str | None:
    """从 JSON 文本中探测首层缩进（空格数或制表符），无法探测时返回 None。"""
    for line in text.splitlines():
        match = _JSON_INDENT_RE.match(line)
        if not match:
            continue
        indent_str = match.group(1)
        if indent_str.startswith("\t"):
            return "\t"
        return len(indent_str)
    return None


def _reorder_plain_dict(target: dict[Any, Any], template: dict[Any, Any]) -> dict[Any, Any]:
    reordered: dict[Any, Any] = {}
    for key, tmpl_val in template.items():
        if key in target:
            reordered[key] = reorder_by_template(target[key], tmpl_val)
    for key, targ_val in target.items():
        if key not in reordered:
            reordered[key] = targ_val
    return reordered


_BodyItem = tuple[Key | None, Item]
_BodyChunk = list[_BodyItem]


def _split_container_entries(
    body: list[_BodyItem],
) -> tuple[list[_BodyItem], list[tuple[str, _BodyChunk]], list[_BodyItem]]:
    """将 tomlkit Container.body 拆分为头部 trivia、按 key 分组的条目列表以及尾部 trivia。"""
    header: list[tuple[Key | None, Item]] = []
    entries: list[tuple[str, list[tuple[Key | None, Item]]]] = []
    pending: list[tuple[Key | None, Item]] = []
    seen_key = False

    for key, item in body:
        if key is None:
            pending.append((None, item))
            continue

        if not seen_key and pending:
            header, pending = _split_leading_header(pending)
        seen_key = True
        entries.append((key.key, [*pending, (key, item)]))
        pending = []

    return header, entries, pending


def _split_leading_header(
    pending: list[tuple[Key | None, Item]],
) -> tuple[list[tuple[Key | None, Item]], list[tuple[Key | None, Item]]]:
    """在首个 key 之前，若存在空行，将空行及之前内容视为文件/表头部注释，之后附着于首个 key。"""
    last_blank_idx = -1
    for idx, (_, item) in enumerate(pending):
        if isinstance(item, Whitespace) and "\n" in item.s:
            last_blank_idx = idx
    if last_blank_idx == -1:
        # 没有任何空行时，紧贴首个 key 的注释随首个 key 一起移动；若只有纯空白则留在头部
        if all(not isinstance(item, Comment) for _, item in pending):
            return pending, []
        return [], pending
    return pending[: last_blank_idx + 1], pending[last_blank_idx + 1 :]


def _append_container_chunk(
    container: Container,
    chunk: _BodyChunk,
    template: dict[Any, Any],
    key_name: str,
) -> None:
    for raw_key, raw_item in chunk[:-1]:
        container.append(raw_key, raw_item)
    entry_key, entry_item = chunk[-1]
    reordered_item = reorder_by_template(entry_item, template[key_name]) if key_name in template else entry_item
    container.append(entry_key, reordered_item)


def _reorder_toml_container(target_container: Container, template: dict[Any, Any]) -> Container:
    """无损重排 tomlkit Container，保留注释、空行与原始项类型。"""
    header, entries, trailing = _split_container_entries(list(target_container.body))

    grouped: dict[str, list[_BodyChunk]] = {}
    for key_name, chunk in entries:
        grouped.setdefault(key_name, []).append(chunk)

    ordered_keys = [k for k in template if k in grouped]
    ordered_keys.extend(k for k in grouped if k not in template)

    new_container = Container()
    for raw_key, raw_item in header:
        new_container.append(raw_key, raw_item)

    for key_name in ordered_keys:
        for chunk in grouped[key_name]:
            _append_container_chunk(new_container, chunk, template, key_name)

    for raw_key, raw_item in trailing:
        new_container.append(raw_key, raw_item)

    return new_container


def _reorder_toml_inline_table(target: InlineTable, template: dict[Any, Any]) -> InlineTable:
    reordered = tomlkit.inline_table()
    reordered.trivia.indent = target.trivia.indent
    reordered.trivia.comment_ws = target.trivia.comment_ws
    reordered.trivia.comment = target.trivia.comment
    reordered.trivia.trail = target.trivia.trail

    for key, tmpl_val in template.items():
        if key in target:
            reordered_val = reorder_by_template(target[key], tmpl_val)
            if isinstance(reordered_val, Array):
                reordered_val.multiline(False)
            reordered[key] = reordered_val
    for key, targ_val in target.items():
        if key not in reordered:
            reordered[key] = targ_val
    return reordered


def _reorder_toml_array(target: Array, template: list[Any]) -> Array:
    """重排 tomlkit Array 元素并统一输出为每行一个元素。"""
    items: list[Item] = []
    value_idx = 0
    for group in target._value:  # pylint: disable=protected-access
        if group.indent is not None:
            items.append(group.indent)
        if group.value is not None and not isinstance(group.value, Null):
            value = group.value
            if value_idx < len(template):
                value = reorder_by_template(value, template[value_idx])
            items.append(value if isinstance(value, Item) else tomlkit.item(value))
            value_idx += 1
        if group.comma is not None:
            items.append(group.comma)
        if group.comment is not None:
            items.append(group.comment)
    return Array(items, target.trivia, multiline=True)


def _reorder_toml_table(target: Table, template: dict[Any, Any]) -> Table:
    new_container = _reorder_toml_container(target.value, template)
    return Table(
        new_container,
        target.trivia,
        target.is_aot_element(),
        is_super_table=target.is_super_table(),
        name=target.name,
        display_name=target.display_name,
    )


def _reorder_toml_aot(target: AoT, template: list[Any]) -> AoT:
    new_aot = AoT([], parsed=True)
    for idx, table in enumerate(target.body):
        if idx < len(template) and isinstance(template[idx], dict):
            new_aot.append(_reorder_toml_table(table, template[idx]))
        else:
            new_aot.append(table)
    return new_aot


def _reorder_toml_document(target: tomlkit.TOMLDocument, template: dict[Any, Any]) -> tomlkit.TOMLDocument:
    new_doc = tomlkit.TOMLDocument()
    reordered = _reorder_toml_container(target, template)
    for raw_key, raw_item in reordered.body:
        new_doc.append(raw_key, raw_item)
    return new_doc


def _reorder_dict_like(target: Any, template: dict[Any, Any]) -> Any:
    if isinstance(target, tomlkit.TOMLDocument):
        return _reorder_toml_document(target, template)
    if isinstance(target, InlineTable):
        return _reorder_toml_inline_table(target, template)
    if isinstance(target, Table):
        return _reorder_toml_table(target, template)
    if isinstance(target, OutOfOrderTableProxy):
        return _reorder_plain_dict(dict(target), template)
    return _reorder_plain_dict(target, template)


def reorder_by_template(target: Any, template: Any) -> Any:
    """递归按照 template 的字典 key 顺序重排 target。"""
    if isinstance(target, dict) and isinstance(template, dict):
        return _reorder_dict_like(target, template)

    if isinstance(target, AoT) and isinstance(template, list):
        return _reorder_toml_aot(target, template)

    if isinstance(target, Array) and isinstance(template, list):
        return _reorder_toml_array(target, template)

    if isinstance(target, list) and isinstance(template, list):
        return [
            reorder_by_template(item, template[idx]) if idx < len(template) else item for idx, item in enumerate(target)
        ]

    return target


# --- INI / CFG / CONF 行级无损解析与重排 ---


@dataclass
class _KeyValueBlock:
    key: str
    lines: list[str]


@dataclass
class _IniSection:
    name: str | None
    header_lines: list[str] = field(default_factory=list)
    leading_lines: list[str] = field(default_factory=list)
    entries: list[_KeyValueBlock] = field(default_factory=list)
    trailing_lines: list[str] = field(default_factory=list)


def _parse_kv_entries(
    lines: list[str],
    kv_pattern: re.Pattern[str],
    allow_indented_continuation: bool = False,
) -> tuple[list[str], list[_KeyValueBlock], list[str]]:
    """解析键值行列表，保留顶部注释、每条键值的紧邻前导注释与尾部空行。"""
    leading: list[str] = []
    entries: list[_KeyValueBlock] = []
    pending: list[str] = []
    seen_entry = False

    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        match = kv_pattern.match(line)
        if match:
            key = match.group(1).strip()
            if not seen_entry and pending:
                leading, pending = _split_text_leading_header(pending)
            seen_entry = True
            block_lines = [*pending, line]
            pending = []
            idx += 1
            while idx < total and _is_continuation_line(lines[idx], block_lines[-1], allow_indented_continuation):
                block_lines.append(lines[idx])
                idx += 1
            entries.append(_KeyValueBlock(key=key, lines=block_lines))
        else:
            pending.append(line)
            idx += 1

    if not seen_entry:
        return pending, [], []
    return leading, entries, pending


def _is_continuation_line(next_line: str, prev_line: str, allow_indented: bool) -> bool:
    if prev_line.rstrip("\r\n").endswith("\\"):
        return True
    if allow_indented and next_line[:1] in (" ", "\t") and next_line.strip():
        return True
    return False


def _split_text_leading_header(pending: list[str]) -> tuple[list[str], list[str]]:
    """拆分文本行中的头部注释与附着在首条键值上的前导注释。"""
    last_blank_idx = -1
    for idx, line in enumerate(pending):
        if not line.strip():
            last_blank_idx = idx
    if last_blank_idx == -1:
        if all(not line.strip() for line in pending):
            return pending, []
        return [], pending
    return pending[: last_blank_idx + 1], pending[last_blank_idx + 1 :]


def _reorder_kv_blocks(target_entries: list[_KeyValueBlock], template_keys: list[str]) -> list[_KeyValueBlock]:
    grouped: dict[str, list[_KeyValueBlock]] = {}
    target_order: list[str] = []
    for entry in target_entries:
        if entry.key not in grouped:
            grouped[entry.key] = []
            target_order.append(entry.key)
        grouped[entry.key].append(entry)

    result: list[_KeyValueBlock] = []
    seen: set[str] = set()
    for key in template_keys:
        if key in grouped and key not in seen:
            result.extend(grouped[key])
            seen.add(key)
    for key in target_order:
        if key not in seen:
            result.extend(grouped[key])
            seen.add(key)
    return result


def _parse_ini_document(text: str) -> list[_IniSection]:
    """将 INI/CFG/CONF 文本拆分为若干 section（包含无 section 的顶层块）。"""
    raw_sections: list[tuple[str | None, list[str], list[str]]] = []
    current_name: str | None = None
    current_header: list[str] = []
    current_body: list[str] = []

    for line in text.splitlines(keepends=True):
        sec_match = _INI_SECTION_RE.match(line)
        if sec_match:
            if current_name is not None or current_body:
                raw_sections.append((current_name, current_header, current_body))
            current_name = sec_match.group(1).strip()
            current_header = [line]
            current_body = []
        else:
            current_body.append(line)

    if current_name is not None or current_body:
        raw_sections.append((current_name, current_header, current_body))

    sections: list[_IniSection] = []
    for name, header_lines, body_lines in raw_sections:
        leading, entries, trailing = _parse_kv_entries(body_lines, _INI_KV_RE, allow_indented_continuation=True)
        sections.append(_IniSection(name, header_lines, leading, entries, trailing))
    return sections


def _order_ini_section_names(
    tmpl_sections: list[_IniSection],
    targ_grouped: dict[str | None, list[_IniSection]],
) -> list[str | None]:
    """计算 INI section 输出顺序：顶层置前，其余按模板顺序再追加新增 section。"""
    ordered: list[str | None] = [None] if None in targ_grouped else []
    for sec in tmpl_sections:
        if sec.name is not None and sec.name in targ_grouped and sec.name not in ordered:
            ordered.append(sec.name)
    for name in targ_grouped:
        if name not in ordered:
            ordered.append(name)
    return ordered


def _reorder_ini(target_text: str, template_text: str) -> str:
    tmpl_sections = _parse_ini_document(template_text)
    targ_sections = _parse_ini_document(target_text)

    tmpl_key_map: dict[str | None, list[str]] = {}
    for sec in tmpl_sections:
        tmpl_key_map.setdefault(sec.name, []).extend(entry.key for entry in sec.entries)

    targ_grouped: dict[str | None, list[_IniSection]] = {}
    for sec in targ_sections:
        targ_grouped.setdefault(sec.name, []).append(sec)

    output_lines: list[str] = []
    for name in _order_ini_section_names(tmpl_sections, targ_grouped):
        tmpl_keys = tmpl_key_map.get(name, [])
        for sec in targ_grouped[name]:
            reordered_entries = _reorder_kv_blocks(sec.entries, tmpl_keys)
            output_lines.extend(sec.header_lines)
            output_lines.extend(sec.leading_lines)
            for entry in reordered_entries:
                output_lines.extend(entry.lines)
            output_lines.extend(sec.trailing_lines)
    return "".join(output_lines)


def _reorder_env(target_text: str, template_text: str) -> str:
    _, tmpl_entries, _ = _parse_kv_entries(template_text.splitlines(keepends=True), _ENV_KV_RE)
    leading, targ_entries, trailing = _parse_kv_entries(target_text.splitlines(keepends=True), _ENV_KV_RE)
    tmpl_keys = [entry.key for entry in tmpl_entries]
    reordered = _reorder_kv_blocks(targ_entries, tmpl_keys)

    output_lines: list[str] = [*leading]
    for entry in reordered:
        output_lines.extend(entry.lines)
    output_lines.extend(trailing)
    return "".join(output_lines)


def _reorder_json(target_text: str, template_text: str, indent: int | None = None) -> str:
    try:
        tmpl_data = json.loads(template_text)
        targ_data = json.loads(target_text)
    except ValueError:
        # JSONC（VS Code settings.json 等）走无损重排，保留注释与原始缩进，故不适用 --indent。
        return reorder_jsonc(target_text, template_text)

    sorted_data = reorder_by_template(targ_data, tmpl_data)
    effective_indent: int | str = (
        indent
        if indent is not None
        else (detect_json_indent(target_text) or detect_json_indent(template_text) or DEFAULT_JSON_INDENT)
    )
    rendered = json.dumps(sorted_data, indent=effective_indent, ensure_ascii=False)
    trailing_newline = "\n" if (not target_text or target_text.endswith("\n")) else ""
    return rendered + trailing_newline


def _parse_jsonl_values(text: str) -> list[Any]:
    """逐行解析 JSONL，跳过空行；解析失败的行不参与模板合并。"""
    values: list[Any] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            values.append(json.loads(stripped))
        except ValueError:
            continue
    return values


def _merge_jsonl_template(values: list[Any]) -> Any:
    """递归合并多行 JSON 值的键序/结构，作为 JSONL 行级重排的模板。"""
    if not values:
        return None
    if all(isinstance(value, dict) for value in values):
        collected: dict[Any, list[Any]] = {}
        order: list[Any] = []
        for value in values:
            for key, item in value.items():
                if key not in collected:
                    collected[key] = []
                    order.append(key)
                collected[key].append(item)
        return {key: _merge_jsonl_template(collected[key]) for key in order}
    if all(isinstance(value, list) for value in values):
        max_len = max(len(value) for value in values)
        return [_merge_jsonl_template([value[idx] for value in values if idx < len(value)]) for idx in range(max_len)]
    return values[0]


def _reorder_jsonl_line(line: str, template: Any) -> str:
    """重排单行 JSON 对象；非对象或解析失败时原样返回。"""
    stripped = line.strip()
    if not stripped:
        return line
    try:
        value = json.loads(stripped)
    except ValueError:
        return line
    if not isinstance(value, dict):
        return line
    reordered = reorder_by_template(value, template)
    separators = (",", ":") if '": ' not in stripped else None
    rendered = json.dumps(reordered, ensure_ascii=False, separators=separators)
    ending = "\r" if line.endswith("\r") else ""
    return rendered + ending


def _reorder_jsonl(target_text: str, template_text: str) -> str:
    template = _merge_jsonl_template(_parse_jsonl_values(template_text))
    return "\n".join(_reorder_jsonl_line(line, template) for line in target_text.split("\n"))


def _reorder_toml(target_text: str, template_text: str) -> str:
    tmpl_data = tomlkit.parse(template_text)
    targ_data = tomlkit.parse(target_text)
    sorted_data = reorder_by_template(targ_data, tmpl_data)
    return tomlkit.dumps(sorted_data)


def _reorder_yaml(target_text: str, template_text: str) -> str:
    tmpl_docs = list(yaml.safe_load_all(template_text))
    targ_docs = list(yaml.safe_load_all(target_text))
    if not targ_docs or all(doc is None for doc in targ_docs):
        return target_text

    reordered_docs = [
        reorder_by_template(doc, tmpl_docs[idx]) if idx < len(tmpl_docs) else doc for idx, doc in enumerate(targ_docs)
    ]
    if len(reordered_docs) == 1:
        return str(
            yaml.safe_dump(
                reordered_docs[0],
                sort_keys=False,
                allow_unicode=True,
                default_flow_style=False,
                width=120,
            )
        )
    return str(
        yaml.safe_dump_all(
            reordered_docs,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=120,
        )
    )


def process_content(
    target_text: str,
    template_text: str,
    config_format: ConfigFormat,
    *,
    json_indent: int | None = None,
) -> str:
    """根据配置格式执行解析、按基准 key 顺序重排与序列化。"""
    if config_format == ConfigFormat.JSON:
        return _reorder_json(target_text, template_text, indent=json_indent)
    if config_format == ConfigFormat.JSONL:
        return _reorder_jsonl(target_text, template_text)
    if config_format == ConfigFormat.TOML:
        return _reorder_toml(target_text, template_text)
    if config_format == ConfigFormat.YAML:
        return _reorder_yaml(target_text, template_text)
    if config_format == ConfigFormat.INI:
        return _reorder_ini(target_text, template_text)
    if config_format == ConfigFormat.ENV:
        return _reorder_env(target_text, template_text)
    raise ValueError(f"不支持的配置文件格式: {config_format}")
