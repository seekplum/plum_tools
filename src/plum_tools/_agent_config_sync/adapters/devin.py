"""Devin CLI 配置适配器（config.json permissions 与独立 mcp_config.json）。"""

from __future__ import annotations

import json
from typing import Any

from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    active_mcp_servers,
    all_urls,
    dedupe,
    render_template_mock,
    replace_json_property,
    resolve_commands,
    strip_jsonc,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

CONFIG_TARGET = AgentConfigTarget.DEVIN_CONFIG
MCP_TARGET = AgentConfigTarget.DEVIN_MCP_CONFIG

_GLOB_CHARS = frozenset("*?[")


def _to_devin_path(path: str) -> str:
    """将统一目录/文件路径转换为 Devin Read/Write glob；模板路径渲染后为绝对路径。"""
    return f"{path}**" if path.endswith("/") else path


def _exec_rules(commands: list[str], glob_allow: list[str]) -> list[str]:
    """命令映射为 Exec(prefix)；&& 复合命令拆分为子命令，`X *` 通配近似为 Exec(X)。"""
    rules = [f"Exec({part.strip()})" for cmd in commands for part in cmd.split("&&") if part.strip()]
    for pattern in glob_allow:
        if not pattern.endswith(" *"):
            continue
        prefix = pattern[:-2].strip()
        if prefix and not any(ch in prefix for ch in _GLOB_CHARS):
            rules.append(f"Exec({prefix})")
    return rules


def _mcp_allow(mcp_perms: dict[str, list[str]]) -> list[str]:
    return [f"mcp__{server}__{tool}" for server, tools in mcp_perms.items() for tool in tools]


def _build_permissions(config: dict[str, Any]) -> dict[str, list[str]]:
    deny, ask, allow, glob_allow = resolve_commands(config)
    paths = config.get("paths", {})
    allow_rules = _exec_rules(allow, glob_allow)
    allow_rules.extend(f"Read({_to_devin_path(p)})" for p in paths.get("read", []))
    allow_rules.extend(f"Write({_to_devin_path(p)})" for p in paths.get("write", []))
    allow_rules.extend(f"Fetch(domain:{domain})" for domain in all_urls(config))
    allow_rules.extend(_mcp_allow(config.get("mcp_permissions", {})))
    return {
        "allow": dedupe(allow_rules),
        "ask": dedupe(_exec_rules(ask, [])),
        "deny": dedupe(_exec_rules(deny, [])),
    }


def _build_mcp_servers(config: dict[str, Any]) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for name, spec in active_mcp_servers(config, "devin").items():
        if spec.get("url"):
            entry: dict[str, Any] = {"url": spec["url"]}
            if spec.get("headers"):
                entry["headers"] = dict(spec["headers"])
        else:
            entry = {
                "command": spec["command"],
                "args": list(spec.get("args", [])),
            }
            if spec.get("env"):
                entry["env"] = dict(spec["env"])
        servers[name] = entry
    return servers


def _extract_permission_rules(items: object, prefix: str) -> list[str]:
    """从权限规则列表中提取 Exec()/Fetch() 内层表达式。"""
    rules: list[str] = []
    if not isinstance(items, list):
        return rules
    for item in items:
        if isinstance(item, str) and item.startswith(prefix) and item.endswith(")"):
            rules.append(item[len(prefix) : -1])
    return rules


class DevinAdapter(AgentAdapter):
    """Devin CLI 配置适配器。"""

    name = AgentName.DEVIN
    targets = (CONFIG_TARGET, MCP_TARGET)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []

        config_path = resolver.resolve(CONFIG_TARGET)
        raw_config = config_path.read_text(encoding="utf-8") if config_path.exists() else "{}\n"
        new_config = replace_json_property(raw_config, "permissions", _build_permissions(config))
        if write_or_diff(config_path, new_config, dry_run, resolver.root):
            changed.append(resolver.display_path(config_path))

        mcp_path = resolver.resolve(MCP_TARGET)
        raw_mcp = mcp_path.read_text(encoding="utf-8") if mcp_path.exists() else "{}\n"
        new_mcp = replace_json_property(raw_mcp, "mcpServers", _build_mcp_servers(config))
        if write_or_diff(mcp_path, new_mcp, dry_run, resolver.root):
            changed.append(resolver.display_path(mcp_path))

        return changed

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        config_path = resolver.resolve(CONFIG_TARGET)
        if not config_path.exists():
            return {}
        data = json.loads(strip_jsonc(render_template_mock(config_path.read_text(encoding="utf-8"))))
        perms = data.get("permissions", {})
        if not isinstance(perms, dict):
            return {}
        commands: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
        urls: list[str] = []
        for key in ("deny", "ask", "allow"):
            items = perms.get(key)
            commands[key] = _extract_permission_rules(items, "Exec(")
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, str) and item.startswith("Fetch(") and item.endswith(")"):
                    inner = item[len("Fetch(") : -1]
                    urls.append(inner[len("domain:") :] if inner.startswith("domain:") else inner)
        return {
            "commands": {k: dedupe(v) for k, v in commands.items()},
            # Fetch 只能表达域名并集，交由 merge 侧按既有分类处理。
            "urls": {"any": dedupe(urls)},
        }

    def _validate_mcp(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        mcp_path = resolver.resolve(MCP_TARGET)
        label = resolver.display_path(mcp_path)
        if not mcp_path.exists():
            return [f"{label}: 文件不存在"]
        try:
            data = json.loads(strip_jsonc(render_template_mock(mcp_path.read_text(encoding="utf-8"))))
        except Exception as exc:
            return [f"{label}: JSON 解析失败: {exc}"]
        servers = data.get("mcpServers", {})
        if not isinstance(servers, dict):
            return [f"{label}: mcpServers 必须为对象"]

        errors: list[str] = []
        for name, spec in active_mcp_servers(config, "devin").items():
            actual = servers.get(name)
            if actual is None:
                errors.append(f"{label}: 缺少 MCP Server: {name}")
                continue
            if spec.get("url"):
                if actual.get("url") != render_template_mock(str(spec["url"])):
                    errors.append(f"{label}: MCP Server {name} 的 url 与统一配置不一致")
                continue
            expected_args = [render_template_mock(a) for a in spec.get("args", [])]
            if actual.get("command") != render_template_mock(spec["command"]) or actual.get("args") != expected_args:
                errors.append(f"{label}: MCP Server {name} 的 command/args 与统一配置不一致")
            expected_env = {k: render_template_mock(v) for k, v in spec.get("env", {}).items()}
            if (actual.get("env") or {}) != expected_env:
                errors.append(f"{label}: MCP Server {name} 的 env 与统一配置不一致")
        return errors

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        config_path = resolver.resolve(CONFIG_TARGET)
        label = resolver.display_path(config_path)

        if not config_path.exists():
            errors.append(f"{label}: 文件不存在")
        else:
            try:
                data = json.loads(strip_jsonc(render_template_mock(config_path.read_text(encoding="utf-8"))))
            except Exception as exc:
                errors.append(f"{label}: JSON 解析失败: {exc}")
            else:
                perms = data.get("permissions", {})
                for key in ("allow", "ask", "deny"):
                    arr = perms.get(key, []) if isinstance(perms, dict) else []
                    if isinstance(arr, list) and len(arr) != len(set(arr)):
                        errors.append(f"{label}: permissions.{key} 存在重复项")

        errors.extend(self._validate_mcp(resolver, config))
        return errors
