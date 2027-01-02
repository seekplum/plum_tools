"""_agent_config_sync 全量单元测试与 Code Review 回归测试。"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from plum_tools._agent_config_sync.adapters.codex import CodexAdapter
from plum_tools._agent_config_sync.adapters.copilot_cli import CopilotCLIAdapter
from plum_tools._agent_config_sync.adapters.gemini import GeminiAdapter
from plum_tools._agent_config_sync.adapters.opencode import OpenCodeAdapter
from plum_tools._agent_config_sync.adapters.vscode_copilot import VSCodeCopilotAdapter
from plum_tools._agent_config_sync.base import (
    PathResolver,
    replace_json_property,
    resolve_commands,
    split_shell_tokens,
    strip_jsonc,
    unmock_template_value,
)
from plum_tools._agent_config_sync.cli import _merge_config_data, _select_adapters, main
from plum_tools._agent_config_sync.constants import AgentConfigTarget, AgentName


def _sample_config() -> dict[str, Any]:
    return {
        "commands": {
            "deny": ["rm", "git push"],
            "ask": ["make", "rm"],
            "allow": [
                "ls",
                "git status",
                "make",
                "{{ .HOME_ROOT }}/.agents/skills/git-commit/scripts/compose_commit_message",
                "uv run poe test",
                "uv run poe format && uv run poe lint",
            ],
            "glob_allow": ["PYTHONPATH=* pytest *"],
            "vscode_regex_allow": [r'/compose_commit_message"?\s+/'],
        },
        "paths": {
            "read": ["{{ .HOME_ROOT }}/.agents/", "/tmp/"],
            "write": ["{{ .HOME_ROOT }}/.local/share/chezmoi/", "/tmp/"],
            "additional_directories": ["/tmp", "{{ .HOME_ROOT }}/.agents"],
            "codex_writable_roots": ["{{ .HOME_ROOT }}/.meta", "{{ .HOME_ROOT }}/.local/share/chezmoi"],
        },
        "urls": {
            "read": ["code.visualstudio.com", "example.org"],
            "execute": ["pypi.example.com"],
            "wildcard_subdomains": ["example.org"],
        },
        "skills": ["git-commit"],
        "mcp_servers": {
            "codegraph": {"command": "codegraph", "args": ["serve", "--mcp"]},
            "context7": {"command": "npx", "args": ["-y", "@upstash/context7-mcp"]},
            "mcp-search": {"command": "node", "args": ["-e", "console.log(1)"], "skip_agents": ["claude"]},
        },
        "mcp_permissions": {
            "codegraph": ["*"],
            "context7": ["query-docs"],
            "mcp-search": ["smart_search"],
        },
    }


def _seed_workspace(root: Path) -> None:
    files = {
        "dot_claude/private_settings.json.tmpl": json.dumps({"env": {"A": "1"}, "permissions": {}}, indent=2) + "\n",
        "private_dot_claude.json.tmpl": json.dumps({"numStartups": 1, "mcpServers": {}}, indent=2) + "\n",
        "dot_codex/rules/default.rules.tmpl": "",
        "dot_codex/private_config.toml.tmpl": (
            'sandbox_mode = "workspace-write"\n[sandbox_workspace_write]\nnetwork_access = false\nwritable_roots = []\n'
        ),
        "dot_gemini/config/private_config.json.tmpl": json.dumps({"userSettings": {}}, indent=2) + "\n",
        "dot_gemini/antigravity-cli/settings.json.tmpl": json.dumps({"permissions": {}}, indent=2) + "\n",
        "dot_gemini/policies/default.toml.tmpl": "",
        "dot_gemini/settings.json.tmpl": json.dumps({"mcpServers": {}}, indent=2) + "\n",
        "dot_gemini/config/private_mcp_config.json.tmpl": json.dumps({"mcpServers": {}}, indent=2) + "\n",
        "private_dot_config/opencode/opencode.jsonc.tmpl": (
            '{\n  /* 保留块注释 */\n  "$schema": "https://opencode.ai/config.json"\n}\n'
        ),
        "private_Library/private_Application Support/private_Code/User/settings.json": (
            "{\n"
            "  // 保留用户注释\n"
            '  "editor.fontSize": 16,\n'
            '  "chat.tools.terminal.autoApprove": {\n'
            '    "ls": true\n'
            "  },\n"
            '  "chat.tools.urls.autoApprove": {\n'
            '    "https://github.com": {\n'
            '      "approveRequest": false,\n'
            '      "approveResponse": true\n'
            "    },\n"
            '    "https://stale.example.net": true\n'
            "  }\n"
            "}\n"
        ),
        "private_Library/private_Application Support/private_Code/User/mcp.json.tmpl": json.dumps(
            {"servers": {}},
            indent=2,
        )
        + "\n",
        "private_dot_copilot/private_mcp-config.json.tmpl": json.dumps(
            {
                "mcpServers": {
                    "io.github.upstash/context7": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["@upstash/context7-mcp@1.0.31"],
                        "tools": ["*"],
                    },
                    "my-custom-server": {"type": "stdio", "command": "my-bin", "args": [], "tools": ["*"]},
                }
            },
            indent=2,
        )
        + "\n",
        "private_dot_copilot/private_settings.json.tmpl": json.dumps({"allowedUrls": []}, indent=2) + "\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_resolve_commands_priority() -> None:
    deny, ask, allow, glob_allow = resolve_commands(_sample_config())
    assert deny == ["rm", "git push"]
    assert ask == ["make"]
    assert "make" not in allow
    assert "rm" not in allow
    assert allow[:2] == ["ls", "git status"]
    assert glob_allow == ["PYTHONPATH=* pytest *"]


def test_split_shell_tokens_preserves_template_expressions() -> None:
    tokens = split_shell_tokens("env LIMA_HOME={{ .HOME_ROOT }}/.colima/_lima limactl")
    assert tokens == ["env", "LIMA_HOME={{ .HOME_ROOT }}/.colima/_lima", "limactl"]
    tokens2 = split_shell_tokens("bash {{ .PACKAGES_ROOT }}/bin/link_skills.sh")
    assert tokens2 == ["bash", "{{ .PACKAGES_ROOT }}/bin/link_skills.sh"]


def test_strip_jsonc_handles_block_comments_and_preserves_strings() -> None:
    raw = '{\n  /* block comment */\n  "note": "a, }b",\n  "arr": "x, ]",\n  // line comment\n}\n'
    parsed = json.loads(strip_jsonc(raw))
    assert parsed == {"note": "a, }b", "arr": "x, ]"}


def test_replace_json_property_top_level_only_and_inserts_missing() -> None:
    nested = '{\n  "outer": {\n    "mcpServers": {"inner": 1}\n  },\n  "mcpServers": {"top": 2}\n}\n'
    updated = replace_json_property(nested, "mcpServers", {"top": 99})
    parsed = json.loads(strip_jsonc(updated))
    assert parsed["outer"]["mcpServers"] == {"inner": 1}
    assert parsed["mcpServers"] == {"top": 99}

    missing = '{\n  // keep\n  "editor.fontSize": 16\n}\n'
    inserted = replace_json_property(missing, "chat.tools.terminal.autoApprove", {"ls": True})
    assert "// keep" in inserted
    assert json.loads(strip_jsonc(inserted))["chat.tools.terminal.autoApprove"] == {"ls": True}


def test_gemini_empty_paths_does_not_emit_match_all_regex(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    cfg = _sample_config()
    cfg["paths"]["read"] = []
    cfg["paths"]["write"] = []
    cfg["urls"]["read"] = []
    cfg["urls"]["execute"] = []

    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    GeminiAdapter().sync(resolver, cfg)
    policy_text = (tmp_path / "dot_gemini/policies/default.toml.tmpl").read_text(encoding="utf-8")
    assert '"()"' not in policy_text
    assert 'toolName = "read_file"' not in policy_text
    assert 'toolName = "web_fetch"' not in policy_text


def test_codex_tomlkit_updates_existing_mcp_and_splits_compound_commands(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    cfg = _sample_config()
    adapter = CodexAdapter()

    adapter.sync(resolver, cfg)
    rules_text = (tmp_path / "dot_codex/rules/default.rules.tmpl").read_text(encoding="utf-8")
    assert (
        'prefix_rule(pattern=["{{ .HOME_ROOT }}/.agents/skills/git-commit/scripts/compose_commit_message"]'
        in rules_text
    )
    assert 'prefix_rule(pattern=["uv", "run", "poe", "format"], decision="allow")' in rules_text
    assert 'prefix_rule(pattern=["uv", "run", "poe", "lint"], decision="allow")' in rules_text

    # 修改已有 MCP args 后再次 sync，验证能够更新且 check 通过
    cfg["mcp_servers"]["codegraph"]["args"] = ["serve", "--mcp", "--verbose"]
    assert adapter.validate(resolver, cfg)  # 更新前应检测到不一致
    adapter.sync(resolver, cfg)
    assert adapter.validate(resolver, cfg) == []
    parsed_toml = tomllib.loads((tmp_path / "dot_codex/private_config.toml.tmpl").read_text(encoding="utf-8"))
    assert parsed_toml["sandbox_workspace_write"]["network_access"] is False
    assert parsed_toml["mcp_servers"]["codegraph"]["args"] == ["serve", "--mcp", "--verbose"]


def test_vscode_skips_mcp_and_copilot_preserves_custom_mcp(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    cfg = _sample_config()
    VSCodeCopilotAdapter().sync(resolver, cfg)
    CopilotCLIAdapter().sync(resolver, cfg)

    vscode_mcp_data = json.loads(
        (tmp_path / "private_Library/private_Application Support/private_Code/User/mcp.json.tmpl").read_text(
            encoding="utf-8"
        )
    )
    assert vscode_mcp_data == {"servers": {}}

    copilot_mcp_data = json.loads(
        (tmp_path / "private_dot_copilot/private_mcp-config.json.tmpl").read_text(encoding="utf-8")
    )
    assert "my-custom-server" in copilot_mcp_data["mcpServers"]
    assert "io.github.upstash/context7" in copilot_mcp_data["mcpServers"]
    assert "context7" not in copilot_mcp_data["mcpServers"]
    assert "codegraph" in copilot_mcp_data["mcpServers"]
    assert not CopilotCLIAdapter().validate(resolver, cfg)

    settings_raw = (tmp_path / "private_Library/private_Application Support/private_Code/User/settings.json").read_text(
        encoding="utf-8"
    )
    settings_data = json.loads(strip_jsonc(settings_raw))
    assert "https://stale.example.net" not in settings_data["chat.tools.urls.autoApprove"]
    assert settings_data["chat.tools.urls.autoApprove"]["https://github.com"]["approveResponse"] is True


def test_opencode_preserves_block_comments(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    OpenCodeAdapter().sync(resolver, _sample_config())
    raw = (tmp_path / "private_dot_config/opencode/opencode.jsonc.tmpl").read_text(encoding="utf-8")
    assert "/* 保留块注释 */" in raw


def test_validate_returns_errors_instead_of_crashing_on_missing_or_empty(tmp_path: Path) -> None:
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    cfg = _sample_config()
    for adapter in _select_adapters(None):
        errors = adapter.validate(resolver, cfg)
        assert errors, f"{adapter.name} 应在文件缺失时返回可读错误"

    # 空结构 Gemini 配置不应抛 KeyError
    (tmp_path / "dot_gemini/config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "dot_gemini/antigravity-cli").mkdir(parents=True, exist_ok=True)
    (tmp_path / "dot_gemini/config/private_config.json.tmpl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "dot_gemini/antigravity-cli/settings.json.tmpl").write_text("{}\n", encoding="utf-8")
    gem_errors = GeminiAdapter().validate(PathResolver(root=tmp_path, mode="chezmoi"), cfg)
    assert any("globalPermissionGrants" in err for err in gem_errors)


def test_merge_preserves_extra_keys_and_agent_dedupe() -> None:
    cfg = _sample_config()
    merged = _merge_config_data(cfg, [])
    assert merged["commands"]["vscode_regex_allow"] == cfg["commands"]["vscode_regex_allow"]
    assert merged["urls"]["wildcard_subdomains"] == cfg["urls"]["wildcard_subdomains"]
    assert [a.name for a in _select_adapters("claude,claude,codex")] == ["claude", "codex"]


def test_full_sync_check_idempotent_direct_mode(tmp_path: Path) -> None:
    cfg_path = tmp_path / ".agent-config-sync.json"
    cfg_path.write_text(json.dumps(_sample_config(), indent=2), encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()

    assert (
        main(
            [
                "--mode",
                "direct",
                "--home",
                str(home_dir),
                "--root",
                str(home_dir),
                "--config",
                str(cfg_path),
                "sync",
            ]
        )
        == 0
    )
    assert (home_dir / ".claude/settings.json").exists()
    assert (home_dir / ".codex/rules/default.rules").exists()
    assert (
        main(
            [
                "--mode",
                "direct",
                "--home",
                str(home_dir),
                "--root",
                str(home_dir),
                "--config",
                str(cfg_path),
                "sync",
                "--dry-run",
            ]
        )
        == 0
    )


def test_list_agents_and_list_targets(tmp_path: Path, capsys: Any) -> None:
    _seed_workspace(tmp_path)
    assert AgentName.CLAUDE.desc == "Claude Code"
    assert AgentConfigTarget.CLAUDE_JSON.desc == "Claude Code MCP 服务配置"

    assert main(["list-agents"]) == 0
    out_agents = capsys.readouterr().out
    assert "claude" in out_agents and "Claude Code" in out_agents

    assert main(["--root", str(tmp_path), "list-targets", "--agent", "claude,vscode_copilot"]) == 0
    out_targets = capsys.readouterr().out
    assert "~/.claude.json" in out_targets
    assert "private_dot_claude.json.tmpl (已存在)" in out_targets
    assert "VS Code Copilot 终端与 URL 自动审批配置" in out_targets


def test_insert_property_keeps_valid_json_with_trailing_comments_and_tabs() -> None:
    cases = [
        '{\n  "a": 1\n  // tail\n}\n',
        '{\n  "a": 1\n  // note: see }\n}\n',
        '{\n  "a": {"b": 1}\n  /* block } */\n}\n',
        '{\n\t"a": 1\n}\n',
        "{}\n",
    ]
    for raw in cases:
        updated = replace_json_property(raw, "newKey", {"x": 1})
        assert json.loads(strip_jsonc(updated))["newKey"] == {"x": 1}, raw


def test_merge_keeps_execute_urls_out_of_read_and_drops_injected_subcommands() -> None:
    cfg = _sample_config()
    extracted = [
        {
            "commands": {"allow": ["echo hi", "uv run poe format", "uv run poe lint"]},
            "urls": {"any": ["code.visualstudio.com", "pypi.example.com", "new.example.org"]},
        }
    ]
    merged = _merge_config_data(cfg, extracted)

    # execute 域名不应被升格进 read；仅新域名归入 read。
    assert "pypi.example.com" in merged["urls"]["execute"]
    assert "pypi.example.com" not in merged["urls"]["read"]
    assert "new.example.org" in merged["urls"]["read"]

    # 复合命令拆分产生的子命令不回灌；config 原本显式存在的条目保留。
    allow = merged["commands"]["allow"]
    assert "echo hi" in allow
    assert "uv run poe format" not in allow
    assert "uv run poe lint" not in allow
    assert "uv run poe format && uv run poe lint" in allow

    # 显式配置的子命令仍应保留。
    cfg2 = _sample_config()
    cfg2["commands"]["allow"].append("uv run poe lint")
    merged2 = _merge_config_data(cfg2, [{"commands": {"allow": ["uv run poe lint"]}}])
    assert "uv run poe lint" in merged2["commands"]["allow"]


def test_codex_env_drift_is_detected_and_synced(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    adapter = CodexAdapter()
    cfg = _sample_config()
    cfg["mcp_servers"]["context7"]["env"] = {"K": "v1"}

    adapter.sync(resolver, cfg)
    cfg_path = tmp_path / "dot_codex/private_config.toml.tmpl"
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["mcp_servers"]["context7"]["env"] == {"K": "v1"}

    cfg["mcp_servers"]["context7"]["env"] = {"K": "v2"}
    assert any("env" in err for err in adapter.validate(resolver, cfg))
    adapter.sync(resolver, cfg)
    assert adapter.validate(resolver, cfg) == []
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["mcp_servers"]["context7"]["env"] == {"K": "v2"}

    # 配置移除 env 后，多余键应被清理且不再被 validate 放过。
    cfg["mcp_servers"]["context7"].pop("env")
    assert adapter.validate(resolver, cfg)
    adapter.sync(resolver, cfg)
    assert "env" not in tomllib.loads(cfg_path.read_text(encoding="utf-8"))["mcp_servers"]["context7"]


def test_codex_rule_round_trip_keeps_token_with_space(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    adapter = CodexAdapter()
    cfg = _sample_config()
    # 含空格参数的书写形式：config 内需带引号才能保持为单个 token。
    cfg["commands"]["allow"] = ["diskutil info '/Volumes/SANDISK ELE'"]

    adapter.sync(resolver, cfg)
    rules = (tmp_path / "dot_codex/rules/default.rules.tmpl").read_text(encoding="utf-8")
    assert 'prefix_rule(pattern=["diskutil", "info", "/Volumes/SANDISK ELE"], decision="allow")' in rules

    # extract 回读时保留 token 边界，merge 后再 sync 不应拆散该参数。
    extracted = adapter.extract(resolver)
    assert extracted["commands"]["allow"] == ["diskutil info '/Volumes/SANDISK ELE'"]
    merged = _merge_config_data(cfg, [extracted])
    adapter.sync(resolver, merged)
    rules_after = (tmp_path / "dot_codex/rules/default.rules.tmpl").read_text(encoding="utf-8")
    assert 'prefix_rule(pattern=["diskutil", "info", "/Volumes/SANDISK ELE"], decision="allow")' in rules_after


def test_codex_invalid_command_is_reported_not_raised(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    adapter = CodexAdapter()
    cfg = _sample_config()
    cfg["commands"]["allow"] = ['printf "ESLINT_EXIT=$?']

    adapter.sync(resolver, cfg)  # 不应抛出异常
    errors = adapter.validate(resolver, cfg)
    assert any("无法按 shell 词法拆分" in err for err in errors)


def test_vscode_keeps_fine_grained_rules_alongside_unified_config(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    adapter = VSCodeCopilotAdapter()
    cfg = _sample_config()
    settings_path = tmp_path / "private_Library/private_Application Support/private_Code/User/settings.json"

    raw = settings_path.read_text(encoding="utf-8").replace(
        '"https://stale.example.net": true',
        '"https://example.org": {"approveRequest": false}',
    )
    raw = raw.replace(
        '"ls": true',
        '"ls": true,\n    "/custom-regex/": {"approve": true, "matchCommandLine": true}',
    )
    settings_path.write_text(raw, encoding="utf-8")

    adapter.sync(resolver, cfg)
    updated = json.loads(strip_jsonc(settings_path.read_text(encoding="utf-8")))

    assert updated["chat.tools.urls.autoApprove"]["https://example.org"] == {"approveRequest": False}
    assert updated["chat.tools.terminal.autoApprove"]["/custom-regex/"] == {"approve": True, "matchCommandLine": True}


def test_gemini_and_copilot_cli_preserve_extra_keys(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    cfg = _sample_config()

    agy = tmp_path / "dot_gemini/antigravity-cli/settings.json.tmpl"
    agy.write_text(json.dumps({"permissions": {}, "theme": "dark"}, indent=2) + "\n", encoding="utf-8")
    gem_mcp = tmp_path / "dot_gemini/config/private_mcp_config.json.tmpl"
    gem_mcp.write_text(json.dumps({"mcpServers": {}, "version": 2}, indent=2) + "\n", encoding="utf-8")
    copilot_settings = tmp_path / "private_dot_copilot/private_settings.json.tmpl"
    copilot_settings.write_text(
        json.dumps({"allowedUrls": [], "editor": {"tabSize": 4}}, indent=2) + "\n", encoding="utf-8"
    )

    GeminiAdapter().sync(resolver, cfg)
    assert sorted(json.loads(agy.read_text(encoding="utf-8"))) == ["permissions", "theme"]
    assert sorted(json.loads(gem_mcp.read_text(encoding="utf-8"))) == ["mcpServers", "version"]

    CopilotCLIAdapter().sync(resolver, cfg)
    assert sorted(json.loads(copilot_settings.read_text(encoding="utf-8"))) == ["allowedUrls", "editor"]


def test_gemini_policy_skips_empty_mcp_tool_list(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    resolver = PathResolver(root=tmp_path, mode="chezmoi")
    cfg = _sample_config()
    cfg["mcp_permissions"]["empty-server"] = []

    GeminiAdapter().sync(resolver, cfg)
    policy_text = (tmp_path / "dot_gemini/policies/default.toml.tmpl").read_text(encoding="utf-8")
    assert "toolName = []" not in policy_text
    assert "empty-server" not in policy_text


def test_chezmoi_sync_refuses_to_create_and_allows_with_flag(tmp_path: Path, capsys: Any) -> None:
    cfg_path = tmp_path / ".agent-config-sync.json"
    cfg_path.write_text(json.dumps(_sample_config(), indent=2), encoding="utf-8")
    root = tmp_path / "chezmoi-src"
    root.mkdir()

    assert main(["--root", str(root), "--config", str(cfg_path), "sync"]) == 1
    err = capsys.readouterr().err
    assert "目标文件不存在" in err
    assert "如确认需要新建请加 --create" in err
    assert not any(root.rglob("*")), "默认不应在源目录创建任何文件"

    assert main(["--root", str(root), "--config", str(cfg_path), "sync", "--create"]) == 0
    assert (root / "dot_claude/settings.json.tmpl").exists()


def test_merge_restores_template_vars_and_drops_mock_placeholders() -> None:
    cfg = _sample_config()
    # 模拟历史 merge 写入的 /mock/... 残留，本次 merge 应将其清理。
    cfg["commands"]["allow"].append("/mock/stale/bin/tool")
    cfg["paths"]["read"].append("/mock/stale/dir/")

    # extract 读 chezmoi 源模板后得到的是 /mock/... 占位符，cmd_merge 统一 unmock 还原。
    extracted = [
        unmock_template_value(
            {
                "commands": {
                    "allow": [
                        "/mock/home_root/.agents/skills/git-commit/scripts/compose_commit_message",
                        "env LIMA_HOME=/mock/home_root/.colima/_lima limactl",
                    ]
                },
                "paths": {"read": ["/mock/home_root/.agents/"]},
            }
        )
    ]
    merged = _merge_config_data(cfg, extracted)

    allow = merged["commands"]["allow"]
    assert "{{ .HOME_ROOT }}/.agents/skills/git-commit/scripts/compose_commit_message" in allow
    assert allow.count("{{ .HOME_ROOT }}/.agents/skills/git-commit/scripts/compose_commit_message") == 1
    assert "env LIMA_HOME={{ .HOME_ROOT }}/.colima/_lima limactl" in allow
    assert not any("/mock/" in item for item in allow)
    assert "{{ .HOME_ROOT }}/.agents/" in merged["paths"]["read"]
    assert not any("/mock/" in item for item in merged["paths"]["read"])
