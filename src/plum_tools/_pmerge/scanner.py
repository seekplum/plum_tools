"""扫描多个源目录、按指定层级生成迁移项并检测所有冲突。"""

from __future__ import annotations

import fnmatch
import os
import stat
import time
from collections import defaultdict
from pathlib import Path

from plum_tools._pmerge.constants import ConflictKind, EntryKind
from plum_tools._pmerge.models import Conflict, MergeOptions, MergePlan, MoveItem
from plum_tools.utils.printer import display_path


def _is_relative_to(path: Path, other: Path) -> bool:
    """判断 path 是否等于或位于 other 目录下。"""
    return path == other or other in path.parents


def _entry_kind(st: os.stat_result) -> EntryKind:
    """根据 lstat 结果区分目录、软链接与普通/其他文件。"""
    if stat.S_ISLNK(st.st_mode):
        return EntryKind.SYMLINK
    if stat.S_ISDIR(st.st_mode):
        return EntryKind.DIR
    return EntryKind.FILE


def matches_ignore(name: str, patterns: tuple[str, ...]) -> bool:
    """检查单个条目名是否命中任一忽略模式。"""
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


def resolve_and_validate_sources(raw_sources: list[str]) -> tuple[Path, ...]:
    """规范化并校验一个或多个源目录，拒绝不存在、非目录或互相包含的路径。"""
    if not raw_sources:
        raise ValueError("至少需要指定一个源目录")
    sources: list[Path] = []
    for raw in raw_sources:
        path = Path(raw).expanduser().resolve(strict=False)
        if not path.exists():
            raise ValueError(f"源目录不存在: {display_path(path)}")
        if not path.is_dir():
            raise ValueError(f"源路径不是目录: {display_path(path)}")
        sources.append(path)

    for idx, left in enumerate(sources):
        for right in sources[idx + 1 :]:
            if _is_relative_to(left, right) or _is_relative_to(right, left):
                raise ValueError(f"源目录重复或存在包含关系: {display_path(left)} 与 {display_path(right)}")
    return tuple(sources)


def resolve_and_validate_roots(raw_sources: list[str], raw_dest: str) -> tuple[tuple[Path, ...], Path]:
    """规范化并校验源目录与目标目录，拒绝不存在、非目录或互相包含的路径。"""
    sources = resolve_and_validate_sources(raw_sources)
    dest = Path(raw_dest).expanduser().resolve(strict=False)
    if os.path.lexists(dest) and (dest.is_symlink() or not dest.is_dir()):
        raise ValueError(f"目标路径已存在且不是目录: {display_path(dest)}")

    for left in sources:
        if _is_relative_to(left, dest) or _is_relative_to(dest, left):
            raise ValueError(f"源目录与目标目录不能相同或互相包含: {display_path(left)} 与 {display_path(dest)}")

    return sources, dest


class _ScanCollector:
    """在单次扫描过程中收集迁移项、冲突、忽略项与空目录。"""

    def __init__(self, dest: Path, depth: int, ignore: tuple[str, ...]) -> None:
        self.dest = dest
        self.depth = depth
        self.ignore = ignore
        self.items: list[MoveItem] = []
        self.conflicts: list[Conflict] = []
        self.ignored_paths: list[Path] = []
        self.empty_dirs: list[Path] = []

    def scan_root(self, src_root: Path) -> None:
        """扫描单个源根目录。"""
        self._walk(src_root, src_root, current_depth=1)

    def _walk(self, src_root: Path, directory: Path, current_depth: int) -> None:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        if not entries and directory != src_root:
            self.empty_dirs.append(directory)
            return

        for entry in entries:
            entry_path = Path(entry.path)
            if matches_ignore(entry.name, self.ignore):
                self.ignored_paths.append(entry_path)
                continue
            self._handle_entry(src_root, entry_path, current_depth)

    def _handle_entry(self, src_root: Path, entry_path: Path, current_depth: int) -> None:
        st = os.lstat(entry_path)
        kind = _entry_kind(st)
        rel_path = entry_path.relative_to(src_root).as_posix()
        dst_path = self.dest / rel_path

        if kind != EntryKind.DIR or current_depth >= self.depth:
            is_git_repo = kind == EntryKind.DIR and os.path.lexists(entry_path / ".git")
            self.items.append(
                MoveItem(
                    src=entry_path,
                    dst=dst_path,
                    src_root=src_root,
                    rel_path=rel_path,
                    depth=current_depth,
                    kind=kind,
                    identity=(st.st_dev, st.st_ino),
                    is_git_repo=is_git_repo,
                )
            )
            return

        # 浅于指定层级的目录如果本身是 Git 仓库，继续下钻会拆散仓库，默认直接报错拦截。
        if os.path.lexists(entry_path / ".git"):
            self.conflicts.append(
                Conflict(
                    kind=ConflictKind.SHALLOW_GIT_REPO,
                    rel_path=rel_path,
                    dst=dst_path,
                    sources=(entry_path,),
                    message=f"深度 {current_depth} 的目录是 Git 仓库（低于 --depth {self.depth}），拒绝拆散",
                )
            )
            return

        self._walk(src_root, entry_path, current_depth + 1)


def _detect_duplicate_sources(items: list[MoveItem]) -> list[Conflict]:
    """检测多个源路径映射到同一目标路径的冲突。"""
    grouped: dict[str, list[MoveItem]] = defaultdict(list)
    for item in items:
        grouped[item.rel_path].append(item)
    conflicts: list[Conflict] = []
    for rel_path in sorted(grouped):
        group = grouped[rel_path]
        if len(group) > 1:
            sources = tuple(item.src for item in group)
            conflicts.append(
                Conflict(
                    kind=ConflictKind.DUPLICATE_SOURCE,
                    rel_path=rel_path,
                    dst=group[0].dst,
                    sources=sources,
                    message=f"共 {len(group)} 个源映射到同一目标路径",
                )
            )
    return conflicts


def _detect_path_overlaps(items: list[MoveItem]) -> list[Conflict]:
    """检测迁移项之间的祖先/后代重叠（例如浅层文件 a/b 与深层项 a/b/c）。"""
    by_rel: dict[str, list[MoveItem]] = defaultdict(list)
    for item in items:
        by_rel[item.rel_path].append(item)

    conflicts: list[Conflict] = []
    seen_pairs: set[tuple[str, str]] = set()
    for rel_path, group in sorted(by_rel.items()):
        parts = rel_path.split("/")
        for cut in range(1, len(parts)):
            ancestor = "/".join(parts[:cut])
            if ancestor not in by_rel:
                continue
            pair = (ancestor, rel_path)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            sources = tuple(item.src for item in by_rel[ancestor] + group)
            conflicts.append(
                Conflict(
                    kind=ConflictKind.PATH_OVERLAP,
                    rel_path=rel_path,
                    dst=group[0].dst,
                    sources=sources,
                    message=f"与浅层迁移项 {ancestor} 存在路径重叠",
                )
            )
    return conflicts


def is_self_contained_move(src: Path, dst: Path) -> bool:
    """判断目标路径是否位于源目录内部（兼容大小写不敏感文件系统，如 interview -> Interview/interview）。"""
    if src in dst.parents:
        return True
    if not os.path.lexists(src):
        return False
    try:
        src_st = os.lstat(src)
    except OSError:
        return False
    src_id = (src_st.st_dev, src_st.st_ino)
    for parent in dst.parents:
        if not os.path.lexists(parent):
            continue
        try:
            parent_st = os.lstat(parent)
        except OSError:
            continue
        if (parent_st.st_dev, parent_st.st_ino) == src_id:
            return True
    return False


def _detect_target_conflicts(items: list[MoveItem], dest: Path) -> list[Conflict]:
    """检测目标路径已存在或目标父路径在目标端为非目录的冲突。"""
    conflicts: list[Conflict] = []
    checked_dst: set[Path] = set()
    checked_parent_conflict: set[tuple[Path, Path]] = set()

    for item in items:
        is_self_contained = is_self_contained_move(item.src, item.dst)
        if item.dst not in checked_dst:
            checked_dst.add(item.dst)
            # 目标位于源目录内部时（如 QCSS -> QCSS/QCSS），执行阶段会通过临时名中转，移动前源内同名子项不构成覆盖冲突。
            if not is_self_contained and os.path.lexists(item.dst):
                conflicts.append(
                    Conflict(
                        kind=ConflictKind.TARGET_EXISTS,
                        rel_path=item.rel_path,
                        dst=item.dst,
                        sources=(item.src,),
                        message="目标路径已存在，禁止覆盖",
                    )
                )

        current = item.dst.parent
        while current != dest and dest in current.parents:
            if os.path.lexists(current) and (current.is_symlink() or not current.is_dir()):
                key = (item.dst, current)
                if key not in checked_parent_conflict:
                    checked_parent_conflict.add(key)
                    conflicts.append(
                        Conflict(
                            kind=ConflictKind.TARGET_PARENT_CONFLICT,
                            rel_path=item.rel_path,
                            dst=item.dst,
                            sources=(item.src,),
                            message=f"目标父路径已存在且不是目录: {display_path(current)}",
                        )
                    )
                break
            current = current.parent
    return conflicts


def detect_item_conflicts(items: list[MoveItem], dest: Path) -> list[Conflict]:
    """统一检测迁移项的多源重名、路径重叠与目标端冲突。"""
    conflicts: list[Conflict] = []
    conflicts.extend(_detect_duplicate_sources(items))
    conflicts.extend(_detect_path_overlaps(items))
    conflicts.extend(_detect_target_conflicts(items, dest))
    return conflicts


def scan_merge(
    sources: tuple[Path, ...],
    dest: Path,
    depth: int,
    ignore: tuple[str, ...],
) -> MergePlan:
    """扫描所有源目录并构建完整的迁移计划（包含冲突列表）。"""
    if depth < 1:
        raise ValueError("--depth 必须大于等于 1")

    collector = _ScanCollector(dest=dest, depth=depth, ignore=ignore)
    for src_root in sources:
        collector.scan_root(src_root)

    conflicts = list(collector.conflicts)
    conflicts.extend(detect_item_conflicts(collector.items, dest))

    return MergePlan(
        options=MergeOptions(sources=sources, dest=dest, depth=depth, ignore=ignore),
        items=tuple(collector.items),
        conflicts=tuple(conflicts),
        ignored_paths=tuple(collector.ignored_paths),
        empty_dirs=tuple(collector.empty_dirs),
        notes=(),
        created_at=time.time(),
    )
