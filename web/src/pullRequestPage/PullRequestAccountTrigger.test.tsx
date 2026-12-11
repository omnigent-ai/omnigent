import { QueryClient, QueryClientProvider, useMutation } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  holdPullRequestStateChanges,
  resetPullRequestStateHoldsForTests,
} from "@/lib/pullRequestStateHolds";
import { setSessionHost } from "@/lib/sessionHost";
import type * as PullRequestsModule from "@/newPullRequestPage/hooks/usePullRequests";
import type {
  PullRequestInfo,
  PullRequestPreferenceInput,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { pullRequestRecordKey, sessionRecordOwner } from "@/lib/pullRequestRecord";

import {
  commentEditKey,
  resetCommentEditsForTests,
  updateCommentEdit,
} from "@/pullRequestComments/commentEditStore";
import type * as PendingReviewChangesModule from "@/pullRequestReviews/pendingReviewChanges";
import type { PendingHold } from "@/pullRequestReviews/pendingReviewChanges";
import { draftOwner } from "@/lib/workspaceDraftOwner";

import type * as RouteModule from "./pullRequestPageRoute";
import {
  headerAccountFor,
  PullRequestAccountTrigger,
  type PullRequestHeaderAccount,
} from "./PullRequestAccountTrigger";
import { forgetRepositoryAccounts, shownLogin } from "./pullRequestAccountScope";

const PR_URL = "https://github.com/acme/app/pull/7";
const OTHER_PR_URL = "https://github.com/acme/app/pull/8";

// Pending-review holds, by PR, as the review's store lists them for the workspace user.
const pendingHolds = vi.hoisted(() => ({ byUrl: new Map<string, unknown[]>() }));
vi.mock("@/pullRequestReviews/pendingReviewChanges", async (importOriginal) => ({
  ...(await importOriginal<typeof PendingReviewChangesModule>()),
  pendingHoldsOf: (_owner: string, prUrl: string) => pendingHolds.byUrl.get(prUrl) ?? [],
}));

const served = vi.hoisted(() => ({ methods: new Set<string>(["setPullRequestAccount"]) }));
vi.mock("./pullRequestPageRoute", async (importOriginal) => ({
  ...(await importOriginal<typeof RouteModule>()),
  usePullRequestMethodServed: (_session: string, method: string) => served.methods.has(method),
}));

// Each switch the trigger sends, by the session it goes through; the host answers each in turn.
const switches = vi.hoisted(() => ({
  sent: [] as { session: string | undefined; body: PullRequestPreferenceInput }[],
  answer: (() => Promise.resolve({})) as () => Promise<unknown>,
}));
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof PullRequestsModule>()),
  useSetPullRequestPreference: (session: string | undefined) =>
    useMutation({
      mutationFn: (body: PullRequestPreferenceInput) => {
        switches.sent.push({ session, body });
        return switches.answer();
      },
    }),
}));

function account(
  over: Partial<PullRequestHeaderAccount["info"]["auth"]> = {},
  changeSession = "conv_child",
): PullRequestHeaderAccount {
  return {
    changeSession,
    prUrl: PR_URL,
    repository: "acme/app",
    info: {
      auth: {
        authenticated: true,
        hint: null,
        cli: null,
        accounts: [
          { login: "octo", active: true, state: "success", host: "github.com" },
          { login: "octo-work", active: false, state: "success", host: "github.com" },
        ],
        selected_account: "octo",
        ...over,
      },
      capabilities: { account_switching: true } as PullRequestHeaderAccount["info"]["capabilities"],
    },
  };
}

function info(selected: string, prUrl = PR_URL): PullRequestInfo {
  return {
    object: "session.github.info",
    available: true,
    selected_pr_url: prUrl,
    auth: {
      authenticated: true,
      hint: null,
      cli: null,
      accounts: null,
      selected_account: selected,
    },
  } as PullRequestInfo;
}

const infoKey = (session: string, prUrl = PR_URL) =>
  pullRequestRecordKey("pr-page-github-info", prUrl, sessionRecordOwner(session));

let client: QueryClient;
function renderTrigger(value: PullRequestHeaderAccount) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(<PullRequestAccountTrigger account={value} fit="full" />, { wrapper });
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  served.methods = new Set(["setPullRequestAccount"]);
  switches.sent = [];
  switches.answer = () => Promise.resolve({});
});
afterEach(() => {
  resetPullRequestStateHoldsForTests();
  resetCommentEditsForTests();
  pendingHolds.byUrl.clear();
  for (const session of ["conv_parent", "conv_child", "conv_elsewhere", "conv_unknown"]) {
    setSessionHost(session, null);
  }
});

describe("the header's account", () => {
  it("names the login the session's host changes the PR as", () => {
    renderTrigger(account());
    expect(screen.getByRole("button", { name: "Changes as @octo. Change" })).toHaveTextContent(
      "@octo",
    );
  });

  it("says the account isn't known where the host names none, or a login GitHub can't have", () => {
    const { unmount } = renderTrigger(account({ selected_account: null }));
    expect(screen.getByRole("button")).toHaveTextContent("Account unknown");
    unmount();
    renderTrigger(account({ selected_account: "<b>octo</b>" }));
    expect(screen.getByRole("button")).toHaveTextContent("Account unknown");
    expect(screen.queryByText(/octo/)).toBeNull();
  });

  it("is a plain label where there is nothing to switch to, or the host can't switch it", () => {
    const only = [{ login: "octo", active: true, state: "success", host: null }];
    const why = "The only GitHub account this session's host offers";
    const label = () => screen.getByLabelText("Changes as @octo");
    // Where the host could switch but offers just the account shown, the label says so.
    let rendered = renderTrigger(account({ accounts: only }));
    expect(screen.queryByRole("button")).toBeNull();
    expect(label()).toHaveTextContent("@octo");
    expect(label()).toHaveAttribute("title", `Changes as @octo. ${why}`);
    expect(label()).toHaveAccessibleDescription(why);
    rendered.unmount();

    // Elsewhere there's no other account to explain: a host that can't switch, or whose
    // one account isn't the one shown.
    const cantSwitch = account({ accounts: only });
    cantSwitch.info = { ...cantSwitch.info, capabilities: { account_switching: false } as never };
    for (const unexplained of [
      cantSwitch,
      account({ accounts: [{ login: "octo-work", active: false, state: "success", host: null }] }),
    ]) {
      rendered = renderTrigger(unexplained);
      expect(screen.queryByRole("button")).toBeNull();
      expect(label()).toHaveAttribute("title", "Changes as @octo");
      expect(label()).not.toHaveAttribute("aria-description");
      rendered.unmount();
    }
    served.methods = new Set();
    for (const unserved of [account(), account({ accounts: only })]) {
      rendered = renderTrigger(unserved);
      expect(screen.queryByRole("button")).toBeNull();
      expect(label()).not.toHaveAttribute("aria-description");
      rendered.unmount();
    }
  });

  it("names a managed user's login and offers to switch to the host's other account", async () => {
    // What the host reports for gh's two github.com accounts, the active one a managed user's.
    const hostAccounts = [
      { login: "mona-cat_octo", active: true, state: "success", host: "github.com" },
      { login: "monacat", active: false, state: "success", host: "github.com" },
    ];
    renderTrigger(account({ accounts: hostAccounts, selected_account: "mona-cat_octo" }));
    const trigger = screen.getByRole("button", { name: "Changes as @mona-cat_octo. Change" });
    expect(trigger).toHaveTextContent("@mona-cat_octo");
    expect(screen.queryByText("Account unknown")).toBeNull();
    await userEvent.click(trigger);
    const menu = await screen.findByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitemradio")
        .map((item) => item.textContent),
    ).toEqual([expect.stringContaining("@mona-cat_octo"), expect.stringContaining("@monacat")]);
  });

  it("switches through the session that changes the PR, saying the choice is the repository's", async () => {
    renderTrigger(account());
    await userEvent.click(screen.getByRole("button", { name: "Changes as @octo. Change" }));
    const menu = await screen.findByRole("menu");
    expect(within(menu).getByText("For acme/app on this session’s host")).toBeVisible();
    await userEvent.click(within(menu).getByRole("menuitemradio", { name: /@octo-work/ }));
    expect(switches.sent).toEqual([
      { session: "conv_child", body: { account: "octo-work", pr_url: PR_URL } },
    ]);
  });

  it("offers no switch while a change to any PR of the repository is still in flight", async () => {
    const release = holdPullRequestStateChanges(OTHER_PR_URL);
    renderTrigger(account());
    await userEvent.click(screen.getByRole("button", { name: "Changes as @octo. Change" }));
    const choice = within(await screen.findByRole("menu")).getByRole("menuitemradio", {
      name: /@octo-work/,
    });
    expect(choice).toHaveAttribute("data-disabled");
    await userEvent.click(choice);
    expect(switches.sent).toEqual([]);
    act(() => release());
  });

  it("offers no switch while a comment edit on another PR of the repository is unconfirmed", async () => {
    client.setQueryData(infoKey("conv_parent", OTHER_PR_URL), info("octo", OTHER_PR_URL));
    act(() => {
      updateCommentEdit(commentEditKey(draftOwner(), OTHER_PR_URL, "comment_1"), (entry) => ({
        ...entry,
        pending: { change: {} as never, requestId: "request_1" },
      }));
    });
    renderTrigger(account());
    await userEvent.click(screen.getByRole("button", { name: "Changes as @octo. Change" }));
    const choice = within(await screen.findByRole("menu")).getByRole("menuitemradio", {
      name: /@octo-work/,
    });
    expect(choice).toHaveAttribute("data-disabled");
    await userEvent.click(choice);
    expect(switches.sent).toEqual([]);
  });

  it("offers no switch while a pending-review change on another PR of the repository is held", async () => {
    client.setQueryData(infoKey("conv_parent", OTHER_PR_URL), info("octo", OTHER_PR_URL));
    pendingHolds.byUrl.set(OTHER_PR_URL, [{ id: "hold_1" } as unknown as PendingHold]);
    renderTrigger(account());
    await userEvent.click(screen.getByRole("button", { name: "Changes as @octo. Change" }));
    const choice = within(await screen.findByRole("menu")).getByRole("menuitemradio", {
      name: /@octo-work/,
    });
    expect(choice).toHaveAttribute("data-disabled");
    await userEvent.click(choice);
    expect(switches.sent).toEqual([]);
  });

  it("marks the parent's account unknown after a switch through the child, until it reads again", async () => {
    setSessionHost("conv_parent", "host_1");
    setSessionHost("conv_child", "host_1");
    client.setQueryData(infoKey("conv_parent"), info("octo"));
    client.setQueryData(infoKey("conv_child"), info("octo"));
    renderTrigger(account());
    await userEvent.click(screen.getByRole("button", { name: "Changes as @octo. Change" }));
    await userEvent.click(
      within(await screen.findByRole("menu")).getByRole("menuitemradio", { name: /@octo-work/ }),
    );
    await waitFor(() =>
      expect(
        client.getQueryData<PullRequestInfo>(infoKey("conv_parent"))?.auth?.selected_account,
      ).toBeNull(),
    );
    expect(client.getQueryState(infoKey("conv_parent"))?.isInvalidated).toBe(true);
  });
});

describe("forgetRepositoryAccounts", () => {
  beforeEach(() => {
    setSessionHost("conv_child", "host_1");
    setSessionHost("conv_parent", "host_1");
    setSessionHost("conv_elsewhere", "host_2");
  });

  it("forgets the account of every session on the host, and of one whose host isn't known", () => {
    client.setQueryData(infoKey("conv_parent", OTHER_PR_URL), info("octo", OTHER_PR_URL));
    client.setQueryData(infoKey("conv_unknown"), info("octo"));
    client.setQueryData(infoKey("conv_elsewhere"), info("octo"));
    client.setQueryData(
      infoKey("conv_parent", "https://github.com/acme/other/pull/1"),
      info("octo", "https://github.com/acme/other/pull/1"),
    );
    client.setQueryData(infoKey("conv_child"), info("octo-work"));
    client.setQueryData(infoKey("conv_child", OTHER_PR_URL), info("octo", OTHER_PR_URL));
    forgetRepositoryAccounts(client, {
      session: "conv_child",
      prUrl: PR_URL,
      keep: { session: "conv_child", prUrl: PR_URL },
    });
    const shown = (key: readonly unknown[]) =>
      client.getQueryData<PullRequestInfo>(key)?.auth?.selected_account;
    expect(shown(infoKey("conv_parent", OTHER_PR_URL))).toBeNull();
    expect(shown(infoKey("conv_unknown"))).toBeNull();
    // Another host saves its own account; another repository keeps its own too.
    expect(shown(infoKey("conv_elsewhere"))).toBe("octo");
    expect(shown(infoKey("conv_parent", "https://github.com/acme/other/pull/1"))).toBe("octo");
    // The switch's own reply already names the new account.
    expect(shown(infoKey("conv_child"))).toBe("octo-work");
    // The same session's other PR of the repository wasn't in the reply, so it forgets too.
    expect(shown(infoKey("conv_child", OTHER_PR_URL))).toBeNull();
  });

  it("forgets the switching session's own account too where the reply was lost", () => {
    client.setQueryData(infoKey("conv_child"), info("octo"));
    forgetRepositoryAccounts(client, { session: "conv_child", prUrl: PR_URL });
    expect(
      client.getQueryData<PullRequestInfo>(infoKey("conv_child"))?.auth?.selected_account,
    ).toBeNull();
  });
});

describe("headerAccountFor", () => {
  const base = { prUrl: PR_URL, repository: "acme/app", info: account().info };

  it("goes through the linking session in a session-free view, never the view's scope", () => {
    const sessionFree = {
      id: "scope_1",
      linkingSessionOf: () => ({ id: "conv_child", name: "Fix the build" }),
    };
    expect(
      headerAccountFor({ ...base, conversationId: "scope_1", sessionFree })?.changeSession,
    ).toBe("conv_child");
    expect(
      headerAccountFor({ ...base, conversationId: "scope_1", sessionFree: { id: "scope_1" } }),
    ).toBeUndefined();
  });

  it("names none where no PR was read", () => {
    expect(
      headerAccountFor({
        ...base,
        prUrl: undefined,
        conversationId: "conv_parent",
        sessionFree: null,
      }),
    ).toBeUndefined();
  });

  it("names no account and offers none to switch to while a stand-in read shows", () => {
    const read = account({ accounts: [{ login: "octo" }, { login: "work" }] as never }).info;
    const shown = headerAccountFor({
      ...base,
      info: read,
      conversationId: "conv_parent",
      sessionFree: null,
      standIn: true,
    });
    expect(shown?.info.auth).toMatchObject({ selected_account: null, accounts: null });
    expect(read.auth.selected_account).toBe("octo");
  });

  it("goes through the view's own session elsewhere", () => {
    expect(
      headerAccountFor({ ...base, conversationId: "conv_parent", sessionFree: null })
        ?.changeSession,
    ).toBe("conv_parent");
  });
});

describe("shownLogin", () => {
  it("keeps only logins in GitHub's format", () => {
    expect(shownLogin("octo-work")).toBe("octo-work");
    expect(shownLogin("a".repeat(39))).toBe("a".repeat(39));
    for (const bad of ["", "-octo", "octo-", "oc--to", "a".repeat(40), "octo cat", "<b>", null]) {
      expect(shownLogin(bad)).toBeNull();
    }
  });

  it("keeps a managed user's login, its `_` and enterprise code within GitHub's 39 characters", () => {
    expect(shownLogin("mona-cat_octo")).toBe("mona-cat_octo");
    const longest = `${"a".repeat(34)}_octo`;
    expect(longest).toHaveLength(39);
    expect(shownLogin(longest)).toBe(longest);
    for (const bad of [
      `${"a".repeat(35)}_octo`,
      "mona_",
      "_octo",
      "mona__octo",
      "mona_oc-to",
      "mona_octo_cat",
      "mona-_octo",
      "monä_octo",
      "mona_octé",
      "mona_octo\n",
      "mona\u0000_octo",
    ]) {
      expect(shownLogin(bad)).toBeNull();
    }
  });
});
