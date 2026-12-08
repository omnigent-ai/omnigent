import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { browserViewOwnerId } from "@/lib/browserTabs";
import { fetchSessionHostId } from "@/lib/fetchSessionHostId";
import {
  getDesktopFeatures,
  portForwardBridge,
  supportsBrowser,
  trustedRemoteHostsBridge,
  type PortForwardState,
} from "@/lib/nativeBridge";
import { COMMON_DEV_PORTS, buildPortForwardUrl, parsePortForwardInput } from "@/lib/portForwardUrl";

/**
 * Forward a session sandbox's loopback ports to this machine, and list
 * the active forwards. Desktop-only: the main process binds the local
 * listener and dials the server relay, so this panel only names the port.
 *
 * The panel lists the loopback ports listening in the sandbox (fetched
 * on open, refreshable), each with a one-tap Forward button, alongside
 * manual entry and common-port chips. Discovery sees only TCP LISTEN
 * sockets in the runner's network namespace: it cannot name the
 * process behind a port, cannot see UDP, and misses ports that listen
 * briefly between polls. The panel shows whether a dev server answered
 * the last relay dial ("Listening" vs "Waiting for a dev server"), and
 * a forward started before the dev server still works once it starts —
 * each new connection re-dials.
 *
 * A forward stops on user Stop, on window close (main process), and when
 * the session moves to a different host (checked when this panel loads
 * and whenever the host resolves again).
 */
export function PortForwardPanel({
  conversationId,
  onOpenUrl,
}: {
  conversationId: string;
  onOpenUrl: (url: string) => void;
}) {
  const sessionId = browserViewOwnerId(conversationId);
  const [bridge] = useState(portForwardBridge);
  const [supported, setSupported] = useState<boolean | null>(null);
  const [hostId, setHostId] = useState<string | null>(null);
  const [serverUrl, setServerUrl] = useState("");
  const [forwards, setForwards] = useState<PortForwardState[]>([]);
  const [portInput, setPortInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [needsTrust, setNeedsTrust] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  /** Listening loopback ports in the sandbox; null until the first fetch. */
  const [discoveredPorts, setDiscoveredPorts] = useState<number[] | null>(null);
  const [discovering, setDiscovering] = useState(false);

  useEffect(() => {
    if (!bridge) {
      setSupported(false);
      return;
    }
    let cancelled = false;
    void getDesktopFeatures()
      .then(async (features) => {
        if (cancelled) return;
        if (features?.portForwarding !== true) {
          setSupported(false);
          return;
        }
        setSupported(true);
        const [resolvedHostId, listed] = await Promise.all([
          fetchSessionHostId(sessionId, { fresh: true }),
          bridge.list(),
        ]);
        if (cancelled) return;
        setHostId(resolvedHostId);
        if (listed.ok) setForwards(listed.forwards ?? []);
        if (bridge.listListeningPorts) {
          const discovered = await bridge.listListeningPorts(sessionId);
          if (cancelled) return;
          if (discovered.ok) {
            setDiscoveredPorts(discovered.ports ?? []);
          } else {
            setError(discovered.error ?? "Could not list listening ports.");
          }
        }
        const trustBridge = trustedRemoteHostsBridge();
        if (trustBridge) {
          const trustedList = await trustBridge.list();
          if (cancelled) return;
          if (trustedList.ok) {
            setServerUrl(trustedList.serverUrl ?? "");
          }
        }
      })
      .catch(() => {
        if (!cancelled) setError("Could not load forwarded ports.");
      });
    const unsubscribe = bridge.onChanged((next) => {
      if (!cancelled) setForwards(next);
    });
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [bridge, sessionId]);

  // A session that moved hosts must not keep forwarding the old host's
  // loopback: stop any of this session's forwards bound to another host.
  useEffect(() => {
    if (!bridge || hostId === null) return;
    const stale = forwards.filter(
      (forward) => forward.sessionId === sessionId && forward.hostId !== hostId,
    );
    if (stale.length === 0) return;
    for (const forward of stale) void bridge.stop(forward.id);
    setNotice("Stopped a forward: this session moved to a different host.");
  }, [bridge, forwards, hostId, sessionId]);

  const refreshDiscovered = useCallback(async () => {
    if (!bridge?.listListeningPorts || discovering) return;
    setDiscovering(true);
    try {
      const discovered = await bridge.listListeningPorts(sessionId);
      if (discovered.ok) {
        setDiscoveredPorts(discovered.ports ?? []);
      } else {
        setError(discovered.error ?? "Could not list listening ports.");
      }
    } catch {
      setError("Could not list listening ports.");
    } finally {
      setDiscovering(false);
    }
  }, [bridge, discovering, sessionId]);

  const startPort = useCallback(
    async (port: number) => {
      if (!bridge || busy || hostId === null) return;
      setBusy(true);
      setError(null);
      setNeedsTrust(false);
      setNotice(null);
      try {
        const result = await bridge.start({
          sessionId,
          hostId,
          remotePort: port,
          relayUrl: buildPortForwardUrl(sessionId, port, hostId),
        });
        if (result.ok) {
          if (result.forward) {
            setForwards((current) => {
              const next = current.filter((forward) => forward.id !== result.forward!.id);
              return [...next, result.forward!];
            });
          }
          setPortInput("");
        } else {
          setError(result.error ?? "Couldn't start the forward.");
          setNeedsTrust(result.needsTrust === true);
        }
      } catch {
        setError("Couldn't start the forward.");
      } finally {
        setBusy(false);
      }
    },
    [bridge, busy, hostId, sessionId],
  );

  const start = useCallback(async () => {
    const parsed = parsePortForwardInput(portInput);
    if ("error" in parsed) {
      setError(parsed.error);
      return;
    }
    await startPort(parsed.port);
  }, [portInput, startPort]);

  const trustHost = useCallback(async () => {
    const trustBridge = trustedRemoteHostsBridge();
    if (!trustBridge || !serverUrl || !hostId || busy) return;
    setBusy(true);
    setError(null);
    try {
      const result = await trustBridge.add(serverUrl, hostId);
      if (result.ok) {
        setNeedsTrust(false);
        // Trust landed — retry the forward the user already asked for.
        void start();
      } else {
        setError(result.error ?? "Could not trust that host.");
      }
    } catch {
      setError("Could not trust that host.");
    } finally {
      setBusy(false);
    }
  }, [busy, hostId, serverUrl, start]);

  const stop = useCallback(
    async (forward: PortForwardState) => {
      if (!bridge || busy) return;
      setBusy(true);
      try {
        await bridge.stop(forward.id);
        setForwards((current) => current.filter((item) => item.id !== forward.id));
      } finally {
        setBusy(false);
      }
    },
    [bridge, busy],
  );

  if (!supportsBrowser() || !bridge) return null;

  const sessionForwards = forwards.filter((forward) => forward.sessionId === sessionId);
  /** Discovered ports not already forwarded for this session. */
  const undiscovered =
    discoveredPorts?.filter(
      (port) => !sessionForwards.some((forward) => forward.remotePort === port),
    ) ?? null;

  return (
    <div
      className="shrink-0 border-border border-b bg-card px-2 py-2"
      data-testid="port-forward-panel"
    >
      <div className="flex items-center justify-between gap-2">
        <p className="font-medium text-sm">Forwarded ports</p>
        <p className="text-muted-foreground text-xs">
          Forwards stop when this window closes or the session moves hosts.
        </p>
      </div>
      {supported === false ? (
        <p className="mt-1 text-muted-foreground text-sm">
          Update the desktop app to forward ports from this session.
        </p>
      ) : hostId === null ? (
        <p className="mt-1 text-muted-foreground text-sm">
          Waiting to identify this session&apos;s host…
        </p>
      ) : (
        <>
          <div className="mt-2 flex flex-col gap-2 sm:flex-row">
            <Input
              inputMode="numeric"
              placeholder="Port in the sandbox, e.g. 3000"
              aria-label="Sandbox port to forward"
              data-testid="port-forward-input"
              className="min-w-0 flex-1"
              value={portInput}
              onChange={(event) => setPortInput(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  event.preventDefault();
                  void start();
                }
              }}
            />
            <Button
              type="button"
              disabled={busy}
              onClick={() => void start()}
              data-testid="port-forward-start"
            >
              Forward port
            </Button>
          </div>
          <div className="mt-2 flex flex-wrap gap-1">
            {COMMON_DEV_PORTS.map((port) => (
              <button
                key={port}
                type="button"
                disabled={busy}
                onClick={() => setPortInput(String(port))}
                className="rounded border border-border px-2 py-0.5 font-mono text-muted-foreground text-xs hover:bg-muted disabled:pointer-events-none disabled:opacity-40"
              >
                {port}
              </button>
            ))}
          </div>
          {bridge.listListeningPorts && (
            <div className="mt-2">
              <div className="flex items-center justify-between gap-2">
                <p className="font-medium text-xs">Listening in this sandbox</p>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={busy || discovering}
                  onClick={() => void refreshDiscovered()}
                  data-testid="port-forward-refresh-ports"
                >
                  {discovering ? "Refreshing…" : "Refresh"}
                </Button>
              </div>
              {undiscovered === null ? (
                <p className="mt-1 text-muted-foreground text-xs">
                  Checking which ports are listening…
                </p>
              ) : undiscovered.length === 0 ? (
                <p className="mt-1 text-muted-foreground text-xs">
                  Nothing listening yet — start a dev server in the sandbox, then refresh.
                </p>
              ) : (
                <ul className="mt-1 divide-y divide-border">
                  {undiscovered.map((port) => (
                    <li key={port} className="flex items-center justify-between gap-2 py-1.5">
                      <p className="font-mono text-sm">:{port}</p>
                      <Button
                        type="button"
                        variant="secondary"
                        size="sm"
                        disabled={busy}
                        onClick={() => void startPort(port)}
                        data-testid={`port-forward-discovered-${port}`}
                      >
                        Forward
                      </Button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
          {needsTrust && (
            <div className="mt-2 flex flex-col gap-1">
              <p className="text-sm">
                This session&apos;s host isn&apos;t trusted for localhost previews yet.
              </p>
              <div>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={busy}
                  onClick={() => void trustHost()}
                >
                  Trust this host
                </Button>
              </div>
            </div>
          )}
          {notice && <p className="mt-2 text-muted-foreground text-sm">{notice}</p>}
          {error && (
            <p role="alert" className="mt-2 text-destructive text-sm">
              {error}
            </p>
          )}
          {sessionForwards.length > 0 && (
            <ul className="mt-2 divide-y divide-border">
              {sessionForwards.map((forward) => (
                <li
                  key={forward.id}
                  className="flex flex-wrap items-center justify-between gap-2 py-2"
                >
                  <div className="min-w-0">
                    <p className="font-mono text-sm">
                      127.0.0.1:{forward.localPort}
                      {forward.localPort !== forward.remotePort && (
                        <span className="text-muted-foreground">
                          {" "}
                          (sandbox :{forward.remotePort} was busy locally)
                        </span>
                      )}
                      <span className="text-muted-foreground">
                        {" "}
                        → sandbox :{forward.remotePort}
                      </span>
                    </p>
                    <p className="mt-0.5 text-muted-foreground text-xs">
                      {forward.listening
                        ? "Listening — a dev server answered."
                        : "Waiting for a dev server — start it in the sandbox and it will work."}
                      {forward.connections > 0 && ` · ${forward.connections} connected`}
                      {forward.error && !forward.listening && ` · ${forward.error}`}
                    </p>
                  </div>
                  <div className="flex shrink-0 gap-1">
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={!forward.listening}
                      onClick={() => onOpenUrl(`http://127.0.0.1:${forward.localPort}`)}
                    >
                      Open
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={busy}
                      onClick={() => void stop(forward)}
                      className="text-muted-foreground"
                    >
                      Stop
                    </Button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
