"""
#=============================================================================
#  ProjectName: plum-tools
#     FileName: test_git
#         Desc: 测试git相关操作函数
#       Author: seekplum
#        Email: 1131909224m@sina.cn
#     HomePage: seekplum.github.io
#       Create: 2019-04-03 23:28
#=============================================================================
"""

import os
from pathlib import Path
from unittest import mock

import pytest

from plum_tools.utils.git import (
    check_is_git_repository,
    check_repository_modify_status,
    check_repository_stash,
    get_current_branch_name,
    normalize_remote_url,
    parse_remote_config_output,
    parse_remote_owner_repo,
    read_repository_remotes,
    select_repository_remote,
)
from plum_tools.utils.utils import cd
from tests.common import make_temp_dir


@pytest.mark.parametrize(
    "mock_data, data",
    [
        ("release-1.0.0", "release-1.0.0"),
        ("release-1.0.0 ", "release-1.0.0"),
        ("release-1.0.0  ", "release-1.0.0"),
        (" release-1.0.0", "release-1.0.0"),
        ("  release-1.0.0", "release-1.0.0"),
    ],
)
def test_get_current_branch_name(mock_data: str, data: str) -> None:
    with mock.patch("plum_tools.utils.git.run_cmd", return_value=mock_data) as m:
        assert get_current_branch_name() == data
        m.assert_called_with("git rev-parse --abbrev-ref HEAD")


def test_check_is_git_repository_with_is_repository() -> None:
    with make_temp_dir() as temp_dir:
        with cd(temp_dir):
            os.makedirs(".git")
        assert check_is_git_repository(temp_dir)


def test_check_is_git_repository_with_empty_directory() -> None:
    with make_temp_dir() as temp_dir:
        assert not check_is_git_repository(temp_dir)


def test_check_is_git_repository_with_not_repository() -> None:
    with make_temp_dir() as temp_dir:
        with cd(temp_dir):
            with open(".git", "w+", encoding="utf-8") as f:
                f.write("")
        assert not check_is_git_repository(temp_dir)


@pytest.mark.parametrize(
    "status_output",
    [
        '"git pull"',
        '"git push"',
    ],
)
def test_check_repository_modify_status_with_pull_or_push(status_output: str) -> None:
    with mock.patch("plum_tools.utils.git.run_cmd", return_value=status_output) as m:
        with make_temp_dir() as temp_dir:
            assert check_repository_modify_status(temp_dir)
        m.assert_called_with("git status")


@pytest.mark.parametrize(
    "status_output, short_output, result",
    [
        ("", "", False),
        ("", "xx", True),
    ],
)
def test_check_repository_modify_status(status_output: str, short_output: str, result: bool) -> None:
    def run_cmd(cmd: str) -> str:
        data = {"git status": status_output, "git status -s": short_output}
        return data[cmd]

    with mock.patch("plum_tools.utils.git.run_cmd", new=run_cmd):
        with make_temp_dir() as temp_dir:
            r, output = check_repository_modify_status(temp_dir)
            assert result == r
            assert output == status_output


@pytest.mark.parametrize(
    "stash_output, result",
    [
        ("", False),
        ("xx", True),
    ],
)
def test_check_repository_stash(stash_output: str, result: bool) -> None:
    with mock.patch("plum_tools.utils.git.run_cmd", return_value=stash_output) as m:
        with make_temp_dir() as temp_dir:
            r, output = check_repository_stash(temp_dir)
            assert result == r
            assert output == stash_output
            m.assert_called_with("git stash list")


@pytest.mark.parametrize(
    "raw_url, expected",
    [
        ("git@gitlab.woqutech.com:product-ui/qdeploy.git", (("product-ui",), "qdeploy")),
        ("https://gitlab.woqutech.com/group/sub/qdata-cloud.git", (("group", "sub"), "qdata-cloud")),
        ("ssh://git@gitlab.woqutech.com:2222/team/repo.git", (("team",), "repo")),
        ("https://github.com/only-repo.git", None),
        ("/tmp/local-repo.git", None),
        ("file:///tmp/local-repo.git", None),
    ],
)
def test_parse_remote_owner_repo(raw_url: str, expected: tuple[tuple[str, ...], str] | None) -> None:
    normalized = normalize_remote_url(raw_url, "/repo")
    assert parse_remote_owner_repo(normalized) == expected


def test_parse_remote_config_output_and_select_priority() -> None:
    config_output = (
        "remote.upstream.url\ngit@gitlab.woqutech.com:org/demo.git\0"
        "remote.origin.url\ngit@gitlab.woqutech.com:product-ui/demo.git\0"
        "remote.origin.pushurl\ngit@gitlab.woqutech.com:product-ui/demo.git\0"
        "remote.broken.url\n   \0"
    )
    remotes, errors, matched = parse_remote_config_output(config_output, "/repo")
    assert matched is True
    assert errors == ["无法解析远程 broken 的地址"]
    assert remotes == {
        "upstream": ["gitlab.woqutech.com/org/demo"],
        "origin": ["gitlab.woqutech.com/product-ui/demo"],
    }
    assert select_repository_remote(remotes) == ("origin", "gitlab.woqutech.com/product-ui/demo")
    assert select_repository_remote(remotes, preferred="upstream") == ("upstream", "gitlab.woqutech.com/org/demo")
    assert select_repository_remote(remotes, preferred="missing") == ("origin", "gitlab.woqutech.com/product-ui/demo")


def test_read_repository_remotes_handles_missing_git(tmp_path: Path) -> None:
    with mock.patch("plum_tools.utils.git.shutil.which", return_value=None):
        remotes, errors = read_repository_remotes(tmp_path)
    assert remotes == {}
    assert errors == ["未找到 git 可执行文件"]
