// Guards the native/HTTP byte contract at UTF-8 and multi-block padding boundaries.
import { createHash } from "node:crypto";
import { expect, it } from "vitest";
import { sha256, sha256ForHttp } from "./sha256";

it.each([
  "",
  "abc",
  "é🙂",
  ...[55, 56, 63, 64, 65, 127, 128, 1000].map((size) => "a".repeat(size)),
])("matches standard SHA-256 for vector %#", async (input) => {
  const expected = createHash("sha256").update(input, "utf8").digest("hex");
  expect(sha256ForHttp(input)).toBe(expected);
  expect(await sha256(input)).toBe(expected);
});
