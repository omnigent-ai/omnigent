import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { holdPullRequestReads } from "./holdPullRequestReads";

const PR = "https://github.com/acme/app/pull/7";
const OTHER = "https://github.com/acme/app/pull/8";

/** A PR read the test answers, recording each read's signal. */
function slowRead(client: QueryClient, queryKey: readonly unknown[]) {
  const signals: AbortSignal[] = [];
  let answer: (value: string) => void = () => {};
  const options = {
    queryKey,
    // Taking the signal makes the read cancel once nobody observes it.
    queryFn: ({ signal }: { signal: AbortSignal }) => {
      signals.push(signal);
      return new Promise<string>((resolve) => {
        answer = resolve;
      });
    },
    retry: false,
  };
  const observe = () => new QueryObserver(client, options).subscribe(() => {});
  return { signals, observe, answer: (value: string) => answer(value) };
}

const settle = () =>
  new Promise((resolve) => {
    setTimeout(resolve, 0);
  });

describe("holdPullRequestReads", () => {
  let client: QueryClient;
  beforeEach(() => {
    client = new QueryClient();
  });
  afterEach(() => {
    vi.useRealTimers();
    client.clear();
  });

  it("keeps a PR's read in flight as the view that started it hands it to the next", async () => {
    const read = slowRead(client, ["pr-page-github-info", "conv_1", PR]);
    const stopList = read.observe();
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    stopList();
    const stopPage = read.observe();
    await settle();
    expect(read.signals).toHaveLength(1);
    expect(read.signals[0]!.aborted).toBe(false);
    read.answer("answer");
    await settle();
    expect(client.getQueryData(["pr-page-github-info", "conv_1", PR])).toBe("answer");
    stopPage();
  });

  it("without a hold, the same hand-off cancels the read and sends it again", async () => {
    const read = slowRead(client, ["pr-page-github-info", "conv_1", PR]);
    const stopList = read.observe();
    await settle();
    stopList();
    const stopPage = read.observe();
    await settle();
    expect(read.signals).toHaveLength(2);
    expect(read.signals[0]!.aborted).toBe(true);
    stopPage();
  });

  it("lets go of a read once it answers, so nothing keeps the query observed", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    const read = slowRead(client, key);
    const stopList = read.observe();
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    stopList();
    expect(client.getQueryCache().find({ queryKey: key })!.getObserversCount()).toBe(1);
    read.answer("answer");
    await settle();
    expect(client.getQueryCache().find({ queryKey: key })!.getObserversCount()).toBe(0);
  });

  it("lets go of a read no view takes over once the hold runs out, which then cancels it", async () => {
    vi.useFakeTimers();
    const key = ["pr-page-github-info", "conv_1", PR];
    const read = slowRead(client, key);
    const stopList = read.observe();
    await vi.advanceTimersByTimeAsync(0);
    holdPullRequestReads(client, "conv_1", PR, 1_000);
    stopList();
    await vi.advanceTimersByTimeAsync(999);
    expect(read.signals[0]!.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(read.signals[0]!.aborted).toBe(true);
  });

  it("holds only the PR's reads in flight, and lets go of them all when released", async () => {
    const mine = slowRead(client, ["pr-page-github-info", "conv_1", PR]);
    const other = slowRead(client, ["pr-page-github-info", "conv_1", OTHER]);
    const stopMine = mine.observe();
    const stopOther = other.observe();
    await settle();
    const release = holdPullRequestReads(client, "conv_1", PR);
    stopOther();
    expect(other.signals[0]!.aborted).toBe(true);
    stopMine();
    expect(mine.signals[0]!.aborted).toBe(false);
    release();
    expect(mine.signals[0]!.aborted).toBe(true);
  });

  it("holds no other session's read of the PR, nor a key outside the PR read families", async () => {
    const elsewhere = slowRead(client, ["pr-page-github-info", "conv_2", PR]);
    const unrelated = slowRead(client, ["some-other-read", "conv_1", PR]);
    const stops = [elsewhere.observe(), unrelated.observe()];
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    for (const stop of stops) stop();
    expect(elsewhere.signals[0]!.aborted).toBe(true);
    expect(unrelated.signals[0]!.aborted).toBe(true);
  });

  it("leaves an idle query of the PR unobserved and unread", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    client.setQueryData(key, "cached");
    const queryFn = vi.fn();
    client.setQueryDefaults(key, { queryFn });
    holdPullRequestReads(client, "conv_1", PR);
    await settle();
    expect(client.getQueryCache().find({ queryKey: key })!.getObserversCount()).toBe(0);
    expect(queryFn).not.toHaveBeenCalled();
  });
});
