"""pide_recent 的常量、应用枚举与存储键定义。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum

RECENT_STORAGE_KEY = "history.recentlyOpenedPathsList"
TRUST_STORAGE_KEY = "content.trust.model.key"
SQLITE_TARGET_KEYS: tuple[str, ...] = (RECENT_STORAGE_KEY, TRUST_STORAGE_KEY)
BACKUP_SUFFIX = ".migrate.bak"
DEFAULT_PLAN_FILENAME = ".pide-recent-plan.json"
PLAN_VERSION = 1
CONFIRM_WORD = "APPLY"

# 文本文件扫描上限（20 MiB），避免误读超大日志或二进制文件。
MAX_TEXT_FILE_BYTES = 20 * 1024 * 1024

# 明确跳过的二进制/数据库/媒体后缀（SQLite 由专门的 SQL 处理器处理）。
BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pb",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".vscdb",
        ".db-wal",
        ".db-shm",
        ".sqlite-wal",
        ".sqlite-shm",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".mp3",
        ".mp4",
        ".wav",
        ".mov",
        ".avi",
        ".mkv",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
        ".dat",
        ".node",
        ".wasm",
    }
)

SQLITE_EXTENSIONS: frozenset[str] = frozenset({".sqlite", ".sqlite3", ".db"})

SKIP_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        "Cache",
        "CachedData",
        "GPUCache",
        "sandbox",
    }
)


class Command(StrEnum):
    """pide_recent 支持的显式子命令。"""

    SCAN = "scan"
    SHOW = "show"
    RUN = "run"


class ExitCode(IntEnum):
    """CLI 退出码。"""

    SUCCESS = 0
    FAILURE = 1
    USAGE = 2


class AppName(StrEnum):
    """支持替换路径记录的 IDE 与 AI 工具。"""

    VSCODE = "vscode"
    VSCODE_INSIDERS = "vscode-insiders"
    CURSOR = "cursor"
    CLAUDE = "claude"
    CODEX = "codex"
    ANTIGRAVITY = "antigravity"
    ATUIN = "atuin"
    ALL = "all"


@dataclass(frozen=True)
class AppSpec:
    """单个 IDE 的目录布局与进程检测特征。"""

    name: AppName
    display_name: str
    data_dir_name: str
    shared_dir_names: tuple[str, ...]
    home_dot_dirs: tuple[str, ...]
    macos_process_pattern: str
    linux_process_pattern: str


IDE_SPECS: dict[AppName, AppSpec] = {
    AppName.VSCODE: AppSpec(
        name=AppName.VSCODE,
        display_name="VS Code",
        data_dir_name="Code",
        shared_dir_names=("Code", "Visual Studio Code", "Code - Shared"),
        home_dot_dirs=(".vscode-shared", ".vscode"),
        macos_process_pattern="Visual Studio Code.app/Contents/MacOS/Electron",
        linux_process_pattern="/usr/share/code/code",
    ),
    AppName.VSCODE_INSIDERS: AppSpec(
        name=AppName.VSCODE_INSIDERS,
        display_name="VS Code Insiders",
        data_dir_name="Code - Insiders",
        shared_dir_names=("Code - Insiders", "Visual Studio Code - Insiders"),
        home_dot_dirs=(".vscode-insiders-shared", ".vscode-insiders"),
        macos_process_pattern="Visual Studio Code - Insiders.app/Contents/MacOS/Electron",
        linux_process_pattern="/usr/share/code-insiders/code-insiders",
    ),
    AppName.CURSOR: AppSpec(
        name=AppName.CURSOR,
        display_name="Cursor",
        data_dir_name="Cursor",
        shared_dir_names=("Cursor",),
        home_dot_dirs=(".cursor-shared", ".cursor"),
        macos_process_pattern="Cursor.app/Contents/MacOS/Cursor",
        linux_process_pattern="/cursor",
    ),
}

# 保留旧别名以兼容外部引用。
APP_SPECS = IDE_SPECS

APP_DISPLAY_NAMES: dict[AppName, str] = {
    AppName.VSCODE: "VS Code",
    AppName.VSCODE_INSIDERS: "VS Code Insiders",
    AppName.CURSOR: "Cursor",
    AppName.CLAUDE: "Claude Code",
    AppName.CODEX: "Codex",
    AppName.ANTIGRAVITY: "Antigravity",
    AppName.ATUIN: "Atuin",
}

CONCRETE_APPS: tuple[AppName, ...] = (
    AppName.VSCODE,
    AppName.VSCODE_INSIDERS,
    AppName.CURSOR,
    AppName.CLAUDE,
    AppName.CODEX,
    AppName.ANTIGRAVITY,
    AppName.ATUIN,
)

AGENT_APPS: frozenset[AppName] = frozenset({AppName.CLAUDE, AppName.CODEX, AppName.ANTIGRAVITY})
