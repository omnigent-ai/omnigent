import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { PortForwardPanel } from "./PortForwardPanel";
import type { PortForwardState } from "@/lib/nativeBridge";

vi.mock("@/lib/fetchSessionHostId", () => ({
  fetchSessionHostId: vi.fn().mockResolvedValue("host-1"),
}));

const SESSION = "conv-1";
const FORWARD: PortForwardState = {
  id: "pf-1",
  sessionId: SESSION,
  hostId: "host-1",
  remotePort: 3000,
  localPort: 3000,
  status: "active",
  listening: false,
  error: "Nothing is listening on that port in this sandbox yet.",
  connections: 0,
  startedAt: 0,
};

function installBridge(
  forwards: PortForwardState[] = [FORWARD],
  trusted: { server_url: string; host_id: string }[] = [],
  discovered: number[] | null = [3000, 5173],
) {
  const bridge = {
    kind: "electron",
    browserOpenOrNavigate: vi.fn(),
    getDesktopFeatures: vi.fn().mockResolvedValue({ portForwarding: true }),
    getTrustedRemoteHosts: vi.fn().mockResolvedValue({
      ok: true,
      serverUrl: "https://server.example.com/",
      hosts: trusted,
    }),
    addTrustedRemoteHost: vi.fn().mockResolvedValue({
      ok: true,
      added: true,
      hosts: [{ server_url: "https://server.example.com/", host_id: "host-1" }],
    }),
    removeTrustedRemoteHost: vi.fn(),
    portForward: {
      start: vi.fn().mockImplementation(async (args: { remotePort: number }) => ({
        ok: true,
        forward: {
          ...FORWARD,
          id: "pf-2",
          remotePort: args.remotePort,
          localPort: args.remotePort,
        },
      })),
      stop: vi.fn().mockResolvedValue({ ok: true, stopped: true }),
      list: vi.fn().mockResolvedValue({ ok: true, forwards }),
      stopForSession: vi.fn(),
      onChanged: vi.fn().mockReturnValue(() => {}),
      ...(discovered === null
        ? {}
        : {
            listListeningPorts: vi.fn().mockResolvedValue({ ok: true, ports: discovered }),
          }),
    },
  };
  (window as unknown as Record<string, unknown>).omnigentDesktop = bridge;
  return bridge;
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  vi.clearAllMocks();
});

describe("PortForwardPanel", () => {
  it("lists a session forward and reports it waiting for a dev server", async () => {
    installBridge();
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    expect(await screen.findByText(/127\.0\.0\.1:3000/)).toBeInTheDocument();
    expect(screen.getByText(/Waiting for a dev server/)).toBeInTheDocument();
  });

  it("forwards a typed port through the shell bridge", async () => {
    const bridge = installBridge([]);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByTestId("port-forward-input");
    fireEvent.change(screen.getByTestId("port-forward-input"), { target: { value: "5173" } });
    fireEvent.click(screen.getByTestId("port-forward-start"));
    await waitFor(() =>
      expect(bridge.portForward.start).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: SESSION, hostId: "host-1", remotePort: 5173 }),
      ),
    );
    const call = bridge.portForward.start.mock.calls[0][0] as { relayUrl: string };
    expect(call.relayUrl).toContain("/v1/sessions/conv-1/resources/ports/5173/connect");
    expect(call.relayUrl).toContain("omnigent_slice_key=host-1");
  });

  it("rejects an invalid port without calling the shell", async () => {
    const bridge = installBridge([]);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByTestId("port-forward-input");
    fireEvent.change(screen.getByTestId("port-forward-input"), { target: { value: "70000" } });
    fireEvent.click(screen.getByTestId("port-forward-start"));
    expect(await screen.findByText("Enter a port between 1 and 65535.")).toBeInTheDocument();
    expect(bridge.portForward.start).not.toHaveBeenCalled();
  });

  it("offers the trust action when the shell says the host isn't trusted", async () => {
    const bridge = installBridge([]);
    bridge.portForward.start.mockResolvedValueOnce({
      ok: false,
      needsTrust: true,
      error: "Trust this session's host for localhost previews first.",
    });
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByTestId("port-forward-input");
    fireEvent.change(screen.getByTestId("port-forward-input"), { target: { value: "3000" } });
    fireEvent.click(screen.getByTestId("port-forward-start"));
    expect(await screen.findByRole("button", { name: "Trust this host" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Trust this host" }));
    await waitFor(() =>
      expect(bridge.addTrustedRemoteHost).toHaveBeenCalledWith(
        "https://server.example.com/",
        "host-1",
      ),
    );
  });

  it("stops a forward from the list", async () => {
    const bridge = installBridge();
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByText(/127\.0\.0\.1:3000/);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    await waitFor(() => expect(bridge.portForward.stop).toHaveBeenCalledWith("pf-1"));
  });

  it("opens a listening forward in the browser pane", async () => {
    const onOpenUrl = vi.fn();
    installBridge([{ ...FORWARD, listening: true, error: null }]);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={onOpenUrl} />);
    await screen.findByText(/127\.0\.0\.1:3000/);
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(onOpenUrl).toHaveBeenCalledWith("http://127.0.0.1:3000");
  });

  it("lists discovered ports, hides forwarded ones, and forwards a discovered port", async () => {
    const bridge = installBridge();
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    expect(await screen.findByText("Listening in this sandbox")).toBeInTheDocument();
    expect(screen.getByText(":5173")).toBeInTheDocument();
    // 3000 is discovered too, but already forwarded for this session.
    expect(screen.queryByText(":3000")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("port-forward-discovered-5173"));
    await waitFor(() =>
      expect(bridge.portForward.start).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: SESSION, hostId: "host-1", remotePort: 5173 }),
      ),
    );
  });

  it("refreshes the discovered ports list", async () => {
    const bridge = installBridge([], [], [3000]);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByText("Listening in this sandbox");
    expect(bridge.portForward.listListeningPorts).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("port-forward-refresh-ports"));
    await waitFor(() => expect(bridge.portForward.listListeningPorts).toHaveBeenCalledTimes(2));
  });

  it("shows no discovered ports when nothing is listening", async () => {
    installBridge([], [], []);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    expect(await screen.findByText(/Nothing listening yet/)).toBeInTheDocument();
  });

  it("hides the discovered section on shells without discovery", async () => {
    installBridge([FORWARD], [], null);
    render(<PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />);
    await screen.findByText(/127\.0\.0\.1:3000/);
    expect(screen.queryByText("Listening in this sandbox")).not.toBeInTheDocument();
  });

  it("renders nothing outside the desktop shell", () => {
    const { container } = render(
      <PortForwardPanel conversationId={SESSION} onOpenUrl={() => {}} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
