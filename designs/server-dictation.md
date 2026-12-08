# Server-side streaming dictation

## Problem

Some clients, including Electron, have no working Web Speech recognizer.
Omnigent can capture audio on the client and transcribe it with
[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) on the server or an
operator's remote worker. This document covers those engines and automatic
microphone routing. For opt-in cloud adapters, see
[provider-neutral voice](provider-neutral-voice.md#existing-seams-and-compatibility).

## Goals

- Dictation works in Electron, Firefox/Chromium, and the iOS/Android wrappers
  (mic permissions are already wired in all three).
- The Sherpa and remote worker paths keep audio on the operator's infrastructure.
- Live partial transcripts stream into the composer while the user speaks
  (the Web Speech path today only inserts final utterances).
- Sherpa ships as an optional extra (`omnigent[dictation]`) and loads
  lazily. If the extra or models are missing, Sherpa is unavailable.

## Non-goals

- Live voice conversations, wake words and hands-free turn taking.
- Changing the default on desktop browsers with a working speech backend.
- Terminal REPL dictation (possible follow-up; shares the engine).
- Speaker diarization, translation, non-English models beyond whatever
  sherpa-onnx model the operator installs.

## Server

### Engine — `omnigent/server/dictation.py`

A small engine layer isolates the recognizer behind a protocol so tests
(and alternate backends, e.g. Whisper or an OpenAI-compatible
transcription API) don't need the native dependency:

```python
class DictationStreamHandle(Protocol):
    def feed_pcm16(self, data: bytes) -> DictationUpdate: ...  # decode a chunk
    def finish(self) -> str: ...  # flush tail, final text
    def close(self) -> None: ...  # release (client vanished)


@dataclass(frozen=True)
class DictationUpdate:
    partial: str  # current in-progress utterance, display-ready (revisable)
    finalized: str | None  # utterance completed by endpointing, if any
```

Emitted text is **display-ready** — an engine that needs punctuation/casing
applies it internally before returning, so the route and protocol stay
engine-agnostic. Most modern models (Whisper, Parakeet) punctuate
themselves; sherpa is the exception (see below).

**Engine registry.** The server selects its default synchronous engine via
`OMNIGENT_DICTATION_ENGINE`:

```python
register_engine("sherpa", lambda: SherpaDictationEngine(...), available=_sherpa_available)
register_engine("fake", FakeDictationEngine)
```

Adding a synchronous engine is one `register_engine`
call with a factory and an optional availability probe — no edits to
`get_engine` or `engine_availability`. Third-party engines register
themselves on import. The default (unset env var) is `sherpa`.

`SherpaDictationEngine` implements the protocol with a process-wide
`OnlineRecognizer` (streaming transducer: `encoder/decoder/joiner + tokens`)
shared across connections — the ~650 MB weights load once — plus one
recognizer *stream* per WebSocket. Endpointing folds completed utterances
into `finalized` and resets the stream, exactly the loop proven in pi-voice.
An optional `OnlinePunctuation` model re-punctuates partials/finals
(lowercase + strip punctuation before re-adding) so the live
preview reads like a sentence. This punctuation is **internal** to the
sherpa engine — the raw transducer emits lowercase, unpunctuated text, so
the streams beautify before returning; it is not part of the protocol.

Decode calls are CPU-bound → they run via `asyncio.to_thread`, serialized by
a per-engine `threading.Lock` (sherpa recognizer streams are not documented
thread-safe), with a module-level semaphore capping concurrent dictation
connections (default 2, `OMNIGENT_DICTATION_MAX_STREAMS`).

### Configuration

| Env var | Default | Meaning |
|---|---|---|
| `OMNIGENT_DICTATION_MODEL_DIR` | `~/.omnigent/models/dictation/asr` | dir containing `encoder*.onnx`, `decoder*.onnx`, `joiner*.onnx`, `tokens.txt` |
| `OMNIGENT_DICTATION_PUNCT_DIR` | `~/.omnigent/models/dictation/punct` | optional online-punctuation model dir (`model*.onnx` + `bpe.vocab`) |
| `OMNIGENT_DICTATION_MAX_STREAMS` | `2` | concurrent dictation WebSockets |
| `OMNIGENT_DICTATION_THREADS` | `4` | Positive integer ASR decode-thread count for the sherpa engine; invalid or non-positive values use the default |
| `OMNIGENT_DICTATION_PRELOAD` | unset | Only `1` enables background engine loading when the server or worker builds its router; other values leave loading until the first take |
| `OMNIGENT_DICTATION_ENGINE` | unset (`sherpa`) | engine to use by registered name (`sherpa`, `remote`, `fake`) |
| `OMNIGENT_DICTATION_REMOTE_URL` | unset | worker stream URL for the `remote` engine, e.g. `ws://venus:8100/v1/dictation/stream` |

Preloading avoids first-take model loading only if it finishes before the take
starts. A take waits for a load still in progress. Unavailable engines skip
preloading; a failed preload logs a warning and the first take retries loading.

For model-load and per-take timing logs, see the engine implementation and the
Timing section in the [route module](../omnigent/server/routes/dictation.py).

`scripts/fetch-dictation-models.sh` downloads a known-good pair (streaming
Nemotron 0.6 B int8 + English online punctuation, both Apache-2.0 upstream)
into the default locations. Availability is computed lazily and cached:
extra installed **and** ASR model dir populated.

**Hardware sizing.** Any sherpa-onnx streaming transducer directory works —
point `OMNIGENT_DICTATION_MODEL_DIR` at it. Streaming dictation needs ≥1×
realtime decode; measured with this engine loop (int8, 4 threads, 100 ms
chunks):

| Model | Apple M-series | Intel N95 (4 E-cores, loaded box) | RAM |
|---|---|---|---|
| Nemotron 0.6 B (fetch-script default) | ~9× realtime | 0.6–0.7× — **too slow** | ~1.0 GB |
| `streaming-zipformer-en-2023-06-26` | — | 1.4–2.3× realtime | ~190 MB |
| `streaming-zipformer-en-20M` | — | 3.6–4.9× realtime | ~130 MB |

On N100/N95-class mini-PC servers, use the mid-size zipformer (accuracy held
up in spot checks; the 20 M model audibly degrades) and consider
`OMNIGENT_DICTATION_MAX_STREAMS=1`.

**Other languages.** The engine is language-agnostic — dictation speaks
whatever language the installed model was trained on. The
[sherpa-onnx streaming-model catalog](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-transducer/index.html)
includes Chinese, Chinese/English bilingual
(`sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20`), French
(`sherpa-onnx-streaming-zipformer-fr-2023-04-14`), Korean, and more; point
`OMNIGENT_DICTATION_MODEL_DIR` at any of them. Two caveats: the fetch
script's punctuation model is English-only, so leave
`OMNIGENT_DICTATION_PUNCT_DIR` unpopulated for other languages (raw
recognizer output is emitted as-is), and the mic button's `lang` prop only
affects the Web Speech path — the server path's language is decided by the
operator's model choice.

### Remote worker

Where a mini-PC server can't run the model an operator wants at realtime, the
`remote` engine relays each take to a **dictation worker** on a beefier LAN
box. The worker is just `create_dictation_router` served on its own — it
speaks the exact same wire protocol the browser does (PCM frames up,
transcript events down), so no new protocol or code path was needed. The
browser never talks to the worker; the main server authenticates the user on
its own route, then relays over a `websockets` client.

Run the worker wherever the models live (it is **unauthenticated** — bind it
to a trusted LAN/VPN only):

```
pip install omnigent[dictation] && scripts/fetch-dictation-models.sh
python -m omnigent.server.dictation_worker --host 0.0.0.0 --port 8100
```

Then select the `remote` engine on the main server via env vars — no CLI
integration is required:

```
OMNIGENT_DICTATION_ENGINE=remote \
OMNIGENT_DICTATION_REMOTE_URL=ws://<worker-host>:8100/v1/dictation/stream \
omnigent server ...
```

`RemoteDictationEngine` registers by name like every other engine (no changes
to the route, protocol, or selection logic). `_RemoteStream` bridges the
worker's async push events into the synchronous handle interface via a daemon
reader thread, and `close()` releases the worker's capacity slot promptly.
On stop, `finish()` returns any completed utterances not yet delivered by
`feed_pcm16()`, followed by the worker's tail, and clears that text. The route
forwards the remaining text in its `stopped` event.
Fallback is per take: if the worker is unreachable and local models are
installed, a lazily-built local sherpa engine serves the take instead (its
weights cost no RAM until the worker actually goes down); each new take
retries the worker first.

Client timeouts (`web/src/lib/dictation.ts`) are widened to exceed the
worker's cold-load budget (`_REMOTE_READY_TIMEOUT_S` / `_REMOTE_STOP_TIMEOUT_S`
in `dictation.py`) so a relayed take doesn't time out on the browser side just
as the worker finishes loading its model.

### Routes — `omnigent/server/routes/dictation.py`

`WS /v1/dictation/stream` serves one take per connection, including takes
from a new-chat composer before a session exists. The
[route module](../omnigent/server/routes/dictation.py) defines the wire
protocol and handshake. The standalone worker serves only its configured
engine. The main server also accepts explicit provider and profile selections.

## Web

### Capture — `web/src/lib/dictation.ts`

`DictationSession` owns the full client pipeline:
`getUserMedia({audio})` → `AudioContext` → `AudioWorkletNode` (the worklet,
inlined as a Blob module, downsamples from the context rate to 16 kHz and
converts Float32 → Int16, posting 100 ms chunks) → binary WS frames via
`resolveWebSocketUrl("/v1/dictation/stream")` (the same host seam the
terminal-attach and session-updates sockets ride, so embed hosts and the
Vite dev proxy keep working). Callbacks: `onPartial`, `onFinal`, `onError`;
`stop()` sends `{"type":"stop"}`, resolves with the flushed tail, and
releases the mic tracks and audio context.
`start(events, signal, options)` accepts an optional `AbortSignal` for pending
startup and options for the selected server provider or profile.
Aborting releases acquired capture resources; a pending microphone permission
request is cleaned up when it resolves. After startup resolves, use `stop()`
or `cancel()` on the session.

### Mic button — `ComposerMicButton.tsx`

With automatic dictation, `dictation_available` on `GET /v1/info` reports
whether the default server engine is available. When it is, Electron, iOS and
touch-primary devices (`(pointer: coarse)`) skip Web Speech and go to the
server directly. Electron's constructor has no backend, and the mobile
engines can return final phrases without partials or punctuation. When the
default server engine is unavailable, the mobile client can use Web Speech.
Electron on a Mac can start macOS Dictation in the focused composer. Other
Electron platforms hide the automatic mic when the server cannot transcribe.

Other desktop browsers try Web Speech when its constructor exists. If the
speech backend fails with `network` or `service-not-allowed`, the button
retries with server dictation for that take. Microphone permission denial
does not trigger fallback. The next take tries Web Speech again. Browsers
without a speech constructor use the server directly when available.

An explicit dictation selection bypasses automatic routing. Browser requires
a working browser recognizer. A selected server provider must be available
in the voice capabilities. If the selection is blocked, the client reports
the problem before requesting microphone access.

New optional prop `onInterim?: (text: string) => void`. In server mode the
button emits `onInterim` for partial frames and the existing
`onTranscript` for finals. The composers (`ChatPage`, `NewChatDialog`,
`SideChatPane`) share a small hook, `useDictationInsert`, that appends
finals and maintains a replaceable interim region in the textarea value, so
text forms live while speaking. `readDraft()` returns that text in the same
turn, before React re-renders, so a send can include the tail.

The user controls are documented in the [composer feature map](../feature-map/composer.md#sub-features).
`ChatPage`, `NewChatDialog`, and `SideChatPane` call `sendTake()` before direct
submission. A true return value transfers submission to `onVoiceSend` after
the tail is inserted. A send requested during a pending keep-text stop uses
that same stop; repeated requests do not create another send. A take still
starting returns false so the caller submits directly.
If a server stop returns no tail, the button finalizes the pending partial.
Other accepted sends end the take through `endTake()` without flushing a
trailing utterance. Late recognizer results after send are dropped.
Send, disabling the mic, or unmounting cancels pending server startup.
Unmounting also suppresses delivery from an in-flight stop.

## Testing

- **Server (pytest, `tests/server/routes/test_dictation.py`)**: drive the
  real route with `TestClient.websocket_connect` and a fake engine injected
  through `engine_provider` — no sherpa dependency in CI. Cases:
  `/v1/info` availability (with and without an engine), ready→partial→final
  →stopped flow, stop-flush, auth rejection with a no-identity provider,
  stream-cap rejection.
- **Engine unit tests** skip unless sherpa-onnx and models are present
  (developer machines), keeping CI hermetic.
- **Web (Vitest, `ComposerMicButton.test.tsx` + `dictation.test.ts`)**:
  mode selection, partial/final callback flow against a mocked WebSocket and
  mocked AudioWorklet capture.
- **e2e (Playwright, `tests/e2e_ui/`)**: a fake engine selected via env
  (`OMNIGENT_DICTATION_ENGINE=fake`, emits a scripted transcript) lets the
  full browser→WS→server→composer loop run headless without a mic:
  the test grants fake mic permissions, clicks the mic button, and asserts
  the scripted text lands in the composer.

## Rollout / compatibility

Clients that omit provider and profile use the configured synchronous engine.
When an older server returns 404 for both voice settings and capabilities,
the new client uses automatic dictation. A failed request on initial load
keeps dictation unavailable until the client can confirm the settings.
