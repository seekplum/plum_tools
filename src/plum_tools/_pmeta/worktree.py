"""worktree 环境软链与 post-create hook 编排逻辑。"""

from __future__ import annotations

import fnmatch
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from plum_tools._pmeta.config import MetaError
from plum_tools._pmeta.constants import DEFAULT_LINK_CANDIDATES, WORKSPACE_FILE_NAME
from plum_tools._pmeta.vscode import read_payload_repo_paths, write_worktree_workspace
from plum_tools.utils.cli import run_process
from plum_tools.utils.printer import AnsiStyle, emit, paint


def collect_link_names(src_repo: Path, patterns: Sequence[str] = DEFAULT_LINK_CANDIDATES) -> list[str]:
    """按通配符模式展开，返回源仓库中实际存在的本地环境条目名。"""
    try:
        entries = os.listdir(src_repo)
    except OSError:
        return []
    return [entry for entry in sorted(entries) if any(fnmatch.fnmatch(entry, pattern) for pattern in patterns)]


def filter_git_ignored(ignore_repo: Path, names: Sequence[str]) -> list[str]:
    """仅保留在目标 worktree 中被 git 忽略的条目，避免在 worktree 里留下 untracked 软链。"""
    if not names:
        return []
    result = run_process(
        ["git", "check-ignore", "--stdin"],
        cwd=ignore_repo,
        input="\n".join(names),
        capture_output=True,
        text=True,
        check=False,
    )
    # 退出码 0=存在被忽略项，1=无被忽略项，其他值表示 git 执行失败
    if result.returncode not in (0, 1):
        return []
    ignored = {line.strip() for line in (result.stdout or "").splitlines() if line.strip()}
    return [name for name in names if name in ignored]


def _resolve_repo_pair(item: object, workspace_root: Path, set_root: str) -> tuple[str, Path, Path] | None:
    if not isinstance(item, dict):
        return None
    rel_path = str(item.get("rel_path") or item.get("project_path") or item.get("alias") or "")
    wt_path_str = str(item.get("path") or "")
    if wt_path_str and not os.path.isabs(wt_path_str) and set_root:
        wt_path_str = os.path.join(set_root, wt_path_str)

    if set_root and wt_path_str and os.path.abspath(wt_path_str).startswith(os.path.abspath(set_root) + os.sep):
        rel_path = os.path.relpath(wt_path_str, set_root)

    if not rel_path or rel_path == "." or not wt_path_str:
        return None
    wt_path = Path(wt_path_str)
    src_repo = workspace_root / rel_path
    if not wt_path.is_dir() or not src_repo.is_dir():
        return None
    return rel_path, src_repo, wt_path


HOOK_PREFIX = "[on-worktree-create]"


def _hook_prefix(stream: TextIO) -> str:
    """返回带颜色的 hook 日志前缀。"""
    return f"{paint(HOOK_PREFIX, AnsiStyle.TITLE, stream=stream)} "


def _link_single_repo(
    rel_path: str,
    src_repo: Path,
    wt_path: Path,
    patterns: Sequence[str],
    out: TextIO,
) -> None:
    linked: list[str] = []
    candidates = collect_link_names(src_repo, patterns)
    for name in filter_git_ignored(wt_path, candidates):
        dst = wt_path / name
        if os.path.lexists(dst):
            continue
        os.symlink(src_repo / name, dst)
        linked.append(name)

    missing = [name for name in candidates if name not in linked and not os.path.lexists(wt_path / name)]
    if linked:
        emit(
            f"{_hook_prefix(out)}{paint(rel_path, AnsiStyle.PATH, stream=out)}: "
            f"{paint('linked', AnsiStyle.OK, stream=out)} {paint(', '.join(linked), AnsiStyle.OK, stream=out)}",
            file=out,
        )
    if missing:
        emit(
            f"{_hook_prefix(out)}{paint(rel_path, AnsiStyle.PATH, stream=out)}: "
            f"{paint('跳过', AnsiStyle.WARN, stream=out)} {paint(', '.join(missing), AnsiStyle.WARN, stream=out)}"
            "（当前分支未忽略，软链会变成 untracked 文件）",
            file=out,
        )


def link_worktree_env(
    workspace_root: Path,
    raw_payload: str,
    *,
    extra_patterns: Sequence[str] = (),
    stream: TextIO | None = None,
) -> int:
    """根据 post-create payload 将主 checkout 中被 git 忽略的环境文件软链到新 worktree。"""
    out = stream if stream is not None else sys.stderr
    raw = raw_payload.strip()
    if not raw:
        return 0

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        emit(f"{_hook_prefix(out)}{paint(f'无法解析 hook stdin JSON: {exc}', AnsiStyle.ERROR, stream=out)}", file=out)
        return 0

    if not isinstance(data, dict):
        emit(f"{_hook_prefix(out)}{paint('hook stdin JSON 顶层不是对象', AnsiStyle.ERROR, stream=out)}", file=out)
        return 0

    patterns = tuple(dict.fromkeys([*DEFAULT_LINK_CANDIDATES, *extra_patterns]))
    repos = data.get("repos") or data.get("worktrees") or []
    set_root = str(data.get("root") or data.get("path") or "")

    for item in repos:
        pair = _resolve_repo_pair(item, workspace_root, set_root)
        if pair is not None:
            _link_single_repo(*pair, patterns, out)
    return 0


def run_post_create_hook(
    workspace_root: Path,
    raw_payload: str,
    *,
    extra_patterns: Sequence[str] = (),
    filename: str = WORKSPACE_FILE_NAME,
    stream: TextIO | None = None,
) -> int:
    """执行 post-create hook：先软链本地环境，再更新 current.code-workspace（失败不阻断创建）。"""
    out = stream if stream is not None else sys.stderr
    link_worktree_env(workspace_root, raw_payload, extra_patterns=extra_patterns, stream=out)

    try:
        set_name, repo_paths = read_payload_repo_paths(raw_payload)
        workspace_file, folder_paths = write_worktree_workspace(workspace_root, repo_paths, filename=filename)
    except MetaError as exc:
        emit(
            f"{_hook_prefix(out)}{paint(f'{filename} 生成失败: {exc}', AnsiStyle.ERROR, stream=out)}"
            f"{paint('；可手动运行: pmeta workspace', AnsiStyle.DIM, stream=out)}",
            file=out,
        )
        return 0

    emit(
        f"{_hook_prefix(out)}{paint('已更新', AnsiStyle.OK, stream=out)} "
        f"{paint(workspace_file, AnsiStyle.PATH, stream=out)}"
        f"{paint(f'（{set_name}，共 {len(folder_paths)} 个仓库）', AnsiStyle.DIM, stream=out)}",
        file=out,
    )
    return 0
