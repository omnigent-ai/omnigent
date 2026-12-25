"""hermes-native injectors must not type into a pending Dangerous Command panel."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.harnesses.hermes_native import bridge
from omnigent.harnesses.hermes_native.bridge import (
    HermesApprovalPendingError,
    HermesDeliveryUnconfirmed,
    HermesInputNotSent,
    _deliver_once,
    inject_compress_command,
    write_tmux_target,
)

PANEL = """
╭─ ⚠️  Dangerous Command ─────────────────╮
│ rm -rf /tmp/build                       │
│                                         │
│ ❯ 1. Allow once                         │
│   2. Allow for this session             │
│   3. Add to permanent allowlist         │
│   4. Deny                               │
╰─────────────────────────────────────────╯
"""
COMPOSER = "hermes ❯ \n"


class _Pane:
    """A fake tmux pane: records the keys sent and shows the screens it is given, in order."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, screens: list[str]) -> None:
        self._screens = list(screens)
        self.sent: list[tuple[str, ...]] = []
        monkeypatch.setattr(bridge, "_capture_pane", self._capture)
        monkeypatch.setattr(bridge, "_run_tmux", self._run)
        monkeypatch.setattr(bridge, "_settle_pane", lambda *args, **kwargs: None)
        monkeypatch.setattr(bridge, "_await_input_ready", lambda *args, **kwargs: None)
        monkeypatch.setattr(bridge, "_PASTE_SETTLE_S", 0)
        monkeypatch.setattr(bridge, "_PASTE_COMMIT_TIMEOUT_S", 0)

    def _capture(self, socket_path: str, tmux_target: str) -> str:
        # The last screen stays up once the scripted ones are used.
        return self._screens.pop(0) if len(self._screens) > 1 else self._screens[0]

    def _run(self, socket_path: str, *args: str) -> str:
        self.sent.append(args)
        return ""

    def sent_keys(self) -> list[str]:
        return [args[-1] for args in self.sent if args[0] == "send-keys"]


def _deliver(tmp_path: Path) -> None:
    _deliver_once("sock", "hermes:0", "hello", tmp_path, "", settle_timeout_s=0.1)


def test_message_is_not_typed_while_the_panel_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, [PANEL])

    with pytest.raises(HermesApprovalPendingError):
        _deliver(tmp_path)
    assert pane.sent == []


def test_a_refusal_before_typing_is_reported_as_not_sent() -> None:
    # The executor reports HermesInputNotSent as undelivered, so the message can be sent again.
    assert issubclass(HermesApprovalPendingError, HermesInputNotSent)


def test_enter_is_withheld_when_the_panel_opens_after_the_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, [COMPOSER, PANEL])

    with pytest.raises(HermesDeliveryUnconfirmed, match="was not submitted"):
        _deliver(tmp_path)
    assert "Enter" not in pane.sent_keys()


def test_message_is_typed_and_submitted_when_no_panel_is_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, [COMPOSER])

    _deliver(tmp_path)
    assert pane.sent_keys() == ["C-a", "C-k", "Enter"]
    assert any(args[0] == "paste-buffer" for args in pane.sent)


def test_an_answered_panel_title_without_live_choices_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(
        monkeypatch, ["⚠️  Dangerous Command\nrm -rf /tmp/build\nallowed once\n" + COMPOSER]
    )

    _deliver(tmp_path)
    assert pane.sent_keys()[-1] == "Enter"


QUOTED = "Please explain this approval menu:\nDangerous Command\n1. Allow once\n4. Deny\n"


def test_quoted_panel_text_in_the_composer_does_not_block_this_or_the_next_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The draft stays on screen after the paste, and is still there when the next send starts.
    pane = _Pane(monkeypatch, [COMPOSER + QUOTED])

    _deliver(tmp_path)
    _deliver(tmp_path)
    assert pane.sent_keys() == ["C-a", "C-k", "Enter"] * 2


def test_quoted_panel_text_in_the_transcript_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, ["you: " + QUOTED + "hermes: That menu asks...\n" + COMPOSER])

    _deliver(tmp_path)
    assert pane.sent_keys()[-1] == "Enter"


def test_a_live_panel_still_blocks_next_to_quoted_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, ["you: " + QUOTED + PANEL])

    with pytest.raises(HermesApprovalPendingError):
        _deliver(tmp_path)
    assert pane.sent == []


@pytest.mark.parametrize("unreadable", ["", "\n\n"])
def test_message_is_not_typed_when_the_pane_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    # _capture_pane returns "" when tmux fails, which must not read as "no panel".
    pane = _Pane(monkeypatch, [unreadable])

    with pytest.raises(HermesApprovalPendingError, match="could not read"):
        _deliver(tmp_path)
    assert pane.sent == []


def test_enter_is_withheld_when_the_pane_cannot_be_read_after_the_paste(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pane = _Pane(monkeypatch, [COMPOSER, ""])

    with pytest.raises(HermesDeliveryUnconfirmed):
        _deliver(tmp_path)
    assert "Enter" not in pane.sent_keys()


def _advertise(tmp_path: Path) -> None:
    write_tmux_target(tmp_path, socket_path=tmp_path / "tmux.sock", tmux_target="hermes:0")


def test_compress_is_not_typed_while_the_panel_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(tmp_path)
    pane = _Pane(monkeypatch, [PANEL])

    with pytest.raises(HermesApprovalPendingError):
        inject_compress_command(tmp_path)
    assert pane.sent == []


def test_compress_enter_is_withheld_when_the_panel_opens_after_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(tmp_path)
    pane = _Pane(monkeypatch, [COMPOSER, PANEL])

    with pytest.raises(HermesApprovalPendingError):
        inject_compress_command(tmp_path)
    assert "Enter" not in pane.sent_keys()


def test_compress_is_typed_and_submitted_when_no_panel_is_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(tmp_path)
    pane = _Pane(monkeypatch, [COMPOSER])

    inject_compress_command(tmp_path)
    assert pane.sent_keys() == ["C-u", "/compress", "Enter"]


def test_compress_is_not_typed_when_the_pane_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(tmp_path)
    pane = _Pane(monkeypatch, [""])

    with pytest.raises(HermesApprovalPendingError, match="could not read"):
        inject_compress_command(tmp_path)
    assert pane.sent == []
