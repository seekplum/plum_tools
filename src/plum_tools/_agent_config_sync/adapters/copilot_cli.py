"""GitHub Copilot CLI 配置适配器（同时维护 VS Code 共用的 ~/.copilot/mcp-config.json）。"""

from __future__ import annotations

import json
from typing import Any

from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    active_mcp_servers,
    all_urls,
    render_template_mock,
    replace_json_property,
    strip_jsonc,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

MCP_TARGET = AgentConfigTarget.COPILOT_CLI_MCP
SETTINGS_TARGET = AgentConfigTarget.COPILOT_CLI_SETTINGS

_GALLERY_CONTEXT7_KEY = "io.github.upstash/context7"


def _build_copilot_mcp_servers(existing: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """保留用户自定义 MCP Server 与 gallery 版 context7，同步更新统一配置中的通用 Server。"""
    existing_servers = existing.get("mcpServers", {})
    servers: dict[str, Any] = dict(existing_servers) if isinstance(existing_servers, dict) else {}
    has_gallery_context7 = _GALLERY_CONTEXT7_KEY in servers

    for name, spec in active_mcp_servers(config, "copilot_cli").items():
        if name == "context7" and has_gallery_context7:
            continue
        entry: dict[str, Any] = {
            "type": "stdio",
            "command": spec["command"],
            "args": list(spec.get("args", [])),
        }
        if spec.get("env"):
            entry["env"] = dict(spec["env"])
        entry["tools"] = ["*"]
        servers[name] = entry

    return servers


class CopilotCLIAdapter(AgentAdapter):
    """GitHub Copilot CLI 配置适配器。"""

    name = AgentName.COPILOT_CLI
    targets = (MCP_TARGET, SETTINGS_TARGET)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []

        mcp_path = resolver.resolve(MCP_TARGET)
        raw_mcp = mcp_path.read_text(encoding="utf-8") if mcp_path.exists() else "{}\n"
        existing_mcp = json.loads(strip_jsonc(raw_mcp)) if raw_mcp.strip() else {}
        servers = _build_copilot_mcp_servers(existing_mcp, config)
        new_mcp = replace_json_property(raw_mcp, "mcpServers", servers)
        if write_or_diff(mcp_path, new_mcp, dry_run, resolver.root):
            changed.append(resolver.display_path(mcp_path))

        settings_path = resolver.resolve(SETTINGS_TARGET)
        raw_settings = settings_path.read_text(encoding="utf-8") if settings_path.exists() else "{}\n"
        new_settings = replace_json_property(raw_settings, "allowedUrls", all_urls(config))
        if write_or_diff(settings_path, new_settings, dry_run, resolver.root):
            changed.append(resolver.display_path(settings_path))

        return changed

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        settings_path = resolver.resolve(SETTINGS_TARGET)
        if not settings_path.exists():
            return {}
        urls = json.loads(settings_path.read_text(encoding="utf-8")).get("allowedUrls", [])
        # allowedUrls 只能表达域名并集，交由 merge 侧按既有分类处理。
        return {"urls": {"any": urls}}

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        mcp_path = resolver.resolve(MCP_TARGET)
        settings_path = resolver.resolve(SETTINGS_TARGET)

        for path in (mcp_path, settings_path):
            if not path.exists():
                errors.append(f"{resolver.display_path(path)}: 文件不存在")
                continue
            try:
                json.loads(render_template_mock(path.read_text(encoding="utf-8")))
            except Exception as exc:
                errors.append(f"{resolver.display_path(path)}: JSON 解析失败: {exc}")

        if errors:
            return errors

        mcp_data = json.loads(render_template_mock(mcp_path.read_text(encoding="utf-8")))
        servers = set(mcp_data.get("mcpServers", {}).keys())
        expected = set(active_mcp_servers(config, "copilot_cli").keys())
        if _GALLERY_CONTEXT7_KEY in servers:
            expected.discard("context7")
        missing = expected - servers
        return [f"{resolver.display_path(mcp_path)}: 缺少 MCP Server: {sorted(missing)}"] if missing else []
