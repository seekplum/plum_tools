"""
#=============================================================================
#  ProjectName: plum_tools
#     FileName: git
#         Desc: git相关操作函数
#       Author: seekplum
#        Email: 1131909224m@sina.cn
#     HomePage: seekplum.github.io
#       Create: 2018-07-07 19:05
#=============================================================================
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

from plum_tools.utils.cli import run_process
from plum_tools.utils.constants import GitCommand
from plum_tools.utils.utils import cd, run_cmd

META_WORKSPACE_FILE = ".meta.yaml"
_GIT_REMOTE_TIMEOUT = 30
_REMOTE_CONFIG_KEY_RE = re.compile(r"remote\.(.+)\.(?:url|pushurl)")
_SCP_REMOTE_RE = re.compile(r"(?:[^/@:\s]+@)?(\[[^]]+\]|[^/:\s]+):(.+)")


def is_meta_workspace(path: Path) -> bool:
    """判断目录是否为 meta 多仓库工作区根目录（存在普通文件 .meta.yaml）。"""
    try:
        return stat.S_ISREG((path / META_WORKSPACE_FILE).lstat().st_mode)
    except OSError:
        return False


def get_current_branch_name() -> str:
    """查询当前分支名

    :return 当前分支名
    """
    return run_cmd(GitCommand.BRANCH_ABBREV).strip()


def check_is_git_repository(path: str) -> bool:
    """检查目录是否为git 仓库

    :param path 要被检查的目录
    :example path /tmp/git/

    >>> check_is_git_repository("/tmp")
    False

    :return
        True `path`目录是一个git仓库
        False `path`目录不是一个git仓库
    """
    git_path = os.path.join(path, ".git")
    if os.path.exists(git_path) and os.path.isdir(git_path):
        return True
    return False


def check_repository_modify_status(repo_path: str) -> tuple[bool, str]:
    """检查仓库是否有文件修改

    :param repo_path 仓库路径
    :example repo_path /tmp/git

    :return result 检查结果
        True 仓库有文件进行了修改未提交
        False 仓库没有文件进行了修改

    >>> check_repository_modify_status("`pwd`")#doctest: +ELLIPSIS
    (True, '...')

    :return output 命令输出
    """
    with cd(repo_path):
        output = run_cmd(GitCommand.STATUS_DEFAULT)

    result = False

    # 检查是否落后、超前远程分支
    if GitCommand.PULL_KEYWORD in output or GitCommand.PUSH_KEYWORD in output:
        result = True
    else:
        with cd(repo_path):
            # 检查本地是否还有文件未提交
            if run_cmd(GitCommand.STATUS_SHORT):
                result = True
    return result, output


def check_repository_stash(repo_path: str) -> tuple[bool, str]:
    """检查仓库是否在储藏区

    :param repo_path 仓库路径
    :example repo_path /tmp/git

    :return result 检查结果
        True 仓库有文件在储藏区
        False 仓库中储藏区是干净的

    >>> check_repository_stash("`pwd`")
    (False, '')

    :return output 命令输出
    """
    with cd(repo_path):
        output = run_cmd(GitCommand.STASH_LIST)
    result = False
    if output:
        result = True
    return result, output


def normalize_remote_url(url: str, repo_path: str) -> str:
    """规范化远程地址用于聚合；本地相对地址以 repo_path 解析，移除 URL 凭据。"""
    url = url.strip()
    if "://" in url:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = unquote(parsed.path).rstrip("/")
        if parsed.scheme == "file":
            if host and host != "localhost":
                return f"file://{host}{path}"
            return str(Path(path).resolve())
        if not host:
            raise ValueError("远程 URL 缺少主机名")
        port = parsed.port
        default_port = {"ssh": 22, "http": 80, "https": 443, "git": 9418}.get(parsed.scheme)
        if ":" in host:
            host = f"[{host}]"
        if port and port != default_port:
            host = f"{host}:{port}"
        return f"{host}/{path.removesuffix('.git').lstrip('/')}"
    scp = _SCP_REMOTE_RE.fullmatch(url)
    if scp:
        host, path = scp.groups()
        return f"{host.lower()}/{path.rstrip('/').removesuffix('.git').lstrip('/')}"
    local_path = Path(url).expanduser()
    if not local_path.is_absolute():
        local_path = Path(repo_path) / local_path
    # 本地路径保留 .git，避免将两个实际不同的目录错误合并。
    return str(local_path.resolve())


def parse_remote_config_output(
    config_output: str,
    repo_path: str,
) -> tuple[dict[str, list[str]], list[str], bool]:
    """解析 `git config --null --get-regexp` 输出的 remote url/pushurl。

    返回 (remotes, errors, matched)，其中 matched 表示配置中是否出现过 remote 键。
    """
    urls: dict[str, list[str]] = {}
    errors: list[str] = []
    matched = False
    for item in config_output.split("\0"):
        key, _, value = item.partition("\n")
        match = _REMOTE_CONFIG_KEY_RE.fullmatch(key) if key else None
        if match is None:
            continue
        matched = True
        name = match.group(1)
        try:
            if not value.strip():
                raise ValueError("远程地址为空")
            urls.setdefault(name, []).append(normalize_remote_url(value, repo_path))
        except (OSError, RuntimeError, ValueError):
            errors.append(f"无法解析远程 {name} 的地址")
    remotes = {name: list(dict.fromkeys(values)) for name, values in urls.items() if values}
    return remotes, errors, matched


def read_repository_remotes(
    repo_path: str | Path,
    *,
    timeout: int = _GIT_REMOTE_TIMEOUT,
) -> tuple[dict[str, list[str]], list[str]]:
    """读取单个 Git 仓库的全部 remote 配置并规范化地址。"""
    executable = shutil.which("git")
    if not executable:
        return {}, ["未找到 git 可执行文件"]
    path_str = str(repo_path)
    env = {**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        result = run_process(
            [
                executable,
                "--no-optional-locks",
                "-c",
                "color.ui=false",
                "config",
                "--null",
                "--get-regexp",
                r"^remote\..*\.(url|pushurl)$",
            ],
            cwd=path_str,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {}, [f"git config 超时（{timeout} 秒）"]
    except OSError as exc:
        return {}, [f"无法执行 git config：{exc.strerror or exc}"]
    if result.returncode not in (0, 1):
        return {}, [f"git config 失败（退出码 {result.returncode}）"]
    remotes, errors, _ = parse_remote_config_output(result.stdout, path_str)
    return remotes, errors


def select_repository_remote(
    remotes: dict[str, list[str]],
    preferred: str | None = None,
) -> tuple[str, str] | None:
    """按优先级选择一个 remote，返回 (name, normalized_url)。

    默认优先 origin，其次 upstream，其余按名称字母序回退；传入 preferred 时优先该名称。
    """
    if not remotes:
        return None
    for name in sorted(
        remotes,
        key=lambda item: (
            preferred is not None and item != preferred,
            item != "origin",
            item != "upstream",
            item,
        ),
    ):
        urls = remotes[name]
        if urls:
            return name, urls[0]
    return None


def parse_remote_owner_repo(normalized_url: str) -> tuple[tuple[str, ...], str] | None:
    """从规范化的远程地址中提取完整的 (owner_parts, repo_name)。

    支持多级命名空间（如 GitLab subgroup），忽略本地路径、file:// 地址及非法路径段。
    """
    value = normalized_url.strip()
    if not value or value.startswith("/") or value.startswith("file://") or "://" in value:
        return None
    parts = [part for part in value.split("/") if part]
    # 至少包含 host / owner / repo 三段。
    if len(parts) < 3:
        return None
    owner_parts = tuple(parts[1:-1])
    repo_name = parts[-1]
    if any(part in {".", ".."} or "\\" in part for part in (*owner_parts, repo_name)):
        return None
    return owner_parts, repo_name
