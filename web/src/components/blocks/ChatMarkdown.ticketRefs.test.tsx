// Guards Factory-only links, lazy summaries, and resolution before primary or modified navigation.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { BubbleView } from "@/components/chat/chatBubbleParts";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { BlockRenderer } from "./BlockRenderer";
import { FactoryTicketLinksProvider } from "./FactoryTicketLink";

const PROJECT = "/v1/projects/project-a";
const MESSAGE = "Check T-5 and T-6.";
let client: QueryClient;
let requests: string[];
let numberStatus: number;
let numberGate: Promise<void> | undefined;

function Location() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  requests = [];
  numberStatus = 200;
  numberGate = undefined;
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const path = new URL(input instanceof Request ? input.url : String(input), "http://localhost")
      .pathname;
    requests.push(path);
    if (path.startsWith(`${PROJECT}/tickets/numbers/`)) {
      await numberGate;
      return numberStatus === 200
        ? Response.json({ id: "ticket-a", project_id: "project-a", number: 5 })
        : Response.json({ error: { message: "Ticket unavailable" } }, { status: numberStatus });
    }
    if (path === `${PROJECT}/tickets/ticket-a`)
      return Response.json({
        title: "Ship the page",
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
  vi.unstubAllGlobals();
});

function renderChat({
  projectId = "project-a" as string | null,
  enabled = true,
  factoryAvailable = true,
  assistant = true,
  userMessage = false,
  text = MESSAGE,
  shared = false,
} = {}) {
  client.setQueryData(["session", "chat-a"], { projectId });
  client.setQueryData(
    ["projects"],
    shared ? [] : [{ id: "project-a", name: "Project", factory_enabled: enabled }],
  );
  if (shared) client.setQueryData(factoryKeys.settings("project-a"), { enabled });
  const content = (shown: boolean) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factoryAvailable }}>
        <MemoryRouter initialEntries={["/c/chat-a"]}>
          <FactoryTicketLinksProvider sessionId="chat-a">
            {shown &&
              (userMessage ? (
                <BubbleView
                  bubble={{
                    kind: "user",
                    itemId: "prompt-a",
                    content: [{ type: "input_text", text }],
                  }}
                />
              ) : assistant ? (
                <BlockRenderer
                  items={[{ kind: "text", itemId: "reply-a", text, final: true }]}
                  sessionStatus="idle"
                />
              ) : (
                <FilePathAwareMessageResponse className="chat-markdown" mode="static" breaks>
                  {text}
                </FilePathAwareMessageResponse>
              ))}
          </FactoryTicketLinksProvider>
          <Location />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(content(true));
  return { ...view, showMessage: (shown: boolean) => view.rerender(content(shown)) };
}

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

it("links a settled reply when the existing project cache identifies Factory", async () => {
  renderChat({ enabled: false });
  expect(screen.queryAllByRole("link")).toHaveLength(0);
  await act(async () => {
    client.setQueryData(["projects"], [{ id: "project-a", factory_enabled: true }]);
  });
  expect(await screen.findByRole("link", { name: "T-5" })).toHaveAttribute(
    "href",
    "/projects/project-a/T-5",
  );
  expect(requests).toEqual([]);
});

it.each([
  { enabled: false },
  { projectId: null },
  { factoryAvailable: false },
  { assistant: false },
  { userMessage: true },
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
      ) : options.assistant === false ? (
        <FilePathAwareMessageResponse className="chat-markdown" mode="static" breaks>
          {MESSAGE}
        </FilePathAwareMessageResponse>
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
])(
  "resolves $activation while lookup is pending (HTTP $status, focused: $focused)",
  async ({ activation, status, focused }) => {
    numberStatus = status;
    let release = () => {};
    numberGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    renderChat();
    const link = screen.getByRole("link", { name: "T-5" });
    expect(requests).toEqual([]);
    if (focused) act(() => link.focus());
    if (activation === "Enter") await userEvent.setup().keyboard("{Enter}");
    else if (activation === "middle-click")
      expect(
        fireEvent(link, new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true })),
      ).toBe(false);
    else
      expect(fireEvent.click(link, activation === "modifier-click" ? { ctrlKey: true } : {})).toBe(
        false,
      );
    await act(async () => {});
    expect(screen.getByTestId("location")).toHaveTextContent("/c/chat-a");
    expect(requests).toEqual([`${PROJECT}/tickets/numbers/T-5`]);
    await act(async () => {
      release();
      await numberGate;
    });
    const primary = activation === "click" || activation === "Enter";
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

it("keeps navigation available after a failure and retries on the next tooltip open", async () => {
  numberStatus = 500;
  renderChat();
  const link = screen.getByRole("link", { name: "T-5" });
  act(() => link.focus());
  await screen.findByRole("tooltip", { name: "Could not load ticket summary" });
  expect(link).not.toHaveAttribute("aria-disabled");
  fireEvent.click(link);
  await waitFor(() =>
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-a/T-5"),
  );
  await act(async () => {});
  expect(requests).toEqual([`${PROJECT}/tickets/numbers/T-5`]);
  act(() => link.blur());
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  numberStatus = 200;
  act(() => link.focus());
  await screen.findByRole("tooltip", { name: "Ship the page · In review · Designer" });
  await act(async () => {});
  expect(requests).toEqual([
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/numbers/T-5`,
    `${PROJECT}/tickets/ticket-a`,
    `${PROJECT}/factory`,
  ]);
});
