"""pmeta 常量与枚举定义。"""

from __future__ import annotations

from enum import IntEnum, StrEnum
from pathlib import Path

from plum_tools.utils.enums import DocStrEnum


class ExitCode(IntEnum):
    """pmeta 退出码约定。"""

    SUCCESS = 0
    FAILURE = 1
    CANCELLED = 130


class Command(StrEnum):
    """pmeta 支持的顶层子命令。"""

    WORKSPACE = "workspace"
    REMOVE = "remove"
    SYNC = "sync"
    LINK_ENV = "link-env"
    HOOK = "hook"


class HookAction(StrEnum):
    """pmeta hook 子命令支持的动作。"""

    POST_CREATE = "post-create"


class WorkspaceMode(StrEnum):
    """pmeta 的 worktree 来源模式。"""

    AUTO = "auto"
    META = "meta"
    GIT = "git"


class BranchAction(DocStrEnum):
    """删除 worktree 集后主仓库分支的处理结果及中文说明。"""

    DELETED = "deleted", "已删除"
    PREVIEW = "preview", "预览将删除"
    ABSENT = "absent", "主仓库已无该分支"
    SKIPPED = "skipped", "跳过"
    FAILED = "failed", "删除失败"


META_YAML_NAME = ".meta.yaml"
IGNORE_FILE_NAME = ".ignore"
GITIGNORE_FILE_NAME = ".gitignore"
WORKSPACE_FILE_NAME = "current.code-workspace"
# 无 .meta.yaml 的普通 Git 仓库回退模式下，workspace 文件的保存目录
FALLBACK_WORKSPACE_DIR = Path.home() / ".cache" / "meta-worktrees"
DEFAULT_EDITOR = "code"

# worktree 内嵌套 Git 仓库扫描：最大深度与跳过的目录（隐藏目录、依赖与构建产物）
NESTED_REPO_MAX_DEPTH = 4
# 嵌套仓库数量超过该阈值时回退为 worktree 根目录，避免 workspace 文件包含数百个 folder
NESTED_REPO_FOLDER_LIMIT = 30
NESTED_REPO_SKIP_DIRS = frozenset(
    {
        "node_modules",
        "vendor",
        "dist",
        "build",
        "target",
        "__pycache__",
        ".venv",
        "venv",
    }
)

# 根目录默认保留在 VS Code 侧边栏展示的元文件/目录
KEEP_ROOT_ENTRIES: tuple[str, ...] = (
    ".gitignore",
    ".ignore",
    ".meta.yaml",
    "AGENTS.md",
    ".meta",
    ".vscode",
)

# meta 工作区根目录固定放行的元数据路径（供 .gitignore 与 .ignore 共用）
META_METADATA_ALLOW_ENTRIES: tuple[str, ...] = (
    ".gitignore",
    ".ignore",
    ".meta.yaml",
    "AGENTS.md",
    ".meta/",
    ".meta/**",
)

# .meta/ 目录下需要排除的缓存与本地临时文件
META_CACHE_EXCLUDE_ENTRIES: tuple[str, ...] = (
    ".meta/**/.DS_Store",
    ".meta/**/__pycache__/",
    ".meta/**/*.pyc",
    ".meta/**/*.local",
)

DEFAULT_SEARCH_EXCLUDE: dict[str, bool] = {
    "**/.git": True,
    "**/.venv": True,
    "**/venv": True,
    "**/node_modules": True,
    "**/__pycache__": True,
    "**/.pytest_cache": True,
    "**/.mypy_cache": True,
    "**/.ruff_cache": True,
    "**/dist": True,
    "**/build": True,
    "**/.next": True,
    "**/.nuxt": True,
    "**/coverage": True,
    "**/*.pyc": True,
}

# 需要自动软链到 worktree 的本地环境文件/目录（支持 shell 通配符）
DEFAULT_LINK_CANDIDATES: tuple[str, ...] = (
    ".venv",
    ".env",
    ".env.*",
    ".envrc",
    "env.sh",
    "env.*.sh",
    "node_modules",
)
