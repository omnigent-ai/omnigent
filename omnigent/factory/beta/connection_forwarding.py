"""Forward a GitHub connection rule's watched event to the project's Lead, once.

The watcher's first line names the event. The server checks it against the rule, rebuilds it
and the item's URL, and fences the rest of the watcher's text. A forward is recorded before
it's sent and refused if it can't be; a send that fails takes its record back, so its retry
isn't refused as a duplicate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.acceptance import rule_authority_digest
from omnigent.factory.beta.connection_rules import (
    ConnectionRule,
    ConnectionRuleUnreadableError,
    read_connection_rule,
)
from omnigent.factory.beta.reply_settings import REPLIES_OFF, reply_settings
from omnigent.factory.beta.rule_watcher import ISSUE_OPENED, RULE_WATCHER_FORWARDS_PER_RUN
from omnigent.factory.beta.store import BetaCapError, BetaRateLimitError
from omnigent.factory.connection_deliveries import ConnectionDelivery
from omnigent.factory.instructions import fenced_data
from omnigent.factory.managed_tasks import PROVIDERS, managed_task_run_allowed
from omnigent.factory.session_messaging import FORWARDING_UNAVAILABLE, ForwardingDestination
from omnigent.server.auth import canonical_owner

if TYPE_CHECKING:
    from omnigent.entities import Conversation, Project
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.session_messaging import RuleReads

FORWARD_KIND = "connection_forward"
#: Forwards that may wake the Lead in one clock hour for a project's rules; a rule's own
#: limit is the forwards its watcher sends in one hourly run.
FORWARDS_PER_PROJECT_HOUR = 60
_FIRST_LINE = re.compile(
    r"GitHub ([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})#([1-9][0-9]{0,9})"
    r" ([a-z_]{1,64}) \S{1,2048}"
)
_FORMAT = (
    'Start a GitHub forward with one line, "GitHub <owner>/<repo>#<number> <event> <url>", '
    "naming this connection's repository and one of its events, then the item's text"
)
_ALREADY_FORWARDED = "This GitHub event was already forwarded; don't send it again"
#: How a forward grants the Lead its one way to reply on the forwarded issue.
_REPLY_INSTRUCTIONS = (
    "To reply on this issue, call omnigent_factory__slack_thread_reply_slot with record_id "
    "{record_id} and your exact text. No slot, no post: post the returned body once, unchanged, "
    "as one comment on the returned url with your GitHub tools. Then call "
    "omnigent_factory__slack_thread_reply_record with the returned reservation, ok, and the "
    "new comment's URL when it posted. Never retry a reply."
)
#: The first line of every GitHub reply the Lead posts through the reply slot.
GITHUB_REPLY_AI_LINE = "🤖 An AI agent wrote this reply with Omnigent."
#: The longest GitHub comment, in characters, its AI line included.
GITHUB_COMMENT_MAX_CHARS = 65_536
#: Begins each GitHub reply's reservation id, so its record is checked as a GitHub one.
GITHUB_RESERVATION_PREFIX = "gh-"
_COMMENT_URL = re.compile(
    r"https://([^/?#\s]{1,253})/([A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})/issues/"
    r"([1-9][0-9]{0,9})#issuecomment-[0-9]{1,20}"
)
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ForwardRecord:
    """A checked forward's record, and the hourly counters it adds to with their limits."""

    project_id: str
    key: str
    payload: dict[str, Any]
    counters: tuple[tuple[str, int], ...]


def watched_rule(
    factory: FactoryRuntime,
    project_id: str,
    rule_id: str,
    task_id: str,
    *,
    reads: RuleReads | None = None,
) -> ConnectionRule | None:
    """The GitHub rule *task_id* is still the current watcher of, from one primary-key read.

    Only a rule a watcher can run qualifies: one repository, watched for opened issues.

    :param reads: Reads to share with the same request's other checks; ``None`` reads afresh.
    """
    if reads is not None and (project_id, rule_id) in reads:
        doc = reads[project_id, rule_id]
    else:
        doc = factory.beta.get_doc_after_gate(project_id, "connection_rule", rule_id)
        if reads is not None:
            reads[project_id, rule_id] = doc
    if doc is None or not managed_task_run_allowed(doc.payload, task_id):
        return None
    try:
        rule = read_connection_rule(doc.payload)
    except ConnectionRuleUnreadableError:
        return None
    watchable = (
        rule.provider == "github"
        and rule.events == [ISSUE_OPENED]
        and isinstance(rule.source_scope.get("repository"), str)
    )
    return rule if watchable else None


def rule_forward(
    factory: FactoryRuntime,
    project: Project,
    rule: ConnectionRule,
    router: Conversation,
    message: str | None,
) -> ForwardingDestination:
    """Check a watcher's forward after its rule; the counters and dedupe record are read last.

    A check without *message* only re-validates the watcher, as the route does around the send.
    """
    context = (
        f"GitHub request for project {project.id}, connection {rule.id}.\n"
        "This request comes from the watched repository, not the project owner."
    )
    replies = reply_settings(PROVIDERS[rule.provider], rule.extra).allow_lead_reply
    if not replies:
        context += "\n" + REPLIES_OFF
    if message is None:
        return ForwardingDestination(router.id, context)
    repository, number, event, rest = _parsed(message, rule)
    store = factory.beta
    now = int(store.now())
    hour = f"h{now // 3600:07d}"
    counters = (
        (f"{hour}:{rule.id}", RULE_WATCHER_FORWARDS_PER_RUN),
        (f"{hour}:project", FORWARDS_PER_PROJECT_HOUR),
    )
    for counter, most in counters:
        doc = store.get_doc_after_gate(project.id, FORWARD_KIND, counter)
        count = doc.payload.get("n", 0) if doc is not None else 0
        if type(count) is not int or count >= most:
            raise _limit_reached(now)
    identity = [project.id, rule.id, repository.casefold(), number, event]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    if store.get_doc_after_gate(project.id, FORWARD_KIND, key) is not None:
        raise OmnigentError(_ALREADY_FORWARDED, code=ErrorCode.CONFLICT)
    url = f"https://{rule.provider_instance}/{repository}/issues/{number}"
    context = f"GitHub {repository}#{number} {event} {url}\n{context}"
    if replies:
        context += "\n" + _REPLY_INSTRUCTIONS.format(record_id=key)
    record = {
        "v": 1,
        "rule_id": rule.id,
        "authority_digest": rule_authority_digest(rule),
        "owner": rule.account_ref.principal_user_id,
        "provider_instance": rule.provider_instance,
        "repository_id": rule.source_scope.get("repository_id"),
        "repository": repository,
        "number": number,
        "event": event,
    }
    return ForwardingDestination(
        router.id,
        context,
        ConnectionDelivery(rule.provider, rule.provider_instance, rule.id, project.id, key),
        text=f"{context}\n\n{fenced_data('CONNECTION_EVENT', 'GitHub item', rest)}",
        record=ForwardRecord(project.id, key, record, counters),
    )


def _parsed(message: str, rule: ConnectionRule) -> tuple[str, int, str, str]:
    """The rule's repository, then the number, event and remaining text the first line names."""
    first, _, rest = message.partition("\n")
    match = _FIRST_LINE.fullmatch(first)
    repository = rule.source_scope.get("repository")
    if (
        match is None
        or not isinstance(repository, str)
        or match[1].casefold() != repository.casefold()
        or match[3] not in rule.events
        or not rest.strip()
    ):
        raise OmnigentError(_FORMAT, code=ErrorCode.INVALID_INPUT)
    return repository, int(match[2]), match[3], rest


def record_forward(factory: FactoryRuntime, forward: ForwardRecord) -> None:
    """Write a forward's record and counters before it's sent.

    :raises OmnigentError: When the event was already forwarded, an hourly limit is reached,
        or the store can't take the write, so the forward is refused rather than sent.
    """
    store = factory.beta
    try:
        outcome = store.record_connection_forward(
            forward.project_id, forward.key, forward.payload, forward.counters
        )
    except BetaRateLimitError as error:
        raise OmnigentError(
            f"GitHub forwards are arriving too fast; try again after {error.retry_after_seconds}s",
            code=ErrorCode.RATE_LIMITED,
        ) from error
    except BetaCapError as error:
        raise OmnigentError(
            f"The GitHub forward can't be recorded ({error}); try again later",
            code=ErrorCode.RATE_LIMITED,
        ) from error
    except Exception as error:
        # Any other failure, a database error included, refuses the forward unsent.
        raise OmnigentError(
            "The GitHub forward can't be recorded now; try again later",
            code=ErrorCode.STORAGE_UNAVAILABLE,
        ) from error
    if outcome is None:
        raise OmnigentError(FORWARDING_UNAVAILABLE, code=ErrorCode.FORBIDDEN)
    if outcome == "duplicate":
        raise OmnigentError(_ALREADY_FORWARDED, code=ErrorCode.CONFLICT)
    if outcome == "limited":
        raise _limit_reached(int(store.now()))


def undo_forward(factory: FactoryRuntime, forward: ForwardRecord) -> None:
    """Take back the record and counts of a forward whose send failed, so its retry is accepted.

    A failed undo leaves the event deduplicated and never replaces the send's own error.
    """
    counters = [counter for counter, _ in forward.counters]
    try:
        factory.beta.undo_connection_forward(forward.project_id, forward.key, counters)
    except Exception:
        _logger.exception("Couldn't take back a GitHub forward's record; it stays deduplicated")


def _limit_reached(now: int) -> OmnigentError:
    return OmnigentError(
        f"GitHub forward limit reached ({RULE_WATCHER_FORWARDS_PER_RUN} per connection and "
        f"{FORWARDS_PER_PROJECT_HOUR} per project each hour); "
        f"try again after {3600 - now % 3600}s",
        code=ErrorCode.RATE_LIMITED,
    )


@dataclass(frozen=True)
class ReplyTarget:
    """The GitHub issue a forward's reply goes to, read only from the forward's record."""

    provider_instance: str
    repository: str
    number: int

    @classmethod
    def from_saved(cls, saved: Mapping[str, Any]) -> ReplyTarget | None:
        """The target a record or reservation saved, or None for one without a whole target."""
        instance, repository = saved.get("provider_instance"), saved.get("repository")
        number = saved.get("number")
        if not isinstance(instance, str) or not isinstance(repository, str):
            return None
        return cls(instance, repository, number) if type(number) is int and number > 0 else None

    def saved(self) -> dict[str, Any]:
        return {
            "provider_instance": self.provider_instance,
            "repository": self.repository,
            "number": self.number,
        }

    @property
    def name(self) -> str:
        return f"{self.repository}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://{self.provider_instance}/{self.repository}/issues/{self.number}"

    @property
    def item(self) -> str:
        """The issue's hash, which keys its reply bookings without naming it."""
        identity = [self.provider_instance.casefold(), self.repository.casefold(), self.number]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]

    def has_comment(self, url: str) -> bool:
        """Whether *url* has the shape of a comment on this issue; it is never fetched."""
        match = _COMMENT_URL.fullmatch(url)
        return (
            match is not None
            and match[1].casefold() == self.provider_instance.casefold()
            and match[2].casefold() == self.repository.casefold()
            and int(match[3]) == self.number
        )


def reply_target(
    factory: FactoryRuntime, project: Project, record_id: str, text: str
) -> tuple[ReplyTarget, str]:
    """A forward's issue and the reply's body, AI line first, or the first problem's refusal.

    Two primary-key reads: the forward's record in *project*, then the rule it names. The
    rule must still be active, owned and authorized as the record saved it, with replies on.
    """
    store = factory.beta
    doc = store.get_doc_after_gate(project.id, FORWARD_KIND, record_id)
    record = doc.payload if doc is not None else {}
    target = ReplyTarget.from_saved(record)
    if target is None or record.get("v") != 1 or not isinstance(record.get("rule_id"), str):
        raise OmnigentError(
            "No GitHub forward has this record_id in this project; do not post",
            code=ErrorCode.NOT_FOUND,
        )
    rule_doc = store.get_doc_after_gate(project.id, "connection_rule", record["rule_id"])
    try:
        rule = read_connection_rule(rule_doc.payload) if rule_doc is not None else None
    except ConnectionRuleUnreadableError:
        rule = None
    if rule is None or rule.provider != "github":
        raise _no_reply("The forward's GitHub connection is gone")
    if rule.desired_state != "active":
        raise _no_reply("The forward's GitHub connection is paused")
    owner = record.get("owner")
    # Only a single-user server keeps an ownerless project's rules as the local user's.
    project_owner = canonical_owner(project.user_id)
    if rule.account_ref.principal_user_id != owner or project_owner != owner:
        raise _no_reply("The forward's GitHub connection has another owner now")
    if rule_authority_digest(rule) != record.get("authority_digest"):
        raise _no_reply("The forward's GitHub connection changed after it forwarded this issue")
    if not reply_settings(PROVIDERS["github"], rule.extra).allow_lead_reply:
        raise OmnigentError(REPLIES_OFF, code=ErrorCode.FORBIDDEN)
    body = f"{GITHUB_REPLY_AI_LINE}\n\n{text}"
    if len(body) > GITHUB_COMMENT_MAX_CHARS:
        raise OmnigentError(
            f"A GitHub reply has at most {GITHUB_COMMENT_MAX_CHARS:,} characters with its first "
            f"line; this one has {len(body):,}. Do not post",
            code=ErrorCode.INVALID_INPUT,
        )
    return target, body


def _no_reply(reason: str) -> OmnigentError:
    return OmnigentError(f"{reason}; do not post", code=ErrorCode.FORBIDDEN)
