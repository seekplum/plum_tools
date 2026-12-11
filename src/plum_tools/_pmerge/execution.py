"""执行前复核、交互确认与安全移动实现。"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
import time
from pathlib import Path

from rich.console import Console

from plum_tools._pmerge.constants import CONFIRM_WORD, EntryKind, ExitCode, PlanMode
from plum_tools._pmerge.models import MergePlan, MoveItem
from plum_tools._pmerge.plans import read_plan_file
from plum_tools._pmerge.scanner import is_self_contained_move
from plum_tools.utils.printer import ReportStyle, display_path


def _current_kind(st: os.stat_result) -> EntryKind:
    if stat.S_ISLNK(st.st_mode):
        return EntryKind.SYMLINK
    if stat.S_ISDIR(st.st_mode):
        return EntryKind.DIR
    return EntryKind.FILE


def _check_item(item: MoveItem, dest: Path) -> str | None:
    if not os.path.lexists(item.src):
        return f"源路径已不存在: {display_path(item.src)}"
    st = os.lstat(item.src)
    if (st.st_dev, st.st_ino) != item.identity:
        return f"源路径身份已变化（可能被替换）: {display_path(item.src)}"
    if _current_kind(st) != item.kind:
        return f"源路径类型已变化: {display_path(item.src)}"
    is_self_contained = is_self_contained_move(item.src, item.dst)
    if not is_self_contained and os.path.lexists(item.dst):
        return f"目标路径已存在: {display_path(item.dst)}"
    current = item.dst.parent
    while current != dest and dest in current.parents:
        if os.path.lexists(current) and (current.is_symlink() or not current.is_dir()):
            return f"目标父路径不是目录: {display_path(current)}"
        current = current.parent
    return None


def revalidate_plan(plan: MergePlan) -> list[str]:
    """在预览或执行前复核全部迁移项，确保磁盘状态与计划一致。"""
    errors: list[str] = []
    if os.path.lexists(plan.dest) and (plan.dest.is_symlink() or not plan.dest.is_dir()):
        errors.append(f"目标根目录已存在且不是目录: {display_path(plan.dest)}")

    seen_dst: set[Path] = set()
    for item in plan.items:
        if item.dst in seen_dst:
            errors.append(f"计划包含重复目标路径: {display_path(item.dst)}")
            continue
        seen_dst.add(item.dst)
        err = _check_item(item, plan.dest)
        if err is not None:
            errors.append(err)
    return errors


def _move_self_contained(item: MoveItem) -> None:
    """通过同目录临时名中转，将源目录安全移动到自身路径下方（如 QCSS -> QCSS/QCSS）。"""
    tmp_path = item.src.parent / f".pmerge-tmp-{item.src.name}-{os.getpid()}-{time.monotonic_ns()}"
    os.rename(item.src, tmp_path)
    try:
        item.dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(tmp_path, item.dst)
    except OSError:
        # 尽力清理刚创建的空父目录并将临时目录还原，避免源仓库丢失。
        current = item.dst.parent
        while current != item.src.parent and item.src.parent in current.parents:
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent
        if os.path.lexists(tmp_path) and not os.path.lexists(item.src):
            os.rename(tmp_path, item.src)
        raise


def _move_single(item: MoveItem) -> None:
    """将单个源条目安全移动到目标路径，优先同卷原子重命名。"""
    if is_self_contained_move(item.src, item.dst):
        _move_self_contained(item)
        return
    item.dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(item.dst):
        raise FileExistsError(f"目标路径已存在: {display_path(item.dst)}")
    try:
        os.rename(item.src, item.dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # 跨文件系统时回退到 shutil.move。
        shutil.move(str(item.src), str(item.dst))


def _cleanup_empty_parents(moved_items: list[MoveItem]) -> int:
    """自底向上清理已变空的源端中间父目录，不删除源根目录本身或非空目录。"""
    candidates: set[tuple[Path, Path]] = set()
    for item in moved_items:
        current = item.src.parent
        while current != item.src_root and item.src_root in current.parents:
            candidates.add((current, item.src_root))
            current = current.parent

    removed = 0
    for directory, _ in sorted(candidates, key=lambda pair: len(pair[0].parts), reverse=True):
        try:
            directory.rmdir()
            removed += 1
        except OSError:
            continue
    return removed


def _remove_plan_file(
    plan_path: Path,
    loaded_sig: tuple[int, int, int, int],
    loaded_checksum: str,
    console: Console,
    error_console: Console,
) -> int:
    """全部迁移成功后校验计划文件未被并发修改，再将其删除。"""
    try:
        _, current_sig, current_checksum = read_plan_file(plan_path)
        if current_sig != loaded_sig or current_checksum != loaded_checksum:
            raise ValueError("迁移计划在执行期间发生变化，已保留")
        plan_path.unlink()
    except (OSError, ValueError) as exc:
        error_console.print(f"[{ReportStyle.ERROR}]计划文件清理失败: {exc}[/{ReportStyle.ERROR}]")
        return ExitCode.FAILURE
    console.print(f"已移除迁移计划: {display_path(plan_path)}")
    return ExitCode.SUCCESS


def _confirm_execution(plan: MergePlan, yes: bool, console: Console, error_console: Console) -> int | None:
    """要求交互确认（或显式 --yes）；继续执行返回 None，否则返回退出码。"""
    if yes:
        return None
    if not sys.stdin.isatty():
        error_console.print(f"[{ReportStyle.ERROR}]非交互环境必须显式使用 --yes。[/{ReportStyle.ERROR}]")
        return ExitCode.USAGE
    if plan.mode == PlanMode.NORMALIZE:
        prompt = f"将按 owner/repo 规范移动上述 {len(plan.items)} 个仓库，输入 {CONFIRM_WORD} 确认: "
    else:
        prompt = f"将把上述 {len(plan.items)} 项移动到 {display_path(plan.dest)}，输入 {CONFIRM_WORD} 确认: "
    answer = input(prompt)
    if answer.strip().casefold() != CONFIRM_WORD.casefold():
        console.print("已取消。")
        return ExitCode.SUCCESS
    return None


def _move_all(plan: MergePlan, error_console: Console) -> tuple[list[MoveItem], int]:
    """逐项移动计划中的条目，返回成功列表与失败数量。"""
    moved: list[MoveItem] = []
    failed = 0
    # 优先执行自包含中转（如 QCSS -> QCSS/QCSS、interview -> Interview/interview），避免同 owner 其他仓库先移入旧源目录。
    ordered_items = sorted(plan.items, key=lambda item: not is_self_contained_move(item.src, item.dst))
    for item in ordered_items:
        try:
            _move_single(item)
            moved.append(item)
        except OSError as exc:
            failed += 1
            error_console.print(
                f"[{ReportStyle.ERROR}]移动失败: {display_path(item.src)} -> "
                f"{display_path(item.dst)} ({exc})[/{ReportStyle.ERROR}]"
            )
    return moved, failed


def execute_plan(
    plan: MergePlan,
    *,
    plan_path: Path,
    loaded_sig: tuple[int, int, int, int],
    loaded_checksum: str,
    yes: bool,
    keep_empty_dirs: bool,
) -> int:
    """确认并执行迁移计划，返回 CLI 退出码。"""
    console = Console()
    error_console = Console(stderr=True)

    if revalidate_plan(plan):
        error_console.print(
            f"[{ReportStyle.ERROR}]复核未通过，拒绝执行；请重新运行 "
            f"{'pmerge normalize' if plan.mode == PlanMode.NORMALIZE else 'pmerge scan'}。[/{ReportStyle.ERROR}]"
        )
        return ExitCode.FAILURE

    if not plan.items:
        console.print("没有需要迁移的条目。")
        return _remove_plan_file(plan_path, loaded_sig, loaded_checksum, console, error_console)

    confirm_result = _confirm_execution(plan, yes, console, error_console)
    if confirm_result is not None:
        return confirm_result

    # 等待用户输入期间磁盘可能变化，执行前再做一次整批复核。
    recheck_errors = revalidate_plan(plan)
    if recheck_errors:
        for err in recheck_errors:
            error_console.print(f"[{ReportStyle.ERROR}]复核失败: {err}[/{ReportStyle.ERROR}]")
        error_console.print(f"[{ReportStyle.ERROR}]磁盘状态已变化，已中止执行。[/{ReportStyle.ERROR}]")
        return ExitCode.FAILURE

    moved, failed = _move_all(plan, error_console)
    suffix = "" if keep_empty_dirs else f"，清理空目录 {_cleanup_empty_parents(moved)} 个"
    style = ReportStyle.CLEAN if not failed else ReportStyle.ISSUE
    console.print(f"[{style}]完成: 成功 {len(moved)} 项，失败 {failed} 项{suffix}。[/{style}]")

    if failed:
        console.print("存在失败项，保留迁移计划文件以便排查。")
        return ExitCode.FAILURE

    return _remove_plan_file(plan_path, loaded_sig, loaded_checksum, console, error_console)
