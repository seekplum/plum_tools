"""测试 Atuin history.db 扫描、路径替换、records.db 重建与失败回滚。"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from plum_tools._ide_recent.atuin_storage import (
    discover_atuin_targets,
    process_atuin_history_target,
    resolve_atuin_data_dir,
)
from plum_tools._ide_recent.constants import BACKUP_SUFFIX, AppName
from plum_tools._ide_recent.rewriter import parse_path_rules


def _create_atuin_history_db(db_path: Path, rows: list[tuple[str, str, str]]) -> None:
    """创建测试用 Atuin history.db（rows 为 (id, cwd, command)）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE history (
            id TEXT PRIMARY KEY,
            timestamp INTEGER NOT NULL,
            duration INTEGER NOT NULL,
            exit INTEGER NOT NULL,
            command TEXT NOT NULL,
            cwd TEXT NOT NULL,
            session TEXT NOT NULL,
            hostname TEXT NOT NULL,
            deleted_at INTEGER
        )
        """)
    for idx, (row_id, cwd, command) in enumerate(rows, start=1):
        conn.execute(
            "INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (row_id, idx, 10, 0, command, cwd, "sess-1", "macbook"),
        )
    conn.commit()
    conn.close()


def _read_atuin_rows(db_path: Path) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT id, cwd, command FROM history ORDER BY id").fetchall()
    conn.close()
    return [(str(r[0]), str(r[1]), str(r[2])) for r in rows]


def test_resolve_and_discover_atuin_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    history_db = home / ".local" / "share" / "atuin" / "history.db"
    _create_atuin_history_db(history_db, [("1", f"{home}/PythonProjects/app", "pytest")])

    assert discover_atuin_targets((AppName.VSCODE,), home_dir=home) == []
    assert discover_atuin_targets((AppName.ATUIN,), home_dir=home) == [(AppName.ATUIN, "atuin_history", history_db)]

    xdg_dir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))
    assert resolve_atuin_data_dir() == xdg_dir / "atuin"
    assert resolve_atuin_data_dir(home_dir=home) == home / ".local" / "share" / "atuin"


def test_process_atuin_history_updates_cwd_and_command_with_boundaries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    history_db = home / ".local" / "share" / "atuin" / "history.db"
    _create_atuin_history_db(
        history_db,
        [
            ("1", f"{home}/PythonProjects/plum_tools", f"cd {home}/PythonProjects/plum_tools && pytest"),
            ("2", f"{home}/PythonProjects2/other", "ls ~/PythonProjects/plum_tools ~/PythonProjects2/other"),
            ("3", f"{home}/other", "echo hello"),
        ],
    )
    rules = parse_path_rules([f"{home}/PythonProjects={home}/projects"], home=home)

    preview = process_atuin_history_target(AppName.ATUIN, history_db, rules, apply=False, backup=False)
    assert preview is not None
    assert preview.kind == "atuin_history"
    assert preview.changes[0].old == "history.cwd (×1)"
    assert preview.changes[1].old == "history.command (×2)"
    # 预览不改磁盘
    assert _read_atuin_rows(history_db)[0][1] == f"{home}/PythonProjects/plum_tools"

    applied = process_atuin_history_target(AppName.ATUIN, history_db, rules, apply=True, backup=True)
    assert applied is not None
    assert applied.applied is True
    assert applied.backup_path == history_db.with_name(f"history.db{BACKUP_SUFFIX}")
    assert applied.backup_path.is_file()
    assert _read_atuin_rows(history_db) == [
        ("1", f"{home}/projects/plum_tools", f"cd {home}/projects/plum_tools && pytest"),
        ("2", f"{home}/PythonProjects2/other", "ls ~/projects/plum_tools ~/PythonProjects2/other"),
        ("3", f"{home}/other", "echo hello"),
    ]


def test_process_atuin_history_skips_pide_recent_commands(tmp_path: Path) -> None:
    """pide_recent 自身命令含待替换文本，整行跳过以免破坏历史。"""
    home = tmp_path / "home"
    history_db = home / ".local" / "share" / "atuin" / "history.db"
    self_cmd = "pide_recent scan --app atuin --replace 'ansible-playbook=alias'"
    _create_atuin_history_db(
        history_db,
        [
            ("1", str(home), self_cmd),
            ("2", str(home), f"cd {home}/old && ls && pide_recent show"),
            ("3", f"{home}/old", "ansible-playbook=alias && echo done"),
        ],
    )
    rules = parse_path_rules([f"{home}/old={home}/new"], home=home)
    literals = (("ansible-playbook", "alias"),)

    applied = process_atuin_history_target(
        AppName.ATUIN, history_db, rules, apply=True, backup=False, literals=literals
    )
    assert applied is not None
    rows = _read_atuin_rows(history_db)
    # 第 1、2 行是 pide_recent 命令，cwd 与 command 均保持原样。
    assert rows[0] == ("1", str(home), self_cmd)
    assert rows[1] == ("2", str(home), f"cd {home}/old && ls && pide_recent show")
    # 第 3 行正常替换字面规则与路径规则。
    assert rows[2] == ("3", f"{home}/new", "alias=alias && echo done")


def test_process_atuin_records_rebuild_and_error_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    atuin_dir = home / ".local" / "share" / "atuin"
    history_db = atuin_dir / "history.db"
    records_db = atuin_dir / "records.db"
    records_wal = atuin_dir / "records.db-wal"

    _create_atuin_history_db(history_db, [("1", f"{home}/PythonProjects/app", "git status")])
    records_db.write_bytes(b"old-encrypted-records")
    records_wal.write_bytes(b"old-wal")
    rules = parse_path_rules([f"{home}/PythonProjects={home}/projects"], home=home)

    # 1. 缺少 atuin 命令时，写入前即报错且不破坏 history.db / records.db
    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.shutil.which", lambda _: None)
    with pytest.raises(OSError, match="未找到 atuin 命令"):
        process_atuin_history_target(AppName.ATUIN, history_db, rules, apply=True, backup=True)
    assert _read_atuin_rows(history_db)[0][1] == f"{home}/PythonProjects/app"
    assert records_db.read_bytes() == b"old-encrypted-records"

    # 2. init-store 失败时自动回滚 records.db
    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.shutil.which", lambda _: "/usr/local/bin/atuin")

    def _fail_init_store(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["atuin"], returncode=1, stdout="", stderr="init failed")

    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.subprocess.run", _fail_init_store)
    with pytest.raises(OSError, match="init failed"):
        process_atuin_history_target(AppName.ATUIN, history_db, rules, apply=True, backup=True)
    assert records_db.read_bytes() == b"old-encrypted-records"
    assert records_wal.read_bytes() == b"old-wal"

    # 3. init-store 成功时移除旧 records.db 并调用 atuin history init-store
    _create_atuin_history_db(history_db, [("1", f"{home}/PythonProjects/app", "git status")])
    called_cmds: list[list[str]] = []

    def _ok_init_store(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        called_cmds.append(cmd)
        assert not records_db.exists()
        records_db.write_bytes(b"rebuilt-records")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.subprocess.run", _ok_init_store)
    applied = process_atuin_history_target(AppName.ATUIN, history_db, rules, apply=True, backup=True)
    assert applied is not None
    assert applied.kind == "atuin_history+records"
    assert called_cmds == [["/usr/local/bin/atuin", "history", "init-store"]]
    assert records_db.read_bytes() == b"rebuilt-records"
    assert records_db.with_name(f"records.db{BACKUP_SUFFIX}").read_bytes() == b"old-encrypted-records"
