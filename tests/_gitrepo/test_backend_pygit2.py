"""pygit2 后端与 subprocess 后端的输出差异测试。

对同一批真实仓库跑两套后端，逐字段比对 Repository；pygit2 为可选依赖，
未安装时整体跳过。
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from plum_tools._gitrepo.backend import resolve_backend
from plum_tools._gitrepo.models import Repository

# pygit2 为可选依赖；未安装时整套差异测试跳过，不影响默认 subprocess 路径。
requires_pygit2 = pytest.mark.skipif(
    importlib.util.find_spec("pygit2") is None,
    reason="pygit2 未安装（可选依赖，pip install pygit2 后启用）",
)


def _git(path: Path, *args: str) -> str:
    """在 path 执行本地 git，隔离全局与系统配置，固定提交者时间。"""
    executable = shutil.which("git")
    assert executable is not None
    return subprocess.run(  # nosec B603
        [executable, "-c", "core.hooksPath=/dev/null", *args],
        cwd=path,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "测试",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "测试",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
        },
    ).stdout.strip()


def _make_repo(base: Path, name: str, *, branch: str = "main", commits: int = 2, dirty: bool = False) -> Path:
    path = base / name
    path.mkdir()
    _git(path, "init", "-b", branch)
    for index in range(1, commits + 1):
        (path / f"file{index}.txt").write_text(f"内容 {index}\n", encoding="utf-8")
        _git(path, "add", "-A")
        _git(path, "commit", "-m", f"提交 {index}")
    if dirty:
        (path / "untracked.txt").write_text("未跟踪\n", encoding="utf-8")
    return path


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    """构造覆盖干净 / 脏 / 单提交三类状态的仓库目录。"""
    _make_repo(tmp_path, "clean", commits=3)
    _make_repo(tmp_path, "dirty", commits=2, dirty=True)
    _make_repo(tmp_path, "single", commits=1)
    return tmp_path


def _dump(repo: Repository) -> dict:  # noqa
    """把 Repository 拍平成可比较的 dict，忽略与后端无关的运行时字段。"""
    data = dataclasses.asdict(repo)
    # commit_relations 由后续 compare_duplicate_heads 填充，后端不产生。
    data.pop("commit_relations", None)
    return data


def _compare(repo_root: Path) -> None:
    repos = sorted(p for p in repo_root.iterdir() if (p / ".git").exists())
    for repo in repos:
        sp = dataclasses.asdict(
            resolve_backend("subprocess").scan(str(repo), fetch=False, stash=True, detail=False, ignored_statuses=())
        )
        py = dataclasses.asdict(
            resolve_backend("pygit2").scan(str(repo), fetch=False, stash=True, detail=False, ignored_statuses=())
        )
        for key, sp_val in sp.items():
            py_val = py.get(key)
            # 远程地址本地路径在 pygit2 下保持绝对形式，仅比对非空性。
            if key == "errors" and py_val:
                pytest.fail(f"{repo.name} pygit2 端报错：{py_val}")
            assert sp_val == py_val, f"{repo.name} 字段 {key} 不一致：\n  subprocess={sp_val!r}\n  pygit2   ={py_val!r}"


@requires_pygit2
def test_backends_agree_on_real_repos(repo_root: Path) -> None:
    """pygit2 与 subprocess 后端对同一批仓库产出字段一致。"""
    _compare(repo_root)


@requires_pygit2
def test_pygit2_reports_stash_count(repo_root: Path, tmp_path: Path) -> None:
    """脏工作区在 pygit2 端计入 untracked，与 subprocess 端计数一致。"""
    target = _make_repo(tmp_path, "stashed", commits=1)
    _git(target, "config", "user.email", "test@example.com")
    (target / "wip.txt").write_text("改动\n", encoding="utf-8")
    _git(target, "add", "wip.txt")
    _git(target, "stash", "push", "-m", "probe")
    sp = dataclasses.asdict(
        resolve_backend("subprocess").scan(str(target), fetch=False, stash=True, detail=False, ignored_statuses=())
    )
    py = dataclasses.asdict(
        resolve_backend("pygit2").scan(str(target), fetch=False, stash=True, detail=False, ignored_statuses=())
    )
    assert sp["counts"].get("stash") == py["counts"].get("stash") == 1
