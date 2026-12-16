"""porder 的 Git 读写与暂存区原子更新封装。"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from plum_tools.utils.cli import run_process


class GitError(RuntimeError):
    """Git 命令执行失败。"""


def _git_executable() -> str:
    executable = shutil.which("git")
    if not executable:
        raise GitError("未找到 git 可执行文件")
    return executable


def _run_git(
    args: list[str],
    cwd: Path,
    *,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
    try:
        return run_process(
            [_git_executable(), *args],
            cwd=str(cwd),
            env=env,
            input=input_text,
            capture_output=True,
            encoding="utf-8",
            errors="strict",
            check=check,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise GitError(detail or f"git {' '.join(args)} 执行失败（退出码 {exc.returncode}）") from exc
    except OSError as exc:
        raise GitError(f"无法执行 git：{exc.strerror or exc}") from exc


def get_repo_root(cwd: Path) -> Path:
    """获取当前目录所属 Git 仓库根目录。"""
    result = _run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    return Path(result.stdout.strip()).resolve()


def to_repo_relpath(filepath: Path, repo_root: Path) -> str:
    """将文件路径转为相对 Git 仓库根目录的 POSIX 路径。"""
    resolved = filepath.resolve()
    try:
        rel = resolved.relative_to(repo_root)
    except ValueError as exc:
        raise GitError(f"文件不在当前 Git 仓库内: {filepath}") from exc
    return rel.as_posix()


def build_git_spec(ref: str, relpath: str) -> str:
    """构造 git show 使用的对象标识（如 HEAD:path 或 :path）。"""
    if ref == ":":
        return f":{relpath}"
    return f"{ref}:{relpath}"


def read_git_blob(repo_root: Path, spec: str) -> str | None:
    """读取 Git 对象文本内容；对象不存在时返回 None。"""
    result = _run_git(["show", spec], cwd=repo_root, check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def list_modified_relpaths(repo_root: Path, ref: str = "HEAD", *, include_staged: bool = False) -> list[str]:
    """列出相对于指定基准发生变更的文件（返回相对仓库根目录的 POSIX 路径，保持去重顺序）。"""
    candidates: list[str] = []
    seen: set[str] = set()

    def _collect(diff_args: list[str]) -> None:
        res = _run_git(diff_args, cwd=repo_root)
        for item in res.stdout.split("\0"):
            if item and item not in seen:
                seen.add(item)
                candidates.append(item)

    if ref == ":":
        _collect(["diff", "--name-only", "-z"])
    else:
        _collect(["diff", "--name-only", "-z", ref])
        if include_staged:
            _collect(["diff", "--cached", "--name-only", "-z", ref])

    return candidates


def get_staged_file_mode(repo_root: Path, relpath: str) -> str | None:
    """获取暂存区中该文件的 mode（如 100644）；若未暂存或处于冲突状态则返回 None。"""
    result = _run_git(["ls-files", "--stage", "-z", "--", relpath], cwd=repo_root)
    entries = [entry for entry in result.stdout.split("\0") if entry]
    if len(entries) != 1:
        return None
    meta, _, _ = entries[0].partition("\t")
    parts = meta.split()
    if len(parts) != 3 or parts[2] != "0":
        return None
    return parts[0]


def write_staged_content(repo_root: Path, relpath: str, content: str, mode: str) -> None:
    """将文本写入 Git 对象库并原子更新暂存区对应条目，不触碰工作区未暂存改动。"""
    hash_res = _run_git(["hash-object", "-w", "--stdin"], cwd=repo_root, input_text=content)
    blob_sha = hash_res.stdout.strip()
    _run_git(["update-index", "--cacheinfo", f"{mode},{blob_sha},{relpath}"], cwd=repo_root)
