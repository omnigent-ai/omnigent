(() => {
  window.__events = [];
  const note = (kind, text) => window.__events.push([Math.round(performance.now()), kind, text]);
  const realFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const url = String(args[0]?.url ?? args[0]);
    const method = args[1]?.method ?? args[0]?.method ?? "GET";
    if (url.includes("/sessions/")) note("fetch " + method, url + " " + String(args[1]?.body ?? "").slice(0, 300));
    const response = await realFetch(...args);
    if (!(response.headers.get("content-type") ?? "").includes("text/event-stream")) return response;
    note("stream opened", url);
    const decoder = new TextDecoder();
    const body = response.body.pipeThrough(new TransformStream({
      transform(chunk, controller) { note("sse", decoder.decode(chunk, { stream: true }).slice(0, 1500)); controller.enqueue(chunk); },
      flush() { note("stream ended", url); },
    }));
    return new Response(body, { status: response.status, headers: response.headers });
  };
  new MutationObserver(() => {
    const now = [...document.querySelectorAll('[data-testid="message-bubble"]')].map((b) => b.dataset.role[0] + ":" + b.innerText.slice(0, 60).replaceAll("\n", " ")).join(" | ");
    if (now !== window.__last) { window.__last = now; note("PAGE", now); }
  }).observe(document, { subtree: true, childList: true, characterData: true });
})();
// Late frames widen the gap between an answer's first piece and its final copy.
(() => {
  const realFrame = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = (callback) =>
    realFrame(() => setTimeout(() => callback(performance.now()), 150));
})();
