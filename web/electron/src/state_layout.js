// Default locations of the CLI's per-user files. Same rules as
// omnigent/state_layout.py; change them together.

"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");

function isDirectory(target) {
  try {
    return fs.statSync(target).isDirectory();
  } catch {
    return false;
  }
}

function isFile(target) {
  try {
    return fs.statSync(target).isFile();
  } catch {
    return false;
  }
}

/** Omnigent's directory below one XDG base directory; relative values are ignored. */
function xdgDir(variable, ...fallback) {
  const value = process.env[variable] || "";
  const base = path.isAbsolute(value) ? value : path.join(os.homedir(), ...fallback);
  return path.join(base, "omnigent");
}

const xdgConfigDir = () => xdgDir("XDG_CONFIG_HOME", ".config");
const xdgDataDir = () => xdgDir("XDG_DATA_HOME", ".local", "share");
const legacyDir = () => path.join(os.homedir(), ".omnigent");

/** True when `$OMNIGENT_DATA_DIR` points at `target`. */
function isDataDirOverride(target) {
  const override = (process.env.OMNIGENT_DATA_DIR || "").replace(/^~(?=\/|$)/, os.homedir());
  return override !== "" && path.resolve(override) === target;
}

/**
 * True when the XDG data directory shows an XDG install. It does not when
 * `$OMNIGENT_DATA_DIR` points at it: the config can still be in `~/.omnigent`.
 */
function hasXdgData() {
  return isDirectory(xdgDataDir()) && !isDataDirOverride(xdgDataDir());
}

/** True when everything lives in `~/.omnigent`. An existing XDG install wins. */
function usesLegacyLayout() {
  if (process.platform === "win32") return true;
  if (hasXdgData() || isFile(path.join(xdgConfigDir(), "config.yaml"))) return false;
  // Decided before the directory exists, or config would move once the CLI creates it.
  if (isDataDirOverride(legacyDir())) return true;
  return [".omnigent", ".omnigents", ".omniagents"].some((name) =>
    isDirectory(path.join(os.homedir(), name)),
  );
}

/** Config directory when `$OMNIGENT_CONFIG_HOME` is unset. */
function defaultConfigDir() {
  return usesLegacyLayout() ? legacyDir() : xdgConfigDir();
}

/** Data directory (credentials, pidfiles, database) when `$OMNIGENT_DATA_DIR` is unset. */
function defaultDataDir() {
  return usesLegacyLayout() ? legacyDir() : xdgDataDir();
}

/** State directory (logs) when `$OMNIGENT_DATA_DIR` is unset. */
function defaultStateDir() {
  return usesLegacyLayout() ? legacyDir() : xdgDir("XDG_STATE_HOME", ".local", "state");
}

module.exports = { defaultConfigDir, defaultDataDir, defaultStateDir };
