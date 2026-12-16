"""调度 pmerge 的 scan、normalize、show 与 run 子命令流程。"""

from __future__ import annotations

import argparse
import sys

from plum_tools._pmerge.constants import Command, ExitCode, ShowStatus
from plum_tools._pmerge.execution import execute_plan, revalidate_plan
from plum_tools._pmerge.normalize import scan_normalize
from plum_tools._pmerge.plans import load_plan, resolve_plan_path, save_plan
from plum_tools._pmerge.reporting import ReportFilter, render_report
from plum_tools._pmerge.scanner import resolve_and_validate_roots, resolve_and_validate_sources, scan_merge
from plum_tools.utils.printer import emit


def _run_scan(args: argparse.Namespace) -> int:
    sources, dest = resolve_and_validate_roots(args.src, args.dest)
    plan = scan_merge(sources, dest, args.depth, args.ignore_patterns)
    plan_path = resolve_plan_path(args.save_plan)

    if plan.conflicts:
        render_report(plan, output_format=args.output_format, plan_path=None)
        emit(
            "已停止: 检测到冲突，未保存迁移计划；请处理冲突或调整 --depth 后重新预览。",
            file=sys.stderr,
        )
        return ExitCode.FAILURE

    save_plan(plan_path, plan, allow_overwrite=args.save_plan is None)
    render_report(plan, output_format=args.output_format, plan_path=plan_path)
    return ExitCode.SUCCESS


def _run_normalize(args: argparse.Namespace) -> int:
    sources = resolve_and_validate_sources(args.src)
    plan = scan_normalize(sources, args.ignore_patterns, preferred_remote=args.remote)
    plan_path = resolve_plan_path(args.save_plan)

    if plan.conflicts:
        render_report(plan, output_format=args.output_format, plan_path=None)
        emit(
            "已停止: 检测到冲突，未保存迁移计划；请处理冲突后重新预览。",
            file=sys.stderr,
        )
        return ExitCode.FAILURE

    save_plan(plan_path, plan, allow_overwrite=args.save_plan is None)
    render_report(plan, output_format=args.output_format, plan_path=plan_path)
    return ExitCode.SUCCESS


def _run_show(args: argparse.Namespace) -> int:
    plan_path = resolve_plan_path(args.from_plan)
    plan, _, _ = load_plan(plan_path)
    errors = revalidate_plan(plan)
    report_filter = ReportFilter(
        paths=tuple(args.path),
        status=ShowStatus(args.status),
    )
    render_report(
        plan,
        output_format=args.output_format,
        plan_path=plan_path,
        revalidation_errors=errors,
        report_filter=report_filter,
    )
    return ExitCode.FAILURE if errors else ExitCode.SUCCESS


def _run_execute(args: argparse.Namespace) -> int:
    plan_path = resolve_plan_path(args.from_plan)
    plan, sig, checksum = load_plan(plan_path)
    errors = revalidate_plan(plan)
    render_report(plan, as_json=False, plan_path=plan_path, revalidation_errors=errors)
    if errors:
        return ExitCode.FAILURE
    return execute_plan(
        plan,
        plan_path=plan_path,
        loaded_sig=sig,
        loaded_checksum=checksum,
        yes=args.yes,
        keep_empty_dirs=args.keep_empty_dirs,
    )


def run(args: argparse.Namespace) -> int:
    """按子命令分发 pmerge 流程，返回退出码。"""
    if args.command == Command.SCAN:
        return _run_scan(args)
    if args.command == Command.NORMALIZE:
        return _run_normalize(args)
    if args.command == Command.SHOW:
        return _run_show(args)
    return _run_execute(args)
