import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, it } from "vitest";

// The server validates component props against vendored copies of these web_core files.
const PINNED_SCHEMAS = [
  {
    file: "src/v1_0/schemas/catalogs/basic/catalog.json",
    serverCopy: "basic_catalog_v1.json",
    sha256: "6db6dcb0e21403c996db708023960d14c5c114c82763c3a1dcedc16adb79269e",
  },
  {
    file: "src/v1_0/schemas/common_types.json",
    serverCopy: "common_types_v1.json",
    sha256: "f6af09717926133df99d7c5f42e1bfa309bc648617f6655984eb284640788712",
  },
];

const WEB_CORE = resolve(__dirname, "../../node_modules/@a2ui/web_core");

describe("@a2ui/web_core schemas", () => {
  it.each(PINNED_SCHEMAS)(
    "pins the web_core source of the server's $serverCopy",
    ({ file, serverCopy, sha256 }) => {
      const digest = createHash("sha256")
        .update(readFileSync(resolve(WEB_CORE, file)))
        .digest("hex");

      expect(
        digest,
        `@a2ui/web_core's ${file} changed. Update the server's copies in ` +
          `integrations/a2ui/src/omnigent_a2ui/schemas/ (basic_catalog_v1.json and ` +
          `common_types_v1.json; this file is ${serverCopy}) along with the web_core upgrade, ` +
          `then update this pin.`,
      ).toBe(sha256);
    },
  );
});
