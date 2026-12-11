// The automation dialog's Policies row: adding from the registry, duplicate names, removal.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AutomationPoliciesField } from "@/components/scheduled/AutomationPoliciesField";
import type * as IdentityModule from "@/lib/identity";
import { MAX_SCHEDULED_TASK_POLICIES, type ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

const REGISTRY = [
  { handler: "h.ask", kind: "callable", name: "Ask Guard", description: "asks first" },
  {
    handler: "h.limit",
    kind: "factory",
    name: "Call Limit",
    description: "limits calls",
    params_schema: { properties: { limit: { type: "integer", default: 5 } }, required: [] },
  },
];
const authenticatedFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (original) => ({
  ...(await original<typeof IdentityModule>()),
  authenticatedFetch,
}));

function Field({ initial }: { initial?: ScheduledTaskPolicy[] }) {
  const [policies, setPolicies] = useState(initial ?? []);
  return (
    <QueryClientProvider client={new QueryClient()}>
      <AutomationPoliciesField policies={policies} onPoliciesChange={setPolicies} />
      <output data-testid="saved">{JSON.stringify(policies)}</output>
    </QueryClientProvider>
  );
}

function saved(): ScheduledTaskPolicy[] {
  return JSON.parse(screen.getByTestId("saved").textContent ?? "[]");
}

async function addFromRegistry(displayName: string): Promise<HTMLElement> {
  fireEvent.click(screen.getByTestId("task-policies-add"));
  const dialog = screen.getByRole("dialog");
  fireEvent.click(await within(dialog).findByText(displayName));
  fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));
  return dialog;
}

describe("AutomationPoliciesField", () => {
  beforeEach(() => {
    authenticatedFetch.mockReset();
    authenticatedFetch.mockImplementation(async (url: string) => {
      expect(url).toBe("/v1/policy-registry");
      return new Response(JSON.stringify({ object: "list", data: REGISTRY }));
    });
  });

  it("adds policies picked from the registry, a factory with its arguments", async () => {
    render(<Field />);

    await addFromRegistry("Ask Guard");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByTestId("task-policies-add"));
    const dialog = screen.getByRole("dialog");
    fireEvent.click(await within(dialog).findByText("Call Limit"));
    fireEvent.change(within(dialog).getByPlaceholderText("5"), { target: { value: "9" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));

    expect(saved()).toEqual([
      { name: "ask_guard", handler: "h.ask" },
      { name: "call_limit", handler: "h.limit", factoryParams: { limit: 9 } },
    ]);
    expect(within(screen.getByTestId("task-policies-list")).getByText("call_limit")).toBeTruthy();
  });

  it("refuses a second policy of the same name and keeps the dialog open", async () => {
    render(<Field initial={[{ name: "ask_guard", handler: "h.ask" }]} />);

    const dialog = await addFromRegistry("Ask Guard");

    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      'This automation already has a policy named "ask_guard".',
    );
    expect(saved()).toEqual([{ name: "ask_guard", handler: "h.ask" }]);
  });

  it("removes a policy", () => {
    render(
      <Field
        initial={[
          { name: "ask_guard", handler: "h.ask" },
          { name: "call_limit", handler: "h.limit", factoryParams: { limit: 5 } },
        ]}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Remove policy ask_guard" }));

    expect(saved()).toEqual([
      { name: "call_limit", handler: "h.limit", factoryParams: { limit: 5 } },
    ]);
  });

  it("stops offering more at the server's limit", () => {
    const full = Array.from({ length: MAX_SCHEDULED_TASK_POLICIES }, (_, index) => ({
      name: `ask_${index}`,
      handler: "h.ask",
    }));
    render(<Field initial={full} />);

    expect(screen.getByTestId("task-policies-add")).toBeDisabled();
  });
});
