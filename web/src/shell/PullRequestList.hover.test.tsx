// The sidebar's pull request list asks the catalog to read a row the pointer rests on, and with
// the catalog off attaches no hover handler at all.

import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { PullRequestChecks } from "@/newPullRequestPage/hooks/usePullRequests";
import type { PullRequestListRow } from "./pullRequestListModel";
import type { PullRequestListEntry } from "./PullRequestListRows";
import type { PullRequestListEntries } from "./usePullRequestListEntries";

const URL = "https://github.com/acme/app/pull/1";
const NO_CHECKS: PullRequestChecks = { passing: 0, failing: 0, pending: 0, total: 0, runs: [] };

const fixture = vi.hoisted(() => ({
  /** The list's hover hook into the catalog; null as with the catalog off or the list inactive. */
  hoverRow: null as null | ((url: string) => void),
}));

const row: PullRequestListRow = {
  url: URL,
  number: 1,
  title: "Change 1",
  repository: "acme/app",
  state: "open",
  author: "ada",
  headRef: "ada/change-1",
  labels: [],
  checks: NO_CHECKS,
  ci: { source: "live", checks: NO_CHECKS },
  stateRead: true,
  checksIncomplete: false,
  review: undefined,
  reviewers: [],
  stats: undefined,
  needsYou: false,
  inferred: false,
} as PullRequestListRow;

vi.mock("@/components/diff-review/sharedDiffWorkers", () => ({
  useWarmSharedDiffWorkers: () => {},
}));
vi.mock("./usePullRequestListEntries", () => ({
  usePullRequestListEntries: (): PullRequestListEntries => {
    const entry = {
      association: {
        url: URL,
        host: "github.com",
        repository: "acme/app",
        number: 1,
        relationship: "created",
      },
      row,
      pr: undefined,
      offline: false,
      statsService: "github",
      statsGap: undefined,
      status: "ready",
      error: undefined,
      mergeHead: undefined,
      mergeHint: undefined,
      mergeUnavailable: true,
    } as unknown as PullRequestListEntry;
    return {
      entries: [entry],
      rows: [row],
      entriesByUrl: new Map([[URL, entry]]),
      stats: { status: "ready", byUrl: new Map() },
      statsColumns: false,
      canUnlink: false,
      removalOf: () => null,
      finished: [],
      actionsFor: () => [],
      mergeRequestedFor: () => false,
      unlinkFinishedCommand: undefined,
      rowCommands: [],
      mergeDialog: null,
      changeInFlightFor: () => null,
      hoverRow: fixture.hoverRow,
    } as unknown as PullRequestListEntries;
  },
}));

const { PullRequestList } = await import("./PullRequestList");

function renderList() {
  render(
    <PullRequestList
      conversationId="s1"
      active
      associations={[]}
      hostOffline={false}
      sandboxAsleep={false}
      onSelect={() => {}}
      unlinkPending={false}
    />,
  );
  const rowElement = document.querySelector<HTMLElement>(`[data-pull-request-row="${URL}"]`)!;
  expect(rowElement).not.toBeNull();
  return rowElement;
}

/** The React props of the element holding the rows, where the list spreads hover handlers. */
function hoverProps(rowElement: HTMLElement): Record<string, unknown> {
  const scroller = rowElement.closest<HTMLElement>("[data-pull-request-layout]")!;
  const key = Object.keys(scroller).find((name) => name.startsWith("__reactProps"))!;
  return (scroller as unknown as Record<string, Record<string, unknown>>)[key];
}

afterEach(() => {
  cleanup();
  fixture.hoverRow = null;
  vi.useRealTimers();
});

describe("the sidebar's pull request list", () => {
  it("asks the catalog to read a row the pointer rests on for 300 ms", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const hoverRow = vi.fn();
    fixture.hoverRow = hoverRow;
    const rowElement = renderList();

    fireEvent.pointerOver(rowElement, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(299));
    expect(hoverRow).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(1));

    expect(hoverRow).toHaveBeenCalledWith(URL);
  });

  it("asks for the row whose control the keyboard rests on for 300 ms, and not once focus leaves first", () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const hoverRow = vi.fn();
    fixture.hoverRow = hoverRow;
    const rowElement = renderList();
    const control = rowElement.querySelector<HTMLElement>("button")!;
    const outside = document.createElement("button");
    document.body.append(outside);

    // Focus leaves the list before the rest's 300 ms: nothing.
    act(() => control.focus());
    act(() => vi.advanceTimersByTime(100));
    act(() => outside.focus());
    act(() => vi.advanceTimersByTime(1000));
    expect(hoverRow).not.toHaveBeenCalled();

    act(() => control.focus());
    act(() => vi.advanceTimersByTime(299));
    expect(hoverRow).not.toHaveBeenCalled();
    act(() => vi.advanceTimersByTime(1));
    expect(hoverRow).toHaveBeenCalledWith(URL);
    outside.remove();
  });

  it("attaches no hover handler where the catalog doesn't serve the list", () => {
    const rowElement = renderList();

    const props = hoverProps(rowElement);
    expect(props.onPointerOver).toBeUndefined();
    expect(props.onPointerLeave).toBeUndefined();
    expect(props.onFocus).toBeUndefined();
    expect(props.onBlur).toBeUndefined();
  });
});
