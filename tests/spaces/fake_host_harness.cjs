// Drives the space preview's stand-in host under Node, with no browser. It plays the frame side
// over a MessagePort: it says hello, takes the connect message, and sends SDK-shaped requests.
// Usage: node fake_host_harness.cjs SCENARIO.json. The scenario lists steps in order: a request,
// or a control (hold, release, releaseKeepHolding, cancel a request by its index, theme, or wait).
// Answers arrive asynchronously, so a held request may stay unanswered; after the steps the harness
// waits settleMs and reports each request as answered or not. Prints JSON: { connected, init,
// responses, events, state }. Events are the host's messages other than answers (for example ui.theme).
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const scenario = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const contract = scenario.contract;
const types = contract.bootstrapConfig;
const frameId = 'space';
const nonce = 'harness-nonce';

const listeners = [];
globalThis.window = {
  addEventListener(type, listener) {
    if (type === 'message') listeners.push(listener);
  },
  postMessage() {},
};
let mountedFrame = null;
globalThis.document = {
  createElement(tag) {
    return { tagName: tag, style: {}, setAttribute(name, value) { this[name] = value; } };
  },
  body: {
    appendChild(element) {
      mountedFrame = element;
    },
  },
};

const hostSource = fs.readFileSync(path.join(scenario.scriptsDir, 'fake_host.js'), 'utf8');
vm.runInThisContext(hostSource);
const host = globalThis.window.OmnigentPreviewHost;

const sent = [];
const frameWindow = {
  postMessage(message, _origin, transfer) {
    sent.push({ message, port: transfer ? transfer[0] : null });
  },
};

function deliverFromFrame(data) {
  for (const listener of listeners) listener({ data, source: frameWindow });
}

const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

async function main() {
  host.configure({ failures: scenario.failures || [] });
  host.mount({
    contract,
    frameId,
    nonce,
    srcdoc: '',
    context: scenario.context,
    seed: scenario.seed,
  });
  mountedFrame.contentWindow = frameWindow;
  deliverFromFrame({ type: types.helloType, frameId, nonce });
  const connect = sent.find((item) => item.message.type === types.connectType);
  if (!connect || !connect.port) {
    console.log(JSON.stringify({ connected: host.connected(), init: null, responses: [], state: {} }));
    return;
  }
  const port = connect.port;
  let init = null;
  const events = [];
  const requests = [];
  const byId = new Map();
  const initReceived = new Promise((resolve) => {
    port.on('message', (message) => {
      if (message.kind === 'init') {
        init = message.context;
        resolve();
        return;
      }
      if (message.kind === 'response') {
        const request = byId.get(message.id);
        if (request) request.response = message;
      }
      if (message.kind === 'event') events.push(message);
    });
  });
  await initReceived;

  const steps = scenario.steps || (scenario.requests || []).map((request) => ({ request }));
  for (const step of steps) {
    if (step.control === 'hold') {
      host.configure({ hold: true });
    } else if (step.control === 'release') {
      host.release();
    } else if (step.control === 'releaseKeepHolding') {
      host.release({ keepHolding: true });
    } else if (step.control === 'cancel') {
      port.postMessage({ v: 1, kind: 'cancel', id: requests[step.request].id });
    } else if (step.control === 'hidden') {
      host.configure({ hidden: step.hidden });
    } else if (step.control === 'theme') {
      host.configure({ theme: step.theme });
    } else if (step.control === 'wait') {
      await sleep(step.ms);
    } else if (step.request) {
      const id = `req-${requests.length + 1}`;
      const entry = { id, method: step.request.method, response: null };
      requests.push(entry);
      byId.set(id, entry);
      port.postMessage({
        v: 1,
        kind: 'request',
        id,
        method: step.request.method,
        params: step.request.params || {},
        deadlineMs: 5000,
      });
    } else {
      throw new Error(`unknown harness step: ${JSON.stringify(step)}`);
    }
    // Port messages are delivered asynchronously: let the host take this step before the next.
    await sleep(5);
  }
  await sleep(scenario.settleMs === undefined ? 300 : scenario.settleMs);
  const responses = requests.map((entry) => {
    if (!entry.response) return { method: entry.method, answered: false };
    const response = entry.response;
    return {
      method: entry.method,
      answered: true,
      ok: response.ok,
      result: response.result,
      error: response.error,
    };
  });
  port.close();
  console.log(
    JSON.stringify({ connected: host.connected(), init, responses, events, state: host.state() }),
  );
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
