// Gating line of an approval card. Harness bridges announce the gated tool as
// "<harness> wants to call|use **<tool>**" (routes_hooks.py, _executor_adapter.py); only that
// exact shape is formatted. Anything else — policy prompts, MCP messages, raw commands — stays verbatim.

import { cn } from "@/lib/utils";

const TOOL_NAME_MESSAGE = /^(.+ wants to (?:call|use) )\*\*([^\s*]+)\*\*$/;

export function ElicitationMessage({
  message,
  className,
}: {
  message: string;
  className?: string;
}) {
  const match = TOOL_NAME_MESSAGE.exec(message);
  if (!match) return <span className={cn("min-w-0 break-words", className)}>{message}</span>;
  // One line that ellipsizes a long tool name when the span is laid out as a block
  // (card flex columns); inline callers such as the Inbox row keep flowing as text.
  return (
    <span className={cn("min-w-0 overflow-hidden text-ellipsis", className)} title={match[2]}>
      <span className="whitespace-nowrap">
        {match[1]}
        <strong className="font-semibold">{match[2]}</strong>
      </span>
    </span>
  );
}
