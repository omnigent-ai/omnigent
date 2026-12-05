// Guards Annotate's questions to the Chrome browser's host: answers matched to their requests,
// only what the runner said it answers, and nothing left waiting when the stream drops.
import { afterEach, describe, expect, it, vi } from "vitest";
import { ChromeBrowserDesignChannel, DESIGN_REQUEST_MS } from "./chromeBrowserDesignChannel";
import type { ChromeBrowserClientMessage } from "./chromeBrowserProtocol";

function channel(open = true) {
  const sent: ChromeBrowserClientMessage[] = [];
  const design = new ChromeBrowserDesignChannel((message) => {
    if (open) sent.push(message);
    return open;
  });
  return { design, sent };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("ChromeBrowserDesignChannel", () => {
  it("answers each request with its own result, whatever order they come in", async () => {
    const { design, sent } = channel();
    design.connect(["hit_test", "react"]);

    const first = design.request({ op: "hit_test", x: 1, y: 2 });
    const second = design.request({ op: "hit_test", x: 3, y: 4 });
    const third = design.request({ op: "react", key: "1-e7" });
    expect(sent).toEqual([
      { type: "design", id: "d1", op: "hit_test", x: 1, y: 2 },
      { type: "design", id: "d2", op: "hit_test", x: 3, y: 4 },
      { type: "design", id: "d3", op: "react", key: "1-e7" },
    ]);
    design.answer({ type: "design_result", id: "d3", result: "null" });
    await expect(third).resolves.toBe("null");
    design.answer({ type: "design_result", id: "d2", result: "second" });
    design.answer({ type: "design_result", id: "d1", error: "No page is shown." });

    await expect(second).resolves.toBe("second");
    await expect(first).rejects.toThrow("No page is shown.");
    // A late or repeated answer has nothing to settle.
    design.answer({ type: "design_result", id: "d2", result: "again" });
  });

  it("asks only what the connected runner answers", async () => {
    const { design, sent } = channel();
    await expect(design.request({ op: "hit_test", x: 1, y: 2 })).rejects.toThrow(
      "doesn't answer the design tools",
    );
    design.connect([]);
    expect(design.supports("hit_test")).toBe(false);
    await expect(design.request({ op: "hit_test", x: 1, y: 2 })).rejects.toThrow();
    expect(sent).toEqual([]);
  });

  it("fails what a dropped connection hadn't answered, and keeps what it said until the next", async () => {
    const { design, sent } = channel();
    const changes = vi.fn();
    design.subscribe(changes);
    design.connect(["hit_test"]);
    const waiting = design.request({ op: "hit_test", x: 1, y: 2 });

    design.disconnect();

    await expect(waiting).rejects.toThrow("connection dropped");
    // A quick reconnect changes nothing, though nothing is asked meanwhile.
    expect(design.supports("hit_test")).toBe(true);
    await expect(design.request({ op: "hit_test", x: 1, y: 2 })).rejects.toThrow(
      "connection dropped",
    );
    expect(sent).toHaveLength(1);
    // The next connection's runner says what it answers.
    design.connect([]);
    expect(design.supports("hit_test")).toBe(false);
    expect(changes).toHaveBeenCalledTimes(2);
  });

  it("fails a request no connection took, and one never answered", async () => {
    const closed = channel(false);
    closed.design.connect(["hit_test"]);
    await expect(closed.design.request({ op: "hit_test", x: 1, y: 2 })).rejects.toThrow(
      "connection dropped",
    );

    vi.useFakeTimers();
    const { design } = channel();
    design.connect(["hit_test"]);
    const waiting = design.request({ op: "hit_test", x: 1, y: 2 });
    const outcome = expect(waiting).rejects.toThrow("didn't answer in time");
    await vi.advanceTimersByTimeAsync(DESIGN_REQUEST_MS.hit_test);
    await outcome;
  });
});
