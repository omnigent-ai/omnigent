import assert from "node:assert/strict";
import test from "node:test";
import { handleSandbox, RECHECK_MS, STARTUP_TIMEOUT_MS } from "../src/host.js";

const ID = `cf-${"b".repeat(32)}`;
const ORIGIN = "https://omnigent.example.com";
const LAUNCH = {
  host_id: "host_0123456789abcdef0123456789abcdef",
  host_name: "managed-1",
  server_url: ORIGIN,
  launch_token: "launch-secret",
  host_config: { secret: "config-secret" },
  env: { OPENAI_API_KEY: "model-secret" },
};

/** A fake container and storage; `world.c` is what the platform would report. */
function world({ startsRunning = true } = {}) {
  const w = {
    clock: 1_000,
    record: undefined,
    puts: [],
    alarms: [],
    started: [],
    keepAlives: 0,
    destroys: 0,
    failStart: false,
    failDestroy: false,
    c: { running: false },
  };
  w.deps = {
    container: {
      get running() {
        return w.c.running;
      },
      start(env) {
        if (w.failStart) throw new Error("boom");
        w.started.push(env);
        w.c.running = startsRunning;
      },
      async keepAlive() {
        w.keepAlives += 1;
      },
      async destroy() {
        w.destroys += 1;
        if (w.failDestroy) throw new Error("boom");
        w.c.running = false;
      },
    },
    state: {
      get: async () => w.record,
      put: async (record) => {
        w.record = record;
        w.puts.push(JSON.stringify(record));
      },
    },
    now: () => w.clock,
    schedule: async (at) => {
      w.alarms.push(at);
    },
    origin: ORIGIN,
  };
  w.call = (action, body = {}) => handleSandbox(action, ID, body, w.deps);
  return w;
}

async function started(options) {
  const w = world(options);
  await w.call("reserve");
  const reply = await w.call("start", LAUNCH);
  return { w, reply };
}

test("start replies without waiting for the container to be up", async () => {
  const w = world();
  // What the platform does while it pulls a new image.
  w.deps.container.keepAlive = () => new Promise(() => {});
  await w.call("reserve");
  assert.equal((await w.call("start", LAUNCH)).status, 202);
});

test("reserve is idempotent and starts nothing", async () => {
  const w = world();
  assert.equal((await w.call("reserve")).status, 201);
  const again = await w.call("reserve");
  assert.equal(again.status, 200);
  assert.equal(again.body.status, "reserved");
  assert.equal(w.started.length, 0);
});

test("start runs the container and hands it the launch", async () => {
  const { w, reply } = await started();
  assert.equal(reply.status, 202);
  assert.equal(reply.body.status, "running");
  assert.equal(reply.body.workspace, "/sandbox/workspace");
  assert.equal(reply.watch, 1);
  assert.equal(w.started[0].OMNIGENT_HOST_TOKEN, "launch-secret");
  assert.equal(w.started[0].OPENAI_API_KEY, "model-secret");
});

test("nothing secret is ever stored", async () => {
  const { w } = await started();
  await w.call("keepalive");
  await w.call("terminate");
  for (const stored of w.puts) {
    for (const secret of ["launch-secret", "config-secret", "model-secret"]) assert.equal(stored.includes(secret), false);
  }
});

test("a start needs a reservation and a valid launch", async () => {
  const w = world();
  assert.equal((await w.call("start", LAUNCH)).status, 404);
  await w.call("reserve");
  assert.equal((await w.call("start", { ...LAUNCH, server_url: "https://evil.example.com" })).status, 400);
  assert.equal(w.started.length, 0);
});

test("a retried start does not start a second container", async () => {
  const { w } = await started();
  const again = await w.call("start", LAUNCH);
  assert.equal(again.status, 200);
  assert.equal(again.body.generation, 1);
  assert.equal(w.started.length, 1);
  const other = await w.call("start", { ...LAUNCH, host_name: "managed-2" });
  assert.equal(other.status, 409);
});

test("a keepalive only pushes the idle deadline", async () => {
  const { w } = await started();
  const before = w.record;
  const puts = w.puts.length;
  const alive = await w.call("keepalive");
  assert.equal(alive.body.status, "running");
  assert.equal(alive.body.running, true);
  assert.equal(w.keepAlives, 1);
  assert.equal(w.puts.length, puts);
  assert.deepEqual(w.record, before);
});

test("a keepalive the platform rejects is not reported as a success", async () => {
  const { w } = await started();
  w.deps.container.keepAlive = async () => {
    throw new Error("boom");
  };
  await assert.rejects(w.call("keepalive"));
});

test("a keepalive for a container that is gone reports it, and extends nothing", async () => {
  const { w } = await started();
  await w.call("keepalive");
  w.c.running = false;
  const reply = await w.call("keepalive");
  assert.equal(reply.body.running, false);
  assert.equal(reply.body.status, "stopped");
  assert.equal(w.keepAlives, 1);
});

test("a container found gone is reported as stopped", async () => {
  const { w } = await started();
  w.c.running = false;
  const reply = await w.call("get");
  assert.equal(reply.body.status, "stopped");
  assert.equal(reply.body.running, false);
});

test("a clean exit is stopped, an error exit is failed", async () => {
  for (const [ok, status] of [[true, "stopped"], [false, "failed"]]) {
    const { w } = await started();
    w.c.running = false;
    assert.equal((await w.call("container_exit", { generation: 1, ok })).body.status, status);
  }
});

test("exit reports are tagged with their generation", async () => {
  const { w } = await started();
  assert.deepEqual((await w.call("container_exit", { generation: 1, ok: true })).body, { ignored: true });
  w.c.running = false;
  assert.deepEqual((await w.call("container_exit", { generation: 7, ok: true })).body, { ignored: true });
  assert.equal((await w.call("container_exit", { generation: 1, ok: false })).body.status, "failed");
});

test("a stopped sandbox is not restarted under the same ID", async () => {
  const { w } = await started();
  w.c.running = false;
  await w.call("get");
  const again = await w.call("start", LAUNCH);
  assert.equal(again.status, 409);
  assert.equal(w.started.length, 1);
});

test("a start that never produces a container times out", async () => {
  const { w, reply } = await started({ startsRunning: false });
  assert.equal(reply.body.status, "starting");
  assert.deepEqual(w.alarms, [w.clock + RECHECK_MS]);
  w.clock += STARTUP_TIMEOUT_MS;
  const later = await w.call("reconcile");
  assert.equal(later.body.status, "failed");
  assert.match(later.body.reason, /startup timeout/);
});

test("no recheck is scheduled once the container runs", async () => {
  const { w } = await started();
  await w.call("keepalive");
  await w.call("get");
  assert.deepEqual(w.alarms, []);
});

test("a failed start is recorded and must be terminated before a retry", async () => {
  const w = world();
  await w.call("reserve");
  w.failStart = true;
  const reply = await w.call("start", LAUNCH);
  assert.equal(reply.status, 503);
  assert.equal(reply.body.status, "failed");
  w.failStart = false;
  assert.equal((await w.call("start", LAUNCH)).status, 409);
});

test("terminate releases the container and is repeatable", async () => {
  const { w } = await started();
  const first = await w.call("terminate");
  assert.equal(first.status, 200);
  assert.equal(first.body.status, "terminated");
  assert.equal(first.body.running, false);
  assert.equal((await w.call("terminate")).status, 200);
  assert.equal(w.destroys, 1);
  assert.equal((await w.call("start", LAUNCH)).status, 409);
  assert.equal((await w.call("reserve")).status, 409);
});

test("terminating an unknown sandbox leaves a tombstone", async () => {
  const w = world();
  assert.equal((await w.call("terminate")).status, 200);
  assert.equal((await w.call("reserve")).status, 409);
});

test("a destroy that fails is reported and retried", async () => {
  const { w } = await started();
  w.failDestroy = true;
  const reply = await w.call("terminate");
  assert.equal(reply.status, 503);
  assert.equal(reply.body.status, "terminated");
  assert.equal(w.alarms.length, 1);
  w.failDestroy = false;
  await w.call("reconcile");
  assert.equal(w.c.running, false);
});

test("without a container binding every call says so", async () => {
  const w = world();
  w.deps.container = null;
  assert.equal((await w.call("get")).status, 503);
});
