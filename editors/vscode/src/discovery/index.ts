/**
 * Local-server discovery (A3): read the CLI's local_server.pid, parse it,
 * confirm liveness, and (optionally) probe /health. The pure logic lives in
 * pidfile.ts / health.ts; this module wires the filesystem + network IO behind
 * an injectable interface so it can be exercised without touching the real
 * home directory or network.
 */
import { homedir } from "node:os";
import { isAbsolute, join } from "node:path";
import { statSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { parsePidfile, PidfileResult } from "./pidfile";
import { isPidAlive } from "./liveness";
import { DEFAULT_HEALTH_TIMEOUT_MS, HealthOutcome, probeHealth } from "./health";

export * from "./pidfile";
export * from "./health";
export { isPidAlive } from "./liveness";

/** Omnigent's directory below one XDG base directory; relative values are ignored. */
function xdgDir(variable: string, ...fallback: string[]): string {
  const value = process.env[variable] ?? "";
  return join(isAbsolute(value) ? value : join(homedir(), ...fallback), "omnigent");
}

/** Where the CLI writes its pidfile. Same rules as omnigent/state_layout.py. */
export function pidfilePath(): string {
  const stat = (path: string) => statSync(path, { throwIfNoEntry: false });
  const legacy = join(homedir(), ".omnigent");
  const data = xdgDir("XDG_DATA_HOME", ".local", "share");
  const config = join(xdgDir("XDG_CONFIG_HOME", ".config"), "config.yaml");
  const usesXdg = stat(data)?.isDirectory() || stat(config)?.isFile();
  const usesLegacy =
    process.platform === "win32" ||
    (!usesXdg &&
      [".omnigent", ".omnigents", ".omniagents"].some((name) =>
        stat(join(homedir(), name))?.isDirectory(),
      ));
  return join(usesLegacy ? legacy : data, "local_server.pid");
}

/** Injectable IO surface so discovery is testable without real fs/net/os. */
export interface DiscoveryIO {
  readPidfile(): Promise<string | null>;
  isPidAlive(pid: number): boolean;
  probeHealth(base: string, timeoutMs: number): Promise<HealthOutcome>;
}

/** Default IO backed by the real filesystem / OS / network. */
export const defaultDiscoveryIO: DiscoveryIO = {
  async readPidfile() {
    try {
      return await readFile(pidfilePath(), "utf8");
    } catch {
      return null;
    }
  },
  isPidAlive,
  probeHealth: (base, timeoutMs) => probeHealth(base, timeoutMs),
};

export type LocalDiscovery =
  | { found: false; reason: "no-pidfile" | "malformed" | "dead" }
  | { found: true; baseUrl: string; pid: number; port: number; health: HealthOutcome };

/**
 * Attempt to discover a usable local server. Returns the parsed/probed result;
 * the caller decides whether `health === 'ok'` is required (it is, per §2/§4).
 */
export async function discoverLocalServer(
  io: DiscoveryIO = defaultDiscoveryIO,
  timeoutMs: number = DEFAULT_HEALTH_TIMEOUT_MS,
): Promise<LocalDiscovery> {
  const content = await io.readPidfile();
  if (content === null) {
    return { found: false, reason: "no-pidfile" };
  }

  const parsed: PidfileResult = parsePidfile(content, false);
  // Re-parse with the real liveness observation only if structurally valid.
  if (parsed.status === "malformed") {
    return { found: false, reason: "malformed" };
  }

  const alive = io.isPidAlive(parsed.pid);
  const result = parsePidfile(content, alive);
  if (result.status !== "ok") {
    return { found: false, reason: "dead" };
  }

  const health = await io.probeHealth(result.baseUrl, timeoutMs);
  return { found: true, baseUrl: result.baseUrl, pid: result.pid, port: result.port, health };
}
