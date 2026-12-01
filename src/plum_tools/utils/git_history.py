"""根据固定 HEAD 的完整可达历史判定提交关系。"""

from collections.abc import Sequence

from plum_tools.utils.enums import DocStrEnum


class CommitRelationStatus(DocStrEnum):
    """统一维护提交关系的序列化值与中文描述。"""

    EQUAL = "equal", "提交相同"
    AHEAD = "ahead", "领先"
    BEHIND = "behind", "落后"
    DIVERGED = "diverged", "已分叉"
    UNRELATED = "unrelated", "无共同历史"
    UNKNOWN = "unknown", "关系未知"

    @property
    def style(self) -> str:
        """返回当前提交关系的终端颜色，供各命令统一展示。"""
        return {
            CommitRelationStatus.EQUAL: "green",
            CommitRelationStatus.AHEAD: "cyan",
            CommitRelationStatus.BEHIND: "yellow",
            CommitRelationStatus.DIVERGED: "red",
            CommitRelationStatus.UNRELATED: "magenta",
            CommitRelationStatus.UNKNOWN: "dim white",
        }[self]

    def label(self, target: str, local_only: int | None, other_only: int | None, reason: str = "") -> str:
        """按目标名称、双方独有提交数和可选原因生成关系说明。"""
        if self == CommitRelationStatus.AHEAD:
            return f"{self.desc}{target} {local_only} 个提交"
        if self == CommitRelationStatus.BEHIND:
            return f"{self.desc}{target} {other_only} 个提交"
        detail = f"（{reason}）" if reason else ""
        if self == CommitRelationStatus.DIVERGED:
            detail = f"，各自独有 {local_only} / {other_only} 个提交"
        return f"与{target} {self.desc}{detail}"


def latest_commit_indices(times: Sequence[int | None]) -> set[int]:
    """返回组中提交者时间最大的全部下标，跳过缺失时间。"""
    latest = max((value for value in times if value is not None), default=None)
    return {index for index, value in enumerate(times) if value == latest} if latest is not None else set()


def latest_commit_label(tied: bool) -> str:
    """根据是否并列返回最新提交时间标记。"""
    return "提交时间并列最新" if tied else "提交时间最新"


def compare_commits(
    left: str, right: str, left_history: set[str], right_history: set[str]
) -> tuple[CommitRelationStatus, int | None, int | None]:
    """比较两个提交及其完整历史，返回关系和左右各自独有的提交数。"""
    if left and left == right:
        return CommitRelationStatus.EQUAL, 0, 0
    if not left or not right or not left_history or not right_history:
        return CommitRelationStatus.UNKNOWN, None, None
    left_only = len(left_history - right_history)
    right_only = len(right_history - left_history)
    if left in right_history:
        return CommitRelationStatus.BEHIND, left_only, right_only
    if right in left_history:
        return CommitRelationStatus.AHEAD, left_only, right_only
    status = CommitRelationStatus.DIVERGED if left_history & right_history else CommitRelationStatus.UNRELATED
    return status, left_only, right_only
