import type { ReactNode } from "react";
import { FactoryAvatar } from "./FactoryAvatar";

/** A person or reader project, with caller-owned access labels and controls. */
export function FactoryAccessRow({
  id,
  name,
  showIdTitle = true,
  description,
  trailing,
}: {
  id: string;
  name?: string;
  showIdTitle?: boolean;
  description?: ReactNode;
  trailing?: ReactNode;
}) {
  return (
    <div className="flex min-w-0 items-center gap-2 text-sm">
      <FactoryAvatar name={name || id} colorKey={id} />
      <div className="flex min-w-0 flex-1 flex-col">
        <span
          className={showIdTitle ? "truncate" : "break-words whitespace-normal"}
          title={showIdTitle ? id : undefined}
        >
          {name || id}
        </span>
        {description && <div className="text-xs text-muted-foreground">{description}</div>}
      </div>
      {trailing}
    </div>
  );
}
