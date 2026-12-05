"""默认后端：委托历史 subprocess 版单仓库扫描，行为与改动前完全一致。"""

from __future__ import annotations

from threading import Lock

from plum_tools._gitrepo.models import Repository
from plum_tools._gitrepo.repository import _scan_repository


class SubprocessBackend:
    """以 git 子进程读取仓库；同一扫描共用一个远程缓存与锁。"""

    def __init__(self) -> None:
        self._shared: dict = {}
        self._lock = Lock()

    def scan(
        self,
        path: str,
        *,
        fetch: bool,
        stash: bool,
        detail: bool,
        ignored_statuses: tuple[str, ...],
    ) -> Repository:
        """复用现有 subprocess 扫描逻辑，shared/lock 在实例内跨仓库共享。"""
        return _scan_repository(
            path,
            fetch,
            self._shared,
            self._lock,
            stash=stash,
            detail=detail,
            ignored_statuses=ignored_statuses,
        )
