// Tests for the shared desktop URL helpers (src/url.js), run with
// `node --test` (no extra deps). Covers the scheme-defaulting that lets a
// pasted workspace URL (including paths copied from the browser) connect, the
// plain-http warning, and the workspace probe/expansion.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const {
  defaultSchemeFor,
  normalizeUrl,
  normalizeRecentServers,
  serverDisplayLabel,
  isPlainHttpRemote,
  normalizeSavedServerUrl,
  isDatabricksManagedServerUrl,
  isHttpsSubdomainUrl,
  isDatabricksOAuthServerUrl,
  isDatabricksAppServerUrl,
  databricksWorkspaceUiUrl,
  expandDatabricksWorkspaceUrl,
  WORKSPACE_UI_PATH,
  fetchServerManifest,
  PRE_MANIFEST_BASELINE,
  MAX_SERVER_NAME_LENGTH,
  parseManifestAuth,
  sanitizeServerName,
} = require("../src/url");

describe("defaultSchemeFor", () => {
  it("defaults remote hosts to https", () => {
    assert.equal(defaultSchemeFor("dbc-x.cloud.databricks.com/omnigent"), "https");
    assert.equal(defaultSchemeFor("example.com"), "https");
  });

  it("defaults loopback hosts to http", () => {
    assert.equal(defaultSchemeFor("localhost:6767"), "http");
    assert.equal(defaultSchemeFor("127.0.0.1:6767"), "http");
    assert.equal(defaultSchemeFor("[::1]:6767"), "http");
  });

  it("defaults unparseable input to https", () => {
    assert.equal(defaultSchemeFor("exa mple"), "https");
  });
});

describe("normalizeUrl", () => {
  it("defaults a schemeless workspace URL to https and removes its path", () => {
    assert.equal(
      normalizeUrl("dbc-12345678-abcd.cloud.databricks.com/omnigent"),
      "https://dbc-12345678-abcd.cloud.databricks.com/",
    );
  });

  it("defaults a bare remote host to https", () => {
    assert.equal(
      normalizeUrl("example.cloud.databricks.com"),
      "https://example.cloud.databricks.com/",
    );
  });

  it("defaults loopback hosts to http", () => {
    assert.equal(normalizeUrl("localhost:6767"), "http://localhost:6767/");
    assert.equal(normalizeUrl("127.0.0.1:6767"), "http://127.0.0.1:6767/");
    assert.equal(normalizeUrl("[::1]:6767"), "http://[::1]:6767/");
  });

  it("preserves an explicit scheme (even http to a remote host)", () => {
    assert.equal(normalizeUrl("http://localhost:6767"), "http://localhost:6767/");
    assert.equal(normalizeUrl("https://example.com"), "https://example.com/");
    assert.equal(normalizeUrl("http://example.com"), "http://example.com/");
  });

  it("upgrades HTTP workspace URLs before discovery and origin pinning", () => {
    assert.equal(
      normalizeUrl("http://workspace.cloud.databricks.com/omnigent?o=123"),
      "https://workspace.cloud.databricks.com/?o=123",
    );
    assert.equal(normalizeUrl("http://ws.azuredatabricks.net"), "https://ws.azuredatabricks.net/");
    assert.equal(normalizeUrl("http://notdatabricks.com"), "http://notdatabricks.com/");
  });

  it("preserves custom-port HTTP workspaces across connection, restore, and warning", () => {
    for (const port of [8080, 443]) {
      const origin = `http://ws.databricks.com:${port}`;
      const saved = `${origin}/omnigent?o=123`;
      assert.equal(normalizeUrl(saved), `${origin}/?o=123`);
      assert.equal(normalizeSavedServerUrl(saved), saved);
      assert.equal(normalizeSavedServerUrl(`${origin}/api/2.0/omnigent?o=123`), saved);
      assert.equal(isPlainHttpRemote(saved), true);
    }
  });

  it("still upgrades an explicit default HTTP port", () => {
    const input = "http://workspace.cloud.databricks.com:80/omnigent?o=123";
    assert.equal(normalizeUrl(input), "https://workspace.cloud.databricks.com/?o=123");
    assert.equal(
      normalizeSavedServerUrl(input),
      "https://workspace.cloud.databricks.com/omnigent?o=123",
    );
    assert.equal(isPlainHttpRemote(input), false);
  });

  it("preserves the Databricks organization while removing other URL state", () => {
    assert.equal(
      normalizeUrl(
        "  https://workspace.cloud.databricks.com/omnigent/c/123?view=chat&o=123#latest  ",
      ),
      "https://workspace.cloud.databricks.com/?o=123",
    );
  });

  it("removes every query parameter for non-Databricks hosts", () => {
    assert.equal(normalizeUrl("example.com/path?o=123&view=chat#latest"), "https://example.com/");
    assert.equal(
      normalizeUrl("https://my-app.aws.databricksapps.com/?o=123"),
      "https://my-app.aws.databricksapps.com/",
    );
  });

  it("rejects empty input", () => {
    assert.throws(() => normalizeUrl(""), /server URL is empty/);
    assert.throws(() => normalizeUrl("   "), /server URL is empty/);
  });

  it("rejects a non-http(s) scheme", () => {
    assert.throws(() => normalizeUrl("ftp://example.com"), /unsupported scheme/);
  });

  it("preserves the parser error when rejecting an invalid URL", () => {
    assert.throws(
      () => normalizeUrl("http://["),
      (error) => {
        assert.match(error.message, /invalid URL/);
        assert.ok(error.cause instanceof TypeError);
        return true;
      },
    );
  });
});

describe("normalizeRecentServers", () => {
  it("shows root URLs, preserves organizations, and deduplicates", () => {
    assert.deepEqual(
      normalizeRecentServers([
        "https://workspace.cloud.databricks.com/omnigent?o=123",
        "http://workspace.cloud.databricks.com/omnigent?o=123",
        "https://workspace.cloud.databricks.com/c/123?ignored=yes&o=123",
        "http://localhost:6767/conversation/123",
        "not a URL",
        null,
      ]),
      ["https://workspace.cloud.databricks.com/?o=123", "http://localhost:6767/"],
    );
  });

  it("returns an empty list for a malformed setting", () => {
    assert.deepEqual(normalizeRecentServers("https://example.com"), []);
  });
});

describe("serverDisplayLabel", () => {
  it("shows only the host and optional Databricks organization", () => {
    assert.equal(
      serverDisplayLabel("https://workspace.cloud.databricks.com/omnigent?o=123"),
      "workspace.cloud.databricks.com/?o=123",
    );
    assert.equal(serverDisplayLabel("http://localhost:6767/sessions"), "localhost:6767");
  });

  it("does not show organization queries for non-workspace hosts", () => {
    assert.equal(serverDisplayLabel("https://example.com/?o=123"), "example.com");
    assert.equal(
      serverDisplayLabel("https://my-app.aws.databricksapps.com/?o=123"),
      "my-app.aws.databricksapps.com",
    );
  });

  it("falls back to the raw value when the URL is invalid", () => {
    assert.equal(serverDisplayLabel("not a URL"), "not a URL");
  });
});

describe("isDatabricksManagedServerUrl", () => {
  it("accepts Databricks Apps and workspace domains, https only", () => {
    assert.equal(
      isDatabricksManagedServerUrl("https://omnigent-x-123.aws.databricksapps.com"),
      true,
    );
    assert.equal(
      isDatabricksManagedServerUrl("https://my-workspace.cloud.databricks.com/omnigent"),
      true,
    );
    assert.equal(isDatabricksManagedServerUrl("https://adb-1.2.azuredatabricks.net"), true);
    // Not Databricks-hosted, https or not:
    assert.equal(isDatabricksManagedServerUrl("https://omnigent.example.com"), false);
    assert.equal(isDatabricksManagedServerUrl("http://localhost:8000"), false);
    // A lookalike suffix must not pass, and neither may plain http:
    assert.equal(isDatabricksManagedServerUrl("https://evildatabricks.com"), false);
    assert.equal(isDatabricksManagedServerUrl("http://x.databricksapps.com"), false);
    // Junk input fails closed:
    assert.equal(isDatabricksManagedServerUrl(null), false);
    assert.equal(isDatabricksManagedServerUrl("not a url"), false);
  });
});

describe("isDatabricksOAuthServerUrl", () => {
  it("accepts only an https Databricks workspace or account host, on its default port", () => {
    for (const url of ["https://accounts.cloud.databricks.com", "https://login.databricks.com/x"]) {
      assert.equal(isDatabricksOAuthServerUrl(url), true, url);
    }
    for (const url of [
      "http://accounts.cloud.databricks.com",
      "https://accounts.cloud.databricks.com:8443",
      "https://user@accounts.cloud.databricks.com",
      "https://accounts.cloud.databricks.com.attacker.test",
      "https://evil-databricks.com",
      "https://databricks.com.attacker.test",
      "http://127.0.0.1:8080",
      "not a url",
    ]) {
      assert.equal(isDatabricksOAuthServerUrl(url), false, url);
    }
  });
});

describe("isHttpsSubdomainUrl", () => {
  it("accepts only an https subdomain of a listed domain, on its default port", () => {
    const domains = ["apps.example.test"];
    for (const url of ["https://demo-123.apps.example.test", "https://a.b.apps.example.test/x"]) {
      assert.equal(isHttpsSubdomainUrl(url, domains), true, url);
    }
    for (const url of [
      "http://demo-123.apps.example.test",
      "https://demo-123.apps.example.test:8443",
      "https://user@demo-123.apps.example.test",
      "https://apps.example.test",
      "https://demo.apps.example.test.attacker.test",
      "https://evilapps.example.test",
      "wss://demo-123.apps.example.test",
      "not a url",
    ]) {
      assert.equal(isHttpsSubdomainUrl(url, domains), false, url);
    }
  });
});

describe("isDatabricksAppServerUrl", () => {
  it("rejects workspace, apex and non-Databricks hosts", () => {
    for (const url of [
      "https://accounts.cloud.databricks.com",
      "https://databricksapps.com",
      "https://demo-123.apps.example.test",
      "not a url",
    ]) {
      assert.equal(isDatabricksAppServerUrl(url), false, url);
    }
  });
});

describe("isPlainHttpRemote", () => {
  it("does not warn for a bare remote host (now https)", () => {
    assert.equal(isPlainHttpRemote("example.databricks.com"), false);
    assert.equal(isPlainHttpRemote("dbc-x.cloud.databricks.com/omnigent"), false);
  });

  it("warns for an explicit http:// to a remote host", () => {
    assert.equal(isPlainHttpRemote("http://example.com"), true);
  });

  it("does not warn for workspace URLs that connect over HTTPS", () => {
    assert.equal(isPlainHttpRemote("http://workspace.cloud.databricks.com/omnigent?o=123"), false);
  });

  it("does not warn for loopback hosts", () => {
    assert.equal(isPlainHttpRemote("localhost:6767"), false);
    assert.equal(isPlainHttpRemote("http://localhost:6767"), false);
    assert.equal(isPlainHttpRemote("http://127.0.0.1:6767"), false);
  });

  it("does not warn for https or empty/invalid input", () => {
    assert.equal(isPlainHttpRemote("https://example.databricks.com"), false);
    assert.equal(isPlainHttpRemote(""), false);
    assert.equal(isPlainHttpRemote("ht tp://nope"), false);
  });
});

describe("normalizeSavedServerUrl", () => {
  it("upgrades saved HTTP workspaces while preserving their paths and organization", () => {
    for (const path of ["/", "/omnigent", "/omnigent/c/123"]) {
      assert.equal(
        normalizeSavedServerUrl(`http://workspace.cloud.databricks.com${path}?o=123#state`),
        `https://workspace.cloud.databricks.com${path}?o=123#state`,
      );
    }
    assert.equal(normalizeSavedServerUrl("http://localhost:6767/"), "http://localhost:6767/");
  });

  it("maps the current Databricks API mount to the UI mount", () => {
    assert.equal(
      normalizeSavedServerUrl("https://ws.cloud.databricks.com/api/2.0/omnigent"),
      "https://ws.cloud.databricks.com/omnigent",
    );
  });

  it("maps the legacy plural API mount to the current UI mount", () => {
    assert.equal(
      normalizeSavedServerUrl("https://ws.azuredatabricks.net/api/2.0/omnigents"),
      "https://ws.azuredatabricks.net/omnigent",
    );
  });

  it("handles trailing slashes while preserving port, query, and fragment", () => {
    assert.equal(
      normalizeSavedServerUrl(
        "https://ws.cloud.databricks.com:8443/api/2.0/omnigent/?o=123#conversation",
      ),
      "https://ws.cloud.databricks.com:8443/omnigent?o=123#conversation",
    );
  });

  it("leaves workspace roots and current or legacy UI mounts exact", () => {
    for (const url of [
      "https://ws.cloud.databricks.com",
      "https://ws.cloud.databricks.com/",
      "https://ws.cloud.databricks.com/omnigent?o=123#state",
      "https://ws.cloud.databricks.com/ml/omnigents",
    ]) {
      assert.equal(normalizeSavedServerUrl(url), url);
    }
  });

  it("does not rewrite matching paths on non-workspace hosts or nested paths", () => {
    for (const url of [
      "https://example.com/api/2.0/omnigent",
      "https://databricks.com.example.org/api/2.0/omnigent",
      "https://ws.cloud.databricks.com/prefix/api/2.0/omnigent",
      "ftp://ws.cloud.databricks.com/api/2.0/omnigent",
    ]) {
      assert.equal(normalizeSavedServerUrl(url), url);
    }
  });

  it("returns empty/undefined/invalid input unchanged", () => {
    assert.equal(normalizeSavedServerUrl(""), "");
    assert.equal(normalizeSavedServerUrl(undefined), undefined);
    assert.equal(normalizeSavedServerUrl("not a url"), "not a url");
  });
});

/**
 * Run `fn` with `globalThis.fetch` swapped for `stub` and `AbortSignal.timeout`
 * neutralized (no real timer), restoring both afterward.
 */
async function withFetch(stub, fn) {
  const realFetch = globalThis.fetch;
  const realTimeout = AbortSignal.timeout;
  globalThis.fetch = stub;
  AbortSignal.timeout = () => new AbortController().signal;
  try {
    return await fn();
  } finally {
    globalThis.fetch = realFetch;
    AbortSignal.timeout = realTimeout;
  }
}

/** A minimal Response stand-in exposing only `.headers.get`. */
function fakeResponse(serverHeader) {
  return { headers: { get: (name) => (name === "server" ? serverHeader : null) } };
}

describe("databricksWorkspaceUiUrl", () => {
  it("maps AWS and Azure workspace roots to /omnigent", () => {
    assert.equal(
      databricksWorkspaceUiUrl("https://ws.cloud.databricks.com/"),
      "https://ws.cloud.databricks.com/omnigent",
    );
    assert.equal(
      databricksWorkspaceUiUrl("http://ws.azuredatabricks.net"),
      "http://ws.azuredatabricks.net/omnigent",
    );
  });

  it("preserves port, query, and fragment", () => {
    assert.equal(
      databricksWorkspaceUiUrl("https://ws.cloud.databricks.com:8443/?o=123#page"),
      "https://ws.cloud.databricks.com:8443/omnigent?o=123#page",
    );
  });

  it("matches domains only on a dot boundary", () => {
    assert.equal(databricksWorkspaceUiUrl("https://databricks.com.example.org/"), null);
    assert.equal(databricksWorkspaceUiUrl("https://notdatabricks.com/"), null);
  });

  it("does not map Databricks Apps or deliberate deep links", () => {
    assert.equal(databricksWorkspaceUiUrl("https://my-app.aws.databricksapps.com/"), null);
    assert.equal(databricksWorkspaceUiUrl("https://ws.cloud.databricks.com/somewhere"), null);
  });

  it("returns null for unsupported or invalid URLs", () => {
    assert.equal(databricksWorkspaceUiUrl("ftp://ws.cloud.databricks.com/"), null);
    assert.equal(databricksWorkspaceUiUrl("not a url"), null);
    assert.equal(databricksWorkspaceUiUrl(null), null);
  });
});

describe("expandDatabricksWorkspaceUrl", () => {
  it("normalizes a pasted workspace path and expands to the canonical UI mount", async () => {
    const calls = [];
    await withFetch(
      async (url, opts) => {
        calls.push({ url, method: opts.method });
        return fakeResponse("databricks");
      },
      async () => {
        const normalized = normalizeUrl(
          "https://ws.cloud.databricks.com/some/copied/path?o=123#fragment",
        );
        assert.equal(normalized, "https://ws.cloud.databricks.com/?o=123");
        assert.equal(WORKSPACE_UI_PATH, "/omnigent");
        assert.equal(
          await expandDatabricksWorkspaceUrl(normalized),
          "https://ws.cloud.databricks.com/omnigent?o=123",
        );
      },
    );
    // Probed the root with a HEAD request.
    assert.deepEqual(calls, [{ url: "https://ws.cloud.databricks.com/", method: "HEAD" }]);
  });

  it("leaves a non-Databricks root unchanged", async () => {
    await withFetch(
      async () => fakeResponse("nginx"),
      async () => {
        assert.equal(
          await expandDatabricksWorkspaceUrl("https://example.com"),
          "https://example.com",
        );
      },
    );
  });

  it("leaves a URL that already carries a path untouched, without probing", async () => {
    let probed = false;
    await withFetch(
      async () => {
        probed = true;
        return fakeResponse("databricks");
      },
      async () => {
        const url = "https://ws.cloud.databricks.com/omnigent";
        assert.equal(await expandDatabricksWorkspaceUrl(url), url);
      },
    );
    assert.equal(probed, false);
  });

  it("leaves a Databricks Apps host untouched, without probing", async () => {
    let probed = false;
    await withFetch(
      async () => {
        probed = true;
        return fakeResponse("databricks");
      },
      async () => {
        const url = "https://my-app-123.aws.databricksapps.com/";
        assert.equal(await expandDatabricksWorkspaceUrl(url), url);
        assert.equal(
          await expandDatabricksWorkspaceUrl("https://databricksapps.com/"),
          "https://databricksapps.com/",
        );
      },
    );
    assert.equal(probed, false);
  });

  it("leaves a non-https URL untouched, without probing", async () => {
    let probed = false;
    await withFetch(
      async () => {
        probed = true;
        return fakeResponse("databricks");
      },
      async () => {
        assert.equal(
          await expandDatabricksWorkspaceUrl("http://localhost:6767/"),
          "http://localhost:6767/",
        );
      },
    );
    assert.equal(probed, false);
  });

  it("falls back to the input when the probe fails", async () => {
    await withFetch(
      async () => {
        throw new Error("ECONNREFUSED");
      },
      async () => {
        const url = "https://unreachable.example.com";
        assert.equal(await expandDatabricksWorkspaceUrl(url), url);
      },
    );
  });

  it("returns unparseable input unchanged", async () => {
    assert.equal(await expandDatabricksWorkspaceUrl("not a url"), "not a url");
  });
});

/** A JSON Response stand-in for the manifest fetch. */
function fakeJsonResponse(body, { ok = true, contentType = "application/json" } = {}) {
  return {
    ok,
    headers: { get: (name) => (name.toLowerCase() === "content-type" ? contentType : null) },
    json: async () => {
      if (typeof body === "string") throw new SyntaxError("Unexpected token");
      return body;
    },
  };
}

describe("fetchServerManifest", () => {
  it("reads a well-formed manifest", async () => {
    await withFetch(
      async (url) => {
        assert.equal(url, "http://localhost:6767/.well-known/omnigent.json");
        return fakeJsonResponse({
          manifest_version: 1,
          server_version: "0.6.0",
          min_desktop_version: null,
          ui: { server_picker: "sidebar" },
        });
      },
      async () => {
        const m = await fetchServerManifest("http://localhost:6767/");
        assert.equal(m.manifestVersion, 1);
        assert.equal(m.serverVersion, "0.6.0");
        assert.equal(m.minDesktopVersion, null);
        assert.equal(m.ui.server_picker, "sidebar");
      },
    );
  });

  it("treats a 404 as the pre-manifest baseline, not an error", async () => {
    // Every server older than the manifest route 404s here. This is THE
    // backwards-compat path: a new shell against an old server must connect
    // normally, so the absence resolves to a usable manifest.
    await withFetch(
      async () => fakeJsonResponse({}, { ok: false }),
      async () => {
        const m = await fetchServerManifest("http://localhost:6767/");
        assert.deepEqual(m, PRE_MANIFEST_BASELINE);
        // Fails a `>= 1` gate without the caller testing for null.
        assert.ok(!(m.manifestVersion >= 1));
      },
    );
  });

  it("ignores an HTML body from an SPA catch-all", async () => {
    // An older server without `.well-known` on its API allowlist serves
    // index.html with 200 for unknown paths. Parsing that as a manifest would
    // be worse than having none, so the content type is checked.
    await withFetch(
      async () => fakeJsonResponse("<!doctype html>", { contentType: "text/html; charset=utf-8" }),
      async () => {
        assert.deepEqual(
          await fetchServerManifest("http://localhost:6767/"),
          PRE_MANIFEST_BASELINE,
        );
      },
    );
  });

  it("falls back when the server is unreachable", async () => {
    await withFetch(
      async () => {
        throw new Error("ECONNREFUSED");
      },
      async () => {
        assert.deepEqual(
          await fetchServerManifest("http://localhost:6767/"),
          PRE_MANIFEST_BASELINE,
        );
      },
    );
  });

  it("falls back on malformed JSON", async () => {
    await withFetch(
      async () => fakeJsonResponse("{ not json"),
      async () => {
        assert.deepEqual(
          await fetchServerManifest("http://localhost:6767/"),
          PRE_MANIFEST_BASELINE,
        );
      },
    );
  });

  it("falls back when manifest_version is missing or not a number", async () => {
    // Each body swaps the process-global fetch, so the cases must run serially.
    /* oxlint-disable no-await-in-loop */
    for (const body of [{}, { manifest_version: "1" }, { manifest_version: NaN }, null, 42]) {
      await withFetch(
        async () => fakeJsonResponse(body),
        async () => {
          assert.deepEqual(
            await fetchServerManifest("http://localhost:6767/"),
            PRE_MANIFEST_BASELINE,
            `expected baseline for body ${JSON.stringify(body)}`,
          );
        },
      );
    }
    /* oxlint-enable no-await-in-loop */
  });

  it("keeps a NEWER envelope usable and preserves unknown fields", async () => {
    // The other direction: an OLD shell against a NEWER server. A bumped
    // envelope and unfamiliar ui shapes must not be rejected — the shell reads
    // what it knows and passes the rest through, which is what lets the server
    // add capabilities without waiting for shells to update.
    await withFetch(
      async () =>
        fakeJsonResponse({
          manifest_version: 99,
          server_version: "9.9.9",
          min_desktop_version: null,
          ui: { server_picker: "some-future-shape", future_thing: { nested: true } },
          brand_new_top_level_key: "ignored but harmless",
        }),
      async () => {
        const m = await fetchServerManifest("http://localhost:6767/");
        assert.equal(m.manifestVersion, 99);
        assert.ok(m.manifestVersion >= 1, "a newer envelope still passes a >=1 gate");
        assert.equal(m.ui.server_picker, "some-future-shape");
        assert.deepEqual(m.ui.future_thing, { nested: true });
      },
    );
  });

  it("coerces wrong-typed optional fields instead of failing", async () => {
    await withFetch(
      async () =>
        fakeJsonResponse({
          manifest_version: 1,
          server_version: 42,
          min_desktop_version: [],
          ui: "not-an-object",
        }),
      async () => {
        const m = await fetchServerManifest("http://localhost:6767/");
        // The envelope is valid, so the manifest is used — but each unusable
        // field degrades on its own rather than discarding the whole document.
        assert.equal(m.manifestVersion, 1);
        assert.equal(m.serverVersion, null);
        assert.equal(m.minDesktopVersion, null);
        assert.deepEqual(m.ui, {});
      },
    );
  });

  it("reads the auth block and server name", async () => {
    await withFetch(
      async () =>
        fakeJsonResponse({
          manifest_version: 1,
          auth: { mode: "oidc", session_cookie: "__Host-ap_session" },
          server_name: "Acme Engineering",
        }),
      async () => {
        const m = await fetchServerManifest("https://omni.example/");
        assert.deepEqual(m.auth, { mode: "oidc", sessionCookie: "__Host-ap_session" });
        assert.equal(m.serverName, "Acme Engineering");
      },
    );
  });

  it("leaves auth and server name null on an older server", async () => {
    await withFetch(
      async () => fakeJsonResponse({ manifest_version: 1 }),
      async () => {
        const m = await fetchServerManifest("https://omni.example/");
        assert.equal(m.auth, null);
        assert.equal(m.serverName, null);
      },
    );
  });

  it("returns the baseline for an unparseable server URL", async () => {
    assert.deepEqual(await fetchServerManifest("not a url"), PRE_MANIFEST_BASELINE);
  });

  it("requests the manifest at the origin root, ignoring any path", async () => {
    // A workspace-mounted server (…/omnigent) still serves the manifest at
    // the ORIGIN root — well-known URIs are origin-scoped by RFC 8615.
    await withFetch(
      async (url) => {
        assert.equal(url, "https://ws.example.com/.well-known/omnigent.json");
        return fakeJsonResponse({ manifest_version: 1 });
      },
      async () => {
        const m = await fetchServerManifest("https://ws.example.com/omnigent");
        assert.equal(m.manifestVersion, 1);
      },
    );
  });
});

describe("parseManifestAuth", () => {
  it("accepts each known mode", () => {
    for (const mode of ["oidc", "accounts", "header", "custom", "none"]) {
      assert.equal(parseManifestAuth({ mode, session_cookie: null }, "https://a.test")?.mode, mode);
    }
  });

  it("rejects unknown modes and non-objects", () => {
    assert.equal(parseManifestAuth({ mode: "saml" }, "https://a.test"), null);
    assert.equal(parseManifestAuth("oidc", "https://a.test"), null);
    assert.equal(parseManifestAuth(null, "https://a.test"), null);
  });

  it("keeps only the real session cookie names", () => {
    const auth = (cookie, url = "https://a.test") =>
      parseManifestAuth({ mode: "oidc", session_cookie: cookie }, url).sessionCookie;
    assert.equal(auth("__Host-ap_session"), "__Host-ap_session");
    assert.equal(auth("ap_session", "http://localhost:8000"), "ap_session");
    assert.equal(auth("session_id"), null);
    assert.equal(auth(7), null);
    // Chromium refuses a __Host- cookie on plain http.
    assert.equal(auth("__Host-ap_session", "http://localhost:8000"), null);
    assert.equal(auth("__Host-ap_session", "HTTPS://A.TEST"), "__Host-ap_session");
    assert.equal(auth("__Host-ap_session", "not a url"), null);
  });
});

describe("sanitizeServerName", () => {
  it("trims and collapses whitespace", () => {
    assert.equal(sanitizeServerName("  Acme \n  Engineering\t"), "Acme Engineering");
  });

  it("strips control, bidi, and zero-width characters", () => {
    assert.equal(sanitizeServerName("Acme\u0000\u202eevil\u2066"), "Acmeevil");
    assert.equal(sanitizeServerName("\u200fAc\u200bme\u061c\ufeff"), "Acme");
  });

  it("never cuts a character in half when capping", () => {
    const flag = "\u{1F3F3}\u{FE0F}";
    const name = sanitizeServerName("a".repeat(MAX_SERVER_NAME_LENGTH - 1) + flag + "tail");
    assert.ok(name.endsWith(flag), JSON.stringify(name));
  });

  it("caps the length by characters", () => {
    const name = sanitizeServerName("😀".repeat(MAX_SERVER_NAME_LENGTH + 10));
    assert.equal(Array.from(name).length, MAX_SERVER_NAME_LENGTH);
  });

  it("returns null for blanks and non-strings", () => {
    assert.equal(sanitizeServerName("   "), null);
    assert.equal(sanitizeServerName("\u202e"), null);
    assert.equal(sanitizeServerName(42), null);
    assert.equal(sanitizeServerName(undefined), null);
  });
});
