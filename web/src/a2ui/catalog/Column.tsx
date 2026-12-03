import { ColumnApi } from "@a2ui/web_core/catalogs/basic/v1";

import { cn } from "@/lib/utils";

import { ALIGN_CLASS, createCatalogComponent, JUSTIFY_CLASS, renderChildren } from "./children";

export const Column = createCatalogComponent(ColumnApi, ({ props, buildChild }) => (
  <div
    className={cn(
      "flex min-w-0 flex-col gap-2",
      JUSTIFY_CLASS[props.justify ?? "start"],
      ALIGN_CLASS[props.align ?? "stretch"],
    )}
  >
    {renderChildren(buildChild, props.children, undefined, true)}
  </div>
));
