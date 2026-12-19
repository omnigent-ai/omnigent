// KPI journeys guard target results, UTC windows and refusal across shared observers.
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import {
  factoryKeys,
  getFactoryKpiValues,
  type FactoryKpiValue,
  type FactoryKpiValues,
} from "@/lib/factoryApi";
import { FactoryProjectKpiValues, FactoryRoleKpiValues } from "./FactoryProjectKpiValues";

const PROJECT = "project";
const PATH = `/v1/projects/${PROJECT}/kpis/values`;
type Reply = [number, unknown];

function metric(overrides: Partial<FactoryKpiValue> = {}): FactoryKpiValue {
  return {
    name: "Shipped",
    why: "Deliver useful work",
    metric: "tickets_shipped",
    target: 10,
    direction: "at_least",
    not_measured_reason: null,
    value: 8,
    sample_size: null,
    status: "missed",
    unavailable_reason: null,
    by_day: [
      { day: 20000, value: 0 },
      { day: 20001, value: null },
    ],
    trend: {
      first_day: 20000,
      last_day: 20006,
      value: 8,
      sample_size: null,
      status: "missed",
      by_day: [],
    },
    ...overrides,
  };
}

function values(kpis = [metric()]): FactoryKpiValues {
  return {
    revision: 2,
    first_day: 20000,
    last_day: 20006,
    kpis,
    approximate: true,
    approximation_reasons: ["lossy_spend_collection", "cached_pr_snapshot", "undated_prs_excluded"],
    partial: false,
    skipped: 0,
    skipped_by_source: {},
  };
}

/** Renders one role's KPIs, answered by *reply*, beside the project's lazily read Summary. */
function renderRole(reply: (url: URL) => Reply | Promise<Reply>) {
  const { client } = setup(reply);
  render(
    <QueryClientProvider client={client}>
      <FactoryRoleKpiValues projectId={PROJECT} identityId="role-1" />
    </QueryClientProvider>,
  );
  return client;
}

/** A role's read as the server scopes it: the project's shape plus what the scope counts. */
function roleValues(kpis = [metric()]): FactoryKpiValues {
  return {
    ...values(kpis),
    role_scope: "Current assignee identity IDs and root-session role labels",
  };
}

function WindowedValues() {
  const [days, setDays] = useState(7);
  return (
    <>
      <input
        aria-label="Window"
        type="number"
        value={days}
        onChange={(event) => setDays(Number(event.target.value))}
      />
      <FactoryProjectKpiValues projectId={PROJECT} window={{ days, onChange: setDays }} />
    </>
  );
}

function setup(
  reply: (url: URL, signal?: AbortSignal | null) => Reply | Promise<Reply>,
  cached?: FactoryKpiValues,
) {
  const requests: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "https://example.test");
      requests.push(`${url.pathname}${url.search}`);
      const [status, body] = await reply(url, init?.signal);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (cached) client.setQueryData(factoryKeys.kpiValues(PROJECT, 7), cached);
  const mount = () =>
    render(
      <QueryClientProvider client={client}>
        <WindowedValues />
      </QueryClientProvider>,
    );
  const view = mount();
  return { client, requests, unmount: view.unmount, mount };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("reads lazily and displays server target results, UTC daily values and collection limits", async () => {
  const data = values([
    metric({ value: 20, status: "missed" }),
    metric({
      name: "Spend",
      metric: "spend_usd",
      value: 12.5,
      target: 20,
      direction: "at_most",
      status: "met",
      trend: null,
    }),
    metric({
      name: "Latency",
      metric: "time_to_merged_p90_hours",
      value: 1.5,
      sample_size: 4,
      target: null,
      status: "no_data",
      trend: null,
    }),
    metric({ value: 1, status: "met", by_day: [], trend: null }),
  ]);
  data.approximation_reasons.push("additional_collection_limit");
  const { requests } = setup(() => [200, data]);
  expect(requests).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  const shipped = await screen.findByRole("region", { name: "Shipped (KPI 1)" });
  expect(within(shipped).getByText("20", { exact: true })).toBeInTheDocument();
  expect(shipped).toHaveTextContent("Target missed");
  expect(shipped).toHaveTextContent("2024-10-04 to 2024-10-10 UTC");
  fireEvent.click(within(shipped).getByText("Daily values"));
  const table = within(shipped).getByRole("table", { name: "Shipped (KPI 1) daily values" });
  expect(within(table).getByRole("row", { name: "2024-10-04 0" })).toBeInTheDocument();
  expect(within(table).getByRole("row", { name: "2024-10-05 No value" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Spend" })).toHaveTextContent("$12.50");
  expect(screen.getByRole("region", { name: "Spend" })).toHaveTextContent("Target: At most $20.00");
  expect(screen.getByRole("region", { name: "Latency" })).toHaveTextContent("1.5 hours");
  expect(screen.getByRole("region", { name: "Latency" })).toHaveTextContent("Sample size: 4");
  expect(screen.getByRole("region", { name: "Shipped (KPI 4)" })).toHaveTextContent("Target met");
  expect(screen.getByText("Spend may miss usage.")).toBeInTheDocument();
  expect(screen.getByText("additional collection limit")).toBeInTheDocument();
  expect(screen.getByText("Merged PRs come from saved records.")).toBeInTheDocument();
  expect(screen.getByText("PRs without a recorded merge date are excluded.")).toBeInTheDocument();
  await act(async () => {});
  expect(requests).toEqual([`${PATH}?days=7`]);
  data.kpis[0].value = 21;
  data.kpis[0].by_day[0].value = 3;
  fireEvent.click(screen.getByRole("button", { name: "Refresh values" }));
  await waitFor(() =>
    expect(screen.getByRole("region", { name: "Shipped (KPI 1)" })).toHaveTextContent("21"),
  );
  const refreshed = screen.getByRole("region", { name: "Shipped (KPI 1)" });
  expect(refreshed.querySelector("details")).toHaveAttribute("open");
  expect(
    within(refreshed).getByRole("table", { name: "Shipped (KPI 1) daily values" }),
  ).toHaveTextContent("2024-10-043");
  expect(screen.getByRole("region", { name: "Shipped (KPI 4)" })).toHaveTextContent("Target met");
});

it("keeps unavailable and unmeasured metrics distinct from zero and reports partial sources", async () => {
  const data = values([
    metric({ name: "Zero", value: 0, target: null, status: "no_data", by_day: [], trend: null }),
    metric({
      name: "PRs",
      metric: "merged_prs",
      value: null,
      status: "unavailable",
      unavailable_reason: "The merged PR snapshot changed while it was being read.",
      by_day: [],
      trend: null,
    }),
    metric({
      name: "Quality",
      metric: "none",
      value: null,
      target: null,
      status: "not_measured",
      not_measured_reason: "Requires a customer survey.",
      by_day: [],
      trend: null,
    }),
  ]);
  setup(() => [
    200,
    { ...data, partial: true, skipped: 1, skipped_by_source: { ticket_history: 1 } },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  const prs = await screen.findByRole("region", { name: "PRs" });
  expect(prs).toHaveTextContent("No value");
  expect(prs).toHaveTextContent("Unavailable");
  expect(prs).toHaveTextContent("snapshot changed");
  expect(within(prs).queryByText("0", { exact: true })).toBeNull();
  const zero = screen.getByRole("region", { name: "Zero" });
  expect(within(zero).getByText("0", { exact: true })).toBeInTheDocument();
  expect(zero).not.toHaveTextContent("No value");
  expect(screen.getByRole("region", { name: "Quality" })).toHaveTextContent("Not measured");
  expect(screen.getByRole("region", { name: "Quality" })).toHaveTextContent(
    "Requires a customer survey",
  );
  expect(screen.getByText(/Some source records could not be read/)).toBeInTheDocument();
});

it("loads a different window without presenting the old window as its result", async () => {
  let finish: (reply: Reply) => void = () => {};
  const pending = new Promise<Reply>((resolve) => {
    finish = resolve;
  });
  const { requests } = setup((url) =>
    url.searchParams.get("days") === "30" ? pending : [200, values()],
  );
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  await screen.findByRole("region", { name: "Shipped" });
  fireEvent.change(screen.getByLabelText("Window"), { target: { value: "30" } });
  expect(await screen.findByText("Loading KPI values…")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  await act(async () => {
    finish([200, { ...values([metric({ value: 35, status: "met" })]), first_day: 19977 }]);
  });
  expect(await screen.findByRole("region", { name: "Shipped" })).toHaveTextContent("35");
  expect(requests).toEqual([`${PATH}?days=7`, `${PATH}?days=30`]);
});

it("distinguishes unreadable definitions from a genuinely empty project", async () => {
  let readable = false;
  setup(() => [
    200,
    {
      ...values([]),
      revision: readable ? 2 : null,
      readable,
      unreadable_reason: readable ? null : "unsupported_head",
    },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Saved KPI definitions cannot be read",
  );
  expect(screen.queryByText("No KPI values returned for this project.")).toBeNull();
  expect(screen.queryByText("Values are approximate.")).toBeNull();
  readable = true;
  fireEvent.click(screen.getByRole("button", { name: "Refresh values" }));
  expect(await screen.findByText("No KPI values returned for this project.")).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([401, 403, 404])(
  "hides cached values and the trigger after a %i refusal",
  async (status) => {
    let failed = true;
    let finishOlder: (reply: Reply) => void = () => {};
    const older = new Promise<Reply>((resolve) => {
      finishOlder = resolve;
    });
    let olderSignal: AbortSignal | null | undefined;
    const { client, requests, unmount, mount } = setup((url, signal) => {
      if (failed && url.searchParams.get("days") === "7" && !olderSignal) {
        olderSignal = signal;
        return older;
      }
      return failed ? [status, { error: { message: "Unavailable" } }] : [200, values()];
    }, values());
    fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
    await screen.findByRole("region", { name: "Shipped" });
    let olderRead = Promise.resolve();
    act(() => {
      olderRead = client.invalidateQueries({
        queryKey: factoryKeys.kpiValues(PROJECT, 7),
        exact: true,
      });
    });
    await waitFor(() => expect(olderSignal).toBeDefined());
    const retained = new QueryObserver(client, {
      queryKey: factoryKeys.kpiValues(PROJECT, 7),
      enabled: false,
    });
    const release = retained.subscribe(() => {});
    try {
      fireEvent.change(screen.getByLabelText("Window"), { target: { value: "30" } });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(olderSignal?.aborted).toBe(true);
    } finally {
      release();
    }
    await act(async () => {
      finishOlder([200, values([metric({ name: "Late value" })])]);
      await olderRead;
    });
    expect(screen.queryByRole("button", { name: "KPI values · Beta" })).toBeNull();
    expect(screen.queryByText("Shipped")).toBeNull();
    expect(screen.queryByText("Late value")).toBeNull();
    unmount();
    mount();
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "KPI values · Beta" })).toBeNull();
    expect(screen.queryByText("Shipped")).toBeNull();
    expect(requests).toEqual([`${PATH}?days=7`, `${PATH}?days=30`]);
    failed = false;
    await act(async () => {
      await client.fetchQuery({ queryKey: factoryKeys.kpiValues(PROJECT, 7), staleTime: 0 });
    });
    fireEvent.click(await screen.findByRole("button", { name: "KPI values · Beta" }));
    expect(await screen.findByRole("region", { name: "Shipped" })).toBeInTheDocument();
  },
);

it("shows a lifetime-history refusal distinctly and hides cached metrics", async () => {
  let failed = true;
  let transient = false;
  let finishOlder: (reply: Reply) => void = () => {};
  const older = new Promise<Reply>((resolve) => {
    finishOlder = resolve;
  });
  let olderSignal: AbortSignal | null | undefined;
  const { client, unmount, mount } = setup((url, signal) => {
    if (failed && url.searchParams.get("days") === "7" && !olderSignal) {
      olderSignal = signal;
      return older;
    }
    if (transient) return [503, { error: { message: "Retry later" } }];
    return failed
      ? [
          409,
          {
            error: {
              code: "kpi_history_limit",
              message: "Project history exceeds the KPI lifetime event budget",
            },
          },
        ]
      : [200, values([metric({ name: "Recovered" })])];
  }, values());
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  await screen.findByRole("region", { name: "Shipped" });
  let olderRead = Promise.resolve();
  act(() => {
    olderRead = client.invalidateQueries({
      queryKey: factoryKeys.kpiValues(PROJECT, 7),
      exact: true,
    });
  });
  await waitFor(() => expect(olderSignal).toBeDefined());
  const retained = new QueryObserver(client, {
    queryKey: factoryKeys.kpiValues(PROJECT, 7),
    enabled: false,
  });
  const release = retained.subscribe(() => {});
  try {
    fireEvent.change(screen.getByLabelText("Window"), { target: { value: "30" } });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "history is too large to calculate KPI values yet",
    );
    expect(olderSignal?.aborted).toBe(true);
  } finally {
    release();
  }
  expect(screen.getByRole("alert")).toHaveTextContent("a shorter window will not resolve it");
  await act(async () => {
    finishOlder([200, values([metric({ name: "Late value" })])]);
    await olderRead;
  });
  expect(screen.getByRole("alert")).toHaveTextContent("a shorter window will not resolve it");
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Late value" })).toBeNull();
  expect(screen.queryByText("No KPI values returned for this project.")).toBeNull();
  fireEvent.change(screen.getByLabelText("Window"), { target: { value: "7" } });
  expect(screen.getByRole("alert")).toHaveTextContent("a shorter window will not resolve it");
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  await waitFor(() => expect(screen.getByRole("button", { name: "Refresh values" })).toBeEnabled());
  transient = true;
  unmount();
  mount();
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "a shorter window will not resolve it",
  );
  await waitFor(() =>
    expect(client.getQueryState(factoryKeys.kpiValues(PROJECT, 7))?.error).toMatchObject({
      status: 503,
    }),
  );
  expect(screen.getByRole("alert")).toHaveTextContent("a shorter window will not resolve it");
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Late value" })).toBeNull();
  transient = false;
  failed = false;
  fireEvent.click(screen.getByRole("button", { name: "Refresh values" }));
  expect(await screen.findByRole("region", { name: "Recovered" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([false, true])("recovers from a transient failure (cached values: %s)", async (cached) => {
  let failed = true;
  const { client } = setup(
    () =>
      failed
        ? [503, { error: { message: "Retry later" } }]
        : [200, { ...values([metric({ name: "Recovered" })]), approximation_reasons: [] }],
    cached ? values() : undefined,
  );
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  await act(async () => {
    await client.invalidateQueries({ queryKey: factoryKeys.kpiValues(PROJECT, 7), exact: true });
  });
  expect(await screen.findByRole("alert")).toHaveTextContent(
    cached ? "Previously loaded values remain below" : "Try Refresh values again",
  );
  if (cached) expect(screen.getByRole("region", { name: "Shipped" })).toBeInTheDocument();
  else expect(screen.queryByRole("region")).toBeNull();
  failed = false;
  fireEvent.click(screen.getByRole("button", { name: "Refresh values" }));
  expect(await screen.findByRole("region", { name: "Recovered" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  expect(screen.queryByText("Spend may miss usage.")).toBeNull();
  expect(screen.queryByText("Merged PRs come from saved records.")).toBeNull();
});

it("leaves a role's own read running when the project's values are refused", async () => {
  let finishRole: (reply: Reply) => void = () => {};
  const roleReply = new Promise<Reply>((resolve) => {
    finishRole = resolve;
  });
  let roleSignal: AbortSignal | null | undefined;
  const { client } = setup((url, signal) => {
    if (url.searchParams.get("identity_id") === "role-1") {
      roleSignal = signal;
      return roleReply;
    }
    return [403, { error: { message: "No access" } }];
  });
  let roleRead: Promise<FactoryKpiValues> = Promise.resolve(values());
  act(() => {
    roleRead = client.fetchQuery({
      queryKey: factoryKeys.kpiValues(PROJECT, 7, "role-1"),
      queryFn: ({ signal }) => getFactoryKpiValues(PROJECT, 7, signal, "role-1"),
    });
  });
  await waitFor(() => expect(roleSignal).toBeDefined());

  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  await waitFor(() =>
    expect(client.getQueryData(factoryKeys.kpiValuesRefusal(PROJECT))).toBe("denied"),
  );
  expect(roleSignal?.aborted).toBe(false);
  await act(async () => {
    finishRole([200, values([metric({ name: "Role value" })])]);
    await roleRead;
  });
  expect(
    client.getQueryData<FactoryKpiValues>(factoryKeys.kpiValues(PROJECT, 7, "role-1"))?.kpis[0]
      .name,
  ).toBe("Role value");
});

it("keeps a role's refusal to that role, so the project's KPIs still show", async () => {
  const { client } = setup((url) =>
    url.searchParams.has("identity_id")
      ? [403, { error: { message: "No access" } }]
      : [200, values()],
  );
  render(
    <QueryClientProvider client={client}>
      <FactoryRoleKpiValues projectId={PROJECT} identityId="role-1" />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("This role's KPIs are unavailable.")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  expect(await screen.findByRole("region", { name: "Shipped" })).toBeInTheDocument();
  expect(client.getQueryData(factoryKeys.kpiValuesRefusal(PROJECT))).not.toBe("denied");
});

it("retries a role's read after a transient failure", async () => {
  let failures = 1;
  const { client } = setup((url) => {
    if (!url.searchParams.has("identity_id")) return [200, values()];
    if (failures > 0) {
      failures -= 1;
      return [503, { error: { message: "Try later" } }];
    }
    return [200, roleValues([metric({ name: "Role value" })])];
  });
  render(
    <QueryClientProvider client={client}>
      <FactoryRoleKpiValues projectId={PROJECT} identityId="role-1" />
    </QueryClientProvider>,
  );
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not load this role's KPI values.",
  );
  fireEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("region", { name: "Role value" })).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([
  ["without a role scope", {}],
  ["with a null role scope", { role_scope: null }],
])("shows no project values as a role's when the server answers %s", async (_case, scope) => {
  // An older server ignores identity_id and sends the project's own KPIs back.
  const { client } = setup(() => [200, { ...values(), ...scope }]);
  render(
    <QueryClientProvider client={client}>
      <FactoryRoleKpiValues projectId={PROJECT} identityId="role-1" />
    </QueryClientProvider>,
  );
  expect(await screen.findByText("This server can't show a role's own KPIs.")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Shipped" })).toBeNull();
  // The project's own values still show in the Summary.
  fireEvent.click(screen.getByRole("button", { name: "KPI values · Beta" }));
  expect(await screen.findByRole("region", { name: "Shipped" })).toBeInTheDocument();
  expect(client.getQueryData(factoryKeys.kpiValuesRefusal(PROJECT))).toBeNull();
});

it("keeps only the caveats that bear on a role's measures, and its partial-read notice", async () => {
  renderRole(() => [
    200,
    {
      ...roleValues([metric({ name: "Merged work", metric: "merged_prs" })]),
      partial: true,
      approximation_reasons: ["lossy_spend_collection", "cached_pr_snapshot", "a_new_reason"],
    },
  ]);
  await screen.findByRole("region", { name: "Merged work" });
  expect(screen.getByRole("status")).toHaveTextContent("Values may be incomplete.");
  expect(
    screen.getByText(
      "Counts work by the role’s current assignees; past ownership isn’t reconstructed.",
    ),
  ).toBeInTheDocument();
  expect(screen.getByText("Merged PRs come from saved records.")).toBeInTheDocument();
  expect(screen.queryByText("Spend may miss usage.")).toBeNull();
  // A reason this client doesn't know may still apply, so it's shown.
  expect(screen.getByText("a new reason")).toBeInTheDocument();
});

it("tells apart a role's KPIs that share a name", async () => {
  renderRole(() => [
    200,
    roleValues([
      metric({ name: "Shipped", value: 1 }),
      metric({ name: "Shipped", value: 2 }),
      metric({ name: "Reviewed", metric: "tickets_reviewed" }),
    ]),
  ]);
  expect(await screen.findByRole("region", { name: "Shipped (KPI 1)" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Shipped (KPI 2)" })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: "Reviewed" })).toBeInTheDocument();
});

it.each([
  { partial: true, shown: "No readable KPIs for this role.", hidden: "No KPIs for this role yet." },
  {
    partial: false,
    shown: "No KPIs for this role yet.",
    hidden: "No readable KPIs for this role.",
  },
])("says what an empty role read means (partial: $partial)", async ({ partial, shown, hidden }) => {
  renderRole(() => [200, { ...roleValues([]), partial }]);
  expect(await screen.findByText(shown)).toBeInTheDocument();
  expect(screen.queryByText(hidden)).toBeNull();
  // Only a partial read says values may be incomplete; neither is an error.
  if (partial) expect(screen.getByRole("status")).toHaveTextContent("Values may be incomplete.");
  else expect(screen.queryByText(/Values may be incomplete/)).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("says when a role's saved definitions can't be read", async () => {
  renderRole(() => [200, { ...roleValues([]), readable: false }]);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Saved KPI definitions cannot be read.",
  );
  expect(screen.queryByText("No KPIs for this role yet.")).toBeNull();
});

it("says when the project's history is too large for a role's values", async () => {
  const client = renderRole(() => [
    409,
    { error: { code: "kpi_history_limit", message: "Project history exceeds the budget" } },
  ]);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "This project's history is too large to calculate KPI values yet.",
  );
  // The role's refusal isn't the project's.
  expect(client.getQueryData(factoryKeys.kpiValuesRefusal(PROJECT))).toBeNull();
});
