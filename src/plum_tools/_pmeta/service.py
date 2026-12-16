"""pmeta 子命令调度实现。"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from plum_tools._pmeta.branches import BranchResult, delete_set_branches
from plum_tools._pmeta.config import (
    MetaError,
    WorktreeSet,
    fetch_set_repo_paths,
    find_workspace_root,
    list_worktree_sets,
    read_worktrees_dir,
    remove_worktree_set,
)
from plum_tools._pmeta.constants import BranchAction, Command, ExitCode, HookAction
from plum_tools._pmeta.selector import (
    confirm_open_workspace,
    confirm_remove_worktrees,
    select_worktree_set,
    select_worktree_sets,
)
from plum_tools._pmeta.vscode import (
    detect_current_worktree_set,
    read_payload_repo_paths,
    update_vscode_settings,
    write_worktree_workspace,
)
from plum_tools._pmeta.worktree import link_worktree_env, run_post_create_hook
from plum_tools.utils.cli import run_process
from plum_tools.utils.printer import AnsiStyle, emit, paint, print_styled

# 分支清理结果的展示风格与输出流，按动作区分：失败与跳过走 stderr，其余走 stdout。
_BRANCH_ACTION_STYLES: dict[BranchAction, AnsiStyle] = {
    BranchAction.DELETED: AnsiStyle.OK,
    BranchAction.PREVIEW: AnsiStyle.WARN,
    BranchAction.SKIPPED: AnsiStyle.DIM,
    BranchAction.FAILED: AnsiStyle.ERROR,
}
_BRANCH_ACTION_STDERR = frozenset({BranchAction.SKIPPED, BranchAction.FAILED})


def _resolve_repo_paths_for_set(workspace_root: Path, selected: WorktreeSet) -> list[str]:
    """优先直接复用 worktree list 已返回的 root/alias 路径，避免二次调用耗时的 git worktree status。"""
    if selected.root and selected.repos:
        direct_paths = [Path(selected.root) / repo.alias for repo in selected.repos if repo.alias]
        if direct_paths and all(path.is_dir() for path in direct_paths):
            return [str(path) for path in direct_paths]

    try:
        paths = fetch_set_repo_paths(workspace_root, selected.name)
        if paths:
            return paths
    except MetaError:
        pass

    if selected.root:
        fallback = [str(Path(selected.root) / repo.alias) for repo in selected.repos if repo.alias]
        if fallback:
            return fallback
    raise MetaError(f"worktree 集 '{selected.name}' 内没有可用仓库路径")


def _open_workspace(editor: str, workspace_file: Path) -> None:
    try:
        run_process([editor, str(workspace_file)], check=False)
    except FileNotFoundError as exc:
        raise MetaError(f"未找到编辑器命令 '{editor}'，请检查 PATH 或通过 --editor 指定") from exc


def _run_workspace(args: argparse.Namespace) -> int:
    workspace_root = find_workspace_root(args.root)
    interactive = not args.from_payload and not args.name

    if args.from_payload:
        _, repo_paths = read_payload_repo_paths(sys.stdin.read())
    elif args.name:
        worktrees_dir = read_worktrees_dir(workspace_root)
        set_root = worktrees_dir / args.name
        if not set_root.is_dir():
            raise MetaError(f"worktree 集目录不存在: {set_root}")
        repo_paths = fetch_set_repo_paths(workspace_root, args.name)
    else:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise MetaError("当前非交互式终端，请显式指定 worktree 集名称：pmeta workspace <name>")
        sets = list_worktree_sets(workspace_root)
        if not sets:
            raise MetaError("当前工作区没有可用的 worktree 集")
        worktrees_dir = read_worktrees_dir(workspace_root)
        current_name = detect_current_worktree_set(worktrees_dir, filename=args.filename)
        selected = select_worktree_set(sets, initial_query=args.query, current_name=current_name)
        if selected is None:
            print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
            return int(ExitCode.CANCELLED)
        repo_paths = _resolve_repo_paths_for_set(workspace_root, selected)

    workspace_file, folder_paths = write_worktree_workspace(
        workspace_root,
        repo_paths,
        filename=args.filename,
    )
    emit(f"{paint('已更新', AnsiStyle.OK)} {workspace_file}")
    for folder in folder_paths:
        emit(f"  {paint('folder', AnsiStyle.DIM)}: {folder}")
    emit(f"{paint('打开', AnsiStyle.TITLE)}: {args.editor} '{workspace_file}'")

    should_open = bool(args.open)
    if not should_open and interactive:
        should_open = confirm_open_workspace(args.editor)
    if should_open:
        _open_workspace(args.editor, workspace_file)

    return int(ExitCode.SUCCESS)


def _resolve_remove_targets(
    args: argparse.Namespace,
    current_name: str | None,
    sets: Sequence[WorktreeSet],
) -> tuple[list[str], list[str]] | None:
    """确定待删除的 worktree 集名列表及其中的 dirty 集名列表；交互取消返回 None。

    sets 为删除前读取到的 worktree 集列表：交互模式下拉取，指定集名时也为清理分支预留。
    """
    if args.names:
        return list(dict.fromkeys(args.names)), []

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise MetaError("当前非交互式终端，请显式指定要删除的 worktree 集名称：pmeta remove <name> ...")
    if not sets:
        raise MetaError("当前工作区没有可删除的 worktree 集")

    chosen = select_worktree_sets(sets, initial_query=args.query, current_name=current_name)
    if not chosen:
        print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
        return None
    names = [item.name for item in chosen]
    dirty_names = [item.name for item in chosen if item.has_dirty]
    return names, dirty_names


def _load_sets(workspace_root: Path) -> list[WorktreeSet]:
    """删除前读取 worktree 集列表，供交互选择与删除后清理主仓库分支使用。"""
    try:
        return list_worktree_sets(workspace_root)
    except MetaError:
        return []


def _report_branch_results(results: list[BranchResult]) -> None:
    """打印单个 worktree 集对应的主仓库分支清理结果。"""
    for item in results:
        if item.action == BranchAction.ABSENT:
            continue

        detail = f"（{item.reason}）" if item.reason else ""
        style = _BRANCH_ACTION_STYLES[item.action]
        stream = sys.stderr if item.action in _BRANCH_ACTION_STDERR else None
        emit(
            f"  {paint(item.action.desc, style, stream=stream)}: "
            f"{paint(item.branch, AnsiStyle.PATH, stream=stream)}"
            f"{paint(f' ({item.alias})', AnsiStyle.DIM, stream=stream)}{detail}",
            file=stream,
        )


def _remove_single_set(
    workspace_root: Path,
    name: str,
    worktree_set: WorktreeSet | None,
    *,
    force: bool,
    dry_run: bool,
) -> str | None:
    """删除单个 worktree 集并清理主仓库对应分支，成功返回 None，失败返回原因。"""
    try:
        remove_worktree_set(workspace_root, name, force=force, dry_run=dry_run)
    except MetaError as exc:
        return str(exc)

    action_label = "[dry-run] 预览删除" if dry_run else "已删除"
    action_style = AnsiStyle.WARN if dry_run else AnsiStyle.OK
    emit(f"{paint(action_label, action_style)}: {paint(name, AnsiStyle.PATH)}")

    if worktree_set is None:
        print_styled(
            f"  未获取到 '{name}' 的仓库与分支信息，跳过主仓库分支清理",
            AnsiStyle.DIM,
            file=sys.stderr,
        )
        return None

    branch_results = delete_set_branches(workspace_root, worktree_set, force=force, dry_run=dry_run)
    _report_branch_results(branch_results)
    return None


def _run_remove(args: argparse.Namespace) -> int:
    workspace_root = find_workspace_root(args.root)
    current_name: str | None = None
    try:
        current_name = detect_current_worktree_set(read_worktrees_dir(workspace_root))
    except MetaError:
        current_name = None

    sets = _load_sets(workspace_root)
    sets_by_name = {item.name: item for item in sets}
    resolved = _resolve_remove_targets(args, current_name, sets)
    if resolved is None:
        return int(ExitCode.CANCELLED)
    target_names, dirty_names = resolved

    if (
        not args.dry_run
        and not args.yes
        and not confirm_remove_worktrees(
            target_names,
            dirty_names=dirty_names,
            force=bool(args.force),
        )
    ):
        print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
        return int(ExitCode.CANCELLED)

    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []
    for name in target_names:
        error = _remove_single_set(
            workspace_root,
            name,
            sets_by_name.get(name),
            force=bool(args.force),
            dry_run=bool(args.dry_run),
        )
        if error is None:
            succeeded.append(name)
        else:
            failed.append((name, error))
            print_styled(f"删除失败 {name}: {error}", AnsiStyle.ERROR, file=sys.stderr)

    summary = f"汇总: 成功 {len(succeeded)} 个，失败 {len(failed)} 个。"
    print_styled(summary, AnsiStyle.ERROR if failed else AnsiStyle.OK)
    if not args.dry_run and current_name and current_name in succeeded:
        print_styled(
            f"提示: current.code-workspace 原指向的 '{current_name}' 已删除，可运行 pmeta workspace 切换到其他集。",
            AnsiStyle.WARN,
        )
    return int(ExitCode.FAILURE if failed else ExitCode.SUCCESS)


def _run_vscode_settings(args: argparse.Namespace) -> int:
    workspace_root = find_workspace_root(args.root)
    settings_path, managed_count, kept_count, excluded_count = update_vscode_settings(
        workspace_root,
        extra_keep=args.keep,
    )
    emit(
        f"{paint('Updated', AnsiStyle.OK)} {paint(settings_path, AnsiStyle.PATH)}: "
        f"kept {managed_count} managed repos + {kept_count} root entries, "
        f"excluded {excluded_count} entries."
    )
    return int(ExitCode.SUCCESS)


def _run_link_env(args: argparse.Namespace) -> int:
    workspace_root = find_workspace_root(args.root)
    return link_worktree_env(
        workspace_root,
        sys.stdin.read(),
        extra_patterns=args.pattern,
    )


def _run_hook(args: argparse.Namespace) -> int:
    workspace_root = find_workspace_root(args.root)
    if args.action == HookAction.POST_CREATE:
        return run_post_create_hook(
            workspace_root,
            sys.stdin.read(),
            extra_patterns=args.pattern,
            filename=args.filename,
        )
    raise MetaError(f"不支持的 hook 动作: {args.action}")


def run(args: argparse.Namespace) -> int:
    """根据解析后的子命令分派执行。"""
    if args.command == Command.WORKSPACE:
        return _run_workspace(args)
    if args.command == Command.REMOVE:
        return _run_remove(args)
    if args.command == Command.VSCODE_SETTINGS:
        return _run_vscode_settings(args)
    if args.command == Command.LINK_ENV:
        return _run_link_env(args)
    if args.command == Command.HOOK:
        return _run_hook(args)
    raise MetaError(f"不支持的子命令: {args.command}")
