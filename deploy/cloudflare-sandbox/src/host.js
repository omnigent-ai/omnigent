// Lifecycle of one sandbox (one container that runs one Omnigent host).
//
// Pure logic over ports, so `node --test` can run it without workerd; the
// Durable Object in index.js supplies the real container and storage.
//
// The status describes the container only. Whether the Omnigent host inside it
// has registered is the server's to know, and is not tracked here:
//
//   reserved    ID reserved, nothing started
//   starting    container start requested, not yet seen running
//   running     the container runs
//   stopped     the container is gone
//   failed      the start failed, or the container exited with an error
//   terminated  resources released; the ID is a tombstone
//
// The launch token, the host config and the environment are handed to the
// container and never stored.

import { planStart, workspacePath } from "./protocol.js";

/**
 * How often a sandbox that is still `starting` is rechecked.
 *
 * There is deliberately NO periodic check once the container runs. Every alarm
 * counts as activity for the container's idle timeout, so a recurring alarm
 * would keep a forgotten container alive forever. After startup, an exit is
 * noticed by the exit watch, by the check on every API call, and by the check
 * when the Durable Object restarts.
 */
export const RECHECK_MS = 30_000;
/**
 * How long a start may stay `starting` without the container being seen
 * running. Host registration is not timed here: the server has its own
 * deadline and calls terminate when it passes.
 */
export const STARTUP_TIMEOUT_MS = 180_000;

const ACTIVE = new Set(["starting", "running"]);
const isActive = (record) => !!record && ACTIVE.has(record.status);

/** Bring the stored status in line with the real container. */
async function reconcile(record, container, deps) {
  if (!isActive(record)) return record;
  let next = null;
  if (container.running) {
    if (record.status === "starting") next = { ...record, status: "running" };
  } else if (record.status === "running") {
    next = { ...record, status: "stopped", reason: "container is no longer running" };
  } else if (deps.now() - (record.startedAt ?? record.createdAt) >= STARTUP_TIMEOUT_MS) {
    next = { ...record, status: "failed", reason: "startup timeout: container never ran" };
  }
  if (!next) return record;
  await deps.state.put(next);
  return next;
}

/**
 * @param {"reserve"|"start"|"get"|"keepalive"|"terminate"|"reconcile"|"container_exit"} action
 *   `reconcile` and `container_exit` are raised by the Durable Object itself
 *   and are not reachable from the API.
 * @param {string} sandboxId
 * @param {unknown} body
 * @param {{
 *   container: {running: boolean, start(env: Record<string, string>): void | Promise<void>, keepAlive(): Promise<void>, destroy(): Promise<void>} | null,
 *   state: {get(): Promise<object | undefined>, put(record: object): Promise<void>},
 *   now(): number,
 *   schedule(at: number): Promise<void>,
 *   origin: string,
 * }} deps
 * @returns {Promise<{status: number, body: object, watch?: number}>} `watch` is
 *   set while a container of that generation runs and its exit should be watched.
 */
export async function handleSandbox(action, sandboxId, body, deps) {
  const c = deps.container;
  if (!c) return { status: 503, body: { error: "container binding missing" } };
  const stored = await deps.state.get();

  // A late exit report must not rewrite a newer generation, a terminated
  // sandbox, or one whose container is in fact running.
  if (action === "container_exit") {
    if (!isActive(stored) || stored.generation !== body.generation || c.running) {
      return { status: 200, body: { ignored: true } };
    }
    const next = body.ok
      ? { ...stored, status: "stopped", reason: "container exited" }
      : { ...stored, status: "failed", reason: "container exited with an error" };
    await deps.state.put(next);
    return { status: 200, body: { status: next.status } };
  }

  // A terminated sandbox must not have a container. If an earlier destroy
  // failed, finish the cleanup now and keep retrying until it is gone.
  if (stored?.status === "terminated" && c.running && action !== "terminate") {
    try {
      await c.destroy();
    } catch {
      await deps.schedule(deps.now() + RECHECK_MS);
    }
  }

  const record = await reconcile(stored, c, deps);
  const finish = async (status, payload, current = record) => {
    if (!isActive(current)) return { status, body: payload };
    if (current.status === "starting") await deps.schedule(deps.now() + RECHECK_MS);
    return c.running ? { status, body: payload, watch: current.generation } : { status, body: payload };
  };
  const view = (current) => ({
    sandbox_id: current?.sandboxId ?? sandboxId,
    status: current?.status ?? "absent",
    running: c.running,
    generation: current?.generation ?? 0,
    ...(current?.reason ? { reason: current.reason } : {}),
  });

  switch (action) {
    case "reconcile":
    case "get":
      return finish(200, view(record));

    case "reserve": {
      if (record?.status === "terminated") return { status: 409, body: { error: "sandbox terminated" } };
      if (record) return finish(200, view(record));
      const created = { sandboxId, status: "reserved", generation: 0, createdAt: deps.now() };
      await deps.state.put(created);
      return { status: 201, body: view(created) };
    }

    case "keepalive":
      if (c.running && isActive(record)) await c.keepAlive();
      return finish(200, view(record));

    case "terminate": {
      // Tombstone first, so a concurrent or retried start cannot revive it.
      const now = deps.now();
      const tombstone = {
        ...(record ?? { sandboxId, generation: 0, createdAt: now }),
        status: "terminated",
        reason: null,
      };
      await deps.state.put(tombstone);
      if (c.running) {
        try {
          await c.destroy();
        } catch {
          // The tombstone stands but the compute is not released. Say so, so
          // the caller retries, and retry from here as well.
          await deps.schedule(deps.now() + RECHECK_MS);
          return { status: 503, body: { ...view(tombstone), error: "container destroy failed; retry terminate" } };
        }
      }
      return { status: 200, body: view(tombstone) };
    }

    case "start": {
      const plan = planStart(body, deps.origin);
      if (!plan.ok) return { status: 400, body: { error: plan.error } };
      if (!record) return { status: 404, body: { error: "sandbox is not reserved" } };
      if (record.status === "terminated") return { status: 409, body: { error: "sandbox terminated" } };
      const workspace = workspacePath(body);
      if (record.status !== "reserved") {
        if (record.hostId !== plan.hostId || record.hostName !== plan.hostName) {
          return { status: 409, body: { error: "sandbox already started for another host" } };
        }
        // A retried start of a sandbox that is already up is not an error.
        if (isActive(record) && c.running) return finish(200, { ...view(record), workspace });
        if (isActive(record)) return finish(409, { ...view(record), error: "start already in progress" });
        // The workspace lived in the container that is gone. Never bring up a
        // new, empty one under the same ID as if it were the old one.
        return { status: 409, body: { ...view(record), error: "sandbox stopped; it cannot be restarted" } };
      }
      const now = deps.now();
      const starting = {
        ...record,
        status: "starting",
        generation: record.generation + 1,
        startedAt: now,
        reason: null,
        hostId: plan.hostId,
        hostName: plan.hostName,
      };
      // Record the intent before calling the platform. The token is never written.
      await deps.state.put(starting);
      try {
        // Returns before the container is up; a start that fails later is
        // reported by the exit watch.
        await c.start(plan.env);
      } catch {
        const failed = { ...starting, status: "failed", reason: "container start failed" };
        await deps.state.put(failed);
        return { status: 503, body: { ...view(failed), error: "container start failed; terminate before retrying" } };
      }
      const current = c.running ? { ...starting, status: "running" } : starting;
      if (current !== starting) await deps.state.put(current);
      return finish(202, { ...view(current), workspace }, current);
    }

    default:
      return { status: 404, body: { error: "not found" } };
  }
}
