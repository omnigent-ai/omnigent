import { createContext, useContext } from "react";
import type { ProjectFile } from "@/lib/factoryApi";
import { documentTextOf } from "@/lib/textEditing/lineEndings";

export interface ProjectFileScope {
  projectId: string;
  file: ProjectFile;
  /** The active viewer's path selected from the file's MIME type. */
  renderPath?: string;
  level: number;
  owner: string;
  portalContainer?: HTMLElement | null;
  readRefusalError?: Error;
  onRetryRead?: () => void;
  readRecoveryPending?: boolean;
  readRecoveryRevision?: number;
  onReadDenied: (refusedAt?: number) => void;
  onReadRefusal: (refused: boolean) => void;
  onOpenLink?: (href: string) => boolean;
  commentActivation?: number;
  pendingComment?: { current: ((targetFileId: string) => boolean) | null };
}

/** Modifier, non-primary and download activations stay with the browser, not the viewer. */
export function isViewerLinkActivation(
  event: Pick<
    MouseEvent,
    "defaultPrevented" | "button" | "metaKey" | "ctrlKey" | "altKey" | "shiftKey"
  >,
  anchor: Element,
): boolean {
  if (event.defaultPrevented || event.button !== 0) return false;
  if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return false;
  if (anchor.closest('[contenteditable="true"]') || anchor.hasAttribute("download")) return false;
  try {
    const href = anchor.getAttribute("href") ?? "";
    return !new URL(href, window.location.href).searchParams.has("download");
  } catch {
    return false;
  }
}

export const ProjectFileScopeContext = createContext<ProjectFileScope | null>(null);

export function projectFileScopeId(projectId: string, fileId: string): string {
  return `temp:project-file:${projectId}:${fileId}`;
}

export function useProjectFileScope(id?: string | null): ProjectFileScope | null {
  const scope = useContext(ProjectFileScopeContext);
  return scope && id === projectFileScopeId(scope.projectId, scope.file.id) ? scope : null;
}

export function projectFileContentUrl(id: string): string | null {
  const match = /^temp:project-file:([^:]+):([^:]+)$/.exec(id);
  return match
    ? `/v1/projects/${encodeURIComponent(match[1])}/files/${encodeURIComponent(match[2])}/content`
    : null;
}

export interface ProjectDocumentSource {
  initialText: string;
  revision: string;
  hasBom: boolean;
  lineBreak: "\n" | "\r\n" | "\r";
}

/** Preserve Source's replacement characters for preview, but never save a lossy decoding. */
export async function decodeProjectText(blob: Blob, revision?: string) {
  const bytes = await blob.arrayBuffer();
  let raw: string;
  try {
    raw = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    return { content: new TextDecoder().decode(bytes) };
  }
  // Keep the BOM out of Source's comment offsets and the editable text.
  const hasBom = raw.startsWith("\uFEFF");
  const content = hasBom ? raw.slice(1) : raw;
  if (!revision) return { content };

  // A textarea cannot preserve mixed line endings.
  const hasBareCR = /\r(?!\n)/.test(content);
  if (hasBareCR && content.includes("\n")) return { content };
  const hasCRLF = content.includes("\r\n");
  if (hasCRLF && /(^|[^\r])\n/.test(content)) return { content };
  const projectEditSource: ProjectDocumentSource = {
    revision,
    hasBom,
    initialText: documentTextOf(content),
    lineBreak: hasBareCR ? "\r" : hasCRLF ? "\r\n" : "\n",
  };
  return { content, projectEditSource };
}
