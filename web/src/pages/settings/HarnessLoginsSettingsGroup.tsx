import { useCallback, useEffect, useState } from "react";
import { CheckCircle2Icon, KeyRoundIcon, TriangleAlertIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import { SettingsGroup } from "@/components/SettingsGroup";
import {
  cancelHarnessLogin,
  connectHarnessLogin,
  disconnectHarnessLogin,
  fetchHarnessLoginStatus,
  HARNESS_LOGIN_CLIS,
  pollHarnessLogin,
  startHarnessLogin,
  submitHarnessLoginCode,
  type HarnessLoginAttempt,
  type HarnessLoginCli,
  type HarnessLoginStatus,
} from "@/lib/harnessLogins";

interface CliCopy {
  name: string;
  /** What to paste, and how the credential object is built from it. */
  placeholder: string;
  hint: string;
  credential: (pasted: string) => Record<string, unknown>;
}

const CLI_COPY: Record<HarnessLoginCli, CliCopy> = {
  codex: {
    name: "Codex",
    placeholder: "Paste your Codex access token",
    hint: "A ChatGPT Business/Enterprise access token. It is stored encrypted and only vended to your server-launched sessions.",
    credential: (pasted) => ({ access_token: pasted.trim() }),
  },
  claude: {
    name: "Claude Code",
    placeholder: "Paste ~/.claude/.credentials.json contents",
    hint: "The credentials JSON from a machine signed in with your enterprise account. Refresh tokens stay on the server; sessions receive access tokens only.",
    credential: (pasted) => JSON.parse(pasted) as Record<string, unknown>,
  },
  antigravity: {
    name: "Antigravity",
    placeholder: "Paste the antigravity-oauth-token JSON",
    hint: "The token JSON from a machine signed in with your enterprise account. Refresh tokens stay on the server; sessions receive access tokens only.",
    credential: (pasted) => JSON.parse(pasted) as Record<string, unknown>,
  },
  copilot: {
    name: "GitHub Copilot",
    placeholder: "Paste a fine-grained PAT (github_pat_…)",
    hint: "A fine-grained personal access token with only the Copilot Requests permission.",
    credential: (pasted) => ({ access_token: pasted.trim() }),
  },
};

type CardState = HarnessLoginStatus | null | "loading" | "unavailable";

type ConnectionState = "connected" | "expiring" | "needs_relogin" | "revoked" | null;

function connectionState(status: HarnessLoginStatus): ConnectionState {
  if (!status.connected) return null;
  if (status.connection_status) return status.connection_status;
  // Older servers: derive needs-relogin from expiry alone.
  return status.expires_at !== null && status.expires_at * 1000 <= Date.now()
    ? "needs_relogin"
    : "connected";
}

function HarnessLoginCard({ cli }: { cli: HarnessLoginCli }) {
  const copy = CLI_COPY[cli];
  const [status, setStatus] = useState<CardState>("loading");
  const [pasted, setPasted] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState<HarnessLoginAttempt | null>(null);
  const [authCode, setAuthCode] = useState("");

  const refresh = useCallback(async () => {
    try {
      const next = await fetchHarnessLoginStatus(cli);
      setStatus(next === null ? "unavailable" : next);
    } catch {
      setStatus("unavailable");
    }
  }, [cli]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const onConnect = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      let credential: Record<string, unknown>;
      try {
        credential = copy.credential(pasted);
      } catch {
        setError("That doesn't look like valid JSON. Paste the whole credentials file.");
        return;
      }
      await connectHarnessLogin(cli, credential);
      setPasted("");
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't connect. Please try again.");
    } finally {
      setBusy(false);
    }
  }, [cli, copy, pasted, refresh]);

  const onStartLogin = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      setAttempt(await startHarnessLogin(cli));
      setAuthCode("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't start sign-in.");
    } finally {
      setBusy(false);
    }
  }, [cli]);

  const onSubmitCode = useCallback(async () => {
    if (!attempt) return;
    setBusy(true);
    setError(null);
    try {
      setAttempt(await submitHarnessLoginCode(cli, attempt.attempt_id, authCode.trim()));
      setAuthCode("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't submit the code.");
    } finally {
      setBusy(false);
    }
  }, [attempt, authCode, cli]);

  const onCancelLogin = useCallback(async () => {
    if (!attempt) return;
    try {
      await cancelHarnessLogin(cli, attempt.attempt_id);
    } catch {
      // Attempt may already be gone; clearing local state is enough.
    }
    setAttempt(null);
  }, [attempt, cli]);

  // Poll while a device flow completes or a pasted code is exchanged.
  useEffect(() => {
    if (!attempt || (attempt.state !== "awaiting_device" && attempt.state !== "completing")) {
      return;
    }
    const timer = setInterval(() => {
      void (async () => {
        try {
          const next = await pollHarnessLogin(cli, attempt.attempt_id);
          if (next.state === "completed") {
            setAttempt(null);
            await refresh();
          } else if (next.state === "failed") {
            setAttempt(null);
            setError(next.error ?? "Sign-in failed. Please try again.");
          } else {
            setAttempt(next);
          }
        } catch (err) {
          setAttempt(null);
          setError(err instanceof Error ? err.message : "Sign-in attempt was lost.");
        }
      })();
    }, 2000);
    return () => clearInterval(timer);
  }, [attempt, cli, refresh]);

  const onDisconnect = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      await disconnectHarnessLogin(cli);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't disconnect. Please try again.");
    } finally {
      setBusy(false);
    }
  }, [cli, refresh]);

  if (status === "unavailable") return null;

  const connected = status !== "loading" && status !== null && status.connected;
  const state = status !== "loading" && status !== null ? connectionState(status) : null;
  const needsReconnect = state === "needs_relogin" || state === "revoked";
  const expiring = state === "expiring";
  const tenant =
    status !== "loading" && status !== null
      ? Object.values(status.tenant).filter(Boolean).join(" · ")
      : "";

  return (
    <div
      className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4"
      data-testid={`harness-login-${cli}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex items-center gap-2 text-sm font-medium">
          <KeyRoundIcon className="size-4 text-muted-foreground" aria-hidden />
          {copy.name}
        </span>
        {status === "loading" ? (
          <span className="text-sm text-muted-foreground">Checking…</span>
        ) : needsReconnect ? (
          <span className="flex items-center gap-1.5 text-sm text-destructive">
            <TriangleAlertIcon className="size-4" aria-hidden />{" "}
            {state === "revoked" ? "Revoked — reconnect" : "Needs relogin"}
          </span>
        ) : expiring ? (
          <span className="flex items-center gap-1.5 text-sm text-muted-foreground">
            <TriangleAlertIcon className="size-4" aria-hidden /> Expiring soon
            {tenant ? ` · ${tenant}` : ""}
          </span>
        ) : connected ? (
          <span className="flex items-center gap-1.5 text-sm text-muted-foreground">
            <CheckCircle2Icon className="size-4" aria-hidden /> Connected
            {tenant ? ` · ${tenant}` : ""}
          </span>
        ) : (
          <span className="text-sm text-muted-foreground">Not connected</span>
        )}
      </div>
      <p className="text-sm text-muted-foreground">{copy.hint}</p>
      {error && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          {error}
        </div>
      )}
      {connected && !needsReconnect && !expiring ? (
        <div>
          <Button
            variant="ghost"
            size="sm"
            className="h-9"
            disabled={busy}
            data-testid={`harness-login-${cli}-disconnect`}
            onClick={() => void onDisconnect()}
          >
            Disconnect
          </Button>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          {status !== "loading" && status !== null && status.broker_available && !attempt && (
            <div>
              <Button
                size="sm"
                className="h-9"
                disabled={busy}
                data-testid={`harness-login-${cli}-signin`}
                onClick={() => void onStartLogin()}
              >
                Sign in with {copy.name}
              </Button>
            </div>
          )}
          {attempt && (
            <div
              className="flex flex-col gap-2 rounded-lg border border-border p-3"
              data-testid={`harness-login-${cli}-attempt`}
            >
              <p className="text-sm text-muted-foreground">
                {attempt.flow === "device"
                  ? "Open the sign-in page and enter this code with your enterprise account:"
                  : "Open the sign-in page, sign in with your enterprise account, then paste the authorization code it shows back here. Only paste a code from a sign-in you just started here — never one anyone sent you."}
              </p>
              {attempt.verification_url && (
                <a
                  href={attempt.verification_url}
                  target="_blank"
                  rel="noreferrer"
                  className="break-all text-sm text-primary underline"
                  data-testid={`harness-login-${cli}-url`}
                >
                  {attempt.verification_url}
                </a>
              )}
              {attempt.user_code && (
                <span
                  className="font-mono text-base tracking-widest"
                  data-testid={`harness-login-${cli}-user-code`}
                >
                  {attempt.user_code}
                </span>
              )}
              {attempt.state === "awaiting_code" && (
                <div className="flex items-center gap-2">
                  <input
                    value={authCode}
                    onChange={(e) => setAuthCode(e.target.value)}
                    placeholder="Paste authorization code"
                    data-testid={`harness-login-${cli}-code-input`}
                    className="h-9 flex-1 rounded-lg border border-border bg-transparent px-2.5 font-mono text-xs outline-none placeholder:text-muted-foreground/50"
                  />
                  <Button
                    size="sm"
                    className="h-9"
                    disabled={busy || !authCode.trim()}
                    data-testid={`harness-login-${cli}-code-submit`}
                    onClick={() => void onSubmitCode()}
                  >
                    Submit code
                  </Button>
                </div>
              )}
              {(attempt.state === "awaiting_device" || attempt.state === "completing") && (
                <p className="text-sm text-muted-foreground">Waiting for sign-in to complete…</p>
              )}
              <div>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-9"
                  data-testid={`harness-login-${cli}-cancel`}
                  onClick={() => void onCancelLogin()}
                >
                  Cancel
                </Button>
              </div>
            </div>
          )}
          <textarea
            value={pasted}
            onChange={(e) => setPasted(e.target.value)}
            placeholder={copy.placeholder}
            rows={cli === "claude" || cli === "antigravity" ? 4 : 2}
            data-testid={`harness-login-${cli}-input`}
            className="w-full rounded-lg border border-border bg-transparent px-2.5 py-2 font-mono text-xs outline-none placeholder:text-muted-foreground/50"
          />
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              className="h-9"
              disabled={busy || !pasted.trim()}
              data-testid={`harness-login-${cli}-connect`}
              onClick={() => void onConnect()}
            >
              {needsReconnect || expiring ? `Reconnect ${copy.name}` : `Connect ${copy.name}`}
            </Button>
            {connected && (
              <Button
                variant="ghost"
                size="sm"
                className="h-9"
                disabled={busy}
                data-testid={`harness-login-${cli}-disconnect`}
                onClick={() => void onDisconnect()}
              >
                Disconnect
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/**
 * Settings → Harnesses: per-user enterprise harness logins for managed
 * sandboxes. Rendered only when the harness_logins feature is on; cards
 * for providers the server doesn't offer hide themselves (status 404).
 */
export function HarnessLoginsSettingsGroup() {
  return (
    <SettingsGroup title="Harness logins for server-launched sessions" className="pt-8">
      <p className="pb-4 text-sm text-muted-foreground">
        Connect your enterprise harness logins once. They are stored encrypted per user and vended
        to your server-launched sessions as access tokens only — personal accounts are rejected when your
        operator configured an enterprise allowlist.
      </p>
      <div className="grid grid-cols-1 gap-3 @[520px]:grid-cols-2">
        {HARNESS_LOGIN_CLIS.map((cli) => (
          <HarnessLoginCard key={cli} cli={cli} />
        ))}
      </div>
    </SettingsGroup>
  );
}
