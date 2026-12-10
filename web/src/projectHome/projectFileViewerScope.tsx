import { createContext, useContext } from "react";
import type { FileContentResponse } from "@/hooks/useFileContent";
import type { ProjectFile } from "@/lib/factoryApi";

export interface ProjectFileScope {
  projectId: string;
  file: ProjectFile;
  contentPresentation?: FileContentResponse;
  /** The active viewer's MIME-selected path, including a retained dirty presentation. */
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
  onOpenLink?: (href: string, newTab?: boolean) => boolean;
}

export const ProjectFileScopeContext = createContext<ProjectFileScope | null>(null);

export function projectFileScopeId(projectId: string, fileId: string): string {
  return `temp:project-file:${projectId}:${fileId}`;
}

export function useProjectFileScope(id?: string | null): ProjectFileScope | null {
  const scope = useContext(ProjectFileScopeContext);
  return scope && id === projectFileScopeId(scope.projectId, scope.file.id) ? scope : null;
}

export function projectTextEditable(file: ProjectFile): boolean {
  const mime = file.content_type.split(";", 1)[0].trim().toLowerCase();
  return (
    (mime.startsWith("text/") && mime !== "text/html") ||
    mime === "application/json" ||
    mime === "application/xml"
  );
}

export function projectFileContentUrl(id: string): string | null {
  const match = /^temp:project-file:([^:]+):([^:]+)$/.exec(id);
  return match
    ? `/v1/projects/${encodeURIComponent(match[1])}/files/${encodeURIComponent(match[2])}/content`
    : null;
}

/** Refuse lossy decoding before exposing project bytes to an editor. Keep a UTF-8 BOM. */
export async function decodeProjectText(blob: Blob): Promise<string | null> {
  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(
      await blob.arrayBuffer(),
    );
  } catch {
    return null;
  }
}
