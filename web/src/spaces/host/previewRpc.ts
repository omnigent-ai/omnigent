// A space's data calls answered from memory, so a template can run in its preview with its own
// sample data and nothing is saved.

import { BridgeError } from "./spaceBridge";
import type { SpaceMethod } from "../sdk/spaceProtocol";

interface PreviewDocument {
  id: string;
  value: unknown;
  version: string;
  created_at: string;
  updated_at: string;
  created_by: string;
  updated_by: string;
}

export type PreviewRpc = (method: SpaceMethod, params: Record<string, unknown>) => Promise<unknown>;

/** The records a preview starts with, by collection. */
export type PreviewRecords = Record<string, { id: string; value: unknown }[]>;

export function createPreviewRpc(
  now: () => string = () => new Date().toISOString(),
  seed: PreviewRecords = {},
): PreviewRpc {
  const collections = new Map<string, Map<string, PreviewDocument>>();
  let counter = 0;
  const copy = (document: PreviewDocument) => structuredClone(document);
  for (const [name, records] of Object.entries(seed)) {
    const at = now();
    collections.set(
      name,
      new Map(
        records.map((record) => [
          record.id,
          {
            id: record.id,
            value: structuredClone(record.value),
            version: "v0",
            created_at: at,
            updated_at: at,
            created_by: "preview",
            updated_by: "preview",
          },
        ]),
      ),
    );
  }
  return async (method, params) => {
    const name = String(params.collection);
    const documents = collections.get(name) ?? new Map<string, PreviewDocument>();
    collections.set(name, documents);
    const id = typeof params.id === "string" ? params.id : undefined;
    const existing = id === undefined ? undefined : documents.get(id);
    switch (method) {
      case "data.v1.get":
        return existing ? copy(existing) : null;
      case "data.v1.list": {
        const limit = typeof params.limit === "number" ? params.limit : 100;
        const all = [...documents.values()];
        // A cursor names the last record a page returned; a missing one (deleted meanwhile) ends the list.
        const after =
          typeof params.cursor === "string"
            ? all.findIndex((document) => document.id === params.cursor) + 1 || all.length
            : 0;
        const page = all.slice(after, after + limit);
        const more = after + limit < all.length && page.length > 0;
        return {
          items: page.map(copy),
          next_cursor: more ? page[page.length - 1].id : null,
        };
      }
      case "data.v1.create": {
        counter += 1;
        // A generated ID skips any a seeded record already holds.
        let recordId = id;
        while (recordId === undefined) {
          const candidate = `preview-${counter}`;
          if (!documents.has(candidate)) recordId = candidate;
          else counter += 1;
        }
        if (documents.has(recordId)) {
          throw new BridgeError("CONFLICT", "A record with that ID already exists.");
        }
        const at = now();
        const document = {
          id: recordId,
          value: structuredClone(params.value),
          version: `v${counter}`,
          created_at: at,
          updated_at: at,
          created_by: "preview",
          updated_by: "preview",
        };
        documents.set(recordId, document);
        return copy(document);
      }
      case "data.v1.replace":
      case "data.v1.delete": {
        if (!existing || id === undefined) {
          throw new BridgeError("NOT_FOUND", "The record does not exist.");
        }
        if (existing.version !== params.if_version) {
          throw new BridgeError("CONFLICT", "The record changed since it was read.");
        }
        counter += 1;
        if (method === "data.v1.delete") {
          documents.delete(id);
          return { id, version: `v${counter}`, deleted: true };
        }
        const replaced = {
          ...existing,
          value: structuredClone(params.value),
          version: `v${counter}`,
          updated_at: now(),
        };
        documents.set(id, replaced);
        return copy(replaced);
      }
      default:
        throw new BridgeError("UNSUPPORTED", "Use this template to try that.");
    }
  };
}
