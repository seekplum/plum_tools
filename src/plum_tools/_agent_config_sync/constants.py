"""各 Agent 名称与目标配置路径常量（基于 DocStrEnum 统一维护）。"""

from plum_tools.utils.enums import DocStrEnum


class AgentName(DocStrEnum):
    """已支持的 Agent 标识与说明。"""

    CLAUDE = "claude", "Claude Code"
    CODEX = "codex", "Codex CLI / App"
    GEMINI = "gemini", "Gemini CLI / Antigravity"
    OPENCODE = "opencode", "OpenCode"
    VSCODE_COPILOT = "vscode_copilot", "VS Code GitHub Copilot"
    COPILOT_CLI = "copilot_cli", "GitHub Copilot CLI"
    DEVIN = "devin", "Devin CLI"


class AgentConfigTarget(DocStrEnum):
    """各 Agent 对应的标准 Home 相对目标路径及配置用途说明。"""

    CLAUDE_SETTINGS = ".claude/settings.json", "Claude Code 权限配置"
    CLAUDE_JSON = ".claude.json", "Claude Code MCP 服务配置"

    CODEX_RULES = ".codex/rules/default.rules", "Codex 命令前缀审批规则"
    CODEX_CONFIG = ".codex/config.toml", "Codex 沙箱目录与 MCP 服务配置"

    GEMINI_CONFIG = ".gemini/config/config.json", "Antigravity 全局权限配置"
    GEMINI_AGY_CLI_SETTINGS = ".gemini/antigravity-cli/settings.json", "Antigravity CLI 权限配置"
    GEMINI_POLICY = ".gemini/policies/default.toml", "Gemini CLI 策略规则"
    GEMINI_SETTINGS = ".gemini/settings.json", "Gemini CLI MCP 服务配置"
    GEMINI_MCP_CONFIG = ".gemini/config/mcp_config.json", "Antigravity MCP 服务配置"

    OPENCODE_CONFIG = ".config/opencode/opencode.jsonc", "OpenCode 权限与 MCP 配置"

    VSCODE_SETTINGS = (
        "Library/Application Support/Code/User/settings.json",
        "VS Code Copilot 终端与 URL 自动审批配置",
    )
    VSCODE_MCP = (
        "Library/Application Support/Code/User/mcp.json",
        "VS Code Copilot MCP 服务配置",
    )

    COPILOT_CLI_MCP = ".copilot/mcp-config.json", "GitHub Copilot CLI MCP 服务配置"
    COPILOT_CLI_SETTINGS = ".copilot/settings.json", "GitHub Copilot CLI URL 白名单配置"

    DEVIN_CONFIG = ".config/devin/config.json", "Devin CLI 权限配置"
    DEVIN_MCP_CONFIG = ".config/devin/mcp_config.json", "Devin CLI MCP 服务配置"
