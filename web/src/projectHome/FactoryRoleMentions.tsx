// A comment box that suggests the project's roles after "@". The server sends a person's
// comment to each role it mentions by name; people aren't suggested.

import {
  forwardRef,
  useId,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type KeyboardEvent,
} from "react";
import { Textarea } from "@/components/ui/textarea";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { detectMentionAt } from "@/lib/composerMentions";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "./FactoryAvatar";
import { apiRoleId } from "./factoryTicketLabels";

const MAX_SUGGESTIONS = 8;

// The code the server leaves out when it reads mentions: fenced blocks and inline spans.
const FENCED_CODE = /```[\s\S]*?```/g;
const INLINE_CODE = /`[^`\n]*`/g;

/**
 * Whether *at* sits inside code, including a fence or span someone hasn't closed yet. Only
 * closed code hides a mention from the server; an open one just stops suggestions while typing.
 */
export function inCode(text: string, at: number): boolean {
  const outsideFences = text.slice(0, at).replace(FENCED_CODE, " ");
  if (outsideFences.includes("```")) return true;
  const line = outsideFences.slice(outsideFences.lastIndexOf("\n") + 1);
  return line.replace(INLINE_CODE, " ").includes("`");
}

/** The active roles *query* names: one it names exactly first, then those starting with it. */
export function roleSuggestions(
  roles: readonly ProjectIdentity[],
  query: string,
): ProjectIdentity[] {
  const needle = query.toLocaleLowerCase();
  const rank = (role: ProjectIdentity) => {
    const name = role.name.toLocaleLowerCase();
    if (name === needle) return 0;
    return name.startsWith(needle) ? 1 : 2;
  };
  return roles
    .filter((role) => !role.retired && role.name.toLocaleLowerCase().includes(needle))
    .map((role, index) => ({ role, index, rank: rank(role) }))
    .sort((left, right) => left.rank - right.rank || left.index - right.index)
    .map(({ role }) => role)
    .slice(0, MAX_SUGGESTIONS);
}

/**
 * How much of the mention at *start* lies after the caret at *end*: the rest of a role name it
 * already spells out, spaces included, else the rest of the word.
 */
export function mentionRest(text: string, start: number, end: number, names: readonly string[]) {
  const written = text.slice(start + 1).toLocaleLowerCase();
  const spelled = names
    .map((name) => name.toLocaleLowerCase())
    .filter((name) => written.startsWith(name) && !/[\w]/.test(written.charAt(name.length)))
    .map((name) => start + 1 + name.length - end)
    .filter((length) => length > 0);
  if (spelled.length > 0) return Math.max(...spelled);
  return /^[^\s@,.;:!?)]*/.exec(text.slice(end))![0].length;
}

/** *text* with the mention at *start*..*end* replaced by *name*, and where the caret goes. */
export function insertRoleMention(
  text: string,
  start: number,
  end: number,
  name: string,
): { text: string; caret: number } {
  const after = text.slice(end);
  // A space follows, unless one is already there or punctuation ends the mention.
  const inserted = `@${name}${/^[\s,.;:!?)]/.test(after) ? "" : " "}`;
  return { text: text.slice(0, start) + inserted + after, caret: start + inserted.length };
}

type RoleMentionTextareaProps = Omit<ComponentProps<typeof Textarea>, "value" | "onChange"> & {
  value: string;
  onValueChange: (value: string) => void;
  roles: readonly ProjectIdentity[];
  placement?: "top" | "bottom";
};

export const RoleMentionTextarea = forwardRef<HTMLTextAreaElement, RoleMentionTextareaProps>(
  function RoleMentionTextarea(
    { value, onValueChange, roles, onKeyDown, className, placement = "bottom", ...props },
    ref,
  ) {
    const textarea = useRef<HTMLTextAreaElement>(null);
    useImperativeHandle(ref, () => textarea.current!, []);
    const listId = useId();
    const [caret, setCaret] = useState<number | null>(null);
    const [active, setActive] = useState(0);
    // The mention someone closed or completed: where it starts and what it had then. It stays
    // closed while it only extends that text, through a blur, and opens once it's changed.
    const [dismissed, setDismissed] = useState<{ start: number; query: string } | null>(null);
    const [pendingCaret, setPendingCaret] = useState<number | null>(null);
    const names = roles.filter((role) => !role.retired).map((role) => role.name);
    const found = caret === null ? null : detectMentionAt(value, caret, names);
    const mention = found && !inCode(value, found.start) ? found : null;
    const changed =
      dismissed !== null &&
      (value[dismissed.start] !== "@" ||
        (mention?.start === dismissed.start &&
          !mention.query.toLocaleLowerCase().startsWith(dismissed.query.toLocaleLowerCase())));
    if (changed) setDismissed(null);
    const suggestions = mention ? roleSuggestions(roles, mention.query) : [];
    // A mention that names a role exactly is finished: alone, or typed with a space after it,
    // which a longer role starting with the same name mustn't take over.
    const typed = mention?.query ?? "";
    const named = names.some(
      (name) => name.toLocaleLowerCase() === typed.trimEnd().toLocaleLowerCase(),
    );
    const finished = named && (suggestions.length === 1 || typed !== typed.trimEnd());
    const open =
      mention !== null &&
      suggestions.length > 0 &&
      !finished &&
      !(dismissed !== null && !changed && dismissed.start === mention.start);
    const highlighted = Math.min(active, suggestions.length - 1);
    const list = useRef<HTMLUListElement>(null);
    useLayoutEffect(() => {
      list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
    }, [highlighted, open]);
    useLayoutEffect(() => {
      if (pendingCaret === null) return;
      textarea.current?.setSelectionRange(pendingCaret, pendingCaret);
      setPendingCaret(null);
    }, [pendingCaret]);
    function readCaret() {
      const element = textarea.current;
      setCaret(
        element && element.selectionStart === element.selectionEnd ? element.selectionStart : null,
      );
    }
    function choose(role: ProjectIdentity) {
      if (!mention) return;
      // The rest of the mention after the caret goes too, so "@Eng|ineer 2" keeps no "ineer 2".
      const rest = mentionRest(value, mention.start, mention.end, names);
      const next = insertRoleMention(value, mention.start, mention.end + rest, role.name);
      onValueChange(next.text);
      setCaret(next.caret);
      setPendingCaret(next.caret);
      setActive(0);
      // A longer role that starts with this one's name can't take the finished mention over.
      setDismissed({ start: mention.start, query: role.name });
    }
    function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
      if (open && !isImeCompositionKeyEvent(event)) {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault();
          const step = event.key === "ArrowDown" ? 1 : -1;
          setActive((highlighted + step + suggestions.length) % suggestions.length);
          return;
        }
        const picks =
          (event.key === "Enter" && !event.metaKey && !event.ctrlKey) ||
          (event.key === "Tab" && !event.shiftKey);
        if (picks) {
          event.preventDefault();
          choose(suggestions[highlighted]);
          return;
        }
        if (event.key === "Escape") {
          // Closes the suggestions only, not the panel around the comment box.
          event.preventDefault();
          event.stopPropagation();
          setDismissed({ start: mention.start, query: mention.query });
          return;
        }
      }
      onKeyDown?.(event);
    }
    const optionId = (index: number) => `${listId}-${index}`;
    return (
      <div className="relative">
        <Textarea
          {...props}
          ref={textarea}
          className={className}
          value={value}
          aria-autocomplete="list"
          aria-controls={open ? listId : undefined}
          aria-activedescendant={open ? optionId(highlighted) : undefined}
          onChange={(event) => {
            onValueChange(event.target.value);
            setCaret(event.target.selectionStart);
            setActive(0);
          }}
          onSelect={readCaret}
          onBlur={() => setCaret(null)}
          onKeyDown={keyDown}
        />
        <span role="status" className="sr-only">
          {open &&
            `${suggestions.length} ${suggestions.length === 1 ? "role" : "roles"} to mention`}
        </span>
        {open && (
          <ul
            ref={list}
            id={listId}
            role="listbox"
            // Keeps focus, and so the caret, in the comment box, scrollbar included.
            onMouseDown={(event) => event.preventDefault()}
            aria-label="Roles to mention"
            className={cn(
              "absolute left-0 z-20 min-w-48 overflow-y-auto rounded-md border bg-popover p-1 text-sm shadow-md",
              placement === "top"
                ? "bottom-full mb-1 max-h-[min(14rem,30dvh)]"
                : "top-full mt-1 max-h-56",
            )}
          >
            {suggestions.map((role, index) => (
              <li
                key={role.id}
                id={optionId(index)}
                role="option"
                aria-selected={index === highlighted}
                className={cn(
                  "flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5",
                  index === highlighted && "bg-accent text-accent-foreground",
                )}
                onClick={() => choose(role)}
                onMouseEnter={() => setActive(index)}
              >
                <FactoryAvatar small name={role.name} colorKey={apiRoleId(role.id)} />
                <span className="truncate">{role.name}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  },
);
