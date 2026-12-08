import { settingsEntry } from "./types";

export const VOICE_CLOUD_OPT_IN_ENTRY = settingsEntry({
  id: "voice-cloud-opt-in",
  section: "voice",
  label: "Allow cloud voice providers",
  description:
    "Explicitly opt in to streaming audio or text to configured cloud providers (OpenAI, ElevenLabs). Browser dictation may use the browser’s speech service.",
  keywords: ["voice", "cloud", "privacy", "openai", "elevenlabs", "opt-in", "audio"],
});

export const VOICE_STT_PROVIDER_ENTRY = settingsEntry({
  id: "voice-stt-provider",
  section: "voice",
  label: "Dictation provider",
  description:
    "Choose which speech-to-text provider backs the composer microphone (browser speech service or server, OpenAI Realtime, or ElevenLabs Scribe).",
  keywords: ["dictation", "stt", "microphone", "speech to text", "openai", "elevenlabs", "sherpa"],
});

export const VOICE_STT_MODEL_ENTRY = settingsEntry({
  id: "voice-stt-model",
  section: "voice",
  label: "Dictation model",
  description: "Select the speech-to-text model advertised by the chosen server provider.",
  keywords: ["dictation", "model", "gpt-live-transcribe", "scribe", "stt"],
});

export const VOICE_STT_LANGUAGE_ENTRY = settingsEntry({
  id: "voice-stt-language",
  section: "voice",
  label: "Dictation language",
  description:
    "Optional BCP-47 or ISO-639 language hint (for example en or en-GB). Leave blank to auto-detect.",
  keywords: ["dictation", "language", "locale", "accent", "voice"],
});

export const VOICE_STT_KEYTERMS_ENTRY = settingsEntry({
  id: "voice-stt-keyterms",
  section: "voice",
  label: "Technical vocabulary hints",
  description:
    "Comma-separated repository names, acronyms, or technical terms passed as recognition hints where supported.",
  keywords: ["dictation", "keyterms", "vocabulary", "jargon", "hints", "prompt"],
});

export const VOICE_TTS_PROVIDER_ENTRY = settingsEntry({
  id: "voice-tts-provider",
  section: "voice",
  label: "Read-aloud provider",
  description:
    "Choose which text-to-speech provider reads completed assistant replies aloud (Browser, OpenAI, or ElevenLabs).",
  keywords: ["read aloud", "tts", "text to speech", "speaker", "openai", "elevenlabs", "voice"],
});

export const VOICE_TTS_MODEL_ENTRY = settingsEntry({
  id: "voice-tts-model",
  section: "voice",
  label: "Read-aloud model",
  description: "Select the text-to-speech model advertised by the chosen server provider.",
  keywords: ["read aloud", "tts", "model", "realtime", "elevenlabs"],
});

export const VOICE_TTS_VOICE_ENTRY = settingsEntry({
  id: "voice-tts-voice",
  section: "voice",
  label: "Read-aloud voice",
  description: "Select the voice used for reading assistant replies aloud.",
  keywords: ["read aloud", "tts", "voice", "coral", "rachel", "speaker"],
});

export const VOICE_TTS_SPEED_ENTRY = settingsEntry({
  id: "voice-tts-speed",
  section: "voice",
  label: "Speaking speed",
  description: "Playback rate for the selected speech provider.",
  keywords: ["read aloud", "speed", "rate", "pace", "tts"],
});

export const VOICE_CONVERSATION_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-mode",
  section: "voice",
  label: "Default conversation mode",
  description:
    "Choose whether the composer Voice Conversation panel opens in Turn-based (Cascaded STT → Agent → TTS) or Live (OpenAI Realtime WebRTC + Sideband).",
  keywords: ["conversation", "live", "cascaded", "realtime", "webrtc", "voice"],
});

export const VOICE_CONVERSATION_MODEL_ENTRY = settingsEntry({
  id: "voice-conversation-model",
  section: "voice",
  label: "Live conversation model",
  description: "Select the OpenAI full-duplex realtime model used for Live WebRTC conversations.",
  keywords: ["conversation", "live", "model", "realtime", "openai"],
});

export const VOICE_CONVERSATION_VOICE_ENTRY = settingsEntry({
  id: "voice-conversation-voice",
  section: "voice",
  label: "Live conversation voice",
  description: "Select the voice spoken by the OpenAI Realtime conversation.",
  keywords: ["conversation", "live", "voice", "coral", "realtime"],
});

export const VOICE_CONVERSATION_INSTRUCTIONS_ENTRY = settingsEntry({
  id: "voice-conversation-instructions",
  section: "voice",
  label: "Live voice style instructions",
  description:
    "Optional tone, brevity, or vocabulary preferences appended after Omnigent’s core voice and approval rules (max 500 characters).",
  keywords: ["conversation", "live", "prompt", "instructions", "style", "persona", "tone"],
});

export const VOICE_CONVERSATION_TURN_MODE_ENTRY = settingsEntry({
  id: "voice-conversation-turn-mode",
  section: "voice",
  label: "Turn-based commit policy",
  description:
    "In Turn-based mode, either confirm & send each spoken turn manually (allows long thinking pauses) or auto-send after a silence pause.",
  keywords: ["conversation", "turn", "push to talk", "manual", "silence", "pause"],
});

export const VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY = settingsEntry({
  id: "voice-conversation-live-dispatch",
  section: "voice",
  label: "Live dispatch",
  description:
    "Default dispatch policy for Live voice turns. You can also toggle per-session in the Live voice dock; !shell commands stay blocked and protected coding-session approvals still appear in the chat UI.",
  keywords: [
    "conversation",
    "live",
    "dispatch",
    "auto-dispatch",
    "auto dispatch",
    "confirm",
    "confirmation",
    "voice",
  ],
});

export const VOICE_CONVERSATION_PROFILE_ENTRY = settingsEntry({
  id: "voice-conversation-profile",
  section: "voice",
  label: "Live conversation profile",
  description: "Choose a server-authorized OpenAI Realtime model and voice.",
  keywords: ["live", "conversation", "profile", "realtime"],
});

export const VOICE_SETTINGS = [
  VOICE_CLOUD_OPT_IN_ENTRY,
  VOICE_STT_PROVIDER_ENTRY,
  VOICE_STT_MODEL_ENTRY,
  VOICE_STT_LANGUAGE_ENTRY,
  VOICE_STT_KEYTERMS_ENTRY,
  VOICE_TTS_PROVIDER_ENTRY,
  VOICE_TTS_MODEL_ENTRY,
  VOICE_TTS_VOICE_ENTRY,
  VOICE_TTS_SPEED_ENTRY,
  VOICE_CONVERSATION_MODE_ENTRY,
  VOICE_CONVERSATION_MODEL_ENTRY,
  VOICE_CONVERSATION_VOICE_ENTRY,
  VOICE_CONVERSATION_INSTRUCTIONS_ENTRY,
  VOICE_CONVERSATION_TURN_MODE_ENTRY,
  VOICE_CONVERSATION_LIVE_DISPATCH_ENTRY,
  VOICE_CONVERSATION_PROFILE_ENTRY,
] as const;
