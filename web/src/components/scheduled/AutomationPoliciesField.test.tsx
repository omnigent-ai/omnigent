import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { AutomationPoliciesField } from "@/components/scheduled/AutomationPoliciesField";
import { MAX_SCHEDULED_TASK_POLICIES, type ScheduledTaskPolicy } from "@/lib/scheduledTasksApi";

const registryData = { current: [] as unknown[] };
vi.mock("@/hooks/usePolicies", () => ({
  usePolicies: () => ({ data: [] }),
  usePolicyRegistry: () => ({ data: registryData.current }),
  useAddPolicy: () => ({ mutate: vi.fn(), isPending: false, isError: false, error: null }),
  useDeletePolicy: () => ({ mutate: vi.fn() }),
}));

function Field({ initial }: { initial?: ScheduledTaskPolicy[] }) {
  const [policies, setPolicies] = useState(initial ?? []);
  return (
    <>
      <AutomationPoliciesField policies={policies} onPoliciesChange={setPolicies} />
      <output data-testid="saved">{JSON.stringify(policies)}</output>
    </>
  );
}

function saved(): ScheduledTaskPolicy[] {
  return JSON.parse(screen.getByTestId("saved").textContent ?? "[]");
}

function addFromRegistry(displayName: string): HTMLElement {
  fireEvent.click(screen.getByTestId("task-policies-add"));
  const dialog = screen.getByRole("dialog");
  fireEvent.click(within(dialog).getByText(displayName));
  fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));
  return dialog;
}

describe("AutomationPoliciesField", () => {
  beforeEach(() => {
    registryData.current = [
      { handler: "h.ask", kind: "callable", name: "Ask Guard", description: "asks first" },
      {
        handler: "h.limit",
        kind: "factory",
        name: "Call Limit",
        description: "limits calls",
        params_schema: { properties: { limit: { type: "integer", default: 5 } }, required: [] },
      },
    ];
  });

  it("adds policies picked from the registry, a factory with its arguments", () => {
    render(<Field />);

    addFromRegistry("Ask Guard");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByTestId("task-policies-add"));
    const dialog = screen.getByRole("dialog");
    fireEvent.click(within(dialog).getByText("Call Limit"));
    fireEvent.change(within(dialog).getByPlaceholderText("5"), { target: { value: "9" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add" }));

    expect(saved()).toEqual([
      { name: "ask_guard", handler: "h.ask" },
      { name: "call_limit", handler: "h.limit", factoryParams: { limit: 9 } },
    ]);
    expect(within(screen.getByTestId("task-policies-list")).getByText("call_limit")).toBeTruthy();
  });

  it("refuses a second policy of the same name and keeps the dialog open", () => {
    render(<Field initial={[{ name: "ask_guard", handler: "h.ask" }]} />);

    const dialog = addFromRegistry("Ask Guard");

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
