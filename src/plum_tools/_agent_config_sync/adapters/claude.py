"""Claude Code 配置适配器。"""

from __future__ import annotations

import json
from typing import Any

from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    active_mcp_servers,
    all_urls,
    dedupe,
    exact_allow_commands,
    render_template_mock,
    replace_json_property,
    resolve_commands,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

SETTINGS_TARGET = AgentConfigTarget.CLAUDE_SETTINGS
CLAUDE_JSON_TARGET = AgentConfigTarget.CLAUDE_JSON


def _to_claude_path(path: str) -> str:
    """将统一目录/文件路径转换为 Claude Read/Write glob 语法。"""
    if path.endswith("/"):
        return f"{path}**" if path.startswith("/tmp") else f"/{path}**"
    return f"/{path}"


def _build_bash_allow(allow: list[str], glob_allow: list[str], exact_cmds: set[str]) -> list[str]:
    items: list[str] = []
    for cmd in allow:
        if cmd in exact_cmds:
            items.extend([f"Bash({cmd})", f"Bash({cmd} *)"])
        elif "&&" in cmd:
            items.append(f"Bash({cmd})")
        else:
            items.append(f"Bash({cmd} *)")
    items.extend(f"Bash({pattern})" for pattern in glob_allow)
    return items


def _build_mcp_allow(mcp_perms: dict[str, list[str]]) -> list[str]:
    items: list[str] = []
    for server, tools in mcp_perms.items():
        for tool in tools:
            if server == "context7":
                items.append(f"mcp__plugin_context7-plugin_context7__{tool}")
                items.append(f"mcp__context7__{tool}")
            elif server == "mcp-search":
                items.append(f"mcp__plugin_claude-mem_mcp-search__{tool}")
            else:
                items.append(f"mcp__{server}__{tool}")
    return items


def _build_permissions(config: dict[str, Any]) -> dict[str, Any]:
    deny, ask, allow, glob_allow = resolve_commands(config)
    paths = config.get("paths", {})
    allow_list = _build_bash_allow(allow, glob_allow, exact_allow_commands(config))

    for skill in config.get("skills", []):
        allow_list.extend([f"Skill({skill})", f"Skill({skill}:*)"])

    for p in paths.get("read", []):
        allow_list.append(f"Read({_to_claude_path(p)})")
        if p == "/tmp/":
            allow_list.append("Read(//tmp/**)")

    for p in paths.get("write", []):
        allow_list.append(f"Write({_to_claude_path(p)})")
        if p == "/tmp/":
            allow_list.append("Write(//tmp/**)")

    allow_list.extend(_build_mcp_allow(config.get("mcp_permissions", {})))
    allow_list.extend(f"WebFetch(domain:{domain})" for domain in all_urls(config))
    allow_list.append("WebSearch")

    return {
        "additionalDirectories": dedupe(list(paths.get("additional_directories", []))),
        "allow": dedupe(allow_list),
        "ask": dedupe([f"Bash({cmd} *)" for cmd in ask]),
        "deny": dedupe([f"Bash({cmd} *)" for cmd in deny]),
    }


def _build_mcp_servers(config: dict[str, Any]) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for name, spec in active_mcp_servers(config, "claude").items():
        entry: dict[str, Any] = {
            "type": "stdio",
            "command": spec["command"],
            "args": list(spec.get("args", [])),
        }
        if spec.get("env"):
            entry["env"] = dict(spec["env"])
        servers[name] = entry
    return servers


def _strip_bash_entries(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if not (item.startswith("Bash(") and item.endswith(")")):
            continue
        inner = item[5:-1]
        cmd = inner[:-2] if inner.endswith(" *") else inner
        if not any(tok in cmd for tok in ("*", '"', "|", "<<", "$?")):
            out.append(cmd)
    return dedupe(out)


class ClaudeAdapter(AgentAdapter):
    """Claude Code 配置适配器。"""

    name = AgentName.CLAUDE
    targets = (SETTINGS_TARGET, CLAUDE_JSON_TARGET)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []

        settings_path = resolver.resolve(SETTINGS_TARGET)
        raw_settings = settings_path.read_text(encoding="utf-8") if settings_path.exists() else "{}\n"
        new_settings = replace_json_property(raw_settings, "permissions", _build_permissions(config))
        if write_or_diff(settings_path, new_settings, dry_run, resolver.root):
            changed.append(resolver.display_path(settings_path))

        claude_json_path = resolver.resolve(CLAUDE_JSON_TARGET)
        raw_claude = claude_json_path.read_text(encoding="utf-8") if claude_json_path.exists() else "{}\n"
        new_claude = replace_json_property(raw_claude, "mcpServers", _build_mcp_servers(config))
        if write_or_diff(claude_json_path, new_claude, dry_run, resolver.root):
            changed.append(resolver.display_path(claude_json_path))

        return changed

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        settings_path = resolver.resolve(SETTINGS_TARGET)
        if not settings_path.exists():
            return {}
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        perms = settings.get("permissions", {})
        urls = [
            x[len("WebFetch(domain:") : -1]
            for x in perms.get("allow", [])
            if x.startswith("WebFetch(domain:") and x.endswith(")")
        ]
        return {
            "commands": {
                "deny": _strip_bash_entries(perms.get("deny", [])),
                "ask": _strip_bash_entries(perms.get("ask", [])),
                "allow": _strip_bash_entries(perms.get("allow", [])),
            },
            # WebFetch 只能表达域名并集，交由 merge 侧按既有分类处理，避免 execute 域名被升格为 read。
            "urls": {"any": dedupe(urls)},
        }

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        settings_path = resolver.resolve(SETTINGS_TARGET)
        claude_json_path = resolver.resolve(CLAUDE_JSON_TARGET)

        if not settings_path.exists():
            errors.append(f"{resolver.display_path(settings_path)}: 文件不存在")
        else:
            try:
                settings = json.loads(render_template_mock(settings_path.read_text(encoding="utf-8")))
                perms = settings.get("permissions", {})
                for key in ("allow", "ask", "deny"):
                    arr = perms.get(key, [])
                    if isinstance(arr, list) and len(arr) != len(set(arr)):
                        errors.append(f"{resolver.display_path(settings_path)}: permissions.{key} 存在重复项")
            except Exception as exc:
                errors.append(f"{resolver.display_path(settings_path)}: JSON 解析失败: {exc}")

        if not claude_json_path.exists():
            errors.append(f"{resolver.display_path(claude_json_path)}: 文件不存在")
        else:
            try:
                claude_json = json.loads(render_template_mock(claude_json_path.read_text(encoding="utf-8")))
                actual_mcp = set(claude_json.get("mcpServers", {}).keys())
                missing = set(active_mcp_servers(config, "claude").keys()) - actual_mcp
                if missing:
                    errors.append(f"{resolver.display_path(claude_json_path)}: 缺少 MCP Server: {sorted(missing)}")
            except Exception as exc:
                errors.append(f"{resolver.display_path(claude_json_path)}: JSON 解析失败: {exc}")

        return errors
