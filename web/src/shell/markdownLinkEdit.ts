// Link insertion, editing and removal for the Markdown rich-text editor's
// link form. Each edit is one transaction flagged as a form edit, because the
// form's fields hold focus when it lands.

import { Extension, getMarkRange } from "@tiptap/core";
import type { Editor } from "@tiptap/core";
import { FORM_EDIT_META } from "./codeBlockLanguageEdit";

interface LinkFormShortcutStorage {
  /** Opens the editor's link form; set while its toolbar is mounted. */
  open: (() => void) | null;
}

declare module "@tiptap/core" {
  interface Storage {
    linkFormShortcut: LinkFormShortcutStorage;
  }
}

/**
 * Opens the link form on LINK_CHORD (editorOwnedChords.ts). It outranks
 * Underline, whose ⌘U binding ProseMirror would otherwise also run for ⌘⇧U.
 */
export const LinkFormShortcut = Extension.create<object, LinkFormShortcutStorage>({
  name: "linkFormShortcut",
  priority: 200,
  addStorage() {
    return { open: null };
  },
  addKeyboardShortcuts() {
    const open = () => {
      if (!this.storage.open) return false;
      this.storage.open();
      return true;
    };
    // With Shift held the key is "U"; the lowercase name matches by key code.
    return { "Mod-Shift-u": open, "Mod-Shift-U": open };
  },
});

/** What the link form acts on, captured when it opens. */
export interface LinkTarget {
  /** `insert` adds new linked text at a caret; `selection` links selected text; `edit` changes a link. */
  mode: "insert" | "selection" | "edit";
  from: number;
  to: number;
  /** The current link's destination, or "" when the target holds no link. */
  href: string;
}

// A colon before digits is a host's port (`example.com:8080`), not a scheme.
const SCHEME = /^[a-z][a-z\d+.-]*:(?!\d)/i;
const EMAIL = /^[^\s@/:]+@[^\s@/:]+\.[a-z]{2,}$/i;
const LEADING_HOST = /^(localhost|[a-z\d-]+(?:\.[a-z\d-]+)+)(?::\d+)?(?:[/?#]|$)/i;
// Bare names like `notes.md` are workspace files, not hosts.
const FILE_EXTENSIONS = new Set([
  "md",
  "markdown",
  "mdx",
  "txt",
  "rst",
  "html",
  "htm",
  "json",
  "yaml",
  "yml",
  "toml",
  "csv",
  "pdf",
  "png",
  "jpg",
  "jpeg",
  "gif",
  "svg",
  "py",
  "ts",
  "tsx",
  "js",
  "sh",
]);

/**
 * The destination to store for what the user typed. A bare host such as
 * `example.com/page` or `www.example.com` gets `https://`, and a bare email
 * address `mailto:`; schemes and workspace paths are kept as typed.
 */
export function normalizeLinkHref(input: string): string {
  const href = input.trim();
  if (!href || SCHEME.test(href) || /^[/.#?]/.test(href)) return href;
  if (EMAIL.test(href)) return `mailto:${href}`;
  if (/^www\./i.test(href)) return `https://${href}`;
  const host = LEADING_HOST.exec(href)?.[1];
  if (!host) return href;
  if (host.toLowerCase() === "localhost") return `http://${href}`;
  const topLevel = host.slice(host.lastIndexOf(".") + 1).toLowerCase();
  if (!/^[a-z]{2,}$/.test(topLevel) || FILE_EXTENSIONS.has(topLevel)) return href;
  return `https://${href}`;
}

/** The link form's target for the current selection. */
export function linkTargetAt(editor: Editor): LinkTarget {
  const { state } = editor;
  const { from, to, empty, $from } = state.selection;
  const linkType = state.schema.marks.link;
  const href = (editor.getAttributes("link").href as string | undefined) ?? "";
  if (!empty || !linkType) return { mode: "selection", from, to, href };
  const mark = [...($from.nodeAfter?.marks ?? []), ...($from.nodeBefore?.marks ?? [])].find(
    (candidate) => candidate.type === linkType,
  );
  const range = mark ? getMarkRange($from, linkType, mark.attrs) : undefined;
  if (!mark || !range) return { mode: "insert", from, to: from, href: "" };
  return { mode: "edit", from: range.from, to: range.to, href: String(mark.attrs.href ?? "") };
}

/** Whether the editor's Link extension accepts `href`, which rejects `javascript:` and similar. */
export function isAllowedLinkHref(editor: Editor, href: string): boolean {
  return href !== "" && editor.can().setLink({ href });
}

/**
 * Links the target's text to `href`, or inserts `text` (the URL when blank) as
 * a new link at an insert target, leaving the caret after the link. False,
 * with the document unchanged, when the destination isn't allowed there.
 */
export function applyLink(editor: Editor, target: LinkTarget, href: string, text = ""): boolean {
  if (!href) return false;
  const canLink = editor
    .can()
    .chain()
    .setTextSelection({ from: target.from, to: target.to })
    .setLink({ href })
    .run();
  if (!canLink) return false;
  const chain = editor.chain().focus(null, { scrollIntoView: false });
  if (target.mode === "insert") {
    const label = text.trim() || href;
    chain
      .insertContentAt(target.from, {
        type: "text",
        text: label,
        marks: [{ type: "link", attrs: { href } }],
      })
      .setTextSelection(target.from + label.length);
  } else {
    chain
      .setTextSelection({ from: target.from, to: target.to })
      .setLink({ href })
      .setTextSelection(target.to);
  }
  return chain.setMeta(FORM_EDIT_META, true).run();
}

/** Removes the link from the target's text, leaving the caret after it. */
export function removeLink(editor: Editor, target: LinkTarget): boolean {
  if (target.mode === "insert") return false;
  return editor
    .chain()
    .focus(null, { scrollIntoView: false })
    .setTextSelection({ from: target.from, to: target.to })
    .unsetLink()
    .setTextSelection(target.to)
    .setMeta(FORM_EDIT_META, true)
    .run();
}
