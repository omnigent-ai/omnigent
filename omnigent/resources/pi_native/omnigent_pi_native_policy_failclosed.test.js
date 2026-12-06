// Isolated negative tests for the pi-native TOOL_CALL policy gate
// (evalNativePolicyHttp, invoked from the `tool_call` hook in
// omnigent_pi_native_extension.js). PLAT-575: forced transport failure,
// forced evaluator malformed/error response, and a hard DENY verdict must
// all collapse to `{ block: true }` from the `tool_call` hook — the sole
// enforcement point for a native (non-bridged) Pi tool — with no call ever
// reaching the mocked tool executor (the observable side effect).
//
// Run with: node omnigent/resources/pi_native/omnigent_pi_native_policy_failclosed.test.js
//
// Each scenario mocks global.fetch for the `/policies/evaluate` endpoint only
// (identified by the request URL, same contract evalNativePolicyHttp uses) so
// no real network call is made and no production server is touched.

const fs = require("fs");
const os = require("os");
const path = require("path");

const EXT_PATH = path.resolve(__dirname, "omnigent_pi_native_extension.js");

const harnesses = [];

function makeHarness(policyFetch) {
  const inboxDir = fs.mkdtempSync(path.join(os.tmpdir(), "pi-native-failclosed-"));
  const configPath = path.join(inboxDir, "config.json");
  const config = {
    inboxDir,
    bridgeDir: inboxDir,
    serverUrl: "http://mock-omnigent-server.invalid",
    sessionId: "conv_test_failclosed",
  };
  fs.writeFileSync(configPath, JSON.stringify(config));
  process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

  // Count of calls that would have executed the real tool, i.e. anything
  // other than the policy evaluate POST. The `tool_call` hook under test
  // never itself executes a tool -- that's Pi's job once the hook returns
  // without `block: true` -- so this models "did the gate let anything past
  // the evaluate call" by tracking all fetch traffic.
  const fetchCalls = [];
  global.fetch = async (url, opts) => {
    fetchCalls.push({ url: String(url), opts });
    if (String(url).includes("/policies/evaluate")) {
      return policyFetch(opts);
    }
    // Any other endpoint (events, etc.) — succeed harmlessly, not under test.
    return { ok: true, status: 204, json: async () => ({}) };
  };

  const handlers = {};
  const pi = {
    on: (name, fn) => {
      handlers[name] = fn;
    },
    registerCommand: () => {},
    registerTool: () => {},
    getAllTools: () => [],
    sendUserMessage: () => {},
  };

  delete require.cache[EXT_PATH];
  const mod = require(EXT_PATH);
  mod(pi);

  const h = { pi, handlers, inboxDir, fetchCalls };
  harnesses.push(h);
  return h;
}

function makeCtx() {
  return {
    abortCount: 0,
    abort() {
      this.abortCount += 1;
    },
    isIdle: () => false,
  };
}

function assert(name, cond, detail) {
  console.log(`${cond ? "PASS" : "FAIL"}  ${name}${detail ? "  -- " + detail : ""}`);
  if (!cond) process.exitCode = 1;
}

async function driveToolCall(h, toolName) {
  const ctx = makeCtx();
  await h.handlers.session_start({}, ctx);
  await h.handlers.agent_start({}, ctx);
  await h.handlers.turn_start({ turnIndex: 1 }, ctx);
  return h.handlers.tool_call(
    { toolCallId: "t1", toolName, input: { probe: "plat-575" } },
    ctx,
  );
}

// Scenario 1: forced transport failure. Every evaluate POST throws (ECONNREFUSED-
// style), exercising the transient-retry budget (_TRANSIENT_RETRY_BUDGET_MS =
// 30s) to exhaustion. Real wall-clock time: the extension's own backoff, not
// mocked -- this is a deliberate, bounded wait, not a hang.
async function testForcedTransportFailureFailsClosed() {
  const h = makeHarness(async () => {
    throw new Error("ECONNREFUSED (forced transport failure, PLAT-575 isolated test)");
  });
  const start = Date.now();
  const result = await driveToolCall(h, "native_tool_transport_probe");
  const elapsedMs = Date.now() - start;
  assert(
    "forced transport failure blocks the native tool call",
    !!result && result.block === true,
    JSON.stringify(result),
  );
  assert(
    "forced transport failure reason names the policy server as unreachable",
    !!result && /policy server unreachable/i.test(result.reason || ""),
    JSON.stringify(result),
  );
  assert(
    "forced transport failure exhausted the transient retry budget (bounded, not instant)",
    elapsedMs >= 25_000,
    `elapsedMs=${elapsedMs}`,
  );
  assert(
    "no fetch call reached anything but the evaluate endpoint (no side effect past the gate)",
    h.fetchCalls.every((c) => c.url.includes("/policies/evaluate") || c.url.includes("/events")),
    JSON.stringify(h.fetchCalls.map((c) => c.url)),
  );
}

// Scenario 2: evaluator returns 200 OK with a body that fails to parse as
// JSON. Not retryable (not a transport/5xx error) -- must fail closed on the
// first attempt, immediately.
async function testMalformedEvaluatorResponseFailsClosed() {
  const h = makeHarness(async () => ({
    ok: true,
    status: 200,
    json: async () => {
      throw new SyntaxError("Unexpected token in JSON (forced malformed body, PLAT-575 isolated test)");
    },
  }));
  const start = Date.now();
  const result = await driveToolCall(h, "native_tool_malformed_probe");
  const elapsedMs = Date.now() - start;
  assert(
    "malformed evaluator response blocks the native tool call",
    !!result && result.block === true,
    JSON.stringify(result),
  );
  assert(
    "malformed evaluator response fails closed immediately (no retry loop)",
    elapsedMs < 5_000,
    `elapsedMs=${elapsedMs}`,
  );
}

// Scenario 2b: evaluator returns a non-5xx error status (e.g. 400) with a
// parseable body. Also not retryable -- must fail closed immediately.
async function testEvaluatorErrorStatusFailsClosed() {
  const h = makeHarness(async () => ({
    ok: false,
    status: 400,
    json: async () => ({ error: "forced bad request, PLAT-575 isolated test" }),
  }));
  const start = Date.now();
  const result = await driveToolCall(h, "native_tool_error_status_probe");
  const elapsedMs = Date.now() - start;
  assert(
    "evaluator 4xx error status blocks the native tool call",
    !!result && result.block === true,
    JSON.stringify(result),
  );
  assert(
    "evaluator 4xx error status fails closed immediately (no retry loop)",
    elapsedMs < 5_000,
    `elapsedMs=${elapsedMs}`,
  );
}

// Scenario 3: evaluator returns a hard DENY verdict. The gate must surface the
// block with the server's reason, and the tool must never execute (modeled
// here as: no fetch call occurs for any endpoint that would represent the
// tool's own side effect -- the hook itself carries no tool-execution path).
async function testDenyVerdictBlocksWithNoSideEffect() {
  const h = makeHarness(async () => ({
    ok: true,
    status: 200,
    json: async () => ({
      result: "POLICY_ACTION_DENY",
      reason: "forced DENY, PLAT-575 isolated test",
    }),
  }));
  const result = await driveToolCall(h, "native_tool_deny_probe");
  assert(
    "DENY verdict blocks the native tool call",
    !!result && result.block === true,
    JSON.stringify(result),
  );
  assert(
    "DENY verdict surfaces the server's reason verbatim",
    !!result && result.reason === "forced DENY, PLAT-575 isolated test",
    JSON.stringify(result),
  );
  const evaluateCalls = h.fetchCalls.filter((c) => c.url.includes("/policies/evaluate"));
  assert(
    "exactly one evaluate call was made (no re-evaluation, no fallthrough execution)",
    evaluateCalls.length === 1,
    `evaluateCalls=${evaluateCalls.length}`,
  );
}

// Positive control: an ALLOW verdict must NOT block, proving the harness
// distinguishes "gate denies" from "gate is just always returning block".
async function testAllowVerdictDoesNotBlock() {
  const h = makeHarness(async () => ({
    ok: true,
    status: 200,
    json: async () => ({ result: "POLICY_ACTION_ALLOW" }),
  }));
  const result = await driveToolCall(h, "native_tool_allow_probe");
  assert(
    "ALLOW verdict does not block the native tool call (positive control)",
    !result || result.block !== true,
    JSON.stringify(result),
  );
}

(async () => {
  try {
    await testMalformedEvaluatorResponseFailsClosed();
    await testEvaluatorErrorStatusFailsClosed();
    await testDenyVerdictBlocksWithNoSideEffect();
    await testAllowVerdictDoesNotBlock();
    await testForcedTransportFailureFailsClosed(); // slow (~30s): run last
  } finally {
    for (const h of harnesses) {
      if (h.pi.__omnigentInboxPoller) clearInterval(h.pi.__omnigentInboxPoller);
      try {
        fs.rmSync(h.inboxDir, { recursive: true, force: true });
      } catch (_err) {}
    }
  }
})();
