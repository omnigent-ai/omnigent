/**
 * Harness-id canonicalization, mirroring `canonicalize_harness` in
 * `omnigent/harness_aliases.py`. The server is the authority; keep this table in
 * step with its merged alias table (builtin plus ACP rows).
 *
 * Use it wherever the client compares a declared harness list with a selected
 * harness, so both sides fold to the same id the server checks.
 */

const HARNESS_ALIASES: Readonly<Record<string, string>> = {
  agy: "antigravity",
  "agy-native": "antigravity-native",
  claude: "claude-sdk",
  devin: "devin-native",
  "devin-acp": "devin-native",
  "github-copilot": "copilot",
  "google-antigravity": "antigravity",
  "grok-build": "grok",
  "kimi-code": "kimi",
  "native-agy": "antigravity-native",
  "native-antigravity": "antigravity-native",
  "native-devin": "devin-native",
  "native-goose": "goose-native",
  "native-hermes": "hermes-native",
  "native-kimi": "kimi-native",
  "native-kiro": "kiro-native",
  "native-opencode": "opencode-native",
  "native-pi": "pi-native",
  "native-qwen": "qwen-native",
  opencode: "opencode-native",
  "openai-agents-sdk": "openai-agents",
  "qwen-code": "qwen",
};

/**
 * The canonical harness id for `harness`. Namespaced generic-ACP ids
 * (`acp:<slug>`) fold to `acp`; unknown ids come back unchanged.
 *
 * @param harness - A harness id, canonical or alias, e.g. `"native-goose"`.
 * @returns The canonical id, e.g. `"goose-native"`.
 */
export function canonicalHarness(harness: string): string {
  if (harness.startsWith("acp:")) return "acp";
  return HARNESS_ALIASES[harness] ?? harness;
}
