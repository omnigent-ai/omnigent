/**
 * A template's link (`/gadget/template/:templateId`): what the template is, and **Use this
 * template**, which makes the viewer's own gadget from its published code and defaults. Opening
 * it also lists the template under New gadget's Shared with you.
 */
import { useState } from "react";
import { Loader2Icon } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { createGadgetFromTemplate, getGadgetTemplate } from "@/gadgets/api/gadgetApi";
import { gadgetBoardPath } from "@/gadgets/host/gadgetPages";
import { useNavigate, useParams } from "@/lib/routing";
import { GadgetErrorNotice } from "./GadgetErrorNotice";
import { IN_APP_GADGET_OPEN } from "./gadgetNavigation";
import { GADGETS_KEY, invalidateGadgets } from "./gadgetQueries";

export function GadgetTemplatePage() {
  const { templateId = "" } = useParams<{ templateId: string }>();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const template = useQuery({
    queryKey: [...GADGETS_KEY, "template", templateId],
    queryFn: ({ signal }) => getGadgetTemplate(templateId, signal),
    retry: false,
  });
  const [creating, setCreating] = useState(false);
  const [failed, setFailed] = useState<unknown>(null);

  const use = async () => {
    if (creating) return;
    setCreating(true);
    setFailed(null);
    try {
      const gadget = await createGadgetFromTemplate(templateId);
      invalidateGadgets(queryClient);
      navigate(gadgetBoardPath(gadget.id), { state: IN_APP_GADGET_OPEN });
    } catch (error) {
      setFailed(error);
    } finally {
      setCreating(false);
    }
  };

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
      <GadgetErrorNotice
        title="Couldn’t open this template"
        error={template.error}
        onRetry={() => void template.refetch()}
      />
    );
  } else {
    const data = template.data;
    const defaults = Object.entries(data.default_records).filter(([, count]) => count > 0);
    content = (
      <div className="flex flex-col gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-semibold">{data.name}</h1>
          <p className="text-ui text-muted-foreground">Template from {data.owner_email}</p>
        </div>
        <p className="text-ui">
          Use it to make a gadget of your own. You start with its page
          {defaults.length > 0 ? " and its sample records" : ""}; nothing of the original’s data
          comes with it, and you can change it as you like.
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
        {failed !== null && (
          <GadgetErrorNotice title="Couldn’t create the gadget" error={failed} onRetry={use} />
        )}
        <div>
          <Button componentId="gadgets.template.use_link" loading={creating} onClick={use}>
            Use this template
          </Button>
        </div>
      </div>
    );
  }
  return (
    <PageScroll>
      <div className="mx-auto flex w-full max-w-2xl flex-col gap-4 p-6">{content}</div>
    </PageScroll>
  );
}
