"""已注册的 Agent 适配器清单。新增 Agent 时在此注册即可。"""

from plum_tools._agent_config_sync.adapters.claude import ClaudeAdapter
from plum_tools._agent_config_sync.adapters.codex import CodexAdapter
from plum_tools._agent_config_sync.adapters.copilot_cli import CopilotCLIAdapter
from plum_tools._agent_config_sync.adapters.devin import DevinAdapter
from plum_tools._agent_config_sync.adapters.gemini import GeminiAdapter
from plum_tools._agent_config_sync.adapters.opencode import OpenCodeAdapter
from plum_tools._agent_config_sync.adapters.vscode_copilot import VSCodeCopilotAdapter
from plum_tools._agent_config_sync.base import AgentAdapter

ADAPTERS: dict[str, AgentAdapter] = {
    adapter.name: adapter
    for adapter in (
        ClaudeAdapter(),
        CodexAdapter(),
        GeminiAdapter(),
        OpenCodeAdapter(),
        VSCodeCopilotAdapter(),
        CopilotCLIAdapter(),
        DevinAdapter(),
    )
}
