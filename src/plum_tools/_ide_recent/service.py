"""调度 pide_recent 的 scan、show 与 run 子命令流程。"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from rich.console import Console

from plum_tools._ide_recent.agent_storage import (
    discover_agent_targets,
    is_codex_running,
    process_claude_project_dir_target,
    process_generic_sqlite_target,
    process_text_file_target,
)
from plum_tools._ide_recent.atuin_storage import (
    discover_atuin_targets,
    is_atuin_daemon_running,
    process_atuin_history_target,
)
from plum_tools._ide_recent.constants import CONFIRM_WORD, AppName, Command, ExitCode
from plum_tools._ide_recent.models import PathRule, RecentPlan, TargetResult
from plum_tools._ide_recent.orca_storage import (
    discover_orca_targets,
    is_orca_running,
    process_orca_profile_state_target,
)
from plum_tools._ide_recent.plans import load_plan, read_plan_file, resolve_plan_path, save_plan
from plum_tools._ide_recent.reporting import render_report
from plum_tools._ide_recent.rewriter import parse_path_rules, parse_text_rules
from plum_tools._ide_recent.storage import (
    detect_running_apps,
    discover_targets,
    expand_apps,
    process_sqlite_target,
    process_storage_json_target,
    process_workspace_storage_target,
)
from plum_tools.utils.printer import ReportStyle, display_path


def _scan_ide_targets(
    apps: tuple[AppName, ...],
    rules: tuple[PathRule, ...],
    *,
    skip_workspace_hash: bool,
    app_support_dir: Path | None,
    home_dir: Path | None,
) -> list[TargetResult]:
    results: list[TargetResult] = []
    for app, kind, path in discover_targets(apps, app_support_dir=app_support_dir, home_dir=home_dir):
        if kind == "sqlite":
            results.extend(process_sqlite_target(app, path, rules, apply=False, backup=False))
        elif kind == "storage_json":
            result = process_storage_json_target(app, path, rules, apply=False, backup=False)
            if result is not None:
                results.append(result)
        elif kind == "workspace_dir" and not skip_workspace_hash:
            result = process_workspace_storage_target(app, path, rules, apply=False, backup=False)
            if result is not None:
                results.append(result)
    return results


def _scan_agent_targets(
    apps: tuple[AppName, ...],
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
    *,
    home_dir: Path | None,
) -> list[TargetResult]:
    results: list[TargetResult] = []
    for app, kind, path in discover_agent_targets(apps, home_dir=home_dir):
        if kind == "text_file":
            result = process_text_file_target(app, path, rules, apply=False, backup=False, literals=literals)
        elif kind == "agent_sqlite":
            result = process_generic_sqlite_target(app, path, rules, apply=False, backup=False, literals=literals)
        else:
            result = process_claude_project_dir_target(app, path, rules, apply=False, backup=False)
        if result is not None:
            results.append(result)
    return results


def _scan_atuin_targets(
    apps: tuple[AppName, ...],
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
    *,
    home_dir: Path | None,
) -> list[TargetResult]:
    results: list[TargetResult] = []
    for app, _kind, path in discover_atuin_targets(apps, home_dir=home_dir):
        result = process_atuin_history_target(app, path, rules, apply=False, backup=False, literals=literals)
        if result is not None:
            results.append(result)
    return results


def _scan_orca_targets(
    apps: tuple[AppName, ...],
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
    *,
    app_support_dir: Path | None,
    home_dir: Path | None,
) -> list[TargetResult]:
    results: list[TargetResult] = []
    for app, kind, path in discover_orca_targets(apps, app_support_dir=app_support_dir, home_dir=home_dir):
        if kind == "orca_profile_state":
            result = process_orca_profile_state_target(app, path, rules, apply=False, backup=False, literals=literals)
        elif kind == "agent_sqlite":
            result = process_generic_sqlite_target(app, path, rules, apply=False, backup=False, literals=literals)
        else:
            result = process_text_file_target(app, path, rules, apply=False, backup=False, literals=literals)
        if result is not None:
            results.append(result)
    return results


def _run_scan(
    args: argparse.Namespace,
    *,
    app_support_dir: Path | None,
    home_dir: Path | None,
) -> int:
    apps = expand_apps(args.app_names)
    rules = parse_path_rules(args.mappings, home=home_dir) if args.mappings else ()
    literals = parse_text_rules(args.replacements) if args.replacements else ()
    plan_path = resolve_plan_path(args.save_plan)

    results = _scan_ide_targets(
        apps,
        rules,
        skip_workspace_hash=args.skip_workspace_hash,
        app_support_dir=app_support_dir,
        home_dir=home_dir,
    )
    results.extend(_scan_agent_targets(apps, rules, literals, home_dir=home_dir))
    results.extend(_scan_orca_targets(apps, rules, literals, app_support_dir=app_support_dir, home_dir=home_dir))
    results.extend(_scan_atuin_targets(apps, rules, literals, home_dir=home_dir))

    plan = RecentPlan(
        apps=apps,
        mappings=tuple(args.mappings or ()),
        replacements=tuple(args.replacements or ()),
        skip_workspace_hash=args.skip_workspace_hash,
        results=tuple(results),
        created_at=time.time(),
    )
    save_plan(plan_path, plan, allow_overwrite=args.save_plan is None)
    render_report(apps, rules, results, apply=False, plan_path=plan_path, as_json=args.json)
    return ExitCode.SUCCESS


def _run_show(args: argparse.Namespace, *, home_dir: Path | None) -> int:
    plan_path = resolve_plan_path(args.from_plan)
    plan, _, _ = load_plan(plan_path)
    rules = parse_path_rules(plan.mappings, home=home_dir) if plan.mappings else ()
    render_report(plan.apps, rules, plan.results, apply=False, plan_path=plan_path, as_json=args.json)
    return ExitCode.SUCCESS


def _confirm_run(plan: RecentPlan, yes: bool, console: Console, error_console: Console) -> int | None:
    if yes:
        return None
    if not sys.stdin.isatty():
        error_console.print(f"[{ReportStyle.ERROR}]非交互环境必须显式使用 --yes。[/{ReportStyle.ERROR}]")
        return ExitCode.USAGE
    answer = input(f"将按计划写入上述 {len(plan.results)} 个目标，输入 {CONFIRM_WORD} 确认: ")
    if answer.strip().casefold() != CONFIRM_WORD.casefold():
        console.print("已取消。")
        return ExitCode.SUCCESS
    return None


# 仅纯文本重写目标接受字面替换规则；路径语义目标（JSON/目录名）只使用路径映射。
_LITERAL_PROCESSORS = {
    "text_file": process_text_file_target,
    "agent_sqlite": process_generic_sqlite_target,
    "atuin_history": process_atuin_history_target,
    "orca_profile_state": process_orca_profile_state_target,
}


def _apply_single_target(
    target: TargetResult,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
    *,
    backup: bool,
) -> TargetResult | None:
    """按 target_type 分派执行单个非 SQLite 计划目标。"""
    literal_processor = _LITERAL_PROCESSORS.get(target.target_type)
    if literal_processor is not None:
        if not target.path.is_file():
            return None
        return literal_processor(target.app, target.path, rules, apply=True, backup=backup, literals=literals)
    handlers = {
        "storage_json": (Path.is_file, process_storage_json_target),
        "workspace_dir": (Path.is_dir, process_workspace_storage_target),
        "claude_dir": (Path.is_dir, process_claude_project_dir_target),
    }
    entry = handlers.get(target.target_type)
    if entry is None:
        return None
    exists_check, processor = entry
    if not exists_check(target.path):
        return None
    return processor(target.app, target.path, rules, apply=True, backup=backup)


def _apply_planned_targets(
    plan: RecentPlan,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
    *,
    backup: bool,
) -> list[TargetResult]:
    """仅对计划中已命中的目标逐一执行写入，跳过全盘扫描。"""
    applied_results: list[TargetResult] = []
    processed_sqlite: set[tuple[AppName, Path]] = set()

    for target in plan.results:
        if target.target_type == "sqlite":
            key = (target.app, target.path)
            if key in processed_sqlite or not target.path.is_file():
                continue
            processed_sqlite.add(key)
            applied_results.extend(process_sqlite_target(target.app, target.path, rules, apply=True, backup=backup))
            continue
        res = _apply_single_target(target, rules, literals, backup=backup)
        if res is not None:
            applied_results.append(res)
    return applied_results


def _remove_plan_file(
    plan_path: Path,
    loaded_sig: tuple[int, int, int, int],
    loaded_checksum: str,
    console: Console,
    error_console: Console,
) -> int:
    try:
        _, current_sig, current_checksum = read_plan_file(plan_path)
        if current_sig != loaded_sig or current_checksum != loaded_checksum:
            raise ValueError("替换计划在执行期间发生变化，已保留")
        plan_path.unlink()
    except (OSError, ValueError) as exc:
        error_console.print(f"[{ReportStyle.ERROR}]计划文件清理失败: {exc}[/{ReportStyle.ERROR}]")
        return ExitCode.FAILURE
    console.print(f"已移除替换计划: {display_path(plan_path)}")
    return ExitCode.SUCCESS


def _run_execute(args: argparse.Namespace, *, home_dir: Path | None) -> int:  # pylint: disable=too-many-locals
    console = Console()
    error_console = Console(stderr=True)
    plan_path = resolve_plan_path(args.from_plan)
    plan, sig, checksum = load_plan(plan_path)
    rules = parse_path_rules(plan.mappings, home=home_dir) if plan.mappings else ()
    literals = parse_text_rules(plan.replacements) if plan.replacements else ()

    if not args.force and plan.results:
        target_apps = tuple(dict.fromkeys(item.app for item in plan.results))
        running = detect_running_apps(target_apps)
        running_names = [spec.display_name for spec in running]
        if AppName.CODEX in target_apps and is_codex_running():
            running_names.append("Codex")
        if AppName.ORCA in target_apps and is_orca_running():
            running_names.append("Orca")
        if AppName.ATUIN in target_apps and is_atuin_daemon_running():
            running_names.append("Atuin daemon")
        if running_names:
            names = "、".join(running_names)
            error_console.print(
                f"[{ReportStyle.ERROR}]已停止: 检测到 {names} 仍在运行，请先完全退出相关程序"
                "（IDE/Orca 使用 Cmd + Q，Atuin 使用 atuin daemon stop）后再执行 run，"
                f"或使用 --force 强制写入。[/{ReportStyle.ERROR}]"
            )
            return ExitCode.FAILURE

    render_report(plan.apps, rules, plan.results, apply=False, plan_path=plan_path)
    if not plan.results:
        return _remove_plan_file(plan_path, sig, checksum, console, error_console)

    confirm = _confirm_run(plan, args.yes, console, error_console)
    if confirm is not None:
        return confirm

    applied = _apply_planned_targets(plan, rules, literals, backup=not args.no_backup)
    total_changes = sum(len(item.changes) for item in applied)
    console.print(
        f"[{ReportStyle.CLEAN}]完成: 已写入 {len(applied)} 个目标，共 {total_changes} 处替换。[/{ReportStyle.CLEAN}]"
    )
    if any(item.target_type == "atuin_history" and item.kind == "atuin_history+records" for item in applied):
        console.print(
            f"\n[{ReportStyle.ISSUE}]Atuin 远端同步指引（已基于最新 history.db 重建本地 records.db）:[/{ReportStyle.ISSUE}]\n"
            "  1. 确认其他机器已暂停自动同步（auto_sync = false）且无未拉取增量\n"
            "  2. 本机强制推送覆盖远端: atuin store push --force\n"
            "  3. 其他机器拉取并重建索引: atuin store pull --force && atuin store rebuild history\n"
            "  4. 完成后恢复 auto_sync = true（如使用 daemon，再重启 atuin daemon）"
        )
    return _remove_plan_file(plan_path, sig, checksum, console, error_console)


def run(
    args: argparse.Namespace,
    *,
    app_support_dir: Path | None = None,
    home_dir: Path | None = None,
) -> int:
    """按子命令分发 scan/show/run 流程，返回退出码。"""
    if args.command == Command.SCAN:
        return _run_scan(args, app_support_dir=app_support_dir, home_dir=home_dir)
    if args.command == Command.SHOW:
        return _run_show(args, home_dir=home_dir)
    return _run_execute(args, home_dir=home_dir)
