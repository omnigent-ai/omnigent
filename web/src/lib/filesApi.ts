import { attachmentFilename } from "./attachments";
import type { UploadProgressListener } from "./host";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export interface UploadedFile {
  id: string;
  filename: string;
  bytes: number;
  created_at: number;
}

/**
 * Upload one file to a session. `signal` stops the upload; `onUploadProgress` is told how much
 * has gone, where the transport can say.
 */
export async function uploadFile(
  sessionId: string,
  file: File,
  guard: { signal?: AbortSignal; onUploadProgress?: UploadProgressListener } = {},
): Promise<UploadedFile> {
  const form = new FormData();
  const filename = attachmentFilename(file);
  form.append("file", file, filename);
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files`,
    {
      method: "POST",
      body: form,
      signal: guard.signal,
      onUploadProgress: guard.onUploadProgress,
    },
  );
  // Carry the server's reason ("Unsupported attachment type 'application/zip'…"
  // for 415, the size cap for 413) rather than a bare status number, so the
  // failure tells the user what to do about it.
  if (!res.ok) throw await apiErrorFromResponse(res);
  return uploadedFileOf((await res.json()) as FileResource, { filename, bytes: file.size });
}

interface FileResource {
  id: string;
  name?: string;
  metadata?: {
    filename?: string;
    bytes?: number;
    created_at?: number;
  };
}

function uploadedFileOf(
  resource: FileResource,
  fallback: { filename: string; bytes: number },
): UploadedFile {
  return {
    id: resource.id,
    filename: resource.metadata?.filename ?? resource.name ?? fallback.filename,
    bytes: resource.metadata?.bytes ?? fallback.bytes,
    created_at: resource.metadata?.created_at ?? 0,
  };
}

/** Every file stored in a session, oldest first: uploads, the agent's files, and forked copies. */
export async function listSessionFiles(sessionId: string): Promise<UploadedFile[]> {
  const files: UploadedFile[] = [];
  let after: string | null = null;
  // Each page's cursor comes from the previous one, so the fetches cannot run in parallel.
  /* oxlint-disable no-await-in-loop */
  for (;;) {
    const params = new URLSearchParams({ limit: "1000", order: "asc" });
    if (after !== null) params.set("after", after);
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files?${params}`,
    );
    if (!res.ok) throw await apiErrorFromResponse(res);
    const page = (await res.json()) as {
      data: FileResource[];
      has_more?: boolean;
      last_id?: string | null;
    };
    for (const resource of page.data) {
      files.push(uploadedFileOf(resource, { filename: resource.id, bytes: 0 }));
    }
    // A cursor that stops advancing would repeat the same request forever.
    if (!page.has_more || page.last_id == null || page.last_id === after) break;
    after = page.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return files;
}

export async function deleteSessionFile(sessionId: string, fileId: string): Promise<void> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files/${encodeURIComponent(fileId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/**
 * Download a session's uploaded file back into a `File`, e.g. to attach it again.
 *
 * @param sessionId - The session the file was uploaded to.
 * @param fileId - The file's id from its message block.
 * @param filename - Name for the returned file, e.g. ``"chart.png"``.
 * @throws ApiError when the server refuses the download.
 */
export async function downloadSessionFile(
  sessionId: string,
  fileId: string,
  filename: string,
): Promise<File> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/resources/files/${encodeURIComponent(fileId)}/content`,
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  const blob = await res.blob();
  // Its bytes, not the Blob itself: a File from another implementation (e.g. a test
  // DOM's) doesn't recognize the fetch Blob and stores "[object Blob]".
  return new File([await blob.arrayBuffer()], filename, { type: blob.type });
}
