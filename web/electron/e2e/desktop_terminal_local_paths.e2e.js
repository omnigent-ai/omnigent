// Items dragged from the file manager onto the desktop app's page reach main as their own paths,
// through the real preload and main's real handler: a file whose name has a space and a folder,
// in drop order, with nothing read. A File the page made itself has no path, and a string is
// refused before main is asked. Only "this host is this machine" is a fixture.
//
// Run from web/electron after building the SPA:
//   OMNIGENT_PYTHON=../../.venv/bin/python node --test e2e/desktop_terminal_local_paths.e2e.js

"use strict";

const { describe, it, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { desktopDepsAvailable, launchDesktop, spawnServer } = require("./desktopHarness");

const deps = desktopDepsAvailable();
const HOST_FIXTURE = path.join(__dirname, "fixtures", "terminalLocalPathsHost.cjs");

describe(
  "desktop shell — own paths of items dropped on a terminal on this machine",
  { skip: deps.ok ? false : `missing deps: ${deps.missing.join(", ")}` },
  () => {
    let server;
    before(async () => {
      server = await spawnServer(fs.mkdtempSync(path.join(os.tmpdir(), "terminal-local-paths-")));
    });
    after(async () => {
      await server?.close();
    });

    it("answers a dragged file's and folder's own paths in drop order", async (t) => {
      const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "terminal-local-paths-drop-"));
      const dropped = path.join(scratch, "dropped");
      fs.mkdirSync(dropped);
      const file = path.join(dropped, "shot one.png");
      const folder = path.join(dropped, "Some Folder");
      fs.writeFileSync(file, "png");
      fs.mkdirSync(folder);
      const app = await launchDesktop({
        serverUrl: server.serverUrl,
        userDataDir: path.join(scratch, "userData"),
        recordDir: path.join(scratch, "recording"),
        preload: [HOST_FIXTURE],
      });
      t.after(async () => {
        await app.electronApp.close();
        await app.stopDisplayCapture?.();
      });
      const { window, electronApp } = app;
      await window.waitForFunction(() => document.readyState === "complete");

      const features = await window.evaluate(() => window.omnigentDesktop.getDesktopFeatures());
      assert.deepEqual(features.terminalLocalPaths, { version: 1 }, "the shell offers the feature");

      // A drop zone over the page that asks the shell about whatever lands on it.
      await window.evaluate(() => {
        const zone = document.createElement("div");
        zone.style.cssText = "position:fixed;inset:0;z-index:2147483647";
        zone.addEventListener("dragover", (event) => event.preventDefault());
        zone.addEventListener("drop", (event) => {
          event.preventDefault();
          const files = [...(event.dataTransfer?.files ?? [])];
          window.droppedNames = files.map((item) => item.name);
          window.localAnswer = window.omnigentDesktop.terminalLocalPaths({
            requestId: "drop-local",
            sessionHostId: "host_this_machine",
            files,
          });
          window.remoteAnswer = window.omnigentDesktop.terminalLocalPaths({
            requestId: "drop-remote",
            sessionHostId: "host_elsewhere",
            files,
          });
        });
        document.body.append(zone);
      });
      const cdp = await window.context().newCDPSession(window);
      const data = { items: [], files: [file, folder], dragOperationsMask: 1 };
      for (const type of ["dragEnter", "dragOver", "drop"]) {
        // oxlint-disable-next-line no-await-in-loop -- one drag step after another.
        await cdp.send("Input.dispatchDragEvent", { type, x: 200, y: 200, data });
      }
      await window.waitForFunction(() => window.localAnswer !== undefined);
      assert.deepEqual(await window.evaluate(() => window.droppedNames), [
        "shot one.png",
        "Some Folder",
      ]);
      assert.deepEqual(await window.evaluate(() => window.localAnswer), {
        ok: true,
        paths: [file, folder],
      });
      assert.deepEqual(await window.evaluate(() => window.remoteAnswer), {
        ok: false,
        refused: "not_local",
      });

      // A File the page made has no path of its own; a string never reaches main.
      const made = await window.evaluate(() =>
        window.omnigentDesktop.terminalLocalPaths({
          requestId: "drop-made",
          sessionHostId: "host_this_machine",
          files: [new File(["x"], "made.txt")],
        }),
      );
      assert.deepEqual(made, { ok: false, refused: "no_path" });
      const string = await window.evaluate(() =>
        window.omnigentDesktop.terminalLocalPaths({
          requestId: "drop-string",
          sessionHostId: "host_this_machine",
          files: ["/etc/passwd"],
        }),
      );
      assert.deepEqual(string, { ok: false, refused: "invalid_request" });

      // Main checked the host against the window's own server, never a page-supplied one.
      const checks = await electronApp.evaluate(() => globalThis.terminalLocalPathsHostChecks);
      assert.ok(checks.length >= 3);
      for (const check of checks) assert.equal(check.serverUrl, server.serverUrl);
    });
  },
);
