"""渲染迁移预览（Rich 树形层级展示）、合并汇总、冲突树与 JSON 报告。"""

from __future__ import annotations

import json
import os
import shlex
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.text import Text
from rich.tree import Tree

from plum_tools._pmerge.constants import (
    CONFLICT_LABELS,
    ENTRY_KIND_LABELS,
    SHOW_STATUS_LABELS,
    EntryKind,
    OutputFormat,
    PlanMode,
    ShowStatus,
)
from plum_tools._pmerge.models import Conflict, MergePlan, MoveItem
from plum_tools._pmerge.scanner import is_self_contained_move
from plum_tools.utils.printer import ReportStyle, display_path

# Git 仓库在树节点中使用的圆点标记与颜色（与目录绿色、浅层黄色、冲突红色区分）。
GIT_REPO_DOT = "●"
GIT_REPO_STYLE = "bold magenta"


@dataclass(frozen=True)
class MergedParentSummary:
    """跨源合并的目标父目录统计。"""

    parent_rel: str
    dst_parent: Path
    source_roots: tuple[Path, ...]
    incoming_count: int
    existing_count: int


@dataclass(frozen=True)
class ReportFilter:
    """show 预览的筛选条件。"""

    paths: tuple[str, ...] = ()
    status: ShowStatus = ShowStatus.ALL

    @property
    def active(self) -> bool:
        """是否启用了任意筛选条件。"""
        return bool(self.paths or self.status != ShowStatus.ALL)


def _normalize_filter_path(raw: str, dest: Path) -> str:
    """将用户传入的筛选路径规范化为目标根目录下的相对 POSIX 路径前缀。"""
    stripped = raw.strip()
    if stripped.startswith(("~", "/")):
        candidate = Path(stripped).expanduser().resolve(strict=False)
        if candidate == dest:
            return "."
        if dest in candidate.parents:
            return candidate.relative_to(dest).as_posix()
    normalized = stripped.strip("/")
    return normalized or "."


def _matches_prefix(rel_path: str, prefixes: tuple[str, ...]) -> bool:
    """判断相对路径是否命中任一前缀（支持精确匹配或子路径匹配）。"""
    if not prefixes:
        return True
    for prefix in prefixes:
        if prefix == "." or rel_path == prefix or rel_path.startswith(f"{prefix}/"):
            return True
    return False


def _count_existing_children(directory: Path) -> int:
    """统计已存在目标目录中的直接子项数，目录不存在或不可读时返回 0。"""
    if not os.path.lexists(directory) or directory.is_symlink() or not directory.is_dir():
        return 0
    try:
        return sum(1 for _ in os.scandir(directory))
    except OSError:
        return 0


def _is_moving_src_dir(path: Path, moving_srcs: set[Path], moving_ids: set[tuple[int, int]]) -> bool:
    if path in moving_srcs:
        return True
    if not os.path.lexists(path):
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) in moving_ids


def summarize_merged_parents(plan: MergePlan) -> list[MergedParentSummary]:
    """统计将被多源合并或合入已有目录的公共父目录。"""
    by_parent: dict[str, list[MoveItem]] = defaultdict(list)
    moving_srcs = {item.src for item in plan.items}
    moving_ids = {item.identity for item in plan.items}
    for item in plan.items:
        parent_rel = Path(item.rel_path).parent.as_posix()
        by_parent[parent_rel].append(item)

    summaries: list[MergedParentSummary] = []
    for parent_rel in sorted(by_parent):
        group = by_parent[parent_rel]
        roots = tuple(sorted({item.src_root for item in group}))
        dst_parent = plan.dest if parent_rel == "." else plan.dest / parent_rel
        # 若目标父目录本身即将被中转移走（如 QCSS -> QCSS/QCSS 或 interview -> Interview/interview），不计为目标端已有项。
        existing = (
            0 if _is_moving_src_dir(dst_parent, moving_srcs, moving_ids) else _count_existing_children(dst_parent)
        )
        if len(roots) > 1 or existing > 0:
            summaries.append(
                MergedParentSummary(
                    parent_rel=parent_rel,
                    dst_parent=dst_parent,
                    source_roots=roots,
                    incoming_count=len(group),
                    existing_count=existing,
                )
            )
    return summaries


def _filter_revalidation_errors(
    errors: list[str],
    plan: MergePlan,
    prefixes: tuple[str, ...],
) -> list[str]:
    """按路径前缀筛选复核错误，未指定前缀时返回全部错误。"""
    if not prefixes or "." in prefixes:
        return list(errors)
    matched_tokens = [display_path(plan.dest / prefix) for prefix in prefixes]
    matched_tokens.extend(display_path(item.src) for item in plan.items if _matches_prefix(item.rel_path, prefixes))
    return [err for err in errors if any(token in err for token in matched_tokens)]


def _apply_filter(
    plan: MergePlan,
    report_filter: ReportFilter | None,
    revalidation_errors: list[str] | None,
) -> tuple[
    tuple[MoveItem, ...],
    tuple[Conflict, ...],
    list[MergedParentSummary],
    list[str],
    tuple[str, ...],
]:
    """根据筛选条件过滤迁移项、冲突、合并父目录与复核错误。"""
    flt = report_filter or ReportFilter()
    prefixes = tuple(_normalize_filter_path(path, plan.dest) for path in flt.paths)
    all_merged = summarize_merged_parents(plan)
    merged_parent_set = {entry.parent_rel for entry in all_merged}

    only_merged = flt.status == ShowStatus.MERGED
    items = tuple(
        item
        for item in plan.items
        if _matches_prefix(item.rel_path, prefixes)
        and (not only_merged or Path(item.rel_path).parent.as_posix() in merged_parent_set)
    )
    merged_parents = [
        entry
        for entry in all_merged
        if _matches_prefix(entry.parent_rel, prefixes)
        or any(Path(item.rel_path).parent.as_posix() == entry.parent_rel for item in items)
    ]
    conflicts = tuple(conflict for conflict in plan.conflicts if _matches_prefix(conflict.rel_path, prefixes))
    errors = _filter_revalidation_errors(list(revalidation_errors or []), plan, prefixes)
    return items, conflicts, merged_parents, errors, prefixes


def build_json_report(
    plan: MergePlan,
    *,
    plan_path: Path | None = None,
    revalidation_errors: list[str] | None = None,
    report_filter: ReportFilter | None = None,
) -> dict[str, Any]:
    """构造结构化 JSON 报告。"""
    flt = report_filter or ReportFilter()
    items, conflicts, merged_parents, errors, prefixes = _apply_filter(plan, flt, revalidation_errors)
    only_errors = flt.status == ShowStatus.ERRORS
    visible_items = () if only_errors else items
    visible_merged = [] if only_errors else merged_parents
    return {
        "mode": str(plan.mode),
        "sources": [display_path(src) for src in plan.sources],
        "dest": display_path(plan.dest),
        "depth": plan.depth,
        "ignore": list(plan.ignore),
        "plan_path": display_path(plan_path) if plan_path else None,
        "notes": list(plan.notes),
        "filter": {
            "paths": list(prefixes),
            "status": str(flt.status),
        },
        "summary": {
            "total_items": len(visible_items),
            "dirs": sum(1 for item in visible_items if item.kind == EntryKind.DIR),
            "files": sum(1 for item in visible_items if item.kind == EntryKind.FILE),
            "symlinks": sum(1 for item in visible_items if item.kind == EntryKind.SYMLINK),
            "git_repos": sum(1 for item in visible_items if item.is_git_repo),
            "shallow_items": (
                0 if plan.mode == PlanMode.NORMALIZE else sum(1 for item in visible_items if item.depth < plan.depth)
            ),
            "conflicts": len(conflicts),
            "revalidation_errors": len(errors),
            "ignored": len(plan.ignored_paths),
            "empty_dirs": len(plan.empty_dirs),
        },
        "merged_parents": [
            {
                "dst_parent": display_path(entry.dst_parent),
                "source_count": len(entry.source_roots),
                "incoming_count": entry.incoming_count,
                "existing_count": entry.existing_count,
                "merged_total": entry.incoming_count + entry.existing_count,
            }
            for entry in visible_merged
        ],
        "items": [
            {
                "kind": str(item.kind),
                "depth": item.depth,
                "is_git_repo": item.is_git_repo,
                "rel_path": item.rel_path,
                "src": display_path(item.src),
                "dst": display_path(item.dst),
            }
            for item in visible_items
        ],
        "conflicts": [
            {
                "kind": str(conflict.kind),
                "label": CONFLICT_LABELS[conflict.kind],
                "rel_path": conflict.rel_path,
                "dst": display_path(conflict.dst),
                "sources": [display_path(src) for src in conflict.sources],
                "message": conflict.message,
            }
            for conflict in conflicts
        ],
        "revalidation_errors": errors,
    }


def _print_item_summary(console: Console, plan: MergePlan, items: tuple[MoveItem, ...]) -> None:
    """输出待迁移条目的数量统计与 Git 仓库图例。"""
    git_count = sum(1 for item in items if item.is_git_repo)
    if plan.mode == PlanMode.NORMALIZE:
        console.print(f"  待调整: {len(items)} 个 Git 仓库")
    else:
        dir_count = sum(1 for item in items if item.kind == EntryKind.DIR)
        file_count = sum(1 for item in items if item.kind == EntryKind.FILE)
        link_count = sum(1 for item in items if item.kind == EntryKind.SYMLINK)
        shallow_count = sum(1 for item in items if item.depth < plan.depth)
        console.print(
            f"  待迁移: {len(items)} 项（目录 {dir_count}，文件 {file_count}，软链接 {link_count}；"
            f"Git 仓库 {git_count}，浅层 {shallow_count}）"
        )
    if git_count:
        legend = Text("  图例: ")
        legend.append(f"{GIT_REPO_DOT} ", style=GIT_REPO_STYLE)
        legend.append("Git 仓库")
        console.print(legend)


def _print_overview(
    console: Console,
    plan: MergePlan,
    items: tuple[MoveItem, ...],
    *,
    plan_path: Path | None,
    report_filter: ReportFilter,
    prefixes: tuple[str, ...],
) -> None:
    is_normalize = plan.mode == PlanMode.NORMALIZE
    console.print(f"[bold cyan]{'仓库规范化预览' if is_normalize else '迁移预览'}[/bold cyan]")
    console.print(f"  源目录: {', '.join(display_path(src) for src in plan.sources)}")
    console.print(f"  {'基准目录' if is_normalize else '目标目录'}: {display_path(plan.dest)}")
    if not is_normalize:
        console.print(f"  迁移层级: {plan.depth}")
    console.print(f"  忽略规则: {', '.join(plan.ignore) if plan.ignore else '无'}")
    if report_filter.active:
        parts: list[str] = []
        if prefixes:
            parts.append(f"路径={', '.join(prefixes)}")
        if report_filter.status != ShowStatus.ALL:
            parts.append(f"状态={SHOW_STATUS_LABELS[report_filter.status]}")
        console.print(f"  筛选条件: {'；'.join(parts)}")
    if report_filter.status != ShowStatus.ERRORS:
        _print_item_summary(console, plan, items)
    if plan.ignored_paths:
        console.print(f"  已忽略: {len(plan.ignored_paths)} 项")
    if plan.empty_dirs:
        console.print(f"  源端空目录: {len(plan.empty_dirs)} 个（不迁移）")
    for note in plan.notes:
        console.print(f"  说明: {note}")
    if plan_path:
        console.print(f"  计划文件: {display_path(plan_path)}")


def _format_merge_badge(summary: MergedParentSummary) -> str:
    """生成合并父目录的汇总标签。"""
    total = summary.incoming_count + summary.existing_count
    if summary.existing_count > 0:
        return (
            f"  [合并: {len(summary.source_roots)} 源，迁入 {summary.incoming_count} + "
            f"已有 {summary.existing_count} = 共 {total} 项]"
        )
    return f"  [合并: {len(summary.source_roots)} 源，共 {total} 项]"


def _format_item_label(item: MoveItem, name: str, target_depth: int, mode: PlanMode) -> Text:
    """生成单个迁移叶节点的 Rich Text 标签。"""
    label = Text()
    if item.is_git_repo:
        label.append(f"{GIT_REPO_DOT} ", style=GIT_REPO_STYLE)
    if item.kind == EntryKind.DIR:
        label.append(f"{name}/", style=ReportStyle.CLEAN)
    elif item.kind == EntryKind.SYMLINK:
        label.append(f"{name}@", style=ReportStyle.COMMIT)
    else:
        label.append(name, style="white")

    if mode != PlanMode.NORMALIZE and item.depth < target_depth:
        label.append(f"  [浅层 {ENTRY_KIND_LABELS[item.kind]}]", style=ReportStyle.ISSUE)
    source_hint = display_path(item.src) if mode == PlanMode.NORMALIZE else display_path(item.src_root)
    label.append(f"  ← {source_hint}", style="dim")
    return label


def _ensure_dir_node(
    root: Tree,
    nodes: dict[tuple[str, ...], Tree],
    parts: tuple[str, ...],
    merged_map: dict[str, MergedParentSummary],
) -> Tree:
    """按路径段逐级获取或创建中间目录树节点。"""
    parent = root
    for idx in range(1, len(parts) + 1):
        prefix = parts[:idx]
        if prefix not in nodes:
            label = Text(f"{prefix[-1]}/", style=ReportStyle.PATH)
            rel = "/".join(prefix)
            if rel in merged_map:
                label.append(_format_merge_badge(merged_map[rel]), style=ReportStyle.COMMIT)
            nodes[prefix] = parent.add(label)
        parent = nodes[prefix]
    return parent


def _build_move_tree(
    plan: MergePlan,
    items: tuple[MoveItem, ...],
    merged_parents: list[MergedParentSummary],
) -> Tree:
    """按目标目录层级构建 Rich 树形预览。"""
    merged_map = {entry.parent_rel: entry for entry in merged_parents}
    root_label = Text(f"{display_path(plan.dest)}/", style=ReportStyle.TITLE)
    if "." in merged_map:
        root_label.append(_format_merge_badge(merged_map["."]), style=ReportStyle.COMMIT)

    tree = Tree(root_label, guide_style="dim")
    nodes: dict[tuple[str, ...], Tree] = {}
    sorted_items = sorted(
        items,
        key=lambda item: (not is_self_contained_move(item.src, item.dst), item.rel_path, str(item.src)),
    )
    for item in sorted_items:
        parts = tuple(item.rel_path.split("/"))
        parent = _ensure_dir_node(tree, nodes, parts[:-1], merged_map)
        parent.add(_format_item_label(item, parts[-1], plan.depth, plan.mode))
    return tree


def _format_conflict_label(conflict: Conflict, name: str) -> Text:
    label = Text()
    label.append(name, style=ReportStyle.ERROR)
    label.append(f"  [{CONFLICT_LABELS[conflict.kind]}]", style=f"bold {ReportStyle.ERROR}")
    label.append(f"  {conflict.message}", style=ReportStyle.ISSUE)
    return label


def _build_conflict_tree(dest: Path, conflicts: tuple[Conflict, ...]) -> Tree:
    """按目标目录层级构建冲突树。"""
    header = Text(f"{display_path(dest)}/", style=ReportStyle.ERROR)
    header.append(f"  （检测到 {len(conflicts)} 处冲突，已阻止保存计划与执行）", style=ReportStyle.ERROR)
    tree = Tree(header, guide_style=ReportStyle.ERROR)
    nodes: dict[tuple[str, ...], Tree] = {}

    for conflict in sorted(conflicts, key=lambda item: (item.rel_path, str(item.kind))):
        parts = tuple(conflict.rel_path.split("/"))
        parent = tree
        for idx in range(1, len(parts)):
            prefix = parts[:idx]
            if prefix not in nodes:
                nodes[prefix] = parent.add(Text(f"{prefix[-1]}/", style=ReportStyle.PATH))
            parent = nodes[prefix]
        branch = parent.add(_format_conflict_label(conflict, parts[-1]))
        for src in conflict.sources:
            branch.add(Text(f"来源: {display_path(src)}", style="dim"))
    return tree


def build_shell_script(
    plan: MergePlan,
    *,
    revalidation_errors: list[str] | None = None,
    report_filter: ReportFilter | None = None,
) -> str:
    """生成带存在性检查和安全转义的 bash 迁移脚本。"""
    flt = report_filter or ReportFilter()
    items, _, _, errors, prefixes = _apply_filter(plan, flt, revalidation_errors)
    sorted_items = sorted(
        items,
        key=lambda item: (not is_self_contained_move(item.src, item.dst), item.rel_path, str(item.src)),
    )

    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f"# {'基准目录' if plan.mode == PlanMode.NORMALIZE else '目标目录'}: {display_path(plan.dest)}",
        "# 模式: Git 仓库 owner/repo 规范化" if plan.mode == PlanMode.NORMALIZE else f"# 迁移层级: {plan.depth}",
        f"# 待迁移条目: {len(sorted_items)} 项",
    ]
    if prefixes:
        lines.append(f"# 路径筛选: {', '.join(prefixes)}")
    if flt.status != ShowStatus.ALL:
        lines.append(f"# 状态筛选: {SHOW_STATUS_LABELS[flt.status]}")
    if errors:
        lines.append("# 警告: 复核发现以下异常，请处理后再执行:")
        lines.extend(f"#   - {err}" for err in errors)

    lines.extend(
        [
            "",
            "safe_move() {",
            '  local src="$1"',
            '  local dst="$2"',
            '  if [ ! -e "$src" ] && [ ! -L "$src" ]; then',
            '    echo "源路径不存在: $src" >&2',
            "    exit 1",
            "  fi",
            '  local ancestor="$(dirname "$dst")"',
            '  while [ "$ancestor" != "/" ] && [ "$ancestor" != "." ]; do',
            '    if [ "$src" -ef "$ancestor" ]; then',
            '      local tmp="$(dirname "$src")/.pmerge-tmp-$(basename "$src")-$$"',
            '      mv -- "$src" "$tmp"',
            '      mkdir -p -- "$(dirname "$dst")"',
            '      mv -- "$tmp" "$dst"',
            "      return 0",
            "    fi",
            '    ancestor="$(dirname "$ancestor")"',
            "  done",
            '  if [ -e "$dst" ] || [ -L "$dst" ]; then',
            '    echo "目标路径已存在，拒绝覆盖: $dst" >&2',
            "    exit 1",
            "  fi",
            '  mkdir -p -- "$(dirname "$dst")"',
            '  mv -- "$src" "$dst"',
            "}",
            "",
        ]
    )
    if sorted_items:
        lines.extend(f"safe_move {shlex.quote(str(item.src))} {shlex.quote(str(item.dst))}" for item in sorted_items)
    else:
        lines.append("# 没有匹配当前条件的迁移条目。")
    return "\n".join(lines)


def _render_tree_report(
    plan: MergePlan,
    *,
    plan_path: Path | None,
    revalidation_errors: list[str] | None,
    flt: ReportFilter,
    console: Console | None,
) -> None:
    items, conflicts, merged_parents, errors, prefixes = _apply_filter(plan, flt, revalidation_errors)
    out = console or Console()
    _print_overview(out, plan, items, plan_path=plan_path, report_filter=flt, prefixes=prefixes)
    if flt.status != ShowStatus.ERRORS:
        out.print()
        if items:
            out.print(_build_move_tree(plan, items, merged_parents))
        else:
            out.print("没有匹配当前条件的迁移条目。" if flt.active else "没有需要迁移的条目。")
    if conflicts:
        out.print()
        out.print(_build_conflict_tree(plan.dest, conflicts))
    if errors:
        out.print()
        out.print(f"[{ReportStyle.ERROR}]复核发现 {len(errors)} 处异常:[/{ReportStyle.ERROR}]")
        for err in errors:
            out.print(f"  [{ReportStyle.ERROR}]- {err}[/{ReportStyle.ERROR}]")
    elif flt.status == ShowStatus.ERRORS and not conflicts:
        out.print()
        out.print(f"[{ReportStyle.CLEAN}]复核通过，未发现异常。[/{ReportStyle.CLEAN}]")


def render_report(
    plan: MergePlan,
    *,
    as_json: bool = False,
    output_format: OutputFormat | None = None,
    plan_path: Path | None = None,
    revalidation_errors: list[str] | None = None,
    report_filter: ReportFilter | None = None,
    console: Console | None = None,
) -> None:
    """按 Rich 树形结构、JSON 或 bash 脚本格式输出迁移预览报告。"""
    flt = report_filter or ReportFilter()
    fmt = output_format or (OutputFormat.JSON if as_json else OutputFormat.TREE)
    if fmt == OutputFormat.JSON:
        payload = build_json_report(
            plan,
            plan_path=plan_path,
            revalidation_errors=revalidation_errors,
            report_filter=flt,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if fmt == OutputFormat.SHELL:
        print(build_shell_script(plan, revalidation_errors=revalidation_errors, report_filter=flt))
        return
    _render_tree_report(
        plan,
        plan_path=plan_path,
        revalidation_errors=revalidation_errors,
        flt=flt,
        console=console,
    )
