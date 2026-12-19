"""处理 Claude Code / Codex / Antigravity 的文本配置、SQLite 与编码目录名迁移。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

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


def _backup_sqlite_bundle(db_path: Path) -> Path:
    """一次性备份 SQLite 主文件及其可能存在的 WAL/SHM 伴随文件。"""
    backup_path = _backup_once(db_path)
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if sidecar.is_file():
            sidecar_backup = db_path.with_name(f"{db_path.name}{suffix}{BACKUP_SUFFIX}")
            if not sidecar_backup.exists():
                shutil.copy2(sidecar, sidecar_backup)
    return backup_path


def is_codex_running() -> bool:
    """检测 Codex 桌面端主进程是否在运行，避免 WAL 覆写。"""
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return False
    pattern = "Codex.app/Contents/MacOS/Codex" if sys.platform == "darwin" else "/codex"
    result = subprocess.run(  # nosec B603
        [pgrep, "-f", pattern],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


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
            for rel_db in (
                ".gemini/antigravity/conversation_summaries.db",
                ".gemini/antigravity-cli/conversation_summaries.db",
            ):
                summaries_db = home / rel_db
                if summaries_db.is_file() and not summaries_db.is_symlink():
                    targets.append((app, "agent_sqlite", summaries_db))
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


_FTS_SHADOW_SUFFIXES: tuple[str, ...] = ("_data", "_idx", "_content", "_docsize", "_config")
_SqliteCellUpdate = tuple[str, str, tuple[str, ...], tuple[Any, ...], str]


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _list_safe_tables(conn: sqlite3.Connection) -> list[str]:
    """返回可安全扫描的普通表名，自动排除 FTS 虚拟表及其影子表。"""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    fts_tables = {str(name) for name, sql in rows if isinstance(sql, str) and "using fts" in sql.lower()}
    excluded: set[str] = set(fts_tables)
    for fts in fts_tables:
        excluded.update(f"{fts}{suffix}" for suffix in _FTS_SHADOW_SUFFIXES)
    return [str(name) for name, _ in rows if str(name) not in excluded]


def _select_table_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: list[str],
    pk_cols: tuple[str, ...],
) -> tuple[tuple[str, ...], list[tuple[Any, ...]]] | None:
    """读取表行数据；优先使用 rowid，WITHOUT ROWID 表自动回退到主键列。"""
    quoted_table = _quote_ident(table)
    select_cols = ", ".join(_quote_ident(col) for col in columns)
    try:
        rows = conn.execute(f"SELECT rowid, {select_cols} FROM {quoted_table}").fetchall()  # nosec B608
        return ("rowid",), rows
    except sqlite3.OperationalError:
        if not pk_cols:
            return None
        pk_select = ", ".join(_quote_ident(col) for col in pk_cols)
        try:
            rows = conn.execute(f"SELECT {pk_select}, {select_cols} FROM {quoted_table}").fetchall()  # nosec B608
        except sqlite3.OperationalError:
            return None
        return pk_cols, rows


def _scan_table_updates(  # pylint: disable=too-many-locals
    conn: sqlite3.Connection,
    table: str,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...] = (),
) -> tuple[list[_SqliteCellUpdate], list[ChangeRecord]]:
    """扫描单张表中的所有文本单元格（兼容 WITHOUT ROWID 表），返回待更新记录与变更摘要。"""
    quoted_table = _quote_ident(table)
    table_info = conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    columns = [str(row[1]) for row in table_info]
    if not columns:
        return [], []
    pk_cols = tuple(str(row[1]) for row in sorted((r for r in table_info if r[5]), key=lambda r: int(r[5])))
    selected = _select_table_rows(conn, table, columns, pk_cols)
    if selected is None:
        return [], []
    key_cols, rows = selected
    key_count = len(key_cols)

    updates: list[_SqliteCellUpdate] = []
    changes: list[ChangeRecord] = []
    for row in rows:
        key_vals = tuple(row[:key_count])
        key_label = "/".join(str(v) for v in key_vals)
        for col_name, value in zip(columns, row[key_count:], strict=True):
            if not isinstance(value, str):
                continue
            new_val, cell_changes = rewrite_plain_text(value, rules, literals)
            if cell_changes:
                updates.append((table, col_name, key_cols, key_vals, new_val))
                changes.append(ChangeRecord(old=f"{table}.{col_name}#{key_label}", new=f"替换 {len(cell_changes)} 处"))
    return updates, changes


def _apply_sqlite_updates(
    conn: sqlite3.Connection,
    db_path: Path,
    updates: list[_SqliteCellUpdate],
    *,
    backup: bool,
) -> Path | None:
    backup_path = _backup_sqlite_bundle(db_path) if backup else None
    for table, col, key_cols, key_vals, val in updates:
        where_clause = " AND ".join(f"{_quote_ident(k)} = ?" for k in key_cols)
        sql = f"UPDATE {_quote_ident(table)} SET {_quote_ident(col)} = ? WHERE {where_clause}"  # nosec B608
        conn.execute(sql, (val, *key_vals))
    conn.commit()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass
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
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) if not apply else sqlite3.connect(db_path)
    except sqlite3.Error:
        return None
    try:
        tables = _list_safe_tables(conn)
        all_updates: list[_SqliteCellUpdate] = []
        all_changes: list[ChangeRecord] = []
        for table in tables:
            table_updates, table_changes = _scan_table_updates(conn, table, rules, literals)
            all_updates.extend(table_updates)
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
