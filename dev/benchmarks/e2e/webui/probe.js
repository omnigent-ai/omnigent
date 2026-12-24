// Injected before any page script runs (Playwright add_init_script).
// Collects long tasks, paints, frame timing, and the first time marker
// strings show up in mutated DOM nodes, all on performance.now().
(() => {
  if (window.__wb) return;
  const wb = {
    longtasks: [],
    paints: [],
    frames: [],
    framing: false,
    busy: false,
    busyTimeline: [],
    markers: {},
    tokenRe: null,
    tokenTimeline: [],
    tokenText: [],
    netTokens: [],
    netMax: -1,
    maxToken: -1,
  };
  window.__wb = wb;
  // The SPA preloads ~400 modules; the default 250-entry buffer would drop API fetches.
  try {
    performance.setResourceTimingBufferSize(100000);
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries())
        wb.longtasks.push({ start: e.startTime, duration: e.duration });
    }).observe({ type: "longtask", buffered: true });
  } catch (e) {}
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) wb.paints.push({ name: e.name, start: e.startTime });
    }).observe({ type: "paint", buffered: true });
  } catch (e) {}

  const frameLoop = (ts) => {
    if (!wb.framing) return;
    wb.frames.push(ts);
    const busy = !!document.querySelector('button[aria-label="Interrupt"]');
    if (busy !== wb.busy) {
      wb.busy = busy;
      wb.busyTimeline.push([ts, busy]);
    }
    requestAnimationFrame(frameLoop);
  };
  wb.startFrames = () => {
    wb.frames = [];
    wb.busy = false;
    wb.busyTimeline = [];
    wb.framing = true;
    requestAnimationFrame(frameLoop);
  };
  wb.stopFrames = () => {
    wb.framing = false;
    return wb.frames;
  };

  // marker -> {seen: t, painted: t}. "painted" is the next animation frame
  // after the mutation that introduced the marker (a paint opportunity).
  wb.watch = (markers) => {
    for (const m of markers) if (!wb.markers[m]) wb.markers[m] = null;
    check(document.body || document.documentElement);
  };
  wb.watchTokens = (prefix) => {
    wb.tokenRe = new RegExp(prefix + "(\\d{3})", "g");
    wb.tokenTimeline = [];
    wb.tokenText = [];
    wb.maxToken = -1;
    wb.netTokens = [];
    wb.netMax = -1;
  };

  // Poll each animation frame for a visible text node containing *marker*;
  // resolves with performance.now() in that frame (content laid out, paint next).
  wb.awaitVisible = (marker, timeoutMs) =>
    new Promise((resolve) => {
      const started = performance.now();
      const xp = `//text()[contains(., ${JSON.stringify(marker)})]`;
      const tick = () => {
        const hits = document.evaluate(xp, document.body || document.documentElement, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
        for (let i = 0; i < hits.snapshotLength; i++) {
          const el = hits.snapshotItem(i).parentElement;
          if (el && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden") {
            resolve(performance.now());
            return;
          }
        }
        if (performance.now() - started > timeoutMs) resolve(null);
        else requestAnimationFrame(tick);
      };
      tick();
    });

  // Tee the session SSE stream so we know when bytes (deltas) arrive from the network.
  const origFetch = window.fetch;
  window.fetch = async function (input, init) {
    const res = await origFetch.apply(this, arguments);
    const url = typeof input === "string" ? input : (input && input.url) || "";
    if (!/\/v1\/sessions\/[^/]+\/stream/.test(url) || !res.body) return res;
    const [mine, theirs] = res.body.tee();
    (async () => {
      const reader = theirs.getReader();
      const decoder = new TextDecoder();
      wb.streamOpens = (wb.streamOpens || 0) + 1;
      try {
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          const text = decoder.decode(value, { stream: true });
          if (!wb.tokenRe) continue;
          const re = new RegExp(wb.tokenRe.source, "g");
          let match;
          let max = wb.netMax;
          while ((match = re.exec(text))) if (+match[1] > max) max = +match[1];
          if (max > wb.netMax) {
            wb.netMax = max;
            wb.netTokens.push([performance.now(), max]);
          }
        }
      } catch (e) {
        wb.streamErrors = (wb.streamErrors || 0) + 1;
      }
    })();
    const wrapped = new Response(mine, { status: res.status, statusText: res.statusText, headers: res.headers });
    Object.defineProperty(wrapped, "url", { value: res.url });
    return wrapped;
  };
  const pending = () => Object.keys(wb.markers).filter((k) => !wb.markers[k]);
  const check = (node) => {
    if (!node) return;
    const text = node.nodeType === 3 ? node.data : node.textContent || "";
    if (!text) return;
    const now = performance.now();
    for (const m of pending()) {
      if (text.includes(m)) {
        const rec = { seen: now, painted: null };
        wb.markers[m] = rec;
        requestAnimationFrame(() => {
          rec.painted = performance.now();
        });
      }
    }
    if (wb.tokenRe) {
      wb.tokenRe.lastIndex = 0;
      let match;
      let max = wb.maxToken;
      while ((match = wb.tokenRe.exec(text))) {
        const v = +match[1];
        if (v > max) max = v;
      }
      if (max > wb.maxToken) {
        wb.maxToken = max;
        wb.tokenTimeline.push([now, max]);
        wb.tokenText.push(text.length);
      }
    }
  };
  const start = () => {
    new MutationObserver((records) => {
      if (!pending().length && !wb.tokenRe) return;
      for (const r of records) {
        if (r.type === "characterData") check(r.target);
        else for (const n of r.addedNodes) check(n);
      }
    }).observe(document.documentElement, {
      childList: true,
      subtree: true,
      characterData: true,
    });
  };
  if (document.documentElement) start();
  else document.addEventListener("readystatechange", start, { once: true });
})();
