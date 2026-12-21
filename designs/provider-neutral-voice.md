# Provider-neutral voice interfaces

Slices 1–4 implement dictation, read-aloud, turn-based conversation and OpenAI
Realtime conversation. Slice 5 remains proposed.
Date: 2026-12-08

## Problem and intent

Voice input already exists in Omnigent, but recognition quality, latency and
handling of thinking pauses vary across devices and engines. Operators should
be able to dictate a technical instruction accurately, then optionally hold a
natural spoken conversation with an existing agent while it works. Neither
speech infrastructure nor a voice vendor should become a second coding-agent
supervisor.

The target is a native Omnigent experience on desktop and mobile: dictate
into any composer; listen to a reply; or enter a live conversation attached
to an explicitly selected, authorized agent/session (including a supervisor
session). Provider changes must not change the agent harness, account,
workspace, session policy or task lifecycle.

## Goals and non-goals

- Preserve the existing local, remote and browser dictation paths and their
  default behavior. Offer cloud speech only as explicit opt-in.
- Independently select speech-to-text (STT), text-to-speech (TTS) and
  conversation providers; make capabilities and limitations discoverable.
- Support both cascaded STT → existing text agent → TTS and native
  speech-to-speech with application-owned delegation. Do not pretend that
  turn-based and full-duplex providers are equivalent.
- Keep Omnigent's session API, access checks, events, account selection,
  policies and approval UX authoritative. Voice is an interaction surface.
- Keep provider credentials, private tools and durable execution state on
  the trusted application server; no public inbound fleet route required.
- Make provider quality measurable using operator-supplied, consented audio
  including accents, technical names, long pauses and mobile noise.
- Do not add telephony, wake words, background recording, voice biometrics,
  automatic approval of sensitive actions, arbitrary shell tools, new
  orchestration engines or a hosted media infrastructure in the first release.
  No dependency on a particular supervisor or personal deployment.

## Existing seams and compatibility

The main server resolves OpenAI and ElevenLabs streaming STT adapters in
`omnigent/server/voice_stt.py`, keeping the synchronous local engine registry
in [server dictation](server-dictation.md#engine--omnigentserverdictationpy)
focused on local and remote worker engines. Both cloud adapters run in the
server process. An asynchronous handle receives
transcript events independently of audio writes, so a final segment can arrive
while the speaker pauses. OpenAI's adapter resamples the client's 16 kHz
mono PCM audio to 24 kHz across chunk boundaries. ElevenLabs Scribe accepts
the 16 kHz stream directly. Both use the existing client WebSocket protocol.
Keep event queues bounded and blocking I/O off the event loop. Agent messages
continue to use the session API and its access checks.

## Interaction modes

| Mode | User experience | Agent behavior |
| --- | --- | --- |
| Dictate | Tap mic, see partials, edit final text, send explicitly | Ordinary composer send; no automatic agent dispatch |
| Read aloud | Play/stop a completed assistant reply | No new model turn or agent action |
| Turn-based conversation | Speak, confirm/send at turn boundary, listen, speak again | Existing agent session; voice loop waits or reports progress |
| Live conversation | Talk naturally, interrupt speech, discuss while work continues | Omnigent handles delegation on the server for the selected session |

Dictation is not live conversation. A finalized transcript segment is not
necessarily a complete user intent. In hands-free modes, use an explicit
turn policy that allows corrections and longer thinking pauses. Provide
visible microphone state, captions, a stop/mute control, selected provider,
privacy notice and target session/account. Distinguish stop listening, stop
playback, end conversation and interrupt agent; none silently implies another.
For the available controls, see [Use voice in a chat](../README.md#use-voice-in-a-chat).

The conversation dock uses the session open in the composer. A future
global voice entry point could select an authorized supervisor or session.
Changing target must be visible and require explicit selection. Read-aloud
should omit or summarize code blocks, secrets, tables and URLs for the ear,
while leaving the original response unchanged for review. Never turn a
summary into an approval receipt.

## Architecture and ownership

```mermaid
flowchart TD
    UI[Omnigent UI: mic, read aloud, live panel]
    STT[STT registry and stream adapters]
    TTS[TTS registry and audio adapters]
    LIVE[Conversation provider adapters]
    CTRL[Voice controller and capability registry]
    AUTH[Session authorization and delegation port]
    SESSION[Existing Omnigent session API and events]
    AGENT[Existing harness or supervisor]
    UI --> CTRL
    CTRL --> STT
    CTRL --> TTS
    UI <-->|Media negotiated by server| LIVE
    CTRL <--> LIVE
    CTRL --> AUTH
    AUTH <--> SESSION
    SESSION <--> AGENT
```

The controller owns voice-session lifecycle, provider selection, transcript
normalization, turn boundaries, budgets, and mappings between voice turns and
agent messages. The session layer owns authentication, authorization,
dispatch, policy checks and durable agent state. Providers own their
transport, audio encoding, recognition/synthesis and vendor-specific event
semantics. Do not route private agent credentials through a voice vendor.

Turn-based conversation reuses dictation, the session event stream and
read-aloud. The main Omnigent server handles live negotiation and delegation
in process. Both conversation modes run without a separate voice server.
Use authenticated same-origin routes and existing host resolution. Keep
provider-specific handshakes and event parsing in the adapter.
For another provider, negotiate its documented transport without assuming
WebRTC, sideband, server tools or interrupt semantics exist.

### Proposed provider contracts

These names describe responsibilities, not finalized Python/TypeScript APIs.
Reuse existing types and narrow the implementation after transport spikes.

| Contract | Responsibilities |
| --- | --- |
| SpeechProviderDescriptor | stable provider ID, supported roles, transport/media formats, models/voices, language and hint support, streaming, turn modes, interrupt and delegation capabilities, external-data flag, configuration readiness |
| TranscriptionProvider | open stream, feed typed PCM frames, receive ordered partial/final events, commit/flush, close; carry segment identity, optional timestamps and confidence |
| SynthesisProvider | speak sanitized text with voice/options, stream typed audio chunks, cancel/close; optionally expose playback markers |
| ConversationProvider | open/configure, exchange media/handshake, observe normalized events, return delegation results, send progress where supported, interrupt playback and close |
| SessionDelegate | resolve allowed target, read bounded status/context, submit a normal user turn, subscribe to results, return receipt and cancellation status |

Adapters register stable IDs with a factory, validated per-provider config
schema and cheap readiness probe. Runtime selection uses provider ID plus
role, not a hardcoded UI switch or model-name heuristic. Unsupported
capabilities must be disabled with a reason; optional values stay optional.
Do not require native full-duplex providers to expose internal STT/TTS
components. A new provider should need an adapter, registration, config schema,
docs and shared conformance tests, not edits to the agent dispatch layer or
generic controls. Prefer explicit registration of trusted built-ins over
loading arbitrary code or accepting arbitrary provider URLs from clients.

In Slices 1–4, STT and TTS use provider resolvers while Live conversation in
`omnigent/server/voice_live.py`, `omnigent/server/voice_live_openai.py`,
`omnigent/server/voice_live_delegate.py`, and `omnigent/server/routes/voice.py`
targets `openai-live` directly; extracting a multi-provider `ConversationProvider`
registry is deferred to Slice 5 when a second realtime provider is added.

### Provider coverage

| Provider | Dictation | Read aloud | Conversation |
| --- | --- | --- | --- |
| Browser / existing local sherpa / remote | Existing paths | Browser synthesis where available | Cascaded, optional |
| OpenAI | Realtime transcription, configurable model (initial candidate `gpt-live-transcribe`) | Realtime WebSocket (`/v1/realtime`, e.g. `gpt-realtime-2.1-mini`) | OpenAI Realtime WebRTC with server-side function calls (full duplex) |
| ElevenLabs | Scribe realtime, configurable model (initial candidate `scribe_v3_live`; v2 available) | Streaming TTS | Cascaded first; native ElevenAgents only after private delegation and lifecycle spike |
| Deepgram / other STT | Future adapter | Not implied | Via cascade if supported |
| Cartesia / Kokoro / other TTS | Not implied | Future adapter | Via cascade if supported |
| Gemini Live / other realtime | Not implied | Not implied | Future capability-gated adapter |

Model names are initial candidates from current docs, not permanent defaults
or promises of account access. OpenAI and ElevenLabs are first-class targets
for the initial two-provider STT conformance test; local stays the default.
A provider must pass acceptance tests before being advertised as supported.
Native ElevenAgents is not assumed to have Realtime-style server-side function calls;
if it requires publicly accessible privileged callbacks, do not enable that
path by default. Its STT/TTS cascade can work without exposing any inbound
private service. No automatic substitution of paid or external providers.

### Configuration and capability discovery

In server YAML, a named profile can supply any combination of transcription,
synthesis and conversation roles. This profile offers OpenAI dictation,
ElevenLabs playback and OpenAI Realtime conversation. Set `voice.default_profile`
to a profile ID to change the initial selection. The example keeps the built-in
`local` default.

```yaml
voice:
  enabled: true
  profiles:
    cloud:
      transcription: { provider: openai }
      synthesis: { provider: elevenlabs }
      conversation: { provider: openai-live }
```

For a named live profile, set `model` and `voice` under `conversation` to
restrict that selection; omitted values use the OpenAI provider defaults.
Named live profiles are strictly immutable (including in single-user mode):
requesting a different `model`, `voice`, or custom `instructions` against a
named live profile returns HTTP 403. On a custom live profile, operators may
save optional `conversation_instructions` (up to 500 characters) in
**Settings → Voice** (`PUT /v1/settings/voice`) and forward them in
`POST /v1/voice/sessions`. The server strips control characters and delimiter
tags and appends the addendum inside `<operator_style_preferences>` delimiters
after immutable tool and approval rules.

Set the available live models in `voice.providers.openai.live_models` and
the default in `voice.providers.openai.default_live_model`
(`OMNIGENT_VOICE_OPENAI_LIVE_MODEL` overrides the default). OpenAI Realtime
input transcription uses a `server_vad`-compatible model configured via
`voice.providers.openai.live_transcription_model` or
`OMNIGENT_VOICE_OPENAI_LIVE_TRANSCRIPTION_MODEL` (defaulting to
`gpt-4o-mini-transcribe`), decoupled from manual-commit-only dictation STT
models such as `gpt-live-transcribe`.

Supply an OpenAI Platform API key or an ElevenLabs API key with access to the
selected model. For credits linked to ChatGPT Pro, use a key from the linked
Platform organization. On a single-user server, the operator can save, replace
or remove a write-only key under **Settings → Voice → Server providers**.
Omnigent uses its OS keychain or its owner-only (`0600`) `secrets.json`
fallback. On a shared server, supply keys in the server environment
(`OMNIGENT_VOICE_OPENAI_API_KEY` / `OPENAI_API_KEY` or
`OMNIGENT_VOICE_ELEVENLABS_API_KEY` / `ELEVENLABS_API_KEY`, with the
`OMNIGENT_VOICE_*` variables taking precedence) or set
`voice.providers.<provider>.api_key_ref` to a secret reference. A configured
reference takes precedence over a saved key, and a saved key takes precedence
over the environment (when an OS keyring is locked and no `api_key_ref` is
configured, environment variables remain usable as fallback). Keep raw keys out
of client configuration. Voice requests use server credentials and the caller's
workspace and identity.

Shared servers allow cloud selections through named profiles by default.
`voice.allow_cloud` (or `OMNIGENT_VOICE_ALLOW_CLOUD`) is strictly boolean and
enables or blocks all cloud voice features. Set `voice.allow_custom_cloud: true`
(or `OMNIGENT_VOICE_ALLOW_CUSTOM_CLOUD=1`) on a shared server to also allow
custom cloud provider/model/voice selections outside named profiles; single-user
servers allow custom cloud selections whenever `allow_cloud` is enabled. Each
caller must opt in before starting a cloud request. The server does not switch
to another paid provider on failure.

Live voice delegation requires explicit per-turn confirmation by default
(`conversation_live_dispatch: "confirm"` in `GET`/`PUT /v1/settings/voice`).
Operators can opt in to automatic dispatch (`conversation_live_dispatch: "auto"`)
in **Settings → Voice** or toggle it per live session in the Live dock via
`PATCH /v1/voice/sessions/{voice_session_id}` (which updates active Realtime
instructions over the sideband). Server policy controls availability through
`voice.allow_live_auto_dispatch` (or `OMNIGENT_VOICE_ALLOW_LIVE_AUTO_DISPATCH`):
it defaults to allowed on single-user servers and disabled on shared multi-user
servers unless explicitly enabled, and is advertised as
`live_auto_dispatch_allowed` in `GET /v1/voice/capabilities`. Direct `!shell`
input remains blocked through voice in both modes, and coding-session approval
prompts remain visual-only.

Model and voice lists advertised for cloud providers act as open-by-default UI
presets unless an operator pins explicit allowlists in YAML
(`voice.providers.<provider>.stt_models`, `tts_models`, or `voices`). Unpinned
providers validate identifier syntax, advertise `allows_custom_models` /
`allows_custom_voices`, and pass novel upstream IDs through (including OpenAI
custom `voice_*` IDs serialized as `{"id": ...}` on the Realtime wire format).

`GET /v1/voice/capabilities` reports the profiles, data destinations, models,
voices, custom-selection flags, and unavailability reasons. A ready cloud
provider has a credential. The provider checks model access when used. Use
`GET /v1/settings/voice` to read the caller's non-secret preferences and `PUT`
on the same path to update them. `POST /v1/voice/tts` streams audio for an
authenticated caller. For the live session, receipt, settings, and write-only
credential HTTP operations, see the [OpenAPI specification](../openapi.json).

### Transport and normalized events

For OpenAI Realtime, the browser submits a WebRTC offer to Omnigent. The
server checks the caller's saved cloud opt-in, sends the offer to OpenAI
with its API key and returns the answer to the browser. Audio flows directly
between the browser and OpenAI. A separate outbound WebSocket (the sideband)
lets Omnigent receive captions and handle tool calls for the same call.
The dock receives snapshots and updates over
`WS /v1/voice/sessions/{voice_session_id}/events`.

Live Voice routes are a human-UI surface and reject agent-originated calls
(HTTP 403 / WebSocket 1008) in addition to enforcing target-session scope.
Implemented live resource bounds:

- Concurrent live sessions: default `4` per server process
  (`OMNIGENT_VOICE_MAX_LIVE_SESSIONS`) and `2` per user
  (`OMNIGENT_VOICE_MAX_LIVE_SESSIONS_PER_USER`); creation returns HTTP 429 when
  either cap is reached.
- Session lifetime: `90` seconds before WebRTC negotiation completes
  (`created`), extended to a `30`-minute (`1800` s) wall-clock TTL once
  `active`. Active sessions and vendor calls are torn down on server shutdown,
  negotiation abort/failure, re-negotiation, and UI event-stream disconnect.
- Per-session payload and fan-out bounds: `100` delegation receipts, `4`
  concurrent sideband tool executions, `256 KiB` maximum SDP offer, `4,000`
  characters per delegated instruction, `8,000` characters per partial or final
  transcript item, `5` s sideband send timeout.

Future providers that proxy audio through the server must preserve the same
privacy and resource boundaries.

### Live context curation and floor control (Phase 1)

The coding session store remains the system of record; Live Voice never runs a
second LLM supervisor or mirrors raw transcripts into the voice vendor. Static
`session.update` instructions and tool definitions stay stable after connect to
preserve prompt-prefix caching and keep untrusted session text out of system
instruction authority.

- **Context policy (`voice.live_context_mode` / `OMNIGENT_VOICE_LIVE_CONTEXT_MODE`)**:
  Defaults to `"sanitized"`, which projects a bounded, sanitized session brief
  (≤1,200 characters total: title ≤80, last operator request ≤200, latest
  assistant summary ≤400, pending approval count, and up to 3 tool-name
  breadcrumbs) wrapped in escaped `<omnigent_session_brief>` delimiters with
  `data_only=true; do_not_read_aloud_unless_asked`. Reasoning (`Thinking:`) and
  raw assistant notes are never exported in activity breadcrumbs, delimiter
  spoofs are stripped, and 32+ character high-entropy tokens are redacted.
  Setting `"metadata_only"` restricts briefs, status reads, and announcements
  to structural fields only (`status`, `decisions_pending`, `recent_tools`,
  `last_outcome`) with zero session prose.
- **Connect-time hydration and attach-time observation**: Immediately after
  sideband attachment (before returning the WebRTC answer), Omnigent fetches
  the brief within a 2-second timeout and injects it silently as a `system`
  message (`conversation.item.create`, no `response.create`). The
  `session_stream` observer starts at attach time and watches terminal
  `response.*` outcomes, `response.elicitation_request` /
  `response.elicitation_resolved`, and material `session.status` transitions.
- **Bounded floor-aware announcer**: Silent context updates are separated from
  spoken floor seizure. Proactive announcements track `user_speaking`,
  `response_active`, `output_audio_active`, and a 0.6-second post-speech grace
  pause, with a bounded queue (max 8 items), 1.5-second same-category
  coalescing, and 10-second minimum spoken cadence (bypassed for high-priority
  approval notices). Resolved elicitations are withdrawn before the floor
  opens, raw approval prompt text is never spoken, active-response collisions
  (`conversation_already_has_active_response`) re-queue once for the next
  `response.done`, and every proactive `response.create` sets
  `tool_choice: "none"` and `metadata.omnigent_origin: "notification"`.
  Receipts expose `already_announced` to prevent duplicate narration.
- **Session compaction and VAD options**: OpenAI Realtime sessions enable
  chunked server-side compaction via
  `truncation: {"type": "retention_ratio", "retention_ratio": 0.8}` by default
  (configurable via `voice.providers.openai.live_truncation_retention_ratio` in
  `[0.1, 1.0]`, or `null` to disable). Turn detection defaults to `server_vad`
  with opt-in `semantic_vad` and `live_vad_eagerness`
  (`voice.providers.openai.live_turn_detection` /
  `OMNIGENT_VOICE_OPENAI_LIVE_TURN_DETECTION`,
  `voice.providers.openai.live_vad_eagerness` /
  `OMNIGENT_VOICE_OPENAI_LIVE_VAD_EAGERNESS`).
- **Fail-closed auto-dispatch taint gate**: When `auto_dispatch` is active,
  `submit_user_turn` requires a known clean `response_id`. Calls with a missing
  `response_id`, a response carrying `omnigent_origin` metadata, or a response
  chain tainted by `get_session_status` / `get_turn_status` output in
  `"sanitized"` mode fail closed to `pending_confirmation` instead of
  dispatching automatically.
- **Phase 2 roadmap (deferred)**: Live-wire probes for mid-session
  `role: "system"` acceptance and sideband `output_audio_buffer` /
  `response_id` delivery, operator-captured single-use auto-dispatch tokens,
  measured `semantic_vad` latency A/B benchmarks, and multi-provider
  `ConversationProvider` context adapters.

For STT use the current 16 kHz client format where possible; adapter
resamples to the vendor's declared format when necessary. Preserve order,
timestamps and final flush semantics. Use bounded buffering, backpressure,
connection timeouts, cancellation and explicit error classification.

Normalize only what is portable: voice-session ID, sequence, turn/segment ID,
source, timestamp, partial/final transcript, speech start/end, connection
state, delegation request/status/result, playback start/end/interruption,
usage and errors. Preserve vendor correlation IDs internally, never expose
raw vendor payloads in generic UI or logs. Provider-specific optional events
stay in adapter metadata. Realtime transcript fragments and function-call events
are distinct: assemble bounded context by timestamps and IDs, rather than
treating each delta as a command. ElevenLabs partial transcripts are
replacement previews; committed segments are appended once.

## Delegation, reliability and authority

1. A voice session binds the authenticated operator, authorized target session,
   account/workspace context, profile and expiry. Recheck authorization at
   every privileged operation, including reconnects.
2. Capture speech, normalize transcript and maintain a bounded context of
   prior turns and corrections. A partial/uncertain transcript may drive
   read-only speculation but never mutation. Resolve target and clarify
   ambiguous intent. Live delegation defaults to explicit dispatch confirmation
   (`conversation_live_dispatch: "confirm"`). When server policy allows it
   (`voice.allow_live_auto_dispatch`), an operator may opt in to auto-dispatch
   (`"auto"`, or toggle mid-session via `PATCH /v1/voice/sessions/{id}`); if
   policy is revoked or session dispatch credentials fail, `submit_user_turn`
   falls back to a `pending_confirmation` card. `!shell` commands stay blocked
   and protected coding-session approvals remain visual-only.
3. Translate delegation into a narrow application-owned request, e.g.
   `get_session_status`, `submit_user_turn`, `get_turn_status`.
   Validate typed arguments server-side; allowlist targets; use the same
   agent session policy and permissions as typed input. No arbitrary
   command executor, policy override, account override or direct worker
   spawn through voice. A supervisor can delegate using its existing tools.
4. The server keeps delegation receipts in memory. Each ID derives from the
   operator, target session, voice session and idempotency key. On confirmation,
   Omnigent submits the instruction to the target session's events route with
   the receipt ID as the message's `stable_id`. Reconnecting to the same voice
   session can recover the receipt. Closing the session, expiry or a server
   restart discards it. If dispatch is uncertain, check the coding session
   transcript before retrying. Receipt deduplication applies within the
   lifetime of the voice session.
5. Return verified acceptance, progress, completion or a decision-needed
   event. Correlate all replies to the originating request; surface full
   evidence in the session, give the provider a minimal speech-safe result.
   An agent can run for minutes; do not hold an audio request open for
   completion. Closing or interrupting speech must not kill a coding task.
6. Readback of high-impact actions is useful but not authorization.
   Merge, deploy, credentials, destructive commands and other protected
   operations retain the existing exact-target visual confirmation and
   policies. No voice-only approval or widening of authority in v1.
7. Audio capture ends on explicit stop, permission loss, navigation out of
   the voice surface or transport failure. Reconnect restores only
   authorized context and outstanding receipts, never starts recording
   automatically. Late provider frames after stop/cancel are ignored.
   No automatic retry of state-changing requests after an ambiguous error.

Treat transcript, model tool arguments and agent output as untrusted. An
agent reply or ambient speech must not authorize an action. Keep output
audio from reentering the microphone using platform echo cancellation and
turn controls; mute and headphone behavior are part of mobile verification.
Never claim a task was dispatched until the backend confirms it.

## Privacy, operational controls and observability

- Audio is transient by default; no raw audio persistence, analytics uploads
  or training corpus by default. Vendor retention/residency terms need
  operator review for each profile. Only send minimal authorized context to
  the voice service. Existing agent transcripts and explicit final messages
  follow existing retention policy; no duplicate durable voice transcript
  unless explicitly enabled. Never expose secrets in speech by default.
- Implemented operational controls: same-origin/CSRF checks, tenant and
  target-session authorization, human-only route enforcement on live voice,
  process-wide and per-user concurrency caps, pre-negotiation (`90` s) and
  active (`30` m) wall-clock TTLs, bounded queues, sideband send timeouts,
  verified TLS for non-loopback external connections, sanitized provider
  errors, and vendor call hangup on disconnect/abort/shutdown. Never log audio,
  credentials, signed tokens or raw text in metrics.
- Planned operational controls (not yet implemented in Slices 1–4): active
  audio idle-timeout cutoff, per-provider/profile latency and usage/cost
  telemetry (time to first partial, finalization delay, interruption latency,
  usage/duration, spend estimates separate from coding-agent costs), and a
  multi-provider `ConversationProvider` registry (Slice 5). Do not claim zero
  vendor charges without provider receipts.
- Preserve private network deployment: browser or server initiates outbound
  vendor connections. Keep authenticated application routes private where
  deployed privately; no new ingress requirement for the initial providers.

## Delivery and acceptance

Each slice has independent acceptance criteria and needs verification evidence
and a rollback or disable path.

| Slice | Scope and exit criteria |
| --- | --- |
| 0 | Inspect current session/auth/voice APIs; document pinned provider protocols and fixtures; prove async adapter can drain multiple finals and resample without losing tails. Compare OpenAI and ElevenLabs on same consented audio, existing local baseline. |
| 1 | Register OpenAI and ElevenLabs STT adapters, common config and opt-in provider selection. Preserve existing local/browser defaults and edit-before-send. Shared contract tests pass both adapters and fake engine. |
| 2 | Add independent read-aloud/TTS seam; browser and ElevenLabs/OpenAI candidate adapters, play/stop, safe text, no duplicated dispatch. |
| 3 | Add cascaded conversation against existing selected session. Turn lifecycle, long pauses, progress, cancel playback independently of worker. |
| 4 | Add OpenAI Realtime WebRTC and sideband delegation. Begin with read-only status, then confirmed submit/steer; verify server-owned authorization, transcript alignment and receipt recovery on reconnect. |
| 5 | Spike native ElevenAgents and another realtime provider; prove capability extension without generic UI or agent-policy changes. Ship only supported profiles. Global supervisor/fleet entry follows, not required for generic release. |

Proposed measurable acceptance thresholds are starting targets, not current
measurements or SLAs: in a representative healthy network, p95 first
partial within 1.5 s from speech onset (or document provider buffering and
negotiate a revised target), p95 final within 2 s after manual stop, p95
playback stop within 300 ms on supported clients. Track p50/p95 and failures
rather than hide slow runs. Compare word error rate and technical-term recall
on the same consented corpus against local baseline; target at least 95%
technical-term recall and improved overall error rate before preferring a
cloud recognizer. Do not use synthetic speech alone. Test long pauses,
corrections, background noise, accented speech, repository/model names,
mixed-case identifiers and numbers. Verify on iPhone Safari/iOS wrapper
and desktop browser/Electron; Android as supported. Record device, network,
provider/model, version and sample count.

Contract and failure tests: fake provider sends revisions, multiple finals,
out-of-order/duplicate events, empty audio, trailing audio, stalled reads,
rate limits, denied credentials, disconnect and cancel. Verify exactly one
composer send per explicit submit; no send on cancel, late frames, replay
or provider fallback. Verify target/account isolation, forbidden tool
requests, policy denial and blocked approval attempts. Test provider
unavailability and no outbound call in local-only mode. For live
delegation test repeated IDs, uncertain backend outcomes, correction during
work, agent running after audio disconnect, and reattachment to status.
Reuse existing test helpers; add E2E only for distinct media/session
boundaries and use fake providers in CI. Paid vendor smoke tests are
explicit opt-in with project-scoped keys and spend caps, not CI defaults.

## Reference implementations and evidence

Reference selection is based on public source or documentation inspected on
2026-12-08. These are design references, not dependencies or claims that
their code runs unchanged on the current fork. Pin exact revisions before
copying code, check licenses and attribution, and prefer existing Omnigent
primitives over parallel frameworks.

| Reference | Reuse / study | Do not inherit |
| --- | --- | --- |
| [Omnigent server dictation](server-dictation.md) | Existing engine registry, PCM transport, lifecycle, browser selection and fake test path | Do not force network event streams into lossy synchronous returns |
| [Omnigent #14343](https://github.com/omnigent-ai/omnigent/issues/14343) | Composer conversation UX, pause handling, read-aloud, long agent turns; discussion reports working external prototype | Open proposal, not merged functionality |
| [Omnigent #5365](https://github.com/omnigent-ai/omnigent/issues/5365) | Fleet attention and addressing, readback, separation of screen and audio | Closed proposal; no voice-only approval |
| [Hey Bob voice bridge](https://github.com/coding-with-bob/voice-bridge) | Actual Omnigent + speech integration, push-to-talk, session resolution, acknowledgments and compatibility doctor | External macOS orchestration and older Omnigent assumptions; no new supervisor |
| [OpenAI Live Console](https://github.com/openai/openai-live-console) | WebRTC setup, server-side credentials, application-owned delegation, normalized events, cleanup | Sample catalog/Responses backend; not an Omnigent integration; sample model access must be tested |
| [LiveKit Agents](https://github.com/livekit/agents) / [pipeline types](https://docs.livekit.io/agents/models/pipelines/) | Capability distinction between cascaded, turn-based and full-duplex models; provider plugin boundaries and metrics | No required LiveKit deployment in v1 |
| [Pipecat examples](https://github.com/pipecat-ai/pipecat/blob/main/examples/README.md) | Provider-neutral streaming pipelines, STT/TTS/realtime adapters, interruption and testing patterns | No mandatory pipeline framework or duplicate agent loop |

Provider protocol references:
[OpenAI streaming transcription](https://developers.openai.com/api/docs/guides/realtime-transcription),
[WebRTC](https://developers.openai.com/api/docs/guides/voice-webrtc?voice-api=realtime),
[server-side controls](https://developers.openai.com/api/docs/guides/voice-server-controls?voice-api=realtime),
[ElevenLabs server STT](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/server-side-streaming),
[ElevenLabs commit strategies](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies),
[ElevenAgents WebSocket](https://elevenlabs.io/docs/eleven-agents/libraries/web-sockets),
[ElevenAgents client tools](https://elevenlabs.io/docs/eleven-agents/customization/tools/client-tools).

## Open decisions

- Confirm provider access, models, latency/cost/retention and account
  entitlements with actual project keys. No subscription assumption in code.
- Confirm mobile background limitations for the conversation dock.
- Verify delegation capabilities before enabling another realtime provider.
- Decide whether to contribute generic voice components upstream in small PRs.
  Keep deployment-specific orchestration adapters outside the generic core.
