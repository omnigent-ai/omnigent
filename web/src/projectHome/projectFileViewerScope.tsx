import { createContext, useContext } from "react";
import type { ProjectFile } from "@/lib/factoryApi";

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

/** Preserve Source's replacement characters for preview, but never save a lossy decoding. */
export async function decodeProjectText(blob: Blob) {
  const bytes = await blob.arrayBuffer();
  try {
    return { content: new TextDecoder("utf-8", { fatal: true }).decode(bytes), validUtf8: true };
  } catch {
    return { content: new TextDecoder().decode(bytes), validUtf8: false };
  }
}
