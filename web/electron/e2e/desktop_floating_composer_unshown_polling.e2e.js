// The floating New Agent panel is built hidden ahead of its first open. Until it's shown, its page
// may fetch what it needs once, but must not keep polling the server; once shown, it polls as usual.
//
// The real shell builds the panel only on macOS, so a preload reports macOS to main.js and keeps
// the ⇧⌘Space handler; the test presses the shortcut through it. Another turns off Playwright's
// focus emulation for the panel, so its page sees its real focus. Everything else is real: main.js,
// the panel window's options and preload, the server and its built SPA.
//
// Run from web/electron after building the SPA:
//   OMNIGENT_PW_NO_SANDBOX=1 xvfb-run -a node --test e2e/desktop_floating_composer_unshown_polling.e2e.js
// OMNIGENT_DESKTOP_RECORD_DIR keeps each request's time, window and route as requests.json.

"use strict";

const { it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { desktopDepsAvailable, launchDesktop, spawnServer } = require("./desktopHarness");

const RECORD_DIR = process.env.OMNIGENT_DESKTOP_RECORD_DIR;
const deps = desktopDepsAvailable();
const PANEL_PATH = "/compose/floating";
const SHORTCUT = "CommandOrControl+Shift+Space";
/** Each mounting query fetches once within this long of the page loading. */
const INITIAL_FETCH_MS = 15_000;
/** Longer than the SPA's slowest poll here (hosts, inbox and projects refetch every 60 s). */
const WATCH_MS = 80_000;
/** A query the panel polls, checked for its first fetch and for polling once shown. */
const POLLED_ROUTE = "GET /v1/hosts";

function sleep(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

async function eventually(check, label, timeoutMs = 30_000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    // oxlint-disable-next-line no-await-in-loop -- Polls one condition until it holds.
    const value = await check();
    if (value) return value;
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${label}`);
    // oxlint-disable-next-line no-await-in-loop -- Waits between checks.
    await sleep(250);
  }
}

/** Every server API request each window's page makes, with when and from which window. */
function recordRequests(electronApp) {
  const requests = [];
  const watch = (page) => {
    page.on("request", (request) => {
      const url = new URL(request.url());
      if (!url.pathname.startsWith("/v1/")) return;
      const entry = {
        at: Date.now(),
        window: new URL(page.url()).pathname === PANEL_PATH ? "panel" : "main",
        route: `${request.method()} ${url.pathname}${url.search}`,
      };
      requests.push(entry);
      // A recorded run shows each of the panel's requests as it's made.
      if (RECORD_DIR && entry.window === "panel") {
        console.log(`${new Date(entry.at).toISOString().slice(11, 19)} panel ${entry.route}`);
      }
    });
  };
  electronApp.windows().forEach(watch);
  electronApp.on("window", watch);
  return requests;
}

async function panelState(electronApp, panelPage) {
  const [visible] = await electronApp.evaluate(
    ({ BrowserWindow }, panelPath) =>
      BrowserWindow.getAllWindows()
        .filter((win) => new URL(win.webContents.getURL() || "about:blank").pathname === panelPath)
        .map((win) => win.isVisible()),
    PANEL_PATH,
  );
  const page = await panelPage.evaluate(() => ({
    visibility: document.visibilityState,
    focused: document.hasFocus(),
  }));
  return { windowVisible: visible, ...page };
}

function panelRequestsBetween(requests, from, to) {
  return requests.filter(({ window, at }) => window === "panel" && at > from && at <= to);
}

function countByRoute(requests) {
  const counts = {};
  for (const { route } of requests) counts[route] = (counts[route] ?? 0) + 1;
  return counts;
}

it(
  "a panel built ahead fetches once and polls only after it's shown",
  { skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}`, timeout: 400_000 },
  async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-floating-polling-"));
    let backend;
    let app;
    let requests = [];
    const marks = {};
    try {
      backend = await spawnServer(tmpDir, {
        env: () => ({ OMNIGENT_FEATURES: "floating_composer" }),
      });
      app = await launchDesktop({
        serverUrl: backend.serverUrl,
        recordDir: path.join(tmpDir, "pages"),
        userDataDir: path.join(tmpDir, "profile"),
        displayCapture: false,
        preload: ["reportMacPlatform.cjs", "realPanelFocus.cjs"].map((fixture) =>
          path.join(__dirname, "fixtures", fixture),
        ),
      });
      const { electronApp } = app;
      requests = recordRequests(electronApp);

      // The shell builds the panel hidden once its main window says it can render it.
      const panelPage = await eventually(
        () => electronApp.windows().find((page) => new URL(page.url()).pathname === PANEL_PATH),
        "the panel built ahead",
        60_000,
      );
      await panelPage.getByTestId("new-chat-landing-input").waitFor({ timeout: 45_000 });
      marks.built = Date.now();
      const built = await panelState(electronApp, panelPage);
      console.log("panel built:", built);
      assert.equal(built.windowVisible, false, "the panel is built hidden");
      assert.ok(
        requests.some(({ window, route }) => window === "panel" && route === POLLED_ROUTE),
        "the panel fetched what it shows before its first open",
      );

      await sleep(WATCH_MS);
      marks.shown = Date.now();
      assert.equal(
        (await panelState(electronApp, panelPage)).windowVisible,
        false,
        "nobody opened the panel",
      );
      const unshownPolls = panelRequestsBetween(
        requests,
        marks.built + INITIAL_FETCH_MS,
        marks.shown,
      );
      console.log("unshown panel, after its first fetches:", countByRoute(unshownPolls));
      assert.deepEqual(
        countByRoute(unshownPolls),
        {},
        "a panel nobody has opened polls the server",
      );

      // ⇧⌘Space, through main.js's own handler.
      await electronApp.evaluate((_electron, shortcut) => {
        const press = global.omnigentTestShortcutPresses.get(shortcut);
        if (!press) {
          const registered = [...global.omnigentTestShortcutPresses.keys()].join(", ");
          throw new Error(`main.js registered no ${shortcut}; it registered: ${registered}`);
        }
        press();
      }, SHORTCUT);
      await eventually(
        async () => (await panelState(electronApp, panelPage)).windowVisible,
        "the panel on screen",
        10_000,
      );
      console.log("panel shown:", await panelState(electronApp, panelPage));
      await sleep(WATCH_MS);
      marks.end = Date.now();
      const shownPolls = panelRequestsBetween(requests, marks.shown + INITIAL_FETCH_MS, marks.end);
      console.log("shown panel, after its first 15 s:", countByRoute(shownPolls));

      assert.ok(
        shownPolls.some(({ route }) => route === POLLED_ROUTE),
        "an open panel keeps polling",
      );
    } finally {
      if (RECORD_DIR) {
        fs.mkdirSync(RECORD_DIR, { recursive: true });
        fs.writeFileSync(
          path.join(RECORD_DIR, "requests.json"),
          JSON.stringify({ marks, requests }, null, 1),
        );
      }
      await app?.electronApp.close().catch(() => {});
      await app?.stopDisplayCapture();
      await backend?.close();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  },
);
