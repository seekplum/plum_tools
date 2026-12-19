"""Git 读取后端接缝：把「如何读取单个仓库」抽象为可替换实现。

subprocess 实现委托历史 git 子进程逻辑（行为不变）；pygit2 实现进程内读取
libgit2，消除 861 仓库 × 4 次 git 子进程的 fork/exec 开销。两套实现产出的
Repository 字段语义一致，可用差异测试互相校验。CLI 默认优先 pygit2，
未安装时自动降级 subprocess。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from plum_tools._gitrepo.models import GitScanError

if TYPE_CHECKING:
    from plum_tools._gitrepo.models import Repository


class GitBackend(Protocol):
    """读取单个仓库身份、工作区与分支状态，产出统一 Repository。

    实现须为每次扫描持有独立的共享缓存（同一 common_dir 的多个 worktree 复用
    一次远程更新与分支查询），实例在扫描间不复用。
    """

    def scan(
        self,
        path: str,
        *,
        fetch: bool,
        stash: bool,
        detail: bool,
        ignored_statuses: tuple[str, ...],
    ) -> "Repository":
        """读取 path 仓库并返回检查结果；单仓库失败记录到 Repository.errors 而非抛出。"""
        ...


def default_backend() -> GitBackend:
    """默认 subprocess 后端，保证与历史版本行为完全一致。"""
    # 延迟导入避免模块加载即解析各后端实现。
    from plum_tools._gitrepo.backend_subprocess import SubprocessBackend  # pylint: disable=import-outside-toplevel

    return SubprocessBackend()


def pygit2_backend() -> GitBackend:
    """进程内 pygit2 后端；缺少 pygit2 依赖时抛出可用错误。"""
    # 延迟导入，让未安装 pygit2 的环境仍能默认使用 subprocess 后端。
    from plum_tools._gitrepo.backend_pygit2 import Pygit2Backend  # pylint: disable=import-outside-toplevel

    return Pygit2Backend()


def auto_backend() -> GitBackend:
    """优先 pygit2 进程内后端，未安装 pygit2 时降级为 subprocess。"""
    try:
        return pygit2_backend()
    except ImportError:
        return default_backend()


def resolve_backend(name: str | None) -> GitBackend:
    """按名解析后端；name 为 None 时自动选择，pygit2 未安装时给出可执行的安装提示。"""
    if name is None:
        return auto_backend()
    if name == "subprocess":
        return default_backend()
    if name == "pygit2":
        try:
            return pygit2_backend()
        except ImportError as exc:
            raise GitScanError(
                "未安装 pygit2 依赖：可执行 `pip install 'plum_tools[pygit2]'`（或 `pip install pygit2`），"
                "或使用 --backend subprocess"
            ) from exc
    raise ValueError(f"未知后端：{name}")
