// @vitest-environment node

import { describe, expect, it, vi } from "vitest";
import { BlockStream } from "./blockStream";
import type { StreamEvent } from "./events";

const DELTA_TYPES = ["text_delta", "reasoning_delta", "reasoning_summary_delta"] as const;

function chunksAfter(deltas: readonly string[], threshold: number): string[] {
  let accumulated = "";
  const chunks: string[] = [];
  for (const delta of deltas) {
    accumulated += delta;
    let newline = accumulated.indexOf("\n");
    while (newline !== -1) {
      chunks.push(accumulated.slice(0, newline + 1));
      accumulated = accumulated.slice(newline + 1);
      newline = accumulated.indexOf("\n");
    }
    if (accumulated.length >= threshold) {
      const space = accumulated.lastIndexOf(" ");
      if (space > 0) {
        chunks.push(accumulated.slice(0, space + 1));
        accumulated = accumulated.slice(space + 1);
      }
    }
  }
  return chunks;
}

function chunkTexts(events: StreamEvent[], threshold = 30): string[] {
  return new BlockStream({ textFlushThreshold: threshold })
    .reduceSync(events)
    .flatMap((block) =>
      block.type === "text_chunk" || block.type === "reasoning_chunk" ? [block.text] : [],
    );
}

describe("BlockStream chunk buffering", () => {
  it.each(DELTA_TYPES)("%s preserves each partial event's flush boundaries", (type) => {
    const deltas = [
      "",
      " ",
      "a b",
      "c".repeat(40),
      "",
      "\n",
      "\nfirst\r\nsecond\n",
      "split\r",
      "\nline\n",
      "prefix ",
      "d".repeat(40),
      "\ttail",
      "\ud83d",
      "\ude00",
      " ",
      "end\n\npartial",
    ];
    for (const threshold of [0, 1, 10, 30, 4096]) {
      for (let length = 1; length <= deltas.length; length += 1) {
        const prefix = deltas.slice(0, length);
        const events = prefix.map((delta) => ({ type, delta }));
        expect(chunkTexts(events, threshold)).toEqual(chunksAfter(prefix, threshold));
      }
    }
  });

  it.each(DELTA_TYPES)("%s keeps repeated event objects and flushes the final tail", (type) => {
    const repeated = Object.freeze({ type, delta: "line\n" });
    const tail = Object.freeze({ type, delta: "partial" });
    const events: StreamEvent[] = [repeated, repeated, tail];
    expect(chunkTexts(events)).toEqual(["line\n", "line\n"]);
    expect(
      chunkTexts([
        ...events,
        { type: "message_done", content: [], itemId: "message", responseId: "response" },
      ]),
    ).toEqual(["line\n", "line\n", "partial"]);
    expect(events).toEqual([repeated, repeated, tail]);
    expect(events[0]).toBe(events[1]);
  });

  it.each(DELTA_TYPES)("%s scans only linear input for an unbroken streamed string", (type) => {
    const delta = "abcdefgh";
    const events: StreamEvent[] = Array.from({ length: 1024 }, () => ({ type, delta }));
    const includes = String.prototype.includes;
    const indexOf = String.prototype.indexOf;
    const lastIndexOf = String.prototype.lastIndexOf;
    let searchUnits = 0;
    const count = (text: string, needle: string) => {
      if (needle === "\n" || needle === " ") searchUnits += text.length;
    };
    const includesSpy = vi.spyOn(String.prototype, "includes").mockImplementation(function (
      this: string,
      needle,
      position,
    ) {
      count(this, needle);
      return includes.call(this, needle, position);
    });
    const indexOfSpy = vi.spyOn(String.prototype, "indexOf").mockImplementation(function (
      this: string,
      needle,
      position,
    ) {
      count(this, needle);
      return indexOf.call(this, needle, position);
    });
    const lastIndexOfSpy = vi.spyOn(String.prototype, "lastIndexOf").mockImplementation(function (
      this: string,
      needle,
      position,
    ) {
      count(this, needle);
      return lastIndexOf.call(this, needle, position);
    });
    let chunks: string[];
    try {
      chunks = chunkTexts(events);
    } finally {
      includesSpy.mockRestore();
      indexOfSpy.mockRestore();
      lastIndexOfSpy.mockRestore();
    }
    expect(chunks).toEqual([]);
    expect(searchUnits).toBeLessThanOrEqual(3 * events.length * delta.length);
  });

  it.each([0, 1, 30])("keeps section tails separate at threshold %i", (threshold) => {
    const blocks = new BlockStream({ textFlushThreshold: threshold }).reduceSync([
      { type: "text_delta", delta: "first partial" },
      { type: "reasoning_delta", delta: "thought partial" },
      { type: "reasoning_summary_delta", delta: "\nsummary partial" },
      { type: "text_delta", delta: "second partial" },
      { type: "message_done", content: [], itemId: "message", responseId: "response" },
    ]);
    expect(
      blocks.flatMap((block) =>
        block.type === "text_chunk" || block.type === "reasoning_chunk"
          ? [[block.type, block.text]]
          : [],
      ),
    ).toEqual(
      threshold === 30
        ? [
            ["text_chunk", "first partial"],
            ["reasoning_chunk", "thought partial\n"],
            ["reasoning_chunk", "summary partial"],
            ["text_chunk", "second partial"],
          ]
        : [
            ["text_chunk", "first "],
            ["text_chunk", "partial"],
            ["reasoning_chunk", "thought "],
            ["reasoning_chunk", "partial\n"],
            ["reasoning_chunk", "summary "],
            ["reasoning_chunk", "partial"],
            ["text_chunk", "second "],
            ["text_chunk", "partial"],
          ],
    );
    expect(blocks.flatMap((block) => (block.type === "text_done" ? [block.fullText] : []))).toEqual(
      ["first partial", "second partial"],
    );
  });
});
