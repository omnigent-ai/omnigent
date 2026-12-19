/**
 * Independent Read-Aloud playback controller.
 *
 * Plays a completed assistant reply using either the browser's Web Speech
 * synthesis or the server's streaming TTS endpoint (``POST /v1/voice/tts``
 * backed by OpenAI, ElevenLabs, or any authorized server provider). Never
 * triggers a model turn or agent action.
 *
 * Singleton coordinator: starting playback on a new message stops any previous
 * playback immediately so two replies never talk over each other.
 */

import { useSyncExternalStore } from "react";
import { showToast } from "@/components/ui/toast";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";
import {
  confirmedVoiceSettings,
  resolveEffectiveTts,
  sanitizeTextForSpeech,
  voiceScopeKey,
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
let activeUtterance: SpeechSynthesisUtterance | null = null;
let activeResume: (() => Promise<void>) | null = null;
let activeTruncated = false;
let playbackSeq = 0;

const VOICE_DISCOVERY_TIMEOUT_MS = 3000;
const AUDIO_CONTEXT_RESUME_TIMEOUT_MS = 50;
const WAV_HEADER_BYTES = 44;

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

/**
 * Per-message phase selector so playback transitions on one assistant bubble
 * do not re-render every other message in long conversations.
 */
export function useMessageReadAloudPhase(messageId: string): ReadAloudPhase {
  return useSyncExternalStore(
    subscribeReadAloud,
    () => (state.activeId === messageId ? state.phase : "idle"),
    () => "idle",
  );
}

export function supportsBrowserSpeechSynthesis(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.speechSynthesis !== "undefined" &&
    typeof window.SpeechSynthesisUtterance !== "undefined"
  );
}

function normalizeLangTag(lang: string): string {
  return lang.replace(/_/g, "-").toLowerCase();
}

function cleanupResources(): void {
  activeTruncated = false;
  activeResume = null;
  if (activeUtterance !== null) {
    activeUtterance.onend = null;
    activeUtterance.onerror = null;
    activeUtterance = null;
  }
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
  if (source.readyState === "open" && !buffer.updating) {
    source.endOfStream();
  }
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

async function playHtmlAudio(
  id: string,
  seq: number,
  media: Blob | MediaSource,
  mime: string,
  streamBody: ReadableStream<Uint8Array> | null,
  signal: AbortSignal,
): Promise<void> {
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
    typeof MediaSource !== "undefined" &&
      media instanceof MediaSource &&
      streamBody &&
      appendAudioStream(media, streamBody, mime, signal),
  ]);
}

export async function resumeReadAloud(id: string): Promise<{ ok: boolean; error?: string }> {
  if (state.activeId !== id || state.phase !== "ready") return { ok: false };
  if (activeResume) {
    const resume = activeResume;
    activeResume = null;
    try {
      await resume();
      return { ok: true };
    } catch {
      stopReadAloud(id);
      return { ok: false, error: "Audio playback failed." };
    }
  }
  try {
    await playAudio(id);
    return { ok: true };
  } catch {
    stopReadAloud(id);
    return { ok: false, error: "Audio playback failed." };
  }
}

/**
 * Attempt to resume *context* without blocking forever if the browser blocks
 * autoplay outside a user gesture (in which case ``context.resume()`` never
 * settles).
 */
async function tryResumeAudioContext(context: AudioContext, signal: AbortSignal): Promise<boolean> {
  if (context.state === "running") return true;
  if (signal.aborted) return false;
  return new Promise<boolean>((resolve) => {
    let settled = false;
    const done = (ok: boolean) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      resolve(ok);
    };
    const onAbort = () => done(false);
    const timer = setTimeout(
      () => done(context.state !== "suspended"),
      AUDIO_CONTEXT_RESUME_TIMEOUT_MS,
    );
    signal.addEventListener("abort", onAbort, { once: true });
    void Promise.resolve(context.resume()).then(
      () => done(context.state !== "suspended"),
      () => done(false),
    );
  });
}

function parsePcm16MonoWavSampleRate(bytes: Uint8Array): number | null {
  if (bytes.length < WAV_HEADER_BYTES) return null;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (
    view.getUint32(0) !== 0x52494646 ||
    view.getUint32(8) !== 0x57415645 ||
    view.getUint32(12) !== 0x666d7420 ||
    view.getUint32(16, true) !== 16 ||
    view.getUint16(20, true) !== 1 ||
    view.getUint16(22, true) !== 1 ||
    view.getUint16(34, true) !== 16 ||
    view.getUint32(36) !== 0x64617461
  ) {
    return null;
  }
  const sampleRate = view.getUint32(24, true);
  return sampleRate >= 8000 && sampleRate <= 96000 ? sampleRate : null;
}

function concatBytes(chunks: readonly Uint8Array[]): Uint8Array {
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

async function readStreamWithAbort(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  signal: AbortSignal,
): Promise<ReadableStreamReadResult<Uint8Array>> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      void reader.cancel().catch(() => {});
      reject(signal.reason);
    };
    signal.addEventListener("abort", onAbort, { once: true });
    reader.read().then(
      (result) => {
        signal.removeEventListener("abort", onAbort);
        resolve(result);
      },
      (error) => {
        signal.removeEventListener("abort", onAbort);
        reject(error);
      },
    );
  });
}

async function playStreamingPcm16(
  initialPcm: Uint8Array,
  sampleRate: number,
  reader: ReadableStreamDefaultReader<Uint8Array> | null,
  context: AudioContext,
  signal: AbortSignal,
  onStart: () => void,
): Promise<void> {
  let pending: Uint8Array = initialPcm;
  let nextStart = 0;
  const queued: Promise<void>[] = [];

  const schedulePending = async () => {
    let offset = 0;
    const view = new DataView(pending.buffer, pending.byteOffset, pending.byteLength);
    while (offset + 1 < pending.length) {
      // oxlint-disable-next-line no-await-in-loop -- Wait for a playback slot.
      if (queued.length === 2) await queued.shift();
      signal.throwIfAborted();
      const count = Math.min(Math.floor((pending.length - offset) / 2), Math.floor(sampleRate / 4));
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
    pending = pending.slice(offset);
  };

  await schedulePending();
  if (reader) {
    try {
      while (true) {
        // oxlint-disable-next-line no-await-in-loop -- Stream audio chunks sequentially.
        const { done, value } = await readStreamWithAbort(reader, signal);
        if (done) break;
        if (value && value.length > 0) {
          pending = pending.length ? concatBytes([pending, value]) : value;
          // oxlint-disable-next-line no-await-in-loop -- Schedule decoded PCM chunk.
          await schedulePending();
        }
      }
    } finally {
      reader.releaseLock();
    }
  }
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
    const language = normalizeLangTag(navigator.language);
    const baseLanguage = language.split("-")[0];
    const localVoices = voices.filter((voice) => voice.localService);
    const voice =
      localVoices.find((v) => normalizeLangTag(v.lang) === language) ??
      localVoices.find((v) => normalizeLangTag(v.lang).split("-")[0] === baseLanguage);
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
      if (activeUtterance === utterance) activeUtterance = null;
      if (playbackSeq === seq) setState(IDLE_STATE);
    };
    utterance.onerror = () => {
      if (activeUtterance === utterance) activeUtterance = null;
      if (playbackSeq === seq) {
        setState({
          activeId: null,
          phase: "idle",
          provider: null,
          error: "Browser speech playback failed.",
        });
      }
    };
    // Retain a strong module reference until playback finishes so Chromium GC
    // does not collect the utterance and drop onend.
    activeUtterance = utterance;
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
      // Synthesis changes no server state; playbackSeq drops a reply that lands late.
      retryRateLimited: true,
    });
    if (playbackSeq !== seq) return { ok: false };
    if (scope !== voiceScopeKey()) {
      stopReadAloud(id);
      return { ok: false };
    }
    if (!res.ok) throw await apiErrorFromResponse(res);

    const mime =
      res.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase() || "audio/mpeg";
    const isWav = mime === "audio/wav" || mime === "audio/x-wav" || mime === "audio/wave";
    activeTruncated = speech.truncated || res.headers.get("X-Omnigent-TTS-Truncated") === "true";

    if (isWav && res.body && typeof AudioContext !== "undefined") {
      let context: AudioContext | null = null;
      try {
        context = new AudioContext();
      } catch {
        context = null;
      }
      if (context) {
        activeContext = context;
        const contextReady = await tryResumeAudioContext(context, controller.signal);
        if (playbackSeq !== seq) return { ok: false };
        if (scope !== voiceScopeKey()) {
          stopReadAloud(id);
          return { ok: false };
        }
        if (!contextReady) {
          // Autoplay blocked (suspended AudioContext without a user gesture).
          // Drain the stream so the server frees its TTS slot, then wait in
          // "ready" for the user's explicit Play click.
          const wavBytes = new Uint8Array(await res.arrayBuffer());
          if (playbackSeq !== seq) return { ok: false };
          if (scope !== voiceScopeKey()) {
            stopReadAloud(id);
            return { ok: false };
          }
          const sampleRate = parsePcm16MonoWavSampleRate(wavBytes);
          if (sampleRate !== null) {
            const pcm = wavBytes.slice(WAV_HEADER_BYTES);
            const resumeWav = async () => {
              if (playbackSeq !== seq) return;
              const resumed = await tryResumeAudioContext(context, controller.signal);
              if (playbackSeq !== seq) return;
              if (!resumed) {
                activeResume = resumeWav;
                setState({ ...state, phase: "ready" });
                showToast("Tap Play to hear the prepared audio.");
                return;
              }
              let markStarted!: () => void;
              const started = new Promise<void>((resolve) => {
                markStarted = resolve;
              });
              const done = playStreamingPcm16(
                pcm,
                sampleRate,
                null,
                context,
                controller.signal,
                () => {
                  if (playbackSeq === seq) {
                    setState({ ...state, phase: "playing" });
                    if (activeTruncated) showToast("Playing first 4,096 characters");
                  }
                  markStarted();
                },
              );
              void done
                .then(() => {
                  if (playbackSeq === seq) stopReadAloud(id);
                })
                .catch(() => {
                  if (playbackSeq === seq) {
                    stopReadAloud(id);
                    const error = "Audio playback failed.";
                    setState({ ...IDLE_STATE, error });
                    showToast(error);
                  }
                });
              await Promise.race([started, done]);
            };
            activeResume = resumeWav;
            setState({ ...state, phase: "ready" });
            showToast("Tap Play to hear the prepared audio.");
            return { ok: true };
          }
          // Non-PCM16-mono WAV: close AudioContext and fall back to HTMLAudioElement.
          void context.close().catch(() => {});
          if (activeContext === context) activeContext = null;
          await playHtmlAudio(
            id,
            seq,
            new Blob([wavBytes as BlobPart], { type: mime }),
            mime,
            null,
            controller.signal,
          );
          return { ok: true };
        }

        // AudioContext is running: inspect WAV header before streaming PCM.
        const reader = res.body.getReader();
        const headChunks: Uint8Array[] = [];
        let headLength = 0;
        let streamEnded = false;
        while (headLength < WAV_HEADER_BYTES) {
          // oxlint-disable-next-line no-await-in-loop -- Collect 44-byte WAV header.
          const { done, value } = await readStreamWithAbort(reader, controller.signal);
          if (done) {
            streamEnded = true;
            break;
          }
          if (value && value.length > 0) {
            headChunks.push(value);
            headLength += value.length;
          }
        }
        if (playbackSeq !== seq) {
          reader.releaseLock();
          return { ok: false };
        }
        if (scope !== voiceScopeKey()) {
          reader.releaseLock();
          stopReadAloud(id);
          return { ok: false };
        }
        const headBytes = concatBytes(headChunks);
        const sampleRate = parsePcm16MonoWavSampleRate(headBytes);
        if (sampleRate !== null) {
          if (streamEnded) reader.releaseLock();
          await playStreamingPcm16(
            headBytes.slice(WAV_HEADER_BYTES),
            sampleRate,
            streamEnded ? null : reader,
            context,
            controller.signal,
            () => {
              if (playbackSeq === seq) {
                setState({ ...state, phase: "playing" });
                if (activeTruncated) showToast("Playing first 4,096 characters");
              }
            },
          );
          if (playbackSeq === seq) stopReadAloud(id);
          return { ok: true };
        }

        // WAV header is not streamable PCM16 mono: close AudioContext and
        // collect remaining bytes for HTMLAudioElement fallback.
        void context.close().catch(() => {});
        if (activeContext === context) activeContext = null;
        const allChunks: Uint8Array[] = [headBytes];
        if (!streamEnded) {
          try {
            while (true) {
              // oxlint-disable-next-line no-await-in-loop -- Drain fallback WAV blob.
              const { done, value } = await readStreamWithAbort(reader, controller.signal);
              if (done) break;
              if (value && value.length > 0) allChunks.push(value);
            }
          } finally {
            reader.releaseLock();
          }
        } else {
          reader.releaseLock();
        }
        if (playbackSeq !== seq) return { ok: false };
        if (scope !== voiceScopeKey()) {
          stopReadAloud(id);
          return { ok: false };
        }
        await playHtmlAudio(
          id,
          seq,
          new Blob([concatBytes(allChunks) as BlobPart], { type: mime }),
          mime,
          null,
          controller.signal,
        );
        return { ok: true };
      }
    }

    const source =
      res.body && typeof MediaSource !== "undefined" && MediaSource.isTypeSupported(mime)
        ? new MediaSource()
        : null;
    const media = source ?? (await res.blob());
    if (playbackSeq !== seq) return { ok: false };
    if (scope !== voiceScopeKey()) {
      stopReadAloud(id);
      return { ok: false };
    }
    await playHtmlAudio(id, seq, media, mime, source ? res.body : null, controller.signal);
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
