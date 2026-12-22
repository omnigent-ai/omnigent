// A template whose newest revision nothing has published yet, shown to the owner above its space:
// its preview, and publishing it once they confirm the sample data is made up.
import { useState } from "react";
import { Loader2Icon } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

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
import { type Space, getSpaceRevision, publishSpaceRevision } from "@/spaces/api/spaceApi";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { SpaceTemplatePreview } from "./SpaceTemplatePreview";
import { SPACES_KEY, invalidateSpaces } from "./spaceQueries";

const PREVIEW_HEIGHT = 480;

function DraftPreview({ space, revisionId }: { space: Space; revisionId: string }) {
  const revision = useQuery({
    queryKey: [...SPACES_KEY, "pending-revision", space.id, revisionId],
    queryFn: ({ signal }) => getSpaceRevision(space.id, revisionId, signal),
    retry: false,
  });
  if (revision.isError) {
    return (
      <SpaceErrorNotice
        title="Couldn’t load the preview"
        error={revision.error}
        onRetry={() => void revision.refetch()}
      />
    );
  }
  if (!revision.data) {
    return (
      <p className="flex items-center gap-2 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" aria-hidden />
        Loading the preview…
      </p>
    );
  }
  return (
    <div className="overflow-hidden rounded-xl border border-border">
      <SpaceTemplatePreview
        name={space.name}
        content={revision.data}
        records={revision.data.collection_defaults}
        height={PREVIEW_HEIGHT}
      />
    </div>
  );
}

/** The draft a confirmation was given for: publishing never moves to a newer one. */
interface ConfirmedDraft {
  revisionId: string;
  version: string | null;
}

function PublishConfirm({
  space,
  draft,
  onClose,
  onPublished,
}: {
  space: Space;
  draft: ConfirmedDraft;
  onClose: () => void;
  onPublished: () => void;
}) {
  const queryClient = useQueryClient();
  const [madeUp, setMadeUp] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [failed, setFailed] = useState<unknown>(null);

  const publish = async () => {
    if (!madeUp || publishing) return;
    setPublishing(true);
    setFailed(null);
    try {
      await publishSpaceRevision(space.id, draft.revisionId, draft.version);
      invalidateSpaces(queryClient);
      onPublished();
      onClose();
    } catch (error) {
      setFailed(error);
    } finally {
      setPublishing(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && !publishing && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Publish this template?</DialogTitle>
          <DialogDescription>
            People you share it with get this page and its sample data. Nothing from this space’s
            records comes with it.
          </DialogDescription>
        </DialogHeader>
        <label className="flex items-center gap-2 text-ui">
          <Checkbox checked={madeUp} onCheckedChange={(checked) => setMadeUp(checked === true)} />
          The sample data is made up. I checked it.
        </label>
        {failed !== null && (
          <SpaceErrorNotice title="Couldn’t publish the template" error={failed} />
        )}
        <DialogFooter>
          <Button variant="outline" disabled={publishing} onClick={onClose}>
            Cancel
          </Button>
          <Button
            componentId="spaces.template_draft.confirm_publish"
            loading={publishing}
            disabled={!madeUp}
            onClick={publish}
          >
            Publish template
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/**
 * The owner's banner for a template draft: the pending revision is unpublished, so nobody else
 * sees it yet. Shown only where the server names a pending revision.
 */
export function TemplateDraftBanner({
  space,
  onPublished,
}: {
  space: Space;
  /** Runs after the template is published, so the space reloads. */
  onPublished: () => void;
}) {
  const [previewing, setPreviewing] = useState(false);
  const [confirming, setConfirming] = useState<ConfirmedDraft | null>(null);
  const revisionId = space.pending_revision_id;
  if (!revisionId) return null;
  return (
    <section
      aria-label="Template draft"
      className="flex shrink-0 flex-wrap items-center gap-2 border-b border-border bg-muted/40 px-3 py-2 text-ui"
    >
      <p className="min-w-0 flex-1">
        Template draft. People you share it with get this page and its sample data, not this
        space&apos;s records.
      </p>
      <Button
        variant="outline"
        size="sm"
        componentId="spaces.template_draft.preview"
        onClick={() => setPreviewing(true)}
      >
        Preview
      </Button>
      <Button
        size="sm"
        componentId="spaces.template_draft.publish"
        onClick={() => setConfirming({ revisionId, version: space.version })}
      >
        Publish template
      </Button>
      <Dialog open={previewing} onOpenChange={setPreviewing}>
        <DialogContent className="flex max-h-[90vh] flex-col gap-4 overflow-hidden sm:max-w-[960px]">
          <DialogHeader>
            <DialogTitle>Preview of the template</DialogTitle>
            <DialogDescription>
              This preview runs with sample data. Nothing you change here is saved.
            </DialogDescription>
          </DialogHeader>
          {previewing && <DraftPreview space={space} revisionId={revisionId} />}
        </DialogContent>
      </Dialog>
      {confirming && (
        <PublishConfirm
          key={confirming.revisionId}
          space={space}
          draft={confirming}
          onClose={() => setConfirming(null)}
          onPublished={onPublished}
        />
      )}
    </section>
  );
}
