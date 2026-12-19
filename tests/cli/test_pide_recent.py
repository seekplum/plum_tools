"""测试 pide_recent CLI 的 scan/show/run 计划流程、多应用支持与安全护栏。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from plum_tools._ide_recent.cli import parse_args
from plum_tools._ide_recent.constants import (
    APP_SPECS,
    BACKUP_SUFFIX,
    DEFAULT_PLAN_FILENAME,
    RECENT_STORAGE_KEY,
    TRUST_STORAGE_KEY,
    AppName,
    ExitCode,
)
from plum_tools._ide_recent.rewriter import compute_workspace_hash, encode_claude_project_prefix
from plum_tools._ide_recent.service import run


def _create_vscdb(path: Path, entries: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    conn.execute(
        "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
        (RECENT_STORAGE_KEY, json.dumps({"entries": entries})),
    )
    conn.commit()
    conn.close()


def _read_vscdb_entries(path: Path) -> list[dict[str, str]]:
    conn = sqlite3.connect(path)
    row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (RECENT_STORAGE_KEY,)).fetchone()
    conn.close()
    assert row is not None
    return list(json.loads(row[0])["entries"])


def test_scan_show_run_across_vscode_shared_storage_and_cursor_without_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"

    # VS Code 1.150+ ~/.vscode-shared/sharedStorage/state.vscdb + storage.json
    vscode_shared_db = home / ".vscode-shared" / "sharedStorage" / "state.vscdb"
    _create_vscdb(
        vscode_shared_db,
        [
            {"folderUri": f"file://{home}/PythonProjects/github.com/seekplum/plum_tools"},
            {"folderUri": f"file://{home}/WebProjects/meideng.net/doudian/app"},
        ],
    )
    conn = sqlite3.connect(vscode_shared_db)
    conn.execute(
        "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
        (
            TRUST_STORAGE_KEY,
            json.dumps({"uriInfo": [{"uri": {"scheme": "file", "path": f"{home}/PythonProjects"}, "trusted": True}]}),
        ),
    )
    conn.commit()
    conn.close()
    vscode_storage = app_support / "Code" / "User" / "globalStorage" / "storage.json"
    vscode_storage.parent.mkdir(parents=True, exist_ok=True)
    vscode_storage.write_text(
        json.dumps(
            {
                "profileAssociations": {
                    "workspaces": {
                        f"file://{home}/PythonProjects/github.com/seekplum/plum_tools": "__default__profile__"
                    }
                },
                "lastKnownMenubarData": {"label": "~/PythonProjects/github.com/seekplum/plum_tools"},
            }
        ),
        encoding="utf-8",
    )

    # Cursor 传统 globalStorage/state.vscdb
    cursor_db = app_support / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    _create_vscdb(cursor_db, [{"folderUri": f"file://{home}/GolangProjects/src/org/svc"}])

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)

    # 1. scan 预览并保存计划（不改磁盘）
    args_scan = parse_args(
        [
            "scan",
            "--app",
            "vscode",
            "cursor",
            "--map",
            f"{home}/PythonProjects={home}/projects",
            f"{home}/WebProjects={home}/projects",
            f"{home}/GolangProjects/src={home}/projects",
            "--json",
        ]
    )
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    scan_data = json.loads(capsys.readouterr().out)
    assert scan_data["mode"] == "preview"
    assert scan_data["summary"]["matched_files"] == 4
    assert scan_data["summary"]["total_changes"] == 6
    plan_file = tmp_path / DEFAULT_PLAN_FILENAME
    assert plan_file.is_file()
    assert _read_vscdb_entries(vscode_shared_db)[0]["folderUri"].endswith(
        "/PythonProjects/github.com/seekplum/plum_tools"
    )

    # 2. show / run 不应触发二次全盘扫描
    def _fail_rescan(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("show/run 不应重新执行全盘扫描")

    monkeypatch.setattr("plum_tools._ide_recent.service.discover_targets", _fail_rescan)
    monkeypatch.setattr("plum_tools._ide_recent.service.discover_agent_targets", _fail_rescan)

    args_show = parse_args(["show", "--json"])
    assert run(args_show, home_dir=home) == ExitCode.SUCCESS
    show_data = json.loads(capsys.readouterr().out)
    assert show_data["summary"]["matched_files"] == 4

    # 3. run --yes 直接按计划写入并清理计划文件
    args_run = parse_args(["run", "--yes"])
    assert run(args_run, home_dir=home) == ExitCode.SUCCESS
    assert not plan_file.exists()

    assert _read_vscdb_entries(vscode_shared_db) == [
        {"folderUri": f"file://{home}/projects/github.com/seekplum/plum_tools"},
        {"folderUri": f"file://{home}/projects/meideng.net/doudian/app"},
    ]
    conn = sqlite3.connect(vscode_shared_db)
    trust_row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (TRUST_STORAGE_KEY,)).fetchone()
    conn.close()
    assert trust_row is not None
    assert json.loads(trust_row[0])["uriInfo"][0]["uri"]["path"] == f"{home}/projects"
    assert _read_vscdb_entries(cursor_db) == [{"folderUri": f"file://{home}/projects/org/svc"}]
    storage_after = json.loads(vscode_storage.read_text(encoding="utf-8"))
    assert storage_after["lastKnownMenubarData"]["label"] == "~/projects/github.com/seekplum/plum_tools"
    assert vscode_shared_db.with_name(vscode_shared_db.name + BACKUP_SUFFIX).is_file()
    assert cursor_db.with_name(cursor_db.name + BACKUP_SUFFIX).is_file()


def test_run_blocks_when_editor_running_or_non_tty_and_supports_confirm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    vscode_db = app_support / "Code" / "User" / "globalStorage" / "state.vscdb"
    _create_vscdb(vscode_db, [{"folderUri": f"file://{home}/PythonProjects/repo"}])

    custom_plan = tmp_path / "ide-plan.json"
    args_scan = parse_args(["scan", "--map", f"{home}/PythonProjects={home}/projects", "--save-plan", str(custom_plan)])
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS

    # 显式 --save-plan 拒绝覆盖已有文件
    with pytest.raises(ValueError, match="拒绝覆盖"):
        run(args_scan, app_support_dir=app_support, home_dir=home)

    # 编辑器运行中 -> 拒绝 run
    monkeypatch.setattr(
        "plum_tools._ide_recent.service.detect_running_apps",
        lambda _: [APP_SPECS[AppName.VSCODE]],
    )
    args_blocked = parse_args(["run", "--from-plan", str(custom_plan), "--yes"])
    assert run(args_blocked, home_dir=home) == ExitCode.FAILURE
    assert "仍在运行" in capsys.readouterr().err
    assert _read_vscdb_entries(vscode_db)[0]["folderUri"].endswith("/PythonProjects/repo")

    # 非交互环境未传 --yes -> USAGE
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    args_non_tty = parse_args(["run", "--from-plan", str(custom_plan), "--force"])
    assert run(args_non_tty, home_dir=home) == ExitCode.USAGE

    # 交互环境输入 apply 确认执行
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "apply")
    args_force = parse_args(["run", "--from-plan", str(custom_plan), "--force", "--no-backup"])
    assert run(args_force, home_dir=home) == ExitCode.SUCCESS
    assert _read_vscdb_entries(vscode_db)[0]["folderUri"].endswith("/projects/repo")
    assert not vscode_db.with_name(vscode_db.name + BACKUP_SUFFIX).exists()
    assert not custom_plan.exists()


def test_trust_model_and_workspace_storage_hash_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"

    migrated_repo = home / "projects" / "github.com" / "seekplum" / "plum_tools"
    migrated_repo.mkdir(parents=True)
    expected_hash = compute_workspace_hash(migrated_repo)

    global_db = app_support / "Code" / "User" / "globalStorage" / "state.vscdb"
    global_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(global_db)
    conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    conn.execute(
        "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
        (
            TRUST_STORAGE_KEY,
            json.dumps(
                {
                    "uriInfo": [
                        {
                            "uri": {"scheme": "file", "path": f"{home}/PythonProjects/github.com/seekplum/plum_tools"},
                            "trusted": True,
                        }
                    ]
                }
            ),
        ),
    )
    conn.commit()
    conn.close()

    ws_root = app_support / "Code" / "User" / "workspaceStorage"
    old_ws_dir = ws_root / "oldhash1234567890"
    old_ws_dir.mkdir(parents=True)
    (old_ws_dir / "workspace.json").write_text(
        json.dumps({"folder": f"file://{home}/PythonProjects/github.com/seekplum/plum_tools"}),
        encoding="utf-8",
    )
    (old_ws_dir / "state.vscdb").write_text("old-rich-state", encoding="utf-8")

    existing_new_ws = ws_root / expected_hash
    existing_new_ws.mkdir(parents=True)
    (existing_new_ws / "state.vscdb").write_text("fresh-empty-state", encoding="utf-8")

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)

    assert (
        run(
            parse_args(["scan", "--map", f"{home}/PythonProjects={home}/projects"]),
            app_support_dir=app_support,
            home_dir=home,
        )
        == ExitCode.SUCCESS
    )
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS

    conn = sqlite3.connect(global_db)
    trust_row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", (TRUST_STORAGE_KEY,)).fetchone()
    conn.close()
    assert trust_row is not None
    assert json.loads(trust_row[0])["uriInfo"][0]["uri"]["path"] == str(migrated_repo)

    assert not old_ws_dir.exists()
    assert (ws_root / expected_hash / "state.vscdb").read_text(encoding="utf-8") == "old-rich-state"
    ws_json_after = json.loads((ws_root / expected_hash / "workspace.json").read_text(encoding="utf-8"))
    assert ws_json_after["folder"] == f"file://{migrated_repo}"
    assert (ws_root / f"{expected_hash}{BACKUP_SUFFIX}" / "state.vscdb").read_text(
        encoding="utf-8"
    ) == "fresh-empty-state"


def test_claude_codex_antigravity_scan_and_run_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"

    claude_json = home / ".claude.json"
    claude_json.parent.mkdir(parents=True, exist_ok=True)
    claude_json.write_text(
        json.dumps({"projects": {f"{home}/PythonProjects/github.com/seekplum/plum_tools": {"trusted": True}}}),
        encoding="utf-8",
    )
    home_prefix = encode_claude_project_prefix(str(home))
    old_claude_dir = home / ".claude" / "projects" / f"{home_prefix}-PythonProjects-github-com-seekplum-plum-tools"
    old_claude_dir.mkdir(parents=True)
    (old_claude_dir / "session.jsonl").write_text(
        json.dumps({"cwd": f"{home}/PythonProjects/github.com/seekplum/plum_tools"}) + "\n",
        encoding="utf-8",
    )

    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "config.toml").write_text(
        f'[projects."{home}/WebProjects/meideng.net/doudian/app"]\ntrust_level = "trusted"\n',
        encoding="utf-8",
    )
    codex_db = codex_dir / "state_1.sqlite"
    conn = sqlite3.connect(codex_db)
    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT)")
    conn.execute("INSERT INTO threads (id, cwd) VALUES (?, ?)", ("t1", f"{home}/GolangProjects/src/org/svc"))
    conn.commit()
    conn.close()

    gemini_dir = home / ".gemini" / "antigravity"
    gemini_dir.mkdir(parents=True)
    note_file = gemini_dir / "notes.yaml"
    note_file.write_text(f"repo: {home}/PythonProjects/demo\n", encoding="utf-8")
    pb_file = gemini_dir / "conversation.pb"
    pb_bytes = f"\x0a\x20{home}/PythonProjects/demo\x00binary".encode()
    pb_file.write_bytes(pb_bytes)
    external_file = tmp_path / "external.md"
    external_file.write_text(f"path: {home}/PythonProjects/demo\n", encoding="utf-8")
    (gemini_dir / "linked.md").symlink_to(external_file)

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)

    args_scan = parse_args(
        [
            "scan",
            "--app",
            "claude",
            "codex",
            "antigravity",
            "--map",
            f"{home}/PythonProjects={home}/projects",
            f"{home}/WebProjects={home}/projects",
            f"{home}/GolangProjects/src={home}/projects",
        ]
    )
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS

    claude_after = json.loads(claude_json.read_text(encoding="utf-8"))
    assert f"{home}/projects/github.com/seekplum/plum_tools" in claude_after["projects"]
    new_claude_dir = home / ".claude" / "projects" / f"{home_prefix}-projects-github-com-seekplum-plum-tools"
    assert not old_claude_dir.exists()
    assert new_claude_dir.is_dir()
    assert f"{home}/projects/github.com/seekplum/plum_tools" in (new_claude_dir / "session.jsonl").read_text(
        encoding="utf-8"
    )
    assert f'[projects."{home}/projects/meideng.net/doudian/app"]' in (codex_dir / "config.toml").read_text(
        encoding="utf-8"
    )
    conn = sqlite3.connect(codex_db)
    assert conn.execute("SELECT cwd FROM threads WHERE id = 't1'").fetchone() == (f"{home}/projects/org/svc",)
    conn.close()
    assert note_file.read_text(encoding="utf-8") == f"repo: {home}/projects/demo\n"
    assert pb_file.read_bytes() == pb_bytes
    assert external_file.read_text(encoding="utf-8") == f"path: {home}/PythonProjects/demo\n"


def test_atuin_scan_run_flow_daemon_guard_and_remote_sync_guide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    atuin_dir = home / ".local" / "share" / "atuin"
    atuin_dir.mkdir(parents=True)
    history_db = atuin_dir / "history.db"
    records_db = atuin_dir / "records.db"

    conn = sqlite3.connect(history_db)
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
    conn.execute(
        "INSERT INTO history VALUES (?, 1, 10, 0, ?, ?, 's1', 'mac', NULL)",
        ("h1", f"cd {home}/PythonProjects/plum_tools && uv run pytest", f"{home}/PythonProjects/plum_tools"),
    )
    conn.commit()
    conn.close()
    records_db.write_bytes(b"encrypted-records")

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)
    monkeypatch.setattr("plum_tools._ide_recent.service.is_atuin_daemon_running", lambda: True)

    args_scan = parse_args(["scan", "--app", "atuin", "--map", f"{home}/PythonProjects={home}/projects", "--json"])
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    scan_data = json.loads(capsys.readouterr().out)
    assert scan_data["summary"]["matched_files"] == 1
    assert scan_data["targets"][0]["app"] == "atuin"
    assert scan_data["targets"][0]["kind"] == "atuin_history+records"

    # Atuin daemon 运行中 -> 默认拒绝 run
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.FAILURE
    assert "Atuin daemon" in capsys.readouterr().err

    # 停止 daemon 后执行 run，不应二次扫描，且输出远端同步指引
    monkeypatch.setattr("plum_tools._ide_recent.service.is_atuin_daemon_running", lambda: False)
    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.shutil.which", lambda _: "/usr/local/bin/atuin")

    def _mock_init_store(cmd: list[str], **_kwargs: object) -> object:
        assert cmd == ["/usr/local/bin/atuin", "history", "init-store"]
        records_db.write_bytes(b"new-records")
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("plum_tools._ide_recent.atuin_storage.subprocess.run", _mock_init_store)
    monkeypatch.setattr(
        "plum_tools._ide_recent.service.discover_atuin_targets",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run 不应二次扫描")),
    )

    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS
    out = capsys.readouterr().out
    assert "atuin store push --force" in out
    assert "atuin store pull --force && atuin store rebuild history" in out

    conn = sqlite3.connect(history_db)
    row = conn.execute("SELECT cwd, command FROM history WHERE id = 'h1'").fetchone()
    conn.close()
    assert row == (f"{home}/projects/plum_tools", f"cd {home}/projects/plum_tools && uv run pytest")
    assert records_db.read_bytes() == b"new-records"


def test_atuin_replace_only_scan_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--replace 支持整条命令字面替换，无需 --map 路径映射。"""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    atuin_dir = home / ".local" / "share" / "atuin"
    atuin_dir.mkdir(parents=True)
    history_db = atuin_dir / "history.db"

    conn = sqlite3.connect(history_db)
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
    command = "ansible-playbook ~/deploy/site.yml -e @~/deploy/v.yml --check"
    conn.execute(
        "INSERT INTO history VALUES (?, 1, 10, 0, ?, ?, 's1', 'mac', NULL)",
        ("h1", command, str(home)),
    )
    conn.execute(
        "INSERT INTO history VALUES (?, 2, 5, 0, 'ls -la', ?, 's1', 'mac', NULL)",
        ("h2", str(home)),
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)

    args_scan = parse_args(["scan", "--app", "atuin", "--replace", f"{command}=myansible-playbook", "--json"])
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    scan_data = json.loads(capsys.readouterr().out)
    assert scan_data["summary"]["matched_files"] == 1
    assert any(change["new"] == "myansible-playbook" for change in scan_data["targets"][0]["changes"])

    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS
    conn = sqlite3.connect(history_db)
    rows = dict(conn.execute("SELECT id, command FROM history").fetchall())
    conn.close()
    assert rows == {"h1": "myansible-playbook", "h2": "ls -la"}


def test_orca_scan_show_run_and_running_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Orca 支持 scan/show/run，运行中进程拦截且 run 不二次扫描。"""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    orca_dir = app_support / "orca"
    profile_db = orca_dir / "profiles" / "local-default" / "profile-state.db"
    profile_db.parent.mkdir(parents=True)

    conn = sqlite3.connect(profile_db)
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
    payload = json.dumps({"path": f"{home}/PythonProjects/plum_tools"}, separators=(",", ":"))
    conn.execute(
        "INSERT INTO profile_state_documents VALUES ('repos', ?, 1, 1, 1000, 'old-hash')",
        (payload,),
    )
    conn.commit()
    conn.close()

    trust_json = orca_dir / "codex-hook-trust.json"
    trust_json.write_text(json.dumps({"paths": [f"{home}/PythonProjects/plum_tools"]}), encoding="utf-8")

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)
    monkeypatch.setattr("plum_tools._ide_recent.service.is_orca_running", lambda: True)

    args_scan = parse_args(["scan", "--app", "orca", "--map", f"{home}/PythonProjects={home}/projects", "--json"])
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    scan_data = json.loads(capsys.readouterr().out)
    assert scan_data["summary"]["matched_files"] == 2
    assert {item["app"] for item in scan_data["targets"]} == {"orca"}

    # Orca 或 daemon 运行中 -> 默认拒绝 run
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.FAILURE
    assert "Orca" in capsys.readouterr().err

    # 停止 Orca 后执行 run，且不二次扫描
    monkeypatch.setattr("plum_tools._ide_recent.service.is_orca_running", lambda: False)
    monkeypatch.setattr(
        "plum_tools._ide_recent.service.discover_orca_targets",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run 不应二次扫描")),
    )
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS

    conn = sqlite3.connect(profile_db)
    updated_payload = conn.execute("SELECT payload FROM profile_state_documents WHERE domain = 'repos'").fetchone()[0]
    conn.close()
    assert json.loads(updated_payload) == {"path": f"{home}/projects/plum_tools"}
    assert json.loads(trust_json.read_text(encoding="utf-8")) == {"paths": [f"{home}/projects/plum_tools"]}


def test_run_only_checks_running_processes_for_planned_target_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """scan --app all 仅命中 Antigravity 时，不应因 Orca/Atuin/IDE 运行状态误拦截 run。"""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"
    note_file = home / ".gemini" / "antigravity" / "note.md"
    note_file.parent.mkdir(parents=True)
    note_file.write_text(f"repo: {home}/PythonProjects/plum_tools\n", encoding="utf-8")

    monkeypatch.setattr(
        "plum_tools._ide_recent.service.detect_running_apps",
        lambda apps: [APP_SPECS[AppName.VSCODE]] if AppName.VSCODE in apps else [],
    )
    monkeypatch.setattr("plum_tools._ide_recent.service.is_orca_running", lambda: True)
    monkeypatch.setattr("plum_tools._ide_recent.service.is_atuin_daemon_running", lambda: True)

    args_scan = parse_args(["scan", "--app", "all", "--map", f"{home}/PythonProjects={home}/projects"])
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS
    assert note_file.read_text(encoding="utf-8") == f"repo: {home}/projects/plum_tools\n"


def test_codex_without_rowid_and_antigravity_summaries_db_with_fts5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex WITHOUT ROWID 表与 Antigravity conversation_summaries.db（跳过 FTS5）均应正确重写。"""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    app_support = home / "Library" / "Application Support"

    codex_global = home / ".codex" / ".codex-global-state.sqlite"
    codex_global.parent.mkdir(parents=True)
    conn = sqlite3.connect(codex_global)
    conn.execute("""
        CREATE TABLE settings (
            scope TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (scope, key)
        ) WITHOUT ROWID
        """)
    conn.execute(
        "INSERT INTO settings VALUES ('global', 'workspace-roots', ?)",
        (json.dumps([f"{home}/.local/share/chezmoi"]),),
    )
    conn.commit()
    conn.close()

    agy_desktop_summaries = home / ".gemini" / "antigravity" / "conversation_summaries.db"
    agy_desktop_summaries.parent.mkdir(parents=True)
    conn = sqlite3.connect(agy_desktop_summaries)
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, workspace_uris TEXT)")
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('c0', ?)",
        (json.dumps([f"file://{home}/.local/share/chezmoi"]),),
    )
    conn.commit()
    conn.close()

    agy_summaries = home / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    agy_summaries.parent.mkdir(parents=True)
    conn = sqlite3.connect(agy_summaries)
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, workspace_uris TEXT)")
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('c1', ?)",
        (json.dumps([f"file://{home}/.local/share/chezmoi"]),),
    )
    conn.execute("CREATE VIRTUAL TABLE conversations_fts USING fts5(title, workspace)")
    conn.execute("INSERT INTO conversations_fts VALUES ('t1', ?)", (f"{home}/.local/share/chezmoi",))
    conn.commit()
    conn.close()

    monkeypatch.setattr("plum_tools._ide_recent.service.detect_running_apps", lambda _: [])
    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: True)

    args_scan = parse_args(
        [
            "scan",
            "--app",
            "codex",
            "antigravity",
            "--map",
            f"{home}/.local/share/chezmoi={home}/projects/github.com/seekplum/dotfiles",
        ]
    )
    assert run(args_scan, app_support_dir=app_support, home_dir=home) == ExitCode.SUCCESS
    # Codex 运行中 -> 默认拒绝 run
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.FAILURE

    monkeypatch.setattr("plum_tools._ide_recent.service.is_codex_running", lambda: False)
    assert run(parse_args(["run", "--yes"]), home_dir=home) == ExitCode.SUCCESS

    conn = sqlite3.connect(codex_global)
    val = conn.execute("SELECT value FROM settings WHERE scope = 'global' AND key = 'workspace-roots'").fetchone()[0]
    conn.close()
    assert json.loads(val) == [f"{home}/projects/github.com/seekplum/dotfiles"]

    conn = sqlite3.connect(agy_desktop_summaries)
    desktop_uris = conn.execute(
        "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = 'c0'"
    ).fetchone()[0]
    conn.close()
    assert json.loads(desktop_uris) == [f"file://{home}/projects/github.com/seekplum/dotfiles"]

    conn = sqlite3.connect(agy_summaries)
    uris = conn.execute("SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = 'c1'").fetchone()[0]
    conn.close()
    assert json.loads(uris) == [f"file://{home}/projects/github.com/seekplum/dotfiles"]


def test_scan_requires_map_or_replace() -> None:
    with pytest.raises(SystemExit) as error:
        parse_args(["scan"])
    assert error.value.code == 2
