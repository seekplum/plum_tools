"""测试 _porder 多格式识别与递归重排核心逻辑。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomlkit

from plum_tools._porder.constants import ConfigFormat
from plum_tools._porder.formats import detect_format, detect_json_indent, process_content


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("settings.json", ConfigFormat.JSON),
        ("dot_claude/private_settings.json.tmpl", ConfigFormat.JSON),
        ("history.jsonl", ConfigFormat.JSONL),
        ("dot_gemini/antigravity-cli/private_history.jsonl.tmpl", ConfigFormat.JSONL),
        ("config.toml.bak", ConfigFormat.TOML),
        ("pyproject.toml.example.tmpl", ConfigFormat.TOML),
        ("docker-compose.yml", ConfigFormat.YAML),
        ("app.yaml.j2", ConfigFormat.YAML),
        ("setup.cfg", ConfigFormat.INI),
        ("my.cnf.sample", ConfigFormat.INI),
        ("dot_gitconfig.tmpl", ConfigFormat.INI),
        (".gitconfig", ConfigFormat.INI),
        (".env", ConfigFormat.ENV),
        (".env.local.tmpl", ConfigFormat.ENV),
        ("dot_env.production.tmpl", ConfigFormat.ENV),
        ("application.properties", ConfigFormat.ENV),
        ("README.md", None),
    ],
)
def test_detect_format(filename: str, expected: ConfigFormat | None) -> None:
    assert detect_format(Path(filename)) == expected


def test_detect_format_explicit_override() -> None:
    assert detect_format(Path("custom.txt"), explicit_format="json") == ConfigFormat.JSON


def test_detect_json_indent() -> None:
    assert detect_json_indent('{\n    "a": 1\n}\n') == 4
    assert detect_json_indent('{\n\t"a": 1\n}\n') == "\t"
    assert detect_json_indent('{"a": 1}') is None


def test_process_json_recursive_and_preserve_indent() -> None:
    template = (
        '{\n    "b": {\n        "y": 1,\n        "x": 2\n    },\n    "a": [\n        {"k2": 1, "k1": 2}\n    ]\n}\n'
    )
    target = (
        '{\n    "a": [\n        {"k1": 20, "k2": 10, "k3": 30}\n    ],\n'
        '    "c": "new",\n    "b": {\n        "x": 20,\n        "z": 30,\n        "y": 10\n    }\n}\n'
    )

    result = process_content(target, template, ConfigFormat.JSON)
    parsed = json.loads(result)
    assert list(parsed.keys()) == ["b", "a", "c"]
    assert list(parsed["b"].keys()) == ["y", "x", "z"]
    assert list(parsed["a"][0].keys()) == ["k2", "k1", "k3"]
    assert '\n    "b": {' in result
    assert result.endswith("\n")


def test_process_jsonl_reorders_each_line_by_merged_template() -> None:
    template = (
        '{"ts": 1, "role": "user", "content": {"text": "a", "meta": {"m1": 1, "m2": 2}}}\n'
        '{"ts": 2, "role": "assistant", "extra": true}\n'
    )
    target = (
        '{"content": {"meta": {"m2": 20, "m1": 10}, "text": "b"}, "role": "user", "ts": 3}\n'
        '{"extra": false, "role": "assistant", "ts": 4}\n'
    )

    result = process_content(target, template, ConfigFormat.JSONL)
    lines = result.splitlines()
    first = json.loads(lines[0])
    assert list(first.keys()) == ["ts", "role", "content"]
    assert list(first["content"].keys()) == ["text", "meta"]
    assert list(first["content"]["meta"].keys()) == ["m1", "m2"]
    second = json.loads(lines[1])
    assert list(second.keys())[:2] == ["ts", "role"]
    assert second["extra"] is False


def test_process_jsonl_preserves_non_object_and_invalid_lines() -> None:
    template = '{"b": 1, "a": 2}\n'
    target = '[1, 2, 3]\nnot json\n\n{"a": 1, "b": 2, "c": 3}\n'

    result = process_content(target, template, ConfigFormat.JSONL)
    assert result.splitlines()[0] == "[1, 2, 3]"
    assert result.splitlines()[1] == "not json"
    assert result.splitlines()[2] == ""
    assert json.loads(result.splitlines()[3]) == {"b": 2, "a": 1, "c": 3}


def test_process_jsonl_preserves_compact_and_trailing_newline() -> None:
    template = '{"b":1,"a":2}\n'
    target = '{"a":1,"b":2}\n{"b":3,"a":4}\n'

    result = process_content(target, template, ConfigFormat.JSONL)
    assert result == '{"b":2,"a":1}\n{"b":3,"a":4}\n'
    assert result.endswith("\n")


def test_process_toml_preserves_comments_and_table_order() -> None:
    template = (
        "# file header\n"
        "\n"
        'title = "demo"\n'
        'author = "alice"\n'
        "\n"
        "[server]\n"
        'host = "127.0.0.1"\n'
        "port = 8080\n"
        "\n"
        "[database]\n"
        'url = "sqlite://"\n'
    )
    target = (
        "# file header\n"
        "\n"
        'author = "bob"\n'
        'title = "demo2"\n'
        'extra = "keep"\n'
        "\n"
        "[database]\n"
        'url = "postgres://"\n'
        "\n"
        "[server]\n"
        "# port comment\n"
        "port = 9090\n"
        'host = "0.0.0.0" # inline\n'
        "tls = true\n"
    )

    result = process_content(target, template, ConfigFormat.TOML)
    assert "# file header" in result
    assert "# port comment" in result
    assert "# inline" in result
    assert result.index('title = "demo2"') < result.index('author = "bob"') < result.index('extra = "keep"')
    assert result.index("[server]") < result.index("[database]")
    assert result.index('host = "0.0.0.0"') < result.index("port = 9090") < result.index("tls = true")


def test_process_toml_inline_table_and_aot() -> None:
    template = 'point = { y = 1, x = 2 }\n\n[[items]]\nname = "a"\nid = 1\n'
    target = 'point = { x = 20, z = 30, y = 10 }\n\n[[items]]\nid = 2\nname = "b"\n'

    result = process_content(target, template, ConfigFormat.TOML)
    assert result.index("y = 10") < result.index("x = 20") < result.index("z = 30")
    assert result.index('name = "b"') < result.index("id = 2")


def test_process_toml_arrays_use_one_element_per_line() -> None:
    template = 'items = ["a", "b", "c"]\nrows = [{ a = 1, b = 2 }]\n'
    target = 'items = ["c", "a", "b"]\nrows = [{ b = 20, a = 10 }]\n'

    result = process_content(target, template, ConfigFormat.TOML)
    assert result == ('items = [\n    "c",\n    "a",\n    "b",\n]\nrows = [\n    {a = 10, b = 20},\n]\n')
    assert tomlkit.parse(result)["items"] == ["c", "a", "b"]

    # 行内表中的数组需保持单行，否则会生成非法 TOML
    inline_template = "point = { x = [1, 2], y = 2 }\n"
    inline_target = "point = { x = [2, 1], y = 3 }\n"
    inline_result = process_content(inline_target, inline_template, ConfigFormat.TOML)
    assert "point = {x = [2, 1], y = 3}\n" == inline_result
    assert tomlkit.parse(inline_result)["point"]["x"] == [2, 1]


def test_process_yaml_single_and_multi_document() -> None:
    template = "second: 2\nfirst:\n  beta: b\n  alpha: a\n"
    target = "first:\n  alpha: a2\n  gamma: g\n  beta: b2\nthird: 3\nsecond: 20\n"

    result = process_content(target, template, ConfigFormat.YAML)
    assert result.index("second: 20") < result.index("first:") < result.index("third: 3")
    assert result.index("beta: b2") < result.index("alpha: a2") < result.index("gamma: g")

    multi_tmpl = "b: 1\na: 2\n---\ny: 1\nx: 2\n"
    multi_targ = "a: 20\nb: 10\n---\nx: 20\ny: 10\n"
    multi_res = process_content(multi_targ, multi_tmpl, ConfigFormat.YAML)
    docs = multi_res.split("---")
    assert len(docs) == 2
    assert docs[0].index("b: 10") < docs[0].index("a: 20")
    assert docs[1].index("y: 10") < docs[1].index("x: 20")


def test_process_ini_preserves_comments_and_order() -> None:
    template = "[user]\nname = alice\nemail = alice@example.com\n\n[core]\neditor = vim\nautocrlf = false\n"
    target = (
        "[core]\n"
        "# crlf setting\n"
        "autocrlf = input\n"
        "editor = nvim\n"
        "\n"
        "[user]\n"
        "email = bob@example.com\n"
        "name = bob\n"
        "signingkey = ABC\n"
    )

    result = process_content(target, template, ConfigFormat.INI)
    assert "# crlf setting" in result
    assert result.index("[user]") < result.index("[core]")
    assert result.index("name = bob") < result.index("email = bob@example.com") < result.index("signingkey = ABC")
    assert result.index("editor = nvim") < result.index("autocrlf = input")


def test_process_env_preserves_header_and_entry_comments() -> None:
    template = "# Header comment\n\nAPP_ENV=prod\nDB_HOST=localhost\nDB_PORT=5432\n"
    target = "# Header comment\n\n# port comment\nDB_PORT=3306\nexport APP_ENV=dev\nEXTRA_FLAG=1\nDB_HOST=127.0.0.1\n"

    result = process_content(target, template, ConfigFormat.ENV)
    assert result.startswith("# Header comment\n\n")
    assert result.index("export APP_ENV=dev") < result.index("DB_HOST=127.0.0.1")
    assert result.index("DB_HOST=127.0.0.1") < result.index("# port comment\nDB_PORT=3306")
    assert result.index("DB_PORT=3306") < result.index("EXTRA_FLAG=1")
