// A PR link in a pull request's own view, with Pull Requests v2, opens where the user chose: in
// its own tab of the sidebar on screen, or on its code host. Rendered through the PR view's real
// Markdown components and reference scope; the host's lookup is stubbed.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from "vitest";

const host = vi.hoisted(() => ({
  pullRequestsV2: true,
  // What Automatic gives, as the server's `pull_request_open_in_omnigent` policy would.
  automatic: "omnigent" as "omnigent" | "github",
  lookups: [] as { url: string; answer: (data: unknown) => void }[],
}));

vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => host.pullRequestsV2 }));
vi.mock("@/pullRequestPage/pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestMethodServed: (_session: string, method: string) => method === "lookupPullRequest",
}));
vi.mock("@/lib/githubAutomaticReads", () => ({
  useAutomaticReadsAllowed: () => true,
  automaticReadsAllowed: () => true,
}));
vi.mock("@/lib/pullRequestReferences/nearViewport", () => ({
  useHasBeenNearViewport: () => true,
}));
vi.mock("@/lib/hostPullRequestReads", () => ({
  readPullRequestLookupOnHost: (_session: string, url: string) =>
    new Promise((resolve) => {
      host.lookups.push({ url, answer: resolve });
    }),
}));
vi.mock("@/lib/pullRequestOpenDestination", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  usePullRequestOpenPolicy: () => host.automatic,
}));

import { MessageResponse } from "@/components/ai-elements/message";
import { GITHUB_MARKDOWN_REHYPE_PLUGINS } from "@/lib/githubMarkdownPlugins";
import { PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY } from "@/lib/pullRequestOpenDestination";
import { PULL_REQUEST_MARKDOWN_COMPONENTS } from "@/newPullRequestPage/shell/PullRequestDetails";
import {
  FileViewerContext,
  type PullRequestsTarget,
  type ShowPullRequestsOptions,
} from "@/shell/FileViewerContext";
import { PullRequestReferenceScope } from "@/shell/pullRequestReferences/PullRequestReferenceScope";

import { usePullRequestPageLinkBehavior } from "./usePullRequestPageLinkBehavior";

const PAGE = "https://github.com/acme/app/pull/40";
const OTHER = "https://github.com/acme/app/pull/12";
const BODY = `Follows up on [the parser fix](${OTHER}), and #12 again.`;
const SIDEBAR_HINT = "Opens in the workspace sidebar";
const FOUND = {
  url: OTHER,
  number: 12,
  title: "Teach the parser to strip input",
  state: "OPEN",
  is_draft: false,
  repository: "acme/app",
  updated_at: null,
};

let queryClient: QueryClient;
let showPullRequests: Mock<(target: PullRequestsTarget, options: ShowPullRequestsOptions) => void>;

/** A PR's view, as its panel draws its description, in a sidebar that shows PR tabs or not. */
function PullRequestView({
  conversationId,
  body,
}: {
  conversationId: string;
  body: string;
}): ReactNode {
  const behavior = usePullRequestPageLinkBehavior(conversationId);
  return (
    <PullRequestReferenceScope
      pullRequestUrl={PAGE}
      conversationId={conversationId}
      behavior={behavior}
    >
      <MessageResponse
        rehypePluginsAfterSanitizing={GITHUB_MARKDOWN_REHYPE_PLUGINS}
        components={PULL_REQUEST_MARKDOWN_COMPONENTS}
      >
        {body}
      </MessageResponse>
    </PullRequestReferenceScope>
  );
}

/** The chat's file viewer, whose sidebar shows PRs in their own tabs where `tabs` says. */
function viewerFor(tabs: boolean) {
  return {
    openFile: vi.fn(),
    openGithubTab: vi.fn(),
    isChangedPath: () => false,
    conversationId: "conv_1",
    workspaceRoot: null,
    workspaceHome: null,
    ...(tabs ? { showPullRequests, showsPullRequestTabs: true } : {}),
  };
}

function renderView({ tabs = true, body = BODY }: { tabs?: boolean; body?: string } = {}) {
  const viewer = viewerFor(tabs);
  return render(
    <QueryClientProvider client={queryClient}>
      <FileViewerContext.Provider value={viewer}>
        <PullRequestView conversationId="conv_1" body={body} />
      </FileViewerContext.Provider>
    </QueryClientProvider>,
  );
}

const click = (link: HTMLElement, init: MouseEventInit = {}) => {
  const event = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0, ...init });
  act(() => {
    link.dispatchEvent(event);
  });
  return event;
};

const descriptionLink = () => screen.getByRole("link", { name: /the parser fix/ });
const shorthandLink = () => screen.getByRole("link", { name: /^#12/ });

/** Answers the PR's lookup, once the view has sent it. */
async function answerLookup(data: unknown) {
  await waitFor(() => expect(host.lookups.length).toBeGreaterThan(0));
  await answerAll(data);
}

async function answerAll(data: unknown) {
  await act(async () => {
    for (const lookup of host.lookups) lookup.answer(data);
  });
}

beforeEach(() => {
  queryClient = new QueryClient();
  showPullRequests = vi.fn();
  Object.assign(host, { pullRequestsV2: true, automatic: "omnigent", lookups: [] });
  window.localStorage.removeItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY);
  vi.spyOn(window, "open").mockReturnValue(null);
});

afterEach(async () => {
  cleanup();
  await answerAll(null);
  queryClient.clear();
  vi.restoreAllMocks();
  window.localStorage.removeItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY);
});

describe("a PR link in a pull request's view", () => {
  it.each([
    ["a description link", descriptionLink],
    ["a #N", shorthandLink],
  ])("opens %s in its own sidebar tab on a plain click, as its title says", (_name, link) => {
    renderView();
    expect(link()).toHaveAttribute("title", `${SIDEBAR_HINT} · ${OTHER}`);
    const event = click(link());
    expect(event.defaultPrevented).toBe(true);
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: OTHER },
      { classic: "stay" },
    );
    expect(window.open).not.toHaveBeenCalled();
  });

  it("opens the section a link names, such as the linked PR's files", () => {
    renderView({ body: `See [its files](${OTHER}/files).` });
    click(screen.getByRole("link", { name: /its files/ }));
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: `${OTHER}/files` },
      { classic: "stay" },
    );
  });

  it("keeps the section a link names when its card opens the PR in the sidebar", async () => {
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "github");
    const user = userEvent.setup();
    renderView({ body: `See [its files](${OTHER}/files).` });
    await answerLookup(FOUND);
    await user.hover(await screen.findByRole("link", { name: /its files, Open/ }));
    const card = await screen.findByTestId("pull-request-reference-card");
    await user.click(within(card).getByTestId("pull-request-reference-open-in-sidebar"));
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: `${OTHER}/files` },
      { classic: "stay" },
    );
  });

  it("keeps the section a link names when its card opens the PR on GitHub", async () => {
    const user = userEvent.setup();
    renderView({ body: `See [its files](${OTHER}/files).` });
    await answerLookup(FOUND);
    await user.hover(await screen.findByRole("link", { name: /its files, Open/ }));
    const card = await screen.findByTestId("pull-request-reference-card");
    await user.click(within(card).getByTestId("pull-request-reference-open-on-provider"));
    expect(window.open).toHaveBeenCalledWith(
      `${OTHER}/files`,
      expect.anything(),
      expect.anything(),
    );
  });

  it("says so in its title and description, before and after its status arrives", async () => {
    renderView();
    expect(descriptionLink()).toHaveAttribute("title", `${SIDEBAR_HINT} · ${OTHER}`);
    expect(descriptionLink()).toHaveAccessibleDescription(SIDEBAR_HINT);
    await answerLookup(FOUND);
    const withStatus = await screen.findByRole("link", { name: /the parser fix, Open/ });
    expect(withStatus).toHaveAccessibleDescription(SIDEBAR_HINT);
    expect(click(withStatus).defaultPrevented).toBe(true);
    expect(showPullRequests).toHaveBeenCalledTimes(1);
  });

  it("keeps the link's own click where GitHub is chosen, and its card offers the sidebar", async () => {
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "github");
    const user = userEvent.setup();
    renderView();
    await answerLookup(FOUND);
    const link = await screen.findByRole("link", { name: /the parser fix, Open/ });
    expect(link).not.toHaveAttribute("aria-describedby");
    expect(click(link).defaultPrevented).toBe(false);
    expect(showPullRequests).not.toHaveBeenCalled();
    await user.hover(link);
    const card = await screen.findByTestId("pull-request-reference-card");
    await user.click(within(card).getByTestId("pull-request-reference-open-in-sidebar"));
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: OTHER },
      { classic: "stay" },
    );
  });

  it("closes its card once the card's Open in sidebar hides the link, focus in the card", async () => {
    window.localStorage.setItem(PULL_REQUEST_OPEN_DESTINATION_STORAGE_KEY, "github");
    const user = userEvent.setup();
    renderView();
    await answerLookup(FOUND);
    const link = await screen.findByRole("link", { name: /the parser fix, Open/ });
    // The new tab hides the one the link is in.
    let shown = true;
    Object.defineProperty(link, "checkVisibility", { value: () => shown, configurable: true });
    showPullRequests.mockImplementation(() => {
      shown = false;
    });
    await user.hover(link);
    const card = await screen.findByTestId("pull-request-reference-card");
    await user.click(within(card).getByTestId("pull-request-reference-open-in-sidebar"));
    expect(showPullRequests).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByTestId("pull-request-reference-card")).toBeNull());
  });

  it("opens no card once a click shows the PR in a tab that hides the link", async () => {
    const user = userEvent.setup();
    renderView();
    await answerLookup(FOUND);
    const link = await screen.findByRole("link", { name: /the parser fix, Open/ });
    // The new tab hides the one the link is in.
    let shown = true;
    Object.defineProperty(link, "checkVisibility", { value: () => shown, configurable: true });
    showPullRequests.mockImplementation(() => {
      shown = false;
    });
    // Clicked before the card's open delay ends, as a pointer that moves straight to it does.
    await user.hover(link);
    await user.click(link);
    expect(showPullRequests).toHaveBeenCalledTimes(1);
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 600);
      });
    });
    expect(screen.queryByTestId("pull-request-reference-card")).toBeNull();
  });

  it("follows Automatic to GitHub where the policy says so", () => {
    host.automatic = "github";
    renderView();
    expect(click(descriptionLink()).defaultPrevented).toBe(false);
    expect(showPullRequests).not.toHaveBeenCalled();
  });

  it.each([
    ["⌘", { metaKey: true }],
    ["Shift", { shiftKey: true }],
    ["middle", { button: 1 }],
  ])("leaves a %s click to the browser", (_name, init) => {
    renderView();
    expect(click(descriptionLink(), init).defaultPrevented).toBe(false);
    expect(showPullRequests).not.toHaveBeenCalled();
  });

  it("opens on its host where the sidebar doesn't show PR tabs", () => {
    renderView({ tabs: false });
    expect(descriptionLink()).not.toHaveAttribute("aria-describedby");
    expect(click(descriptionLink()).defaultPrevented).toBe(false);
  });

  it("stays a plain link without Pull Requests v2", () => {
    host.pullRequestsV2 = false;
    renderView();
    expect(descriptionLink()).not.toHaveAttribute("title");
    expect(click(descriptionLink()).defaultPrevented).toBe(false);
    expect(showPullRequests).not.toHaveBeenCalled();
  });
});
