/**
 * Independent Read-Aloud playback controller.
 *
 * Plays a completed assistant reply using either the browser's Web Speech
 * synthesis or the server's streaming TTS endpoint (``POST /v1/voice/tts``
 * backed by OpenAI or ElevenLabs). Never triggers a model turn or agent action.
 *
 * Singleton coordinator: starting playback on a new message stops any previous
 * playback immediately so two replies never talk over each other.
 */

import { useSyncExternalStore } from "react";
import { showToast } from "@/components/ui/toast";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import {
  resolveEffectiveTts,
  sanitizeTextForSpeech,
  voiceScopeKey,
  confirmedVoiceSettings,
} from "./voicePreferences";

export type ReadAloudPhase = "idle" | "loading" | "ready" | "playing";

export interface ReadAloudState {
  activeId: string | null;
  phase: ReadAloudPhase;
  provider: string | null;
  error: string | null;
}

const IDLE_STATE: ReadAloudState = {
  activeId: null,
  phase: "idle",
  provider: null,
  error: null,
};

let state: ReadAloudState = IDLE_STATE;
let activeAbort: AbortController | null = null;
let activeAudio: HTMLAudioElement | null = null;
let activeObjectUrl: string | null = null;
let activeContext: AudioContext | null = null;
let activeTruncated = false;
let playbackSeq = 0;

const VOICE_DISCOVERY_TIMEOUT_MS = 3000;

const listeners = new Set<() => void>();

function setState(next: ReadAloudState): void {
  state = next;
  for (const listener of listeners) listener();
}

export function getReadAloudState(): ReadAloudState {
  return state;
}

export function subscribeReadAloud(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useReadAloudState(): ReadAloudState {
  return useSyncExternalStore(subscribeReadAloud, getReadAloudState, () => IDLE_STATE);
}

export function supportsBrowserSpeechSynthesis(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.speechSynthesis !== "undefined" &&
    typeof window.SpeechSynthesisUtterance !== "undefined"
  );
}

function cleanupResources(): void {
  activeTruncated = false;
  if (activeContext !== null) {
    void activeContext.close().catch(() => {});
    activeContext = null;
  }
  if (activeAbort !== null) {
    activeAbort.abort();
    activeAbort = null;
  }
  if (activeAudio !== null) {
    try {
      activeAudio.onended = null;
      activeAudio.onerror = null;
      activeAudio.pause();
      activeAudio.src = "";
    } catch {
      // Ignore teardown errors on partially constructed audio elements.
    }
    activeAudio = null;
  }
  if (activeObjectUrl !== null) {
    try {
      URL.revokeObjectURL(activeObjectUrl);
    } catch {
      // Ignore revoke errors in test environments.
    }
    activeObjectUrl = null;
  }
  if (supportsBrowserSpeechSynthesis()) {
    try {
      window.speechSynthesis.cancel();
    } catch {
      // Ignore browser synthesis cancel quirks.
    }
  }
}

/** Immediately silence any active read-aloud playback. */
export function stopReadAloud(id?: string): void {
  if (id !== undefined && state.activeId !== id) return;
  playbackSeq += 1;
  cleanupResources();
  setState(IDLE_STATE);
}

function nextMediaEvent(target: EventTarget, event: string, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      target.removeEventListener(event, onReady);
      target.removeEventListener("error", onError);
      signal.removeEventListener("abort", onAbort);
    };
    const onReady = () => {
      cleanup();
      resolve();
    };
    const onError = () => {
      cleanup();
      reject(new Error("Audio playback failed."));
    };
    const onAbort = () => {
      cleanup();
      reject(signal.reason);
    };
    target.addEventListener(event, onReady);
    target.addEventListener("error", onError);
    signal.addEventListener("abort", onAbort);
  });
}

async function appendAudioStream(
  source: MediaSource,
  body: ReadableStream<Uint8Array>,
  mime: string,
  signal: AbortSignal,
): Promise<void> {
  if (source.readyState !== "open") await nextMediaEvent(source, "sourceopen", signal);
  const buffer = source.addSourceBuffer(mime);
  await body.pipeTo(
    new WritableStream<Uint8Array>({
      async write(chunk) {
        buffer.appendBuffer(new Uint8Array(chunk));
        await nextMediaEvent(buffer, "updateend", signal);
      },
    }),
    { signal },
  );
  source.endOfStream();
}

async function playAudio(id: string): Promise<void> {
  const audio = activeAudio;
  if (!audio || state.activeId !== id) return;
  try {
    await audio.play();
  } catch (error) {
    if (audio !== activeAudio) return;
    if (error && typeof error === "object" && "name" in error && error.name === "NotAllowedError") {
      setState({ ...state, phase: "ready" });
      showToast("Tap Play to hear the prepared audio.");
      return;
    }
    throw error;
  }
  if (audio !== activeAudio) return;
  setState({ ...state, phase: "playing" });
  if (activeTruncated) showToast("Playing first 4,096 characters");
}

export async function resumeReadAloud(id: string): Promise<{ ok: boolean; error?: string }> {
  if (state.activeId !== id || state.phase !== "ready") return { ok: false };
  try {
    await playAudio(id);
    return { ok: true };
  } catch {
    stopReadAloud(id);
    return { ok: false, error: "Audio playback failed." };
  }
}

async function playStreamingWav(
  body: ReadableStream<Uint8Array>,
  context: AudioContext,
  signal: AbortSignal,
  onStart: () => void,
): Promise<void> {
  let pending = new Uint8Array(0);
  let nextStart = 0;
  let sampleRate = 0;
  const queued: Promise<void>[] = [];
  await body.pipeTo(
    new WritableStream<Uint8Array>({
      async write(chunk) {
        const bytes = new Uint8Array(pending.length + chunk.length);
        bytes.set(pending);
        bytes.set(chunk, pending.length);
        let offset = 0;
        const view = new DataView(bytes.buffer);
        if (!sampleRate) {
          if (bytes.length < 44) {
            pending = bytes;
            return;
          }
          if (
            view.getUint32(0) !== 0x52494646 ||
            view.getUint32(8) !== 0x57415645 ||
            view.getUint32(12) !== 0x666d7420 ||
            view.getUint32(16, true) !== 16 ||
            view.getUint16(20, true) !== 1 ||
            view.getUint16(22, true) !== 1 ||
            view.getUint16(34, true) !== 16 ||
            view.getUint32(36) !== 0x64617461 ||
            view.getUint32(24, true) !== 24000
          ) {
            throw new Error("Unsupported speech audio format.");
          }
          sampleRate = view.getUint32(24, true);
          offset = 44;
        }
        while (offset + 1 < bytes.length) {
          // oxlint-disable-next-line no-await-in-loop -- Wait for a playback slot.
          if (queued.length === 2) await queued.shift();
          signal.throwIfAborted();
          const count = Math.min(Math.floor((bytes.length - offset) / 2), sampleRate / 4);
          const buffer = context.createBuffer(1, count, sampleRate);
          const samples = buffer.getChannelData(0);
          for (let i = 0; i < count; i++, offset += 2) {
            samples[i] = view.getInt16(offset, true) / 32768;
          }
          const node = context.createBufferSource();
          node.buffer = buffer;
          node.connect(context.destination);
          queued.push(nextMediaEvent(node, "ended", signal).catch(() => {}));
          const start = Math.max(nextStart, context.currentTime);
          node.start(start);
          if (!nextStart) onStart();
          nextStart = start + buffer.duration;
        }
        pending = bytes.slice(offset);
      },
    }),
    { signal },
  );
  if (!nextStart || pending.length) throw new Error("Incomplete speech audio.");
  await Promise.all(queued);
}

/**
 * Start reading *text* aloud under *id*, stopping any prior playback first.
 * Returns an error message when blocked or failed so callers can surface a toast.
 */
export async function startReadAloud(
  id: string,
  text: string,
  scope: string,
): Promise<{ ok: boolean; error?: string }> {
  if (scope !== voiceScopeKey()) return { ok: false };
  const settings = confirmedVoiceSettings();
  if (!settings)
    return { ok: false, error: "Voice settings must load before read-aloud can start." };
  const prefs = settings.preferences;
  const selection = resolveEffectiveTts(prefs, settings.capabilities);
  if (selection.blockedReason) {
    stopReadAloud();
    setState({ activeId: null, phase: "idle", provider: null, error: selection.blockedReason });
    return { ok: false, error: selection.blockedReason };
  }

  const speech = sanitizeTextForSpeech(text);
  if (!speech.text) {
    const msg = "Nothing speakable in this message.";
    stopReadAloud();
    setState({ activeId: null, phase: "idle", provider: null, error: msg });
    return { ok: false, error: msg };
  }

  stopReadAloud();
  const seq = ++playbackSeq;

  if (selection.provider === "browser") {
    if (!supportsBrowserSpeechSynthesis()) {
      const msg = "Browser speech synthesis is unavailable on this device.";
      setState({ activeId: null, phase: "idle", provider: null, error: msg });
      return { ok: false, error: msg };
    }
    const synthesis = window.speechSynthesis;
    let voices = synthesis.getVoices();
    if (!voices.length) {
      const controller = new AbortController();
      activeAbort = controller;
      setState({ activeId: id, phase: "loading", provider: "browser", error: null });
      const timeout = setTimeout(() => controller.abort(), VOICE_DISCOVERY_TIMEOUT_MS);
      try {
        while (!voices.length) {
          // oxlint-disable-next-line no-await-in-loop -- Refresh the list after each change.
          await nextMediaEvent(synthesis, "voiceschanged", controller.signal);
          voices = synthesis.getVoices();
        }
      } catch {
        if (playbackSeq !== seq) return { ok: false };
      } finally {
        clearTimeout(timeout);
      }
    }
    if (scope !== voiceScopeKey() || playbackSeq !== seq) return { ok: false };
    const language = navigator.language.toLowerCase();
    const localVoices = voices.filter((voice) => voice.localService);
    const voice =
      localVoices.find((v) => v.lang.toLowerCase() === language) ??
      localVoices.find((v) => v.lang.toLowerCase().split("-")[0] === language.split("-")[0]);
    if (!voice) {
      const error = "Local browser speech is unavailable for this language.";
      setState({ ...IDLE_STATE, error });
      return { ok: false, error };
    }
    const utterance = new window.SpeechSynthesisUtterance(speech.text);
    utterance.voice = voice;
    utterance.lang = voice.lang;
    utterance.rate = selection.speed;
    utterance.onend = () => {
      if (playbackSeq === seq) setState(IDLE_STATE);
    };
    utterance.onerror = () => {
      if (playbackSeq === seq) {
        setState({
          activeId: null,
          phase: "idle",
          provider: null,
          error: "Browser speech playback failed.",
        });
      }
    };
    setState({ activeId: id, phase: "playing", provider: "browser", error: null });
    window.speechSynthesis.speak(utterance);
    if (speech.truncated) showToast("Playing first 4,096 characters");
    return { ok: true };
  }

  // Server-backed TTS (OpenAI / ElevenLabs / authorized server provider).
  const controller = new AbortController();
  activeAbort = controller;
  setState({ activeId: id, phase: "loading", provider: selection.provider, error: null });

  try {
    const context =
      selection.provider === "openai" && typeof AudioContext !== "undefined"
        ? new AudioContext()
        : null;
    if (context) {
      activeContext = context;
      await context.resume();
      if (playbackSeq !== seq) return { ok: false };
      if (scope !== voiceScopeKey()) {
        stopReadAloud(id);
        return { ok: false };
      }
    }
    const profile = prefs.tts_profile;
    const options =
      profile !== "custom"
        ? { profile, provider: selection.provider }
        : {
            provider: selection.provider,
            model: selection.model,
            voice: selection.voice,
            speed: selection.speed,
          };
    const res = await authenticatedFetch("/v1/voice/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: speech.requestText, truncated: speech.truncated, ...options }),
      signal: controller.signal,
    });
    if (playbackSeq !== seq) return { ok: false };
    if (!res.ok) throw await apiErrorFromResponse(res);

    const mime = res.headers.get("Content-Type")?.split(";")[0].trim() || "audio/mpeg";
    activeTruncated = speech.truncated || res.headers.get("X-Omnigent-TTS-Truncated") === "true";
    if (mime === "audio/wav" && context && res.body) {
      await playStreamingWav(res.body, context, controller.signal, () => {
        setState({ ...state, phase: "playing" });
        if (activeTruncated) showToast("Playing first 4,096 characters");
      });
      if (playbackSeq === seq) stopReadAloud(id);
      return { ok: true };
    }
    const source =
      res.body && typeof MediaSource !== "undefined" && MediaSource.isTypeSupported(mime)
        ? new MediaSource()
        : null;
    const media = source ?? (await res.blob());
    if (playbackSeq !== seq) return { ok: false };

    const url = URL.createObjectURL(media);
    activeObjectUrl = url;
    const audio = new Audio(url);
    activeAudio = audio;
    audio.onended = () => {
      if (playbackSeq === seq) stopReadAloud(id);
    };
    audio.onerror = () => {
      if (playbackSeq === seq) {
        stopReadAloud(id);
        const error = "Audio playback failed.";
        setState({ ...IDLE_STATE, error });
        showToast(error);
      }
    };
    await Promise.all([
      playAudio(id),
      source && res.body && appendAudioStream(source, res.body, mime, controller.signal),
    ]);
    return { ok: true };
  } catch (err) {
    if (playbackSeq !== seq || (err instanceof DOMException && err.name === "AbortError")) {
      return { ok: false };
    }
    const msg = err instanceof Error ? err.message : "Read aloud failed.";
    cleanupResources();
    setState({ activeId: null, phase: "idle", provider: null, error: msg });
    return { ok: false, error: msg };
  }
}
