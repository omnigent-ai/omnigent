import { WeightSchema } from "@a2ui/web_core/catalogs/basic/v1";
import {
  CalendarIcon,
  CheckIcon,
  CircleAlertIcon,
  ClockIcon,
  FileIcon,
  FolderIcon,
  InfoIcon,
  MinusIcon,
  PencilIcon,
  PlusIcon,
  SearchIcon,
  SendIcon,
  SettingsIcon,
  TriangleAlertIcon,
  UserIcon,
  XIcon,
  type LucideIcon,
} from "lucide-react";

import { z } from "@/a2ui/zod";
import { cn } from "@/lib/utils";

import { createCatalogComponent, useChildPlacement } from "./children";
import { ICON_NAMES, type IconName } from "./ids";

const GLYPHS: Record<IconName, LucideIcon> = {
  check: CheckIcon,
  close: XIcon,
  info: InfoIcon,
  warning: TriangleAlertIcon,
  error: CircleAlertIcon,
  calendar: CalendarIcon,
  clock: ClockIcon,
  search: SearchIcon,
  file: FileIcon,
  folder: FolderIcon,
  user: UserIcon,
  settings: SettingsIcon,
  add: PlusIcon,
  remove: MinusIcon,
  edit: PencilIcon,
  send: SendIcon,
};

// Unlike the basic catalog's Icon, only host-owned glyphs: no svgPath, no other names.
const IconApi = {
  name: "Icon",
  schema: z.object({ name: z.enum(ICON_NAMES), weight: WeightSchema.optional() }).strict(),
};

export const Icon = createCatalogComponent(IconApi, ({ props }) => {
  const Glyph = GLYPHS[props.name];
  // A stretched glyph sits at the top of the line, so in a default Row it centers instead.
  const placement = useChildPlacement();
  const centered = placement.kind === "row" && placement.align === "stretch";
  return (
    <span
      data-a2ui-icon={props.name}
      className={cn("inline-flex text-muted-foreground", centered && "self-center")}
    >
      <Glyph aria-hidden="true" className="size-4" />
    </span>
  );
});
