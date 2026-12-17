import { RowApi } from "@a2ui/web_core/catalogs/basic/v1";

import { cn } from "@/lib/utils";

import {
  ALIGN_CLASS,
  createCatalogComponent,
  JUSTIFY_CLASS,
  renderChildren,
  useLinePlacement,
} from "./children";

export const Row = createCatalogComponent(RowApi, ({ props, buildChild }) => {
  const align = props.align ?? "stretch";
  const placement = useLinePlacement(align);
  return (
    <div
      className={cn(
        "flex min-w-0 flex-row flex-wrap gap-2",
        JUSTIFY_CLASS[props.justify ?? "start"],
        ALIGN_CLASS[align],
      )}
    >
      {renderChildren(buildChild, props.children, placement, true)}
    </div>
  );
});
