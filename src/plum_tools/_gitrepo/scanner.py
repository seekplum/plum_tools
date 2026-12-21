"""遍历仓库，并发检查并输出扫描结果。"""

import os
import re
from collections.abc import Generator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from datetime import datetime
from functools import partial
from pathlib import Path

from rich.console import Console

from plum_tools._gitrepo.backend import GitBackend, default_backend
from plum_tools._gitrepo.grouping import _build_scan_report
from plum_tools._gitrepo.history import compare_duplicate_heads
from plum_tools._gitrepo.models import DirectoryScanError, Repository
from plum_tools._gitrepo.reporting import (
    RepositoryProgress,
    _print_scan_results,
    _scan_json_repositories,
    write_json_result,
)
from plum_tools.utils.cli import cancel_current
from plum_tools.utils.git import META_WORKSPACE_FILE
from plum_tools.utils.sorting import SortField

# 限制并发外部进程数，避免大型目录扫描耗尽系统资源。
_MAX_WORKERS = 16


def walk_directories(  # noqa: C901  # pylint: disable=too-many-locals
    paths: list[str],
    errors: list[DirectoryScanError],
    exclude: tuple[str, ...] = (),
    max_depth: int = 0,
) -> Generator[tuple[str, list[str], list[str]], None, None]:
    """遍历 paths 中不重复的目录，按名称或路径排除子树，错误追加至 errors。

    max_depth 限制相对每个扫描根目录的向下层数（根目录为第 0 层），0 表示不限制。
    """
    visited: set[str] = set()
    excluded_names: set[str] = set()
    excluded_paths: set[Path] = set()
    for value in exclude:
        if Path(value).name == value and value not in {".", ".."} and not value.startswith("~"):
            excluded_names.add(value)
            continue
        try:
            excluded_paths.add(Path(value).expanduser().resolve())
        except (OSError, RuntimeError) as exc:
            errors.append(DirectoryScanError(value, f"无法解析排除路径：{exc}"))
            return

    def record_error(exc: OSError) -> None:
        errors.append(DirectoryScanError(str(exc.filename or "未知目录"), exc.strerror or str(exc)))

    for path in paths:
        try:
            base = Path(path).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            reason = (exc.strerror if isinstance(exc, OSError) else None) or str(exc)
            errors.append(DirectoryScanError(path, reason))
            continue
        if any(base == excluded or excluded in base.parents for excluded in excluded_paths):
            continue
        if not base.is_dir():
            errors.append(DirectoryScanError(str(base), "扫描路径不是目录"))
            continue
        for root, dirs, files in os.walk(base, onerror=record_error):
            if root in visited:
                dirs.clear()
                continue
            visited.add(root)
            yield root, dirs, files
            dirs[:] = [
                name
                for name in dirs
                if name != ".git" and name not in excluded_names and Path(root, name) not in excluded_paths
            ]
            if max_depth and len(Path(root).relative_to(base).parts) >= max_depth:
                dirs.clear()


def iter_repositories(
    paths: list[str],
    errors: list[DirectoryScanError],
    exclude: tuple[str, ...] = (),
    progress: RepositoryProgress | None = None,
    max_depth: int = 0,
) -> Generator[str, None, None]:
    """遍历 paths，按目录名或路径排除 exclude，逐个返回仓库路径。

    遍历错误追加至 errors，通过 progress 更新发现数量。
    发现普通仓库后不再深入其工作区；包含 .meta.yaml 的 meta 容器仓库会继续下钻发现子仓库。
    max_depth 限制相对每个扫描根目录的向下层数，0 表示不限制。
    """
    for root, dirs, files in walk_directories(paths, errors, exclude, max_depth):
        if ".git" in dirs or ".git" in files:
            if META_WORKSPACE_FILE not in files:
                dirs.clear()
        elif "HEAD" in files and "config" in files and "objects" in dirs:
            dirs.clear()
        else:
            if progress is not None:
                progress.discovered(False)
            continue
        if progress is not None:
            progress.discovered(True)
        yield root


def _collect_repositories(  # pylint: disable=too-many-locals,too-many-arguments
    paths: list[str],
    errors: list[DirectoryScanError],
    fetch: bool,
    exclude: tuple[str, ...] = (),
    progress: RepositoryProgress | None = None,
    stash: bool = True,
    detail: bool = False,
    *,
    ignored_statuses: tuple[str, ...] = (),
    backend: GitBackend | None = None,
    max_depth: int = 0,
) -> list[Repository]:
    repos: list[Repository] = []
    git_backend = backend or default_backend()
    scan_repository = partial(
        git_backend.scan,
        fetch=fetch,
        stash=stash,
        detail=detail,
        ignored_statuses=ignored_statuses,
    )

    def report(future: Future[Repository]) -> None:
        if progress is not None and not future.cancelled():
            progress.checked(future.exception() is not None or bool(future.result().errors))

    def collect(done: set[Future[Repository]]) -> None:
        repos.extend(future.result() for future in done)

    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        pending: set[Future[Repository]] = set()
        try:
            for path in iter_repositories(paths, errors, exclude, progress, max_depth):
                future = pool.submit(copy_context().run, scan_repository, path)
                future.add_done_callback(report)
                pending.add(future)
                done = {future for future in pending if future.done()}
                collect(done)
                pending.difference_update(done)
                # 对未完成任务施加上限，避免仓库很多时占用无界内存。
                if len(pending) >= _MAX_WORKERS * 2:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    collect(done)
            if progress is not None:
                progress.finish_discovery()
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                collect(done)
        except KeyboardInterrupt:
            cancel_current()
            for future in pending:
                future.cancel()
            raise
    return sorted(repos, key=lambda repo: repo.path)


def scan_projects(  # pylint: disable=too-many-arguments,too-many-locals
    paths: list[str],
    group_by: str = "remote",
    statuses: tuple[str, ...] = ("all",),
    fetch: bool = False,
    exclude: tuple[str, ...] = (),
    stash: bool = True,
    host_filter: re.Pattern[str] | None = None,
    *,
    json_output: bool = False,
    compact: bool = False,
    detail: bool = False,
    sort: list[SortField] | None = None,
    ignored_statuses: tuple[str, ...] = (),
    backend: GitBackend | None = None,
    max_depth: int = 0,
    commit_range: tuple[float | None, float | None] | None = None,
) -> None:
    """扫描 paths，按 group_by 合并，用 statuses、host_filter 和 commit_range 筛选结果。
    commit_range 为 (since, until) Unix 时间戳，按各本地分支最新提交时间过滤。
    detail 展示文件及 stash 详情；JSON 始终包含详情，compact 仅精简表格。
    backend 缺省为 subprocess 实现（行为不变），可注入 pygit2 后端加速。
    max_depth 限制相对每个扫描根目录的向下层数，0 表示不限制。
    """
    errors: list[DirectoryScanError] = []
    with RepositoryProgress(Console(stderr=json_output)) as progress:
        repos = _collect_repositories(
            paths,
            errors,
            fetch,
            exclude,
            progress,
            stash,
            detail or json_output,
            **({"ignored_statuses": ignored_statuses} if ignored_statuses else {}),
            backend=backend,
            max_depth=max_depth,
        )
        progress.update(progress.checking, description="比较重复仓库")
        compare_duplicate_heads(repos, group_by)
    if json_output:
        report = _build_scan_report(repos, errors, group_by, statuses, host_filter, sort, commit_range=commit_range)
        options: dict[str, object] = {
            "group_by": group_by,
            "statuses": list(statuses),
            **({"ignored_statuses": list(ignored_statuses)} if ignored_statuses else {}),
            "fetch": fetch,
            "stash_checked": stash,
            "max_depth": max_depth,
        }
        if commit_range is not None:
            options["commit_since"] = _format_commit_bound(commit_range[0])
            options["commit_until"] = _format_commit_bound(commit_range[1])
        write_json_result(
            "gitrepo",
            report.summary,
            _scan_json_repositories(report),
            errors,
            options,
            schema_version=2,
        )
        return
    _print_scan_results(
        Console(),
        repos,
        errors,
        group_by,
        statuses,
        fetch,
        host_filter,
        compact=compact,
        detail=detail,
        sort=sort,
        ignored_statuses=ignored_statuses,
        commit_range=commit_range,
    )


def _format_commit_bound(timestamp: float | None) -> str | None:
    """把 Unix 时间戳格式化为本地 ISO 时间，None 原样返回。"""
    return datetime.fromtimestamp(timestamp).isoformat(timespec="seconds") if timestamp is not None else None
