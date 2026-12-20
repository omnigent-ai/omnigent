// The rich-text editor's Link toolbar button and its form: link the selected
// text, insert a new link at the caret, or change or remove the link under it.

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useEditorState } from "@tiptap/react";
import type { Editor } from "@tiptap/react";
import { Link as LinkIcon } from "lucide-react";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { isMacPlatform } from "@/lib/hotkeys";
import { chordAriaShortcut, chordKeys } from "@/lib/shortcuts/chord";
import { LINK_CHORD } from "@/lib/shortcuts/editorOwnedChords";
import { cn } from "@/lib/utils";
import {
  applyLink,
  isLinkTargetCurrent,
  linkTargetAt,
  type LinkTarget,
  normalizeLinkHref,
  removeLink,
} from "./markdownLinkEdit";

// Any allowed destination: probes whether a link mark fits the selection.
const PROBE_HREF = "https://example.com";

/** Whether the form can act here: on a link, or where a link mark fits. */
function linkAvailable(editor: Editor): boolean {
  return linkTargetAt(editor).href !== "" || editor.can().setLink({ href: PROBE_HREF });
}

const FIELD_CLASS_NAME =
  "h-7 w-full rounded-md border border-border bg-background px-2 text-sm text-foreground outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring";

function shortcutLabel(mac: boolean): string {
  const keys = chordKeys(LINK_CHORD, mac);
  return mac ? keys.join("") : keys.map((key) => (key === "⇧" ? "Shift" : key)).join("+");
}

export function LinkToolbarButton({ editor }: { editor: Editor }) {
  const [target, setTarget] = useState<LinkTarget | null>(null);
  const [href, setHref] = useState("");
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const urlInputRef = useRef<HTMLInputElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  // Whether closing should return focus to the editor; an applied edit has already.
  const refocusOnCloseRef = useRef(true);
  const fieldId = useId();
  const mac = isMacPlatform();

  const state = useEditorState({
    editor,
    selector: (ctx) => ({
      // Includes a caret at a link's end, which the form edits too.
      isLink: ctx.editor ? linkTargetAt(ctx.editor).href !== "" : false,
      enabled: ctx.editor ? linkAvailable(ctx.editor) : false,
    }),
  });
  const isLink = state?.isLink ?? false;
  const enabled = state?.enabled ?? false;

  const open = useCallback((next: LinkTarget) => {
    setTarget(next);
    setHref(next.href);
    setText("");
    setError(null);
    refocusOnCloseRef.current = true;
  }, []);

  const close = () => setTarget(null);

  // The editor's shortcut opens the form while this toolbar is mounted.
  useEffect(() => {
    const storage = editor.storage.linkFormShortcut as
      typeof editor.storage.linkFormShortcut | undefined;
    if (!storage) return;
    const openFromShortcut = () => {
      if (editor.isEditable && linkAvailable(editor)) open(linkTargetAt(editor));
    };
    storage.open = openFromShortcut;
    return () => {
      if (storage.open === openFromShortcut) storage.open = null;
    };
  }, [editor, open]);

  // Another writer's save replaces the document, so the target's positions no
  // longer name the text the form was opened on; close rather than edit other text.
  useEffect(() => {
    if (!target) return;
    const closeIfStale = () => {
      if (isLinkTargetCurrent(editor, target)) return;
      // Don't move focus into the editor, where the rest of a URL being typed would land.
      refocusOnCloseRef.current = false;
      setTarget(null);
    };
    editor.on("transaction", closeIfStale);
    return () => {
      editor.off("transaction", closeIfStale);
    };
  }, [editor, target]);

  const submit = () => {
    if (!target) return;
    if (!isLinkTargetCurrent(editor, target)) {
      close();
      return;
    }
    const destination = normalizeLinkHref(href);
    if (!destination) {
      setError("Enter a URL or file path.");
      return;
    }
    if (!applyLink(editor, target, destination, text)) {
      setError("This kind of link isn't allowed.");
      return;
    }
    refocusOnCloseRef.current = false;
    close();
  };

  const unlink = () => {
    if (!target) return;
    removeLink(editor, target);
    refocusOnCloseRef.current = false;
    close();
  };

  const title = `${isLink ? "Edit link" : "Link"} (${shortcutLabel(mac)})`;

  return (
    <Popover
      open={target !== null}
      onOpenChange={(next) => {
        if (next) open(linkTargetAt(editor));
        else close();
      }}
    >
      <PopoverTrigger asChild>
        <button
          ref={triggerRef}
          type="button"
          title={title}
          aria-label={isLink ? "Edit link" : "Link"}
          aria-keyshortcuts={chordAriaShortcut(LINK_CHORD, mac)}
          disabled={!enabled}
          // Keep the editor's selection, which the form links.
          onMouseDown={(event) => event.preventDefault()}
          className={cn(
            "min-w-[1.75rem] rounded px-1.5 py-0.5 text-sm transition-colors disabled:pointer-events-none disabled:opacity-40",
            isLink
              ? "bg-accent text-accent-foreground"
              : "text-muted-foreground hover:bg-muted hover:text-foreground",
          )}
        >
          <LinkIcon className="size-3.5" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-80"
        data-markdown-link-form
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          urlInputRef.current?.focus();
          urlInputRef.current?.select();
        }}
        // Clicking elsewhere hands focus to what was clicked, so don't take it back.
        // The Link button doesn't take focus, so closing through it still refocuses.
        onInteractOutside={(event) => {
          const clicked = event.target;
          if (clicked instanceof Node && triggerRef.current?.contains(clicked)) return;
          refocusOnCloseRef.current = false;
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          if (refocusOnCloseRef.current && !editor.isDestroyed) editor.commands.focus();
        }}
      >
        <form
          className="flex flex-col gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            submit();
          }}
        >
          <label htmlFor={`${fieldId}-url`} className="text-sm text-muted-foreground">
            URL
          </label>
          <input
            ref={urlInputRef}
            id={`${fieldId}-url`}
            type="text"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            placeholder="https://example.com or docs/notes.md"
            value={href}
            aria-invalid={error !== null}
            aria-describedby={error ? `${fieldId}-error` : undefined}
            onChange={(event) => {
              setHref(event.target.value);
              setError(null);
            }}
            className={FIELD_CLASS_NAME}
          />
          {target?.mode === "insert" && (
            <>
              <label htmlFor={`${fieldId}-text`} className="text-sm text-muted-foreground">
                Text
              </label>
              <input
                id={`${fieldId}-text`}
                type="text"
                autoComplete="off"
                placeholder="Defaults to the URL"
                value={text}
                onChange={(event) => setText(event.target.value)}
                className={FIELD_CLASS_NAME}
              />
            </>
          )}
          {error && (
            <p id={`${fieldId}-error`} role="alert" className="text-sm text-destructive">
              {error}
            </p>
          )}
          <div className="flex items-center justify-end gap-2">
            {target?.href && (
              <button
                type="button"
                onClick={unlink}
                className="mr-auto rounded-md px-2 py-1 text-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              >
                Remove link
              </button>
            )}
            <button
              type="button"
              onClick={close}
              className="rounded-md px-2 py-1 text-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
            >
              Cancel
            </button>
            <button
              type="submit"
              className="rounded-md bg-primary px-2 py-1 text-sm font-medium text-primary-foreground transition-opacity hover:opacity-90"
            >
              Apply
            </button>
          </div>
        </form>
      </PopoverContent>
    </Popover>
  );
}
