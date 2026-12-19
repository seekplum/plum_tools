"""处理 Claude Code / Codex / Antigravity 的文本配置、SQLite 与编码目录名迁移。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path

from plum_tools._ide_recent.constants import (
    AGENT_APPS,
    BACKUP_SUFFIX,
    BINARY_EXTENSIONS,
    MAX_TEXT_FILE_BYTES,
    SKIP_DIR_NAMES,
    SQLITE_EXTENSIONS,
    AppName,
)
from plum_tools._ide_recent.models import ChangeRecord, PathRule, TargetResult
from plum_tools._ide_recent.rewriter import rewrite_claude_dir_name, rewrite_plain_text


def _is_backup_name(name: str) -> bool:
    return BACKUP_SUFFIX in name or name.endswith((".bak", ".backup"))


def _backup_once(path: Path) -> Path:
    backup_path = path.with_name(f"{path.name}{BACKUP_SUFFIX}")
    if not backup_path.exists():
        shutil.copy2(path, backup_path)
    return backup_path


def _unique_backup_path(path: Path) -> Path:
    candidate = path.with_name(f"{path.name}{BACKUP_SUFFIX}")
    if not candidate.exists():
        return candidate
    return path.with_name(f"{path.name}.{int(time.time())}{BACKUP_SUFFIX}")


def is_safe_text_file(path: Path) -> bool:
    """判断文件是否为可安全做文本替换的非二进制 UTF-8 文件。"""
    if (
        path.is_symlink()
        or not path.is_file()
        or _is_backup_name(path.name)
        or path.suffix.lower() in BINARY_EXTENSIONS
    ):
        return False
    try:
        size = path.stat().st_size
        if size == 0 or size > MAX_TEXT_FILE_BYTES:
            return False
        with path.open("rb") as stream:
            head = stream.read(8192)
    except OSError:
        return False
    return b"\x00" not in head


def _walk_directory_targets(
    root: Path,
    *,
    include_sqlite: bool,
) -> list[tuple[str, Path]]:
    """递归收集目录下的非二进制文本文件（以及可选的 SQLite 数据库），不跟随软链接。"""
    if not root.is_dir() or root.is_symlink():
        return []
    targets: list[tuple[str, Path]] = []
    for current_str, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(current_str)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in SKIP_DIR_NAMES and not _is_backup_name(name) and not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            file_path = current / name
            if file_path.is_symlink() or _is_backup_name(name):
                continue
            suffix = file_path.suffix.lower()
            if include_sqlite and suffix in SQLITE_EXTENSIONS:
                targets.append(("agent_sqlite", file_path))
            elif is_safe_text_file(file_path):
                targets.append(("text_file", file_path))
    return targets


def _discover_claude_targets(home: Path) -> tuple[list[tuple[AppName, str, Path]], list[tuple[AppName, str, Path]]]:
    files: list[tuple[AppName, str, Path]] = []
    dirs: list[tuple[AppName, str, Path]] = []
    claude_json = home / ".claude.json"
    if is_safe_text_file(claude_json):
        files.append((AppName.CLAUDE, "text_file", claude_json))
    for kind, path in _walk_directory_targets(home / ".claude", include_sqlite=False):
        files.append((AppName.CLAUDE, kind, path))
    projects_root = home / ".claude" / "projects"
    if projects_root.is_dir() and not projects_root.is_symlink():
        for entry in sorted(projects_root.iterdir()):
            if entry.is_dir() and not entry.is_symlink() and not _is_backup_name(entry.name):
                dirs.append((AppName.CLAUDE, "claude_dir", entry))
    return files, dirs


def discover_agent_targets(
    apps: Sequence[AppName],
    *,
    home_dir: Path | None = None,
) -> list[tuple[AppName, str, Path]]:
    """发现 Claude / Codex / Antigravity / Devin 的待处理文本、SQLite 与目录目标。"""
    home = home_dir or Path.home()
    targets: list[tuple[AppName, str, Path]] = []
    claude_dirs: list[tuple[AppName, str, Path]] = []

    for app in apps:
        if app not in AGENT_APPS:
            continue
        if app == AppName.CLAUDE:
            files, dirs = _discover_claude_targets(home)
            targets.extend(files)
            claude_dirs.extend(dirs)
        elif app == AppName.CODEX:
            targets.extend(
                (app, kind, path) for kind, path in _walk_directory_targets(home / ".codex", include_sqlite=True)
            )
        elif app == AppName.ANTIGRAVITY:
            targets.extend(
                (app, kind, path) for kind, path in _walk_directory_targets(home / ".gemini", include_sqlite=False)
            )
        elif app == AppName.DEVIN:
            for relative in (".config/devin", ".devin", ".local/share/devin"):
                targets.extend(
                    (app, kind, path) for kind, path in _walk_directory_targets(home / relative, include_sqlite=True)
                )

    # Claude 项目目录重命名放在文本文件之后，确保先改内容再改父目录名。
    targets.extend(claude_dirs)
    return targets


def _validate_structured_syntax(path: Path, original: str, updated: str) -> None:
    """若原 JSON/TOML 文件语法合法，写入前验证替换结果同样合法。"""
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            json.loads(original)
        except json.JSONDecodeError:
            return
        json.loads(updated)
    elif suffix == ".toml":
        try:
            tomllib.loads(original)
        except tomllib.TOMLDecodeError:
            return
        tomllib.loads(updated)


def process_text_file_target(
    app: AppName,
    file_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
    literals: tuple[tuple[str, str], ...] = (),
) -> TargetResult | None:
    """按路径边界替换单个纯文本文件中的旧路径前缀。"""
    try:
        original = file_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None

    updated, changes = rewrite_plain_text(original, rules, literals)
    if not changes:
        return None

    backup_path: Path | None = None
    if apply:
        _validate_structured_syntax(file_path, original, updated)
        if backup:
            backup_path = _backup_once(file_path)
        file_path.write_text(updated, encoding="utf-8")

    return TargetResult(
        app=app,
        path=file_path,
        kind="text",
        changes=tuple(changes),
        target_type="text_file",
        applied=apply,
        backup_path=backup_path,
    )


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _scan_table_updates(  # pylint: disable=too-many-locals
    conn: sqlite3.Connection,
    table: str,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...] = (),
) -> tuple[list[tuple[str, int, str]], list[ChangeRecord]]:
    """扫描单张表中的所有文本单元格，返回待更新记录与变更摘要。"""
    quoted_table = _quote_ident(table)
    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()]
    if not columns:
        return [], []
    select_cols = ", ".join(_quote_ident(col) for col in columns)
    try:
        rows = conn.execute(f"SELECT rowid, {select_cols} FROM {quoted_table}").fetchall()  # nosec B608
    except sqlite3.OperationalError:
        return [], []

    updates: list[tuple[str, int, str]] = []
    changes: list[ChangeRecord] = []
    for row in rows:
        rowid = row[0]
        for col_name, value in zip(columns, row[1:], strict=True):
            if not isinstance(value, str):
                continue
            new_val, cell_changes = rewrite_plain_text(value, rules, literals)
            if cell_changes:
                updates.append((col_name, rowid, new_val))
                changes.append(ChangeRecord(old=f"{table}.{col_name}#{rowid}", new=f"替换 {len(cell_changes)} 处"))
    return updates, changes


def _apply_sqlite_updates(
    conn: sqlite3.Connection,
    db_path: Path,
    updates: list[tuple[str, str, int, str]],
    *,
    backup: bool,
) -> Path | None:
    backup_path = _backup_once(db_path) if backup else None
    for table, col, rowid, val in updates:
        sql = f"UPDATE {_quote_ident(table)} SET {_quote_ident(col)} = ? WHERE rowid = ?"  # nosec B608
        conn.execute(sql, (val, rowid))
    conn.commit()
    return backup_path


def process_generic_sqlite_target(
    app: AppName,
    db_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
    literals: tuple[tuple[str, str], ...] = (),
) -> TargetResult | None:
    """扫描并安全更新通用 SQLite 数据库（如 Codex state.sqlite）中的文本列路径。"""
    try:
        conn = sqlite3.connect(db_path)
    except sqlite3.Error:
        return None
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        all_updates: list[tuple[str, str, int, str]] = []
        all_changes: list[ChangeRecord] = []
        for table in tables:
            table_updates, table_changes = _scan_table_updates(conn, table, rules, literals)
            all_updates.extend((table, col, rowid, val) for col, rowid, val in table_updates)
            all_changes.extend(table_changes)

        if not all_changes:
            return None

        backup_path = _apply_sqlite_updates(conn, db_path, all_updates, backup=backup) if apply else None
        return TargetResult(
            app=app,
            path=db_path,
            kind="sqlite",
            changes=tuple(all_changes),
            target_type="agent_sqlite",
            applied=apply,
            backup_path=backup_path,
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def process_claude_project_dir_target(
    app: AppName,
    dir_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
) -> TargetResult | None:
    """重命名 ~/.claude/projects/<encoded-path> 目录名以匹配迁移后的新路径。"""
    new_name = rewrite_claude_dir_name(dir_path.name, rules)
    if new_name == dir_path.name:
        return None
    new_dir = dir_path.parent / new_name
    changes = (ChangeRecord(old=dir_path.name, new=new_name),)

    backup_path: Path | None = None
    target_path = dir_path
    if apply:
        if new_dir.exists():
            backup_path = _unique_backup_path(new_dir)
            new_dir.rename(backup_path)
        elif backup:
            # 目录未冲突时不复制整个历史会话目录，保留干净的重命名记录。
            backup_path = None
        dir_path.rename(new_dir)
        target_path = new_dir

    return TargetResult(
        app=app,
        path=target_path,
        kind="claude_project_dir",
        changes=changes,
        target_type="claude_dir",
        applied=apply,
        backup_path=backup_path,
    )
