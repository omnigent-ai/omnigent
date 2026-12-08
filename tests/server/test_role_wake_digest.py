import pytest

from omnigent.server.role_wake_digest import (
    RoleWakeDigest,
    digest_stable_id,
    held_turns_message,
    role_wake_digest,
)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, None),
        ({}, None),
        ({"role_wake_digest": {}}, None),
        ({"role_wake_digest": {"minutes": 0}}, None),
        ({"role_wake_digest": {"minutes": -5}}, None),
        ({"role_wake_digest": {"minutes": True}}, None),
        ({"role_wake_digest": {"minutes": "12"}}, None),
        ({"role_wake_digest": {"minutes": float("nan")}}, None),
        ({"role_wake_digest": 12}, None),
        ({"role_wake_digest": {"minutes": 12}}, RoleWakeDigest(seconds=720.0)),
        ({"role_wake_digest": {"minutes": 0.25}}, RoleWakeDigest(seconds=60.0)),
        ({"role_wake_digest": {"minutes": 500}}, RoleWakeDigest(seconds=3600.0)),
        (
            {"role_wake_digest": {"minutes": 10, "lead": True}},
            RoleWakeDigest(seconds=600.0, lead=True),
        ),
        ({"role_wake_digest": {"minutes": 10, "lead": "yes"}}, RoleWakeDigest(seconds=600.0)),
    ],
)
def test_the_setting_is_off_unless_minutes_is_a_positive_number(config, expected) -> None:
    assert role_wake_digest(config) == expected


def test_one_held_turn_goes_as_it_is_and_several_keep_every_text_in_order() -> None:
    assert held_turns_message(["Only one"]) == "Only one"
    assert digest_stable_id(["a" * 32]) == "a" * 32
    message = held_turns_message(["First", "Second"])
    assert "2 routine updates" in message
    assert message.index("--- 1 of 2 ---\nFirst") < message.index("--- 2 of 2 ---\nSecond")
    assert digest_stable_id(["b" * 32, "a" * 32]) == digest_stable_id(["a" * 32, "b" * 32])
    assert len(digest_stable_id(["a" * 32, "b" * 32])) == 32
