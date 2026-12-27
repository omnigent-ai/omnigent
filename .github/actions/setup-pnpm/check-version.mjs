import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const { packageManager } = JSON.parse(
  readFileSync(
    join(process.env.GITHUB_WORKSPACE || process.cwd(), "package.json"),
    "utf8",
  ),
);
if (typeof packageManager !== "string" || !packageManager.startsWith("pnpm@")) {
  console.error("::error::package.json must pin pnpm in its packageManager field.");
  process.exit(1);
}

const expected = packageManager.slice("pnpm@".length).split("+")[0];
const result = spawnSync("pnpm", ["--version"], { encoding: "utf8" });
const actual = result.stdout?.trim();
if (result.status !== 0 || !expected || actual !== expected) {
  console.error(
    `::error::Expected pnpm ${expected}, but pnpm --version returned ${JSON.stringify(actual)} (exit ${result.status}).`,
  );
  if (result.error) console.error(result.error.message);
  if (result.stderr) console.error(result.stderr.trim());
  process.exit(1);
}
console.log(`Verified pnpm ${expected}.`);
