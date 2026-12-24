"use strict";
const child_process = require("child_process");
const osModule = require("os");

// Markers bracket the PATH value in the shell's stdout so a banner / MOTD /
// version-manager greeting printed by an rc file can't corrupt what we parse.
const START = "__OMNIGENT_PATH_START__";
const END = "__OMNIGENT_PATH_END__";

// Strip ANSI escape sequences (color codes, etc.) that an rc file may emit,
// before treating the captured bytes as a PATH. Matches a CSI sequence —
// ESC "[" , zero or more parameter/intermediate bytes, one final byte — plus the
// two-byte ESC-form used for simpler escapes. ESC is built from its char code so
// no raw control character lives in this source file.
const ESC = String.fromCharCode(27);
const ANSI_RE = new RegExp(ESC + "(?:\\[[0-9;?]*[ -/]*[@-~]|[@-Z\\\\-_])", "g");

function stripAnsi(value) {
  return value.replace(ANSI_RE, "");
}

// Prefer the shell recorded in the passwd DB (reliable even when the process was
// launched from a GUI, where $SHELL is typically unset — the whole premise of
// this bug). Fall back to $SHELL, then the macOS default.
function pickShell(os, env) {
  let shell;
  try {
    shell = os.userInfo().shell;
  } catch {
    shell = null;
  }
  return shell || env.SHELL || "/bin/zsh";
}

function extractPath(stdout) {
  if (typeof stdout !== "string") return null;
  const start = stdout.indexOf(START);
  if (start === -1) return null;
  const from = start + START.length;
  const end = stdout.indexOf(END, from);
  if (end === -1) return null;
  const cleaned = stripAnsi(stdout.slice(from, end)).trim();
  return cleaned || null;
}

// On Apple Silicon, /opt/homebrew/bin only appears once a login shell has run,
// so its presence lets terminal launches skip the shell spawn. Do not use
// /usr/local/bin here: some stripped GUI PATHs already include it.
function isLikelyLoginPath(env, platform) {
  if (platform !== "darwin") return false;
  return (env.PATH || "").split(":").some((dir) => dir === "/opt/homebrew/bin");
}

function runLoginShell(execFile, shell, args, env) {
  return new Promise((resolve) => {
    let output = "";
    // An interactive+login shell can exit non-zero (rc warnings, no tty) yet
    // still have printed our delimited PATH before failing, so read stdout either way.
    const child = execFile(shell, args, { encoding: "utf8", timeout: 5000, env }, (_err, stdout) =>
      resolve(extractPath(stdout)),
    );
    child?.stdout?.on("data", (chunk) => {
      output += chunk;
      const resolved = extractPath(output);
      if (resolved) resolve(resolved);
    });
  });
}

/**
 * Resolve the login-shell PATH by spawning the user's shell as an
 * interactive+login shell and reading a delimited `$PATH`.
 *
 * `-ilc` sources BOTH the profile and the rc file (zsh: .zprofile + .zshrc,
 * bash: .bash_profile + .bashrc). A login-only shell (`-l`) skips the rc file,
 * where nvm/pyenv/etc. usually export PATH — so `-l` alone would miss exactly
 * the tools this fix targets.
 *
 * Resolves to the PATH string, or null when nothing needs to change
 * (Windows, PATH already complete, or every candidate shell failed). The caller
 * decides whether/how to merge it into process.env.PATH.
 *
 * Dependencies are injectable so the real module can be unit-tested without
 * spawning a shell.
 *
 * @param {{ execFile?: Function, os?: object, env?: object, platform?: string }} [deps]
 * @returns {Promise<string | null>}
 */
async function resolveLoginShellPath(deps = {}) {
  const execFile = deps.execFile || child_process.execFile;
  const os = deps.os || osModule;
  const env = deps.env || process.env;
  const platform = deps.platform || process.platform;

  // Windows GUI processes inherit a full PATH; nothing to do.
  if (platform === "win32") return null;

  // Fast path: PATH already looks like a login-shell PATH — skip the spawn.
  if (isLikelyLoginPath(env, platform)) return null;

  const primary = pickShell(os, env);
  // Try the user's shell first, then POSIX fallbacks. Covers a non-POSIX login
  // shell (nu/fish) where our `-ilc printf` line would not run.
  const shells = [primary, "/bin/zsh", "/bin/bash", "/bin/sh"].filter(
    (shell, i, all) => shell && all.indexOf(shell) === i,
  );

  const args = ["-ilc", `printf '%s' "${START}\${PATH}${END}"`];

  // Spread the real env so rc files that reference $HOME/$USER still work, but
  // suppress startup hooks that can hang the spawn (oh-my-zsh auto-update, the
  // zsh tmux plugin) or paginate output past the timeout.
  const childEnv = {
    ...env,
    DISABLE_AUTO_UPDATE: "true",
    ZSH_TMUX_AUTOSTARTED: "true",
    ZSH_TMUX_AUTOSTART: "false",
    GIT_PAGER: "cat",
    PAGER: "cat",
  };

  return shells.reduce(
    (previous, shell) =>
      previous.then(
        (resolved) => resolved || runLoginShell(execFile, shell, args, childEnv).catch(() => null),
      ),
    Promise.resolve(null),
  );
}

/**
 * Union two PATH strings, login PATH taking priority, de-duplicating entries.
 * Preserves any directory the current process had that the login shell lacks
 * (rare, but e.g. an app-injected dir), so this is a real merge rather than a
 * replace.
 *
 * @param {string} currentPath
 * @param {string} loginPath
 * @returns {string}
 */
function mergePath(currentPath, loginPath) {
  const seen = new Set();
  const out = [];
  for (const part of [loginPath, currentPath]) {
    if (!part) continue;
    for (const dir of part.split(":")) {
      if (dir && !seen.has(dir)) {
        seen.add(dir);
        out.push(dir);
      }
    }
  }
  return out.join(":");
}

module.exports = {
  resolveLoginShellPath,
  mergePath,
  // Exported for unit tests.
  extractPath,
  isLikelyLoginPath,
  stripAnsi,
};
