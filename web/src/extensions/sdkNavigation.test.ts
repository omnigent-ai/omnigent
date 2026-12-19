import { afterEach, describe, expect, it } from "vitest";
import { defineExtension, type ExtensionContext } from "../../../sdks/web-extension/src/index";
import {
  EXTENSION_RPC_SOURCE,
  type ExtensionIdentity,
  type ExtensionRequestMessage,
} from "../../../sdks/web-extension/src/protocol";

const IDENTITY: ExtensionIdentity = {
  extensionId: "acme.playbooks",
  pageId: "home",
  view: "page",
  nonce: "nonce-1",
  apiVersion: 1,
};

/** Activate the SDK against a fake host port with per-method canned results. */
async function activate(results: Record<string, unknown> = {}): Promise<{
  context: ExtensionContext;
  requests: ExtensionRequestMessage[];
}> {
  globalThis.__OMNIGENT_EXTENSION__ = IDENTITY;
  const requests: ExtensionRequestMessage[] = [];
  const port = {
    onmessage: null as ((event: MessageEvent<unknown>) => void) | null,
    start() {},
    close() {},
    postMessage(message: { type: string }) {
      if (message.type !== "request") return;
      const request = message as ExtensionRequestMessage;
      requests.push(request);
      const response = {
        ...IDENTITY,
        source: EXTENSION_RPC_SOURCE,
        type: "response",
        requestId: request.requestId,
        result: request.method in results ? results[request.method] : null,
      };
      queueMicrotask(() => port.onmessage?.({ data: response } as MessageEvent<unknown>));
    },
  };
  const context = new Promise<ExtensionContext>((resolve) => {
    defineExtension({ activate: resolve });
  });
  window.dispatchEvent(
    Object.assign(new Event("message"), {
      source: window.parent,
      ports: [port],
      data: {
        ...IDENTITY,
        source: EXTENSION_RPC_SOURCE,
        type: "init",
        capabilities: ["navigation.openNewSession", "agents.list", "sandboxes.listProviders"],
      },
    }),
  );
  return { context: await context, requests };
}

afterEach(() => {
  window.dispatchEvent(new Event("pagehide"));
  delete globalThis.__OMNIGENT_EXTENSION__;
});

describe("extension SDK new-session APIs", () => {
  it("forwards supplied prefill fields and omits undefined ones", async () => {
    const { context, requests } = await activate();
    const options = {
      projectId: "project-1",
      prompt: "Draft the release notes",
      agent: "triager",
      harness: "claude-sdk",
      sandboxProvider: "daytona",
    };

    await context.navigation.openNewSession(options);
    await context.navigation.openNewSession();
    await context.navigation.openNewSession({
      projectId: undefined,
      prompt: "Review",
      agent: undefined,
      harness: undefined,
      sandboxProvider: undefined,
    });

    expect(requests.map(({ method, params }) => ({ method, params }))).toStrictEqual([
      { method: "navigation.openNewSession", params: options },
      { method: "navigation.openNewSession", params: {} },
      { method: "navigation.openNewSession", params: { prompt: "Review" } },
    ]);
  });

  it("reconstructs per-agent harnesses from the wire response and forwards sandbox discovery", async () => {
    const { context, requests } = await activate({
      "agents.list": {
        harnesses: [{ id: "claude-sdk", label: "Claude Agent SDK" }],
        agents: [
          {
            name: "claude-native-ui",
            label: "Claude Code",
            kind: "harness",
            harness: "claude-native",
            supportsHarnessChoice: false,
          },
          {
            name: "triager",
            label: "Triager",
            kind: "agent",
            harness: "pi",
            supportsHarnessChoice: true,
          },
        ],
      },
      "sandboxes.listProviders": [{ id: "modal", label: "Modal Sandbox" }],
    });

    const agents = await context.agents.list();
    const providers = await context.sandboxes.listProviders();

    expect(agents).toStrictEqual([
      {
        name: "claude-native-ui",
        label: "Claude Code",
        kind: "harness",
        harness: "claude-native",
        harnesses: [],
      },
      {
        name: "triager",
        label: "Triager",
        kind: "agent",
        harness: "pi",
        harnesses: [{ id: "claude-sdk", label: "Claude Agent SDK" }],
      },
    ]);
    expect(providers).toStrictEqual([{ id: "modal", label: "Modal Sandbox" }]);
    expect(requests.map(({ method, params }) => ({ method, params }))).toStrictEqual([
      { method: "agents.list", params: {} },
      { method: "sandboxes.listProviders", params: {} },
    ]);
  });
});
