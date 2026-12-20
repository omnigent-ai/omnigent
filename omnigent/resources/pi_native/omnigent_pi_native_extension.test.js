// Unit test for the pi-native bridge extension's interrupt / replay logic.
//
// Regression coverage for F18 (SDK_INTEGRATION_BUG_AUDIT.md): an interrupt that
// arrives while Pi is idle used to arm a 30s replay window that aborted the next
// legitimately-started turn. ExtensionContext.abort() is a silent no-op when the
// agent is idle (it does not throw), so the old requestInterrupt() armed the
// window unconditionally and replayPendingInterrupt() then killed the next turn.
//
// This test drives the real extension through its public surface: it registers
// the event handlers with a mock `pi`, and delivers interrupts through the real
// inbox poller (a temp inbox directory). No network is used (postEvent fails
// closed when config has no serverUrl).
//
// Run with: node omnigent/resources/pi_native/omnigent_pi_native_extension.test.js
//
// Manual reproduction of the original bug (for context):
//   1. Start a native Pi session linked to Omnigent and let it go idle.
//   2. Hit "stop"/interrupt while no turn is running (between turns).
//   3. Send a fresh user message within 30 seconds.
//   Before the fix: the fresh turn is aborted immediately at agent_start /
//   turn_start (and tool calls are blocked) before producing output. After the
//   fix: the idle interrupt is dropped and the fresh turn runs normally.

import fs from "fs";
import os from "os";
import path from "path";
import { fileURLToPath } from "url";
import { pathToFileURL } from "url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const EXT_PATH = path.resolve(__dirname, "omnigent_pi_native_extension.js");
const EXT_URL = pathToFileURL(EXT_PATH).href;

const harnesses = [];

// Build a fresh extension instance with its own temp inbox directory. Each call
// produces independent closure state (activeResponseId, pendingInterruptUntil,
// latestContext, ...).
async function makeHarness({ captureEvents = false, existingTools = [], appendInstructions = null } = {}) {
  const fixtureRoot = fs.mkdtempSync(path.join(os.tmpdir(), "pi-native-inbox-"));
  const inboxDir = path.join(fixtureRoot, "inbox");
  fs.mkdirSync(inboxDir);
  const configPath = path.join(fixtureRoot, "config.json");
  // A serverUrl + sessionId make postEvent attempt a real fetch; with a mock
  // global fetch that lets a test capture the posted event bodies. Without
  // them postEvent fails closed (the interrupt tests rely on that).
  const config = captureEvents
    ? { inboxDir, bridgeDir: inboxDir, serverUrl: "http://mock", sessionId: "conv_test" }
    : { inboxDir, bridgeDir: inboxDir };
  fs.writeFileSync(configPath, JSON.stringify(config));
  process.env.OMNIGENT_PI_NATIVE_CONFIG = configPath;
  const instructionsPath = path.join(fixtureRoot, "instructions.md");
  if (appendInstructions !== null) {
    fs.writeFileSync(instructionsPath, appendInstructions);
    process.env.OMNIGENT_PI_NATIVE_APPEND_INSTRUCTIONS = instructionsPath;
  } else {
    delete process.env.OMNIGENT_PI_NATIVE_APPEND_INSTRUCTIONS;
  }

  // Capture posted event bodies (status edges etc.) instead of hitting network.
  const postedEvents = [];
  if (captureEvents) {
    global.fetch = async (url, opts) => {
      try {
        if (opts && typeof opts.body === "string" && String(url).endsWith("/events")) {
          postedEvents.push(JSON.parse(opts.body));
        }
      } catch (_err) {}
      return { ok: true, status: 204, json: async () => ({}) };
    };
  }

  const handlers = {};
  const registeredTools = {};
  const pi = {
    on: (name, fn) => {
      handlers[name] = fn;
    },
    registerCommand: () => {},
    registerTool: (tool) => {
      registeredTools[tool.name] = tool;
    },
    getAllTools: () => existingTools,
    sendUserMessage: () => {},
  };

  // Fresh module-function invocation -> fresh closures. A cache-busting query
  // forces a new ESM module evaluation each time (import() caches by URL).
  const mod = await import(`${EXT_URL}?h=${harnesses.length + 1}`);
  mod.default(pi);

  const h = { pi, handlers, fixtureRoot, configPath, inboxDir, postedEvents, registeredTools };
  harnesses.push(h);
  return h;
}

function statusEdges(postedEvents) {
  return postedEvents
    .filter((e) => e && e.type === "external_session_status" && e.data)
    .map((e) => ({ status: e.data.status, responseId: e.data.response_id }));
}

// ctx mock. `idle` may be true/false (exposes isIdle()) or undefined (no isIdle
// method at all, exercising the activeResponseId fallback path).
function makeCtx({ idle } = {}) {
  const ctx = {
    abortCount: 0,
    abort() {
      this.abortCount += 1;
    },
  };
  if (idle !== undefined) ctx.isIdle = () => idle;
  return ctx;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Drop an interrupt into the inbox and wait until the poller has consumed it
// (the poller unlinks the file after invoking handleInterrupt -> requestInterrupt).
async function deliverInterrupt(h) {
  const file = path.join(h.inboxDir, `int-${Date.now()}-${Math.random().toString(36).slice(2)}.json`);
  fs.writeFileSync(file, JSON.stringify({ type: "interrupt" }));
  const deadline = Date.now() + 3000;
  while (fs.existsSync(file)) {
    if (Date.now() > deadline) throw new Error("interrupt file was not consumed by poller");
    await sleep(20);
  }
  // The poller runs requestInterrupt synchronously before unlinking, so by the
  // time the file is gone the interrupt has been processed.
}

function assert(name, cond, detail) {
  console.log(`${cond ? "PASS" : "FAIL"}  ${name}${detail ? "  -- " + detail : ""}`);
  if (!cond) process.exitCode = 1;
}

async function testIdleInterruptDoesNotPoisonNextTurn() {
  const h = await makeHarness();
  const idleCtx = makeCtx({ idle: true });
  await h.handlers.session_start({}, idleCtx);

  await deliverInterrupt(h);

  assert(
    "idle interrupt (isIdle) does not abort the idle context",
    idleCtx.abortCount === 0,
    `abortCount=${idleCtx.abortCount}`,
  );

  // A fresh, legitimate turn starts within the (old) 30s window.
  const turnCtx = makeCtx({ idle: false });
  await h.handlers.agent_start({}, turnCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);
  const toolResult = await h.handlers.tool_call(
    { toolCallId: "t1", toolName: "do_thing", input: {} },
    turnCtx,
  );

  assert(
    "fresh turn after idle interrupt is NOT aborted",
    turnCtx.abortCount === 0,
    `abortCount=${turnCtx.abortCount}`,
  );
  assert(
    "fresh turn's tool_call is NOT blocked after idle interrupt",
    !toolResult || toolResult.block !== true,
    JSON.stringify(toolResult),
  );
}

async function testIdleInterruptFallbackNoIsIdle() {
  // No isIdle() on ctx -> requestInterrupt falls back to !activeResponseId.
  // Between turns activeResponseId is null, so this must behave as idle.
  const h = await makeHarness();
  const idleCtx = makeCtx({}); // no isIdle method
  await h.handlers.session_start({}, idleCtx);

  await deliverInterrupt(h);

  assert(
    "idle interrupt (activeResponseId fallback) does not arm the window",
    idleCtx.abortCount === 0,
    `abortCount=${idleCtx.abortCount}`,
  );

  const turnCtx = makeCtx({}); // no isIdle method
  await h.handlers.agent_start({}, turnCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);
  const toolResult = await h.handlers.tool_call(
    { toolCallId: "t1", toolName: "do_thing", input: {} },
    turnCtx,
  );

  assert(
    "fresh turn after fallback idle interrupt is NOT aborted",
    turnCtx.abortCount === 0,
    `abortCount=${turnCtx.abortCount}`,
  );
  assert(
    "fresh turn's tool_call is NOT blocked (fallback)",
    !toolResult || toolResult.block !== true,
    JSON.stringify(toolResult),
  );
}

async function testMidTurnInterruptStillAborts() {
  // Regression guard: a genuine mid-turn interrupt must still abort and replay.
  const h = await makeHarness();
  const turnCtx = makeCtx({ idle: false });
  await h.handlers.session_start({}, turnCtx); // starts the inbox poller
  await h.handlers.agent_start({}, turnCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);

  await deliverInterrupt(h);

  assert(
    "mid-turn interrupt aborts the live turn",
    turnCtx.abortCount >= 1,
    `abortCount=${turnCtx.abortCount}`,
  );

  // Replay must keep aborting within the window and block in-flight tool calls.
  const toolResult = await h.handlers.tool_call(
    { toolCallId: "t1", toolName: "do_thing", input: {} },
    turnCtx,
  );
  assert(
    "mid-turn interrupt blocks subsequent tool_call (replay)",
    !!toolResult && toolResult.block === true,
    JSON.stringify(toolResult),
  );
}

async function testAgentLoopInterruptFallbackNoIsIdleBeforeTurnStart() {
  // No isIdle(), and an interrupt lands after agent_start but before
  // turn_start. Older SDKs without isIdle() still need to treat this as part of
  // the live agent loop, not as an idle interrupt to drop.
  const h = await makeHarness();
  const turnCtx = makeCtx({}); // no isIdle method
  await h.handlers.session_start({}, turnCtx); // starts the inbox poller
  await h.handlers.agent_start({}, turnCtx);

  await deliverInterrupt(h);

  assert(
    "agent-loop interrupt aborts before turn_start (active loop fallback)",
    turnCtx.abortCount >= 1,
    `abortCount=${turnCtx.abortCount}`,
  );

  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);
  const toolResult = await h.handlers.tool_call(
    { toolCallId: "t1", toolName: "do_thing", input: {} },
    turnCtx,
  );
  assert(
    "agent-loop interrupt before turn_start replays to block tool_call",
    !!toolResult && toolResult.block === true,
    JSON.stringify(toolResult),
  );
}

async function testMidTurnInterruptFallbackNoIsIdle() {
  // No isIdle() but an agent loop is active -> must still arm.
  const h = await makeHarness();
  const turnCtx = makeCtx({}); // no isIdle method
  await h.handlers.session_start({}, turnCtx); // starts the inbox poller
  await h.handlers.agent_start({}, turnCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);

  await deliverInterrupt(h);

  assert(
    "mid-turn interrupt aborts (activeResponseId fallback)",
    turnCtx.abortCount >= 1,
    `abortCount=${turnCtx.abortCount}`,
  );
}

async function testAgentStartClearsStaleWindow() {
  // Belt-and-suspenders: even if a window is armed during a live turn, a brand
  // new agent loop must start clean and not abort its first tool call.
  const h = await makeHarness();
  const turnCtx = makeCtx({ idle: false });
  await h.handlers.session_start({}, turnCtx); // starts the inbox poller
  await h.handlers.agent_start({}, turnCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, turnCtx);
  await deliverInterrupt(h);
  assert(
    "window armed during live turn (precondition)",
    turnCtx.abortCount >= 1,
    `abortCount=${turnCtx.abortCount}`,
  );

  // A new agent loop begins (e.g. the user's next message) within 30s.
  const nextCtx = makeCtx({ idle: false });
  await h.handlers.agent_start({}, nextCtx);
  await h.handlers.turn_start({ turnIndex: 1 }, nextCtx);
  const toolResult = await h.handlers.tool_call(
    { toolCallId: "t2", toolName: "do_thing", input: {} },
    nextCtx,
  );

  assert(
    "new agent loop clears stale window (no abort)",
    nextCtx.abortCount === 0,
    `abortCount=${nextCtx.abortCount}`,
  );
  assert(
    "new agent loop's tool_call is NOT blocked",
    !toolResult || toolResult.block !== true,
    JSON.stringify(toolResult),
  );
}

async function testTaskPlanPublishesTodos() {
  const h = await makeHarness({ captureEvents: true });
  await h.handlers.session_start({}, {});
  const tool = h.registeredTools.manage_todo_list;
  assert("registers manage_todo_list", !!tool);
  assert(
    "requires a task plan before multi-step work",
    tool.promptGuidelines.some((guideline) =>
      guideline.includes(
        "must call manage_todo_list before using other tools",
      ),
    ),
  );

  const result = await tool.execute("todo-1", {
    operation: "write",
    todoList: [
      {
        id: 1,
        title: "Trace rendering",
        description: "Tracing the shared event path",
        status: "in-progress",
      },
      {
        id: 2,
        title: "Run checks",
        description: "Run focused checks",
        status: "not-started",
      },
    ],
  });
  const event = h.postedEvents.find(
    (item) => item.type === "external_session_todos",
  );
  assert(
    "manage_todo_list publishes the shared todo event",
    JSON.stringify(event && event.data.todos) ===
      JSON.stringify([
        {
          content: "Trace rendering",
          status: "in_progress",
          activeForm: "Tracing the shared event path",
        },
        {
          content: "Run checks",
          status: "pending",
          activeForm: "Run focused checks",
        },
      ]),
    JSON.stringify(event),
  );
  assert(
    "manage_todo_list persists its current list in tool details",
    result.details.todos.length === 2 &&
      result.details.todos[0].status === "in-progress",
    JSON.stringify(result),
  );

  const restored = await makeHarness({ captureEvents: true });
  await restored.handlers.session_start(
    {},
    {
      sessionManager: {
        getBranch: () => [
          {
            type: "message",
            message: {
              role: "toolResult",
              toolName: "manage_todo_list",
              details: { todos: result.details.todos },
            },
          },
        ],
      },
    },
  );
  const restoredEvent = restored.postedEvents.find(
    (item) => item.type === "external_session_todos",
  );
  assert(
    "session_start restores and republishes the latest task plan",
    restoredEvent && restoredEvent.data.todos.length === 2,
    JSON.stringify(restoredEvent),
  );
}

async function testExistingTaskToolIsMirroredWithoutConflict() {
  const h = await makeHarness({
    captureEvents: true,
    existingTools: [{ name: "manage_todo_list" }],
  });
  await h.handlers.session_start({}, {});
  assert(
    "reuses an existing manage_todo_list tool",
    !h.registeredTools.manage_todo_list,
  );

  await h.handlers.tool_result(
    {
      toolCallId: "external-todo-1",
      toolName: "manage_todo_list",
      details: {
        todos: [
          {
            id: 1,
            title: "Use the shared tool",
            description: "Using the shared task tool",
            status: "in-progress",
          },
        ],
      },
    },
    {},
  );
  const event = h.postedEvents.find(
    (item) => item.type === "external_session_todos",
  );
  assert(
    "mirrors an existing task tool into the shared todo event",
    event && event.data.todos[0].content === "Use the shared tool",
    JSON.stringify(event),
  );
}

// The web store only clears its local "streaming" flag when a turn's `idle`
// status edge carries the same response_id as the `running` edge that opened
// it. A fresh id per edge left the composer stuck queueing until a tab switch
// reset the store. Assert agent_start/agent_end share one id.
async function testRunningIdleShareResponseId() {
  const h = await makeHarness({ captureEvents: true });
  const ctx = makeCtx({ idle: false });

  await h.handlers.agent_start({}, ctx);
  await h.handlers.message_end({
    message: { role: "assistant", stopReason: "stop", content: [] },
  }, ctx);
  await h.handlers.agent_end({ messages: [] }, ctx);

  const edges = statusEdges(h.postedEvents);
  const running = edges.find((e) => e.status === "running");
  const idle = edges.find((e) => e.status === "idle");

  assert(
    "agent_start posts a running edge with a response_id",
    running !== undefined && typeof running.responseId === "string" && running.responseId.length > 0,
    JSON.stringify(running),
  );
  assert(
    "agent_end posts an idle edge with a response_id",
    idle !== undefined && typeof idle.responseId === "string" && idle.responseId.length > 0,
    JSON.stringify(idle),
  );
  assert(
    "running and idle edges share the same response_id",
    running && idle && running.responseId === idle.responseId,
    `running=${running && running.responseId} idle=${idle && idle.responseId}`,
  );

  // A second turn mints a fresh id, still paired across its own running/idle.
  await h.handlers.agent_start({}, ctx);
  await h.handlers.message_end({
    message: { role: "assistant", stopReason: "stop", content: [] },
  }, ctx);
  await h.handlers.agent_end({ messages: [] }, ctx);
  const edges2 = statusEdges(h.postedEvents);
  const running2 = edges2.filter((e) => e.status === "running");
  const idle2 = edges2.filter((e) => e.status === "idle");
  assert(
    "second turn pairs its own running/idle id and differs from the first",
    running2.length === 2 &&
      idle2.length === 2 &&
      running2[1].responseId === idle2[1].responseId &&
      running2[1].responseId !== running2[0].responseId,
    `turn1=${running2[0].responseId} turn2=${running2[1].responseId}`,
  );
}

async function uiSession(mode = "tui", missing = [], event = "session_start") {
  const h = await makeHarness({ captureEvents: true });
  const originalCalls = [];
  const ui = {};
  for (const [method, result] of Object.entries({
    confirm: true, select: "Allow", input: "typed", editor: "edited",
    notify: undefined, setStatus: undefined, setTitle: undefined,
  })) {
    ui[method] = function (...args) {
      assert(`${method}: fallback retains UI receiver`, this === ui);
      originalCalls.push({ method, args });
      return result;
    };
  }
  for (const method of missing) delete ui[method];
  const ctx = { mode, ui };
  const startResult = await h.handlers[event]?.({}, ctx);
  originalCalls.length = 0;
  return { ...h, ctx, originalCalls, startResult };
}

function dialogFetch(respond) {
  global.fetch = async (url, opts) => String(url).includes("pi-extension-ui")
    ? respond(opts) : { ok: true, status: 204 };
}

function dialogResponse(value) {
  return { ok: true, status: 200, text: async () => JSON.stringify(value) };
}

async function testTuiWrapParksConfirmWithoutCallingOriginal() {
  const { ctx, originalCalls } = await uiSession();
  dialogFetch((opts) => {
    const body = JSON.parse(opts.body);
    assert("confirm carries its correlation ID and request", body.elicitation_id &&
      body.request.method === "confirm" && body.request.title === "Clear?");
    return dialogResponse({ confirmed: true });
  });
  assert("confirm returns the server answer", await ctx.ui.confirm("Clear?", "Lost.") === true);
  assert("original TUI dialog is bypassed", !originalCalls.some((call) => call.method === "confirm"));
  ctx.ui.notify("hello");
  ctx.ui.setStatus("test", "ready");
  assert("notifications remain local", originalCalls.some((call) => call.method === "notify") && originalCalls.some((call) => call.method === "setStatus"));
}

async function testUnsupportedDialogsFallBackToTui() {
  for (const status of [404, 405, 403]) {
    const { ctx, originalCalls } = await uiSession();
    dialogFetch(() => ({ ok: false, status }));
    const opts = { timeout: 2000 };
    for (const [method, args, expected] of [
      ["confirm", ["Continue?", "Details", opts], true],
      ["select", ["Choice?", ["Allow", "Block"], opts], "Allow"],
      ["input", ["Name?", "placeholder", opts], "typed"],
      ["editor", ["Notes", "prefill", opts], "edited"],
    ]) {
      const actual = await ctx.ui[method](...args);
      assert(`${status}: ${method} result`, actual === (status === 403 ? (method === "confirm" ? false : undefined) : expected));
      if (status !== 403) {
        const call = originalCalls.at(-1);
        assert(`${method}: preserves arguments`, call.method === method && call.args.every((arg, index) => arg === args[index]));
      }
    }
    assert(`${status}: only unsupported endpoints use TUI`, originalCalls.length === (status === 403 ? 0 : 4));
  }
}

async function testDialogCancellationDoesNotRepark() {
  for (const [response, expectedCalls] of [
    [dialogResponse({ cancelled: true }), 1],
    [{ ok: true, status: 200, text: async () => "" }, 3],
  ]) {
    const { ctx } = await uiSession();
    let calls = 0;
    dialogFetch(() => { calls += 1; return response; });
    assert("unanswered input returns undefined", await ctx.ui.input("Name?", "", { timeout: 6000 }) === undefined);
    assert("cancel stops and empty responses are bounded", calls === expectedCalls);
  }
}

async function testTuiWrapReparksSameElicitationId() {
  const { ctx, configPath } = await uiSession();
  const ids = [], headers = [];
  const config = JSON.parse(fs.readFileSync(configPath, "utf8"));
  const setToken = (token) => fs.writeFileSync(configPath, JSON.stringify({ ...config, authHeaders: { authorization: token } }));
  setToken("first-token");
  dialogFetch((opts) => {
    const body = JSON.parse(opts.body);
    ids.push(body.elicitation_id);
    headers.push(opts.headers.authorization);
    assert("caller timeout reaches the server", body.request.timeout === 6000);
    if (ids.length === 1) {
      setToken("rotated-token");
      return { ok: true, status: 200, text: async () => "" };
    }
    return dialogResponse({ value: "Allow" });
  });
  const started = Date.now();
  assert("select returns chosen label", await ctx.ui.select("Choice?", ["Allow", "Block"], { timeout: 6000 }) === "Allow");
  assert("empty responses back off", Date.now() - started >= 900);
  assert("re-park preserves its ID", ids.length === 2 && ids[0] === ids[1]);
  assert("re-park refreshes the bearer", JSON.stringify(headers) === JSON.stringify(["first-token", "rotated-token"]));
}

async function testPartialUiStillInitializes() {
  const { ctx, registeredTools } = await uiSession("tui", ["editor"]);
  assert("missing editor stays absent", ctx.ui.editor === undefined);
  assert("startup registers task tool", !!registeredTools.manage_todo_list);
  dialogFetch(() => dialogResponse({ confirmed: true }));
  assert("remaining UI still works", await ctx.ui.confirm("Continue?", "") === true);
}

async function testActiveDialogCancellation() {
  for (const phase of ["already-aborted", "headers", "body", "backoff", "timeout", "early-timeout", "deadline-503"]) {
    const { ctx } = await uiSession();
    const controller = new AbortController();
    const deadlineEdge = phase === "early-timeout" || phase === "deadline-503";
    const timeoutOnly = phase === "timeout" || deadlineEdge;
    let requestStarted;
    const started = new Promise((resolve) => { requestStarted = resolve; });
    dialogFetch((opts) => {
      const wait = () => new Promise((_, reject) => {
        opts.signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true });
        requestStarted();
      });
      if (phase === "headers" || phase === "timeout" || phase === "early-timeout") return wait();
      if (phase === "body") return { ok: true, status: 200, text: wait };
      setTimeout(requestStarted, 10);
      return { ok: false, status: 503 };
    });
    if (phase === "already-aborted") controller.abort();
    const originalNow = Date.now;
    let now = originalNow();
    if (deadlineEdge) Date.now = () => now;
    const pending = ctx.ui.confirm("Continue?", "Test only", {
      ...(!timeoutOnly ? { signal: controller.signal } : {}),
      timeout: timeoutOnly ? 50 : 2000,
    });
    if (deadlineEdge) now += 49;
    if (phase !== "already-aborted" && !timeoutOnly) {
      await started;
      controller.abort();
    }
    let timer;
    try {
      const value = await Promise.race([
        pending,
        new Promise((resolve) => { timer = setTimeout(() => resolve("still-waiting"), 500); }),
      ]);
      assert(`${phase}: abort releases the caller`, value === false, String(value));
    } finally {
      clearTimeout(timer);
      Date.now = originalNow;
    }
    dialogFetch(() => dialogResponse({ confirmed: true }));
    assert(`${phase}: a later dialog works`, await ctx.ui.confirm("Again?", "Test only") === true);
  }
}

async function testAskToolShadowsBuiltinAndParksQuestions() {
  const h = await makeHarness({ captureEvents: true });
  const tool = h.registeredTools.ask;
  assert("ask tool is registered to shadow the built-in", !!tool);
  assert("ask exposes html + questions parameters", tool &&
    tool.parameters.properties.html.type === "string" &&
    tool.parameters.properties.questions.type === "array");
  dialogFetch((opts) => {
    const body = JSON.parse(opts.body);
    const request = body.request;
    assert("ask parks with the ask method", request.method === "ask");
    assert("html form becomes structured questions",
      JSON.stringify(request.questions) === JSON.stringify([
        { id: "q0", question: "Which color do you prefer?", options: [{ label: "Red" }, { label: "Green" }, { label: "Blue" }], multiSelect: false, isOther: true },
      ]));
    return dialogResponse({ type: "extension_ui_response", id: body.elicitation_id, data: { q0: "Green" } });
  });
  const result = await tool.execute("call_1", {
    html: "<form><fieldset><legend>Which color do you prefer?</legend>" +
      "<label><input type=\"radio\" name=\"color\" value=\"Red\"> Red</label>" +
      "<label><input type=\"radio\" name=\"color\" value=\"Green\"> Green</label>" +
      "<label><input type=\"radio\" name=\"color\" value=\"Blue\"> Blue</label>" +
      "</fieldset></form>",
  });
  assert("ask returns the chat answer to the model", result.isError === false &&
    JSON.parse(result.content[0].text).q0 === "Green", JSON.stringify(result));
}

async function testAskToolStructuredQuestionsAndFailureModes() {
  const h = await makeHarness({ captureEvents: true });
  const tool = h.registeredTools.ask;
  assert("ask tool registered for structured/failure tests", !!tool);

  // Structured {questions} input parks as-is.
  dialogFetch((opts) => {
    const request = JSON.parse(opts.body).request;
    assert("structured questions reach chat",
      JSON.stringify(request.questions) === JSON.stringify([
        { id: "q0", question: "Pick toppings", options: [{ label: "Cheese" }], multiSelect: true, isOther: true },
      ]));
    return dialogResponse({ data: { q0: ["Cheese", "Olive"] } });
  });
  const structured = await tool.execute("call_2", {
    questions: [{ id: "q0", question: "Pick toppings", options: ["Cheese"], multi: true }],
  });
  assert("multi answers return as a list", structured.isError === false &&
    JSON.parse(structured.content[0].text).q0.length === 2, JSON.stringify(structured));

  // Dismissed (empty data) fails closed, never wedges.
  dialogFetch(() => dialogResponse({ cancelled: true }));
  const dismissed = await tool.execute("call_3", { questions: [{ id: "q0", question: "X", options: [] }] });
  assert("dismissed ask fails closed", dismissed.isError === true, JSON.stringify(dismissed));

  // Unsupported endpoint (older server) fails closed.
  dialogFetch(() => ({ ok: false, status: 404 }));
  const unsupported = await tool.execute("call_4", { questions: [{ id: "q0", question: "X", options: [] }] });
  assert("unsupported ask fails closed", unsupported.isError === true, JSON.stringify(unsupported));

  // Unparseable args fail closed.
  const invalid = await tool.execute("call_5", {});
  assert("invalid ask args fail closed", invalid.isError === true, JSON.stringify(invalid));
}

async function testProjectTrustPromptParksInChat() {
  const { ctx, originalCalls, startResult } = await uiSession("tui", [], "project_trust");
  assert("trust stays with Pi's saved decisions and settings", startResult?.trusted === "undecided");
  const title = "Trust project folder?\n/workspace";
  const options = ["Trust", "Trust (this session only)", "Do not trust"];
  dialogFetch((opts) => {
    const { request } = JSON.parse(opts.body);
    assert("trust picker reaches chat", request.method === "select" && request.title === title &&
      JSON.stringify(request.options) === JSON.stringify(options));
    return dialogResponse({ value: "Trust (this session only)" });
  });
  assert("chat answer returns to Pi", await ctx.ui.select(title, options) === "Trust (this session only)");
  assert("TUI trust picker is bypassed", originalCalls.length === 0);
}

async function testRpcModeDoesNotWrapUi() {
  const { ctx, originalCalls } = await uiSession("rpc");
  assert("RPC mode keeps its original UI", await ctx.ui.confirm("Clear?", "Lost.") === true && originalCalls.some((call) => call.method === "confirm"));
}

async function testSessionStartupDoesNotCompleteATurn() {
  const h = await makeHarness({ captureEvents: true });
  const ctx = makeCtx({ idle: true });
  ctx.sessionManager = { getSessionId: () => "saved-native-session" };

  await h.handlers.session_start({}, ctx);

  assert(
    "starting an idle or resumed session does not report a completed turn",
    statusEdges(h.postedEvents).length === 0,
    JSON.stringify(statusEdges(h.postedEvents)),
  );
}

async function testSessionStartMarksInputReady() {
  const h = await makeHarness();
  const marker = path.join(h.inboxDir, "input_ready");
  assert("input-ready marker is absent before session_start", !fs.existsSync(marker));

  await h.handlers.session_start({}, makeCtx({ idle: true }));

  assert(
    "session_start writes the input-ready marker once the inbox poller is armed",
    fs.existsSync(marker) && !!h.pi.__omnigentInboxPoller,
  );
}

async function testQueuedPromptDuringStartupStaysRunningUntilAgentEnd() {
  const h = await makeHarness({ captureEvents: true });
  const ctx = makeCtx({ idle: true });
  ctx.sessionManager = { getSessionId: () => "queued-native-session" };
  const captureFetch = global.fetch;
  let releaseStartupPatch;
  const startupPatchPending = new Promise((resolve) => {
    releaseStartupPatch = resolve;
  });
  global.fetch = async (url, opts) => {
    if (opts.method === "PATCH") await startupPatchPending;
    return captureFetch(url, opts);
  };
  let agentStartPromise;
  h.pi.sendUserMessage = () => {
    ctx.isIdle = () => false;
    agentStartPromise = h.handlers.agent_start({}, ctx);
  };
  const payloadPath = path.join(h.inboxDir, "first-prompt.json");
  fs.writeFileSync(
    payloadPath,
    JSON.stringify({ id: "first-prompt", type: "user_message", content: "Run the task" }),
  );
  const startup = h.handlers.session_start({}, ctx);
  try {
    const deadline = Date.now() + 3000;
    while (fs.existsSync(payloadPath)) {
      if (Date.now() > deadline) throw new Error("startup prompt was not consumed by poller");
      await sleep(20);
    }
    if (!agentStartPromise) throw new Error("the queued prompt did not start an agent loop");
    await agentStartPromise;
    releaseStartupPatch();
    await startup;

    const beforeEnd = statusEdges(h.postedEvents);
    assert(
      "finishing startup preserves the queued prompt's running turn",
      beforeEnd.length === 1 && beforeEnd[0].status === "running",
      JSON.stringify(beforeEnd),
    );

    await h.handlers.message_end({
      message: { role: "assistant", stopReason: "stop", content: [] },
    }, ctx);
    await h.handlers.agent_end({ messages: [] }, ctx);
    const afterEnd = statusEdges(h.postedEvents);
    assert(
      "only agent_end completes the queued prompt with the same response_id",
      afterEnd.length === 2 &&
        afterEnd[0].status === "running" &&
        afterEnd[1].status === "idle" &&
        afterEnd[0].responseId === afterEnd[1].responseId,
      JSON.stringify(afterEnd),
    );
  } finally {
    releaseStartupPatch();
    await startup;
    global.fetch = captureFetch;
  }
}

(async () => {
  try {
    const promptHarness = await makeHarness({ appendInstructions: "Authored instructions" });
    for (const vendorPrompt of ["Base\n\nTrusted project", "Base\n\nGlobal fallback"]) {
      const result = promptHarness.handlers.before_agent_start({ systemPrompt: vendorPrompt });
      assert(
        "authored instructions follow the trust-resolved vendor prompt",
        result.systemPrompt === `${vendorPrompt}\n\nAuthored instructions`,
      );
    }
    const noAppendHarness = await makeHarness();
    assert("no append hook without instructions", !noAppendHarness.handlers.before_agent_start);
    await testSessionStartupDoesNotCompleteATurn();
    await testSessionStartMarksInputReady();
    await testQueuedPromptDuringStartupStaysRunningUntilAgentEnd();
    await testRunningIdleShareResponseId();
    await testTaskPlanPublishesTodos();
    await testExistingTaskToolIsMirroredWithoutConflict();
    await testIdleInterruptDoesNotPoisonNextTurn();
    await testIdleInterruptFallbackNoIsIdle();
    await testMidTurnInterruptStillAborts();
    await testAgentLoopInterruptFallbackNoIsIdleBeforeTurnStart();
    await testMidTurnInterruptFallbackNoIsIdle();
    await testAgentStartClearsStaleWindow();
    await testTuiWrapParksConfirmWithoutCallingOriginal();
    await testUnsupportedDialogsFallBackToTui();
    await testDialogCancellationDoesNotRepark();
    await testTuiWrapReparksSameElicitationId();
    await testPartialUiStillInitializes();
    await testActiveDialogCancellation();
    await testAskToolShadowsBuiltinAndParksQuestions();
    await testAskToolStructuredQuestionsAndFailureModes();
    await testProjectTrustPromptParksInChat();
    await testRpcModeDoesNotWrapUi();
  } finally {
    for (const h of harnesses) {
      if (h.pi.__omnigentInboxPoller) clearInterval(h.pi.__omnigentInboxPoller);
      try {
        fs.rmSync(h.fixtureRoot, { recursive: true, force: true });
      } catch (_err) {}
    }
  }
})();
