"""处理 Atuin history.db（cwd / command）路径迁移与 Sync v2 records.db 重建。"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path

from plum_tools._ide_recent.constants import BACKUP_SUFFIX, AppName
from plum_tools._ide_recent.models import ChangeRecord, PathRule, TargetResult
from plum_tools._ide_recent.rewriter import rewrite_plain_text, rewrite_text

_MAX_SAMPLE_CHANGES = 5
_MAX_PREVIEW_LEN = 120
_SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm")
# pide_recent 自身命令会包含待替换的 OLD 文本，重写会破坏历史命令，默认整行跳过。
_PIDERECENT_COMMAND = re.compile(r"(?<![\w.-])pide_recent(?![\w.-])")


def resolve_atuin_data_dir(*, home_dir: Path | None = None) -> Path:
    """解析 Atuin 数据目录（显式 home_dir 时优先隔离，否则尊重 XDG_DATA_HOME）。"""
    if home_dir is not None:
        return home_dir / ".local" / "share" / "atuin"
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        return Path(xdg_data_home).expanduser() / "atuin"
    return Path.home() / ".local" / "share" / "atuin"


def discover_atuin_targets(
    apps: Sequence[AppName],
    *,
    home_dir: Path | None = None,
) -> list[tuple[AppName, str, Path]]:
    """发现待处理的 Atuin history.db 目标。"""
    if AppName.ATUIN not in apps:
        return []
    history_db = resolve_atuin_data_dir(home_dir=home_dir) / "history.db"
    if not history_db.is_file() or history_db.is_symlink():
        return []
    return [(AppName.ATUIN, "atuin_history", history_db)]


def is_atuin_daemon_running() -> bool:
    """检测 atuin daemon 后台进程是否正在运行。"""
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return False
    result = subprocess.run(  # nosec B603
        [pgrep, "-f", "atuin daemon"],
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _truncate(text: str) -> str:
    single_line = text.replace("\r", " ").replace("\n", " ")
    if len(single_line) <= _MAX_PREVIEW_LEN:
        return single_line
    return f"{single_line[: _MAX_PREVIEW_LEN - 3]}..."


def _backup_sqlite_bundle(db_path: Path) -> Path:
    """一次性备份 SQLite 主文件及其可能存在的 WAL/SHM 伴随文件。"""
    backup_path = db_path.with_name(f"{db_path.name}{BACKUP_SUFFIX}")
    if not backup_path.exists():
        shutil.copy2(db_path, backup_path)
    for suffix in _SQLITE_SIDECAR_SUFFIXES:
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if sidecar.is_file():
            sidecar_backup = db_path.with_name(f"{db_path.name}{suffix}{BACKUP_SUFFIX}")
            if not sidecar_backup.exists():
                shutil.copy2(sidecar, sidecar_backup)
    return backup_path


def _remove_sqlite_bundle(db_path: Path) -> None:
    for suffix in ("", *_SQLITE_SIDECAR_SUFFIXES):
        candidate = db_path.with_name(f"{db_path.name}{suffix}")
        if candidate.is_file():
            candidate.unlink()


def _restore_sqlite_bundle(db_path: Path) -> None:
    for suffix in ("", *_SQLITE_SIDECAR_SUFFIXES):
        backup_file = db_path.with_name(f"{db_path.name}{suffix}{BACKUP_SUFFIX}")
        if backup_file.is_file():
            shutil.copy2(backup_file, db_path.with_name(f"{db_path.name}{suffix}"))


def _scan_atuin_history(  # pylint: disable=too-many-locals
    conn: sqlite3.Connection,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...] = (),
) -> tuple[list[tuple[str, str, int]], list[ChangeRecord]]:
    """扫描 history 表的 cwd 与 command 列，返回批量更新记录与变更摘要。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(history)").fetchall()}
    if not {"cwd", "command"}.issubset(columns):
        return [], []

    rows = conn.execute("SELECT rowid, cwd, command FROM history").fetchall()
    updates: list[tuple[str, str, int]] = []
    cwd_count = 0
    command_count = 0
    samples: list[ChangeRecord] = []

    for rowid, cwd, command in rows:
        if isinstance(command, str) and _PIDERECENT_COMMAND.search(command):
            continue
        new_cwd = rewrite_text(cwd, rules) if isinstance(cwd, str) else cwd
        cwd_changed = new_cwd != cwd

        if isinstance(command, str):
            new_command, cmd_changes = rewrite_plain_text(command, rules, literals)
            command_changed = bool(cmd_changes)
        else:
            new_command = command
            command_changed = False

        if not cwd_changed and not command_changed:
            continue

        updates.append((new_cwd, new_command, rowid))
        if cwd_changed:
            cwd_count += 1
            if len(samples) < _MAX_SAMPLE_CHANGES:
                samples.append(ChangeRecord(old=f"cwd: {_truncate(str(cwd))}", new=_truncate(str(new_cwd))))
        if command_changed:
            command_count += 1
            if len(samples) < _MAX_SAMPLE_CHANGES:
                samples.append(ChangeRecord(old=f"cmd: {_truncate(str(command))}", new=_truncate(str(new_command))))

    changes: list[ChangeRecord] = []
    if cwd_count:
        changes.append(ChangeRecord(old=f"history.cwd (×{cwd_count})", new=f"更新 {cwd_count} 条工作目录"))
    if command_count:
        changes.append(ChangeRecord(old=f"history.command (×{command_count})", new=f"更新 {command_count} 条历史命令"))
    changes.extend(samples)
    return updates, changes


def rebuild_atuin_records_store(history_db: Path, *, backup: bool) -> bool:
    """若存在 Sync v2 records.db，备份并移除后调用 atuin history init-store 重建。"""
    records_db = history_db.parent / "records.db"
    if not records_db.is_file() or records_db.is_symlink():
        return False

    atuin_bin = shutil.which("atuin")
    if not atuin_bin:
        raise OSError("未找到 atuin 命令，无法重建 records.db；请安装 atuin 后手动执行 atuin history init-store")

    if backup:
        _backup_sqlite_bundle(records_db)
    _remove_sqlite_bundle(records_db)

    result = subprocess.run(  # nosec B603
        [atuin_bin, "history", "init-store"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        if backup:
            _restore_sqlite_bundle(records_db)
        detail = (result.stderr or result.stdout).strip() or f"exit code {result.returncode}"
        raise OSError(f"atuin history init-store 执行失败: {detail}")
    return True


def process_atuin_history_target(
    app: AppName,
    db_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
    literals: tuple[tuple[str, str], ...] = (),
) -> TargetResult | None:
    """扫描并安全更新 Atuin history.db（cwd/command），并在启用 Sync v2 时重建 records.db。"""
    records_exists = (db_path.parent / "records.db").is_file() and not (db_path.parent / "records.db").is_symlink()

    conn = sqlite3.connect(db_path)
    try:
        updates, changes = _scan_atuin_history(conn, rules, literals)
        if not updates:
            return None

        backup_path: Path | None = None
        if apply:
            if records_exists and not shutil.which("atuin"):
                raise OSError(
                    "未找到 atuin 命令，无法重建 records.db；请安装 atuin 后重试或手动执行 atuin history init-store"
                )
            backup_path = _backup_sqlite_bundle(db_path) if backup else None
            conn.executemany(
                "UPDATE history SET cwd = ?, command = ? WHERE rowid = ?",
                updates,
            )
            conn.commit()
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
    finally:
        conn.close()

    if apply and records_exists:
        rebuild_atuin_records_store(db_path, backup=backup)

    kind = "atuin_history+records" if records_exists else "atuin_history"
    return TargetResult(
        app=app,
        path=db_path,
        kind=kind,
        changes=tuple(changes),
        target_type="atuin_history",
        applied=apply,
        backup_path=backup_path,
    )
