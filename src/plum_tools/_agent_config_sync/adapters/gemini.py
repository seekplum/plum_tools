"""Gemini / Antigravity 配置适配器。"""

from __future__ import annotations

import json
import re
import tomllib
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
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

CONFIG_TARGET = AgentConfigTarget.GEMINI_CONFIG
AGY_CLI_TARGET = AgentConfigTarget.GEMINI_AGY_CLI_SETTINGS
POLICY_TARGET = AgentConfigTarget.GEMINI_POLICY
SETTINGS_TARGET = AgentConfigTarget.GEMINI_SETTINGS
MCP_CONFIG_TARGET = AgentConfigTarget.GEMINI_MCP_CONFIG


def _build_grants(config: dict[str, Any]) -> dict[str, list[str]]:
    deny, ask, allow, _ = resolve_commands(config)
    paths = config.get("paths", {})
    urls = config.get("urls", {})
    mcp_perms = config.get("mcp_permissions", {})

    allow_items: list[str] = [f"read_file({p})" for p in paths.get("read", [])]
    allow_items.extend(f"write_file({p})" for p in paths.get("write", []))

    for server, tools in mcp_perms.items():
        if tools == ["*"]:
            allow_items.append(f"mcp({server}/*)")
        else:
            allow_items.extend(f"mcp({server}/{tool})" for tool in tools)

    allow_items.extend(f"read_url({u})" for u in urls.get("read", []))
    allow_items.extend(f"execute_url({u})" for u in urls.get("execute", []))
    allow_items.extend(f"command({cmd})" for cmd in allow)

    return {
        "deny": dedupe([f"command({cmd})" for cmd in deny]),
        "ask": dedupe([f"command({cmd})" for cmd in ask]),
        "allow": dedupe(allow_items),
    }


def _escape_path_regex(path: str) -> str:
    parts = re.split(r"(\{\{\s*\.[A-Z0-9_]+\s*\}\})", path)
    return "".join(part if part.startswith("{{") else re.escape(part) for part in parts)


def _toml_array(items: list[str]) -> str:
    return "[\n" + "".join(f"  {json.dumps(x, ensure_ascii=False)},\n" for x in items) + "]"


def _append_shell_rule(lines: list[str], title: str, prefixes: list[str], decision: str, priority: int) -> None:
    if not prefixes:
        return
    lines.extend(
        [
            title,
            "[[rule]]",
            'toolName = "run_shell_command"',
            f"commandPrefix = {_toml_array(prefixes)}",
            f'decision = "{decision}"',
            f"priority = {priority}",
            "",
        ]
    )


def _append_path_rule(lines: list[str], title: str, tool_expr: str, raw_paths: list[str]) -> None:
    valid_paths = [p for p in raw_paths if p]
    if not valid_paths:
        return
    alts = "|".join(_escape_path_regex(p) for p in valid_paths)
    lines.extend(
        [
            title,
            "[[rule]]",
            f"toolName = {tool_expr}",
            f"""argsPattern = '"(file_)?path":"({alts})'""",
            'decision = "allow"',
            "priority = 200",
            "",
        ]
    )


def _build_policy_toml(config: dict[str, Any]) -> str:
    deny, ask, allow, _ = resolve_commands(config)
    paths = config.get("paths", {})

    lines: list[str] = ["# 由 agent_config_sync 自动生成，请勿直接手工编辑。"]
    _append_shell_rule(lines, "# 禁止项（最高优先级，覆盖常见命令名及绝对路径）", deny, "deny", 900)
    _append_shell_rule(lines, "# 通用及高风险执行入口需人工确认", ask, "ask_user", 500)
    _append_shell_rule(lines, "# 常用明确命令免审批", allow, "allow", 200)
    _append_path_rule(lines, "# 文件读取白名单目录", '"read_file"', paths.get("read", []))
    _append_path_rule(lines, "# 文件写入白名单目录", '["write_file", "replace"]', paths.get("write", []))

    lines.append("# MCP 工具与网络查询白名单")
    for server, tools in config.get("mcp_permissions", {}).items():
        if not tools:
            continue
        lines.extend(["[[rule]]", f'mcpName = "{server}"'])
        if tools != ["*"]:
            tool_val = f'"{tools[0]}"' if len(tools) == 1 else json.dumps(tools, ensure_ascii=False)
            lines.append(f"toolName = {tool_val}")
        lines.extend(['decision = "allow"', "priority = 200", ""])

    lines.extend(["[[rule]]", 'toolName = "google_web_search"', 'decision = "allow"', "priority = 200"])

    urls = [u for u in all_urls(config) if u]
    if urls:
        url_alts = "|".join(re.escape(u) for u in urls)
        lines.extend(
            [
                "",
                "[[rule]]",
                'toolName = "web_fetch"',
                f"""argsPattern = 'https?://([^/]*\\.)?({url_alts})(/|"|$)'""",
                'decision = "allow"',
                "priority = 200",
            ]
        )

    return "\n".join(lines).rstrip() + "\n"


def _build_mcp_servers(config: dict[str, Any], include_disabled: bool) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for name, spec in active_mcp_servers(config, "gemini").items():
        entry: dict[str, Any] = {
            "command": spec["command"],
            "args": list(spec.get("args", [])),
        }
        if spec.get("env"):
            entry["env"] = dict(spec["env"])
        if include_disabled:
            entry["disabled"] = False
        servers[name] = entry
    return servers


def _extract_wrapped(items: list[str], prefix: str) -> list[str]:
    return dedupe([x[len(prefix) : -1] for x in items if x.startswith(prefix) and x.endswith(")")])


def _load_json_safe(resolver: PathResolver, target: str) -> tuple[dict[str, Any] | None, str | None]:
    path = resolver.resolve(target)
    if not path.exists():
        return None, f"{resolver.display_path(path)}: 文件不存在"
    try:
        parsed = json.loads(render_template_mock(path.read_text(encoding="utf-8")))
        if not isinstance(parsed, dict):
            return None, f"{resolver.display_path(path)}: 根元素必须为 JSON 对象"
        return parsed, None
    except Exception as exc:
        return None, f"{resolver.display_path(path)}: JSON 解析失败: {exc}"


def _validate_grants_pair(cfg: dict[str, Any], cli: dict[str, Any], cfg_label: str, cli_label: str) -> list[str]:
    user_settings = cfg.get("userSettings")
    g1 = user_settings.get("globalPermissionGrants") if isinstance(user_settings, dict) else None
    g2 = cli.get("permissions")
    if not isinstance(g1, dict):
        return [f"{cfg_label}: 缺少 userSettings.globalPermissionGrants"]
    if not isinstance(g2, dict):
        return [f"{cli_label}: 缺少 permissions"]
    errors: list[str] = []
    for key in ("allow", "ask", "deny"):
        if set(g1.get(key, [])) != set(g2.get(key, [])):
            errors.append(f"{cfg_label} 与 {cli_label} 的 {key} 不一致")
    return errors


def _validate_policy_file(resolver: PathResolver) -> list[str]:
    policy_path = resolver.resolve(POLICY_TARGET)
    if not policy_path.exists():
        return [f"{resolver.display_path(policy_path)}: 文件不存在"]
    try:
        policy = tomllib.loads(render_template_mock(policy_path.read_text(encoding="utf-8")))
        for rule in policy.get("rule", []):
            if "argsPattern" in rule:
                re.compile(rule["argsPattern"])
    except Exception as exc:
        return [f"{resolver.display_path(policy_path)}: TOML 或正则解析失败: {exc}"]
    return []


class GeminiAdapter(AgentAdapter):
    """Gemini / Antigravity 配置适配器。"""

    name = AgentName.GEMINI
    targets = (CONFIG_TARGET, AGY_CLI_TARGET, POLICY_TARGET, SETTINGS_TARGET, MCP_CONFIG_TARGET)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []
        grants = _build_grants(config)
        self._sync_config_grants(resolver, grants, dry_run, changed)
        self._sync_agy_cli_grants(resolver, grants, dry_run, changed)

        policy_path = resolver.resolve(POLICY_TARGET)
        if write_or_diff(policy_path, _build_policy_toml(config), dry_run, resolver.root):
            changed.append(resolver.display_path(policy_path))

        for target, include_disabled in ((SETTINGS_TARGET, False), (MCP_CONFIG_TARGET, True)):
            path = resolver.resolve(target)
            raw = path.read_text(encoding="utf-8") if path.exists() else "{}\n"
            servers = _build_mcp_servers(config, include_disabled=include_disabled)
            if write_or_diff(path, replace_json_property(raw, "mcpServers", servers), dry_run, resolver.root):
                changed.append(resolver.display_path(path))

        return changed

    def _sync_config_grants(
        self,
        resolver: PathResolver,
        grants: dict[str, list[str]],
        dry_run: bool,
        changed: list[str],
    ) -> None:
        cfg_path = resolver.resolve(CONFIG_TARGET)
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        cfg_data.setdefault("userSettings", {})["globalPermissionGrants"] = {
            "allow": grants["allow"],
            "ask": grants["ask"],
            "deny": grants["deny"],
        }
        new_cfg = json.dumps(cfg_data, indent=2, ensure_ascii=False) + "\n"
        if write_or_diff(cfg_path, new_cfg, dry_run, resolver.root):
            changed.append(resolver.display_path(cfg_path))

    def _sync_agy_cli_grants(
        self,
        resolver: PathResolver,
        grants: dict[str, list[str]],
        dry_run: bool,
        changed: list[str],
    ) -> None:
        cli_path = resolver.resolve(AGY_CLI_TARGET)
        raw_cli = cli_path.read_text(encoding="utf-8") if cli_path.exists() else "{}\n"
        if write_or_diff(cli_path, replace_json_property(raw_cli, "permissions", grants), dry_run, resolver.root):
            changed.append(resolver.display_path(cli_path))

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        cfg_path = resolver.resolve(CONFIG_TARGET)
        if not cfg_path.exists():
            return {}
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        grants = cfg.get("userSettings", {}).get("globalPermissionGrants", {})
        return {
            "commands": {
                "deny": _extract_wrapped(grants.get("deny", []), "command("),
                "ask": _extract_wrapped(grants.get("ask", []), "command("),
                "allow": _extract_wrapped(grants.get("allow", []), "command("),
            },
            "paths": {
                "read": _extract_wrapped(grants.get("allow", []), "read_file("),
                "write": _extract_wrapped(grants.get("allow", []), "write_file("),
            },
            "urls": {
                "read": _extract_wrapped(grants.get("allow", []), "read_url("),
                "execute": _extract_wrapped(grants.get("allow", []), "execute_url("),
            },
        }

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        loaded: dict[str, dict[str, Any]] = {}
        for target in (CONFIG_TARGET, AGY_CLI_TARGET, SETTINGS_TARGET, MCP_CONFIG_TARGET):
            data, err = _load_json_safe(resolver, target)
            if err:
                errors.append(err)
            elif data is not None:
                loaded[target] = data

        errors.extend(_validate_policy_file(resolver))

        if CONFIG_TARGET in loaded and AGY_CLI_TARGET in loaded:
            errors.extend(
                _validate_grants_pair(
                    loaded[CONFIG_TARGET],
                    loaded[AGY_CLI_TARGET],
                    resolver.display_path(resolver.resolve(CONFIG_TARGET)),
                    resolver.display_path(resolver.resolve(AGY_CLI_TARGET)),
                )
            )

        expected_mcp = set(active_mcp_servers(config, "gemini").keys())
        for target in (SETTINGS_TARGET, MCP_CONFIG_TARGET):
            if target in loaded:
                actual = set(loaded[target].get("mcpServers", {}).keys())
                missing = expected_mcp - actual
                if missing:
                    errors.append(
                        f"{resolver.display_path(resolver.resolve(target))}: 缺少 MCP Server: {sorted(missing)}"
                    )

        return errors
