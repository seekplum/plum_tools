"""测试 _pmerge 的扫描、层级规则、忽略与冲突检测。"""

from __future__ import annotations

from pathlib import Path

import pytest

from plum_tools._pmerge.constants import DEFAULT_IGNORE_NAMES, ConflictKind, EntryKind
from plum_tools._pmerge.scanner import resolve_and_validate_roots, scan_merge


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _touch(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_scan_depth_3_merges_same_domain_and_group(tmp_path: Path) -> None:
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    _mkdir(web / "meideng.net" / "doudian" / "doudian-light-app")
    py_repos = [
        "doudian-callback",
        "doudian-fe",
        "doudian-fs",
        "doudian-op",
        "doudian-web",
        "tma-demo",
        "yili-miniapp",
    ]
    for name in py_repos:
        repo = _mkdir(py / "meideng.net" / "doudian" / name)
        _mkdir(repo / ".git")

    plan = scan_merge((web, py), dest, depth=3, ignore=DEFAULT_IGNORE_NAMES)

    assert not plan.conflicts
    assert len(plan.items) == 8
    assert {item.rel_path for item in plan.items} == {
        "meideng.net/doudian/doudian-light-app",
        *(f"meideng.net/doudian/{name}" for name in py_repos),
    }
    assert all(item.depth == 3 and item.kind == EntryKind.DIR for item in plan.items)


def test_scan_depth_2_detects_duplicate_group_conflict(tmp_path: Path) -> None:
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    _mkdir(web / "meideng.net" / "doudian" / "doudian-light-app")
    _mkdir(py / "meideng.net" / "doudian" / "doudian-callback")

    plan = scan_merge((web, py), dest, depth=2, ignore=DEFAULT_IGNORE_NAMES)

    assert len(plan.conflicts) == 1
    conflict = plan.conflicts[0]
    assert conflict.kind == ConflictKind.DUPLICATE_SOURCE
    assert conflict.rel_path == "meideng.net/doudian"
    assert set(conflict.sources) == {
        web / "meideng.net" / "doudian",
        py / "meideng.net" / "doudian",
    }


def test_shallow_files_migrate_and_check_duplicates(tmp_path: Path) -> None:
    src_a = _mkdir(tmp_path / "A")
    src_b = _mkdir(tmp_path / "B")
    dest = tmp_path / "dest"

    _touch(src_a / "notes.txt", "a")
    _touch(src_a / "meideng.net" / "README.md", "readme")
    _touch(src_b / "meideng.net" / "README.md", "dup")
    _mkdir(src_b / "meideng.net" / "doudian" / "app")

    plan = scan_merge((src_a, src_b), dest, depth=3, ignore=DEFAULT_IGNORE_NAMES)

    rel_paths = {item.rel_path: item for item in plan.items}
    assert rel_paths["notes.txt"].kind == EntryKind.FILE
    assert rel_paths["notes.txt"].depth == 1
    assert len(plan.conflicts) == 1
    assert plan.conflicts[0].kind == ConflictKind.DUPLICATE_SOURCE
    assert plan.conflicts[0].rel_path == "meideng.net/README.md"


def test_shallow_git_repo_blocked_while_target_depth_git_allowed(tmp_path: Path) -> None:
    src = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    shallow_repo = _mkdir(src / "standalone-repo")
    _mkdir(shallow_repo / ".git")
    _touch(shallow_repo / "src" / "app.py")

    level2_repo = _mkdir(src / "github.com" / "repo-at-2")
    _touch(level2_repo / ".git", "gitdir: /tmp/worktree")

    level3_repo = _mkdir(src / "github.com" / "org" / "repo-at-3")
    _mkdir(level3_repo / ".git")

    plan = scan_merge((src,), dest, depth=3, ignore=DEFAULT_IGNORE_NAMES)

    assert len(plan.items) == 1
    assert plan.items[0].rel_path == "github.com/org/repo-at-3"
    assert len(plan.conflicts) == 2
    assert {c.kind for c in plan.conflicts} == {ConflictKind.SHALLOW_GIT_REPO}
    assert {c.rel_path for c in plan.conflicts} == {"standalone-repo", "github.com/repo-at-2"}


def test_ignore_patterns_and_no_default_ignore(tmp_path: Path) -> None:
    src_a = _mkdir(tmp_path / "A")
    src_b = _mkdir(tmp_path / "B")
    dest = tmp_path / "dest"

    _touch(src_a / ".DS_Store")
    _touch(src_b / ".DS_Store")
    _touch(src_a / "meideng.net" / "._meta")
    _mkdir(src_a / "meideng.net" / "doudian" / "app")

    plan_with_ignore = scan_merge((src_a, src_b), dest, depth=3, ignore=(".DS_Store", "._*"))
    assert not plan_with_ignore.conflicts
    assert len(plan_with_ignore.items) == 1
    assert len(plan_with_ignore.ignored_paths) == 3

    plan_no_ignore = scan_merge((src_a, src_b), dest, depth=3, ignore=())
    assert any(c.kind == ConflictKind.DUPLICATE_SOURCE and c.rel_path == ".DS_Store" for c in plan_no_ignore.conflicts)


def test_target_exists_parent_conflict_and_path_overlap(tmp_path: Path) -> None:
    src_a = _mkdir(tmp_path / "A")
    src_b = _mkdir(tmp_path / "B")
    dest = _mkdir(tmp_path / "dest")

    # 目标已存在
    _mkdir(src_a / "d1" / "g1" / "repo1")
    _mkdir(dest / "d1" / "g1" / "repo1")

    # 目标父路径是文件
    _mkdir(src_a / "d2" / "g2" / "repo2")
    _touch(dest / "d2")

    # 源之间路径重叠：src_a 深度 2 是文件，src_b 深度 3 在其下方
    _touch(src_a / "d3" / "item")
    _mkdir(src_b / "d3" / "item" / "child")

    plan = scan_merge((src_a, src_b), dest, depth=3, ignore=DEFAULT_IGNORE_NAMES)
    kinds = {c.kind for c in plan.conflicts}
    assert ConflictKind.TARGET_EXISTS in kinds
    assert ConflictKind.TARGET_PARENT_CONFLICT in kinds
    assert ConflictKind.PATH_OVERLAP in kinds


def test_symlink_is_not_followed(tmp_path: Path) -> None:
    src = _mkdir(tmp_path / "src")
    external = _mkdir(tmp_path / "external")
    _touch(external / "secret.txt")
    dest = tmp_path / "dest"

    link = src / "meideng.net" / "link-dir"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(external)

    plan = scan_merge((src,), dest, depth=3, ignore=DEFAULT_IGNORE_NAMES)
    assert not plan.conflicts
    assert len(plan.items) == 1
    assert plan.items[0].kind == EntryKind.SYMLINK
    assert plan.items[0].depth == 2


def test_validate_roots_rejects_invalid_combinations(tmp_path: Path) -> None:
    a = _mkdir(tmp_path / "a")
    a_sub = _mkdir(a / "sub")
    file_path = _touch(tmp_path / "plain.txt")
    dest = tmp_path / "dest"

    with pytest.raises(ValueError, match="源目录不存在"):
        resolve_and_validate_roots([str(tmp_path / "missing")], str(dest))

    with pytest.raises(ValueError, match="源路径不是目录"):
        resolve_and_validate_roots([str(file_path)], str(dest))

    with pytest.raises(ValueError, match="目标路径已存在且不是目录"):
        resolve_and_validate_roots([str(a)], str(file_path))

    with pytest.raises(ValueError, match="重复或存在包含关系"):
        resolve_and_validate_roots([str(a), str(a_sub)], str(dest))

    with pytest.raises(ValueError, match="不能相同或互相包含"):
        resolve_and_validate_roots([str(a)], str(a_sub))
