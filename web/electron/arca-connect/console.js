// Renderer logic for the Arca connect console (see index.html for the page
// and src/arca_connect_window.js for the flow + trust model). Talks only to
// the narrow `window.arcaConnect` bridge exposed by arca_connect_preload.js.
"use strict";

const serverEl = document.getElementById("server");
const titleEl = document.getElementById("title");
const introEl = document.getElementById("intro");
const commandEl = document.getElementById("command");
const commandRow = document.getElementById("command-row");
const commandToggle = document.getElementById("command-toggle");
const consoleEl = document.getElementById("console");
const terminalEl = document.getElementById("terminal");
const statusEl = document.getElementById("status");
const confirmBtn = document.getElementById("confirm");
const cancelBtn = document.getElementById("cancel");
const dismissCountdownEl = document.getElementById("dismiss-countdown");
const resizeHandle = document.getElementById("resize-handle");
let dismissTimer = null;
let dismissAt = null;
let dismissHovered = false;
let popupHeight = 320;
let resizeDrag = null;
let popupResizeQueued = false;

function resizePopup(height) {
  if (document.body.dataset.phase !== "running" || document.body.dataset.result) return;
  const maximum = Math.floor((window.screen.availHeight || window.innerHeight) * 0.8);
  popupHeight = Math.min(maximum, Math.max(320, Math.round(height)));
  if (popupResizeQueued) return;
  popupResizeQueued = true;
  requestAnimationFrame(() => {
    popupResizeQueued = false;
    if (document.body.dataset.phase !== "running" || document.body.dataset.result) return;
    document.body.style.setProperty("--popup-height", `${popupHeight}px`);
    resizeHandle.setAttribute("aria-valuenow", String(popupHeight));
    resizeHandle.setAttribute("aria-valuemax", String(maximum));
    resizeToContent({ height: popupHeight, phase: "running", interactive: true });
  });
}

resizeHandle.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || document.body.dataset.result) return;
  event.preventDefault();
  resizeDrag = { screenY: event.screenY, height: popupHeight };
  resizeHandle.setPointerCapture(event.pointerId);
});
resizeHandle.addEventListener("pointermove", (event) => {
  if (resizeDrag) resizePopup(resizeDrag.height + resizeDrag.screenY - event.screenY);
});
for (const eventName of ["pointerup", "pointercancel", "lostpointercapture"]) {
  resizeHandle.addEventListener(eventName, () => {
    resizeDrag = null;
  });
}
resizeHandle.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
  event.preventDefault();
  resizePopup(popupHeight + (event.key === "ArrowUp" ? 32 : -32));
});

function updateDismissLabel() {
  if (dismissAt === null) return;
  const seconds = Math.max(0, Math.ceil((dismissAt - Date.now()) / 1000));
  dismissCountdownEl.textContent =
    dismissHovered || document.activeElement === dismissCountdownEl
      ? "Dismiss"
      : `Dismissing in ${seconds}s…`;
}

for (const eventName of ["mouseenter", "mouseleave"]) {
  dismissCountdownEl.addEventListener(eventName, () => {
    dismissHovered = eventName === "mouseenter";
    updateDismissLabel();
  });
}
for (const eventName of ["focus", "blur"]) {
  dismissCountdownEl.addEventListener(eventName, updateDismissLabel);
}

function clearDismissCountdown() {
  if (dismissTimer !== null) clearInterval(dismissTimer);
  dismissTimer = null;
  dismissAt = null;
}

window.addEventListener("pagehide", clearDismissCountdown);
dismissCountdownEl.addEventListener("click", () => {
  clearDismissCountdown();
  cancelBtn.click();
});

function renderCommand(command) {
  const fragment = document.createDocumentFragment();
  // Keep quoted arguments together and preserve every character for copying.
  const tokens =
    command.match(/\s+|(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^\s'"\\])+|[\s\S]/g) ?? [];
  let verification = false;
  for (const token of tokens) {
    if (/^\s+$/.test(token)) {
      fragment.append(document.createTextNode(token));
      continue;
    }
    const span = document.createElement("span");
    span.classList.add("command-token");
    if (token === "&&") verification = true;
    if (verification || /^(?:\|\||[;{}|])$/.test(token)) {
      span.classList.add("command-muted");
    } else if (/^['"]?https?:\/\//.test(token)) {
      span.classList.add("command-url");
    } else if (/^--?\w/.test(token)) {
      span.classList.add("command-flag");
    } else if (/^[a-z][\w-]*$/i.test(token)) {
      span.classList.add("command-name");
    }
    span.textContent = token;
    fragment.append(span);
  }
  commandEl.replaceChildren(fragment);
}

let resizeFrame = null;
function resizeToContent(overrides = {}) {
  if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = null;
    window.arcaConnect.resizeToContent({
      height: document.body.getBoundingClientRect().height || document.documentElement.scrollHeight,
      phase: document.body.dataset.phase,
      ...overrides,
    });
  });
}

void document.fonts?.ready.then(resizeToContent).catch(() => {});

window.addEventListener(
  "focus",
  () => {
    if (document.body.dataset.phase !== "asking") return;
    requestAnimationFrame(() => confirmBtn.focus({ preventScroll: true }));
  },
  { once: true },
);

commandToggle.addEventListener("click", () => {
  const expanded = commandToggle.getAttribute("aria-expanded") !== "true";
  const label = expanded ? "Collapse command" : "Expand command";
  commandRow.dataset.expanded = String(expanded);
  commandToggle.setAttribute("aria-expanded", String(expanded));
  commandToggle.setAttribute("aria-label", label);
  commandToggle.title = label;
  resizeToContent();
});

window.arcaConnect.onInit(({ serverUrl, command, reason }) => {
  titleEl.after(consoleEl);
  // textContent only: the server URL is remote-influenced data.
  serverEl.textContent = serverUrl;
  renderCommand(command);
  const reconnect = reason === "preview-reconnect";
  titleEl.textContent = reconnect
    ? "Reconnect Arca for this preview?"
    : "Connect your Arca instance?";
  introEl.textContent = reconnect ? "To load this preview, allow " : "Allow ";
  confirmBtn.textContent = reconnect ? "Reconnect" : "Connect";
  resizeToContent();
  confirmBtn.focus({ preventScroll: true });
});

confirmBtn.addEventListener("click", () => {
  window.arcaConnect.confirm();
});
cancelBtn.addEventListener("click", () => {
  window.arcaConnect.cancel();
});

window.arcaConnect.onStarted(({ login, command }) => {
  clearDismissCountdown();
  document.querySelector(".connection-band").after(consoleEl);
  delete document.body.dataset.result;
  renderCommand(command);
  // Reveal the terminal pane beneath the command.
  document.body.dataset.phase = "running";
  titleEl.textContent = login ? "Sign in to connect" : "Connecting…";
  cancelBtn.textContent = "Cancel connection";
  resizeToContent();
  // Mount the terminal now that its container has real dimensions.
  requestAnimationFrame(() => ensureTerminal());
  // The button itself carries the progress: spinner + "Connecting…".
  confirmBtn.disabled = true;
  confirmBtn.classList.add("loading");
  confirmBtn.textContent = login ? "Signing in…" : "Connecting…";
  statusEl.dataset.kind = "";
  statusEl.textContent = login
    ? "Complete sign-in in your browser. If no browser opened, check that Arca Companion is running. Credentials stay on the Arca instance."
    : "A cold instance can take a few minutes.";
});

// The output pane is a real terminal (xterm.js, read-only), so arca/ssh ANSI
// output — colors, \r progress rewrites, cursor movement — renders exactly as
// it would in a shell. Loaded from the packaged node_modules (UMD globals:
// `Terminal`, `FitAddon`); created lazily on first output since the pane is
// hidden (zero-sized) until the run starts.
let term = null;
let fitAddon = null;

function isCopyShortcut(event) {
  return (
    (event.ctrlKey || event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    event.key?.toLowerCase() === "c"
  );
}

function ensureTerminal() {
  if (term !== null) return term;
  term = new window.Terminal({
    convertEol: true, // ssh output is \n-terminated
    disableStdin: true,
    fontSize: 11,
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
    theme: { background: "#0d1117", foreground: "#e6edf3" },
  });
  fitAddon = new window.FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  // xterm turns Ctrl+C into ^C and cancels the keydown; let a selection copy instead.
  term.attachCustomKeyEventHandler((event) => !(isCopyShortcut(event) && term.hasSelection()));
  term.open(terminalEl);
  fitAddon.fit();
  // The pane also shrinks without a window resize, e.g. when a failure message appears.
  new window.ResizeObserver(() => fitAddon.fit()).observe(terminalEl);
  return term;
}

window.arcaConnect.onOutput((text) => {
  const terminal = ensureTerminal();
  terminal.write(text);
});

window.arcaConnect.onDone(({ ok, error }) => {
  clearDismissCountdown();
  resizeDrag = null;
  document.body.dataset.result = ok ? "success" : "error";
  titleEl.textContent = ok ? "Connected!" : "Connection failed";
  statusEl.dataset.kind = ok ? "ok" : "error";
  statusEl.textContent = ok ? "Your host should appear online shortly." : error;
  confirmBtn.classList.remove("loading");
  confirmBtn.hidden = ok;
  if (ok) {
    dismissAt = Date.now() + 10000;
    updateDismissLabel();
    dismissTimer = setInterval(() => {
      const seconds = Math.max(0, Math.ceil((dismissAt - Date.now()) / 1000));
      if (seconds === 0) {
        clearDismissCountdown();
        cancelBtn.click();
        return;
      }
      updateDismissLabel();
    }, 1000);
  } else {
    confirmBtn.disabled = false;
    confirmBtn.replaceChildren(
      document.getElementById("retry-button-content").content.cloneNode(true),
    );
    cancelBtn.textContent = "Cancel";
  }
  resizeToContent();
});
