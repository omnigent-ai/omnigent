// Run after building web, on Linux with an X display:
//   OMNIGENT_PW_NO_SANDBOX=1 xvfb-run -a -s "-screen 0 1600x900x24" \
//     node --test e2e/desktop_workspace_preview.e2e.js
// OMNIGENT_PYTHON selects the backend; OMNIGENT_DESKTOP_RECORD_DIR keeps a paced recording.

"use strict";

const { it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {
  desktopDepsAvailable,
  execInBrowserView,
  launchDesktop,
  saveRecording,
} = require("./desktopHarness");
const { eventually, startDesignBackend } = require("./desktopDesignPromptHarness");

const RECORD_DIR = process.env.OMNIGENT_DESKTOP_RECORD_DIR;
const PAGE = "launch/index.html";
const SITE = {
  [PAGE]: `<!doctype html><html><head><meta charset="utf-8"><title>Launch plan</title>
<link rel="stylesheet" href="style.css"></head><body>
<header><img src="img/logo.svg" alt="" width="56" height="56"><h1>Launch plan</h1></header>
<main><p id="status">Loading milestones…</p><ol id="milestones"></ol></main>
<script type="module" src="app.js"></script></body></html>`,
  "launch/style.css": `body{margin:0;font:18px/1.6 system-ui,sans-serif;background:#f8fafc;color:#0f172a}
header{display:flex;gap:18px;align-items:center;padding:28px 40px;color:white;
background:linear-gradient(90deg,#4338ca,#7c3aed)}
h1{margin:0;font-size:40px}main{padding:24px 40px}li{margin:10px 0}li strong{color:#4338ca}`,
  "launch/app.js": `import { milestoneItem } from "./lib/format.js";
const milestones = await (await fetch("data/milestones.json")).json();
document.getElementById("milestones").append(...milestones.map(milestoneItem));
document.getElementById("status").textContent = milestones.length + " milestones";
document.body.dataset.ready = "true";`,
  "launch/lib/format.js": `export function milestoneItem({ date, title }) {
  const item = document.createElement("li");
  item.append(Object.assign(document.createElement("strong"), { textContent: date }), " " + title);
  return item;
}`,
  "launch/data/milestones.json": JSON.stringify([
    { date: "Jan 12", title: "Private beta" },
    { date: "Feb 2", title: "Pricing page" },
    { date: "Mar 1", title: "General availability" },
  ]),
  "launch/img/logo.svg": `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 56 56">
<circle cx="28" cy="28" r="26" fill="#facc15"/><path d="M18 30l7 7 13-16" stroke="#4338ca"
stroke-width="6" fill="none" stroke-linecap="round"/></svg>`,
};
const PREVIEW_PAGE = /^http:\/\/p-[0-9a-f]{32}\.localhost:\d+\/launch\/index\.html$/;

const deps = desktopDepsAvailable();

let recordingStart = Date.now();
function step(label) {
  if (RECORD_DIR)
    console.log(`step ${((Date.now() - recordingStart) / 1000).toFixed(1)}s ${label}`);
}

function pause(ms = 1_500) {
  return new Promise((resolve) => {
    setTimeout(resolve, RECORD_DIR ? ms : 0);
  });
}

async function writeWorkspaceFile(backend, file, content) {
  const response = await fetch(
    `${backend.serverUrl}/v1/sessions/${backend.sessionId}/resources/environments/default/filesystem/${file}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, encoding: "utf-8" }),
    },
  );
  assert.ok(response.ok, `writing ${file}: HTTP ${response.status}`);
}

/** The view ID of the Browser tab showing the preview page, once one does. */
function previewViewId(electronApp) {
  return electronApp.evaluate((_electron, pattern) => {
    const matcher = new RegExp(pattern);
    for (const registry of global.omnigentTestBrowserRegistries) {
      let found = null;
      registry.forEach((entry, viewId) => {
        if (matcher.test(entry.view.webContents.getURL())) found = viewId;
      });
      if (found) return found;
    }
    return null;
  }, PREVIEW_PAGE.source);
}

it(
  "opens a workspace HTML file in a Browser tab with its relative files",
  { skip: !deps.ok && `missing deps: ${deps.missing.join(", ")}`, timeout: 240_000 },
  async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "omnigent-workspace-preview-"));
    const recordDir = RECORD_DIR || path.join(tmpDir, "recordings");
    let backend;
    let app;
    try {
      backend = await startDesignBackend(tmpDir);
      for (const [file, content] of Object.entries(SITE)) {
        // oxlint-disable-next-line no-await-in-loop -- Seed the site file by file.
        await writeWorkspaceFile(backend, file, content);
      }

      recordingStart = Date.now();
      // No host daemon is enrolled for this machine, so the shell treats the
      // session's host as remote and refuses its localhost pages.
      app = await launchDesktop({
        serverUrl: backend.serverUrl,
        recordDir,
        env: { OMNIGENT_CONFIG_HOME: path.join(tmpDir, "desktop-config") },
      });
      const { window: page, electronApp } = app;
      await electronApp.evaluate(({ BrowserWindow }) => {
        const win = BrowserWindow.getAllWindows().find((w) =>
          w.webContents.getURL().startsWith("http"),
        );
        win.setPosition(0, 0);
        win.setContentSize(1600, 900);
        win.show();
        win.focus();
      });

      step("open the page in Files");
      await page.goto(`${backend.serverUrl}/c/${backend.sessionId}?file=${PAGE}`);
      const fileViewer = page.locator('[data-testid="file-viewer"]:visible');
      const filePreview = fileViewer.frameLocator('iframe[title="HTML preview"]');
      await filePreview.getByRole("heading", { name: "Launch plan" }).waitFor({ timeout: 30_000 });
      step("the sandboxed file preview has no stylesheet, script or image");
      await pause(2_500);

      step("Open in Browser");
      const inline = fileViewer.getByRole("button", { name: "Open in Browser" });
      if (await inline.isVisible()) {
        await inline.click();
      } else {
        await fileViewer.getByRole("button", { name: "More actions" }).click();
        await page.getByRole("menuitem", { name: "Open in Browser" }).click();
      }
      const viewId = await eventually(() => previewViewId(electronApp), "preview Browser tab");
      const inView = async (js) => {
        const result = await execInBrowserView(page, viewId, js);
        assert.ok(result.ok, result.error);
        return result.result;
      };
      await eventually(
        async () => (await inView("document.body.dataset.ready")) === "true",
        "page script",
      );
      const rendered = await inView(`({
        header: getComputedStyle(document.querySelector("header")).backgroundImage,
        logo: document.querySelector("img").naturalWidth,
        milestones: [...document.querySelectorAll("#milestones li")].map((li) => li.textContent),
      })`);
      assert.match(rendered.header, /linear-gradient/);
      assert.ok(rendered.logo > 0, "logo image loaded");
      assert.deepEqual(rendered.milestones, [
        "Jan 12 Private beta",
        "Feb 2 Pricing page",
        "Mar 1 General availability",
      ]);
      step("the page renders with its stylesheet, modules, data and image");
      await pause(3_000);

      step("edit the stylesheet and reload");
      await writeWorkspaceFile(
        backend,
        "launch/style.css",
        SITE["launch/style.css"].replace("#4338ca,#7c3aed", "#0f766e,#22c55e"),
      );
      await pause();
      await page.getByRole("button", { name: "Reload", exact: true }).click();
      await eventually(
        async () =>
          /rgb\(15, 118, 110\)/.test(
            await inView(`getComputedStyle(document.querySelector("header")).backgroundImage`),
          ),
        "reloaded stylesheet",
      );
      step("the edit shows after a reload");
      await pause(3_000);

      // The preview reaches only its own session's files, not other local servers.
      const probe = (url) =>
        inView(
          `fetch(${JSON.stringify(url)}, { mode: "no-cors" }).then(() => "reached", () => "blocked")`,
        );
      const origin = new URL(await inView("location.href")).origin;
      assert.equal(await probe(`${origin}/launch/style.css`), "reached");
      assert.equal(await probe(`${backend.serverUrl}/health`), "blocked");
      const otherOrigin = await page.evaluate(
        async (id) => (await window.omnigentDesktop.workspacePreviewOrigin(id)).origin,
        backend.otherSessionId,
      );
      assert.notEqual(otherOrigin, origin);
      assert.equal(await probe(`${otherOrigin}/launch/style.css`), "blocked");
      await app.stopDisplayCapture();
    } finally {
      if (app) {
        await app.electronApp.close();
        await app.stopDisplayCapture();
        if (RECORD_DIR) saveRecording(recordDir, "workspace-preview");
        fs.rmSync(app.userDataDir, { recursive: true, force: true });
      }
      if (backend) await backend.close();
      // Keep the backend's logs with the recording.
      if (RECORD_DIR) {
        for (const log of fs.readdirSync(tmpDir).filter((name) => name.endsWith(".log"))) {
          fs.copyFileSync(path.join(tmpDir, log), path.join(RECORD_DIR, log));
        }
      }
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  },
);
