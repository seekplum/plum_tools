"""cli.agent_config_sync 入口测试。"""

from __future__ import annotations

from unittest.mock import patch

from plum_tools.cli import agent_config_sync


def test_cli_main_delegates_to_sync_main() -> None:
    with patch("plum_tools.cli.agent_config_sync.sync_main", return_value=0) as mock_main:
        assert agent_config_sync.main() == 0
        mock_main.assert_called_once_with()
