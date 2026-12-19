"""处理 Orca 的 profile-state.db、白名单会话 SQLite 与配置文件路径迁移。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from plum_tools._ide_recent.agent_storage import is_safe_text_file
from plum_tools._ide_recent.constants import BACKUP_SUFFIX, AppName
from plum_tools._ide_recent.models import ChangeRecord, PathRule, TargetResult
from plum_tools._ide_recent.rewriter import rewrite_plain_text
from plum_tools._ide_recent.storage import default_app_support_dir

_SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm")
_ORCA_MACOS_PROCESS_PATTERNS: tuple[str, ...] = ("Orca.app/Contents/MacOS/Orca",)
_ORCA_LINUX_PROCESS_PATTERNS: tuple[str, ...] = ("/orca",)
_ORCA_ROOT_TEXT_FILES: tuple[str, ...] = (
    "antigravity-workspace-trust-created.json",
    "codex-hook-trust.json",
    "orca-usage-worktree-history.json",
    "bot-look-around.json",
)
_ORCA_GLOB_TEXT_FILES: tuple[str, ...] = (
    "profiles/*/orca-workspace-cleanup-runs.json",
    "terminal-history/*/meta.json",
    "agy-sessions/*/settings.json",
    "agy-sessions/*/cache/conversation_metadata.json",
)


def resolve_orca_data_dir(
    *,
    app_support_dir: Path | None = None,
    home_dir: Path | None = None,
) -> Path:
    """解析 Orca 数据根目录（优先小写 orca，兼容 Orca）。"""
    base = app_support_dir or default_app_support_dir(home_dir)
    lower = base / "orca"
    if lower.is_dir():
        return lower
    capitalized = base / "Orca"
    if capitalized.is_dir():
        return capitalized
    return lower


def _iter_orca_candidates(orca_dir: Path) -> list[tuple[str, Path]]:
    """按优先级列举 Orca 的核心状态库、白名单 SQLite 与配置文件候选路径。"""
    candidates: list[tuple[str, Path]] = []
    # 1. 核心状态库：仅精确匹配 profiles/*/profile-state.db，自动避开 *.backup.*.db 与 *.pre-migration.db。
    candidates.extend(("orca_profile_state", p) for p in sorted(orca_dir.glob("profiles/*/profile-state.db")))
    # 2. 白名单会话 SQLite：避开 ai-vault/session-search.sqlite（含 FTS5 虚表）与解析缓存库。
    candidates.append(("agent_sqlite", orca_dir / "agent-session-domain.db"))
    candidates.extend(("agent_sqlite", p) for p in sorted(orca_dir.glob("agy-sessions/*/conversation_summaries.db")))
    # 3. 白名单 JSON 配置文件：避开 Electron 缓存、日志与 *.enc 密钥文件。
    candidates.extend(("text_file", orca_dir / name) for name in _ORCA_ROOT_TEXT_FILES)
    for pattern in _ORCA_GLOB_TEXT_FILES:
        candidates.extend(("text_file", p) for p in sorted(orca_dir.glob(pattern)))
    return candidates


def discover_orca_targets(
    apps: Sequence[AppName],
    *,
    app_support_dir: Path | None = None,
    home_dir: Path | None = None,
) -> list[tuple[AppName, str, Path]]:
    """发现 Orca 的 profile-state.db、白名单会话 SQLite 与配置文件目标。"""
    if AppName.ORCA not in apps:
        return []
    orca_dir = resolve_orca_data_dir(app_support_dir=app_support_dir, home_dir=home_dir)
    if not orca_dir.is_dir() or orca_dir.is_symlink():
        return []

    targets: list[tuple[AppName, str, Path]] = []
    seen: set[Path] = set()
    for kind, path in _iter_orca_candidates(orca_dir):
        if path.is_symlink() or not path.is_file():
            continue
        if kind == "text_file" and not is_safe_text_file(path):
            continue
        resolved = path.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            targets.append((AppName.ORCA, kind, resolved))
    return targets


def is_orca_running() -> bool:
    """检测 Orca 桌面端主进程是否在运行（退出 GUI 后常驻的 terminal-host 不占用 profile-state.db）。"""
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return False
    patterns = _ORCA_MACOS_PROCESS_PATTERNS if sys.platform == "darwin" else _ORCA_LINUX_PROCESS_PATTERNS
    for pattern in patterns:
        result = subprocess.run(  # nosec B603
            [pgrep, "-f", pattern],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return True
    return False


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _validate_json_if_valid(original: str, updated: str) -> None:
    """若原文本是合法 JSON，确保重写后依然是合法 JSON。"""
    try:
        json.loads(original)
    except json.JSONDecodeError:
        return
    json.loads(updated)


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


def _scan_profile_documents(
    conn: sqlite3.Connection,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
) -> tuple[list[tuple[str, str, str]], list[ChangeRecord]]:
    """扫描 profile_state_documents.payload，返回 (domain, new_payload, new_hash) 与变更记录。"""
    rows = conn.execute("SELECT domain, payload FROM profile_state_documents ORDER BY domain").fetchall()
    updates: list[tuple[str, str, str]] = []
    changes: list[ChangeRecord] = []
    for domain, payload in rows:
        if not isinstance(payload, str):
            continue
        new_payload, cell_changes = rewrite_plain_text(payload, rules, literals)
        if not cell_changes:
            continue
        _validate_json_if_valid(payload, new_payload)
        updates.append((str(domain), new_payload, _sha256_text(new_payload)))
        changes.append(ChangeRecord(old=f"documents.{domain}", new=f"替换 {len(cell_changes)} 处"))
    return updates, changes


def _scan_profile_document_parts(  # pylint: disable=too-many-locals
    conn: sqlite3.Connection,
    rules: tuple[PathRule, ...],
    literals: tuple[tuple[str, str], ...],
) -> tuple[list[tuple[str, str, str, str, str]], list[ChangeRecord], set[str]]:
    """扫描 profile_state_document_parts 的 part_key 与 payload，规避主键冲突。"""
    rows = conn.execute(
        "SELECT domain, part_key, payload FROM profile_state_document_parts ORDER BY domain, ordinal"
    ).fetchall()
    existing_keys: dict[str, set[str]] = {}
    for domain, part_key, _ in rows:
        existing_keys.setdefault(str(domain), set()).add(str(part_key))

    updates: list[tuple[str, str, str, str, str]] = []
    changes: list[ChangeRecord] = []
    touched_domains: set[str] = set()
    domain_hit_counts: dict[str, int] = {}

    for domain_raw, part_key_raw, payload in rows:
        domain = str(domain_raw)
        old_key = str(part_key_raw)
        new_key, key_changes = rewrite_plain_text(old_key, rules, literals)
        if isinstance(payload, str):
            new_payload, payload_changes = rewrite_plain_text(payload, rules, literals)
        else:
            new_payload, payload_changes = payload, []

        if not key_changes and not payload_changes:
            continue

        # 若新 part_key 与同 domain 已有键冲突，跳过重命名以避免破坏唯一主键。
        if new_key != old_key and new_key in existing_keys[domain]:
            continue

        _validate_json_if_valid(old_key, new_key)
        if isinstance(payload, str) and isinstance(new_payload, str):
            _validate_json_if_valid(payload, new_payload)
            new_hash = _sha256_text(new_payload)
        else:
            new_hash = ""

        if new_key != old_key:
            existing_keys[domain].discard(old_key)
            existing_keys[domain].add(new_key)

        updates.append((domain, old_key, new_key, str(new_payload), new_hash))
        touched_domains.add(domain)
        domain_hit_counts[domain] = domain_hit_counts.get(domain, 0) + len(key_changes) + len(payload_changes)

    for domain, count in sorted(domain_hit_counts.items()):
        changes.append(ChangeRecord(old=f"parts.{domain}", new=f"替换 {count} 处"))
    return updates, changes, touched_domains


def _recompute_parts_meta_hash(conn: sqlite3.Connection, domain: str) -> str | None:
    """按 Orca 规则（按 ordinal 重建嵌套 JSON 对象）重新计算 domain 级 content_hash。"""
    rows = conn.execute(
        "SELECT part_key, payload FROM profile_state_document_parts WHERE domain = ? ORDER BY ordinal",
        (domain,),
    ).fetchall()
    reconstructed: dict[str, Any] = {}
    for part_key, payload in rows:
        try:
            keys = json.loads(part_key)
            val = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(keys, list) or not keys or not all(isinstance(item, str) for item in keys):
            return None
        current: dict[str, Any] = reconstructed
        for key in keys[:-1]:
            child = current.get(key)
            if not isinstance(child, dict):
                child = {}
                current[key] = child
            current = child
        current[keys[-1]] = val
    serialized = json.dumps(reconstructed, separators=(",", ":"), ensure_ascii=False)
    return _sha256_text(serialized)


_REVISION_TABLES: tuple[str, ...] = (
    "profile_state_documents",
    "profile_state_document_parts_meta",
    "profile_state_automation_runs",
    "profile_state_automation_runs_meta",
)


def _allocate_next_profile_revision(conn: sqlite3.Connection, tables: set[str]) -> int:
    """读取 profile_state_meta 与各子表当前最大 revision，返回下一个全局 revision。"""
    max_rev = 0
    if "profile_state_meta" in tables:
        row = conn.execute("SELECT value FROM profile_state_meta WHERE key = 'revision'").fetchone()
        if row and isinstance(row[0], str) and row[0].isdigit():
            max_rev = max(max_rev, int(row[0]))
    for table in _REVISION_TABLES:
        if table not in tables:
            continue
        row = conn.execute(f"SELECT MAX(revision) FROM {table}").fetchone()  # nosec B608
        if row and isinstance(row[0], int):
            max_rev = max(max_rev, row[0])
    return max_rev + 1


def _apply_profile_state_updates(  # pylint: disable=too-many-arguments
    conn: sqlite3.Connection,
    tables: set[str],
    doc_updates: list[tuple[str, str, str]],
    part_updates: list[tuple[str, str, str, str, str]],
    touched_domains: set[str],
) -> None:
    """在单事务中写入 documents、parts、parts_meta 与全局 revision，并刷盘 WAL。"""
    now_ms = int(time.time() * 1000)
    next_rev = _allocate_next_profile_revision(conn, tables)
    for domain, new_payload, new_hash in doc_updates:
        conn.execute(
            "UPDATE profile_state_documents "
            "SET payload = ?, content_hash = ?, revision = ?, updated_at = ? "
            "WHERE domain = ?",
            (new_payload, new_hash, next_rev, now_ms, domain),
        )
    for domain, old_key, new_key, new_payload, new_hash in part_updates:
        conn.execute(
            "UPDATE profile_state_document_parts "
            "SET part_key = ?, payload = ?, content_hash = ? "
            "WHERE domain = ? AND part_key = ?",
            (new_key, new_payload, new_hash, domain, old_key),
        )
    if "profile_state_document_parts_meta" in tables:
        for domain in sorted(touched_domains):
            meta_hash = _recompute_parts_meta_hash(conn, domain)
            if meta_hash is None:
                continue
            conn.execute(
                "UPDATE profile_state_document_parts_meta "
                "SET content_hash = ?, revision = ?, updated_at = ? "
                "WHERE domain = ?",
                (meta_hash, next_rev, now_ms, domain),
            )
    if "profile_state_meta" in tables:
        conn.execute(
            "INSERT INTO profile_state_meta (key, value) VALUES ('revision', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(next_rev),),
        )
    conn.commit()
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


def process_orca_profile_state_target(  # pylint: disable=too-many-locals
    app: AppName,
    db_path: Path,
    rules: tuple[PathRule, ...],
    *,
    apply: bool,
    backup: bool,
    literals: tuple[tuple[str, str], ...] = (),
) -> TargetResult | None:
    """扫描并安全更新 Orca profile-state.db（含 documents/parts 路径与 content_hash 重算）。"""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) if not apply else sqlite3.connect(db_path)
    except sqlite3.Error:
        return None
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        doc_updates: list[tuple[str, str, str]] = []
        part_updates: list[tuple[str, str, str, str, str]] = []
        touched_domains: set[str] = set()
        changes: list[ChangeRecord] = []

        if "profile_state_documents" in tables:
            doc_updates, doc_changes = _scan_profile_documents(conn, rules, literals)
            changes.extend(doc_changes)
        if "profile_state_document_parts" in tables:
            part_updates, part_changes, touched_domains = _scan_profile_document_parts(conn, rules, literals)
            changes.extend(part_changes)

        if not changes:
            return None

        backup_path: Path | None = None
        if apply:
            backup_path = _backup_sqlite_bundle(db_path) if backup else None
            _apply_profile_state_updates(conn, tables, doc_updates, part_updates, touched_domains)

        return TargetResult(
            app=app,
            path=db_path,
            kind="orca_profile_state",
            changes=tuple(changes),
            target_type="orca_profile_state",
            applied=apply,
            backup_path=backup_path,
        )
    except sqlite3.Error:
        return None
    finally:
        conn.close()
