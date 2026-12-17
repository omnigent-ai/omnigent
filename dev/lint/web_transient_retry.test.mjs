// Tests for the web-transient-retry analyzer (web_transient_retry.mjs): the server requests,
// TanStack options and sockets it flags or accepts, run through the real analyzer on fixture
// sources. The Python wrapper and baseline are covered in tests/dev/lint/test_lint_web_transient_retry.py.
import assert from "node:assert/strict";
import test from "node:test";
import { analyzeSource } from "./web_transient_retry.mjs";

// Files analyzed as if they sat in web/src, so "@/lib/..." and relative imports resolve.
const lint = (source, filename = "web/src/feature/example.ts") =>
  analyzeSource(filename, source).map(({ kind, line }) => ({ kind, line }));
const IDENTITY = `import { authenticatedFetch } from "@/lib/identity";\n`;
const QUERY = `import { useQuery, useMutation, useQueries, queryOptions, mutationOptions } from "@tanstack/react-query";\n`;

for (const [name, source] of Object.entries({
  "a write that opts into the retry": `${IDENTITY}authenticatedFetch("/v1/x", { method: "POST", retryRateLimited: true });`,
  "a write that opts out for a caller that retries itself": `${IDENTITY}authenticatedFetch("/v1/x", { method: "PATCH", retryRateLimited: false });`,
  "a write with a replaces key": `${IDENTITY}authenticatedFetch(u, { method: "PATCH", retryRateLimited: true, replaces: \`session:\${id}:title\` });`,
  "a read": `${IDENTITY}authenticatedFetch("/v1/x"); authenticatedFetch("/v1/x", { method: "GET" });`,
  "options from a spread (may carry the opt-in)": `${IDENTITY}authenticatedFetch("/v1/x", { ...init, method: "POST" });`,
  "options from a variable it can't resolve": `${IDENTITY}authenticatedFetch("/v1/x", init);`,
  "a method from a variable": `${IDENTITY}authenticatedFetch("/v1/x", { method });`,
  "an authenticatedFetch from another module": `import { authenticatedFetch } from "./mock";
    authenticatedFetch("/v1/x", { method: "POST" });`,
  "a query on the shared defaults": `${QUERY}useQuery({ queryKey: ["k"], queryFn });`,
  "a query whose retry uses the shared helper": `${QUERY}import { isRetryableRequestError } from "@/lib/queryRetry";
    useQuery({ queryKey: ["k"], queryFn, retry: (n, e) => isRetryableRequestError(e) && n < 3 });`,
  "a query delay from the shared helper": `${QUERY}import { queryRetryDelay } from "../lib/queryRetry";
    useQuery({ queryKey: ["k"], queryFn, retryDelay: queryRetryDelay });`,
  "a mutation that sends once": `${QUERY}useMutation({ mutationFn, retry: false }); useMutation({ mutationFn, retry: 0, retryDelay: 5 });`,
  "mutation options that send once": `${QUERY}mutationOptions({ mutationFn, retry: false }); mutationOptions({ mutationFn, retry: 0 });`,
  "options from a const in a sibling scope": `${IDENTITY}function draftInit() { const init = { method: "POST" }; return init; }
    function send(url, init) { return authenticatedFetch(url, init); }`,
  "a parameter that shadows a canonical import": `${QUERY}import { queryRetryDelay } from "@/lib/queryRetry";
    function makeOptions(authenticatedFetch) { return authenticatedFetch(u, { method: "POST" }); }`,
  "a local that shadows a namespace import": `import * as identity from "@/lib/identity";
    function send() { const identity = other; return identity.authenticatedFetch(u, { method: "POST" }); }`,
  "options from a parameter that shadows a const": `${IDENTITY}const init = { method: "POST" };
    function send(init) { return authenticatedFetch(u, init); }`,
  "a retry key outside TanStack": `const options = { retry: 3 }; other({ retry: false });`,
  "a socket in a module with the shared wait": `import { rateLimitWaitMs } from "@/lib/throttleWindow";
    const ws = new WebSocket(url);`,
  "a socket in a module with the reconnect backoff": `import { nextReconnectDelay } from "@/lib/reconnectBackoff";
    const source = new EventSource(url);`,
  "an opt-out with a reason": `${IDENTITY}authenticatedFetch("/v1/x", { method: "POST" }); // custom-lint: disable=web-transient-retry -- probe must fail fast`,
  "a next-line opt-out with a reason": `${IDENTITY}// custom-lint: disable-next=web-transient-retry -- the caller shows its own retry
    authenticatedFetch("/v1/x", { method: "DELETE" });`,
})) {
  test(`accepts ${name}`, () => assert.deepEqual(lint(source), []));
}

test("accepts the transport module's upload XMLHttpRequest", () =>
  assert.deepEqual(
    lint(`const request = new XMLHttpRequest();`, "web/src/lib/host.ts"),
    [],
  ));

for (const [name, source, expected] of [
  [
    "lowercase and conditional methods",
    `${IDENTITY}authenticatedFetch(u, { method: "delete" });\nauthenticatedFetch(u, { method: flag ? "PUT" : "GET" });`,
    [
      { kind: "write", line: 2 },
      { kind: "write", line: 3 },
    ],
  ],
  [
    "options from a local const",
    `${IDENTITY}const init = { method: "PATCH", body };\nawait authenticatedFetch(u, init);`,
    [{ kind: "write", line: 3 }],
  ],
  [
    "options from consts of the same name, each in its own scope",
    `${IDENTITY}function a() {\n  const init = { method: "POST" };\n  return authenticatedFetch(u, init);\n}\nfunction b() {\n  const init = { method: "DELETE" };\n  return authenticatedFetch(u, init);\n}`,
    [
      { kind: "write", line: 4 },
      { kind: "write", line: 8 },
    ],
  ],
  [
    "an aliased and a namespace import",
    `import { authenticatedFetch as af } from "../lib/identity";\nimport * as identity from "@/lib/identity";\naf(u, { method: "POST" });\nidentity.authenticatedFetch(u, { method: "POST" });`,
    [
      { kind: "write", line: 3 },
      { kind: "write", line: 4 },
    ],
  ],
  [
    "a retried setting write that doesn't name what it replaces",
    `${IDENTITY}authenticatedFetch(u, { method: "PUT", retryRateLimited: true });\nauthenticatedFetch(u, { method: "DELETE", retryRateLimited: true });\nauthenticatedFetch(u, { method: "POST", retryRateLimited: true });`,
    [{ kind: "replaces", line: 2 }],
  ],
  [
    "a query that overrides retry and retryDelay",
    `${QUERY}useQuery({\n  queryKey: ["k"],\n  queryFn,\n  retry: false,\n  retryDelay: 1000,\n});`,
    [
      { kind: "query", line: 5 },
      { kind: "query", line: 6 },
    ],
  ],
  [
    "query options, useQueries and the client's fetchQuery",
    `${QUERY}queryOptions({ queryKey, queryFn, retry: 1 });\nuseQueries({ queries: ids.map((id) => ({ queryKey: [id], queryFn, retry: 2 })) });\nclient.fetchQuery({ queryKey, queryFn, retry: false });`,
    [
      { kind: "query", line: 2 },
      { kind: "query", line: 3 },
      { kind: "query", line: 4 },
    ],
  ],
  [
    "a retryDelay from a parameter that shadows the shared helper",
    `${QUERY}import { queryRetryDelay } from "@/lib/queryRetry";\nfunction makeOptions(queryRetryDelay) {\n  return useQuery({ queryKey, queryFn, retryDelay: queryRetryDelay });\n}`,
    [{ kind: "query", line: 4 }],
  ],
  [
    "a client typed through a type-only import",
    `import type { QueryClient } from "@tanstack/react-query";\nexport function load(client: QueryClient) {\n  return client.fetchQuery({ queryKey, queryFn, retry: false });\n}`,
    [{ kind: "query", line: 3 }],
  ],
  [
    "a mutation that re-sends a write",
    `${QUERY}useMutation({ mutationFn, retry: 3 });\nmutationOptions({ mutationFn, retry: 2 });`,
    [
      { kind: "mutation", line: 2 },
      { kind: "mutation", line: 3 },
    ],
  ],
  [
    "a mutation retry built from the query helpers",
    `${QUERY}import { isRetryableRequestError } from "@/lib/queryRetry";\nuseMutation({ mutationFn, retry: (n, e) => n < 3 && isRetryableRequestError(e) });\nclient.setMutationDefaults(key, { retry: isRetryableRequestError });`,
    [
      { kind: "mutation", line: 3 },
      { kind: "mutation", line: 4 },
    ],
  ],
  [
    "a QueryClient whose defaults override retry",
    `import { QueryClient } from "@tanstack/react-query";\nnew QueryClient({ defaultOptions: { queries: { retry: 5 } } });`,
    [{ kind: "query", line: 2 }],
  ],
  [
    "sockets, streams and raw requests without the shared wait",
    `const ws = new WebSocket(url);\nconst source = new window.EventSource(url);\nconst request = new XMLHttpRequest();`,
    [
      { kind: "socket", line: 1 },
      { kind: "socket", line: 2 },
      { kind: "request", line: 3 },
    ],
  ],
  [
    "an opt-out without a reason",
    `${IDENTITY}authenticatedFetch(u, { method: "POST" }); // custom-lint: disable=web-transient-retry`,
    [
      { kind: "reason", line: 2 },
      { kind: "write", line: 2 },
    ],
  ],
  [
    "an opt-out of another rule",
    `${IDENTITY}authenticatedFetch(u, { method: "POST" }); // custom-lint: disable=session-list-visibility -- other`,
    [{ kind: "write", line: 2 }],
  ],
]) {
  test(`flags ${name}`, () => assert.deepEqual(lint(source), expected));
}

test("flags a write that never says retryRateLimited, naming the helper", () => {
  const findings = analyzeSource(
    "web/src/feature/example.ts",
    `${IDENTITY}authenticatedFetch("/v1/x", {\n  method: "POST",\n  body,\n});`,
  );
  assert.deepEqual(
    findings.map(({ kind, line }) => ({ kind, line })),
    [{ kind: "write", line: 2 }],
  );
  assert.match(findings[0].message, /retryRateLimited: true/);
  assert.match(findings[0].message, /web\/src\/lib\/identity\.ts/);
});
