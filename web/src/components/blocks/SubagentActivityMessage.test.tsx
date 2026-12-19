import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import * as viewport from "@/hooks/useIsMobileViewport";
import { writeOpenSubagentsInPanel } from "@/lib/subagentPanelPreferences";
import { SubagentPanelOpenerContext } from "@/shell/subagentPanelOpener";
import { BubbleView } from "@/pages/ChatPage";
import { useChatStore } from "@/store/chatStore";
import { buildBubbles } from "@/lib/renderItems";
import type { Bubble } from "@/lib/renderItems";
import { BlockStream } from "@/lib/blockStream";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { parseEvent } from "@/lib/sse";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import type { Session } from "@/lib/types";
import { TaskMarkersProvider } from "./TaskActivityMessage";

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.restoreAllMocks();
});
beforeEach(() => useChatStore.setState({ sessionStatus: "idle" }));

describe("sub-agent activity", () => {
  it.each(["delegated", "returned"] as const)(
    "places a trailing %s notice after its assistant actions",
    (phase) => {
      const bubble: Extract<Bubble, { kind: "assistant" }> = {
        kind: "assistant",
        responseId: "activity_turn",
        stableId: "reply",
        lifecycle: "completed",
        error: null,
        items: [
          { kind: "text", itemId: "reply", text: "I started the review.", final: true },
          {
            kind: "subagent_activity",
            itemId: "activity",
            data: {
              type: "resource_event",
              event_type: `session.subagent.${phase}`,
              resource_type: "session",
              resource_id: "conv_child",
              resource: { title: "Parfit" },
            },
          },
        ],
      };
      render(
        <MemoryRouter>
          <BubbleView bubble={bubble} />
        </MemoryRouter>,
      );

      const children = screen.getByTestId("message-bubble").children;
      expect(children).toHaveLength(3);
      expect(children[0]).toContainElement(screen.getByTestId("assistant-text-section"));
      expect(children[1]).toContainElement(screen.getByRole("button", { name: "Copy" }));
      expect(children[2]).toContainElement(screen.getByTestId("subagent-activity"));
      expect(screen.getByRole("button", { name: "Copy" })).toHaveClass("max-md:size-8");
    },
  );

  it.each([
    ["delegated", undefined, "Started"],
    ["returned", undefined, "Completed"],
    ["returned", "failed", "Failed"],
    ["returned", "cancelled", "Stopped"],
  ] as const)("renders %s/%s live and after reload as %s", (phase, status, label) => {
    const item = {
      id: "activity",
      type: "resource_event",
      status: "completed",
      response_id: "activity_turn",
      event_type: `session.subagent.${phase}`,
      resource_type: "session",
      resource_id: "conv_child",
      resource: { title: "Research public positioning", status },
    };
    const event = parseEvent("response.output_item.done", { item });
    expect(event).not.toBeNull();
    const live = buildBubbles(new BlockStream().reduceSync([event!]), null);
    expect(buildBubbles(itemsToBlocks([item]), null)).toEqual(live);
    expect(live).toHaveLength(1);
    render(
      <MemoryRouter
        initialEntries={["/c/parent?file=README.md&view=terminal&message=msg_parent&debug=1"]}
      >
        <BubbleView bubble={live[0]!} />
      </MemoryRouter>,
    );
    const activity = screen.getByTestId("subagent-activity");
    expect(activity).toHaveTextContent(`${label} Research public positioning`);
    expect(activity.querySelectorAll(".border-dashed")).toHaveLength(2);
    expect(screen.getByRole("link")).toHaveClass("font-normal");
    expect(screen.getByRole("link")).toHaveAttribute("href", "/c/conv_child?debug=1&panel=agents");
    expect(screen.queryByTestId("message-bubble")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
  });

  it.each([
    { event_type: "session.resource.created", resource_type: "terminal", resource_id: "term_1" },
    { event_type: "session.subagent.delegated", resource_type: "session", resource_id: "" },
  ])("ignores unrelated or malformed resource events: %j", (fields) => {
    const item = {
      id: "resource",
      type: "resource_event",
      response_id: "activity",
      status: "completed",
      ...fields,
    };
    expect(itemsToBlocks([item])).toEqual([]);
    expect(parseEvent("response.output_item.done", { item })).toBeNull();
  });

  it.each([
    [true, false, "/c/parent?panel=agents&debug=1"],
    [false, false, "/c/conv_child?debug=1&panel=agents"],
    [false, true, "/c/conv_child?debug=1&view=chat"],
    [true, true, "/c/conv_child?debug=1&view=chat"],
  ] as const)("panel %s, mobile %s opens %s", (enabled, mobile, path) => {
    vi.spyOn(viewport, "useIsMobileViewport").mockReturnValue(mobile);
    writeOpenSubagentsInPanel(enabled);
    const opener = vi.fn(() => true);
    const item = {
      id: "activity",
      type: "resource_event",
      status: "completed",
      response_id: "activity_turn",
      event_type: "session.subagent.delegated",
      resource_type: "session",
      resource_id: "conv_child",
      resource: { title: "Research public positioning" },
    };
    const [bubble] = buildBubbles(itemsToBlocks([item]), null);
    function CurrentPath() {
      const { pathname, search } = useLocation();
      return <output data-testid="current-path">{pathname + search}</output>;
    }
    render(
      <MemoryRouter initialEntries={["/c/parent?panel=agents&debug=1"]}>
        <SubagentPanelOpenerContext.Provider value={opener}>
          <BubbleView bubble={bubble!} />
        </SubagentPanelOpenerContext.Provider>
        <CurrentPath />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("link"));

    expect(screen.getByTestId("current-path").textContent).toBe(path);
    if (enabled && !mobile) expect(opener).toHaveBeenCalledWith("conv_child");
    else expect(opener).not.toHaveBeenCalled();
  });

  it("shows the started sub-agent's type and model from the parent's child list", () => {
    const queryClient = new QueryClient();
    const child: ChildSessionInfo = {
      id: "conv_child",
      title: "general-purpose:abc123",
      task_summary: null,
      tool: "Find the auth flow",
      session_name: "abc123",
      current_task_status: null,
      busy: true,
      last_message_preview: null,
      pending_elicitations_count: 0,
      agent_type: "general-purpose",
      model: "claude-opus-4-8",
    };
    queryClient.setQueryData(childSessionsQueryKey("conv_parent"), [child]);
    queryClient.setQueryData(["session", "conv_parent"], {
      id: "conv_parent",
      llmModel: "claude-opus-4-8",
    } as Session);
    const bubbleFor = (phase: "delegated" | "returned") =>
      buildBubbles(
        itemsToBlocks([
          {
            id: `activity_${phase}`,
            type: "resource_event",
            status: "completed",
            response_id: "activity_turn",
            event_type: `session.subagent.${phase}`,
            resource_type: "session",
            resource_id: "conv_child",
            resource: { title: "Find the auth flow" },
          },
        ]),
        null,
      )[0]!;
    const view = (phase: "delegated" | "returned") => (
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <TaskMarkersProvider value={{ conversationId: "conv_parent", taskIds: new Set() }}>
            <BubbleView bubble={bubbleFor(phase)} />
          </TaskMarkersProvider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const { rerender } = render(view("delegated"));

    const started = screen.getByTestId("subagent-activity");
    expect(started.querySelector('[data-testid="subagent-type-badge"]')?.textContent).toBe(
      "general-purpose",
    );
    const model = started.querySelector('[data-testid="subagent-model-badge"]');
    expect(model?.textContent).toBe("opusinherited");
    expect(model).toHaveAttribute("data-inherited", "true");

    // The completion marker does not repeat the badges.
    rerender(view("returned"));
    expect(screen.queryByTestId("subagent-identity-badges")).toBeNull();

    // A parent that is itself a sub-agent compares with its own model, which
    // is unknown here even though its configured fallback matches.
    act(() => {
      queryClient.setQueryData(["session", "conv_parent"], {
        id: "conv_parent",
        parentSessionId: "conv_root",
        llmModel: "claude-opus-4-8",
        subagentModel: null,
      } as Session);
    });
    rerender(view("delegated"));
    const parentUnknown = screen.getByTestId("subagent-model-badge");
    expect(parentUnknown.textContent).toBe("opus");
    expect(parentUnknown).not.toHaveAttribute("data-inherited");
  });
});
