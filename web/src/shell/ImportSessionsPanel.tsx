import { useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { AlertTriangleIcon, ChevronRightIcon } from "lucide-react";
import { useHosts } from "@/hooks/useHosts";
import { getCliServerUrl, getOmnigentConnectHostCommand } from "@/lib/host";
import { Link } from "@/lib/routing";
import { quoteShellArgument } from "@/lib/shell";
import { HostLabel } from "./HostLabel";
import { CliCommandBlock, renderTextWithInlineCode } from "./CliCommandBlock";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { SettingsLabel } from "@/components/SettingsLabel";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type {
  ImportErrorInfo,
  ImportFailureRef,
  ImportProgress,
  ImportSourceSelector,
  LocalImportResult,
} from "@/lib/sessionsApi";
import { useSessionImportStore } from "@/store/sessionImport";
import {
  IMPORT_HARNESS_ENTRY,
  IMPORT_MACHINE_ENTRY,
  IMPORT_MODE_ENTRY,
  IMPORT_RECENT_COUNT_ALL_LABEL,
  IMPORT_RECENT_COUNT_ENTRY,
  IMPORT_RECENT_COUNT_LABEL,
  IMPORT_RECENT_LIMITS,
  IMPORT_REPLACE_ENTRY,
  IMPORT_RUN_ENTRY,
  IMPORT_SESSION_ID_ENTRY,
  IMPORT_SOURCES,
  importRecentLimitLabel,
} from "@/pages/settings/search/catalog/import";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  settingsControlProps,
  settingsDescriptionId,
  settingsLabelId,
} from "@/pages/settings/search/settingsControl";
import {
  settingsOverlayProps,
  settingsRuntimeChoiceProps,
} from "@/pages/settings/search/settingsOwnership";

type ImportMode = "recent" | "session";

/** The shared classes of a row's line: its label and its control, wrapped and spread apart. */
const ROW_CLASS = "flex flex-wrap items-center justify-between gap-x-6 gap-y-3";

/**
 * "Imported 12 · 2 failed" (zero parts omitted), or null when there is nothing
 * to report beside an error. Already-imported and skipped (empty) sessions get
 * their own lines (`alreadyImportedText`, `skippedText`), so they aren't
 * counted here. A run that stopped early (`complete: false`) never reads
 * "Nothing new to import": it leads with what it imported and says it stopped,
 * e.g. "Imported 0 · stopped early".
 */
function importSummary(result: LocalImportResult): string | null {
  const stoppedEarly = !result.complete || result.error !== null;
  const parts = [
    result.imported > 0 ? `Imported ${result.imported}` : null,
    result.failed > 0 ? `${result.failed} failed` : null,
  ].filter((p): p is string => p !== null);
  if (stoppedEarly) {
    if (parts.length === 0 && result.alreadyImported === 0 && result.skipped === 0) return null;
    if (result.imported === 0) parts.unshift("Imported 0");
    return [...parts, "stopped early"].join(" · ");
  }
  if (result.imported === 0 && result.failed === 0) {
    if (result.alreadyImported > 0 || result.skipped > 0) return "Nothing new to import";
    return result.error === null ? "No sessions to import." : null;
  }
  return parts.join(" · ");
}

/** "1 session was already imported before" / "45 sessions were …"; null for none. */
function alreadyImportedText(count: number): string | null {
  if (count <= 0) return null;
  return count === 1
    ? "1 session was already imported before"
    : `${count} sessions were already imported before`;
}

/** "1 session skipped: no history to import" / "3 sessions skipped: …". */
function skippedText(count: number): string {
  return `${count} ${count === 1 ? "session" : "sessions"} skipped: no history to import`;
}

/** "Importing 7 of 20…" / "Importing… 7 so far" / "Importing…". */
function progressText(progress: ImportProgress | null, streamedCount: number): string {
  if (progress !== null && progress.total !== null) {
    return `Importing ${Math.min(progress.done, progress.total)} of ${progress.total}…`;
  }
  const count = Math.max(progress?.done ?? 0, streamedCount);
  return count > 0 ? `Importing… ${count} so far` : "Importing…";
}

function sourceLabel(source: string | null): string | null {
  if (source === null) return null;
  return IMPORT_SOURCES.find((s) => s.value === source)?.label ?? source;
}

/** Code + error id under a collapsed "Details" disclosure; nothing when neither is known. */
function ImportErrorDetails({
  code,
  errorId,
  testId,
}: {
  code: string | null;
  errorId: string | null;
  testId: string;
}) {
  if (code === null && errorId === null) return null;
  return (
    <details className="text-xs text-muted-foreground" data-testid={testId}>
      <summary className="cursor-pointer select-none hover:text-foreground">Details</summary>
      <dl className="mt-1 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 font-mono">
        {code !== null && (
          <>
            <dt>code</dt>
            <dd>{code}</dd>
          </>
        )}
        {errorId !== null && (
          <>
            <dt>error id</dt>
            <dd className="break-all select-all">{errorId}</dd>
          </>
        )}
      </dl>
    </details>
  );
}

/** One session that couldn't be imported: reason, which session, and details. */
function ImportFailureRow({ failure }: { failure: ImportFailureRef }) {
  const harness = sourceLabel(failure.source);
  return (
    <li
      className="flex flex-col gap-0.5 text-sm text-muted-foreground"
      data-testid="import-failure-item"
    >
      <span className="text-destructive">{renderTextWithInlineCode(failure.reason)}</span>
      {(failure.externalSessionId !== null || harness !== null) && (
        <span className="font-mono text-xs">
          {[harness, failure.externalSessionId].filter((p) => p !== null).join(" · ")}
        </span>
      )}
      <ImportErrorDetails
        code={failure.code}
        errorId={failure.errorId}
        testId="import-failure-details"
      />
    </li>
  );
}

/**
 * Sessions skipped because they hold no history (opened and closed without a
 * prompt). A warning, not an error: nothing was lost, so they are not counted
 * as failed and offer no retry. Collapsed so a long list stays one line.
 */
function ImportSkippedNotice({ count, sessions }: { count: number; sessions: ImportFailureRef[] }) {
  return (
    <details className="group text-sm" data-testid="import-skipped">
      <summary
        className="flex cursor-pointer list-none items-start gap-1.5 text-warning select-none [&::-webkit-details-marker]:hidden"
        data-testid="import-skipped-summary"
      >
        <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
        <span>{skippedText(count)}</span>
        <ChevronRightIcon
          className="mt-0.5 size-3.5 shrink-0 transition-transform group-open:rotate-90"
          aria-hidden="true"
        />
      </summary>
      <div className="mt-1 flex flex-col gap-1 pl-5">
        <p className="text-xs text-muted-foreground">
          These sessions have no messages, so there is nothing to import.
        </p>
        {sessions.length > 0 && (
          <ul className="flex max-h-48 flex-col gap-0.5 overflow-y-auto">
            {sessions.map((s, i) => {
              const label = [sourceLabel(s.source), s.externalSessionId].filter(
                (p): p is string => p !== null,
              );
              return (
                <li
                  key={s.externalSessionId ?? `skipped-${i}`}
                  className="font-mono text-xs text-muted-foreground"
                  data-testid="import-skipped-item"
                >
                  {label.length > 0 ? label.join(" · ") : s.reason}
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </details>
  );
}

/** Why the import as a whole stopped, with any fix commands to copy. */
function ImportErrorBanner({ error }: { error: ImportErrorInfo }) {
  return (
    <Alert variant="destructive" data-testid="import-error" data-import-code={error.code ?? ""}>
      <AlertDescription className="flex flex-col gap-2 text-destructive">
        <div data-testid="import-error-message">{renderTextWithInlineCode(error.message)}</div>
        {error.fixCommands.length > 0 && (
          <div className="flex flex-col gap-1.5" data-testid="import-fix-commands">
            {error.fixCommands.map((fix, i) => (
              <div key={`${fix.label ?? ""}:${fix.command}`} className="flex flex-col gap-0.5">
                {fix.label !== null && (
                  <span
                    className="text-xs text-muted-foreground"
                    data-testid={`import-fix-${i}-label`}
                  >
                    {fix.label}
                  </span>
                )}
                <CliCommandBlock command={fix.command} testIdPrefix={`import-fix-${i}`} />
              </div>
            ))}
          </div>
        )}
        <ImportErrorDetails
          code={error.code}
          errorId={error.errorId}
          testId="import-error-details"
        />
      </AlertDescription>
    </Alert>
  );
}

/**
 * The command that brings a machine online so its sessions can be imported.
 * A host-configured wrapper CLI (e.g. `mycli omni`) gets an explicit
 * `--server` so the machine registers with this deployment rather than the
 * wrapper's default; absence keeps the generic `omnigent host --server <url>`.
 */
export function buildImportConnectHostCommand({
  serverUrl,
  connectHostCommand,
}: {
  serverUrl: string;
  connectHostCommand?: string | null;
}): string {
  const quotedServerUrl = quoteShellArgument(serverUrl);
  if (connectHostCommand && connectHostCommand.trim() !== "") {
    return `${connectHostCommand.trim()} --server ${quotedServerUrl}`;
  }
  return `omnigent host --server ${quotedServerUrl}`;
}

/**
 * Inline (non-modal) import UI for the Settings "Import sessions" section.
 * Imports recent transcripts or one known harness session through the chosen
 * host, then refreshes the sidebar. Already-imported sessions are skipped
 * server-side unless a session-by-ID import replaces its earlier copy; the
 * result links each newly imported session. The run lives in a store, so
 * leaving Settings keeps it going and the sidebar shows its progress;
 * returning picks the same run back up.
 */
export function ImportSessionsPanel() {
  const queryClient = useQueryClient();
  const { data: hosts } = useHosts({ refetchOnFocus: true });
  const onlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "online"), [hosts]);
  const { importing, importedCount, streamed, progress, request, result, error, start } =
    useSessionImportStore();
  const [hostId, setHostId] = useState<string | null>(request?.hostId ?? null);
  const [source, setSource] = useState<ImportSourceSelector>(request?.source ?? "all");
  const [limit, setLimit] = useState(request?.limit ?? 25);
  const [mode, setMode] = useState<ImportMode>(request?.sessionId ? "session" : "recent");
  const [sessionId, setSessionId] = useState(request?.sessionId ?? "");
  // A run that finished without failing or skipping a session turns replacing
  // off, so a later import never replaces by accident.
  const finishedCleanly =
    result !== null &&
    result.complete &&
    result.error === null &&
    result.failed === 0 &&
    result.alreadyImported === 0;
  const [replaceExisting, setReplaceExisting] = useState(
    request?.force === true && !finishedCleanly,
  );
  useEffect(() => {
    if (finishedCleanly) setReplaceExisting(false);
  }, [finishedCleanly]);

  // Default to the caller's current online machine — the transcripts are read
  // on the host, so there's nothing to import without one.
  useEffect(() => {
    if (hostId === null && onlineHosts.length > 0) {
      setHostId(onlineHosts[0].host_id);
    }
  }, [hostId, onlineHosts]);

  async function handleImport(): Promise<void> {
    if (hostId === null) return;
    const exactSessionId = sessionId.trim();
    if (mode === "session" && exactSessionId.length === 0) return;
    const hostName = (hosts ?? []).find((h) => h.host_id === hostId)?.name ?? null;
    await start(
      mode === "session"
        ? {
            hostId,
            source,
            limit,
            sessionId: exactSessionId,
            hostName,
            ...(replaceExisting ? { force: true } : {}),
          }
        : { hostId, source, limit, hostName },
      queryClient,
    );
  }

  function handleRetry(): void {
    if (!request) return;
    setHostId(request.hostId);
    setSource(request.source);
    setLimit(request.limit);
    setMode(request.sessionId ? "session" : "recent");
    setSessionId(request.sessionId ?? "");
    setReplaceExisting(request.force === true);
    void start(request, queryClient);
  }

  // "Retry failed (N)" counts only failures a re-run can fix; a retryable
  // whole-import error (dropped connection, time limit) offers a plain re-run.
  // Nothing retryable → no button: the messages say what to change first.
  const retryableFailures = result?.failures.filter((f) => f.retryable).length ?? 0;
  const retryLabel =
    retryableFailures > 0
      ? `Retry failed (${retryableFailures})`
      : error?.retryable
        ? "Import again"
        : null;
  // Without a retryable failure the button re-runs the whole import, so its name says so.
  const retryNamesWholeImport = retryableFailures === 0;
  const summary = result !== null ? importSummary(result) : null;
  const alreadyImported = result !== null ? alreadyImportedText(result.alreadyImported) : null;
  const noHostsOnline = onlineHosts.length === 0;
  const hasOutcome = result !== null || streamed.length > 0 || importing || error !== null;

  const noHostsNotice = (
    <div className="flex flex-col gap-2" data-testid="import-no-hosts">
      <p className="text-sm text-muted-foreground">
        None of your machines are online. Run this on the machine you want to import from, then
        return here:
      </p>
      <CliCommandBlock
        command={buildImportConnectHostCommand({
          serverUrl: getCliServerUrl(),
          connectHostCommand: getOmnigentConnectHostCommand(),
        })}
        testIdPrefix="import-connect-host"
      />
    </div>
  );

  const outcome = hasOutcome && (
    <div
      className="mt-4 flex flex-col gap-2 border-t border-border pt-4"
      data-testid="import-outcome"
    >
      {importing ? (
        <p role="status" className="flex items-center gap-2 text-sm" data-testid="import-progress">
          <Spinner className="size-4 shrink-0" />
          {progressText(progress, importedCount)}
        </p>
      ) : summary !== null ? (
        <p className="text-sm text-muted-foreground" data-testid="import-result">
          {summary}
        </p>
      ) : null}
      {alreadyImported !== null && !importing && (
        <p className="text-sm text-muted-foreground" data-testid="import-already-imported">
          {alreadyImported}
        </p>
      )}
      {result !== null && result.skipped > 0 && !importing && (
        <ImportSkippedNotice count={result.skipped} sessions={result.skippedSessions} />
      )}
      {error !== null && !importing && <ImportErrorBanner error={error} />}
      {importedCount > 0 && (
        <Link
          {...settingsControlProps(IMPORT_RUN_ENTRY, "viewSessions")}
          to="/"
          className="w-fit text-sm text-primary hover:underline"
        >
          View sessions
        </Link>
      )}
      {streamed.length > 0 && (
        <div className="flex flex-col gap-2" data-testid="import-new-sessions">
          <span className="text-sm font-medium" data-testid="import-new-sessions-heading">
            Newly imported sessions
          </span>
          <ul
            className="flex max-h-64 flex-col gap-1 overflow-y-auto"
            data-testid="import-result-sessions"
          >
            {streamed.map((s) => (
              <li key={s.id}>
                <Link
                  to={`/c/${s.id}`}
                  className="block truncate text-sm text-primary hover:underline"
                  data-testid={`import-result-link-${s.id}`}
                >
                  {s.title || "Untitled session"}
                </Link>
              </li>
            ))}
          </ul>
        </div>
      )}
      {result !== null && result.failures.length > 0 && (
        <div className="flex flex-col gap-2" data-testid="import-failures">
          <span className="text-sm font-medium text-destructive">
            {result.failed} couldn't be imported
          </span>
          <ul className="flex max-h-48 flex-col gap-2 overflow-y-auto">
            {result.failures.map((f, i) => (
              <ImportFailureRow key={f.externalSessionId ?? `failure-${i}`} failure={f} />
            ))}
          </ul>
        </div>
      )}
      {/* A re-run needs an online machine; without one the notice says what to do. */}
      {retryLabel !== null && !importing && !noHostsOnline && (
        <div>
          <Button
            {...settingsControlProps(
              IMPORT_RUN_ENTRY,
              "retry",
              retryNamesWholeImport ? { alternative: "again" } : undefined,
            )}
            variant="outline"
            size="sm"
            data-testid="import-retry"
            onClick={handleRetry}
          >
            {retryLabel}
          </Button>
          <p className="mt-1 text-xs text-muted-foreground">
            {request?.force === true
              ? "Retrying re-runs the replacement."
              : "Retrying re-runs the import; sessions already imported are skipped."}
          </p>
        </div>
      )}
    </div>
  );

  if (noHostsOnline) {
    // The machine can go offline mid-import (that is often why it stopped);
    // keep what was imported and why it stopped next to the offline notice.
    if (!hasOutcome) return noHostsNotice;
    return (
      <div className="flex flex-col" data-testid="import-sessions-panel">
        {noHostsNotice}
        {outcome}
      </div>
    );
  }

  return (
    <div className="flex flex-col" data-testid="import-sessions-panel">
      <div className="border-b border-border pb-4">
        <SettingsItem entry={IMPORT_MACHINE_ENTRY} className={ROW_CLASS}>
          <span className="text-ui font-normal md:font-medium">
            {IMPORT_MACHINE_ENTRY.parts?.machine}
          </span>
          <Select value={hostId ?? ""} onValueChange={(v) => setHostId(v)} disabled={importing}>
            <SelectTrigger
              {...settingsControlProps(IMPORT_MACHINE_ENTRY, "machine")}
              className="w-full sm:w-72 sm:shrink-0"
              data-testid="import-host-select"
            >
              <SelectValue placeholder="Select a machine" />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(IMPORT_MACHINE_ENTRY, "machine")}>
              {onlineHosts.map((host) => (
                <SelectItem
                  {...settingsRuntimeChoiceProps(IMPORT_MACHINE_ENTRY, "machine")}
                  key={host.host_id}
                  value={host.host_id}
                  data-testid={`import-host-${host.host_id}`}
                >
                  <HostLabel host={host} />
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingsItem>
      </div>

      <div className="border-b border-border py-4">
        <SettingsItem entry={IMPORT_MODE_ENTRY} className={ROW_CLASS}>
          <span className="text-ui font-normal md:font-medium">
            {IMPORT_MODE_ENTRY.parts?.mode}
          </span>
          <Select
            value={mode}
            disabled={importing}
            onValueChange={(value) => {
              const nextMode = value as ImportMode;
              setMode(nextMode);
              if (nextMode === "session" && source === "all") setSource("claude");
            }}
          >
            <SelectTrigger
              {...settingsControlProps(IMPORT_MODE_ENTRY, "mode")}
              className="w-full sm:w-56 sm:shrink-0"
              data-testid="import-mode-select"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(IMPORT_MODE_ENTRY, "mode")}>
              <SelectItem value="recent">Recent sessions</SelectItem>
              <SelectItem value="session">Session by ID</SelectItem>
            </SelectContent>
          </Select>
        </SettingsItem>
      </div>

      <div className="border-b border-border py-4">
        <SettingsItem entry={IMPORT_HARNESS_ENTRY} className={ROW_CLASS}>
          <span className="text-ui font-normal md:font-medium">Harness</span>
          <Select
            value={source}
            onValueChange={(v) => setSource(v as ImportSourceSelector)}
            disabled={importing}
          >
            <SelectTrigger
              {...settingsControlProps(IMPORT_HARNESS_ENTRY, "harness")}
              className="w-full sm:w-56 sm:shrink-0"
              data-testid="import-source-select"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent {...settingsOverlayProps(IMPORT_HARNESS_ENTRY, "harness")}>
              {IMPORT_SOURCES.filter((s) => mode === "recent" || s.value !== "all").map((s) => (
                <SelectItem key={s.value} value={s.value} data-testid={`import-source-${s.value}`}>
                  {s.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </SettingsItem>
      </div>

      {mode === "recent" ? (
        <div className="border-b border-border py-4">
          <SettingsItem
            entry={IMPORT_RECENT_COUNT_ENTRY}
            className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3"
          >
            <SettingsLabel
              label={source === "all" ? IMPORT_RECENT_COUNT_ALL_LABEL : IMPORT_RECENT_COUNT_LABEL}
              labelId={settingsLabelId(IMPORT_RECENT_COUNT_ENTRY)}
              descriptionId={settingsDescriptionId(IMPORT_RECENT_COUNT_ENTRY)}
              className="flex-1"
              description={IMPORT_RECENT_COUNT_ENTRY.description}
              descriptionTestId="import-limit-help"
            />
            <Select
              value={String(limit)}
              onValueChange={(v) => setLimit(Number(v))}
              disabled={importing}
            >
              <SelectTrigger
                {...settingsControlProps(IMPORT_RECENT_COUNT_ENTRY)}
                className="w-full sm:w-56 sm:shrink-0"
                data-testid="import-limit-select"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent {...settingsOverlayProps(IMPORT_RECENT_COUNT_ENTRY)}>
                {IMPORT_RECENT_LIMITS.map((n) => (
                  <SelectItem key={n} value={String(n)}>
                    {importRecentLimitLabel(n)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </SettingsItem>
        </div>
      ) : (
        <div className="border-b border-border py-4">
          <SettingsItem entry={IMPORT_SESSION_ID_ENTRY} className={ROW_CLASS}>
            <label htmlFor="import-session-id" className="text-ui font-normal md:font-medium">
              Session ID
            </label>
            <Input
              {...settingsControlProps(IMPORT_SESSION_ID_ENTRY, "sessionId")}
              id="import-session-id"
              data-testid="import-session-id"
              value={sessionId}
              disabled={importing}
              maxLength={128}
              autoComplete="off"
              placeholder="Enter a session ID"
              className="w-full sm:w-56 sm:shrink-0"
              onChange={(event) => setSessionId(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") void handleImport();
              }}
            />
          </SettingsItem>
        </div>
      )}

      {mode === "session" && (
        <div className="border-b border-border py-4">
          <SettingsItem
            entry={IMPORT_REPLACE_ENTRY}
            className="flex items-start justify-between gap-x-6 gap-y-3"
          >
            <SettingsEntryLabel entry={IMPORT_REPLACE_ENTRY} className="flex-1" />
            <Switch
              {...settingsControlProps(IMPORT_REPLACE_ENTRY)}
              data-testid="import-replace-toggle"
              checked={replaceExisting}
              disabled={importing}
              onCheckedChange={setReplaceExisting}
              className="mt-0.5 shrink-0"
              componentId="settings.import.replace_existing"
            />
          </SettingsItem>
        </div>
      )}

      <SettingsItem entry={IMPORT_RUN_ENTRY} className="flex flex-col">
        <div className="flex justify-end pt-4">
          <Button
            {...settingsControlProps(IMPORT_RUN_ENTRY, "import")}
            data-testid="import-submit"
            loading={importing}
            disabled={hostId === null || (mode === "session" && sessionId.trim().length === 0)}
            onClick={() => void handleImport()}
          >
            Import
          </Button>
        </div>
        {outcome}
      </SettingsItem>
    </div>
  );
}
