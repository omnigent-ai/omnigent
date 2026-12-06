import { ListApi } from "@a2ui/web_core/catalogs/basic/v1";

import { cn } from "@/lib/utils";

import { ALIGN_CLASS, createCatalogComponent, renderChildren, useLinePlacement } from "./children";

export const List = createCatalogComponent(ListApi, ({ props, buildChild }) => {
  const align = props.align ?? "stretch";
  const horizontal = props.direction === "horizontal";
  const line = useLinePlacement(align);
  return (
    <div
      className={cn(
        "flex min-w-0 gap-2",
        // A horizontal list scrolls: its items (inside display: contents hosts) keep their width.
        horizontal ? "flex-row overflow-x-auto [&>*>*]:shrink-0" : "flex-col",
        ALIGN_CLASS[align],
      )}
    >
      {renderChildren(buildChild, props.children, horizontal ? line : undefined)}
    </div>
  );
});
