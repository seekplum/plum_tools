"""JSONC（带注释与尾随逗号的 JSON）无损解析、按基准重排与序列化。

VS Code 的 settings.json、keybindings.json、snippets/*.json 属于 JSONC：
允许 `//`、`/* */` 注释与尾随逗号，严格 `json.loads` 无法解析。
重排时需保留注释、空行与原始缩进，因此这里不用 `json.loads` + `json.dumps`，
而是解析为保存原始文本片段（trivia）的节点树，只调整成员（key）的先后顺序。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace

_TRIVIA_CHARS = " \t\r\n"
_INLINE_CHARS = " \t"
_LITERAL_STOP_CHARS = frozenset(",]} \t\r\n")
_LITERALS = frozenset({"true", "false", "null"})
_NUMBER_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")


@dataclass(frozen=True)
class _Scalar:
    """标量，保存原始文本以还原字面量写法。"""

    raw: str


@dataclass(frozen=True)
class _ArrayItem:
    """数组元素及其缩进、尾随内容；数组元素顺序不参与重排。"""

    leading: str
    value: _Node
    gap: str
    comma: str
    trailing: str


@dataclass(frozen=True)
class _Array:
    """数组；prefix 为 `[` 所在行的剩余内容，suffix 为 `]` 之前的内容。"""

    prefix: str
    items: tuple[_ArrayItem, ...]
    suffix: str


@dataclass(frozen=True)
class _ObjectEntry:
    """对象成员；逗号不保存，重排后按所在位置统一补齐或去掉。"""

    leading: str
    key_raw: str
    key: str
    colon: str
    value: _Node
    gap: str
    trailing: str


@dataclass(frozen=True)
class _Object:
    """对象；prefix 为 `{` 所在行的剩余内容，suffix 为末成员之后、`}` 之前的内容。"""

    prefix: str
    entries: tuple[_ObjectEntry, ...]
    suffix: str
    trailing_comma: bool


@dataclass(frozen=True)
class _Document:
    """文档根，保留根值前后的文本。"""

    leading: str
    value: _Node
    trailing: str


_Node = _Scalar | _Array | _Object


def _split_opening(trivia: str) -> tuple[str, str]:
    """拆出留在容器顶部的文本与附着在首个成员上的前导文本。

    `{`/`[` 所在行的剩余内容始终留在顶部；其后若出现空行，则空行及之前的内容
    视为头部注释，否则整段随首个成员移动（与 TOML/INI 的处理保持一致）。
    """
    newline = trivia.find("\n")
    if newline == -1:
        return "", trivia
    head, rest = trivia[: newline + 1], trivia[newline + 1 :]
    lines = rest.splitlines(keepends=True)
    last_blank = -1
    for idx, line in enumerate(lines):
        if not line.strip() and line.endswith("\n"):
            last_blank = idx
    if last_blank == -1:
        return head, rest
    return head + "".join(lines[: last_blank + 1]), "".join(lines[last_blank + 1 :])


def _split_line_end(trivia: str) -> tuple[str, str]:
    """在首个块注释之外的换行处切分 trivia。

    前段属于当前成员所在行（含行尾注释与换行），后段作为下一成员的前导文本；
    整段无换行时全部属于当前成员所在行。
    """
    idx = 0
    length = len(trivia)
    while idx < length:
        if trivia.startswith("/*", idx):
            end = trivia.find("*/", idx + 2)
            if end == -1:
                return trivia, ""
            idx = end + 2
            continue
        if trivia[idx] == "\n":
            return trivia[: idx + 1], trivia[idx + 1 :]
        idx += 1
    return trivia, ""


class _Parser:
    """JSONC 解析器，识别结构并保留原始文本片段。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.index = 0

    def skip_trivia(self) -> str:
        """消费空白与注释，返回被消费的原始文本。"""
        start = self.index
        text, length = self.text, len(self.text)
        while self.index < length:
            char = text[self.index]
            if char in _TRIVIA_CHARS:
                self.index += 1
            elif text.startswith("//", self.index):
                newline = text.find("\n", self.index)
                self.index = length if newline == -1 else newline
            elif text.startswith("/*", self.index):
                end = text.find("*/", self.index + 2)
                if end == -1:
                    raise ValueError(f"JSONC 块注释未闭合（位置 {self.index}）")
                self.index = end + 2
            else:
                break
        return text[start : self.index]

    def consume_inline(self) -> str:
        """消费值与逗号之间的行内空白，不跨行。"""
        start = self.index
        while self.index < len(self.text) and self.text[self.index] in _INLINE_CHARS:
            self.index += 1
        return self.text[start : self.index]

    def parse_document(self) -> _Document:
        """解析整个文档，要求解析结束后不残留其他内容。"""
        leading = self.skip_trivia()
        if self.index >= len(self.text):
            raise ValueError("JSONC 内容为空")
        value = self._parse_value()
        trailing = self.skip_trivia()
        if self.index != len(self.text):
            raise ValueError(f"JSONC 存在无法解析的内容（位置 {self.index}）")
        return _Document(leading=leading, value=value, trailing=trailing)

    def _parse_value(self) -> _Node:
        if self.index >= len(self.text):
            raise ValueError("JSONC 意外结束")
        char = self.text[self.index]
        if char == "{":
            return self._parse_object()
        if char == "[":
            return self._parse_array()
        if char == '"':
            return _Scalar(self._parse_string())
        return _Scalar(self._parse_literal())

    def _parse_string(self) -> str:
        text, length = self.text, len(self.text)
        start = self.index
        if text[self.index] != '"':
            raise ValueError(f"JSONC 期望字符串（位置 {self.index}）")
        self.index += 1
        while self.index < length:
            char = text[self.index]
            if char == "\\":
                self.index += 2
            elif char == '"':
                self.index += 1
                return text[start : self.index]
            else:
                self.index += 1
        raise ValueError(f"JSONC 字符串未闭合（位置 {start}）")

    def _parse_literal(self) -> str:
        start = self.index
        while self.index < len(self.text) and self.text[self.index] not in _LITERAL_STOP_CHARS:
            self.index += 1
        raw = self.text[start : self.index]
        if raw not in _LITERALS and not _NUMBER_RE.fullmatch(raw):
            raise ValueError(f"JSONC 无法解析值（位置 {start}）")
        return raw

    def _parse_array(self) -> _Array:
        self.index += 1
        prefix, pending = _split_opening(self.skip_trivia())
        items: list[_ArrayItem] = []
        while True:
            if self.index >= len(self.text):
                raise ValueError("JSONC 数组未闭合")
            if self.text[self.index] == "]":
                self.index += 1
                return _Array(prefix=prefix, items=tuple(items), suffix=pending)
            leading = pending
            value = self._parse_value()
            gap = self.consume_inline()
            comma = ""
            if self.text[self.index : self.index + 1] == ",":
                comma = ","
                self.index += 1
            trailing, pending = _split_line_end(self.skip_trivia())
            items.append(_ArrayItem(leading, value, gap, comma, trailing))

    def _parse_object(self) -> _Object:
        self.index += 1
        prefix, pending = _split_opening(self.skip_trivia())
        entries: list[_ObjectEntry] = []
        trailing_comma = False
        while True:
            if self.index >= len(self.text):
                raise ValueError("JSONC 对象未闭合")
            if self.text[self.index] == "}":
                self.index += 1
                return _Object(prefix, tuple(entries), pending, trailing_comma)
            if self.text[self.index] != '"':
                raise ValueError(f"JSONC 对象的 key 必须是字符串（位置 {self.index}）")
            leading = pending
            key_raw = self._parse_string()
            gap_before_colon = self.skip_trivia()
            if self.text[self.index : self.index + 1] != ":":
                raise ValueError(f"JSONC 缺少冒号（位置 {self.index}）")
            self.index += 1
            colon = f"{gap_before_colon}:{self.skip_trivia()}"
            value = self._parse_value()
            gap = self.consume_inline()
            trailing_comma = self.text[self.index : self.index + 1] == ","
            if trailing_comma:
                self.index += 1
            trailing, pending = _split_line_end(self.skip_trivia())
            entries.append(_ObjectEntry(leading, key_raw, json.loads(key_raw), colon, value, gap, trailing))


def _render(node: _Node) -> str:
    if isinstance(node, _Scalar):
        return node.raw
    if isinstance(node, _Array):
        body = "".join(
            f"{item.leading}{_render(item.value)}{item.gap}{item.comma}{item.trailing}" for item in node.items
        )
        return f"[{node.prefix}{body}{node.suffix}]"

    last_index = len(node.entries) - 1
    body = "".join(
        f"{entry.leading}{entry.key_raw}{entry.colon}{_render(entry.value)}{entry.gap}"
        f"{',' if idx < last_index or node.trailing_comma else ''}{entry.trailing}"
        for idx, entry in enumerate(node.entries)
    )
    return f"{{{node.prefix}{body}{node.suffix}}}"


def _reorder_object(target: _Object, template: _Object) -> _Object:
    """按 template 的成员顺序重排 target，重复 key 保持原有相对顺序。"""
    grouped: dict[str, list[_ObjectEntry]] = {}
    target_order: list[str] = []
    for entry in target.entries:
        if entry.key not in grouped:
            grouped[entry.key] = []
            target_order.append(entry.key)
        grouped[entry.key].append(entry)

    template_entries: dict[str, _ObjectEntry] = {}
    for entry in template.entries:
        template_entries.setdefault(entry.key, entry)

    ordered_keys = [key for key in template_entries if key in grouped]
    ordered_keys.extend(key for key in target_order if key not in template_entries)

    entries: list[_ObjectEntry] = []
    for key in ordered_keys:
        template_entry = template_entries.get(key)
        for entry in grouped[key]:
            value = _reorder_node(entry.value, template_entry.value) if template_entry else entry.value
            entries.append(replace(entry, value=value))
    return replace(target, entries=tuple(entries))


def _reorder_node(target: _Node, template: _Node) -> _Node:
    if isinstance(target, _Object) and isinstance(template, _Object):
        return _reorder_object(target, template)
    if isinstance(target, _Array) and isinstance(template, _Array):
        items = tuple(
            (
                replace(item, value=_reorder_node(item.value, template.items[idx].value))
                if idx < len(template.items)
                else item
            )
            for idx, item in enumerate(target.items)
        )
        return replace(target, items=items)
    return target


def parse_jsonc(text: str) -> _Document:
    """解析 JSONC 文本为保留原始格式片段的节点树。"""
    return _Parser(text).parse_document()


def render_jsonc(document: _Document) -> str:
    """将 JSONC 节点树还原为文本。"""
    return f"{document.leading}{_render(document.value)}{document.trailing}"


def reorder_jsonc(target_text: str, template_text: str) -> str:
    """按 template 的成员顺序无损重排 target，保留注释、空行与原始缩进。"""
    target_document = parse_jsonc(target_text)
    template_document = parse_jsonc(template_text)
    reordered = replace(
        target_document,
        value=_reorder_node(target_document.value, template_document.value),
    )
    return render_jsonc(reordered)
