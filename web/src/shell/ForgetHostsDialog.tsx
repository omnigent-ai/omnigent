import { useState } from "react";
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
import { useForgetHost, type Host } from "@/hooks/useHosts";
import { ApiError } from "@/lib/sessionsApi";

interface ForgetHostsDialogProps {
  /** Offline hosts the user connected; the server refuses any other. */
  hosts: Host[];
  onClose: () => void;
}

function refusalText(error: unknown): string {
  // The server's own refusals say what to do next, e.g. which automation to move.
  if (error instanceof ApiError && error.code !== null && error.status < 500) return error.message;
  if (error instanceof ApiError) return "The server couldn't forget this host. Try again.";
  return "Couldn't reach the server. Check your connection and try again.";
}

/** Removes the offline hosts the user picks, showing what happened to each. */
export function ForgetHostsDialog({ hosts, onClose }: ForgetHostsDialogProps) {
  const forget = useForgetHost();
  // The rows stay as they were on opening, so no host vanishes with its result.
  const [listed] = useState(hosts);
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set());
  const [forgotten, setForgotten] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<Readonly<Record<string, string>>>({});
  const [forgetting, setForgetting] = useState(false);
  const canForget = (hostId: string) =>
    !forgotten.has(hostId) && hosts.some((host) => host.host_id === hostId);
  const selected = listed.filter(({ host_id }) => picked.has(host_id) && canForget(host_id));
  // A host that reconnects and drops off again must be picked again.
  if (selected.length < picked.size) setPicked(new Set(selected.map((host) => host.host_id)));

  const toggle = (hostId: string, on: boolean) => {
    const next = new Set(picked);
    if (on) next.add(hostId);
    else next.delete(hostId);
    setPicked(next);
  };

  const confirm = async () => {
    setForgetting(true);
    setErrors({});
    const done = new Set(forgotten);
    const refused: Record<string, string> = {};
    await Promise.all(
      selected.map(async ({ host_id }) => {
        try {
          await forget.mutateAsync(host_id);
          done.add(host_id);
        } catch (error) {
          refused[host_id] = refusalText(error);
        }
      }),
    );
    setForgetting(false);
    if (Object.keys(refused).length === 0) return onClose();
    setForgotten(done);
    setErrors(refused);
  };

  return (
    <Dialog open onOpenChange={(open) => !open && !forgetting && onClose()}>
      <DialogContent data-testid="forget-hosts-dialog" showCloseButton={!forgetting}>
        <DialogHeader>
          <DialogTitle>Forget offline hosts</DialogTitle>
          <DialogDescription>
            Removes machines you no longer use. Their sessions keep their history and can continue
            on another host, but you&apos;ll choose a working directory again. A forgotten machine
            comes back if Omnigent runs on it again.
          </DialogDescription>
        </DialogHeader>
        <ul
          className="-mx-2 max-h-64 overflow-y-auto"
          aria-label="Offline hosts"
          aria-busy={forgetting}
        >
          {listed.map(({ host_id, name }) => {
            const error = errors[host_id];
            const available = canForget(host_id);
            const status = forgotten.has(host_id)
              ? "Forgotten"
              : available
                ? null
                : "No longer available";
            const noteId = `forget-host-note-${host_id}`;
            return (
              <li key={host_id}>
                <div className="flex items-center gap-2 rounded-md pr-2 text-sm hover:bg-muted">
                  <label className="mobile-touch-target flex min-w-0 flex-1 cursor-pointer items-center gap-2 py-1.5 pl-2 has-data-disabled:cursor-default">
                    <Checkbox
                      checked={available && picked.has(host_id)}
                      disabled={forgetting || !available}
                      onCheckedChange={(on) => toggle(host_id, on === true)}
                      aria-describedby={error || status ? noteId : undefined}
                    />
                    <span className="min-w-0 flex-1 break-words">{name}</span>
                  </label>
                  {status && !error && (
                    <span
                      id={noteId}
                      role="status"
                      className="shrink-0 text-xs text-muted-foreground"
                    >
                      {status}
                    </span>
                  )}
                </div>
                {error && (
                  <p
                    id={noteId}
                    role="alert"
                    className="pr-2 pb-1.5 pl-8 text-sm break-words text-destructive"
                  >
                    {error}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
        <DialogFooter>
          <Button
            type="button"
            variant="outline"
            className="mobile-touch-target"
            onClick={onClose}
            disabled={forgetting}
          >
            {forgotten.size > 0 ? "Done" : "Cancel"}
          </Button>
          <Button
            type="button"
            variant="destructive"
            className="mobile-touch-target"
            onClick={() => void confirm()}
            disabled={forgetting || selected.length === 0}
          >
            {forgetting
              ? "Forgetting…"
              : selected.length > 1
                ? `Forget ${selected.length} hosts`
                : "Forget host"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
