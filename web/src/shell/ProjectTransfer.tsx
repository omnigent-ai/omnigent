// Handing a project to another member: the owner offers it, and the member accepts
// or declines it here. Only the two of them see the offer.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowRightLeftIcon } from "lucide-react";
import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCliServerUrl } from "@/lib/host";
import {
  getProject,
  getProjectTransfer,
  listProjectShares,
  offerProjectTransfer,
  type ProjectTransfer,
  type ProjectTransferState,
  resolveProjectTransfer,
} from "@/lib/projectsApi";
import { ConnectHostInstructions } from "./NewChatDialog";

export function projectTransferKey(projectId: string) {
  return ["project-transfer", projectId] as const;
}

function expiryDate(transfer: ProjectTransfer): string {
  return new Date(transfer.expires_at * 1000).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
  });
}

/** What changes for everyone when the recipient accepts, shown to both sides. */
function HandoverSummary({ transfer }: { transfer: ProjectTransfer }) {
  return (
    <ul className="list-disc space-y-1 pl-5 text-muted-foreground text-sm">
      <li>
        {transfer.to_user_id} becomes the owner: the mandate, the product approvers, sign-offs,
        Managers and deleting the project move to them.
      </li>
      <li>
        {transfer.old_owner_role === "leave"
          ? `${transfer.from_user_id} leaves the project. Their sessions in it leave with them, except the Lead's and the roles', which the new owner can still read.`
          : `${transfer.from_user_id} stays as a Manager.`}{" "}
        {transfer.keep_old_owner_approver
          ? "They stay a product approver."
          : "They stop being a product approver."}
      </li>
      <li>
        The Lead and roles start fresh sessions on the new owner's own host. The old ones are
        archived with their history.
      </li>
      <li>
        {transfer.from_user_id}'s automations here are paused, and a Slack link has to be linked
        again by the new owner. Nobody's sign-in or computer changes hands.
      </li>
    </ul>
  );
}

function errorText(...errors: (Error | null)[]): string | null {
  const error = errors.find((entry) => entry !== null);
  return error ? error.message : null;
}

/** The owner's form for offering the project to a member. */
function OfferForm({ projectId, onDone }: { projectId: string; onDone: () => void }) {
  const queryClient = useQueryClient();
  const shares = useQuery({
    queryKey: ["project-shares", projectId],
    queryFn: () => listProjectShares(projectId),
  });
  const [recipient, setRecipient] = useState("");
  const [leave, setLeave] = useState(false);
  const [keepApprover, setKeepApprover] = useState(true);
  const leaveId = useId();
  const approverId = useId();
  const offer = useMutation({
    mutationFn: () =>
      offerProjectTransfer(projectId, {
        user_id: recipient,
        old_owner_role: leave ? "leave" : "manager",
        keep_old_owner_approver: keepApprover,
      }),
    onSuccess: (state) => {
      queryClient.setQueryData(projectTransferKey(projectId), state);
      onDone();
    },
  });
  const members = shares.data?.data ?? [];
  if (shares.isSuccess && members.length === 0) {
    return (
      <p className="text-muted-foreground text-sm">
        Share the project with someone first; only a member can become its owner.
      </p>
    );
  }
  return (
    <form
      className="flex flex-col gap-3 rounded-md border p-3"
      data-testid="project-transfer-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (recipient) offer.mutate();
      }}
    >
      <Select value={recipient} onValueChange={setRecipient}>
        <SelectTrigger size="sm" aria-label="New owner" data-testid="project-transfer-recipient">
          <SelectValue placeholder="Choose a member" />
        </SelectTrigger>
        <SelectContent>
          {members.map((share) => (
            <SelectItem key={share.user_id} value={share.user_id}>
              {share.user_id}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <div className="flex items-center gap-2 text-sm">
        <Checkbox
          id={leaveId}
          checked={leave}
          onCheckedChange={(checked) => setLeave(checked === true)}
          data-testid="project-transfer-leave"
        />
        <label htmlFor={leaveId} className="cursor-pointer">
          Leave the project once they accept (otherwise you stay as a Manager)
        </label>
      </div>
      <div className="flex items-center gap-2 text-sm">
        <Checkbox
          id={approverId}
          checked={keepApprover}
          onCheckedChange={(checked) => setKeepApprover(checked === true)}
          data-testid="project-transfer-keep-approver"
        />
        <label htmlFor={approverId} className="cursor-pointer">
          Keep me as a product approver
        </label>
      </div>
      <p className="text-muted-foreground text-sm">
        The new owner will see the project's session history. They accept in the app within 7 days,
        and you can withdraw the offer until then.
      </p>
      {offer.isError && (
        <p className="text-destructive text-sm" role="alert">
          {(offer.error as Error).message}
        </p>
      )}
      <div className="flex gap-2">
        <Button
          type="submit"
          size="sm"
          loading={offer.isPending}
          disabled={!recipient}
          data-testid="project-transfer-send"
        >
          Send offer
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={onDone}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

/** The recipient's view of an offer: accept once nothing blocks it, or decline. */
function RecipientCard({
  projectId,
  state,
  transfer,
}: {
  projectId: string;
  state: ProjectTransferState;
  transfer: ProjectTransfer;
}) {
  const queryClient = useQueryClient();
  const [newName, setNewName] = useState("");
  const [showHost, setShowHost] = useState(false);
  const noHost = state.accept_blockers.includes("no_host");
  const nameTaken = state.accept_blockers.includes("name_taken");
  const resolve = useMutation({
    mutationFn: (action: "accept" | "decline") =>
      resolveProjectTransfer(
        projectId,
        transfer.id,
        action,
        action === "accept" && nameTaken ? newName.trim() : undefined,
      ),
    onSuccess: (next) => {
      queryClient.setQueryData(projectTransferKey(projectId), next);
      void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
      void queryClient.invalidateQueries({ queryKey: ["project-shares", projectId] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });
  return (
    <div
      className="flex flex-col gap-3 rounded-md border border-primary/40 p-3"
      data-testid="project-transfer-offer"
    >
      <p className="text-sm">
        <span className="font-medium">{transfer.from_user_id}</span> offered you ownership of this
        project. The offer is open until {expiryDate(transfer)}.
      </p>
      <HandoverSummary transfer={transfer} />
      {nameTaken && (
        <Input
          value={newName}
          onChange={(event) => setNewName(event.target.value)}
          placeholder="A new name for it"
          aria-label="New project name"
          data-testid="project-transfer-new-name"
        />
      )}
      {noHost && (
        <div className="flex flex-col gap-2 text-sm" data-testid="project-transfer-no-host">
          <p>
            Connect your Omnigent host first, so the project's Lead and roles can run on it.{" "}
            <button
              type="button"
              className="text-primary underline"
              onClick={() => setShowHost((open) => !open)}
            >
              {showHost ? "Hide how" : "Show how"}
            </button>
          </p>
          {showHost && <ConnectHostInstructions serverUrl={getCliServerUrl()} />}
        </div>
      )}
      {resolve.isError && (
        <p className="text-destructive text-sm" role="alert">
          {(resolve.error as Error).message}
        </p>
      )}
      <div className="flex gap-2">
        <Button
          type="button"
          size="sm"
          loading={resolve.isPending && resolve.variables === "accept"}
          disabled={noHost || (nameTaken && newName.trim() === "") || resolve.isPending}
          onClick={() => resolve.mutate("accept")}
          data-testid="project-transfer-accept"
        >
          Accept ownership
        </Button>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          loading={resolve.isPending && resolve.variables === "decline"}
          disabled={resolve.isPending}
          onClick={() => resolve.mutate("decline")}
          data-testid="project-transfer-decline"
        >
          Decline
        </Button>
      </div>
    </div>
  );
}

/**
 * The settings dialog's ownership section. The owner offers the project to a member
 * or withdraws an open offer; the member it was offered to accepts or declines it.
 */
export function ProjectTransferSection({ projectId }: { projectId: string }) {
  const info = useServerInfo();
  const available = info !== "loading" && info.project_transfers === true;
  const queryClient = useQueryClient();
  const project = useQuery({
    queryKey: ["project", projectId],
    queryFn: () => getProject(projectId),
    staleTime: 30_000,
  });
  const state = useQuery({
    queryKey: projectTransferKey(projectId),
    queryFn: () => getProjectTransfer(projectId),
    enabled: available,
  });
  const [offering, setOffering] = useState(false);
  const withdraw = useMutation({
    mutationFn: (transferId: string) => resolveProjectTransfer(projectId, transferId, "withdraw"),
    onSuccess: (next) => queryClient.setQueryData(projectTransferKey(projectId), next),
  });
  // Accepting again finishes a handover that was interrupted, e.g. by a server restart.
  const finish = useMutation({
    mutationFn: (transferId: string) => resolveProjectTransfer(projectId, transferId, "accept"),
    onSuccess: (next) => queryClient.setQueryData(projectTransferKey(projectId), next),
  });
  if (!available || !project.data || !state.data) return null;
  const isOwner = project.data.shared !== true;
  const transfer = state.data.transfer;
  const open = transfer?.status === "offered" ? transfer : null;
  const accepted = transfer?.status === "accepted" && isOwner ? transfer : null;
  if (!isOwner && open === null) return null;
  return (
    <section className="flex flex-col gap-2 border-t pt-4" data-testid="project-transfer">
      <div className="flex items-center gap-2">
        <ArrowRightLeftIcon className="size-4 text-muted-foreground" />
        <h3 className="font-medium text-ui">Ownership</h3>
      </div>
      {accepted && accepted.summary?.handover_complete !== true ? (
        <div className="flex flex-col gap-2" data-testid="project-transfer-unfinished">
          <p className="text-sm">
            You own this project, but handing it over didn't finish: the old owner's Lead, roles or
            automations may still be running.
          </p>
          {errorText(finish.error) && (
            <p className="text-destructive text-sm" role="alert">
              {errorText(finish.error)}
            </p>
          )}
          <div>
            <Button
              type="button"
              size="sm"
              loading={finish.isPending}
              onClick={() => finish.mutate(accepted.id)}
              data-testid="project-transfer-finish"
            >
              Finish the handover
            </Button>
          </div>
        </div>
      ) : accepted ? (
        <p className="text-sm" role="status" data-testid="project-transfer-accepted">
          You own this project now. Its Lead and roles start on your host the next time they're
          needed. Paused automations and the Slack link wait for you to set them up again.
        </p>
      ) : open && !isOwner ? (
        <RecipientCard projectId={projectId} state={state.data} transfer={open} />
      ) : open ? (
        <div className="flex flex-col gap-2" data-testid="project-transfer-pending">
          <p className="text-sm">
            You offered ownership to <span className="font-medium">{open.to_user_id}</span>. They
            have until {expiryDate(open)} to accept.
          </p>
          <HandoverSummary transfer={open} />
          {errorText(withdraw.error) && (
            <p className="text-destructive text-sm" role="alert">
              {errorText(withdraw.error)}
            </p>
          )}
          <div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              loading={withdraw.isPending}
              onClick={() => withdraw.mutate(open.id)}
              data-testid="project-transfer-withdraw"
            >
              Withdraw offer
            </Button>
          </div>
        </div>
      ) : offering ? (
        <OfferForm projectId={projectId} onDone={() => setOffering(false)} />
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="text-muted-foreground text-sm">
            Hand this project to one of its members. They become the owner once they accept.
          </p>
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => setOffering(true)}
            data-testid="project-transfer-start"
          >
            Transfer ownership
          </Button>
        </div>
      )}
    </section>
  );
}

/**
 * A line above the project's views for the member an ownership offer is waiting on,
 * so they find it without opening the settings. Nothing shows for anyone else.
 */
export function ProjectTransferBanner({
  projectId,
  onReview,
}: {
  projectId: string;
  onReview: () => void;
}) {
  const info = useServerInfo();
  const available = info !== "loading" && info.project_transfers === true;
  const project = useQuery({
    queryKey: ["project", projectId],
    queryFn: () => getProject(projectId),
    staleTime: 30_000,
    enabled: available,
  });
  const state = useQuery({
    queryKey: projectTransferKey(projectId),
    queryFn: () => getProjectTransfer(projectId),
    enabled: available && project.data?.shared === true,
    staleTime: 60_000,
  });
  const offer = state.data?.transfer;
  if (!available || project.data?.shared !== true || offer?.status !== "offered") return null;
  return (
    <div
      className="mb-2 flex flex-wrap items-center justify-between gap-2 rounded-md border border-primary/40 bg-primary/5 px-3 py-2 text-sm"
      role="status"
      data-testid="project-transfer-banner"
    >
      <span>
        <span className="font-medium">{offer.from_user_id}</span> offered you ownership of this
        project, open until {expiryDate(offer)}.
      </span>
      <Button type="button" size="sm" variant="outline" onClick={onReview}>
        Review the offer
      </Button>
    </div>
  );
}
