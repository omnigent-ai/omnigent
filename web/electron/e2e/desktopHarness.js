// Recording harness for the Omnigent desktop shell (Electron).
//
// Every OTHER e2e recording lane is a pytest-playwright test under
// tests/e2e_ui/, because the bug lives in the SPA and pytest-playwright's
// `--video` films the browser page. The desktop shell is different: the bug
// lives in the Electron main process (window-open policy, the dead-end 401
// fallback, in-window IdP rendering, session-expiry reload), which a browser
// page never exercises. Python Playwright also has NO Electron API
// (`_electron` is JS-only), so this lane can't ride the Python suite at all.
//
// So this is the desktop analog of tests/e2e_ui/auth/_oidc_server.py: a small
// JS harness that (1) spawns the same mock-LLM + `omnigent server` pair the
// Python suite spawns, and (2) launches the REAL packaged main process via
// Playwright's `_electron.launch({ recordVideo })`, so the recorded video is
// the actual desktop window — the setup page, the connect, and the shell (or
// the failure) a desktop user sees — not a browser tab standing in for it.
//
// Requires `electron` and `playwright` on disk (both are heavy and NOT in the
// web-test CI path); see e2e/README.md. Callers that can't satisfy those skip
// gracefully via `desktopDepsAvailable()`.

"use strict";

const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");
const http = require("node:http");

const applicationsByWindow = new WeakMap();

/** Repo root: web/electron/e2e → ../../.. */
const REPO_ROOT = path.resolve(__dirname, "..", "..", "..");
/** The Electron app package root (its package.json `main` is src/main.js). */
const APP_ROOT = path.resolve(__dirname, "..");
/** The SPA the server serves; the Python suite builds it into here too. */
const WEB_UI_DIST = path.join(REPO_ROOT, "omnigent", "server", "static", "web-ui");
/** The mock LLM server the Python suite drives, reused verbatim. */
const MOCK_LLM_SERVER = path.join(
  REPO_ROOT,
  "tests",
  "server",
  "integration",
  "mock_llm_server.py",
);

/** The Python interpreter used to run the server + mock (override for venvs). */
const PYTHON = process.env.OMNIGENT_PYTHON || "python3";

/** Worktree-first PYTHONPATH for spawned python processes: the repo root plus
 * its local SDK packages (`omnigent_client` lives in sdks/python-client, and
 * the server imports it at startup), ahead of whatever the ambient env has —
 * ambient entries may be relative and break when cwd is web/electron. */
const PYTHON_PATH = [
  REPO_ROOT,
  path.join(REPO_ROOT, "sdks", "python-client"),
  path.join(REPO_ROOT, "sdks", "ui"),
  process.env.PYTHONPATH || "",
].join(path.delimiter);

/** A minimal agent spec, mirroring conftest's _TEST_AGENT_YAML. The
 * ``executor.harness`` is required (the spec loader rejects the spec without
 * it), so keep the shape in sync with the Python suite's fixture. */
const TEST_AGENT_YAML = `name: hello_world
prompt: You are a friendly assistant. Say hello and answer questions.

executor:
  model: gpt-4o-mini
  harness: openai-agents

os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
`;

// Generous: a cold `omnigent server` boot on a loaded CI box can exceed 30s.
const HEALTH_TIMEOUT_MS = 120_000;
const HEALTH_POLL_MS = 500;

/**
 * Whether the two heavy runtime deps this lane needs are importable. Callers
 * (e.g. the example test) skip when false instead of failing, so a checkout
 * without them stays green.
 *
 * @returns {{ ok: boolean, missing: string[] }}
 */
function desktopDepsAvailable() {
  const missing = [];
  for (const dep of ["playwright", "electron"]) {
    try {
      require.resolve(dep);
    } catch {
      missing.push(dep);
    }
  }
  return { ok: missing.length === 0, missing };
}

/** Sleep `ms` milliseconds. Block body so the Promise executor returns nothing. */
function sleep(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}

/** Resolve a free TCP port by binding to :0 and reading it back. */
function findFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

/** GET a URL, resolving the status code (or rejecting on connect error). */
function httpStatus(url) {
  return new Promise((resolve, reject) => {
    const req = http.get(url, (res) => {
      res.resume(); // drain
      resolve(res.statusCode);
    });
    req.on("error", reject);
    req.setTimeout(2000, () => req.destroy(new Error("timeout")));
  });
}

/** Poll `url` until it returns 200 or the deadline passes. */
async function waitForHealthy(url, label, logPath) {
  const deadline = Date.now() + HEALTH_TIMEOUT_MS;
  let lastError = "not polled yet";
  // Health polling is inherently sequential — each probe must await the prior
  // one and the backoff between them; parallelizing defeats the purpose.
  /* oxlint-disable no-await-in-loop */
  while (Date.now() < deadline) {
    try {
      if ((await httpStatus(url)) === 200) return;
    } catch (err) {
      lastError = `${err && err.code ? err.code : err}`;
    }
    await sleep(HEALTH_POLL_MS);
  }
  /* oxlint-enable no-await-in-loop */
  const log = logPath && fs.existsSync(logPath) ? fs.readFileSync(logPath, "utf8") : "";
  throw new Error(
    `${label} not healthy within ${HEALTH_TIMEOUT_MS / 1000}s at ${url} ` +
      `(last_error=${lastError}).\n${log.slice(-3000)}`,
  );
}

/**
 * Spawn the mock-LLM server and an `omnigent server` wired to it, mirroring
 * the env + argv of tests/e2e_ui/conftest.py's `mock_llm_server` +
 * `live_server` fixtures (so the desktop shell talks to the same fake backend
 * the Python lanes do — no real provider creds, deterministic replies).
 *
 * The caller MUST have built the SPA into WEB_UI_DIST first (see README): the
 * server serves it from there, and building it lazily under the recorder
 * starves the boot. Throws if the dist dir is missing so the failure is named,
 * not a blank window.
 *
 * @param {string} tmpDir A scratch dir for the db, artifacts, agent, and logs.
 * @param {{ env?: (serverUrl: string) => Record<string, string> }} [options]
 *   `env` adds server environment derived from the server's URL (e.g. an OIDC
 *   redirect URI), since the port is chosen here.
 * @returns {Promise<{ serverUrl: string, close: () => Promise<void> }>}
 */
async function spawnServer(tmpDir, { env: extraEnv } = {}) {
  if (!fs.existsSync(path.join(WEB_UI_DIST, "index.html"))) {
    throw new Error(
      `SPA bundle missing at ${WEB_UI_DIST}. Build it first:\n` +
        `  pnpm --filter web install && pnpm --filter web run build`,
    );
  }

  const mockPort = await findFreePort();
  const serverPort = await findFreePort();
  const mockLog = path.join(tmpDir, "mock_llm.log");
  const serverLog = path.join(tmpDir, "server.log");
  const dbPath = path.join(tmpDir, "test.db");
  const artifactDir = path.join(tmpDir, "artifacts");
  const agentYaml = path.join(tmpDir, "hello_world.yaml");
  fs.mkdirSync(artifactDir, { recursive: true });
  fs.writeFileSync(agentYaml, TEST_AGENT_YAML);

  const mockOut = fs.openSync(mockLog, "w");
  const mockProc = spawn(PYTHON, [MOCK_LLM_SERVER, String(mockPort)], {
    env: { ...process.env, PYTHONPATH: PYTHON_PATH },
    stdio: ["ignore", mockOut, mockOut],
  });
  // A bad PYTHON (ENOENT) fires 'error' async; surface it as a rejection rather
  // than an uncaught event that crashes the runner. Record it so the health
  // wait can report it instead of a bare timeout.
  let mockSpawnError = null;
  mockProc.on("error", (err) => {
    mockSpawnError = err;
  });
  const mockUrl = `http://127.0.0.1:${mockPort}`;
  try {
    await waitForHealthy(`${mockUrl}/stats`, "mock LLM server", mockLog);
  } catch (err) {
    if (mockProc.exitCode === null) mockProc.kill("SIGTERM");
    try {
      fs.closeSync(mockOut);
    } catch {
      /* already closed */
    }
    throw mockSpawnError ?? err;
  }

  const serverOut = fs.openSync(serverLog, "w");
  const serverUrl = `http://127.0.0.1:${serverPort}`;
  // Strip ambient runner/host env so a nested runner (if the journey starts a
  // host) boots clean rather than taking the zygote-fork path and hanging —
  // the same leak the Python recorder guards against. Rebuild by filtering
  // (rather than deleting keys) to keep the object shape static.
  const cleanEnv = Object.fromEntries(
    Object.entries(process.env).filter(
      ([key]) => !key.startsWith("OMNIGENT_RUNNER_") && !key.startsWith("OMNIGENT_HOST_"),
    ),
  );
  const serverProc = spawn(
    PYTHON,
    [
      "-c",
      "from omnigent.cli import main; main()",
      "server",
      "--host",
      "127.0.0.1",
      "--port",
      String(serverPort),
      "--database-uri",
      `sqlite:///${dbPath}`,
      "--artifact-location",
      artifactDir,
      "--agent",
      agentYaml,
    ],
    {
      env: {
        ...cleanEnv,
        PYTHONPATH: PYTHON_PATH,
        OPENAI_BASE_URL: `${mockUrl}/v1`,
        OPENAI_API_KEY: "mock-key",
        ANTHROPIC_API_KEY: "",
        OMNIGENT_WEB_UI_DIST: WEB_UI_DIST,
        ...extraEnv?.(serverUrl),
      },
      stdio: ["ignore", serverOut, serverOut],
    },
  );
  let serverSpawnError = null;
  serverProc.on("error", (err) => {
    serverSpawnError = err;
  });

  const close = async () => {
    for (const proc of [serverProc, mockProc]) {
      if (proc.exitCode === null) {
        proc.kill("SIGTERM");
      }
    }
    // Give them a moment; escalate is left to process teardown.
    await sleep(200);
    try {
      fs.closeSync(serverOut);
    } catch {
      /* already closed */
    }
    try {
      fs.closeSync(mockOut);
    } catch {
      /* already closed */
    }
  };

  try {
    await waitForHealthy(`${serverUrl}/health`, "omnigent server", serverLog);
  } catch (err) {
    await close();
    throw serverSpawnError ?? err;
  }
  return { serverUrl, mockUrl, close };
}

/** Whether ffmpeg is on PATH — needed for the composited display capture. */
function ffmpegAvailable() {
  try {
    return spawnSync("ffmpeg", ["-version"], { stdio: "ignore" }).status === 0;
  } catch {
    return false;
  }
}

/**
 * Record the composited X display into `recordDir` as a `display@*.webm`.
 * Playwright's per-page `recordVideo` screencasts each webContents separately,
 * so `WebContentsView` content composited over the shell window never appears
 * in the window's own clip. Grabbing the display films what a user actually
 * sees — the window WITH its embedded views — so `saveRecording` can promote
 * it as the primary clip.
 *
 * @param {string} recordDir Directory the capture is written into.
 * @param {string} display The X display to grab (e.g. ":99").
 * @returns {{ stop: () => Promise<void> } | null} Null when capture can't run.
 */
function startDisplayCapture(recordDir, display) {
  if (!display || !ffmpegAvailable()) return null;
  const out = path.join(recordDir, `display@${Date.now()}.webm`);
  const proc = spawn(
    "ffmpeg",
    [
      "-v",
      "error",
      "-f",
      "x11grab",
      "-framerate",
      "10",
      // No -video_size: x11grab defaults to the full desktop, which always
      // contains the shell window wherever it was placed.
      "-i",
      display,
      "-c:v",
      "libvpx",
      "-b:v",
      "1M",
      "-deadline",
      "realtime",
      "-cpu-used",
      "8",
      "-y",
      out,
    ],
    { stdio: ["pipe", "ignore", "ignore"] },
  );
  // ENOENT etc. fires async; a failed capture just leaves no/empty output and
  // saveRecording falls back to the per-page clips.
  proc.on("error", () => {});
  const stop = () =>
    new Promise((resolve) => {
      if (proc.exitCode !== null) {
        resolve();
        return;
      }
      const hardKill = setTimeout(() => proc.kill("SIGKILL"), 5_000);
      proc.on("close", () => {
        clearTimeout(hardKill);
        resolve();
      });
      try {
        // 'q' asks ffmpeg to finalize the file cleanly (SIGINT can truncate).
        proc.stdin.write("q");
        proc.stdin.end();
      } catch {
        proc.kill("SIGINT");
      }
    });
  return { stop };
}

/**
 * Launch the real desktop shell (Electron main process) under Playwright with
 * video recording on, in an isolated userData dir so it never touches the
 * developer's real settings. Optionally pre-seed a saved `server_url` so the
 * app boots straight onto the server (skipping the setup page) — for a bug
 * whose failure is PAST connect. Omit it to film the connect journey itself.
 *
 * @param {object} opts
 * @param {string} opts.recordDir Directory the .webm video is written into.
 * @param {string} [opts.serverUrl] Pre-seed settings.json's server_url with
 *   this, so the shell auto-connects on launch.
 * @param {string} [opts.userDataDir] Override the isolated userData dir
 *   (defaults to a fresh temp dir).
 * @param {Record<string, string>} [opts.env] Extra environment for the app,
 *   e.g. a scratch `HOME` so credential files stay out of the real one.
 * @param {string[]} [opts.preload] Modules the main process requires before
 *   `main.js`, e.g. a stand-in system browser that must exist from launch.
 * @param {boolean} [opts.displayCapture] `false` skips the display capture, for a
 *   journey that starts its own once setup is done.
 * @param {boolean} [opts.pageVideo] `false` skips Playwright's per-page clips when the display
 *   capture runs, for environments where page recording stops `file://` pages loading.
 * @param {boolean} [opts.waitForShell] `false` returns right after launch with
 *   `window: null`, for journeys whose shell may never load a page.
 * @returns {Promise<{ electronApp: import("playwright").ElectronApplication,
 *   window: import("playwright").Page | null, userDataDir: string,
 *   stopDisplayCapture: () => Promise<void> }>} `stopDisplayCapture` must be
 *   awaited before `saveRecording` (it finalizes the composited capture; a
 *   no-op when no display capture ran).
 */
async function launchDesktop(opts) {
  const { _electron: electron } = require("playwright");
  const userDataDir = opts.userDataDir || fs.mkdtempSync(path.join(os.tmpdir(), "omni-desktop-"));
  fs.mkdirSync(userDataDir, { recursive: true });
  if (opts.serverUrl) {
    // Seed both profile locations, matching main.js's development userData path.
    for (const profile of [userDataDir, path.join(userDataDir, "Omnigent Dev")]) {
      fs.mkdirSync(profile, { recursive: true });
      fs.writeFileSync(
        path.join(profile, "settings.json"),
        JSON.stringify({ server_url: opts.serverUrl }, null, 2),
      );
    }
  }
  fs.mkdirSync(opts.recordDir, { recursive: true });

  // Development builds derive userData from appData, overriding --user-data-dir.
  // Redirect both before main.js loads so tests cannot touch a developer profile.
  const profileBootstrap = path.join(userDataDir, "isolate-profile.cjs");
  fs.writeFileSync(
    profileBootstrap,
    `require("electron").app.setPath("appData", ${JSON.stringify(userDataDir)});\n` +
      `const mod = require(${JSON.stringify(path.join(APP_ROOT, "src/browserViewRegistry.js"))});\n` +
      `const create = mod.createBrowserViewRegistry;\n` +
      `global.omnigentTestBrowserRegistries = [];\n` +
      `mod.createBrowserViewRegistry = (...args) => { const registry = create(...args); global.omnigentTestBrowserRegistries.push(registry); return registry; };\n`,
  );
  const preloads = (opts.preload ?? []).flatMap((file) => ["-r", file]);
  const args = ["-r", profileBootstrap, ...preloads, APP_ROOT, `--user-data-dir=${userDataDir}`];
  // Headless-Linux / CI hardening, gated on the same env var the Python e2e_ui
  // suite uses (conftest.browser_type_launch_args). Under xvfb — and especially
  // as root or in a container — Electron's Chromium refuses to start without
  // --no-sandbox, and --disable-dev-shm-usage avoids the tiny /dev/shm a
  // container gives it. Off by default so local (macOS/dev) runs are unchanged.
  // xvfb has no GPU, and a launch whose GL init stalls paints no frame at all, so
  // actionability checks never see the element as stable; composite in software.
  if (process.env.OMNIGENT_PW_NO_SANDBOX) {
    args.push("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu");
  }

  // Film the composited display (window + embedded WebContentsViews) alongside
  // Playwright's per-page clips: the per-page screencast of the shell window
  // omits any WebContentsView composited over it, so on its own the "desktop
  // recording" would silently drop the very content a journey renders inside
  // an embedded browser view. The display capture becomes the primary clip in
  // saveRecording; the per-page clips remain as context.
  const displayCapture =
    opts.displayCapture === false ? null : startDisplayCapture(opts.recordDir, process.env.DISPLAY);

  const stopDisplayCapture = async () => {
    if (displayCapture) await displayCapture.stop();
  };

  let electronApp;
  try {
    electronApp = await electron.launch({
      args,
      // Without a display capture, page video is the only recording left.
      ...(opts.pageVideo === false && displayCapture
        ? {}
        : { recordVideo: { dir: opts.recordDir } }),
      // Dev builds read dev-app-update.yml and would try to reach the update
      // endpoint; a version override keeps the app off the update path.
      env: { ...process.env, OMNIGENT_DESKTOP_VERSION_OVERRIDE: "999.0.0", ...opts.env },
    });
  } catch (err) {
    await stopDisplayCapture();
    throw err;
  }
  // Journeys whose shell window may never commit a document locate it themselves.
  if (opts.waitForShell === false) {
    return { electronApp, window: null, userDataDir, stopDisplayCapture };
  }
  // If locating the shell fails after launch succeeds, close the app so the
  // Electron process isn't orphaned (the caller never got a handle to close).
  let window;
  try {
    // Native overlays can appear before the shell. Wait for its loaded page
    // instead of treating the first WebContents as the application window.
    const deadline = Date.now() + 20_000;
    for (;;) {
      window = electronApp.windows().find((page) => {
        const url = page.url();
        return (
          /^https?:/.test(url) ||
          /\/setup\/index\.html/.test(url) ||
          /\/server-selector-v2\/server-selector-v2\.html/.test(url)
        );
      });
      if (window) break;
      if (Date.now() > deadline) {
        const urls = electronApp.windows().map((page) => page.url());
        throw new Error(`Desktop shell window did not load; saw: ${JSON.stringify(urls)}`);
      }
      // oxlint-disable-next-line no-await-in-loop -- Wait for the shell's navigation.
      await sleep(50);
    }
  } catch (err) {
    await electronApp.close().catch(() => {});
    await stopDisplayCapture();
    throw err;
  }
  applicationsByWindow.set(window, electronApp);
  return { electronApp, window, userDataDir, stopDisplayCapture };
}

/**
 * After the Electron app has closed (which flushes the video) and
 * `stopDisplayCapture` resolved, rename the recorded clip(s) to stable names
 * at `recordDir`'s root. Two kinds of raw clips exist: `display@*.webm` (the
 * composited display capture — the window WITH its embedded views, i.e. what a
 * user sees) and `page@<hash>.webm` (Playwright's per-webContents screencasts:
 * the shell window, plus any OAuth popup / in-window IdP `WebContentsView`).
 * ALL clips are kept — the subject of a popup/IdP bug is the popup, which is
 * often shorter/smaller than the main window, so we must not delete by size.
 * Only raw names are renamed; already-named clips from a prior `saveRecording`
 * are left alone, so calling twice is safe.
 *
 * The composited display capture (when present) becomes the primary
 * `<name>.webm` — it is the only clip guaranteed to show embedded browser-view
 * content. Without one, the largest per-page clip (usually the main window) is
 * promoted instead. Remaining clips become `<name>-2.webm`, `<name>-3.webm`, …
 * in descending-size order. When multiple clips exist, inspect each and point
 * the handoff at the one that shows the failure (see e2e/README.md).
 *
 * Call this AFTER `electronApp.close()` and `await stopDisplayCapture()`.
 *
 * @param {string} recordDir The dir passed to `launchDesktop`.
 * @param {string} name Stable base name, e.g. `"before-connect"` (no suffix).
 * @returns {string[]} Absolute paths of the saved `.webm`(s), primary first;
 *   empty when no video was produced.
 */
function saveRecording(recordDir, name) {
  if (!fs.existsSync(recordDir)) return [];
  // Only the raw files this launch wrote; leave anything already renamed
  // (from a prior call) untouched so repeat calls don't clobber. Zero-byte
  // files (a capture that never got a frame) are dropped.
  const rawOf = (prefix) =>
    fs
      .readdirSync(recordDir)
      .filter((f) => f.startsWith(prefix) && f.endsWith(".webm"))
      .map((f) => path.join(recordDir, f))
      .filter((p) => fs.statSync(p).isFile() && fs.statSync(p).size > 0)
      .sort((a, b) => fs.statSync(b).size - fs.statSync(a).size);
  // The display capture films the composited app (views included), so it is
  // the primary; per-page clips follow, largest first.
  const raw = [...rawOf("display@"), ...rawOf("page@")];
  if (raw.length === 0) return [];
  const saved = [];
  raw.forEach((clip, i) => {
    const dest = path.join(recordDir, i === 0 ? `${name}.webm` : `${name}-${i + 1}.webm`);
    fs.renameSync(clip, dest);
    saved.push(dest);
  });
  return saved;
}

async function desktopBrowserWindow(window) {
  const application = applicationsByWindow.get(window);
  if (!application) throw new Error("Unknown desktop test window");
  return application.browserWindow(window);
}

/** Main-process test setup; this capability is never exposed to a renderer. */
async function execInBrowserView(window, conversationId, js) {
  const electronApp = applicationsByWindow.get(window);
  if (!electronApp) throw new Error("Unknown desktop test window");
  return electronApp.evaluate(
    async (_electron, { conversationId: viewId, js: script }) => {
      const entry = global.omnigentTestBrowserRegistries
        .map((registry) => registry.get(viewId))
        .find(Boolean);
      if (!entry) return { ok: false, error: "No browser view" };
      try {
        const result = await entry.view.webContents.executeJavaScript(script, false);
        return { ok: true, result };
      } catch (error) {
        return { ok: false, error: String(error) };
      }
    },
    { conversationId, js },
  );
}

/** Create a local fixture through main's test driver, outside renderer IPC. */
async function openBrowserFixture(window, conversationId, url) {
  const application = applicationsByWindow.get(window);
  if (!application) throw new Error("Unknown desktop test window");
  return application.evaluate(
    (_electron, { conversationId: viewId, url: target }) => {
      const registry = global.omnigentTestBrowserRegistries[0];
      const { ok, error } = registry.openOrNavigate(viewId, target, {
        x: 40,
        y: 80,
        width: 900,
        height: 520,
      });
      return { ok, error };
    },
    { conversationId, url },
  );
}

module.exports = {
  desktopBrowserWindow,
  execInBrowserView,
  openBrowserFixture,
  APP_ROOT,
  REPO_ROOT,
  WEB_UI_DIST,
  PYTHON_PATH,
  desktopDepsAvailable,
  findFreePort,
  spawnServer,
  launchDesktop,
  saveRecording,
  startDisplayCapture,
};
