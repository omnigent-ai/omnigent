import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useCiBabysitAction } from "./PullRequestCiBabysit";

// The active session snapshot supplies permissions without a sidebar list.
vi.mock("@/hooks/useSidebarData", () => ({ useLoadedConversations: () => ({ data: undefined }) }));

const url = "https://github.com/example/app/pull/7";
const path = "/v1/sessions/session/pull-requests/ci-babysit";
const pr = { url, number: 7, state: "OPEN", author: "Octo", is_draft: false };
const overview = {
  provider: "github",
  selected_pr_url: url,
  auth: { selected_account: "octo" },
  pr,
};
const off = { state: "off", wakes: 0, last_head: null };

type Info = NonNullable<Parameters<typeof useCiBabysitAction>[1]>;

function Checks({ info }: { info: Info }) {
  return useCiBabysitAction("session", info);
}

function setup(options: { enabled?: boolean; owner?: boolean; info?: Info } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity } },
  });
  client.setQueryData(["session", "session"], {
    sideChatAllowed: options.owner ?? true,
    permissionLevel: 4,
  });
  const tree = (info: Info) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { ci_babysit: options.enabled ?? true } }}
      >
        <Checks info={info} />
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(tree(options.info ?? overview));
  return (info: Info) => view.rerender(tree(info));
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Babysit CI", () => {
  it.each([
    ["disabled", { enabled: false }],
    ["a shared session editor", { owner: false }],
    ["another author", { info: { ...overview, auth: { selected_account: "someone" } } }],
    ["a merged PR", { info: { ...overview, pr: { ...pr, state: "MERGED" } } }],
    ["a different selected PR", { info: { ...overview, selected_pr_url: url + "0" } }],
    ["a read-only host", { info: { ...overview, read_only: true } }],
    ["missing checks access", { info: { ...overview, pr: { ...pr, checks_supported: false } } }],
    ["another provider", { info: { ...overview, provider: "gitlab" } }],
  ] as const)("makes no requests for %s", (_name, options) => {
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    setup(options);
    expect(screen.queryByRole("button")).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  });

  it("hides the control when a server no longer serves the watch", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({}, { status: 404 })));
    setup();
    expect(screen.getByRole("button")).toBeDisabled();
    await waitFor(() => expect(screen.queryByRole("button")).toBeNull());
  });

  it("explains the draft wait, starts on confirmation and stops the same watch", async () => {
    const user = userEvent.setup();
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json(off))
      .mockResolvedValueOnce(Response.json({ ...off, state: "watching" }))
      .mockResolvedValueOnce(Response.json(off));
    vi.stubGlobal("fetch", fetch);
    setup({ info: { ...overview, pr: { ...pr, is_draft: true } } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Babysit CI" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Babysit CI" }));
    expect(screen.getByText(/when this draft is ready for review/)).toBeVisible();
    expect(fetch).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "Start babysitting" }));
    await user.click(await screen.findByRole("button", { name: "Babysitting CI" }));
    await user.click(screen.getByRole("button", { name: "Stop babysitting" }));
    expect(await screen.findByRole("button", { name: "Babysit CI" })).toBeEnabled();
    expect(fetch.mock.calls[0][0]).toBe(path + "?" + new URLSearchParams({ url }));
    expect(
      fetch.mock.calls
        .slice(1)
        .map(([endpoint, options]) => [endpoint, options.method, JSON.parse(options.body)]),
    ).toEqual([
      [path, "PUT", { url, enabled: true }],
      [path, "PUT", { url, enabled: false }],
    ]);
  });

  it("shows saved activity, drops the dialog on PR change and reconciles an uncertain update", async () => {
    const user = userEvent.setup();
    const watching = { state: "watching", wakes: 1, last_head: "a".repeat(40) };
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(Response.json(watching))
        .mockResolvedValueOnce(Response.json(off))
        .mockRejectedValueOnce(new TypeError("Lost reply"))
        .mockResolvedValueOnce(Response.json({ ...off, state: "watching" })),
    );
    const change = setup();
    await user.click(await screen.findByRole("button", { name: "Babysitting CI" }));
    expect(screen.getByRole("status")).toHaveTextContent("1 agent turn · Last on aaaaaaa");
    const other = url + "0";
    change({ ...overview, selected_pr_url: other, pr: { ...pr, url: other, number: 70 } });
    expect(screen.queryByRole("dialog")).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: "Babysit CI" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Babysit CI" }));
    await user.click(screen.getByRole("button", { name: "Start babysitting" }));
    expect(await screen.findByRole("button", { name: "Stop babysitting" })).toBeEnabled();
    expect(screen.getByRole("alert")).toHaveTextContent("Lost reply");
  });
});
