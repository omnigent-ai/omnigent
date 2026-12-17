// Dictation through the iOS shell's on-device transcriber
// (web/ios/Omnigent/NativeDictation.swift). Same surface as DictationSession,
// so ComposerMicButton drives both the same way.

import { DictationBusyError, type DictationSessionEvents } from "@/lib/dictation";
import {
  nativeDictationBridge,
  type NativeDictationBridge,
  type NativeDictationEvent,
} from "@/lib/nativeBridge";

/** The device can't transcribe this take (for example, its language). */
export class NativeDictationUnavailableError extends Error {}

export interface NativeDictationSessionEvents extends DictationSessionEvents {
  /** The shell ended the take on its own, after sending its finals. */
  onEnded: () => void;
}

const STOP_TIMEOUT_MS = 10_000;
// Covers the first take's download of the language's speech model.
const START_TIMEOUT_MS = 120_000;

function startError(event: NativeDictationEvent): Error {
  if (event.code === "busy") return new DictationBusyError();
  if (event.code === "not-allowed") {
    return new DOMException("Microphone access denied", "NotAllowedError");
  }
  if (event.code === "unsupported") return new NativeDictationUnavailableError();
  return new Error(`Native dictation failed: ${event.code ?? "unknown"}`);
}

export class NativeDictationSession {
  private readonly bridge: NativeDictationBridge;
  private readonly id: string;
  private readonly events: NativeDictationSessionEvents;
  private readonly unsubscribe: () => void;
  private stopResolve: ((tail: string) => void) | null = null;
  private stopping: Promise<string> | null = null;
  private closed = false;

  private constructor(
    bridge: NativeDictationBridge,
    id: string,
    events: NativeDictationSessionEvents,
    unsubscribe: () => void,
  ) {
    this.bridge = bridge;
    this.id = id;
    this.events = events;
    this.unsubscribe = unsubscribe;
  }

  /** Resolves once the shell is listening; rejects when it can't start. */
  static start(
    events: NativeDictationSessionEvents,
    lang: string,
  ): Promise<NativeDictationSession> {
    const bridge = nativeDictationBridge();
    if (!bridge) return Promise.reject(new NativeDictationUnavailableError());
    const id = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    return new Promise((resolve, reject) => {
      let session: NativeDictationSession | null = null;
      const timeout = setTimeout(() => {
        unsubscribe();
        bridge.cancelDictation(id);
        reject(new Error("Native dictation did not start"));
      }, START_TIMEOUT_MS);
      const unsubscribe = bridge.onDictation((event) => {
        if (event.id !== id) return;
        if (session) {
          session.handle(event);
        } else if (event.type === "started") {
          clearTimeout(timeout);
          session = new NativeDictationSession(bridge, id, events, unsubscribe);
          resolve(session);
        } else if (event.type === "error") {
          clearTimeout(timeout);
          unsubscribe();
          reject(startError(event));
        }
      });
      bridge.startDictation(id, lang);
    });
  }

  /** Ends the take once the shell has sent its last finals. */
  stop(): Promise<string> {
    if (this.stopping) return this.stopping;
    if (this.closed) return Promise.resolve("");
    this.stopping = new Promise((resolve) => {
      this.stopResolve = resolve;
      this.bridge.stopDictation(this.id);
      setTimeout(() => {
        if (this.closed) return;
        this.events.onError("timeout");
        this.cancel();
      }, STOP_TIMEOUT_MS);
    });
    return this.stopping;
  }

  cancel(): void {
    if (this.closed) return;
    this.close();
    this.bridge.cancelDictation(this.id);
  }

  private handle(event: NativeDictationEvent): void {
    if (this.closed) return;
    if (event.type === "partial") this.events.onPartial(event.text ?? "");
    else if (event.type === "final") this.events.onFinal(event.text ?? "");
    else if (event.type === "stopped" || event.type === "error") {
      // An error reports even during a stop, so the composer keeps words not yet finalized.
      if (event.type === "error") this.events.onError(event.code ?? "failed");
      else if (this.stopResolve === null) this.events.onEnded();
      this.close();
    }
  }

  private close(): void {
    this.closed = true;
    const resolve = this.stopResolve;
    this.stopResolve = null;
    this.unsubscribe();
    resolve?.("");
  }
}
