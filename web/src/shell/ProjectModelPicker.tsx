import { useRef, useState } from "react";
import { ChevronDownIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Command,
  CommandEmpty,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";

/** Radix handles Escape on document capture, before the focused field can close itself. */
export function guardModelPickerEscape(event: KeyboardEvent) {
  if (event.target instanceof Element && event.target.closest("[data-project-model-open]")) {
    event.preventDefault();
  }
}

export function ProjectModelPicker({
  id,
  scope,
  hint,
  options,
  value,
  onChange,
  disabled,
  children,
}: {
  id: string;
  scope: string;
  hint: string;
  children: React.ReactNode;
  options: { id: string; label: string }[];
  value: string;
  onChange: (value: string) => void;
  disabled: boolean;
}) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = () => {
    setOpen(false);
    trigger.current?.focus();
  };
  const expanded = open && !disabled;
  return (
    <div
      className="grid min-w-0 grid-cols-[minmax(0,1fr)] items-start gap-1.5 sm:grid-cols-[minmax(0,1fr)_14rem] sm:gap-x-4"
      data-project-model-open={expanded || undefined}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget))
          setOpen(false);
      }}
      onKeyDown={(event) => {
        if (open && event.key === "Escape") {
          event.stopPropagation();
          close();
        }
      }}
    >
      <div className="min-w-0 [overflow-wrap:anywhere]">
        <label id={id + "-label"} htmlFor={id} className="font-medium text-ui">
          Model
        </label>
        <p id={id + "-hint"} className="text-sm text-muted-foreground">
          {hint}
        </p>
      </div>
      <Button
        ref={trigger}
        type="button"
        id={id}
        data-testid={id}
        variant="outline"
        className="h-auto min-h-8 w-full justify-between py-1 text-left whitespace-normal"
        aria-labelledby={`${id}-label ${id}-value`}
        aria-expanded={expanded}
        aria-describedby={id + "-hint"}
        aria-controls={expanded ? id + "-choices" : undefined}
        disabled={disabled}
        onClick={() => setOpen(!open)}
      >
        <span id={id + "-value"} className="min-w-0 [overflow-wrap:anywhere]">
          {options.find((row) => row.id === value)?.label ?? value}
        </span>
        <ChevronDownIcon className="size-4 text-muted-foreground" />
      </Button>
      {expanded && (
        <Command
          id={id + "-choices"}
          label="Search models"
          defaultValue={value}
          className="col-span-full h-auto rounded-md border"
          onKeyDown={(event) => {
            if (event.key === "Enter") event.stopPropagation();
          }}
        >
          <CommandInput autoFocus placeholder="Search models…" />
          <CommandList className="max-h-[min(12rem,30dvh)] overscroll-contain">
            <CommandEmpty>
              No matching models for {scope}. Try another name or model ID.
            </CommandEmpty>
            {options.map((row) => (
              <CommandItem
                key={row.id}
                value={row.id}
                keywords={[row.label]}
                data-checked={row.id === value}
                onMouseDown={(event) => event.preventDefault()}
                onSelect={() => {
                  onChange(row.id);
                  close();
                }}
              >
                <span className="min-w-0 [overflow-wrap:anywhere]">{row.label}</span>
              </CommandItem>
            ))}
          </CommandList>
        </Command>
      )}
      {children && <p className="col-span-full text-sm text-muted-foreground">{children}</p>}
    </div>
  );
}
