// The host-owned Chrome runs the agent's browser tools from Python (omnigent/runner);
// these fixtures pin the desktop behavior that code ports, and the Python tests read
// the same files, so a change on either side fails one of them.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { describe, it } = require("node:test");

const {
  isAgentConnectionAllowed,
  isAgentNavigationAllowed,
  isInternalAddress,
} = require("../src/browserUrlPolicy");
const { parseKeyCombo } = require("../src/browserInput");

const fixture = (name) =>
  JSON.parse(fs.readFileSync(path.join(__dirname, "fixtures", name), "utf8"));

describe("host-owned Chrome parity fixtures", () => {
  it("agent-navigation-policy.json matches the desktop's policy", () => {
    const { addresses, urls, connections } = fixture("agent-navigation-policy.json");
    for (const { address, internal } of addresses) {
      assert.equal(isInternalAddress(address), internal, address);
    }
    for (const { url, allow_localhost: allowLocalhost, error } of urls) {
      const verdict = isAgentNavigationAllowed(url, { allowLocalhost });
      assert.equal(verdict.ok ? null : verdict.error, error, url);
    }
    for (const { url, ip, allow_localhost: allowLocalhost, error } of connections) {
      const verdict = isAgentConnectionAllowed(url, ip ?? undefined, { allowLocalhost });
      assert.equal(verdict.ok ? null : verdict.error, error, `${url} ${ip}`);
    }
  });

  it("key-combos.json matches the desktop's key parsing", () => {
    for (const { combo, platform, parsed, error } of fixture("key-combos.json").key_combos) {
      if (error !== undefined) {
        assert.throws(() => parseKeyCombo(combo, platform), { message: error }, combo);
      } else {
        assert.deepEqual(parseKeyCombo(combo, platform), parsed, combo);
      }
    }
  });
});
