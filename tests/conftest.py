"""pytest 共享夹具，稳定终端宽度并隔离 Git 环境变量。"""

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)  # noqa
def _stable_terminal_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定终端宽度，避免环境 COLUMNS 落在 rich 折叠区间导致渲染输出不稳定。"""
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture(autouse=True)  # noqa
def _isolate_git_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离提交 hook 或 worktree 注入的 GIT_* 环境变量，避免测试污染宿主仓库。"""
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repository_roots(tmp_path: Path) -> tuple[Path, Path]:
    """在临时路径创建覆盖四种状态的 owner/repo 目录，返回两个根目录。"""
    first = tmp_path / "python projects"
    second = tmp_path / "web"
    for directory in (
        first / "alice/both",
        second / "upstream/base-both",
        first / "alice/fork",
        second / "upstream/base-parent",
    ):
        directory.mkdir(parents=True)
    return first, second
