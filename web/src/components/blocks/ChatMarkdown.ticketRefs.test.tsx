// Guards scoped chat references, summary recovery, and deferred navigation only for primary clicks.
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { conversationRegistry } from "@/store/conversationRegistry";
import { useChatStore } from "@/store/chatStore";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { BubbleView } from "@/components/chat/chatBubbleParts";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { BlockRenderer } from "./BlockRenderer";
import { FactoryTicketLinksProvider, useFactoryTicketLinks } from "./FactoryTicketLink";

const PROJECT = "/v1/projects/project-a";
const MESSAGE = "Check T-5 and T-6.";
let client: QueryClient;
let requests: string[];
let numberStatus: number;
let readFailure: { path: string; network?: boolean } | null;
const numberGates = new Map<string, Promise<void>>();
const initialStoreState = useChatStore.getState();

function holdNumber(reference: string) {
  let release = () => {};
  numberGates.set(
    reference,
    new Promise<void>((resolve) => {
      release = resolve;
    }),
  );
  return release;
}

// jsdom cannot open another tab; retain the component's cancellation result.
function ctrlClick(link: HTMLElement) {
  let prevented: boolean | undefined;
  document.addEventListener(
    "click",
    (event) => {
      prevented = event.defaultPrevented;
      event.preventDefault();
    },
    { once: true },
  );
  fireEvent.click(link, { ctrlKey: true });
  return prevented;
}

function SummaryCacheControl() {
  const scope = useFactoryTicketLinks();
  return (
    <button
      type="button"
      onClick={() => void scope?.summaries.invalidateQueries({ refetchType: "none" })}
    >
      Invalidate ticket summaries
    </button>
  );
}

function Location() {
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="location">{useLocation().pathname}</output>
      <button type="button" onClick={() => void navigate("/c/other-chat")}>
        Other chat
      </button>
      <button type="button" onClick={() => void navigate(-1)}>
        Back
      </button>
    </>
  );
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  requests = [];
  numberStatus = 200;
  readFailure = null;
  numberGates.clear();
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const path = new URL(input instanceof Request ? input.url : String(input), "http://localhost")
      .pathname;
    requests.push(path);
    if (!onlineManager.isOnline()) throw new TypeError("Failed to fetch");
    if (readFailure?.path === path) {
      if (readFailure.network) throw new TypeError("Failed to fetch");
      return Response.json({ error: { message: "Ticket unavailable" } }, { status: 500 });
    }
    if (path.startsWith(`${PROJECT}/tickets/numbers/`)) {
      await numberGates.get(path.split("/").at(-1)!);
      return numberStatus === 200
        ? Response.json({
            id: path.endsWith("T-6") ? "ticket-b" : "ticket-a",
            project_id: "project-a",
            number: path.endsWith("T-6") ? 6 : 5,
          })
        : Response.json({ error: { message: "Ticket unavailable" } }, { status: numberStatus });
    }
    if (path === `${PROJECT}/tickets/ticket-a` || path === `${PROJECT}/tickets/ticket-b`)
      return Response.json({
        title: path.endsWith("ticket-b") ? "Fix the export" : "Ship the page",
        stage_id: "review",
        labels: [{ key: "assignee", value: "Designer" }],
      });
    if (path === `${PROJECT}/factory`)
      return Response.json({
        enabled: true,
        stages: { stages: [{ id: "review", name: "In review" }] },
      });
    throw new Error(`Unexpected request: ${path}`);
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  onlineManager.setOnline(true);
  conversationRegistry.clear();
  useChatStore.setState(initialStoreState);
  vi.unstubAllGlobals();
});

function renderChat({
  projectId = "project-a" as string | null,
  enabled = true,
  factoryAvailable = true,
  userMessage = false,
  text = MESSAGE,
  shared = false,
  sideChat = false,
  separatePanes = false,
  legacyProject = false,
  settingsEnabled = undefined as boolean | undefined,
  cacheControl = false,
} = {}) {
  client.setQueryData(["session", "chat-a"], { projectId });
  if (separatePanes) client.setQueryData(["session", "chat-b"], { projectId });
  client.setQueryData(
    ["projects"],
    shared
      ? []
      : [
          {
            id: "project-a",
            name: "Project",
            factory_enabled: legacyProject ? undefined : enabled,
          },
          ...(sideChat ? [{ id: "project-b", name: "Child project", factory_enabled: true }] : []),
        ],
  );
  if (shared || settingsEnabled !== undefined)
    client.setQueryData(factoryKeys.settings("project-a"), { enabled: settingsEnabled ?? enabled });
  const content = (shown: boolean, available = factoryAvailable) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: available }}>
        <MemoryRouter initialEntries={["/c/chat-a"]}>
          <FactoryTicketLinksProvider sessionId="chat-a">
            {cacheControl && <SummaryCacheControl />}
            {shown &&
              (sideChat ? (
                <SideChatPane childId="child-chat" fullSession readOnly />
              ) : userMessage ? (
                <ConversationScopeContext.Provider value="chat-a">
                  <BubbleView
                    bubble={{
                      kind: "user",
                      itemId: "prompt-a",
                      content: [{ type: "input_text", text }],
                    }}
                  />
                </ConversationScopeContext.Provider>
              ) : (
                <BlockRenderer
                  items={[
                    {
                      kind: "text",
                      itemId: "reply-a",
                      text: separatePanes ? "Check T-5." : text,
                      final: true,
                    },
                  ]}
                  sessionStatus="idle"
                />
              ))}
          </FactoryTicketLinksProvider>
          {separatePanes && (
            <FactoryTicketLinksProvider sessionId="chat-b">
              <BlockRenderer
                items={[{ kind: "text", itemId: "reply-b", text: "Check T-6.", final: true }]}
                sessionStatus="idle"
              />
            </FactoryTicketLinksProvider>
          )}
          <Location />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(content(true));
  return {
    ...view,
    showMessage: (shown: boolean) => view.rerender(content(shown)),
    setFactoryAvailable: (available: boolean) => view.rerender(content(true, available)),
  };
}

// The shared tracker's parser tests cover the other HTML token states.
it("keeps a reference after an unclosed authored link plain", () => {
  renderChat({ text: '<div>\n<a href="x"\n\nsee T-5' });
  expect(screen.queryByRole("link", { name: "T-5" })).toBeNull();
  expect(requests).toEqual([]);
});

it.each([
  { enabled: false, shared: false, legacyProject: false, linked: false },
  { enabled: true, shared: false, legacyProject: true, linked: true },
])("uses the Factory cache fallback for %j", ({ linked, ...options }) => {
  renderChat({ ...options, settingsEnabled: true });
  expect(screen.queryAllByRole("link", { name: "T-5" })).toHaveLength(linked ? 1 : 0);
  expect(requests).toEqual([]);
});

it("refreshes a cached missing ticket when its tooltip reopens", async () => {
  numberStatus = 404;
  renderChat();
  const link = screen.getByRole("link", { name: "T-5" });
  fireEvent.pointerMove(link, { pointerType: "mouse" });
  await screen.findByRole("tooltip", { name: "No ticket T-5 in this project" });
  expect(fireEvent.click(link)).toBe(false);
  expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
  fireEvent.pointerLeave(link, { pointerType: "mouse" });
  fireEvent.keyDown(link, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  numberStatus = 200;
  fireEvent.pointerMove(link, { pointerType: "mouse" });
  await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
  fireEvent.click(link);
  expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-a/T-5");
  await act(async () => {});
  expect(requests).toEqual([
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/ticket-a`,
    `${PROJECT}/factory`,
  ]);
});

it.each([false, true])(
  "links an assistant reply on the correct Factory board (shared: %s)",
  (shared) => {
    renderChat({ shared });
    expect(screen.getByRole("link", { name: "T-5" })).toHaveAttribute(
      "href",
      "/projects/project-a/T-5",
    );
    expect(screen.getByRole("link", { name: "T-6" })).toHaveAttribute(
      "href",
      "/projects/project-a/T-6",
    );
    expect(requests).toEqual([]);
  },
);

it("links references in a person's message using cached project and PR data", async () => {
  client.setQueryData(["github-info", "chat-a"], {
    prs: [42, 43, 44, 45, 46].map((number) => ({
      url: `https://github.com/acme/app/pull/${number}`,
      host: "github.com",
      repository: "acme/app",
      number,
      relationship: "attached",
    })),
  });
  renderChat({
    userMessage: true,
    text: [
      "**Check** T-5 and #42; keep `T-6 #43` alone.",
      "```text\nT-7 #44\n```",
      "[T-8 #45](https://example.com/notes) and https://example.com/T-9#46",
    ].join("\n\n"),
  });
  expect(screen.getByRole("link", { name: "T-5" })).toHaveAttribute(
    "href",
    "/projects/project-a/T-5",
  );
  expect(screen.getByRole("link", { name: /#42/ })).toHaveAttribute(
    "href",
    "https://github.com/acme/app/pull/42",
  );
  expect(screen.getByText("Check")).toHaveAttribute("data-streamdown", "strong");
  expect(screen.getByText("T-6 #43").tagName).toBe("CODE");
  expect(screen.getByText("T-7 #44").closest("pre")).not.toBeNull();
  expect(screen.getByRole("link", { name: "T-8 #45" })).toHaveAttribute(
    "href",
    "https://example.com/notes",
  );
  expect(screen.getByRole("link", { name: "https://example.com/T-9#46" })).toHaveAttribute(
    "href",
    "https://example.com/T-9#46",
  );
  expect(screen.getAllByRole("link")).toHaveLength(4);

  await act(async () => {
    client.setQueryData(["github-info", "chat-a"], { prs: [] });
  });
  expect(screen.queryByRole("link", { name: /#42/ })).toBeNull();
  expect(screen.getByText("#42")).toBeVisible();
  expect(screen.getByRole("link", { name: "T-5" })).toBeVisible();

  await act(async () => {
    client.setQueryData(["session", "chat-a"], { projectId: null });
  });
  await waitFor(() => expect(screen.queryByRole("link", { name: "T-5" })).toBeNull());
  expect(screen.getByTestId("message-bubble")).toHaveTextContent("T-5 and #42");
  expect(requests).toEqual([]);
});

it("uses the side chat's project instead of its parent's Factory scope", async () => {
  client.setQueryData(["session", "child-chat"], {
    id: "child-chat",
    projectId: "project-b",
    labels: {},
  });
  // The pane can show its existing transcript while the stream is still hydrating.
  conversationRegistry.acquire("child-chat").setState({
    loadingConversation: true,
    sessionStatus: "idle",
    blocks: itemsToBlocks([
      {
        id: "reply-child",
        response_id: "turn-child",
        type: "message",
        role: "assistant",
        status: "completed",
        content: [{ type: "output_text", text: MESSAGE }],
      },
    ]),
  });
  renderChat({ sideChat: true });
  expect(await screen.findByRole("link", { name: "T-5" })).toHaveAttribute(
    "href",
    "/projects/project-b/T-5",
  );
  expect(screen.getByRole("link", { name: "T-6" })).toHaveAttribute(
    "href",
    "/projects/project-b/T-6",
  );
  expect(requests).toEqual([]);
});

it.each(["project", "server"])(
  "updates settled replies when the %s Factory gate turns off",
  async (gate) => {
    const view = renderChat({ enabled: false });
    expect(screen.queryAllByRole("link")).toHaveLength(0);
    await act(async () => {
      client.setQueryData(["projects"], [{ id: "project-a", factory_enabled: true }]);
    });
    expect(await screen.findByRole("link", { name: "T-5" })).toHaveAttribute(
      "href",
      "/projects/project-a/T-5",
    );
    expect(requests).toEqual([]);
    if (gate === "project")
      await act(async () => {
        client.setQueryData(["projects"], [{ id: "project-a", factory_enabled: false }]);
      });
    else view.setFactoryAvailable(false);
    await waitFor(() => expect(screen.queryAllByRole("link")).toHaveLength(0));
    expect(requests).toEqual([]);
  },
);

it.each([
  { enabled: false },
  { projectId: null },
  { factoryAvailable: false },
  { userMessage: true, enabled: false },
  { userMessage: true, projectId: null },
  { userMessage: true, factoryAvailable: false },
])("keeps ordinary chat DOM unchanged for %j", (options) => {
  const view = renderChat(options);
  const selector = options.userMessage ? ".message-markdown" : ".chat-markdown";
  const html = view.container.querySelector(selector)?.innerHTML;
  expect(html).toBeDefined();
  expect(screen.queryAllByRole("link")).toHaveLength(0);
  expect(requests).toEqual([]);
  view.unmount();
  const baseline = render(
    <QueryClientProvider client={client}>
      {options.userMessage ? (
        <BubbleView
          bubble={{
            kind: "user",
            itemId: "prompt-a",
            content: [{ type: "input_text", text: MESSAGE }],
          }}
        />
      ) : (
        <BlockRenderer
          items={[{ kind: "text", itemId: "reply-a", text: MESSAGE, final: true }]}
          sessionStatus="idle"
        />
      )}
    </QueryClientProvider>,
  );
  expect(baseline.container.querySelector(selector)?.innerHTML).toBe(html);
});

it("loads title, stage and assignee on focus, and caches across message remounts", async () => {
  const view = renderChat();
  expect(requests).toEqual([]);
  act(() => screen.getByRole("link", { name: "T-5" }).focus());
  await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
  expect(screen.getByRole("link", { name: "T-5" })).toHaveAccessibleDescription(
    "Ship the page · In review · Designer",
  );
  expect(requests).toEqual([
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/ticket-a`,
    `${PROJECT}/factory`,
  ]);
  view.showMessage(false);
  view.showMessage(true);
  act(() => screen.getByRole("link", { name: "T-5" }).focus());
  await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
  expect(requests).toHaveLength(3);
});

it.each(["hover", "focus"])(
  "looks up an unknown number only on %s and prevents navigation",
  async (interaction) => {
    numberStatus = 404;
    renderChat();
    const link = screen.getByRole("link", { name: "T-5" });
    expect(requests).toEqual([]);
    expect(link).toHaveAttribute("href", "/projects/project-a/T-5");
    expect(link).not.toHaveAttribute("aria-disabled");
    if (interaction === "hover") fireEvent.pointerMove(link, { pointerType: "mouse" });
    else act(() => link.focus());
    await screen.findByRole("tooltip", { name: "No ticket T-5 in this project" });
    expect(requests).toEqual([`${PROJECT}/tickets/numbers/T-5`]);
    expect(link).toHaveAttribute("aria-disabled", "true");
    expect(link).toHaveAccessibleName("T-5");
    expect(fireEvent.click(link)).toBe(false);
    expect(
      fireEvent(link, new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true })),
    ).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
  },
);

it.each([
  { activation: "click", status: 404, focused: false },
  { activation: "Enter", status: 404, focused: true },
  { activation: "click", status: 200, focused: false },
  { activation: "click", status: 200, focused: true },
  { activation: "click", status: 500, focused: false },
  { activation: "middle-click", status: 404, focused: false },
  { activation: "middle-click", status: 200, focused: false },
  { activation: "modifier-click", status: 200, focused: false },
  { activation: "middle-then-primary", status: 200, focused: false },
  { activation: "modifier-then-primary", status: 200, focused: false },
  { activation: "right-click-other", status: 200, focused: false },
])(
  "resolves $activation while lookup is pending (HTTP $status, focused: $focused)",
  async ({ activation, status, focused }) => {
    numberStatus = status;
    const release = holdNumber("T-5");
    renderChat();
    const link = screen.getByRole("link", { name: "T-5" });
    expect(requests).toEqual([]);
    if (focused) act(() => link.focus());
    if (activation === "right-click-other") {
      fireEvent.click(link);
      const other = screen.getByRole("link", { name: "T-6" });
      expect(fireEvent.contextMenu(other, { button: 2 })).toBe(true);
      expect(
        fireEvent(
          other,
          new MouseEvent("auxclick", { button: 2, bubbles: true, cancelable: true }),
        ),
      ).toBe(true);
    } else if (activation === "Enter") await userEvent.setup().keyboard("{Enter}");
    else if (activation === "middle-click" || activation === "middle-then-primary")
      expect(
        fireEvent(link, new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true })),
      ).toBe(false);
    else
      expect(
        fireEvent.click(link, activation.startsWith("modifier") ? { ctrlKey: true } : {}),
      ).toBe(false);
    if (activation.endsWith("then-primary")) expect(fireEvent.click(link)).toBe(false);
    await act(async () => {});
    expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
    expect(requests).toEqual([`${PROJECT}/tickets/numbers/T-5`]);
    await act(async () => {
      release();
    });
    const primary =
      activation === "click" ||
      activation === "Enter" ||
      activation.endsWith("then-primary") ||
      activation === "right-click-other";
    if (status === 404) {
      await waitFor(() => expect(link).toHaveAttribute("aria-disabled", "true"));
    } else if (primary) {
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-a/T-5"),
      );
    } else {
      act(() => link.focus());
      await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
      if (activation === "middle-click")
        expect(
          fireEvent(
            link,
            new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true }),
          ),
        ).toBe(true);
      else expect(ctrlClick(link)).toBe(false);
    }
    if (activation.endsWith("then-primary")) {
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
    }
    if (!primary || status === 404)
      expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
    await act(async () => {});
    expect(requests).toEqual(
      status === 200
        ? [`${PROJECT}/tickets/numbers/T-5`, `${PROJECT}/tickets/ticket-a`, `${PROJECT}/factory`]
        : [`${PROJECT}/tickets/numbers/T-5`],
    );
  },
);

it.each(["route change", "unmount"])("cancels pending navigation after %s", async (change) => {
  const release = holdNumber("T-5");
  const view = renderChat();
  fireEvent.click(screen.getByRole("link", { name: "T-5" }));
  if (change === "route change")
    fireEvent.click(screen.getByRole("button", { name: "Other chat" }));
  else view.showMessage(false);
  await act(async () => {
    release();
  });
  expect(screen.getByTestId("location")).toHaveTextContent(
    change === "route change" ? "/c/other-chat" : "/c/chat-a",
  );
  expect(requests).toEqual([
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/ticket-a`,
    `${PROJECT}/factory`,
  ]);
});

it("consumes repeated clicks as one pending navigation and one history entry", async () => {
  const release = holdNumber("T-5");
  renderChat();
  const link = screen.getByRole("link", { name: "T-5" });
  fireEvent.click(link);
  expect(fireEvent.click(link)).toBe(false);
  expect(fireEvent.click(link, { ctrlKey: true })).toBe(false);
  await act(async () => {
    release();
  });
  expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-a/T-5");
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
  expect(requests).toEqual([
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/ticket-a`,
    `${PROJECT}/factory`,
  ]);
});

it.each([
  { first: "T-5", separatePanes: false, last: "T-6", modifier: null, t6State: "unresolved" },
  { first: "T-6", separatePanes: false, last: "T-6", modifier: null, t6State: "unresolved" },
  { first: "T-5", separatePanes: true, last: "T-6", modifier: null, t6State: "unresolved" },
  { first: "T-6", separatePanes: false, last: "T-5", modifier: null, t6State: "unresolved" },
  { first: "T-5", separatePanes: false, last: "missing", modifier: null, t6State: "missing" },
  { first: "T-5", separatePanes: false, last: "T-6", modifier: "ctrl", t6State: "unresolved" },
  { first: "T-5", separatePanes: false, last: "T-6", modifier: "middle", t6State: "unresolved" },
  { first: "T-5", separatePanes: false, last: "T-6", modifier: "ctrl", t6State: "loaded" },
  { first: "T-5", separatePanes: false, last: "missing", modifier: "ctrl", t6State: "missing" },
])(
  "honors the latest link activation $last when $first resolves first (separate panes: $separatePanes, modifier: $modifier, T-6: $t6State)",
  async ({ first, separatePanes, last, modifier, t6State }) => {
    const releases = { "T-5": holdNumber("T-5"), "T-6": holdNumber("T-6") };
    renderChat({ separatePanes });
    if (t6State !== "unresolved") {
      numberStatus = t6State === "missing" ? 404 : 200;
      act(() => screen.getByRole("link", { name: "T-6" }).focus());
      await act(async () => {
        releases["T-6"]();
      });
      await screen.findByRole("tooltip", {
        name:
          t6State === "missing"
            ? "No ticket T-6 in this project"
            : "Fix the export · In review · Designer",
      });
      numberStatus = 200;
    }
    fireEvent.click(screen.getByRole("link", { name: "T-5" }));
    const other = screen.getByRole("link", { name: "T-6" });
    if (modifier === "ctrl") expect(ctrlClick(other)).toBe(t6State !== "loaded");
    else if (modifier === "middle")
      expect(
        fireEvent(
          other,
          new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true }),
        ),
      ).toBe(false);
    else fireEvent.click(other);
    if (last === "T-5")
      expect(fireEvent.click(screen.getByRole("link", { name: "T-5" }))).toBe(false);
    const second = first === "T-5" ? "T-6" : "T-5";
    const staysInChat = modifier !== null || t6State === "missing";
    await act(async () => {
      releases[first as keyof typeof releases]();
    });
    await act(async () => {});
    expect(screen.getByTestId("location")).toHaveTextContent(
      staysInChat || first !== last ? "/c/chat-a" : `/projects/project-a/${last}`,
    );
    if (t6State === "unresolved")
      await act(async () => {
        releases[second]();
      });
    await act(async () => {});
    expect(screen.getByTestId("location")).toHaveTextContent(
      staysInChat ? "/c/chat-a" : `/projects/project-a/${last}`,
    );
    if (last === "T-5") {
      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
    }
    expect(requests).toEqual(
      t6State === "missing"
        ? [
            `${PROJECT}/tickets/numbers/T-6`,
            `${PROJECT}/tickets/numbers/T-5`,
            `${PROJECT}/tickets/ticket-a`,
            `${PROJECT}/factory`,
          ]
        : t6State === "loaded"
          ? [
              `${PROJECT}/tickets/numbers/T-6`,
              `${PROJECT}/tickets/ticket-b`,
              `${PROJECT}/factory`,
              `${PROJECT}/tickets/numbers/T-5`,
              `${PROJECT}/tickets/ticket-a`,
            ]
          : [
              `${PROJECT}/tickets/numbers/T-5`,
              `${PROJECT}/tickets/numbers/T-6`,
              `${PROJECT}/tickets/${first === "T-5" ? "ticket-a" : "ticket-b"}`,
              `${PROJECT}/factory`,
              `${PROJECT}/tickets/${second === "T-5" ? "ticket-a" : "ticket-b"}`,
              ...(separatePanes ? [`${PROJECT}/factory`] : []),
            ],
    );
  },
);

it.each([
  "number 500",
  "offline",
  "settings 500",
  "settings network",
  "ticket 500",
  "ticket network",
])(
  "keeps navigation available after %s errors and retries on the next tooltip open",
  async (fault) => {
    // Offline reads must fail into the retryable summary instead of pausing.
    if (fault === "offline") onlineManager.setOnline(false);
    else if (fault.startsWith("settings") || fault.startsWith("ticket"))
      readFailure = {
        path: fault.startsWith("settings") ? `${PROJECT}/factory` : `${PROJECT}/tickets/ticket-a`,
        network: fault.endsWith("network"),
      };
    else numberStatus = 500;
    renderChat({ cacheControl: fault === "offline" });
    const link = screen.getByRole("link", { name: "T-5" });
    act(() => link.focus());
    await screen.findByRole("tooltip", { name: "Could not load ticket summary" });
    expect(link).not.toHaveAttribute("aria-disabled");
    fireEvent.click(link);
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-a/T-5"),
    );
    await act(async () => {});
    const firstRequests =
      fault.startsWith("settings") || fault.startsWith("ticket")
        ? [`${PROJECT}/tickets/numbers/T-5`, `${PROJECT}/tickets/ticket-a`, `${PROJECT}/factory`]
        : [`${PROJECT}/tickets/numbers/T-5`];
    expect(requests).toEqual(firstRequests);
    act(() => link.blur());
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    numberStatus = 200;
    readFailure = null;
    if (fault === "offline") {
      // Fresh infinite-stale-time data would hide an accidental reconnect refetch.
      fireEvent.click(screen.getByRole("button", { name: "Invalidate ticket summaries" }));
      await act(async () => {});
    }
    await act(async () => {
      onlineManager.setOnline(true);
    });
    expect(requests).toEqual(firstRequests);
    act(() => link.focus());
    await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
    await act(async () => {});
    expect(requests).toEqual([
      ...firstRequests,
      `${PROJECT}/tickets/numbers/T-5`,
      `${PROJECT}/tickets/ticket-a`,
      ...(fault.startsWith("ticket") ? [] : [`${PROJECT}/factory`]),
    ]);
  },
);
