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

interface ConnectField {
  key: string;
  label: string;
  type: "password" | "text" | "select";
  hint?: string;
  required?: boolean;
  placeholder?: string;
  options?: { value: string; label: string }[];
  validate?: (value: string) => string | null;
}

interface CliCopy {
  name: string;
  hint: string;
  /** Only the fields the server needs — never a pasted JSON blob. */
  fields: ConnectField[];
}

const ACCESS_TOKEN: ConnectField = {
  key: "access_token",
  label: "Access token",
  type: "password",
  required: true,
  placeholder: "Paste access token",
};
const REFRESH_TOKEN: ConnectField = {
  key: "refresh_token",
  label: "Refresh token (optional, enables server-side refresh)",
  type: "password",
  placeholder: "Paste refresh token",
};
/**
 * Parse an expiry exactly as pasted from a credential file: epoch seconds,
 * epoch milliseconds (Claude expiresAt), ISO-8601 (agy expiry), or
 * "YYYY-MM-DD HH:MM:SS". Returns epoch seconds, or null if unparseable.
 */
export function parsePastedExpiry(value: string): number | null {
  const text = value.trim().replace(/^["']|["']$/g, "");
  if (!text) return null;
  if (/^-?\d+(\.\d+)?$/.test(text)) {
    const numeric = Number(text);
    const magnitude = Math.abs(numeric);
    if (magnitude >= 1e15) return numeric / 1_000_000;
    if (magnitude >= 1e12) return numeric / 1000;
    return numeric;
  }
  // "YYYY-MM-DD HH:MM:SS" (space separator) -> ISO; naive = local time.
  const normalized = text.replace(/^(\d{4}-\d{2}-\d{2})[ ](?=\d{2}:)/, "$1T");
  const parsed = Date.parse(normalized);
  return Number.isNaN(parsed) ? null : parsed / 1000;
}

const EXPIRY: ConnectField = {
  key: "expires_at",
  label: "Access token expiry (optional)",
  type: "text",
  placeholder: "Paste as-is, e.g. 1797600000000 or 2026-12-18T09:00:00Z",
  hint: "Paste as-is — epoch ms, ISO, or YYYY-MM-DD HH:MM:SS.",
  validate: (value) => {
    if (!value.trim()) return null;
    const parsed = parsePastedExpiry(value);
    if (parsed === null)
      return "Couldn't parse that expiry — paste epoch ms, ISO, or YYYY-MM-DD HH:MM:SS.";
    return parsed * 1000 <= Date.now() ? "Expiry is in the past." : null;
  },
};

const CLI_COPY: Record<HarnessLoginCli, CliCopy> = {
  codex: {
    name: "Codex",
    hint: "A ChatGPT Business/Enterprise access token. Workspace and expiry are read from the token; it is stored encrypted and only vended to your server-launched sessions.",
    fields: [{ ...ACCESS_TOKEN, label: "Codex access token" }],
  },
  claude: {
    name: "Claude Code",
    hint: "From a machine signed in with your enterprise account (claudeAiOauth in ~/.claude/.credentials.json). Refresh tokens stay on the server; sessions receive access tokens only.",
    fields: [
      ACCESS_TOKEN,
      REFRESH_TOKEN,
      EXPIRY,
      {
        key: "subscription_type",
        label: "Subscription type (optional)",
        type: "select",
        options: [
          { value: "", label: "Not sure" },
          { value: "enterprise", label: "Enterprise" },
          { value: "team", label: "Team" },
          { value: "max", label: "Max (personal)" },
          { value: "pro", label: "Pro (personal)" },
          { value: "free", label: "Free (personal)" },
        ],
      },
    ],
  },
  antigravity: {
    name: "Antigravity",
    hint: "From a machine signed in with your enterprise account (antigravity-oauth-token). Refresh tokens stay on the server; sessions receive access tokens only.",
    fields: [
      ACCESS_TOKEN,
      REFRESH_TOKEN,
      EXPIRY,
      {
        key: "auth_method",
        label: "Auth method (optional)",
        type: "select",
        options: [
          { value: "", label: "Not sure" },
          { value: "oauth", label: "Workspace / enterprise OAuth" },
          { value: "consumer", label: "Consumer account (personal)" },
        ],
      },
    ],
  },
  copilot: {
    name: "GitHub Copilot",
    hint: "A fine-grained personal access token with only the Copilot Requests permission.",
    fields: [
      {
        key: "access_token",
        label: "Fine-grained PAT",
        type: "password",
        required: true,
        placeholder: "github_pat_…",
        validate: (value) =>
          value.trim().startsWith("github_pat_")
            ? null
            : "Must be a fine-grained PAT starting with github_pat_.",
      },
    ],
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
  const [fieldValues, setFieldValues] = useState<Record<string, string>>({});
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

  const fieldError = (field: ConnectField): string | null => {
    const value = fieldValues[field.key] ?? "";
    if (field.required && !value.trim()) return null; // button stays disabled
    return field.validate?.(value) ?? null;
  };
  const formValid = copy.fields.every(
    (field) => (!field.required || (fieldValues[field.key] ?? "").trim()) && !fieldError(field),
  );

  const onConnect = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      // Submit only the necessary fields; omit blanks. Expiry goes as
      // epoch seconds; the server derives/defaults everything else.
      const credential: Record<string, unknown> = {};
      for (const field of copy.fields) {
        const value = (fieldValues[field.key] ?? "").trim();
        if (!value) continue;
        credential[field.key] = field.key === "expires_at" ? parsePastedExpiry(value) : value;
      }
      await connectHarnessLogin(cli, credential);
      setFieldValues({});
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't connect. Please try again.");
    } finally {
      setBusy(false);
    }
  }, [cli, copy, fieldValues, refresh]);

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
          {copy.fields.map((field) => {
            const inputId = `harness-login-${cli}-${field.key}`;
            const invalid = fieldError(field);
            const inputClass =
              "h-9 w-full rounded-lg border border-border bg-transparent px-2.5 font-mono text-xs outline-none placeholder:text-muted-foreground/50";
            return (
              <div key={field.key} className="flex flex-col gap-1">
                <label htmlFor={inputId} className="text-xs font-medium">
                  {field.label}
                  {field.required ? " *" : ""}
                </label>
                {field.type === "select" ? (
                  <select
                    id={inputId}
                    value={fieldValues[field.key] ?? ""}
                    onChange={(e) =>
                      setFieldValues((prev) => ({ ...prev, [field.key]: e.target.value }))
                    }
                    data-testid={`harness-login-${cli}-${field.key}`}
                    className={inputClass}
                  >
                    {field.options?.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                ) : (
                  <input
                    id={inputId}
                    type={field.type}
                    autoComplete="off"
                    value={fieldValues[field.key] ?? ""}
                    onChange={(e) =>
                      setFieldValues((prev) => ({ ...prev, [field.key]: e.target.value }))
                    }
                    placeholder={field.placeholder}
                    data-testid={`harness-login-${cli}-${field.key}`}
                    className={inputClass}
                  />
                )}
                {field.hint && !invalid && (
                  <span className="text-xs text-muted-foreground">{field.hint}</span>
                )}
                {invalid && (
                  <span role="alert" className="text-xs text-destructive">
                    {invalid}
                  </span>
                )}
              </div>
            );
          })}
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              className="h-9"
              disabled={busy || !formValid}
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
        to your server-launched sessions as access tokens only — personal accounts are rejected when
        your operator configured an enterprise allowlist.
      </p>
      <div className="grid grid-cols-1 gap-3 @[520px]:grid-cols-2">
        {HARNESS_LOGIN_CLIS.map((cli) => (
          <HarnessLoginCard key={cli} cli={cli} />
        ))}
      </div>
    </SettingsGroup>
  );
}
