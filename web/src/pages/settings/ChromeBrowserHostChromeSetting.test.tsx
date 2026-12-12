// Guards Settings' "Run a Chrome browser on this host" switch through the real hosts query and
// API clients, against a table of server answers.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as ReconnectBackoffModule from "@/lib/reconnectBackoff";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";
import { type SettingsRoute, settingsRouteTable } from "@/test/settingsPageRoutes";
import { ChromeBrowserSettingsGroup } from "./ChromeBrowserSettingsGroup";
import * as hostChromeApi from "./chromeBrowserHostChromeApi";

// The real backoff, watched: a retry is scheduled exactly when this is asked for a delay.
vi.mock("@/lib/reconnectBackoff", async (importOriginal) => {
  const actual = await importOriginal<typeof ReconnectBackoffModule>();
  return { ...actual, nextReconnectDelay: vi.fn(actual.nextReconnectDelay) };
});

const SWITCH = { name: "Run a Chrome browser on this host" };

function host(hostId: string, name: string, fields: Record<string, unknown> = {}) {
  return { host_id: hostId, name, owner: "owner@example.com", status: "online", ...fields };
}

const hostsRoute = (hosts: unknown[]): SettingsRoute => ({ url: "/v1/hosts", body: { hosts } });

/** The host_chrome route's answer; off and set by nothing unless *fields* say otherwise. */
function hostChromeRoute(
  hostId: string,
  fields: Record<string, unknown> = {},
  extra: Partial<SettingsRoute> = {},
): SettingsRoute {
  return {
    url: `/v1/hosts/${hostId}/chrome_browser/host_chrome`,
    body: {
      status: "ok",
      enabled: false,
      saved: false,
      requested_by_flag: false,
      external: false,
      ...fields,
    },
    ...extra,
  };
}

const profileSetupRoute = (hostId: string): SettingsRoute => ({
  url: `/v1/hosts/${hostId}/chrome_browser/profile_setup`,
  body: { status: "ok", deployment: null, saved: null, environment: null },
});

/** The page against *routes*; each PUT's JSON body is recorded in `sent`. */
function renderGroup(routes: SettingsRoute[], path = "/settings/general") {
  const table = settingsRouteTable(routes);
  const sent: unknown[] = [];
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") sent.push(JSON.parse(String(init.body)));
    return table.fetch(input, init);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <ChromeBrowserSettingsGroup />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { table, sent, client };
}

const row = () =>
  within(document.querySelector<HTMLElement>('[data-settings-item="chrome-browser-host-chrome"]')!);

/** Has the hosts list report host h1 as *status*, and waits for the page to show it. */
async function reportHost(
  table: ReturnType<typeof settingsRouteTable>,
  client: QueryClient,
  status: "online" | "offline",
) {
  table.set(hostsRoute([host("h1", "laptop", { status })]));
  await act(() => client.invalidateQueries({ queryKey: ["hosts"] }));
  // The hosts query tells the page on a later tick; the group's offline notice shows when.
  await waitFor(() =>
    expect(screen.queryByText(/This host went offline/) !== null).toBe(status === "offline"),
  );
}

/** Takes host h1 offline and back, as the hosts list reports it after a reconnect. */
async function reconnectHost(table: ReturnType<typeof settingsRouteTable>, client: QueryClient) {
  await reportHost(table, client, "offline");
  await reportHost(table, client, "online");
}

beforeEach(() => {
  vi.spyOn(hostChromeApi, "getHostChrome");
  // Reset, not just cleared: a test that overrides the delay mustn't leak it into the next.
  vi.mocked(nextReconnectDelay).mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("Run a Chrome browser on this host", () => {
  it("turns the picked host's Chrome on and off, as the host reports it", async () => {
    const { table, sent } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1"),
      hostChromeRoute("h1", { enabled: true, saved: true }, { method: "PUT" }),
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();

    const toggle = await screen.findByRole("switch", SWITCH);
    expect(toggle).not.toBeChecked();
    await user.click(toggle);
    expect(sent).toEqual([{ enabled: true }]);
    expect(toggle).toBeChecked();
    expect(row().getByRole("status")).toHaveTextContent(
      "Sessions started from now on get this host's Chrome browser",
    );

    table.set(hostChromeRoute("h1", {}, { method: "PUT" }));
    await user.click(toggle);
    expect(sent).toEqual([{ enabled: true }, { enabled: false }]);
    expect(toggle).not.toBeChecked();
    expect(row().getByRole("status")).toHaveTextContent("The host stopped its Chrome");
  });

  it("keeps the host's state and says why when the host refuses", async () => {
    renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1", { enabled: true, saved: true }),
      hostChromeRoute(
        "h1",
        { status: "busy", enabled: true, saved: true, error: "A sign-in copy is running." },
        { method: "PUT", status: 409 },
      ),
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();

    const toggle = await screen.findByRole("switch", SWITCH);
    expect(toggle).toBeChecked();
    await user.click(toggle);
    expect(toggle).toBeChecked();
    expect(row().getByRole("alert")).toHaveTextContent("A sign-in copy is running.");
  });

  it("shows a save the host couldn't keep, and keeps the switch when the host never answered", async () => {
    const { table } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1"),
      hostChromeRoute(
        "h1",
        {
          status: "failed",
          enabled: true,
          error: "The Chrome browser changed, but it won't last a restart.",
        },
        { method: "PUT", status: 502 },
      ),
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();

    const toggle = await screen.findByRole("switch", SWITCH);
    await user.click(toggle);
    // The host did turn Chrome on; only its config.yaml write failed.
    expect(toggle).toBeChecked();
    expect(row().getByRole("alert")).toHaveTextContent("won't last a restart");

    table.set({
      method: "PUT",
      url: "/v1/hosts/h1/chrome_browser/host_chrome",
      status: 504,
      body: { detail: "host did not change the host's Chrome browser within 30s" },
    });
    await user.click(toggle);
    // No answer, so the switch keeps the host's last known state.
    expect(toggle).toBeChecked();
    expect(row().getByRole("alert")).toHaveTextContent("within 30s");
  });

  it("explains a host started with the flag, and one that uses the user's own Chrome", async () => {
    renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1", { requested_by_flag: true, external: true }),
      profileSetupRoute("h1"),
    ]);

    expect(await screen.findByRole("switch", SWITCH)).toBeDisabled();
    expect(row().getByText(/OMNIGENT_CHROME_BROWSER_CDP_URL names/)).toBeInTheDocument();
    expect(row().getByText(/started with --chrome-browser/)).toBeInTheDocument();
  });

  it("offers no switch on a host or server too old to turn its Chrome on here", async () => {
    const { table, client } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1", { status: "not_supported", error: "Update it." }, { status: 409 }),
      profileSetupRoute("h1"),
    ]);
    expect(await row().findByRole("alert")).toHaveTextContent("host's Omnigent is too old");
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();

    // A server without the route answers FastAPI's bare 404; read again after a reconnect.
    table.set({
      url: "/v1/hosts/h1/chrome_browser/host_chrome",
      status: 404,
      body: { detail: "Not Found" },
    });
    await reconnectHost(table, client);
    await waitFor(() =>
      expect(row().getByRole("alert")).toHaveTextContent("This server is too old"),
    );
  });

  it("says a host is offline instead of loading, and reads it once it's back", async () => {
    const { table, client } = renderGroup(
      [
        hostsRoute([host("h1", "laptop", { status: "offline" })]),
        hostChromeRoute("h1"),
        profileSetupRoute("h1"),
      ],
      "/settings/general?host=h1",
    );
    expect(await row().findByText(/This host is offline/)).toBeInTheDocument();
    expect(table.answered()).not.toContain("GET /v1/hosts/h1/chrome_browser/host_chrome");

    table.set(hostsRoute([host("h1", "laptop")]));
    await act(() => client.invalidateQueries({ queryKey: ["hosts"] }));
    expect(await screen.findByRole("switch", SWITCH)).toBeEnabled();
  });

  it("reads the host again when it comes back online after a failed read", async () => {
    const { table, client } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute(
        "h1",
        { status: "offline", error: "This host isn't connected to this server." },
        { status: 409 },
      ),
      profileSetupRoute("h1"),
    ]);
    expect(await row().findByRole("alert")).toHaveTextContent("isn't connected");

    table.set(hostChromeRoute("h1"));
    await reconnectHost(table, client);

    expect(await screen.findByRole("switch", SWITCH)).toBeEnabled();
    expect(row().queryByRole("alert")).not.toBeInTheDocument();
  });

  it("retries a failed read with backoff while the host stays online", async () => {
    const { table } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      {
        url: "/v1/hosts/h1/chrome_browser/host_chrome",
        status: 504,
        body: { detail: "host did not read the host's Chrome browser within 15s" },
      },
      profileSetupRoute("h1"),
    ]);
    expect(await row().findByRole("alert")).toHaveTextContent("within 15s");

    // No reconnect: the retry alone brings the switch back once the host answers.
    table.set(hostChromeRoute("h1", { enabled: true, saved: true }));
    const toggle = await screen.findByRole("switch", SWITCH, { timeout: 5000 });
    expect(toggle).toBeChecked();
    expect(row().queryByRole("alert")).not.toBeInTheDocument();
    expect(
      table
        .answered()
        .filter((request) => request === "GET /v1/hosts/h1/chrome_browser/host_chrome").length,
    ).toBeGreaterThanOrEqual(2);
  });

  it.each([
    [
      "the feature turned off on the server",
      { error: { code: "not_found", message: "The Chrome browser is turned off on this server." } },
      "turned off on this server",
    ],
    ["an unknown host", { detail: "host not found" }, "host not found"],
  ])("doesn't retry or offer Try again for %s", async (_case, body, shown) => {
    renderGroup([
      hostsRoute([host("h1", "laptop")]),
      { url: "/v1/hosts/h1/chrome_browser/host_chrome", status: 404, body },
      profileSetupRoute("h1"),
    ]);

    expect(await row().findByRole("alert")).toHaveTextContent(shown);
    expect(nextReconnectDelay).not.toHaveBeenCalled();
    expect(row().queryByRole("button", { name: /Try reading/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  });

  it("stops retrying a failing read after six retries", async () => {
    // No waiting between retries, so all of them run now.
    vi.mocked(nextReconnectDelay).mockReturnValue(0);
    const { table } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      {
        url: "/v1/hosts/h1/chrome_browser/host_chrome",
        status: 504,
        body: { detail: "host did not read the host's Chrome browser within 15s" },
      },
      profileSetupRoute("h1"),
    ]);
    const reads = () =>
      table
        .answered()
        .filter((request) => request === "GET /v1/hosts/h1/chrome_browser/host_chrome").length;

    await waitFor(() => expect(reads()).toBe(7));
    // Once the last read's answer is in, a retry would be due at once (the delay is 0): let
    // timers and the network run, then the seventh read is still the last.
    await act(async () => {
      await vi.mocked(hostChromeApi.getHostChrome).mock.results.at(-1)?.value;
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    await waitFor(() => expect(table.inFlight()).toEqual([]));
    expect(reads()).toBe(7);
    expect(nextReconnectDelay).toHaveBeenCalledTimes(6);
    expect(
      row().getByRole("button", { name: "Try reading this host's Chrome browser again" }),
    ).toBeInTheDocument();
  });

  it("offers Try again for a read that may pass, which reads afresh", async () => {
    const { table } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      {
        url: "/v1/hosts/h1/chrome_browser/host_chrome",
        status: 504,
        body: { detail: "host did not read the host's Chrome browser within 15s" },
      },
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();
    const tryAgain = await row().findByRole("button", {
      name: "Try reading this host's Chrome browser again",
    });
    expect(nextReconnectDelay).toHaveBeenCalled();

    table.set(hostChromeRoute("h1", { enabled: true, saved: true }));
    await user.click(tryAgain);
    expect(await screen.findByRole("switch", SWITCH)).toBeChecked();
    expect(row().queryByRole("alert")).not.toBeInTheDocument();
    expect(row().queryByRole("button", { name: /Try reading/ })).not.toBeInTheDocument();
  });

  it("keeps a change's answer over a retry that started while the change was in flight", async () => {
    const { table, client } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1", { enabled: true, saved: true }),
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();
    const toggle = await screen.findByRole("switch", SWITCH);

    // A reconnect read fails, so a retry is scheduled.
    table.set({
      url: "/v1/hosts/h1/chrome_browser/host_chrome",
      status: 504,
      body: { detail: "host did not read the host's Chrome browser within 15s" },
    });
    await reconnectHost(table, client);
    await row().findByRole("alert");

    // The change is held; the retry starts meanwhile, and is held too, still saying "on".
    let releaseChange: () => void = () => {};
    let releaseRetry: () => void = () => {};
    table.set(
      hostChromeRoute(
        "h1",
        {},
        {
          method: "PUT",
          hold: new Promise<void>((resolve) => {
            releaseChange = resolve;
          }),
        },
      ),
    );
    table.set(
      hostChromeRoute(
        "h1",
        { enabled: true, saved: true },
        {
          hold: new Promise<void>((resolve) => {
            releaseRetry = resolve;
          }),
        },
      ),
    );
    await user.click(toggle);
    await waitFor(() =>
      expect(table.inFlight()).toEqual(
        expect.arrayContaining([
          "PUT /v1/hosts/h1/chrome_browser/host_chrome",
          "GET /v1/hosts/h1/chrome_browser/host_chrome",
        ]),
      ),
    );

    releaseChange();
    await waitFor(() => expect(toggle).not.toBeChecked());
    const lateRead = vi.mocked(hostChromeApi.getHostChrome).mock.results.at(-1)?.value;
    await act(async () => {
      releaseRetry();
      await lateRead;
    });
    expect(toggle).not.toBeChecked();
    expect(row().getByRole("status")).toHaveTextContent("The host stopped its Chrome");
    expect(row().queryByRole("alert")).not.toBeInTheDocument();
  });

  it("keeps a change's answer over a read the host sent before it", async () => {
    const { table, client } = renderGroup([
      hostsRoute([host("h1", "laptop")]),
      hostChromeRoute("h1", { enabled: true, saved: true }),
      hostChromeRoute("h1", {}, { method: "PUT" }),
      profileSetupRoute("h1"),
    ]);
    const user = userEvent.setup();
    const toggle = await screen.findByRole("switch", SWITCH);
    expect(toggle).toBeChecked();

    // The host drops and comes back; its new read is held, and still says "on".
    let releaseRead: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      releaseRead = resolve;
    });
    table.set(hostChromeRoute("h1", { enabled: true, saved: true }, { hold: held }));
    await reconnectHost(table, client);
    await waitFor(() =>
      expect(table.inFlight()).toContain("GET /v1/hosts/h1/chrome_browser/host_chrome"),
    );

    await user.click(toggle);
    expect(toggle).not.toBeChecked();
    // Let the held read finish all the way through the client before checking.
    const lateRead = vi.mocked(hostChromeApi.getHostChrome).mock.results.at(-1)?.value;
    await act(async () => {
      releaseRead();
      await lateRead;
    });
    expect(toggle).not.toBeChecked();
    expect(row().getByRole("status")).toHaveTextContent("The host stopped its Chrome");
  });

  it("picks the host a Chrome browser tab's link names, a sandbox host too", async () => {
    const { table } = renderGroup(
      [
        hostsRoute([
          host("h1", "laptop"),
          host("h3", "sandbox-box", { sandbox_provider: "example" }),
        ]),
        hostChromeRoute("h1"),
        hostChromeRoute("h3", { enabled: true, saved: true }),
        profileSetupRoute("h1"),
        profileSetupRoute("h3"),
      ],
      "/settings/general?host=h3",
    );

    const toggle = await screen.findByRole("switch", SWITCH);
    await waitFor(() => expect(toggle).toBeChecked());
    expect(toggle).toBeEnabled();
    expect(screen.getByRole("combobox", { name: "Machine" })).toHaveTextContent("sandbox-box");
    expect(screen.queryByText(/This host went offline/)).not.toBeInTheDocument();

    // Changes go to the picked host, and follow a new pick under Machine.
    const user = userEvent.setup();
    table.set(hostChromeRoute("h3", {}, { method: "PUT" }));
    await user.click(toggle);
    expect(toggle).not.toBeChecked();
    await user.click(screen.getByRole("combobox", { name: "Machine" }));
    await user.click(await screen.findByRole("option", { name: "laptop" }));
    const laptopToggle = await screen.findByRole("switch", SWITCH);
    await waitFor(() => expect(laptopToggle).toBeEnabled());
    table.set(hostChromeRoute("h1", { enabled: true, saved: true }, { method: "PUT" }));
    await user.click(laptopToggle);
    expect(laptopToggle).toBeChecked();
    expect(table.answered().filter((request) => request.startsWith("PUT "))).toEqual([
      "PUT /v1/hosts/h3/chrome_browser/host_chrome",
      "PUT /v1/hosts/h1/chrome_browser/host_chrome",
    ]);
  });
});
