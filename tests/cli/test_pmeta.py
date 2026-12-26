"""测试 pmeta CLI 参数解析与子命令端到端调度。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest import mock

import pytest

from plum_tools._pmeta.cli import parse_args
from plum_tools._pmeta.config import MetaError, WorktreeRepo, WorktreeSet
from plum_tools._pmeta.constants import Command, ExitCode, WorkspaceMode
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
    assert "--force (-f)" in captured.err


def test_parse_args_default_modes_and_fallback_validation() -> None:
    assert parse_args(["workspace"]).mode == WorkspaceMode.AUTO
    assert parse_args(["remove"]).mode == WorkspaceMode.AUTO
    sync_args = parse_args(["sync"])
    assert sync_args.command == Command.SYNC
    assert sync_args.mode == WorkspaceMode.AUTO
    with pytest.raises(SystemExit) as exc_info:
        parse_args(["vscode-settings"])
    assert exc_info.value.code == 2
    assert parse_args(["link-env"]).mode == WorkspaceMode.META
    assert parse_args(["hook", "post-create"]).mode == WorkspaceMode.META

    meta_fallback = parse_args(["remove", "-m", "meta", "--fallback"])
    assert meta_fallback.mode == WorkspaceMode.META
    assert meta_fallback.fallback is True

    with pytest.raises(SystemExit) as exc_info:
        parse_args(["remove", "--fallback"])
    assert exc_info.value.code == 2


def test_workspace_auto_prefers_meta_then_falls_back_to_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir = tmp_path / "wt"
    (wt_dir / "feat-meta" / "team" / "app").mkdir(parents=True)
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")

    meta_set = WorktreeSet(
        name="feat-meta",
        root=str(wt_dir / "feat-meta"),
        repos=(WorktreeRepo(alias="team/app", branch="feat-meta"),),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    # 有 .meta.yaml 且存在 meta 集时优先走 meta
    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[meta_set]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=meta_set),
        mock.patch("plum_tools._pmeta.service.confirm_open_workspace", return_value=False),
        mock.patch("plum_tools._pmeta.service.list_git_worktrees") as mock_git_list,
    ):
        assert main(["workspace", "--root", str(tmp_path)]) == ExitCode.SUCCESS
    mock_git_list.assert_not_called()

    # 有 .meta.yaml 但 meta 集为空时自动回退 git worktree
    git_wt_path = tmp_path / "git-wt"
    git_wt_path.mkdir()
    git_wt = WorktreeSet(
        name="feat-git",
        root=str(tmp_path),
        repos=(WorktreeRepo(alias="git-wt", branch="feat-git", path=str(git_wt_path)),),
    )
    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[]),
        mock.patch("plum_tools._pmeta.service.find_git_root", return_value=tmp_path),
        mock.patch("plum_tools._pmeta.service.list_git_worktrees", return_value=[git_wt]),
        mock.patch("plum_tools._pmeta.service.select_worktree_set", return_value=git_wt),
        mock.patch("plum_tools._pmeta.service.confirm_open_workspace", return_value=False),
    ):
        assert main(["workspace", "--root", str(tmp_path)]) == ExitCode.SUCCESS
    payload = json.loads((wt_dir / "current.code-workspace").read_text(encoding="utf-8"))
    assert payload["folders"] == [{"path": str(git_wt_path.resolve())}]


def test_workspace_auto_without_meta_yaml_falls_back_to_plain_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    wt_dir = tmp_path / "repo-wt"
    cache_dir = tmp_path / "cache"
    repo_dir.mkdir()
    wt_dir.mkdir()
    git_wt = WorktreeSet(
        name="feat-plain",
        root=str(tmp_path),
        repos=(WorktreeRepo(alias="repo-wt", branch="feat-plain", path=str(wt_dir)),),
    )
    monkeypatch.setattr("plum_tools._pmeta.service.FALLBACK_WORKSPACE_DIR", cache_dir)

    with (
        mock.patch("plum_tools._pmeta.service.find_git_root", return_value=repo_dir),
        mock.patch("plum_tools._pmeta.service.list_git_worktrees", return_value=[git_wt]),
    ):
        assert main(["workspace", "--root", str(repo_dir), "feat-plain"]) == ExitCode.SUCCESS

    ws_file = cache_dir / "current.code-workspace"
    assert ws_file.is_file()
    payload = json.loads(ws_file.read_text(encoding="utf-8"))
    assert payload["folders"] == [{"path": str(wt_dir.resolve())}]


def test_remove_auto_prefers_meta_cleans_stale_json_and_splits_git_fallback(
    tmp_path: Path,
) -> None:
    wt_dir = tmp_path / "wt"
    meta_sets_dir = wt_dir / ".meta-sets"
    meta_sets_dir.mkdir(parents=True)
    stale_json = meta_sets_dir / "meta-set.json"
    stale_json.write_text("{}", encoding="utf-8")
    (tmp_path / ".meta.yaml").write_text(f"worktrees_dir: {wt_dir}\n", encoding="utf-8")

    meta_set = WorktreeSet(name="meta-set", root=str(wt_dir / "meta-set"), repos=())
    git_wt_dir = tmp_path / "git-only-wt"
    git_wt_dir.mkdir()
    git_wt = WorktreeSet(
        name="git-only",
        root=str(tmp_path),
        repos=(WorktreeRepo(alias="git-only-wt", branch="git-only", path=str(git_wt_dir)),),
    )

    with (
        mock.patch("plum_tools._pmeta.service.list_worktree_sets", return_value=[meta_set]),
        mock.patch("plum_tools._pmeta.service.remove_worktree_set", return_value={"success": True}) as mock_meta_rm,
        mock.patch("plum_tools._pmeta.service.find_git_root", return_value=tmp_path),
        mock.patch("plum_tools._pmeta.service.list_git_worktrees", return_value=[git_wt]),
        mock.patch("plum_tools._pmeta.service._remove_plain_worktree", return_value=None) as mock_git_rm,
    ):
        code = main(["remove", "--root", str(tmp_path), "meta-set", "git-only", "--yes"])

    assert code == ExitCode.SUCCESS
    mock_meta_rm.assert_called_once_with(tmp_path.resolve(), "meta-set", force=False, dry_run=False)
    mock_git_rm.assert_called_once_with(tmp_path, git_wt, force=False, dry_run=False)
    assert not stale_json.exists()


def test_remove_auto_without_meta_yaml_falls_back_to_plain_git(tmp_path: Path) -> None:
    repo_dir = tmp_path / "plain-repo"
    wt_dir = tmp_path / "plain-wt"
    repo_dir.mkdir()
    wt_dir.mkdir()
    git_wt = WorktreeSet(
        name="feat-plain",
        root=str(tmp_path),
        repos=(WorktreeRepo(alias="plain-wt", branch="feat-plain", path=str(wt_dir)),),
    )

    with (
        mock.patch("plum_tools._pmeta.service.find_git_root", return_value=repo_dir),
        mock.patch("plum_tools._pmeta.service.list_git_worktrees", return_value=[git_wt]),
        mock.patch("plum_tools._pmeta.service._remove_plain_worktree", return_value=None) as mock_git_rm,
    ):
        code = main(["remove", "--root", str(repo_dir), "feat-plain", "--yes"])

    assert code == ExitCode.SUCCESS
    mock_git_rm.assert_called_once_with(repo_dir, git_wt, force=False, dry_run=False)


def test_sync_auto_prefers_meta_and_falls_back_to_git(tmp_path: Path) -> None:
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    with (
        mock.patch("plum_tools._pmeta.service.find_git_root", return_value=plain_dir),
        mock.patch(
            "plum_tools._pmeta.service.update_plain_vscode_settings",
            return_value=plain_dir / ".vscode" / "settings.json",
        ) as mock_plain,
    ):
        assert main(["sync", "--root", str(plain_dir)]) == ExitCode.SUCCESS
    mock_plain.assert_called_once_with(plain_dir)
    assert not (plain_dir / ".ignore").exists()
    assert not (plain_dir / ".gitignore").exists()

    meta_dir = tmp_path / "meta"
    meta_dir.mkdir()
    (meta_dir / ".meta.yaml").write_text("projects:\n  app:\n    path: team/app\n", encoding="utf-8")
    (meta_dir / "team" / "app").mkdir(parents=True)
    (meta_dir / "unmanaged").mkdir()
    with mock.patch("plum_tools._pmeta.config.run_process", side_effect=FileNotFoundError):
        assert main(["sync", "--root", str(meta_dir)]) == ExitCode.SUCCESS
        assert main(["sync", "--root", str(meta_dir)]) == ExitCode.SUCCESS

    assert (meta_dir / ".vscode" / "settings.json").is_file()
    assert "!/team/app/\n" in (meta_dir / ".ignore").read_text(encoding="utf-8")
    assert "!.ignore\n" in (meta_dir / ".gitignore").read_text(encoding="utf-8")
