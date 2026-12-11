// How suggested aliases are asked about and remembered. The reads over them are
// covered in workspaceSshForwards.test.js.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createSshTargetChecks } = require("../src/sshTargets");

const SERVER = "https://server.example.com/";
const RETRY_MS = 5 * 60_000;
const OTHER_SERVER = "https://other.example.com/";

/** Steps whose question resolves `answer` and whose probe resolves `proof`, counting both. */
function counted(answer, proof = true) {
  const steps = {
    asked: 0,
    probes: 0,
    approve: async () => {
      steps.asked += 1;
      return answer();
    },
    proves: async () => {
      steps.probes += 1;
      return proof;
    },
  };
  return steps;
}

/**
 * Checks that read and save one setting, as main does with settings.json.
 * `setting.allowed` is what the file says; `setting.saves` counts saves.
 */
function checksWith(setting = { allowed: false, saves: 0 }, deps = {}) {
  return createSshTargetChecks({
    record: () => {},
    isAllowedEverywhere: () => setting.allowed,
    saveAllowedEverywhere: () => {
      setting.saves += 1;
      setting.allowed = true;
    },
    ...deps,
  });
}

describe("createSshTargetChecks", () => {
  it("asks once for a host however its id is written", async () => {
    const checks = checksWith();
    const steps = counted(() => true);

    assert.equal(await checks.verify(SERVER, "AB-12", "my-box", steps), true);
    assert.equal(await checks.verify(SERVER, "ab12", "my-box", steps), true);
    assert.equal(steps.asked, 1);
    assert.equal(steps.probes, 1);
  });

  it("asks a server nothing more after Not now, whatever the alias", async () => {
    const checks = checksWith();
    const declined = counted(() => false);
    const other = counted(() => true);

    assert.equal(await checks.verify(SERVER, "host-1", "a1", declined), false);
    assert.equal(await checks.verify(SERVER, "host-2", "a2", other), false);
    assert.equal(await checks.verify(OTHER_SERVER, "host-1", "a1", other), true);
    assert.equal(declined.asked, 1);
    assert.equal(other.asked, 1, "only the other server is asked");

    const afterAllow = counted(() => true);
    assert.equal(await checks.verify(SERVER, "host-3", "a3", afterAllow), false);
    assert.equal(
      afterAllow.asked + afterAllow.probes,
      0,
      "Not now holds after another server's Allow",
    );
  });

  it("leaves every other suggestion to a later read while a question is open", async () => {
    const checks = checksWith();
    let allow;
    const first = counted(
      () =>
        new Promise((resolve) => {
          allow = () => resolve(true);
        }),
    );
    const sameServer = counted(() => true);
    const otherServer = counted(() => true);

    const firstVerdict = checks.verify(SERVER, "host-1", "a1", first);
    assert.equal(await checks.verify(SERVER, "host-2", "a2", sameServer), "busy");
    assert.equal(await checks.verify(OTHER_SERVER, "host-1", "a1", otherServer), "busy");
    allow();

    assert.equal(await firstVerdict, true);
    assert.equal(await checks.verify(SERVER, "host-2", "a2", sameServer), true);
    assert.equal(await checks.verify(OTHER_SERVER, "host-1", "a1", otherServer), true);
    assert.equal(sameServer.asked + otherServer.asked, 0, "the one Allow covers both");
  });

  it("leaves one refused token to the page, then backs off when the next is refused too", async () => {
    const checks = checksWith();
    const steps = counted(() => true, "refused");

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), "refused");
    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), false);
    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), false);
    assert.equal(steps.asked, 1);
    assert.equal(steps.probes, 2, "the back-off holds the third read");
  });

  it("forgets a refusal after five minutes, so a later one is renewed too", async () => {
    let clock = 0;
    const checks = checksWith(undefined, { now: () => clock });
    const steps = counted(() => true, "refused");

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), "refused");
    clock += RETRY_MS;
    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), "refused");
  });

  it("asks again when the question couldn't be shown, but not after Not now", async () => {
    const checks = checksWith();
    let asked = 0;
    const verify = (answer) =>
      checks.verify(SERVER, "host-1", "my-box", {
        approve: async () => {
          asked += 1;
          return answer();
        },
        proves: async () => true,
      });

    assert.equal(await verify(() => null), false);
    assert.equal(
      await verify(() => {
        throw new Error("no window");
      }),
      false,
    );
    assert.equal(await verify(() => false), false);
    assert.equal(await verify(() => true), false);
    assert.equal(asked, 3);
  });

  it("keeps a proven alias, without probing again, when recording it fails", async (t) => {
    t.mock.method(console, "warn", () => {});
    const checks = checksWith(undefined, {
      record: () => {
        throw new Error("disk full");
      },
    });
    let probes = 0;
    const steps = {
      approve: async () => true,
      proves: async () => {
        probes += 1;
        return true;
      },
    };

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), true);
    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), true);
    assert.equal(probes, 1);
  });

  it("asks no later server, host or alias once Allow is saved, but each still has to prove its host", async () => {
    const setting = { allowed: false, saves: 0 };
    const recorded = [];
    const checks = checksWith(setting, { record: (...entry) => recorded.push(entry) });
    const first = counted(() => true);
    const later = counted(() => true);
    const unproven = counted(() => true, false);

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", first), true);
    assert.equal(await checks.verify(SERVER, "host-2", "devbox_alpha.ssh", later), true);
    assert.equal(await checks.verify(OTHER_SERVER, "host-3", "devbox_beta.ssh", unproven), false);
    assert.equal(first.asked, 1);
    assert.equal(later.asked, 0);
    assert.equal(later.probes, 1);
    assert.equal(unproven.asked, 0);
    assert.equal(unproven.probes, 1);
    assert.equal(setting.saves, 1, "saved once");
    assert.deepEqual(recorded, [
      [SERVER, "host-1", "my-box"],
      [SERVER, "host-2", "devbox_alpha.ssh"],
    ]);
  });

  it("asks again on the next read once the saved setting is turned off", async () => {
    const setting = { allowed: false, saves: 0 };
    const checks = checksWith(setting);
    const first = counted(() => true);

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", first), true);
    setting.allowed = false;
    const later = counted(() => false);
    assert.equal(await checks.verify(SERVER, "host-2", "devbox_alpha.ssh", later), false);
    assert.equal(later.asked, 1);
  });

  it("saves nothing after Not now, and asks again in a later run", async () => {
    const setting = { allowed: false, saves: 0 };
    const declined = counted(() => false);

    assert.equal(await checksWith(setting).verify(SERVER, "host-1", "my-box", declined), false);
    assert.equal(setting.saves, 0);

    const nextRun = counted(() => true);
    assert.equal(await checksWith(setting).verify(SERVER, "host-1", "my-box", nextRun), true);
    assert.equal(nextRun.asked, 1);
    assert.equal(setting.saves, 1);
  });

  it("doesn't ask at all when the setting is already saved, but still probes the host", async () => {
    const checks = checksWith({ allowed: true, saves: 0 });
    const steps = counted(() => false);

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), true);
    assert.equal(steps.asked, 0);
    assert.equal(steps.probes, 1);
  });

  it("keeps a failed probe blocked when Allow is already saved", async () => {
    const recorded = [];
    const checks = checksWith(
      { allowed: true, saves: 0 },
      { record: (...entry) => recorded.push(entry) },
    );
    const steps = counted(() => true, false);

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), false);
    assert.equal(await checks.verify(SERVER, "host-1", "my-box", steps), false);
    assert.equal(steps.probes, 1, "the failed alias waits five minutes");
    assert.deepEqual(recorded, []);
  });

  it("still allows the rest of this run when the setting can't be saved", async (t) => {
    t.mock.method(console, "warn", () => {});
    const setting = { allowed: false, saves: 0 };
    const checks = checksWith(setting, {
      saveAllowedEverywhere: () => {
        throw new Error("read-only");
      },
    });
    const first = counted(() => true);
    const later = counted(() => true);

    assert.equal(await checks.verify(SERVER, "host-1", "my-box", first), true);
    assert.equal(await checks.verify(SERVER, "host-2", "devbox_alpha.ssh", later), true);
    assert.equal(first.asked, 1);
    assert.equal(later.asked, 0);
    assert.equal(console.warn.mock.callCount(), 1);

    assert.equal(setting.allowed, false, "nothing was saved");
    const nextRun = counted(() => false);
    assert.equal(await checksWith(setting).verify(SERVER, "host-1", "my-box", nextRun), false);
    assert.equal(nextRun.asked, 1, "a restart asks again");
  });
});
