"""pmerge 的常量、枚举与默认配置。"""

from __future__ import annotations

from enum import IntEnum, StrEnum

from plum_tools.utils.enums import DocStrEnum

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


class ShowStatus(DocStrEnum):
    """show 预览的状态筛选模式及展示名称。"""

    ALL = "all", "全部"
    MERGED = "merged", "仅合并目录"
    ERRORS = "errors", "仅异常"


class EntryKind(DocStrEnum):
    """待迁移条目的文件系统类型及展示名称。"""

    DIR = "dir", "目录"
    FILE = "file", "文件"
    SYMLINK = "symlink", "软链接"


class ConflictKind(DocStrEnum):
    """扫描阶段检测到的冲突类别及展示名称。"""

    DUPLICATE_SOURCE = "duplicate_source", "多源重名冲突"
    TARGET_EXISTS = "target_exists", "目标已存在"
    TARGET_PARENT_CONFLICT = "target_parent_conflict", "目标父路径冲突"
    PATH_OVERLAP = "path_overlap", "迁移路径重叠"
    SHALLOW_GIT_REPO = "shallow_git_repo", "浅层 Git 仓库"
