// Formal decisions share the ask card and survive stale requirements and failed reads without replay.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import {
  approveTicketSignOff,
  factoryKeys,
  type TicketSignOffSubmission,
  type TicketSignOffs,
} from "@/lib/factoryApi";
import { refreshApprovalDecisions } from "./useTicketActivityPush";
import { FactoryTicketSignOffs } from "./FactoryTicketSignOffs";
import { FactoryTicketDecision } from "./FactoryTicketDecisionPanel";

const requirement = {
  id: "risk-ok",
  name: "Risk approval",
  stages: [],
  applies: true,
  recorded: false,
  scope: "ticket" as const,
  eligible: true,
  action: "approve" as const,
  unavailable_reason: null,
};
const initial: TicketSignOffs = {
  snapshot: "a".repeat(64),
  last_position: 1,
  pending: [requirement],
  approvals: [requirement],
  stored_commits: [],
};
const stored = { id: "approved", sha: "c".repeat(40), freshness: "unverified" as const };

const commitApproval = {
  ...requirement,
  id: "approved",
  name: "Technical review",
  scope: "commit" as const,
  recorded: true,
  action: null,
};

function Panel({ position = 1, withAsk = false }: { position?: number; withAsk?: boolean }) {
  const client = useQueryClient();
  const answer = useMutation({ mutationFn: async (text: string) => text });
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
      renderAsk={
        withAsk
          ? (pending, hasSignableApproval) => (
              <FactoryTicketDecision
                projectId="project"
                ask={{
                  reason: "risk-ok",
                  responders: ["pat@example.test"],
                  question: "Please review the release risk.",
                }}
                viewerId="manager@example.test"
                identities={undefined}
                canAnswer
                answer={answer}
                hasSignableApproval={hasSignableApproval}
              >
                {pending}
              </FactoryTicketDecision>
            )
          : undefined
      }
    />
  );
}

function setup(
  reply: (method: string, body?: unknown) => [number, unknown] | Promise<[number, unknown]>,
  withAsk = false,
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
      <MemoryRouter>
        <Panel withAsk={withAsk} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { requests, client, ...view };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([
  {
    name: "an eligible requirement",
    pending: [
      {
        key: "risk-ok",
        scope: "ticket",
        eligible: true,
        action: "approve",
        unavailable_reason: null,
      },
    ],
    title: "Your approval is needed",
    canSign: true,
  },
  {
    name: "unavailable and unsupported requirements",
    pending: [
      {
        key: "risk-ok",
        scope: "ticket",
        eligible: false,
        action: "approve",
        unavailable_reason: "Needs Editor access",
      },
      {
        key: "product-ok",
        scope: "ticket",
        eligible: true,
        action: null,
        unavailable_reason: null,
      },
      {
        key: "approved",
        scope: "commit",
        eligible: true,
        action: "approve",
        unavailable_reason: null,
      },
      {
        key: "unknown",
        scope: "ticket",
        eligible: true,
        action: "approve",
        unavailable_reason: null,
      },
    ],
    title: "Approvals are needed",
    canSign: false,
  },
  { name: "stored commits only", pending: [], title: "Approvals", canSign: false },
])("shows pending-only legacy responses with $name", async ({ pending, title, canSign }) => {
  const writes: unknown[] = [];
  setup((method, body) => {
    if (method === "POST") writes.push(body);
    return [
      200,
      {
        snapshot: (writes.length ? "b" : "a").repeat(64),
        last_position: 1,
        pending: writes.length ? [] : pending,
        stored_commits: [{ key: stored.id, sha: stored.sha, freshness: stored.freshness }],
      },
    ];
  });
  const region = await screen.findByRole("region", { name: title });
  expect(screen.getAllByRole("region")).toHaveLength(1);
  expect(region).toHaveTextContent(stored.sha);
  expect(region).toHaveTextContent("Current pull request head not verified.");
  expect(screen.queryByRole("textbox")).toBeNull();
  if (canSign) {
    fireEvent.click(within(region).getByRole("button", { name: "Give risk-ok" }));
    expect(await screen.findByText("Approval recorded.")).toBeVisible();
    expect(writes).toEqual([{ key: "risk-ok", snapshot: initial.snapshot }]);
    expect(screen.queryByRole("button")).toBeNull();
  } else {
    expect(screen.queryByRole("button")).toBeNull();
    expect(writes).toEqual([]);
    if (pending.length) expect(region).toHaveTextContent("Needs Editor access");
  }
});

// The current server's shape: each pending row is also its approvals row.
const approval = { ...requirement, name: "Risk approval", stages: [], applies: true };
it.each([
  ["an eligible viewer", approval, "Your approval is needed"],
  [
    "a viewer without the action",
    {
      ...approval,
      eligible: false,
      action: null,
      unavailable_reason: "Only the project owner or a Manager can add risk-ok",
    },
    "Approvals are needed",
  ],
])("highlights current-server approvals for %s", async (_case, row, title) => {
  const writes: unknown[] = [];
  setup((method, body) => {
    if (method === "POST") writes.push(body);
    const open = { ...row, recorded: false };
    const given = { ...row, recorded: true, eligible: false, action: null };
    return [
      200,
      writes.length
        ? { ...initial, snapshot: "b".repeat(64), approvals: [given], pending: [] }
        : { ...initial, approvals: [open], pending: [open] },
    ];
  });
  const card = await screen.findByRole("region", { name: title });
  if (row.unavailable_reason) {
    expect(card).toHaveTextContent(row.unavailable_reason);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getAllByRole("region")).toHaveLength(1);
    expect(card).toHaveTextContent(/Risk approval.*Pending/);
    return;
  }
  fireEvent.click(within(card).getByRole("button", { name: "Approve Risk approval" }));
  const plain = await screen.findByRole("region", { name: "Approvals" });
  expect(plain).toHaveTextContent("Approval recorded.");
  expect(screen.queryByRole("button")).toBeNull();
  expect(writes).toEqual([{ key: "risk-ok", snapshot: initial.snapshot }]);
});

it("highlights a named approver outside the ask's responders and retains read-error recovery", async () => {
  const writes: unknown[] = [];
  let unavailable = false;
  const { client } = setup((method, body) => {
    if (method === "POST") writes.push(body);
    return unavailable
      ? [503, { detail: "Unavailable" }]
      : [
          200,
          {
            ...initial,
            pending: [{ ...approval, approvers: { roles: [], members: ["manager@example.test"] } }],
            approvals: [
              {
                ...approval,
                recorded: false,
                approvers: { roles: [], members: ["manager@example.test"] },
              },
            ],
          },
        ];
  }, true);
  expect(screen.getByRole("status")).toHaveTextContent("Loading approvals");
  expect(
    screen.queryByRole("region", {
      name: /^(Approvals|Your approval is needed)$/,
    }),
  ).toBeNull();
  const card = await screen.findByRole("region", { name: "Your approval is needed" });
  const approve = await within(card).findByRole("button", { name: "Approve Risk approval" });
  expect(card).toHaveAttribute("data-testid", "factory-ticket-decision");
  expect(approve).toBeEnabled();
  expect(screen.getAllByRole("region")).toHaveLength(1);
  expect(card).toHaveTextContent("Please review the release risk.");
  fireEvent.click(approve);
  await within(card).findByText("Approval recorded.");
  expect(writes).toEqual([{ key: "risk-ok", snapshot: initial.snapshot }]);
  unavailable = true;
  await client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") });
  expect(await screen.findByRole("alert")).toHaveTextContent("Approvals unavailable");
  expect(screen.getByRole("region", { name: "Waiting for approval from Pat" })).toHaveTextContent(
    "Please review the release risk.",
  );
  expect(screen.getByRole("region", { name: "Approvals" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Approve Risk approval" })).toBeNull();
  unavailable = false;
  fireEvent.click(screen.getByRole("button", { name: "Reload approvals" }));
  expect(await screen.findByRole("region", { name: "Your approval is needed" })).toBeVisible();
});

it("keeps the ask's audience title when pending approvals are not signable", async () => {
  const row = {
    ...approval,
    eligible: false,
    action: null,
    recorded: false,
    approvers: { roles: [], members: ["pat@example.test"] },
  };
  setup(() => [200, { ...initial, pending: [row], approvals: [row] }], true);
  const card = await screen.findByRole("region", { name: "Waiting for approval from Pat" });
  await within(card).findByText("Risk approval");
  expect(card).toHaveAttribute("data-testid", "factory-ticket-waiting");
  expect(screen.queryByRole("region", { name: "Your approval is needed" })).toBeNull();
  expect(within(card).queryByRole("button", { name: "Approve Risk approval" })).toBeNull();
});

it.each([
  [
    "keeps the card while a requirement remains",
    [{ ...requirement, id: "product-ok", name: "Product approval" }],
  ],
  ["drops the emphasis once none remain", []],
])("records the snapshot, refreshes and %s", async (_case, remaining) => {
  let signed = false;
  const { requests } = setup((method, body) => {
    if (method === "POST") {
      expect(body).toEqual({ key: "risk-ok", snapshot: initial.snapshot });
      signed = true;
    }
    return [
      200,
      signed
        ? {
            ...initial,
            snapshot: "b".repeat(64),
            pending: remaining,
            approvals: [
              { ...requirement, recorded: true, action: null },
              commitApproval,
              ...remaining,
            ],
            stored_commits: [stored],
          }
        : {
            ...initial,
            pending: [requirement, ...remaining],
            approvals: [requirement, ...remaining],
          },
    ];
  });
  fireEvent.click(await screen.findByRole("button", { name: "Approve Risk approval" }));
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Approve Risk approval" })).toBeNull(),
  );
  const region = screen.getByRole("region", {
    name: remaining.length ? "Your approval is needed" : "Approvals",
  });
  expect(region).toHaveTextContent("Approval recorded.");
  expect(region).toHaveTextContent("Current head unverified");
  expect(within(region).getByText("Technical review").parentElement).toHaveTextContent(
    "Commit recorded",
  );
  expect(within(region).getByText(stored.sha)).toBeVisible();

  expect(screen.queryAllByRole("button")).toHaveLength(remaining.length);
  expect(requests).toEqual(["GET", "POST", "GET"]);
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
      current = {
        ...current,
        snapshot: "c".repeat(64),
        pending: [],
        approvals: [{ ...requirement, recorded: true, action: null }],
      };
    }
    return [200, current];
  });
  fireEvent.click(await screen.findByRole("button", { name: "Approve Risk approval" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("requirements changed");
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Approve Risk approval" })).toBeEnabled(),
  );
  expect(submissions).toEqual([{ key: "risk-ok", snapshot: initial.snapshot }]);
  expect(requests).toEqual(["GET", "POST", "GET"]);
  fireEvent.click(screen.getByRole("button", { name: "Approve Risk approval" }));
  expect(await screen.findByText("Approval recorded.")).toBeVisible();
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Approve Risk approval" })).toBeNull(),
  );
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
  fireEvent.click(await screen.findByRole("button", { name: "Approve Risk approval" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("no room for another event");
  await waitFor(() => expect(requests).toEqual(["GET", "POST", "GET"]));
  expect(screen.getByRole("alert")).not.toHaveTextContent("requirements changed");
});

it("shows each approval once and withdraws the owner's decision with the current snapshot", async () => {
  const id = "d".repeat(32);
  const writes: unknown[] = [];
  setup((method, body) => {
    if (method === "POST") writes.push(body);
    const recorded = writes.length === 1;
    return [
      200,
      {
        ...initial,
        snapshot: String(writes.length).repeat(64),
        approvals: [
          { ...requirement, name: "Risk approval", stages: [], recorded: false, applies: true },
          {
            ...requirement,
            id,
            name: "Legal",
            approvers: { roles: ["manager"], members: ["alex@example.com"] },
            approved_by: recorded ? "alex@example.com" : undefined,
            stages: [],
            applies: true,
            recorded,
            action: recorded ? "withdraw" : "approve",
          },
        ],
      },
    ];
  });
  fireEvent.click(await screen.findByRole("button", { name: "Approve Legal" }));
  expect(screen.getByText("Approvers · Managers, @alex@example.com")).toBeVisible();
  expect(await screen.findByText("Approved by alex@example.com")).toBeVisible();
  expect(screen.getAllByText("Risk approval")).toHaveLength(1);
  fireEvent.click(await screen.findByRole("button", { name: "Withdraw Legal" }));
  expect(await screen.findByText("Approval withdrawn.")).toBeVisible();
  expect(writes).toEqual([
    { key: id, snapshot: "0".repeat(64) },
    { key: id, snapshot: "1".repeat(64), withdraw: true },
  ]);
});

it("requires the full reviewed commit for a delegated technical approval", async () => {
  const writes: unknown[] = [];
  const row = {
    ...approval,
    name: "Technical review",
    id: "approved",
    scope: "commit",
    approvers: { roles: ["editor"], members: [] },
    recorded: false,
  };
  setup((method, body) => {
    if (method === "POST") writes.push(body);
    return [200, { ...initial, approvals: [row], pending: [row] }];
  });
  const button = await screen.findByRole("button", { name: "Approve Technical review" });
  expect(button).toBeDisabled();
  const sha = "b".repeat(40);
  fireEvent.change(screen.getByLabelText("Technical review commit SHA"), {
    target: { value: sha },
  });
  fireEvent.click(button);
  await screen.findByText("Approval recorded.");
  expect(writes).toEqual([{ key: "approved", sha, snapshot: initial.snapshot }]);
});

it("drops a recorded decision on a membership update at the same ticket position", async () => {
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => {
    release = resolve;
  });
  let membership = "before";
  const { client, requests } = setup(async (): Promise<[number, unknown]> => {
    if (membership === "before") {
      await delayed;
      return [200, initial];
    }
    const recorded = membership === "first";
    const row = {
      ...approval,
      approvers: { roles: ["editor"], members: [] },
      recorded,
      approved_by: recorded ? "sam" : undefined,
      action: null,
      eligible: false,
    };
    return [200, { ...initial, membership, approvals: [row], pending: recorded ? [] : [row] }];
  });
  expect(requests).toEqual(["GET"]);
  membership = "first";
  refreshApprovalDecisions(client, "project", membership);
  expect(await screen.findByText("Approved by sam")).toBeVisible();
  release();
  refreshApprovalDecisions(client, "project", membership);
  expect(requests).toHaveLength(2);
  membership = "second";
  refreshApprovalDecisions(client, "project", membership);
  expect(await screen.findByText(/Pending/)).toBeVisible();
  expect(screen.queryByText("Approved by sam")).toBeNull();
  expect(requests).toEqual(["GET", "GET", "GET"]);
});
