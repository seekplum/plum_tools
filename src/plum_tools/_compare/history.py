"""根据各输入的 HEAD 和可达提交，比较独立克隆的历史。"""

from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

from plum_tools._compare import remote
from plum_tools._compare.comparison import _remote_output, _split_remote
from plum_tools._compare.models import Comparison
from plum_tools._compare.remote import GitHead
from plum_tools.utils.git_history import CommitRelationStatus, compare_commits, latest_commit_indices
from plum_tools.utils.printer import display_path_text


@dataclass(frozen=True)
class CommitRelation:
    """用从 1 开始的输入编号描述两个 HEAD 的关系及各自独有的提交数。"""

    left: int
    right: int
    status: CommitRelationStatus
    left_only: int | None = None
    right_only: int | None = None
    reason: str = ""

    def label(self) -> str:
        """返回包含输入编号和领先数量的终端说明。"""
        label = self.status.label(f" [{self.right}]", self.left_only, self.right_only, display_path_text(self.reason))
        return f"[{self.left}] {label}"


@dataclass(frozen=True)
class ComparedHead(GitHead):
    """记录 HEAD 在本次输入中的最新时间标记。"""

    latest_commit_time: bool = False
    tied_latest_commit_time: bool = False


@dataclass(frozen=True)
class GitComparison:
    """保存各输入的 HEAD 及仓库之间的逐对比较。"""

    heads: list[ComparedHead | None]
    relations: list[CommitRelation]


def _history(path: str, commit: str) -> set[str]:
    location = _split_remote(path)
    if location is None:
        data = remote.commit_history(Path(path).expanduser().absolute(), commit)
    else:
        data = _remote_output(*location, {"history": commit})
    history = set(data.splitlines())
    if commit not in history:
        raise OSError("提交历史不完整")
    return history


def _relation(
    first: tuple[int, str], second: tuple[int, str], histories: dict[str, set[str]], reasons: dict[int, str]
) -> CommitRelation:
    i, left = first
    j, right = second
    status, left_only, right_only = compare_commits(
        left, right, histories.get(left, set()), histories.get(right, set())
    )
    reason = ""
    if status == CommitRelationStatus.UNKNOWN:
        reason = "；".join(
            f"[{index}] {reasons[index]}"
            for index, commit in (first, second)
            if index in reasons and commit not in histories
        )
    return CommitRelation(i, j, status, left_only, right_only, reason)


def compare_heads(paths: list[str], comparisons: list[Comparison]) -> GitComparison | None:
    """从根条目取得 HEAD 并比较可达历史，至少有两个仓库时返回报告。"""
    root = next((item for item in comparisons if item.path == Path(".")), None)
    if root is None:
        return None
    heads = [entry.git_head if entry else None for entry in root.entries]
    repos = [(i, head.commit) for i, head in enumerate(heads, 1) if head is not None]
    if len(repos) < 2:
        return None
    histories: dict[str, set[str]] = {}
    reasons = {index: "尚无提交或无法读取 HEAD" for index, commit in repos if not commit}
    if len({commit for _, commit in repos if commit}) > 1:
        # 独立克隆可能各有未推送提交，比较各自可达集可避免依赖远程跟踪引用。
        for index, commit in repos:
            if commit and commit not in histories:
                try:
                    histories[commit] = _history(paths[index - 1], commit)
                except OSError as exc:
                    reasons[index] = str(exc)
    latest = latest_commit_indices([head.commit_time if head else None for head in heads])
    ranked_heads = [
        (
            ComparedHead(head.branch, head.commit, head.commit_time, i in latest, i in latest and len(latest) > 1)
            if head
            else None
        )
        for i, head in enumerate(heads)
    ]
    return GitComparison(
        ranked_heads, [_relation(left, right, histories, reasons) for left, right in combinations(repos, 2)]
    )
