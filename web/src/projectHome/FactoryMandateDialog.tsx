// A Factory project's mandate in its own dialog: rendered for everyone who can read the
// project, and written by its owner and Managers. The server decides who may save.

import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { factoryKeys, updateMandate, writeErrorMessage } from "@/lib/factoryApi";
import { teamAccess } from "./FactoryTeamDialog";
import { readFactorySettings } from "./useFactoryProject";

/** Most UTF-8 bytes a mandate may hold; mirrors `PROJECT_MANDATE_MAX_BYTES` on the server. */
export const MANDATE_MAX_BYTES = 32_000;
/** Most characters a mandate may take once stored as JSON; mirrors `PROJECT_MANDATE_MAX_STORED`. */
export const MANDATE_MAX_STORED = 40_000;
/** Past this size every session's instructions grow noticeably, so the dialog says so. */
const MANDATE_LARGE_BYTES = 16_000;

const encoder = new TextEncoder();
const SHORT_ESCAPES = new Set(['"', "\\", "\n", "\r", "\t", "\b", "\f"]);

/** The mandate's length as the server stores it: JSON with everything but printable ASCII escaped. */
function storedLength(text: string): number {
  let length = 2;
  for (const character of text) {
    const code = character.codePointAt(0) ?? 0;
    if (SHORT_ESCAPES.has(character)) length += 2;
    else if (code >= 0x20 && code <= 0x7e) length += 1;
    else length += code > 0xffff ? 12 : 6;
  }
  return length;
}

// Document-scale headings for a long mandate: distinct from body text, but sized for a dialog.
const MANDATE_PREVIEW_CLASS =
  "text-sm [&_[data-streamdown=heading-1]]:text-lg [&_[data-streamdown=heading-2]]:text-base [&_[data-streamdown=heading-3]]:text-sm [&_[data-streamdown^=heading]]:mt-5 [&_[data-streamdown^=heading]]:mb-1.5";

/** The mandate as first read, and whether the caller may change it. */
interface LoadedMandate {
  mandate: string;
  canEdit: boolean;
}

export function FactoryMandateDialog({
  projectId,
  projectName,
  owner = false,
  onClose,
}: {
  projectId: string;
  projectName: string;
  /** Ownership comes from the caller's own project listing, never their share level. */
  owner?: boolean;
  onClose: () => void;
}) {
  // Start from the server's mandate as it is now, not a cached copy; the last save still wins.
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    staleTime: 0,
  });
  // The first fresh read, kept so a later refresh doesn't change what's being edited.
  const [loaded, setLoaded] = useState<LoadedMandate | null>(null);
  if (loaded === null && settings.isSuccess && settings.isFetchedAfterMount) {
    setLoaded({
      mandate: settings.data.mandate,
      canEdit: teamAccess(owner, settings.data.permission_level).canManage,
    });
  }
  const queryClient = useQueryClient();
  const save = useMutation({
    mutationFn: (mandate: string) => updateMandate(projectId, mandate),
    onSuccess: (next) => {
      queryClient.setQueryData(factoryKeys.settings(projectId), next);
      onClose();
    },
  });
  let content = (
    <div className="flex min-h-48 items-center justify-center">
      <Spinner className="size-5 text-muted-foreground" aria-label="Loading mandate" />
    </div>
  );
  if (loaded !== null) {
    content = (
      <MandateForm
        initial={loaded.mandate}
        canEdit={loaded.canEdit}
        pending={save.isPending}
        error={save.isError ? save.error : null}
        onSave={(mandate) => save.mutate(mandate)}
        onClose={onClose}
      />
    );
  } else if (settings.isError && !settings.isFetching) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 text-sm">
        <span className="text-muted-foreground">Couldn’t load the mandate.</span>
        <Button variant="outline" size="sm" onClick={() => void settings.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !save.isPending) onClose();
      }}
    >
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Mandate</DialogTitle>
          <DialogDescription>
            Every agent session in <span className="font-medium">{projectName}</span> follows the
            mandate, the Lead included. Running sessions pick up changes when they restart.
          </DialogDescription>
          {loaded !== null && !loaded.canEdit && (
            <p className="text-sm text-muted-foreground" data-testid="factory-mandate-read-only">
              Only a Manager or the project owner changes the mandate.
            </p>
          )}
        </DialogHeader>
        {content}
      </DialogContent>
    </Dialog>
  );
}

function MandateForm({
  initial,
  canEdit,
  pending,
  error,
  onSave,
  onClose,
}: {
  initial: string;
  canEdit: boolean;
  pending: boolean;
  error: unknown;
  onSave: (mandate: string) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(initial);
  // Editors open on Write, as the app's other Markdown editors do; others read it rendered.
  const [mode, setMode] = useState<"write" | "preview">(canEdit ? "write" : "preview");
  const bytes = encoder.encode(draft).length;
  // Non-ASCII text can fit the byte limit yet escape past the stored one.
  const tooLongToStore = storedLength(draft) > MANDATE_MAX_STORED;
  const tooLarge = bytes > MANDATE_MAX_BYTES || tooLongToStore;
  const large = !tooLarge && bytes > MANDATE_LARGE_BYTES;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (canEdit && !pending && !tooLarge && draft !== initial) onSave(draft);
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-2">
      {canEdit && (
        <Tabs value={mode} onValueChange={(value) => setMode(value as "write" | "preview")}>
          <TabsList aria-label="Mandate view">
            <TabsTrigger value="write">Write</TabsTrigger>
            <TabsTrigger value="preview">Preview</TabsTrigger>
          </TabsList>
        </Tabs>
      )}
      {mode === "write" && canEdit ? (
        <Textarea
          aria-label="Mandate"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          placeholder="e.g. Keep the payments service fast and safe. Never push to main."
          aria-invalid={tooLarge || undefined}
          className="min-h-48 max-h-[55dvh] font-mono text-sm"
          readOnly={pending}
        />
      ) : (
        <div
          role="region"
          aria-label="Mandate preview"
          className="min-h-48 max-h-[55dvh] overflow-y-auto rounded-md border border-border px-4 py-3"
        >
          {draft.trim() ? (
            <FilePathAwareMessageResponse
              mode="static"
              breaks
              literalHtml
              className={MANDATE_PREVIEW_CLASS}
            >
              {draft}
            </FilePathAwareMessageResponse>
          ) : (
            <p className="text-sm text-muted-foreground">
              {canEdit ? "No mandate yet. Choose Write to add one." : "No mandate yet."}
            </p>
          )}
        </div>
      )}
      {/* Only a long mandate shows its size: over the limit, Save can't send it. */}
      {canEdit && (tooLarge || (large && mode === "write")) && (
        <p
          className={tooLarge ? "text-sm text-destructive" : "text-sm text-muted-foreground"}
          data-testid="factory-mandate-size"
        >
          {bytes.toLocaleString()} / {MANDATE_MAX_BYTES.toLocaleString()} bytes
          {tooLongToStore &&
            bytes <= MANDATE_MAX_BYTES &&
            " · Too long to store: non-ASCII text takes more room. Shorten it to save."}
          {large &&
            ` · Every session in this project loads the mandate, about ${Math.round(bytes / 4).toLocaleString()} tokens each. Consider trimming it.`}
        </p>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-destructive">
          {writeErrorMessage(error)}
        </p>
      )}
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={pending} onClick={onClose}>
          {canEdit ? "Cancel" : "Close"}
        </Button>
        {canEdit && (
          <Button type="submit" loading={pending} disabled={tooLarge || draft === initial}>
            Save
          </Button>
        )}
      </DialogFooter>
    </form>
  );
}
