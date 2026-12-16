"""porder 处理结果数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field

from plum_tools._porder.constants import FileStatus


@dataclass
class TargetResult:
    """单个目标（工作区文件或暂存区条目）的重排结果。"""

    path: str
    status: FileStatus
    message: str = ""
    staged_status: FileStatus | None = None
    staged_message: str = ""


@dataclass(frozen=True)
class GitReorderOptions:
    """Git 模式执行选项。"""

    ref: str = "HEAD"
    sync_staged: bool = False
    staged_only: bool = False
    explicit_format: str | None = None
    json_indent: int | None = None
    dry_run: bool = False


@dataclass
class RunSummary:
    """一次命令执行的汇总结果。"""

    results: list[TargetResult] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        """是否存在已修改或待修改（dry-run/check）的条目。"""
        change_states = {FileStatus.UPDATED, FileStatus.WOULD_UPDATE}
        return any(item.status in change_states or item.staged_status in change_states for item in self.results)

    @property
    def has_errors(self) -> bool:
        """是否存在处理失败的条目。"""
        return any(FileStatus.ERROR in (item.status, item.staged_status) for item in self.results)
