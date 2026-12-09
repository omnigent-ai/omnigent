"""Setup updates: the system turns that tell the Lead what the owner decided in setup.

Each is a ``[System: Setup update]`` turn whose next line is a one-line summary, e.g.
"Accepted Backend Engineer and the mandate.", then a line saying Omnigent sent it, then
the detail. Clients show the summary as the system update's row. Updates still waiting
when the Lead is free go out combined as one turn.
"""

from __future__ import annotations

from omnigent.server.system_turns import SYSTEM_HEADER_PREFIX, system_turn

SETUP_UPDATE = "setup_update"
SETUP_UPDATE_LABEL = "Setup update"
_HEADER = f"{SYSTEM_HEADER_PREFIX}{SETUP_UPDATE_LABEL}]\n"
SETUP_UPDATE_SOURCE = (
    "Omnigent sent this, not the owner: it reports what they decided in the Team panel."
)


def setup_update_text(summary: str, detail: str) -> str:
    """One setup update: *summary* is a sentence such as ``"Rejected Web Engineer."``."""
    return system_turn(f"{summary}\n{SETUP_UPDATE_SOURCE}\n{detail}", SETUP_UPDATE_LABEL)


def _summary_and_detail(text: str) -> tuple[str, str]:
    """Split a setup update into its summary and its detail; other text is all detail."""
    if not text.startswith(_HEADER):
        return "", text
    summary, _, rest = text[len(_HEADER) :].partition("\n")
    source, _, detail = rest.partition("\n")
    return summary, detail if source == SETUP_UPDATE_SOURCE else rest


def combine_setup_updates(texts: list[str]) -> str:
    """
    One turn for setup updates that waited for the Lead together, oldest first.

    :param texts: The waiting updates' texts, each from :func:`setup_update_text`.
    :returns: The one update, e.g. summary ``"Accepted Backend Engineer. Rejected Web
        Engineer."`` over each update's detail in order; a lone update unchanged.
    """
    if len(texts) == 1:
        return texts[0]
    parts = [_summary_and_detail(text) for text in texts]
    summary = " ".join(summary for summary, _ in parts if summary) or "Several setup decisions."
    detail = "\n\n".join(detail.strip() for _, detail in parts)
    return setup_update_text(
        summary,
        f"{len(texts)} decisions arrived while you were busy, combined here oldest first.\n\n"
        + detail,
    )
