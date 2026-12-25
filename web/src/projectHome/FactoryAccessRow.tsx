import type { ReactNode } from "react";
import { FactoryAvatar } from "./FactoryAvatar";

/** A person or reader project, with caller-owned access labels and controls. */
export function FactoryAccessRow({
  id,
  name,
  description,
  trailing,
}: {
  id: string;
  name?: string;
  description?: ReactNode;
  trailing?: ReactNode;
}) {
  return (
    <div className="flex min-w-0 items-center gap-2 text-sm">
      <FactoryAvatar name={name || id} colorKey={id} />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate" title={id}>
          {name || id}
        </span>
        {description && <span className="text-xs text-muted-foreground">{description}</span>}
      </span>
      {trailing}
    </div>
  );
}
