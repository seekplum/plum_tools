"""VS Code Copilot 配置适配器（局部替换，保留注释与精细 URL 规则；MCP 配置由 Copilot 统一维护）。"""

from __future__ import annotations

import json
import re
from typing import Any

from plum_tools._agent_config_sync.base import (
    AgentAdapter,
    PathResolver,
    all_urls,
    dedupe,
    replace_json_property,
    resolve_commands,
    strip_jsonc,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

VSCODE_SETTINGS_TARGET = AgentConfigTarget.VSCODE_SETTINGS


def _build_terminal_auto_approve(existing: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """同步 deny/ask/allow 与正则规则，同时保留用户手写的精细规则（字典值或自定义布尔键）。"""
    deny, ask, allow, _ = resolve_commands(config)
    result: dict[str, Any] = {cmd: False for cmd in deny + ask if "{{" not in cmd}

    for cmd in allow:
        if "{{" not in cmd:
            result[cmd] = True

    for pattern in config.get("commands", {}).get("vscode_regex_allow", []):
        result[pattern] = {"approve": True, "matchCommandLine": True}

    # 用户额外的精细规则（非纯布尔值）保留，避免被统一配置覆盖丢弃。
    for key, val in existing.items():
        if key not in result and not isinstance(val, bool):
            result[key] = val
    return result


def _build_urls_auto_approve(existing: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """保留非简单布尔型的精细 URL 规则（如仅 approveResponse），简单布尔域名以统一配置为准以支持删除。"""
    urls: dict[str, Any] = {key: val for key, val in existing.items() if not isinstance(val, bool)}
    wildcard_domains = set(config.get("urls", {}).get("wildcard_subdomains", []))
    for domain in all_urls(config):
        key = f"https://{domain}"
        # 已有精细规则（字典值）时保持用户设置，不降级为 True。
        if not isinstance(urls.get(key), dict):
            urls[key] = True
        if domain in wildcard_domains:
            wildcard_key = f"https://*.{domain}"
            if not isinstance(urls.get(wildcard_key), dict):
                urls[wildcard_key] = True
    return urls


class VSCodeCopilotAdapter(AgentAdapter):
    """VS Code Copilot 配置适配器。"""

    name = AgentName.VSCODE_COPILOT
    targets = (VSCODE_SETTINGS_TARGET,)
    non_template_targets = frozenset({VSCODE_SETTINGS_TARGET})

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []

        settings_path = resolver.resolve(VSCODE_SETTINGS_TARGET, default_template=False)
        raw = settings_path.read_text(encoding="utf-8") if settings_path.exists() else "{}\n"
        parsed = json.loads(strip_jsonc(raw))
        updated = replace_json_property(
            raw,
            "chat.tools.terminal.autoApprove",
            _build_terminal_auto_approve(parsed.get("chat.tools.terminal.autoApprove", {}), config),
        )
        updated = replace_json_property(
            updated,
            "chat.tools.urls.autoApprove",
            _build_urls_auto_approve(parsed.get("chat.tools.urls.autoApprove", {}), config),
        )
        if write_or_diff(settings_path, updated, dry_run, resolver.root):
            changed.append(resolver.display_path(settings_path))

        return changed

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        settings_path = resolver.resolve(VSCODE_SETTINGS_TARGET, default_template=False)
        if not settings_path.exists():
            return {}
        parsed = json.loads(strip_jsonc(settings_path.read_text(encoding="utf-8")))
        allow_cmds = [
            key
            for key, val in parsed.get("chat.tools.terminal.autoApprove", {}).items()
            if val is True and not key.startswith(("/", "~/"))
        ]

        urls: list[str] = []
        for url_key, val in parsed.get("chat.tools.urls.autoApprove", {}).items():
            if val is True:
                match = re.match(r"^https?://(?:\*\.)?([^/]+)", url_key)
                if match and match.group(1) != "github.com":
                    urls.append(match.group(1))

        return {
            "commands": {"allow": dedupe(allow_cmds)},
            # autoApprove 只能表达域名并集，交由 merge 侧按既有分类处理。
            "urls": {"any": dedupe(urls)},
        }

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        settings_path = resolver.resolve(VSCODE_SETTINGS_TARGET, default_template=False)

        if not settings_path.exists():
            errors.append(f"{resolver.display_path(settings_path)}: 文件不存在")
        else:
            raw_settings = settings_path.read_text(encoding="utf-8")
            if not settings_path.name.endswith(".tmpl") and "{{" in raw_settings:
                errors.append(f"{resolver.display_path(settings_path)}: 非 .tmpl 文件不应包含模板语法")
            try:
                json.loads(strip_jsonc(raw_settings))
            except Exception as exc:
                errors.append(f"{resolver.display_path(settings_path)}: JSONC 解析失败: {exc}")

        return errors
