// The list holds a row in place while its menu is open, and lets go once the menu is gone.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ExternalLinkIcon } from "lucide-react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { PullRequestChecks } from "@/newPullRequestPage/hooks/usePullRequests";
import type { PullRequestListStatsResult } from "@/hooks/usePullRequestListStats";
import type { PullRequestListRow } from "@/shell/pullRequestListModel";
import type { PullRequestListEntry } from "@/shell/PullRequestListRows";
import type { PullRequestListEntries } from "@/shell/usePullRequestListEntries";
import { usePaletteCommandsStore } from "@/store/paletteCommands";

import { PullRequestListPage, type PullRequestListPageProps } from "./PullRequestListPage";
import type { ListFilter } from "./pullRequestListFilterModel";
import { DEFAULT_PAGE_DISPLAY } from "./pullRequestListPageModel";
import {
  DEFAULT_PULL_REQUEST_LIST_PAGE_VIEW,
  pullRequestListPageViewKey,
} from "./usePullRequestListPageView";

const NO_CHECKS: PullRequestChecks = { passing: 0, failing: 0, pending: 0, total: 0, runs: [] };

const fixture = vi.hoisted(() => ({
  rows: [] as PullRequestListRow[],
  /** Labels a row's live read reports, by URL; a row without an entry wasn't read. */
  labels: new Map<string, string[]>(),
}));

vi.mock("@/shell/usePullRequestListEntries", () => ({
  usePullRequestListEntries: (): PullRequestListEntries => {
    const entries = fixture.rows.map(
      (listRow) =>
        ({
          association: {
            url: listRow.url,
            host: "github.com",
            repository: listRow.repository,
            number: listRow.number,
            relationship: "created",
          },
          row: listRow,
          pr: fixture.labels.has(listRow.url)
            ? {
                url: listRow.url,
                labels: fixture.labels.get(listRow.url)!.map((name) => ({ name })),
              }
            : undefined,
          offline: false,
          statsService: "github",
          statsGap: undefined,
          status: "ready",
          error: undefined,
          mergeHead: undefined,
          mergeHint: undefined,
          mergeUnavailable: true,
        }) as PullRequestListEntry,
    );
    return {
      entries,
      rows: fixture.rows,
      entriesByUrl: new Map(entries.map((entry) => [entry.row.url, entry])),
      stats: { status: "ready", byUrl: new Map() } as unknown as PullRequestListStatsResult,
      statsColumns: true,
      canUnlink: false,
      removalOf: () => ({ kind: "none" }) as never,
      finished: [],
      actionsFor: (entry) => [
        {
          id: "open-on-provider",
          section: "open",
          label: "Open on GitHub",
          paletteLabel: `Open #${entry.row.number} on GitHub`,
          icon: ExternalLinkIcon,
          href: entry.row.url,
          run: () => {},
        },
      ],
      mergeRequestedFor: () => false,
      unlinkFinishedCommand: undefined,
      rowCommands: [],
      mergeDialog: null,
      changeInFlightFor: () => null,
      hoverRow: null,
    };
  },
}));

function row(over: Partial<PullRequestListRow> = {}): PullRequestListRow {
  const number = over.number ?? 1;
  return {
    url: `https://github.com/acme/app/pull/${number}`,
    number,
    title: `Change ${number}`,
    repository: "acme/app",
    state: "open",
    author: "ada",
    headRef: `ada/change-${number}`,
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
    ...over,
  };
}

/** The list, grouped by status and narrowed by `filters`, with props a test may change between renders. */
function renderList(
  props: Partial<PullRequestListPageProps> & { placeholder?: ReactNode } = {},
  filters: readonly ListFilter[] = [],
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let conversationId = "conv_1";
  const grouped = (id: string) =>
    client.setQueryData(pullRequestListPageViewKey(id), {
      ...DEFAULT_PULL_REQUEST_LIST_PAGE_VIEW,
      display: { ...DEFAULT_PAGE_DISPLAY, grouping: "status" },
      filters,
    });
  grouped(conversationId);
  const tree = () => (
    <QueryClientProvider client={client}>
      <PullRequestListPage
        conversationId={conversationId}
        active
        associations={[]}
        hostOffline={false}
        sandboxAsleep={false}
        onSelect={vi.fn()}
        unlinkPending={false}
        {...props}
      />
    </QueryClientProvider>
  );
  const view = render(tree());
  return {
    rerender: () => view.rerender(tree()),
    switchTo: (next: string) => {
      conversationId = next;
      grouped(next);
      view.rerender(tree());
    },
  };
}

const rowNamed = (title: string) =>
  screen.getAllByRole("row").find((element) => element.textContent?.includes(title))!;
// An open menu hides the rest of the page from assistive tech; the groups are still drawn.
const group = (title: string) => screen.queryByRole("region", { name: title, hidden: true });

const draft = () => row({ number: 1, title: "Draft change", state: "draft" });
const ready = () => row({ number: 1, title: "Draft change", state: "open" });
const other = () => row({ number: 2, title: "Other change", state: "open" });

beforeEach(() => {
  fixture.rows = [draft(), other()];
  fixture.labels = new Map();
});

afterEach(() => {
  cleanup();
  usePaletteCommandsStore.setState({ groups: {} });
});

async function openDraftMenu(props: Partial<PullRequestListPageProps> = {}) {
  const view = renderList(props);
  expect(within(group("Draft")!).getByText("Draft change")).toBeInTheDocument();
  fireEvent.contextMenu(rowNamed("Draft change"));
  const menu = await screen.findByRole("menu");
  return { view, menu };
}

describe("PullRequestListPage's row menu", () => {
  it("stays open as its PR changes group, and the row moves once the menu closes", async () => {
    const user = userEvent.setup();
    const { view, menu } = await openDraftMenu();
    // Marked ready: its read now puts it in Open, while its menu is still open.
    fixture.rows = [ready(), other()];
    view.rerender();
    expect(screen.getByRole("menu")).toBe(menu);
    expect(within(group("Draft")!).getByText("Draft change")).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(group("Draft")).toBeNull();
    expect(within(group("Open")!).getByText("Draft change")).toBeInTheDocument();
  });

  it("keeps its row as a filter it no longer matches would leave it out, until the menu closes", async () => {
    const user = userEvent.setup();
    fixture.labels = new Map([
      [draft().url, ["bug"]],
      [other().url, []],
    ]);
    const bugs: ListFilter = {
      field: "label",
      operator: "anyOf",
      values: ["github:github.com/bug"],
    };
    const view = renderList({ filtersByRepository: true }, [bugs]);
    expect(rowNamed("Draft change")).toBeDefined();
    expect(screen.queryByText("Other change")).toBeNull();
    fireEvent.contextMenu(rowNamed("Draft change"));
    const menu = await screen.findByRole("menu");
    // Its label is removed elsewhere while the menu is open.
    fixture.labels = new Map([
      [draft().url, []],
      [other().url, []],
    ]);
    view.rerender();
    expect(screen.getByRole("menu")).toBe(menu);
    expect(screen.getByText("Draft change")).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(screen.queryByText("Draft change")).toBeNull();
  });

  describe("lets go of its row once the menu is gone without closing", () => {
    it("when its row leaves the list and comes back", async () => {
      const { view } = await openDraftMenu();
      fixture.rows = [other()];
      view.rerender();
      fixture.rows = [ready(), other()];
      view.rerender();
      await waitFor(() => expect(group("Draft")).toBeNull());
      expect(within(group("Open")!).getByText("Draft change")).toBeInTheDocument();
    });

    it("when a placeholder takes the rows' place", async () => {
      const props: Partial<PullRequestListPageProps> = {};
      const { view } = await openDraftMenu(props);
      props.placeholder = <p>Loading pull requests…</p>;
      view.rerender();
      fixture.rows = [ready(), other()];
      delete props.placeholder;
      view.rerender();
      await waitFor(() => expect(group("Draft")).toBeNull());
      expect(within(group("Open")!).getByText("Draft change")).toBeInTheDocument();
    });

    it("when the list shows another session", async () => {
      const { view } = await openDraftMenu();
      fixture.rows = [ready(), other()];
      view.switchTo("conv_2");
      await waitFor(() => expect(group("Draft")).toBeNull());
      expect(within(group("Open")!).getByText("Draft change")).toBeInTheDocument();
    });
  });
});
