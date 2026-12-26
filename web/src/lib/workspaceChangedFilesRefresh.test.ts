import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it } from "vitest";
import { refreshWorkspaceChangedFiles } from "./workspaceChangedFilesRefresh";

interface Read {
  signal: AbortSignal;
  resolve: (listing: string[]) => void;
}

/** An observed changed-files query whose reads stay in flight until the test answers them. */
function observeChangedFiles(sessionId: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reads: Read[] = [];
  const observer = new QueryObserver(client, {
    queryKey: ["workspace-changed-files", sessionId],
    queryFn: ({ signal }) =>
      new Promise<string[]>((resolve) => {
        reads.push({ signal, resolve });
      }),
  });
  const unsubscribe = observer.subscribe(() => {});
  return { client, reads, unsubscribe };
}

const settle = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });

const unsubscribes: (() => void)[] = [];
afterEach(() => {
  for (const unsubscribe of unsubscribes.splice(0)) unsubscribe();
});

describe("refreshWorkspaceChangedFiles", () => {
  it("reads at once when no read is in flight", async () => {
    const { client, reads, unsubscribe } = observeChangedFiles("s1");
    unsubscribes.push(unsubscribe);
    reads[0].resolve(["before.txt"]);
    await settle();

    refreshWorkspaceChangedFiles(client, "s1");
    await settle();

    expect(reads).toHaveLength(2);
    reads[1].resolve(["before.txt", "after.txt"]);
    await settle();
    expect(client.getQueryData(["workspace-changed-files", "s1"])).toEqual([
      "before.txt",
      "after.txt",
    ]);
  });

  it("lets a read in flight land, then reads exactly once more", async () => {
    const { client, reads, unsubscribe } = observeChangedFiles("s1");
    unsubscribes.push(unsubscribe);
    reads[0].resolve(["first.txt"]);
    await settle();
    // A refresh whose read is still in flight, as during a slow scan.
    void client.invalidateQueries({ queryKey: ["workspace-changed-files", "s1"] });
    await settle();
    expect(reads).toHaveLength(2);

    // Two more changes land while it is in flight.
    refreshWorkspaceChangedFiles(client, "s1");
    refreshWorkspaceChangedFiles(client, "s1");
    await settle();
    expect(reads[1].signal.aborted).toBe(false);
    expect(reads).toHaveLength(2);

    // Its scan predates those changes; the panel shows it, then the next read.
    reads[1].resolve(["first.txt"]);
    await settle();
    expect(client.getQueryData(["workspace-changed-files", "s1"])).toEqual(["first.txt"]);
    expect(reads).toHaveLength(3);
    reads[2].resolve(["first.txt", "second.txt", "third.txt"]);
    await settle();
    expect(reads).toHaveLength(3);
    expect(client.getQueryData(["workspace-changed-files", "s1"])).toEqual([
      "first.txt",
      "second.txt",
      "third.txt",
    ]);
  });

  it("leaves a first read alone, as before", async () => {
    const { client, reads, unsubscribe } = observeChangedFiles("s1");
    unsubscribes.push(unsubscribe);

    refreshWorkspaceChangedFiles(client, "s1");
    await settle();
    expect(reads[0].signal.aborted).toBe(false);
    reads[0].resolve(["first.txt"]);
    await settle();

    expect(reads).toHaveLength(1);
  });

  it("waits only for its own session's read", async () => {
    const { client, reads, unsubscribe } = observeChangedFiles("s1");
    unsubscribes.push(unsubscribe);
    const otherReads: Read[] = [];
    const other = new QueryObserver(client, {
      queryKey: ["workspace-changed-files", "s2"],
      queryFn: ({ signal }) =>
        new Promise<string[]>((resolve) => {
          otherReads.push({ signal, resolve });
        }),
    });
    unsubscribes.push(other.subscribe(() => {}));
    reads[0].resolve(["a.txt"]);
    otherReads[0].resolve(["b.txt"]);
    await settle();
    void client.invalidateQueries({ queryKey: ["workspace-changed-files", "s1"] });
    await settle();

    refreshWorkspaceChangedFiles(client, "s2");
    await settle();

    expect(otherReads).toHaveLength(2);
    expect(reads[1].signal.aborted).toBe(false);
  });
});
