"""VS Code settings.json 与 worktree current.code-workspace 生成逻辑。"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from plum_tools._pmeta.config import MetaError, load_managed_paths, read_worktrees_dir
from plum_tools._pmeta.constants import DEFAULT_SEARCH_EXCLUDE, KEEP_ROOT_ENTRIES, WORKSPACE_FILE_NAME


def _collect_allowed_tree(managed_paths: Sequence[str]) -> tuple[dict[str, set[str]], set[str]]:
    allowed_children: dict[str, set[str]] = defaultdict(set)
    leaf_dirs: set[str] = set()
    for rel in managed_paths:
        parts = [part for part in rel.strip("/").split("/") if part]
        if not parts:
            continue
        leaf_dirs.add("/".join(parts))
        for idx, part in enumerate(parts):
            allowed_children["/".join(parts[:idx])].add(part)
    return allowed_children, leaf_dirs


def build_files_exclude(
    workspace_root: Path,
    managed_paths: Sequence[str],
    keep_root_entries: Sequence[str] = KEEP_ROOT_ENTRIES,
) -> dict[str, bool]:
    """根据纳管仓库相对路径计算多级 files.exclude，仅保留白名单路径与根元文件。"""
    allowed_children, leaf_dirs = _collect_allowed_tree(managed_paths)
    excludes: dict[str, bool] = {}

    root_keep = set(keep_root_entries) | allowed_children.get("", set())
    for entry in sorted(os.listdir(workspace_root)):
        if entry not in root_keep:
            excludes[entry] = True

    for prefix in sorted(key for key in allowed_children if key and key not in leaf_dirs):
        container_dir = workspace_root / prefix
        if not container_dir.is_dir():
            continue
        for child in sorted(os.listdir(container_dir)):
            if child not in allowed_children[prefix]:
                excludes[f"{prefix}/{child}"] = True

    return excludes


def _load_settings_dict(settings_path: Path) -> dict[str, object]:
    """读取已有 settings.json，缺失时返回空字典，格式非法时报错。"""
    if not settings_path.is_file():
        return {}
    try:
        loaded = json.loads(settings_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MetaError(f"现有 {settings_path} 不是合法 JSON: {exc}") from exc
    if not isinstance(loaded, dict):
        raise MetaError(f"现有 {settings_path} 顶层必须是 JSON 对象")
    return loaded


def _write_settings(settings_path: Path, settings: dict[str, object]) -> None:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(settings, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def update_vscode_settings(
    workspace_root: Path,
    *,
    extra_keep: Sequence[str] = (),
    managed_paths: Sequence[str] | None = None,
) -> tuple[Path, int, int, int]:
    """更新工作区的 .vscode/settings.json，返回 (文件路径, 纳管仓库数, 根保留数, 排除条目数)。"""
    resolved_paths = list(managed_paths) if managed_paths is not None else load_managed_paths(workspace_root)
    if not resolved_paths:
        raise MetaError("未从 .meta.yaml 读取到任何项目路径")

    keep_entries = tuple(dict.fromkeys([*KEEP_ROOT_ENTRIES, *extra_keep]))
    files_exclude = build_files_exclude(workspace_root, resolved_paths, keep_root_entries=keep_entries)

    vscode_settings = workspace_root / ".vscode" / "settings.json"
    existing = _load_settings_dict(vscode_settings)

    existing["files.exclude"] = files_exclude
    # 仅检测工作区根目录自身仓库，避免平铺一级子仓被 VS Code 源代码管理面板全部扫出
    existing["git.repositoryScanMaxDepth"] = 0
    # meta 根目录聚合多个异构子仓，关闭终端自动激活避免误 source 某个一级子仓的 .venv
    existing["python.terminal.activateEnvironment"] = False
    existing["python.terminal.activateEnvInCurrentTerminal"] = False
    existing["search.useIgnoreFiles"] = False
    existing["search.exclude"] = dict(DEFAULT_SEARCH_EXCLUDE)

    _write_settings(vscode_settings, existing)
    return vscode_settings, len(resolved_paths), len(keep_entries), len(files_exclude)


def update_plain_vscode_settings(repo_root: Path) -> Path:
    """普通 Git 仓库（无 .meta.yaml）写入 .vscode/settings.json，仅管理 search 相关配置。"""
    settings_path = repo_root / ".vscode" / "settings.json"
    existing = _load_settings_dict(settings_path)
    existing["search.useIgnoreFiles"] = False
    existing["search.exclude"] = dict(DEFAULT_SEARCH_EXCLUDE)
    _write_settings(settings_path, existing)
    return settings_path


def load_search_exclude(workspace_root: Path) -> dict[str, bool]:
    """复用主工作区 .vscode/settings.json 的 search.exclude。

    刻意不带 files.exclude：它是主工作区专用的未纳管目录黑名单，带入 worktree 集会隐藏仓库本身。
    """
    vscode_settings = workspace_root / ".vscode" / "settings.json"
    if not vscode_settings.is_file():
        return {}
    try:
        settings = json.loads(vscode_settings.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(settings, dict):
        return {}
    exclude = settings.get("search.exclude")
    if not isinstance(exclude, dict):
        return {}
    return {str(key): bool(val) for key, val in exclude.items()}


def detect_current_worktree_set(
    worktrees_dir: Path,
    *,
    filename: str = WORKSPACE_FILE_NAME,
) -> str | None:
    """从 current.code-workspace 的首个 folder 路径反推当前指向的 worktree 集名称。"""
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
    rel_parts = Path(raw_path).parts
    if not rel_parts or rel_parts[0] in {".", "..", "/"}:
        return None
    return rel_parts[0]


def read_payload_repo_paths(raw_payload: str) -> tuple[str, list[str]]:
    """从 post-create hook 的 stdin JSON payload 解析集名与各仓库绝对路径。"""
    raw = raw_payload.strip()
    if not raw:
        raise MetaError("hook payload 为空")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MetaError(f"hook payload 不是合法 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise MetaError("hook payload 必须是 JSON 对象")

    set_name = str(payload.get("name") or "").strip()
    if not set_name:
        raise MetaError("hook payload 缺少 name 字段")

    repos = payload.get("repos")
    if not isinstance(repos, list):
        raise MetaError("hook payload 缺少 repos 字段")

    repo_paths = [str(repo["path"]) for repo in repos if isinstance(repo, dict) and repo.get("path")]
    return set_name, repo_paths


def write_workspace_file(
    directory: Path,
    folder_paths: Sequence[str],
    *,
    filename: str = WORKSPACE_FILE_NAME,
    search_exclude: dict[str, bool] | None = None,
) -> Path:
    """生成并覆写 <directory>/<filename>，返回 workspace 文件路径。"""
    directory.mkdir(parents=True, exist_ok=True)
    workspace: dict[str, object] = {
        "folders": [{"path": folder_path} for folder_path in folder_paths],
    }
    if search_exclude:
        workspace["settings"] = {"search.exclude": search_exclude}
    workspace_file = directory / filename
    workspace_file.write_text(
        json.dumps(workspace, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return workspace_file


def write_worktree_workspace(
    workspace_root: Path,
    repo_paths: Sequence[str],
    *,
    filename: str = WORKSPACE_FILE_NAME,
) -> tuple[Path, list[str]]:
    """生成并覆写 <worktrees_dir>/<filename>，返回 (workspace 文件路径, 相对 folder 列表)。"""
    if not repo_paths:
        raise MetaError("worktree 集内没有仓库")

    worktrees_dir = read_worktrees_dir(workspace_root)
    folder_paths = [Path(os.path.relpath(repo_path, worktrees_dir)).as_posix() for repo_path in repo_paths]
    search_exclude = load_search_exclude(workspace_root)
    workspace_file = write_workspace_file(
        worktrees_dir,
        folder_paths,
        filename=filename,
        search_exclude=search_exclude or None,
    )
    return workspace_file, folder_paths
