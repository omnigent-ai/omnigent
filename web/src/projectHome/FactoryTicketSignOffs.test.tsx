// Formal decisions must survive stale requirements and failed reads without automatic replay.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import {
  approveTicketSignOff,
  factoryKeys,
  type TicketSignOffSubmission,
  type TicketSignOffs,
} from "@/lib/factoryApi";
import { FactoryTicketSignOffs } from "./FactoryTicketSignOffs";

const requirement = {
  key: "risk-ok",
  scope: "ticket" as const,
  eligible: true,
  action: "approve" as const,
  unavailable_reason: null,
};
const initial: TicketSignOffs = {
  snapshot: "a".repeat(64),
  last_position: 1,
  pending: [requirement],
  stored_commits: [],
};

function Panel({ position = 1 }: { position?: number }) {
  const client = useQueryClient();
  const approve = useMutation({
    mutationFn: (submission: TicketSignOffSubmission) =>
      approveTicketSignOff("project", "ticket", submission),
    retry: false,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") });
    },
  });
  return (
    <FactoryTicketSignOffs
      projectId="project"
      ticket={{ id: "ticket", last_position: position }}
      viewerId="manager@example.test"
      active
      updating={false}
      approve={approve}
    />
  );
}

function setup(
  reply: (method: string, body?: unknown) => [number, unknown] | Promise<[number, unknown]>,
) {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      requests.push(method);
      const [status, data] = await reply(
        method,
        init?.body ? JSON.parse(String(init.body)) : undefined,
      );
      return new Response(JSON.stringify(data), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = render(
    <QueryClientProvider client={client}>
      <Panel />
    </QueryClientProvider>,
  );
  return { requests, client, ...view };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("records the explicit requirement snapshot and refreshes it after success", async () => {
  let signed = false;
  const { requests } = setup((method, body) => {
    if (method === "POST") {
      expect(body).toEqual({ key: "risk-ok", snapshot: initial.snapshot });
      signed = true;
    }
    return [200, signed ? { ...initial, snapshot: "b".repeat(64), pending: [] } : initial];
  });
  expect(await screen.findByRole("region", { name: "Your sign-off is needed" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Give risk-ok" }));
  expect(await screen.findByText("Sign-off recorded.")).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Give risk-ok" })).toBeNull());
  expect(requests).toEqual(["GET", "POST", "GET"]);
});

it("highlights an eligible configured requirement without an ordinary ask", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: false,
      requirements: [
        {
          ...requirement,
          name: "Risk acceptance",
          status: "pending",
          authority: {
            owner_included: false,
            member_ids: [],
            project_roles: ["manager"],
            actor_kind: "human",
          },
        },
      ],
    },
  ]);
  const card = await screen.findByRole("region", { name: "Your sign-off is needed" });
  expect(card).toHaveAttribute("data-testid", "factory-ticket-signoff-attention");
  expect(screen.getByText("You can give this sign-off.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Give Risk acceptance" })).toBeEnabled();
});

it("names selected approvers without offering an unauthorized viewer an action", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: false,
      requirements: [
        {
          ...requirement,
          name: "Legal review",
          status: "pending",
          eligible: false,
          action: null,
          unavailable_reason: "Project sharing is paused",
          authority: {
            owner_included: true,
            member_ids: ["manager@example.test", "counsel@example.test"],
            project_roles: ["manager"],
            actor_kind: "human",
          },
        },
      ],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Sign-offs are needed" })).toBeVisible();
  expect(screen.getByText(/You are selected, but can’t sign off now/)).toHaveTextContent(
    "Project sharing is paused",
  );
  expect(screen.getByText(/Named members/)).toHaveTextContent("counsel@example.test");
  expect(screen.getByText(/Exact project roles/)).toHaveTextContent("manager");
  expect(screen.queryByRole("button", { name: /Give Legal review/ })).toBeNull();
});

it("keeps remaining blockers highlighted after a partial success", async () => {
  let signed = false;
  setup((method) => {
    if (method === "POST") signed = true;
    const legal = {
      ...requirement,
      key: "legal-review",
      name: "Legal review",
      status: signed ? ("satisfied" as const) : ("pending" as const),
      action: signed ? null : ("approve" as const),
      giver: signed ? "manager@example.test" : null,
    };
    const risk = {
      ...requirement,
      name: "Risk acceptance",
      status: "pending" as const,
      eligible: false,
      action: null,
      authority: {
        owner_included: true,
        member_ids: [],
        project_roles: [],
        actor_kind: "human" as const,
      },
    };
    return [
      200,
      {
        ...initial,
        snapshot: signed ? "b".repeat(64) : initial.snapshot,
        satisfied: false,
        requirements: [legal, risk],
      },
    ];
  });
  fireEvent.click(await screen.findByRole("button", { name: "Give Legal review" }));
  expect(await screen.findByText("Sign-off recorded.")).toBeVisible();
  expect(await screen.findByRole("region", { name: "Sign-offs are needed" })).toBeVisible();
  expect(screen.getByText("Risk acceptance · pending")).toBeVisible();
});

it("removes action emphasis when every requirement is satisfied", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: true,
      requirements: [
        {
          ...requirement,
          name: "Legal review",
          status: "satisfied",
          eligible: false,
          action: null,
          giver: "counsel@example.test",
        },
      ],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Formal sign-offs" })).toBeVisible();
  expect(screen.getByText("All required sign-offs are satisfied.")).toBeVisible();
  expect(screen.queryByTestId("factory-ticket-signoff-attention")).toBeNull();
});

it("treats stale grants as unsatisfied", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: false,
      requirements: [
        {
          ...requirement,
          name: "Legal review",
          status: "stale",
        },
      ],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Your sign-off is needed" })).toBeVisible();
  expect(screen.getByText("Legal review · stale")).toBeVisible();
});

it("shows unknown approval state without inventing an approver action", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: false,
      requirements: [
        {
          ...requirement,
          name: "Legal review",
          status: "unknown",
          eligible: false,
          action: null,
          unavailable_reason: "Approval evaluation is paused or unavailable",
          authority: {
            owner_included: true,
            member_ids: [],
            project_roles: [],
            actor_kind: "human",
          },
        },
      ],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Sign-offs need attention" })).toBeVisible();
  expect(screen.getByText("Approval status is unavailable.")).toBeVisible();
  expect(screen.queryByText(/Waiting for/)).toBeNull();
  expect(screen.queryByRole("button", { name: /Give Legal review/ })).toBeNull();
});

it("preserves a server-authorized replacement action for an unavailable prior signer", async () => {
  setup(() => [
    200,
    {
      ...initial,
      satisfied: false,
      requirements: [
        {
          ...requirement,
          name: "Legal review",
          status: "unknown",
          eligible: true,
          action: "approve",
          unavailable_reason: null,
        },
      ],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Your sign-off is needed" })).toBeVisible();
  expect(screen.getByText(/earlier sign-off can’t be verified/)).toBeVisible();
  expect(screen.getByRole("button", { name: "Give Legal review" })).toBeEnabled();
});

it("highlights missing custom approval types from the authoritative response", async () => {
  setup(() => [
    200,
    {
      ...initial,
      pending: [],
      requirements: [],
      satisfied: false,
      invalid_references: ["legal-review"],
    },
  ]);
  expect(await screen.findByRole("region", { name: "Sign-offs need attention" })).toBeVisible();
  expect(screen.getByText("Missing approval type: legal-review")).toBeVisible();
  expect(screen.getByText(/project owner needs to repair/)).toBeVisible();
});

it("keeps loading state unknown instead of showing a blocker", async () => {
  setup(
    () =>
      new Promise<[number, unknown]>(() => {
        // The request stays pending for this initial-loading assertion.
      }),
  );
  expect(await screen.findByRole("status")).toHaveTextContent("Loading sign-offs");
  expect(screen.queryByTestId("factory-ticket-signoff-attention")).toBeNull();
});

it("keeps known blocker emphasis while a manual reload refreshes actions", async () => {
  let requests = 0;
  let finishReload: ((value: [number, unknown]) => void) | undefined;
  setup(() => {
    requests += 1;
    if (requests === 1) return [200, initial];
    return new Promise<[number, unknown]>((resolve) => {
      finishReload = resolve;
    });
  });
  const card = await screen.findByRole("region", { name: "Your sign-off is needed" });
  fireEvent.click(screen.getByRole("button", { name: "Reload sign-offs" }));
  expect(await screen.findByText("Refreshing sign-offs…")).toBeVisible();
  expect(card).toHaveAttribute("aria-busy", "true");
  expect(screen.getByRole("button", { name: "Give risk-ok" })).toBeDisabled();
  finishReload?.([200, initial]);
  await waitFor(() => expect(card).not.toHaveAttribute("aria-busy"));
});

it("does not invent a blocker when evaluation is unavailable with no requirements", async () => {
  setup(() => [
    200,
    {
      ...initial,
      pending: [],
      requirements: [],
      satisfied: false,
      policy_state: "configured",
    },
  ]);
  expect(await screen.findByRole("region", { name: "Formal sign-offs" })).toBeVisible();
  expect(screen.getByText(/Approval requirement status is unavailable/)).toBeVisible();
  expect(screen.queryByText(/No configured approval requirements apply/)).toBeNull();
  expect(screen.queryByTestId("factory-ticket-signoff-attention")).toBeNull();
});

it("keeps an explicitly empty policy truthful without an unavailable warning", async () => {
  setup(() => [
    200,
    {
      ...initial,
      pending: [],
      requirements: [],
      satisfied: false,
      policy_state: "explicit_empty",
    },
  ]);
  expect(await screen.findByText("The owner chose no approval requirements.")).toBeVisible();
  expect(screen.queryByText(/Approval requirement status is unavailable/)).toBeNull();
  expect(screen.queryByTestId("factory-ticket-signoff-attention")).toBeNull();
});

it("shows custom non-Git approval scope, giver and explicit authority", async () => {
  let signed = false;
  const { requests } = setup((method, body) => {
    if (method === "POST") {
      expect(body).toEqual({ key: "legal-review", target_id: "plan", snapshot: initial.snapshot });
      signed = true;
    }
    return [
      200,
      {
        ...initial,
        snapshot: signed ? "b".repeat(64) : initial.snapshot,
        pending: [
          {
            ...requirement,
            key: "legal-review",
            name: "Legal review",
            scope: "deliverable_revision",
            target_id: "plan",
            revision: "version-3",
            status: signed ? "satisfied" : "pending",
            giver: signed ? "counsel@example.test" : null,
            given_at: signed ? 100 : null,
            action: signed ? null : "approve",
            authority: {
              owner_included: false,
              member_ids: ["counsel@example.test"],
              project_roles: [],
              actor_kind: "human",
            },
            reasons: ["Configured requirement legal"],
          },
        ],
      },
    ];
  });
  expect(await screen.findByText(/Deliverable plan; revision version-3/)).toBeVisible();
  expect(screen.getByText(/Project owner excluded/)).toHaveTextContent("counsel@example.test");
  fireEvent.click(screen.getByRole("button", { name: "Give Legal review" }));
  expect(await screen.findByText(/Approved by counsel@example.test/)).toBeVisible();
  expect(screen.getByText("Legal review · satisfied")).toBeVisible();
  expect(requests).toEqual(["GET", "POST", "GET"]);
});

it("labels withdrawal as a withdrawal and keeps the recorded giver visible", async () => {
  let revoked = false;
  setup((method, body) => {
    if (method === "POST") {
      expect(body).toEqual({
        action: "revoke",
        grant_id: "a".repeat(32),
        snapshot: initial.snapshot,
      });
      revoked = true;
    }
    return [
      200,
      {
        ...initial,
        pending: [],
        snapshot: revoked ? "b".repeat(64) : initial.snapshot,
        grants: [
          {
            id: "a".repeat(32),
            approval_id: "legal-review",
            signer_id: "manager@example.test",
            revoked,
          },
        ],
      },
    ];
  });
  fireEvent.click(
    await screen.findByRole("button", { name: "Withdraw legal-review by manager@example.test" }),
  );
  expect(await screen.findByText("Grant withdrawn.")).toBeVisible();
  expect(screen.queryByText("Sign-off recorded.")).toBeNull();
  expect(
    await screen.findByText(/Recorded legal-review grant by manager@example.test · withdrawn/),
  ).toBeVisible();
});

it("keeps deliverable input and shows the server reason when registration fails", async () => {
  const submissions: unknown[] = [];
  setup((method, body) => {
    if (method === "POST") {
      submissions.push(body);
      return [400, { detail: "At most eight deliverables may be registered" }];
    }
    return [200, { ...initial, can_register_target: true }];
  });
  fireEvent.change(await screen.findByRole("textbox", { name: "Deliverable ID" }), {
    target: { value: "plan" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "Deliverable name" }), {
    target: { value: "Plan" },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "Revision" }), {
    target: { value: "version-3" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Register revision" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("At most eight deliverables");
  expect(screen.getByRole("textbox", { name: "Revision" })).toHaveValue("version-3");
  expect(submissions).toEqual([
    {
      action: "register_target",
      target_id: "plan",
      target_name: "Plan",
      revision: "version-3",
      snapshot: initial.snapshot,
    },
  ]);
  expect(screen.queryByText("Sign-off recorded.")).toBeNull();
});

it("identifies the deliverable when withdrawing one of several grants", async () => {
  const sent: unknown[] = [];
  setup((method, body) => {
    if (method === "POST") sent.push(body);
    return [
      200,
      {
        ...initial,
        pending: [],
        grants: [
          {
            id: "a".repeat(32),
            approval_id: "legal-review",
            signer_id: "manager@example.test",
            target_id: "first",
            revoked: false,
          },
          {
            id: "b".repeat(32),
            approval_id: "legal-review",
            signer_id: "manager@example.test",
            target_id: "second",
            revoked: false,
          },
        ],
      },
    ];
  });
  fireEvent.click(
    await screen.findByRole("button", {
      name: "Withdraw legal-review for second by manager@example.test",
    }),
  );
  expect(await screen.findByText("Grant withdrawn.")).toBeVisible();
  expect(sent).toEqual([
    { action: "revoke", grant_id: "b".repeat(32), snapshot: initial.snapshot },
  ]);
});

it("refetches a 409 and requires a new human decision with the new snapshot", async () => {
  let current = initial;
  const submissions: unknown[] = [];
  const { requests } = setup((method, body) => {
    if (method === "POST") {
      submissions.push(body);
      if (submissions.length === 1) {
        current = { ...initial, snapshot: "b".repeat(64) };
        return [
          409,
          { detail: "The ticket or its requirements changed; reload before signing off" },
        ];
      }
      current = { ...current, snapshot: "c".repeat(64), pending: [] };
    }
    return [200, current];
  });
  fireEvent.click(await screen.findByRole("button", { name: "Give risk-ok" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("requirements changed");
  await waitFor(() => expect(screen.getByRole("button", { name: "Give risk-ok" })).toBeEnabled());
  expect(submissions).toEqual([{ key: "risk-ok", snapshot: initial.snapshot }]);
  expect(requests).toEqual(["GET", "POST", "GET"]);
  fireEvent.click(screen.getByRole("button", { name: "Give risk-ok" }));
  expect(await screen.findByText("Sign-off recorded.")).toBeVisible();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Give risk-ok" })).toBeNull());
  expect(submissions).toEqual([
    { key: "risk-ok", snapshot: initial.snapshot },
    { key: "risk-ok", snapshot: "b".repeat(64) },
  ]);
});

it("preserves a non-stale conflict reason without replaying the decision", async () => {
  const { requests } = setup((method) =>
    method === "POST"
      ? [409, { detail: "The ticket has no room for another event" }]
      : [200, initial],
  );
  fireEvent.click(await screen.findByRole("button", { name: "Give risk-ok" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("no room for another event");
  await waitFor(() => expect(requests).toEqual(["GET", "POST", "GET"]));
  expect(screen.getByRole("alert")).not.toHaveTextContent("requirements changed");
});

it("hides cached action controls after a failed read and never equates a stored SHA to a live head", async () => {
  let unavailable = false;
  const { client } = setup(() =>
    unavailable
      ? [503, { detail: "Unavailable" }]
      : [
          200,
          {
            ...initial,
            stored_commits: [{ key: "approved", sha: "c".repeat(40), freshness: "unverified" }],
          },
        ],
  );
  expect(await screen.findByRole("button", { name: "Give risk-ok" })).toBeEnabled();
  expect(screen.getByText(/Current pull request head not verified/)).toBeVisible();
  unavailable = true;
  await client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") });
  expect(await screen.findByRole("alert")).toHaveTextContent("Sign-offs unavailable");
  expect(screen.queryByRole("button", { name: "Give risk-ok" })).toBeNull();
  expect(screen.queryByTestId("factory-ticket-signoff-attention")).toBeNull();
});
