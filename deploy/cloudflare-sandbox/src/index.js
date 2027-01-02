// Omnigent sandbox controller for Cloudflare Containers.
//
// The Omnigent server's built-in `cloudflare` sandbox provider
// (omnigent/onboarding/sandboxes/cloudflare.py) calls this Worker over HTTPS.
// Each managed host gets its own Durable Object, which owns one container that
// boots straight into `omnigent host` (see start_host.sh) and dials back to
// the server. The API is the lifecycle only: there is no exec endpoint.
//
//   GET    /healthz                       -> {ok: true}
//   POST   /v1/sandboxes                  {sandbox_id}       reserve an ID
//   POST   /v1/sandboxes/:id/start        {host_id, ...}     start the container
//   GET    /v1/sandboxes/:id                                 status
//   POST   /v1/sandboxes/:id/keepalive                       push the idle deadline
//   DELETE /v1/sandboxes/:id                                 release the container
//
// Every endpoint requires `Authorization: Bearer <CONTROL_TOKEN>`.

import { DurableObject } from "cloudflare:workers";
import { handleSandbox } from "./host.js";
import { json, route, validSandboxId } from "./protocol.js";

// The container stops once its Durable Object has handled no request for this
// long. The server's keepalive (about every 10 minutes while a runner is
// connected) pushes it forward, so a host the server has dropped is reclaimed.
const DEFAULT_IDLE_TIMEOUT_S = 15 * 60;
const MAX_BODY_BYTES = 256 * 1024;
const STATE_KEY = "sandbox";

async function authorized(request, secret) {
  if (typeof secret !== "string" || secret.length < 32) return false;
  const encoder = new TextEncoder();
  const supplied = request.headers.get("Authorization") || "";
  // Compare digests so the comparison takes the same time whatever was sent.
  const a = await crypto.subtle.digest("SHA-256", encoder.encode(supplied));
  const b = await crypto.subtle.digest("SHA-256", encoder.encode(`Bearer ${secret}`));
  return crypto.subtle.timingSafeEqual(a, b);
}

export default {
  async fetch(request, env) {
    if (!(await authorized(request, env.CONTROL_TOKEN))) return json({ error: "unauthorized" }, 401);
    const matched = route(request.method, new URL(request.url).pathname);
    if ("status" in matched) {
      return json({ error: matched.status === 404 ? "not found" : "method not allowed" }, matched.status);
    }
    if (matched.action === "health") return json({ ok: true });

    let body = {};
    if (request.method === "POST") {
      const raw = await request.text();
      if (new TextEncoder().encode(raw).byteLength > MAX_BODY_BYTES) return json({ error: "body too large" }, 413);
      try {
        body = raw ? JSON.parse(raw) : {};
      } catch {
        return json({ error: "invalid JSON" }, 400);
      }
    }

    let id = matched.id;
    if (matched.action === "reserve") {
      id = body?.sandbox_id;
      if (!validSandboxId(id)) return json({ error: "invalid sandbox_id" }, 400);
    }
    const result = await env.SANDBOXES.get(env.SANDBOXES.idFromName(id)).handle(matched.action, id, body);
    return json(result.body, result.status);
  },
};

export class OmnigentSandbox extends DurableObject {
  /** Generation whose container exit this instance is watching; lost on restart. */
  watching = -1;

  constructor(ctx, env) {
    super(ctx, env);
    // A restarted Durable Object has lost its exit watch and may have missed
    // an exit, so compare the stored status with the real container first.
    ctx.blockConcurrencyWhile(async () => {
      await this.run("reconcile", "", null);
    });
  }

  /** API entry point, called by the Worker over RPC. */
  async handle(action, sandboxId, body) {
    const { status, body: payload } = await this.run(action, sandboxId, body);
    return { status, body: payload };
  }

  /** Scheduled by the lifecycle logic only while a sandbox is still starting. */
  async alarm() {
    await this.run("reconcile", "", null);
  }

  async run(action, sandboxId, body) {
    // One lifecycle step at a time for this sandbox.
    const result = await this.ctx.blockConcurrencyWhile(() => {
      const c = this.ctx.container;
      const container = c
        ? {
            get running() {
              return c.running;
            },
            start: (env) => {
              c.start({ image: c.images.host, instance: this.env.INSTANCE_TYPE || "standard-2", enableInternet: true, env });
              // Not awaited: this resolves only once the container is up. The
              // first start of a new image takes longer than the 30 seconds
              // blockConcurrencyWhile() allows before it resets this object.
              this.ctx.waitUntil(c.setInactivityTimeout(this.idleTimeoutMs()).catch(() => undefined));
            },
            keepAlive: async () => {
              if (c.running) await c.setInactivityTimeout(this.idleTimeoutMs());
            },
            destroy: async () => {
              if (c.running) await c.destroy();
            },
          }
        : null;
      return handleSandbox(action, sandboxId, body, {
        container,
        state: {
          get: () => this.ctx.storage.get(STATE_KEY),
          put: (record) => this.ctx.storage.put(STATE_KEY, record),
        },
        now: () => Date.now(),
        schedule: (at) => this.ctx.storage.setAlarm(at),
        origin: this.env.OMNIGENT_ORIGIN,
      });
    });
    if (result.watch !== undefined) this.watch(result.watch);
    return result;
  }

  idleTimeoutMs() {
    const seconds = Number(this.env.IDLE_TIMEOUT_S);
    return (Number.isInteger(seconds) && seconds >= 60 && seconds <= 86400 ? seconds : DEFAULT_IDLE_TIMEOUT_S) * 1000;
  }

  /**
   * Report the exit of this generation's container. The report carries the
   * generation so a late one cannot overwrite a newer start. The watch does
   * not survive a restart of this object; the reconcile in the constructor
   * covers that gap.
   */
  watch(generation) {
    const c = this.ctx.container;
    if (!c || !c.running || this.watching === generation) return;
    // A restarted Durable Object comes back with no idle timeout at all, which
    // would let a container nobody uses run forever, so set it again.
    if (this.watching === -1) this.ctx.waitUntil(c.setInactivityTimeout(this.idleTimeoutMs()).catch(() => undefined));
    this.watching = generation;
    const exited = c
      .monitor()
      .then(
        () => true,
        () => false,
      )
      .then((ok) => this.run("container_exit", "", { generation, ok }))
      .then(
        () => undefined,
        () => undefined,
      );
    this.ctx.waitUntil(exited);
  }
}
