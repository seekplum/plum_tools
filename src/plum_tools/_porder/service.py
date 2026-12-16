"""porder 业务调度：Git 模式与多文件模式执行与状态输出。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from plum_tools._porder.constants import ConfigFormat, ExitCode, FileStatus
from plum_tools._porder.formats import detect_format, process_content
from plum_tools._porder.git_ops import (
    GitError,
    build_git_spec,
    get_repo_root,
    get_staged_file_mode,
    list_modified_relpaths,
    read_git_blob,
    to_repo_relpath,
    write_staged_content,
)
from plum_tools._porder.models import GitReorderOptions, RunSummary, TargetResult


def _resolve_output_status(changed: bool, dry_run: bool) -> FileStatus:
    if not changed:
        return FileStatus.UNCHANGED
    return FileStatus.WOULD_UPDATE if dry_run else FileStatus.UPDATED


def _reorder_single_file(
    target_path: Path,
    template_text: str,
    config_format: ConfigFormat,
    *,
    json_indent: int | None,
    dry_run: bool,
) -> tuple[FileStatus, str]:
    target_text = target_path.read_text(encoding="utf-8")
    new_text = process_content(target_text, template_text, config_format, json_indent=json_indent)
    changed = new_text != target_text
    if changed and not dry_run:
        target_path.write_text(new_text, encoding="utf-8")
    return _resolve_output_status(changed, dry_run), ""


def _reorder_staged_entry(
    repo_root: Path,
    relpath: str,
    template_text: str,
    config_format: ConfigFormat,
    *,
    json_indent: int | None,
    dry_run: bool,
) -> tuple[FileStatus, str]:
    mode = get_staged_file_mode(repo_root, relpath)
    if mode is None:
        return FileStatus.SKIPPED, "暂存区中不存在该文件或存在合并冲突"

    staged_text = read_git_blob(repo_root, f":{relpath}")
    if staged_text is None:
        return FileStatus.SKIPPED, "无法读取暂存区内容"

    new_text = process_content(staged_text, template_text, config_format, json_indent=json_indent)
    changed = new_text != staged_text
    if changed and not dry_run:
        write_staged_content(repo_root, relpath, new_text, mode)
    return _resolve_output_status(changed, dry_run), ""


def _print_result(prefix: str, item: TargetResult, ref_label: str) -> None:
    label_map = {
        FileStatus.UPDATED: f"[{prefix}] 已按 {ref_label} 顺序重排: {item.path}",
        FileStatus.WOULD_UPDATE: f"[{prefix}][预览] 需要按 {ref_label} 顺序重排: {item.path}",
        FileStatus.UNCHANGED: f"[{prefix}] 顺序一致，无变化: {item.path}",
        FileStatus.SKIPPED: f"[跳过] {item.message}: {item.path}",
        FileStatus.ERROR: f"[错误] 处理 {item.path} 失败: {item.message}",
    }
    stream = sys.stderr if item.status in (FileStatus.SKIPPED, FileStatus.ERROR) else sys.stdout
    print(label_map[item.status], file=stream)

    if item.staged_status is None:
        return

    staged_map = {
        FileStatus.UPDATED: f"      └─ 暂存区已按 {ref_label} 顺序独立更新: {item.path}",
        FileStatus.WOULD_UPDATE: f"      └─ [预览] 暂存区需要按 {ref_label} 顺序更新: {item.path}",
        FileStatus.UNCHANGED: f"      └─ 暂存区顺序一致，无变化: {item.path}",
        FileStatus.SKIPPED: f"      └─ [跳过暂存区] {item.staged_message}: {item.path}",
        FileStatus.ERROR: f"      └─ [暂存区错误] {item.staged_message}: {item.path}",
    }
    staged_stream = sys.stderr if item.staged_status in (FileStatus.SKIPPED, FileStatus.ERROR) else sys.stdout
    print(staged_map[item.staged_status], file=staged_stream)


def _run_staged_reorder(
    repo_root: Path,
    relpath: str,
    base_text: str,
    config_format: ConfigFormat,
    options: GitReorderOptions,
) -> tuple[FileStatus, str]:
    try:
        return _reorder_staged_entry(
            repo_root,
            relpath,
            base_text,
            config_format,
            json_indent=options.json_indent,
            dry_run=options.dry_run,
        )
    except Exception as exc:
        return FileStatus.ERROR, str(exc)


def _process_git_item(
    repo_root: Path,
    display_path: str,
    relpath: str,
    options: GitReorderOptions,
) -> TargetResult:
    work_path = repo_root / relpath
    config_format = detect_format(work_path, options.explicit_format)
    if config_format is None:
        return TargetResult(path=display_path, status=FileStatus.SKIPPED, message="不支持的文件格式")

    if not options.staged_only and not work_path.exists():
        return TargetResult(path=display_path, status=FileStatus.SKIPPED, message="工作区文件不存在")

    base_text = read_git_blob(repo_root, build_git_spec(options.ref, relpath))
    if base_text is None:
        return TargetResult(path=display_path, status=FileStatus.SKIPPED, message=f"{options.ref} 中不存在该文件")

    if options.staged_only:
        st_status, st_msg = _run_staged_reorder(repo_root, relpath, base_text, config_format, options)
        return TargetResult(path=display_path, status=st_status, message=st_msg)

    try:
        work_status, work_msg = _reorder_single_file(
            work_path,
            base_text,
            config_format,
            json_indent=options.json_indent,
            dry_run=options.dry_run,
        )
    except Exception as exc:
        return TargetResult(path=display_path, status=FileStatus.ERROR, message=str(exc))

    staged_status: FileStatus | None = None
    staged_msg = ""
    if options.sync_staged:
        staged_status, staged_msg = _run_staged_reorder(repo_root, relpath, base_text, config_format, options)

    return TargetResult(
        path=display_path,
        status=work_status,
        message=work_msg,
        staged_status=staged_status,
        staged_message=staged_msg,
    )


def _resolve_git_targets(
    repo_root: Path,
    files: list[str],
    options: GitReorderOptions,
    summary: RunSummary,
) -> list[tuple[str, str]]:
    if files:
        targets: list[tuple[str, str]] = []
        for raw in files:
            try:
                relpath = to_repo_relpath(Path(raw), repo_root)
            except GitError as exc:
                item = TargetResult(path=raw, status=FileStatus.SKIPPED, message=str(exc))
                summary.results.append(item)
                _print_result("Git", item, options.ref)
                continue
            targets.append((raw, relpath))
        return targets

    modified = list_modified_relpaths(
        repo_root,
        ref=options.ref,
        include_staged=(options.sync_staged or options.staged_only),
    )
    return [
        (relpath, relpath)
        for relpath in modified
        if detect_format(repo_root / relpath, options.explicit_format) is not None
        and (options.staged_only or (repo_root / relpath).exists())
    ]


def run_git_mode(files: list[str], options: GitReorderOptions) -> RunSummary:
    """Git 模式：以指定 ref 为基准重排工作区和/或暂存区中的配置文件。"""
    repo_root = get_repo_root(Path.cwd())
    summary = RunSummary()
    targets = _resolve_git_targets(repo_root, files, options, summary)

    if not files and not targets:
        print(f"未发现相对于 {options.ref} 有变更的受支持配置文件。")
        return summary

    prefix = "Git:暂存区" if options.staged_only else "Git"
    for display_path, relpath in targets:
        item = _process_git_item(repo_root, display_path, relpath, options)
        summary.results.append(item)
        _print_result(prefix, item, options.ref)

    return summary


def run_files_mode(
    files: list[str],
    *,
    explicit_format: str | None = None,
    json_indent: int | None = None,
    dry_run: bool = False,
) -> RunSummary:
    """多文件模式：以第 1 个文件为基准，重排后续所有文件。"""
    if len(files) < 2:
        raise ValueError("非 Git 模式下至少需要传入 2 个文件（第 1 个作为基准，后续文件按其顺序重排）。")

    base_path = Path(files[0])
    if not base_path.exists():
        raise FileNotFoundError(f"基准文件不存在: {base_path}")

    base_format = detect_format(base_path, explicit_format)
    if base_format is None:
        raise ValueError(f"无法识别基准文件格式: {base_path}（可通过 --format 显式指定）")

    base_text = base_path.read_text(encoding="utf-8")
    summary = RunSummary()

    for raw in files[1:]:
        target_path = Path(raw)
        if not target_path.exists():
            item = TargetResult(path=raw, status=FileStatus.SKIPPED, message="目标文件不存在")
            summary.results.append(item)
            _print_result("Files", item, base_path.name)
            continue

        target_format = detect_format(target_path, explicit_format)
        if target_format != base_format:
            item = TargetResult(
                path=raw,
                status=FileStatus.SKIPPED,
                message=f"格式与基准文件不一致 ({target_format or '未知'} != {base_format})",
            )
            summary.results.append(item)
            _print_result("Files", item, base_path.name)
            continue

        try:
            status, msg = _reorder_single_file(
                target_path,
                base_text,
                target_format,
                json_indent=json_indent,
                dry_run=dry_run,
            )
            item = TargetResult(path=raw, status=status, message=msg)
        except Exception as exc:
            item = TargetResult(path=raw, status=FileStatus.ERROR, message=str(exc))

        summary.results.append(item)
        _print_result("Files", item, base_path.name)

    return summary


def run(args: argparse.Namespace) -> int:
    """根据解析后的参数执行重排流程并返回退出码。"""
    dry_run = bool(args.dry_run or args.check)
    if args.git:
        summary = run_git_mode(
            args.files,
            GitReorderOptions(
                ref=args.ref,
                sync_staged=args.staged,
                staged_only=args.staged_only,
                explicit_format=args.config_format,
                json_indent=args.indent,
                dry_run=dry_run,
            ),
        )
    else:
        summary = run_files_mode(
            args.files,
            explicit_format=args.config_format,
            json_indent=args.indent,
            dry_run=dry_run,
        )

    if summary.has_errors:
        return int(ExitCode.FAILURE)
    if args.check and summary.has_changes:
        return int(ExitCode.CHANGED)
    return int(ExitCode.SUCCESS)
