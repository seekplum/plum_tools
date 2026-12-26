"""测试 pmeta 配置定位、meta CLI 封装与 VS Code 文件生成。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from plum_tools._pmeta.config import (
    MetaError,
    fetch_set_repo_paths,
    find_workspace_root,
    list_nested_git_repos,
    list_worktree_sets,
    load_managed_paths,
    read_worktrees_dir,
    remove_worktree_set,
)
from plum_tools._pmeta.ignore import render_ignore_content, sync_gitignore_file, update_ignore_file
from plum_tools._pmeta.vscode import (
    build_files_exclude,
    detect_current_worktree_set,
    read_payload_repo_paths,
    update_vscode_settings,
    write_worktree_workspace,
)


def _write_meta_yaml(root: Path, content: str) -> Path:
    meta_file = root / ".meta.yaml"
    meta_file.write_text(content, encoding="utf-8")
    return meta_file


def test_find_workspace_root_walks_up(tmp_path: Path) -> None:
    _write_meta_yaml(tmp_path, "projects: {}\n")
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)

    assert find_workspace_root(cwd=nested) == tmp_path.resolve()
    assert find_workspace_root(tmp_path) == tmp_path.resolve()

    with pytest.raises(MetaError, match="未找到"):
        find_workspace_root(nested)


def test_read_worktrees_dir_expands_env_and_relative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOM_WT_BASE", str(tmp_path / "cache"))
    _write_meta_yaml(tmp_path, "worktrees_dir: $CUSTOM_WT_BASE/demo\n")
    assert read_worktrees_dir(tmp_path) == tmp_path / "cache" / "demo"

    _write_meta_yaml(tmp_path, "worktrees_dir: .worktrees\n")
    assert read_worktrees_dir(tmp_path) == (tmp_path / ".worktrees").resolve()


def test_load_managed_paths_prefers_meta_json_and_falls_back_to_yaml(tmp_path: Path) -> None:
    _write_meta_yaml(
        tmp_path,
        """
projects:
  app1:
    path: team/app1
  app2:
    path: org/sub/app2
""",
    )
    ok_proc = subprocess.CompletedProcess(
        args=["meta", "--json", "project", "list"],
        returncode=0,
        stdout=json.dumps(
            {
                "success": True,
                "results": [
                    {"data": {"path": ".", "is_meta": True, "meta": True}},
                    {"data": {"path": "team/app1", "is_meta": False}},
                ],
            }
        ),
        stderr="",
    )
    with mock.patch("plum_tools._pmeta.config.run_process", return_value=ok_proc):
        assert load_managed_paths(tmp_path) == ["team/app1"]

    with mock.patch("plum_tools._pmeta.config.run_process", side_effect=FileNotFoundError):
        assert load_managed_paths(tmp_path) == ["org/sub/app2", "team/app1"]


def test_list_worktree_sets_and_fetch_status(tmp_path: Path) -> None:
    list_payload = {
        "success": True,
        "results": [
            {
                "path": "/wt/fix-miniapp",
                "data": {
                    "name": "fix-miniapp",
                    "root": "/wt/fix-miniapp",
                    "ephemeral": False,
                    "repos": [
                        {"alias": "meideng/app", "branch": "fix-miniapp", "dirty": True},
                    ],
                },
            }
        ],
    }
    status_payload = {
        "success": True,
        "results": [
            {
                "data": {
                    "name": "fix-miniapp",
                    "repos": [{"path": "/wt/fix-miniapp/meideng/app"}],
                }
            }
        ],
    }

    with mock.patch(
        "plum_tools._pmeta.config.run_process",
        return_value=subprocess.CompletedProcess([], 0, json.dumps(list_payload), ""),
    ):
        sets = list_worktree_sets(tmp_path)
        assert len(sets) == 1
        assert sets[0].name == "fix-miniapp"
        assert sets[0].branches == ("fix-miniapp",)
        assert sets[0].repo_aliases == ("meideng/app",)
        assert sets[0].has_dirty is True

    with mock.patch(
        "plum_tools._pmeta.config.run_process",
        return_value=subprocess.CompletedProcess([], 0, json.dumps(status_payload), ""),
    ):
        assert fetch_set_repo_paths(tmp_path, "fix-miniapp") == ["/wt/fix-miniapp/meideng/app"]


def test_remove_worktree_set_builds_meta_command(tmp_path: Path) -> None:
    ok_proc = subprocess.CompletedProcess([], 0, json.dumps({"success": True, "results": []}), "")
    with mock.patch("plum_tools._pmeta.config.run_process", return_value=ok_proc) as mock_run:
        remove_worktree_set(tmp_path, "feat-a", force=True, dry_run=True)

    called_cmd = mock_run.call_args.args[0]
    assert called_cmd == ["meta", "--json", "--dry-run", "git", "worktree", "remove", "--force", "feat-a"]


def test_build_files_exclude_supports_multi_level_nesting(tmp_path: Path) -> None:
    (tmp_path / ".meta.yaml").write_text("projects: {}\n", encoding="utf-8")
    (tmp_path / "unmanaged").mkdir()
    (tmp_path / "org" / "keep-repo").mkdir(parents=True)
    (tmp_path / "org" / "drop-repo").mkdir(parents=True)
    (tmp_path / "deep" / "group" / "active").mkdir(parents=True)
    (tmp_path / "deep" / "group" / "inactive").mkdir(parents=True)
    (tmp_path / "deep" / "other").mkdir(parents=True)

    excludes = build_files_exclude(tmp_path, ["org/keep-repo", "deep/group/active"])
    assert excludes == {
        "unmanaged": True,
        "org/drop-repo": True,
        "deep/other": True,
        "deep/group/inactive": True,
    }


def test_update_vscode_settings_preserves_custom_keys(tmp_path: Path) -> None:
    _write_meta_yaml(tmp_path, "projects:\n  a:\n    path: team/a\n")
    (tmp_path / "team" / "a").mkdir(parents=True)
    (tmp_path / "team" / "b").mkdir(parents=True)
    (tmp_path / ".ignore").write_text("/*\n", encoding="utf-8")
    (tmp_path / "extra_dir").mkdir()
    vscode_dir = tmp_path / ".vscode"
    vscode_dir.mkdir()
    (vscode_dir / "settings.json").write_text(json.dumps({"editor.tabSize": 4}), encoding="utf-8")

    with mock.patch("plum_tools._pmeta.config.run_process", side_effect=FileNotFoundError):
        settings_path, managed, kept, excluded = update_vscode_settings(tmp_path, extra_keep=("extra_dir",))

    assert settings_path == vscode_dir / "settings.json"
    assert managed == 1
    assert kept == 7
    assert excluded == 1
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["editor.tabSize"] == 4
    assert saved["git.repositoryScanMaxDepth"] == 0
    assert saved["python.terminal.activateEnvironment"] is False
    assert saved["python.terminal.activateEnvInCurrentTerminal"] is False
    assert saved["search.useIgnoreFiles"] is False
    assert saved["files.exclude"] == {"team/b": True}


def test_write_worktree_workspace_and_detect_current(tmp_path: Path) -> None:
    wt_dir = tmp_path / "worktrees"
    _write_meta_yaml(tmp_path, f"worktrees_dir: {wt_dir}\n")
    vscode_dir = tmp_path / ".vscode"
    vscode_dir.mkdir()
    (vscode_dir / "settings.json").write_text(
        json.dumps({"files.exclude": {"foo": True}, "search.exclude": {"**/.git": True}}),
        encoding="utf-8",
    )

    repo_path = wt_dir / "feat-a" / "team" / "repo1"
    workspace_file, folders = write_worktree_workspace(tmp_path, [str(repo_path)])

    assert workspace_file == wt_dir / "current.code-workspace"
    assert folders == ["feat-a/team/repo1"]
    saved = json.loads(workspace_file.read_text(encoding="utf-8"))
    assert saved["folders"] == [{"path": "feat-a/team/repo1"}]
    assert saved["settings"] == {"search.exclude": {"**/.git": True}}
    assert detect_current_worktree_set(wt_dir) == "feat-a"


def test_list_nested_git_repos_finds_nested_repos_only(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    (wt / "group" / "repo-a" / ".git").parent.mkdir(parents=True)
    (wt / "group" / "repo-a" / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    (wt / "group" / "plain-dir").mkdir(parents=True)
    (wt / "repo-b" / ".git").mkdir(parents=True)
    (wt / "node_modules" / "fake" / ".git").mkdir(parents=True)
    (wt / ".hidden" / "repo-c" / ".git").mkdir(parents=True)

    repos = list_nested_git_repos(wt)

    assert repos == [wt / "group" / "repo-a", wt / "repo-b"]

    empty = tmp_path / "plain"
    empty.mkdir()
    assert list_nested_git_repos(empty) == []


def test_read_payload_repo_paths_validation() -> None:
    payload = json.dumps(
        {
            "action": "create",
            "name": "feat-1",
            "repos": [{"alias": "team/a", "path": "/wt/feat-1/team/a"}],
        }
    )
    assert read_payload_repo_paths(payload) == ("feat-1", ["/wt/feat-1/team/a"])

    with pytest.raises(MetaError, match="为空"):
        read_payload_repo_paths("   ")

    with pytest.raises(MetaError, match="缺少 name"):
        read_payload_repo_paths(json.dumps({"repos": []}))


def test_render_and_update_ignore_file_single_and_multi_level(tmp_path: Path) -> None:
    (tmp_path / "custom_dir").mkdir()
    (tmp_path / "notes.md").write_text("hi\n", encoding="utf-8")

    # 单层子仓
    single_content = render_ignore_content(
        ["dotfiles", "plum_tools"],
        extra_keep=("custom_dir", "notes.md", ".ignore"),
        workspace_root=tmp_path,
    )
    assert "登记的 2 个子仓" in single_content
    assert "!/custom_dir/\n!/notes.md\n" in single_content
    assert "\n# 已登记子仓\n!/dotfiles/\n!/plum_tools/\n" in single_content

    # 多层嵌套子仓（2 层与 3 层混合）
    multi_content = render_ignore_content(
        ["org/repo-a", "deep/group/active", "deep/other"],
        workspace_root=tmp_path,
    )
    assert (
        "\n# deep\n!/deep/\n/deep/*\n!/deep/group/\n/deep/group/*\n!/deep/group/active/\n!/deep/other/\n"
        in multi_content
    )
    assert "\n# org\n!/org/\n/org/*\n!/org/repo-a/\n" in multi_content
    assert "# 已登记子仓" not in multi_content

    # 写入文件
    _write_meta_yaml(tmp_path, "projects:\n  a:\n    path: team/a\n")
    with mock.patch("plum_tools._pmeta.config.run_process", side_effect=FileNotFoundError):
        ignore_path, count = update_ignore_file(tmp_path)
    assert ignore_path == tmp_path / ".ignore"
    assert count == 1
    assert "!/team/a/\n" in ignore_path.read_text(encoding="utf-8")


def test_sync_gitignore_file_creates_and_appends_missing_only(tmp_path: Path) -> None:
    # 1. 不存在时创建完整默认白名单 .gitignore
    gitignore_path, created, added = sync_gitignore_file(tmp_path)
    assert gitignore_path == tmp_path / ".gitignore"
    assert created is True
    assert added == 0
    initial_text = gitignore_path.read_text(encoding="utf-8")
    assert "/*\n" in initial_text
    assert "!.ignore\n" in initial_text
    assert ".meta/**/.DS_Store\n" in initial_text

    # 2. 规则已齐全时保持原样
    _, created2, added2 = sync_gitignore_file(tmp_path)
    assert created2 is False
    assert added2 == 0
    assert gitignore_path.read_text(encoding="utf-8") == initial_text

    # 3. 已有自定义内容且缺少部分规则时，仅追加缺失规则（忽略前导斜杠等价差异）
    gitignore_path.write_text(
        "# 自定义注释\n/*\n!/.gitignore\n!.meta.yaml\n!AGENTS.md\n!.meta/\n!.meta/**\n!custom.txt",
        encoding="utf-8",
    )
    _, created3, added3 = sync_gitignore_file(tmp_path)
    assert created3 is False
    assert added3 == 5
    updated_text = gitignore_path.read_text(encoding="utf-8")
    assert "# 自定义注释" in updated_text
    assert "!custom.txt" in updated_text
    assert "!.ignore\n" in updated_text
    assert ".meta/**/.DS_Store\n" in updated_text
    # 等价规则 !.gitignore 不重复追加
    assert updated_text.count("gitignore") == 1

    # 4. 再次同步保持幂等
    _, created4, added4 = sync_gitignore_file(tmp_path)
    assert created4 is False
    assert added4 == 0
    assert gitignore_path.read_text(encoding="utf-8") == updated_text
