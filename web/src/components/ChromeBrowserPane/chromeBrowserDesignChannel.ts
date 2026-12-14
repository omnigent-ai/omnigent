// The design tools' requests to the Chrome browser's runner, over the pane's stream: each
// `design` message gets its `design_result`, matched by id. A connection says in `ready` which
// operations its runner answers; one that drops fails whatever it hadn't answered, and what the
// last one said holds until the next says otherwise, so a quick reconnect changes nothing.
import type {
  ChromeBrowserClientMessage,
  ChromeBrowserDesignOp,
  ChromeBrowserDesignRequest,
  ChromeBrowserServerMessage,
} from "./chromeBrowserProtocol";

/**
 * How long each operation is waited for. A hover asks again as the pointer moves, so a page
 * slow to answer one isn't waited on long; the runner gives up on a stuck page at 2 s.
 */
export const DESIGN_REQUEST_MS: Record<ChromeBrowserDesignOp, number> = {
  hit_test: 1000,
  react: 2500,
};

const NOT_ANSWERED = "This browser doesn't answer the design tools.";
const DROPPED = "The browser's connection dropped.";
const NO_ANSWER = "The browser didn't answer in time.";

type DesignResult = Extract<ChromeBrowserServerMessage, { type: "design_result" }>;

interface Pending {
  resolve: (answer: string) => void;
  reject: (error: Error) => void;
  timer: ReturnType<typeof setTimeout>;
}

export class ChromeBrowserDesignChannel {
  private ops: ReadonlySet<ChromeBrowserDesignOp> = new Set();
  private connected = false;
  private readonly pending = new Map<string, Pending>();
  private readonly listeners = new Set<() => void>();
  private nextId = 0;
  private readonly send: (message: ChromeBrowserClientMessage) => boolean;

  /** `send`: put a message on the pane's current connection; false when there's none. */
  constructor(send: (message: ChromeBrowserClientMessage) => boolean) {
    this.send = send;
  }

  /** A connection is ready, its runner answering `ops`. */
  connect(ops: readonly ChromeBrowserDesignOp[]): void {
    this.fail(DROPPED);
    this.connected = true;
    this.ops = new Set(ops);
    this.notify();
  }

  /** The connection went: nothing it was asked will be answered. */
  disconnect(): void {
    this.connected = false;
    this.fail(DROPPED);
  }

  /** Whether the runner answers `op`, as the latest connection said. */
  supports(op: ChromeBrowserDesignOp): boolean {
    return this.ops.has(op);
  }

  /** Ask the runner: the page's answer (untrusted JSON), or a rejection saying why not. */
  request(request: ChromeBrowserDesignRequest): Promise<string> {
    if (!this.ops.has(request.op)) return Promise.reject(new Error(NOT_ANSWERED));
    if (!this.connected) return Promise.reject(new Error(DROPPED));
    this.nextId += 1;
    const id = `d${this.nextId}`;
    return new Promise<string>((resolve, reject) => {
      const timer = setTimeout(
        () => this.settle(id)?.reject(new Error(NO_ANSWER)),
        DESIGN_REQUEST_MS[request.op],
      );
      this.pending.set(id, { resolve, reject, timer });
      if (!this.send({ type: "design", id, ...request })) {
        this.settle(id)?.reject(new Error(DROPPED));
      }
    });
  }

  /** Put a message on the connection for the tools (a wheel turn over Annotate). */
  sendInput(message: ChromeBrowserClientMessage): boolean {
    return this.send(message);
  }

  /** A `design_result` arrived; one for a request no longer waiting is dropped. */
  answer(message: DesignResult): void {
    const pending = this.settle(message.id);
    if (!pending) return;
    if (message.result !== undefined) pending.resolve(message.result);
    else pending.reject(new Error(message.error ?? NO_ANSWER));
  }

  /** Whether the runner answers any operation, kept up to date (useSyncExternalStore). */
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  private settle(id: string): Pending | undefined {
    const pending = this.pending.get(id);
    if (!pending) return undefined;
    this.pending.delete(id);
    clearTimeout(pending.timer);
    return pending;
  }

  private fail(reason: string): void {
    for (const id of [...this.pending.keys()]) this.settle(id)?.reject(new Error(reason));
  }

  private notify(): void {
    for (const listener of [...this.listeners]) listener();
  }
}
