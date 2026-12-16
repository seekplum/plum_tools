"""OpenCode 配置适配器（局部替换，保留 JSONC 注释与无关字段）。"""

from __future__ import annotations

import json
from typing import Any

from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    active_mcp_servers,
    dedupe,
    exact_allow_commands,
    render_template_mock,
    replace_json_property,
    resolve_commands,
    strip_jsonc,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

OPENCODE_TARGET = AgentConfigTarget.OPENCODE_CONFIG


def _to_opencode_path(path: str) -> str:
    """将统一目录/文件路径转换为 OpenCode glob 语法，不依赖任何特定模板变量名。"""
    return f"{path}**" if path.endswith("/") else path


def _build_mcp(config: dict[str, Any]) -> dict[str, Any]:
    mcp: dict[str, Any] = {}
    for name, spec in active_mcp_servers(config, "opencode").items():
        entry: dict[str, Any] = {
            "type": "local",
            "command": [spec["command"], *spec.get("args", [])],
        }
        if spec.get("env"):
            entry["environment"] = dict(spec["env"])
        entry["enabled"] = True
        mcp[name] = entry
    return mcp


def _build_bash_map(config: dict[str, Any]) -> dict[str, str]:
    deny, ask, allow, glob_allow = resolve_commands(config)
    exact_cmds = exact_allow_commands(config)
    bash: dict[str, str] = {"*": "ask"}
    for cmd in allow:
        if cmd in exact_cmds:
            bash[cmd] = "allow"
            bash[f"{cmd} *"] = "allow"
        elif "&&" in cmd:
            bash[cmd] = "allow"
        else:
            bash[f"{cmd} *"] = "allow"

    for pattern in glob_allow:
        bash[pattern] = "allow"
    for cmd in ask:
        bash[f"{cmd} *"] = "ask"
    for cmd in deny:
        bash[f"{cmd} *"] = "deny"
    return bash


def _build_permission(config: dict[str, Any]) -> dict[str, Any]:
    paths = config.get("paths", {})
    read_map: dict[str, str] = {"*": "allow"}
    for p in paths.get("read", []):
        read_map[_to_opencode_path(p)] = "allow"
    read_map["*.env"] = "deny"
    read_map["*.env.*"] = "deny"
    read_map["*.env.example"] = "allow"

    edit_map = {_to_opencode_path(p): "allow" for p in paths.get("write", [])}
    ext_map = {
        _to_opencode_path(p): "allow" for p in dedupe(list(paths.get("read", [])) + list(paths.get("write", [])))
    }

    perm: dict[str, Any] = {
        "bash": _build_bash_map(config),
        "read": read_map,
        "edit": edit_map,
        "external_directory": ext_map,
        "skill": {s: "allow" for s in config.get("skills", [])},
        "webfetch": "allow",
        "websearch": "allow",
    }

    for server, tools in config.get("mcp_permissions", {}).items():
        for tool in tools:
            if server == "context7":
                perm[f"mcp__plugin_context7-plugin_context7__{tool}"] = "allow"
                perm[f"mcp__context7__{tool}"] = "allow"
            elif server == "mcp-search":
                perm[f"mcp__plugin_claude-mem_mcp-search__{tool}"] = "allow"
                perm[f"mcp__mcp-search__{tool}"] = "allow"
            else:
                perm[f"mcp__{server}__{tool}"] = "allow"

    return perm


class OpenCodeAdapter(AgentAdapter):
    """OpenCode 配置适配器。"""

    name = AgentName.OPENCODE
    targets = (OPENCODE_TARGET,)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        path = resolver.resolve(OPENCODE_TARGET)
        raw = (
            path.read_text(encoding="utf-8")
            if path.exists()
            else '{\n  "$schema": "https://opencode.ai/config.json"\n}\n'
        )
        updated = replace_json_property(raw, "mcp", _build_mcp(config))
        updated = replace_json_property(updated, "permission", _build_permission(config))
        return [resolver.display_path(path)] if write_or_diff(path, updated, dry_run, resolver.root) else []

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        path = resolver.resolve(OPENCODE_TARGET)
        if not path.exists():
            return {}
        data = json.loads(strip_jsonc(path.read_text(encoding="utf-8")))
        bash = data.get("permission", {}).get("bash", {})
        cmds: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
        for pattern, decision in bash.items():
            if pattern == "*" or decision not in cmds:
                continue
            cmd = pattern[:-2] if pattern.endswith(" *") else pattern
            if not cmd.startswith("~/") and not any(tok in cmd for tok in ("*", '"', "|", "<<", "$?")):
                cmds[decision].append(cmd)
        return {"commands": {k: dedupe(v) for k, v in cmds.items()}}

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        path = resolver.resolve(OPENCODE_TARGET)
        if not path.exists():
            return [f"{resolver.display_path(path)}: 文件不存在"]
        try:
            data = json.loads(strip_jsonc(render_template_mock(path.read_text(encoding="utf-8"))))
        except Exception as exc:
            return [f"{resolver.display_path(path)}: JSONC 解析失败: {exc}"]

        missing = set(active_mcp_servers(config, "opencode").keys()) - set(data.get("mcp", {}).keys())
        return [f"{resolver.display_path(path)}: 缺少 MCP Server: {sorted(missing)}"] if missing else []
