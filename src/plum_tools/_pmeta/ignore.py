"""meta 工作区 .ignore 与 .gitignore 生成与增量同步逻辑。"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from plum_tools._pmeta.config import MetaError, load_managed_paths
from plum_tools._pmeta.constants import (
    GITIGNORE_FILE_NAME,
    IGNORE_FILE_NAME,
    META_CACHE_EXCLUDE_ENTRIES,
    META_METADATA_ALLOW_ENTRIES,
)


def _normalize_repo_paths(managed_paths: Sequence[str]) -> list[str]:
    normalized = {"/".join(part for part in rel.strip("/").split("/") if part and part != ".") for rel in managed_paths}
    return sorted(path for path in normalized if path)


def _append_nested_rules(
    lines: list[str],
    prefix: str,
    children_map: dict[str, set[str]],
    leaf_dirs: set[str],
) -> None:
    """递归展开中间容器目录的白名单放行规则，支持任意层级的子仓路径。"""
    lines.append(f"!/{prefix}/")
    lines.append(f"/{prefix}/*")
    for child in sorted(children_map.get(prefix, set())):
        child_path = f"{prefix}/{child}"
        if child_path in leaf_dirs:
            lines.append(f"!/{child_path}/")
        else:
            _append_nested_rules(lines, child_path, children_map, leaf_dirs)


def _format_extra_keep_rule(workspace_root: Path | None, entry: str) -> str | None:
    cleaned = entry.strip().strip("/")
    if not cleaned or cleaned == ".":
        return None
    if workspace_root is not None and (workspace_root / cleaned).is_dir():
        return f"!/{cleaned}/"
    return f"!/{cleaned}"


def _build_children_map(normalized_paths: Sequence[str]) -> dict[str, set[str]]:
    children_map: dict[str, set[str]] = defaultdict(set)
    for rel in normalized_paths:
        parts = rel.split("/")
        for idx, part in enumerate(parts):
            children_map["/".join(parts[:idx])].add(part)
    return children_map


def _build_metadata_lines(extra_keep: Sequence[str], workspace_root: Path | None) -> list[str]:
    lines: list[str] = ["# 工作区元数据"]
    seen: set[str] = set()
    for entry in META_METADATA_ALLOW_ENTRIES:
        rule = f"!/{entry}"
        lines.append(rule)
        seen.add(rule.rstrip("/"))
    for entry in extra_keep:
        extra_rule = _format_extra_keep_rule(workspace_root, entry)
        if extra_rule and extra_rule.rstrip("/") not in seen:
            lines.append(extra_rule)
            seen.add(extra_rule.rstrip("/"))
    lines.extend(f"/{entry}" for entry in META_CACHE_EXCLUDE_ENTRIES)
    return lines


def render_ignore_content(
    managed_paths: Sequence[str],
    *,
    extra_keep: Sequence[str] = (),
    workspace_root: Path | None = None,
) -> str:
    """根据纳管子仓路径生成根目录 .ignore 白名单内容。"""
    normalized = _normalize_repo_paths(managed_paths)
    leaf_dirs = set(normalized)
    children_map = _build_children_map(normalized)

    lines: list[str] = [
        "# 白名单模式（供 rg / fd / 支持 .ignore 的 Agent 检索与 @ 补全使用）",
        f"# 覆盖根目录 .gitignore 的 /*，仅放行元数据与 .meta.yaml 中登记的 {len(normalized)} 个子仓",
        "# 变更 .meta.yaml 后请运行 pmeta sync 同步更新本文件",
        "/*",
        "",
        *_build_metadata_lines(extra_keep, workspace_root),
    ]

    root_entries = sorted(children_map.get("", set()))
    root_repos = [entry for entry in root_entries if entry in leaf_dirs]
    if root_repos:
        lines.extend(["", "# 已登记子仓", *(f"!/{repo}/" for repo in root_repos)])

    for group in (entry for entry in root_entries if entry not in leaf_dirs):
        lines.extend(["", f"# {group}"])
        _append_nested_rules(lines, group, children_map, leaf_dirs)

    return "\n".join(lines) + "\n"


def update_ignore_file(
    workspace_root: Path,
    *,
    extra_keep: Sequence[str] = (),
    managed_paths: Sequence[str] | None = None,
) -> tuple[Path, int]:
    """根据 .meta.yaml 生成或覆写根目录 .ignore，返回 (文件路径, 纳管子仓数)。"""
    resolved_paths = list(managed_paths) if managed_paths is not None else load_managed_paths(workspace_root)
    normalized = _normalize_repo_paths(resolved_paths)
    if not normalized:
        raise MetaError("未从 .meta.yaml 读取到任何项目路径")

    ignore_path = workspace_root / IGNORE_FILE_NAME
    content = render_ignore_content(normalized, extra_keep=extra_keep, workspace_root=workspace_root)
    ignore_path.write_text(content, encoding="utf-8")
    return ignore_path, len(normalized)


def render_default_gitignore() -> str:
    """渲染 meta 工作区根目录默认白名单 .gitignore 内容。"""
    lines: list[str] = [
        "# 白名单模式：默认忽略根目录下的所有子仓库与临时目录（如 .worktrees）",
        "/*",
        "",
        "# 仅跟踪以下 meta workspace 元数据文件",
        *(f"!{entry}" for entry in META_METADATA_ALLOW_ENTRIES),
        "",
        "# 排除 .meta/ 下的系统垃圾、缓存与本地临时文件",
        *META_CACHE_EXCLUDE_ENTRIES,
    ]
    return "\n".join(lines) + "\n"


def _required_gitignore_rules() -> tuple[str, ...]:
    return (
        "/*",
        *(f"!{entry}" for entry in META_METADATA_ALLOW_ENTRIES),
        *META_CACHE_EXCLUDE_ENTRIES,
    )


def _normalize_gitignore_rule(rule: str) -> str:
    """归一化根目录 .gitignore 规则，将 !/.foo 与 !.foo、/.meta/... 与 .meta/... 视为等价。"""
    stripped = rule.strip()
    if stripped.startswith("!/"):
        return f"!{stripped[2:]}"
    if stripped != "/*" and stripped.startswith("/"):
        return stripped[1:]
    return stripped


def sync_gitignore_file(workspace_root: Path) -> tuple[Path, bool, int]:
    """同步根目录 .gitignore：不存在时创建，已有时仅追加缺失的必要规则。

    返回 (文件路径, 是否新建, 追加规则条数)。
    """
    gitignore_path = workspace_root / GITIGNORE_FILE_NAME
    if not gitignore_path.is_file():
        gitignore_path.write_text(render_default_gitignore(), encoding="utf-8")
        return gitignore_path, True, 0

    existing_text = gitignore_path.read_text(encoding="utf-8")
    existing_rules = {
        _normalize_gitignore_rule(line)
        for line in existing_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    missing_rules = [
        rule for rule in _required_gitignore_rules() if _normalize_gitignore_rule(rule) not in existing_rules
    ]
    if not missing_rules:
        return gitignore_path, False, 0

    suffix = "\n".join(["# 由 pmeta sync 补充的缺失规则", *missing_rules]) + "\n"
    if existing_text and not existing_text.endswith("\n"):
        updated_text = f"{existing_text}\n\n{suffix}"
    elif existing_text:
        updated_text = f"{existing_text}\n{suffix}"
    else:
        updated_text = suffix
    gitignore_path.write_text(updated_text, encoding="utf-8")
    return gitignore_path, False, len(missing_rules)
