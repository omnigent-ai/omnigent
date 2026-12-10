"""``@`` mentions of people and roles in ticket text."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Set

_NAME_SPLIT = re.compile(r"[._\-+]+")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_RUN = re.compile(r"(?<!`)`+(?!`)")


def outside_code(text: str) -> str:
    """*text* with Markdown code blanked, so a quoted ``@name`` isn't a mention."""
    characters = list(text)
    offset = 0
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        marker = _FENCE.match(content)
        in_code = fence is not None
        if fence is None and marker is not None:
            candidate, info = marker.groups()
            if not (candidate[0] == "`" and "`" in info):
                fence = candidate
                in_code = True
        elif fence is not None and marker is not None:
            candidate, tail = marker.groups()
            if candidate[0] == fence[0] and len(candidate) >= len(fence) and not tail.strip():
                fence = None
        elif content.startswith(("    ", "\t")):
            in_code = True
        if in_code:
            for index in range(offset, offset + len(content)):
                characters[index] = " "
        offset += len(line)

    visible = "".join(characters)
    runs = list(_BACKTICK_RUN.finditer(visible))
    index = 0
    while index < len(runs):
        opener = runs[index]
        closer = next(
            (
                candidate
                for candidate in runs[index + 1 :]
                if len(candidate.group()) == len(opener.group())
            ),
            None,
        )
        if closer is None:
            index += 1
            continue
        characters[opener.start() : closer.end()] = " " * (closer.end() - opener.start())
        index = runs.index(closer) + 1
    return "".join(characters)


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
    return _first_mentions(text, _aliases(people, {role.casefold() for role in roles}))


def mentioned_roles(text: str, roles: Mapping[str, str]) -> list[str]:
    """The roles ``@``-mentioned by name in *text*, outside code, in order of first mention.

    *roles* maps each role's id to its name; names match as people's forms do.
    """
    if "@" not in text:
        return []
    return _first_mentions(
        outside_code(text), {name.casefold(): role_id for role_id, name in roles.items()}
    )


def resolved_person_mentions(
    text: str,
    people: Iterable[str],
    *,
    roles: Iterable[str] = (),
    visible: Iterable[str] | None = None,
) -> list[dict[str, str]]:
    """Safe person forms actually mentioned in *text*, with their display labels.

    Only unambiguous current project members are returned. Role-name collisions and
    mentions inside fenced or inline code stay ordinary text.
    """
    if "@" not in text:
        return []
    role_forms = {role.casefold(): role for role in roles}
    aliases = _aliases(people, set(role_forms))
    visible_text = outside_code(text)
    role_spans = _mention_spans(visible_text, role_forms)
    person_spans = _mention_spans(visible_text, aliases)
    contaminated = {
        form
        for start, end, form, _ in person_spans
        if any(role_start < end and start < role_end for role_start, role_end, _, _ in role_spans)
    }
    disclosed = None if visible is None else set(visible)
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, _, form, user_id in person_spans:
        if (
            form in contaminated
            or form in seen
            or (disclosed is not None and user_id not in disclosed)
        ):
            continue
        seen.add(form)
        display = person_display_name(user_id)
        label = (
            display.split(" ", 1)[0] if form == display.split(" ", 1)[0].casefold() else display
        )
        found.append({"form": form, "label": label})
    return found


def _first_mentions(text: str, forms: Mapping[str, str]) -> list[str]:
    """What *forms* (casefolded form to what it names) ``@``-mention in *text*, in order."""
    return list(dict.fromkeys(named for _, _, _, named in _mention_spans(text, forms)))


def _mention_spans(text: str, forms: Mapping[str, str]) -> list[tuple[int, int, str, str]]:
    """Non-overlapping mention spans as ``(start, end, form, named)``, in text order."""
    spans: list[tuple[int, int, str, str]] = []
    for form, named in sorted(forms.items(), key=lambda item: -len(item[0])):
        pattern = re.compile(rf"(?<![\w@])@{re.escape(form)}(?![\w])", re.IGNORECASE)
        for match in pattern.finditer(text):
            if not any(start < match.end() and match.start() < end for start, end, _, _ in spans):
                spans.append((match.start(), match.end(), form, named))
    return sorted(spans)
