import { DividerApi } from "@a2ui/web_core/catalogs/basic/v1";

import { Separator } from "@/components/ui/separator";
import { createCatalogComponent } from "./children";

export const Divider = createCatalogComponent(DividerApi, ({ props }) => (
  <Separator orientation={props.axis ?? "horizontal"} />
));
