import { onlineManager, QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  infoReadMeta,
  readAtObservedPriority,
  resetReadPrioritiesForTests,
} from "@/hooks/pullRequestReadPriority";
import { pullRequestReadKey, pullRequestReads } from "@/hooks/pullRequestReadQueue";
import type { CodeHostReadPriority } from "@/lib/nativeBridge";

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

/**
 * A PR overview read through the real priority layer: a list row watches it as a background
 * read and the page as an interactive one. Each read records its priority and signal.
 */
function prioritizedRead(client: QueryClient, queryKey: readonly unknown[]) {
  const reads: { priority: CodeHostReadPriority; signal: AbortSignal }[] = [];
  const answers: ((value: string) => void)[] = [];
  const options = (listRow: boolean) => ({
    queryKey,
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      readAtObservedPriority(
        client,
        queryKey,
        (priority) =>
          new Promise<string>((resolve) => {
            reads.push({ priority, signal });
            answers.push(resolve);
          }),
      ),
    meta: infoReadMeta(listRow),
    retry: false,
  });
  const observe = (listRow: boolean) =>
    new QueryObserver(client, options(listRow)).subscribe(() => {});
  return {
    reads,
    priorities: () => reads.map(({ priority }) => priority),
    observeRow: () => observe(true),
    observePage: () => observe(false),
    answerLatest: (value: string) => answers.at(-1)!(value),
  };
}

/** A read of `url` that waits its turn in the host's queue, recording when it starts. */
function queuedRead(
  client: QueryClient,
  url: string,
  log: { started: string[]; answers: (() => void)[] },
) {
  return new QueryObserver(client, {
    queryKey: ["pr-page-github-info", "conv_1", url],
    queryFn: ({ signal }) =>
      pullRequestReads.run(
        pullRequestReadKey("conv_1", url),
        signal,
        () =>
          new Promise<string>((resolve) => {
            log.started.push(url);
            log.answers.push(() => resolve(url));
          }),
      ),
    retry: false,
  }).subscribe(() => {});
}

describe("holdPullRequestReads", () => {
  let client: QueryClient;
  beforeEach(() => {
    client = new QueryClient();
  });
  afterEach(() => {
    vi.useRealTimers();
    onlineManager.setOnline(true);
    client.clear();
    resetReadPrioritiesForTests();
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

  it("keeps the read running as the page's own watch would read it again at a higher priority", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    const read = prioritizedRead(client, key);
    const stopRow = read.observeRow();
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    stopRow();
    const stopPage = read.observePage();
    await settle();
    expect(read.priorities()).toEqual(["background"]);
    expect(read.reads[0]!.signal.aborted).toBe(false);
    read.answerLatest("answer");
    await settle();
    expect(client.getQueryData(key)).toBe("answer");
    stopPage();
  });

  it("lets the page's watch promote the PR's next read once the held one has answered", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    const read = prioritizedRead(client, key);
    const stopRow = read.observeRow();
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    stopRow();
    const stopPage = read.observePage();
    await settle();
    read.answerLatest("first");
    await settle();
    stopPage();
    // The row reads the PR again later, and the page opens while that read is out.
    const stopNextRow = read.observeRow();
    await settle();
    expect(read.priorities()).toEqual(["background", "background"]);
    const stopNextPage = read.observePage();
    await settle();
    expect(read.priorities()).toEqual(["background", "background", "interactive"]);
    expect(read.reads[1]!.signal.aborted).toBe(true);
    read.answerLatest("second");
    await settle();
    stopNextRow();
    stopNextPage();
  });

  it("lets the page's watch promote the held read once the hold has run out", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    const read = prioritizedRead(client, key);
    const stopRow = read.observeRow();
    await settle();
    holdPullRequestReads(client, "conv_1", PR, 10);
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    const stopPage = read.observePage();
    await settle();
    expect(read.priorities()).toEqual(["background", "interactive"]);
    expect(read.reads[0]!.signal.aborted).toBe(true);
    read.answerLatest("answer");
    await settle();
    stopRow();
    stopPage();
  });

  it("moves a held read still waiting in the host's queue to its front", async () => {
    const log = { started: [] as string[], answers: [] as (() => void)[] };
    // Two background reads take the queue's slots, so the PR's waits behind them.
    const busy = [
      queuedRead(client, OTHER, log),
      queuedRead(client, "https://github.com/acme/app/pull/9", log),
    ];
    const stopRow = queuedRead(client, PR, log);
    await settle();
    expect(log.started).not.toContain(PR);
    holdPullRequestReads(client, "conv_1", PR);
    stopRow();
    await settle();
    expect(log.started).toContain(PR);
    for (const answer of log.answers) answer();
    await settle();
    for (const stop of busy) stop();
  });

  it("gives up the PR's place at the front of the queue once its held read answers", async () => {
    const log = { started: [] as string[], answers: [] as (() => void)[] };
    const first = queuedRead(client, PR, log);
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    log.answers.shift()!();
    await settle();
    first();
    // With the queue's slots taken, a later background read of the PR waits its turn.
    const busy = [
      queuedRead(client, OTHER, log),
      queuedRead(client, "https://github.com/acme/app/pull/9", log),
    ];
    await settle();
    log.started.length = 0;
    client.removeQueries({ queryKey: ["pr-page-github-info", "conv_1", PR] });
    const later = queuedRead(client, PR, log);
    await settle();
    expect(log.started).not.toContain(PR);
    for (const answer of log.answers) answer();
    await settle();
    later();
    for (const stop of busy) stop();
  });

  it("lets go of a read that fails, after the retries its query allows", async () => {
    const key = ["pr-page-github-info", "conv_1", PR];
    let attempts = 0;
    const fail = () => {
      attempts += 1;
      return Promise.reject(new Error("unavailable"));
    };
    let rejectFirst: (error: Error) => void = () => {};
    const stopList = new QueryObserver(client, {
      queryKey: key,
      queryFn: () => {
        if (attempts > 0) return fail();
        attempts += 1;
        return new Promise<string>((_, reject) => {
          rejectFirst = reject;
        });
      },
      retry: 1,
      retryDelay: 0,
    }).subscribe(() => {});
    await settle();
    holdPullRequestReads(client, "conv_1", PR);
    stopList();
    rejectFirst(new Error("unavailable"));
    await settle();
    await settle();
    expect(attempts).toBe(2);
    const query = client.getQueryCache().find({ queryKey: key })!;
    expect(query.state.status).toBe("error");
    expect(query.getObserversCount()).toBe(0);
  });

  it("holds a read paused for the network, which goes out once it's back", async () => {
    // A mounted client resumes paused reads as the network comes back.
    client.mount();
    onlineManager.setOnline(false);
    const read = slowRead(client, ["pr-page-github-info", "conv_1", PR]);
    const stopList = read.observe();
    await settle();
    expect(read.signals).toHaveLength(0);
    holdPullRequestReads(client, "conv_1", PR);
    stopList();
    expect(
      client
        .getQueryCache()
        .find({ queryKey: ["pr-page-github-info", "conv_1", PR] })!
        .getObserversCount(),
    ).toBe(1);
    onlineManager.setOnline(true);
    await settle();
    expect(read.signals).toHaveLength(1);
    read.answer("answer");
    await settle();
    expect(client.getQueryData(["pr-page-github-info", "conv_1", PR])).toBe("answer");
    client.unmount();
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
