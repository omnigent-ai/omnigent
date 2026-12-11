import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("./check-version.mjs", import.meta.url));

for (const [name, command, status] of [
  ["accepts the pinned version", "echo 11.15.1", 0],
  ["rejects another version", "echo 11.25.0", 1],
  ["rejects a broken executable", "echo 'broken executable' >&2; exit 2", 1],
]) {
  test(name, (t) => {
    const root = mkdtempSync(join(tmpdir(), "pnpm-version-"));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const bin = join(root, "bin");
    mkdirSync(bin);
    writeFileSync(
      join(root, "package.json"),
      JSON.stringify({ packageManager: "pnpm@11.15.1" }),
    );
    writeFileSync(join(bin, "pnpm"), `#!/bin/sh\n${command}\n`, {
      mode: 0o755,
    });
    const result = spawnSync(process.execPath, [script], {
      env: {
        ...process.env,
        GITHUB_WORKSPACE: root,
        PATH: `${bin}:${process.env.PATH}`,
      },
      encoding: "utf8",
    });
    assert.equal(result.status, status, result.stderr);
    if (status !== 0) assert.match(result.stderr, /Expected pnpm 11\.15\.1/);
  });
}
