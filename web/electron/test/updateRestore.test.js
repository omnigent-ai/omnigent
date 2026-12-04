const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  UPDATE_RESTORE_KEY,
  takeUpdateRestore,
  updateRestoreTarget,
} = require("../src/updateRestore");

describe("updateRestoreTarget", () => {
  it("records the in-app route of a window on its server", () => {
    assert.deepEqual(
      updateRestoreTarget("https://server.example", "https://server.example/c/abc?tab=diff#m1"),
      { serverUrl: "https://server.example", path: "/c/abc?tab=diff#m1" },
    );
  });

  it("records the route below a mounted server", () => {
    assert.deepEqual(
      updateRestoreTarget("https://server.example/app/", "https://server.example/app/c/abc"),
      { serverUrl: "https://server.example/app/", path: "/c/abc" },
    );
  });

  it("skips home, sign-in, panel, foreign and serverless pages", () => {
    for (const [serverUrl, url] of [
      ["https://server.example", "https://server.example/"],
      ["https://server.example", "https://server.example/login"],
      ["https://server.example", "https://idp.example/authorize"],
      ["https://server.example/app", "https://server.example/other/c/abc"],
      [null, "https://server.example/c/abc"],
    ]) {
      assert.equal(updateRestoreTarget(serverUrl, url), null, `${serverUrl} ${url}`);
    }
  });
});

describe("takeUpdateRestore", () => {
  it("returns the recorded route once for the server this launch opens", () => {
    const settings = {
      server_url: "https://server.example",
      [UPDATE_RESTORE_KEY]: { serverUrl: "https://server.example", path: "/c/abc" },
    };

    assert.deepEqual(takeUpdateRestore(settings, "https://server.example"), {
      serverUrl: "https://server.example",
      path: "/c/abc",
    });
    assert.equal(Object.hasOwn(settings, UPDATE_RESTORE_KEY), false);
    assert.equal(settings.server_url, "https://server.example");
  });

  it("drops a route for another server or a malformed record", () => {
    for (const recorded of [
      { serverUrl: "https://other.example", path: "/c/abc" },
      { serverUrl: "https://server.example", path: "c/abc" },
      { serverUrl: "https://server.example" },
      "garbage",
    ]) {
      const settings = { [UPDATE_RESTORE_KEY]: recorded };
      assert.equal(takeUpdateRestore(settings, "https://server.example"), null);
      assert.equal(Object.hasOwn(settings, UPDATE_RESTORE_KEY), false);
    }
    assert.equal(
      takeUpdateRestore(
        { [UPDATE_RESTORE_KEY]: { serverUrl: "https://server.example", path: "/c/abc" } },
        null,
      ),
      null,
    );
  });
});
