"""测试 _ide_recent 的路径规则解析与 URI/JSON 重写逻辑。"""

from __future__ import annotations

from pathlib import Path

import pytest

from plum_tools._ide_recent.models import ChangeRecord
from plum_tools._ide_recent.rewriter import (
    dedup_recent_entries,
    encode_claude_project_prefix,
    parse_path_rules,
    parse_text_rules,
    rewrite_claude_dir_name,
    rewrite_json,
    rewrite_plain_text,
    rewrite_text,
)


def test_parse_path_rules_sorts_longest_first_and_validates(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules(
        ["~/GolangProjects=~/other", "~/GolangProjects/src=~/projects", "~/PythonProjects=~/projects"],
        home=home,
    )
    assert rules[0].old_abs == str(home / "GolangProjects/src")
    assert rules[0].old_tilde == "~/GolangProjects/src"
    assert rules[0].new_tilde == "~/projects"

    with pytest.raises(ValueError, match="无效的映射格式"):
        parse_path_rules(["no-equals"], home=home)
    with pytest.raises(ValueError, match="不能为空"):
        parse_path_rules(["=~/projects"], home=home)
    with pytest.raises(ValueError, match="相同"):
        parse_path_rules(["~/projects=~/projects"], home=home)
    with pytest.raises(ValueError, match="重复"):
        parse_path_rules(["~/PythonProjects=~/a", "~/PythonProjects=~/b"], home=home)


def test_rewrite_text_handles_file_uri_tilde_and_boundaries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules(["~/PythonProjects=~/projects", "~/GolangProjects/src=~/projects"], home=home)

    # file:// URI 含空格编码
    src_uri = f"file://{home}/PythonProjects/my%20app/demo"
    assert rewrite_text(src_uri, rules) == f"file://{home}/projects/my%20app/demo"

    # 绝对路径与 ~/ 缩写路径
    assert rewrite_text(f"{home}/GolangProjects/src/a/b", rules) == f"{home}/projects/a/b"
    assert rewrite_text("~/PythonProjects/github.com/seekplum/plum_tools", rules) == (
        "~/projects/github.com/seekplum/plum_tools"
    )

    # 路径边界保护：PythonProjects2 不应被误替换
    untouched = f"file://{home}/PythonProjects2/demo"
    assert rewrite_text(untouched, rules) == untouched
    assert rewrite_text("~/PythonProjects2/demo", rules) == "~/PythonProjects2/demo"


def test_rewrite_json_and_dedup_entries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules(["~/PythonProjects=~/projects"], home=home)
    payload = {
        "entries": [
            {"folderUri": f"file://{home}/PythonProjects/repo1"},
            {"folderUri": f"file://{home}/projects/repo1"},
            {"folderUri": f"file://{home}/PythonProjects/repo2"},
        ],
        "workspaces": {
            f"file://{home}/PythonProjects/repo1": "__default__profile__",
        },
    }
    changes: list[ChangeRecord] = []
    updated = dedup_recent_entries(rewrite_json(payload, rules, changes))
    assert len(changes) == 3
    assert len(updated["entries"]) == 2
    assert updated["entries"][0]["folderUri"] == f"file://{home}/projects/repo1"
    assert updated["entries"][1]["folderUri"] == f"file://{home}/projects/repo2"
    assert f"file://{home}/projects/repo1" in updated["workspaces"]


def test_dedup_trust_uri_info(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules(["~/PythonProjects=~/projects"], home=home)
    trust_payload = {
        "uriInfo": [
            {"uri": {"scheme": "file", "path": f"{home}/PythonProjects/repo1"}, "trusted": True},
            {"uri": {"scheme": "file", "path": f"{home}/projects/repo1"}, "trusted": True},
            {"uri": {"scheme": "file", "path": f"{home}/PythonProjects/repo2"}, "trusted": True},
        ]
    }
    changes: list[ChangeRecord] = []
    updated = dedup_recent_entries(rewrite_json(trust_payload, rules, changes))
    assert len(changes) == 2
    assert len(updated["uriInfo"]) == 2
    assert updated["uriInfo"][0]["uri"]["path"] == f"{home}/projects/repo1"
    assert updated["uriInfo"][1]["uri"]["path"] == f"{home}/projects/repo2"


def test_rewrite_plain_text_and_claude_dir_name(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules(["~/PythonProjects=~/projects", "~/GolangProjects/src=~/projects"], home=home)

    text = (
        f'cwd = "{home}/PythonProjects/github.com/seekplum/plum_tools"\n'
        f'other = "{home}/PythonProjects2/demo"\n'
        'tilde = "~/GolangProjects/src/org/svc"\n'
    )
    updated, changes = rewrite_plain_text(text, rules)
    assert len(changes) == 2
    assert f'cwd = "{home}/projects/github.com/seekplum/plum_tools"' in updated
    assert f'other = "{home}/PythonProjects2/demo"' in updated
    assert 'tilde = "~/projects/org/svc"' in updated

    home_prefix = encode_claude_project_prefix(str(home))
    old_dir = f"{home_prefix}-PythonProjects-github-com-seekplum-plum-tools"
    new_dir = rewrite_claude_dir_name(old_dir, rules)
    assert new_dir == f"{home_prefix}-projects-github-com-seekplum-plum-tools"


def test_parse_text_rules_uses_last_equals_and_validates() -> None:
    rules = parse_text_rules(
        [
            "ansible-playbook ~/x/site.yml -e @~/x/vars.yml=deploy",
            "cmd -e a=b=other",
        ]
    )
    assert rules == (
        ("ansible-playbook ~/x/site.yml -e @~/x/vars.yml", "deploy"),
        ("cmd -e a=b", "other"),
    )

    with pytest.raises(ValueError, match="无效的替换格式"):
        parse_text_rules(["no-equals"])
    with pytest.raises(ValueError, match="不能为空"):
        parse_text_rules(["=alias"])
    with pytest.raises(ValueError, match="不能为空"):
        parse_text_rules(["cmd="])
    with pytest.raises(ValueError, match="相同"):
        parse_text_rules(["cmd=cmd"])
    with pytest.raises(ValueError, match="重复"):
        parse_text_rules(["cmd=a", "cmd=b"])


def test_rewrite_plain_text_applies_literals_before_path_rules(tmp_path: Path) -> None:
    home = tmp_path / "home"
    rules = parse_path_rules([f"{home}/old={home}/new"], home=home)
    literals = parse_text_rules([f"run {home}/old/script.sh --flag=x=quick"])

    # 字面规则先命中整条命令，命令内的旧路径不再被路径规则二次改写。
    text = f"prefix run {home}/old/script.sh --flag=x suffix {home}/old/file"
    updated, changes = rewrite_plain_text(text, rules, literals)
    assert updated == f"prefix quick suffix {home}/new/file"
    assert len(changes) == 2
    assert changes[0].old == f"run {home}/old/script.sh --flag=x (×1)"
