// Project settings control for the MCP registry services new chats in the
// project start with: no default (the composer's remembered selection), or a
// chosen set, which may be empty.

import { McpRegistryPicker } from "@/components/McpRegistry";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { useMcpRegistryCatalog } from "@/hooks/useMcpRegistry";

const NO_DEFAULT = "__none__";
const CHOSEN = "chosen";

export function ProjectMcpServicesField({
  value,
  onChange,
  catalog,
  disabled = false,
  onDropdownOpenChange,
  onAuthorizingChange,
}: {
  /** Chosen service ids, or `null` for no default. */
  value: string[] | null;
  onChange: (next: string[] | null) => void;
  catalog: ReturnType<typeof useMcpRegistryCatalog>;
  disabled?: boolean;
  onDropdownOpenChange?: (open: boolean) => void;
  /** Reports a sign-in in progress, which saving must wait for. */
  onAuthorizingChange?: (pending: boolean) => void;
}) {
  const toggle = (id: string, next: boolean) => {
    const current = value ?? [];
    onChange(next ? [...new Set([...current, id])] : current.filter((s) => s !== id));
  };
  return (
    <div className="flex flex-col gap-2" data-testid="project-settings-mcp">
      <Select
        value={value === null ? NO_DEFAULT : CHOSEN}
        onValueChange={(mode) => onChange(mode === NO_DEFAULT ? null : (value ?? []))}
        onOpenChange={onDropdownOpenChange}
        disabled={disabled}
      >
        <SelectTrigger className="w-full" data-testid="project-settings-mcp-mode">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value={NO_DEFAULT}>No default</SelectItem>
          <SelectItem value={CHOSEN}>Choose services</SelectItem>
        </SelectContent>
      </Select>
      {value !== null && (
        <div
          className="max-h-64 overflow-y-auto rounded-md border"
          data-testid="project-settings-mcp-services"
          // The picker sits inside the settings form; Enter in its inputs must not save.
          onKeyDown={(event) => {
            if (event.key === "Enter" && event.target instanceof HTMLInputElement) {
              event.preventDefault();
            }
          }}
        >
          <McpRegistryPicker
            attached={value}
            onToggle={toggle}
            busy={disabled}
            onAuthorizingChange={onAuthorizingChange}
            catalog={catalog}
          />
        </div>
      )}
    </div>
  );
}
