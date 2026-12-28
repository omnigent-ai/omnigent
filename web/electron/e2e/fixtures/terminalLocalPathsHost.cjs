// Preloaded before main.js in the terminal local-paths journey: main's handler is the real one,
// told that one host ID is this machine, as an enrolled host daemon would make it.
"use strict";

const path = require("node:path");

const localPathsModule = require(path.resolve(__dirname, "../../src/terminalLocalPaths.js"));
const register = localPathsModule.registerTerminalLocalPaths;

globalThis.terminalLocalPathsHostChecks = [];
localPathsModule.registerTerminalLocalPaths = (options) =>
  register({
    ...options,
    isHostThisMachine: ({ hostId, serverUrl }) => {
      globalThis.terminalLocalPathsHostChecks.push({ hostId, serverUrl });
      return hostId === "host_this_machine" && typeof serverUrl === "string" && serverUrl !== "";
    },
  });
