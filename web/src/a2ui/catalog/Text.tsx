import { TextApi } from "@a2ui/web_core/catalogs/basic/v1";

import { ProseMarkdown } from "@/components/blocks/ChatMarkdown";
import { cn } from "@/lib/utils";

import { createCatalogComponent } from "./children";

// Static chat markdown: raw HTML shows as written, links as text (the catalog's Text has none),
// remote images never load, and outer blocks drop prose heading margins. The div is the Text's
// own box, as upstream's host: it sizes to its content on a line or in a Button, fills a
// Column, and takes the Text's weight; the markdown inside fills it.
export const Text = createCatalogComponent(TextApi, ({ props }) => (
  <div className="min-w-0">
    <ProseMarkdown
      linksAsText
      className={cn(
        "[&>*:first-child]:mt-0! [&>*:last-child]:mb-0!",
        props.variant === "caption" && "text-xs text-muted-foreground",
      )}
    >
      {props.text ?? ""}
    </ProseMarkdown>
  </div>
));
