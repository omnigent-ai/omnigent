// A short, soft two-note chime for Otto's notifications, made with Web Audio so it needs no
// sound file. Silently does nothing where audio isn't available or is blocked.
type AudioContextConstructor = new () => AudioContext;

function audioContextConstructor(): AudioContextConstructor | null {
  if (typeof window === "undefined") return null;
  const scope = window as unknown as {
    AudioContext?: AudioContextConstructor;
    webkitAudioContext?: AudioContextConstructor;
  };
  return scope.AudioContext ?? scope.webkitAudioContext ?? null;
}

const NOTES_HZ = [880, 1318.5];
const NOTE_SECONDS = 0.12;

export function playOttoChime(): void {
  const Context = audioContextConstructor();
  if (!Context) return;
  try {
    const context = new Context();
    NOTES_HZ.forEach((frequency, index) => {
      const start = context.currentTime + index * NOTE_SECONDS;
      const oscillator = context.createOscillator();
      const gain = context.createGain();
      oscillator.frequency.value = frequency;
      gain.gain.setValueAtTime(0.08, start);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + NOTE_SECONDS);
      oscillator.connect(gain).connect(context.destination);
      oscillator.start(start);
      oscillator.stop(start + NOTE_SECONDS);
    });
    window.setTimeout(() => void context.close(), NOTES_HZ.length * NOTE_SECONDS * 1000 + 200);
  } catch {
    // Audio can be blocked until the person interacts with the page; a missed chime is fine.
  }
}
