"""扫描多个目录下的 Git 仓库，并按远端 owner/repo 规范生成目录整理计划。"""

from __future__ import annotations

import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plum_tools._pmerge.constants import EntryKind, PlanMode
from plum_tools._pmerge.models import Conflict, MergeOptions, MergePlan, MoveItem
from plum_tools._pmerge.scanner import detect_item_conflicts, matches_ignore
from plum_tools.utils.git import parse_remote_owner_repo, read_repository_remotes, select_repository_remote
from plum_tools.utils.printer import display_path

# 限制并发 git 子进程数，避免大目录扫描耗尽系统资源。
_MAX_WORKERS = 16


def _common_dest_root(sources: tuple[Path, ...]) -> Path:
    """计算所有源目录的公共父目录，作为树形预览与相对路径的统一根。"""
    if len(sources) == 1:
        return sources[0]
    return Path(os.path.commonpath([str(src) for src in sources]))


def _walk_git_repos(
    src_root: Path,
    directory: Path,
    ignore: tuple[str, ...],
    repos: list[tuple[Path, Path]],
    ignored_paths: list[Path],
) -> None:
    entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    for entry in entries:
        entry_path = Path(entry.path)
        if matches_ignore(entry.name, ignore):
            ignored_paths.append(entry_path)
            continue
        st = os.lstat(entry_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        if os.path.lexists(entry_path / ".git"):
            repos.append((src_root, entry_path))
            continue
        _walk_git_repos(src_root, entry_path, ignore, repos, ignored_paths)


def discover_git_repositories(
    sources: tuple[Path, ...],
    ignore: tuple[str, ...],
) -> tuple[list[tuple[Path, Path]], list[Path], list[str]]:
    """递归扫描多个源目录下的 Git 仓库，发现仓库后不再深入其工作区。"""
    repos: list[tuple[Path, Path]] = []
    ignored_paths: list[Path] = []
    notes: list[str] = []
    for src_root in sources:
        if os.path.lexists(src_root / ".git"):
            notes.append(f"跳过扫描根目录自身（已是 Git 仓库）: {display_path(src_root)}")
            continue
        _walk_git_repos(src_root, src_root, ignore, repos, ignored_paths)
    repos.sort(key=lambda pair: str(pair[1]))
    return repos, ignored_paths, notes


def compute_normalized_target(
    repo_path: Path,
    owner_parts: tuple[str, ...],
) -> Path | None:
    """按完整 owner 规范计算目标路径并保留当前仓库目录名；已符合规范时返回 None。

    保留仓库原有容器父目录（如域名目录）与当前仓库目录名，并复用父路径末尾已匹配的 owner 前缀避免目录套娃。
    """
    parent_parts = repo_path.parent.parts
    if len(parent_parts) >= len(owner_parts) and parent_parts[-len(owner_parts) :] == owner_parts:
        return None

    matched_prefix = 0
    for length in range(min(len(owner_parts), len(parent_parts)), 0, -1):
        if parent_parts[-length:] == owner_parts[:length]:
            matched_prefix = length
            break

    missing_owner = owner_parts[matched_prefix:]
    return repo_path.parent.joinpath(*missing_owner, repo_path.name)


def _read_all_remotes(
    repos: list[tuple[Path, Path]],
) -> list[tuple[dict[str, list[str]], list[str]]]:
    if not repos:
        return []
    workers = min(_MAX_WORKERS, len(repos))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda pair: read_repository_remotes(pair[1]), repos))


class _NormalizeCollector:
    """汇总单个或多个源目录下 Git 仓库的规范化评估结果。"""

    def __init__(self, dest: Path, preferred_remote: str | None) -> None:
        self.dest = dest
        self.preferred_remote = preferred_remote
        self.items: list[MoveItem] = []
        self.conflicts: list[Conflict] = []
        self.skipped_notes: list[str] = []
        self.compliant_count = 0

    def evaluate(
        self,
        src_root: Path,
        repo_path: Path,
        remotes: dict[str, list[str]],
        read_errors: list[str],
    ) -> None:
        """评估单个 Git 仓库并将结果记入对应分类。"""
        selected = select_repository_remote(remotes, preferred=self.preferred_remote)
        if selected is None:
            reason = "；".join(read_errors) if read_errors else "未配置 remote"
            self.skipped_notes.append(f"跳过 {display_path(repo_path)}（{reason}）")
            return

        parsed = parse_remote_owner_repo(selected[1])
        if parsed is None:
            self.skipped_notes.append(f"跳过 {display_path(repo_path)}（远程地址不含 owner/repo: {selected[1]}）")
            return

        dst_path = compute_normalized_target(repo_path, parsed[0])
        if dst_path is None:
            self.compliant_count += 1
            return

        rel_path = dst_path.relative_to(self.dest).as_posix()
        st = os.lstat(repo_path)
        self.items.append(
            MoveItem(
                src=repo_path,
                dst=dst_path,
                src_root=src_root,
                rel_path=rel_path,
                depth=len(Path(rel_path).parts),
                kind=EntryKind.DIR,
                identity=(st.st_dev, st.st_ino),
                is_git_repo=True,
            )
        )


def scan_normalize(
    sources: tuple[Path, ...],
    ignore: tuple[str, ...],
    *,
    preferred_remote: str | None = None,
) -> MergePlan:
    """扫描多个源目录中的 Git 仓库，生成 owner/repo 目录规范化迁移计划。"""
    dest = _common_dest_root(sources)
    repos, ignored_paths, root_notes = discover_git_repositories(sources, ignore)
    collector = _NormalizeCollector(dest=dest, preferred_remote=preferred_remote)

    for (src_root, repo_path), (remotes, read_errors) in zip(repos, _read_all_remotes(repos), strict=True):
        collector.evaluate(src_root, repo_path, remotes, read_errors)

    collector.conflicts.extend(detect_item_conflicts(collector.items, dest))
    summary_note = (
        f"共扫描 Git 仓库 {len(repos)} 个：已规范 {collector.compliant_count} 个，"
        f"待调整 {len(collector.items)} 个，跳过 {len(collector.skipped_notes)} 个"
    )
    return MergePlan(
        options=MergeOptions(
            sources=sources,
            dest=dest,
            depth=max((item.depth for item in collector.items), default=1),
            ignore=ignore,
            mode=PlanMode.NORMALIZE,
        ),
        items=tuple(collector.items),
        conflicts=tuple(collector.conflicts),
        ignored_paths=tuple(ignored_paths),
        empty_dirs=(),
        notes=(summary_note, *root_notes, *collector.skipped_notes),
        created_at=time.time(),
    )
