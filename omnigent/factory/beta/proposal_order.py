"""Stable ordering for proposals that replace earlier ones from the same session."""

from omnigent.factory.beta.store import Doc


def proposal_order(doc: Doc) -> tuple[int, str]:
    """Where a proposal falls among its session's: when it was proposed, in nanoseconds,
    then its id, so two proposed at the same moment still have one order. One an older
    server made has only the second it was proposed, kept if that server marked it."""
    proposed_ns, proposed_at = doc.payload.get("proposed_ns"), doc.payload.get("proposed_at")
    if isinstance(proposed_ns, int):
        return proposed_ns, doc.key
    seconds = proposed_at if isinstance(proposed_at, int) else doc.updated_at
    return seconds * 1_000_000_000, doc.key


def replaced_among(docs: list[Doc]) -> set[str]:
    """Keys of *docs* that a newer proposal from their session replaced: one waits among
    them, or an older server marked it so."""
    latest: dict[str, tuple[int, str]] = {}
    for doc in docs:
        if isinstance(session := doc.payload.get("source_session_id"), str):
            latest[session] = max(latest.get(session, proposal_order(doc)), proposal_order(doc))
    return {
        doc.key
        for doc in docs
        if isinstance(doc.payload.get("replaced_by"), str)
        or (
            isinstance(session := doc.payload.get("source_session_id"), str)
            and latest[session] > proposal_order(doc)
        )
    }
