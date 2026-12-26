"""pmeta 子命令调度实现。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from plum_tools._pmeta.branches import BranchResult, delete_repo_branch, delete_set_branches
from plum_tools._pmeta.config import (
    MetaError,
    WorktreeSet,
    fetch_set_repo_paths,
    find_git_root,
    find_workspace_root,
    list_git_worktrees,
    list_nested_git_repos,
    list_worktree_sets,
    load_managed_paths,
    read_worktrees_dir,
    remove_worktree_set,
)
from plum_tools._pmeta.constants import (
    FALLBACK_WORKSPACE_DIR,
    NESTED_REPO_FOLDER_LIMIT,
    WORKSPACE_FILE_NAME,
    BranchAction,
    Command,
    ExitCode,
    HookAction,
    WorkspaceMode,
)
from plum_tools._pmeta.ignore import sync_gitignore_file, update_ignore_file
from plum_tools._pmeta.selector import (
    confirm_open_workspace,
    confirm_remove_worktrees,
    select_worktree_set,
    select_worktree_sets,
)
from plum_tools._pmeta.vscode import (
    detect_current_worktree_set,
    load_search_exclude,
    read_payload_repo_paths,
    update_plain_vscode_settings,
    update_vscode_settings,
    write_workspace_file,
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


def _report_workspace(
    args: argparse.Namespace,
    workspace_file: Path,
    folder_paths: Sequence[str],
    interactive: bool,
) -> None:
    """输出 workspace 更新结果并按需用编辑器打开。"""
    emit(f"{paint('已更新', AnsiStyle.OK)} {workspace_file}")
    for folder in folder_paths:
        emit(f"  {paint('folder', AnsiStyle.DIM)}: {folder}")
    emit(f"{paint('打开', AnsiStyle.TITLE)}: {args.editor} '{workspace_file}'")

    should_open = bool(args.open)
    if not should_open and interactive:
        should_open = confirm_open_workspace(args.editor)
    if should_open:
        _open_workspace(args.editor, workspace_file)


def _match_plain_worktree(worktrees: Sequence[WorktreeSet], name: str) -> WorktreeSet | None:
    """按集名、仓库别名或分支名（含最后一段）匹配普通 Git worktree。"""
    for item in worktrees:
        candidates = {item.name, *(repo.alias for repo in item.repos), *(repo.branch for repo in item.repos)}
        candidates.discard("")
        if name in candidates or any(candidate.rsplit("/", 1)[-1] == name for candidate in candidates):
            return item
    return None


def _detect_plain_current(worktrees_dir: Path, filename: str, worktrees: Sequence[WorktreeSet]) -> str | None:
    """从回退模式的 workspace 文件首个 folder 反推当前选中的 worktree 集名。"""
    workspace_file = worktrees_dir / filename
    if not workspace_file.is_file():
        return None
    try:
        payload = json.loads(workspace_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    folders = payload.get("folders") if isinstance(payload, dict) else None
    first = folders[0] if isinstance(folders, list) and folders else None
    raw_path = first.get("path") if isinstance(first, dict) else None
    if not isinstance(raw_path, str):
        return None
    target = Path(raw_path).expanduser().resolve()
    for item in worktrees:
        for repo in item.repos:
            if not repo.path:
                continue
            repo_path = Path(repo.path).expanduser().resolve()
            # folder 可能是 worktree 内嵌套仓库的具体路径，按祖先关系匹配所属 worktree
            if repo_path == target or repo_path in target.parents:
                return item.name
    return None


def _plain_repo_paths(item: WorktreeSet) -> list[str]:
    return [repo.path for repo in item.repos if repo.path]


def _resolve_plain_selection(
    args: argparse.Namespace,
    start: Path,
    current_workspace_dir: Path,
) -> tuple[Path, list[str]] | None:
    """在普通 Git 仓库中解析 worktree 选择，返回 (repo_root, repo_paths)；交互取消返回 None。"""
    repo_root = find_git_root(start)
    worktrees = list_git_worktrees(repo_root)
    if not worktrees:
        raise MetaError(f"仓库没有可用的 worktree: {repo_root}")

    if args.from_payload:
        _, repo_paths = read_payload_repo_paths(sys.stdin.read())
    elif args.name:
        selected = _match_plain_worktree(worktrees, args.name)
        if selected is None:
            available = ", ".join(item.name for item in worktrees)
            raise MetaError(f"未找到 worktree '{args.name}'，可选: {available}")
        repo_paths = _plain_repo_paths(selected)
    else:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise MetaError("当前非交互式终端，请显式指定 worktree 名称或分支：pmeta workspace <name>")
        current_name = _detect_plain_current(current_workspace_dir, args.filename, worktrees)
        selected = select_worktree_set(worktrees, initial_query=args.query, current_name=current_name)
        if selected is None:
            print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
            return None
        repo_paths = _plain_repo_paths(selected)

    if not repo_paths:
        raise MetaError("worktree 内没有可用仓库路径")
    return repo_root, repo_paths


def _absolute_folder_paths(repo_paths: Sequence[str]) -> list[str]:
    return [str(Path(path).expanduser().resolve()) for path in repo_paths]


def _workspace_folder_paths(repo_paths: Sequence[str]) -> list[str]:
    """worktree 内存在适量嵌套 Git 仓库时展开为具体仓库路径，否则使用 worktree 根目录。"""
    folders: list[str] = []
    for raw in repo_paths:
        path = Path(raw).expanduser()
        nested = list_nested_git_repos(path)
        if 0 < len(nested) <= NESTED_REPO_FOLDER_LIMIT:
            folders.extend(str(item) for item in nested)
        else:
            folders.append(str(path))
    return _absolute_folder_paths(folders)


def _run_plain_workspace(args: argparse.Namespace, start: Path) -> int:
    """无 .meta.yaml 时回退为普通 Git 仓库：按 git worktree 切换并写入用户缓存目录。"""
    interactive = not args.from_payload and not args.name
    resolved = _resolve_plain_selection(args, start, FALLBACK_WORKSPACE_DIR)
    if resolved is None:
        return int(ExitCode.CANCELLED)
    repo_root, repo_paths = resolved

    folder_paths = _workspace_folder_paths(repo_paths)
    search_exclude = load_search_exclude(repo_root)
    workspace_file = write_workspace_file(
        FALLBACK_WORKSPACE_DIR,
        folder_paths,
        filename=args.filename,
        search_exclude=search_exclude or None,
    )
    _report_workspace(args, workspace_file, folder_paths, interactive)
    return int(ExitCode.SUCCESS)


def _run_git_mode_workspace(
    args: argparse.Namespace,
    workspace_root: Path,
    start: Path,
) -> int:
    """git 模式：当前目录所在仓库的 git worktree，workspace 写入 worktrees_dir。"""
    interactive = not args.from_payload and not args.name
    worktrees_dir = read_worktrees_dir(workspace_root)
    resolved = _resolve_plain_selection(args, start, worktrees_dir)
    if resolved is None:
        return int(ExitCode.CANCELLED)
    repo_root, repo_paths = resolved

    folder_paths = _workspace_folder_paths(repo_paths)
    search_exclude = load_search_exclude(repo_root)
    workspace_file = write_workspace_file(
        worktrees_dir,
        folder_paths,
        filename=args.filename,
        search_exclude=search_exclude or None,
    )
    _report_workspace(args, workspace_file, folder_paths, interactive)
    return int(ExitCode.SUCCESS)


def _allow_git_fallback(args: argparse.Namespace) -> bool:
    """auto 模式或显式开启 --fallback 的 meta 模式允许在目标不存在时回退到 git worktree。"""
    return args.mode == WorkspaceMode.AUTO or bool(args.fallback)


def _load_workspace_sets(workspace_root: Path, *, allow_fallback: bool) -> list[WorktreeSet]:
    """查询 meta worktree 集；允许回退时将 meta CLI 异常视为空集以交由 git 模式处理。"""
    try:
        return list_worktree_sets(workspace_root)
    except MetaError:
        if allow_fallback:
            return []
        raise


def _resolve_meta_workspace(
    args: argparse.Namespace,
    workspace_root: Path,
    start: Path,
) -> list[str] | int:
    """meta/auto 模式：按名称或交互选择 worktree 集，返回 repo 路径列表；取消/回退时返回退出码。"""
    allow_fallback = _allow_git_fallback(args)
    try:
        worktrees_dir = read_worktrees_dir(workspace_root)
    except MetaError:
        if allow_fallback:
            return _run_plain_workspace(args, start)
        raise

    if args.name:
        set_root = worktrees_dir / args.name
        if set_root.is_dir():
            return fetch_set_repo_paths(workspace_root, args.name)
        if allow_fallback:
            return _run_git_mode_workspace(args, workspace_root, start)
        raise MetaError(f"worktree 集目录不存在: {set_root}")

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise MetaError("当前非交互式终端，请显式指定 worktree 集或 worktree 名称：pmeta workspace <name>")
    sets = _load_workspace_sets(workspace_root, allow_fallback=allow_fallback)
    if sets:
        current_name = detect_current_worktree_set(worktrees_dir, filename=args.filename)
        selected = select_worktree_set(sets, initial_query=args.query, current_name=current_name)
        if selected is None:
            print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
            return int(ExitCode.CANCELLED)
        return _resolve_repo_paths_for_set(workspace_root, selected)
    if allow_fallback:
        return _run_git_mode_workspace(args, workspace_root, start)
    raise MetaError("当前工作区没有可用的 worktree 集")


def _run_workspace(args: argparse.Namespace) -> int:
    start = Path(args.root).expanduser() if args.root else Path.cwd()
    try:
        workspace_root = find_workspace_root(args.root)
    except MetaError:
        if args.mode == WorkspaceMode.META and not args.fallback:
            raise
        return _run_plain_workspace(args, start)
    interactive = not args.from_payload and not args.name

    if args.from_payload:
        _, repo_paths = read_payload_repo_paths(sys.stdin.read())
    elif args.mode == WorkspaceMode.GIT:
        return _run_git_mode_workspace(args, workspace_root, start)
    else:
        resolved = _resolve_meta_workspace(args, workspace_root, start)
        if isinstance(resolved, int):
            return resolved
        repo_paths = resolved

    workspace_file, folder_paths = write_worktree_workspace(
        workspace_root,
        repo_paths,
        filename=args.filename,
    )
    _report_workspace(args, workspace_file, folder_paths, interactive)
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


def _cleanup_stale_set_metadata(worktrees_dir: Path | None, name: str) -> None:
    """meta 删除成功后，若集目录已移除但 .meta-sets/<name>.json 仍残留，则清理该元数据文件。"""
    if worktrees_dir is None or (worktrees_dir / name).exists():
        return
    meta_file = worktrees_dir / ".meta-sets" / f"{name}.json"
    if meta_file.is_file():
        try:
            meta_file.unlink()
        except OSError:
            pass


def _remove_single_set(
    workspace_root: Path,
    name: str,
    worktree_set: WorktreeSet | None,
    *,
    worktrees_dir: Path | None = None,
    force: bool,
    dry_run: bool,
) -> str | None:
    """删除单个 worktree 集并清理主仓库对应分支，成功返回 None，失败返回原因。"""
    try:
        remove_worktree_set(workspace_root, name, force=force, dry_run=dry_run)
    except MetaError as exc:
        return str(exc)

    if not dry_run:
        _cleanup_stale_set_metadata(worktrees_dir, name)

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


def _remove_plain_worktree(repo_root: Path, item: WorktreeSet, *, force: bool, dry_run: bool) -> str | None:
    """删除普通 Git 仓库的单个 worktree 并清理其分支，成功返回 None，失败返回原因。"""
    paths = _plain_repo_paths(item)
    if not paths:
        return "worktree 内没有可用仓库路径"
    wt_path = Path(paths[0])

    if not dry_run:
        git_args = ["worktree", "remove"]
        if force:
            git_args.append("--force")
        git_args.append(str(wt_path))
        result = run_process(
            ["git", *git_args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            return detail or f"git 退出码 {result.returncode}"

    action_label = "[dry-run] 预览删除" if dry_run else "已删除"
    action_style = AnsiStyle.WARN if dry_run else AnsiStyle.OK
    emit(f"{paint(action_label, action_style)}: {paint(item.name, AnsiStyle.PATH)}")

    branch_results = [
        delete_repo_branch(
            repo_root,
            repo.branch,
            alias=repo.alias or wt_path.name,
            force=force,
            dry_run=dry_run,
            exclude_root=wt_path if dry_run else None,
        )
        for repo in item.repos
        if repo.branch and repo.branch != "HEAD"
    ]
    _report_branch_results(branch_results)
    return None


def _delete_git_worktrees(  # pylint: disable=too-many-arguments,too-many-locals
    repo_root: Path,
    worktrees: Sequence[WorktreeSet],
    target_names: Sequence[str],
    dirty_names: Sequence[str],
    *,
    current_name: str | None,
    force: bool,
    dry_run: bool,
    yes: bool,
) -> int:
    """按名称匹配并删除普通 Git 仓库的 worktree，随后清理主仓库对应分支。"""
    targets: list[WorktreeSet] = []
    unknown: list[str] = []
    for name in target_names:
        item = _match_plain_worktree(worktrees, name)
        if item is None:
            unknown.append(name)
        else:
            targets.append(item)
    if unknown:
        available = ", ".join(item.name for item in worktrees)
        raise MetaError(f"未找到 worktree: {', '.join(unknown)}，可选: {available}")

    canonical_names = [item.name for item in targets]
    dirty_names = [name for name in dirty_names if name in canonical_names]
    if (
        not dry_run
        and not yes
        and not confirm_remove_worktrees(
            canonical_names,
            dirty_names=dirty_names,
            force=force,
        )
    ):
        print_styled("已取消。", AnsiStyle.WARN, file=sys.stderr)
        return int(ExitCode.CANCELLED)

    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []
    for item in targets:
        error = _remove_plain_worktree(repo_root, item, force=force, dry_run=dry_run)
        if error is None:
            succeeded.append(item.name)
        else:
            failed.append((item.name, error))
            print_styled(f"删除失败 {item.name}: {error}", AnsiStyle.ERROR, file=sys.stderr)

    summary = f"汇总: 成功 {len(succeeded)} 个，失败 {len(failed)} 个。"
    print_styled(summary, AnsiStyle.ERROR if failed else AnsiStyle.OK)
    if failed and not force:
        print_styled("提示: 如确认丢弃未提交修改或残留文件，可追加 --force (-f) 重试。", AnsiStyle.DIM, file=sys.stderr)
    if not dry_run and current_name and current_name in succeeded:
        print_styled(
            f"提示: current.code-workspace 原指向的 '{current_name}' 已删除，可运行 pmeta workspace 切换到其他 worktree。",
            AnsiStyle.WARN,
        )
    return int(ExitCode.FAILURE if failed else ExitCode.SUCCESS)


def _run_plain_remove(
    args: argparse.Namespace,
    start: Path,
    current_workspace_dir: Path = FALLBACK_WORKSPACE_DIR,
) -> int:  # pylint: disable=too-many-locals
    """git 模式：按 git worktree 删除并清理对应分支。"""
    repo_root = find_git_root(start)
    # 主工作区（通常是 master/main checkout）不可通过 worktree remove 删除，直接排除
    worktrees = [item for item in list_git_worktrees(repo_root) if not item.main]
    if not worktrees:
        raise MetaError(f"仓库没有可删除的 worktree（主工作区不可删除）: {repo_root}")

    current_name = _detect_plain_current(current_workspace_dir, WORKSPACE_FILE_NAME, worktrees)
    resolved = _resolve_remove_targets(args, current_name, worktrees)
    if resolved is None:
        return int(ExitCode.CANCELLED)
    target_names, dirty_names = resolved
    return _delete_git_worktrees(
        repo_root,
        worktrees,
        target_names,
        dirty_names,
        current_name=current_name,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )


def _remove_git_names_fallback(
    args: argparse.Namespace,
    start: Path,
    names: Sequence[str],
    current_workspace_dir: Path,
) -> int:
    """meta 模式 --fallback：将未命中 meta 集的名称按 git worktree 删除。"""
    repo_root = find_git_root(start)
    worktrees = [item for item in list_git_worktrees(repo_root) if not item.main]
    if not worktrees:
        raise MetaError(f"仓库没有可删除的 worktree（主工作区不可删除）: {repo_root}")
    current_name = _detect_plain_current(current_workspace_dir, WORKSPACE_FILE_NAME, worktrees)
    return _delete_git_worktrees(
        repo_root,
        worktrees,
        names,
        [],
        current_name=current_name,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
        yes=bool(args.yes),
    )


def _git_mode_current_dir(args: argparse.Namespace) -> Path:
    """git 模式下 current.code-workspace 探测目录：有 .meta.yaml 用 worktrees_dir，否则用用户缓存目录。"""
    try:
        return read_worktrees_dir(find_workspace_root(args.root))
    except MetaError:
        return FALLBACK_WORKSPACE_DIR


def _detect_meta_remove_context(workspace_root: Path) -> tuple[Path | None, str | None]:
    """读取 worktrees_dir 并从 current.code-workspace 反推当前集名；失败时目录置 None。"""
    try:
        worktrees_dir = read_worktrees_dir(workspace_root)
        return worktrees_dir, detect_current_worktree_set(worktrees_dir)
    except MetaError:
        return None, None


def _remove_meta_sets(  # pylint: disable=too-many-arguments
    args: argparse.Namespace,
    workspace_root: Path,
    target_names: Sequence[str],
    dirty_names: Sequence[str],
    current_name: str | None,
    sets_by_name: dict[str, WorktreeSet],
    *,
    worktrees_dir: Path | None = None,
) -> int:
    """删除 meta worktree 集并清理主仓库分支，返回退出码（130 表示用户取消）。"""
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
            worktrees_dir=worktrees_dir,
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
    if failed and not args.force:
        print_styled("提示: 如确认丢弃未提交修改或残留文件，可追加 --force (-f) 重试。", AnsiStyle.DIM, file=sys.stderr)
    if not args.dry_run and current_name and current_name in succeeded:
        print_styled(
            f"提示: current.code-workspace 原指向的 '{current_name}' 已删除，可运行 pmeta workspace 切换到其他集。",
            AnsiStyle.WARN,
        )
    return int(ExitCode.FAILURE if failed else ExitCode.SUCCESS)


def _split_remove_targets(
    target_names: Sequence[str],
    sets_by_name: dict[str, WorktreeSet],
    worktrees_dir: Path | None,
    *,
    allow_fallback: bool,
) -> tuple[list[str], list[str]]:
    """按是否命中 meta 集将显式目标拆分为 (meta_targets, git_fallback_targets)。"""
    if not allow_fallback:
        return list(target_names), []
    meta_targets: list[str] = []
    git_targets: list[str] = []
    for name in target_names:
        if name in sets_by_name or (worktrees_dir is not None and (worktrees_dir / name).is_dir()):
            meta_targets.append(name)
        else:
            git_targets.append(name)
    return meta_targets, git_targets


def _run_remove(args: argparse.Namespace) -> int:
    start = Path(args.root).expanduser() if args.root else Path.cwd()
    if args.mode == WorkspaceMode.GIT:
        return _run_plain_remove(args, start, _git_mode_current_dir(args))
    allow_fallback = _allow_git_fallback(args)
    try:
        workspace_root = find_workspace_root(args.root)
    except MetaError:
        if allow_fallback:
            return _run_plain_remove(args, start, FALLBACK_WORKSPACE_DIR)
        raise
    worktrees_dir, current_name = _detect_meta_remove_context(workspace_root)

    sets = _load_sets(workspace_root)
    if allow_fallback and not args.names and not sets:
        return _run_plain_remove(args, start, worktrees_dir or FALLBACK_WORKSPACE_DIR)
    sets_by_name = {item.name: item for item in sets}
    resolved = _resolve_remove_targets(args, current_name, sets)
    if resolved is None:
        return int(ExitCode.CANCELLED)
    target_names, dirty_names = resolved

    target_names, git_names = _split_remove_targets(
        target_names,
        sets_by_name,
        worktrees_dir,
        allow_fallback=allow_fallback,
    )
    dirty_names = [name for name in dirty_names if name in target_names]

    exit_code = int(ExitCode.SUCCESS)
    if target_names:
        meta_code = _remove_meta_sets(
            args,
            workspace_root,
            target_names,
            dirty_names,
            current_name,
            sets_by_name,
            worktrees_dir=worktrees_dir,
        )
        if meta_code == ExitCode.CANCELLED:
            return meta_code
        exit_code = meta_code

    if git_names:
        git_code = _remove_git_names_fallback(args, start, git_names, worktrees_dir or FALLBACK_WORKSPACE_DIR)
        if git_code != ExitCode.SUCCESS:
            exit_code = int(ExitCode.FAILURE)
    return exit_code


def _run_sync(args: argparse.Namespace) -> int:
    start = Path(args.root).expanduser() if args.root else Path.cwd()
    if args.mode == WorkspaceMode.GIT:
        settings_path = update_plain_vscode_settings(find_git_root(start))
        emit(f"{paint('Updated', AnsiStyle.OK)} {paint(settings_path, AnsiStyle.PATH)}")
        return int(ExitCode.SUCCESS)
    try:
        workspace_root = find_workspace_root(args.root)
        managed_paths = load_managed_paths(workspace_root)
        settings_path, managed_count, kept_count, excluded_count = update_vscode_settings(
            workspace_root,
            extra_keep=args.keep,
            managed_paths=managed_paths,
        )
        ignore_path, ignore_repo_count = update_ignore_file(
            workspace_root,
            extra_keep=args.keep,
            managed_paths=managed_paths,
        )
        gitignore_path, gitignore_created, gitignore_added = sync_gitignore_file(workspace_root)
    except MetaError:
        if not _allow_git_fallback(args):
            raise
        settings_path = update_plain_vscode_settings(find_git_root(start))
        emit(f"{paint('Updated', AnsiStyle.OK)} {paint(settings_path, AnsiStyle.PATH)}")
        return int(ExitCode.SUCCESS)
    emit(
        f"{paint('Updated', AnsiStyle.OK)} {paint(settings_path, AnsiStyle.PATH)}: "
        f"kept {managed_count} managed repos + {kept_count} root entries, "
        f"excluded {excluded_count} entries."
    )
    emit(
        f"{paint('Updated', AnsiStyle.OK)} {paint(ignore_path, AnsiStyle.PATH)}: "
        f"allowed {ignore_repo_count} managed repos."
    )
    if gitignore_created:
        emit(f"{paint('Created', AnsiStyle.OK)} {paint(gitignore_path, AnsiStyle.PATH)}")
    elif gitignore_added:
        emit(
            f"{paint('Updated', AnsiStyle.OK)} {paint(gitignore_path, AnsiStyle.PATH)}: "
            f"appended {gitignore_added} missing rules."
        )
    else:
        emit(f"{paint('Unchanged', AnsiStyle.DIM)} {paint(gitignore_path, AnsiStyle.PATH)}")
    return int(ExitCode.SUCCESS)


def _resolve_workspace_root_by_mode(args: argparse.Namespace) -> Path:
    """按 --mode 解析工作区根：git 定位 Git 根，meta 要求 .meta.yaml，auto 优先 .meta.yaml 并回退 Git 根。"""
    start = Path(args.root).expanduser() if args.root else Path.cwd()
    if args.mode == WorkspaceMode.GIT:
        return find_git_root(start)
    try:
        return find_workspace_root(args.root)
    except MetaError:
        if _allow_git_fallback(args):
            return find_git_root(start)
        raise


def _run_link_env(args: argparse.Namespace) -> int:
    workspace_root = _resolve_workspace_root_by_mode(args)
    return link_worktree_env(
        workspace_root,
        sys.stdin.read(),
        extra_patterns=args.pattern,
    )


def _run_hook(args: argparse.Namespace) -> int:
    workspace_root = _resolve_workspace_root_by_mode(args)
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
    if args.command == Command.SYNC:
        return _run_sync(args)
    if args.command == Command.LINK_ENV:
        return _run_link_env(args)
    if args.command == Command.HOOK:
        return _run_hook(args)
    raise MetaError(f"不支持的子命令: {args.command}")
