// Tests for src/state_layout.js, run with `node --test`. The cases match
// tests/test_state_layout.py, which covers the CLI's copy of the same rules.

"use strict";

const { describe, it, beforeEach, afterEach, mock } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { defaultConfigDir, defaultDataDir, defaultStateDir } = require("../src/state_layout");

const VARIABLES = ["OMNIGENT_DATA_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"];

describe("state layout", { skip: process.platform === "win32" }, () => {
  let home;
  let saved;

  beforeEach(() => {
    home = fs.mkdtempSync(path.join(os.tmpdir(), "omni-state-layout-"));
    mock.method(os, "homedir", () => home);
    saved = VARIABLES.map((name) => [name, process.env[name]]);
    for (const name of VARIABLES) Reflect.deleteProperty(process.env, name);
  });
  afterEach(() => {
    mock.restoreAll();
    for (const [name, value] of saved) {
      if (value === undefined) Reflect.deleteProperty(process.env, name);
      else process.env[name] = value;
    }
    fs.rmSync(home, { recursive: true, force: true });
  });

  const resolved = () => [defaultConfigDir(), defaultDataDir(), defaultStateDir()];
  const xdgDefaults = () => [
    path.join(home, ".config", "omnigent"),
    path.join(home, ".local", "share", "omnigent"),
    path.join(home, ".local", "state", "omnigent"),
  ];

  it("uses the XDG defaults for a new install", () => {
    assert.deepEqual(resolved(), xdgDefaults());
  });

  for (const name of [".omnigent", ".omnigents", ".omniagents"]) {
    it(`keeps everything in ~/.omnigent when ~/${name} exists`, () => {
      fs.mkdirSync(path.join(home, name));
      assert.deepEqual(resolved(), Array(3).fill(path.join(home, ".omnigent")));
    });
  }

  it("keeps an XDG install when ~/.omnigent appears later", () => {
    fs.mkdirSync(path.join(home, ".local", "share", "omnigent"), { recursive: true });
    fs.mkdirSync(path.join(home, ".omnigent"));
    assert.deepEqual(resolved(), xdgDefaults());
  });

  it("keeps the config in ~/.omnigent when OMNIGENT_DATA_DIR is the XDG data directory", () => {
    const data = path.join(home, ".local", "share", "omnigent");
    fs.mkdirSync(data, { recursive: true });
    fs.mkdirSync(path.join(home, ".omnigent"));
    process.env.OMNIGENT_DATA_DIR = data;
    assert.equal(defaultConfigDir(), path.join(home, ".omnigent"));
  });

  it("keeps the config in ~/.omnigent when OMNIGENT_DATA_DIR is that directory", () => {
    process.env.OMNIGENT_DATA_DIR = path.join(home, ".omnigent");
    assert.equal(defaultConfigDir(), path.join(home, ".omnigent"));
  });

  it("follows absolute XDG variables and ignores relative ones", () => {
    process.env.XDG_DATA_HOME = path.join(home, "data");
    process.env.XDG_CONFIG_HOME = "relative";
    assert.equal(defaultDataDir(), path.join(home, "data", "omnigent"));
    assert.equal(defaultConfigDir(), xdgDefaults()[0]);
  });
});
