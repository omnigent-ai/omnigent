// Tests for src/databricksFrontDoor.js, run with `node --test`.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  createDatabricksHostIdentities,
  connectedWorkspacesBehind,
  pageWorkspaceId,
  parseHostIdentity,
  CONFIG_PATH,
  KNOWN_TTL_MS,
  UNKNOWN_TTL_MS,
  MAX_CACHED_HOSTS,
  MAX_CONFIG_BYTES,
  ANSWER_BUDGET_MS,
} = require("../src/databricksFrontDoor");

const FRONT = "https://front.example.com";
const WORKSPACE_1 = "https://workspace-1.example.com";
const WORKSPACE_2 = "https://workspace-2.example.com";
const OTHER_ACCOUNT = "https://workspace-9.example.com";

const CONFIGS = {
  [FRONT]: { host_type: "unified", account_id: "account-a" },
  [WORKSPACE_1]: { host_type: "workspace", account_id: "account-a", workspace_id: "111" },
  [WORKSPACE_2]: { host_type: "workspace", account_id: "account-a", workspace_id: 222 },
  [OTHER_ACCOUNT]: { host_type: "workspace", account_id: "account-b", workspace_id: "999" },
};

/** Hosts that answer with `configs`, recording every request made. */
function hosts(configs = CONFIGS, options = {}) {
  const requests = [];
  const clock = { now: 0 };
  const identities = createDatabricksHostIdentities({
    isDatabricksHost: (origin) => origin.endsWith(".example.com"),
    fetchFn: async (url, init) => {
      requests.push({ url, init });
      const config = configs[new URL(url).origin];
      if (config === undefined) return new Response("", { status: 404 });
      return new Response(typeof config === "string" ? config : JSON.stringify(config));
    },
    now: () => clock.now,
    ...options,
  });
  return { ...identities, requests, clock };
}

describe("parseHostIdentity", () => {
  it("reads a workspace's and a shared host's statement about themselves", () => {
    assert.deepEqual(parseHostIdentity(CONFIGS[WORKSPACE_1]), {
      hostType: "workspace",
      accountId: "account-a",
      workspaceId: "111",
    });
    assert.deepEqual(parseHostIdentity(CONFIGS[FRONT]), {
      hostType: "unified",
      accountId: "account-a",
      workspaceId: null,
    });
  });

  it("makes nothing of a document that names no account, or holds odd ids", () => {
    for (const config of [
      null,
      "text",
      {},
      { host_type: "workspace" },
      { host_type: "workspace", account_id: "a b" },
      { host_type: "workspace", account_id: "account-a", workspace_id: "1/2" },
    ]) {
      assert.equal(parseHostIdentity(config), null, JSON.stringify(config));
    }
  });
});

describe("createDatabricksHostIdentities", () => {
  it("asks a host once, without credentials or redirects, and remembers the answer", async () => {
    const h = hosts();
    assert.equal((await h.identityOf(WORKSPACE_1)).workspaceId, "111");
    assert.equal((await h.identityOf(WORKSPACE_1)).workspaceId, "111");
    assert.equal(h.requests.length, 1);
    assert.equal(h.requests[0].url, `${WORKSPACE_1}${CONFIG_PATH}`);
    assert.equal(h.requests[0].init.credentials, "omit");
    assert.equal(h.requests[0].init.redirect, "error");

    h.clock.now = KNOWN_TTL_MS + 1;
    await h.identityOf(WORKSPACE_1);
    assert.equal(h.requests.length, 2);
  });

  it("never contacts a host that isn't a Databricks one", async () => {
    const h = hosts();
    for (const origin of ["https://attacker.test", "http://127.0.0.1:8080", "not a url"]) {
      // oxlint-disable-next-line no-await-in-loop -- one origin at a time
      assert.equal(await h.identityOf(origin), null);
    }
    assert.deepEqual(h.requests, []);
  });

  it("treats a host that fails, or answers nonsense, as unknown and asks again later", async () => {
    const h = hosts({ [FRONT]: "<html>sign in</html>" });
    assert.equal(await h.identityOf(FRONT), null);
    assert.equal(await h.identityOf(WORKSPACE_1), null);
    await h.identityOf(FRONT);
    assert.equal(h.requests.length, 2);

    h.clock.now = UNKNOWN_TTL_MS + 1;
    await h.identityOf(FRONT);
    assert.equal(h.requests.length, 3);

    const failing = hosts(CONFIGS, {
      fetchFn: async () => {
        throw new TypeError("fetch failed");
      },
    });
    assert.equal(await failing.identityOf(FRONT), null);
  });

  it("stops reading an answer that is too long, counted in bytes", async () => {
    let pulled = 0;
    const endless = () =>
      new Response(
        new ReadableStream({
          pull(controller) {
            pulled += 1;
            controller.enqueue(new Uint8Array(4096));
          },
        }),
      );
    const h = hosts(CONFIGS, { fetchFn: async () => endless() });
    assert.equal(await h.identityOf(FRONT), null);
    // It gave up soon after the limit instead of reading on.
    assert.ok(pulled <= MAX_CONFIG_BYTES / 4096 + 3, `read ${pulled} chunks`);

    // Two-byte characters: under the limit counted as characters, over it counted as bytes.
    const padded = JSON.stringify({ ...CONFIGS[FRONT], note: "é".repeat(MAX_CONFIG_BYTES * 0.75) });
    assert.ok(padded.length < MAX_CONFIG_BYTES);
    assert.equal(await hosts({ [FRONT]: padded }).identityOf(FRONT), null);
  });

  it("gives up on a host that doesn't answer in time", async (t) => {
    // The deadline's own timer doesn't keep the process alive, and this host opens no socket.
    const keepAlive = setTimeout(() => {}, 5000);
    t.after(() => clearTimeout(keepAlive));
    let signal;
    const h = hosts(CONFIGS, {
      fetchTimeoutMs: 50,
      fetchFn: (_url, init) => {
        signal = init.signal;
        return new Promise((_resolve, reject) => {
          init.signal.addEventListener("abort", () => reject(init.signal.reason));
        });
      },
    });
    assert.equal(await h.identityOf(FRONT), null);
    assert.equal(signal.aborted, true);
  });

  it("keeps a bounded number of hosts, however many pages ask", async () => {
    const h = hosts({});
    for (let i = 0; i < MAX_CACHED_HOSTS + 10; i += 1) {
      // oxlint-disable-next-line no-await-in-loop -- sequential to fill the cache in order
      await h.identityOf(`https://host-${i}.example.com`);
    }
    const before = h.requests.length;
    // The first host asked was dropped to make room, so it is asked again.
    await h.identityOf("https://host-0.example.com");
    assert.equal(h.requests.length, before + 1);
    // A recent one is still remembered.
    await h.identityOf(`https://host-${MAX_CACHED_HOSTS + 9}.example.com`);
    assert.equal(h.requests.length, before + 1);
  });
});

describe("connectedWorkspacesBehind", () => {
  it("finds the connected workspaces of the account a shared host serves", async () => {
    const h = hosts();
    assert.deepEqual(
      await connectedWorkspacesBehind(
        FRONT,
        [WORKSPACE_1, OTHER_ACCOUNT, WORKSPACE_2],
        h.identityOf,
      ),
      [
        { origin: WORKSPACE_1, workspaceId: "111" },
        { origin: WORKSPACE_2, workspaceId: "222" },
      ],
    );
  });

  it("finds none behind a host that isn't a shared one, or that names another account", async () => {
    const h = hosts();
    assert.deepEqual(await connectedWorkspacesBehind(FRONT, [OTHER_ACCOUNT], h.identityOf), []);
    assert.deepEqual(await connectedWorkspacesBehind(FRONT, [], h.identityOf), []);

    // A page that isn't on a shared host makes the app ask none of its servers about themselves.
    const cold = hosts();
    for (const page of ["https://attacker.test", WORKSPACE_1, "https://unknown.example.com"]) {
      assert.deepEqual(
        // oxlint-disable-next-line no-await-in-loop -- one page at a time
        await connectedWorkspacesBehind(page, [WORKSPACE_2, OTHER_ACCOUNT], cold.identityOf),
        [],
        page,
      );
    }
    assert.deepEqual(
      cold.requests.map((request) => new URL(request.url).origin),
      [WORKSPACE_1, "https://unknown.example.com"],
    );
  });

  it("answers within its budget when hosts are slow, and from memory the next time", async () => {
    // The whole answer must fit in the 1.5 s a page gives the app.
    assert.ok(ANSWER_BUDGET_MS < 1500);
    const slow = (ms) => ({
      fetchFn: async (url) => {
        await new Promise((resolve) => {
          setTimeout(resolve, ms);
        });
        return new Response(JSON.stringify(CONFIGS[new URL(url).origin]));
      },
    });
    const expected = [{ origin: WORKSPACE_1, workspaceId: "111" }];

    // Nothing remembered: the shared host and the workspace each take 300 ms, one after the other.
    const h = hosts(CONFIGS, slow(300));
    const started = Date.now();
    assert.deepEqual(await connectedWorkspacesBehind(FRONT, [WORKSPACE_1], h.identityOf, 100), []);
    // Answered when the budget ran out, well before either host had.
    assert.ok(Date.now() - started < 280);
    // The lookups carried on, so the same question is now answered from memory.
    await new Promise((resolve) => {
      setTimeout(resolve, 700);
    });
    const again = Date.now();
    assert.deepEqual(
      await connectedWorkspacesBehind(FRONT, [WORKSPACE_1], h.identityOf, 100),
      expected,
    );
    assert.ok(Date.now() - again < 90);

    // What was remembered has expired: asked afresh, still within the budget.
    h.clock.now = KNOWN_TTL_MS + 1;
    assert.deepEqual(await connectedWorkspacesBehind(FRONT, [WORKSPACE_1], h.identityOf, 100), []);
    // With room in the budget, a slow first answer is still an answer.
    const roomy = hosts(CONFIGS, slow(20));
    assert.deepEqual(
      await connectedWorkspacesBehind(FRONT, [WORKSPACE_1], roomy.identityOf, 5000),
      expected,
    );
  });

  it("takes a connected host's word only for itself", async () => {
    // A host that claims to be a workspace of the account, but states no workspace id.
    const h = hosts({
      ...CONFIGS,
      [WORKSPACE_1]: { host_type: "workspace", account_id: "account-a" },
      [WORKSPACE_2]: { host_type: "unified", account_id: "account-a" },
    });
    assert.deepEqual(
      await connectedWorkspacesBehind(FRONT, [WORKSPACE_1, WORKSPACE_2], h.identityOf),
      [],
    );
  });
});

describe("pageWorkspaceId", () => {
  it("reads the workspace id from the page's own address only", () => {
    assert.equal(pageWorkspaceId(FRONT, `${FRONT}/ml/c/abc?o=111`), "111");
    assert.equal(pageWorkspaceId(FRONT, `${FRONT}/ml/c/abc?x=1&o=222#frag`), "222");
    for (const pageUrl of [
      undefined,
      42,
      "not a url",
      `${FRONT}/ml/c/abc`,
      `${FRONT}/ml/c/abc?o=`,
      `${FRONT}/ml/c/abc?o=1%2F2`,
      // Another host's address could have been made up by the page.
      "https://elsewhere.example.com/c/abc?o=111",
      `${FRONT.replace("https", "http")}/c/abc?o=111`,
    ]) {
      assert.equal(pageWorkspaceId(FRONT, pageUrl), null, String(pageUrl));
    }
  });
});
