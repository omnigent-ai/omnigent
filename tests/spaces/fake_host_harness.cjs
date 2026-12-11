// Drives the space preview's stand-in host under Node, with no browser. It plays the frame side
// over a MessagePort: it says hello, takes the connect message, and sends SDK-shaped requests.
// Usage: node fake_host_harness.cjs SCENARIO.json. Prints JSON: { connected, init, responses, state }.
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
    console.log(JSON.stringify({ connected: host.connected(), init: null, responses: [] }));
    return;
  }
  const port = connect.port;
  const pending = new Map();
  let init = null;
  const initReceived = new Promise((resolve) => {
    port.on('message', (message) => {
      if (message.kind === 'init') {
        init = message.context;
        resolve();
        return;
      }
      if (message.kind === 'response') {
        const resolveRequest = pending.get(message.id);
        if (resolveRequest) {
          pending.delete(message.id);
          resolveRequest(message);
        }
      }
    });
  });
  await initReceived;

  const responses = [];
  let counter = 0;
  for (const request of scenario.requests || []) {
    counter += 1;
    const id = `req-${counter}`;
    const response = await new Promise((resolve) => {
      pending.set(id, resolve);
      port.postMessage({
        v: 1,
        kind: 'request',
        id,
        method: request.method,
        params: request.params || {},
        deadlineMs: 5000,
      });
    });
    responses.push({ method: request.method, ok: response.ok, result: response.result, error: response.error });
  }
  port.close();
  console.log(JSON.stringify({ connected: host.connected(), init, responses, state: host.state() }));
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
