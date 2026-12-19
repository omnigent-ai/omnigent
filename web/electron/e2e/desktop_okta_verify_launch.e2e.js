// Desktop e2e: an Okta FastPass sign-in that the server's sign-in gate loads in
// the app window. Stand-ins: fixtures/fakeOktaFastPass.js, fixtures/standInHosts.cjs.

"use strict";

const { describe, it, before, after } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const { desktopDepsAvailable, launchDesktop, saveRecording } = require("./desktopHarness");
const {
  OKTA_VERIFY_LAUNCH_URL,
  createOktaVerifyStub,
  startFakeOktaFastPass,
} = require("./fixtures/fakeOktaFastPass");

const deps = desktopDepsAvailable();
const RECORD_DIR =
  process.env.OMNIGENT_DESKTOP_RECORD_DIR ??
  path.join(__dirname, "recordings", "desktop-okta-verify-launch");
// Holds the final state on screen long enough to read in a recording.
const holdForRecording = () =>
  new Promise((resolve) => {
    setTimeout(resolve, process.env.OMNIGENT_DESKTOP_RECORD_DIR ? 3_000 : 0);
  });
const STAND_IN_HOSTS = path.join(__dirname, "fixtures", "standInHosts.cjs");
// A managed server host here takes the shell's managed-server connect path.
const APP_HOST = process.env.OMNIGENT_E2E_SERVER_HOST ?? "omnigent-app.example.com";
const IDP_HOST = "okta-sign-in.example.com";

const standInEvents = (electronApp) => electronApp.evaluate(() => globalThis.standInEvents);

describe(
  "desktop shell — Okta FastPass sign-in in the app window",
  { skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}`, timeout: 180_000 },
  () => {
    let oktaVerify;
    let signInGate;

    before(async () => {
      oktaVerify = createOktaVerifyStub();
      await oktaVerify.start();
      signInGate = await startFakeOktaFastPass({
        appHost: APP_HOST,
        idpHost: IDP_HOST,
        oktaVerify,
      });
    });

    after(async () => {
      await oktaVerify?.stop();
      await signInGate?.close();
    });

    async function connectFreshProfile(clipName, journey) {
      const desktop = await launchDesktop({
        recordDir: RECORD_DIR,
        preload: [STAND_IN_HOSTS],
        env: {
          OMNIGENT_SERVER_SELECTOR_V2: "1",
          OMNIGENT_E2E_STAND_IN_HOSTS: `${APP_HOST},${IDP_HOST}`,
          OMNIGENT_E2E_STAND_IN_PORT: String(signInGate.port),
        },
      });
      try {
        const { window } = desktop;
        await window.getByRole("button", { name: "Join your team" }).click();
        await window.getByRole("textbox", { name: "Server URL" }).fill(signInGate.appUrl);
        await window.getByRole("button", { name: "Join", exact: true }).click();
        await window.getByRole("button", { name: "Open Omnigent", exact: true }).click();
        await journey(desktop);
      } finally {
        await holdForRecording();
        await desktop.electronApp.close();
        await desktop.stopDisplayCapture();
        saveRecording(RECORD_DIR, clipName);
      }
    }

    it("signs in when Okta Verify answers its loopback probe", async () => {
      await oktaVerify.start();
      await connectFreshProfile("okta-verify-running", async ({ window }) => {
        await window.getByTestId("app-signed-in").waitFor({ timeout: 30_000 });
      });
    });

    it("offers the Okta Verify launch to the OS when Okta Verify is not running", async () => {
      await oktaVerify.stop();
      await connectFreshProfile("okta-verify-off", async ({ window, electronApp }) => {
        const openOktaVerify = window.getByTestId("open-okta-verify");
        await openOktaVerify.waitFor({ timeout: 30_000 });
        const automaticAttempt = await standInEvents(electronApp);
        await openOktaVerify.click();
        // The page polls the loopback endpoint for 10 s after each launch attempt.
        await window.getByText("Okta Verify did not respond").waitFor({ timeout: 20_000 });
        const events = await standInEvents(electronApp);
        const offered = events
          .slice(automaticAttempt.length)
          .some(
            (entry) =>
              (entry.event === "shell.openExternal" && entry.url === OKTA_VERIFY_LAUNCH_URL) ||
              (entry.event === "dialog" && entry.detail?.includes(OKTA_VERIFY_LAUNCH_URL)),
          );
        assert.ok(
          offered,
          `clicking "Open Okta Verify" neither opened nor offered ${OKTA_VERIFY_LAUNCH_URL}; ` +
            `shell events: ${JSON.stringify(events)}`,
        );
      });
    });
  },
);
