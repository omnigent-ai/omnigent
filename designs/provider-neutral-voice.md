# Provider-neutral voice interfaces

Status: Slices 1 and 2 implement dictation and read-aloud. The conversation modes remain proposals.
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
| Live conversation | Talk naturally, interrupt speech, discuss while work continues | Voice frontend delegates to authorized session or supervisor; backend work remains independent |

Dictation is not live conversation. A finalized transcript segment is not
necessarily a complete user intent. In hands-free modes, use an explicit
turn policy (push-to-talk/manual commit initially; optional silence or
semantic endpointing). Allow correction and longer thinking pauses. Provide
visible microphone state, captions, a stop/mute control, selected provider,
privacy notice and target session/account. Distinguish stop listening, stop
playback, end conversation and interrupt agent; none silently implies another.

First implement scoped conversation from the composer/session header. A
global voice entry point can later select an authorized supervisor or session;
changing target must be visible and require explicit selection. Read-aloud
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

Prefer existing authenticated same-origin routes and existing host URL
resolution. For a cascaded conversation, use the existing STT connection
and session events plus a speech output stream. For GPT-Live use
browser WebRTC with server-created session configuration and server-side
sideband for private delegation. Provider-specific handshakes and event
parsers stay in their adapter, not in the UI or agent runtime.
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
| SessionDelegate | resolve allowed target, read bounded status/context, submit a normal user turn, subscribe to results, return durable receipt and cancellation status |

Adapters register stable IDs with a factory, validated per-provider config
schema and cheap readiness probe. Runtime selection uses provider ID plus
role, not a hardcoded UI switch or model-name heuristic. Unsupported
capabilities must be disabled with a reason; optional values stay optional.
Do not require native full-duplex providers to expose internal STT/TTS
components. A new provider should need an adapter, registration, config schema,
docs and shared conformance tests, not edits to the agent dispatch layer or
generic controls. Prefer explicit registration of trusted built-ins over
loading arbitrary code or accepting arbitrary provider URLs from clients.

### Provider coverage

| Provider | Dictation | Read aloud | Conversation |
| --- | --- | --- | --- |
| Browser / existing local sherpa / remote | Existing paths | Browser synthesis where available | Cascaded, optional |
| OpenAI | Realtime transcription, configurable model (initial candidate `gpt-live-transcribe`) | Realtime WebSocket (`/v1/realtime`, e.g. `gpt-realtime-2.1-mini`) | GPT-Live client delegation (full duplex, Part 2 follow-up); Realtime turn-based later if useful |
| ElevenLabs | Scribe realtime, configurable model (initial candidate `scribe_v3_live`; v2 available) | Streaming TTS | Cascaded first; native ElevenAgents only after private delegation and lifecycle spike |
| Deepgram / other STT | Future adapter | Not implied | Via cascade if supported |
| Cartesia / Kokoro / other TTS | Not implied | Future adapter | Via cascade if supported |
| Gemini Live / other realtime | Not implied | Not implied | Future capability-gated adapter |

Model names are initial candidates from current docs, not permanent defaults
or promises of account access. OpenAI and ElevenLabs are first-class targets
for the initial two-provider STT conformance test; local stays the default.
A provider must pass acceptance tests before being advertised as supported.
Native ElevenAgents is not assumed to have GPT-Live-style client delegation;
if it requires publicly accessible privileged callbacks, do not enable that
path by default. Its STT/TTS cascade can work without exposing any inbound
private service. No automatic substitution of paid or external providers.

### Configuration and capability discovery

In server YAML, a named profile can supply a transcription role, a synthesis
role, or both. For example, the following profile offers OpenAI dictation and
ElevenLabs playback. Set `voice.default_profile` to a profile ID to change
the initial selection. The example keeps the built-in `local` default.

```yaml
voice:
  enabled: true
  profiles:
    cloud:
      transcription: { provider: openai }
      synthesis: { provider: elevenlabs }
```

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
authenticated caller. For request schemas, including the write-only credential
routes, see the [OpenAPI specification](../openapi.json).

### Transport and normalized events

Propose an authenticated voice-session creation operation plus status/close
and negotiation/control endpoints for live mode. Exact URLs and schemas
belong to implementation PRs; use existing router and auth conventions.
Provider keys stay server-side; negotiate SDP or short-lived scoped media
credentials where supported. The browser may send audio directly to the
selected vendor over negotiated media, as disclosed in the UI. Backend
delegation/control uses an outbound trusted server connection where
supported; no public callback to the agent runtime. If a provider requires
server-proxied audio, keep the same privacy and resource boundaries.
For STT use the current 16 kHz client format where possible; adapter
resamples to the vendor's declared format when necessary. Preserve order,
timestamps and final flush semantics. Use bounded buffering, backpressure,
connection timeouts, cancellation and explicit error classification.

Normalize only what is portable: voice-session ID, sequence, turn/segment ID,
source, timestamp, partial/final transcript, speech start/end, connection
state, delegation request/status/result, playback start/end/interruption,
usage and errors. Preserve vendor correlation IDs internally, never expose
raw vendor payloads in generic UI or logs. Provider-specific optional events
stay in adapter metadata. GPT-Live transcript fragments and delegation events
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
   ambiguous intent. The initial live integration requires an explicit
   dispatch confirmation for new work or steering.
3. Translate delegation into a narrow application-owned request, e.g.
   `get_session_status`, `submit_user_turn`, `get_turn_status`.
   Validate typed arguments server-side; allowlist targets; use the same
   agent session policy and permissions as typed input. No arbitrary
   command executor, policy override, account override or direct worker
   spawn through voice. A supervisor can delegate using its existing tools.
4. Persist a request receipt before dispatch; use a unique idempotency key
   scoped to actor/target/voice-session/turn/action. Use existing durable
   message/event IDs where possible. Reconcile uncertain writes with
   the session before retry; if outcome is unknowable show pending/manual
   resolution rather than blindly resend. Do not promise exactly-once
   dispatch unless atomic storage and reconciliation actually prove it.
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
- Same-origin/CSRF, tenant authorization, rate and concurrency caps,
  per-session audio duration/idle limits, bounded queues and cancellation.
  Use verified TLS for non-loopback external connections. Provider errors
  are sanitized; never log audio, credentials, signed tokens or raw text
  in metrics. A disconnected provider must release sockets and mic.
- Track time to first partial, finalization delay after stop, time to first
  audible response, interruption-to-silence, delegation acceptance latency,
  reconnects, duplicate prevention, usage/duration and failures per
  provider/profile. Distinguish voice fees from coding-agent costs; show
  estimates only where grounded, and cap spend via provider limits and
  local usage policy. Idle/disconnected conversations stop accruing
  avoidable usage; do not claim zero vendor charges without receipts.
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
| 4 | Add GPT-Live WebRTC + sideband client delegation. Begin with read-only status, then confirmed submit/steer; verify server-owned authorization, transcript alignment, reconnect and durable receipts. |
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
[GPT-Live](https://developers.openai.com/api/docs/guides/live),
[WebRTC](https://developers.openai.com/api/docs/guides/voice-webrtc),
[client delegation](https://developers.openai.com/api/docs/guides/live-delegation),
[server-side controls](https://developers.openai.com/api/docs/guides/voice-server-controls),
[ElevenLabs server STT](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/server-side-streaming),
[ElevenLabs commit strategies](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/realtime/transcripts-and-commit-strategies),
[ElevenAgents WebSocket](https://elevenlabs.io/docs/eleven-agents/libraries/web-sockets),
[ElevenAgents client tools](https://elevenlabs.io/docs/eleven-agents/customization/tools/client-tools).

## Open decisions

- Confirm provider access, models, latency/cost/retention and account
  entitlements with actual project keys. No subscription assumption in code.
- Confirm mobile background limitations before adding conversation controls.
- Verify current session event APIs and idempotency support before choosing
  persistence strategy. Native realtime providers have distinct delegation
  capabilities; do not claim interoperability until conformance is proven.
- Decide whether to contribute generic voice components upstream in small PRs.
  Keep deployment-specific orchestration adapters outside the generic core.
