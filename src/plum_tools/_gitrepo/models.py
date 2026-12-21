"""定义报告使用的数据结构与枚举。"""

from dataclasses import dataclass, field

from plum_tools.utils.git_history import CommitRelationStatus
from plum_tools.utils.printer import display_path, display_path_text


@dataclass(frozen=True)
class RepositoryRelation:
    """保存当前目录相对目标目录的提交关系及无法判断的原因。"""

    path: str
    status: CommitRelationStatus
    local_only: int | None = None
    other_only: int | None = None
    reason: str = ""

    def label(self) -> str:
        """返回包含目标目录和提交数量的中文关系说明。"""
        target = f"目录 {display_path(self.path)!r}"
        return self.status.label(target, self.local_only, self.other_only, display_path_text(self.reason))


@dataclass
class Repository:  # pylint: disable=too-many-instance-attributes
    """保存单个仓库目录的身份、远程及完整检查结果。"""

    path: str
    common_dir: str = ""
    remote_name: str = ""
    remote_url: str = ""
    branch: str = ""
    bare: bool = False
    worktree: bool = False
    issues: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    remotes: dict[str, list[str]] = field(default_factory=dict)
    statuses: list[str] = field(default_factory=list)
    changes: list[dict[str, str]] = field(default_factory=list)
    stashes: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    commit_time: int | None = None
    max_commit_time: int | None = None
    commit: str = ""
    commit_relations: list[RepositoryRelation] = field(default_factory=list)
    submodule: bool = False
    local_branches: list[str] | None = None
    branch_notes: dict[str, list[str]] = field(default_factory=dict)
    synced_upstreams: dict[str, str] = field(default_factory=dict)

    def add_branch_issue(self, name: str, note: str) -> None:
        """保存分支名和跟踪说明，同时将完整消息加入仓库问题列表。"""
        self.branch_notes.setdefault(name, []).append(note)
        self.issues.append(name + note)

    @property
    def remote_urls(self) -> set[str]:
        """返回所有 remote 的规范化地址，包含首选远程地址并去重。"""
        return {url for urls in self.remotes.values() for url in urls} | (
            {self.remote_url} if self.remote_url else set()
        )


class GitScanError(RuntimeError):
    """表示 Git 命令失败或超时，避免单个仓库中断整次扫描。"""


@dataclass
class DirectoryScanError:
    """分别保存出错路径和原始原因，供目录扫描错误分组展示。"""

    path: str
    reason: str


@dataclass
class _ScanReport:
    """保存已筛选仓库组、重复标记和统计，外层空键表示按目录名统一展示。"""

    groups: dict[str, dict[str, list[Repository]]]
    duplicates: set[str]
    summary: dict[str, int]
    latest_paths: set[str] = field(default_factory=set)
    tied_latest_paths: set[str] = field(default_factory=set)
