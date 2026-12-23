// Guards the Main setup page: it opens an existing Main session, starts a new one as New
// session would, and recovers when naming it is refused or fails.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useHostFilesystem } from "@/hooks/useHostFilesystem";
import { type Host, useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { useSandboxModelOptions } from "@/hooks/useSandboxModelOptions";
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import type * as RoutingModule from "@/lib/routing";
import { createSession } from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { testAgent } from "@/test/agentFixtures";
import { toast } from "sonner";

import { useMainSessionLink } from "@/shell/useMainSessionLink";

import { MainSessionPage } from "./MainSessionPage";

vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn(), useHostModelOptions: vi.fn() }));
vi.mock("@/hooks/useAvailableAgents", () => ({ useAvailableAgents: vi.fn() }));
vi.mock("@/hooks/useHostFilesystem", () => ({ useHostFilesystem: vi.fn() }));
vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  createSession: vi.fn(),
}));
const navigate = vi.fn();
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => navigate };
});

const CLAUDE_CODE = testAgent("ag_claude_native", "claude-native-ui", {
  display_name: "Claude Code",
  harness: "claude-native",
});
const CODEX = testAgent("ag_codex_native", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});

/** The server's side of `/v1/main-session` and session archiving. */
interface Server {
  mainSessionId: string | null;
  /** Answers each `GET /v1/main-session`, in order; then it reads `mainSessionId`. */
  getAnswers: (Response | Promise<Response>)[];
  /** Answers each `PUT /v1/main-session`, in order; then it accepts. */
  putAnswers: Response[];
  puts: string[];
  archived: string[];
  /** Whether archiving a session fails. */
  archiveFails?: boolean;
}

function serve(server: Server) {
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = String(input);
    if (url.endsWith("/v1/main-session")) {
      if (init?.method !== "PUT") {
        return server.getAnswers.shift() ?? Response.json({ session_id: server.mainSessionId });
      }
      const sessionId = JSON.parse(String(init.body)).session_id as string;
      server.puts.push(sessionId);
      const answer = server.putAnswers.shift();
      if (answer) return answer;
      server.mainSessionId = sessionId;
      return Response.json({ session_id: sessionId });
    }
    if (init?.method === "PATCH" && url.includes("/v1/sessions/")) {
      if (server.archiveFails) return Response.json({}, { status: 500 });
      if (JSON.parse(String(init.body)).archived === true) {
        server.archived.push(decodeURIComponent(url.split("/v1/sessions/")[1]!));
      }
      return Response.json({ id: "conv_new", updated_at: 1 });
    }
    return Response.json({ data: [] });
  });
}

function newServer(overrides: Partial<Server> = {}): Server {
  const server = {
    mainSessionId: null,
    getAnswers: [],
    putAnswers: [],
    puts: [],
    archived: [],
    ...overrides,
  };
  serve(server);
  return server;
}

function renderPage(
  client = new QueryClient({ defaultOptions: { queries: { retry: false, retryDelay: 1 } } }),
  info: Partial<ServerInfo> = {},
) {
  const ui = () => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, ...info, features: { main_session: true } }}
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={["/main"]}>
            {/* The sidebar logo, which goes to this same page. */}
            <Link to="/main">Main logo</Link>
            <MainSessionPage />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  render(ui());
  return { client };
}

const startButton = () => screen.getByTestId("main-session-start");

describe("MainSessionPage", () => {
  beforeEach(() => {
    localStorage.clear();
    navigate.mockClear();
    vi.mocked(createSession).mockReset();
    vi.mocked(createSession).mockResolvedValue({ id: "conv_new" } as Awaited<
      ReturnType<typeof createSession>
    >);
    vi.mocked(useHosts).mockReturnValue({
      data: [{ host_id: "host_1", name: "laptop", owner: "you", status: "online" } as Host],
    } as ReturnType<typeof useHosts>);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [CODEX, CLAUDE_CODE],
    } as unknown as ReturnType<typeof useAvailableAgents>);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [],
      isLoading: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    vi.mocked(useHostFilesystem).mockReturnValue({
      data: undefined,
      isLoading: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
  });
  afterEach(() => {
    cleanup();
    vi.mocked(authenticatedFetch).mockReset();
  });

  it("opens the Main session the viewer has, but not a cached one it can't read again", async () => {
    const server = newServer({ mainSessionId: "conv_existing" });
    const { client } = renderPage();
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_existing", { replace: true }),
    );
    expect(screen.queryByTestId("main-session-setup")).toBeNull();

    // Back on the page later, the server can't be read: the cached session may be archived.
    cleanup();
    navigate.mockClear();
    server.getAnswers.push(...Array.from({ length: 4 }, () => Response.json({}, { status: 500 })));
    renderPage(client);

    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load your Main session");
    expect(navigate).not.toHaveBeenCalled();
  });

  it("reads Main again when the logo opens this page while it already shows setup", async () => {
    const server = newServer();
    renderPage();
    await screen.findByTestId("main-session-setup");

    // Another device made a Main session; the logo is clicked on this page.
    server.mainSessionId = "conv_elsewhere";
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_elsewhere", { replace: true }),
    );
    expect(createSession).not.toHaveBeenCalled();
  });

  it("doesn't open a Main session from a read that began before the visit", async () => {
    const server = newServer({ mainSessionId: "conv_archived" });
    // The sidebar's read is still on its way when the logo is clicked.
    let releaseSidebarRead: (response: Response) => void = () => {};
    server.getAnswers.push(
      new Promise((resolve) => {
        releaseSidebarRead = resolve;
      }),
    );
    function Logo() {
      const link = useMainSessionLink();
      return link ? <Link to={link.to}>Main logo</Link> : null;
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { main_session: true } }}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Logo />
              <Routes>
                <Route path="/main" element={<MainSessionPage />} />
                <Route path="*" element={null} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
    // Main is archived elsewhere, then the logo opens the Main page.
    server.mainSessionId = null;
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));
    expect(await screen.findByTestId("main-session-setup")).toBeInTheDocument();

    // The sidebar's older answer arrives last.
    await act(async () => releaseSidebarRead(Response.json({ session_id: "conv_archived" })));
    await act(async () => {});
    expect(screen.getByTestId("main-session-setup")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalledWith("/c/conv_archived", { replace: true });
  });

  it("keeps the visit's newer answer when the sidebar's older read finishes after it", async () => {
    const server = newServer();
    // The sidebar's read, which will say there's no Main session, is slow.
    let releaseSidebarRead: (response: Response) => void = () => {};
    server.getAnswers.push(
      new Promise((resolve) => {
        releaseSidebarRead = resolve;
      }),
    );
    function Logo() {
      const link = useMainSessionLink();
      return link ? <Link to={link.to}>Main logo</Link> : null;
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { main_session: true } }}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Logo />
              <Routes>
                <Route path="/main" element={<MainSessionPage />} />
                <Route path="*" element={null} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
    // Another device makes Main; the visit reads it and opens it.
    server.mainSessionId = "conv_elsewhere";
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_elsewhere", { replace: true }),
    );

    // The sidebar's older "none" arrives last.
    await act(async () => releaseSidebarRead(Response.json({ session_id: null })));
    await act(async () => {});
    const shared = client
      .getQueriesData<{ session_id: string | null }>({ queryKey: ["main-session"] })
      .filter(([key]) => !key.includes("visit"));
    expect(shared.map(([, state]) => state?.session_id)).toEqual(["conv_elsewhere"]);
  });

  it("keeps the visit's answer when the sidebar's older read finishes while the visit reads", async () => {
    const server = newServer();
    // The sidebar's read, which will say there's no Main session, is slow.
    let releaseSidebarRead: (response: Response) => void = () => {};
    server.getAnswers.push(
      new Promise((resolve) => {
        releaseSidebarRead = resolve;
      }),
    );
    // The visit's read is slow too, and answers after the sidebar's.
    let releaseVisitRead: (response: Response) => void = () => {};
    function Logo() {
      const link = useMainSessionLink();
      return link ? <Link to={link.to}>Main logo</Link> : null;
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { main_session: true } }}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Logo />
              <Routes>
                <Route path="/main" element={<MainSessionPage />} />
                <Route path="*" element={null} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
    server.getAnswers.push(
      new Promise((resolve) => {
        releaseVisitRead = resolve;
      }),
    );
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));

    // The sidebar's older "none" lands while the visit is still reading, then the visit's
    // answer (another device made Main meanwhile).
    await act(async () => releaseSidebarRead(Response.json({ session_id: null })));
    await act(async () => releaseVisitRead(Response.json({ session_id: "conv_elsewhere" })));
    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_elsewhere", { replace: true }),
    );
    const shared = client
      .getQueriesData<{ session_id: string | null }>({ queryKey: ["main-session"] })
      .filter(([key]) => !key.includes("visit"));
    expect(shared.map(([, state]) => state?.session_id)).toEqual(["conv_elsewhere"]);
  });

  it("opens New session when the visit's read reaches a server without Main", async () => {
    const server = newServer();
    function Logo() {
      const link = useMainSessionLink();
      return <Link to={link?.to ?? "/"}>{link ? "Main logo" : "New session logo"}</Link>;
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { main_session: true } }}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Logo />
              <Routes>
                <Route path="/main" element={<MainSessionPage />} />
                <Route path="*" element={null} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    // The sidebar's read reached a newer server.
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
    // From here, reads reach an older server.
    server.getAnswers.push(...Array.from({ length: 3 }, () => Response.json({}, { status: 404 })));
    fireEvent.click(await screen.findByRole("link", { name: "Main logo" }));

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/", { replace: true }));
    // The logo follows: it opens New session too.
    expect(await screen.findByRole("link", { name: "New session logo" })).toBeInTheDocument();
  });

  it("keeps a Main session just chosen when an older read of none finishes after", async () => {
    const server = newServer();
    const { client } = renderPage();
    await screen.findByTestId("main-session-setup");
    // The window regains focus and the page reads again; that read is slow to answer "none".
    let releaseRead: (response: Response) => void = () => {};
    server.getAnswers.push(
      new Promise((resolve) => {
        releaseRead = resolve;
      }),
    );
    void client.refetchQueries({ queryKey: ["main-session"], type: "active" });
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));

    fireEvent.click(startButton());
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
    await act(async () => releaseRead(Response.json({ session_id: null })));
    await act(async () => {});

    // The shared Main state, which the logo's badge reads, still names the new session.
    const shared = client
      .getQueriesData<{ session_id: string | null }>({ queryKey: ["main-session"] })
      .filter(([key]) => !key.includes("visit"));
    expect(shared.map(([, state]) => state?.session_id)).toEqual(["conv_new"]);
  });

  it("starts as New session would, with the agent and host it last used", async () => {
    const server = newServer();
    // The remembered host isn't the first one, which New session would pick by default.
    vi.mocked(useHosts).mockReturnValue({
      data: [
        { host_id: "host_1", name: "laptop", owner: "you", status: "online" } as Host,
        { host_id: "host_2", name: "devbox", owner: "you", status: "online" } as Host,
      ],
    } as ReturnType<typeof useHosts>);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/srv/app"], host_2: ["/srv/devbox"] }),
    );
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    localStorage.setItem("omnigent:last-agent-id", CODEX.id);
    renderPage();

    expect(await screen.findByTestId("main-session-agent")).toHaveTextContent("Codex");
    fireEvent.click(startButton());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
    const [agentId, , options] = vi.mocked(createSession).mock.calls[0]!;
    expect(agentId).toBe(CODEX.id);
    expect(options).toMatchObject({ title: "Main", hostId: "host_2", workspace: "/srv/devbox" });
    expect(options?.modelOverride).toBeUndefined();
    expect(server.mainSessionId).toBe("conv_new");
  });

  it("archives its session and opens the other one when another tab made Main first", async () => {
    const server = newServer();
    renderPage();
    const start = await screen.findByTestId("main-session-start");
    // Meanwhile another tab's session became Main.
    server.mainSessionId = "conv_other_tab";
    server.putAnswers.push(Response.json({}, { status: 409 }));
    fireEvent.click(start);

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_other_tab", { replace: true }),
    );
    expect(server.archived).toEqual(["conv_new"]);
    expect(navigate.mock.calls.map(([to]) => to)).not.toContain("/c/conv_new");
  });

  /** Makes the next create wait until the returned function releases it. */
  function holdCreate(): (session: { id: string }) => void {
    let release: (session: { id: string }) => void = () => {};
    vi.mocked(createSession).mockReturnValue(
      new Promise((resolve) => {
        release = resolve as typeof release;
      }),
    );
    return (session) => release(session);
  }

  it("can't start a second session when the logo is clicked while one is being created", async () => {
    const server = newServer();
    const releaseCreate = holdCreate();
    renderPage();
    fireEvent.click(await screen.findByTestId("main-session-start"));
    await waitFor(() => expect(createSession).toHaveBeenCalledOnce());

    // The logo opens this page again; its read says there's no Main session yet.
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
    expect(startButton()).toBeDisabled();
    fireEvent.click(startButton());

    releaseCreate({ id: "conv_new" });
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
    expect(createSession).toHaveBeenCalledOnce();
    expect(server.puts).toEqual(["conv_new"]);
  });

  it("keeps a Start's session to name when the logo's read reaches an older server meanwhile", async () => {
    // Naming the started session reaches an older server too.
    const server = newServer({ putAnswers: [Response.json({}, { status: 404 })] });
    const releaseCreate = holdCreate();
    renderPage();
    fireEvent.click(await screen.findByTestId("main-session-start"));
    await waitFor(() => expect(createSession).toHaveBeenCalledOnce());

    // The logo opens this page again, and that read reaches an older server.
    server.getAnswers.push(Response.json({}, { status: 404 }));
    fireEvent.click(screen.getByRole("link", { name: "Main logo" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
    releaseCreate({ id: "conv_new" });

    expect(await screen.findByRole("button", { name: "Try again" })).toBeEnabled();
    expect(navigate).not.toHaveBeenCalledWith("/", { replace: true });
    fireEvent.click(startButton());
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
    expect(createSession).toHaveBeenCalledOnce();
    expect(server.puts).toEqual(["conv_new", "conv_new"]);
  });

  it("names a session it finishes after the user left, without taking them there", async () => {
    const server = newServer();
    const releaseCreate = holdCreate();
    renderPage();
    fireEvent.click(await screen.findByTestId("main-session-start"));
    await waitFor(() => expect(createSession).toHaveBeenCalledOnce());
    // The user opens another conversation.
    cleanup();

    releaseCreate({ id: "conv_new" });

    await waitFor(() => expect(server.mainSessionId).toBe("conv_new"));
    expect(navigate).not.toHaveBeenCalledWith("/c/conv_new", { replace: true });
  });

  it("starts over when the session it started can no longer be Main", async () => {
    const server = newServer({
      putAnswers: [
        Response.json({}, { status: 404 }),
        Response.json(
          { error: { message: "Only your own open top-level session" } },
          { status: 400 },
        ),
      ],
    });
    renderPage();
    fireEvent.click(await screen.findByTestId("main-session-start"));
    await waitFor(() => expect(startButton()).toHaveTextContent("Try again"));
    // The started session was archived meanwhile, so naming it is refused.
    fireEvent.click(startButton());

    await waitFor(() => expect(startButton()).toHaveTextContent("Start Main"));
    expect(screen.getByTestId("main-session-error")).toHaveTextContent("Only your own");
    expect(server.puts).toEqual(["conv_new", "conv_new"]);
  });

  it("archives its session even when the page is gone before naming it loses", async () => {
    const server = newServer();
    const releaseCreate = holdCreate();
    renderPage();
    fireEvent.click(await screen.findByTestId("main-session-start"));
    await waitFor(() => expect(createSession).toHaveBeenCalledOnce());
    // Meanwhile another tab's session becomes Main, and the user leaves this page.
    server.mainSessionId = "conv_other_tab";
    server.putAnswers.push(Response.json({}, { status: 409 }));
    cleanup();

    releaseCreate({ id: "conv_new" });

    await waitFor(() => expect(server.archived).toEqual(["conv_new"]));
    expect(server.puts).toEqual(["conv_new"]);
  });

  it("says so when it can't archive its extra session, and still opens the other one", async () => {
    const toastError = vi.spyOn(toast, "error");
    const server = newServer({ archiveFails: true });
    renderPage();
    const start = await screen.findByTestId("main-session-start");
    server.mainSessionId = "conv_other_tab";
    server.putAnswers.push(Response.json({}, { status: 409 }));
    fireEvent.click(start);

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_other_tab", { replace: true }),
    );
    expect(toastError).toHaveBeenCalledWith(expect.stringContaining("Archive the extra"));
    toastError.mockRestore();
  });

  it("names the session it already started when trying again after a failed naming", async () => {
    // A request reached a server that doesn't know Main, after the session started.
    const server = newServer({ putAnswers: [Response.json({}, { status: 404 })] });
    renderPage();

    fireEvent.click(await screen.findByTestId("main-session-start"));
    expect(await screen.findByTestId("main-session-error")).toHaveTextContent(
      "couldn’t make it your Main session",
    );
    expect(startButton()).toHaveTextContent("Try again");
    fireEvent.click(startButton());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
    expect(createSession).toHaveBeenCalledOnce();
    expect(server.puts).toEqual(["conv_new", "conv_new"]);
    expect(server.archived).toEqual([]);
  });

  // A 404 is an answer; another failure is retried three times.
  it.each([
    ["reaches an older server", 404, 1],
    ["fails", 500, 4],
  ])(
    "keeps Try again for the started session when the read after naming %s",
    async (_name, status, reads) => {
      const server = newServer({ putAnswers: [Response.json({}, { status: 404 })] });
      renderPage();
      const start = await screen.findByTestId("main-session-start");
      // The read that follows the failed naming fails too.
      server.getAnswers.push(...Array.from({ length: reads }, () => Response.json({}, { status })));
      fireEvent.click(start);

      await waitFor(() => expect(startButton()).toHaveTextContent("Try again"));
      await waitFor(() => expect(server.getAnswers).toEqual([]));
      expect(screen.getByTestId("main-session-error")).toBeInTheDocument();
      expect(navigate).not.toHaveBeenCalledWith("/", { replace: true });
      fireEvent.click(startButton());

      await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_new", { replace: true }));
      expect(createSession).toHaveBeenCalledOnce();
      expect(server.puts).toEqual(["conv_new", "conv_new"]);
    },
  );

  it("shows why a start failed and keeps the setup open", async () => {
    const server = newServer();
    vi.mocked(createSession).mockRejectedValue(new Error("The host went offline"));
    renderPage();

    fireEvent.click(await screen.findByTestId("main-session-start"));

    expect(await screen.findByTestId("main-session-error")).toHaveTextContent(
      "The host went offline",
    );
    expect(server.puts).toEqual([]);
    expect(startButton()).toHaveTextContent("Start");
    expect(startButton()).toBeEnabled();
  });
});
