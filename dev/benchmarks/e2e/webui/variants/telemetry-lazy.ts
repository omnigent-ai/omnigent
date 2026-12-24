// Variant of web/src/lib/telemetry.ts for A/B builds: OpenTelemetry (and the
// zone.js it pulls in) loads only when a collector endpoint is configured.
export function initBrowserTelemetry(): void {
  const endpoint = import.meta.env.VITE_OTEL_EXPORTER_OTLP_ENDPOINT?.trim();
  if (!endpoint) return;
  throw new Error("variant build: telemetry endpoint configured; use the real module");
}
