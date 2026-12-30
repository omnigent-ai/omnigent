import { useState, type ReactNode } from "react";
import { SearchIcon } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";

/** Gives the existing Factory search field room without crowding the phone header. */
export function FactoryPhoneSearch({
  label,
  active,
  children,
}: {
  label: string;
  active: boolean;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <MobileHeaderButton
          type="button"
          aria-label={label}
          title={label}
          className={active ? "text-foreground" : "text-muted-foreground"}
        >
          <SearchIcon />
        </MobileHeaderButton>
      </PopoverTrigger>
      <PopoverContent align="end" aria-label={label} className="w-[calc(100vw-2rem)] max-w-96">
        {children}
      </PopoverContent>
    </Popover>
  );
}
