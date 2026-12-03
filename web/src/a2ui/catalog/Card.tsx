import { CardApi } from "@a2ui/web_core/catalogs/basic/v1";

import { Card as CardFrame } from "@/components/ui/card";

import { createCatalogComponent, renderChild } from "./children";

export const Card = createCatalogComponent(CardApi, ({ props, buildChild }) => (
  <CardFrame size="sm" className="px-3">
    {renderChild(buildChild, props.child)}
  </CardFrame>
));
