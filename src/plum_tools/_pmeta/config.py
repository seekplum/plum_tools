"""meta 工作区定位、配置解析与 meta CLI 查询封装。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from plum_tools._pmeta.constants import META_YAML_NAME
from plum_tools.utils.cli import run_process


class MetaError(RuntimeError):
    """meta 工作区配置或外部命令调用异常。"""


@dataclass(frozen=True)
class WorktreeRepo:
    """worktree 集内的单个仓库信息。"""

    alias: str
    branch: str
    dirty: bool = False
    path: str = ""


@dataclass(frozen=True)
class WorktreeSet:
    """meta 管理的单个 worktree 集。"""

    name: str
    root: str
    repos: tuple[WorktreeRepo, ...]
    ephemeral: bool = False  # noqa

    @property
    def branches(self) -> tuple[str, ...]:
        """按出现顺序去重返回集内所有分支名。"""
        seen: list[str] = []
        for repo in self.repos:
            if repo.branch and repo.branch not in seen:
                seen.append(repo.branch)
        return tuple(seen)

    @property
    def repo_aliases(self) -> tuple[str, ...]:
        """返回集内所有仓库别名。"""
        return tuple(repo.alias for repo in self.repos if repo.alias)

    @property
    def has_dirty(self) -> bool:
        """集内是否存在未提交修改。"""
        return any(repo.dirty for repo in self.repos)


def find_workspace_root(explicit_root: str | Path | None = None, *, cwd: Path | None = None) -> Path:
    """定位 meta 工作区根目录。

    显式传入 explicit_root 时直接校验其下是否存在 .meta.yaml；
    否则从 cwd（默认当前目录）逐级向上查找 .meta.yaml。
    """
    if explicit_root is not None:
        root = Path(explicit_root).expanduser().resolve()
        if not (root / META_YAML_NAME).is_file():
            raise MetaError(f"指定目录中未找到 {META_YAML_NAME}: {root}")
        return root

    current = (cwd or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / META_YAML_NAME).is_file():
            return candidate
    raise MetaError(f"当前目录及上级目录中未找到 {META_YAML_NAME}: {current}")


def load_meta_config(workspace_root: Path) -> dict[str, Any]:
    """解析工作区根目录下的 .meta.yaml。"""
    meta_yaml = workspace_root / META_YAML_NAME
    if not meta_yaml.is_file():
        raise MetaError(f"未找到配置文件: {meta_yaml}")
    try:
        data = yaml.safe_load(meta_yaml.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise MetaError(f"无法解析 {meta_yaml}: {exc}") from exc
    if not isinstance(data, dict):
        raise MetaError(f"{meta_yaml} 内容格式无效，期望 YAML 映射")
    return data


def read_worktrees_dir(workspace_root: Path) -> Path:
    """从 .meta.yaml 读取 worktrees_dir，并展开 ~ 与环境变量。"""
    config = load_meta_config(workspace_root)
    raw = config.get("worktrees_dir")
    if not isinstance(raw, str) or not raw.strip():
        raise MetaError(f"{workspace_root / META_YAML_NAME} 中未找到 worktrees_dir 配置项")
    expanded = Path(os.path.expanduser(os.path.expandvars(raw.strip())))
    if not expanded.is_absolute():
        return (workspace_root / expanded).resolve()
    return expanded


def run_meta_json(workspace_root: Path, args: list[str]) -> dict[str, Any]:
    """调用 `meta --json ...` 并返回解析后的 JSON 字典。"""
    try:
        result = run_process(
            ["meta", "--json", *args],
            cwd=workspace_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise MetaError("未找到 meta 命令，请确认已安装并在 PATH 中") from exc

    stdout = (result.stdout or "").strip()
    if not stdout:
        stderr = (result.stderr or "").strip()
        raise MetaError(f"meta {' '.join(args)} 未返回输出{f': {stderr}' if stderr else ''}")

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise MetaError(f"meta 输出无法解析为 JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise MetaError("meta JSON 输出格式无效")
    if not payload.get("success"):
        error_obj = payload.get("error")
        message = (error_obj.get("message") if isinstance(error_obj, dict) else None) or (result.stderr or "").strip()
        raise MetaError(f"meta {' '.join(args)} 执行失败: {message or '未知错误'}")
    return payload


def _extract_paths_from_meta_json(payload: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for item in payload.get("results", []):
        data = item.get("data") if isinstance(item, dict) else None
        if isinstance(data, dict) and data.get("path"):
            paths.append(str(data["path"]).strip("/"))
        elif isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict) and entry.get("path"):
                    paths.append(str(entry["path"]).strip("/"))
    return sorted(set(paths))


def _extract_paths_from_yaml(workspace_root: Path) -> list[str]:
    config = load_meta_config(workspace_root)
    projects = config.get("projects")
    if not isinstance(projects, dict):
        return []
    paths: list[str] = []
    for name, item in projects.items():
        if isinstance(item, dict) and item.get("path"):
            paths.append(str(item["path"]).strip("/"))
        elif isinstance(name, str) and name.strip("/"):
            paths.append(name.strip("/"))
    return sorted(set(paths))


def load_managed_paths(workspace_root: Path) -> list[str]:
    """优先调用 `meta --json project list` 获取纳管仓库相对路径，失败时回退解析 .meta.yaml。"""
    try:
        payload = run_meta_json(workspace_root, ["project", "list"])
        paths = _extract_paths_from_meta_json(payload)
        if paths:
            return paths
    except MetaError:
        pass
    return _extract_paths_from_yaml(workspace_root)


def list_worktree_sets(workspace_root: Path) -> list[WorktreeSet]:
    """调用 `meta --json git worktree list` 获取全部 worktree 集。"""
    payload = run_meta_json(workspace_root, ["git", "worktree", "list"])
    sets: list[WorktreeSet] = []
    for item in payload.get("results", []):
        if not isinstance(item, dict):
            continue
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        name = str(data.get("name") or "").strip()
        if not name:
            continue
        root = str(data.get("root") or item.get("path") or "").strip()
        raw_repos = data.get("repos")
        repos: list[WorktreeRepo] = []
        if isinstance(raw_repos, list):
            for entry in raw_repos:
                if not isinstance(entry, dict):
                    continue
                repos.append(
                    WorktreeRepo(
                        alias=str(entry.get("alias") or "").strip(),
                        branch=str(entry.get("branch") or "").strip(),
                        dirty=bool(entry.get("dirty", False)),
                        path=str(entry.get("path") or "").strip(),
                    )
                )
        sets.append(
            WorktreeSet(
                name=name,
                root=root,
                repos=tuple(repos),
                ephemeral=bool(data.get("ephemeral", False)),
            )
        )
    return sets


def fetch_set_repo_paths(workspace_root: Path, set_name: str) -> list[str]:
    """调用 `meta --json git worktree status <set_name>` 查询集内各仓库绝对路径。"""
    payload = run_meta_json(workspace_root, ["git", "worktree", "status", set_name])
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise MetaError(f"worktree 集 '{set_name}' 未返回仓库信息")
    first = results[0]
    data = first.get("data") if isinstance(first, dict) else None
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list):
        raise MetaError(f"worktree 集 '{set_name}' 返回结构缺少 repos 字段")
    return [str(repo["path"]) for repo in repos if isinstance(repo, dict) and repo.get("path")]


def remove_worktree_set(
    workspace_root: Path,
    set_name: str,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """调用 `meta [--dry-run] --json git worktree remove [--force] <set_name>` 删除指定 worktree 集。"""
    args: list[str] = []
    if dry_run:
        args.append("--dry-run")
    args.extend(["git", "worktree", "remove"])
    if force:
        args.append("--force")
    args.append(set_name)
    return run_meta_json(workspace_root, args)
