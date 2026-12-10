"""Safe display metadata for person mentions."""

from omnigent.factory.mentions import resolved_person_mentions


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
        "Keep `@ann.lee@example.test`, ``@Ann Lee``, ~~~\n@Ann Lee\n~~~, "
        "````\n@Ann Lee\n````, and ```\n@Ann Lee\n``` as code."
    )

    assert resolved_person_mentions(text, people, roles=("Sam Taylor",)) == [
        {"form": "ann lee", "label": "Ann Lee"},
        {"form": "ann.lee@example.test", "label": "Ann Lee"},
        {"form": "jane", "label": "Jane"},
    ]


def test_resolved_person_mentions_use_full_universe_but_disclose_only_visible_people() -> None:
    people = ("ann.lee@example.test", "ann.smith@example.test", "bob@example.test")

    assert resolved_person_mentions(
        "Ask @Ann and @Bob.", people, visible=("ann.lee@example.test", "bob@example.test")
    ) == [{"form": "bob", "label": "Bob"}]
