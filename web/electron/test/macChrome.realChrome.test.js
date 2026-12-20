// Opt-in check of src/macChrome.js against the Mac's real Google Chrome, in a
// throwaway profile: OMNIGENT_REAL_CHROME_TEST=1 node --test test/macChrome.realChrome.test.js
// Skipped everywhere else, CI included.

const { describe, it, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");

const { CdpConnection } = require("../src/macChromeCdp");
const {
  CHROME_EXECUTABLE,
  MacChrome,
  chromeEnvironment,
  chromeLaunchArgs,
  launchPipeChrome,
} = require("../src/macChrome");

const enabled =
  process.env.OMNIGENT_REAL_CHROME_TEST === "1" &&
  process.platform === "darwin" &&
  fs.existsSync(CHROME_EXECUTABLE);
const userDataPath = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-real-"));

const sleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
const isAlive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
};

describe(
  "macChrome — real Google Chrome",
  { skip: !enabled && "set OMNIGENT_REAL_CHROME_TEST=1 on a Mac with Chrome" },
  () => {
    const owner = new MacChrome({ userDataPath, server: "https://real.example.com", user: "me" });
    after(async () => {
      await owner.quit();
      fs.rmSync(userDataPath, { recursive: true, force: true });
    });

    it("launches on the pipe at 2x and answers page commands", async () => {
      const startedAt = Date.now();
      const connection = await owner.ensure();
      const launchMs = Date.now() - startedAt;
      const { targetInfos } = await connection.send("Target.getTargets");
      const blank = targetInfos.find((target) => target.type === "page");
      assert.equal(blank.url, "about:blank");
      const page = await connection.attachToTarget(blank.targetId);
      const read = async (expression) =>
        (await page.sendCommand("Runtime.evaluate", { expression, returnByValue: true })).result
          .value;
      assert.equal(await read("devicePixelRatio"), 2);
      // --window-size is the outer window; headless keeps room for browser UI above the page.
      assert.deepEqual(await read("[outerWidth, outerHeight, innerWidth]"), [1280, 800, 1280]);

      await page.sendCommand("Page.enable");
      const loaded = new Promise((resolve) => {
        page.on("message", (_event, method) => {
          if (method === "Page.loadEventFired") resolve();
        });
      });
      await page.sendCommand("Page.navigate", {
        url: "data:text/html,<title>pipe</title><p>ok</p>",
      });
      await loaded;
      assert.equal(await read("document.title"), "pipe");

      const rounds = 50;
      const roundTripStart = process.hrtime.bigint();
      // oxlint-disable-next-line no-await-in-loop -- measures one round trip at a time
      for (let round = 0; round < rounds; round += 1) await read("1");
      const perCommandMs = Number(process.hrtime.bigint() - roundTripStart) / 1e6 / rounds;
      console.log(
        `launch ${launchMs} ms; Runtime.evaluate round trip ${perCommandMs.toFixed(2)} ms`,
      );
      // A measurement, which depends on the machine: logged above, not judged.
      assert.ok(Number.isFinite(perCommandMs));
    });

    /** Which of a speculation-rules page's two candidates `connection`'s Chrome fetched. */
    async function speculated(connection) {
      const hits = [];
      const site = http.createServer((request, response) => {
        hits.push(request.url);
        response.setHeader("content-type", "text/html");
        response.end(
          request.url === "/"
            ? `<script type="speculationrules">${JSON.stringify({
                prefetch: [{ source: "list", urls: ["/prefetched"] }],
                prerender: [{ source: "list", urls: ["/prerendered"] }],
              })}</script><a href="/prefetched">a</a><a href="/prerendered">b</a>`
            : "speculated",
        );
      });
      await new Promise((resolve) => {
        site.listen(0, "127.0.0.1", resolve);
      });
      try {
        const { targetInfos } = await connection.send("Target.getTargets");
        const tab = targetInfos.find((target) => target.type === "page");
        const page = await connection.attachToTarget(tab.targetId);
        await page.sendCommand("Page.enable");
        const loaded = new Promise((resolve) => {
          page.on("message", (_event, method) => {
            if (method === "Page.loadEventFired") resolve();
          });
        });
        await page.sendCommand("Page.navigate", {
          url: `http://127.0.0.1:${site.address().port}/`,
        });
        await loaded;
        const deadline = Date.now() + 3000;
        // oxlint-disable-next-line no-await-in-loop -- waits for speculation that may never come
        while (hits.length < 3 && Date.now() < deadline) await sleep(100);
        await page.detach();
        return hits.filter((url) => url === "/prefetched" || url === "/prerendered").sort();
      } finally {
        site.close();
      }
    }

    it("never runs a page's speculation rules, which a Chrome left as it is does", async () => {
      // Control: the same Chrome on a fresh profile, without the owner's preference.
      const controlDir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-real-control-"));
      const handle = launchPipeChrome({
        executablePath: CHROME_EXECUTABLE,
        args: chromeLaunchArgs({ userDataDir: path.join(controlDir, "profile") }),
        env: chromeEnvironment(os.userInfo()),
        logPath: path.join(controlDir, "chrome.log"),
      });
      const control = new CdpConnection(handle.transport);
      try {
        await control.send("Browser.getVersion");
        assert.deepEqual(
          await speculated(control),
          ["/prefetched", "/prerendered"],
          "without the preference, this Chrome speculates; else this test proves nothing",
        );
      } finally {
        await control.send("Browser.close").catch(() => {});
        await Promise.race([handle.exited, sleep(5000)]);
        handle.kill("SIGKILL");
        fs.rmSync(controlDir, { recursive: true, force: true });
      }
      assert.deepEqual(await speculated(await owner.ensure()), []);
    });

    it("opens a page, not the profile picker, when the profile has a second, signed-out profile", async () => {
      const picker = new MacChrome({
        userDataPath,
        server: "https://real.example.com",
        user: "two",
      });
      try {
        // Run once so Chrome writes its own Local State, then add a signed-out "Profile 2" as last used.
        await picker.ensure();
        await picker.stop();
        fs.mkdirSync(path.join(picker.paths.profile, "Profile 2"), { recursive: true });
        const localStatePath = path.join(picker.paths.profile, "Local State");
        const localState = JSON.parse(fs.readFileSync(localStatePath, "utf8"));
        localState.profile = {
          ...localState.profile,
          last_used: "Profile 2",
          info_cache: { ...localState.profile?.info_cache, "Profile 2": { name: "Person 2" } },
        };
        fs.writeFileSync(localStatePath, JSON.stringify(localState));
        const connection = await picker.ensure();
        const { targetInfos } = await connection.send("Target.getTargets");
        assert.ok(
          targetInfos.some((target) => target.type === "page" && target.url === "about:blank"),
          JSON.stringify(targetInfos.map((target) => [target.type, target.url])),
        );
      } finally {
        await picker.quit();
      }
    });

    it("exits with the app: a killed owner process leaves no Chrome behind", async () => {
      const script = `
      const { MacChrome } = require(${JSON.stringify(path.join(__dirname, "..", "src", "macChrome.js"))});
      const owner = new MacChrome({ userDataPath: ${JSON.stringify(userDataPath)}, server: "https://real.example.com", user: "orphan" });
      owner.ensure().then(() => console.log(owner.chrome.pid));
      setInterval(() => {}, 60000);`;
      const app = spawn(process.execPath, ["-e", script], { stdio: ["ignore", "pipe", "inherit"] });
      const chromePid = await new Promise((resolve, reject) => {
        app.stdout.once("data", (data) => resolve(Number(String(data).trim())));
        app.once("exit", (code) => reject(new Error(`owner exited ${code}`)));
      });
      assert.ok(isAlive(chromePid));
      app.kill("SIGKILL");
      const deadline = Date.now() + 15000;
      // oxlint-disable-next-line no-await-in-loop -- polls until Chrome exits
      while (isAlive(chromePid) && Date.now() < deadline) await sleep(100);
      assert.equal(isAlive(chromePid), false, "Chrome outlived the app that owned its pipe");
    });
  },
);
