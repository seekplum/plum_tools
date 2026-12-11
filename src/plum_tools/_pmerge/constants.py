"""pmerge 的常量、枚举与默认配置。"""

from __future__ import annotations

from enum import IntEnum, StrEnum

DEFAULT_PLAN_FILENAME = ".pmerge-plan.json"
PLAN_VERSION = 1
CONFIRM_WORD = "MERGE"

# 默认忽略的系统元数据文件，可通过 --ignore 追加或 --no-default-ignore 禁用。
DEFAULT_IGNORE_NAMES: tuple[str, ...] = (
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
)


class Command(StrEnum):
    """pmerge 支持的显式子命令。"""

    SCAN = "scan"
    NORMALIZE = "normalize"
    SHOW = "show"
    RUN = "run"


class PlanMode(StrEnum):
    """迁移计划的生成模式。"""

    MERGE = "merge"
    NORMALIZE = "normalize"


class ExitCode(IntEnum):
    """CLI 退出码。"""

    SUCCESS = 0
    FAILURE = 1
    USAGE = 2


class OutputFormat(StrEnum):
    """show 预览的输出格式。"""

    TREE = "tree"
    JSON = "json"
    SHELL = "shell"


class ShowStatus(StrEnum):
    """show 预览的状态筛选模式。"""

    ALL = "all"
    MERGED = "merged"
    ERRORS = "errors"


SHOW_STATUS_LABELS: dict[ShowStatus, str] = {
    ShowStatus.ALL: "全部",
    ShowStatus.MERGED: "仅合并目录",
    ShowStatus.ERRORS: "仅异常",
}


class EntryKind(StrEnum):
    """待迁移条目的文件系统类型。"""

    DIR = "dir"
    FILE = "file"
    SYMLINK = "symlink"


class ConflictKind(StrEnum):
    """扫描阶段检测到的冲突类别。"""

    DUPLICATE_SOURCE = "duplicate_source"
    TARGET_EXISTS = "target_exists"
    TARGET_PARENT_CONFLICT = "target_parent_conflict"
    PATH_OVERLAP = "path_overlap"
    SHALLOW_GIT_REPO = "shallow_git_repo"


CONFLICT_LABELS: dict[ConflictKind, str] = {
    ConflictKind.DUPLICATE_SOURCE: "多源重名冲突",
    ConflictKind.TARGET_EXISTS: "目标已存在",
    ConflictKind.TARGET_PARENT_CONFLICT: "目标父路径冲突",
    ConflictKind.PATH_OVERLAP: "迁移路径重叠",
    ConflictKind.SHALLOW_GIT_REPO: "浅层 Git 仓库",
}

ENTRY_KIND_LABELS: dict[EntryKind, str] = {
    EntryKind.DIR: "目录",
    EntryKind.FILE: "文件",
    EntryKind.SYMLINK: "软链接",
}
