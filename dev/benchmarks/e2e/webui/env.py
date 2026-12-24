"""Server + runner + mock LLM serving the built SPA, and the seeded fixture."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from dev.benchmarks.omnigent.environment import BenchEnvironment

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_DIST = ROOT / "omnigent/server/static/web-ui"

_CODE = "\n".join(
    f"def handler_{i}(request):\n    value = compute(request, {i})\n    return value * {i}"
    for i in range(10)
)


def _tool_output(turn: int, call: int, lines: int) -> str:
    return "\n".join(
        f"src/pkg_{turn}/module_{call}_{i}.py:{i * 7}: def function_{i}(arg): return arg + {i}"
        "  # padding padding padding"
        for i in range(lines)
    )


class WebUIEnvironment(BenchEnvironment):
    """BenchEnvironment (server + mock LLM + runner) serving *dist* with isolated state."""

    def __init__(self, dist: Path, *, with_runner: bool = True) -> None:
        super().__init__(with_runner=with_runner)
        self.dist = dist

    def child_env(self) -> dict[str, str]:
        return {
            **super().child_env(),
            "OMNIGENT_WEB_UI_DIST": str(self.dist),
            "OMNIGENT_DATA_DIR": str(self._tmp / "data"),
            "OMNIGENT_CONFIG_HOME": str(self._tmp / "config"),
        }


def _event(item_type: str, item_data: dict, response_id: str) -> dict:
    return {
        "type": "external_conversation_item",
        "data": {"item_type": item_type, "response_id": response_id, "item_data": item_data},
    }


def turn_events(agent: str, label: str, turn: int, tools: int, big_every: int) -> list[dict]:
    """One realistic turn: user, reasoning, *tools* Bash calls + outputs, markdown answer."""
    rid = f"{label}-r{turn}"
    lines = 400 if big_every and turn % big_every == 0 else 40
    events = [
        _event(
            "message",
            {
                "role": "user",
                "content": [{"type": "input_text", "text": f"{label} turn {turn}: fix module {turn}."}],
            },
            rid,
        ),
        _event(
            "reasoning",
            {
                "agent": agent,
                "summary": [{"type": "summary_text", "text": f"**Planning {turn}**\n\nRun tests."}],
            },
            rid,
        ),
    ]
    for call in range(tools):
        cid = f"{label}-c{turn}-{call}"
        events.append(
            _event(
                "function_call",
                {
                    "agent": agent,
                    "name": "Bash",
                    "arguments": json.dumps({"command": f"grep -rn fn_{call} src/", "description": "Search"}),
                    "call_id": cid,
                },
                rid,
            )
        )
        events.append(
            _event("function_call_output", {"call_id": cid, "output": _tool_output(turn, call, lines)}, rid)
        )
    table = "\n".join(f"| `f{i}.py` | edited |" for i in range(8))
    answer = (
        f"## Fix for turn {turn}\n\nChanged **three** things:\n\n1. Updated `module_{turn}.py`\n"
        f"2. Added a test\n\n```python\n{_CODE}\n```\n\n| File | Change |\n| --- | --- |\n{table}\n\n"
        f"Done {label} {turn}."
    )
    events.append(
        _event(
            "message",
            {"role": "assistant", "agent": agent, "content": [{"type": "output_text", "text": answer}]},
            rid,
        )
    )
    return events


@dataclass
class Fixture:
    agent: str
    small: str
    small_last: str
    small_items: int
    huge: str
    huge_last: str
    huge_items: int
    stream: str
    sidebar_sessions: int
    sidebar_marker: str


async def _post_batch(env: BenchEnvironment, session_id: str, events: list[dict]) -> None:
    assert env.client is not None
    for start in range(0, len(events), 100):
        resp = await env.client.post(f"/v1/sessions/{session_id}/events", json=events[start : start + 100])
        resp.raise_for_status()
        for ack in resp.json():
            if isinstance(ack, dict) and ack.get("error"):
                raise RuntimeError(f"seed event rejected: {ack}")


async def seed_session(env: BenchEnvironment, agent: str, agent_id: str, label: str, turns: int, tools: int, big_every: int, title: str) -> tuple[str, str, int]:
    assert env.client is not None
    sid = await env.create_session(agent_id)
    events: list[dict] = []
    for turn in range(turns):
        events.extend(turn_events(agent, label, turn, tools, big_every))
    await _post_batch(env, sid, events)
    await set_title(env, sid, title)
    return sid, f"Done {label} {turns - 1}.", len(events)


async def set_title(env: BenchEnvironment, sid: str, title: str) -> None:
    assert env.client is not None
    resp = await env.client.patch(f"/v1/sessions/{sid}", json={"title": title})
    resp.raise_for_status()


async def seed(env: BenchEnvironment, *, sidebar: int, huge_turns: int) -> Fixture:
    agent = await env.ensure_agent("webui-bench")
    agent_id = await env.agent_id(agent)
    for index in range(sidebar):
        sid = await env.create_session(agent_id)
        await set_title(env, sid, f"Sidebar filler {index:03d}")
    # Small: 2 turns x 10 items = 20 items. Huge: huge_turns x 11 items, big outputs every 10th turn.
    small, small_last, small_items = await seed_session(env, agent, agent_id, "small", 2, 4, 0, "Bench small session")
    huge, huge_last, huge_items = await seed_session(
        env, agent, agent_id, "huge", huge_turns, 4, 10, "Bench huge session"
    )
    stream = await env.create_bound_session(agent_id)
    await set_title(env, stream, "Bench stream session")
    return Fixture(
        agent=agent,
        small=small,
        small_last=small_last,
        small_items=small_items,
        huge=huge,
        huge_last=huge_last,
        huge_items=huge_items,
        stream=stream,
        sidebar_sessions=sidebar + 3,
        sidebar_marker="Bench stream session",
    )
