"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const http = require("node:http");
const { desktopDepsAvailable, saveRecording } = require("./desktopHarness");
const { startDesignBackend, eventually } = require("./desktopDesignPromptHarness");
const { launchThisMachineDesktop, openSessionBrowserTab } = require("./desktopBrowserTabHarness");

const deps = desktopDepsAvailable();
const RECORD_HANDOFFS = path.join(__dirname, "fixtures", "recordExternalHandoffs.cjs");
const RECORDING = Boolean(process.env.OMNIGENT_DESKTOP_RECORD_DIR);
const SCHEME = "com-okta-authenticator:";
// Generous margin over Chrome's ~1s external-app prompt so a slow CI runner still sees it.
const HANDOFF_WINDOW_MS = 10_000;

const pause = () =>
  new Promise((resolve) => {
    setTimeout(resolve, RECORDING ? 3_000 : 0);
  });

// The Okta Verify step: it launches the app on load and again from the button,
// through a hidden iframe (Sign-In Widget) or a top-level navigation.
const verifyPage = (launch) => `<!doctype html><title>Sign In</title>
<style>body{font:16px sans-serif;max-width:420px;margin:40px auto;text-align:center}
button{font-size:16px;padding:10px 24px;margin:12px}</style>
<h2>Connecting to</h2>
<p>Sign in with your account to access observability services prod</p>
<p><b>Click "Open Okta Verify" on the browser prompt</b></p>
<p>Didn't get a prompt?</p>
<button id="open-verify">Open Okta Verify</button>
<p>Don't have Okta Verify? Download here</p>
<p id="attempts"></p>
<script>
window.launchAttempts = [];
function openVerify(source) {
  const url = "${SCHEME}/deviceChallenge?challengeRequest=${launch}-" + source;
  window.launchAttempts.push(url);
  document.getElementById("attempts").textContent =
    "Okta Verify launch requests sent by this page: " + window.launchAttempts.length;
  ${
    launch === "iframe"
      ? `const frame = document.createElement("iframe");
  frame.style.display = "none";
  frame.src = url;
  document.body.appendChild(frame);`
      : "location.href = url;"
  }
}
document.getElementById("open-verify").addEventListener("click", () => openVerify("click"));
addEventListener("load", () => setTimeout(() => openVerify("load"), 300));
</script>`;

function writeUrlHandlerStub(scratch) {
  const bin = path.join(scratch, "bin");
  const log = path.join(scratch, "url-handler.log");
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, "xdg-open"), `#!/bin/sh\nprintf '%s\\n' "$*" >> '${log}'\n`, {
    mode: 0o755,
  });
  return { bin, log };
}

async function withVerifyDesktop(name, journey) {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "omni-external-protocol-"));
  const recordDir = RECORDING
    ? process.env.OMNIGENT_DESKTOP_RECORD_DIR
    : path.join(scratch, "recordings");
  const fixture = http.createServer((request, response) => {
    const requested = new URL(request.url, "http://localhost").searchParams.get("launch");
    const launch = requested === "top" ? "top" : "iframe";
    response.writeHead(200, { "Content-Type": "text/html", "Cache-Control": "no-store" });
    response.end(verifyPage(launch));
  });
  await new Promise((resolve) => {
    fixture.listen(0, "127.0.0.1", resolve);
  });
  const handler = writeUrlHandlerStub(scratch);
  const previousPath = process.env.PATH;
  process.env.PATH = `${handler.bin}${path.delimiter}${previousPath}`;
  let backend;
  let desktop;
  try {
    backend = await startDesignBackend(scratch);
    ({ desktop } = await launchThisMachineDesktop({
      backend,
      scratch,
      recordDir,
      preload: [RECORD_HANDOFFS],
    }));
    await openSessionBrowserTab(desktop.window, backend.serverUrl, backend.sessionId);
    await journey({
      desktop,
      backend,
      handlerLog: handler.log,
      verifyUrl: (launch) =>
        `http://localhost:${fixture.address().port}/oauth2/v1/authorize?launch=${launch}`,
    });
  } finally {
    process.env.PATH = previousPath;
    try {
      if (desktop) {
        await desktop.window.unrouteAll({ behavior: "wait" }).catch(() => {});
        // Stop filming first so the clip ends on the prompt, not the closing app.
        await desktop.stopDisplayCapture().catch(() => {});
        await desktop.electronApp.close().catch(() => {});
        console.log(saveRecording(recordDir, name));
        fs.rmSync(desktop.userDataDir, { recursive: true, force: true });
      }
    } finally {
      if (backend) await backend.close();
      fixture.closeAllConnections();
      await new Promise((resolve) => {
        fixture.close(resolve);
      });
      fs.rmSync(scratch, { recursive: true, force: true });
    }
  }
}

function browserPage(electronApp, expression) {
  return electronApp.evaluate((_electron, script) => {
    const registry = global.omnigentTestBrowserRegistries[0];
    const contents = registry.get(registry.activeConversationId())?.view.webContents;
    return contents?.executeJavaScript(script).catch(() => null) ?? null;
  }, expression);
}

async function clickOpenOktaVerify(electronApp) {
  const point = await browserPage(
    electronApp,
    `(() => { const r = document.getElementById("open-verify").getBoundingClientRect();
      return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }; })()`,
  );
  await electronApp.evaluate((_electron, at) => {
    const registry = global.omnigentTestBrowserRegistries[0];
    const contents = registry.get(registry.activeConversationId()).view.webContents;
    contents.sendInputEvent({ type: "mouseDown", ...at, button: "left", clickCount: 1 });
    contents.sendInputEvent({ type: "mouseUp", ...at, button: "left", clickCount: 1 });
  }, point);
}

async function handoffsOf(electronApp, handlerLog) {
  const app = await electronApp.evaluate(() => globalThis.externalHandoffs);
  const osHandler = fs.existsSync(handlerLog)
    ? fs.readFileSync(handlerLog, "utf8").split("\n").filter(Boolean)
    : [];
  return { launched: [...osHandler, ...app.openExternal], prompts: app.messageBoxes };
}

async function clickHandoffs({ desktop, handlerLog }, url, launch) {
  const { electronApp } = desktop;
  await eventually(
    async () =>
      (await browserPage(electronApp, "location.href")) === url &&
      ((await browserPage(electronApp, "window.launchAttempts.length")) ?? 0) >= 1,
    `the Okta Verify page (${launch}) to load and request the app`,
    30_000,
  );
  await pause();
  await clickOpenOktaVerify(electronApp);
  await eventually(
    async () => (await browserPage(electronApp, "window.launchAttempts.length")) >= 2,
    "the button click to reach the page",
    5_000,
  );
  const clickUrl = `${SCHEME}/deviceChallenge?challengeRequest=${launch}-click`;
  const deadline = Date.now() + HANDOFF_WINDOW_MS;
  let handoffs = { launched: [], prompts: [] };
  const asked = () => handoffs.prompts.some((entry) => entry.includes(clickUrl));
  while (Date.now() < deadline) {
    // oxlint-disable-next-line no-await-in-loop -- poll until the handoff window closes.
    handoffs = await handoffsOf(electronApp, handlerLog);
    if (asked()) break;
    // oxlint-disable-next-line no-await-in-loop -- poll interval.
    await new Promise((resolve) => {
      setTimeout(resolve, 250);
    });
  }
  await pause();
  return {
    launch,
    prompted: asked(),
    ...handoffs,
    pageUrl: await browserPage(electronApp, "location.href"),
  };
}

function assertEveryClickAsks(results) {
  console.log(`Open Okta Verify clicks: ${JSON.stringify(results)}`);
  assert.deepEqual(
    results.map(({ launch, prompted, launched }) => ({ launch, prompted, launched })),
    results.map(({ launch }) => ({ launch, prompted: true, launched: [] })),
    "each click asks to open the com-okta-authenticator: URL, and nothing opens unanswered",
  );
}

describe(
  "Browser tab external app links",
  {
    skip:
      (!deps.ok && `missing deps: ${deps.missing.join(", ")}`) ||
      (process.platform !== "linux" && "the OS URL handler stub is xdg-open"),
  },
  () => {
    it(
      "asks before an agent-opened sign-in page's Open Okta Verify click opens the app",
      { timeout: 180_000 },
      () =>
        withVerifyDesktop("browser-external-protocol-agent", async (context) => {
          const results = [];
          for (const launch of ["iframe", "top"]) {
            const url = context.verifyUrl(launch);
            // oxlint-disable-next-line no-await-in-loop -- one page at a time.
            const response = await fetch(
              `${context.backend.serverUrl}/v1/sessions/${context.backend.sessionId}/browser/action_request`,
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ action: "navigate", args: { url } }),
                signal: AbortSignal.timeout(30_000),
              },
            );
            assert.equal(response.ok, true);
            // oxlint-disable-next-line no-await-in-loop -- one page at a time.
            results.push(await clickHandoffs(context, url, launch));
          }
          assertEveryClickAsks(results);
        }),
    );

    it(
      "asks before an address-bar sign-in page's Open Okta Verify click opens the app",
      { timeout: 180_000 },
      () =>
        withVerifyDesktop("browser-external-protocol-address-bar", async (context) => {
          const results = [];
          const bar = context.desktop.window.getByRole("textbox", { name: "Address bar" });
          for (const launch of ["iframe", "top"]) {
            const url = context.verifyUrl(launch);
            // oxlint-disable-next-line no-await-in-loop -- one page at a time.
            await bar.fill(url);
            // oxlint-disable-next-line no-await-in-loop -- one page at a time.
            await bar.press("Enter");
            // oxlint-disable-next-line no-await-in-loop -- one page at a time.
            results.push(await clickHandoffs(context, url, launch));
          }
          assertEveryClickAsks(results);
        }),
    );
  },
);
