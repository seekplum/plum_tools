"""Codex 配置适配器（基于 tomlkit 无损编辑与模板安全分词）。"""

from __future__ import annotations

import ast
import json
import re
import shlex
import tomllib
from typing import Any

import tomlkit

from plum_tools._agent_config_sync.base import (
    TEMPLATE_EXPR_RE,
    AgentAdapter,
    PathResolver,
    active_mcp_servers,
    dedupe,
    render_template_mock,
    resolve_commands,
    split_shell_tokens,
    write_or_diff,
)
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName

RULES_TARGET = AgentConfigTarget.CODEX_RULES
CONFIG_TARGET = AgentConfigTarget.CODEX_CONFIG


def _cmd_to_token_lists(cmd: str) -> list[list[str]]:
    """将命令拆分为 Codex prefix_rule token 列表；含 && 的复合命令拆为多条子命令。"""
    parts = [part.strip() for part in cmd.split("&&") if part.strip()]
    result: list[list[str]] = []
    for part in parts:
        tokens = split_shell_tokens(part)
        if tokens:
            result.append(tokens)
    return result


def _invalid_commands(config: dict[str, Any]) -> list[str]:
    """返回无法按 shell 词法拆分的命令，供 validate 报告为可读错误。"""
    bad: list[str] = []
    for bucket in ("deny", "ask", "allow"):
        for cmd in config.get("commands", {}).get(bucket, []):
            try:
                _cmd_to_token_lists(cmd)
            except ValueError:
                bad.append(cmd)
    return dedupe(bad)


def _format_rule_line(tokens: list[str], decision: str) -> str:
    pat = json.dumps(tokens, ensure_ascii=False)
    return f'prefix_rule(pattern={pat}, decision="{decision}")'


def _append_rules(lines: list[str], commands: list[str], decision: str, seen: set[tuple[str, ...]]) -> None:
    for cmd in commands:
        try:
            token_lists = _cmd_to_token_lists(cmd)
        except ValueError:
            # 配置中含无法拆分的命令（如未闭合引号）时不阻断整份同步，由 validate 报错。
            continue
        for tokens in token_lists:
            key = tuple(tokens)
            if key not in seen:
                seen.add(key)
                lines.append(_format_rule_line(tokens, decision))


def _build_rules_text(config: dict[str, Any]) -> str:
    deny, ask, allow, _ = resolve_commands(config)
    seen: set[tuple[str, ...]] = set()
    lines: list[str] = [
        "# 由 agent_config_sync 自动生成，请勿直接手工编辑。",
        "# 禁止项覆盖常见命令名及绝对路径。",
    ]
    _append_rules(lines, deny, "forbidden", seen)
    lines.extend(["", "# 通用执行入口需要审批，避免宽泛放行覆盖具体操作的限制。"])
    _append_rules(lines, ask, "prompt", seen)
    lines.extend(["", "# 常用明确命令免审批；pattern 内各参数按字面前缀匹配。"])
    _append_rules(lines, allow, "allow", seen)
    return "\n".join(lines) + "\n"


def _sync_codex_toml(raw: str, config: dict[str, Any]) -> str:
    """使用 tomlkit 无损更新 writable_roots 与通用 MCP Server，保留注释与既有工具审批。"""
    doc = tomlkit.parse(raw) if raw.strip() else tomlkit.document()

    roots = dedupe(list(config.get("paths", {}).get("codex_writable_roots", [])))
    sw = doc.get("sandbox_workspace_write")
    if sw is None:
        sw = tomlkit.table()
        doc["sandbox_workspace_write"] = sw
    roots_arr = tomlkit.array()
    roots_arr.multiline(True)
    for item in roots:
        roots_arr.append(item)
    sw["writable_roots"] = roots_arr

    mcp_table = doc.get("mcp_servers")
    if mcp_table is None:
        mcp_table = tomlkit.table(is_super_table=True)
        doc["mcp_servers"] = mcp_table

    for name, spec in active_mcp_servers(config, "codex").items():
        existing = mcp_table.get(name)
        # 若已有远程 url 型 MCP（例如 context7 使用 url），保留其连接方式
        if existing is not None and "url" in existing and "command" not in existing:
            continue
        if existing is None:
            existing = tomlkit.table()
            mcp_table[name] = existing
        existing["command"] = spec["command"]
        existing["args"] = list(spec.get("args", []))
        if spec.get("env"):
            env_tbl = existing.get("env") or tomlkit.table()
            for env_k in list(env_tbl.keys()):
                if env_k not in spec["env"]:
                    del env_tbl[env_k]
            for env_k, env_v in spec["env"].items():
                env_tbl[env_k] = env_v
            existing["env"] = env_tbl
        elif "env" in existing:
            del existing["env"]

    return tomlkit.dumps(doc)


def _join_tokens(tokens: list[str]) -> str:
    """按 shell 词法拼接 token；仅在 token 含空白或引号时加引号，保留既有书写形式。"""
    parts: list[str] = []
    for tok in tokens:
        probe = TEMPLATE_EXPR_RE.sub("TMPL", tok)
        needs_quote = any(ch.isspace() for ch in probe) or any(ch in probe for ch in "\"'")
        parts.append(shlex.quote(tok) if needs_quote else tok)
    return " ".join(parts)


def _expand_rule_pattern(pattern: list[Any]) -> list[str]:
    combos: list[list[str]] = [[]]
    for elem in pattern:
        choices = elem if isinstance(elem, list) else [elem]
        combos = [combo + [choice] for combo in combos for choice in choices]
    # 保留 token 边界，避免含空格 token 在 merge 后再分词时被拆散。
    return [_join_tokens(combo) for combo in combos]


def _validate_codex_mcp(cfg: dict[str, Any], config: dict[str, Any], label: str) -> list[str]:
    errors: list[str] = []
    actual_servers = cfg.get("mcp_servers", {})
    for name, spec in active_mcp_servers(config, "codex").items():
        if name not in actual_servers:
            errors.append(f"{label}: 缺少 MCP Server: {name}")
            continue
        actual = actual_servers[name]
        if "url" in actual and "command" not in actual:
            continue
        expected_args = [render_template_mock(a) for a in spec.get("args", [])]
        if actual.get("command") != render_template_mock(spec["command"]) or actual.get("args") != expected_args:
            errors.append(f"{label}: MCP Server {name} 的 command/args 与统一配置不一致")
        expected_env = {k: render_template_mock(v) for k, v in spec.get("env", {}).items()}
        actual_env = actual.get("env", {})
        if actual_env != expected_env:
            errors.append(f"{label}: MCP Server {name} 的 env 与统一配置不一致")
    return errors


class CodexAdapter(AgentAdapter):
    """Codex 配置适配器。"""

    name = AgentName.CODEX
    targets = (RULES_TARGET, CONFIG_TARGET)

    def sync(self, resolver: PathResolver, config: dict[str, Any], dry_run: bool = False) -> list[str]:
        changed: list[str] = []

        rules_path = resolver.resolve(RULES_TARGET)
        if write_or_diff(rules_path, _build_rules_text(config), dry_run, resolver.root):
            changed.append(resolver.display_path(rules_path))

        cfg_path = resolver.resolve(CONFIG_TARGET)
        raw_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
        if write_or_diff(cfg_path, _sync_codex_toml(raw_cfg, config), dry_run, resolver.root):
            changed.append(resolver.display_path(cfg_path))

        return changed

    def extract(self, resolver: PathResolver) -> dict[str, Any]:
        rules_path = resolver.resolve(RULES_TARGET)
        if not rules_path.exists():
            return {}
        cmds: dict[str, list[str]] = {"deny": [], "ask": [], "allow": []}
        decision_map = {"forbidden": "deny", "prompt": "ask", "allow": "allow"}
        for line in rules_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped.startswith("prefix_rule("):
                continue
            match = re.match(r'prefix_rule\(pattern=(\[.*\]),\s*decision="(\w+)"\)', stripped)
            if match:
                pattern = ast.literal_eval(match.group(1))
                cmds[decision_map[match.group(2)]].extend(_expand_rule_pattern(pattern))
        return {"commands": {k: dedupe(v) for k, v in cmds.items()}}

    def validate(self, resolver: PathResolver, config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        rules_path = resolver.resolve(RULES_TARGET)
        cfg_path = resolver.resolve(CONFIG_TARGET)

        for cmd in _invalid_commands(config):
            errors.append(f"统一配置中的命令无法按 shell 词法拆分（请检查引号）: {cmd}")

        if not rules_path.exists():
            errors.append(f"{resolver.display_path(rules_path)}: 文件不存在")
        else:
            raw_rules = rules_path.read_text(encoding="utf-8")
            if re.search(r"\{\{[^}]*\"", raw_rules):
                errors.append(f"{resolver.display_path(rules_path)}: 模板表达式被拆分，包含非法引号")
            try:
                ast.parse(render_template_mock(raw_rules))
            except Exception as exc:
                errors.append(f"{resolver.display_path(rules_path)}: Starlark 语法解析失败: {exc}")

        if not cfg_path.exists():
            errors.append(f"{resolver.display_path(cfg_path)}: 文件不存在")
        else:
            try:
                cfg = tomllib.loads(render_template_mock(cfg_path.read_text(encoding="utf-8")))
                errors.extend(_validate_codex_mcp(cfg, config, resolver.display_path(cfg_path)))
            except Exception as exc:
                errors.append(f"{resolver.display_path(cfg_path)}: TOML 解析失败: {exc}")

        return errors
