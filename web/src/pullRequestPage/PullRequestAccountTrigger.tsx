// The header's top-right account: the GitHub login the PR's changes use, from the host of the
// session that changes it. Where that host offers several accounts, its menu switches the
// account it saves for the repository, which every session on that host then uses.

import { useQueryClient } from "@tanstack/react-query";
import { ChevronDownIcon, UserRoundIcon } from "lucide-react";
import { useSyncExternalStore } from "react";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { SessionFreePullRequestScope } from "@/hooks/sessionFreePullRequestScope";
import {
  pullRequestRepositoryChangesHeld,
  subscribePullRequestStateHolds,
} from "@/lib/pullRequestStateHolds";
import { cn } from "@/lib/utils";
import {
  accountRecoveryOffered,
  accountSwitchingOffered,
  type NormalizedPullRequestInfo,
  useSetPullRequestPreference,
} from "@/newPullRequestPage/hooks/usePullRequests";
import { pullRequestReadSessionOf } from "@/newPullRequestPage/hooks/pullRequestReadSession";

import { DESCRIBED_MENU_CONTENT_CLASS, DescribedMenuRadioItem } from "./describedMenuItems";
import { usePullRequestMethodServed } from "./pullRequestPageRoute";
import {
  forgetRepositoryAccounts,
  repositoryKeyOfUrl,
  repositoryWritesUnresolved,
  shownLogin,
} from "./pullRequestAccountScope";

/** What the header's account reads: the PR, the session that changes it, and its host's info. */
export interface PullRequestHeaderAccount {
  /** The session the PR's reads and changes go through, never a session-free view's scope. */
  changeSession: string;
  prUrl: string;
  /** `owner/name`, as the menu's heading names the repository the choice is saved for. */
  repository: string;
  info: Pick<NormalizedPullRequestInfo, "auth" | "capabilities">;
}

/**
 * The header's account for `prUrl`, the PR its read was made for: through the session its reads go
 * through, the linking session in a session-free view, never that view's scope. None where no PR
 * was read or no session reads it, since a session's own read names its workspace's account.
 *
 * @param standIn - The session's read shows while the PR's own loads: its account isn't the PR's.
 */
export function headerAccountFor({
  conversationId,
  sessionFree,
  prUrl,
  repository,
  info,
  standIn = false,
}: {
  conversationId: string;
  sessionFree: SessionFreePullRequestScope | null;
  prUrl: string | undefined;
  repository: string;
  info: PullRequestHeaderAccount["info"];
  standIn?: boolean;
}): PullRequestHeaderAccount | undefined {
  if (!prUrl) return undefined;
  const changeSession = pullRequestReadSessionOf({ conversationId, prUrl, sessionFree });
  if (!changeSession) return undefined;
  // A stand-in names no account and offers none to switch to, until the PR's own read answers.
  const shown = standIn
    ? { ...info, auth: { ...info.auth, selected_account: null, accounts: null } }
    : info;
  return { changeSession, prUrl, repository, info: shown };
}

export const ACCOUNT_UNKNOWN = "Account unknown";
/** A repository name longer than this is cut in the menu's heading. */
const REPOSITORY_SHOWN_LENGTH = 80;

/** The header's account text at each fit, measured by the header's sizers. */
export function accountTriggerText(login: string | null, fit: "full" | "short" | "icon"): string {
  if (fit === "icon") return "";
  if (!login) return ACCOUNT_UNKNOWN;
  return fit === "short" && login.length > 6 ? `@${login.slice(0, 5)}…` : `@${login}`;
}

/** The menu's heading: the repository and host the choice is saved for, cut where it's long. */
export function accountScopeHeading(repository: string): string {
  const shown =
    repository.length > REPOSITORY_SHOWN_LENGTH
      ? `${repository.slice(0, REPOSITORY_SHOWN_LENGTH - 1)}…`
      : repository;
  return `For ${shown} on this session’s host`;
}

function useRepositoryChangesHeld(prUrl: string): boolean {
  const repository = repositoryKeyOfUrl(prUrl);
  return useSyncExternalStore(
    subscribePullRequestStateHolds,
    () => repository !== null && pullRequestRepositoryChangesHeld(repository),
    () => false,
  );
}

/** The part of either page's preference mutation an account switch uses. */
interface AccountPreferenceMutation {
  isPending: boolean;
  mutate: (
    body: { account: string; pr_url?: string },
    options: { onSettled: (data: unknown, error: unknown) => void },
  ) => void;
}

/**
 * Switching the account the host saves for `prUrl`'s repository, as the header and both recovery
 * screens do. It waits while a write to the repository is unresolved, and checks again at the
 * choice. Settled, every other session on that host reading the repository forgets its account.
 */
export function useRepositoryAccountSwitch(
  session: string,
  prUrl: string | undefined,
  setPreference: AccountPreferenceMutation,
): { held: boolean; busy: boolean; choose: (account: string) => void } {
  const queryClient = useQueryClient();
  const stateHeld = useRepositoryChangesHeld(prUrl ?? "");
  // Read again each render, as the menu opens, and at the choice: other stores hold writes too.
  const held = prUrl !== undefined && (stateHeld || repositoryWritesUnresolved(queryClient, prUrl));
  const choose = (account: string) => {
    if (prUrl !== undefined && repositoryWritesUnresolved(queryClient, prUrl)) return;
    setPreference.mutate(
      { account, pr_url: prUrl },
      {
        // A failed reply may still have saved it, so this session's own account is forgotten too.
        onSettled: (_info, error) => {
          if (prUrl === undefined) return;
          forgetRepositoryAccounts(queryClient, {
            session,
            prUrl,
            keep: error ? undefined : { session, prUrl },
          });
        },
      },
    );
  };
  return { held, busy: setPreference.isPending || held, choose };
}

export const ACCOUNT_TRIGGER_CLASS =
  "flex h-6 max-w-full min-w-0 items-center gap-1 rounded-md px-1.5 text-ui whitespace-nowrap";

/** The trigger's face: the account icon, then its login as the fit allows. */
export function AccountTriggerFace({
  login,
  fit,
  menu,
}: {
  login: string | null;
  fit: "full" | "short" | "icon";
  menu: boolean;
}) {
  const text = accountTriggerText(login, fit === "short" ? "full" : fit);
  return (
    <>
      <UserRoundIcon aria-hidden className="size-3.5 shrink-0" />
      {/* The live trigger truncates to fit; only the sizers measure the short text. */}
      {text && <span className="min-w-0 truncate">{text}</span>}
      {menu && <ChevronDownIcon aria-hidden className="size-3 shrink-0" />}
    </>
  );
}

/** What the header's account control says: a signed-out choice, the account in use, or neither. */
function triggerName(signedOut: string | null, login: string | null): string {
  if (signedOut) return `@${signedOut} isn’t signed in on this host`;
  if (login) return `Changes as @${login}`;
  return "Changes as an account not known yet";
}

export function PullRequestAccountTrigger({
  account,
  fit,
}: {
  account: PullRequestHeaderAccount;
  fit: "full" | "short" | "icon";
}) {
  const { changeSession, prUrl, repository, info } = account;
  const setPreference = useSetPullRequestPreference(changeSession);
  const served = usePullRequestMethodServed(changeSession, "setPullRequestAccount");
  const { held, busy, choose } = useRepositoryAccountSwitch(changeSession, prUrl, setPreference);
  const login = shownLogin(info.auth.selected_account);
  // A chosen account the host can't sign in as is named, but never as the account in use.
  const signedOut = shownLogin(info.auth.unavailable_account);
  const accounts = (info.auth.accounts ?? []).filter((option) => shownLogin(option.login));
  // A signed-out choice isn't among gh's accounts, so even its only one is a way back.
  const switchable = signedOut
    ? accountRecoveryOffered(info, served) && accounts.length > 0
    : accountSwitchingOffered(info, served) && accounts.length > 1;
  const name = triggerName(signedOut, login);
  const tone = signedOut ? "text-warning" : "text-muted-foreground";
  if (!switchable) {
    return (
      <span title={name} aria-label={name} className={cn(ACCOUNT_TRIGGER_CLASS, tone)}>
        <AccountTriggerFace login={signedOut ?? login} fit={fit} menu={false} />
      </span>
    );
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={`${name}. Change`}
        title={name}
        className={cn(
          ACCOUNT_TRIGGER_CLASS,
          tone,
          "hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none data-[state=open]:bg-muted data-[state=open]:text-foreground",
        )}
      >
        <AccountTriggerFace login={signedOut ?? login} fit={fit} menu />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className={DESCRIBED_MENU_CONTENT_CLASS}>
        <DropdownMenuLabel className="text-xs font-normal whitespace-normal">
          {accountScopeHeading(repository)}
        </DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={login ?? undefined}
          onValueChange={(chosen) => {
            if (!busy && chosen !== login) choose(chosen);
          }}
        >
          {accounts.map((option) => (
            <DescribedMenuRadioItem
              key={option.login}
              value={option.login}
              disabled={busy}
              description={held ? "Waiting for a change to this repository to settle" : undefined}
            >
              @{option.login}
            </DescribedMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        {setPreference.isError && (
          <p role="alert" className="px-2 py-1 text-ui text-destructive">
            Couldn’t switch accounts. Nothing changes until it’s read again.
          </p>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
