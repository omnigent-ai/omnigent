import assert from "node:assert/strict";
import test from "node:test";
import { planStart, route, validHostId, validSandboxId, workspacePath } from "../src/protocol.js";

const ID = `cf-${"a".repeat(32)}`;
const ORIGIN = "https://omnigent.example.com";
const launch = (extra = {}) => ({
  host_id: "host_0123456789abcdef0123456789abcdef",
  host_name: "managed-1",
  server_url: ORIGIN,
  launch_token: "launch-secret",
  ...extra,
});

test("routes cover the lifecycle and nothing else", () => {
  assert.deepEqual(route("GET", "/healthz"), { action: "health" });
  assert.deepEqual(route("POST", "/v1/sandboxes"), { action: "reserve" });
  assert.deepEqual(route("POST", `/v1/sandboxes/${ID}/start`), { action: "start", id: ID });
  assert.deepEqual(route("POST", `/v1/sandboxes/${ID}/keepalive`), { action: "keepalive", id: ID });
  assert.deepEqual(route("GET", `/v1/sandboxes/${ID}`), { action: "get", id: ID });
  assert.deepEqual(route("DELETE", `/v1/sandboxes/${ID}`), { action: "terminate", id: ID });
  assert.deepEqual(route("GET", `/v1/sandboxes/${ID}/start`), { status: 405 });
  assert.deepEqual(route("POST", `/v1/sandboxes/${ID}/exec`), { status: 404 });
  assert.deepEqual(route("GET", "/v1/sandboxes/not-an-id"), { status: 404 });
  assert.deepEqual(route("GET", "/v1/sandboxes"), { status: 405 });
});

test("sandbox and host IDs are checked, not rewritten", () => {
  assert.equal(validSandboxId(ID), true);
  assert.equal(validSandboxId(`cf-${"A".repeat(32)}`), false);
  assert.equal(validSandboxId("../etc"), false);
  assert.equal(validHostId("host_0123456789abcdef0123456789abcdef"), true);
  assert.equal(validHostId("01234567-89ab-cdef-0123-456789abcdef"), true);
  assert.equal(validHostId("host_xyz"), false);
});

test("a start becomes the container environment", () => {
  const plan = planStart(
    launch({
      env: { OPENAI_API_KEY: "sk-1" },
      host_config: { host: { slice_key_enabled: true } },
      repo: { url: "https://github.com/org/api.git", branch: "main", name: "api" },
    }),
    ORIGIN,
  );
  assert.equal(plan.ok, true);
  assert.deepEqual(plan.env, {
    OPENAI_API_KEY: "sk-1",
    OMNIGENT_HOST_CONFIG_JSON: '{"host":{"slice_key_enabled":true}}',
    OMNIGENT_REPO_URL: "https://github.com/org/api.git",
    OMNIGENT_REPO_NAME: "api",
    OMNIGENT_REPO_BRANCH: "main",
    OMNIGENT_HOST_TOKEN: "launch-secret",
    OMNIGENT_HOST_ID: "host_0123456789abcdef0123456789abcdef",
    OMNIGENT_HOST_NAME: "managed-1",
    OMNIGENT_SERVER: ORIGIN,
  });
});

test("a start for another server is refused", () => {
  for (const server_url of ["https://evil.example.com", "http://omnigent.example.com", "https://omnigent.example.com:8443", "https://user@omnigent.example.com", "not a url"]) {
    assert.equal(planStart(launch({ server_url }), ORIGIN).ok, false, server_url);
  }
});

test("malformed starts are refused", () => {
  const bad = [
    null,
    [],
    launch({ host_id: "host_xyz" }),
    launch({ launch_token: "" }),
    launch({ host_name: "a\nb" }),
    launch({ env: { OMNIGENT_HOST_ID: "other" } }),
    launch({ env: { "NOT-A-NAME": "x" } }),
    launch({ env: { NAME: 1 } }),
    launch({ env: [] }),
    launch({ host_config: "text" }),
    launch({ repo: { url: "https://github.com/org/api.git" } }),
    launch({ repo: { url: "https://github.com/org/api.git", name: "api", branch: "a\nb" } }),
  ];
  for (const body of bad) assert.equal(planStart(body, ORIGIN).ok, false, JSON.stringify(body));
});

test("the workspace path matches where start_host.sh ends up", () => {
  assert.equal(workspacePath(launch()), "/sandbox/workspace");
  assert.equal(workspacePath(launch({ repo: { url: "u", name: "api" } })), "/sandbox/workspace/api");
  assert.equal(workspacePath(launch({ repo: { url: "u", name: "../x" } })), "/sandbox/workspace/repo");
  assert.equal(workspacePath(launch({ repo: { url: "u", name: "-rf" } })), "/sandbox/workspace/repo");
  assert.equal(workspacePath(launch({ repo: { url: "u", name: ".git" } })), "/sandbox/workspace/repo");
});
