"""发现所选客户端的技能、规则及 MCP 配置。"""

from __future__ import annotations

import json
import os
from pathlib import Path

from plum_tools._agent_usage.models import (
    AUXILIARY_SKILL_DIRS,
    EXTRA_SKILL_DIRS,
    RULE_BASENAMES,
    RULE_FILES,
    RULE_ROOTS,
    SHARED_SKILLS_DIR,
    SKILL_DIRS,
    SKILLS_ARCHIVE_DIR,
    Client,
    Kind,
    SkillStatus,
    record,
)
from plum_tools.utils.compat import tomllib

# 跳过无技能意义的元数据或系统内置目录。
_SKIP_SKILL_NAMES = {".DS_Store", ".system", "_shared"}
# 全局托管技能目录前缀，用于区分全局技能与项目级技能。
_GLOBAL_SKILL_ROOTS = (
    SHARED_SKILLS_DIR,
    SKILLS_ARCHIVE_DIR,
    *SKILL_DIRS.values(),
    *(rel for dirs in EXTRA_SKILL_DIRS.values() for rel, _ in dirs),
    *(rel for rel, _ in AUXILIARY_SKILL_DIRS),
    ".meta/skills",
    ".local/share/ego/ego-skills",
    ".gemini/antigravity/builtin/skills",
    ".gemini/antigravity-cli/builtin/skills",
)


def claude_mcp_names(path: Path) -> set[str]:
    """合并 Claude 全局和项目级 MCP 配置名称。"""
    with path.open(encoding="utf-8") as stream:
        config = json.load(stream)
    names = set(config.get("mcpServers", {}))
    for project in config.get("projects", {}).values():
        if isinstance(project, dict):
            names.update(project.get("mcpServers", {}))
    return names


def opencode_mcp_names(home: Path) -> tuple[set[str], bool]:
    """读取可直接解析的 OpenCode JSON 配置，返回名称和解析状态。"""
    for relative in (
        ".config/opencode/opencode.json",
        ".config/opencode/opencode.jsonc",
    ):
        path = home / relative
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                config = json.load(stream)
        except (OSError, ValueError):
            return set(), False
        mcp = config.get("mcp", {}) if isinstance(config, dict) else {}
        if not isinstance(mcp, dict):
            return set(), True
        servers = mcp.get("servers", mcp)
        return set(servers) if isinstance(servers, dict) else set(), True
    return set(), False


def antigravity_mcp_names(path: Path) -> set[str]:
    """读取 Antigravity MCP 配置中的服务名称。"""
    with path.open(encoding="utf-8") as stream:
        config = json.load(stream)
    servers = config.get("mcpServers", {}) if isinstance(config, dict) else {}
    return set(servers) if isinstance(servers, dict) else set()


def devin_mcp_names(home: Path) -> set[str]:
    """读取 Devin 独立 mcp_config.json 与旧版 config.json 内嵌 mcpServers 的服务名称。"""
    names: set[str] = set()
    for relative in (".config/devin/mcp_config.json", ".config/devin/config.json"):
        path = home / relative
        if not path.is_file():
            continue
        try:
            with path.open(encoding="utf-8") as stream:
                config = json.load(stream)
        except (OSError, ValueError):
            continue
        servers = config.get("mcpServers", {}) if isinstance(config, dict) else {}
        if isinstance(servers, dict):
            names.update(servers)
    return names


def _inventory_antigravity_mcp(home: Path, records: dict) -> list[str]:
    """读取 Antigravity 全局及插件 MCP 配置。"""
    missing: list[str] = []
    ag_config = home / ".gemini/config/mcp_config.json"
    names: set[str] = set()
    if ag_config.is_file():
        names.update(antigravity_mcp_names(ag_config))
    else:
        missing.append(".gemini/config/mcp_config.json")
    plugins_dir = home / ".gemini/config/plugins"
    if plugins_dir.is_dir():
        for plugin_mcp in plugins_dir.glob("*/mcp_config.json"):
            if plugin_mcp.is_file():
                names.update(antigravity_mcp_names(plugin_mcp))
    for name in names:
        record(records, Kind.MCP, name)["configured_clients"].append(Client.ANTIGRAVITY)
    return missing


def _add_skill_entry(
    row: dict,
    path: str,
    source: str,
    state: SkillStatus,
    target: str | None = None,
    nested: bool = False,
) -> None:
    """去重追加单条技能入口状态。"""
    entry = {"path": path, "source": source, "state": state, "target": target, "nested": nested}
    if entry not in row["entries"]:
        row["entries"].append(entry)
    if state == SkillStatus.ACTIVE and path not in row["installed_paths"]:
        row["installed_paths"].append(path)


def _read_symlink_target(path: Path) -> str | None:
    """读取软链接指向目标，非软链接或不可读返回 None。"""
    if not path.is_symlink():
        return None
    try:
        return os.readlink(path)
    except OSError:
        return None


def _scan_nested_skills(
    package_dir: Path,
    base_relative: str,
    source: str,
    state: SkillStatus,
    records: dict,
) -> None:
    """扫描嵌套技能包（如 <pkg>/skills/<name>/SKILL.md）下的子技能。"""
    nested_root = package_dir / "skills"
    if not nested_root.is_dir():
        return
    try:
        children = sorted(nested_root.iterdir())
    except OSError:
        return
    for child in children:
        if child.name in _SKIP_SKILL_NAMES:
            continue
        rel_path = f"{base_relative}/{package_dir.name}/skills/{child.name}"
        target = _read_symlink_target(child)
        if child.is_symlink() and not child.exists():
            row = record(records, Kind.SKILL, child.name)
            _add_skill_entry(row, rel_path, source, SkillStatus.BROKEN, target=target, nested=True)
            continue
        if child.is_dir() and (child / "SKILL.md").is_file():
            row = record(records, Kind.SKILL, child.name)
            _add_skill_entry(row, rel_path, source, state, target=target, nested=True)


def _scan_skill_directory(
    directory: Path,
    relative: str,
    source: str,
    state: SkillStatus,
    records: dict,
) -> bool:
    """扫描单个技能目录，识别有效技能、归档技能、嵌套技能与失效软链接。"""
    try:
        if not directory.is_dir():
            return False
        entries = sorted(directory.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.name in _SKIP_SKILL_NAMES:
            continue
        rel_path = f"{relative}/{entry.name}"
        target = _read_symlink_target(entry)
        if entry.is_symlink() and not entry.exists():
            row = record(records, Kind.SKILL, entry.name)
            _add_skill_entry(row, rel_path, source, SkillStatus.BROKEN, target=target)
            continue
        if entry.is_dir() and (entry / "SKILL.md").is_file():
            row = record(records, Kind.SKILL, entry.name)
            _add_skill_entry(row, rel_path, source, state, target=target)
            continue
        if entry.is_dir():
            _scan_nested_skills(entry, relative, source, state, records)
    return True


def is_project_skill_path(home: Path, raw_path: str) -> str | None:
    """判断技能文件路径是否属于项目级或仓库内技能，若是则返回规范路径。"""
    expanded = Path(os.path.expanduser(raw_path))
    if not expanded.is_absolute():
        return None
    normalized = os.path.abspath(expanded)
    home_abs = str(home.absolute())
    try:
        relative = Path(normalized).relative_to(home_abs).as_posix()
    except ValueError:
        return normalized
    if any(relative == root or relative.startswith(root + "/") for root in _GLOBAL_SKILL_ROOTS):
        return None
    return relative


def register_project_skill_path(home: Path, row: dict, raw_path: str | None) -> None:
    """记录在日志中观察到的项目级技能路径，避免误判为已删除。"""
    if not raw_path:
        return
    project_rel = is_project_skill_path(home, raw_path)
    if not project_rel:
        return
    if project_rel not in row["project_paths"]:
        row["project_paths"].append(project_rel)
    candidate = Path(project_rel) if Path(project_rel).is_absolute() else home / project_rel
    if candidate.is_file():
        _add_skill_entry(row, project_rel, "project", SkillStatus.PROJECT)


def finalize_skill_statuses(home: Path, records: dict) -> None:
    """汇总每项技能的最终状态，兼顾有效、断链、归档、项目技能与仅历史记录。"""
    for (kind, _), row in records.items():
        if kind != Kind.SKILL:
            continue
        for path_text in row.get("project_paths", ()):
            candidate = Path(path_text) if Path(path_text).is_absolute() else home / path_text
            if candidate.is_file():
                _add_skill_entry(row, path_text, "project", SkillStatus.PROJECT)
        states = {entry.get("state") for entry in row.get("entries", ())}
        if SkillStatus.ACTIVE in states or row.get("installed_paths"):
            row["status"] = SkillStatus.ACTIVE
        elif SkillStatus.BROKEN in states:
            row["status"] = SkillStatus.BROKEN
        elif SkillStatus.ARCHIVED in states:
            row["status"] = SkillStatus.ARCHIVED
        elif SkillStatus.PROJECT in states:
            row["status"] = SkillStatus.PROJECT
        else:
            row["status"] = SkillStatus.HISTORY_ONLY


def inventory(home: Path, records: dict, clients: tuple[Client, ...]) -> list[str]:
    """读取已安装技能、归档技能、断链入口、规则和当前 MCP 配置名称。"""
    missing = _inventory_skills(home, records, clients)
    missing.extend(_inventory_mcp(home, records, clients))
    _inventory_rules(home, records, clients)
    finalize_skill_statuses(home, records)
    return missing


def _inventory_skills(home: Path, records: dict, clients: tuple[Client, ...]) -> list[str]:
    """读取共享、客户端与归档技能目录，并返回缺失的必需来源。"""
    missing: list[str] = []
    required_dirs: list[tuple[str, str]] = [(SHARED_SKILLS_DIR, "shared")]
    required_dirs.extend((SKILL_DIRS[client], str(client)) for client in clients)
    for relative, source in required_dirs:
        found = _scan_skill_directory(home / relative, relative, source, SkillStatus.ACTIVE, records)
        if not found and relative != SKILL_DIRS[Client.OPENCODE]:
            missing.append(relative)

    for client in clients:
        for relative, source in EXTRA_SKILL_DIRS.get(client, ()):
            _scan_skill_directory(home / relative, relative, source, SkillStatus.ACTIVE, records)
    for relative, source in AUXILIARY_SKILL_DIRS:
        _scan_skill_directory(home / relative, relative, source, SkillStatus.ACTIVE, records)
    _scan_skill_directory(home / SKILLS_ARCHIVE_DIR, SKILLS_ARCHIVE_DIR, "archive", SkillStatus.ARCHIVED, records)
    return missing


def _inventory_mcp(home: Path, records: dict, clients: tuple[Client, ...]) -> list[str]:
    """合并所选客户端的 MCP 配置，返回缺失配置路径。"""
    missing = []
    if Client.CODEX in clients:
        codex_config = home / ".codex/config.toml"
        if codex_config.is_file():
            with codex_config.open("rb") as stream:
                config = tomllib.load(stream)
            for name in config.get("mcp_servers", {}):
                record(records, Kind.MCP, name)["configured_clients"].append(Client.CODEX)
        else:
            missing.append(".codex/config.toml")

    if Client.CLAUDE in clients:
        claude_config = home / ".claude.json"
        if claude_config.is_file():
            for name in claude_mcp_names(claude_config):
                record(records, Kind.MCP, name)["configured_clients"].append(Client.CLAUDE)
        else:
            missing.append(".claude.json")

    if Client.OPENCODE in clients:
        opencode_names, _ = opencode_mcp_names(home)
        for name in opencode_names:
            record(records, Kind.MCP, name)["configured_clients"].append(Client.OPENCODE)

    if Client.ANTIGRAVITY in clients:
        missing.extend(_inventory_antigravity_mcp(home, records))

    if Client.DEVIN in clients:
        missing.extend(_inventory_devin_mcp(home, records))

    return missing


def _inventory_devin_mcp(home: Path, records: dict) -> list[str]:
    """读取 Devin 独立与旧版内嵌 MCP 配置。"""
    if not any(
        (home / relative).is_file() for relative in (".config/devin/mcp_config.json", ".config/devin/config.json")
    ):
        return [".config/devin/mcp_config.json"]
    for name in devin_mcp_names(home):
        record(records, Kind.MCP, name)["configured_clients"].append(Client.DEVIN)
    return []


def _inventory_rules(home: Path, records: dict, clients: tuple[Client, ...]) -> None:
    """读取所选客户端的已知规则文件，避免遍历整个用户目录。"""
    for client in clients:
        rule_root = RULE_ROOTS.get(client)
        root = home / rule_root if rule_root else None
        if root and root.is_dir():
            for path in root.rglob("*"):
                if path.is_file() and path.suffix in (".md", ".rules"):
                    record(records, Kind.RULE, path.relative_to(home).as_posix())
    for relative in (".agents/AGENTS.md", *(path for client in clients for path in RULE_FILES[client])):
        if (home / relative).is_file():
            record(records, Kind.RULE, relative)


def rule_name(home: Path, value: object) -> str | None:
    """仅接受已知规则目录中的实际文件，返回相对用户目录的名称。"""
    if not isinstance(value, str) or not value:
        return None
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        return None
    try:
        relative = Path(os.path.abspath(path)).relative_to(home.absolute()).as_posix()
    except ValueError:
        return None
    if path.name in RULE_BASENAMES:
        return relative
    if any(relative.startswith(root + "/") for root in RULE_ROOTS.values()):
        return relative if path.suffix in (".md", ".rules") else None
    return None
