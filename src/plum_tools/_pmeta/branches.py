"""删除 worktree 集后清理主仓库对应本地分支的逻辑。"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from plum_tools._pmeta.config import WorktreeSet
from plum_tools._pmeta.constants import BranchAction
from plum_tools.utils.cli import run_process

# git 在英文与中文环境下对“分支未完全合并”的提示片段
UNMERGED_HINTS: tuple[str, ...] = ("not fully merged", "尚未完全合并", "不完全合并")


@dataclass(frozen=True)
class BranchResult:
    """单个仓库的分支清理结果。"""

    alias: str
    branch: str
    action: BranchAction
    reason: str = ""


def _run_git(repo: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return run_process(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def _resolve_primary_repo(workspace_root: Path, alias: str) -> Path | None:
    """把 worktree 集内的仓库别名映射回主工作区中的主仓库目录。"""
    if not alias:
        return None
    repo_dir = workspace_root / alias
    return repo_dir if (repo_dir / ".git").exists() else None


def _branch_exists(repo: Path, branch: str) -> bool:
    result = _run_git(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    return result.returncode == 0


def _checked_out_branches(repo: Path, *, exclude_root: Path | None = None) -> set[str]:
    """返回该仓库已 checkout 的分支名集合。

    exclude_root 指向正在删除的 worktree 集根目录：dry-run 预览时该 worktree 仍然存在，
    需要把它排除，才能与真实删除后再判断的结果保持一致。
    """
    result = _run_git(repo, ["worktree", "list", "--porcelain"])
    if result.returncode != 0:
        return set()
    branches: set[str] = set()
    worktree_path: Path | None = None
    for line in (result.stdout or "").splitlines():
        if line.startswith("worktree "):
            worktree_path = Path(line.removeprefix("worktree ").strip())
        elif line.startswith("branch refs/heads/"):
            if exclude_root is not None and worktree_path is not None and worktree_path.is_relative_to(exclude_root):
                continue
            branches.add(line.removeprefix("branch refs/heads/"))
    return branches


def _error_message(result: subprocess.CompletedProcess[str]) -> str:
    """从 git 输出中提取首条错误信息，避免把末尾的 hint 提示当作原因。"""
    lines = [line.strip() for line in (result.stderr or result.stdout or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith(("error:", "fatal:")):
            return line.split(":", 1)[1].strip() or line
    return lines[0] if lines else "未知错误"


def _failure_reason(result: subprocess.CompletedProcess[str], force: bool) -> str:
    message = _error_message(result)
    output = f"{result.stderr or ''}\n{result.stdout or ''}"
    if not force and any(hint in output for hint in UNMERGED_HINTS):
        return f"{message}；如需强制删除请加 --force"
    return message


def delete_repo_branch(
    repo: Path,
    branch: str,
    *,
    alias: str = "",
    force: bool = False,
    dry_run: bool = False,
    exclude_root: Path | None = None,
) -> BranchResult:
    """删除单个仓库的本地分支，供 worktree 集与普通 Git 仓库回退模式共用。

    默认使用 `git branch -d`，仅在分支已合并时删除；force 为真时改用 `-D` 丢弃未合并提交。
    分支不存在、或仍被某个 worktree checkout（exclude_root 内的除外）时跳过并返回原因。
    """
    if not _branch_exists(repo, branch):
        return BranchResult(alias, branch, BranchAction.ABSENT)
    if branch in _checked_out_branches(repo, exclude_root=exclude_root):
        return BranchResult(alias, branch, BranchAction.SKIPPED, "该分支仍被某个 worktree checkout")
    if dry_run:
        return BranchResult(alias, branch, BranchAction.PREVIEW)

    result = _run_git(repo, ["branch", "-D" if force else "-d", branch])
    if result.returncode == 0:
        return BranchResult(alias, branch, BranchAction.DELETED)
    return BranchResult(alias, branch, BranchAction.FAILED, _failure_reason(result, force))


def delete_set_branches(
    workspace_root: Path,
    worktree_set: WorktreeSet,
    *,
    force: bool = False,
    dry_run: bool = False,
) -> list[BranchResult]:
    """删除 worktree 集中各仓库在主工作区对应的本地分支。

    默认使用 `git branch -d`，仅在分支已合并时删除；force 为真时改用 `-D` 丢弃未合并提交。
    主仓库中已无该分支（meta 已删）、或该分支仍被某个 worktree checkout 时跳过并返回原因。
    """
    # dry-run 下 worktree 集目录仍在，判定占用时需排除它，结果才能与真实删除一致
    exclude_root = Path(worktree_set.root) if dry_run and worktree_set.root else None
    results: list[BranchResult] = []
    for repo in worktree_set.repos:
        branch = repo.branch
        if not branch or branch == "HEAD":
            continue

        primary = _resolve_primary_repo(workspace_root, repo.alias)
        if primary is None:
            results.append(BranchResult(repo.alias, branch, BranchAction.SKIPPED, "主工作区未找到对应仓库"))
            continue
        results.append(
            delete_repo_branch(
                primary, branch, alias=repo.alias, force=force, dry_run=dry_run, exclude_root=exclude_root
            )
        )
    return results
