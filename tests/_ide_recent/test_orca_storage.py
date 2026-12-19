"""测试 Orca 目标发现、profile-state.db 路径替换、哈希重算与进程检测。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from plum_tools._ide_recent.constants import BACKUP_SUFFIX, AppName
from plum_tools._ide_recent.orca_storage import (
    discover_orca_targets,
    is_orca_running,
    process_orca_profile_state_target,
    resolve_orca_data_dir,
)
from plum_tools._ide_recent.rewriter import parse_path_rules


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _create_orca_profile_state_db(
    db_path: Path,
    *,
    documents: list[tuple[str, dict[str, object]]],
    parts: list[tuple[str, list[str], object]],
) -> None:
    """创建测试用 Orca profile-state.db。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE profile_state_meta (
            key TEXT PRIMARY KEY NOT NULL,
            value TEXT NOT NULL
        )
        """)
    conn.execute("INSERT INTO profile_state_meta VALUES ('profile_id', 'local-default')")
    conn.execute("INSERT INTO profile_state_meta VALUES ('revision', '20')")
    conn.execute("""
        CREATE TABLE profile_state_documents (
            domain TEXT PRIMARY KEY NOT NULL,
            payload TEXT NOT NULL,
            domain_version INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            content_hash TEXT NOT NULL
        )
        """)
    conn.execute("""
        CREATE TABLE profile_state_document_parts (
            domain TEXT NOT NULL,
            part_key TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            payload TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            PRIMARY KEY (domain, part_key)
        )
        """)
    conn.execute("""
        CREATE TABLE profile_state_document_parts_meta (
            domain TEXT PRIMARY KEY NOT NULL,
            domain_version INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            content_hash TEXT NOT NULL,
            legacy_revision INTEGER
        )
        """)
    for domain, doc_val in documents:
        payload = json.dumps(doc_val, separators=(",", ":"), ensure_ascii=False)
        conn.execute(
            "INSERT INTO profile_state_documents VALUES (?, ?, 1, 10, 1000, ?)",
            (domain, payload, _sha256(payload)),
        )

    domains_seen: set[str] = set()
    for ordinal, (domain, key_path, part_val) in enumerate(parts):
        domains_seen.add(domain)
        part_key = json.dumps(key_path, separators=(",", ":"), ensure_ascii=False)
        payload = json.dumps(part_val, separators=(",", ":"), ensure_ascii=False)
        conn.execute(
            "INSERT INTO profile_state_document_parts VALUES (?, ?, ?, ?, ?)",
            (domain, part_key, ordinal, payload, _sha256(payload)),
        )
    for domain in sorted(domains_seen):
        conn.execute(
            "INSERT INTO profile_state_document_parts_meta VALUES (?, 1, 20, 1000, ?, NULL)",
            (domain, "stale-hash"),
        )
    conn.commit()
    conn.close()


def test_discover_orca_targets_respects_whitelist_and_excludes_backups_and_fts(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    orca_dir = app_support / "orca"

    profile_db = orca_dir / "profiles" / "local-default" / "profile-state.db"
    profile_db.parent.mkdir(parents=True)
    profile_db.write_bytes(b"sqlite")
    # 必须跳过的内置备份与迁移前库
    (profile_db.parent / "profile-state.db.backup.123.db").write_bytes(b"bak")
    (profile_db.parent / "profile-state.db.pre-migration.db").write_bytes(b"pre")

    # 白名单会话库与配置
    session_db = orca_dir / "agent-session-domain.db"
    session_db.write_bytes(b"sqlite")
    summary_db = orca_dir / "agy-sessions" / "acc1" / "conversation_summaries.db"
    summary_db.parent.mkdir(parents=True)
    summary_db.write_bytes(b"sqlite")
    trust_json = orca_dir / "codex-hook-trust.json"
    trust_json.write_text('{"trusted": []}', encoding="utf-8")
    cleanup_json = orca_dir / "profiles" / "local-default" / "orca-workspace-cleanup-runs.json"
    cleanup_json.write_text("[]", encoding="utf-8")

    # 必须跳过的 FTS5 库、缓存与加密文件
    fts_db = orca_dir / "ai-vault" / "session-search.sqlite"
    fts_db.parent.mkdir(parents=True)
    fts_db.write_bytes(b"fts")
    (orca_dir / "profiles" / "local-default" / "account-session.json.enc").write_bytes(b"enc")
    cache_json = orca_dir / "Cache" / "ignore.json"
    cache_json.parent.mkdir(parents=True)
    cache_json.write_text("{}", encoding="utf-8")

    assert not discover_orca_targets((AppName.VSCODE,), app_support_dir=app_support, home_dir=home)
    discovered = discover_orca_targets((AppName.ORCA,), app_support_dir=app_support, home_dir=home)
    assert discovered == [
        (AppName.ORCA, "orca_profile_state", profile_db.resolve(strict=False)),
        (AppName.ORCA, "agent_sqlite", session_db.resolve(strict=False)),
        (AppName.ORCA, "agent_sqlite", summary_db.resolve(strict=False)),
        (AppName.ORCA, "text_file", trust_json.resolve(strict=False)),
        (AppName.ORCA, "text_file", cleanup_json.resolve(strict=False)),
    ]
    assert resolve_orca_data_dir(app_support_dir=app_support, home_dir=home) == orca_dir


def test_process_orca_profile_state_updates_docs_parts_and_hashes(  # pylint: disable=too-many-locals
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    db_path = home / "Library" / "Application Support" / "orca" / "profiles" / "local-default" / "profile-state.db"
    old_repo = f"{home}/PythonProjects/plum_tools"
    new_repo = f"{home}/projects/plum_tools"
    untouched_repo = f"{home}/PythonProjects2/other"

    _create_orca_profile_state_db(
        db_path,
        documents=[
            ("repos", {"items": [{"path": old_repo}, {"path": untouched_repo}]}),
            ("onboarding", {"completed": True}),
        ],
        parts=[
            ("worktreeMeta", [f"uuid-1::{old_repo}"], {"pinned": True}),
            ("workspaceSession", ["activeWorktreeId"], f"uuid-1::{old_repo}"),
            ("workspaceSession", ["lastVisitedAtByWorktreeId", f"local|uuid-1::{old_repo}"], 123456),
        ],
    )
    wal_file = db_path.with_name("profile-state.db-wal")
    wal_file.write_bytes(b"wal-bytes")

    rules = parse_path_rules([f"{home}/PythonProjects={home}/projects"], home=home)

    preview = process_orca_profile_state_target(AppName.ORCA, db_path, rules, apply=False, backup=False)
    assert preview is not None
    assert preview.kind == "orca_profile_state"
    assert preview.applied is False
    assert wal_file.is_file()
    assert [c.old for c in preview.changes] == ["documents.repos", "parts.workspaceSession", "parts.worktreeMeta"]

    applied = process_orca_profile_state_target(AppName.ORCA, db_path, rules, apply=True, backup=True)
    assert applied is not None
    assert applied.applied is True
    assert applied.backup_path == db_path.with_name(f"profile-state.db{BACKUP_SUFFIX}")
    assert applied.backup_path.is_file()
    assert db_path.with_name(f"profile-state.db-wal{BACKUP_SUFFIX}").is_file()

    conn = sqlite3.connect(db_path)
    doc_payload, doc_rev, doc_hash = conn.execute(
        "SELECT payload, revision, content_hash FROM profile_state_documents WHERE domain = 'repos'"
    ).fetchone()
    assert json.loads(doc_payload) == {"items": [{"path": new_repo}, {"path": untouched_repo}]}
    assert doc_rev == 21
    assert doc_hash == _sha256(doc_payload)

    meta_parts = conn.execute(
        "SELECT part_key, payload, content_hash FROM profile_state_document_parts WHERE domain = 'worktreeMeta'"
    ).fetchall()
    assert meta_parts == [(json.dumps([f"uuid-1::{new_repo}"]), '{"pinned":true}', _sha256('{"pinned":true}'))]

    ws_meta_rev, ws_meta_hash = conn.execute(
        "SELECT revision, content_hash FROM profile_state_document_parts_meta WHERE domain = 'workspaceSession'"
    ).fetchone()
    profile_rev = int(conn.execute("SELECT value FROM profile_state_meta WHERE key = 'revision'").fetchone()[0])
    expected_ws_obj = {
        "activeWorktreeId": f"uuid-1::{new_repo}",
        "lastVisitedAtByWorktreeId": {f"local|uuid-1::{new_repo}": 123456},
    }
    expected_ws_hash = _sha256(json.dumps(expected_ws_obj, separators=(",", ":"), ensure_ascii=False))
    assert profile_rev == 21
    assert ws_meta_rev == 21
    assert doc_rev <= profile_rev
    assert ws_meta_rev <= profile_rev
    assert ws_meta_hash == expected_ws_hash
    conn.close()


def test_process_orca_profile_state_skips_conflicting_part_key(tmp_path: Path) -> None:
    """新旧 part_key 冲突时跳过冲突键重命名，不抛 IntegrityError。"""
    home = tmp_path / "home"
    db_path = home / "profile-state.db"
    old_repo = f"{home}/PythonProjects/plum_tools"
    new_repo = f"{home}/projects/plum_tools"

    _create_orca_profile_state_db(
        db_path,
        documents=[],
        parts=[
            ("worktreeMeta", [f"uuid-1::{old_repo}"], {"source": "old"}),
            ("worktreeMeta", [f"uuid-1::{new_repo}"], {"source": "existing-new"}),
        ],
    )
    rules = parse_path_rules([f"{home}/PythonProjects={home}/projects"], home=home)
    result = process_orca_profile_state_target(AppName.ORCA, db_path, rules, apply=True, backup=False)
    assert result is None


def test_is_orca_running_checks_main_app_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plum_tools._ide_recent.orca_storage.shutil.which", lambda _: "/usr/bin/pgrep")
    monkeypatch.setattr("plum_tools._ide_recent.orca_storage.sys.platform", "darwin")

    seen_patterns: list[str] = []

    def _mock_main_running(cmd: list[str], **_kwargs: object) -> object:
        seen_patterns.append(cmd[-1])
        matched = cmd[-1] == "Orca.app/Contents/MacOS/Orca"
        return type("Result", (), {"returncode": 0 if matched else 1})()

    monkeypatch.setattr("plum_tools._ide_recent.orca_storage.subprocess.run", _mock_main_running)
    assert is_orca_running() is True
    assert seen_patterns == ["Orca.app/Contents/MacOS/Orca"]

    monkeypatch.setattr(
        "plum_tools._ide_recent.orca_storage.subprocess.run",
        lambda *_a, **_kw: type("Result", (), {"returncode": 1})(),
    )
    assert is_orca_running() is False
