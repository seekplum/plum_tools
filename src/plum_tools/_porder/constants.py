"""porder 常量、退出码与受支持配置文件格式定义。"""

from __future__ import annotations

from enum import IntEnum

from plum_tools.utils.compat import StrEnum


class ExitCode(IntEnum):
    """CLI 退出码。"""

    SUCCESS = 0
    CHANGED = 1
    FAILURE = 2


class ConfigFormat(StrEnum):
    """受支持的配置文件格式。"""

    JSON = "json"
    JSONL = "jsonl"
    TOML = "toml"
    YAML = "yaml"
    INI = "ini"
    ENV = "env"


class FileStatus(StrEnum):
    """单文件处理状态。"""

    UPDATED = "updated"
    WOULD_UPDATE = "would_update"
    UNCHANGED = "unchanged"
    SKIPPED = "skipped"
    ERROR = "error"


# 识别真实配置格式前自动剥离的模板/备份后缀（按小写匹配）
STRIPPABLE_SUFFIXES: tuple[str, ...] = (
    ".tmpl",
    ".template",
    ".j2",
    ".jinja",
    ".jinja2",
    ".example",
    ".sample",
    ".dist",
    ".default",
    ".bak",
    ".backup",
    ".orig",
)

EXTENSION_FORMAT_MAP: dict[str, ConfigFormat] = {
    ".json": ConfigFormat.JSON,
    ".jsonc": ConfigFormat.JSON,
    ".jsonl": ConfigFormat.JSONL,
    ".toml": ConfigFormat.TOML,
    ".yaml": ConfigFormat.YAML,
    ".yml": ConfigFormat.YAML,
    ".ini": ConfigFormat.INI,
    ".cfg": ConfigFormat.INI,
    ".conf": ConfigFormat.INI,
    ".cnf": ConfigFormat.INI,
    ".gitconfig": ConfigFormat.INI,
    ".env": ConfigFormat.ENV,
    ".properties": ConfigFormat.ENV,
}

# 特殊无后缀或 chezmoi 风格前缀文件名映射
SPECIAL_NAME_FORMAT_MAP: dict[str, ConfigFormat] = {
    "gitconfig": ConfigFormat.INI,
    ".gitconfig": ConfigFormat.INI,
    "dot_gitconfig": ConfigFormat.INI,
    ".env": ConfigFormat.ENV,
    "dot_env": ConfigFormat.ENV,
}

DEFAULT_JSON_INDENT = 2
