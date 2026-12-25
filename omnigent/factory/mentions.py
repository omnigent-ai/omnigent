"""``@`` mentions of people and roles in ticket text."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Set

_NAME_SPLIT = re.compile(r"[._\-+]+")
_LEGACY_CODE = re.compile(r"```[\s\S]*?```|`[^`\n]*`")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BACKTICK_RUN = re.compile(r"(?<!`)`+(?!`)")
_URL = re.compile(r"https?://[^\s`,;)]+", re.IGNORECASE)
_EMAIL_MENTION = re.compile(r"@[\w.+-]+@[\w.-]+|(?<=[.+-])@[\w-]+\.[\w.-]+")
_PYTHON_IGNORECASE_I = str.maketrans({"ı": "i", "İ": "i"})


def _after_url(match: re.Match[str]) -> str:
    # Only a handle ending the path counts, so ? and # hide everything that follows.
    url = match.group().partition("?")[0].partition("#")[0]
    path = url.partition("://")[2].partition("/")[2].rstrip(".!:")
    for index in range(1, len(path)):
        if path[index] == "@" and path[index - 1] not in "/=&@":
            handle = path[index:]
            return " " + handle if re.fullmatch(r"@[\w-]+", handle) else " "
    return " "


def outside_code(text: str) -> str:
    """Blank code using the long-standing notification-routing rules."""
    return _LEGACY_CODE.sub(" ", text)


def outside_markdown_code(text: str) -> str:
    """Blank fenced and inline Markdown code used by presentation metadata."""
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
        if in_code:
            for index in range(offset, offset + len(content)):
                characters[index] = " "
        offset += len(line)

    visible = "".join(characters)
    runs = list(_BACKTICK_RUN.finditer(visible))
    next_run_with_length: list[int | None] = [None] * len(runs)
    last_run_with_length: dict[int, int] = {}
    for run_index in range(len(runs) - 1, -1, -1):
        length = len(runs[run_index].group())
        next_run_with_length[run_index] = last_run_with_length.get(length)
        last_run_with_length[length] = run_index
    index = 0
    while index < len(runs):
        opener = runs[index]
        closer_index = next_run_with_length[index]
        if closer_index is None:
            index += 1
            continue
        closer = runs[closer_index]
        characters[opener.start() : closer.end()] = " " * (closer.end() - opener.start())
        index = closer_index + 1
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


def _presentation_aliases(people: Iterable[str], taken: Set[str]) -> dict[str, str]:
    """Aliases unambiguous under the broader matching used for display metadata."""
    owners: dict[str, set[str]] = {}
    forms: dict[str, set[str]] = {}
    for user_id in people:
        display = person_display_name(user_id)
        for form in (user_id, user_id.split("@", 1)[0], display, display.split(" ", 1)[0]):
            equivalent = _mention_equivalence_key(form)
            owners.setdefault(equivalent, set()).add(user_id)
            forms.setdefault(equivalent, set()).add(form.casefold())
    taken_forms = {_mention_equivalence_key(form) for form in taken}
    return {
        form: next(iter(owners[equivalent]))
        for equivalent, canonical_forms in forms.items()
        if len(owners[equivalent]) == 1 and equivalent not in taken_forms
        for form in canonical_forms
    }


def _mention_equivalence_key(form: str) -> str:
    """A conservative ambiguity key for forms matched with Python IGNORECASE."""
    return form.translate(_PYTHON_IGNORECASE_I).casefold().replace("i\u0307", "i")


def mentioned_people(text: str, people: Iterable[str], *, roles: Iterable[str] = ()) -> list[str]:
    """The *people* ``@``-mentioned in *text*, in order of first mention.

    Forms match case-insensitively and whole-word, longest first, so ``@Ann Lee``
    isn't also read as ``@Ann``. An ``@`` inside a word, as in an email, is ignored,
    and a role's name in *roles* never names a person.
    """
    if "@" not in text:
        return []
    return _first_mentions(text, _aliases(people, {role.casefold() for role in roles}))


def mentioned_roles(text: str, roles: Mapping[str, str], *, strict: bool = False) -> list[str]:
    """The roles ``@``-mentioned by name in *text*, outside code, in order of first mention.

    *roles* maps each role's id to its name; names match as people's forms do.
    Strict routing ignores fenced and inline code, URLs and email-like tokens in agent comments.
    """
    if "@" not in text:
        return []
    # Blanking a URL first could turn a line inside a code block into a closing fence.
    visible = (
        _EMAIL_MENTION.sub(" ", _URL.sub(_after_url, outside_markdown_code(text)))
        if strict
        else outside_code(text)
    )
    return _first_mentions(visible, {name.casefold(): role_id for role_id, name in roles.items()})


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
    return person_mention_resolver(people, roles=roles, visible=visible)(text)


def person_mention_resolver(
    people: Iterable[str],
    *,
    roles: Iterable[str] = (),
    visible: Iterable[str] | None = None,
) -> Callable[[str], list[dict[str, str]]]:
    """Build a reusable safe person-mention resolver for a page of ticket text."""
    role_forms = {role.casefold(): role for role in roles}
    aliases = _presentation_aliases(people, set(role_forms))
    role_matcher = _MentionMatcher(role_forms)
    person_matcher = _MentionMatcher(aliases, reject_identifier_suffix=True)
    disclosed = None if visible is None else set(visible)

    def resolve(text: str) -> list[dict[str, str]]:
        if "@" not in text:
            return []
        visible_text = outside_markdown_code(text)
        # Prefer a plain-text fallback to ever chipping a role-looking occurrence.
        # Raw spans stay position-aligned with the blanked presentation text.
        role_spans = role_matcher.matched_spans(text)
        raw_person_spans = person_matcher.spans(text)
        person_spans = person_matcher.spans(visible_text)
        contaminated = {
            form
            for start, end, form, _ in raw_person_spans
            if any(role_start < end and start < role_end for role_start, role_end in role_spans)
        }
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
                display.split(" ", 1)[0]
                if form == display.split(" ", 1)[0].casefold()
                else display
            )
            found.append({"form": form, "label": label})
        return found

    return resolve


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


class _MentionMatcher:
    """One compiled matcher for a canonical set of case-insensitive mention forms."""

    def __init__(
        self, forms: Mapping[str, str], *, reject_identifier_suffix: bool = False
    ) -> None:
        ordered = sorted(forms.items(), key=lambda item: (-len(item[0]), item[0]))
        alternatives = [re.escape(form) for form, _ in ordered]
        self._forms = dict(forms)
        trailing_boundary = r"(?![\w]|[.+@-]+[\w])" if reject_identifier_suffix else r"(?![\w])"
        self._pattern = (
            re.compile(
                rf"(?=(?<![\w@])@(?P<form>{'|'.join(alternatives)}){trailing_boundary})",
                re.IGNORECASE,
            )
            if alternatives
            else None
        )

    def spans(self, text: str) -> list[tuple[int, int, str, str]]:
        spans: list[tuple[int, int, str, str]] = []
        for start, end, captured in self._matches(text):
            form = captured.casefold()
            if form not in self._forms:
                continue
            named = self._forms[form]
            spans.append((start, end, form, named))
        return spans

    def matched_spans(self, text: str) -> list[tuple[int, int]]:
        """Every role-looking span, including Python-only IGNORECASE equivalents."""
        return [(start, end) for start, end, _ in self._matches(text)]

    def _matches(self, text: str) -> list[tuple[int, int, str]]:
        if self._pattern is None or "@" not in text:
            return []
        matches: list[tuple[int, int, str]] = []
        for match in self._pattern.finditer(text):
            captured = match.group("form")
            form_start, end = match.span("form")
            start = form_start - 1
            if matches and start < matches[-1][1]:
                continue
            matches.append((start, end, captured))
        return matches
