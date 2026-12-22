import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";

export function FactoryRuleMenu({
  label,
  value,
  options,
  fallback = "Unavailable",
  disabled,
  onChange,
}: {
  label: string;
  value: string;
  options: Record<string, string>;
  fallback?: string;
  disabled?: boolean;
  onChange: (value: string) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <ComposerHarnessTrigger
          label={label}
          model={options[value] ?? fallback}
          disabled={disabled}
          className="min-h-9 gap-1.5 text-foreground md:min-h-9"
        />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-56">
        <DropdownMenuRadioGroup value={value} onValueChange={onChange}>
          {Object.entries(options).map(([id, name]) => (
            <DropdownMenuRadioItem key={id} value={id}>
              {name}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
