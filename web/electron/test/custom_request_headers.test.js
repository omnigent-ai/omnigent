"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  MAX_HEADERS,
  MAX_VALUE_LENGTH,
  createCustomRequestHeadersHook,
  requestTargetOrigin,
  savedCustomRequestHeaders,
  validateCustomRequestHeaders,
} = require("../src/custom_request_headers");
const { registerLocalhostCors } = require("../src/localhost_cors");

const SERVER = "https://omnigent.example.test";

describe("validateCustomRequestHeaders", () => {
  it("trims names and values and drops blank rows", () => {
    assert.deepEqual(
      validateCustomRequestHeaders([
        { name: " X-Route-Selector ", value: " instance-7 " },
        { name: "", value: "  " },
      ]),
      { ok: true, headers: [{ name: "X-Route-Selector", value: "instance-7" }] },
    );
  });

  it("accepts an empty list, which clears the saved headers", () => {
    assert.deepEqual(validateCustomRequestHeaders([]), { ok: true, headers: [] });
  });

  for (const [label, input, error] of [
    ["a value that isn't a list", { name: "X-A", value: "1" }, "Headers must be a list."],
    ["a value with no name", [{ name: "", value: "1" }], "Enter a header name."],
    ["a name with no value", [{ name: "X-A", value: " " }], "Enter a value for X-A."],
    [
      "a name with a space",
      [{ name: "X A", value: "1" }],
      '"X A" is not a valid header name. Use letters, digits and dashes.',
    ],
    [
      "a name with a colon",
      [{ name: "X-A:", value: "1" }],
      '"X-A:" is not a valid header name. Use letters, digits and dashes.',
    ],
    [
      "a line break in a value",
      [{ name: "X-A", value: "1\r\nX-B: 2" }],
      "The value for X-A contains a control character.",
    ],
    [
      "a tab in a value",
      [{ name: "X-A", value: "1\t2" }],
      "The value for X-A contains a control character.",
    ],
    [
      "a value past the length cap",
      [{ name: "X-A", value: "v".repeat(MAX_VALUE_LENGTH + 1) }],
      `The value for X-A can be at most ${MAX_VALUE_LENGTH} characters.`,
    ],
    [
      "the same name twice in different case",
      [
        { name: "X-A", value: "1" },
        { name: "x-a", value: "2" },
      ],
      "x-a is listed more than once.",
    ],
    ["a credential header", [{ name: "Authorization", value: "Bearer t" }], null],
    ["the cookie header", [{ name: "cookie", value: "a=b" }], null],
    ...[
      "Host",
      "Origin",
      "Referer",
      "Accept-Encoding",
      "Expect",
      "Keep-Alive",
      "TE",
      "Proxy-Connection",
      "Proxy-Authorization",
    ].map((name) => [`${name}, which the network stack sets`, [{ name, value: "x" }], null]),
    ["a browser-controlled header", [{ name: "Sec-Fetch-Site", value: "none" }], null],
  ]) {
    it(`rejects ${label}`, () => {
      const result = validateCustomRequestHeaders(input);
      assert.equal(result.ok, false);
      if (error !== null) assert.equal(result.error, error);
      else assert.match(result.error, /^The .+ header can't be set here\.$/);
    });
  }

  it("rejects more headers than the cap", () => {
    const rows = Array.from({ length: MAX_HEADERS + 1 }, (_, i) => ({
      name: `X-H${i}`,
      value: "1",
    }));
    assert.deepEqual(validateCustomRequestHeaders(rows), {
      ok: false,
      error: `You can set at most ${MAX_HEADERS} headers.`,
    });
    assert.equal(validateCustomRequestHeaders(rows.slice(0, MAX_HEADERS)).ok, true);
  });
});

describe("savedCustomRequestHeaders", () => {
  it("returns nothing for a missing or corrupt setting", () => {
    for (const saved of [undefined, null, "X-A: 1", { name: "X-A", value: "1" }, 7]) {
      assert.deepEqual(savedCustomRequestHeaders(saved), []);
    }
  });

  it("skips unusable hand-edited rows and keeps the rest", () => {
    assert.deepEqual(
      savedCustomRequestHeaders([
        { name: "X-Route-Selector", value: "instance-7" },
        null,
        "X-B: 2",
        { name: "Cookie", value: "a=b" },
        { name: "X-C", value: 3 },
        { name: "x-route-selector", value: "duplicate" },
        { name: "X-D", value: "4" },
      ]),
      [
        { name: "X-Route-Selector", value: "instance-7" },
        { name: "X-D", value: "4" },
      ],
    );
  });
});

describe("requestTargetOrigin", () => {
  it("maps a socket to the origin of the page that opens it", () => {
    assert.equal(requestTargetOrigin(`${SERVER}/v1/sessions`), SERVER);
    assert.equal(requestTargetOrigin("wss://omnigent.example.test/v1/stream"), SERVER);
    assert.equal(requestTargetOrigin("ws://localhost:6767/v1/stream"), "http://localhost:6767");
    assert.equal(requestTargetOrigin("file:///app/setup/index.html"), null);
    assert.equal(requestTargetOrigin("not a url"), null);
  });
});

describe("createCustomRequestHeadersHook", () => {
  const headers = [{ name: "X-Route-Selector", value: "instance-7" }];
  const hook = (active = headers) =>
    createCustomRequestHeadersHook({
      getHeaders: () => active,
      isServerOrigin: (origin) => origin === SERVER,
    });

  it("adds the headers to a request bound for a connected server", () => {
    assert.deepEqual(
      hook()({ url: `${SERVER}/v1/sessions`, requestHeaders: { Accept: "application/json" } }),
      { Accept: "application/json", "X-Route-Selector": "instance-7" },
    );
  });

  it("sends a header whose name an object would treat specially", () => {
    const sent = createCustomRequestHeadersHook({
      getHeaders: () => [{ name: "__proto__", value: "1" }],
      isServerOrigin: () => true,
    })({ url: `${SERVER}/v1/sessions`, requestHeaders: {} });
    assert.deepEqual(Object.entries(sent), [["__proto__", "1"]]);
  });

  it("adds them to the server's WebSocket handshake", () => {
    assert.deepEqual(hook()({ url: "wss://omnigent.example.test/v1/stream", requestHeaders: {} }), {
      "X-Route-Selector": "instance-7",
    });
  });

  it("replaces the request's own header of the same name, whatever its case", () => {
    assert.deepEqual(
      hook()({
        url: `${SERVER}/v1/sessions`,
        requestHeaders: { "x-route-selector": "from-page", Accept: "*/*" },
      }),
      { Accept: "*/*", "X-Route-Selector": "instance-7" },
    );
  });

  it("leaves requests to any other site untouched", () => {
    for (const url of [
      "https://third-party.example.test/script.js",
      "https://omnigent.example.test.attacker.example/",
      "http://omnigent.example.test/v1/sessions",
      "http://localhost:8080/callback",
    ]) {
      assert.equal(hook()({ url, requestHeaders: {} }), null, url);
    }
  });

  it("leaves every request untouched when no headers are active", () => {
    assert.equal(hook([])({ url: `${SERVER}/v1/sessions`, requestHeaders: {} }), null);
  });
});

describe("registerLocalhostCors request-headers hook", () => {
  function fakeSession() {
    const registered = {};
    const record =
      (event) =>
      (...args) => {
        const listener = args.pop();
        registered[event] = { filter: args[0] ?? null, listener };
      };
    return {
      registered,
      webRequest: {
        onBeforeSendHeaders: record("beforeSendHeaders"),
        onHeadersReceived: record("headersReceived"),
        onCompleted: record("completed"),
        onErrorOccurred: record("errorOccurred"),
      },
    };
  }

  function send(ses, details) {
    let answer;
    ses.registered.beforeSendHeaders.listener(details, (response) => {
      answer = response;
    });
    return answer;
  }

  function receive(ses, details) {
    let answer;
    ses.registered.headersReceived.listener(details, (response) => {
      answer = response;
    });
    return answer;
  }

  it("keeps the localhost-only registration when no hook is given", () => {
    const ses = fakeSession();
    registerLocalhostCors(ses, () => true);
    assert.deepEqual(ses.registered.beforeSendHeaders.filter.urls, [
      "http://localhost/*",
      "https://localhost/*",
      "http://127.0.0.1/*",
      "https://127.0.0.1/*",
      "http://[::1]/*",
      "https://[::1]/*",
    ]);
    assert.deepEqual(send(ses, { id: 1, url: "http://localhost:8080/", requestHeaders: {} }), {});
  });

  it("widens the registration and applies the hook's headers", () => {
    const ses = fakeSession();
    const hook = createCustomRequestHeadersHook({
      getHeaders: () => [{ name: "X-Route-Selector", value: "instance-7" }],
      isServerOrigin: (origin) => origin === SERVER,
    });
    registerLocalhostCors(ses, () => true, undefined, hook);

    assert.deepEqual(ses.registered.beforeSendHeaders.filter.urls, [
      "http://*/*",
      "https://*/*",
      "ws://*/*",
      "wss://*/*",
    ]);
    assert.deepEqual(
      send(ses, { id: 1, url: `${SERVER}/v1/sessions`, requestHeaders: { Accept: "*/*" } }),
      { requestHeaders: { Accept: "*/*", "X-Route-Selector": "instance-7" } },
    );
    assert.deepEqual(
      send(ses, { id: 2, url: "https://third-party.example.test/", requestHeaders: {} }),
      {},
    );
  });

  it("widens the registration only to the hook's URL patterns when given", () => {
    const ses = fakeSession();
    const hook = (details) => ({ ...details.requestHeaders, Authorization: "Bearer app" });
    registerLocalhostCors(ses, () => true, undefined, hook, ["https://*.example.test/*"]);

    assert.deepEqual(ses.registered.beforeSendHeaders.filter.urls, [
      "http://localhost/*",
      "https://localhost/*",
      "http://127.0.0.1/*",
      "https://127.0.0.1/*",
      "http://[::1]/*",
      "https://[::1]/*",
      "https://*.example.test/*",
    ]);
    assert.deepEqual(send(ses, { id: 1, url: "https://app.example.test/", requestHeaders: {} }), {
      requestHeaders: { Authorization: "Bearer app" },
    });
  });

  it("still admits only localhost targets into CORS once widened", () => {
    const ses = fakeSession();
    registerLocalhostCors(
      ses,
      (origin) => origin === SERVER,
      undefined,
      () => null,
    );
    const requestHeaders = { Origin: SERVER };

    // A trusted page calling another site: the widened listener sees it, but
    // its response must not be given CORS headers.
    send(ses, { id: 1, url: "https://third-party.example.test/api", requestHeaders });
    assert.deepEqual(
      receive(ses, { id: 1, method: "GET", url: "https://third-party.example.test/api" }),
      {},
    );

    send(ses, { id: 2, url: "http://localhost:8080/api", requestHeaders });
    const widened = receive(ses, {
      id: 2,
      method: "GET",
      url: "http://localhost:8080/api",
      responseHeaders: {},
    });
    assert.deepEqual(widened.responseHeaders["Access-Control-Allow-Origin"], [SERVER]);
  });
});
