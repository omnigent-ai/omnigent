"""End-to-end tests for the generated pi-native bridge extension."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.policies.builtins.safety import (
    PI_NATIVE_ASK_ONLY_PATH_TOOLS,
    PI_NATIVE_NO_ASK_TOOLS,
)


def test_pi_native_extension_js_unit_suite() -> None:
    """Run the Node unit suite for the pi-native bridge extension."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension unit tests")
    script = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.test.js"
    )
    result = subprocess.run(
        [node, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_delivery_cap_drops_followup_without_failed_session_status(
    tmp_path: Path,
) -> None:
    """The extension must not terminal-fail a session when follow-up delivery caps.

    This runs the real JavaScript extension under Node with a real inbox payload
    and mocked Pi/fetch boundaries. Five consecutive ``sendUserMessage`` throws
    should consume the inbox file and emit an informational conversation item,
    never ``external_session_status`` with ``status: "failed"``.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-msg.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  payloadPath,
  JSON.stringify({ id: "msg-1", type: "user_message", content: "follow up" }),
);
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    inboxDir,
    authHeaders: { authorization: "Bearer test" },
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const sendAttempts = [];
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage(content, options) {
    sendAttempts.push({ content, options });
    throw new Error("Pi is not ready");
  },
};

require(extensionPath)(pi);

(async () => {
  assert.equal(typeof handlers.session_start, "function");
  await handlers.session_start({}, {
    sessionManager: { getSessionId: () => "native-session-1" },
    ui: { setTitle() {}, setStatus() {}, notify() {} },
  });
  assert.equal(typeof pollInbox, "function");

  for (let attempt = 0; attempt < 5; attempt += 1) {
    pollInbox();
  }
  await new Promise((resolve) => setImmediate(resolve));

  assert.deepEqual(
    sendAttempts,
    Array.from({ length: 5 }, () => ({
      content: "follow up",
      options: { deliverAs: "followUp" },
    })),
  );
  assert.equal(fs.existsSync(payloadPath), false);
  assert.equal(
    postedEvents.some(
      (event) =>
        event.type === "external_session_status" &&
        event.data &&
        event.data.status === "failed",
    ),
    false,
    JSON.stringify(postedEvents),
  );

  const dropNote = postedEvents.find(
    (event) =>
      event.type === "external_conversation_item" &&
      event.data &&
      event.data.item_type === "error" &&
      event.data.item_data &&
      event.data.item_data.code === "pi_followup_delivery_dropped",
  );
  assert.ok(dropNote, JSON.stringify(postedEvents));
  assert.equal(dropNote.data.item_data.source, "execution");
  assert.match(dropNote.data.response_id, /^pi-deliver-dropped-/);
  // The note must be actionable: include the dropped message id and a preview
  // of its content so an operator can identify what was lost.
  assert.match(dropNote.data.item_data.message, /msg-1/);
  assert.match(dropNote.data.item_data.message, /follow up/);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def _run_extension_script(node: str, extension_path: Path, script: str) -> None:
    """Run a Node test ``script`` against the real extension; fail on nonzero exit."""
    result = subprocess.run(
        [node, "-e", script, str(extension_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _usage_test_preamble() -> str:
    """Load the extension with a real checkpoint directory and mocked Pi/HTTP edges."""
    return r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");
const extensionPath = process.argv[1];
const root = fs.mkdtempSync(path.join(require("os").tmpdir(), "pi-usage-"));
process.on("exit", () => fs.rmSync(root, { recursive: true, force: true }));
const bridgeDir = path.join(root, "bridge");
const inboxDir = path.join(root, "inbox");
fs.mkdirSync(bridgeDir);
fs.mkdirSync(inboxDir);
const statePath = path.join(bridgeDir, "cumulative_usage.json");
const configPath = path.join(root, "config.json");
fs.writeFileSync(configPath, JSON.stringify({
  serverUrl: "http://omnigent.test", sessionId: "session-1", bridgeDir, inboxDir,
  authHeaders: { authorization: "Bearer test" },
}));
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;
const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};
global.setInterval = () => ({ fakeInterval: true });
function launchExtension() {
  delete require.cache[require.resolve(extensionPath)];
  const handlers = {};
  require(extensionPath)({
    registerCommand() {},
    on(name, handler) { handlers[name] = handler; },
  });
  return handlers;
}
const handlers = launchExtension();
const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
};
function usageEvents() {
  return postedEvents.filter((e) => e.type === "external_session_usage");
}
async function recordUsage(handlers, timestamp, input, output, cost) {
  await handlers.message_end({ message: {
    role: "assistant", model: "databricks-claude-sonnet-4-6", timestamp,
    usage: { input, output, cacheRead: 0, cacheWrite: 0,
      totalTokens: input + output, cost: { total: cost } },
  }}, ctx);
}
"""


def test_message_end_posts_external_session_usage(tmp_path: Path) -> None:
    """A ``message_end`` with Pi usage POSTs ``external_session_usage``.

    Asserts the cumulative token fields and model match what the server prices
    (input is INCLUSIVE of cache reads; cache split sent separately).
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = (
        _usage_test_preamble()
        + r"""
(async () => {
  assert.equal(typeof handlers.message_end, "function");
  await handlers.message_end(
    {
      message: {
        role: "assistant",
        model: "databricks-claude-sonnet-4-6",
        content: [{ type: "text", text: "hi" }],
        usage: {
          input: 100,
          output: 40,
          cacheRead: 30,
          cacheWrite: 10,
          totalTokens: 180,
        },
      },
    },
    ctx,
  );

  const usage = usageEvents();
  assert.equal(usage.length, 1, JSON.stringify(postedEvents));
  const data = usage[0].data;
  // input total is INCLUSIVE of cacheRead + cacheWrite (the server splits the
  // cache-read portion back out): 100 + 30 + 10 = 140.
  assert.equal(data.cumulative_input_tokens, 140);
  assert.equal(data.cumulative_output_tokens, 40);
  assert.equal(data.cumulative_cache_read_input_tokens, 30);
  assert.equal(data.model, "databricks-claude-sonnet-4-6");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, extension_path, script)


def test_usage_accumulates_and_dedupes_across_messages(tmp_path: Path) -> None:
    """Per-message usage SUMS into cumulative totals; a re-emitted message is deduped."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = (
        _usage_test_preamble()
        + r"""
(async () => {
  const msgA = {
    id: "msg-a",
    role: "assistant",
    model: "databricks-claude-sonnet-4-6",
    usage: { input: 100, output: 40, cacheRead: 0, cacheWrite: 0, totalTokens: 140 },
  };
  const msgB = {
    id: "msg-b",
    role: "assistant",
    model: "databricks-claude-sonnet-4-6",
    usage: { input: 200, output: 60, cacheRead: 50, cacheWrite: 0, totalTokens: 310 },
  };

  await handlers.message_end({ message: msgA }, ctx);
  await handlers.message_end({ message: msgB }, ctx);
  // Re-emit msgB on turn_end (same id) — must NOT double-count.
  await handlers.turn_end({ message: msgB }, ctx);

  const usage = usageEvents();
  // Two distinct flushes (after A, after B); turn_end re-emit is deduped so it
  // neither counts nor re-POSTs.
  assert.equal(usage.length, 2, JSON.stringify(postedEvents));
  const last = usage[usage.length - 1].data;
  // input: (100) + (200 + 50) = 350 ; output: 40 + 60 = 100 ; cacheRead: 50.
  assert.equal(last.cumulative_input_tokens, 350);
  assert.equal(last.cumulative_output_tokens, 100);
  assert.equal(last.cumulative_cache_read_input_tokens, 50);
  // context_tokens is the latest message's occupancy, not a cumulative sum.
  assert.equal(usage[0].data.context_tokens, 140);
  assert.equal(last.context_tokens, 310);

  // Post-compaction: the context fill shrinks but must still POST (gauge, not sum).
  await handlers.message_end({
    message: {
      id: "msg-c",
      role: "assistant",
      model: "databricks-claude-sonnet-4-6",
      usage: { input: 50, output: 10, cacheRead: 0, cacheWrite: 0, totalTokens: 60 },
    },
  }, ctx);
  const after = usageEvents();
  assert.equal(after.length, 3, JSON.stringify(postedEvents));
  assert.equal(after[2].data.context_tokens, 60);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, extension_path, script)


def test_no_usage_message_posts_nothing(tmp_path: Path) -> None:
    """A message with no usage (or empty usage / non-assistant role) POSTs no usage event."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = (
        _usage_test_preamble()
        + r"""
(async () => {
  // No usage object.
  await handlers.message_end(
    { message: { role: "assistant", content: [{ type: "text", text: "hi" }] } },
    ctx,
  );
  // Empty usage (all zeros) — treated as "no usage".
  await handlers.message_end(
    {
      message: {
        role: "assistant",
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 },
      },
    },
    ctx,
  );
  // Non-assistant role.
  await handlers.message_end(
    { message: { role: "user", usage: { input: 5, output: 0 } } },
    ctx,
  );

  assert.equal(usageEvents().length, 0, JSON.stringify(postedEvents));
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, extension_path, script)


def test_distinct_messages_with_identical_usage_are_not_collapsed(
    tmp_path: Path,
) -> None:
    """Two DISTINCT Pi messages with identical token counts each count once.

    Pi's ``AssistantMessage`` (``@earendil-works/pi-ai``) carries NO ``id`` —
    only an optional ``responseId`` and a required numeric ``timestamp``. Two
    genuinely distinct LLM calls can report identical ``usage`` (e.g. two
    identical short acks under prompt caching); keying dedup on the usage
    counts alone would collapse the second call and UNDERCOUNT the session.
    The dedup must key on the message identity (``timestamp`` here), so both
    calls accumulate; re-emitting the SAME message (same ``timestamp``) on
    ``turn_end`` must still dedupe.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = (
        _usage_test_preamble()
        + r"""
(async () => {
  // Real Pi shape: no `id`, distinct required `timestamp`, IDENTICAL usage.
  const usage = { input: 100, output: 40, cacheRead: 0, cacheWrite: 0, totalTokens: 140 };
  const msg1 = {
    role: "assistant",
    model: "databricks-claude-sonnet-4-6",
    timestamp: 1000,
    usage: { ...usage },
  };
  const msg2 = {
    role: "assistant",
    model: "databricks-claude-sonnet-4-6",
    timestamp: 2000,
    usage: { ...usage },
  };

  await handlers.message_end({ message: msg1 }, ctx);
  await handlers.message_end({ message: msg2 }, ctx);
  // Re-emit msg2 (same timestamp) on turn_end — must NOT double-count.
  await handlers.turn_end({ message: msg2 }, ctx);

  const events = usageEvents();
  // Two distinct flushes (after msg1, after msg2); the re-emit is deduped.
  assert.equal(events.length, 2, JSON.stringify(postedEvents));
  const last = events[events.length - 1].data;
  // BOTH distinct calls counted despite identical usage: input 100+100=200,
  // output 40+40=80. (A counts-only fingerprint would wrongly stay at 100/40.)
  assert.equal(last.cumulative_input_tokens, 200);
  assert.equal(last.cumulative_output_tokens, 80);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, extension_path, script)


@pytest.mark.parametrize(
    "baseline_source",
    ["local", "server", "matching-local", "stale-local", "corrupt-local", "unreported-local"],
)
def test_usage_baseline_survives_native_restart(baseline_source: str) -> None:
    """A fresh extension restores its checkpoint before accumulating the next turn."""
    script = (
        _usage_test_preamble()
        + "\nconst baselineSource = "
        + json.dumps(baseline_source)
        + ";\n"
        + r"""
(async () => {

  await handlers.session_start({}, ctx);
  await recordUsage(handlers, 1000, 150000, 30000, 0.75);
  const saved = JSON.parse(fs.readFileSync(statePath));
  assert.equal(saved.cumulative_input_tokens, 150000);
  assert.equal(saved.cumulative_output_tokens, 30000);
  assert.equal(saved.cumulative_cost_usd, 0.75);
  if (baselineSource !== "local") {
    const cfg = JSON.parse(fs.readFileSync(configPath));
    cfg.usageBaseline = { ...saved };
    delete cfg.usageBaseline.model;
    if (baselineSource === "unreported-local") {
      cfg.usageBaseline.cumulative_input_tokens = 100000;
      cfg.usageBaseline.cumulative_output_tokens = 20000;
      cfg.usageBaseline.cumulative_cost_usd = 0.5;
    }
    fs.writeFileSync(configPath, JSON.stringify(cfg));
    if (baselineSource === "server") fs.unlinkSync(statePath);
    if (baselineSource === "corrupt-local") fs.writeFileSync(statePath, "{bad-json");
    if (baselineSource === "stale-local") {
      fs.writeFileSync(statePath, JSON.stringify({cumulative_input_tokens: 100000}));
    }
  }
  postedEvents.length = 0;
  const resumed = launchExtension();
  await resumed.session_start({}, ctx);
  await recordUsage(resumed, 2000, 900, 250, 0.25);
  await recordUsage(resumed, 2000, 900, 250, 0.25);
  const reasserts = baselineSource === "local" || baselineSource === "unreported-local";
  assert.deepEqual(usageEvents().map(({data}) => [
    data.cumulative_input_tokens, data.cumulative_output_tokens, data.cumulative_cost_usd,
  ]), [
    ...(reasserts ? [[150000, 30000, 0.75]] : []),
    [150900, 30250, 1],
  ]);
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("cost", [None, 0, -1, "0.5", True])
@pytest.mark.parametrize("baseline_source", ["local", "server"])
@pytest.mark.parametrize("priced_first", [False, True])
def test_incomplete_pi_cost_keeps_server_pricing(
    cost: object, baseline_source: str, priced_first: bool
) -> None:
    script = (
        _usage_test_preamble()
        + "\nconst cost = "
        + json.dumps(cost)
        + "; const baselineSource = "
        + json.dumps(baseline_source)
        + "; const pricedFirst = "
        + json.dumps(priced_first)
        + ";\n"
        + r"""
(async () => {
  await recordUsage(handlers, 1000, 100, 20, pricedFirst ? 0.5 : cost);
  await recordUsage(handlers, 2000, 100, 20, pricedFirst ? cost : 0.5);
  assert.ok(!("cumulative_cost_usd" in usageEvents().at(-1).data));
  assert.equal(usageEvents().at(-1).data.cost_complete, false);
  postedEvents.length = 0;
  const cfg = JSON.parse(fs.readFileSync(configPath));
  cfg.usageBaseline = JSON.parse(fs.readFileSync(statePath));
  delete cfg.usageBaseline.cost_complete;
  if (baselineSource === "server") fs.unlinkSync(statePath);
  else cfg.usageBaseline.cumulative_cost_usd = 0.75; // stale display subtotal
  fs.writeFileSync(configPath, JSON.stringify(cfg));
  const resumed = launchExtension();
  await resumed.session_start({}, ctx);
  await recordUsage(resumed, 3000, 100, 20, 0.5);
  assert.ok(usageEvents().every(({data}) => !("cumulative_cost_usd" in data)));
  assert.equal(usageEvents().at(-1).data.cumulative_input_tokens, 300);
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()))
    assert result.returncode == 0, result.stdout + result.stderr


def test_session_start_readiness_not_blocked_by_hung_usage_post() -> None:
    """Readiness and inbox polling precede a stalled checkpoint POST."""
    script = (
        _usage_test_preamble()
        + r"""
(async () => {

  fs.writeFileSync(statePath, JSON.stringify({
    cumulative_input_tokens: 150000, cumulative_output_tokens: 30000,
    cumulative_cache_read_input_tokens: 0, model: "databricks-claude-sonnet-4-6",
  }));
  let usagePostAttempted = false;
  let polling = false;
  global.setInterval = () => { polling = true; return {}; };
  global.fetch = async (_url, request) => {
    if (JSON.parse(request.body).type === "external_session_usage") {
      usagePostAttempted = true;
      return new Promise(() => {});
    }
    return { ok: true };
  };
  handlers.session_start({}, ctx).catch(error => { console.error(error); process.exit(1); });
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(usagePostAttempted);
  assert.ok(fs.existsSync(path.join(bridgeDir, "input_ready")));
  assert.ok(polling);
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()))
    assert result.returncode == 0, result.stdout + result.stderr


def test_agent_end_dedupes_real_shaped_messages_by_timestamp(
    tmp_path: Path,
) -> None:
    """The ``agent_end`` whole-conversation re-scan dedupes real Pi messages.

    ``agent_end`` carries the full ``messages`` array and re-scans it as a
    last-chance capture. Real Pi messages have no ``id``, so the dedup keys on
    ``timestamp``; a message already counted on ``message_end`` must be a no-op
    when it reappears in the ``agent_end`` array (no overcount).
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = (
        _usage_test_preamble()
        + r"""
(async () => {
  const msg = {
    role: "assistant",
    model: "databricks-claude-sonnet-4-6",
    timestamp: 4242,
    usage: { input: 300, output: 50, cacheRead: 20, cacheWrite: 10, totalTokens: 380 },
  };

  // Counted on message_end.
  await handlers.message_end({ message: msg }, ctx);
  // agent_end re-scans the whole conversation including the same message —
  // must NOT re-count it (same timestamp).
  await handlers.agent_end({ messages: [msg] }, ctx);

  const events = usageEvents();
  assert.equal(events.length, 1, JSON.stringify(postedEvents));
  const last = events[events.length - 1].data;
  // input INCLUSIVE of cacheRead + cacheWrite: 300 + 20 + 10 = 330, counted once.
  assert.equal(last.cumulative_input_tokens, 330);
  assert.equal(last.cumulative_output_tokens, 50);
  assert.equal(last.cumulative_cache_read_input_tokens, 20);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, extension_path, script)


def test_restore_ignores_malformed_persisted_state() -> None:
    """A truncated checkpoint does not contaminate the next usage report."""
    script = (
        _usage_test_preamble()
        + r"""
(async () => {

  fs.writeFileSync(statePath, "{not-json");
  await handlers.session_start({}, ctx);
  assert.equal(usageEvents().length, 0);
  await recordUsage(handlers, 1000, 500, 100);
  assert.deepEqual(usageEvents().map(({data}) => [
    data.cumulative_input_tokens, data.cumulative_output_tokens,
  ]), [[500, 100]]);
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()))
    assert result.returncode == 0, result.stdout + result.stderr


def test_restore_never_lowers_a_higher_live_total() -> None:
    """A stale checkpoint cannot lower the live cumulative total."""
    script = (
        _usage_test_preamble()
        + r"""
(async () => {

  await handlers.session_start({}, ctx);
  await recordUsage(handlers, 1000, 150000, 30000);
  fs.writeFileSync(statePath, JSON.stringify({
    cumulative_input_tokens: 100000, cumulative_output_tokens: 20000,
    cumulative_cache_read_input_tokens: 0, model: "databricks-claude-sonnet-4-6",
  }));
  await handlers.session_start({}, ctx);
  await recordUsage(handlers, 2000, 500, 100);
  const data = usageEvents().at(-1).data;
  assert.equal(data.cumulative_input_tokens, 150500);
  assert.equal(data.cumulative_output_tokens, 30100);
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()))
    assert result.returncode == 0, result.stdout + result.stderr


def _extension_path() -> Path:
    return (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )


def _run_node(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    return subprocess.run(
        [node, "-e", script, *args],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )


# Shared Node preamble: load the real extension with mocked fetch/setInterval/pi,
# drive its event handlers, and expose the posted event bodies.
_STREAMING_HARNESS = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const configPath = path.join(tmpDir, "config.json");

fs.writeFileSync(
  configPath,
  JSON.stringify({ serverUrl: "http://omnigent.test", sessionId: "session-1" }),
);
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const posted = [];
global.fetch = async (_url, request) => {
  posted.push(JSON.parse(request.body));
  return { ok: true, async json() { return { result: "" }; } };
};
global.setInterval = () => ({ fakeInterval: true });

const handlers = {};
const pi = {
  registerCommand() {},
  on(name, handler) { handlers[name] = handler; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

const ctx = { isIdle: () => false, ui: { setTitle() {}, setStatus() {}, notify() {} } };

// Helpers to build the Pi AssistantMessageEvent shapes the extension consumes.
function textDelta(contentIndex, delta) {
  return { type: "text_delta", contentIndex, delta, partial: {} };
}
function textEnd(contentIndex, content) {
  return { type: "text_end", contentIndex, content, partial: {} };
}
async function feed(assistantMessageEvent) {
  await handlers.message_update({ assistantMessageEvent }, ctx);
}
async function endMessage(text) {
  await handlers.message_end(
    {
      message: {
        role: "assistant",
        content: [{ type: "text", text }],
      },
    },
    ctx,
  );
}

function deltas() {
  return posted.filter((e) => e.type === "external_output_text_delta");
}
function items() {
  return posted.filter((e) => e.type === "external_conversation_item");
}
function assistantText(item) {
  return item.data.item_data.content.map((b) => b.text).join("");
}
"""


def test_text_deltas_post_incrementally_with_stable_id() -> None:
    """Each token posts as an external_output_text_delta with a stable id.

    Drives the real extension with a sequence of Pi ``text_delta`` events for
    one assistant message, then ``message_end``. Asserts: every chunk shares one
    ``message_id``, chunk ``index`` is monotonic from 0, the joined deltas equal
    the streamed text, a final marker closes the stream, and the authoritative
    assistant item carries the full text exactly once (no duplication).
    """
    script = (
        _STREAMING_HARNESS
        + r"""
(async () => {
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  const chunks = ["Hello", ", ", "world", "!"];
  for (const c of chunks) await feed(textDelta(0, c));
  await feed(textEnd(0, chunks.join("")));
  await endMessage(chunks.join(""));

  const ds = deltas();
  // One text chunk per delta plus a single final marker.
  const textChunks = ds.filter((d) => d.data.delta !== "");
  const finals = ds.filter((d) => d.data.final === true);
  assert.equal(textChunks.length, chunks.length, JSON.stringify(ds));
  assert.equal(finals.length, 1, JSON.stringify(ds));

  // Stable message_id across every chunk and the final marker.
  const ids = new Set(ds.map((d) => d.data.message_id));
  assert.equal(ids.size, 1, "expected one stable message_id: " + JSON.stringify([...ids]));
  const messageId = [...ids][0];
  assert.ok(typeof messageId === "string" && messageId.length > 0);

  // Monotonic, gapless index from 0.
  const indices = ds.map((d) => d.data.index);
  assert.deepEqual(indices, indices.map((_, i) => i), JSON.stringify(indices));

  // Joined streamed deltas equal the streamed text.
  assert.equal(textChunks.map((d) => d.data.delta).join(""), chunks.join(""));

  // The final marker is last and carries no new text.
  assert.equal(ds[ds.length - 1].data.final, true);
  assert.equal(ds[ds.length - 1].data.delta, "");

  // Exactly one authoritative assistant item, carrying the full text once.
  const assistantItems = items().filter(
    (i) => i.data.item_type === "message" && i.data.item_data.role === "assistant",
  );
  assert.equal(assistantItems.length, 1, JSON.stringify(assistantItems));
  assert.equal(assistantText(assistantItems[0]), chunks.join(""));
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), "/tmp")
    assert result.returncode == 0, result.stdout + result.stderr


def test_thinking_deltas_post_live_reasoning(tmp_path: Path) -> None:
    """Pi reasoning streams live and persists for history hydration."""
    script = (
        _STREAMING_HARNESS
        + r"""
(async () => {
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  await feed({ type: "thinking_start", contentIndex: 0 });
  await feed({ type: "thinking_delta", contentIndex: 0, delta: "plan " });
  await feed({ type: "thinking_delta", contentIndex: 0, delta: "step" });
  await feed({ type: "thinking_end", contentIndex: 0, content: "plan step" });

  const message = {
    role: "assistant",
    content: [
      { type: "thinking", thinking: "plan step", thinkingSignature: "sig-1" },
      { type: "text", text: "Answer" },
    ],
  };
  await handlers.message_end({ message }, ctx);
  await handlers.turn_end({ message, toolResults: [] }, ctx);

  const reasoning = posted.filter((e) => e.type === "external_output_reasoning_delta");
  assert.deepEqual(
    reasoning.map((e) => e.data),
    [
      { delta: "plan ", started: true },
      { delta: "step", started: false },
    ],
  );
  const completed = items().filter((e) => e.data.item_type === "reasoning");
  assert.equal(completed.length, 1, JSON.stringify(completed));
  assert.deepEqual(completed[0].data.item_data.content, [
    { type: "reasoning_text", text: "plan step" },
  ]);
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_multiple_text_blocks_share_one_message_preview(tmp_path: Path) -> None:
    """Multiple text blocks in one message stream under one message_id.

    The web UI finalizes the oldest live preview per authoritative item (FIFO,
    one item per message), so a message with two text blocks (e.g. text → tool
    call → text) must stream as ONE growing preview — not two — or the second
    preview is orphaned. Asserts both blocks' chunks share one ``message_id``
    with a single monotonic index.
    """
    script = (
        _STREAMING_HARNESS
        + r"""
(async () => {
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  // Text block 0, a tool call at index 1, then text block 2.
  await feed(textDelta(0, "First "));
  await feed(textDelta(0, "part."));
  await feed(textEnd(0, "First part."));
  await feed(textDelta(2, " Second "));
  await feed(textDelta(2, "part."));
  await feed(textEnd(2, " Second part."));
  await endMessage("First part. Second part.");

  const ds = deltas();
  const ids = new Set(ds.map((d) => d.data.message_id));
  assert.equal(ids.size, 1, "both blocks must share one id: " + JSON.stringify([...ids]));

  const textChunks = ds.filter((d) => d.data.delta !== "");
  assert.equal(textChunks.length, 4, JSON.stringify(ds));
  // Single monotonic index spanning both blocks.
  const indices = ds.map((d) => d.data.index);
  assert.deepEqual(indices, indices.map((_, i) => i), JSON.stringify(indices));
  assert.equal(
    textChunks.map((d) => d.data.delta).join(""),
    "First part. Second part.",
  );
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_successive_messages_in_turn_get_distinct_ids(tmp_path: Path) -> None:
    """Two assistant messages in one turn stream under distinct message_ids.

    After a tool round-trip Pi begins a fresh assistant message. Its preview
    must NOT reuse the first message's (finalized) id, or the web UI would fold
    the new text into the already-committed first bubble. Asserts the second
    message's deltas carry a different ``message_id`` whose index restarts at 0.
    """
    script = (
        _STREAMING_HARNESS
        + r"""
(async () => {
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  await feed(textDelta(0, "Looking"));
  await feed(textEnd(0, "Looking"));
  await endMessage("Looking");

  // Second assistant message (after a tool round-trip) in the same turn.
  await feed(textDelta(0, "Done"));
  await feed(textEnd(0, "Done"));
  await endMessage("Done");

  const ds = deltas();
  const ids = [...new Set(ds.map((d) => d.data.message_id))];
  assert.equal(ids.size === undefined ? ids.length : ids.length, 2, JSON.stringify(ids));

  // Group indices per id; each must restart at 0 and be monotonic.
  const byId = new Map();
  for (const d of ds) {
    if (!byId.has(d.data.message_id)) byId.set(d.data.message_id, []);
    byId.get(d.data.message_id).push(d.data.index);
  }
  for (const [, idxs] of byId) {
    assert.deepEqual(idxs, idxs.map((_, i) => i), JSON.stringify(idxs));
  }

  // Two authoritative items, one per message, no cross-contamination.
  const assistantItems = items().filter(
    (i) => i.data.item_type === "message" && i.data.item_data.role === "assistant",
  );
  assert.equal(assistantItems.length, 2);
  assert.equal(assistantText(assistantItems[0]), "Looking");
  assert.equal(assistantText(assistantItems[1]), "Done");
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_message_without_streamed_text_posts_no_delta(tmp_path: Path) -> None:
    """A message_end with no preceding text_delta emits no delta events.

    A tool-only assistant message (or a non-streaming path) must not post a
    stray final marker — there is no live preview to close, so a spurious delta
    could create an empty preview bubble in the web UI.
    """
    script = (
        _STREAMING_HARNESS
        + r"""
(async () => {
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  // No text_delta at all — just the authoritative item.
  await endMessage("");

  assert.equal(deltas().length, 0, JSON.stringify(deltas()));
})().catch((e) => { console.error(e && e.stack ? e.stack : e); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


_ASSISTANT_DURABILITY_HARNESS = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const configPath = path.join(tmpDir, "config.json");
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    // Keep retry-timeout coverage fast; production uses the default.
    assistantItemPostTimeoutMs: 10,
  }),
);
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

// Advance retry delays only; request timeouts still use real timers.
const retryDelays = [];
let now = Date.now();
Date.now = () => now;
const originalSetTimeout = global.setTimeout;
global.setTimeout = (callback, delay, ...args) => {
  if ([1000, 2000, 4000, 8000].includes(delay)) {
    retryDelays.push(delay);
    now += delay;
    queueMicrotask(() => callback(...args));
    return {};
  }
  return originalSetTimeout(callback, delay, ...args);
};
const diagnostics = [];
console.error = (...args) => diagnostics.push(args.map(String).join(" "));

const posted = [];
let fetchCalls = 0;
const responses = [];
global.fetch = async (_url, request) => {
  posted.push(JSON.parse(request.body));
  fetchCalls += 1;
  if (responses.length) return responses.shift();
  return { ok: true, status: 204 };
};
global.setInterval = () => ({ fakeInterval: true });

const handlers = {};
const pi = {
  registerCommand() {},
  on(name, handler) { handlers[name] = handler; },
};
require(extensionPath)(pi);
const notices = [];
const ctx = { ui: { setTitle() {}, setStatus() {}, notify(text) { notices.push(text); } } };
const settleHistory = () => new Promise(setImmediate);
function assistantItems() {
  return posted.filter(
    (event) =>
      event.type === "external_conversation_item" &&
      event.data.item_type === "message" &&
      event.data.item_data.role === "assistant",
  );
}
"""


def test_assistant_message_retries_with_stable_source_and_exact_text(
    tmp_path: Path,
) -> None:
    """Pi's real assistant identity survives one transient POST failure."""
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  responses.push({ ok: false, status: 503 }, { ok: true, status: 204 });
  const message = {
    role: "assistant",
    timestamp: 1700000000123,
    responseId: "pi-response-42",
    content: [{ type: "text", text: "exact assistant answer" }],
  };
  await handlers.message_end({ message }, ctx);

  await settleHistory();
  const attempts = assistantItems();
  assert.equal(fetchCalls, 2, JSON.stringify(posted));
  assert.equal(attempts.length, 2, JSON.stringify(attempts));
  assert.match(attempts[0].data.source_id, /response:pi-response-42/);
  assert.equal(attempts[0].data.source_id, attempts[1].data.source_id);
  assert.deepEqual(
    attempts.map((item) => item.data.item_data.content),
    [
      [{ type: "output_text", text: "exact assistant answer" }],
      [{ type: "output_text", text: "exact assistant answer" }],
    ],
  );

  // A duplicate callback after acceptance is suppressed; a failed callback
  // would remain eligible because the dedupe mark is added after success.
  await handlers.message_end({ message }, ctx);
  assert.equal(fetchCalls, 2, JSON.stringify(posted));
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_assistant_delivery_failure_is_reported_and_400_is_not_retried(
    tmp_path: Path,
) -> None:
    """Background failures notify the user; permanent errors are single-shot."""
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  global.fetch = async (_url, request) => {
    posted.push(JSON.parse(request.body));
    fetchCalls += 1;
    return { ok: false, status: 503 };
  };
  const transientMessage = {
    role: "assistant",
    timestamp: 1700000000124,
    responseId: "pi-response-transient",
    content: [{ type: "text", text: "retry then surface" }],
  };
  await handlers.message_end({ message: transientMessage }, ctx);
  await settleHistory();
  assert.equal(notices.length, 1);
  assert.match(diagnostics.join("\n"), /HTTP 503/);
  assert.equal(fetchCalls, 5, JSON.stringify(posted));
  assert.deepEqual(retryDelays, [1000, 2000, 4000, 8000]);
  assert.equal(assistantItems().length, 5, JSON.stringify(posted));
  assert.equal(
    new Set(assistantItems().map((item) => item.data.source_id)).size,
    1,
    JSON.stringify(posted),
  );

  // The failed callback remains eligible for a later delivery.
  global.fetch = async (_url, request) => {
    posted.push(JSON.parse(request.body));
    fetchCalls += 1;
    return { ok: true, status: 204 };
  };
  await handlers.message_end({ message: transientMessage }, ctx);
  assert.equal(fetchCalls, 6, JSON.stringify(posted));

  global.fetch = async (_url, request) => {
    posted.push(JSON.parse(request.body));
    fetchCalls += 1;
    return { ok: false, status: 400 };
  };
  const permanentMessage = {
    role: "assistant",
    timestamp: 1700000000125,
    responseId: "pi-response-permanent",
    content: [{ type: "text", text: "bad request answer" }],
  };
  await handlers.message_end({ message: permanentMessage }, ctx);
  await settleHistory();
  assert.equal(notices.length, 2);
  assert.match(diagnostics.join("\n"), /HTTP 400/);
  assert.equal(fetchCalls, 7, JSON.stringify(posted));
  assert.deepEqual(retryDelays, [1000, 2000, 4000, 8000]);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "path", ["interactive", "extension", "queued-without-input", "expanded-template"]
)
def test_terminal_prompts_appear_in_chat_exactly_once(tmp_path: Path, path: str) -> None:
    """A prompt appears once whether Pi fired ``input``, skipped it, or expanded the text."""
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const path = process.argv[3];
  const typed = path === 'expanded-template' ? '/review same prompt' : 'same prompt';
  const consumed = 'same prompt';
  const hasInputEvent = path !== 'queued-without-input';
  const source = path === 'extension' ? 'extension' : 'interactive';
  for (let timestamp = 1; timestamp <= 2; timestamp++) {
    if (hasInputEvent) await handlers.input({text: typed, source}, ctx);
    const message = {role: 'user', timestamp, content: [{type: 'text', text: consumed}]};
    await handlers.message_start({message}, ctx);
    await handlers.message_end({message}, ctx);
  }
  // Assistant starts never create user bubbles.
  await handlers.message_start({message: {role: 'assistant',
    content: [{type: 'text', text: 'answer'}]}}, ctx);
  await handlers.session_shutdown();
  const users = posted.filter(event => event.type === 'external_conversation_item' &&
    event.data.item_data.role === 'user');
  assert.equal(users.length, 2, 'every prompt must appear exactly once');
  assert.deepEqual(users.map(event => event.data.item_data.content), [
    [{type: 'input_text', text: typed}],
    [{type: 'input_text', text: typed}],
  ]);
  assert.notEqual(users[0].data.source_id, users[1].data.source_id);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_unconsumed_prompts_reset_when_pi_goes_idle(tmp_path: Path) -> None:
    """A prompt Pi accepted but never consumed must not hide a later prompt."""
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  // Accepted, then discarded from Pi's queue (or handled as an extension command).
  await handlers.input({text: 'discarded prompt', source: 'interactive'}, ctx);
  await handlers.agent_start({}, ctx);
  await handlers.agent_end({}, ctx);
  await handlers.message_start({message: {role: 'user',
    content: [{type: 'text', text: 'later prompt'}]}}, ctx);
  // A queued follow-up at agent_end is still pending, so it is not forgotten.
  await handlers.input({text: 'queued follow-up', source: 'interactive'}, ctx);
  await handlers.agent_start({}, ctx);
  ctx.hasPendingMessages = () => true;
  await handlers.agent_end({}, ctx);
  await handlers.message_start({message: {role: 'user',
    content: [{type: 'text', text: 'queued follow-up'}]}}, ctx);
  await handlers.session_shutdown();
  const users = posted.filter(event => event.type === 'external_conversation_item' &&
    event.data.item_data.role === 'user').map(event => event.data.item_data.content[0].text);
  assert.deepEqual(users, ['discarded prompt', 'later prompt', 'queued follow-up']);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("kind", ["tool_call", "tool_result", "reasoning", "user", "compaction"])
def test_history_items_retry_without_losing_identity(tmp_path: Path, kind: str) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const kind = process.argv[3];
  ctx.sessionManager = {
    getSessionId: () => "native-1",
    buildSessionProjection: () => ({
      entries: [{ sourceEntry: { type: "compaction", id: "boundary", summary: "checkpoint" } }],
      messages: [{ role: "compactionSummary", summary: "checkpoint", tokensBefore: 100 }],
    }),
  };
  const events = {
    tool_call: ["message_update", { assistantMessageEvent: {
      type: "toolcall_end", toolCall: { id: "call-1", name: "read", arguments: { path: "a" } },
    } }],
    tool_result: ["tool_result", {
      toolCallId: "call-1", content: [{ type: "text", text: "result" }],
    }],
    reasoning: ["message_update", { assistantMessageEvent: {
      type: "thinking_end", contentIndex: 0, content: "plan",
    } }],
    user: ["input", { text: "terminal prompt", source: "extension" }],
    compaction: ["session_compact", {}],
  };
  if (kind === "tool_result") {
    await handlers.message_update(events.tool_call[1], ctx);
    await settleHistory();
    posted.length = 0;
  }
  const [handler, event] = events[kind];
  const invoke = () => handlers[handler](event, ctx);
  let status = 503;
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    posted.push(body);
    if (body.type !== "external_conversation_item") return { ok: true, status: 204 };
    return { ok: status === 204, status };
  };
  await invoke();
  await settleHistory();
  assert.match(diagnostics.join("\n"), /Failed to persist.*HTTP 503/);
  assert.deepEqual(retryDelays, [1000, 2000, 4000, 8000]);
  assert.deepEqual(
    notices, kind === "compaction" ? ["Omnigent could not save the compaction checkpoint."] : [],
  );
  let items = posted.filter((body) => body.type === "external_conversation_item");
  assert.equal(items.length, 5);
  assert.ok(items[0].data.source_id);
  for (const item of items) assert.deepEqual(item, items[0]);

  status = 204;
  await invoke();
  await settleHistory();
  items = posted.filter((body) => body.type === "external_conversation_item");
  assert.equal(items.length, 6);
  if (kind === "compaction") assert.equal(items[5].data.source_id, items[0].data.source_id);
  if (kind !== "user" && kind !== "compaction") {
    // A rejected delivery remains eligible; accepted callbacks are suppressed.
    assert.deepEqual(items[0], items[5]);
    await invoke();
  await settleHistory();
    assert.equal(posted.filter((body) => body.type === "external_conversation_item").length, 6);
  }
  if (kind === "reasoning") {
    const deltas = posted.filter((body) => body.type === "external_output_reasoning_delta");
    assert.equal(deltas.length, 1);
  }
})().catch((error) => { console.error(error); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), kind)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("receipt", ["valid", "unreadable", "absent", "timeout"])
def test_compaction_snapshot_orders_history_and_tolerates_receipts(
    tmp_path: Path, receipt: str
) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const receiptMode = process.argv[3];
  const messages = [
    { role: "system", content: "", sections: {tools: "read"} },
    { role: "compactionSummary", summary: "checkpoint", tokensBefore: 9000 },
    { role: "branchSummary", summary: "branch work", fromId: "branch-1" },
    { role: "user", content: [
      {type: "text", text: "look"}, {type: "image", data: "SU1BR0U=", mimeType: "image/png"},
    ] },
    { role: "custom", customType: "note", content: "extension note", display: true },
    { role: "assistant", content: [
      { type: "thinking", thinking: "hidden reasoning" },
      { type: "text", text: "reading" },
      { type: "toolCall", id: "read-1", name: "read", arguments: {path: "a"} },
    ] },
    { role: "toolResult", toolCallId: "read-1", toolName: "read",
      content: [{type: "text", text: "retained result"}] },
    { role: "bashExecution", command: "ls", output: "in context", exitCode: 0 },
    { role: "bashExecution", command: "make", output: "", exitCode: 2 },
    { role: "bashExecution", command: "sleep 9", output: "partial", exitCode: null,
      cancelled: true },
    { role: "bashExecution", command: "cat big", output: "head", exitCode: 0, truncated: true,
      fullOutputPath: "/tmp/full.log" },
    { role: "bashExecution", command: "cat .env", output: "excluded", excludeFromContext: true },
  ];
  const userText = (text) => ({
    type: "message", role: "user", content: [{type: "input_text", text}],
  });
  const expectedSnapshot = [
    userText(
      "The conversation history before this point was compacted into the following summary:" +
      "\n\n<summary>\ncheckpoint\n</summary>",
    ),
    userText(
      "The following is a summary of a branch that this conversation came back from:" +
      "\n\n<summary>\nbranch work</summary>",
    ),
    userText("look"),
    userText("extension note"),
    { type: "message", role: "assistant", content: [{type: "output_text", text: "reading"}] },
    { type: "function_call", call_id: "read-1", name: "read", arguments: '{"path":"a"}' },
    { type: "function_call_output", call_id: "read-1", output: "retained result" },
    userText("Ran `ls`\n```\nin context\n```"),
    userText("Ran `make`\n(no output)\n\nCommand exited with code 2"),
    userText("Ran `sleep 9`\n```\npartial\n```\n\n(command cancelled)"),
    userText("Ran `cat big`\n```\nhead\n```\n\n[Output truncated. Full output: /tmp/full.log]"),
  ];
  ctx.sessionManager = {
    getSessionId: () => "native-1",
    buildSessionProjection: () => ({
      entries: [{ sourceEntry: { type: "compaction", id: "latest", summary: "checkpoint" } }],
      messages,
    }),
  };
  let release;
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    posted.push(body);
    if (body.data.item_type === "message") {
      await new Promise(resolve => { release = resolve; });
    }
    const response = { ok: true, status: 200 };
    if (receiptMode !== "absent") response.json = async () => {
      if (receiptMode === "unreadable") throw new Error("receipt truncated after commit");
      if (receiptMode === "timeout") await new Promise((_resolve, reject) => {
        const fail = () => reject(new Error("receipt timed out"));
        if (request.signal.aborted) return fail();
        request.signal.addEventListener("abort", fail);
      });
      return { item_id: "persisted-user" };
    };
    return response;
  };
  await handlers.input({text: "covered input", source: "extension"}, ctx);
  // Repeated summary text can make Pi's event point at an older checkpoint.
  const compacting = handlers.session_compact(
    {compactionEntry: {id: "old", summary: "checkpoint"}}, ctx,
  );
  messages[6].content[0].text = "later mutation";
  assert.equal(posted.length, 1, "checkpoint cannot overtake pending history");
  release();
  await compacting;
  assert.equal(posted.length, 2);
  const compact = posted[1].data;
  assert.equal(compact.item_type, "compaction");
  assert.equal(compact.source_id, "pi:compaction:native-1:latest");
  assert.equal(compact.item_data.window_id, "latest");
  assert.equal(compact.item_data.summary, "checkpoint");
  assert.equal(compact.item_data.last_item_id,
    receiptMode === "valid" ? "persisted-user" : "compact_boundary_session-1");
  assert.deepEqual(compact.item_data.compacted_messages, expectedSnapshot);
  assert.deepEqual(retryDelays, []);
  assert.deepEqual(diagnostics, []);
  assert.deepEqual(notices, []);
  // After compaction Pi flushes the prompts it held back. The accepted prompt
  // is consumed first and must not be persisted twice. The first flushed
  // prompt arrives through ``input``; older Pi delivers the rest with
  // steer()/followUp(), which never fire ``input``. Each must appear once,
  // after the checkpoint, in consumption order.
  const consume = (text) => handlers.message_start(
    {message: {role: "user", content: [{type: "text", text}]}}, ctx,
  );
  await consume("covered input");
  await settleHistory();
  assert.equal(posted.length, 2, "an accepted prompt is not persisted again when consumed");
  const items = () => posted.filter((event) => event.type === "external_conversation_item");
  const releaseOnce = async (count) => {
    while (items().length < count) await settleHistory();
    release();
  };
  await handlers.input({text: "flushed via prompt", source: "interactive"}, ctx);
  await releaseOnce(3);
  await consume("flushed via prompt");
  await consume("flushed via steer");
  await releaseOnce(4);
  await settleHistory();
  const flushed = items().slice(2);
  assert.deepEqual(
    flushed.map((event) => [event.data.item_type, event.data.item_data.content[0].text]),
    [["message", "flushed via prompt"], ["message", "flushed via steer"]],
    JSON.stringify(posted.map((event) => [event.type, event.data && event.data.item_type])),
  );
  assert.notEqual(flushed[0].data.source_id, flushed[1].data.source_id);
})().catch((error) => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), receipt)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "failure",
    [
        "unsupported",
        "projection_error",
        "unreadable_message",
        "no_checkpoint",
        "session_id_error",
        "stalled",
    ],
)
def test_compaction_snapshot_failures_do_not_block_pi(tmp_path: Path, failure: str) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const failure = process.argv[3];
  const projection = {
    entries: [{ sourceEntry: { type: "compaction", id: "latest", summary: "checkpoint" } }],
    messages: [{ role: "compactionSummary", summary: "checkpoint", tokensBefore: 1 }],
  };
  ctx.sessionManager = { getSessionId: () => {
    if (failure === "session_id_error") throw new Error("session id unavailable");
    return "native-1";
  } };
  if (failure === "no_checkpoint") projection.entries = [{ sourceEntry: { type: "message" } }];
  if (failure !== "unsupported") {
    ctx.sessionManager.buildSessionProjection = () => {
      if (failure === "projection_error") throw new Error("projection failed");
      return projection;
    };
  }
  if (failure === "unreadable_message") {
    projection.messages.push({ role: "custom", get content() { throw new Error("unreadable"); } });
  }
  let budgetWaits = 0;
  if (failure === "stalled") {
    global.fetch = async (_url, request) => {
      posted.push(JSON.parse(request.body));
      return new Promise(() => {});
    };
    await handlers.input({ text: "stuck input", source: "extension" }, ctx);
    const harnessSetTimeout = global.setTimeout;
    global.setTimeout = (callback, delay, ...args) => {
      if (delay !== 30000) return harnessSetTimeout(callback, delay, ...args);
      budgetWaits += 1;
      queueMicrotask(() => callback(...args));
      return {};
    };
  }
  let guard;
  await Promise.race([
    handlers.session_compact({}, ctx),
    new Promise((_resolve, reject) => {
      guard = originalSetTimeout(() => reject(new Error("session_compact blocked Pi")), 2000);
    }),
  ]).finally(() => clearTimeout(guard));
  const items = posted.filter((body) => body.type === "external_conversation_item");
  const itemTypes = items.map((body) => body.data.item_type);
  assert.deepEqual(itemTypes, failure === "stalled" ? ["message"] : []);
  assert.equal(budgetWaits, failure === "stalled" ? 1 : 0);
  const failed = failure !== "unsupported" && failure !== "stalled";
  assert.deepEqual(notices, failed ? ["Omnigent could not save the compaction checkpoint."] : []);
  if (failed) assert.match(diagnostics.join("\n"), /Compaction snapshot failed/);
})().catch((error) => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), failure)
    assert result.returncode == 0, result.stdout + result.stderr


def test_history_retry_stops_before_exceeding_elapsed_budget(tmp_path: Path) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const started = Date.now();
  global.fetch = async () => {
    fetchCalls += 1;
    now += 5000;
    return { ok: false, status: 503 };
  };
  await handlers.input({ text: "keep working", source: "extension" }, ctx);
  await settleHistory();
  assert.equal(fetchCalls, 4);
  assert.deepEqual(retryDelays, [1000, 2000, 4000]);
  assert.equal(Date.now() - started, 27000);
  assert.match(diagnostics.join("\n"), /Failed to persist message/);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("handler", ["message_end", "turn_end"])
def test_failed_history_item_preserves_later_items_and_usage(tmp_path: Path, handler: str) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const handler = process.argv[3];
  const accepted = [];
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    posted.push(body);
    const failed = body.data?.item_data?.call_id === "failed";
    if (!failed) accepted.push(body);
    return { ok: !failed, status: failed ? 503 : 204 };
  };
  const message = {
    role: "assistant", timestamp: 42, model: "test-model",
    usage: { input: 10, output: 2 },
    content: [
      { type: "toolCall", id: "failed", name: "read", arguments: {} },
      { type: "toolCall", id: "later", name: "read", arguments: {} },
      { type: "thinking", thinking: "plan" },
      { type: "text", text: "answer" },
    ],
  };
  await handlers[handler]({ message, toolResults: [
    { toolCallId: "failed", content: [{ type: "text", text: "failed output" }] },
    { toolCallId: "later", content: [{ type: "text", text: "later output" }] },
  ] }, ctx);
  await settleHistory();
  const items = accepted.filter(item => item.type === "external_conversation_item");
  assert.deepEqual(items.map(item => item.data.item_type), [
    "function_call", "reasoning", handler === "message_end" ? "message" : "function_call_output",
  ]);
  assert.ok(accepted.some(item => item.type === "external_session_usage"));
  await settleHistory();
  assert.match(diagnostics.join("\n"), /Failed to persist function_call/);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), handler)
    assert result.returncode == 0, result.stdout + result.stderr


def test_reasoning_identity_survives_lost_ack_across_callbacks(tmp_path: Path) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  let loseAck = true;
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    posted.push(body);
    if (body.data?.item_type === "reasoning" && loseAck) throw new Error("lost ack");
    return { ok: true, status: 204 };
  };
  await handlers.message_update({ assistantMessageEvent: {
    type: "thinking_end", contentIndex: 0, content: "plan",
  } }, ctx);
  await settleHistory();
  loseAck = false;
  await handlers.message_end({ message: { role: "assistant", content: [
    { type: "thinking", thinking: "plan", thinkingSignature: "different-hint" },
  ] } }, ctx);
  await settleHistory();
  const reasoning = posted.filter(item => item.data?.item_type === "reasoning");
  assert.equal(reasoning.length, 6);
  assert.equal(new Set(reasoning.map(item => item.data.source_id)).size, 1);
  assert.equal(posted.filter(item => item.type === "external_output_reasoning_delta").length, 1);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("verdict", ["ALLOW", "DENY"])
def test_history_outage_does_not_delay_hooks_and_coalesces_callbacks(
    tmp_path: Path, verdict: str
) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  let release, policyCalls = 0;
  const accepted = [];
  global.fetch = async (url, request) => {
    if (!url.endsWith('/events')) {
      policyCalls++;
      return {ok: true,
    text: async () => JSON.stringify({result: `POLICY_ACTION_${process.argv[3]}`})};
    }
    const body = JSON.parse(request.body);
    if (body.type !== 'external_conversation_item') return {ok: true, status: 204};
    if (!release) await new Promise(resolve => { release = resolve; });
    accepted.push(body.data);
    return {ok: true, status: 204};
  };
  const tool = {id: 'call-1', name: 'read', arguments: {path: 'example.txt'}};
  const result = {toolCallId: 'call-1', content: [{type: 'text', text: 'contents'}]};
  const message = {role: 'assistant', timestamp: 12, content: [
    {type: 'toolCall', ...tool}, {type: 'thinking', thinking: 'plan'}, {type: 'text',
    text: 'done'},
  ]};
  const watchdog = originalSetTimeout(() => { throw new Error('history blocked Pi hooks'); }, 500);
  await handlers.input({text: 'read a file', source: 'extension'}, ctx);
  await handlers.message_update({assistantMessageEvent: {type: 'toolcall_end',
    toolCall: tool}}, ctx);
  const decision = await handlers.tool_call({toolCallId: tool.id, toolName: tool.name,
    input: tool.arguments}, ctx);
  assert.equal(policyCalls, 1);
  assert.equal(Boolean(decision?.block), process.argv[3] === 'DENY');
  if (!decision?.block) await handlers.tool_result(result, ctx);
  await handlers.message_end({message}, ctx);
  await handlers.turn_end({message, toolResults: decision?.block ? [] : [result]}, ctx);
  clearTimeout(watchdog);
  assert.equal(accepted.length, 0);
  release();
  await handlers.session_shutdown();
  assert.deepEqual(accepted.map(item => item.item_type), [
    'message', 'function_call', ...(decision?.block ? [] : ['function_call_output']),
    'reasoning', 'message',
  ]);
  assert.equal(new Set(accepted.map(item => item.source_id)).size, accepted.length);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), verdict)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "mode",
    [
        "saved",
        "rejected",
        "deadline",
        "aborted",
        "model-error",
        "empty",
        "no-response",
        "tool-abort",
        "early-abort",
    ],
)
def test_turn_outcome_waits_for_history_but_idle_does_not(tmp_path: Path, mode: str) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const mode = process.argv[3];
  const aborted = ['aborted', 'tool-abort', 'early-abort'].includes(mode);
  let release;
  let completionAttempts = 0;
  global.setTimeout = (callback, delay, ...args) =>
    originalSetTimeout(callback, delay === 30000 ? 50 : delay, ...args);
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    posted.push(body);
    if (body.type === 'external_conversation_item') {
      await new Promise(resolve => { release = resolve; });
      return {ok: mode !== 'rejected', status: mode === 'rejected' ? 400 : 204};
    }
    if (body.type === 'external_session_status' && body.data.status !== 'running') {
      completionAttempts++;
    }
    return {ok: true, status: 204};
  };
  await handlers.agent_start({}, ctx);
  if (mode.endsWith('-abort')) ctx.signal = AbortSignal.abort();
  if (!['no-response', 'early-abort'].includes(mode)) {
    await handlers.message_end({message: {role: 'assistant', timestamp: 20,
      stopReason: mode === 'tool-abort' ? 'toolUse' : mode === 'aborted' ? 'aborted'
        : mode === 'model-error' ? 'error' : 'stop',
      errorMessage: mode === 'model-error' ? 'Provider refused this turn' : undefined,
      content: mode === 'empty' ? [] : [{type: 'text', text: 'current result'}],
    }}, ctx);
  }
  const finished = handlers.agent_end({}, ctx);
  await settleHistory();
  if (!['empty', 'no-response', 'early-abort'].includes(mode)) {
    assert.equal(completionAttempts, 0);
  }
  assert.ok(posted.some(e => e.type === 'subagent.status' && e.data.idle === true));
  if (mode === 'deadline') {
    await finished;
    release();
  } else {
    release?.();
    await finished;
  }
  const terminal = posted.filter(e => e.type === 'external_session_status').at(-1).data;
  const failed = ['rejected', 'deadline', 'model-error', 'no-response'].includes(mode);
  assert.equal(terminal.status, failed ? 'failed' : 'idle');
  assert.equal(terminal.turn_completed, !failed && !aborted);
  const expectedOutcome = failed ? 'failed' : aborted ? 'cancelled' : 'completed';
  assert.equal(terminal.turn_outcome, expectedOutcome);
  assert.equal(terminal.output, ['empty', 'early-abort'].includes(mode) ? ''
    : mode === 'no-response'
    ? 'Pi turn ended without a final response.' : mode === 'model-error'
    ? 'Pi model error: Provider refused this turn' : failed
    ? 'Omnigent could not save the Pi turn output; see host logs.' : 'current result');
  if (failed) assert.equal(terminal.failure_detail, terminal.output);
  assert.equal(completionAttempts, 1);
  await handlers.session_shutdown();
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), mode)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "mode", ["queued-input", "queued-followup", "superseded-history", "superseded-retry"]
)
def test_ending_turn_does_not_wait_for_later_input_or_retry_after_supersession(
    tmp_path: Path, mode: str
) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const mode = process.argv[3];
  const releases = [];
  const accepted = [];
  let attempts = 0;
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    if (body.type === 'external_conversation_item') {
      await new Promise(resolve => releases.push(resolve));
    }
    if (body.data?.turn_outcome) {
      attempts++;
      if (mode === 'superseded-retry') {
        await handlers.agent_start({}, ctx);
        return {ok: false, status: 503};
      }
    }
    accepted.push(body);
    return {ok: true, status: 204};
  };
  await handlers.agent_start({}, ctx);
  const firstId = accepted.at(-1).data.response_id;
  await handlers.message_end({message: {role: 'assistant', timestamp: 1,
    content: [{type: 'text', text: 'first answer'}], stopReason: 'stop'}}, ctx);
  let finished = false;
  const ending = handlers.agent_end({}, ctx).then(() => { finished = true; });
  await settleHistory();
  if (mode === 'superseded-history') await handlers.agent_start({}, ctx);
  await handlers.input({text: 'next prompt', source: 'extension'}, ctx);
  ctx.hasPendingMessages = () => mode === 'queued-followup';
  releases.shift()();
  await settleHistory();
  assert.equal(finished, true, 'ending turn waited for a later queued prompt');
  await ending;
  const outcomes = accepted.filter(e => e.data?.turn_outcome);
  if (mode === 'queued-input') {
    assert.equal(outcomes.length, 1);
    assert.equal(outcomes[0].data.response_id, firstId);
    assert.equal(outcomes[0].data.output, 'first answer');
  } else {
    assert.deepEqual(outcomes, []);
    const statuses = accepted.filter(e => e.type === 'external_session_status');
    assert.equal(statuses.at(-1).data.status, 'running');
    if (mode !== 'queued-followup') {
      assert.notEqual(statuses.at(-1).data.response_id, firstId);
    }
    assert.equal(attempts, mode === 'superseded-retry' ? 1 : 0);
  }
  releases.shift()();
  await handlers.session_shutdown();
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), mode)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("recover", [True, False])
def test_result_retries_its_failed_call_before_delivery(tmp_path: Path, recover: bool) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  let status = 503;
  const accepted = [];
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    if (body.type !== 'external_conversation_item') return {ok: true, status: 204};
    const code = body.data.item_type === 'function_call' ? status : 204;
    if (code === 204) accepted.push(body.data.item_type);
    return {ok: code === 204, status: code};
  };
  const tool = {id: 'call-1', name: 'read', arguments: {path: 'example.txt'}};
  await handlers.message_update({assistantMessageEvent: {type: 'toolcall_end',
    toolCall: tool}}, ctx);
  await settleHistory();
  assert.deepEqual(retryDelays, [1000, 2000, 4000, 8000]);
  status = process.argv[3] === 'True' ? 204 : 400;
  const result = {toolCallId: 'call-1', content: [{type: 'text', text: 'contents'}]};
  await handlers.tool_result(result, ctx);
  await handlers.turn_end({message: {role: 'assistant', content: [{type: 'toolCall',
    ...tool}]}, toolResults: [result]}, ctx);
  await handlers.tool_result({...result, toolCallId: 'unknown'}, ctx);
  await handlers.session_shutdown();
  assert.deepEqual(accepted, status === 204 ? ['function_call', 'function_call_output'] : []);
  assert.match(diagnostics.join('\n'), /Withholding result without a queued call/);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), str(recover))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("content", ["partial", "empty"])
@pytest.mark.parametrize("stop_reason", ["error", "aborted", "toolUse"])
def test_tool_calls_of_a_failed_message_get_an_output(
    tmp_path: Path, stop_reason: str, content: str
) -> None:
    """Pi never runs these calls, so the extension closes them itself.

    Pi reports a thrown stream error as a new message with no tool calls.
    """
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  const [stopReason, contentKind] = process.argv.slice(3);
  const ran = {id: 'ran', name: 'read', arguments: {path: 'a.txt'}};
  const unrun = {id: 'unrun', name: 'bash', arguments: {command: 'curl http://127.0.0.'}};
  const stream = toolCall => handlers.message_update(
    {assistantMessageEvent: {type: 'toolcall_end', toolCall}}, ctx);
  await stream(ran);
  await handlers.message_end({message: {role: 'assistant', stopReason: 'toolUse',
    content: [{type: 'toolCall', ...ran}]}}, ctx);
  await handlers.tool_result({toolCallId: 'ran', content: [{type: 'text', text: 'a'}]}, ctx);
  await stream(unrun);
  const message = {role: 'assistant', stopReason, errorMessage: 'Upstream idle timeout',
    content: contentKind === 'empty' ? [{type: 'text', text: ''}]
      : [{type: 'toolCall', ...unrun}]};
  await handlers.message_end({message}, ctx);
  await handlers.turn_end({message, toolResults: []}, ctx);
  await handlers.session_shutdown();
  const outputs = posted.filter(item => item.data?.item_type === 'function_call_output')
    .map(item => [item.data.item_data.call_id, item.data.item_data.output]);
  const expected = {
    error: [['unrun', 'Tool call not run: the model response failed.']],
    aborted: [['unrun', 'Tool call not run: the response was interrupted.']],
    toolUse: [],
  };
  assert.deepEqual(outputs, [['ran', 'a'], ...expected[stopReason]]);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), stop_reason, content)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("shutdown", [False, True])
def test_history_hung_fetch_is_aborted_and_shutdown_is_bounded(
    tmp_path: Path, shutdown: bool
) -> None:
    harness = _ASSISTANT_DURABILITY_HARNESS
    if shutdown:
        harness = harness.replace(
            "assistantItemPostTimeoutMs: 10", "assistantItemPostTimeoutMs: 60000"
        )
    script = (
        harness
        + r"""
(async () => {
  let aborts = 0;
  global.fetch = async (_url, request) => new Promise((_resolve, reject) => {
    request.signal.addEventListener('abort', () => {
      aborts++;
      reject(request.signal.reason);
    }, {once: true});
  });
  await handlers.input({text: 'hang', source: 'extension'}, ctx);
  const start = performance.now();
  await handlers.session_shutdown();
  const elapsed = performance.now() - start;
  assert.equal(aborts, process.argv[3] === 'True' ? 1 : 5, JSON.stringify({diagnostics,
    retryDelays,elapsed}));
  assert.ok(elapsed < 6500, String(elapsed));
  if (process.argv[3] === 'True') assert.ok(elapsed >= 4900, String(elapsed));
  assert.match(diagnostics.join('\n'), /Failed to persist/);
  await handlers.input({text: 'after shutdown', source: 'extension'}, ctx);
  assert.match(diagnostics.join('\n'), /History queue closed/);
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), str(shutdown))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("limit", ["items", "bytes"])
def test_history_queue_bounds_backlog(tmp_path: Path, limit: str) -> None:
    script = (
        _ASSISTANT_DURABILITY_HARNESS
        + r"""
(async () => {
  let release;
  const accepted = [];
  global.fetch = async (_url, request) => {
    const body = JSON.parse(request.body);
    if (!release) await new Promise(resolve => { release = resolve; });
    accepted.push(body.data.item_data.content[0].text);
    return {ok: true, status: 204};
  };
  const items = process.argv[3] === 'items';
  const count = items ? 257 : 3;
  for (let index = 0; index < count; index++) {
    await handlers.input({text: items ? String(index) : 'x'.repeat(8 * 1024 * 1024),
    source: 'extension'}, ctx);
  }
  assert.match(diagnostics.join('\n'), /History queue full/);
  release();
  await handlers.session_shutdown();
  assert.equal(accepted.length, items ? 256 : 1);
  if (items) assert.deepEqual(accepted, Array.from({length: 256}, (_, i) => String(i)));
})().catch(error => { process.stderr.write(String(error)); process.exit(1); });
"""
    )
    result = _run_node(script, str(_extension_path()), str(tmp_path), limit)
    assert result.returncode == 0, result.stdout + result.stderr


def test_registers_omnigent_tools_and_execute_round_trips(tmp_path: Path) -> None:
    """The extension registers config.tools and execute() round-trips via /mcp.

    Drives the real JavaScript extension under Node with a config carrying a
    flat tool list (as the runner now writes). Asserts each tool is registered
    via ``pi.registerTool`` with its schema, and that calling a registered
    tool's ``execute`` POSTs a JSON-RPC ``tools/call`` to the Omnigent server's
    ``/v1/sessions/{id}/mcp`` proxy and returns the tool output to Pi. A Factory
    tool goes to the runner relay's ``/tool`` route instead, and fails closed
    without calling ``/mcp`` when the relay is missing. In ask mode, each tool the
    server asks before goes to the relay's ask-only path, and the relay's error, as
    from an older server, comes back to Pi as an error.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

const askTools = [
  "_omnigent_factory__project_ticket_file",
  "sys_terminal_launch",
  "sys_terminal_send",
  "sys_session_create",
  "sys_scheduled_task_create",
  "sys_scheduled_task_update",
  "sys_reminder_set",
  "sys_watch_set",
  "sys_call_async",
];

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: { authorization: "Bearer test" },
    relayUrl: "http://127.0.0.1:4321",
    relayToken: "relay-test",
    tools: [
      {
        name: "_omnigent_factory__ticket_list",
        description: "List the project's tickets",
        parameters: { type: "object", properties: {} },
      },
      {
        name: "sys_os_read",
        description: "Read a file from the OS environment",
        parameters: {
          type: "object",
          properties: { path: { type: "string" } },
          required: ["path"],
        },
      },
      {
        name: "sys_os_shell",
        description: "Run a shell command",
        parameters: { type: "object", properties: {} },
      },
      ...askTools.map((name) => ({ name, parameters: { type: "object", properties: {} } })),
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

// Capture every fetch so we can assert the execute() round-trip hits /mcp with
// a JSON-RPC tools/call and the right auth headers.
const fetchCalls = [];
let toolResult = { content: [{ type: "text", text: '{"tickets": []}' }] };
// An older relay doesn't serve /tool/pi-ask, so it answers 404.
let piAskStatus = 200;
global.fetch = async (url, request) => {
  fetchCalls.push({ url, request });
  if (url.endsWith("/tool") || url.endsWith("/tool/pi-ask")) {
    const status = url.endsWith("/tool/pi-ask") ? piAskStatus : 200;
    // The relay sends heartbeat newlines, then one MCP tool-result line.
    return {
      ok: status === 200,
      status,
      async text() { return `\n\n${JSON.stringify(toolResult)}\n`; },
    };
  }
  // Mimic the Omnigent /mcp proxy success envelope.
  return {
    ok: true,
    async json() {
      return {
        jsonrpc: "2.0",
        id: 1,
        result: { content: [{ type: "text", text: "file contents here" }] },
      };
    },
  };
};

global.setInterval = () => ({ fakeInterval: true });

const registered = {};
const flagValues = {};
const pi = {
  registerCommand() {},
  registerFlag() {},
  getFlag(name) {
    return flagValues[name];
  },
  on() {},
  registerTool(spec) {
    registered[spec.name] = spec;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

(async () => {
  // Both configured tools must be registered with their schema.
  assert.ok(registered.sys_os_read, "sys_os_read not registered");
  assert.ok(registered.sys_os_shell, "sys_os_shell not registered");
  assert.equal(registered.sys_os_read.name, "sys_os_read");
  assert.equal(registered.sys_os_read.label, "sys_os_read");
  assert.equal(
    registered.sys_os_read.description,
    "Read a file from the OS environment",
  );
  assert.deepEqual(registered.sys_os_read.parameters, {
    type: "object",
    properties: { path: { type: "string" } },
    required: ["path"],
  });
  assert.equal(typeof registered.sys_os_read.execute, "function");

  // execute() must round-trip through the /mcp proxy and return the output.
  const result = await registered.sys_os_read.execute("call-1", {
    path: "/etc/hosts",
  });

  assert.equal(fetchCalls.length, 1, JSON.stringify(fetchCalls));
  const call = fetchCalls[0];
  assert.equal(call.url, "http://omnigent.test/v1/sessions/conv_abc/mcp");
  assert.equal(call.request.method, "POST");
  assert.equal(call.request.headers.authorization, "Bearer test");
  const body = JSON.parse(call.request.body);
  assert.equal(body.jsonrpc, "2.0");
  assert.equal(body.method, "tools/call");
  assert.equal(body.params.name, "sys_os_read");
  assert.deepEqual(body.params.arguments, { path: "/etc/hosts" });

  // The MCP text content is surfaced to Pi as a single text block.
  assert.ok(result && Array.isArray(result.content), JSON.stringify(result));
  assert.equal(result.content[0].type, "text");
  assert.equal(result.content[0].text, "file contents here");
  assert.equal(result.isError, false);

  // A Factory tool goes to the runner relay with its own token.
  fetchCalls.length = 0;
  const factoryTool = registered._omnigent_factory__ticket_list;
  const factory = await factoryTool.execute("call-2", { stage: "open" });
  assert.equal(fetchCalls.length, 1, JSON.stringify(fetchCalls));
  assert.equal(fetchCalls[0].url, "http://127.0.0.1:4321/tool");
  assert.equal(fetchCalls[0].request.headers.authorization, "Bearer relay-test");
  assert.deepEqual(JSON.parse(fetchCalls[0].request.body), {
    name: "_omnigent_factory__ticket_list",
    arguments: { stage: "open" },
  });
  assert.deepEqual(factory, {
    content: [{ type: "text", text: '{"tickets": []}' }],
    isError: false,
  });

  // Outside ask mode a terminal command goes to /mcp as before.
  fetchCalls.length = 0;
  await registered.sys_terminal_launch.execute("call-4", { terminal: "bash" });
  assert.equal(fetchCalls[0].url, "http://omnigent.test/v1/sessions/conv_abc/mcp");

  // In ask mode, a tool the server asks before goes to the relay's ask-only path and
  // nowhere else. An older relay's 404 blocks it, as does the relay's error from an
  // older server.
  flagValues["omnigent-approval"] = "ask";
  toolResult = { content: [{ type: "text", text: "wasn't run" }], isError: true };
  for (const name of askTools) {
    for (const status of [404, 200]) {
      piAskStatus = status;
      fetchCalls.length = 0;
      const blocked = await registered[name].execute("call-ask", { terminal: "bash" });
      assert.deepEqual(
        fetchCalls.map((call) => call.url),
        ["http://127.0.0.1:4321/tool/pi-ask"],
      );
      assert.deepEqual(JSON.parse(fetchCalls[0].request.body), {
        name,
        arguments: { terminal: "bash" },
      });
      assert.equal(blocked.isError, true);
      assert.match(
        blocked.content[0].text,
        status === 404 ? /this Omnigent runner can't ask before it/ : /wasn't run/,
      );
    }
  }
  piAskStatus = 200;
  // Other bridged tools keep their route in ask mode.
  fetchCalls.length = 0;
  await registered.sys_os_read.execute("call-5", { path: "/etc/hosts" });
  assert.equal(fetchCalls[0].url, "http://omnigent.test/v1/sessions/conv_abc/mcp");
  delete flagValues["omnigent-approval"];

  // Without the relay, a Factory tool fails closed and never reaches /mcp.
  const config = JSON.parse(fs.readFileSync(configPath, "utf8"));
  delete config.relayUrl;
  delete config.relayToken;
  fs.writeFileSync(configPath, JSON.stringify(config));
  fetchCalls.length = 0;
  const noRelay = await factoryTool.execute("call-3", {});
  assert.equal(fetchCalls.length, 0, JSON.stringify(fetchCalls));
  assert.equal(noRelay.isError, true);
  assert.match(noRelay.content[0].text, /tool relay is not available/);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_bridged_tool_call_skips_hook_policy_eval(tmp_path: Path) -> None:
    """The tool_call hook must NOT re-evaluate policy for bridged Omnigent tools.

    Bridged tools are policy-evaluated server-side inside the /mcp proxy when
    execute() runs, so the hook-level ``policies/evaluate`` call would
    double-evaluate (and, for ASK, double-prompt). The hook must skip bridged
    tool names but still evaluate Pi's own built-in tools.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: {},
    tools: [
      { name: "sys_os_read", description: "", parameters: { type: "object", properties: {} } },
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const policyUrls = [];
global.fetch = async (url, _request) => {
  if (typeof url === "string" && url.indexOf("/policies/evaluate") !== -1) {
    policyUrls.push(url);
  }
  return { ok: true, text: async () => "{}" };
};
global.setInterval = () => ({ fakeInterval: true });

const handlers = {};
const pi = {
  registerCommand() {},
  on(name, fn) { handlers[name] = fn; },
  registerTool() {},
  sendUserMessage() {},
};

require(extensionPath)(pi);

(async () => {
  const ctx = { isIdle: () => false, abort() {} };
  await handlers.session_start({}, ctx);
  await handlers.agent_start({}, ctx);
  await handlers.turn_start({ turnIndex: 1 }, ctx);

  // Bridged tool: hook must NOT call policies/evaluate (server gates it).
  await handlers.tool_call({ toolCallId: "t1", toolName: "sys_os_read", input: {} }, ctx);
  assert.equal(
    policyUrls.length,
    0,
    "bridged tool must not trigger hook-level policy eval: " + JSON.stringify(policyUrls),
  );

  // Pi's own built-in tool (not bridged): hook MUST evaluate policy.
  await handlers.tool_call({ toolCallId: "t2", toolName: "read", input: {} }, ctx);
  assert.equal(
    policyUrls.length,
    1,
    "non-bridged tool must trigger hook-level policy eval: " + JSON.stringify(policyUrls),
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_input_required_approve_round_trips_then_executes(tmp_path: Path) -> None:
    """An ASK-gated bridged tool resolves the elicitation and retries once.

    On the initial ``tools/call`` the /mcp proxy returns an MCP ``input_required``
    (MRTR) envelope instead of executing. The extension must:
      1. long-poll ``/policies/evaluate`` for the human verdict (ALLOW here),
      2. retry ``tools/call`` ONCE with ``requestState`` + ``inputResponses``
         carrying the proxy's elicitation id and ``{action: "accept"}``,
      3. surface the executed output to Pi with ``isError: false``.
    It must NEVER hand the raw ``input_required`` envelope back as success.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: { authorization: "Bearer test" },
    tools: [
      {
        name: "sys_os_shell",
        description: "Run a shell command",
        parameters: { type: "object", properties: {} },
      },
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const ELICIT_ID = "elicit_abc123";
const REQUEST_STATE = JSON.stringify({ elicitation_id: ELICIT_ID, session_id: "conv_abc" });

const mcpCalls = [];
let mcpCallCount = 0;
global.fetch = async (url, request) => {
  if (typeof url === "string" && url.indexOf("/policies/evaluate") !== -1) {
    // The server-side ASK park collapses to a hard ALLOW after the human approves.
    return { ok: true, text: async () => JSON.stringify({ result: "POLICY_ACTION_ALLOW" }) };
  }
  // /mcp proxy.
  mcpCallCount += 1;
  mcpCalls.push({ url, body: JSON.parse(request.body) });
  if (mcpCallCount === 1) {
    // First call → ASK → input_required (MRTR envelope).
    return {
      ok: true,
      async json() {
        return {
          jsonrpc: "2.0",
          id: 1,
          result: {
            resultType: "input_required",
            inputRequests: { [ELICIT_ID]: { method: "elicitation/create", params: {} } },
            requestState: REQUEST_STATE,
          },
        };
      },
    };
  }
  // Retry (post-approval) → executed result.
  return {
    ok: true,
    async json() {
      return { jsonrpc: "2.0", id: 2, result: { content: [{ type: "text", text: "ran ok" }] } };
    },
  };
};
global.setInterval = () => ({ fakeInterval: true });

const registered = {};
const pi = {
  registerCommand() {},
  on() {},
  registerTool(spec) { registered[spec.name] = spec; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

(async () => {
  const result = await registered.sys_os_shell.execute("call-1", {});

  // Exactly two /mcp calls: the initial ASK and ONE approval retry.
  assert.equal(mcpCallCount, 2, JSON.stringify(mcpCalls));
  const retry = mcpCalls[1].body;
  assert.equal(retry.id, 2, "retry must use a different JSON-RPC id");
  assert.equal(retry.params.requestState, REQUEST_STATE);
  assert.deepEqual(retry.params.inputResponses, {
    [ELICIT_ID]: { action: "accept" },
  });

  // The executed output surfaces as a normal (non-error) tool result.
  assert.ok(result && Array.isArray(result.content), JSON.stringify(result));
  assert.equal(result.content[0].text, "ran ok");
  assert.equal(result.isError, false);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_mcp_unreachable_fails_closed_without_throwing(tmp_path: Path) -> None:
    """An unreachable Omnigent MCP server resolves to an error, never a throw.

    Boundary discipline at the /mcp call site: a transport failure (connection
    refused) and an HTTP non-2xx must each resolve ``execute`` to a readable
    ``isError: true`` tool result so the Pi agent loop keeps running, rather than
    rejecting the promise and wedging the turn.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: {},
    tools: [
      { name: "sys_os_shell", description: "", parameters: { type: "object", properties: {} } },
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

let mode = "throw";
global.fetch = async () => {
  if (mode === "throw") throw new Error("ECONNREFUSED 127.0.0.1:7284");
  return { ok: false, status: 503, async json() { return {}; } };
};
global.setInterval = () => ({ fakeInterval: true });

const registered = {};
const pi = {
  registerCommand() {},
  on() {},
  registerTool(spec) { registered[spec.name] = spec; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

(async () => {
  const thrown = await registered.sys_os_shell.execute("call-1", {});
  assert.equal(thrown.isError, true, JSON.stringify(thrown));
  assert.ok(thrown.content[0].text.indexOf("ECONNREFUSED") !== -1, thrown.content[0].text);

  mode = "http";
  const http = await registered.sys_os_shell.execute("call-2", {});
  assert.equal(http.isError, true, JSON.stringify(http));
  assert.ok(http.content[0].text.indexOf("503") !== -1, http.content[0].text);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_mcp_200_html_signin_is_classified_not_parsed_as_json(
    tmp_path: Path,
) -> None:
    """A ``200 text/html`` sign-in page is an auth failure, not an MCP response.

    ``resp.ok`` is true for a sign-in document served with status 200, so status
    alone cannot distinguish it from a real answer. Before the fix the bare
    ``resp.ok`` check fell straight through to ``resp.json()``, which threw and
    surfaced an unclassified parse error whose ``err.message`` echoed the start
    of the sign-in body back to the model.

    Asserts, at the ``/mcp`` tool-call call site only:

    1. a declared ``text/html`` 200 resolves to ``isError: true`` naming an
       authentication / sign-in classification, without throwing;
    2. the message leaks no part of the body, no header value, and no URL;
    3. a declared ``application/json`` 200 still round-trips normally;
    4. a JSON content type with an unparseable body is classified the same
       bounded way rather than echoing the body through the outer catch;
    5. a header accessor that *throws* is treated as an unreadable content type
       rather than escaping to the outer catch, whose message would carry the
       header/body text the accessor complained about — covering both a throwing
       ``headers.get()`` and a throwing ``headers`` property getter.

    Not covered here, and unchanged from ``main``: the outer catch still reports
    a *transport* error's ``err.message``, which can name the request URL. That
    predates this change and is asserted by
    ``test_mcp_unreachable_fails_closed_without_throwing``.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: {},
    tools: [
      { name: "sys_os_shell", description: "", parameters: { type: "object", properties: {} } },
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

// A realistic edge sign-in document: served 200, carries an identifier a
// classification string must never echo back to the model.
const SIGNIN_HTML =
  '<!DOCTYPE html><html><head><title>Sign in</title></head><body>' +
  '<form action="/oauth2/authorize"><input name="state" ' +
  'value="SECRET-STATE-b3f9c1"></form></body></html>';

function headersOf(contentType) {
  return { get: (name) => (String(name).toLowerCase() === "content-type" ? contentType : null) };
}

let mode = "html";
global.fetch = async () => {
  if (mode === "html") {
    return {
      ok: true,
      status: 200,
      headers: headersOf("text/html; charset=utf-8"),
      async json() {
        // What a real Response does with an HTML body: the message quotes it.
        throw new SyntaxError(
          'Unexpected token \'<\', "' + SIGNIN_HTML.slice(0, 24) + '"... is not valid JSON',
        );
      },
      async text() {
        return SIGNIN_HTML;
      },
    };
  }
  if (mode === "throwing-headers-getter") {
    return {
      ok: true,
      status: 200,
      get headers() {
        throw new Error(
          'headers getter blew up: set-cookie=SESSION=SECRET-STATE-b3f9c1; body=' + SIGNIN_HTML,
        );
      },
      async json() {
        return {
          jsonrpc: "2.0",
          id: 1,
          result: { content: [{ type: "text", text: "real answer" }] },
        };
      },
    };
  }
  if (mode === "throwing-headers") {
    return {
      ok: true,
      status: 200,
      headers: {
        get() {
          throw new Error(
            'header parse failed: set-cookie=SESSION=SECRET-STATE-b3f9c1; body=' + SIGNIN_HTML,
          );
        },
      },
      async json() {
        return {
          jsonrpc: "2.0",
          id: 1,
          result: { content: [{ type: "text", text: "real answer" }] },
        };
      },
    };
  }
  if (mode === "json-unparseable") {
    return {
      ok: true,
      status: 200,
      headers: headersOf("application/json"),
      async json() {
        throw new SyntaxError('Unexpected token \'x\', "SECRET-STATE-b3f9c1" is not valid JSON');
      },
    };
  }
  return {
    ok: true,
    status: 200,
    headers: headersOf("application/json; charset=utf-8"),
    async json() {
      return {
        jsonrpc: "2.0",
        id: 1,
        result: { content: [{ type: "text", text: "real answer" }] },
      };
    },
  };
};
global.setInterval = () => ({ fakeInterval: true });

const registered = {};
const pi = {
  registerCommand() {},
  on() {},
  registerTool(spec) { registered[spec.name] = spec; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

function soleText(result) {
  assert.ok(result && Array.isArray(result.content), JSON.stringify(result));
  return result.content.map((block) => block.text || "").join("");
}

(async () => {
  // 1. A 200 text/html sign-in page is a classified auth/edge failure.
  const html = await registered.sys_os_shell.execute("call-1", {});
  assert.equal(html.isError, true, JSON.stringify(html));
  const htmlText = soleText(html);
  assert.ok(
    /sign-in|sign in|authenticat/i.test(htmlText),
    "message does not name an authentication classification: " + htmlText,
  );

  // 2. No part of the body, no header value, and no URL may appear.
  for (const forbidden of [
    "SECRET-STATE-b3f9c1",
    "<!DOCTYPE",
    "<html",
    "oauth2/authorize",
    "text/html",
    "http://omnigent.test",
    "conv_abc",
  ]) {
    assert.ok(
      htmlText.indexOf(forbidden) === -1,
      "classification leaked " + forbidden + ": " + htmlText,
    );
  }

  // 3. A declared application/json 200 still round-trips unchanged.
  mode = "json";
  const good = await registered.sys_os_shell.execute("call-2", {});
  assert.equal(good.isError, false, JSON.stringify(good));
  assert.equal(soleText(good), "real answer");

  // 4. A JSON content type with an unparseable body is bounded the same way.
  mode = "json-unparseable";
  const bad = await registered.sys_os_shell.execute("call-3", {});
  assert.equal(bad.isError, true, JSON.stringify(bad));
  const badText = soleText(bad);
  assert.ok(
    badText.indexOf("SECRET-STATE-b3f9c1") === -1,
    "parse-failure path leaked the body: " + badText,
  );

  // 5. An unreadable (throwing) header accessor must not become an error
  //    message carrying header or body text.
  mode = "throwing-headers";
  const thrower = await registered.sys_os_shell.execute("call-4", {});
  const throwerText = soleText(thrower);
  for (const forbidden of ["SECRET-STATE-b3f9c1", "<!DOCTYPE", "set-cookie", "oauth2/authorize"]) {
    assert.ok(
      throwerText.indexOf(forbidden) === -1,
      "throwing header accessor leaked " + forbidden + ": " + throwerText,
    );
  }
  // Unreadable is not a signal, so the parse still decides: this body is valid
  // JSON and must round-trip.
  assert.equal(thrower.isError, false, JSON.stringify(thrower));
  assert.equal(throwerText, "real answer");

  //    Same for a throwing `headers` *property* getter, not just get().
  mode = "throwing-headers-getter";
  const getterThrower = await registered.sys_os_shell.execute("call-5", {});
  const getterText = soleText(getterThrower);
  for (const forbidden of ["SECRET-STATE-b3f9c1", "<!DOCTYPE", "set-cookie", "oauth2/authorize"]) {
    assert.ok(
      getterText.indexOf(forbidden) === -1,
      "throwing headers getter leaked " + forbidden + ": " + getterText,
    );
  }
  assert.equal(getterThrower.isError, false, JSON.stringify(getterThrower));
  assert.equal(getterText, "real answer");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(_extension_path()), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_input_required_denied_fails_closed_not_false_success(tmp_path: Path) -> None:
    """A declined ASK gate fails CLOSED (isError) — never reports false success.

    When the elicitation park collapses to DENY, the extension retries once with
    ``{action: "decline"}``; the proxy returns a -32000 error which surfaces as an
    ``isError: true`` tool result. The raw ``input_required`` envelope must never
    be returned to the model as a successful result.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "conv_abc",
    inboxDir,
    authHeaders: {},
    tools: [
      { name: "sys_os_shell", description: "", parameters: { type: "object", properties: {} } },
    ],
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const ELICIT_ID = "elicit_deny";
const REQUEST_STATE = JSON.stringify({ elicitation_id: ELICIT_ID, session_id: "conv_abc" });

let mcpCallCount = 0;
let lastRetryBody = null;
global.fetch = async (url, request) => {
  if (typeof url === "string" && url.indexOf("/policies/evaluate") !== -1) {
    // The human declined → the ASK park collapses to DENY.
    return {
      ok: true,
      text: async () => JSON.stringify({ result: "POLICY_ACTION_DENY", reason: "nope" }),
    };
  }
  mcpCallCount += 1;
  if (mcpCallCount === 1) {
    return {
      ok: true,
      async json() {
        return {
          jsonrpc: "2.0",
          id: 1,
          result: {
            resultType: "input_required",
            inputRequests: { [ELICIT_ID]: { method: "elicitation/create", params: {} } },
            requestState: REQUEST_STATE,
          },
        };
      },
    };
  }
  lastRetryBody = JSON.parse(request.body);
  // Server denies the declined retry with the MCP -32000 convention.
  return {
    ok: true,
    async json() {
      return {
        jsonrpc: "2.0",
        id: 2,
        error: { code: -32000, message: "Tool call denied by user" },
      };
    },
  };
};
global.setInterval = () => ({ fakeInterval: true });

const registered = {};
const pi = {
  registerCommand() {},
  on() {},
  registerTool(spec) { registered[spec.name] = spec; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

(async () => {
  const result = await registered.sys_os_shell.execute("call-1", {});

  assert.equal(mcpCallCount, 2, "expected one approval retry");
  assert.deepEqual(lastRetryBody.params.inputResponses, {
    [ELICIT_ID]: { action: "decline" },
  });

  // Must surface as an error, NOT a false success, and must not leak the raw
  // input_required envelope.
  assert.equal(result.isError, true, JSON.stringify(result));
  assert.ok(result.content[0].text.indexOf("denied") !== -1, result.content[0].text);
  assert.equal(result.content[0].text.indexOf("input_required"), -1, result.content[0].text);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_compact_payload_triggers_ctx_compact_and_brackets_spinner(
    tmp_path: Path,
) -> None:
    """A ``compact`` inbox payload calls ``ctx.compact()`` and brackets the spinner.

    Runs the real JavaScript extension under Node. A queued ``compact`` payload
    must (1) call the resident ``ExtensionContext.compact()`` with the custom
    instructions and ``onComplete``/``onError`` callbacks, (2) post
    ``external_compaction_status`` ``in_progress`` BEFORE compact() so the web UI
    spinner is bracketed, and (3) post ``completed`` once Pi invokes
    ``onComplete``. The payload file must be consumed (unlinked) so compaction
    is not re-triggered every poll tick.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-compact.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  payloadPath,
  JSON.stringify({
    id: "compact-1",
    type: "compact",
    custom_instructions: "focus on the refactor",
  }),
);
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    inboxDir,
    authHeaders: { authorization: "Bearer test" },
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const compactCalls = [];
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

// The resident context the poller compacts. compact() is fire-and-forget; we
// simulate Pi finishing successfully by invoking the onComplete callback.
const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle: () => false,
  compact(options) {
    compactCalls.push(options);
    if (options && typeof options.onComplete === "function") {
      options.onComplete({ summary: "done" });
    }
  },
};

(async () => {
  // session_start remembers ctx and starts the inbox poller.
  await handlers.session_start({}, ctx);
  assert.equal(typeof pollInbox, "function");

  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));

  // 1) ctx.compact() was called exactly once with the custom instructions and
  // both lifecycle callbacks.
  assert.equal(compactCalls.length, 1, JSON.stringify(compactCalls));
  assert.equal(compactCalls[0].customInstructions, "focus on the refactor");
  assert.equal(typeof compactCalls[0].onComplete, "function");
  assert.equal(typeof compactCalls[0].onError, "function");

  // 2/3) The spinner is bracketed: in_progress posted before compact(), then
  // completed from onComplete. No failed edge on the happy path.
  const compactionStatuses = postedEvents
    .filter((event) => event.type === "external_compaction_status")
    .map((event) => event.data && event.data.status);
  assert.deepEqual(
    compactionStatuses,
    ["in_progress", "completed"],
    JSON.stringify(postedEvents),
  );

  // The payload file is consumed so compaction is not re-triggered each tick.
  assert.equal(fs.existsSync(payloadPath), false);

  // A second poll tick must NOT re-trigger compaction (file gone + deduped).
  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(compactCalls.length, 1, "compaction must not re-trigger");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_compact_in_progress_reaches_server_before_completed_when_slow(
    tmp_path: Path,
) -> None:
    """The server receives ``in_progress`` before ``completed`` even if it stalls.

    ``ctx.compact()`` is fire-and-forget and may invoke ``onComplete``
    synchronously. The web spinner is raised by the ``in_progress`` SSE and
    dismissed by ``completed``/``failed``, so a ``completed`` that overtakes a
    slow ``in_progress`` POST would strand the spinner. This pins the fix:
    ``triggerCompaction`` AWAITS the ``in_progress`` POST before calling
    ``ctx.compact()``. The mock fetch records each edge on RESOLUTION (server
    receipt) and delays only ``in_progress``, with ``onComplete`` firing
    synchronously — so without the await the server would see
    ``[completed, in_progress]``. Asserts the server saw ``[in_progress,
    completed]``.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-compact.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(payloadPath, JSON.stringify({ id: "compact-1", type: "compact" }));
fs.writeFileSync(
  configPath,
  JSON.stringify({ serverUrl: "http://omnigent.test", sessionId: "session-1", inboxDir }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

// Record the order the SERVER receives edges (on resolution), and stall only
// the in_progress POST so a non-awaited completed could overtake it.
const serverOrder = [];
global.fetch = async (_url, request) => {
  const body = JSON.parse(request.body);
  if (
    body.type === "external_compaction_status" &&
    body.data &&
    body.data.status === "in_progress"
  ) {
    await new Promise((resolve) => setTimeout(resolve, 40));
  }
  serverOrder.push(body);
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const pi = {
  registerCommand() {},
  on(eventName, handler) { handlers[eventName] = handler; },
  sendUserMessage() {},
};

require(extensionPath)(pi);

const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle: () => false,
  compact(options) {
    // Fire onComplete synchronously: its (immediate) completed POST must not
    // beat the still-pending slow in_progress POST to the server.
    if (options && typeof options.onComplete === "function") {
      options.onComplete({ summary: "done" });
    }
  },
};

(async () => {
  await handlers.session_start({}, ctx);
  pollInbox();
  await new Promise((resolve) => setTimeout(resolve, 120));

  const statuses = serverOrder
    .filter((event) => event.type === "external_compaction_status")
    .map((event) => event.data && event.data.status);
  assert.deepEqual(statuses, ["in_progress", "completed"], JSON.stringify(serverOrder));
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = _run_node(script, str(_extension_path()), str(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


def test_compact_payload_without_ctx_compact_surfaces_error_and_consumes_file(
    tmp_path: Path,
) -> None:
    """A ``compact`` payload with no compactable context surfaces a visible error.

    Runs the real JavaScript extension under Node with a resident context that
    exposes no ``compact`` function (e.g. an older Pi without the extension
    compaction API, or a model that cannot compact). The runner already returned
    200, so the server runs no AP-side fallback — if the extension stayed silent
    the user's /compact would vanish with no feedback. ``triggerCompaction`` must
    instead post a visible ``external_conversation_item`` error
    (``pi_compact_unavailable``) and raise NO spinner edge (zero
    ``external_compaction_status`` events, so the web spinner created only by the
    ``response.compaction.in_progress`` SSE never appears and cannot strand). The
    payload file is still consumed (unlinked) so the poller does not re-read it.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-compact.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  payloadPath,
  JSON.stringify({ id: "compact-1", type: "compact" }),
);
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    inboxDir,
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

// Resident context WITHOUT a compact() function: triggerCompaction must
// short-circuit and post nothing.
const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle: () => false,
};

(async () => {
  await handlers.session_start({}, ctx);
  assert.equal(typeof pollInbox, "function");

  // Must not throw even though ctx.compact is absent.
  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));

  const compactionStatuses = postedEvents.filter(
    (event) => event.type === "external_compaction_status",
  );
  // No spinner is ever raised: zero compaction-status edges (most importantly
  // no in_progress), so nothing can strand.
  assert.deepEqual(compactionStatuses, [], JSON.stringify(postedEvents));

  // The failure is surfaced as a visible conversation error item rather than
  // silently swallowed, so the user knows /compact did nothing.
  const unavailable = postedEvents.find(
    (event) =>
      event.type === "external_conversation_item" &&
      event.data &&
      event.data.item_type === "error" &&
      event.data.item_data &&
      event.data.item_data.code === "pi_compact_unavailable",
  );
  assert.ok(unavailable, JSON.stringify(postedEvents));
  assert.equal(unavailable.data.item_data.source, "execution");
  assert.match(unavailable.data.response_id, /^pi-compact-unavailable-/);

  // The payload file is still consumed so the poller does not re-read it.
  assert.equal(fs.existsSync(payloadPath), false);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_compact_payload_synchronous_throw_dismisses_spinner(
    tmp_path: Path,
) -> None:
    """A synchronous throw from ``ctx.compact()`` still dismisses the spinner.

    ``triggerCompaction`` posts ``in_progress`` BEFORE calling the fire-and-forget
    ``ctx.compact()``. If that call throws synchronously (before any
    ``onComplete``/``onError`` can fire), the catch must post ``failed`` so the
    raised spinner is dismissed rather than stranded. Edges must be exactly
    ``[in_progress, failed]`` — distinct from the ``onError`` path, which reaches
    ``failed`` via the callback.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-compact.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  payloadPath,
  JSON.stringify({ id: "compact-1", type: "compact" }),
);
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    inboxDir,
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle: () => false,
  compact() {
    throw new Error("compact() exploded synchronously");
  },
};

(async () => {
  await handlers.session_start({}, ctx);
  // Must not throw out of the poller even though compact() throws.
  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));

  const compactionStatuses = postedEvents
    .filter((event) => event.type === "external_compaction_status")
    .map((event) => event.data && event.data.status);
  // in_progress was posted before compact(); the synchronous throw is caught
  // and posts failed to dismiss the spinner.
  assert.deepEqual(
    compactionStatuses,
    ["in_progress", "failed"],
    JSON.stringify(postedEvents),
  );

  // The payload file is consumed so compaction is not re-triggered each tick.
  assert.equal(fs.existsSync(payloadPath), false);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_compact_payload_failure_dismisses_spinner(tmp_path: Path) -> None:
    """When ``ctx.compact()`` reports an error, the extension posts ``failed``.

    Pi's ``compact()`` surfaces failures through the ``onError`` callback. The
    extension must publish ``external_compaction_status`` ``failed`` so the web
    UI's "Compacting…" spinner is dismissed rather than stranded.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    extension_path = (
        Path(__file__).resolve().parents[3]
        / "omnigent"
        / "resources"
        / "pi_native"
        / "omnigent_pi_native_extension.js"
    )

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const inboxDir = path.join(tmpDir, "inbox");
const payloadPath = path.join(inboxDir, "000-compact.json");
const configPath = path.join(tmpDir, "config.json");

fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(
  payloadPath,
  JSON.stringify({ id: "compact-1", type: "compact" }),
);
fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    inboxDir,
  }),
);

process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const postedEvents = [];
global.fetch = async (_url, request) => {
  postedEvents.push(JSON.parse(request.body));
  return { ok: true };
};

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle: () => false,
  compact(options) {
    if (options && typeof options.onError === "function") {
      options.onError(new Error("compaction blew up"));
    }
  },
};

(async () => {
  await handlers.session_start({}, ctx);
  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));

  const compactionStatuses = postedEvents
    .filter((event) => event.type === "external_compaction_status")
    .map((event) => event.data && event.data.status);
  // in_progress raised the spinner; failed (from onError) dismisses it.
  // completed must never fire on an errored compaction.
  assert.deepEqual(
    compactionStatuses,
    ["in_progress", "failed"],
    JSON.stringify(postedEvents),
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""

    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout + result.stderr


# ── TOOL_CALL policy evaluation (DENY / ALLOW / ASK elicitation) ──────────
#
# These exercise the real evalNativePolicyHttp park/resolve loop in the
# generated extension by driving its tool_call handler under Node with a
# scripted fetch and assert-rich JS body. Each case supplies a queue of
# responses; the JS harness drives one tool_call and reports the verdict.

# Shared JS preamble: loads the extension, wires a scripted fetch + fake
# timers (so the long park / backoff budgets collapse to instant in test),
# and exposes runToolCall() which fires the tool_call handler and returns the
# verdict the extension would hand back to Pi.
_POLICY_HARNESS_PREAMBLE = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const tmpDir = process.argv[2];
const configPath = path.join(tmpDir, "config.json");

fs.writeFileSync(
  configPath,
  JSON.stringify({
    serverUrl: "http://omnigent.test",
    sessionId: "session-1",
    authHeaders: { authorization: "Bearer test" },
    ...(fs.existsSync(configPath) ? JSON.parse(fs.readFileSync(configPath, "utf8")) : {}),
  }),
);
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

// Captured evaluate-request bodies (parsed) in call order.
const evalBodies = [];
// Queue of responders. Each entry is a function (parsedBody) -> response-like
// object, OR the string "THROW" to simulate a transport error, OR
// "THROW_ABORT" to simulate our own AbortController firing (DOMException-ish).
let responders = [];
let evalCallCount = 0;

function makeJsonResponse(obj, status) {
  return {
    ok: status === undefined || (status >= 200 && status < 300),
    status: status === undefined ? 200 : status,
    text: async () => JSON.stringify(obj),
  };
}

global.fetch = async (url, request) => {
  const body = JSON.parse(request.body);
  // Only the evaluate endpoint is scripted; postEvent calls (events endpoint)
  // just succeed silently so they never interfere with the verdict assertions.
  if (typeof url === "string" && url.includes("/policies/evaluate")) {
    evalBodies.push(body);
    const idx = evalCallCount;
    evalCallCount += 1;
    const responder = responders[idx];
    if (responder === "THROW") {
      throw new Error("ECONNREFUSED simulated transport error");
    }
    if (responder === "THROW_ABORT") {
      // Simulate our own AbortController firing after holding the connection
      // for the FULL per-attempt park timeout — i.e. a legitimate long-poll
      // re-attach. The extension disambiguates a real park from a genuine
      // transport error by the attempt's elapsed wall-time (a real connect
      // error throws fast; a real park only aborts at the per-attempt
      // timeout), so advance the fake clock by the per-attempt budget before
      // flipping the signal and throwing the AbortError fetch would raise.
      fakeNow += PARK_ATTEMPT_TIMEOUT_MS;
      if (request && request.signal && typeof request.signal._abort === "function") {
        request.signal._abort();
      }
      const err = new Error("The operation was aborted");
      err.name = "AbortError";
      throw err;
    }
    if (typeof responder === "function") return responder(body);
    // Default: allow.
    return makeJsonResponse({ result: "POLICY_ACTION_ALLOW" });
  }
  return { ok: true, status: 200, json: async () => ({}) };
};

// Fake clock + timers. A short delay (sleep/backoff) advances a virtual clock
// by its duration and fires on the next microtask, so the extension's
// wall-clock budgets (transient retry, park ceiling) elapse deterministically
// and instantly — no real 30s wait. The long park abort timer (>= 100s) is
// never fired so a scripted fetch always resolves first; but scheduling it
// still advances nothing (it is cleared in the finally).
let fakeNow = 1_000_000;
// Mirrors _PARK_ATTEMPT_TIMEOUT_MS in the extension. A real long-poll abort
// only fires after the connection is held this long; the THROW_ABORT responder
// advances the fake clock by this amount so the extension classifies it as a
// legitimate re-attach (vs. a fast-failing genuine transport error).
const PARK_ATTEMPT_TIMEOUT_MS = 240000;
const realDateNow = Date.now.bind(Date);
Date.now = () => fakeNow;
global.setTimeout = (fn, ms) => {
  if (typeof ms === "number" && ms >= 100000) {
    return { fakeBig: true };
  }
  if (typeof ms === "number" && ms > 0) fakeNow += ms;
  Promise.resolve().then(fn);
  return { fakeSmall: true };
};
global.clearTimeout = () => {};
// Keep the inbox poller dormant.
global.setInterval = () => ({ fakeInterval: true });

const handlers = {};
// CLI flags the extension registers, and the values a test launches Pi with.
const registeredFlags = {};
const flagValues = {};
const pi = {
  registerCommand() {},
  registerFlag(name, options) {
    registeredFlags[name] = options;
  },
  getFlag(name) {
    return name in registeredFlags ? flagValues[name] : undefined;
  },
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage() {},
};

require(extensionPath)(pi);

const ctx = {
  sessionManager: { getSessionId: () => "native-session-1" },
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  abort() {},
  isIdle() { return false; },
};

async function runToolCall() {
  assert.equal(typeof handlers.tool_call, "function");
  return handlers.tool_call(
    { toolCallId: "call-1", toolName: "Bash", input: { command: "rm -rf /tmp/x" } },
    ctx,
  );
}
"""


def _run_policy_node_script(extension_path: Path, tmp_path: Path, body: str) -> None:
    """Run the extension's tool_call policy path under Node with a scripted fetch.

    :param extension_path: Path to the generated extension JS.
    :param tmp_path: Per-test scratch dir (config is written here).
    :param body: JS test body appended after the shared harness preamble; it
        sets ``responders`` and runs assertions inside an async IIFE.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension policy test")

    script = _POLICY_HARNESS_PREAMBLE + "\n" + body
    result = subprocess.run(
        [node, "-e", script, str(extension_path), str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_policy_allow_proceeds(tmp_path: Path) -> None:
    """An ALLOW verdict lets the Pi tool call proceed (no block returned)."""
    body = r"""
(async () => {
  responders = [(_b) => makeJsonResponse({ result: "POLICY_ACTION_ALLOW" })];
  const verdict = await runToolCall();
  // tool_call returns undefined (or a non-blocking value) on ALLOW.
  assert.ok(!verdict || verdict.block !== true, JSON.stringify(verdict));
  assert.equal(evalBodies.length, 1);
  // The evaluate body must carry a valid re-attach id and a PHASE_TOOL_CALL.
  assert.match(evalBodies[0]._omnigent_elicitation_id, /^elicit_evaluate_[0-9a-f]{32}$/);
  assert.equal(evalBodies[0].event.type, "PHASE_TOOL_CALL");
  assert.equal(evalBodies[0].event.data.name, "Bash");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_deny_blocks(tmp_path: Path) -> None:
    """A DENY verdict blocks the Pi tool call and surfaces the policy reason."""
    body = r"""
(async () => {
  responders = [
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_DENY", reason: "no rm -rf" }),
  ];
  const verdict = await runToolCall();
  assert.deepEqual(verdict, { block: true, reason: "no rm -rf" });
  assert.equal(evalBodies.length, 1);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_ask_parks_then_resolves_allow(tmp_path: Path) -> None:
    """A raw ASK re-evaluates (re-attaching) until it resolves to ALLOW.

    The first evaluate returns ASK (gate did not park server-side); the loop
    re-POSTs the SAME elicitation id and the second returns ALLOW, so the tool
    call proceeds. Mirrors the server collapsing ASK to a hard verdict.
    """
    body = r"""
(async () => {
  responders = [
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_ASK", reason: "approve?" }),
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_ALLOW" }),
  ];
  const verdict = await runToolCall();
  assert.ok(!verdict || verdict.block !== true, JSON.stringify(verdict));
  assert.equal(evalBodies.length, 2, "expected park-then-resolve = 2 evaluates");
  // Both POSTs must reuse the SAME elicitation id so the server re-attaches
  // rather than opening a second approval card.
  assert.equal(
    evalBodies[0]._omnigent_elicitation_id,
    evalBodies[1]._omnigent_elicitation_id,
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_ask_parks_then_resolves_deny(tmp_path: Path) -> None:
    """A raw ASK that resolves to DENY blocks the Pi tool call with the reason."""
    body = r"""
(async () => {
  responders = [
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_ASK", reason: "approve?" }),
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_DENY", reason: "declined" }),
  ];
  const verdict = await runToolCall();
  assert.deepEqual(verdict, { block: true, reason: "declined" });
  assert.equal(evalBodies.length, 2);
  assert.equal(
    evalBodies[0]._omnigent_elicitation_id,
    evalBodies[1]._omnigent_elicitation_id,
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_ask_mode_needs_the_server_to_confirm_it_asked(tmp_path: Path) -> None:
    """In ask mode an ALLOW runs a change only when the server says it asked.

    A server without Pi's ask mode allows ``edit`` without asking, so that ALLOW
    blocks; a read still runs on it. Without a server to ask, a change blocks too.
    """
    body = r"""
(async () => {
  assert.equal(registeredFlags["omnigent-approval"].type, "string");
  const call = (toolName) =>
    handlers.tool_call({ toolCallId: toolName, toolName, input: { path: "a.txt" } }, ctx);
  const confirmed = (_b) =>
    makeJsonResponse({ result: "POLICY_ACTION_ALLOW", permission_mode: "ask" });
  const unconfirmed = (_b) => makeJsonResponse({ result: "POLICY_ACTION_ALLOW" });
  const answer = (...responses) => {
    responders = responses;
    evalCallCount = 0;
  };

  // Launched without the flag: an ordinary ALLOW runs every tool.
  answer(unconfirmed);
  assert.equal(await call("edit"), undefined);

  flagValues["omnigent-approval"] = "ask";
  answer(unconfirmed, unconfirmed, unconfirmed, unconfirmed);
  const blocked = await call("edit");
  assert.equal(blocked.block, true);
  assert.match(blocked.reason, /didn't confirm it asked/);
  assert.equal(await call("read"), undefined);
  assert.equal(await call("manage_todo_list"), undefined);
  assert.equal((await call("bash")).block, true);

  answer(confirmed);
  assert.equal(await call("edit"), undefined);

  // A value this extension doesn't know asks too.
  flagValues["omnigent-approval"] = "something-newer";
  answer(unconfirmed);
  assert.equal((await call("write")).block, true);

  // No server to ask: the change blocks, a read runs.
  flagValues["omnigent-approval"] = "ask";
  global.fetch = undefined;
  const unlinked = await call("edit");
  assert.equal(unlinked.block, true);
  assert.match(unlinked.reason, /isn't linked/);
  assert.equal(await call("ls"), undefined);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


@pytest.mark.parametrize(
    ("js_name", "server_tools"),
    [
        ("PI_NO_ASK_TOOLS", PI_NATIVE_NO_ASK_TOOLS),
        ("PI_ASK_ONLY_TOOLS", PI_NATIVE_ASK_ONLY_PATH_TOOLS),
    ],
)
def test_ask_mode_tool_sets_match_the_server(js_name: str, server_tools: frozenset[str]) -> None:
    """The extension's ask-mode tool sets match the server guards', so both treat a tool alike."""
    match = re.search(
        rf"const {js_name} = new Set\(\[([^\]]*)\]\);", _extension_path().read_text()
    )
    assert match is not None
    assert set(re.findall(r'"([^"]+)"', match.group(1))) == server_tools


def test_policy_park_abort_reattaches_same_id(tmp_path: Path) -> None:
    """An aborted park (our own headers-timeout guard) re-attaches, not re-mints.

    Simulates undici severing a long park: the first attempt throws an
    AbortError (signal.aborted), the loop must re-POST the SAME elicitation id
    immediately (no backoff), and the resolved ALLOW lets the tool proceed.
    """
    body = r"""
(async () => {
  // First call: pretend our AbortController fired (the fake controller below
  // reports aborted=true). Second call: resolved ALLOW.
  responders = ["THROW_ABORT", (_b) => makeJsonResponse({ result: "POLICY_ACTION_ALLOW" })];
  // Fake AbortController whose signal exposes a private _abort() so the fetch
  // mock can flip aborted=true (mimicking our 240s headers-timeout guard
  // firing). The extension's catch reads controller.signal.aborted to choose
  // the re-attach (no-backoff) branch over the transient-error branch.
  global.AbortController = class {
    constructor() {
      let aborted = false;
      const signal = {};
      Object.defineProperty(signal, "aborted", { get() { return aborted; } });
      signal._abort = () => { aborted = true; };
      this.signal = signal;
    }
    abort() { this.signal._abort(); }
  };
  const verdict = await runToolCall();
  assert.ok(!verdict || verdict.block !== true, JSON.stringify(verdict));
  assert.equal(evalBodies.length, 2, "expected re-attach after abort = 2 evaluates");
  assert.equal(
    evalBodies[0]._omnigent_elicitation_id,
    evalBodies[1]._omnigent_elicitation_id,
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_transient_budget_refreshes_after_park(tmp_path: Path) -> None:
    """A transport blip AFTER a long-poll re-attach is retried, not failed closed.

    Regression guard for the stale transient-budget bug: the entry budget is set
    once at function start. A real human-approval park re-attaches every
    per-attempt timeout, advancing the clock well past that entry budget. Unless
    the re-attach branch refreshes the budget (as the ASK branch does), a genuine
    transport blip during the human's deliberation would compare against an
    already-expired deadline and fail CLOSED with zero retries. Here: park
    (THROW_ABORT) then a transport error (THROW) then ALLOW; with the refresh the
    blip is retried and the tool proceeds (3 evaluates), without it the blip would
    fail closed immediately (2 evaluates, blocked).
    """
    body = r"""
(async () => {
  global.AbortController = class {
    constructor() {
      let aborted = false;
      const signal = {};
      Object.defineProperty(signal, "aborted", { get() { return aborted; } });
      signal._abort = () => { aborted = true; };
      this.signal = signal;
    }
    abort() { this.signal._abort(); }
  };
  responders = [
    "THROW_ABORT",
    "THROW",
    (_b) => makeJsonResponse({ result: "POLICY_ACTION_ALLOW" }),
  ];
  const verdict = await runToolCall();
  assert.ok(
    !verdict || verdict.block !== true,
    "a blip after a park must be retried, got " + JSON.stringify(verdict),
  );
  assert.equal(
    evalBodies.length,
    3,
    "expected park, retried blip, allow = 3 evaluates, got " + evalBodies.length,
  );
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


@pytest.mark.parametrize(
    ("failure", "recovery_ms"),
    [(fault, recovery) for fault in ["transport", "503"] for recovery in [60_000, 200_000]]
    + [
        ("connect-timeout", 200_000),
        ("relay-connect-timeout", 200_000),
        ("held-then-outage", 260_000),
        # Slow gateway errors must exhaust the budget rather than look like healthy holds.
        ("slow-504", 240_000),
    ],
)
def test_policy_transport_error_fails_closed(
    tmp_path: Path, failure: str, recovery_ms: int
) -> None:
    # The generated config must carry the shared outage budget through the JavaScript helper.
    from omnigent.harnesses.pi_native.bridge import write_extension_files

    extension, _ = write_extension_files(
        tmp_path,
        session_id="session-1",
        server_url="http://omnigent.test",
        conversation_url="http://omnigent.test/c/session-1",
    )
    body = (
        "const failure = "
        + json.dumps(failure)
        + "; const recoveryMs = "
        + str(recovery_ms)
        + r""";
(async () => {
  const started = fakeNow;
  let held = false;
  let heldEndedAt = null;
  const attemptStarts = [];
  const failUntilRecovery = () => {
    attemptStarts.push(fakeNow);
    if (failure === "held-then-outage" && !held) {
      if (attemptStarts.length === 1) return makeJsonResponse({}, 503);
      held = true;
      fakeNow += 200000;
      heldEndedAt = fakeNow;
      throw new TypeError("fetch failed", {cause: {code: "UND_ERR_SOCKET"}});
    }
    if (fakeNow - started >= recoveryMs) {
      return makeJsonResponse({result: "POLICY_ACTION_DENY", reason: "server decision"});
    }
    if (failure === "slow-504") {
      fakeNow += 20000;
      return makeJsonResponse({}, 504);
    }
    if (failure.includes("connect-timeout")) {
      fakeNow += 10000;
      if (failure === "relay-connect-timeout") return makeJsonResponse({}, 502);
      throw new TypeError("fetch failed", {cause: {code: "UND_ERR_CONNECT_TIMEOUT"}});
    }
    if (failure === "transport") throw new Error("ECONNREFUSED");
    return makeJsonResponse({}, 503);
  };
  responders = new Array(64).fill(failUntilRecovery);
  const verdict = await runToolCall();
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  if (recoveryMs < 180000 || failure === "held-then-outage") {
    assert.equal(verdict.reason, "server decision");
    assert.ok(fakeNow - started >= recoveryMs);
  } else {
    assert.match(verdict.reason, /failing closed/);
    assert.ok(fakeNow - started >= 170000 && fakeNow - started <= 200000);
  }
  if (failure === "slow-504") {
    assert.ok(fakeNow - started <= 180000, "the first slow failure must spend the budget");
    assert.deepEqual(attemptStarts.slice(0, 3), [
      attemptStarts[0], attemptStarts[0] + 21000, attemptStarts[0] + 43000,
    ]);
  }
  if (failure === "held-then-outage") {
    assert.equal(attemptStarts[2], heldEndedAt, "a genuine held cut reattaches immediately");
  }
  assert.equal(new Set(evalBodies.map(body => body._omnigent_elicitation_id)).size, 1);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_policy_node_script(extension, tmp_path, body)


@pytest.mark.parametrize("status", [403, 404, 405, 503])
def test_policy_http_error_fails_closed(tmp_path: Path, status: int) -> None:
    """HTTP errors block tools; only transient server errors are retried."""
    body = (
        "const status = "
        + str(status)
        + r""";
(async () => {
  responders = new Array(64).fill((_b) => makeJsonResponse({}, status));
  const verdict = await runToolCall();
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  assert.match(verdict.reason, /failing closed/);
  assert.ok(status >= 500 ? evalBodies.length >= 2 : evalBodies.length === 1,
    "unexpected attempt count: " + evalBodies.length);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_4xx_fails_closed(tmp_path: Path) -> None:
    """A 4xx response fails CLOSED immediately (no retry).

    A 4xx is a final error (a bad request won't succeed on retry), so the gate
    has no usable verdict and PHASE_TOOL_CALL must block rather than proceed.
    Unlike a 5xx it is not charged against the transient budget, so it fails
    closed on the first response.
    """
    body = r"""
(async () => {
  responders = [(_b) => makeJsonResponse({}, 400)];
  const verdict = await runToolCall();
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  assert.match(verdict.reason, /failing closed/);
  // A 4xx is final, not transient: one POST, no retries.
  assert.equal(evalBodies.length, 1, "4xx must not retry, got " + evalBodies.length);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


@pytest.mark.parametrize("response_body", ["not json", "{}", '{"result":"unknown"}'])
def test_policy_malformed_body_fails_closed(tmp_path: Path, response_body: str) -> None:
    """A 200 response with an unparseable body fails CLOSED.

    A malformed JSON body yields no verdict and is not retryable, so an
    unevaluable PHASE_TOOL_CALL blocks rather than proceeds.
    """
    # Only an explicit allow verdict can release a tool; malformed objects must block.
    body = (
        "const responseBody = "
        + json.dumps(response_body)
        + ";"
        + r"""
(async () => {
  responders = [
    (_b) => ({ ok: true, status: 200, text: async () => responseBody }),
  ];
  const verdict = await runToolCall();
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  assert.match(verdict.reason, /failing closed/);
  assert.equal(evalBodies.length, 1, "malformed body must not retry, got " + evalBodies.length);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_raw_ask_never_collapses_fails_closed(tmp_path: Path) -> None:
    """A raw ASK that never collapses fails CLOSED after the round cap (finding #2).

    A read-only caller's gate can return ASK without parking server-side. The
    extension re-evaluates (re-attaching the same id), but a raw ASK that NEVER
    collapses to a hard verdict must not ride the 24h park ceiling and then
    proceed — after _MAX_RAW_ASK_ROUNDS it denies, mirroring the Python native
    hook's stray-ASK-closed behavior.
    """
    body = r"""
(async () => {
  // Always ASK — it never collapses to ALLOW/DENY.
  const askForever = (_b) =>
    makeJsonResponse({ result: "POLICY_ACTION_ASK", reason: "approve?" });
  responders = new Array(256).fill(askForever);
  const verdict = await runToolCall();
  // Fail closed → a block verdict, NOT a proceed (the old 24h-hang-then-allow).
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  assert.match(verdict.reason, /failing closed/);
  // It re-attached several rounds before giving up, but is bounded (not 24h /
  // unbounded). All POSTs reuse the SAME elicitation id.
  assert.ok(evalBodies.length >= 2, "expected re-evaluation, got " + evalBodies.length);
  assert.ok(evalBodies.length <= 50, "raw ASK rounds must be capped, got " + evalBodies.length);
  const ids = new Set(evalBodies.map((b) => b._omnigent_elicitation_id));
  assert.equal(ids.size, 1, "all raw-ASK rounds must reuse one elicitation id");
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_policy_fast_error_racing_abort_is_bounded_fails_closed(
    tmp_path: Path,
) -> None:
    """A genuine error racing the abort timer is bounded, not infinite (finding #3).

    Once the per-attempt abort timer has fired, controller.signal.aborted reads
    true even for a real connect reset that raced it. The old code re-attached
    on ``aborted`` alone, so such an error retried unboundedly toward the 24h
    ceiling. The fix disambiguates by elapsed wall-time: a fast-failing error
    (well under the per-attempt timeout) is a genuine transport error charged
    against the short transient budget — so a persistent one fails CLOSED
    instead of looping forever.

    THROW_FAST_ABORT flips ``aborted`` true (as if the timer had fired) but
    throws IMMEDIATELY (no clock advance), modelling the race.
    """
    body = r"""
(async () => {
  // Fake AbortController whose signal can be flipped aborted=true.
  global.AbortController = class {
    constructor() {
      let aborted = false;
      const signal = {};
      Object.defineProperty(signal, "aborted", { get() { return aborted; } });
      signal._abort = () => { aborted = true; };
      this.signal = signal;
    }
    abort() { this.signal._abort(); }
  };
  // Every attempt: flip aborted=true (timer "fired") but throw immediately with
  // NO clock advance — a genuine reset racing the abort timer. The extension
  // must charge these against the transient budget (elapsed ~= 0 << per-attempt
  // timeout) and ultimately fail CLOSED, not re-attach forever.
  let calls = 0;
  responders = new Array(512).fill(null).map(() => (_b) => {
    throw new Error("__USE_FAST_ABORT__");
  });
  // Override fetch's THROW path is awkward; instead simulate via a responder
  // that flips the (current) controller's signal then throws. The controller is
  // recreated each attempt, so reach it through the request signal.
  global.fetch = async (url, request) => {
    const parsed = JSON.parse(request.body);
    if (typeof url === "string" && url.includes("/policies/evaluate")) {
      evalBodies.push(parsed);
      calls += 1;
      if (request && request.signal && typeof request.signal._abort === "function") {
        request.signal._abort(); // timer "fired" — aborted=true
      }
      const err = new Error("ECONNRESET racing abort");
      err.name = "AbortError";
      throw err; // immediate: elapsed ~= 0, NOT a real long-poll
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  const verdict = await runToolCall();
  // Bounded by the transient budget → fail CLOSED, not an infinite re-attach.
  assert.equal(verdict && verdict.block, true, JSON.stringify(verdict));
  assert.match(verdict.reason, /failing closed/);
  // Retried a few times (transient budget) but nowhere near unbounded.
  assert.ok(evalBodies.length >= 2, "expected transient retries, got " + evalBodies.length);
  assert.ok(evalBodies.length < 200, "must be bounded, got " + evalBodies.length);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_policy_node_script(_extension_path(), tmp_path, body)


def test_outbound_requests_reread_refreshed_bearer(tmp_path: Path) -> None:
    """Each outbound POST re-reads ``authHeaders``, picking up the runner's re-mint.

    The bearer baked into ``config.json`` at launch dies with the ~1h
    Databricks OAuth lifetime. The runner re-mints it into the config each
    turn; the extension must read the bearer fresh per request (not the
    launch snapshot it closed over at startup) so its POSTs stay
    authenticated mid-session instead of failing closed. Drives two
    ``message_end`` flushes with a config rewrite between them and asserts the
    second POST carries the new bearer.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");

const extensionPath = process.argv[1];
const configPath = path.join(require("os").tmpdir(), `pi-reauth-${process.pid}.json`);
function writeConfig(bearer) {
  fs.writeFileSync(
    configPath,
    JSON.stringify({
      serverUrl: "http://omnigent.test",
      sessionId: "session-1",
      authHeaders: { authorization: bearer },
    }),
  );
}
writeConfig("Bearer stale");
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const sentAuth = [];
global.fetch = async (_url, request) => {
  sentAuth.push(request.headers.authorization);
  return { ok: true };
};
global.setInterval = () => ({ fakeInterval: true });

const handlers = {};
const pi = { registerCommand() {}, on(name, handler) { handlers[name] = handler; } };
require(extensionPath)(pi);
const ctx = { ui: { setTitle() {}, setStatus() {}, notify() {} } };

function usage(id) {
  return {
    message: {
      id,
      role: "assistant",
      model: "databricks-claude-sonnet-4-6",
      usage: { input: 10, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 11 },
    },
  };
}

(async () => {
  await handlers.message_end(usage("m1"), ctx);
  // The runner re-mints the bearer into config.json mid-session.
  writeConfig("Bearer fresh");
  await handlers.message_end(usage("m2"), ctx);

  // First POST used the launch token; the second re-read the rewritten config
  // and carried the fresh bearer — not the stale one closed over at startup.
  assert.deepEqual(sentAuth, ["Bearer stale", "Bearer fresh"], JSON.stringify(sentAuth));
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    _run_extension_script(node, _extension_path(), script)


# Shared Node preamble for the model-switch tests: loads the extension with a
# mocked ``pi`` that records ``setModel`` calls and drives the real inbox
# poller through a temp inbox directory (so an inbox ``model_change`` payload
# exercises the same path the runner uses).
_MODEL_SWITCH_HARNESS = r"""
const assert = require("assert").strict;
const fs = require("fs");
const os = require("os");
const path = require("path");

const extensionPath = process.argv[1];
const inboxDir = fs.mkdtempSync(path.join(os.tmpdir(), "pi-model-inbox-"));
const configPath = path.join(inboxDir, "config.json");
fs.writeFileSync(
  configPath,
  JSON.stringify({ serverUrl: "http://omnigent.test", sessionId: "session-1", inboxDir }),
);
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

const posted = [];
global.fetch = async (_url, request) => {
  posted.push(JSON.parse(request.body));
  return { ok: true };
};

const setModelCalls = [];
// The catalog Pi's modelRegistry exposes; setModel returns false for a model
// with no configured API key (mirrors Pi's real contract).
const catalog = [
  { provider: "omnigent", id: "databricks-claude-sonnet-4-6", name: "Sonnet", hasKey: true },
  { provider: "omnigent", id: "databricks-claude-opus-4-1", name: "Opus", hasKey: true },
  { provider: "omnigent", id: "no-key-model", name: "NoKey", hasKey: false },
];
const pi = {
  registerCommand() {},
  on(name, handler) { (pi.__handlers = pi.__handlers || {})[name] = handler; },
  sendUserMessage() {},
  async setModel(model) {
    setModelCalls.push(model);
    return !!(model && model.hasKey);
  },
};

require(extensionPath)(pi);
const handlers = pi.__handlers;

const ctx = {
  isIdle: () => true,
  ui: { setTitle() {}, setStatus() {}, notify() {} },
  // ``model`` is the model Pi launched with (used for the startup
  // external_model_change). ``getAvailable`` returns only auth-configured
  // models (what the picker should show); ``getAll`` is Pi's full built-in
  // catalog (the fallback for older Pi).
  model: { provider: "omnigent", id: "databricks-claude-sonnet-4-6", name: "Sonnet" },
  modelRegistry: {
    getAll: () => catalog,
    getAvailable: () => catalog.filter((m) => m.hasKey),
    find: (provider, id) => catalog.find((m) => m.provider === provider && m.id === id),
  },
};

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

// Drop a model_change payload into the inbox and wait for the poller to consume it.
async function deliverModelChange(model) {
  const suffix = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const file = path.join(inboxDir, `000-model-${suffix}.json`);
  fs.writeFileSync(file, JSON.stringify({ id: path.basename(file), type: "model_change", model }));
  const deadline = Date.now() + 3000;
  while (fs.existsSync(file)) {
    if (Date.now() > deadline) throw new Error("model_change file was not consumed");
    await sleep(20);
  }
  // The poller invokes handleModelChange (async, discarded) then unlinks; give
  // the microtask/awaits a beat to settle.
  await sleep(20);
}

function errorItems() {
  return posted.filter(
    (e) =>
      e.type === "external_conversation_item" &&
      e.data && e.data.item_data && e.data.item_data.code === "pi_model_change_failed",
  );
}

function finish() {
  if (pi.__omnigentInboxPoller) clearInterval(pi.__omnigentInboxPoller);
  try { fs.rmSync(inboxDir, { recursive: true, force: true }); } catch (_err) {}
}
"""


def test_inbox_model_change_applies_via_set_model(tmp_path: Path) -> None:
    """A web-picked ``model_change`` inbox payload calls Pi's ``setModel``.

    The runner queues the payload after the Omnigent server persisted the
    override; the extension must resolve the id against ``ctx.modelRegistry``
    and apply it live via ``pi.setModel`` — with no error item posted.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  await handlers.session_start({}, ctx); // starts the inbox poller
  delete ctx.modelRegistry.find;
  await deliverModelChange("omnigent/databricks-claude-opus-4-1");

  assert.equal(setModelCalls.length, 1, JSON.stringify(setModelCalls));
  assert.equal(setModelCalls[0].id, "databricks-claude-opus-4-1");
  // Success posts no error item (the model_select mirror handles the web pill).
  assert.equal(errorItems().length, 0, JSON.stringify(posted));
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_inbox_model_change_unknown_model_posts_error(tmp_path: Path) -> None:
    """An unresolvable model id posts a visible error item and never calls setModel."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  await handlers.session_start({}, ctx);
  await deliverModelChange("model-that-does-not-exist");

  assert.equal(setModelCalls.length, 0, JSON.stringify(setModelCalls));
  const errs = errorItems();
  assert.equal(errs.length, 1, JSON.stringify(posted));
  assert.match(errs[0].data.item_data.message, /not available/);
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


@pytest.mark.parametrize("next_change", [None, "effort", "model"])
def test_input_waits_for_inbox_model_change_to_settle(
    tmp_path: Path, next_change: str | None
) -> None:
    """A routed web turn runs on the routed model, not the old one.

    The executor queues ``model_change`` then ``user_message``; the poller
    fires the switch without awaiting it, and Pi's ``setModel`` only commits
    after an async auth check. The ``input`` handler must hold the message's
    turn until that switch settles.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + f"const nextChange = {json.dumps(next_change)};\n"
        + r"""
(async () => {
  let committed = null;
  let thinking = "off";
  pi.setThinkingLevel = async (level) => {
    await sleep(20);
    thinking = committed ? level : "off";
  };
  pi.setModel = async (model) => {
    setModelCalls.push(model);
    await sleep(150); // Pi's checkAuth before agent.state.model is set
    committed = model.id;
    thinking = "off"; // Pi may restore the target model's own default.
    return true;
  };
  await handlers.session_start({}, ctx);
  const file = path.join(inboxDir, "000-model.json");
  fs.writeFileSync(
    file,
    JSON.stringify({
      id: "m1", type: "model_change",
      model: "databricks-claude-opus-4-1", thinkingLevel: "medium",
    }),
  );
  if (nextChange) {
    fs.writeFileSync(path.join(inboxDir, "001-settings.json"), JSON.stringify(
      nextChange === "effort"
        ? {id: "e2", type: "thinking_level_change", thinkingLevel: "high"}
        : {id: "m2", type: "model_change",
           model: "databricks-claude-sonnet-4-6", thinkingLevel: "low"}
    ));
  }
  while (fs.existsSync(file)) await sleep(10);
  assert.equal(committed, null); // still in flight
  await handlers.input({ text: "routed turn", source: "extension" }, ctx);
  assert.equal(committed, nextChange === "model"
    ? "databricks-claude-sonnet-4-6" : "databricks-claude-opus-4-1");
  assert.equal(thinking,
    nextChange === "model" ? "low" : nextChange === "effort" ? "high" : "medium");
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_tui_prompt_routes_once_via_route_turn(tmp_path: Path) -> None:
    """A prompt typed in the Pi TUI asks route-turn once and applies the pick.

    Web messages (``source: "extension"``) were routed server-side and must
    not be routed again; slash commands are not prompts; and once the server
    answered, later prompts skip the round trip.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  const routeCalls = [];
  global.fetch = async (url, request) => {
    const body = JSON.parse(request.body);
    if (url.endsWith("/hooks/route-turn")) {
      routeCalls.push({ url, body });
      return {
        ok: true,
        json: async () => ({
          action: "route",
          model: "omnigent/databricks-claude-opus-4-1",
          terminal: false,
        }),
      };
    }
    posted.push(body);
    return { ok: true };
  };
  await handlers.session_start({}, ctx);
  await handlers.input({ text: "from the web", source: "extension" }, ctx);
  await handlers.input({ text: "/model", source: "interactive" }, ctx);
  assert.equal(routeCalls.length, 0);

  await handlers.input({ text: "fix the bug", source: "interactive" }, ctx);
  assert.equal(routeCalls.length, 1);
  assert.equal(
    routeCalls[0].url,
    "http://omnigent.test/v1/sessions/session-1/hooks/route-turn",
  );
  assert.deepEqual(routeCalls[0].body, {
    harness: "pi-native",
    prompt: "fix the bug",
    model: "omnigent/databricks-claude-sonnet-4-6",
  });
  assert.deepEqual(setModelCalls.map((m) => m.id), ["databricks-claude-opus-4-1"]);

  await handlers.input({ text: "next prompt", source: "interactive" }, ctx);
  assert.equal(routeCalls.length, 1);
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_tui_prompt_route_turn_failure_fails_open(tmp_path: Path) -> None:
    """An unreachable route-turn leaves the model alone and is not retried."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  let routeCalls = 0;
  global.fetch = async (url, request) => {
    if (url.endsWith("/hooks/route-turn")) {
      routeCalls += 1;
      throw new Error("ECONNREFUSED");
    }
    posted.push(JSON.parse(request.body));
    return { ok: true };
  };
  await handlers.session_start({}, ctx);
  await handlers.input({ text: "one", source: "interactive" }, ctx);
  await handlers.input({ text: "two", source: "interactive" }, ctx);
  assert.equal(routeCalls, 1);
  assert.equal(setModelCalls.length, 0);
  // The user's prompt is still mirrored to Omnigent.
  assert.ok(
    posted.some(
      (e) => e.type === "external_conversation_item" && e.data.item_data.role === "user",
    ),
  );
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_tui_prompt_is_mirrored_before_route_turn_settles(tmp_path: Path) -> None:
    """Chat shows the prompt while turn routing is still in flight or hung."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  let routeCalls = 0;
  global.fetch = async (url, request) => {
    if (url.endsWith("/hooks/route-turn")) {
      routeCalls += 1;
      return new Promise(() => {});
    }
    posted.push(JSON.parse(request.body));
    return { ok: true };
  };
  await handlers.session_start({}, ctx);
  const pending = handlers.input({ text: "one", source: "interactive" }, ctx);
  await new Promise(setImmediate);
  assert.equal(routeCalls, 1);
  const users = posted.filter(
    (e) => e.type === "external_conversation_item" && e.data.item_data.role === "user",
  );
  assert.equal(users.length, 1, "the prompt must be mirrored before routing settles");
  assert.deepEqual(users[0].data.item_data.content, [{ type: "input_text", text: "one" }]);
  void pending;
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_bound_models_use_literal_ids_and_only_managed_providers() -> None:
    """A raw gateway selection cannot switch to an ambient vendor provider."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")
    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  process.env.OMNIGENT_PI_INFERENCE_BOUND = "1";
  catalog.unshift({ provider: "anthropic", id: "databricks-claude-opus-4-1", hasKey: true });
  catalog.push({ provider: "omnigent", id: "foo", hasKey: true });
  catalog.push({ provider: "omnigent-completions", id: "omnigent/foo", hasKey: true });
  await handlers.session_start({}, ctx);
  await deliverModelChange("databricks-claude-opus-4-1");
  await deliverModelChange("omnigent/foo");
  assert.deepEqual(setModelCalls.map((model) => [model.provider, model.id]), [
    ["omnigent", "databricks-claude-opus-4-1"],
    ["omnigent-completions", "omnigent/foo"],
  ]);
  const options = posted.find((event) => event.type === "external_model_options").data.models;
  assert.deepEqual(options.map((model) => model.id), [
    "databricks-claude-sonnet-4-6", "databricks-claude-opus-4-1", "foo", "omnigent/foo",
  ]);
  await handlers.model_select({ source: "set", model: setModelCalls[1] }, ctx);
  const changes = posted.filter((event) => event.type === "external_model_change");
  assert.equal(changes[0].data.model, "databricks-claude-sonnet-4-6");
  assert.equal(changes[1].data.model, "omnigent/foo");
  await deliverModelChange("anthropic/databricks-claude-opus-4-1");
  assert.equal(setModelCalls.length, 2);
  assert.equal(errorItems().length, 1);
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_model_select_mirrors_to_external_model_change(tmp_path: Path) -> None:
    """A user ``/model`` pick inside Pi posts ``external_model_change`` (two-way sync).

    Pi fires ``model_select`` for both in-TUI switches and startup restores.
    A ``set`` / ``cycle`` source must mirror back to Omnigent; a ``restore``
    (Pi re-applying the saved model at startup) must NOT.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  await handlers.session_start({}, ctx);
  assert.equal(typeof handlers.model_select, "function");

  // session_start itself mirrors the launch model (ctx.model) so the pill
  // resolves from the start; ignore that when checking the user switch.
  const startupChanges = posted.filter((e) => e.type === "external_model_change");
  assert.equal(startupChanges.length, 1, JSON.stringify(posted));
  assert.equal(startupChanges[0].data.model, "omnigent/databricks-claude-sonnet-4-6");

  // A genuine user switch mirrors back.
  await handlers.model_select(
    { source: "set", model: { provider: "omnigent", id: "databricks-claude-opus-4-1" } },
    ctx,
  );
  // A startup restore must be ignored (could clobber a pending web override).
  await handlers.model_select(
    { source: "restore", model: { provider: "omnigent", id: "databricks-claude-sonnet-4-6" } },
    ctx,
  );

  const changes = posted.filter((e) => e.type === "external_model_change");
  // Two total: the startup mirror + the one user switch (restore ignored).
  assert.equal(changes.length, 2, JSON.stringify(posted));
  assert.equal(changes[1].data.model, "omnigent/databricks-claude-opus-4-1");
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_session_start_posts_model_options_from_registry(tmp_path: Path) -> None:
    """
    On ``session_start`` the extension posts Pi's auth-configured model catalog.

    The Web UI picker is populated from ``external_model_options``. The
    extension prefers ``ctx.modelRegistry.getAvailable()`` — only models with
    configured auth — over ``getAll()`` (Pi's entire built-in catalog), so the
    picker shows only models the user can actually switch to (scoped to the
    provider(s) they are logged into), not hundreds of credential-less models.
    It also posts ``external_model_change`` for the launch model (``ctx.model``)
    so the composer pill resolves from the start.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  await handlers.session_start({}, ctx);

  const opts = posted.filter((e) => e.type === "external_model_options");
  assert.equal(opts.length, 1, JSON.stringify(posted));
  const models = opts[0].data.models;
  // getAvailable() filters out ``no-key-model`` (no configured auth).
  assert.deepEqual(
    models.map((m) => m.id),
    [
      "omnigent/databricks-claude-sonnet-4-6",
      "omnigent/databricks-claude-opus-4-1",
    ],
    JSON.stringify(models),
  );
  // Display name falls back to the model's ``name``.
  assert.equal(models[0].displayName, "Sonnet");

  // The launch model is mirrored so the pill/active-row resolve immediately.
  const changes = posted.filter((e) => e.type === "external_model_change");
  assert.equal(changes.length, 1, JSON.stringify(posted));
  assert.equal(changes[0].data.model, "omnigent/databricks-claude-sonnet-4-6");
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_session_start_scoped_models_curate_model_options(tmp_path: Path) -> None:
    """
    A session with a resolved model scope posts THAT scope, not the registry.

    Pi resolves ``--models`` / settings ``enabledModels`` into
    ``ctx.scopedModels`` — the exact set its own Ctrl+P picker cycles. When
    the scope is non-empty the extension must post it as the picker catalog
    (keeping the launch model listed even when the scope excludes it) instead
    of dumping ``registry.getAvailable()`` — the union of every logged-in
    provider's full catalog. An empty scope still falls back to the registry.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  // Scope excludes the launch model: the posted catalog is the launch model
  // plus the scope, and the registry is never consulted (it throws if read).
  const throwingRegistry = {
    getAvailable: () => { throw new Error("scoped session must not list the registry"); },
    getAll: () => { throw new Error("scoped session must not list the registry"); },
  };
  const scopedCtx = {
    ...ctx,
    scopedModels: [
      { model: { provider: "omnigent", id: "databricks-claude-opus-4-1", name: "Opus" } },
    ],
    modelRegistry: throwingRegistry,
  };
  await handlers.session_start({}, scopedCtx);
  let opts = posted.filter((e) => e.type === "external_model_options");
  assert.equal(opts.length, 1, JSON.stringify(posted));
  assert.deepEqual(
    opts[0].data.models.map((m) => m.id),
    [
      "omnigent/databricks-claude-sonnet-4-6",
      "omnigent/databricks-claude-opus-4-1",
    ],
    JSON.stringify(opts[0].data.models),
  );
  assert.equal(opts[0].data.models[1].displayName, "Opus");

  // Scope includes the launch model: exactly the scope, no duplicate row.
  const inScopeCtx = {
    ...scopedCtx,
    scopedModels: [
      { model: { provider: "omnigent", id: "databricks-claude-sonnet-4-6", name: "Sonnet" } },
    ],
  };
  await handlers.session_start({}, inScopeCtx);
  opts = posted.filter((e) => e.type === "external_model_options");
  assert.equal(opts.length, 2, JSON.stringify(posted));
  assert.deepEqual(opts[1].data.models.map((m) => m.id), [
    "omnigent/databricks-claude-sonnet-4-6",
  ]);

  // An empty scope means "no curation": fall back to getAvailable().
  await handlers.session_start({}, { ...ctx, scopedModels: [] });
  opts = posted.filter((e) => e.type === "external_model_options");
  assert.equal(opts.length, 3, JSON.stringify(posted));
  assert.deepEqual(
    opts[2].data.models.map((m) => m.id),
    [
      "omnigent/databricks-claude-sonnet-4-6",
      "omnigent/databricks-claude-opus-4-1",
    ],
  );
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_models_without_provider_keep_bare_id_behavior(tmp_path: Path) -> None:
    """Older Pi model objects without ``provider`` still populate and mirror."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  const legacyCatalog = catalog.map(({ provider: _provider, ...model }) => model);
  const legacyCtx = {
    ...ctx,
    model: { id: "databricks-claude-sonnet-4-6", name: "Sonnet" },
    modelRegistry: {
      getAll: () => legacyCatalog,
      getAvailable: () => legacyCatalog.filter((model) => model.hasKey),
    },
  };

  await handlers.session_start({}, legacyCtx);
  const opts = posted.filter((event) => event.type === "external_model_options");
  assert.deepEqual(
    opts[0].data.models.map((model) => model.id),
    ["databricks-claude-sonnet-4-6", "databricks-claude-opus-4-1"],
  );
  assert.equal(opts[0].data.models[0].displayName, "Sonnet");

  await handlers.model_select(
    { source: "set", model: { id: "databricks-claude-opus-4-1" } },
    legacyCtx,
  );
  const changes = posted.filter((event) => event.type === "external_model_change");
  assert.deepEqual(
    changes.map((event) => event.data.model),
    ["databricks-claude-sonnet-4-6", "databricks-claude-opus-4-1"],
  );
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_session_start_empty_registry_posts_no_model_options(tmp_path: Path) -> None:
    """
    An empty / unavailable model registry posts no ``external_model_options``.

    Best-effort: when Pi exposes no registry (older Pi, or a registry that
    throws), the extension stays silent rather than posting an empty catalog —
    the server would only evict, and the picker stays hidden as before.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _MODEL_SWITCH_HARNESS
        + r"""
(async () => {
  // Registry present but empty.
  await handlers.session_start({}, { ...ctx, modelRegistry: { getAll: () => [] } });
  // No registry at all.
  await handlers.session_start({}, { ...ctx, modelRegistry: undefined });

  const opts = posted.filter((e) => e.type === "external_model_options");
  assert.equal(opts.length, 0, JSON.stringify(posted));
  finish();
})().catch((error) => {
  finish();
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


_SEND_DELIVERY_HARNESS = r"""
const assert = require("assert").strict;
const fs = require("fs");
const path = require("path");
const os = require("os");

const extensionPath = process.argv[1];
const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "pi-send-delivery-"));
const inboxDir = path.join(tmpDir, "inbox");
const configPath = path.join(tmpDir, "config.json");
fs.mkdirSync(inboxDir, { recursive: true });
fs.writeFileSync(configPath, JSON.stringify({ inboxDir }));
process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;

let pollInbox = null;
global.setInterval = (fn, _ms) => {
  pollInbox = fn;
  return { fakeInterval: true };
};

const handlers = {};
const sends = [];
const pi = {
  registerCommand() {},
  on(eventName, handler) {
    handlers[eventName] = handler;
  },
  sendUserMessage(content, options) {
    sends.push({ content, options });
  },
};

require(extensionPath)(pi);

let seq = 0;
function enqueue(content) {
  seq += 1;
  fs.writeFileSync(
    path.join(inboxDir, `00${seq}-msg.json`),
    JSON.stringify({ id: `msg-${seq}`, type: "user_message", content }),
  );
}

async function drain() {
  pollInbox();
  await new Promise((resolve) => setImmediate(resolve));
}
"""


def test_mid_turn_send_now_is_steered_into_active_turn() -> None:
    """
    A user message polled while a turn is ACTIVE must be steered.

    The Pi SDK holds ``deliverAs: "followUp"`` until the whole agent loop
    finishes, so a mid-turn web "Send now" delivered as a follow-up stays
    visibly queued in the Pi CLI while the web UI reports success. The inbox
    poller must deliver it with ``deliverAs: "steer"`` instead.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _SEND_DELIVERY_HARNESS
        + r"""
(async () => {
  // A live turn: the context reports not-idle throughout.
  await handlers.session_start({}, { isIdle: () => false, abort() {} });
  enqueue("steer me");
  await drain();
  assert.deepEqual(sends, [
    { content: "steer me", options: { deliverAs: "steer" } },
  ]);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_idle_send_stays_a_follow_up() -> None:
    """
    A user message polled while the agent is IDLE keeps follow-up delivery.

    With no active turn there is nothing to steer into; ``followUp`` starts
    the next turn immediately, preserving initiating-message behavior. Only a
    leading ``/skill:`` command also asks Pi to expand it, multi-line brief
    included; other text, slash commands included, stays literal.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _SEND_DELIVERY_HARNESS
        + r"""
(async () => {
  await handlers.session_start({}, { isIdle: () => true, abort() {} });
  const literal = [
    "start a new turn",
    "Plain text naming /skill:setup-project",
    "/compact keep it",
    "$setup-project",
  ];
  const skill = "/skill:setup-project Triage escalations.\nAsk me for the repos.";
  for (const content of [...literal, skill]) enqueue(content);
  await drain();
  assert.deepEqual(sends, [
    ...literal.map((content) => ({ content, options: { deliverAs: "followUp" } })),
    { content: skill, options: { deliverAs: "followUp", expandPromptTemplates: true } },
  ]);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_send_delivery_falls_back_to_agent_loop_state() -> None:
    """
    Without ``isIdle()`` the delivery mode follows the agent loop state.

    Older Pi SDKs expose no ``isIdle()``; the poller must then steer between
    ``agent_start`` and ``agent_end`` and fall back to follow-up delivery once
    the loop has ended -- the same fallback ``requestInterrupt`` uses.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the pi-native extension e2e test")

    script = (
        _SEND_DELIVERY_HARNESS
        + r"""
(async () => {
  // Context without isIdle(): the loop-state flag is the only signal.
  const ctx = { abort() {} };
  await handlers.session_start({}, ctx);
  await handlers.agent_start({}, ctx);
  enqueue("mid-loop");
  await drain();

  await handlers.agent_end({}, ctx);
  enqueue("after-loop");
  await drain();

  assert.deepEqual(sends, [
    { content: "mid-loop", options: { deliverAs: "steer" } },
    { content: "after-loop", options: { deliverAs: "followUp" } },
  ]);
})().catch((error) => {
  console.error(error && error.stack ? error.stack : error);
  process.exit(1);
});
"""
    )
    _run_extension_script(node, _extension_path(), script)


@pytest.mark.parametrize("outcome", ["complete", "error", "throw", "unavailable", "next-turn"])
def test_compact_retains_inbox_messages_and_reports_busy(outcome: str) -> None:
    """Pi owns buffering after delivery; an aborted turn must not release the web queue."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required")
    script = (
        _SEND_DELIVERY_HARNESS
        + "const outcome = "
        + repr(outcome)
        + ";\n"
        + r"""
const posted = [];
let releaseIdle;
const idlePosted = new Promise(resolve => { releaseIdle = resolve; });
// Enable the real event publisher for this test.
const config = JSON.parse(fs.readFileSync(configPath, "utf8"));
config.serverUrl = "http://omnigent.test";
config.sessionId = "compact-session";
fs.writeFileSync(configPath, JSON.stringify(config));
global.fetch = async (_url, request) => {
  if (request.body) {
    const event = JSON.parse(request.body);
    posted.push(event);
    if (outcome === "complete" && event.data?.status === "idle") await idlePosted;
  }
  return { ok: true };
};
require(extensionPath)(pi);
let callbacks;
const ctx = {
  isIdle: () => true,
  compact(options) {
    if (outcome === "throw") throw new Error("cannot compact");
    callbacks = options;
  },
};
if (outcome === "unavailable") delete ctx.compact;
const statuses = () => posted.filter(e => e.type === "external_session_status");
(async () => {
  await handlers.session_start({}, ctx);
  await handlers.agent_start({}, ctx);
  fs.writeFileSync(path.join(inboxDir, "000-compact.json"),
    JSON.stringify({ id: "compact", type: "compact" }));
  enqueue("first");
  enqueue("second");
  await drain();
  assert.deepEqual(sends, [], "same-poll messages must stay in the inbox");
  if (callbacks) {
    await handlers.agent_end({}, ctx);
    for (let n = 0; n < 6; n++) await drain();
    assert.deepEqual(sends, [], "waiting must not consume delivery attempts");
    assert.equal(statuses().at(-1).data.status, "running");
    assert.equal(fs.readdirSync(inboxDir).length, 2);
    if (outcome === "next-turn") {
      // Pi's terminal can start its own queued turn at compaction completion.
      await handlers.agent_start({}, ctx);
      callbacks.onComplete();
      await new Promise(resolve => setImmediate(resolve));
      assert.equal(statuses().at(-1).data.status, "running");
      const nextResponseId = statuses().at(-1).data.response_id;
      await handlers.agent_end({}, ctx);
      assert.equal(statuses().at(-1).data.response_id, nextResponseId);
    } else if (outcome === "complete") callbacks.onComplete();
    else callbacks.onError(new Error("compaction failed"));
    await new Promise(resolve => setImmediate(resolve));
  } else {
    // Failed before Pi interrupted the original turn: keep that turn busy.
    assert.equal(statuses().at(-1).data.status, "running");
    await handlers.agent_end({}, ctx);
  }
  if (outcome === "complete" || outcome === "error") {
    assert.equal(statuses().at(-1).data.status, "idle", "runner must leave the busy state");
    assert.equal(statuses().at(-1).data.turn_completed, false);
    assert.equal(statuses().at(-1).data.turn_outcome, undefined);
  } else {
    assert.equal(statuses().at(-1).data.status, "failed");
    assert.equal(statuses().at(-1).data.turn_completed, false);
  }
  if (outcome === "complete") {
    await drain();
    assert.deepEqual(sends, [], "do not start a turn before idle is published");
    releaseIdle();
    await new Promise(resolve => setImmediate(resolve));
  }
  await drain();
  await drain();
  assert.deepEqual(sends.map(s => s.content), ["first", "second"]);
  assert.deepEqual(fs.readdirSync(inboxDir), []);
  fs.rmSync(tmpDir, { recursive: true, force: true });
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    _run_extension_script(node, _extension_path(), script)


def test_native_auth_errors_are_correlated_and_redacted(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the Pi extension")
    script = (
        _usage_test_preamble()
        + "\nconst authDir = "
        + json.dumps(str(tmp_path))
        + r""";
const crypto = require("crypto");
process.env.OMNIGENT_PI_NATIVE_AUTH_DIR = authDir;
const id = crypto.createHash("sha256").update("omnigent").digest("hex").slice(0, 16);
const file = `auth-${id}.json`;
const notifications = [];
ctx.ui.notify = (message) => notifications.push(message);
const originalError = "API key auth failed for provider omnigent: " +
  `Failed to resolve API key for provider "omnigent" from shell command: node ${file}`;
(async () => {
  for (const [patch, classified] of [
    [{}, true],
    [{piPid: process.pid + 1}, false],
    [{at: Date.now() - 60_000}, false],
    [{kind: "ok"}, false],
    [{kind: "private-error"}, false],
  ]) {
    postedEvents.length = 0;
    notifications.length = 0;
    fs.writeFileSync(path.join(authDir, `${file}.result.json`), JSON.stringify({
      kind: "failed_exit", piPid: process.pid, at: Date.now(), secret: "DO-NOT-SHOW", ...patch,
    }));
    const bodies = [];
    let delivered;
    const delivery = new Promise(resolve => { delivered = resolve; });
    global.fetch = async (_url, request) => {
      const body = JSON.parse(request.body);
      postedEvents.push(body);
      if (body.data && body.data.item_type === "error") {
        bodies.push(body);
        if (bodies.length === 1) throw new Error("socket closed during token resolution");
        delivered();
      }
      return {ok: true};
    };
    await handlers.message_end({message: {
      role: "assistant", provider: "omnigent", stopReason: "error", errorMessage: originalError,
      content: [],
    }}, ctx);
    await delivery;
    await new Promise(setImmediate);
    const error = postedEvents.find(e => e.data && e.data.item_type === "error");
    assert.ok(error);
    assert.equal(bodies.length, 2);
    assert.ok(bodies[0].data.source_id);
    assert.deepEqual(bodies[0], bodies[1]);
    assert.equal(error.data.item_data.code, classified ? "pi_auth_failed_exit" : "RuntimeError");
    assert.equal(notifications.length, classified ? 1 : 0);
    if (classified) {
      assert.match(error.data.item_data.message, /exited unsuccessfully/);
      assert.match(notifications[0], /send another message/);
      assert.ok(!JSON.stringify(postedEvents).includes(file));
      assert.ok(!fs.existsSync(path.join(authDir, `${file}.result.json`)));
      postedEvents.length = 0;
      await handlers.message_end({message: {
        role: "assistant", provider: "omnigent", stopReason: "error", errorMessage: originalError,
        content: [], timestamp: Date.now(),
      }}, ctx);
      await new Promise(setImmediate);
      const nextError = postedEvents.find(e => e.data && e.data.item_type === "error");
      assert.equal(nextError.data.item_data.code, "RuntimeError");
    }
    assert.ok(!JSON.stringify(postedEvents).includes("DO-NOT-SHOW"));
  }
})().catch(error => { console.error(error); process.exit(1); });
"""
    )
    _run_extension_script(node, _extension_path(), script)
