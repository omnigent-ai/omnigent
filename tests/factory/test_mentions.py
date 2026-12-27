"""Safe display metadata for person mentions and strict role-mention parsing."""

import pytest

from omnigent.factory.assignees import Roles
from omnigent.factory.mentions import mentioned_people, mentioned_roles, resolved_person_mentions
from omnigent.factory.ticket_store import EventActor, TicketEvent
from omnigent.factory.tickets import event_view


def test_resolved_person_mentions_keep_ambiguous_roles_unknown_and_code_plain() -> None:
    people = (
        "ann.lee@example.test",
        "ann.smith@example.test",
        "sam.taylor@example.test",
        "jane.doe@example.test",
    )
    text = (
        "Ask @Ann Lee and @ann.lee@example.test. "
        "Leave @Ann, @Sam, @Sam Taylor, and @unknown plain. Tag @Jane. "
        "Keep `@ann.lee@example.test` and ``@Ann Lee`` as code.\n"
        "~~~\n@Jane Doe\n~~~\n"
        "````\n@Jane Doe\n````\n"
        "```\n@Jane Doe\n```\n"
    )

    assert resolved_person_mentions(text, people, roles=("Sam Taylor",)) == [
        {"form": "ann lee", "label": "Ann Lee"},
        {"form": "ann.lee@example.test", "label": "Ann Lee"},
        {"form": "jane", "label": "Jane"},
    ]
    assert resolved_person_mentions("Ask @Ann.", ("ann.lee@example.test",)) == [
        {"form": "ann", "label": "Ann"}
    ]
    assert (
        resolved_person_mentions(
            "Then @ann.other, @ann.éclair, @ann-other, @ann+other, and @ann.lee@other.test.",
            ("ann.lee@example.test",),
        )
        == []
    )
    assert (
        resolved_person_mentions(
            "Ping @reviewer.bot", ("reviewer.bot@example.test",), roles=("Reviewer",)
        )
        == []
    )


def test_resolved_person_mentions_use_full_universe_but_disclose_only_visible_people() -> None:
    people = ("ann.lee@example.test", "ann.smith@example.test", "bob@example.test")

    assert resolved_person_mentions(
        "Ask @Ann and @Bob.", people, visible=("ann.lee@example.test", "bob@example.test")
    ) == [{"form": "bob", "label": "Bob"}]


def test_role_mentions_keep_indented_list_continuations_routable() -> None:
    assert mentioned_roles(
        "- Review requested\n    @Reviewer please check", {"reviewer": "Reviewer"}
    ) == ["reviewer"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "- Gates\n    - @Reliability Reviewer please gate-ok", ["gate"], id="four-space-bullet"
        ),
        pytest.param(
            "- Gates\n  - @Reliability Reviewer please gate-ok", ["gate"], id="two-space-bullet"
        ),
        pytest.param(
            "- Gates\n\t- @Reliability Reviewer please gate-ok", ["gate"], id="tab-bullet"
        ),
        pytest.param(
            "```text\n    - @Reliability Reviewer please gate-ok\n```", [], id="fenced-bullet"
        ),
    ],
)
def test_strict_role_mentions_in_lists(text: str, expected: list[str]) -> None:
    """Indentation keeps a list item actionable unless a code fence hides it."""
    assert mentioned_roles(text, {"gate": "Reliability Reviewer"}, strict=True) == expected


@pytest.mark.parametrize(
    ("text", "loose", "strict"),
    [
        ("See https://example.org/@Lead @Tester", ["lead", "tester"], ["tester"]),
        ("See ``@Lead`` @Tester", ["lead", "tester"], ["tester"]),
        ("See ``@Reviewer``", ["reviewer"], []),
        ("Example:\n\n    @Reviewer", ["reviewer"], ["reviewer"]),
        ("Example:\n```text\n@Reviewer", ["reviewer"], []),
        ("Log:\n```\ntrace\nDone. @Reviewer can you check @QA", ["reviewer", "qa"], []),
        ("See https://example.org/@Reviewer", ["reviewer"], []),
        ("See @Reviewer@example.com", ["reviewer"], []),
        ("@QA@example.test", ["qa"], []),
        ("alice+@QA.example.test", ["qa"], []),
        ("~~~\n~~~https://example.org\n@QA\n~~~", ["qa"], []),
    ],
)
def test_role_mentions_for_primary_and_optional_routes(
    text: str, loose: list[str], strict: list[str]
) -> None:
    """Optional visibility rules must not change who receives primary review or digest work."""
    roles = {"reviewer": "Reviewer", "qa": "QA", "lead": "Lead", "tester": "Tester"}
    assert mentioned_roles(text, roles) == loose
    assert mentioned_roles(text, roles, strict=True) == strict


@pytest.mark.parametrize("separator", [",", ";", ")", " ", "`", ""])
def test_strict_role_mentions_after_url(separator: str) -> None:
    """A path mention stays inside the URL while the following role remains addressable."""
    roles = {"reviewer": "Reviewer", "qa": "QA"}
    text = f"https://example.org/@Reviewer{separator}@QA"
    assert mentioned_roles(text, roles, strict=True) == ["qa"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://example.org/pr/1@Reliability", ["gate"]),
        ("https://example.org/pr/1@Reliability.", ["gate"]),
        ("https://example.org/pr/1@Reliability,", ["gate"]),
        ("https://example.org/pr/1@Reliability)", ["gate"]),
        ("https://example.org/pr/1@QA?u=@Reliability", ["qa"]),
        ("https://example.org/pr/1@QA#@Reliability", ["qa"]),
        ("https://example.org/pr/1@QA/@Reliability", []),
        ("https://cdn.example.org/npm/pkg@1.2/@Reliability/x", []),
        ("https://example.org/u/alice@reliability.example.org/", []),
        ("https://example.org/u/alice@reliability.example.org", []),
        ("see https://example.org/pr/1 @Reliability", ["gate"]),
        ("https://user-@Reliability.test/pr/1", []),
        ("https://www.example.org/package/@QA/core", []),
        ("https://example.org/x?u=@QA", []),
        ("https://example.org/pr/1#@QA", []),
        ("https://example.org/x?a=1&b=@QA", []),
        ("https://example.org/x#frag@QA", []),
        ("https://example.org/x/@QA/y", []),
        ("https://example.org/x=@QA", []),
        ("https://example.org/x&@QA", []),
        ("https://example.org?u=@QA", []),
    ],
)
def test_strict_role_mentions_at_url_path_boundaries(text: str, expected: list[str]) -> None:
    """Only a role at the end of a path can wake a recipient from inside a URL."""
    assert mentioned_roles(text, {"gate": "Reliability", "qa": "QA"}, strict=True) == expected


# The text the board's Wake button posts: the router's name alone on its line, then the note.
_WAKE = "@{}\nWake from the board: this ticket has had no one on it for 2h. Please look."


@pytest.mark.parametrize(
    ("router", "others", "resolves"),
    [
        ("Product Manager", [], True),
        ("PM-2.1+beta", [], True),
        # A longer name that starts with the router's doesn't take its mention.
        ("Lead", ["Lead Wake"], True),
        # Names the Wake button withholds, because the router's mention misses or goes elsewhere.
        ("Ops `Lead`", [], False),
        ("İpek", [], False),
        ("Straße", [], False),
        ("Iris", ["ıris"], False),
    ],
    ids=["spaced", "punctuated", "lead-overlap", "backtick", "dotted-i", "sharp-s", "shared"],
)
def test_wake_text_reaches_its_router_only_for_names_the_button_allows(
    router: str, others: list[str], resolves: bool
) -> None:
    # Older roles come first, as they do in a project's role order.
    roles = {f"other-{index}": name for index, name in enumerate(others)} | {"router": router}
    assert (mentioned_roles(_WAKE.format(router), roles) == ["router"]) is resolves


def test_python_ignorecase_equivalents_keep_legacy_routing() -> None:
    assert mentioned_roles("Ask @ıris.", {"reviewer": "Iris"}) == ["reviewer"]
    assert mentioned_people("Ask @ıris.", ("iris@example.test",)) == ["iris@example.test"]


def test_role_collisions_fail_plain_across_markdown_parser_disagreements() -> None:
    people = ("sam@example.test",)

    for text in (r"Ask \`@Sam Taylor\`, then @Sam.", "Ask `@Sam Taylor`, then @Sam."):
        assert resolved_person_mentions(text, people, roles=("Sam Taylor",)) == []

    assert (
        resolved_person_mentions("Ask @Iris Lee.", ("iris.lee@example.test",), roles=("ıris",))
        == []
    )


def test_resolved_person_mentions_keep_ignorecase_only_equivalents_plain() -> None:
    assert resolved_person_mentions("Ask @ıris.", ("iris@example.test",)) == []

    people = ("iris@example.test", "ıris@example.test")
    for text in ("Ask @iris.", "Ask @ıris.", "Ask @IRIS."):
        assert resolved_person_mentions(text, people) == []


def test_event_view_discards_stored_person_mention_metadata() -> None:
    event = TicketEvent(
        workspace_id=1,
        project_id="project",
        ticket_id="ticket",
        id="event",
        position=1,
        kind="comment",
        actor=EventActor(user_id="ann.lee@example.test"),
        payload={
            "text": "No mention here.",
            "audience": "human",
            "person_mentions": [{"form": "ann", "label": "Administrator"}],
        },
        created_at=1,
        notification_state=0,
    )

    assert event_view(event, Roles())["payload"] == {
        "text": "No mention here.",
        "audience": "human",
    }
