"""``@`` mentions of people in ticket text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Set

_NAME_SPLIT = re.compile(r"[._\-+]+")


def person_display_name(user_id: str) -> str:
    """A readable name from a sign-in id: ``ann.lee@example.com`` reads ``Ann Lee``."""
    words = [word for word in _NAME_SPLIT.split(user_id.split("@", 1)[0]) if word]
    return " ".join(word[:1].upper() + word[1:] for word in words) or user_id


def _aliases(people: Iterable[str], taken: Set[str]) -> dict[str, str]:
    """Each ``@`` form that names exactly one of *people*, casefolded, to that person.

    Everyone matches their full sign-in id and its local part; a display name or
    first name matches only when no one else shares it. A form in *taken*, a role's
    name, names the role instead.
    """
    owners: dict[str, set[str]] = {}
    for user_id in people:
        display = person_display_name(user_id)
        for form in (user_id, user_id.split("@", 1)[0], display, display.split(" ", 1)[0]):
            owners.setdefault(form.casefold(), set()).add(user_id)
    return {
        form: next(iter(named))
        for form, named in owners.items()
        if len(named) == 1 and form not in taken
    }


def mentioned_people(text: str, people: Iterable[str], *, roles: Iterable[str] = ()) -> list[str]:
    """The *people* ``@``-mentioned in *text*, in order of first mention.

    Forms match case-insensitively and whole-word, longest first, so ``@Ann Lee``
    isn't also read as ``@Ann``. An ``@`` inside a word, as in an email, is ignored,
    and a role's name in *roles* never names a person.
    """
    if "@" not in text:
        return []
    taken = {role.casefold() for role in roles}
    spans: list[tuple[int, int, str]] = []
    aliases = _aliases(people, taken)
    for form, user_id in sorted(aliases.items(), key=lambda item: -len(item[0])):
        pattern = re.compile(rf"(?<![\w@])@{re.escape(form)}(?![\w])", re.IGNORECASE)
        for match in pattern.finditer(text):
            if not any(start < match.end() and match.start() < end for start, end, _ in spans):
                spans.append((match.start(), match.end(), user_id))
    return list(dict.fromkeys(user_id for _, _, user_id in sorted(spans)))
