"""测试 porder CLI 的多文件模式、Git 模式与暂存区独立更新。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from plum_tools._porder.constants import ExitCode
from plum_tools.cli.porder import main


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # nosec B603 B607
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def _init_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "commit.gpgsign", "false")


def test_files_mode_reorders_multiple_targets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = tmp_path / "base.json"
    t1 = tmp_path / "t1.json"
    t2 = tmp_path / "t2.json.tmpl"

    base.write_text('{\n  "z": 1,\n  "a": 2\n}\n', encoding="utf-8")
    t1.write_text('{\n  "a": 20,\n  "z": 10,\n  "extra": 30\n}\n', encoding="utf-8")
    t2.write_text('{\n  "a": 200,\n  "z": 100\n}\n', encoding="utf-8")

    rc = main([str(base), str(t1), str(t2)])
    assert rc == ExitCode.SUCCESS

    assert list(json.loads(t1.read_text(encoding="utf-8")).keys()) == ["z", "a", "extra"]
    assert list(json.loads(t2.read_text(encoding="utf-8")).keys()) == ["z", "a"]

    # 再次运行应为无变化
    rc_again = main([str(base), str(t1), str(t2)])
    assert rc_again == ExitCode.SUCCESS
    assert "无变化" in capsys.readouterr().out


def test_files_mode_check_and_dry_run(tmp_path: Path) -> None:
    base = tmp_path / "base.json"
    target = tmp_path / "target.json"

    base.write_text('{\n  "b": 1,\n  "a": 2\n}\n', encoding="utf-8")
    original = '{\n  "a": 20,\n  "b": 10\n}\n'
    target.write_text(original, encoding="utf-8")

    rc_dry = main(["--dry-run", str(base), str(target)])
    assert rc_dry == ExitCode.SUCCESS
    assert target.read_text(encoding="utf-8") == original

    rc_check = main(["--check", str(base), str(target)])
    assert rc_check == ExitCode.CHANGED
    assert target.read_text(encoding="utf-8") == original


def test_files_mode_errors_with_single_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    only = tmp_path / "only.json"
    only.write_text('{"a": 1}\n', encoding="utf-8")

    rc = main([str(only)])
    assert rc == ExitCode.FAILURE
    assert "至少需要传入 2 个文件" in capsys.readouterr().err


def test_git_mode_reorders_staged_and_worktree_independently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init_repo(tmp_path)
    cfg = tmp_path / "dot_claude" / "private_settings.json.tmpl"
    cfg.parent.mkdir(parents=True)

    # 1. 提交 HEAD 版本：key 顺序为 ["model", "theme", "hooks"]
    head_content = '{\n  "model": "v1",\n  "theme": "dark",\n  "hooks": {\n    "pre": 1,\n    "post": 2\n  }\n}\n'
    cfg.write_text(head_content, encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init")

    # 2. 暂存区版本：key 顺序被打乱，且 model 改为 v2-staged
    staged_content = (
        '{\n  "hooks": {\n    "post": 20,\n    "pre": 10\n  },\n  "theme": "light",\n  "model": "v2-staged"\n}\n'
    )
    cfg.write_text(staged_content, encoding="utf-8")
    _git(tmp_path, "add", str(cfg.relative_to(tmp_path)))

    # 3. 工作区版本：key 顺序被打乱，且 model 改为 v3-worktree（未暂存）
    worktree_content = (
        '{\n  "theme": "solarized",\n  "extra": true,\n  "model": "v3-worktree",\n'
        '  "hooks": {\n    "post": 200,\n    "pre": 100\n  }\n}\n'
    )
    cfg.write_text(worktree_content, encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    rc = main(["-g", "-s", "dot_claude/private_settings.json.tmpl"])
    assert rc == ExitCode.SUCCESS

    # 验证工作区已按 HEAD 排序，且保留工作区独有的值
    new_work = json.loads(cfg.read_text(encoding="utf-8"))
    assert list(new_work.keys()) == ["model", "theme", "hooks", "extra"]
    assert list(new_work["hooks"].keys()) == ["pre", "post"]
    assert new_work["model"] == "v3-worktree"

    # 验证暂存区已按 HEAD 排序，且没有被工作区未暂存内容污染
    new_staged_raw = _git(tmp_path, "show", ":dot_claude/private_settings.json.tmpl")
    new_staged = json.loads(new_staged_raw)
    assert list(new_staged.keys()) == ["model", "theme", "hooks"]
    assert list(new_staged["hooks"].keys()) == ["pre", "post"]
    assert new_staged["model"] == "v2-staged"
    assert "extra" not in new_staged


def test_git_mode_auto_discover_and_staged_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _init_repo(tmp_path)
    toml_file = tmp_path / "config.toml"
    toml_file.write_text("first = 1\nsecond = 2\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "init")

    # 修改并暂存
    toml_file.write_text("second = 20\nfirst = 10\n", encoding="utf-8")
    _git(tmp_path, "add", "config.toml")
    # 工作区再改成乱序
    toml_file.write_text("second = 200\nfirst = 100\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    # 仅重排暂存区
    rc = main(["-g", "--staged-only"])
    assert rc == ExitCode.SUCCESS

    # 暂存区已重排，工作区保持原样
    assert _git(tmp_path, "show", ":config.toml") == "first = 10\nsecond = 20\n"
    assert toml_file.read_text(encoding="utf-8") == "second = 200\nfirst = 100\n"

    # 自动发现并重排工作区
    rc_work = main(["-g"])
    assert rc_work == ExitCode.SUCCESS
    assert toml_file.read_text(encoding="utf-8") == "first = 100\nsecond = 200\n"


def test_git_mode_invalid_flag_combinations() -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--staged", "a.json", "b.json"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info2:
        main(["-g", "--ref", ":", "-s", "a.json"])
    assert exc_info2.value.code == 2
