"""测试 pmeta CLI 参数解析与子命令端到端调度。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest import mock

import pytest

from plum_tools._pmeta.cli import parse_args
from plum_tools._pmeta.config import MetaError, WorktreeRepo, WorktreeSet
from plum_tools._pmeta.constants import ExitCode
from plum_tools.cli.pmeta import main


def test_parse_args_rejects_conflicting_workspace_options() -> None:
    with pytest.raises(SystemExit) as exc_info:
        parse_args(["workspace", "feat-1", "--from-payload"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info:
        parse_args(["workspace", "feat-1", "-q", "abc"])
    assert exc_info.value.code == 2


def test_workspace_interactive_flow_default_no_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt_dir = tmp_path / "wt"
    (wt_dir / "feat-mcp" / "team" / "mcp").mkdir(parents=True)
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")
    selected = WorktreeSet(
        name="feat-mcp",
        root=str(wt_dir / "feat-mcp"),
        repos=(WorktreeRepo(alias="team/mcp", branch="feat-mcp"),),
    )

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[selected]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=selected) as mock_select,
        mock.patch("plum_tools._pmeta.service.fetch_set_repo_paths") as mock_status,
        mock.patch("plum_tools._pmeta.service.confirm_open_workspace", return_value=False) as mock_confirm,
        mock.patch("plum_tools._pmeta.service._open_workspace") as mock_open,
    ):
        exit_code = main(["workspace", "--root", str(tmp_path), "-m", "meta", "-q", "mcp"])

    assert exit_code == ExitCode.SUCCESS
    mock_select.assert_called_once_with([selected], initial_query="mcp", current_name=None)
    mock_status.assert_not_called()
    mock_confirm.assert_called_once_with("code")
    mock_open.assert_not_called()
    assert (wt_dir / "current.code-workspace").is_file()
    assert "已更新" in capsys.readouterr().out


def test_workspace_interactive_open_when_confirmed_or_flag_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt"
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")
    selected = WorktreeSet(
        name="feat-mcp",
        root=str(wt_dir / "feat-mcp"),
        repos=(WorktreeRepo(alias="team/mcp", branch="feat-mcp"),),
    )

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[selected]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=selected),
        mock.patch(
            "plum_tools._pmeta.service.fetch_set_repo_paths",
            return_value=[str(wt_dir / "feat-mcp" / "team" / "mcp")],
        ),
        mock.patch("plum_tools._pmeta.service.confirm_open_workspace", return_value=True),
        mock.patch("plum_tools._pmeta.service._open_workspace") as mock_open,
    ):
        assert main(["workspace", "--root", str(tmp_path), "-m", "meta", "--editor", "cursor"]) == ExitCode.SUCCESS
    mock_open.assert_called_once_with("cursor", wt_dir / "current.code-workspace")

    # 显式传 --open 时不再二次询问
    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[selected]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=selected),
        mock.patch(
            "plum_tools._pmeta.service.fetch_set_repo_paths",
            return_value=[str(wt_dir / "feat-mcp" / "team" / "mcp")],
        ),
        mock.patch("plum_tools._pmeta.service.confirm_open_workspace") as mock_confirm,
        mock.patch("plum_tools._pmeta.service._open_workspace") as mock_open2,
    ):
        assert main(["workspace", "--root", str(tmp_path), "-m", "meta", "--open"]) == ExitCode.SUCCESS
    mock_confirm.assert_not_called()
    mock_open2.assert_called_once()


def test_workspace_interactive_cancelled_returns_130(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt"
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")
    selected = WorktreeSet(name="feat-1", root=str(wt_dir / "feat-1"), repos=())

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[selected]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=None),
    ):
        assert main(["workspace", "--root", str(tmp_path), "-m", "meta"]) == ExitCode.CANCELLED


def test_workspace_non_tty_without_name_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {tmp_path / 'wt'}\n", encoding="utf-8")
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)

    assert main(["workspace", "--root", str(tmp_path), "-m", "meta"]) == ExitCode.FAILURE
    assert "非交互式终端" in capsys.readouterr().err


def test_hook_post_create_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wt_dir = tmp_path / "wt"
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")
    set_root = wt_dir / "feat-hook"
    repo_dir = set_root / "team" / "app"
    repo_dir.mkdir(parents=True)

    payload = json.dumps(
        {
            "action": "create",
            "name": "feat-hook",
            "path": str(set_root),
            "repos": [{"alias": "team/app", "path": str(repo_dir)}],
        }
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert main(["hook", "post-create", "--root", str(tmp_path)]) == ExitCode.SUCCESS
    assert (wt_dir / "current.code-workspace").is_file()


def test_remove_interactive_multi_and_current_workspace_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wt_dir = tmp_path / "wt"
    wt_dir.mkdir()
    (wt_dir / "current.code-workspace").write_text(
        json.dumps({"folders": [{"path": "feat-a/team/a"}]}),
        encoding="utf-8",
    )
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")

    sets = [
        WorktreeSet(name="feat-a", root=str(wt_dir / "feat-a"), repos=()),
        WorktreeSet(
            name="feat-b",
            root=str(wt_dir / "feat-b"),
            repos=(WorktreeRepo(alias="team/b", branch="feat-b", dirty=True),),
        ),
    ]
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=sets),
        mock.patch("plum_tools._pmeta.service.select_worktree_sets", return_value=sets),
        mock.patch("plum_tools._pmeta.service.confirm_remove_worktrees", return_value=True) as mock_confirm,
        mock.patch("plum_tools._pmeta.service.remove_worktree_set", return_value={"success": True}) as mock_rm,
    ):
        code = main(["rm", "--root", str(tmp_path), "-m", "meta"])

    assert code == ExitCode.SUCCESS
    mock_confirm.assert_called_once_with(["feat-a", "feat-b"], dirty_names=["feat-b"], force=False)
    assert mock_rm.call_count == 2
    out = capsys.readouterr().out
    assert "成功 2 个，失败 0 个" in out
    assert "原指向的 'feat-a' 已删除" in out


def test_remove_explicit_multiple_with_partial_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {tmp_path / 'wt'}\n", encoding="utf-8")

    def fake_remove(_root: Path, name: str, *, force: bool = False, dry_run: bool = False) -> dict[str, object]:
        if name == "bad-set":
            raise MetaError("包含未提交修改")
        return {"success": True}

    with mock.patch("plum_tools._pmeta.service.remove_worktree_set", side_effect=fake_remove):
        code = main(["remove", "--root", str(tmp_path), "-m", "meta", "ok-set", "bad-set", "ok-set", "--yes"])

    assert code == ExitCode.FAILURE
    captured = capsys.readouterr()
    assert "已删除: ok-set" in captured.out
    assert "成功 1 个，失败 1 个" in captured.out
    assert "删除失败 bad-set" in captured.err
