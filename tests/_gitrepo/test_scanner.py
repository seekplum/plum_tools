"""验证主机展示过滤及普通、裸仓库的 stash 忽略行为。"""

import errno
import json
import subprocess
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from typing import Any, Generator
from unittest import mock

import pytest
from rich.console import Console

from plum_tools._gitrepo.cli import compile_host_glob, compile_host_regex
from plum_tools._gitrepo.grouping import _remote_host
from plum_tools._gitrepo.models import DirectoryScanError, GitScanError, Repository
from plum_tools._gitrepo.reporting import (
    _group_label,
    _print_scan_results,
    _repository_cells,
    _scan_json_repositories,
    print_directory_errors,
)
from plum_tools._gitrepo.repository import (
    _git,
    _identify_repository,
    _read_bare_status,
    _read_branches,
    _read_shared_refs,
    _read_worktree,
    _scan_repository,
    normalize_remote_url,
)
from plum_tools._gitrepo.scanner import _collect_repositories, iter_repositories, scan_projects, walk_directories


@pytest.mark.parametrize("group_by", ["remote", "name"])
@pytest.mark.parametrize("regex", [False, True])
@pytest.mark.parametrize("duplicates_only", [False, True])
def test_host_filter_preserves_grouping_and_totals(group_by: str, regex: bool, duplicates_only: bool) -> None:
    repos = [
        Repository("/one/project", common_dir="/one/.git", remote_url="github.com/team/project"),
        Repository("/two/project", common_dir="/two/.git", remote_url="github.com/team/project"),
        Repository("/three/project", common_dir="/three/.git", remote_url="git.xxx.net:2222/team/project"),
        Repository("/four/hidden", common_dir="/four/.git", remote_url="gitlab.com/team/hidden"),
        Repository("/five/local", common_dir="/five/.git", remote_url="/local/project.git"),
        Repository("/six/unknown", common_dir="/six/.git"),
    ]
    host_filter = (
        compile_host_regex(r".*\.xxx\.net|github\.com") if regex else compile_host_glob("*.xxx.net|github.com")
    )
    output = StringIO()
    _print_scan_results(
        Console(file=output, width=200),
        repos,
        [],
        group_by,
        ("duplicate",) if duplicates_only else ("all",),
        False,
        host_filter,
    )
    rendered = output.getvalue()
    assert ("github.com" in rendered) is (group_by == "remote")
    assert "/one/project" in rendered
    assert "/two/project" in rendered
    assert ("同名多目录" if group_by == "name" else "重复克隆") in rendered
    assert ("git.xxx.net" in rendered) is (group_by == "remote" and not duplicates_only)
    assert "gitlab.com" not in rendered
    assert "/local/project.git" not in rendered
    assert "无远程 / 无法识别" not in rendered
    assert "扫描 6 个目录，6 个独立仓库" in rendered
    shown = 1 if group_by == "name" or duplicates_only else 2
    total = 4 if group_by == "name" else 5
    assert f"展示 {shown}/{total} 个仓库组" in rendered


@pytest.mark.parametrize("pattern", ["*", "unmatched.example"])
def test_host_glob_excludes_non_hosts(pattern: str) -> None:
    repos = [
        Repository("/one/project", remote_url="github.com/team/project"),
        Repository("/two/local", remote_url="file://server/project.git"),
        Repository("/three/unknown"),
    ]
    output = StringIO()
    _print_scan_results(
        Console(file=output, width=200), repos, [], "remote", ("all",), False, compile_host_glob(pattern)
    )
    rendered = output.getvalue()
    assert "本地路径" not in rendered
    assert "无远程 / 无法识别" not in rendered
    assert ("github.com" in rendered) is (pattern == "*")
    assert f"展示 {1 if pattern == '*' else 0}/3 个仓库组" in rendered


@pytest.mark.parametrize(
    ("pattern", "matching", "excluded"),
    [
        ("*.xxx.net|github.com", "git.xxx.net", "github.com.invalid"),
        ("GITHUB.COM", "github.com", "mygithub.com"),
        ("git?.xxx.net", "git1.xxx.net", "git12.xxx.net"),
        ("git[12].xxx.net", "git2.xxx.net", "git3.xxx.net"),
    ],
)
def test_host_glob_matching(pattern: str, matching: str, excluded: str) -> None:
    host_filter = compile_host_glob(pattern)
    assert host_filter.fullmatch(matching)
    assert host_filter.fullmatch(excluded) is None


def test_host_regex_uses_full_matching() -> None:
    output = StringIO()
    repos = [Repository("/one/project", remote_url="github.com/team/project")]
    _print_scan_results(Console(file=output), repos, [], "remote", ("all",), False, compile_host_regex("github"))
    assert "展示 0/1 个仓库组" in output.getvalue()
    assert compile_host_regex(r"GITHUB\.COM").fullmatch("github.com")


@pytest.mark.parametrize("stash", [False, True])
@pytest.mark.parametrize("bare", [False, True])
@pytest.mark.parametrize("stash_count", [0, 2])
@pytest.mark.parametrize("json_output", [False, True])
def test_scan_stash_queries_and_status(
    stash: bool, bare: bool, stash_count: int, json_output: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = Repository("/project", common_dir="/project/.git", remote_url="github.com/team/project", bare=bare)
    status = "# branch.head main\0# branch.oid abcdef123\0"
    if stash_count:
        status += f"# stash {stash_count}\0"
    if not bare:
        status += "? changed.txt\0"
    branch_refs = "main\0refs/remotes/origin/main\0origin/main\0\0origin\0\n"
    responses = ["refs/heads/main\n"] if bare else [status]
    expected_calls = [mock.call("/project", "symbolic-ref", "--quiet", "HEAD", allowed_codes=(0, 1))]
    if bare and stash:
        responses.append("refs/stash\n" if stash_count else "")
        expected_calls.append(
            mock.call("/project", "rev-parse", "--verify", "--quiet", "refs/stash", allowed_codes=(0, 1))
        )
        if stash_count:
            responses.append("stash@{0}\nstash@{1}\n")
            expected_calls.append(mock.call("/project", "reflog", "show", "--format=%gd", "refs/stash"))
    if not bare:
        expected_calls = [
            mock.call(
                "/project",
                "status",
                "--porcelain=v2",
                "--branch",
                *(("--show-stash",) if stash else ()),
                "-z",
                "--untracked-files=all",
                "--ignore-submodules=none",
            )
        ]
    # detail 或 JSON 模式下仅当 status 报告了 stash 数量才追加 stash list。
    if stash and stash_count and json_output:
        responses.append("stash@{0}: WIP on main: abcdef1\nstash@{1}: WIP on main: abcdef1\n")
        expected_calls.append(mock.call("/project", "stash", "list"))
    with (
        mock.patch("plum_tools._gitrepo.scanner.iter_repositories", return_value=iter(["/project"])) as discover,
        mock.patch("plum_tools._gitrepo.repository._identify_repository", return_value=repo) as identify,
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=(branch_refs, [])) as refs,
        mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses) as git,
    ):
        scan_projects(["/projects"], stash=stash, json_output=json_output)
    assert discover.call_count == 1
    assert discover.call_args.args[:3] == (["/projects"], [], ())
    identify.assert_called_once_with("/project")
    refs.assert_called_once_with(repo, False)
    git.assert_has_calls(expected_calls)
    assert git.call_count == len(expected_calls)
    assert repo.branch == "main"
    assert not repo.errors
    has_stash = bool(stash_count and stash)
    assert ("已储藏 2" in repo.issues) is has_stash
    assert ("未跟踪 1" in repo.issues) is (not bare)
    output = capsys.readouterr().out
    assert ("已储藏 2" in output) is has_stash
    if json_output:
        payload = json.loads(output)
        assert payload["options"]["stash_checked"] is stash
        assert payload["summary"]["issue_repository_count"] == int(not bare or has_stash)
        assert payload["repositories"][0]["issues"] == repo.issues
        assert payload["repositories"][0]["kind"] == ("bare" if bare else "normal")
    else:
        assert f"异常仓库目录{int(not bare or has_stash)}个" in "".join(output.split())


@pytest.mark.parametrize("group_by", ["remote", "name"])
@pytest.mark.parametrize("regex", [False, True])
@pytest.mark.parametrize("duplicates_only", [False, True])
def test_scan_json_filtering_preserves_all_scan_totals(
    group_by: str, regex: bool, duplicates_only: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    repos = [
        Repository(
            "/one/project",
            common_dir="/one/.git",
            remote_name="upstream",
            remote_url="github.com/team/project",
            branch="main",
            local_branches=["feature/login", "main"],
            issues=["已储藏 2"],
            statuses=["stash"],
            commit="a" * 40,
        ),
        Repository("/two/project", common_dir="/two/.git", remote_url="github.com/team/project", commit="a" * 40),
        Repository(
            "/three/project",
            common_dir="/three/.git",
            remote_url="github.com/other/project",
            bare=True,
            errors=['fetch 失败："断开"\n请重试'],
            commit="a" * 40,
        ),
        Repository(
            "/worktrees/project",
            common_dir="/three/.git",
            remote_url="github.com/other/project",
            worktree=True,
            commit="a" * 40,
        ),
        Repository("/four/hidden", common_dir="/four/.git", remote_url="gitlab.com/team/hidden"),
        Repository("/five/local", common_dir="/five/.git", remote_url="/local/project.git"),
        Repository("/six/unknown", common_dir="/six/.git"),
    ]
    error = DirectoryScanError('/protected/配置"目录\n', "Permission denied")

    def collect(
        paths: list[str],
        errors: list[DirectoryScanError],
        fetch: bool,
        exclude: tuple[str, ...],
        progress: object,
        stash: bool,
        detail: bool,
        *,
        backend: object = None,
        max_depth: int = 0,
    ) -> list[Repository]:
        assert paths == ["/projects"]
        assert fetch is True
        assert exclude == (".venv",)
        assert progress is not None
        assert stash is False
        assert detail is True
        assert max_depth == 0
        errors.append(error)
        return repos

    host_filter = compile_host_regex(r"github\.com") if regex else compile_host_glob("github.com")
    with mock.patch("plum_tools._gitrepo.scanner._collect_repositories", side_effect=collect) as collector:
        scan_projects(
            ["/projects"],
            group_by,
            ("duplicate",) if duplicates_only else ("all",),
            True,
            (".venv",),
            stash=False,
            host_filter=host_filter,
            json_output=True,
        )
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 2
    assert payload["command"] == "gitrepo"
    assert payload["options"] == {
        "group_by": group_by,
        "statuses": ["duplicate"] if duplicates_only else ["all"],
        "fetch": True,
        "stash_checked": False,
        "max_depth": 0,
    }
    assert payload["summary"] == {
        "repository_count": 7,
        "shown_repository_count": 2 if duplicates_only and group_by == "remote" else 4,
        "independent_repository_count": 6,
        "group_count": 5 if group_by == "remote" else 4,
        "shown_group_count": 2 if group_by == "remote" and not duplicates_only else 1,
        "duplicate_group_count": 1,
        "issue_repository_count": 2,
        "failed_repository_count": 1,
        "directory_error_count": 1,
    }
    rows = {item["path"]: item for item in payload["repositories"]}
    assert set(rows) == (
        {"/one/project", "/two/project"}
        if duplicates_only and group_by == "remote"
        else {
            "/one/project",
            "/two/project",
            "/three/project",
            "/worktrees/project",
        }
    )
    assert rows["/one/project"] == {
        "path": "/one/project",
        "common_dir": "/one/.git",
        "remote_name": "upstream",
        "remote_url": "github.com/team/project",
        "branch": "main",
        "local_branches": ["feature/login", "main"],
        "bare": False,
        "worktree": False,
        "submodule": False,
        "issues": ["已储藏 2"],
        "errors": [],
        "remotes": {},
        "statuses": ["duplicate", "issues", "stash"],
        "changes": [],
        "stashes": [],
        "counts": {},
        "host": "github.com",
        "group_key": "project" if group_by == "name" else "github.com/team/project",
        "kind": "normal",
        "duplicate_clone": True,
        "commit_time": None,
        "max_commit_time": None,
        "commit": "a" * 40,
        "commit_relations": [
            {"path": path, "status": "equal", "local_only": 0, "other_only": 0, "reason": ""}
            for path in (
                ["/two/project", "/three/project", "/worktrees/project"] if group_by == "name" else ["/two/project"]
            )
        ],
        "latest_commit_time": False,
        "tied_latest_commit_time": False,
        "has_issues": True,
        "failed": False,
    }
    assert rows["/two/project"]["has_issues"] is False
    if not duplicates_only or group_by == "name":
        assert rows["/three/project"]["errors"] == ['fetch 失败："断开"\n请重试']
        assert rows["/three/project"]["failed"] is True
        assert rows["/three/project"]["has_issues"] is True
        assert rows["/three/project"]["kind"] == "bare"
        assert rows["/three/project"]["duplicate_clone"] is (group_by == "name")
        assert rows["/worktrees/project"]["kind"] == "worktree"
        assert rows["/worktrees/project"]["duplicate_clone"] is (group_by == "name")
    assert payload["directory_errors"] == [{"path": error.path, "reason": error.reason}]
    assert captured.err == ""
    assert collector.call_count == 1


@pytest.mark.parametrize("group_by", ["remote", "name"])
def test_scan_json_no_matching_hosts(group_by: str, capsys: pytest.CaptureFixture[str]) -> None:
    repos = [Repository("/one/project", common_dir="/one/.git", remote_url="github.com/team/project")]
    with mock.patch("plum_tools._gitrepo.scanner._collect_repositories", return_value=repos) as collect:
        scan_projects(["/projects"], group_by, host_filter=compile_host_glob("unmatched.example"), json_output=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["repositories"] == []
    assert payload["summary"]["repository_count"] == 1
    assert payload["summary"]["group_count"] == 1
    assert payload["summary"]["shown_repository_count"] == 0
    assert payload["summary"]["shown_group_count"] == 0
    assert collect.call_count == 1


def test_walk_directories_collects_paths_and_reasons(tmp_path: Path) -> None:
    denied = str(tmp_path / "config：[red]store")
    protected = str(tmp_path / "Photos Library.photoslibrary")
    errors: list[DirectoryScanError] = []

    def walk_with_errors(path: Path, *, onerror: Callable[[OSError], None]) -> list:
        onerror(PermissionError(errno.EACCES, "Permission denied", denied))
        onerror(PermissionError(errno.EPERM, "Operation not permitted", protected))
        return [(str(path), [], [])]

    with mock.patch("plum_tools._gitrepo.scanner.os.walk", side_effect=walk_with_errors) as walk:
        directories = list(walk_directories([str(tmp_path)], errors))
    assert directories == [(str(tmp_path.resolve()), [], [])]
    assert errors == [
        DirectoryScanError(denied, "Permission denied"),
        DirectoryScanError(protected, "Operation not permitted"),
    ]
    assert walk.call_count == 1
    assert walk.call_args.args == (tmp_path.resolve(),)
    assert callable(walk.call_args.kwargs["onerror"])


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PermissionError(errno.EACCES, "Permission denied", "/projects/one"), "Permission denied"),
        (RuntimeError("路径解析失败"), "路径解析失败"),
    ],
)
def test_walk_directories_collects_resolution_errors(error: OSError | RuntimeError, reason: str) -> None:
    errors: list[DirectoryScanError] = []
    with (
        mock.patch("plum_tools._gitrepo.scanner.Path.resolve", side_effect=error),
        mock.patch("plum_tools._gitrepo.scanner.os.walk") as walk,
    ):
        assert list(walk_directories(["/projects/one"], errors)) == []
    assert errors == [DirectoryScanError("/projects/one", reason)]
    walk.assert_not_called()


@pytest.mark.parametrize("exists", [False, True])
def test_walk_directories_collects_invalid_roots(tmp_path: Path, exists: bool) -> None:
    path = tmp_path / "invalid"
    if exists:
        path.write_text("普通文件", encoding="utf-8")
    errors: list[DirectoryScanError] = []
    with mock.patch("plum_tools._gitrepo.scanner.os.walk") as walk:
        assert list(walk_directories([str(path)], errors)) == []
    assert errors == [DirectoryScanError(str(path.resolve()), "扫描路径不是目录")]
    walk.assert_not_called()


def test_directory_error_table_merges_reasons_and_separates_groups() -> None:
    errors = [
        DirectoryScanError("/projects/z", "Permission denied"),
        DirectoryScanError("/Pictures/Photos Library.photoslibrary", "Operation not permitted"),
        DirectoryScanError("/projects/a：[red]", "Permission denied"),
    ]
    output = StringIO()
    console = Console(file=output, width=200)
    with mock.patch.object(console, "print", wraps=console.print) as printer:
        print_directory_errors(console, errors)
    assert printer.call_count == 1
    table = printer.call_args.args[0]
    assert [row.end_section for row in table.rows] == [True, False, True]
    rendered = output.getvalue()
    rows = [[cell.strip() for cell in line.split("│")[1:-1]] for line in rendered.splitlines() if line.startswith("│")]
    assert rows == [
        ["Operation not permitted", "/Pictures/Photos Library.photoslibrary"],
        ["Permission denied", "/projects/a：[red]"],
        ["", "/projects/z"],
    ]
    assert "目录扫描错误" in rendered
    assert "2 种原因 · 3 个目录" in rendered


def test_directory_error_table_wraps_long_paths() -> None:
    path = "/projects/" + "目录名/" * 30 + "[red]repo"
    output = StringIO()
    print_directory_errors(Console(file=output, width=70), [DirectoryScanError(path, "Permission denied")])
    parts = [line.split("│")[2].strip() for line in output.getvalue().splitlines() if line.startswith("│")]
    assert len(parts) > 1
    assert "".join(parts) == path


def test_directory_error_table_is_hidden_without_errors() -> None:
    output = StringIO()
    print_directory_errors(Console(file=output), [])
    assert output.getvalue() == ""


def test_git_raises_when_executable_missing() -> None:
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value=None):
        with pytest.raises(GitScanError, match="未找到 git 可执行文件"):
            _git("/path", "status")


def test_git_raises_on_timeout() -> None:
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value="/usr/bin/git"):
        with mock.patch(
            "plum_tools._gitrepo.repository.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="git", timeout=30),
        ):
            with pytest.raises(GitScanError, match="超时"):
                _git("/path", "status")


def test_git_raises_on_oserror() -> None:
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value="/usr/bin/git"):
        with mock.patch(
            "plum_tools._gitrepo.repository.subprocess.run",
            side_effect=OSError(errno.ENOENT, "not found"),
        ):
            with pytest.raises(GitScanError, match="无法执行 git"):
                _git("/path", "status")


def test_git_raises_on_nonzero_exit() -> None:
    result = mock.Mock(return_code=128, stdout="")
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value="/usr/bin/git"):
        with mock.patch("plum_tools._gitrepo.repository.subprocess.run", return_value=result):
            with pytest.raises(GitScanError, match="git status 失败"):
                _git("/path", "status")


def test_git_accepts_allowed_codes() -> None:
    result = mock.Mock(returncode=1, stdout="")
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value="/usr/bin/git"):
        with mock.patch("plum_tools._gitrepo.repository.subprocess.run", return_value=result):
            assert _git("/path", "symbolic-ref", "--quiet", "--short", "HEAD", allowed_codes=(0, 1)) == ""


def test_git_returns_stdout() -> None:
    result = mock.Mock(returncode=0, stdout="main\n")
    with mock.patch("plum_tools._gitrepo.repository.shutil.which", return_value="/usr/bin/git"):
        with mock.patch("plum_tools._gitrepo.repository.subprocess.run", return_value=result):
            assert _git("/path", "symbolic-ref", "--short", "HEAD") == "main\n"


@pytest.mark.parametrize(
    ("url", "repo_path", "expected"),
    [
        ("https://github.com/team/project.git", "/repo", "github.com/team/project"),
        ("https://github.com/team/project", "/repo", "github.com/team/project"),
        ("http://example.com:8080/team/project.git", "/repo", "example.com:8080/team/project"),
        ("ssh://git@github.com/team/project.git", "/repo", "github.com/team/project"),
        ("git@github.com:team/project.git", "/repo", "github.com/team/project"),
        ("file:///local/project.git", "/repo", str(Path("/local/project.git").resolve())),
        ("file://server/project.git", "/repo", "file://server/project.git"),
        ("../project.git", "/home/user/work", str(Path("/home/user/project.git").resolve())),
        ("/abs/project.git", "/repo", str(Path("/abs/project.git").resolve())),
    ],
)
def test_normalize_remote_url(url: str, repo_path: str, expected: str) -> None:
    assert normalize_remote_url(url, repo_path) == expected


def test_normalize_remote_url_rejects_missing_host() -> None:
    with pytest.raises(ValueError, match="远程 URL 缺少主机名"):
        normalize_remote_url(":///path", "/repo")


def test_normalize_remote_url_preserves_local_git_suffix() -> None:
    result = normalize_remote_url("/local/project.git", "/repo")
    assert result.endswith(".git")


def test_identify_repository_collects_errors() -> None:
    # fmt: off
    with (
        mock.patch("plum_tools._gitrepo.repository._git", side_effect=GitScanError("git rev-parse 失败")) as git_call,
    ):
        # fmt: on
        repo = _identify_repository("/bad/repo")
    assert repo.errors == ["git rev-parse 失败"]
    assert not repo.issues
    git_call.assert_called_once()


def test_identify_repository_handles_value_error() -> None:
    # fmt: off
    with (
        mock.patch("plum_tools._gitrepo.repository._git", side_effect=ValueError("bad path")) as git_call,
    ):
        # fmt: on
        repo = _identify_repository("/bad/repo")
    assert repo.errors == ["无法解析仓库路径或远程地址"]
    git_call.assert_called_once()


def test_identify_repository_sets_bare_and_worktree_flags() -> None:
    responses = [
        "true\n/repo/.git\n/repo/.git\n",
        "remote.origin.url\ngit@github.com:team/project.git\0remote.origin.pushurl\ngit@github.com:team/project.git\0",
    ]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses) as git:
        repo = _identify_repository("/repo")
    assert repo.bare is True
    assert repo.worktree is False
    assert repo.common_dir == str(Path("/repo/.git").resolve())
    assert repo.remote_url == "github.com/team/project"
    assert repo.remotes == {"origin": ["github.com/team/project"]}
    assert git.call_args_list[1].args[1:] == (
        "config",
        "--null",
        "--get-regexp",
        r"^remote\..*\.(url|pushurl)$",
    )
    assert git.call_args_list[1].kwargs == {"allowed_codes": (0, 1)}


def test_identify_repository_marks_worktree() -> None:
    responses = [
        "false\n/repo/.git\n/repo/.git/worktrees/wt\n",
        "remote.origin.url\ngit@github.com:team/project.git\0",
        "",
    ]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses):
        repo = _identify_repository("/repo")
    assert repo.worktree is True


def test_identify_repository_appends_no_remote_issue() -> None:
    responses = ["false\n/repo/.git\n/repo/.git\n", ""]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses):
        repo = _identify_repository("/repo")
    assert "未配置远程仓库" in repo.issues
    assert "no-remote" in repo.statuses


def test_identify_repository_raises_on_empty_remote_url() -> None:
    responses = ["false\n/repo/.git\n/repo/.git\n", "remote.origin.url\n\0"]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses):
        repo = _identify_repository("/repo")
    assert any("无法解析远程 origin 的地址" in error for error in repo.errors)
    assert "未配置远程仓库" not in repo.issues
    assert not repo.remotes
    assert not repo.remote_url


def test_identify_repository_skips_remote_without_valid_url() -> None:
    # 地址全部无效的远程不应进入 remotes，也不能因空列表取首地址而崩溃。
    responses = ["false\n/repo/.git\n/repo/.git\n", "remote.origin.url\n://missing-host\0"]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses):
        repo = _identify_repository("/repo")
    assert any("无法解析远程 origin 的地址" in error for error in repo.errors)
    assert repo.remotes == {}
    assert repo.remote_url == ""


def test_identify_repository_prefers_upstream_over_origin() -> None:
    responses = [
        "false\n/repo/.git\n/repo/.git\n",
        "remote.origin.url\nhttps://github.com/team/project.git\0"
        "remote.upstream.url\nhttps://gitlab.com/team/project.git\0",
    ]
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=responses):
        repo = _identify_repository("/repo")
    assert repo.remote_name == "upstream"
    assert repo.remote_url == "gitlab.com/team/project"
    assert list(repo.remotes) == ["upstream", "origin"]


def test_read_worktree_parses_status_entries() -> None:
    repo = Repository("/repo")
    output = (
        "# branch.oid abcdef123\0"
        "# branch.head main\0"
        "1 M. file1\0"
        "1 M. file2\0"
        "1 .M file3\0"
        "1 .M file4\0"
        "? untracked.txt\0"
        "u conflict.txt\0"
    )
    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo, stash=False)
    assert repo.branch == "main"
    assert "暂存 2" in repo.issues
    assert "未暂存 2" in repo.issues
    assert "未跟踪 1" in repo.issues
    assert "冲突 1" in repo.issues


def test_read_worktree_skips_rename_original_path() -> None:
    repo = Repository("/repo")
    output = "# branch.head main\02.R old.txt\0new.txt\0"
    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo, stash=False)
    assert not any("old.txt" in issue for issue in repo.issues)
    assert not any("new.txt" in issue for issue in repo.issues)


def test_read_worktree_skips_stash_when_disabled() -> None:
    repo = Repository("/repo")
    output = "# branch.head main\0# stash 2\0"
    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo, stash=False)
    assert not any("已储藏" in issue for issue in repo.issues)


def test_read_worktree_detects_detached_head() -> None:
    repo = Repository("/repo")
    output = "# branch.oid abcdef123\0# branch.head (detached)\0"
    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo, stash=False)
    assert repo.branch == "HEAD@abcdef1"
    assert "游离 HEAD" in repo.issues


def test_read_worktree_parses_stash_issue() -> None:
    repo = Repository("/repo")
    output = "# branch.head main\0# stash 3\0"
    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo, stash=True)
    assert "已储藏 3" in repo.issues


def test_read_worktree_propagates_git_error() -> None:
    repo = Repository("/repo")
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=GitScanError("git status 失败")):
        with pytest.raises(GitScanError, match="git status 失败"):
            _read_worktree(repo, stash=False)


def test_read_branches_detects_issues() -> None:
    repo = Repository("/repo", branch="main")
    output = (
        "main\0refs/remotes/origin/main\0origin/main\0ahead 2\0origin\0\n"
        "feature\0\0\0\0\0\n"
        "bugfix\0refs/remotes/origin/bugfix\0origin/bugfix\0gone\0origin\0\n"
        "local\0refs/heads/other\0other\0\0.\0\n"
    )
    _read_branches(repo, output)
    issues = repo.issues
    assert "main → origin/main：领先 2" in issues
    assert "feature：无 upstream" in issues
    assert "bugfix：upstream 已失效（origin/bugfix）" in issues
    assert "local：跟踪本地分支（other）" in issues


def test_read_branches_appends_no_commit_issue() -> None:
    repo = Repository("/repo")
    _read_branches(repo, "")
    assert "尚无提交" in repo.issues


def test_read_branches_skips_no_commit_for_detached() -> None:
    repo = Repository("/repo", branch="HEAD@abc")
    _read_branches(repo, "")
    assert "尚无提交" not in repo.issues


def test_read_bare_status_detects_detached_head() -> None:
    repo = Repository("/repo", bare=True)
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=["", "abcdef123\n"]):
        _read_bare_status(repo, stash=False)
    assert repo.branch == "HEAD@abcdef123"
    assert "游离 HEAD" in repo.issues


def test_read_bare_status_parses_branch() -> None:
    repo = Repository("/repo", bare=True)
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=["main\n"]):
        _read_bare_status(repo, stash=False)
    assert repo.branch == "main"


def test_read_bare_status_detects_stash() -> None:
    repo = Repository("/repo", bare=True)
    with mock.patch(
        "plum_tools._gitrepo.repository._git", side_effect=["main\n", "refs/stash\n", "stash@{0}\nstash@{1}\n"]
    ):
        _read_bare_status(repo, stash=True)
    assert "已储藏 2" in repo.issues


def test_read_shared_refs_skips_fetch_when_disabled() -> None:
    repo = Repository("/repo")
    with mock.patch("plum_tools._gitrepo.repository._git", return_value="") as git_call:
        refs, errors = _read_shared_refs(repo, fetch=False)
    assert errors == []
    assert refs == ""
    assert git_call.call_count == 1


def test_read_shared_refs_appends_fetch_error() -> None:
    repo = Repository("/repo")
    with mock.patch(
        "plum_tools._gitrepo.repository._git",
        side_effect=[GitScanError("fetch 失败"), ""],
    ):
        refs, errors = _read_shared_refs(repo, fetch=True)
    assert refs == ""
    assert len(errors) == 1
    assert "远程更新失败" in errors[0]


def test_read_shared_refs_appends_for_each_ref_error() -> None:
    repo = Repository("/repo")
    with mock.patch("plum_tools._gitrepo.repository._git", side_effect=GitScanError("for-each-ref 失败")):
        refs, errors = _read_shared_refs(repo, fetch=False)
    assert refs is None
    assert errors == ["for-each-ref 失败"]


def test_scan_repository_reuses_shared_future() -> None:
    shared: dict = {}
    lock = mock.MagicMock()
    with (
        mock.patch(
            "plum_tools._gitrepo.repository._identify_repository",
            side_effect=[
                Repository("/repo", common_dir="/repo/.git"),
                Repository("/worktree", common_dir="/repo/.git", worktree=True),
            ],
        ),
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=("", [])) as refs,
        mock.patch("plum_tools._gitrepo.repository._read_worktree"),
        mock.patch("plum_tools._gitrepo.repository._git", return_value="stash@{0}: 保留详情\n") as git,
    ):
        repo1 = _scan_repository("/repo", fetch=False, shared=shared, lock=lock, detail=True)
        repo2 = _scan_repository("/worktree", fetch=False, shared=shared, lock=lock, detail=True)
    refs.assert_called_once_with(repo1, False)
    assert repo1.errors == repo2.errors == []
    # 未报告 stash 数量时不查询 stash 详情。
    assert git.call_count == 0
    assert repo1.stashes == repo2.stashes == []


def test_scan_repository_reads_stash_details_only_when_present() -> None:
    shared: dict = {}
    lock = mock.MagicMock()
    repo = Repository("/repo", common_dir="/repo/.git", branch="main")
    with (
        mock.patch("plum_tools._gitrepo.repository._identify_repository", return_value=repo),
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=("", [])),
        mock.patch("plum_tools._gitrepo.repository._read_worktree") as worktree,
        mock.patch("plum_tools._gitrepo.repository._git", side_effect=GitScanError("git stash 失败")) as git,
    ):
        _scan_repository("/repo", fetch=False, shared=shared, lock=lock, stash=False, detail=True)
        assert git.call_count == 0
        worktree.side_effect = lambda target, *args, **kwargs: target.counts.update(stash=1)
        result = _scan_repository("/repo", fetch=False, shared=shared, lock=lock, stash=True, detail=True)
    # stash list 失败记为错误，不阻断后续流程。
    assert result.errors == ["git stash 失败"]
    assert git.call_count == 1
    assert git.call_args_list[0].args[1:] == ("stash", "list")


def test_scan_repository_returns_repo_without_common_dir() -> None:
    shared: dict = {}
    lock = mock.MagicMock()
    with mock.patch("plum_tools._gitrepo.repository._identify_repository", return_value=Repository("/repo")):
        repo = _scan_repository("/repo", fetch=False, shared=shared, lock=lock)
    assert repo.common_dir == ""
    assert not repo.errors


def test_scan_repository_appends_read_errors() -> None:
    shared: dict = {}
    lock = mock.MagicMock()
    with (
        mock.patch(
            "plum_tools._gitrepo.repository._identify_repository",
            return_value=Repository("/repo", common_dir="/repo/.git"),
        ),
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=(None, ["ref error"])),
        mock.patch("plum_tools._gitrepo.repository._read_worktree", side_effect=GitScanError("status 失败")),
    ):
        repo = _scan_repository("/repo", fetch=False, shared=shared, lock=lock)
    assert repo.errors == ["ref error", "status 失败"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", "无远程 / 无法识别"),
        ("/local/path", "本地路径"),
        ("file:///local", "本地路径"),
        ("github.com/team/project", "github.com"),
        ("git@github.com:team/project", "github.com"),
    ],
)
def test_remote_host(url: str, expected: str) -> None:
    assert _remote_host(url) == expected


def test_group_label_adds_duplicate_note() -> None:
    repos = [Repository("/repo", remote_url="github.com/team/project")]
    label = _group_label("github.com/team/project", repos, "remote", {"/repo"})
    assert "重复克隆" in label.plain


def test_group_label_adds_same_name_note() -> None:
    repos = [
        Repository("/one/project", remote_url="github.com/a/project"),
        Repository("/two/project", remote_url="gitlab.com/b/project"),
    ]
    label = _group_label("project", repos, "name", set())
    assert "同名仓库（远程不同）" in label.plain


def test_group_label_strips_host_prefix_for_remote_grouping() -> None:
    repos = [Repository("/repo", remote_url="github.com/team/project")]
    label = _group_label("github.com/team/project", repos, "remote", set())
    assert label.plain == "team/project"


def test_repository_cells_shows_bare_and_worktree_kinds() -> None:
    repo = Repository("/repo", bare=True)
    path_text, branch_text, remote_text, status_text = _repository_cells(repo, "remote")  # noqa
    assert "（裸仓库）" in path_text.plain

    repo2 = Repository("/repo2", worktree=True)
    path_text, *_ = _repository_cells(repo2, "remote")
    assert "（worktree）" in path_text.plain


def test_repository_cells_shows_clean_status() -> None:
    repo = Repository("/repo", bare=False)
    _, _, _, status_text = _repository_cells(repo, "remote")
    assert "工作区干净" in status_text.plain


def test_repository_cells_shows_bare_clean_status() -> None:
    repo = Repository("/repo", bare=True)
    _, _, _, status_text = _repository_cells(repo, "remote")
    assert "与跟踪引用一致" in status_text.plain


def test_repository_cells_shows_errors() -> None:
    repo = Repository("/repo", errors=["git status 失败"])
    _, _, _, status_text = _repository_cells(repo, "remote")
    assert "检查失败" in status_text.plain


def test_repository_cells_shows_remote_url_for_name_grouping() -> None:
    repo = Repository("/repo", remote_name="origin", remote_url="github.com/team/project")
    _, _, remote_text, _ = _repository_cells(repo, "name")
    assert "github.com/team/project" in remote_text.plain


def test_collect_repositories_processes_all_paths(tmp_path: Path) -> None:
    repos = [Repository("/one/repo", common_dir="/one/.git"), Repository("/two/repo", common_dir="/two/.git")]
    with (
        mock.patch("plum_tools._gitrepo.scanner.iter_repositories", return_value=iter(["/one/repo", "/two/repo"])),
        mock.patch("plum_tools._gitrepo.repository._identify_repository", side_effect=repos),
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=("", [])),
        mock.patch("plum_tools._gitrepo.repository._read_worktree"),
    ):
        result = _collect_repositories(["/projects"], [], fetch=False)
    assert result == sorted(repos, key=lambda repo: repo.path)


def test_collect_repositories_with_progress(tmp_path: Path) -> None:
    repo = Repository("/one/repo", common_dir="/one/.git")
    progress = mock.MagicMock()

    def fake_iter(
        paths: list[str],
        errors: list[DirectoryScanError],
        exclude: tuple[str, ...],
        progress: Any = None,
        max_depth: int = 0,
    ) -> Generator[str, None, None]:
        if progress is not None:
            progress.discovered(True)
        yield "/one/repo"

    with (
        mock.patch("plum_tools._gitrepo.scanner.iter_repositories", side_effect=fake_iter),
        mock.patch("plum_tools._gitrepo.repository._identify_repository", return_value=repo),
        mock.patch("plum_tools._gitrepo.repository._read_shared_refs", return_value=("", [])),
        mock.patch("plum_tools._gitrepo.repository._read_worktree"),
    ):
        result = _collect_repositories(["/projects"], [], fetch=False, progress=progress)
    assert result == [repo]
    progress.discovered.assert_called_once_with(True)
    progress.checked.assert_called_once_with(False)
    progress.finish_discovery.assert_called_once()


def test_scan_json_repositories_produces_enriched_rows() -> None:
    from plum_tools._gitrepo.models import _ScanReport

    repos = [
        Repository(
            "/one/repo", common_dir="/one/.git", remote_url="github.com/team/project", bare=True, issues=["已储藏 1"]
        ),
        Repository("/two/repo", common_dir="/two/.git", remote_url="gitlab.com/team/repo", errors=["failed"]),
    ]
    grouped = {
        "github.com": {"team/project": [repos[0]]},
        "gitlab.com": {"team/repo": [repos[1]]},
    }
    report = _ScanReport(grouped, {"/one/repo"}, {})
    rows = _scan_json_repositories(report)

    assert len(rows) == 2
    assert rows[0]["kind"] == "bare"
    assert rows[0]["duplicate_clone"] is True
    assert rows[0]["has_issues"] is True
    assert rows[0]["failed"] is False
    assert rows[1]["kind"] == "normal"
    assert rows[1]["failed"] is True
    assert rows[1]["host"] == "gitlab.com"


def test_git_raises_timeout_error(tmp_path: Path) -> None:
    """验证 _git 在超时时抛出 GitScanError。"""
    with (
        mock.patch("shutil.which", return_value="/usr/bin/git"),
        mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 30)),
    ):
        with pytest.raises(GitScanError, match="超时"):
            _git(str(tmp_path), "status")


def test_git_raises_when_executable_not_found(tmp_path: Path) -> None:
    """验证 _git 在未找到 git 可执行文件时抛出 GitScanError。"""
    with mock.patch("shutil.which", return_value=None):
        with pytest.raises(GitScanError, match="未找到 git"):
            _git(str(tmp_path), "status")


def test_git_raises_on_non_zero_exit(tmp_path: Path) -> None:
    """验证 _git 在非零退出码时抛出 GitScanError。"""
    mock_result = mock.MagicMock()
    mock_result.returncode = 1
    mock_result.stdout = ""
    with (
        mock.patch("shutil.which", return_value="/usr/bin/git"),
        mock.patch("subprocess.run", return_value=mock_result),
    ):
        with pytest.raises(GitScanError, match="失败"):
            _git(str(tmp_path), "status")


def test_walk_directories_deduplicates_roots(tmp_path: Path) -> None:
    """验证 walk_directories 对已访问的根目录去重。"""
    # 创建嵌套目录结构，其中一个目录通过多次路径引用
    (tmp_path / "sub1").mkdir()
    (tmp_path / "sub1" / "sub2").mkdir()

    results = list(walk_directories([str(tmp_path), str(tmp_path / "sub1")], []))
    roots = [root for root, _, _ in results]

    # sub1 只应出现一次
    assert roots.count(str(tmp_path / "sub1")) == 1
    assert str(tmp_path) in roots


def test_walk_directories_respects_max_depth(tmp_path: Path) -> None:
    """验证 max_depth 限制向下遍历层数，0 表示不限制。"""
    deep = tmp_path / "a" / "b" / "c"
    deep.mkdir(parents=True)

    limited = {root for root, _, _ in walk_directories([str(tmp_path)], [], max_depth=2)}
    unlimited = {root for root, _, _ in walk_directories([str(tmp_path)], [])}

    assert str(tmp_path) in limited
    assert str(tmp_path / "a") in limited
    assert str(tmp_path / "a" / "b") in limited
    assert str(deep) not in limited
    assert str(deep) in unlimited


def test_iter_repositories_skips_repos_beyond_max_depth(tmp_path: Path) -> None:
    """验证 iter_repositories 在 max_depth 之外不再发现仓库。"""
    shallow = tmp_path / "shallow"
    shallow.mkdir()
    (shallow / ".git").mkdir()
    deep = tmp_path / "a" / "b" / "c" / "repo"
    deep.mkdir(parents=True)
    (deep / ".git").mkdir()

    repos = list(iter_repositories([str(tmp_path)], [], max_depth=2))

    assert repos == [str(shallow)]


def test_iter_repositories_detects_bare_repo(tmp_path: Path) -> None:
    """验证 iter_repositories 识别裸仓库（无 .git 但有 HEAD/config/objects）。"""
    bare_repo = tmp_path / "bare.git"
    bare_repo.mkdir()
    (bare_repo / "HEAD").write_text("ref: refs/heads/main\n")
    (bare_repo / "config").write_text("[core]\n\tbare = true\n")
    (bare_repo / "objects").mkdir()

    repos = list(iter_repositories([str(tmp_path)], []))

    assert str(bare_repo) in repos


def test_iter_repositories_updates_progress(tmp_path: Path) -> None:
    """验证 iter_repositories 通过 progress 更新发现数量。"""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".git").mkdir()

    progress = mock.MagicMock()
    repos = list(iter_repositories([str(tmp_path)], [], progress=progress))

    assert str(repo_dir) in repos
    # walk_directories 会遍历多个目录，discovered 会被多次调用
    assert progress.discovered.call_count >= 1
    assert mock.call(True) in progress.discovered.call_args_list


def test_normalize_remote_url_handles_ipv6() -> None:
    """验证 normalize_remote_url 正确处理 IPv6 地址。"""
    url = "http://[2001:db8::1]:8080/team/project.git"
    normalized = normalize_remote_url(url, "/repo")

    assert normalized == "[2001:db8::1]:8080/team/project"


def test_read_worktree_skips_rename_source(tmp_path: Path) -> None:
    """验证 _read_worktree 跳过重命名源路径。"""
    repo = Repository(str(tmp_path))
    # -z 模式下重命名记录：状态码 2 + 新路径 + 旧路径，另加一个修改记录
    output = "2  new_name\0old_name\01  modified\0"

    with mock.patch("plum_tools._gitrepo.repository._git", return_value=output):
        _read_worktree(repo)

    # 应识别修改状态，跳过旧路径（不作为单独状态记录）
    assert any("暂存" in issue for issue in repo.issues)
    assert "old_name" not in " ".join(repo.issues)


def test_read_shared_refs_propagates_exception(tmp_path: Path) -> None:
    """验证共享 future 异常能被正确传递。"""
    from threading import Lock

    repo = Repository(str(tmp_path), common_dir="/shared/.git")
    shared: dict = {}
    lock = Lock()

    with mock.patch("plum_tools._gitrepo.repository._identify_repository", return_value=repo):
        with mock.patch("plum_tools._gitrepo.repository._read_shared_refs", side_effect=GitScanError("fetch 失败")):
            with pytest.raises(GitScanError, match="fetch 失败"):
                _scan_repository(str(tmp_path), True, shared, lock)

    # 异常应设置到 future 中
    assert shared["/shared/.git"].exception() is not None


def test_remote_host_handles_invalid_url() -> None:
    """验证 _remote_host 在 URL 解析失败时回退到简单分割。"""
    # 构造一个可能引发 ValueError 的 URL
    result = _remote_host("http://[invalid::ipv6::address/path")

    # 应回退到简单分割，返回 scheme 部分
    assert result == "http"


def test_repository_cells_compact_mode_for_bare() -> None:
    """验证 _repository_cells 紧凑模式下裸仓库状态文案。"""
    repo = Repository("/repo", bare=True)
    _, _, _, status_text = _repository_cells(repo, "remote", compact=True)

    assert "跟踪一致" in status_text.plain
    assert "工作区干净" not in status_text.plain


def test_repository_cells_compact_mode_for_clean_repo() -> None:
    """验证 _repository_cells 紧凑模式下干净仓库状态文案。"""
    repo = Repository("/repo")
    _, _, _, status_text = _repository_cells(repo, "remote", compact=True)

    assert "干净 / 跟踪一致" in status_text.plain


def test_print_directory_errors_compact_mode() -> None:
    """验证 print_directory_errors 紧凑模式下使用紧凑表格。"""
    from plum_tools._gitrepo.models import DirectoryScanError
    from plum_tools._gitrepo.reporting import print_directory_errors

    errors = [
        DirectoryScanError("/bad1", "权限不足"),
        DirectoryScanError("/bad2", "不存在"),
    ]
    output = StringIO()
    console = Console(file=output, width=200)

    print_directory_errors(console, errors, compact=True)

    rendered = output.getvalue()
    assert "目录扫描错误" in rendered
    assert "/bad1" in rendered
    assert "权限不足" in rendered


def test_repository_cells_with_multiple_errors() -> None:
    """验证 _repository_cells 在多个错误时正确换行。"""
    repo = Repository("/repo", errors=["错误1", "错误2"])
    _, _, _, status_text = _repository_cells(repo, "remote")

    # 应包含两个错误信息，且有换行分隔
    assert "检查失败：错误1" in status_text.plain
    assert "检查失败：错误2" in status_text.plain
    assert "\n" in status_text.plain


def test_print_host_table_compact_mode() -> None:
    """验证 _print_host_table 紧凑模式下使用紧凑表格。"""
    from plum_tools._gitrepo.reporting import _print_host_table

    repos = [Repository("/repo", common_dir="/repo/.git", remote_url="github.com/team/project")]
    groups = {"team/project": repos}
    output = StringIO()
    console = Console(file=output, width=200)

    _print_host_table(console, "github.com", groups, "remote", set(), compact=True)

    rendered = output.getvalue()
    assert "github.com" in rendered
    assert "/repo" in rendered


def test_collect_repositories_handles_keyboard_interrupt() -> None:
    """验证 _collect_repositories 在键盘中断时取消所有任务。"""
    from concurrent.futures import Future

    mock_future = mock.MagicMock(spec=Future)
    # 让 done() 返回 False，确保 future 保留在 pending 集合中
    mock_future.done.return_value = False

    # 让 iter_repositories 在遍历时抛出 KeyboardInterrupt
    def mock_iter(*args: Any, **kwargs: Any) -> Generator[str, None, None]:
        yield "/repo1"
        raise KeyboardInterrupt

    with (
        mock.patch("plum_tools._gitrepo.scanner.iter_repositories", side_effect=mock_iter),
        mock.patch("plum_tools._gitrepo.scanner.ThreadPoolExecutor") as mock_executor,
        mock.patch("plum_tools._gitrepo.scanner.cancel_current") as mock_cancel,
    ):
        mock_pool = mock.MagicMock()
        mock_pool.submit.return_value = mock_future
        mock_executor.return_value.__enter__.return_value = mock_pool

        with pytest.raises(KeyboardInterrupt):
            _collect_repositories(["/projects"], [], fetch=False)

        # 应调用 cancel_current 和 future.cancel
        mock_cancel.assert_called_once()
        assert mock_future.cancel.called


def test_iter_repositories_descends_into_meta_workspace(tmp_path: Path) -> None:
    """meta 容器仓库（含 .meta.yaml 文件）自身被发现且继续下钻子仓库，普通仓库仍停止下钻。"""
    meta_root = tmp_path / "workspace"
    (meta_root / ".git").mkdir(parents=True)
    (meta_root / ".meta.yaml").write_text("projects: {}\n", encoding="utf-8")

    # 一级子仓库与深层子仓库
    child_a = meta_root / "app-a"
    (child_a / ".git").mkdir(parents=True)
    # 普通子仓库内的嵌套克隆仍应被跳过
    (child_a / "nested" / ".git").mkdir(parents=True)

    child_b = meta_root / "frontend" / "web"
    (child_b / ".git").mkdir(parents=True)

    # 嵌套 meta 容器仓库及其子仓库
    nested_meta = meta_root / "sub-meta"
    (nested_meta / ".git").mkdir(parents=True)
    (nested_meta / ".meta.yaml").write_text("projects: {}\n", encoding="utf-8")
    nested_child = nested_meta / "service"
    (nested_child / ".git").mkdir(parents=True)

    # 普通仓库里名为 .meta.yaml 的目录不算 meta 容器标记
    normal_repo = tmp_path / "normal"
    (normal_repo / ".git").mkdir(parents=True)
    (normal_repo / ".meta.yaml").mkdir()
    (normal_repo / "inner" / ".git").mkdir(parents=True)

    errors: list[DirectoryScanError] = []
    discovered = sorted(iter_repositories([str(tmp_path)], errors))
    assert errors == []
    assert discovered == sorted(
        str(path.resolve()) for path in (meta_root, child_a, child_b, nested_meta, nested_child, normal_repo)
    )
