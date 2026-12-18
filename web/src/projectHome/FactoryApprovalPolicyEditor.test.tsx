// Owner edits share one revisioned save; rejected drafts survive without replay.
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import type { FactorySettings } from "@/lib/factoryApi";
import { FactoryApprovalPolicyEditor } from "./FactoryApprovalPolicyEditor";

vi.mock("./FactoryApprovalAuthorityPicker", () => ({
  FactoryApprovalAuthorityPicker: () => <p>Authority selection</p>,
}));
afterEach(() => vi.unstubAllGlobals());

function current(format: 1 | 2 = 2): FactorySettings {
  return {
    enabled: true,
    approval_policy_available: true,
    mandate: "Keep mandate",
    permission_level: 30,
    stages: { stages: [] },
    work_rules_state: format === 1 ? "legacy" : "configured",
    work_rules_fingerprint: "a".repeat(64),
    work_rules: {
      format,
      kinds: [
        {
          id: "feature",
          name: "Feature",
          file_by: "existing_editors",
          start: { instructions: "Keep start guidance" },
          land: {
            owner: { allowed: true, ...(format === 1 ? { requires: ["approved"] } : {}) },
            non_owner: {
              allowed: true,
              ...(format === 1 ? { requires: ["approved", "product-ok"] } : {}),
            },
          },
        },
      ],
      ...(format === 2
        ? {
            approvals: [
              {
                id: "legal",
                name: "Legal acceptance",
                scope: "ticket" as const,
                authority: {
                  owner_included: true,
                  member_ids: [],
                  project_roles: [],
                  actor_kind: "human" as const,
                },
              },
            ],
            requirements: [
              {
                id: "all-work",
                approval_id: "legal",
                when: { kinds: [], risk: "any" as const, requesters: [] },
              },
            ],
            save_revision: 2,
            semantic_revision: 1,
            authority_generation: 1,
            retired_approval_ids: [],
          }
        : {}),
    },
  };
}
function mount(owner = true, active = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <FactoryApprovalPolicyEditor projectId="example" owner={owner} active={active} available />
    </QueryClientProvider>,
  );
}

it("opens with fresh settings each time and cancel writes nothing", async () => {
  const fetch = vi.fn().mockImplementation(async () => new Response(JSON.stringify(current())));
  vi.stubGlobal("fetch", fetch);
  mount();
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
  expect(await screen.findByLabelText("Approval 1 name")).toHaveValue("Legal acceptance");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
  expect(await screen.findByLabelText("Approval 1 name")).toHaveValue("Legal acceptance");
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(true);
});

it.each([false, true])(
  "ignores a cancelled load after a reopened draft is confirmed (failure=%s)",
  async (failure) => {
    let finishOld!: (response: Response) => void;
    let failOld!: (error: Error) => void;
    let finishCurrent!: (response: Response) => void;
    const fetch = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve, reject) => {
            finishOld = resolve;
            failOld = reject;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishCurrent = resolve;
          }),
      );
    vi.stubGlobal("fetch", fetch);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
    await act(async () => finishCurrent(new Response(JSON.stringify(current()))));
    fireEvent.change(screen.getByLabelText("Approval 1 name"), {
      target: { value: "Counsel approval" },
    });
    fireEvent.click(screen.getByLabelText(/I reviewed these requirements/));
    await act(async () => {
      if (failure) failOld(new Error("Cancelled load failed"));
      else finishOld(new Response(JSON.stringify(current())));
    });
    expect(screen.getByLabelText("Approval 1 name")).toHaveValue("Counsel approval");
    expect(screen.getByLabelText(/I reviewed these requirements/)).toBeChecked();
    expect(screen.getByRole("button", { name: "Save approval policy" })).toBeEnabled();
    expect(screen.queryByRole("alert")).toBeNull();
  },
);

it("keeps the reopened load pending when a cancelled request finishes", async () => {
  let finishOld!: (response: Response) => void;
  let finishCurrent!: (response: Response) => void;
  const fetch = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishOld = resolve;
        }),
    )
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishCurrent = resolve;
        }),
    );
  vi.stubGlobal("fetch", fetch);
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
  await act(async () => finishOld(new Response(JSON.stringify(current()))));
  expect(screen.getByRole("status")).toHaveTextContent("Loading current policy");
  expect(screen.queryByLabelText("Approval 1 name")).toBeNull();
  await act(async () => finishCurrent(new Response(JSON.stringify(current()))));
  expect(screen.getByLabelText("Approval 1 name")).toHaveValue("Legal acceptance");
});

it("keeps a refused draft and sends only policy plus explicit confirmation with If-Match", async () => {
  const fetch = vi.fn().mockImplementation(async (_url, init) =>
    init?.method === "PATCH"
      ? new Response(
          JSON.stringify({
            error: { message: "Approval policy changed; reload before saving", code: "CONFLICT" },
          }),
          { status: 409 },
        )
      : new Response(JSON.stringify(current())),
  );
  vi.stubGlobal("fetch", fetch);
  mount();
  fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
  const name = await screen.findByLabelText("Approval 1 name");
  fireEvent.change(name, { target: { value: "Counsel approval" } });
  fireEvent.change(screen.getByLabelText("Kind feature name"), {
    target: { value: "Enhancement" },
  });
  fireEvent.change(screen.getByLabelText("Kind feature filing"), { target: { value: "owner" } });
  fireEvent.change(screen.getByLabelText("Kind feature guidance"), {
    target: { value: "Plan first" },
  });
  fireEvent.click(screen.getByLabelText(/I reviewed these requirements/));
  fireEvent.click(screen.getByRole("button", { name: "Save approval policy" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("changed");
  expect(name).toHaveValue("Counsel approval");
  const patch = fetch.mock.calls.find(([, init]) => init?.method === "PATCH")!;
  expect(new Headers(patch[1].headers).get("If-Match")).toBe(`"${"a".repeat(64)}"`);
  const body = JSON.parse(patch[1].body);
  expect(Object.keys(body).sort()).toEqual(["confirm_approval_conversion", "work_rules"]);
  expect(body.work_rules.approvals[0].name).toBe("Counsel approval");
  expect(body.work_rules.kinds[0].start.instructions).toBe("Plan first");
  expect(body.work_rules.kinds[0].name).toBe("Enhancement");
  expect(body.work_rules.kinds[0].file_by).toBe("owner");
  expect(fetch.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
});

it.each([
  { format: 1, kind: "feature", preset: false },
  { format: 2, kind: "docs", preset: true },
  { format: 2, kind: "feature", preset: true },
] as const)(
  "saves a deliberate $kind policy with valid preset references (preset=$preset)",
  async ({ format, kind, preset }) => {
    const initial = current(format);
    initial.work_rules!.kinds[0].id = kind;
    const fetch = vi.fn().mockImplementation(
      async (_url, init) =>
        new Response(
          JSON.stringify(
            init?.method === "PATCH"
              ? {
                  ...current(),
                  work_rules: JSON.parse(init.body).work_rules,
                  work_rules_state: preset ? "configured" : "explicit_empty",
                }
              : initial,
          ),
        ),
    );
    vi.stubGlobal("fetch", fetch);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Configure approval policy" }));
    const development = await screen.findByRole("button", { name: "Preview development preset" });
    if (format === 1)
      expect(screen.getByText("Legacy policy: existing protections still apply.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Save approval policy" })).toBeDisabled();
    fireEvent.click(
      preset ? development : screen.getByRole("button", { name: "No approval requirements" }),
    );
    fireEvent.click(screen.getByLabelText(/I reviewed these requirements/));
    fireEvent.click(screen.getByRole("button", { name: "Save approval policy" }));
    await waitFor(() =>
      expect(fetch.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true),
    );
    const patch = fetch.mock.calls.find(([, init]) => init?.method === "PATCH")!;
    const body = JSON.parse(patch[1].body);
    expect(body.confirm_approval_conversion).toBe(true);
    expect(body.work_rules.kinds.map((item: { id: string }) => item.id)).toEqual([kind]);
    if (preset) {
      const requirements = body.work_rules.requirements;
      const product = requirements.find((row: { id: string }) => row.id === "product-review");
      if (kind === "feature") expect(product.when.kinds).toEqual(["feature"]);
      else expect(product).toBeUndefined();
      expect(requirements.map((row: { id: string }) => row.id)).toEqual([
        "technical-review",
        ...(kind === "feature" ? ["product-review"] : []),
        "risk-acceptance",
        "external-acceptance",
      ]);
      for (const row of requirements) {
        expect(row.when.kinds.every((id: string) => id === kind)).toBe(true);
        expect(
          body.work_rules.approvals.some(
            (approval: { id: string }) => approval.id === row.approval_id,
          ),
        ).toBe(true);
      }
    } else {
      expect(body.work_rules.requirements).toEqual([]);
      expect(body.work_rules.approvals).toEqual([]);
    }
    expect(body.work_rules.kinds[0].land.owner).toEqual({ allowed: true });
  },
);

it("does not expose editing or load settings for a nonowner or inactive section", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const rendered = mount(false);
  expect(screen.queryByRole("button")).toBeNull();
  rendered.unmount();
  mount(true, false);
  expect(screen.queryByRole("button")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});
