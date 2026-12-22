/**
 * A template's link (`/space/template/:templateId`): what the template is, and **Use this
 * template**, which makes the viewer's own space from its published code and defaults. Opening
 * it also lists another person's template under New space's Shared with you.
 */
import { joinTitle, useDocumentTitle } from "@/lib/documentTitle";
import { useId, useState } from "react";
import { Loader2Icon } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  type SpaceTemplateSummary,
  createSpaceFromTemplate,
  getSpaceTemplate,
} from "@/spaces/api/spaceApi";
import { openSpaceFullScreen } from "@/spaces/host/spaceSession";
import { useNavigate, useParams } from "@/lib/routing";
import { SpaceErrorNotice } from "./SpaceErrorNotice";
import { useSpaceNavigate } from "./spaceNavigation";
import { MAX_SPACE_NAME_LENGTH } from "./SpaceTemplateGallery";
import { SpaceTemplatePreview } from "./SpaceTemplatePreview";
import { SPACES_KEY, invalidateSpaces } from "./spaceQueries";

/** The form under the template's description: the space's name and what it starts with. */
function UseTemplate({ template }: { template: SpaceTemplateSummary }) {
  const navigate = useNavigate();
  const openSpace = useSpaceNavigate();
  const queryClient = useQueryClient();
  const nameId = useId();
  const sampleDataId = useId();
  const sessionId = useId();
  const [name, setName] = useState(template.name);
  const [sampleData, setSampleData] = useState(true);
  const [startSession, setStartSession] = useState(true);
  const [creating, setCreating] = useState(false);
  const [failed, setFailed] = useState<unknown>(null);
  const [previewing, setPreviewing] = useState(false);
  const trimmed = name.trim();
  const defaults = Object.entries(template.default_records).filter(([, count]) => count > 0);
  const info = useServerInfo();
  // Servers from before `sample_data` always start a space with the sample records.
  const sampleDataOffered =
    info !== "loading" && info.space_template_sample_data === true && defaults.length > 0;

  const use = async () => {
    if (creating || trimmed === "") return;
    setCreating(true);
    setFailed(null);
    try {
      const space = await createSpaceFromTemplate(template.id, {
        name: trimmed,
        sampleData: sampleDataOffered ? sampleData : undefined,
      });
      invalidateSpaces(queryClient);
      if (startSession) {
        await openSpaceFullScreen(space, openSpace);
      } else {
        // Opening a space starts its session, so without one the space waits in the list.
        navigate("/space");
      }
    } catch (error) {
      setFailed(error);
    } finally {
      setCreating(false);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-col gap-1">
        <h1 className="text-xl font-semibold">{template.name}</h1>
        <p className="text-ui text-muted-foreground">Template from {template.owner_email}</p>
      </div>
      <p className="text-ui">
        Use it to make a space of your own. You start with its page
        {defaults.length > 0 ? " and its sample records" : ""}; nothing of the original’s data comes
        with it, and you can change it as you like.
      </p>
      {defaults.length > 0 && (
        <ul className="m-0 list-disc pl-5 text-sm text-muted-foreground">
          {defaults.map(([collection, count]) => (
            <li key={collection}>
              {collection}: {count} {count === 1 ? "record" : "records"}
            </li>
          ))}
        </ul>
      )}
      <div className="flex flex-col gap-1.5">
        <label htmlFor={nameId} className="text-sm font-medium text-muted-foreground">
          Name
        </label>
        <Input
          id={nameId}
          value={name}
          maxLength={MAX_SPACE_NAME_LENGTH}
          onChange={(event) => setName(event.target.value)}
        />
      </div>
      {sampleDataOffered && (
        <div className="flex items-center gap-2">
          <Checkbox
            id={sampleDataId}
            checked={sampleData}
            onCheckedChange={(checked) => setSampleData(checked === true)}
          />
          <label htmlFor={sampleDataId} className="text-ui">
            Start with sample data
          </label>
        </div>
      )}
      <div className="flex items-center gap-2">
        <Checkbox
          id={sessionId}
          checked={startSession}
          onCheckedChange={(checked) => setStartSession(checked === true)}
        />
        <label htmlFor={sessionId} className="text-ui">
          Start the space’s session now
        </label>
      </div>
      {failed !== null && (
        <SpaceErrorNotice title="Couldn’t create the space" error={failed} onRetry={use} />
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          componentId="spaces.template.use_link"
          loading={creating}
          disabled={trimmed === ""}
          onClick={use}
        >
          Use this template
        </Button>
        {template.html !== null && (
          <Button
            variant="outline"
            componentId="spaces.template.preview"
            onClick={() => setPreviewing(true)}
          >
            Preview
          </Button>
        )}
      </div>
      {template.html !== null && (
        <Dialog open={previewing} onOpenChange={setPreviewing}>
          <DialogContent className="flex max-h-[90vh] flex-col gap-4 overflow-hidden sm:max-w-[960px]">
            <DialogHeader>
              <DialogTitle>{template.name}</DialogTitle>
              <DialogDescription>
                This preview runs with sample data. Nothing you change here is saved.
              </DialogDescription>
            </DialogHeader>
            {previewing && (
              <div className="overflow-hidden rounded-xl border border-border">
                <SpaceTemplatePreview
                  name={template.name}
                  content={{
                    revision_id: "preview",
                    html: template.html,
                    sdk_version: template.sdk_version,
                    capabilities: template.capabilities,
                  }}
                  records={template.collection_defaults}
                  height={480}
                />
              </div>
            )}
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}

export function SpaceTemplatePage() {
  const { templateId = "" } = useParams<{ templateId: string }>();
  const template = useQuery({
    queryKey: [...SPACES_KEY, "template", templateId],
    queryFn: ({ signal }) => getSpaceTemplate(templateId, signal),
    retry: false,
  });
  useDocumentTitle(joinTitle(template.data?.name, "Spaces"));

  let content;
  if (template.isPending) {
    content = (
      <p className="flex items-center gap-2 text-ui text-muted-foreground">
        <Loader2Icon className="size-4 animate-spin" aria-hidden />
        Loading the template…
      </p>
    );
  } else if (template.isError) {
    content = (
      <SpaceErrorNotice
        title="Couldn’t open this template"
        error={template.error}
        onRetry={() => void template.refetch()}
      />
    );
  } else {
    content = <UseTemplate template={template.data} />;
  }
  return (
    <PageScroll>
      <div className="mx-auto flex w-full max-w-2xl flex-col gap-4 p-6">{content}</div>
    </PageScroll>
  );
}
