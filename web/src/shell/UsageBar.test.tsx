import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Host } from "@/hooks/useHosts";
import { TICK_MS } from "@/hooks/useNow";
import * as identity from "@/lib/identity";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import { bindConversationForTest } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { UsageBar } from "./UsageBar";

afterEach(() => {
  cleanup();
  bindConversationForTest(null);
  conversationRegistry.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function renderBar(hosts: Partial<Host>[] = []) {
  const client = new QueryClient();
  client.setQueryData(["hosts", { includeSandbox: true }], hosts, { updatedAt: 1 });
  client.setQueryData(["harness-labels"], {
    usageHarnesses: new Set(["claude-native", "claude-sdk", "codex-native", "pi"]),
    idleUsageProviders: {
      "claude-native": "claude",
      "claude-sdk": "claude",
      "codex-native": "codex",
      codex: "codex",
    },
    labels: { "claude-sdk": "Claude SDK", pi: "Pi" },
  });
  render(
    <QueryClientProvider client={client}>
      <UsageBar />
    </QueryClientProvider>,
  );
  return client;
}

it("keeps one spot per configured harness through session switches and eviction", () => {
  const fetch = vi.spyOn(globalThis, "fetch");
  renderBar([
    { configured_harnesses: { pi: true, "codex-native": true, hermes: false } },
    {
      configured_harnesses: {
        pi: true,
        "claude-native": true,
        "claude-sdk": true,
        claude: true,
        claude_sdk: true,
        "goose-native": "needs-auth",
      },
    },
    {},
  ]);
  const strip = screen.getByRole("button", { name: /Usage/ });
  expect(strip).toHaveTextContent("Claude CodeClaude SDKCodexPi");
  const unavailable = within(strip).getAllByRole("img", { name: "Usage unavailable" });
  expect(unavailable).toHaveLength(4);
  expect(unavailable[0]).toHaveAttribute("title", "Usage unavailable");

  act(() => {
    for (const cost of [1, 2, 3]) {
      bindConversationForTest(`pi-${cost}`, { sessionHarness: "pi", sessionCostUsd: cost });
    }
    conversationRegistry.acquire("pi-4").setState({ sessionHarness: "pi", sessionCostUsd: 4 });
  });
  expect(strip).toHaveTextContent("Claude CodeClaude SDKCodexPi$3.00");
  expect(within(strip).getAllByText("Pi")).toHaveLength(1);
  act(() => {
    bindConversationForTest("pi-2");
  });
  expect(strip).toHaveTextContent("Claude CodeClaude SDKCodexPi$2.00");
  fireEvent.click(strip);
  const panel = screen.getByRole("dialog");
  expect(within(panel).getAllByText("Session cost")).toHaveLength(4);
  for (const cost of [1, 2, 3, 4]) {
    expect(within(panel).getByTitle(`pi-${cost}`)).toHaveTextContent(`$${cost}.00`);
  }

  act(() => {
    expect(conversationRegistry.evictLruEvictable()).toBe("pi-1");
    bindConversationForTest("codex", { sessionHarness: "codex-native", sessionCostUsd: 5 });
    expect(conversationRegistry.evictLruEvictable()).toBe("pi-3");
    bindConversationForTest("claude", { sessionHarness: "claude-native", sessionCostUsd: 6 });
  });
  expect(strip).toHaveTextContent("Claude Code$6.00Claude SDKCodex$5.00Pi$2.00");
  expect(within(panel).getAllByRole("listitem")).toHaveLength(5);
  expect(panel).not.toHaveTextContent(/\$1\.00|\$3\.00/);
  act(() => conversationRegistry.clear());
  expect(strip).toHaveTextContent("Claude CodeClaude SDKCodexPi");
  expect(within(strip).getAllByLabelText("Usage unavailable")).toHaveLength(4);
  expect(fetch).not.toHaveBeenCalled();
});

it("names a native child from its snapshot wrapper in the strip and breakdown", () => {
  const client = renderBar();
  client.setQueryData(["session", "child"], {
    labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
  });
  act(() => {
    bindConversationForTest("child", {
      sessionHarness: "openai-agents",
      boundAgentName: "claude-native-ui",
      subAgentName: "general-purpose",
    });
  });

  const toggle = screen.getByRole("button", { name: /Usage/ });
  expect(toggle).toHaveAccessibleName(/Claude Code/);
  expect(within(toggle).getByTitle("Claude Code")).toHaveTextContent("Claude Code");
  expect(toggle).not.toHaveTextContent(/General-purpose|openai-agents|claude-native-ui/);
  fireEvent.click(toggle);
  const panel = screen.getByRole("dialog", { name: "Usage breakdown" });
  expect(within(panel).getByText("Claude Code")).toBeInTheDocument();
  expect(panel).not.toHaveTextContent(/General-purpose|openai-agents|claude-native-ui/);
});

it("waits for a live harness and gates each session’s cost on the catalog", () => {
  const loading = conversationRegistry.acquire("loading");
  conversationRegistry.acquire("temp:draft").setState({ sessionHarness: "pi" });
  conversationRegistry.acquire("failed").setState({
    sessionHarness: "pi",
    conversationLoadError: new Error("Unavailable"),
  });
  renderBar();
  expect(screen.queryByLabelText("Agent usage")).toBeNull();

  act(() => {
    loading.setState({ sessionHarness: "pi", boundAgentName: "reviewer", sessionCostUsd: 0.004 });
    for (const harness of ["goose-native", "qwen-native", "hermes"]) {
      conversationRegistry
        .acquire(harness)
        .setState({ sessionHarness: harness, sessionCostUsd: 45 });
    }
  });
  const bar = screen.getByLabelText("Agent usage");
  expect(within(bar).getAllByLabelText("Usage unavailable")).toHaveLength(3);
  expect(bar).not.toHaveTextContent("$45");
  expect(bar).toHaveTextContent("<$0.01");
  fireEvent.click(within(bar).getByRole("button"));
  const panel = screen.getByRole("dialog", { name: "Usage breakdown" });
  expect(within(panel).getAllByRole("listitem")).toHaveLength(4);
  expect(panel).toHaveTextContent("Reviewer (Pi)");
  expect(panel).toHaveTextContent("Session cost");
  expect(panel).toHaveTextContent("<$0.01");
  act(() => loading.setState({ sessionCostUsd: 0 }));
  expect(bar).toHaveTextContent("$0.00");
  act(() => loading.setState({ sessionCostUsd: null }));
  expect(within(bar).getAllByLabelText("Usage unavailable")).toHaveLength(4);
  expect(panel).not.toHaveTextContent("$0.00");
  act(() => conversationRegistry.clear());
  expect(screen.queryByLabelText("Agent usage")).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("shows usage for the next reset and warns at 90% in the breakdown", () => {
  vi.useFakeTimers();
  const now = Math.floor(Date.now() / 1000);
  const plan = conversationRegistry.acquire("plan");
  plan.setState({
    sessionHarness: "claude-native",
    sessionCostUsd: 32,
    sessionRateLimits: [
      { windowMinutes: 300, usedPercent: 32, resetsAt: now + 300 },
      { windowMinutes: 10080, usedPercent: 98, resetsAt: now + 10 },
      { windowMinutes: 10080, model: "Opus", usedPercent: 90 },
      { windowMinutes: 10080, model: "Sonnet", usedPercent: 50 },
    ],
  });
  conversationRegistry.acquire("other").setState({
    sessionHarness: "codex-native",
    sessionRateLimits: [{ usedPercent: 0 }, { usedPercent: 89, resetsAt: now + 600 }],
  });
  renderBar();
  const toggle = screen.getByRole("button", { name: /Usage/ });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(toggle.querySelector('[data-harness-icon="claude"]')).toBeInTheDocument();
  expect(toggle.querySelector('[data-harness-icon="codex"]')).toBeInTheDocument();
  expect(toggle).toHaveTextContent(/7d.*98% used/);
  expect(toggle.querySelector("[style]")).toHaveStyle({ width: "98%" });
  expect(toggle).toHaveTextContent(/Secondary.*89% used/);
  expect(toggle).not.toHaveTextContent(/32% used|0% used|Opus|\$32/);
  expect(screen.queryByRole("dialog")).toBeNull();

  fireEvent.click(toggle);
  const panel = screen.getByRole("dialog", { name: "Usage breakdown" });
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(within(panel).getAllByRole("listitem")).toHaveLength(2);
  expect(panel).toHaveTextContent("Claude Code");
  expect(panel).toHaveTextContent("Quota used");
  expect(panel).toHaveTextContent(/5h.*32% used/);
  expect(panel).toHaveTextContent(/7d.*98% used/);
  expect(panel.querySelector("[style]")).toHaveStyle({ width: "98%" });
  expect(panel).toHaveTextContent(`Resets ${formatMessageTimestamp(now + 10)}`);
  expect(panel).toHaveTextContent(/Opus 7d.*90% used.*\(no reset time\)/);
  expect(panel).toHaveTextContent(/Sonnet 7d.*50% used/);
  expect(panel).toHaveTextContent(/Codex.*Primary.*0% used/);
  expect(within(panel).getAllByText("Near limit")).toHaveLength(1);

  act(() => vi.advanceTimersByTime(TICK_MS));
  expect(toggle).toHaveTextContent("32% used");
  expect(panel).not.toHaveTextContent("98% used");
  expect(within(panel).getByText("Near limit")).toBeInTheDocument();
  fireEvent.click(toggle);
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  act(() =>
    plan.setState({
      sessionRateLimits: [
        { windowMinutes: 300, usedPercent: 20, resetsAt: now + 300 },
        { windowMinutes: 10080, usedPercent: 95, resetsAt: now + 900 },
      ],
    }),
  );
  expect(toggle).toHaveTextContent(/5h.*20% used/);
  expect(toggle).not.toHaveTextContent("95% used");
  expect(within(toggle).getByRole("img", { name: "Near limit" })).toBeInTheDocument();
  act(() => plan.setState({ sessionRateLimits: [{ usedPercent: 75 }] }));
  expect(within(toggle).queryByRole("img", { name: "Near limit" })).toBeNull();
  expect(toggle).toHaveTextContent("75% used (no reset time)");
  act(() => plan.setState({ sessionRateLimits: [{ resetsAt: now + 60 }] }));
  expect(toggle).toHaveTextContent(`Resets ${formatMessageTimestamp(now + 60)}`);
  act(() => vi.advanceTimersByTime(TICK_MS));
  expect(toggle).toHaveTextContent("$32.00");
});

const laptop: Host = {
  host_id: "laptop",
  name: "Laptop",
  status: "online",
  owner: "owner",
  idle_usage_connection: "123",
  configured_harnesses: {
    "claude-native": true,
    "claude-sdk": true,
    "codex-native": true,
    pi: true,
  },
};

function idleResponse() {
  const now = Math.floor(Date.now() / 1000);
  return Response.json({
    observed_at: now,
    windows: [{ used_percent: 91, window_minutes: 300, resets_at: now + 3600 }],
  });
}

it("refreshes just one idle login on demand and expires the shared reading", async () => {
  vi.useFakeTimers();
  vi.spyOn(identity, "getIdentityStatus").mockReturnValue({ kind: "signedIn", userId: null });
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(idleResponse())
    .mockResolvedValueOnce(Response.json({ windows: [], observed_at: null }));
  renderBar([{ ...laptop, owner: "local" }]);
  const strip = screen.getByRole("button", { name: /Usage/ });
  fireEvent.click(strip);
  const panel = screen.getByRole("dialog");
  expect(fetch).not.toHaveBeenCalled();
  expect(panel).toHaveTextContent("Laptop");
  expect(within(panel).getAllByRole("button")).toHaveLength(2);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh Claude" }));
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(
    "/v1/hosts/laptop/harnesses/claude/usage/refresh?connection=123",
    expect.objectContaining({ method: "POST" }),
  );
  expect(within(strip).getAllByText("91% used")).toHaveLength(2);
  expect(within(panel).getAllByText(/Checked/)).toHaveLength(2);
  expect(within(panel).getAllByText("Near limit")).toHaveLength(2);
  expect(within(panel).getByTitle("Codex")).not.toHaveTextContent("91%");
  act(() => vi.advanceTimersByTime(300_000 + TICK_MS));
  expect(strip).not.toHaveTextContent("91%");
  expect(panel).toHaveTextContent("Out of date");
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Refresh Claude" }));
  });
  expect(panel).toHaveTextContent("Unavailable");
});

it.each([
  [laptop, { ...laptop, host_id: "another" }],
  [{ ...laptop, owner: "other" }],
  [{ ...laptop, status: "offline" as const }],
  [{ ...laptop, idle_usage_connection: undefined }],
  [
    {
      ...laptop,
      configured_harnesses: { pi: true, "claude-sdk": true },
      harness_accounts: { claude: { kind: "api_key" as const } },
    },
  ],
])("requires an unambiguous eligible owned connection (%#)", (...hosts) => {
  vi.spyOn(identity, "getIdentityStatus").mockReturnValue({ kind: "signedIn", userId: "owner" });
  renderBar(hosts);
  fireEvent.click(screen.getByRole("button", { name: /Usage/ }));
  expect(screen.queryByRole("button", { name: /Refresh/ })).toBeNull();
});

it("drops snapshots and late replies on account and host changes without replacing live usage", async () => {
  vi.spyOn(identity, "getIdentityStatus").mockReturnValue({ kind: "signedIn", userId: "owner" });
  let complete!: (value: Response) => void;
  const delayed = new Promise<Response>((resolve) => {
    complete = resolve;
  });
  const fetch = vi
    .spyOn(identity, "authenticatedFetch")
    .mockResolvedValueOnce(idleResponse())
    .mockReturnValueOnce(delayed);
  const other = { ...laptop, host_id: "desktop", name: "Desktop" };
  bindConversationForTest("live", {
    sessionHarness: "claude-sdk",
    sessionHostId: "laptop",
    sessionRateLimits: [{ usedPercent: 37 }],
  });
  const client = renderBar([other, laptop]);
  function refreshClaude() {
    fireEvent.click(screen.getByRole("button", { name: /Usage/ }));
    fireEvent.click(screen.getByRole("button", { name: "Refresh Claude" }));
  }
  refreshClaude();
  await screen.findAllByText("91% used");
  expect(within(screen.getByRole("dialog")).getByTitle("Claude SDK")).toHaveTextContent("37% used");
  expect(within(screen.getByRole("dialog")).getByTitle("Claude Code")).toHaveTextContent(
    "91% used",
  );
  client.setQueryData(
    ["hosts", { includeSandbox: true }],
    [
      other,
      {
        ...laptop,
        harness_accounts: { claude: { kind: "subscription", email: "new@example.test" } },
      },
    ],
  );
  await screen.findByRole("button", { name: /Usage/, expanded: false });
  expect(screen.queryByText("91% used")).toBeNull();
  refreshClaude();
  expect(screen.getByRole("button", { name: "Refresh Claude" })).toBeDisabled();
  act(() =>
    bindConversationForTest("next", {
      sessionHarness: "codex-native",
      sessionHostId: "desktop",
      sessionCostUsd: 1,
    }),
  );
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await act(async () => complete(idleResponse()));
  expect(fetch).toHaveBeenCalledTimes(2);
  const strip = screen.getByRole("button", { name: /Usage/ });
  expect(strip).not.toHaveTextContent("91%");
  expect(strip).toHaveTextContent("37% used");
  expect(strip).toHaveTextContent("$1.00");
  fireEvent.click(strip);
  expect(screen.getByRole("dialog")).toHaveTextContent("Desktop");
});
