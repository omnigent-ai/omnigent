// A PR mentioned in chat that the session doesn't link gets a button that links it, for the
// session's owner only. The network is faked at fetch: the session's GitHub info, its stored
// list of PRs, and the link request itself.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ConversationScopeContext } from "@/components/chat/conversationScope";
import type * as AttachModule from "@/hooks/useAttachSessionPullRequest";
import type { PullRequestInfo } from "@/hooks/usePullRequests";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import type { ServerInfo } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { sessionPullRequestsKey } from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { FileViewerContext } from "@/shell/FileViewerContext";
import type * as LinkToSessionModule from "@/shell/pullRequestLinks/useLinkToSession";
import { usePullRequestAttachStore } from "@/store/pullRequestAttach";
import { useSessionPullRequestIntentStore } from "@/store/sessionPullRequestIntents";

import { FilePathAwareMessageResponse } from "./ChatMarkdown";

vi.mock("@/lib/fetchSessionHostId", () => ({
  fetchSessionHostId: vi.fn().mockResolvedValue("local-host"),
}));
// Snapshots are seeded; one that isn't stays loading.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  getSessionSlim: () => new Promise(() => {}),
}));
// Host liveness comes from app-level providers these tests don't mount.
const host = vi.hoisted(() => ({ offline: false }));
vi.mock("@/hooks/useAttachSessionPullRequest", async (importOriginal) => ({
  ...(await importOriginal<typeof AttachModule>()),
  useSessionHostOffline: () => host.offline,
}));

// Counts the references that pay for a linker: only those that can get a button should.
const linkerMounts = vi.hoisted(() => ({ count: 0 }));
vi.mock("@/shell/pullRequestLinks/useLinkToSession", async (importOriginal) => {
  const actual = await importOriginal<typeof LinkToSessionModule>();
  return {
    ...actual,
    useSessionPullRequestLinker: (
      ...args: Parameters<typeof actual.useSessionPullRequestLinker>
    ) => {
      linkerMounts.count += 1;
      return actual.useSessionPullRequestLinker(...args);
    },
  };
});

const SESSION_ID = "conv_1";
const GITHUB_INFO_PATH = `/v1/sessions/${SESSION_ID}/resources/github`;
const ATTACH_PATH = `${GITHUB_INFO_PATH}/prs`;
const STORED_LIST_PATH = `/v1/sessions/${SESSION_ID}/pull-requests`;
const OWNER_ONLY = "Only the session's owner can change its pull requests.";

function linkedPullRequest(repository: string, number: number) {
  return {
    url: `https://github.com/${repository}/pull/${number}`,
    host: "github.com",
    repository,
    number,
    relationship: "attached" as const,
  };
}

/** What the session links: acme/app's #4242 to #4249 unless a test links more. */
let linked = [4242, 4243, 4244, 4245, 4246, 4247, 4248, 4249].map((number) =>
  linkedPullRequest("acme/app", number),
);

/** PRs only chat's own copy of the session's info lists, such as one inferred from the branch. */
let chatOnly: PullRequestInfo["prs"] = [];

function githubInfo(): PullRequestInfo {
  return {
    object: "session.github.info",
    available: true,
    repo: { name_with_owner: "acme/app", host: "github.com" },
    workspace_repo: { name_with_owner: "acme/app", host: "github.com" },
    prs: [...linked, ...(chatOnly ?? [])],
  };
}

let storedListFails = false;
/** Holds the stored list's answer where a test wants it late. */
let storedListGate: Promise<void> | null = null;

let respondToAttach: () => Response | Promise<Response> = () => Response.json(githubInfo());
const requestPath = (input: RequestInfo | URL) =>
  new URL(input instanceof Request ? input.url : String(input), window.location.href).pathname;
const requestMethod = (input: RequestInfo | URL, init?: RequestInit) =>
  (input instanceof Request ? input.method : init?.method) ?? "GET";
const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
  const path = requestPath(input);
  if (path === ATTACH_PATH && requestMethod(input, init) === "POST") return respondToAttach();
  if (path === GITHUB_INFO_PATH) return Response.json(githubInfo());
  if (path === STORED_LIST_PATH) {
    if (storedListGate) await storedListGate;
    if (storedListFails) return Response.json({ detail: "boom" }, { status: 500 });
    return Response.json({
      object: "list",
      data: linked,
      has_more: false,
      last_id: null,
      synced: true,
    });
  }
  return new Promise<Response>(() => {});
});
const attachRequests = () =>
  fetchMock.mock.calls.filter(
    ([input, init]) => requestPath(input) === ATTACH_PATH && requestMethod(input, init) === "POST",
  );
const githubInfoRequests = () =>
  fetchMock.mock.calls.filter(([input]) => requestPath(input) === GITHUB_INFO_PATH);
const storedListRequests = () =>
  fetchMock.mock.calls.filter(([input]) => requestPath(input) === STORED_LIST_PATH);

let toasts: string[] = [];
const recordToast = (event: Event) =>
  toasts.push(String((event as CustomEvent<{ content: unknown }>).detail.content));

function session(over: Partial<Session> = {}): Session {
  return {
    id: SESSION_ID,
    permissionLevel: 4,
    sideChatAllowed: true,
    parentSessionId: null,
    kind: "default",
    archived: false,
    ...over,
  } as unknown as Session;
}

const FILE_VIEWER = {
  openFile: () => {},
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: SESSION_ID,
  workspaceRoot: "/home/u/ws",
  workspaceHome: "/home/u",
};

let client: QueryClient;

function seed({
  snapshot = session(),
  storedList = linked,
}: { snapshot?: Session | null; storedList?: typeof linked | null } = {}): void {
  client.setQueryData(["github-info", SESSION_ID], githubInfo());
  if (snapshot) client.setQueryData(["session", SESSION_ID], snapshot);
  if (storedList) {
    client.setQueryData(sessionPullRequestsKey(SESSION_ID), { prs: storedList, synced: true });
  }
}

function renderMarkdown(
  markdown: string,
  {
    wrap = (children) => children,
    linkPullRequestRefs = true,
    storesPullRequests = true,
  }: {
    wrap?: (children: ReactNode) => ReactNode;
    linkPullRequestRefs?: boolean;
    storesPullRequests?: boolean;
  } = {},
) {
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ session_pull_requests: storesPullRequests } as ServerInfo}>
        <SidebarDataProvider>
          <FileViewerContext.Provider value={FILE_VIEWER}>
            {wrap(
              <FilePathAwareMessageResponse linkPullRequestRefs={linkPullRequestRefs}>
                {markdown}
              </FilePathAwareMessageResponse>,
            )}
          </FileViewerContext.Provider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

const linkButtons = () =>
  screen
    .queryAllByRole("button", { name: /to this session$/ })
    .map((button) => button.getAttribute("aria-label"));

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  linked = [4242, 4243, 4244, 4245, 4246, 4247, 4248, 4249].map((number) =>
    linkedPullRequest("acme/app", number),
  );
  chatOnly = [];
  storedListFails = false;
  storedListGate = null;
  linkerMounts.count = 0;
  respondToAttach = () => Response.json(githubInfo());
  toasts = [];
  window.addEventListener("omnigent:toast", recordToast);
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  client.clear();
  window.removeEventListener("omnigent:toast", recordToast);
  vi.unstubAllGlobals();
  host.offline = false;
  usePullRequestAttachStore.setState({ attempts: {}, drafts: {}, lastAttached: null });
  useSessionPullRequestIntentStore.setState({ bySession: {}, unconfirmed: {} });
});

describe("linking a PR mentioned in chat to the session", () => {
  it("offers it on each unlinked PR, naming what it links, and nowhere else", () => {
    seed();
    renderMarkdown(
      "Linked #4242 and https://github.com/acme/app/pull/4243. Unlinked #99, acme/other#12, " +
        "PR 4300 and https://github.com/acme/lib/pull/7.",
    );
    expect(linkButtons()).toEqual([
      "Link acme/other#12 to this session",
      // `PR 4300` names no repo: the button says which one the number range picked.
      "Link acme/app#4300 to this session",
      "Link acme/lib#7 to this session",
    ]);
    // Unlinked `#99` names no repo, so it stays plain text to select and copy.
    expect(screen.getByText("#99").tagName).toBe("SPAN");
    // No text of their own, so selecting or copying the message never takes them along.
    for (const button of screen.getAllByRole("button", { name: /to this session$/ })) {
      expect(button.textContent).toBe("");
      expect(button.className).toContain("select-none");
    }
  });

  it.each([
    ["a reference", "See acme/other#12 here.", "Link acme/other#12 to this session"],
    [
      "a full URL",
      "See https://github.com/acme/lib/pull/7 here.",
      "Link acme/lib#7 to this session",
    ],
  ])("puts the button beside the link of %s, never inside it", (_case, markdown, name) => {
    seed();
    renderMarkdown(markdown);
    const button = screen.getByRole("button", { name });
    expect(button.closest("a")).toBeNull();
    expect(button.previousElementSibling?.tagName).toBe("A");
  });

  it.each([
    ["one inferred from the branch", { chat: ["inferred", 5000] }, "Branch PR is #5000."],
    // Chat's copy still lists it after an unlink elsewhere; the session's list doesn't.
    ["one unlinked elsewhere", { chat: ["attached", 4242], dropFromList: 4242 }, "Earlier: #4242."],
    ["one in a list", { chat: ["inferred", 5000] }, "- #5000\n- #4243"],
  ] as const)("never offers one on a bare number, such as %s", (_case, setup, markdown) => {
    chatOnly = [{ ...linkedPullRequest("acme/app", setup.chat[1]), relationship: setup.chat[0] }];
    const dropped = "dropFromList" in setup ? setup.dropFromList : null;
    seed({ storedList: linked.filter((pr) => pr.number !== dropped) });
    renderMarkdown(markdown);
    expect(screen.getAllByRole("link").length).toBeGreaterThan(0);
    expect(linkButtons()).toEqual([]);
    expect(linkerMounts.count).toBe(0);
  });

  it("offers nothing, and asks for nothing more, on a server that keeps no list of PRs", async () => {
    seed({ storedList: null });
    // The info the PR page caches there, which can stand in for the list once loaded.
    client.setQueryData(["pr-page-github-info", SESSION_ID], githubInfo());
    renderMarkdown("See acme/other#12 and https://github.com/acme/lib/pull/7.", {
      storesPullRequests: false,
    });
    await act(async () => {});
    expect(screen.getByRole("link", { name: /acme\/other#12/ })).toBeVisible();
    expect(linkButtons()).toEqual([]);
    expect(linkerMounts.count).toBe(0);
    expect(storedListRequests()).toHaveLength(0);
  });

  it("offers nothing until the session has loaded", () => {
    seed({ snapshot: null });
    renderMarkdown("See acme/other#12.");
    expect(linkButtons()).toEqual([]);
    expect(linkerMounts.count).toBe(0);
  });

  it("reads a failing list of the session's PRs once, however many references mount", async () => {
    seed({ storedList: null });
    storedListFails = true;
    renderMarkdown("See acme/other#12.");
    await waitFor(() =>
      expect(client.getQueryState(sessionPullRequestsKey(SESSION_ID))?.status).toBe("error"),
    );
    // Later references mount after it failed, as a streamed reply's do.
    for (const number of [13, 14, 15, 16, 17]) renderMarkdown(`See acme/other#${number}.`);
    await act(async () => {});
    expect(storedListRequests()).toHaveLength(1);
    expect(linkButtons()).toEqual([]);
  });

  it("waits for the session's list, so a linked PR never flashes a button", () => {
    seed({ storedList: null });
    renderMarkdown("See acme/app#4242 and acme/other#12.");
    expect(linkButtons()).toEqual([]);
  });

  it.each([
    ["an editor who isn't the owner", session({ permissionLevel: 2, sideChatAllowed: false })],
    ["a viewer", session({ permissionLevel: 1, sideChatAllowed: false })],
    ["an archived session", session({ archived: true })],
    ["a sub-agent's session", session({ parentSessionId: "conv_parent", kind: "sub_agent" })],
    ["a side chat opened on its own", session({ sideChatParentId: "conv_parent" })],
  ])("offers nothing to %s", (_case, snapshot) => {
    seed({ snapshot });
    renderMarkdown("See acme/other#12.");
    expect(screen.getByRole("link", { name: /acme\/other#12/ })).toBeVisible();
    expect(linkButtons()).toEqual([]);
    expect(linkerMounts.count).toBe(0);
  });

  it("offers nothing in text that doesn't link PR references, such as tool output", () => {
    seed();
    renderMarkdown("See https://github.com/acme/lib/pull/7.", { linkPullRequestRefs: false });
    expect(screen.getByRole("link", { name: /lib#7/ })).toBeVisible();
    expect(linkButtons()).toEqual([]);
  });

  it("offers nothing in a side chat pane", () => {
    seed();
    client.setQueryData(["github-info", "conv_child"], githubInfo());
    renderMarkdown("See acme/other#12.", {
      wrap: (children) => (
        <ConversationScopeContext.Provider value="conv_child">
          {children}
        </ConversationScopeContext.Provider>
      ),
    });
    expect(screen.getByRole("link", { name: /acme\/other#12/ })).toBeVisible();
    expect(linkButtons()).toEqual([]);
  });

  it("links it, says so, and links the session's bare mentions of it too", async () => {
    seed();
    renderMarkdown("See acme/app#4300; later just #4300.");
    expect(screen.getByText("#4300").closest("a")).toBeNull();
    respondToAttach = () => {
      linked = [...linked, linkedPullRequest("acme/app", 4300)];
      return Response.json(githubInfo());
    };

    const button = screen.getByRole("button", { name: "Link acme/app#4300 to this session" });
    fireEvent.click(button);
    // It shows linked at once, so only the button says the link is still running.
    expect(button).toHaveAttribute("data-link-phase", "linking");

    await waitFor(() => expect(toasts).toEqual(["Linked acme/app#4300 to this session"]));
    const [[input, init]] = attachRequests();
    const body = input instanceof Request ? await input.clone().text() : String(init?.body);
    expect(JSON.parse(body)).toEqual({
      url: "https://github.com/acme/app/pull/4300",
      action: "attach",
    });
    expect(linkButtons()).toEqual([]);
    // Chat's own copy of the session's PRs is read again, so `#4300` resolves now.
    expect(githubInfoRequests().length).toBeGreaterThan(0);
    expect(await screen.findByRole("link", { name: "#4300" })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/4300",
    );
  });

  it.each([
    [
      "a PR the host can't read",
      () =>
        Response.json(
          { detail: "Cannot access this pull request using gh on the host" },
          { status: 400 },
        ),
      "Couldn’t link acme/other#12: Cannot access this pull request using gh on the host",
      "failed",
    ],
    [
      "a user who isn't the owner",
      () => Response.json({ detail: OWNER_ONLY }, { status: 403 }),
      `Couldn’t link acme/other#12: ${OWNER_ONLY}`,
      // Trying again can't help, so the button goes.
      null,
    ],
  ])("says why it couldn't link %s", async (_case, respond, toast, phase) => {
    seed();
    respondToAttach = respond;
    renderMarkdown("See acme/other#12.");
    fireEvent.click(screen.getByRole("button", { name: "Link acme/other#12 to this session" }));

    await waitFor(() => expect(toasts).toEqual([toast]));
    const button = screen.queryByRole("button", { name: "Link acme/other#12 to this session" });
    if (phase === null) expect(button).toBeNull();
    else {
      expect(button).toHaveAttribute("data-link-phase", phase);
      // Not only on hover: a screen reader hears why.
      expect(button).toHaveAccessibleDescription(toast.replace(" acme/other#12", ""));
    }
  });

  it("still says how a link ended after its message is gone", async () => {
    seed();
    let answer: (response: Response) => void = () => {};
    respondToAttach = () =>
      new Promise<Response>((resolve) => {
        answer = resolve;
      });
    const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    const view = renderMarkdown("See acme/other#12.");
    fireEvent.click(screen.getByRole("button", { name: "Link acme/other#12 to this session" }));
    await waitFor(() => expect(attachRequests()).toHaveLength(1));
    view.unmount();
    linked = [...linked, linkedPullRequest("acme/other", 12)];
    answer(Response.json(githubInfo()));
    await waitFor(() => expect(toasts).toEqual(["Linked acme/other#12 to this session"]));
    expect(consoleError).not.toHaveBeenCalled();
    consoleError.mockRestore();
  });

  it("waits for the session's own list even when the PR page's info is cached", async () => {
    seed({ storedList: null });
    // The PR page's cached info can lag the list: it doesn't have #4242 yet.
    client.setQueryData(["pr-page-github-info", SESSION_ID], { ...githubInfo(), prs: [] });
    let answerList: () => void = () => {};
    storedListGate = new Promise((resolve) => {
      answerList = resolve;
    });
    renderMarkdown("Linked acme/app#4242, unlinked acme/other#12.");
    await act(async () => {});
    expect(linkButtons()).toEqual([]);

    answerList();
    await waitFor(() => expect(linkButtons()).toEqual(["Link acme/other#12 to this session"]));
  });

  it("links a guessed `PR N` on the host of the linked PR it was guessed from", async () => {
    linked = [
      {
        ...linkedPullRequest("other/lib", 10001797),
        url: "https://ghe.example.com/other/lib/pull/10001797",
        host: "ghe.example.com",
      },
    ];
    seed();
    renderMarkdown("PR 10010284 merged.");
    fireEvent.click(
      screen.getByRole("button", { name: "Link other/lib#10010284 to this session" }),
    );
    await waitFor(() => expect(attachRequests()).toHaveLength(1));
    const [[input, init]] = attachRequests();
    const body = input instanceof Request ? await input.clone().text() : String(init?.body);
    expect(JSON.parse(body)).toMatchObject({
      url: "https://ghe.example.com/other/lib/pull/10010284",
    });
  });

  it("says the host is away rather than an older failure", async () => {
    seed();
    respondToAttach = () =>
      Response.json({ detail: "Cannot access this pull request" }, { status: 400 });
    renderMarkdown("See acme/other#12.");
    const name = "Link acme/other#12 to this session";
    fireEvent.click(screen.getByRole("button", { name }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name })).toHaveAttribute("data-link-phase", "failed"),
    );
    cleanup();
    host.offline = true;
    renderMarkdown("See acme/other#12.");
    expect(screen.getByRole("button", { name })).toHaveAccessibleDescription(
      /reconnect the session’s host/,
    );
  });

  it("tries again from a failed link", async () => {
    seed();
    respondToAttach = () =>
      Response.json({ detail: "Cannot access this pull request" }, { status: 400 });
    renderMarkdown("See acme/other#12.");
    const button = () => screen.getByRole("button", { name: "Link acme/other#12 to this session" });
    fireEvent.click(button());
    await waitFor(() => expect(button()).toHaveAttribute("data-link-phase", "failed"));

    respondToAttach = () => {
      linked = [...linked, linkedPullRequest("acme/other", 12)];
      return Response.json(githubInfo());
    };
    fireEvent.click(button());
    await waitFor(() => expect(toasts.at(-1)).toBe("Linked acme/other#12 to this session"));
    expect(attachRequests()).toHaveLength(2);
  });

  it("greys it out with the reason while the session's host is away", async () => {
    host.offline = true;
    seed();
    renderMarkdown("See acme/other#12.");
    const button = screen.getByRole("button", { name: "Link acme/other#12 to this session" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(/reconnect the session’s host/);
    act(() => button.focus());
    expect((await screen.findAllByText(/reconnect the session’s host/)).length).toBeGreaterThan(0);
    // A tap can't hover, so activating it says why instead.
    fireEvent.click(button);
    await act(async () => {});
    expect(attachRequests()).toHaveLength(0);
    expect(toasts).toEqual([expect.stringMatching(/reconnect the session’s host/)]);
  });
});
