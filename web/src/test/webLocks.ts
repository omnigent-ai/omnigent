type LockTask = (lock: { name: string } | null) => unknown;

/**
 * Web Locks as windows share them (jsdom has none): requests for a name run one at a time, and
 * `ifAvailable` doesn't wait. Returns the held names: add one for another window's lock (which
 * requests don't wait for), delete one for a window gone.
 */
export function installWebLocks(heldNames: Iterable<string> = []): Set<string> {
  const held = new Set(heldNames);
  const tails = new Map<string, Promise<unknown>>();
  Object.defineProperty(navigator, "locks", {
    configurable: true,
    value: {
      request: (name: string, options: { ifAvailable?: boolean } | LockTask, task?: LockTask) => {
        const run = (typeof options === "function" ? options : task)!;
        if (typeof options === "object" && options.ifAvailable && held.has(name)) {
          return Promise.resolve(run(null));
        }
        const result = (tails.get(name) ?? Promise.resolve()).then(() => {
          held.add(name);
          return run({ name });
        });
        tails.set(
          name,
          result.then(
            () => held.delete(name),
            () => held.delete(name),
          ),
        );
        return result;
      },
      query: async () => ({ held: [...held].map((name) => ({ name })) }),
    },
  });
  return held;
}
