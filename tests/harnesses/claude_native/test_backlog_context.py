"""Factory recovery context travels beside a Claude Code prompt."""

from omnigent.factory.backlog import RECOVERY_GUIDANCE
from omnigent.inner.claude_native_executor import _latest_framework_notices, _latest_user_text
from omnigent.inner.native_attachments import framework_text_notice_block


def test_backlog_notice_preserves_the_native_prompt(tmp_path):
    """Guard the notice/text boundary used by the native prompt hook."""
    messages = [
        {
            "role": "user",
            "content": [
                framework_text_notice_block(RECOVERY_GUIDANCE),
                {"type": "input_text", "text": "Read the waiting ticket"},
            ],
        }
    ]
    assert _latest_framework_notices(messages) == [RECOVERY_GUIDANCE]
    assert _latest_user_text(messages, tmp_path) == "Read the waiting ticket"
