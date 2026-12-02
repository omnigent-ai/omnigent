// Files kept in IndexedDB as their bytes and metadata, which every browser can store.

export interface SavedFile {
  name: string;
  type: string;
  lastModified: number;
  bytes: ArrayBuffer;
}

/** Resolves once `transaction` commits; rejects if it fails or aborts (a full disk, say). */
export function committed(transaction: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    transaction.oncomplete = () => resolve();
    transaction.onerror = () => reject(transaction.error ?? new Error("IndexedDB failed"));
    transaction.onabort = () => reject(transaction.error ?? new Error("IndexedDB aborted"));
  });
}

async function bytesOf(file: File): Promise<ArrayBuffer> {
  if (typeof file.arrayBuffer === "function") return file.arrayBuffer();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error ?? new Error("Couldn't read the file"));
    reader.readAsArrayBuffer(file);
  });
}

/** `file` read into a record IndexedDB can store. */
export async function savedFile(file: File): Promise<SavedFile> {
  return {
    name: file.name,
    type: file.type,
    lastModified: file.lastModified,
    bytes: await bytesOf(file),
  };
}

/** A stored record as a File again. */
export function restoredFile(file: SavedFile): File {
  return new File([file.bytes], file.name, { type: file.type, lastModified: file.lastModified });
}
