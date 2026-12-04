"use strict";

const { describe, it, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const net = require("node:net");
const { EventEmitter } = require("node:events");
const {
  createPortForwards,
  portForwardCloseMessage,
  validateRelayUrl,
  isValidPort,
  INTERNAL_ORIGIN,
  NO_COOKIE_BEARER,
} = require("../src/portForwards");

const SERVER = "https://server.example.com";
const SESSION = "session-1";
const HOST = "host-1";

function relayUrl(port, sessionId = SESSION) {
  return `wss://server.example.com/v1/sessions/${sessionId}/resources/ports/${port}/connect`;
}

/** A `ws`-shaped fake: the test drives open/close/message by hand. */
class FakeWebSocket extends EventEmitter {
  static instances = [];

  constructor(url, options) {
    super();
    this.url = url;
    this.options = options;
    this.sent = [];
    this.readyState = 0;
    this.closed = false;
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.readyState = 3;
    this.emit("close", 1000, Buffer.from(""));
  }

  simulateOpen() {
    this.readyState = 1;
    this.emit("open");
  }

  simulateClose(code, reason = "") {
    this.readyState = 3;
    this.emit("close", code, Buffer.from(reason));
  }

  simulateMessage(data) {
    this.emit("message", Buffer.from(data));
  }
}

const tick = () =>
  new Promise((resolve) => {
    setTimeout(resolve, 0);
  });

function freePort() {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}

describe("port forwards", () => {
  afterEach(() => {
    FakeWebSocket.instances = [];
  });

  it("validates ports and relay URLs", () => {
    assert.equal(isValidPort(3000), true);
    assert.equal(isValidPort(0), false);
    assert.equal(isValidPort(65536), false);
    assert.equal(isValidPort(3000.5), false);
    assert.equal(isValidPort("3000"), false);
    validateRelayUrl(relayUrl(3000), SERVER, SESSION, 3000);
    validateRelayUrl(`${relayUrl(3000)}?omnigent_slice_key=${HOST}`, SERVER, SESSION, 3000);
    assert.throws(
      () => validateRelayUrl(relayUrl(3000), SERVER, SESSION, 5173),
      /isn't this session's port-forward route/,
    );
    assert.throws(
      () => validateRelayUrl(relayUrl(3000), "https://other.example.com", SESSION, 3000),
      /isn't on this window's server/,
    );
    assert.throws(
      () =>
        validateRelayUrl(
          "https://server.example.com/v1/sessions/session-1/resources/ports/3000/connect",
          SERVER,
          SESSION,
          3000,
        ),
      /isn't a WebSocket URL/,
    );
  });

  it("maps relay close codes to user-facing messages", () => {
    assert.match(portForwardCloseMessage(4407), /Nothing is listening/);
    assert.match(portForwardCloseMessage(4406), /can't be forwarded/);
    assert.match(portForwardCloseMessage(1008), /not allowed/);
    assert.match(portForwardCloseMessage(1013), /isn't reachable/);
    assert.match(portForwardCloseMessage(9999, "boom"), /boom/);
    assert.match(portForwardCloseMessage(undefined), /closed unexpectedly/);
  });

  it("starts a forward, probes, and remaps a busy local port", async () => {
    const port = await freePort();
    const blocker = net.createServer();
    await new Promise((resolve) => {
      blocker.listen(port, "127.0.0.1", resolve);
    });
    const manager = createPortForwards({
      WebSocket: FakeWebSocket,
      getBearerToken: async () => "cookie-jwt",
    });
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      assert.equal(FakeWebSocket.instances.length, 1);
      FakeWebSocket.instances[0].simulateOpen();
      const forward = await started;
      assert.equal(forward.status, "active");
      assert.equal(forward.listening, true);
      assert.equal(forward.localPort, port + 1);
      assert.equal(forward.remotePort, port);
      // The probe's relay used the session cookie as the Bearer token.
      assert.equal(FakeWebSocket.instances[0].options.headers.Authorization, "Bearer cookie-jwt");
      assert.equal(FakeWebSocket.instances[0].options.headers.Origin, INTERNAL_ORIGIN);
      // Starting the same session+port again returns the existing forward.
      const again = await manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      assert.equal(again.id, forward.id);
      assert.equal(FakeWebSocket.instances.length, 1);
      assert.equal(manager.list().length, 1);
      assert.equal(manager.stop(forward.id), true);
      assert.equal(manager.list().length, 0);
      assert.equal(manager.stop(forward.id), false);
    } finally {
      manager.closeAll();
      blocker.close();
    }
  });

  it("starts with a 4407 probe: listening stays up but reports not-listening", async () => {
    const port = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances[0].simulateClose(4407);
      const forward = await started;
      assert.equal(forward.status, "active");
      assert.equal(forward.listening, false);
      assert.match(forward.error, /Nothing is listening/);
      // A later connection re-dials: the dev server starting after the
      // forward still works, and the panel flips to listening.
      const client = net.connect(forward.localPort, "127.0.0.1");
      await new Promise((resolve) => {
        client.once("connect", resolve);
      });
      await tick();
      assert.equal(FakeWebSocket.instances.length, 2);
      FakeWebSocket.instances[1].simulateOpen();
      await tick();
      assert.equal(manager.list()[0].listening, true);
      assert.equal(manager.list()[0].error, null);
      client.destroy();
    } finally {
      manager.closeAll();
    }
  });

  it("refuses to start on an auth-denied probe and binds nothing", async () => {
    const port = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances[0].simulateClose(1008, "not authorized");
      await assert.rejects(started, /not allowed/);
      assert.equal(manager.list().length, 0);
      // Nothing is listening on the requested port.
      const probe = net.connect(port, "127.0.0.1");
      await new Promise((resolve) => {
        probe.once("error", resolve);
      });
    } finally {
      manager.closeAll();
    }
  });

  it("rejects an invalid port before dialing anything", async () => {
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    await assert.rejects(
      manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: 70000,
        relayUrl: relayUrl(70000),
        serverUrl: SERVER,
      }),
      /between 1 and 65535/,
    );
    assert.equal(FakeWebSocket.instances.length, 0);
    manager.closeAll();
  });

  it("pumps bytes both ways, one relay per connection", async () => {
    const port = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances[0].simulateOpen();
      const forward = await started;
      const received = [];
      const client = net.connect(forward.localPort, "127.0.0.1");
      client.on("data", (data) => received.push(data.toString()));
      await new Promise((resolve) => {
        client.once("connect", resolve);
      });
      await tick();
      assert.equal(FakeWebSocket.instances.length, 2);
      const relay = FakeWebSocket.instances[1];
      relay.simulateOpen();
      client.write("GET / HTTP/1.1\r\n\r\n");
      await tick();
      assert.equal(relay.sent.length, 1);
      assert.match(relay.sent[0].toString(), /GET \//);
      relay.simulateMessage("HTTP/1.1 200 OK\r\n\r\nhello");
      await new Promise((resolve) => {
        setTimeout(resolve, 10);
      });
      assert.equal(received.join(""), "HTTP/1.1 200 OK\r\n\r\nhello");
      assert.equal(manager.list()[0].connections, 1);
      client.destroy();
      await tick();
      assert.equal(manager.list()[0].connections, 0);
    } finally {
      manager.closeAll();
    }
  });

  it("buffers bytes sent before the relay opens, then flushes them in order", async () => {
    const port = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances[0].simulateOpen();
      const forward = await started;
      const client = net.connect(forward.localPort, "127.0.0.1");
      await new Promise((resolve) => {
        client.once("connect", resolve);
      });
      await tick();
      assert.equal(FakeWebSocket.instances.length, 2);
      const relay = FakeWebSocket.instances[1];
      // The client sends immediately, while the relay is still opening.
      client.write("GET / HTTP/1.1\r\n");
      client.write("Host: example\r\n\r\n");
      await tick();
      assert.equal(relay.sent.length, 0, "nothing may be dropped or sent early");
      relay.simulateOpen();
      await tick();
      // Node may coalesce the two writes into one data chunk; what matters
      // is that both arrive, in order, once the relay opens.
      assert.equal(relay.sent.join(""), "GET / HTTP/1.1\r\nHost: example\r\n\r\n");
      // Data sent after the relay opens still goes straight through.
      client.write("after");
      await tick();
      assert.equal(relay.sent.join(""), "GET / HTTP/1.1\r\nHost: example\r\n\r\nafter");
      client.destroy();
    } finally {
      manager.closeAll();
    }
  });

  it("stops forwards by session and by window scope", async () => {
    const portA = await freePort();
    const portB = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    const openForward = async (scope, sessionId, port) => {
      const started = manager.start({
        scope,
        sessionId,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port, sessionId),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances.at(-1).simulateOpen();
      return started;
    };
    try {
      await openForward("win-1", SESSION, portA);
      await openForward("win-1", "session-2", portB);
      await openForward("win-2", SESSION, portA);
      assert.equal(manager.list().length, 3);
      assert.equal(manager.stopForSession("win-1", SESSION), true);
      assert.equal(manager.list().length, 2);
      assert.equal(manager.stopForSession("win-1", SESSION), false);
      assert.equal(manager.stopForScope("win-2"), true);
      assert.equal(manager.list().length, 1);
      assert.equal(manager.list()[0].sessionId, "session-2");
    } finally {
      manager.closeAll();
    }
  });

  it("notifies listeners on start and stop", async () => {
    const port = await freePort();
    const manager = createPortForwards({ WebSocket: FakeWebSocket });
    const seen = [];
    const unsubscribe = manager.onChanged((forwards) => seen.push(forwards.length));
    try {
      const started = manager.start({
        scope: "win-1",
        sessionId: SESSION,
        hostId: HOST,
        remotePort: port,
        relayUrl: relayUrl(port),
        serverUrl: SERVER,
      });
      await tick();
      FakeWebSocket.instances[0].simulateOpen();
      const forward = await started;
      manager.stop(forward.id);
      assert.deepEqual(seen, [1, 0]);
    } finally {
      unsubscribe();
      manager.closeAll();
    }
  });

  it("lists listening ports with the cookie Bearer token and no Origin", async () => {
    const calls = [];
    const token = "cookie-jwt";
    const fakeFetch = async (url, options) => {
      calls.push({ url, options });
      return {
        ok: true,
        status: 200,
        json: async () => ({ ports: [8080, 3000, 3000] }),
      };
    };
    const manager = createPortForwards({
      fetch: fakeFetch,
      getBearerToken: async () => token,
    });
    const ports = await manager.listListeningPorts({ serverUrl: SERVER, sessionId: SESSION });
    assert.deepEqual(ports, [3000, 8080]);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "https://server.example.com/v1/sessions/session-1/resources/ports");
    assert.equal(calls[0].options.headers.Authorization, `Bearer ${token}`);
    assert.equal(calls[0].options.headers.Origin, undefined);
  });

  it("lists listening ports with the placeholder Bearer token when signed out", async () => {
    const calls = [];
    const fakeFetch = async (url, options) => {
      calls.push({ url, options });
      return { ok: true, status: 200, json: async () => ({ ports: [] }) };
    };
    const manager = createPortForwards({ fetch: fakeFetch });
    assert.deepEqual(
      await manager.listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      [],
    );
    assert.equal(calls[0].options.headers.Authorization, `Bearer ${NO_COOKIE_BEARER}`);
  });

  it("maps list-listening-ports failures to user-facing messages", async () => {
    const managerFor = (status, body) =>
      createPortForwards({
        fetch: async () => ({ ok: false, status, json: async () => body }),
      });
    await assert.rejects(
      managerFor(403).listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /not allowed to list listening ports/,
    );
    await assert.rejects(
      managerFor(404).listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /isn't known to the server/,
    );
    await assert.rejects(
      managerFor(502).listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /isn't reachable/,
    );
    await assert.rejects(
      managerFor(500).listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /HTTP 500/,
    );
  });

  it("rejects a malformed listening-ports body", async () => {
    const manager = createPortForwards({
      fetch: async () => ({ ok: true, status: 200, json: async () => ({ ports: ["3000"] }) }),
    });
    await assert.rejects(
      manager.listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /couldn't be read/,
    );
    const noPorts = createPortForwards({
      fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
    });
    await assert.rejects(
      noPorts.listListeningPorts({ serverUrl: SERVER, sessionId: SESSION }),
      /couldn't be read/,
    );
  });
});
