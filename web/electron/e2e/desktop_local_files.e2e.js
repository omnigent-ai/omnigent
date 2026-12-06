// Local HTML pages and PDFs typed into a Browser tab's address bar (run after building web).
// OMNIGENT_DESKTOP_RECORD_DIR films each journey; OMNIGENT_DESKTOP_NATIVE_DIALOGS=1 shows
// the real confirmation and answers it with XTEST keys (Linux).

"use strict";

const { it } = require("node:test");
const assert = require("node:assert/strict");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const {
  desktopDepsAvailable,
  launchDesktop,
  saveRecording,
  startDisplayCapture,
} = require("./desktopHarness");
const { MOCK_REPLY, eventually, startDesignBackend } = require("./desktopDesignPromptHarness");
const { openSessionRail } = require("./desktopBrowserTabHarness");

const deps = desktopDepsAvailable();
const PYTHON = process.env.OMNIGENT_PYTHON || "python3";
const XTEST_KEYS = path.join(__dirname, "fixtures", "xtestKeys.py");
const DIALOGS = path.join(__dirname, "fixtures", "localFileDialogs.cjs");
const RECORD_DIR = process.env.OMNIGENT_DESKTOP_RECORD_DIR;
const NATIVE_DIALOGS = process.env.OMNIGENT_DESKTOP_NATIVE_DIALOGS === "1";
const PDF_VIEWER = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/";
// Typed text stays readable in a recording.
const RECORDING_DELAY = RECORD_DIR ? 25 : 0;

// Step times relative to the current clip, for caption cues.
let clipStart = Date.now();
function step(label) {
  if (RECORD_DIR) console.log(`step ${((Date.now() - clipStart) / 1000).toFixed(1)}s ${label}`);
}

function pause(ms = 1_500) {
  return new Promise((resolve) => {
    setTimeout(resolve, RECORD_DIR ? ms : 0);
  });
}

/** A one-page PDF whose text the viewer renders. */
function onePagePdf(title, line) {
  const content = `BT /F1 30 Tf 72 700 Td (${title}) Tj /F1 16 Tf 0 -44 Td (${line}) Tj ET`;
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    `<< /Length ${content.length} >>\nstream\n${content}\nendstream`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  let pdf = "%PDF-1.4\n";
  const offsets = objects.map((object, index) => {
    const offset = pdf.length;
    pdf += `${index + 1} 0 obj\n${object}\nendobj\n`;
    return offset;
  });
  const xref = pdf.length;
  pdf += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  pdf += offsets.map((offset) => `${String(offset).padStart(10, "0")} 00000 n \n`).join("");
  pdf += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`;
  return pdf;
}

/** A static site whose page reports each of its own loads, plus a PDF elsewhere. */
function writeLocalFiles(root) {
  const site = path.join(root, "Q3 planning");
  const write = (relative, text) => {
    const file = path.join(site, relative);
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, text);
  };
  write(
    "index.html",
    `<!doctype html><html><head><meta charset="utf-8"><title>Q3 planning notes</title>
<link rel="stylesheet" href="css/style.css"></head><body>
<h1 id="headline">Q3 planning notes</h1>
<p>A static page opened straight from disk. Each line below is the page checking one of its own loads.</p>
<img id="chart" src="img/chart.svg" alt="Revenue chart" width="320" height="90">
<ul id="checks"></ul>
<p><a id="about" href="about.html">About these notes</a></p>
<script type="module" src="js/app.js"></script></body></html>`,
  );
  write(
    "about.html",
    `<!doctype html><html><head><meta charset="utf-8"><title>About these notes</title>
<link rel="stylesheet" href="css/style.css"></head><body>
<h1>About these notes</h1><p>A sibling page in the same folder, reached by a relative link.</p>
<p><a href="index.html">Back to the notes</a></p></body></html>`,
  );
  write(
    "css/style.css",
    `body{font:17px system-ui;margin:28px;color:#17243a;background:#f3f6fb}
h1{color:#2747b8}li{margin:6px 0}li.ok::before{content:"\\2713  ";color:#16803c}
li.refused::before{content:"\\2715  ";color:#b42318}`,
  );
  write(
    "img/chart.svg",
    `<svg xmlns="http://www.w3.org/2000/svg" width="320" height="90"><rect width="320" height="90" fill="#dfe7f7"/>
<rect x="20" y="50" width="50" height="30" fill="#2747b8"/><rect x="95" y="35" width="50" height="45" fill="#2747b8"/>
<rect x="170" y="20" width="50" height="60" fill="#2747b8"/><rect x="245" y="10" width="50" height="70" fill="#2747b8"/></svg>`,
  );
  write("js/format.js", `export const percent = (value) => \`\${Math.round(value * 100)}%\`;\n`);
  write(
    "js/app.js",
    `import { percent } from "./format.js";
const list = document.getElementById("checks");
const report = (ok, text) => {
  const item = document.createElement("li");
  item.className = ok ? "ok" : "refused";
  item.textContent = text;
  list.append(item);
};
const styled = getComputedStyle(document.getElementById("headline")).color === "rgb(39, 71, 184)";
report(styled, styled ? "Stylesheet css/style.css applied" : "Stylesheet missing");
report(true, "Module js/app.js ran and imported js/format.js");
const chart = document.getElementById("chart");
await (chart.complete ? Promise.resolve() : new Promise((done) => (chart.onload = chart.onerror = done)));
report(chart.naturalWidth > 0, chart.naturalWidth > 0 ? "Image img/chart.svg loaded" : "Image missing");
const metrics = await fetch("data/metrics.json").then((response) => response.json());
report(true, \`fetch("data/metrics.json"): \${metrics.regions.length} regions, growth \${percent(metrics.growth)}\`);
for (const [label, target] of [["Hidden file .env", ".env"], ["Link to a file outside the folder", "outside.html"]]) {
  const status = await fetch(target).then((response) => response.status, () => "error");
  report(false, \`\${label} refused (\${status})\`);
}
document.body.dataset.checks = String(list.children.length);
`,
  );
  write(
    "data/metrics.json",
    JSON.stringify({ regions: ["EMEA", "Americas", "APAC"], growth: 0.12 }),
  );
  write(".env", "TOKEN=not-for-the-page\n");
  const privateDir = path.join(root, "private");
  fs.mkdirSync(privateDir);
  fs.writeFileSync(path.join(privateDir, "outside.html"), "<p>outside the approved folder</p>");
  fs.symlinkSync(path.join(privateDir, "outside.html"), path.join(site, "outside.html"));
  const downloads = path.join(root, "Downloads");
  fs.mkdirSync(downloads);
  const pdf = path.join(downloads, "onboarding-guide.pdf");
  fs.writeFileSync(pdf, onePagePdf("Onboarding guide", "A local PDF in the Browser pane."));
  return { site, page: path.join(site, "index.html"), about: path.join(site, "about.html"), pdf };
}

it(
  "opens local HTML pages with their assets, and local PDFs, after the user confirms",
  {
    skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}`,
    timeout: 300_000,
  },
  async () => {
    const scratch = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "omni-local-files-")));
    const files = writeLocalFiles(path.join(scratch, "files"));
    const pageUrl = pathToFileURL(files.page).href;
    const aboutUrl = pathToFileURL(files.about).href;
    const pdfUrl = pathToFileURL(files.pdf).href;
    const launchRecordDir = path.join(scratch, "launch-recording");
    let backend;
    let desktop;
    let capture = null;
    const clips = [];
    const startClip = (name) => {
      if (!RECORD_DIR) return;
      const dir = path.join(RECORD_DIR, name);
      fs.mkdirSync(dir, { recursive: true });
      capture = startDisplayCapture(dir, process.env.DISPLAY);
      clips.push(dir);
      clipStart = Date.now();
      console.log(`clip ${name}`);
    };
    const stopClip = async () => {
      await capture?.stop();
      capture = null;
    };
    try {
      backend = await startDesignBackend(scratch);
      desktop = await launchDesktop({
        serverUrl: backend.serverUrl,
        recordDir: launchRecordDir,
        displayCapture: false,
        preload: [DIALOGS],
      });
      const { electronApp, window } = desktop;
      await electronApp.evaluate(({ BrowserWindow }) => {
        const win = BrowserWindow.getAllWindows().find((candidate) =>
          candidate.webContents.getURL().startsWith("http"),
        );
        win.setPosition(0, 0);
        win.setSize(1400, 900);
        win.show();
        win.focus();
      });
      const messages = [];
      window.on("request", (request) => {
        if (
          request.method() === "POST" &&
          request.url() === `${backend.serverUrl}/v1/sessions/${backend.sessionId}/events` &&
          request.postDataJSON()?.type === "message"
        ) {
          messages.push(request.postDataJSON());
        }
      });
      await openSessionRail(window, backend.serverUrl, backend.sessionId);
      const sidebar = window.getByRole("button", { name: "Close sidebar", exact: true });
      if (await sidebar.isVisible()) await sidebar.click();

      const bar = window.getByRole("textbox", { name: "Address bar", exact: true });
      const prompts = () => electronApp.evaluate(() => global.localFilePrompts);
      const typeAddress = async (address) => {
        await bar.click();
        await window.keyboard.press("ControlOrMeta+A");
        await window.keyboard.type(address, { delay: RECORDING_DELAY });
        await pause(600);
        await window.keyboard.press("Enter");
      };
      const answer = async (open) => {
        await eventually(
          () => electronApp.evaluate(() => global.localFilePromptPending),
          "the local file confirmation",
        );
        await pause(2_500);
        if (NATIVE_DIALOGS) {
          // Cancel is the default button, so Open is reached by moving focus to it first.
          const pressed = spawnSync(
            PYTHON,
            [XTEST_KEYS, ...(open ? ["Tab", "Return"] : ["Escape"])],
            { encoding: "utf8" },
          );
          assert.equal(pressed.status, 0, pressed.stderr);
        } else {
          await electronApp.evaluate(
            (_electron, response) => {
              global.answerLocalFilePrompt(response);
            },
            open ? 1 : 0,
          );
        }
        await eventually(
          async () => !(await electronApp.evaluate(() => global.localFilePromptPending)),
          "the confirmation to close",
        );
      };
      const embedded = (predicate, label) =>
        eventually(
          () =>
            electronApp
              .context()
              .pages()
              .find((candidate) => predicate(candidate.url())),
          label,
        );
      // What the view hosting a local page has loaded, read in main.
      const localView = () =>
        electronApp.evaluate(({ webContents }) => {
          const contents = webContents
            .getAllWebContents()
            .find((candidate) => candidate.getURL().startsWith("omnigent-local://"));
          return contents
            ? {
                url: contents.getURL(),
                frames: contents.mainFrame.framesInSubtree.map((frame) => frame.url),
              }
            : null;
        });

      // CUJ-1: a local page and its relative assets, after the confirmation.
      startClip("cuj-1");
      step("Open a Browser tab in the session");
      await window.getByRole("button", { name: "Open new", exact: true }).click();
      await window.getByRole("menuitem", { name: "Browser", exact: true }).click();
      await bar.waitFor();
      await pause();
      step("Type the page's file:// address and press Enter");
      await typeAddress(pageUrl);
      step("Omnigent asks before opening it; this time, Cancel");
      await answer(false);
      // A declined prompt is silent: no error shows and no local page loads.
      await pause(2_000);
      assert.equal(
        await window.getByText("Opening the local file was cancelled.", { exact: true }).count(),
        0,
        "a declined file shows no error",
      );
      assert.equal(await localView(), null, "a cancelled file opens nothing");
      const [firstPrompt] = await prompts();
      assert.equal(firstPrompt.message, 'Open "index.html" in the Browser pane?');
      assert.ok(firstPrompt.detail.startsWith(`${files.page}\n`), firstPrompt.detail);
      assert.ok(firstPrompt.detail.includes(files.site));
      assert.deepEqual(firstPrompt.buttons, ["Cancel", "Open"]);
      assert.equal(firstPrompt.parented, true, "the dialog belongs to the Omnigent window");
      step("Cancelled: nothing opened");
      await pause(2_000);
      step("Press Enter again, and this time choose Open");
      await bar.click();
      await window.keyboard.press("Enter");
      await answer(true);
      const page = await embedded((url) => url.endsWith("/index.html"), "the local page");
      await page.waitForFunction(() => document.body.dataset.checks === "6", null, {
        timeout: 20_000,
      });
      const checks = await page.locator("#checks li").allInnerTexts();
      assert.deepEqual(checks, [
        "Stylesheet css/style.css applied",
        "Module js/app.js ran and imported js/format.js",
        "Image img/chart.svg loaded",
        'fetch("data/metrics.json"): 3 regions, growth 12%',
        "Hidden file .env refused (404)",
        "Link to a file outside the folder refused (404)",
      ]);
      await eventually(async () => (await bar.inputValue()) === pageUrl, "the file address");
      step("The page loads with its stylesheet, module script, image and data");
      await pause(4_000);
      step("Follow the relative link to a sibling page");
      await page.locator("#about").click();
      await eventually(async () => (await bar.inputValue()) === aboutUrl, "the sibling address");
      await embedded((url) => url.endsWith("/about.html"), "the sibling page");
      await pause(2_500);
      step("Go back and reload: no second confirmation");
      await window.getByRole("button", { name: "Go back", exact: true }).click();
      await eventually(async () => (await bar.inputValue()) === pageUrl, "the page again");
      await window.getByRole("button", { name: "Reload", exact: true }).click();
      await page.waitForFunction(() => document.body.dataset.checks === "6");
      assert.equal((await prompts()).length, 2, "approved files never ask again");
      await pause(2_500);
      await stopClip();

      // CUJ-2: a PDF elsewhere on disk, typed as a plain path.
      startClip("cuj-2");
      step("Type the absolute path of a PDF in another folder");
      await typeAddress(files.pdf);
      step("The confirmation says only this file opens");
      await answer(true);
      const pdfPrompt = (await prompts()).at(-1);
      assert.equal(pdfPrompt.message, 'Open "onboarding-guide.pdf" in the Browser pane?');
      assert.match(pdfPrompt.detail, /only this file/);
      const pdfView = await eventually(async () => {
        const view = await localView();
        return view?.url.endsWith("/onboarding-guide.pdf") &&
          view.frames.some((frame) => frame.startsWith(PDF_VIEWER))
          ? view
          : null;
      }, "Chromium's PDF viewer");
      assert.ok(pdfView.frames.length >= 2, JSON.stringify(pdfView));
      await eventually(async () => (await bar.inputValue()) === pdfUrl, "the PDF's file address");
      step("Chromium's PDF viewer loads the file");
      await pause(5_000);
      await stopClip();

      // CUJ-3: annotate the local page and send the request to chat.
      startClip("cuj-3");
      step("Re-enter the page's address: it opens without asking");
      await typeAddress(pageUrl);
      const annotated = await embedded((url) => url.endsWith("/index.html"), "the page again");
      await annotated.waitForFunction(() => document.body.dataset.checks === "6");
      assert.equal((await prompts()).length, 3, "the page's grant still covers it");
      await pause();
      step("Annotate an element on the local page");
      await window.getByRole("button", { name: "Annotate an element", exact: true }).click();
      const overlay = await eventually(async () => {
        for (const candidate of electronApp.context().pages()) {
          // oxlint-disable-next-line no-await-in-loop -- Look through the pages in turn.
          if ((await candidate.getByTestId("annotate-layer").count()) > 0) return candidate;
        }
        return null;
      }, "Annotate's overlay");
      const box = await annotated.locator("#headline").boundingBox();
      assert.ok(box, "the headline is on screen");
      await pause(800);
      await overlay.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
      const field = overlay.getByLabel("What should change?", { exact: true });
      await field.waitFor();
      const instruction = "Make this headline bolder and add the quarter's date range.";
      await field.pressSequentially(instruction, { delay: RECORDING_DELAY });
      await pause(800);
      step("Send the request to the chat");
      const before = messages.length;
      await field.press("Enter");
      await eventually(() => messages.length === before + 1, "the design request in chat");
      const sent = JSON.stringify(messages[before]);
      assert.ok(sent.includes(instruction), sent);
      assert.ok(sent.includes("#headline"), sent);
      assert.ok(sent.includes("design-element.png"), "attaches the element screenshot");
      await eventually(
        async () => (await window.getByText(MOCK_REPLY, { exact: true }).count()) > 0,
        "the agent's reply",
        45_000,
      );
      step("The request and the agent's reply appear in chat");
      await pause(4_000);
      await stopClip();
    } finally {
      try {
        await stopClip();
        if (desktop) {
          await desktop.electronApp.close().catch(() => {});
          await desktop.stopDisplayCapture().catch(() => {});
          for (const dir of clips) console.log(saveRecording(dir, path.basename(dir)));
          fs.rmSync(desktop.userDataDir, { recursive: true, force: true });
        }
      } finally {
        if (backend) await backend.close();
        fs.rmSync(scratch, { recursive: true, force: true });
      }
    }
  },
);
