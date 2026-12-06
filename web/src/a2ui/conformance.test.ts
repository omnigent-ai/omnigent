// The fixtures in __fixtures__ are copies of the server's shared ones in
// integrations/a2ui/tests/fixtures/, so both sides run the same cases. The web prettier
// hook reformats them, so they are compared as data rather than bytes.
import { MessageProcessor } from "@a2ui/web_core";
import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import conformance from "./__fixtures__/data_model_conformance.json";
import parity from "./__fixtures__/renderer_parity.json";
import { A2uiSurfaceIndex } from "@/lib/a2uiSurfaceIndex";

import { omnigentCatalog } from "./catalog";
import { rendererFor, syncInstance } from "./sessionRenderer";
import {
  bookingFormMessages,
  FIXTURE_INSTANCE_ID,
  mutationItem,
  OMNIGENT_CATALOG_ID,
} from "./testFixtures";

interface ConformanceCase {
  name: string;
  model: Record<string, unknown>;
  path: string;
  value: unknown;
  expected: { model: unknown } | { error: true };
}

interface ParityCase {
  name: string;
  messages: unknown[];
  accepted: boolean;
  /** The JSON Pointer the server rejects at, when it does. */
  path?: string;
  /** The server refuses it deliberately, but the renderer accepts it. */
  server_only?: boolean;
}

/** The server fixtures as copied: sha256 of their data, as compact JSON. */
const SERVER_FIXTURES = [
  {
    name: "data_model_conformance.json",
    sha256: "5aeaade72dbec9a3cd73ffc94a284dad578c6257673546e631a79cbccadca569",
  },
  {
    name: "renderer_parity.json",
    sha256: "d6be5cb249869ba063311a3f5d04a761a3334e3963def874165a5e6fe10aa159",
  },
];

const readJson = (path: string): unknown => JSON.parse(readFileSync(path, "utf8"));

const TITLE_EXTENSION = "omnigent_title";
const MAX_TITLE_LENGTH = 200;

const createWith = (metadata: Record<string, unknown>) => ({
  version: "1.0",
  createSurface: { surfaceId: "titled", catalogId: OMNIGENT_CATALOG_ID, metadata },
});

describe("A2UI wire conformance", () => {
  it("accepts the title in createSurface.metadata.extensions.omnigent_title", () => {
    const processor = new MessageProcessor([omnigentCatalog]);

    processor.processMessages([
      createWith({ extensions: { [TITLE_EXTENSION]: "Booking form" } }),
    ] as never);

    const surface = processor.getSurface("titled");
    expect(surface).toBeDefined();
    expect(surface!.metadata?.extensions).toEqual({ [TITLE_EXTENSION]: "Booking form" });
  });

  it("accepts a title of the maximum length", () => {
    const processor = new MessageProcessor([omnigentCatalog]);
    const title = "t".repeat(MAX_TITLE_LENGTH);

    processor.processMessages([createWith({ extensions: { [TITLE_EXTENSION]: title } })] as never);

    expect(processor.getSurface("titled")?.metadata?.extensions?.[TITLE_EXTENSION]).toBe(title);
  });

  it("rejects a title elsewhere in createSurface.metadata", () => {
    const processor = new MessageProcessor([omnigentCatalog]);

    expect(() =>
      processor.processMessages([createWith({ title: "Booking form" })] as never),
    ).toThrow();
  });

  it("processes the booking fixture, which carries its title the same way", () => {
    const processor = new MessageProcessor([omnigentCatalog]);

    processor.processMessages(bookingFormMessages as never);

    const surface = processor.getSurface("booking");
    expect(surface?.componentsModel.get("root")?.type).toBe("Column");
    expect(surface?.metadata?.extensions?.omnigent_title).toBe("Booking form");
  });
});

describe("updateDataModel conformance with the server", () => {
  it.each((conformance.cases as ConformanceCase[]).map((entry) => [entry.name, entry] as const))(
    "%s",
    (_name, entry) => {
      const processor = new MessageProcessor([omnigentCatalog]);
      processor.processMessages([
        { version: "1.0", createSurface: { surfaceId: "model", catalogId: OMNIGENT_CATALOG_ID } },
        { version: "1.0", updateDataModel: { surfaceId: "model", path: "/", value: entry.model } },
      ] as never);
      const surface = processor.getSurface("model")!;
      const update = () =>
        processor.processMessages([
          {
            version: "1.0",
            updateDataModel: { surfaceId: "model", path: entry.path, value: entry.value },
          },
        ] as never);

      if ("error" in entry.expected) {
        expect(update).toThrow();
        return;
      }
      update();
      // As JSON, so an array element the renderer leaves undefined compares as null.
      expect(JSON.parse(JSON.stringify(surface.dataModel.get("/")))).toEqual(entry.expected.model);
    },
  );
});

describe("shared A2UI fixtures", () => {
  it.each(SERVER_FIXTURES)("$name holds the server's cases", ({ name, sha256 }) => {
    const copy = readJson(resolve(__dirname, "__fixtures__", name));
    const server = resolve(__dirname, "../../../integrations/a2ui/tests/fixtures", name);
    const recopy = `Copy integrations/a2ui/tests/fixtures/${name} again.`;

    expect(createHash("sha256").update(JSON.stringify(copy)).digest("hex"), recopy).toBe(sha256);
    // Where the server's fixtures are in the tree too, the copy must still match them.
    if (existsSync(server)) expect(copy, recopy).toEqual(readJson(server));
  });
});

// Through the app's own path: syncInstance also rejects what the processor allows, such as an
// unknown component, so a batch the server rejects must leave the instance failed. A
// server-only case is one the server refuses and the renderer deliberately still accepts.
describe("renderer parity with the server", () => {
  it.each((parity.cases as ParityCase[]).map((entry) => [entry.name, entry] as const))(
    "%s",
    (_name, entry) => {
      const index = new A2uiSurfaceIndex();
      index.add(mutationItem({ revision: 1, messages: entry.messages }));
      const renderer = rendererFor(index);

      syncInstance(renderer, index, FIXTURE_INSTANCE_ID);

      expect(renderer.failed.has(FIXTURE_INSTANCE_ID)).toBe(!entry.accepted && !entry.server_only);
    },
  );
});
