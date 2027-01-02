"""Diagnosis only, never merged: the real test, profiling the page while find searches, and
reporting what its longest pauses are made of."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

import pytest
from playwright.sync_api import Page

from tests.e2e_ui.files import test_diffs_review as real
from tests.e2e_ui.files.test_diffs_review import (  # noqa: F401
    git_session,
    test_a_million_line_review_loads_and_find_searches_it_without_a_long_stall,
)


def _report(profile: dict[str, Any], sources: dict[str, str], blocked: float) -> str:
    nodes = {node["id"]: node for node in profile["nodes"]}
    parent = {child: node["id"] for node in nodes.values() for child in node.get("children", [])}
    now, start, pauses = profile["startTime"], None, []
    samples: list[tuple[int, int]] = []
    deltas = [*profile["timeDeltas"][1:], 0]
    for node_id, delta in zip(profile["samples"], deltas, strict=True):
        name = nodes[node_id]["callFrame"]["functionName"]
        if name == "(idle)":
            if samples:
                pauses.append((now - start, start, samples))
            samples, start = [], None
        else:
            start = now if start is None else start
            samples.append((node_id, delta))
        now += delta
    if samples:
        pauses.append((now - start, start, samples))

    def label(node_id: int) -> str:
        frame = nodes[node_id]["callFrame"]
        if not frame["url"]:
            return frame["functionName"]
        lines = sources.get(frame["scriptId"], "").split("\n")
        line = lines[frame["lineNumber"]] if frame["lineNumber"] < len(lines) else ""
        code = line[frame["columnNumber"] : frame["columnNumber"] + 110]
        return f"{frame['functionName'] or '?'} {frame['url'].split('/')[-1]} {code!r}"

    out = [f"blocked={blocked:.0f} ms, pauses over 300 ms: "]
    out.append(str([round(p[0] / 1000) for p in pauses if p[0] > 300_000]))
    for length, began, taken in sorted(pauses, key=lambda p: -p[0])[:2]:
        out.append(
            f"== pause {length / 1000:.0f} ms at {(began - profile['startTime']) / 1000:.0f}"
        )
        own: Counter[str] = Counter()
        total: dict[str, int] = defaultdict(int)
        for node_id, delta in taken:
            own[label(node_id)] += delta
            seen, current = set(), node_id
            while current is not None:
                seen.add(label(current))
                current = parent.get(current)
            for name in seen:
                total[name] += delta
        out += [f"own {ms / 1000:.0f} {name}" for name, ms in own.most_common(12)]
        out += [
            f"total {ms / 1000:.0f} {name}"
            for name, ms in sorted(total.items(), key=lambda item: -item[1])[:28]
        ]
    return "\n".join("STALL " + line for line in out)


@pytest.fixture(autouse=True)
def _profile_find(page: Page, monkeypatch: pytest.MonkeyPatch):
    session = page.context.new_cdp_session(page)
    begin, finish, reports = real.start_heartbeat, real.longest_block_ms, []

    def start(target: Page) -> None:
        session.send("Profiler.enable")
        session.send("Profiler.setSamplingInterval", {"interval": 2000})
        session.send("Profiler.start")
        begin(target)

    def stop(target: Page) -> float:
        blocked = finish(target)
        profile = session.send("Profiler.stop")["profile"]
        session.send("Debugger.enable")
        sources = {}
        for node in profile["nodes"]:
            frame = node["callFrame"]
            if frame["url"] and frame["scriptId"] not in sources:
                sources[frame["scriptId"]] = session.send(
                    "Debugger.getScriptSource", {"scriptId": frame["scriptId"]}
                )["scriptSource"]
        session.send("Debugger.disable")
        reports.append(_report(profile, sources, blocked))
        return blocked

    monkeypatch.setattr(real, "start_heartbeat", start)
    monkeypatch.setattr(real, "longest_block_ms", stop)
    yield
    pytest.fail("\n".join(reports) or "no profile")
