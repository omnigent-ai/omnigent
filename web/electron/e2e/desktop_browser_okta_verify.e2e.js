// Real Electron: a Browser-tab sign-in page hands its Okta Verify link to a stand-in OS
// link handler, and cross-origin frames' links are refused. Linux only (see SKIP).
"use strict";

const { it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { desktopDepsAvailable, saveRecording, startDisplayCapture } = require("./desktopHarness");
const { startDesignBackend, eventually } = require("./desktopDesignPromptHarness");
const { launchThisMachineDesktop, openSessionBrowserTab } = require("./desktopBrowserTabHarness");
const {
  startFakeOktaVerifyPage,
  OKTA_VERIFY_LINK,
  CROSS_ORIGIN_FRAME_LINK,
  REDIRECT_FRAME_LINK,
} = require("./fixtures/fakeOktaVerifyPage");
const { OKTA_VERIFY_INTERVAL_MS } = require("../src/oktaVerify");

const deps = desktopDepsAvailable();
const RECORDING = Boolean(process.env.OMNIGENT_DESKTOP_RECORD_DIR);
const SCHEME = new URL(OKTA_VERIFY_LINK).protocol;
// The stand-in link handler is an xdg-open on PATH, which only Linux consults.
const SKIP =
  process.platform !== "linux"
    ? "needs Linux, whose link handler the test replaces"
    : !deps.ok && `missing deps: ${deps.missing.join(", ")}`;
const WATCH_MS = 10_000;
// Longer than the app's Okta Verify interval, so the click is a new hand-off.
const OPENER_INTERVAL_MS = OKTA_VERIFY_INTERVAL_MS + 500;

const sleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
const pause = (ms = 3_000) => sleep(RECORDING ? ms : 0);

// Preload that traces Okta Verify navigations with their frame origins, openExternal
// permission checks, and blocked-navigation reports, without changing any of them.
function writeLaunchObserver(scratch) {
  const observer = path.join(scratch, "observe-okta-verify.cjs");
  const registryModule = path.resolve(__dirname, "../src/browserViewRegistry.js");
  fs.writeFileSync(
    observer,
    `
    const { app } = require("electron");
    const registryModule = require(${JSON.stringify(registryModule)});
    const scheme = ${JSON.stringify(SCHEME)};
    global.oktaVerifyTrace = [];
    const trace = (event) => global.oktaVerifyTrace.push({ at: Date.now(), ...event });
    app.on("session-created", (session) => {
      const install = session.setPermissionRequestHandler.bind(session);
      session.setPermissionRequestHandler = (handler) =>
        install(handler && ((contents, permission, callback, details) =>
          handler(contents, permission, (granted) => {
            if (permission === "openExternal") {
              trace({ kind: "openExternal permission", url: details.externalURL, granted });
            }
            callback(granted);
          }, details)));
    });
    app.on("web-contents-created", (_event, contents) => {
      for (const name of ["will-navigate", "will-frame-navigate", "will-redirect"]) {
        contents.on(name, (event, url) => {
          const target = typeof url === "string" ? url : event.url;
          if (String(target).startsWith(scheme)) {
            trace({
              kind: name,
              url: target,
              isMainFrame: event.isMainFrame,
              frameOrigin: event.frame?.origin,
              initiatorOrigin: event.initiator?.origin,
            });
          }
        });
      }
    });
    const create = registryModule.createBrowserViewRegistry;
    registryModule.createBrowserViewRegistry = (options) =>
      create({
        ...options,
        sendToRenderer: (channel, payload) => {
          if (channel === "browser-nav-blocked") {
            trace({ kind: channel, url: payload.url, error: payload.error });
          }
          return options.sendToRenderer(channel, payload);
        },
      });
  `,
  );
  return observer;
}

// A stand-in for the system link handler (xdg-open) that logs every link it receives.
function writeLinkHandler(scratch) {
  const bin = path.join(scratch, "bin");
  const log = path.join(scratch, "opened-links.log");
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, "xdg-open"), `#!/bin/sh\nprintf '%s\\n' "$1" >> "${log}"\n`, {
    mode: 0o755,
  });
  const opened = () => (fs.existsSync(log) ? fs.readFileSync(log, "utf8").split("\n") : []);
  return { bin, opened: () => opened().filter(Boolean) };
}

async function withOktaVerifyDesktop(name, journey) {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "omni-okta-verify-"));
  const recordDir = RECORDING
    ? process.env.OMNIGENT_DESKTOP_RECORD_DIR
    : path.join(scratch, "recordings");
  // Kept out of the session workspace so the app's file list shows only the session's files.
  const tooling = fs.mkdtempSync(path.join(os.tmpdir(), "omni-okta-verify-tooling-"));
  const handler = writeLinkHandler(tooling);
  const signIn = await startFakeOktaVerifyPage();
  let backend;
  let desktop;
  let display;
  try {
    backend = await startDesignBackend(scratch);
    ({ desktop } = await launchThisMachineDesktop({
      backend,
      scratch,
      recordDir,
      preload: [writeLaunchObserver(tooling)],
      env: { PATH: `${handler.bin}${path.delimiter}${process.env.PATH}` },
      displayCapture: false,
    }));
    const { electronApp } = desktop;
    await electronApp.evaluate(({ shell }, link) => shell.openExternal(link), `${SCHEME}/control`);
    await eventually(
      () => handler.opened().includes(`${SCHEME}/control`),
      "the app's own link hand-off to reach the link handler",
      WATCH_MS,
    );
    console.log(JSON.stringify({ productSessionId: backend.sessionId }));
    fs.mkdirSync(recordDir, { recursive: true });
    display = startDisplayCapture(recordDir, process.env.DISPLAY);
    console.log(JSON.stringify({ displayCaptureStartedAt: Date.now() }));
    await journey({ ...desktop, backend, signIn, handler });
  } finally {
    try {
      await display?.stop();
      if (desktop) {
        await desktop.window.unrouteAll({ behavior: "wait" }).catch(() => {});
        await desktop.electronApp.close().catch(() => {});
        await desktop.stopDisplayCapture().catch(() => {});
        console.log(saveRecording(recordDir, name));
        fs.rmSync(desktop.userDataDir, { recursive: true, force: true });
      }
    } finally {
      if (backend) await backend.close();
      await signIn.close();
      fs.rmSync(scratch, { recursive: true, force: true });
      fs.rmSync(tooling, { recursive: true, force: true });
    }
  }
}

async function clickOpenOktaVerify({ electronApp, signIn, handler }) {
  const launches = () => handler.opened().filter((url) => url === OKTA_VERIFY_LINK);
  const page = await eventually(
    () =>
      electronApp
        .context()
        .pages()
        .find((candidate) => new URL(candidate.url()).pathname === signIn.verifyPath),
    "the Okta Verify step in the Browser tab",
  );
  const button = page.getByRole("button", { name: "Open Okta Verify" });
  await button.waitFor();
  await eventually(
    () => launches().length === 1,
    "the sign-in page's own Okta Verify launch to reach the link handler",
    WATCH_MS,
  );
  await sleep(OPENER_INTERVAL_MS);
  await pause();
  await button.click();
  await eventually(
    () => launches().length === 2,
    '"Open Okta Verify" to launch Okta Verify again',
    WATCH_MS,
  );
  // The page retries the link after the click; the app opens Okta Verify once per interval.
  await sleep(1_000);
  assert.equal(launches().length, 2);
  const trace = await electronApp.evaluate(() => global.oktaVerifyTrace);
  const pageEvents = trace.filter((event) => event.url === OKTA_VERIFY_LINK);
  assert.ok(
    pageEvents.some((event) => event.isMainFrame === false),
    "the page's own hidden frame tried Okta Verify",
  );
  assert.deepEqual(
    pageEvents.filter((event) => !event.kind.startsWith("will-")),
    [],
    "no sign-in page link was blocked or sent to a permission check",
  );
  await pause(4_500);
  return page;
}

async function refuseCrossOriginFrameLinks({ electronApp, signIn, handler }, page) {
  // Past the interval, so only the origin check can keep the frames' links from the OS.
  await sleep(OPENER_INTERVAL_MS);
  await page.evaluate(
    (sources) => {
      for (const src of sources) {
        const frame = document.createElement("iframe");
        frame.style.display = "none";
        frame.src = src;
        document.body.append(frame);
      }
    },
    [signIn.crossOriginFrameUrl, signIn.redirectFrameUrl],
  );
  const traced = (kind, url) => async () =>
    (await electronApp.evaluate(() => global.oktaVerifyTrace)).find(
      (event) => event.kind === kind && event.url === url,
    );
  const frameEvent = await eventually(
    traced("will-frame-navigate", CROSS_ORIGIN_FRAME_LINK),
    "the cross-origin frame's Okta Verify link to reach the Browser tab",
    WATCH_MS,
  );
  assert.equal(frameEvent.frameOrigin, new URL(signIn.crossOriginFrameUrl).origin);
  const redirectEvent = await eventually(
    traced("will-redirect", REDIRECT_FRAME_LINK),
    "a cross-origin frame's redirect to Okta Verify to reach the Browser tab",
    WATCH_MS,
  );
  assert.equal(redirectEvent.isMainFrame, false);
  await sleep(1_000);
  assert.deepEqual(
    handler.opened().filter((url) => [CROSS_ORIGIN_FRAME_LINK, REDIRECT_FRAME_LINK].includes(url)),
    [],
    "no cross-origin frame's Okta Verify link is handed to the OS",
  );
}

it(
  "opens Okta Verify from a sign-in page the agent opened in the Browser tab",
  { skip: SKIP, timeout: 180_000 },
  () =>
    withOktaVerifyDesktop("browser-okta-verify-agent", async (desktop) => {
      const { window, backend, signIn } = desktop;
      await openSessionBrowserTab(window, backend.serverUrl, backend.sessionId);
      const scripted = await fetch(`${backend.mockUrl}/mock/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          key: "gpt-4o-mini",
          responses: [
            {
              tool_calls: [
                {
                  call_id: "open-grafana",
                  name: "browser_navigate",
                  arguments: JSON.stringify({ url: signIn.grafanaUrl }),
                },
              ],
            },
            { text: "Grafana wants you to sign in with Okta Verify." },
          ],
        }),
        signal: AbortSignal.timeout(30_000),
      });
      assert.equal(scripted.ok, true, "the mock model accepts the scripted turn");
      const composer = window.getByRole("textbox", { name: "Message the agent" });
      await composer.click();
      await composer.pressSequentially("Open the Grafana dashboard", { delay: RECORDING ? 40 : 0 });
      await composer.press("Enter");
      await refuseCrossOriginFrameLinks(desktop, await clickOpenOktaVerify(desktop));
    }),
);

it(
  "opens Okta Verify from a sign-in page the user opened in the Browser tab",
  { skip: SKIP, timeout: 180_000 },
  () =>
    withOktaVerifyDesktop("browser-okta-verify-address-bar", async (desktop) => {
      const { window, backend, signIn } = desktop;
      await openSessionBrowserTab(window, backend.serverUrl, backend.sessionId);
      const bar = window.getByRole("textbox", { name: "Address bar" });
      await bar.click();
      await bar.pressSequentially(signIn.grafanaUrl, { delay: RECORDING ? 40 : 0 });
      await bar.press("Enter");
      await clickOpenOktaVerify(desktop);
    }),
);
