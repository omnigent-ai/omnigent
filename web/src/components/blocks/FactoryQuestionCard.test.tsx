// A Lead's question block in its reply, drawn through the chat's own renderer.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { BlockRenderer } from "./BlockRenderer";

const SESSION = "lead-session-42";
const QUESTION =
  "Next, scope.\n\n```factory-question\nQuestion: What should agents leave alone?\nSuggested answer: The billing service\n```";

afterEach(cleanup);

function renderReply(text: string, { factory = true, identity = "orchestrator" } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["session", SESSION], {
    labels: identity ? { "omnigent.project_identity_id": identity } : {},
  });
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
        <MemoryRouter>
          <ConversationScopeContext.Provider value={SESSION}>
            <BlockRenderer
              items={[{ kind: "text", itemId: "t1", text, final: true }]}
              sessionStatus="idle"
            />
          </ConversationScopeContext.Provider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("a factory-question block in a reply", () => {
  it("shows as the question and its suggested answer in the Lead's session", () => {
    const { container } = renderReply(QUESTION);
    const card = screen.getByRole("region", { name: "Question" });
    expect(card).toHaveTextContent("What should agents leave alone?");
    expect(card).toHaveTextContent("Suggested answer: The billing service");
    expect(container.querySelectorAll(".chat-code-block")).toHaveLength(0);
  });

  it.each([
    ["Factory is off", { factory: false }],
    ["the session isn't a Factory role", { identity: "" }],
    ["the session is another role's", { identity: "a".repeat(32) }],
  ])("stays code when %s", (_case, options) => {
    const { container } = renderReply(QUESTION, options);
    expect(screen.queryByTestId("factory-question-card")).toBeNull();
    expect(container.querySelectorAll(".chat-code-block")).toHaveLength(1);
  });

  it("stays code when the block doesn't parse", () => {
    const { container } = renderReply("```factory-question\nWhat now?\n```");
    expect(screen.queryByTestId("factory-question-card")).toBeNull();
    expect(container.querySelectorAll(".chat-code-block")).toHaveLength(1);
  });

  it("offers no Use this without a composer to send it", () => {
    renderReply(QUESTION);
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
    expect(screen.queryByTestId("factory-question-use-suggestion")).toBeNull();
  });

  it("accepts the Lead's stored role id too", () => {
    renderReply(QUESTION, { identity: "00000000000000000000000000000001" });
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
  });
});
