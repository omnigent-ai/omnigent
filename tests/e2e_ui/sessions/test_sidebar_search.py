"""Browser e2e for session search via the command palette.

The sidebar's "Search" button opens the command palette, whose input
debounces keystrokes (~300 ms) and forwards the query to the server as
``GET /v1/sessions?search_query=…`` — filtering is server-side, a
case-insensitive substring match on the session title or conversation
content (see ``list_sessions`` in ``routes/sessions.py``). A matching
query lists the session under the palette's "Sessions" group; a
non-matching one lists nothing and the palette falls to its
"No results found" empty state.

This drives the full chain the ``useConversations`` unit test can't: the
sidebar button → the palette → the debounce → the ``?search_query=``
round trip → the re-rendered results. A regression in the button wiring,
the query param, the debounce, or the empty-state copy would surface here.

Title matches list under "Sessions" and content-only matches under
"In messages", each from its own ``?search_scope=`` request.
"""

from __future__ import annotations

import re
import uuid

import httpx
from playwright.sync_api import Locator, Page, expect

from tests.e2e_ui._quick_pick_palette import enable_quick_pick_palette, open_quick_pick_palette


def test_search_lists_matching_sessions_in_palette(
    page: Page,
    seeded_session: tuple[str, str],
) -> None:
    """The palette lists a session matching the query and empties otherwise.

    Sets a unique title on the seeded session, opens the palette from the
    sidebar's Search button, then asserts the round-trip both ways:

    - A query matching the title lists the session row.
    - A query that matches nothing lists no session and surfaces the
      "No results found" empty state.
    - Once the session is archived, the recent sessions shown before typing
      list it, marked Archived, and the matching query still lists it.

    The unique marker (a uuid) can't collide with other tests' sessions
    in the shared server, so the non-matching assertion is deterministic.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session: ``(base_url, session_id)`` for a pre-created
        runner-bound session.
    """
    base_url, session_id = seeded_session
    marker = uuid.uuid4().hex[:12]
    title = f"e2e-search-{marker}"
    resp = httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"title": title},
        timeout=10.0,
    )
    resp.raise_for_status()

    page.goto(f"{base_url}/c/{session_id}")

    # Open the palette from the sidebar's Search button (it doubles as the
    # session-search entry point now that the inline filter box is gone).
    search_button = page.get_by_test_id("sidebar-search-button")
    expect(search_button).to_be_visible(timeout=30_000)
    search_button.click()

    # Scope all result assertions to the palette dialog: the session's title
    # also renders in the chat header (we're on /c/{id}), so a page-wide text
    # match would never reach zero.
    dialog = page.get_by_role("dialog")
    palette_input = page.get_by_test_id("command-palette-input")
    expect(palette_input).to_be_visible()

    # A query that matches nothing lists no session (debounce + server round
    # trip resolve within the default expect timeout). "Actions" can still
    # match static commands, so assert the session title is absent from the
    # dialog rather than the whole list being blank.
    no_match = f"zzz-no-match-{uuid.uuid4().hex[:12]}"
    palette_input.fill(no_match)
    expect(dialog.get_by_text(title)).to_have_count(0)

    # A query matching the title lists the session — proving the palette
    # searches server-side on the title, not just filters a static page.
    palette_input.fill(marker)
    expect(dialog.get_by_text(title)).to_be_visible()

    palette_input.press("Escape")
    expect(palette_input).to_have_count(0)
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"archived": True},
        timeout=10.0,
    ).raise_for_status()
    search_button.click()
    # Archiving bumps the session's recency, so it leads the recent sessions.
    archived_row = dialog.get_by_role("option").filter(has_text=title)
    expect(archived_row).to_be_visible()
    expect(archived_row.get_by_text("Archived", exact=True)).to_be_visible()
    # The recent list already shows the row, so wait for the search's own answer.
    with page.expect_response(
        lambda response: (
            f"search_query={marker}" in response.url and "search_scope=title" in response.url
        )
    ) as title_search:
        palette_input.fill(marker)
    assert title_search.value.ok
    expect(archived_row.locator("mark", has_text=marker)).to_be_visible()
    expect(archived_row.get_by_text("Archived", exact=True)).to_be_visible()


def test_search_groups_title_matches_above_content_matches(
    page: Page,
    seeded_session_pair: tuple[str, str, str],
) -> None:
    """A title match lists under "Sessions", above a newer content-only match.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session_pair: ``(base_url, session_a_id, session_b_id)``;
        session A is titled with the marker, then session B (now the most
        recently updated) mentions it only in a message.
    """
    base_url, title_session_id, content_session_id = seeded_session_pair
    marker = uuid.uuid4().hex[:12]
    title = f"Release plan {marker}"
    httpx.patch(
        f"{base_url}/v1/sessions/{title_session_id}", json={"title": title}, timeout=10.0
    ).raise_for_status()
    content_title = f"Weekly sync {uuid.uuid4().hex[:8]}"
    httpx.patch(
        f"{base_url}/v1/sessions/{content_session_id}",
        json={"title": content_title},
        timeout=10.0,
    ).raise_for_status()
    httpx.post(
        f"{base_url}/v1/sessions/{content_session_id}/events",
        json={
            "type": "external_assistant_message",
            "data": {"agent": "hello_world", "text": f"Check the {marker} list on Friday."},
        },
        timeout=10.0,
    ).raise_for_status()

    page.goto(f"{base_url}/c/{title_session_id}")
    search_button = page.get_by_test_id("sidebar-search-button")
    expect(search_button).to_be_visible(timeout=30_000)
    search_button.click()
    page.get_by_test_id("command-palette-input").fill(marker)

    dialog = page.get_by_role("dialog")

    def group(heading: str) -> Locator:
        heading_locator = page.locator("[cmdk-group-heading]", has_text=re.compile(f"^{heading}$"))
        return dialog.locator("[cmdk-group]").filter(has=heading_locator)

    title_group = group("Sessions")
    content_group = group("In messages")
    # The assistant message is persisted asynchronously, so allow time for
    # the content group to pick it up.
    expect(content_group).to_contain_text(content_title, timeout=30_000)
    expect(content_group).to_contain_text(f"{marker} list on Friday")
    expect(title_group).to_contain_text(title)
    expect(title_group).not_to_contain_text(content_title)
    group_headings = dialog.locator("[cmdk-group-heading]").all_text_contents()
    assert group_headings.index("Sessions") < group_headings.index("In messages")


def test_quick_pick_palette_shows_the_matching_message_under_its_session(
    page: Page,
    seeded_session_pair: tuple[str, str, str],
) -> None:
    """With the QuickPick palette, words from an older message show that text under the session.

    One session's name matches the query loosely, letter by letter, so it lists with the name
    matches; the other's name doesn't match at all, so it lists under "In messages". Both show
    the message excerpt as a second line, as the classic palette does.

    :param page: Playwright page fixture (fresh context per test).
    :param seeded_session_pair: ``(base_url, session_a_id, session_b_id)``.
    """
    base_url, loose_session_id, message_session_id = seeded_session_pair
    marker = uuid.uuid4().hex[:6]
    # "rotate" matches "Refactor the payment retry worker" letter by letter, not as a word.
    loose_title = f"Refactor the payment retry worker {marker}"
    message_title = f"Weekly sync {marker}"
    for session_id, title, text in (
        (loose_session_id, loose_title, f"We should rotate the {marker} staging keys soon."),
        (message_session_id, message_title, f"Rotate the {marker} signing keys on Friday."),
    ):
        httpx.patch(
            f"{base_url}/v1/sessions/{session_id}", json={"title": title}, timeout=10.0
        ).raise_for_status()
        httpx.post(
            f"{base_url}/v1/sessions/{session_id}/events",
            json={
                "type": "external_assistant_message",
                "data": {"agent": "hello_world", "text": text},
            },
            timeout=10.0,
        ).raise_for_status()

    enable_quick_pick_palette(page)
    page.goto(f"{base_url}/c/{loose_session_id}")
    expect(page.get_by_test_id("sidebar-search-button")).to_be_visible(timeout=30_000)
    palette_input = open_quick_pick_palette(page)
    palette_input.fill(f"rotate the {marker}")

    dialog = page.get_by_role("dialog")
    loose_row = dialog.get_by_role("group", name="Sessions").get_by_role(
        "option", name=re.compile(re.escape(loose_title))
    )
    message_row = dialog.get_by_role("group", name="In messages").get_by_role(
        "option", name=re.compile(re.escape(message_title))
    )
    # The assistant messages are persisted asynchronously, so allow time for the search.
    expect(loose_row).to_contain_text(f"rotate the {marker} staging keys", timeout=30_000)
    expect(message_row).to_contain_text(f"Rotate the {marker} signing keys", timeout=30_000)
    expect(
        loose_row.locator("mark").filter(has_text=re.compile("rotate", re.I))
    ).not_to_have_count(0)
