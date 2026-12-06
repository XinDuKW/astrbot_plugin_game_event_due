"""可配置测试指令的匹配规则。"""

from __future__ import annotations

import pytest


from astrbot_plugin_game_event_due.services.message_formatter import (
    DEFAULT_BUTTON_TEST_COMMAND,
    match_test_command,
)


@pytest.mark.parametrize(
    ("text", "command", "expected"),
    [
        ("/按钮测试", "/按钮测试", True),
        ("按钮测试", "/按钮测试", True),
        ("  /按钮测试  ", "/按钮测试", True),
        ("/test", "test", True),
        ("/TEST", "test", True),
        ("/按钮测试", "按钮测试", True),
        ("/按钮测试啊", "/按钮测试", False),
        ("按钮", "/按钮测试", False),
        ("/我已知晓", "/按钮测试", False),
        ("", "/按钮测试", False),
        ("/按钮测试", "", False),
        ("/按钮测试", "   ", False),
    ],
)
def test_match_test_command(text, command, expected):
    assert match_test_command(text, command) is expected


def test_default_command_is_documented():
    assert DEFAULT_BUTTON_TEST_COMMAND.strip("/") == "按钮测试"