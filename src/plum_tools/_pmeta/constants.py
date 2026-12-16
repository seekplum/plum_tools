"""pmeta 常量与枚举定义。"""

from __future__ import annotations

from enum import IntEnum, StrEnum


class ExitCode(IntEnum):
    """pmeta 退出码约定。"""

    SUCCESS = 0
    FAILURE = 1
    CANCELLED = 130


class Command(StrEnum):
    """pmeta 支持的顶层子命令。"""

    WORKSPACE = "workspace"
    REMOVE = "remove"
    VSCODE_SETTINGS = "vscode-settings"
    LINK_ENV = "link-env"
    HOOK = "hook"


class HookAction(StrEnum):
    """pmeta hook 子命令支持的动作。"""

    POST_CREATE = "post-create"


META_YAML_NAME = ".meta.yaml"
WORKSPACE_FILE_NAME = "current.code-workspace"
DEFAULT_EDITOR = "code"

# 根目录默认保留在 VS Code 侧边栏展示的元文件/目录
KEEP_ROOT_ENTRIES: tuple[str, ...] = (
    ".gitignore",
    ".meta.yaml",
    "AGENTS.md",
    ".meta",
    ".vscode",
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
