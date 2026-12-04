import type { ComponentProps } from "react";
import type { PopoverContent } from "@/components/ui/popover";

/** The same controls can live in a popover or in the project sidebar. */
export function ProjectSidebarContent({
  children,
  className,
  "aria-labelledby": labelledBy,
  "aria-describedby": describedBy,
}: ComponentProps<typeof PopoverContent>) {
  return (
    <div className={className} aria-labelledby={labelledBy} aria-describedby={describedBy}>
      {children}
    </div>
  );
}
