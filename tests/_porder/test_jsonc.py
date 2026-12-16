"""测试 JSONC 无损解析、重排与序列化。"""

from __future__ import annotations

import pytest

from plum_tools._porder.constants import ConfigFormat
from plum_tools._porder.formats import process_content
from plum_tools._porder.jsonc import parse_jsonc, render_jsonc, reorder_jsonc


@pytest.mark.parametrize(
    "text",
    [
        "{}\n",
        '{\n  "a": 1\n}\n',
        '{\n  "a": 1,\n}\n',
        '// 头部注释\n{\n  // 成员注释\n  "a": 1, // 行内注释\n  /* 块注释 */\n  "b": [1, 2],\n}\n',
        '{"a": 1, "b": {"c": [true, false, null]}}\n',
        '{\n  "url": "https://example.com/a//b",\n  "glob": "a/*b*",\n  "quote": "he said \\"hi\\""\n}\n',
        '[\n  {"k": 1},\n  {"k": 2}\n]\n',
        '{\n  "nested": {\n    "deep": {\n      "x": 1.5e-3\n    }\n  }\n}\n',
    ],
)
def test_parse_render_round_trip(text: str) -> None:
    """解析后再渲染必须与原文逐字节一致，这是无损重排的基础。"""
    assert render_jsonc(parse_jsonc(text)) == text


@pytest.mark.parametrize(
    "text",
    [
        "",
        "// 只有注释\n",
        "{",
        '{"a" 1}',
        '{"a": }',
        '{"a": 1} extra',
        '"unterminated\n',
        '{"a": True}',
        '{"a": nil}',
        '{"a": 1.2.3}',
        '{"a": 01}',
        '{"a": undefined}',
        '{"a": /* 未闭合',
    ],
)
def test_parse_invalid_jsonc_raises(text: str) -> None:
    with pytest.raises(ValueError):
        parse_jsonc(text)


def test_reorder_preserves_comments_indent_and_trailing_comma() -> None:
    template = '{\n  // 头注释\n\n  "b": 1,\n  "a": 2,\n}\n'
    target = '{\n  // 头注释\n\n  "a": 20, // 行内注释\n  "b": 10,\n}\n'

    result = reorder_jsonc(target, template)
    assert result == '{\n  // 头注释\n\n  "b": 10,\n  "a": 20, // 行内注释\n}\n'


def test_comment_right_before_member_travels_with_that_member() -> None:
    """紧贴成员的注释视为该成员的说明，随成员一起移动（与 TOML/INI 一致）。"""
    template = '{\n  "b": 1,\n  "a": 2\n}\n'
    target = '{\n  // a 的说明\n  "a": 2,\n  "b": 1\n}\n'

    result = reorder_jsonc(target, template)
    assert result == '{\n  "b": 1,\n  // a 的说明\n  "a": 2\n}\n'


def test_reorder_moves_member_comment_with_its_key() -> None:
    template = '{\n  "b": 1,\n  "a": 2\n}\n'
    target = '{\n  // a 的说明\n  "a": 2,\n  "b": 1\n}\n'

    result = reorder_jsonc(target, template)
    assert result == '{\n  "b": 1,\n  // a 的说明\n  "a": 2\n}\n'


def test_reorder_keeps_extra_keys_in_original_order() -> None:
    template = '{\n  "b": 1,\n  "a": 2\n}\n'
    target = '{\n  "c": 3,\n  "a": 2,\n  "d": 4,\n  "b": 1\n}\n'

    result = reorder_jsonc(target, template)
    assert result.index('"b"') < result.index('"a"') < result.index('"c"') < result.index('"d"')


def test_reorder_recurses_into_nested_objects_and_arrays() -> None:
    template = '{\n  "z": {\n    "y": 1,\n    "x": 2\n  },\n  "arr": [\n    {"k2": 1, "k1": 2}\n  ]\n}\n'
    target = '{\n  "arr": [\n    {"k1": 20, "k2": 10}\n  ],\n  "z": {\n    "x": 20,\n    "y": 10\n  }\n}\n'

    result = reorder_jsonc(target, template)
    assert result.index('"z"') < result.index('"arr"')
    assert result.index('"y": 10') < result.index('"x": 20')
    assert result.index('"k2": 10') < result.index('"k1": 20')


def test_reorder_is_stable_when_already_ordered() -> None:
    text = '{\n  // 注释\n  "b": 1,\n  "a": 2,\n}\n'
    assert reorder_jsonc(text, text) == text


def test_reorder_ignores_indent_option_for_jsonc() -> None:
    """JSONC 走无损重排，不套用 --indent，避免破坏注释与原始缩进。"""
    template = '{\n\t// 头注释\n\n\t"b": 1,\n\t"a": 2\n}\n'
    target = '{\n\t// 头注释\n\n\t"a": 20,\n\t"b": 10\n}\n'

    result = process_content(target, template, ConfigFormat.JSON, json_indent=4)
    assert result == '{\n\t// 头注释\n\n\t"b": 10,\n\t"a": 20\n}\n'


def test_process_content_falls_back_to_strict_json_for_plain_json() -> None:
    template = '{\n  "b": 1,\n  "a": 2\n}\n'
    target = '{\n  "a": 20,\n  "b": 10\n}\n'

    result = process_content(target, template, ConfigFormat.JSON)
    assert result == '{\n  "b": 10,\n  "a": 20\n}\n'
