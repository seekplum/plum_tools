"""测试 pmerge CLI 的 scan/show/run 端到端流程与安全护栏。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from plum_tools._pmerge.constants import ExitCode
from plum_tools.cli.pmerge import main


def _mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _touch(path: Path, text: str = "content") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_scan_show_run_end_to_end_merges_and_cleans_empty_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    _touch(web / "meideng.net" / "doudian" / "doudian-light-app" / "index.ts", "web")
    for idx in range(7):
        _touch(py / "meideng.net" / "doudian" / f"repo-{idx}" / "main.py", f"py-{idx}")
    # 浅层普通文件一并迁移
    _touch(py / "notes.txt", "note")
    # 默认忽略的 .DS_Store 不迁移也不冲突
    _touch(web / ".DS_Store", "ds")
    _touch(py / ".DS_Store", "ds")

    rc_scan = main(["scan", "--src", str(web), str(py), "--dest", str(dest), "--depth", "3"])
    assert rc_scan == ExitCode.SUCCESS
    scan_out = capsys.readouterr().out
    assert "├── meideng.net/" in scan_out
    assert "doudian/  [合并: 2 源，共 8 项]" in scan_out
    assert "doudian-light-app/" in scan_out
    assert "notes.txt  [浅层 文件]" in scan_out
    plan_file = tmp_path / ".pmerge-plan.json"
    assert plan_file.is_file()

    # show --json 校验合并统计
    rc_show = main(["show", "--json"])
    assert rc_show == ExitCode.SUCCESS
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["total_items"] == 9
    assert report["summary"]["dirs"] == 8
    assert report["summary"]["files"] == 1
    assert report["merged_parents"][0]["merged_total"] == 8

    # run --yes 执行迁移
    rc_run = main(["run", "--yes"])
    assert rc_run == ExitCode.SUCCESS
    assert not plan_file.exists()

    merged_dir = dest / "meideng.net" / "doudian"
    assert len(list(merged_dir.iterdir())) == 8
    assert (merged_dir / "doudian-light-app" / "index.ts").read_text(encoding="utf-8") == "web"
    assert (dest / "notes.txt").read_text(encoding="utf-8") == "note"

    # 空中间目录被清理，源根目录保留
    assert web.is_dir()
    assert py.is_dir()
    assert not (web / "meideng.net").exists()
    assert not (py / "meideng.net").exists()
    # 默认忽略文件仍原样保留，未被误删
    assert (web / ".DS_Store").is_file()
    assert (py / ".DS_Store").is_file()


def test_scan_with_conflict_does_not_save_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    _mkdir(web / "meideng.net" / "doudian" / "app1")
    _mkdir(py / "meideng.net" / "doudian" / "app2")

    rc = main(["scan", "--src", str(web), str(py), "--dest", str(dest), "--depth", "2"])
    assert rc == ExitCode.FAILURE
    out = capsys.readouterr().out
    assert "检测到 1 处冲突" in out
    assert "[多源重名冲突]" in out
    assert not (tmp_path / ".pmerge-plan.json").exists()


def test_run_requires_yes_in_non_tty_and_supports_interactive_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    src = _mkdir(tmp_path / "src")
    dest = tmp_path / "dest"
    _touch(src / "a" / "b" / "c" / "f.txt")

    assert main(["scan", "--src", str(src), "--dest", str(dest), "--depth", "3"]) == ExitCode.SUCCESS

    # 非交互环境未传 --yes 拒绝执行
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["run"]) == ExitCode.USAGE
    assert (src / "a" / "b" / "c").is_dir()

    # 交互环境输入其他词取消
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "no")
    assert main(["run"]) == ExitCode.SUCCESS
    assert (src / "a" / "b" / "c").is_dir()

    # 交互环境输入 merge（忽略大小写）执行，并保留空目录
    monkeypatch.setattr("builtins.input", lambda _: "merge")
    assert main(["run", "--keep-empty-dirs"]) == ExitCode.SUCCESS
    assert (dest / "a" / "b" / "c" / "f.txt").is_file()
    assert (src / "a" / "b").is_dir()


def test_run_aborts_when_disk_changes_or_plan_tampered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    src = _mkdir(tmp_path / "src")
    dest = tmp_path / "dest"
    _touch(src / "d" / "g" / "repo" / "a.py")

    plan_path = tmp_path / "custom-plan.json"
    assert (
        main(["scan", "--src", str(src), "--dest", str(dest), "--depth", "3", "--save-plan", str(plan_path)])
        == ExitCode.SUCCESS
    )

    # 显式 --save-plan 不允许覆盖已有文件
    assert (
        main(["scan", "--src", str(src), "--dest", str(dest), "--depth", "3", "--save-plan", str(plan_path)])
        == ExitCode.FAILURE
    )

    # 目标提前出现同名目录 -> 复核失败拒绝执行
    _mkdir(dest / "d" / "g" / "repo")
    assert main(["run", "--from-plan", str(plan_path), "--yes"]) == ExitCode.FAILURE
    assert (src / "d" / "g" / "repo" / "a.py").is_file()

    # 篡改计划文件 -> 校验和失败
    content = json.loads(plan_path.read_text(encoding="utf-8"))
    content["notes"].append("tampered")
    plan_path.write_text(json.dumps(content), encoding="utf-8")
    assert main(["show", "--from-plan", str(plan_path)]) == ExitCode.FAILURE


def test_show_git_dot_and_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    # meideng.net/doudian 跨源合并，其中 repo-git 是 Git 仓库，plain-dir 不是
    _mkdir(web / "meideng.net" / "doudian" / "doudian-light-app" / ".git")
    _mkdir(py / "meideng.net" / "doudian" / "plain-dir")
    # github.com/other 非合并单源目录
    _mkdir(py / "github.com" / "other" / "solo-repo" / ".git")

    assert main(["scan", "--src", str(web), str(py), "--dest", str(dest), "--depth", "3"]) == ExitCode.SUCCESS
    scan_out = capsys.readouterr().out
    assert "● doudian-light-app/" in scan_out
    assert "● solo-repo/" in scan_out
    assert "● plain-dir/" not in scan_out
    assert "plain-dir/" in scan_out

    # show --status merged 仅保留合并分支
    assert main(["show", "--status", "merged"]) == ExitCode.SUCCESS
    merged_out = capsys.readouterr().out
    assert "doudian-light-app/" in merged_out
    assert "solo-repo/" not in merged_out

    # show --path 指定目录筛选（含 JSON 模式）
    assert main(["show", "--path", "meideng.net/doudian", "--json"]) == ExitCode.SUCCESS
    filtered_json = json.loads(capsys.readouterr().out)
    assert filtered_json["filter"] == {"paths": ["meideng.net/doudian"], "status": "all"}
    assert filtered_json["summary"]["total_items"] == 2
    assert filtered_json["summary"]["git_repos"] == 1
    assert {item["rel_path"] for item in filtered_json["items"]} == {
        "meideng.net/doudian/doudian-light-app",
        "meideng.net/doudian/plain-dir",
    }

    # show --status errors 无异常时给出通过提示，不输出树
    assert main(["show", "--status", "errors"]) == ExitCode.SUCCESS
    ok_err_out = capsys.readouterr().out
    assert "复核通过，未发现异常" in ok_err_out
    assert "doudian-light-app/" not in ok_err_out

    # 制造两处复核异常，测试 --status errors 与 --path 组合筛选
    _mkdir(dest / "meideng.net" / "doudian" / "doudian-light-app")
    _mkdir(dest / "github.com" / "other" / "solo-repo")
    assert main(["show", "--status", "errors", "--path", "meideng.net/doudian"]) == ExitCode.FAILURE
    err_out = capsys.readouterr().out
    assert "复核发现 1 处异常" in err_out
    assert "doudian-light-app" in err_out
    assert "solo-repo" not in err_out


def test_show_format_shell_exports_executable_script_and_validates_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    # 包含空格路径以验证 shlex.quote 安全转义
    _touch(web / "meideng.net" / "doudian" / "my app" / "index.ts", "web")
    _touch(py / "meideng.net" / "doudian" / "repo-py" / "main.py", "py")
    _touch(py / "github.com" / "other" / "solo" / "a.py", "solo")

    assert main(["scan", "--src", str(web), str(py), "--dest", str(dest), "--depth", "3"]) == ExitCode.SUCCESS
    capsys.readouterr()

    # 参数互斥校验
    with pytest.raises(SystemExit) as exc_status:
        main(["show", "--format", "shell", "--status", "errors"])
    assert exc_status.value.code == ExitCode.USAGE

    with pytest.raises(SystemExit) as exc_json:
        main(["show", "--json", "--format", "shell"])
    assert exc_json.value.code == ExitCode.USAGE

    # 仅导出合并目录的 bash 脚本并实际执行验证
    assert main(["show", "--status", "merged", "--format", "shell"]) == ExitCode.SUCCESS
    script = capsys.readouterr().out
    assert script.startswith("#!/usr/bin/env bash\nset -euo pipefail")
    assert "my app" in script
    assert "solo" not in script

    script_file = tmp_path / "merge.sh"
    script_file.write_text(script, encoding="utf-8")
    result = subprocess.run(["bash", str(script_file)], check=False, capture_output=True, text=True)  # nosec B607/B603
    assert result.returncode == 0, result.stderr
    assert (dest / "meideng.net" / "doudian" / "my app" / "index.ts").read_text(encoding="utf-8") == "web"
    assert (dest / "meideng.net" / "doudian" / "repo-py" / "main.py").read_text(encoding="utf-8") == "py"
    # 未被选中的 solo 保持原地不动
    assert (py / "github.com" / "other" / "solo" / "a.py").is_file()


def _init_git_repo(path: Path, remote_url: str | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--quiet"], cwd=path, check=True)  # nosec B603 B607
    if remote_url:
        subprocess.run(["git", "remote", "add", "origin", remote_url], cwd=path, check=True)  # nosec B603 B607
    return path


def test_normalize_preview_show_run_and_then_scan_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    web = _mkdir(tmp_path / "WebProjects")
    py = _mkdir(tmp_path / "PythonProjects")
    dest = tmp_path / "projects"

    qdeploy = _init_git_repo(
        web / "woqutech.com" / "qdeploy",
        "git@gitlab.woqutech.com:product-ui/qdeploy.git",
    )
    _touch(qdeploy / "README.md", "qdeploy")
    qdata = _init_git_repo(
        web / "woqutech.com" / "qdata-cloud",
        "git@gitlab.woqutech.com:product-ui/qdata-cloud.git",
    )
    _touch(qdata / "README.md", "qdata")
    _init_git_repo(
        py / "woqutech.com" / "product-ui" / "backend",
        "git@gitlab.woqutech.com:product-ui/backend.git",
    )

    # 1. 先预览生成规范化计划
    assert main(["normalize", "--src", str(web), str(py)]) == ExitCode.SUCCESS
    norm_out = capsys.readouterr().out
    assert "仓库规范化预览" in norm_out
    assert "product-ui/" in norm_out
    assert "● qdeploy/" in norm_out
    assert "● qdata-cloud/" in norm_out
    assert (tmp_path / ".pmerge-plan.json").is_file()

    # 2. show --json 校验计划内容
    assert main(["show", "--json"]) == ExitCode.SUCCESS
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "normalize"
    assert report["summary"]["total_items"] == 2
    assert report["summary"]["git_repos"] == 2

    # 3. 交互确认执行规范化
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "MERGE")
    assert main(["run"]) == ExitCode.SUCCESS
    assert not (tmp_path / ".pmerge-plan.json").exists()
    assert (web / "woqutech.com" / "product-ui" / "qdeploy" / "README.md").read_text(encoding="utf-8") == "qdeploy"
    assert (web / "woqutech.com" / "product-ui" / "qdata-cloud" / "README.md").read_text(encoding="utf-8") == "qdata"
    assert not (web / "woqutech.com" / "qdeploy").exists()
    assert not (web / "woqutech.com" / "qdata-cloud").exists()

    # 4. 规范化完成后，再执行 pmerge scan --depth 3 不再触发浅层 Git 仓库冲突
    assert main(["scan", "--src", str(web), str(py), "--dest", str(dest), "--depth", "3"]) == ExitCode.SUCCESS
    assert main(["run", "--yes"]) == ExitCode.SUCCESS
    assert (dest / "woqutech.com" / "product-ui" / "qdeploy" / "README.md").is_file()
    assert (dest / "woqutech.com" / "product-ui" / "qdata-cloud" / "README.md").is_file()
    assert (dest / "woqutech.com" / "product-ui" / "backend" / ".git").is_dir()


def test_normalize_self_contained_and_preserved_local_names_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    root = _mkdir(tmp_path / "woqutech.com")

    # 同名 owner/repo（QCSS -> QCSS/QCSS）与大小写不同的同名（interview -> Interview/interview）
    qcss = _init_git_repo(root / "QCSS", "git@gitlab.woqutech.com:QCSS/QCSS.git")
    _touch(qcss / "main.py", "qcss")
    qcss_ui = _init_git_repo(root / "QCSS-ui", "git@gitlab.woqutech.com:QCSS/QCSS-ui.git")
    _touch(qcss_ui / "index.ts", "qcss-ui")
    interview = _init_git_repo(root / "interview", "git@gitlab.woqutech.com:Interview/interview.git")
    _touch(interview / "doc.md", "interview")

    # 两个不同本地目录指向同一 remote，均保留原目录名
    a1 = _init_git_repo(root / "woqu-ansible", "git@gitlab.woqutech.com:qdeploy/woqu-ansible.git")
    _touch(a1 / "a.yml", "a1")
    a2 = _init_git_repo(root / "woqu-ansible-qdata", "git@gitlab.woqutech.com:qdeploy/woqu-ansible.git")
    _touch(a2 / "a.yml", "a2")

    assert main(["normalize", "--src", str(root)]) == ExitCode.SUCCESS
    assert main(["run", "--yes"]) == ExitCode.SUCCESS

    assert (root / "QCSS" / "QCSS" / "main.py").read_text(encoding="utf-8") == "qcss"
    assert (root / "QCSS" / "QCSS-ui" / "index.ts").read_text(encoding="utf-8") == "qcss-ui"
    assert not (root / "QCSS" / "QCSS" / "QCSS-ui").exists()
    assert (root / "Interview" / "interview" / "doc.md").read_text(encoding="utf-8") == "interview"
    assert (root / "qdeploy" / "woqu-ansible" / "a.yml").read_text(encoding="utf-8") == "a1"
    assert (root / "qdeploy" / "woqu-ansible-qdata" / "a.yml").read_text(encoding="utf-8") == "a2"
