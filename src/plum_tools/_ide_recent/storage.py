"""发现 IDE 存储文件、检测运行中进程并执行带备份的安全读写。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import unquote, urlparse

from plum_tools._ide_recent.constants import (
    BACKUP_SUFFIX,
    CONCRETE_APPS,
    IDE_SPECS,
    SQLITE_TARGET_KEYS,
    AppName,
    AppSpec,
)
from plum_tools._ide_recent.models import ChangeRecord, PathRule, TargetResult
from plum_tools._ide_recent.rewriter import (
    compute_workspace_hash,
    dedup_recent_entries,
    rewrite_json,
    rewrite_text,
)


def default_app_support_dir(home_dir: Path | None = None) -> Path:
    """返回当前平台默认的 IDE 应用数据父目录。"""
    home = home_dir or Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support"
    return home / ".config"


def expand_apps(apps: Sequence[AppName]) -> tuple[AppName, ...]:
    """展开 all 并按出现顺序去重。"""
    expanded: list[AppName] = []
    for app in apps:
        if app == AppName.ALL:
            expanded.extend(CONCRETE_APPS)
        else:
            expanded.append(app)
    seen: set[AppName] = set()
    unique: list[AppName] = []
    for app in expanded:
        if app not in seen:
            seen.add(app)
            unique.append(app)
    return tuple(unique)


def _match_shared_dir_to_app(folder_name: str, app: AppName) -> bool:
    """判断某个包含 sharedStorage 的目录名是否归属于指定编辑器。"""
    lowered = folder_name.lower()
    if app == AppName.VSCODE_INSIDERS:
        return "insiders" in lowered and "code" in lowered
    if app == AppName.CURSOR:
        return "cursor" in lowered
    if app == AppName.VSCODE:
        return "code" in lowered and "insiders" not in lowered and "cursor" not in lowered
    if app == AppName.DEVIN:
        return "devin" in lowered
    return False


def _collect_workspace_dirs(ws_root: Path, seen: set[Path]) -> list[tuple[str, Path]]:
    """收集 workspaceStorage 下所有含 workspace.json 的非备份工作区目录。"""
    if not ws_root.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for ws_entry in sorted(ws_root.iterdir()):
        if not ws_entry.is_dir() or BACKUP_SUFFIX in ws_entry.name or not (ws_entry / "workspace.json").is_file():
            continue
        resolved = ws_entry.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            found.append(("workspace_dir", resolved))
    return found


def _discover_app_targets(spec: AppSpec, app_support: Path, home: Path) -> list[tuple[str, Path]]:
    """发现单个编辑器的所有待处理存储文件（sharedStorage、globalStorage、storage.json、workspaceStorage）。"""
    discovered: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def _add(kind: str, path: Path) -> None:
        if not path.is_file():
            return
        resolved = path.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            discovered.append((kind, resolved))

    # 1. 新版 sharedStorage/state.vscdb（支持 VS Code 1.150+ 作用域 -2）
    for shared_name in spec.shared_dir_names:
        _add("sqlite", app_support / shared_name / "sharedStorage" / "state.vscdb")
    for dot_dir in spec.home_dot_dirs:
        _add("sqlite", home / dot_dir / "sharedStorage" / "state.vscdb")
    if app_support.is_dir():
        for candidate in sorted(app_support.glob("*/sharedStorage/state.vscdb")):
            if _match_shared_dir_to_app(candidate.parent.parent.name, spec.name):
                _add("sqlite", candidate)

    # 2. 传统 User/globalStorage、User/profiles/**/globalStorage 与 User/workspaceStorage/*
    user_dir = app_support / spec.data_dir_name / "User"
    if user_dir.is_dir():
        _add("sqlite", user_dir / "globalStorage" / "state.vscdb")
        for profile_db in sorted(user_dir.rglob("profiles/**/globalStorage/state.vscdb")):
            _add("sqlite", profile_db)
        _add("storage_json", user_dir / "globalStorage" / "storage.json")
        discovered.extend(_collect_workspace_dirs(user_dir / "workspaceStorage", seen))

    return discovered


def discover_targets(
    apps: Sequence[AppName],
    *,
    app_support_dir: Path | None = None,
    home_dir: Path | None = None,
) -> list[tuple[AppName, str, Path]]:
    """按编辑器列表发现全部已存在的存储文件。"""
    home = home_dir or Path.home()
    app_support = app_support_dir or default_app_support_dir(home)
    targets: list[tuple[AppName, str, Path]] = []
    seen_paths: set[Path] = set()
    for app in expand_apps(apps):
        spec = IDE_SPECS.get(app)
        if spec is None:
            continue
        for kind, path in _discover_app_targets(spec, app_support, home):
            if path not in seen_paths:
                seen_paths.add(path)
                targets.append((app, kind, path))
    return targets


def _is_process_running(pattern: str) -> bool:
    """使用 pgrep -f 检测指定编辑器主进程是否在运行。"""
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return False
    result = subprocess.run(  # nosec B603
        [pgrep, "-f", pattern],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def detect_running_apps(apps: Sequence[AppName]) -> list[AppSpec]:
    """返回目标编辑器中当前仍在运行的实例列表。"""
    running: list[AppSpec] = []
    for app in expand_apps(apps):
        spec = IDE_SPECS.get(app)
        if spec is None:
            continue
        pattern = spec.macos_process_pattern if sys.platform == "darwin" else spec.linux_process_pattern
        if _is_process_running(pattern):
            running.append(spec)
    return running


def _backup_once(path: Path) -> Path:
    """写入前创建一次性备份（若已存在则保留最初的原始备份）。"""
    backup_path = path.with_name(f"{path.name}{BACKUP_SUFFIX}")
    if not backup_path.exists():
        shutil.copy2(path, backup_path)
    return backup_path


def _unique_backup_path(path: Path) -> Path:
    """生成不覆盖已有文件的备份路径。"""
    candidate = path.with_name(f"{path.name}{BACKUP_SUFFIX}")
    if not candidate.exists():
        return candidate
    return path.with_name(f"{path.name}.{int(time.time())}{BACKUP_SUFFIX}")


def process_sqlite_target(
    app: AppName,
    db_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
) -> list[TargetResult]:
    """扫描并按需替换单个 state.vscdb 中的最近打开记录与工作区信任列表。"""
    conn = sqlite3.connect(db_path)
    results: list[TargetResult] = []
    backed_up_path: Path | None = None
    dirty = False
    try:
        for key in SQLITE_TARGET_KEYS:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
            if not row or not isinstance(row[0], str):
                continue
            changes: list[ChangeRecord] = []
            updated = dedup_recent_entries(rewrite_json(json.loads(row[0]), rules, changes))
            if not changes:
                continue
            if apply:
                if backup and backed_up_path is None:
                    backed_up_path = _backup_once(db_path)
                conn.execute(
                    "UPDATE ItemTable SET value = ? WHERE key = ?",
                    (json.dumps(updated, ensure_ascii=False), key),
                )
                dirty = True
            results.append(
                TargetResult(
                    app=app,
                    path=db_path,
                    kind=key,
                    changes=tuple(changes),
                    target_type="sqlite",
                    applied=apply,
                    backup_path=backed_up_path,
                )
            )
        if dirty:
            conn.commit()
        return results
    finally:
        conn.close()


def _apply_workspace_migration(
    ws_dir: Path,
    new_ws_dir: Path,
    data: dict[str, object],
    new_folder: str,
    *,
    backup: bool,
) -> tuple[Path, Path | None]:
    """执行 workspaceStorage 目录重命名与 workspace.json 写入，返回最终目录与备份路径。"""
    backup_path: Path | None = None
    target_dir = ws_dir
    if new_ws_dir != ws_dir:
        if new_ws_dir.exists():
            backup_path = _unique_backup_path(new_ws_dir)
            new_ws_dir.rename(backup_path)
        ws_dir.rename(new_ws_dir)
        target_dir = new_ws_dir
    target_json = target_dir / "workspace.json"
    if backup and backup_path is None:
        backup_path = _backup_once(target_json)
    updated_data = dict(data)
    updated_data["folder"] = new_folder
    target_json.write_text(json.dumps(updated_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target_dir, backup_path


def process_workspace_storage_target(
    app: AppName,
    ws_dir: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
) -> TargetResult | None:
    """更新单文件夹工作区的 workspace.json，并按新路径重算哈希迁移 workspaceStorage 目录。"""
    data = json.loads((ws_dir / "workspace.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("folder"), str):
        return None
    old_folder = data["folder"]
    new_folder = rewrite_text(old_folder, rules)
    if new_folder == old_folder or not new_folder.startswith("file://"):
        return None

    new_folder_path = Path(unquote(urlparse(new_folder).path))
    if not new_folder_path.is_dir():
        return None

    new_hash = compute_workspace_hash(new_folder_path)
    new_ws_dir = ws_dir.parent / new_hash
    changes = [ChangeRecord(old=old_folder, new=new_folder)]
    if new_ws_dir != ws_dir:
        changes.append(ChangeRecord(old=f"workspaceStorage/{ws_dir.name}", new=f"workspaceStorage/{new_hash}"))

    if apply:
        target_dir, backup_path = _apply_workspace_migration(ws_dir, new_ws_dir, data, new_folder, backup=backup)
    else:
        target_dir, backup_path = ws_dir, None

    return TargetResult(
        app=app,
        path=target_dir,
        kind="workspaceStorage",
        changes=tuple(changes),
        target_type="workspace_dir",
        applied=apply,
        backup_path=backup_path,
    )


def process_storage_json_target(
    app: AppName,
    json_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
) -> TargetResult | None:
    """扫描并按需替换单个 storage.json 中的旧路径。"""
    data = json.loads(json_path.read_text(encoding="utf-8"))
    changes: list[ChangeRecord] = []
    updated = rewrite_json(data, rules, changes)
    if not changes:
        return None
    backup_path: Path | None = None
    if apply:
        if backup:
            backup_path = _backup_once(json_path)
        json_path.write_text(json.dumps(updated, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
    return TargetResult(
        app=app,
        path=json_path,
        kind="storage.json",
        changes=tuple(changes),
        target_type="storage_json",
        applied=apply,
        backup_path=backup_path,
    )
