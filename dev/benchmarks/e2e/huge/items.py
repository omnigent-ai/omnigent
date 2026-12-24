"""Realistic conversation-item generator for the huge-account benchmark.

Builds turns shaped like real agent transcripts (see the item models in
``omnigent/entities/conversation.py``): a user message, a reasoning summary,
0-4 tool call/output pairs, and an assistant reply. Two profiles:

- ``small``: tool outputs 0.2-3 KB, assistant replies 0.3-2 KB.
- ``large``: tool outputs 20-200 KB (file reads / logs), assistant replies
  2-12 KB with fenced code blocks.

Text is assembled from a synthetic code/log vocabulary with per-line random
identifiers so gzip ratios land near real source text (~4x), not the ~50x a
repeated string would give.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterator

from omnigent.entities import NewConversationItem
from omnigent.entities.conversation import (
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    ReasoningData,
)

_WORDS = (
    "session runner tunnel item store cursor page snapshot stream event status "
    "policy agent harness host project label title search index query token "
    "conversation history append fork rewind compaction elicitation resource "
    "terminal workspace branch commit diff patch config server client socket "
    "retry timeout deadline backoff cache pool engine schema migration"
).split()
_TOOLS = ("shell", "read_file", "grep", "apply_patch", "list_dir", "web_fetch")
_LINE_SHAPES = (
    "    def {a}_{b}(self, {c}: int, {d}: str | None = None) -> {E}:",
    '        """Return the {a} {b} for {c} ({n})."""',
    "        if {c} is None or {c} > {n}:",
    "            raise {E}Error(f'{a} {b} failed: {{{c}}}')",
    "        {a}_{b} = self._{c}.get({d!r}, {n})",
    "        return [{a} for {a} in {b}s if {a}.{c} == {n}]",
    "class {E}{F}({E}Base):",
    "import {a}.{b}.{c}",
    "{n:05d}  INFO  {a}.{b}: {c} {d} took {n}ms (id={h})",
    "{n:05d}  WARN  {a}: retrying {b} after {c} error, attempt {m}",
    "src/{a}/{b}_{c}.py:{n}: {d} = {a}_{b}({c}, {m})",
    "    {a}: {b}  # {c} {d} {e}",
)


def _line(rng: random.Random) -> str:
    words = rng.sample(_WORDS, 5)
    return rng.choice(_LINE_SHAPES).format(
        a=words[0],
        b=words[1],
        c=words[2],
        d=words[3],
        e=words[4],
        E=words[0].capitalize(),
        F=words[1].capitalize(),
        n=rng.randrange(100000),
        m=rng.randrange(10),
        h=f"{rng.getrandbits(48):012x}",
    )


def text_of_size(rng: random.Random, size: int) -> str:
    """Code/log-like text of roughly ``size`` characters."""
    out: list[str] = []
    total = 0
    while total < size:
        line = _line(rng)
        out.append(line)
        total += len(line) + 1
    return "\n".join(out)


def _prose(rng: random.Random, size: int) -> str:
    out: list[str] = []
    total = 0
    while total < size:
        sentence = " ".join(rng.choices(_WORDS, k=rng.randint(6, 16))).capitalize() + "."
        out.append(sentence)
        total += len(sentence) + 1
    return " ".join(out)


def _assistant_text(rng: random.Random, size: int) -> str:
    """Markdown reply: prose paragraphs interleaved with fenced code blocks."""
    parts: list[str] = []
    total = 0
    while total < size:
        if rng.random() < 0.5:
            chunk = _prose(rng, rng.randint(200, 800))
        else:
            chunk = "```python\n" + text_of_size(rng, rng.randint(300, 2000)) + "\n```"
        parts.append(chunk)
        total += len(chunk)
    return "\n\n".join(parts)


def iter_turn_items(
    rng: random.Random, count: int, *, profile: str, agent: str
) -> Iterator[NewConversationItem]:
    """Yield whole realistic turns until at least ``count`` items were emitted."""
    large = profile == "large"
    emitted = 0
    turn = 0
    while emitted < count:
        turn += 1
        rid = f"resp_huge_{turn}"
        batch: list[NewConversationItem] = [
            NewConversationItem(
                type="message",
                response_id=rid,
                data=MessageData(
                    role="user",
                    content=[{"type": "input_text", "text": _prose(rng, rng.randint(50, 400))}],
                ),
            ),
            NewConversationItem(
                type="reasoning",
                response_id=rid,
                data=ReasoningData(
                    agent=agent,
                    summary=[
                        {"type": "summary_text", "text": _prose(rng, rng.randint(100, 300))}
                    ],
                ),
            ),
        ]
        for call in range(rng.randint(0, 4)):
            call_id = f"call_{turn}_{call}_{rng.getrandbits(32):08x}"
            args = {"path": f"src/{rng.choice(_WORDS)}/{rng.choice(_WORDS)}.py"}
            if rng.random() < 0.5:
                args["command"] = " ".join(rng.choices(_WORDS, k=rng.randint(5, 30)))
            out_size = rng.randint(20_000, 200_000) if large else rng.randint(200, 3000)
            batch.append(
                NewConversationItem(
                    type="function_call",
                    response_id=rid,
                    data=FunctionCallData(
                        agent=agent,
                        name=rng.choice(_TOOLS),
                        arguments=json.dumps(args),
                        call_id=call_id,
                    ),
                )
            )
            batch.append(
                NewConversationItem(
                    type="function_call_output",
                    response_id=rid,
                    data=FunctionCallOutputData(call_id=call_id, output=text_of_size(rng, out_size)),
                )
            )
        reply_size = rng.randint(2000, 12000) if large else rng.randint(300, 2000)
        batch.append(
            NewConversationItem(
                type="message",
                response_id=rid,
                data=MessageData(
                    role="assistant",
                    agent=agent,
                    content=[{"type": "output_text", "text": _assistant_text(rng, reply_size)}],
                ),
            )
        )
        # Whole turns only, so no function_call is left without its output.
        emitted += len(batch)
        yield from batch
