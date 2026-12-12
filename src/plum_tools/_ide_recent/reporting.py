"""渲染 pide_recent 的 Rich 预览/执行报告与 JSON 输出。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.text import Text
from rich.tree import Tree

from plum_tools._ide_recent.constants import APP_DISPLAY_NAMES, AppName
from plum_tools._ide_recent.models import PathRule, TargetResult
from plum_tools.utils.printer import ReportStyle, display_path

_MAX_PREVIEW_CHANGES_PER_FILE = 10


def build_json_report(
    apps: Sequence[AppName],
    rules: tuple[PathRule, ...],
    results: Sequence[TargetResult],
    *,
    apply: bool,
    plan_path: Path | None = None,
) -> dict[str, Any]:
    """构造结构化 JSON 报告。"""
    return {
        "mode": "apply" if apply else "preview",
        "plan_path": display_path(plan_path) if plan_path else None,
        "apps": [str(app) for app in apps],
        "rules": [{"old": display_path(rule.old_abs), "new": display_path(rule.new_abs)} for rule in rules],
        "summary": {
            "matched_files": len(results),
            "total_changes": sum(len(item.changes) for item in results),
        },
        "targets": [
            {
                "app": str(item.app),
                "path": display_path(item.path),
                "kind": item.kind,
                "applied": item.applied,
                "backup_path": display_path(item.backup_path) if item.backup_path else None,
                "change_count": len(item.changes),
                "changes": [{"old": change.old, "new": change.new} for change in item.changes],
            }
            for item in results
        ],
    }


def _render_result_tree(result: TargetResult) -> Tree:
    app_label = APP_DISPLAY_NAMES[result.app]
    header = Text()
    header.append(f"[{app_label}] ", style=ReportStyle.TITLE)
    header.append(display_path(result.path), style=ReportStyle.PATH)
    header.append(f"  ({result.kind}，匹配 {len(result.changes)} 处)", style=ReportStyle.COMMIT)
    if result.applied:
        header.append("  [已写入]", style=ReportStyle.CLEAN)

    tree = Tree(header, guide_style="dim")
    if result.backup_path:
        tree.add(Text(f"备份: {display_path(result.backup_path)}", style="dim"))
    for change in result.changes[:_MAX_PREVIEW_CHANGES_PER_FILE]:
        line = Text()
        line.append(change.old, style=ReportStyle.ISSUE)
        line.append("  ->  ", style="dim")
        line.append(change.new, style=ReportStyle.CLEAN)
        tree.add(line)
    remaining = len(result.changes) - _MAX_PREVIEW_CHANGES_PER_FILE
    if remaining > 0:
        tree.add(Text(f"... 其余 {remaining} 处略", style="dim"))
    return tree


def render_report(
    apps: Sequence[AppName],
    rules: tuple[PathRule, ...],
    results: Sequence[TargetResult],
    *,
    apply: bool,
    plan_path: Path | None = None,
    as_json: bool = False,
    console: Console | None = None,
) -> None:
    """按终端树形或 JSON 格式输出替换报告。"""
    if as_json:
        print(
            json.dumps(
                build_json_report(apps, rules, results, apply=apply, plan_path=plan_path),
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    out = console or Console()
    mode_text = "执行写入" if apply else "预览模式（未修改任何文件）"
    out.print(f"[bold cyan]IDE / AI 工具历史与配置路径替换 — {mode_text}[/bold cyan]")
    out.print(f"  目标应用: {', '.join(APP_DISPLAY_NAMES[app] for app in apps)}")
    out.print(
        "  路径映射: " + ", ".join(f"{display_path(rule.old_abs)} -> {display_path(rule.new_abs)}" for rule in rules)
    )
    total_changes = sum(len(item.changes) for item in results)
    out.print(f"  命中统计: {len(results)} 个目标，共 {total_changes} 处替换")
    if plan_path:
        out.print(f"  计划文件: {display_path(plan_path)}")

    if not results:
        out.print("\n未发现需要替换的旧路径记录。")
        return

    for result in results:
        out.print()
        out.print(_render_result_tree(result))

    if not apply:
        out.print(
            f"\n[{ReportStyle.ISSUE}]当前为预览模式，确认无误后请先完全退出相关编辑器并运行 "
            f"pide_recent run 执行写入。[/{ReportStyle.ISSUE}]"
        )
