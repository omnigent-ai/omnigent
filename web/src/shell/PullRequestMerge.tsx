// The Summary tab's Merge button: its state follows GitHub's mergeStateStatus and
// auto-merge, and a click opens a confirmation where the merge method can change.
// An account that may bypass branch rules can merge a blocked PR, as on GitHub.

import { useEffect, useId, useRef, useState } from "react";
import { GitMergeIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";
import {
  useDisablePullRequestAutoMerge,
  useMergePullRequest,
  usePullRequestMergeOptions,
  useSetPullRequestPreference,
  type PullRequest,
  type PullRequestAccount,
  type PullRequestAuth,
  type PullRequestMergeMethod,
} from "@/hooks/usePullRequests";

/** Picker entries, as GitHub's merge menu names them. */
const MERGE_METHOD_LABELS: Record<PullRequestMergeMethod, string> = {
  merge: "Create a merge commit",
  squash: "Squash and merge",
  rebase: "Rebase and merge",
};

/** Button labels for each method, as on GitHub's merge button. */
export const MERGE_BUTTON_LABELS: Record<PullRequestMergeMethod, string> = {
  merge: "Merge pull request",
  squash: "Squash and merge",
  rebase: "Rebase and merge",
};

/** GitHub's green merge button. */
const MERGE_BUTTON_CLASS =
  "bg-green-600 text-white hover:bg-green-700 dark:bg-green-600 dark:hover:bg-green-500";

/** GitHub's red button for a merge that bypasses branch rules. */
const BYPASS_BUTTON_CLASS =
  "bg-red-600 text-white hover:bg-red-700 dark:bg-red-600 dark:hover:bg-red-500";

/** Blocked states an account allowed to bypass branch rules can still merge. */
const BYPASSABLE_STATES = new Set(["BLOCKED", "BEHIND"]);

/** The bypass checkbox's label, as on GitHub. */
export const BYPASS_RULES_LABEL = "Merge without waiting for requirements to be met (bypass rules)";

/** Why GitHub won't merge the PR yet, by mergeStateStatus. */
const BLOCKED_HINTS: Record<string, string> = {
  BLOCKED: "Required checks or reviews haven’t passed.",
  BEHIND: "Update the branch first.",
  DIRTY: "Resolve conflicts first.",
  DRAFT: "Mark the pull request ready for review first.",
};

/** Caveats for states GitHub still merges, by mergeStateStatus. */
const READY_HINTS: Record<string, string> = {
  UNSTABLE: "Checks that aren’t required are failing or still running.",
  HAS_HOOKS: "The repository’s pre-receive hooks run on merge and can still reject it.",
};

// After this long, a requested merge or auto-merge change the refetch hasn't shown
// (say, a PR waiting in a merge queue) stops holding the button busy.
const REFRESH_TIMEOUT_MS = 30_000;

export type MergeButtonState =
  | { kind: "auto_merge" }
  | { kind: "checking"; hint: string }
  | { kind: "blocked"; hint: string; bypassHeadSha?: string }
  | { kind: "ready"; headSha: string; hint?: string };

/** A value that clears itself after {@link REFRESH_TIMEOUT_MS}. */
function useExpiringValue<T>(): [T | null, (value: T) => void] {
  const [value, setValue] = useState<T | null>(null);
  useEffect(() => {
    if (value === null) return;
    const timer = setTimeout(() => setValue(null), REFRESH_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [value]);
  return [value, setValue];
}

/** What the Merge button shows for a PR, from its auto-merge and merge state. */
export function mergeButtonState(
  pr: Pick<PullRequest, "auto_merge" | "merge_state_status" | "head_sha">,
): MergeButtonState {
  if (pr.auto_merge) return { kind: "auto_merge" };
  const status = pr.merge_state_status;
  const mergeable = status === "CLEAN" || (!!status && status in READY_HINTS);
  if (mergeable && pr.head_sha) {
    return { kind: "ready", headSha: pr.head_sha, hint: status ? READY_HINTS[status] : undefined };
  }
  // GitHub computes the state after a push; the next poll usually has it.
  if (!status || status === "UNKNOWN" || mergeable) {
    return { kind: "checking", hint: "Checking whether it can merge…" };
  }
  return {
    kind: "blocked",
    hint: BLOCKED_HINTS[status] ?? "GitHub reports that it can’t merge yet.",
    // Unmet rules can be bypassed; conflicts and drafts can't.
    bypassHeadSha: BYPASSABLE_STATES.has(status) ? (pr.head_sha ?? undefined) : undefined,
  };
}

/** The dialog's method picker, or why there is nothing to pick. */
function MergeMethodPicker({
  options,
  method,
  disabled,
  onChange,
}: {
  options: ReturnType<typeof usePullRequestMergeOptions>;
  method: PullRequestMergeMethod | null;
  disabled: boolean;
  onChange: (method: PullRequestMergeMethod) => void;
}) {
  if (options.isPending) {
    return (
      <p role="status" className="text-ui text-muted-foreground">
        Loading merge methods…
      </p>
    );
  }
  if (options.isError) {
    return (
      <p role="alert" className="text-ui text-destructive">
        {options.error.message}
      </p>
    );
  }
  if (options.data.methods.length === 0) {
    return (
      <p role="alert" className="text-ui text-destructive">
        This repository allows no merge method.
      </p>
    );
  }
  return (
    <Select
      value={method ?? undefined}
      onValueChange={(value) => onChange(value as PullRequestMergeMethod)}
      disabled={disabled}
    >
      <SelectTrigger aria-label="Merge method" className="h-8 w-full text-ui">
        <SelectValue placeholder="Merge method" />
      </SelectTrigger>
      <SelectContent>
        {options.data.methods.map((value) => (
          <SelectItem key={value} value={value}>
            {MERGE_METHOD_LABELS[value]}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

/** The accounts a merge can run as, from the PR's info; omit when the provider can't switch. */
export type MergeAccounts = Pick<PullRequestAuth, "accounts" | "selected_account">;

/** Offers a merge-specific account choice, because read access doesn't imply merge permission. */
function MergeAccountPicker({
  options,
  selected,
  setPref,
  prUrl,
  disabled,
  onChange,
}: {
  options: PullRequestAccount[];
  selected: string | undefined;
  setPref: ReturnType<typeof useSetPullRequestPreference>;
  prUrl: string;
  disabled: boolean;
  onChange: () => void;
}) {
  return (
    <div className="flex flex-col gap-1">
      <div className="flex items-center gap-2">
        <span aria-hidden className="shrink-0 text-ui text-muted-foreground">
          Merge as
        </span>
        <Select
          // Stays controlled while no account is known, so the placeholder comes back
          // and choosing the same account again still saves it.
          value={selected ?? ""}
          onValueChange={(login) => {
            onChange();
            setPref.mutate({ account: login, pr_url: prUrl });
          }}
          disabled={disabled || setPref.isPending}
        >
          <SelectTrigger aria-label="Merge as" className="h-8 min-w-0 flex-1 text-ui">
            <SelectValue placeholder="Choose an account" />
          </SelectTrigger>
          <SelectContent>
            {options.map((account) => (
              <SelectItem key={account.login} value={account.login}>
                {account.login}
                {account.active ? " (active)" : ""}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      {setPref.isError && (
        <p role="alert" className="text-ui text-destructive">
          Couldn’t switch accounts: {setPref.error.message}
        </p>
      )}
    </div>
  );
}

/** Confirms the merge and picks its method; the head is fixed when the dialog opens. */
function PullRequestMergeDialog({
  conversationId,
  prUrl,
  pr,
  headSha,
  warning,
  accounts,
  bypassRules = false,
  unavailable = false,
  onClose,
  onMerged,
}: {
  conversationId: string;
  prUrl: string;
  pr: PullRequest;
  headSha: string;
  /** A caveat GitHub still merges with, e.g. failing optional checks. */
  warning?: string;
  accounts?: MergeAccounts;
  /** Merge before required checks and reviews pass. */
  bypassRules?: boolean;
  unavailable?: boolean;
  onClose: () => void;
  onMerged: () => void;
}) {
  const options = usePullRequestMergeOptions(conversationId, prUrl, true);
  const merge = useMergePullRequest(conversationId);
  const setPref = useSetPullRequestPreference(conversationId);
  const accountOptions = accounts?.accounts ?? [];
  // Once the dialog has offered a choice, every merge from it is bound to an account,
  // even if a refetch later lists fewer accounts (an account lookup can fail alone).
  const [accountBound, setAccountBound] = useState(accountOptions.length > 1);
  if (!accountBound && accountOptions.length > 1) setAccountBound(true);
  // The host saved (or is saving) this account; the info refetch catches up after.
  const requestedAccount =
    setPref.isPending || setPref.isSuccess ? setPref.variables?.account : undefined;
  const shownAccount = requestedAccount ?? accounts?.selected_account ?? undefined;
  // What "Merge as" shows, which the merge runs as. An account the picker no longer
  // lists can't be shown, so it can't be merged as either.
  const mergeAccount =
    accountBound && accountOptions.some((account) => account.login === shownAccount)
      ? shownAccount
      : undefined;
  const [chosen, setChosen] = useState<PullRequestMergeMethod | null>(null);
  const methods = options.data?.methods ?? [];
  const method = chosen && methods.includes(chosen) ? chosen : (options.data?.default ?? null);

  const methodLabel = bypassRules
    ? "Bypass rules and merge"
    : method
      ? MERGE_BUTTON_LABELS[method]
      : "Merge pull request";
  const confirmLabel = merge.isPending ? "Merging…" : methodLabel;

  // `isPending` updates after a render, so a fast second click needs this guard.
  const submitting = useRef(false);
  // E.g. after a failed switch, until the info refetch says which account is saved.
  const accountUnknown = accountBound && !mergeAccount;
  const confirm = () => {
    if (!method || unavailable || setPref.isPending || accountUnknown || submitting.current) {
      return;
    }
    submitting.current = true;
    merge.mutate(
      { prUrl, mergeMethod: method, expectedHead: headSha, account: mergeAccount, bypassRules },
      {
        onSuccess: () => {
          onMerged();
          onClose();
        },
        onSettled: () => {
          submitting.current = false;
        },
      },
    );
  };

  return (
    <Dialog
      open
      // Keep the dialog up while a merge is in flight so its outcome stays visible,
      // and while an account switch saves, so a reopened dialog can't race it.
      onOpenChange={(next) => !next && !merge.isPending && !setPref.isPending && onClose()}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Merge pull request #{pr.number}?</DialogTitle>
          <DialogDescription>
            {pr.title} will be merged into{" "}
            <span className="font-mono text-foreground">{pr.base_ref ?? "its base branch"}</span>.
            This can’t be undone.
          </DialogDescription>
        </DialogHeader>
        {bypassRules && (
          <p role="note" className="text-ui text-destructive">
            This merges without waiting for required checks and reviews, bypassing the branch’s
            rules.
          </p>
        )}
        {warning && (
          <p role="note" className="text-ui text-amber-700 dark:text-amber-400">
            {warning}
          </p>
        )}
        <MergeMethodPicker
          options={options}
          method={method}
          disabled={merge.isPending}
          onChange={setChosen}
        />
        {accountBound && (
          <MergeAccountPicker
            options={accountOptions}
            selected={mergeAccount}
            setPref={setPref}
            prUrl={prUrl}
            disabled={merge.isPending || unavailable}
            // The refusal was the previous account's.
            onChange={merge.reset}
          />
        )}
        {merge.isError && (
          <p role="alert" className="text-ui text-destructive">
            {merge.error.message}
          </p>
        )}
        <DialogFooter>
          <Button
            variant="outline"
            disabled={merge.isPending || setPref.isPending}
            onClick={onClose}
          >
            Cancel
          </Button>
          <Button
            className={bypassRules ? BYPASS_BUTTON_CLASS : MERGE_BUTTON_CLASS}
            disabled={
              !method || unavailable || merge.isPending || setPref.isPending || accountUnknown
            }
            onClick={confirm}
          >
            {merge.isPending && <Spinner aria-hidden />}
            {confirmLabel}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Auto-merge is on: say so, and let the user turn it off. */
function PullRequestAutoMerge({
  conversationId,
  prUrl,
  pr,
}: {
  conversationId: string;
  prUrl: string;
  pr: PullRequest;
}) {
  const disable = useDisablePullRequestAutoMerge(conversationId);
  // The auto-merge GitHub turned off; it shows as on here until the refetch lands.
  const [disabledAt, setDisabledAt] = useExpiringValue<string>();
  const enabledAt = pr.auto_merge?.enabled_at ?? "";
  const busy = disable.isPending || disabledAt === enabledAt;
  // `isPending` updates after a render, so a fast second click needs this guard.
  const submitting = useRef(false);
  const disableAutoMerge = () => {
    if (busy || submitting.current) return;
    submitting.current = true;
    disable.mutate(prUrl, {
      onSuccess: () => setDisabledAt(enabledAt),
      onSettled: () => {
        submitting.current = false;
      },
    });
  };
  return (
    <>
      <Button size="sm" variant="outline" disabled={busy} onClick={disableAutoMerge}>
        {busy && <Spinner aria-hidden />}
        Disable auto-merge
      </Button>
      <span className="text-ui text-muted-foreground">
        This pull request will <strong className="text-foreground">merge automatically</strong> when
        all requirements are met.
      </span>
      {disable.isError && (
        <p role="alert" className="w-full text-ui text-destructive">
          {disable.error.message}
        </p>
      )}
    </>
  );
}

export function PullRequestMerge({
  conversationId,
  prUrl,
  pr,
  accounts,
  compact = false,
  showTrigger = true,
  unavailable = false,
}: {
  compact?: boolean;
  showTrigger?: boolean;
  unavailable?: boolean;
  conversationId: string;
  prUrl: string;
  pr: PullRequest;
  /** The accounts the dialog offers to merge as; omit when the provider can't switch. */
  accounts?: MergeAccounts;
}) {
  // The full button uses the default method; compact rows load methods on confirmation.
  const options = usePullRequestMergeOptions(conversationId, prUrl, !pr.auto_merge && !compact);
  // The head the user confirms, kept while the dialog is open even if a poll moves it.
  const [confirming, setConfirming] = useState<{ headSha: string; bypassRules: boolean } | null>(
    null,
  );
  const confirmingHead = confirming?.headSha ?? null;
  const [bypassChecked, setBypassChecked] = useState(false);
  const bypassId = useId();
  // GitHub accepted a merge of this head; the PR stays open here until the refetch lands.
  const [mergedHead, setMergedHead] = useExpiringValue<string>();

  if (pr.auto_merge && !confirmingHead) {
    if (!showTrigger) return null;
    return (
      <section className="flex flex-wrap items-center gap-2" aria-label="Merge">
        <PullRequestAutoMerge conversationId={conversationId} prUrl={prUrl} pr={pr} />
      </section>
    );
  }
  if (!showTrigger && !confirmingHead) return null;
  const state: MergeButtonState =
    mergedHead && mergedHead === pr.head_sha
      ? { kind: "checking", hint: "Merge requested. Refreshing…" }
      : mergeButtonState(pr);
  const defaultMethod = options.data?.default;
  // A blocked PR the viewer may merge anyway, as GitHub's bypass checkbox offers.
  const bypassHead =
    !compact && state.kind === "blocked" && options.data?.can_bypass
      ? (state.bypassHeadSha ?? null)
      : null;
  const bypassing = bypassHead !== null && bypassChecked;
  const triggerHead = state.kind === "ready" ? state.headSha : bypassing ? bypassHead : null;
  const label = compact
    ? mergedHead === pr.head_sha
      ? "Merging…"
      : "Merge"
    : defaultMethod
      ? MERGE_BUTTON_LABELS[defaultMethod]
      : "Merge pull request";
  return (
    <section className="flex flex-wrap items-center gap-2" aria-label="Merge">
      {showTrigger && (
        <Button
          size="sm"
          variant={!compact && triggerHead ? "default" : "outline"}
          className={cn(
            compact
              ? "border-green-600 text-green-700 hover:bg-green-500/10 dark:text-green-400"
              : state.kind === "ready"
                ? MERGE_BUTTON_CLASS
                : bypassing && BYPASS_BUTTON_CLASS,
          )}
          disabled={unavailable || !triggerHead}
          onClick={() =>
            !unavailable &&
            triggerHead &&
            setConfirming({ headSha: triggerHead, bypassRules: state.kind !== "ready" })
          }
        >
          {state.kind === "checking" ? <Spinner aria-hidden /> : <GitMergeIcon aria-hidden />}
          {label}
        </Button>
      )}
      {!compact && "hint" in state && (
        <span className="text-ui text-muted-foreground">{state.hint}</span>
      )}
      {showTrigger && bypassHead && (
        <div className="flex w-full items-center gap-2">
          <Checkbox
            id={bypassId}
            checked={bypassChecked}
            disabled={unavailable}
            onCheckedChange={(checked) => setBypassChecked(checked === true)}
          />
          <label htmlFor={bypassId} className="cursor-pointer text-ui text-muted-foreground">
            {BYPASS_RULES_LABEL}
          </label>
        </div>
      )}
      {confirming && (
        <PullRequestMergeDialog
          conversationId={conversationId}
          prUrl={prUrl}
          pr={pr}
          headSha={confirming.headSha}
          bypassRules={confirming.bypassRules}
          unavailable={unavailable}
          accounts={accounts}
          warning={state.kind === "ready" ? state.hint : undefined}
          onMerged={() => setMergedHead(confirming.headSha)}
          onClose={() => setConfirming(null)}
        />
      )}
    </section>
  );
}
