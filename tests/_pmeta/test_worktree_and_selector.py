"""测试 pmeta worktree 软链、hook 编排与模糊选择器状态机。"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from unittest import mock

from plum_tools._pmeta.config import WorktreeRepo, WorktreeSet
from plum_tools._pmeta.selector import (
    _render_selector_list,
    _SelectorState,
    confirm_open_workspace,
    confirm_remove_worktrees,
    filter_worktree_sets,
    find_match_positions,
    format_worktree_label,
    fuzzy_score,
)
from plum_tools._pmeta.worktree import link_worktree_env, run_post_create_hook


def _sample_sets() -> list[WorktreeSet]:
    return [
        WorktreeSet(
            name="fix-miniapp-relaunch",
            root="/wt/fix-miniapp-relaunch",
            repos=(WorktreeRepo(alias="meideng/meizhe-mobile-miniapp", branch="fix-miniapp-relaunch", dirty=False),),
        ),
        WorktreeSet(
            name="feat-mcp-tools",
            root="/wt/feat-mcp-tools",
            repos=(
                WorktreeRepo(alias="huangjiandong/meizhe-mcp-server", branch="feat/mcp", dirty=True),
                WorktreeRepo(alias="meideng/meizhe2012", branch="feat/mcp", dirty=False),
            ),
        ),
        WorktreeSet(
            name="hotfix-sms",
            root="/wt/hotfix-sms",
            repos=(WorktreeRepo(alias="sms/sms", branch="hotfix-sms-retry", dirty=False),),
        ),
    ]


def test_fuzzy_score_and_filter_ordering() -> None:
    assert fuzzy_score("", "anything") == 0
    assert fuzzy_score("fmr", "fix-miniapp-relaunch") is not None
    assert fuzzy_score("zzz", "fix-miniapp-relaunch") is None

    sets = _sample_sets()
    # 空查询时当前集置顶
    ordered = filter_worktree_sets(sets, "", current_name="hotfix-sms")
    assert [item.name for item in ordered] == ["hotfix-sms", "feat-mcp-tools", "fix-miniapp-relaunch"]

    # 按仓库名 + 分支多词过滤
    matched = filter_worktree_sets(sets, "miniapp relaunch")
    assert [item.name for item in matched] == ["fix-miniapp-relaunch"]

    # 1 字符即可实时搜索并高亮
    single_char = filter_worktree_sets(sets, "s")
    assert any(item.name == "hotfix-sms" for item in single_char)
    assert find_match_positions("s", "  hotfix-sms") == {9}

    # 2 字符要求连续子串，避免跨字符乱命中
    assert fuzzy_score("ap", "fix-miniapp-relaunch") is not None
    assert fuzzy_score("fm", "fix-miniapp-relaunch") is None

    # 渲染列表在输入 1 字符时即产生高亮片段
    state_single = _SelectorState(sets, initial_query="m")
    fragments = _render_selector_list(state_single)
    assert any(fragment[0] in {"class:selected-match", "class:match"} for fragment in fragments)

    # 子序列模糊匹配命中分支/名称（排名第一）
    fuzzy_matched = filter_worktree_sets(sets, "hsr")
    assert fuzzy_matched[0].name == "hotfix-sms"


def test_selector_state_navigation_and_scroll() -> None:
    sets = _sample_sets()
    state = _SelectorState(sets, current_name="fix-miniapp-relaunch", max_visible=2)
    assert state.selected is not None
    assert state.selected.name == "fix-miniapp-relaunch"

    state.move(1)
    assert state.selected is not None
    assert state.selected.name == "feat-mcp-tools"

    state.move(1)
    assert state.selected is not None
    assert state.selected.name == "hotfix-sms"
    assert state.scroll_offset == 1

    # 循环回到首项
    state.move(1)
    assert state.selected_index == 0
    assert state.scroll_offset == 0

    state.set_query("mcp")
    assert [item.name for item in state.filtered] == ["feat-mcp-tools"]
    assert "(dirty)" in format_worktree_label(state.filtered[0], is_current=False)
    assert format_worktree_label(sets[0], is_current=True).startswith("* fix-miniapp-relaunch")


def test_confirm_open_workspace_defaults_to_false() -> None:
    with mock.patch("builtins.input", return_value=""):
        assert confirm_open_workspace("code") is False
    with mock.patch("builtins.input", return_value="n"):
        assert confirm_open_workspace("code") is False
    with mock.patch("builtins.input", return_value="y"):
        assert confirm_open_workspace("code") is True
    with mock.patch("builtins.input", side_effect=EOFError):
        assert confirm_open_workspace("code") is False


def test_multi_selector_state_toggle_and_confirm_remove() -> None:
    sets = _sample_sets()
    state = _SelectorState(sets, multi=True)
    assert state.checked_items() == []

    # 勾选当前项（过滤按字母排序首项为 feat-mcp-tools）
    state.toggle_current()
    assert [item.name for item in state.checked_items()] == ["feat-mcp-tools"]

    # 过滤后全选不会丢失已有勾选
    state.set_query("sms")
    state.toggle_all_filtered()
    assert [item.name for item in state.checked_items()] == ["feat-mcp-tools", "hotfix-sms"]

    # 多选列表渲染包含 [x] / [ ] 勾选框
    rendered = "".join(fragment[1] for fragment in _render_selector_list(state))
    assert "[x] " in rendered

    # 再次全选取消当前过滤项
    state.toggle_all_filtered()
    assert [item.name for item in state.checked_items()] == ["feat-mcp-tools"]

    with mock.patch("builtins.input", return_value=""):
        assert confirm_remove_worktrees(["feat-mcp-tools"], dirty_names=["feat-mcp-tools"]) is False
    with mock.patch("builtins.input", return_value="yes"):
        assert confirm_remove_worktrees(["feat-mcp-tools"], force=True) is True


def test_link_worktree_env_links_only_git_ignored_items(tmp_path: Path) -> None:
    src_repo = tmp_path / "team" / "app"
    src_repo.mkdir(parents=True)
    (src_repo / ".venv").mkdir()
    (src_repo / ".env.local").write_text("A=1\n", encoding="utf-8")
    (src_repo / ".env.tracked").write_text("B=2\n", encoding="utf-8")

    set_root = tmp_path / "wt" / "feat-1"
    wt_repo = set_root / "team" / "app"
    wt_repo.mkdir(parents=True)

    payload = json.dumps(
        {
            "action": "create",
            "name": "feat-1",
            "path": str(set_root),
            "repos": [{"alias": "team/app", "path": str(wt_repo)}],
        }
    )

    git_proc = subprocess.CompletedProcess(
        args=["git", "check-ignore", "--stdin"],
        returncode=0,
        stdout=".venv\n.env.local\n",
        stderr="",
    )
    buf = io.StringIO()
    with mock.patch("plum_tools._pmeta.worktree.run_process", return_value=git_proc):
        code = link_worktree_env(tmp_path, payload, stream=buf)

    assert code == 0
    assert (wt_repo / ".venv").is_symlink()
    assert (wt_repo / ".env.local").is_symlink()
    assert not (wt_repo / ".env.tracked").exists()
    output = buf.getvalue()
    assert "linked .env.local, .venv" in output
    assert "跳过 .env.tracked" in output


def test_run_post_create_hook_updates_workspace_and_never_blocks(tmp_path: Path) -> None:
    wt_dir = tmp_path / "wt"
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")
    set_root = wt_dir / "feat-2"
    wt_repo = set_root / "team" / "app"
    wt_repo.mkdir(parents=True)

    payload = json.dumps(
        {
            "action": "create",
            "name": "feat-2",
            "path": str(set_root),
            "repos": [{"alias": "team/app", "path": str(wt_repo)}],
        }
    )
    buf = io.StringIO()
    code = run_post_create_hook(tmp_path, payload, stream=buf)
    assert code == 0
    assert (wt_dir / "current.code-workspace").is_file()
    assert "已更新" in buf.getvalue()

    # 无效 payload 也不阻断 hook
    err_buf = io.StringIO()
    assert run_post_create_hook(tmp_path, "{bad json", stream=err_buf) == 0
    assert "生成失败" in err_buf.getvalue()
