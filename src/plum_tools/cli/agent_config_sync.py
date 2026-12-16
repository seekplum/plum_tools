"""统一同步与校验多 Agent 权限和 MCP 配置。"""

from plum_tools._agent_config_sync.cli import main as sync_main
from plum_tools.utils.cli import cli_entry


@cli_entry
def main() -> int:
    """运行 agent_config_sync 命令。"""
    return sync_main()


if __name__ == "__main__":
    raise SystemExit(main())
