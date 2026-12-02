// Pieces the templates' pages share: the theme and controls every template page draws with,
// and the script helpers its kit builds on. Each page embeds them in its own kit, so a page
// stays one self-contained document; the session never edits them.
//
// The script is plain ES2018 inside a template literal: keep it free of backticks, `${`, and
// unescaped backslashes. It runs inside the page kit's function, which supplies nothing to it.

const id = (max: number) => ({ type: "string", minLength: 1, maxLength: max });
const text = (max: number) => ({ type: "string", maxLength: max });
const time = { type: "string", minLength: 10, maxLength: 40 };

// What the session designed: the structure it chose and why, and the revisions it moved between.
export const SPACE_LAYOUT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["structure", "revision_id", "changed_at"],
  properties: {
    structure: id(200),
    why: text(600),
    revision_id: id(64),
    previous_revision_id: text(64),
    changed_at: time,
    change_note: text(200),
    history: {
      type: "array",
      maxItems: 12,
      items: {
        type: "object",
        additionalProperties: false,
        required: ["revision_id", "at"],
        properties: {
          revision_id: id(64),
          at: time,
          note: text(200),
          structure: text(200),
        },
      },
    },
  },
} satisfies Record<string, unknown>;

// Written by the page: whether a revision's design drew, keyed by the revision's ID.
export const SPACE_RENDER_REPORT_SCHEMA = {
  type: "object",
  additionalProperties: false,
  required: ["state", "at"],
  properties: {
    state: { type: "string", enum: ["ok", "failed"] },
    error: text(400),
    view: text(80),
    at: time,
  },
} satisfies Record<string, unknown>;

/** Theme colors (light and dark), type, buttons, status lines, the look line and the guide. */
export const SPACE_KIT_STYLE = `
:root {
  color-scheme: light;
  --bg: #f7f8fa; --surface: #ffffff; --text: #17191c; --muted: #646a73; --faint: #eceef2; --line: #d8dce3;
  --accent: #4f46e5; --accent-soft: #eceafd; --focus: #2563eb;
  --active: #4f46e5; --active-soft: #e8e7fc; --blocked: #dc2626; --blocked-soft: #fde4e4;
  --waiting: #d97706; --waiting-soft: #fdf0dc; --done: #16a34a; --done-soft: #def5e5;
  --sans: system-ui, -apple-system, 'Segoe UI', sans-serif;
}
body[data-theme='dark'] {
  color-scheme: dark;
  --bg: #121317; --surface: #1b1d22; --text: #eceef2; --muted: #9aa1ac; --faint: #24272e; --line: #343842;
  --accent: #8b84ff; --accent-soft: #2a2850; --focus: #60a5fa;
  --active: #8b84ff; --active-soft: #27264a; --blocked: #f87171; --blocked-soft: #3d2023;
  --waiting: #fbbf24; --waiting-soft: #3a2f17; --done: #4ade80; --done-soft: #1b3324;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body { margin: 0; background: var(--bg); color: var(--text); font: 14px/1.5 var(--sans); }
main { max-width: 1040px; margin: 0 auto; padding: 20px 18px 56px; }
h1 { font-size: 24px; line-height: 1.2; margin: 0; letter-spacing: -0.01em; }
h2 { font-size: 15px; margin: 0 0 10px; }
h3 { font-size: 15px; margin: 0; }
button { font: inherit; color: inherit; }
button:focus-visible, select:focus-visible, [tabindex]:focus-visible { outline: 2px solid var(--focus); outline-offset: 2px; }
.top { display: flex; flex-wrap: wrap; gap: 12px 20px; align-items: flex-end; justify-content: space-between; }
.kicker { display: flex; align-items: center; gap: 8px; margin: 0 0 4px; font-size: 12px; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; color: var(--accent); }
.badge { font-size: 11px; font-weight: 600; letter-spacing: 0; text-transform: none; padding: 1px 8px; border-radius: 999px; border: 1px solid var(--line); color: var(--muted); background: var(--surface); }
.meta { margin-top: 4px; font-size: 13px; color: var(--muted); }
.headline { margin: 10px 0 0; font-size: 15px; max-width: 760px; }
.toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.primary { border: 1px solid var(--accent); background: var(--accent); color: #fff; border-radius: 8px; padding: 6px 14px; font-weight: 600; cursor: pointer; }
.primary:disabled { opacity: 0.55; cursor: default; }
.quiet { border: 1px solid var(--line); background: var(--surface); border-radius: 8px; padding: 5px 10px; cursor: pointer; }
.quiet[aria-pressed='true'] { border-color: var(--accent); background: var(--accent-soft); }
.quiet:disabled { opacity: 0.55; cursor: default; }
select { font: inherit; color: inherit; background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 4px 6px; }
.window { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); font-size: 13px; }
.status { display: flex; align-items: center; gap: 8px; min-height: 22px; margin-top: 10px; font-size: 13px; color: var(--muted); }
.spinner { width: 12px; height: 12px; border: 2px solid var(--accent); border-right-color: transparent; border-radius: 50%; animation: spin 0.8s linear infinite; flex: none; }
@keyframes spin { to { transform: rotate(360deg); } }
.notice { margin: 10px 0 0; padding: 9px 12px; border-radius: 8px; background: var(--faint); font-size: 13px; }
.notice[data-kind='error'] { background: var(--blocked-soft); color: var(--blocked); }
section { margin-top: 22px; }

/* Empty state */
.empty { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 24px; align-items: center; padding: 26px; background: var(--surface); border: 1px solid var(--line); border-radius: 16px; }
.empty h2 { font-size: 20px; margin-bottom: 6px; }
.empty p { margin: 0 0 12px; color: var(--muted); }

/* Links, quotes and the guide */
.link-button { border: none; background: none; padding: 0; color: var(--accent); cursor: pointer; font-size: inherit; }
.cite { color: var(--accent); cursor: pointer; }
.cite:hover { text-decoration: underline; }
.cite:focus-visible { outline: 2px solid var(--focus); outline-offset: 1px; border-radius: 2px; }
.quote { font-style: italic; }
.guide { background: var(--surface); border: 1px solid var(--line); border-radius: 14px; padding: 4px 16px; }
.guide summary { cursor: pointer; font-weight: 600; padding: 10px 0; }
.guide-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 8px 28px; padding-bottom: 14px; }
.guide h3 { font-size: 13px; margin: 8px 0 6px; }
.guide ul { margin: 0; padding-left: 18px; color: var(--muted); }
.guide li { margin: 3px 0; }
.guide .ask { color: var(--text); }
.layers { display: grid; gap: 8px; }
.layer { display: grid; grid-template-columns: 26px minmax(0, 1fr); gap: 8px; align-items: start; color: var(--muted); }
.layer b { color: var(--text); }
.layer svg { width: 26px; height: 26px; }
footer { margin-top: 26px; font-size: 12px; color: var(--muted); }
@media (max-width: 640px) {
  main { padding: 14px 12px 40px; }
  .empty { grid-template-columns: minmax(0, 1fr); padding: 18px; }
  .guide-grid { grid-template-columns: minmax(0, 1fr); }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation: none !important; transition: none !important; }
}

/* The look line and progress */
.look { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; margin-top: 8px; font-size: 13px; color: var(--muted); }
.look b { color: var(--text); font-weight: 600; }
.look[data-kind='failed'] { padding: 8px 12px; border-radius: 8px; background: var(--blocked-soft); color: var(--blocked); }
.look[data-kind='failed'] b { color: var(--blocked); }
.look .quiet { font-size: 12.5px; padding: 3px 9px; }
.progress { list-style: none; margin: 14px 0 0; padding: 0; display: grid; gap: 6px; }
.progress li { display: flex; align-items: center; gap: 8px; color: var(--muted); font-size: 13px; }
.progress li::before { content: ''; flex: none; width: 10px; height: 10px; border-radius: 50%; border: 2px solid var(--line); }
.progress li[data-now='true'] { color: var(--text); font-weight: 600; }
.progress li[data-now='true']::before { border-color: var(--accent); border-right-color: transparent; animation: spin 0.8s linear infinite; }
.progress li[data-done='true']::before { border-color: var(--done); background: var(--done); }
.view { margin-top: 22px; }
.elapsed { font-variant-numeric: tabular-nums; }
.view:empty { display: none; }
`;

/** DOM, formatting and paginated-watch helpers embedded by both templates. */
export const SPACE_KIT_HELPERS = `
  var SVG_NS = 'http://www.w3.org/2000/svg';
  var calm = Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  function message(error) { return error && error.message ? error.message : String(error); }
  // Text an agent wrote, without its Markdown marks: quotes come from session messages.
  function plain(value) {
    return String(value || '')
      .replace(/\\[([^\\]]*)\\]\\([^)]*\\)/g, '$1')
      .replace(/(\\*\\*|\\*|\`)(\\S(?:.*?\\S)?)\\1/g, '$2')
      // Underscores mark emphasis only at word edges, so snake_case names keep theirs.
      .replace(/(^|[^A-Za-z0-9_])(__?)(\\S(?:.*?\\S)?)\\2(?![A-Za-z0-9_])/g, '$1$3')
      .replace(/^\\s{0,3}(?:#{1,6}\\s+|>\\s?|[-*+]\\s+)/gm, '')
      .replace(/\\s+/g, ' ')
      .trim();
  }
  // A sentence to go before more text: without its closing period.
  function clause(value) { return String(value || '').replace(/[\\s.]+$/, ''); }

  function setProps(node, props) {
    Object.keys(props || {}).forEach(function (key) {
      var value = props[key];
      if (value === null || value === undefined || value === false) return;
      if (key === 'text') node.textContent = value;
      else if (key === 'on') Object.keys(value).forEach(function (type) { node.addEventListener(type, value[type]); });
      else node.setAttribute(key, value === true ? '' : String(value));
    });
  }
  function el(tag, props, children) {
    var node = document.createElement(tag);
    setProps(node, props);
    (children || []).forEach(function (child) {
      if (child !== null && child !== undefined && child !== false) node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
    });
    return node;
  }
  function svg(tag, props, children) {
    var node = document.createElementNS(SVG_NS, tag);
    setProps(node, props);
    (children || []).forEach(function (child) {
      if (child !== null && child !== undefined && child !== false) node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
    });
    return node;
  }
  function $(elementId) { return document.getElementById(elementId); }
  // A session link that wraps with the text around it, which a button would not.
  function cite(textValue, activate) {
    return el('span', { class: 'cite', role: 'link', tabindex: '0', text: textValue, on: {
      click: activate,
      keydown: function (event) { if (event.key === 'Enter') { event.preventDefault(); activate(); } },
    } });
  }

  // Keeps one element per key in parent, in the order of items, and moves an element that kept
  // its key from where it was (or fades a new one in), so a rescan animates instead of redrawing.
  // A key drawn moments ago is not new even under a parent that was rebuilt since, so a page
  // that redraws every second doesn't keep its rows faded out.
  var keyedDrawnAt = dict();
  var KEYED_FRESH_MS = 2000;
  function keyed(parent, items, keyOf, build) {
    var before = dict();
    if (!calm) {
      Array.prototype.forEach.call(parent.children, function (child) {
        var key = child.getAttribute('data-key');
        if (key) before[key] = child.getBoundingClientRect();
      });
    }
    var now = Date.now();
    var recent = dict();
    var nodes = items.map(function (item, index) {
      var node = build(item, index);
      var key = String(keyOf(item, index));
      node.setAttribute('data-key', key);
      if (keyedDrawnAt[key] !== undefined && now - keyedDrawnAt[key] < KEYED_FRESH_MS) recent[key] = true;
      keyedDrawnAt[key] = now;
      return node;
    });
    parent.replaceChildren.apply(parent, nodes);
    if (!calm) {
      nodes.forEach(function (node) {
        if (typeof node.animate !== 'function') return;
        var key = node.getAttribute('data-key');
        var from = before[key];
        if (!from && recent[key]) return;
        if (!from) {
          node.animate([{ opacity: 0, transform: 'translateY(6px)' }, { opacity: 1, transform: 'none' }], { duration: 360, easing: 'ease-out' });
          return;
        }
        var to = node.getBoundingClientRect();
        var dx = from.left - to.left;
        var dy = from.top - to.top;
        if (Math.abs(dx) + Math.abs(dy) > 1) {
          node.animate([{ transform: 'translate(' + dx + 'px, ' + dy + 'px)' }, { transform: 'none' }], { duration: 480, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)' });
        }
      });
    }
    return nodes;
  }

  function ago(iso) {
    var at = Date.parse(iso || '');
    if (isNaN(at)) return '';
    var minutes = Math.round((Date.now() - at) / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return minutes + ' min ago';
    var hours = Math.round(minutes / 60);
    if (hours < 24) return hours + ' h ago';
    var days = Math.round(hours / 24);
    return days === 1 ? 'yesterday' : days + ' days ago';
  }
  function hash(textValue) {
    var h = 2166136261;
    for (var i = 0; i < textValue.length; i += 1) { h ^= textValue.charCodeAt(i); h = Math.imul(h, 16777619); }
    return (h >>> 0) / 4294967295;
  }
  // Lines of at most maxChars for SVG text, which does not wrap on its own.
  function wrap(textValue, maxChars, maxLines) {
    var words = String(textValue).split(' ');
    var lines = [];
    var line = '';
    var i = 0;
    for (; i < words.length; i += 1) {
      var next = line ? line + ' ' + words[i] : words[i];
      if (next.length <= maxChars || !line) { line = next; continue; }
      lines.push(line);
      line = words[i];
      if (lines.length === maxLines) break;
    }
    if (lines.length < maxLines && line) { lines.push(line); line = ''; }
    var cut = lines.length === maxLines && (line || i < words.length);
    lines = lines.map(function (entry) { return entry.length > maxChars ? entry.slice(0, maxChars - 1) + '…' : entry; });
    if (cut) lines[maxLines - 1] = lines[maxLines - 1].slice(0, Math.max(1, maxChars - 1)) + '…';
    return lines;
  }

  function elapsed(since) {
    var seconds = Math.max(0, Math.round((Date.now() - since) / 1000));
    var rest = seconds % 60;
    return Math.floor(seconds / 60) + ':' + (rest < 10 ? '0' : '') + rest;
  }
  // A map keyed by IDs that records or agents chose: no inherited keys, so an ID such as
  // "constructor" is as ordinary as any other.
  function dict() { return Object.create(null); }
  // Whether a constant table has its own entry for key, which may come from a record.
  function owns(table, key) { return typeof key === 'string' && Object.prototype.hasOwnProperty.call(table, key); }
  function byIdOf(items) {
    var out = dict();
    (items || []).forEach(function (doc) { out[doc.id] = doc; });
    return out;
  }
  // A watch sees one page. For a collection the page looks records up in, watchEveryPage
  // follows its continuation pages before calling handler(items, complete), so a record on a
  // later page never reads as deleted; a snapshot during a walk waits for it. Each poll
  // reads at most MAX_EXTRA_PAGES more pages; a longer collection is walked over several polls,
  // each resuming where the last stopped (complete false until the walk reaches the end, and
  // mergeKnown keeps the records already known meanwhile). A failed page keeps what is known.
  // walkEveryMs and walkDelayMs space the walks out (below).
  var MAX_EXTRA_PAGES = 9;
  function watchEveryPage(collection, handler, options) {
    // An unfinished walk: where it stopped and the later pages it has read so far.
    var walk = null;
    // One walk at a time: a slower walk than the poll would otherwise be dropped and
    // started again from the same cursor by every snapshot. A snapshot that arrives
    // meanwhile waits here, and the walk's result goes out with its first page.
    var walking = false;
    var waiting = null;
    function combined(first, later) {
      var out = first.slice();
      var have = dict();
      first.forEach(function (doc) { have[doc.id] = true; });
      later.forEach(function (doc) { if (!have[doc.id]) { have[doc.id] = true; out.push(doc); } });
      return out;
    }
    function settle(first, later, complete) {
      walking = false;
      var newer = waiting;
      waiting = null;
      if (newer && !newer.nextCursor) { walk = null; handler(newer.items, true); return; }
      handler(combined(newer ? newer.items : first, later), complete);
    }
    function start(first, firstCursor) {
      walking = true;
      var carried = walk ? walk.items : [];
      var gathered = [];
      var pages = 0;
      (function more(cursor) {
        collection.list({ limit: options.limit, cursor: cursor }).then(function (page) {
          gathered = gathered.concat(page.items || []);
          pages += 1;
          if (page.nextCursor && pages < MAX_EXTRA_PAGES) { more(page.nextCursor); return; }
          var later = carried.concat(gathered);
          walk = page.nextCursor ? { cursor: page.nextCursor, items: later } : null;
          settle(first, later, !page.nextCursor);
        }, function () {
          // Keep what is known; the next poll goes on from the same place.
          walking = false;
          waiting = null;
        });
      })(walk ? walk.cursor : firstCursor);
    }
    // Continuation pages are read on the first poll, then at most once per walkEveryMs
    // (default: every poll), the second walk walkDelayMs later still so watches can take
    // turns. A long collection's polling thus costs the bridge's request budget a bounded
    // amount; the first page still comes every poll, and records on later pages stay known
    // (complete false) until the next walk.
    var walkEveryMs = options.walkEveryMs || 0;
    var walkDelayMs = options.walkDelayMs || 0;
    var nextWalkAt = 0;
    return collection.watch(function (snapshot) {
      if (snapshot.status === 'loading') return;
      var first = snapshot.items || [];
      if (walking) { waiting = { items: first, nextCursor: snapshot.nextCursor }; return; }
      if (!snapshot.nextCursor) { walk = null; handler(first, true); return; }
      var now = Date.now();
      if (now < nextWalkAt) { handler(first, false); return; }
      nextWalkAt = now + walkEveryMs + walkDelayMs;
      walkDelayMs = 0;
      start(first, snapshot.nextCursor);
    }, { intervalMs: options.intervalMs, limit: options.limit });
  }
  function mergeKnown(known, items, complete) {
    var next = byIdOf(items);
    if (complete) return next;
    Object.keys(known).forEach(function (id) { if (!next[id]) next[id] = known[id]; });
    return next;
  }
`;

/**
 * Opt-in action, confirmation and fresh-snapshot helpers. createActionTools uses
 * the caller's maps and callbacks; protected requests interlock until resolved.
 * isKeyProtected selects independently interlocked requests in unresolvedByKey;
 * retryUnknownMessage and retryKeyUnknownMessage describe the two retry cases.
 * retryBlockedReason may block a retry of a globally protected request.
 * Bound requests supply currentTarget, bindingFor, sameBinding and sameTarget;
 * bound answers supply taskQuestion, getTask, questionChanged and answerLock;
 * isQuestionBound selects question-bearing actions (respond_to_task by default).
 */
export const SPACE_INTERACTION_HELPERS = `
  // The 30 KiB rules guard also stores metadata and reference updates; large plans may need more headroom.
  const RECORD_BUDGET = 26 * 1024;
  const SPACE_ACTION_PARAMS_BUDGET = 8192 - 128;
  function actionPayloadOver(params, textField, budget) {
    const charsOver = textField && typeof params[textField[0]] === "string" ? Array.from(params[textField[0]]).length - textField[1] : 0;
    const bytesOver = jsonBytes(params) - (budget === undefined ? SPACE_ACTION_PARAMS_BUDGET : budget);
    if (charsOver > 0) return { count: charsOver, unit: "character" };
    if (bytesOver > 0) return { count: bytesOver, unit: "byte" };
    return null;
  }

  // Retire an observed create before a delayed completion can revive it.
  function retireObservedCreate(pending, id) {
    if (!pending || pending.id !== id) return false;
    pending.observed = true;
    return true;
  }
  // Keep pending creates on unknown outcomes and discard them on a definite refusal.
  async function settlePendingCreate(pendingCreates, key, create, describeError) {
    const pending = pendingCreates[key];
    try {
      const doc = await create(pending);
      if (pending.observed) return null;
      if (pendingCreates[key] === pending) delete pendingCreates[key];
      return doc;
    } catch (error) {
      if (pending.observed) return null;
      if (!pending.uncertain && definitelyRejected(error) && pendingCreates[key] === pending) delete pendingCreates[key];
      else {
        pending.uncertain = true;
        throw new Error("The earlier create may have succeeded. Retry to check the earlier request first. " + describeError(error));
      }
      throw error;
    }
  }
  // Keep the first value and idempotency key until the create succeeds.
  async function createOnce(pending, key, buildValue, makeId, create) {
    if (!pending.has(key)) pending.set(key, { value: JSON.parse(JSON.stringify(buildValue())), id: makeId() });
    const entry = pending.get(key);
    if (entry.observed) return null;
    try {
      const doc = await create(entry.value, { idempotencyKey: entry.id });
      if (entry.observed) return null;
      if (pending.get(key) === entry) pending.delete(key);
      return { doc, value: entry.value };
    } catch (error) {
      if (entry.observed) return null;
      throw error;
    }
  }
  const isGate = (error) => !!error && error.code === "PERMISSION_DENIED" && /click/i.test(error.message || "");
  const definitelyRejected = (error) => !!error && ["PERMISSION_DENIED", "UNAUTHENTICATED", "INVALID_ARGUMENT", "UNSUPPORTED", "REVISION_CHANGED", "CONSTRAINT_VIOLATION", "CONFLICT", "NOT_FOUND"].includes(error.code);
  function msg(error) {
    if (!error) return "Something went wrong.";
    if (error.code === "PERMISSION_DENIED") return isGate(error) ? "That needs a fresh click. Press the button again." : (error.message || "You don't have access to do that.");
    if (error.code === "REVISION_CHANGED") return "The space was updated. Reopen it to continue.";
    if (error.code === "CONSTRAINT_VIOLATION") return error.message || "That change breaks one of the space's rules.";
    return error.message || String(error);
  }

  function markFresh(fresh, name, id, doc, now) {
    fresh.set(name + "/" + id, { doc, until: (now === undefined ? Date.now() : now) + 15000 });
  }
  function mergeSnapshot(mergeKnown, knownMap, items, complete, fresh, name, now) {
    const known = Object.fromEntries(knownMap);
    const map = new Map(Object.entries(mergeKnown(known, items, complete)));
    for (const [key, f] of fresh) {
      const slash = key.indexOf("/");
      if (key.slice(0, slash) !== name) continue;
      if (f.until < now) { fresh.delete(key); continue; }
      const id = key.slice(slash + 1);
      if (f.doc === null) { map.delete(id); continue; }
      const inc = map.get(id);
      if (!inc || inc.updatedAt < f.doc.updatedAt) map.set(id, f.doc);
    }
    return map;
  }

  function createActionTools(options) {
    const { client, actions, tracked, recent, busy, unresolved, errs, scheduleRender, isDisabled, isProtected, blockedKey, openStatuses } = options;
    const OPEN = openStatuses;
    const unresolvedAnswers = options.unresolvedByKey || new Map();
    const unresolvedTargets = options.unresolvedTargets || new Map();
    const unresolvedRequests = options.unresolvedRequests || new Map();
    const isKeyProtected = options.isKeyProtected || (() => false);
    const isQuestionBound = options.isQuestionBound || ((_key, name) => name === "respond_to_task");
    const hideProgress = options.hideProgress || isDisabled;
    const retryBlockedReason = options.retryBlockedReason || (() => "");
    const retryUnknownMessage = options.retryUnknownMessage || "Retry to check its outcome before continuing.";
    const retryKeyUnknownMessage = options.retryKeyUnknownMessage || "Retry to check its outcome before continuing.";
    const recoveredMessage = options.recoveredMessage || "The earlier request finished. Review the current state before continuing.";
    const bindingChangedMessage = options.bindingChangedMessage || "The context changed. Review it before continuing.";
    const theClimb = options.currentTarget || (() => null);
    const preStartBinding = options.bindingFor || (() => null);
    const samePreStartBinding = options.sameBinding || (() => true);
    const sameTarget = options.sameTarget || (() => false);
    const invalidatePreStartRetries = options.invalidateRetries || (() => {});
    const questionBound = !!options.taskQuestion;
    const taskQuestion = options.taskQuestion;
    const getTask = options.getTask;
    const questionChanged = options.questionChanged || (() => {});
    const answerLock = options.answerLock || ((key) => key);
    const randomId = options.randomId || ((prefix) => {
      const bytes = new Uint8Array(16); document.defaultView.crypto.getRandomValues(bytes);
      return prefix + "-" + Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    });
    const textFields = options.textFields || {};
    const paramsBudget = options.paramsBudget === undefined ? SPACE_ACTION_PARAMS_BUDGET : options.paramsBudget;
    let trackWatches = [];
    function watchTracked() {
      trackWatches.forEach((watch) => watch.dispose());
      trackWatches = [];
      for (let i = 0; i < tracked.length; i += 20) {
        trackWatches.push(client.agent.watch((s) => mergeActions(s.items), { actionIds: tracked.slice(i, i + 20), intervalMs: 2500 }));
      }
    }
    function stableParams(value) {
      if (Array.isArray(value)) return value.map(stableParams);
      if (!value || typeof value !== "object") return value;
      return Object.fromEntries(Object.keys(value).sort().map((key) => [key, stableParams(value[key])]));
    }
    function reconcileUnresolved(items) {
      let changed = false;
      for (const [key, request] of unresolvedRequests) {
        if (!sameTarget(request.binding)) continue;
        const match = (items || []).some((item) => {
          const at = Date.parse(item.requestedAt || item.requested_at || "");
          const itemParams = item.params || {};
          // New requests have a unique ID; legacy requests require a post-send timestamp.
          const sameId = request.requestId ? itemParams.request_id === request.requestId : !itemParams.request_id && isFinite(at) && at >= request.startedAt;
          return ["done", "failed", "cancelled", "finished_unreported", "interrupted"].includes(item.status)
            && item.action === request.name && sameId && !request.seen.has(item.id)
            && JSON.stringify(stableParams(itemParams)) === request.params;
        });
        if (!match) continue;
        unresolved.delete(key); unresolvedTargets.delete(key); unresolvedRequests.delete(key);
        errs.set(key, { message: recoveredMessage });
        changed = true;
      }
      return changed;
    }
    function mergeActions(items) {
      let changed = false, finished = false;
      for (const it of items || []) {
        const prev = actions.get(it.id);
        // A slower watch can return an older open state after another saw completion.
        if (prev && !OPEN.includes(prev.status) && OPEN.includes(it.status)) continue;
        if (!prev || prev.status !== it.status || prev.summary !== it.summary) changed = true;
        actions.set(it.id, it);
        const index = tracked.indexOf(it.id);
        if (index !== -1 && !OPEN.includes(it.status)) { tracked.splice(index, 1); finished = true; }
      }
      // Retain recent terminal states for status messages, but never discard an open action.
      const terminal = [...actions.values()].filter((action) => !OPEN.includes(action.status));
      for (const old of terminal.slice(0, Math.max(0, terminal.length - 30))) {
        actions.delete(old.id);
        const index = recent.indexOf(old.id);
        if (index !== -1) recent.splice(index, 1);
      }
      if (finished) watchTracked();
      if (reconcileUnresolved(items)) changed = true;
      if (changed) scheduleRender();
    }
    try { client.agent.watch((s) => mergeActions(s.items), { intervalMs: 4000 }); } catch (_) {}
    function track(id) {
      if (!tracked.includes(id)) tracked.push(id);
      const index = recent.indexOf(id);
      if (index !== -1) recent.splice(index, 1);
      recent.push(id);
      watchTracked();
    }
    function openAction(name) {
      if (hideProgress()) return null;
      for (const a of actions.values()) if (a.action === name && OPEN.includes(a.status)) return a;
      return null;
    }
    function lastTracked(...names) {
      if (hideProgress()) return null;
      for (let i = recent.length - 1; i >= 0; i--) {
        const a = actions.get(recent[i]);
        if (a && names.includes(a.action)) return a;
      }
      return null;
    }

    async function act(key, name, params, idem, onAccepted, retrying, question, originalBinding) {
      const preStart = isProtected(key);
      const keyProtected = isKeyProtected(key, name);
      const answer = keyProtected && questionBound && isQuestionBound(key, name);
      const pending = preStart ? unresolved : keyProtected ? unresolvedAnswers : null;
      const lock = answer ? answerLock(key, question) : key;
      if (isDisabled() || busy.has(lock) || (preStart && busy.has(blockedKey))) return null;
      if (preStart && unresolved.size && !(retrying && unresolved.has(key))) return null;
      if (keyProtected) {
        const doc = answer && getTask(params.task_id);
        if (answer && (!doc || taskQuestion(doc.value) !== question)) { questionChanged(params.task_id, question); return null; }
        const prior = unresolvedAnswers.get(key);
        if ((answer ? prior && prior.question === question : unresolvedAnswers.has(key)) && !retrying) return null;
      }
      if (preStart && retrying && retryBlockedReason(key, originalBinding)) { scheduleRender(); return null; }
      if (preStart && originalBinding && !samePreStartBinding(key, originalBinding, theClimb())) {
        errs.set(key, { message: bindingChangedMessage });
        scheduleRender(); return null;
      }
      const binding = preStart ? originalBinding || preStartBinding(key, theClimb()) : null;
      const targetId = binding && binding.targetId;
      if (preStart && !retrying) params = Object.assign({}, params, { request_id: randomId("request") });
      const over = actionPayloadOver(params, textFields[name], paramsBudget);
      if (over) {
        const { count, unit } = over;
        errs.set(key, { question, binding, message: "This is too long to send (" + count + " " + unit + (count === 1 ? "" : "s") + " over). Shorten it and try again." });
        scheduleRender(); return null;
      }
      const attempt = preStart ? unresolvedRequests.get(key) || { name, params: JSON.stringify(stableParams(params)), requestId: params.request_id || null, startedAt: Date.now(), seen: new Set(actions.keys()), binding } : null;
      busy.add(lock); errs.delete(key); scheduleRender();
      let receipt;
      try {
        receipt = await client.agent.request(name, params, idem ? { idempotencyKey: idem } : undefined);
        actions.set(receipt.actionId, { id: receipt.actionId, status: "pending", action: name, params, summary: null, sessionIds: [] });
        track(receipt.actionId);
        if (pending && (!answer || pending.get(key)?.question === question)) pending.delete(key);
        if (preStart) { unresolvedTargets.delete(key); unresolvedRequests.delete(key); }
      } catch (error) {
        const current = answer && getTask(params.task_id);
        if (answer && (!current || taskQuestion(current.value) !== question)) { questionChanged(params.task_id, question); return null; }
        // These failures reject before accepting this request; transport and unknown failures may not.
        const definite = definitelyRejected(error);
        const prior = pending && pending.get(key);
        const same = prior && (!answer || prior.question === question);
        const uncertain = pending && (same || !definite);
        const operationId = same ? (answer ? prior.operationId : prior) : (error && error.operationId) || idem;
        if (uncertain) {
          pending.set(key, answer ? { taskId: params.task_id, question, operationId: operationId || null } : operationId || null);
          if (preStart && !unresolvedTargets.has(key)) unresolvedTargets.set(key, targetId);
          if (preStart && !unresolvedRequests.has(key)) unresolvedRequests.set(key, attempt);
        }
        const message = uncertain ? "The request may have been accepted. " + (operationId ? (preStart ? retryUnknownMessage : retryKeyUnknownMessage) : "Its outcome cannot be verified here; check action progress before leaving.") : isGate(error) ? msg(error) : "Could not send the request: " + msg(error);
        errs.set(key, { question, binding, gate: isGate(error), message, retry: !uncertain || operationId ? () => act(key, name, params, operationId, onAccepted, true, question, binding) : null });
        if (preStart) {
          invalidatePreStartRetries();
          if (reconcileUnresolved([...actions.values()])) scheduleRender();
        }
        return null;
      } finally { busy.delete(lock); scheduleRender(); }
      if (onAccepted && (!preStart || samePreStartBinding(key, binding, theClimb()))) await onAccepted();
      return receipt;
    }
    return { act, track, watchTracked, mergeActions, openAction, lastTracked, reconcileUnresolved };
  }
  function confirmInline(h, clearConfirmation, scheduleRender, prompt, yesLabel, onYes, disabled) {
    return h("span", { class: "confirm" }, prompt,
      h("button", { type: "button", class: "small danger", disabled, onclick: () => { clearConfirmation(); onYes(); } }, yesLabel),
      h("button", { type: "button", class: "small", onclick: () => { clearConfirmation(); scheduleRender(); } }, "Cancel"));
  }
  // Count compact JSON bytes, including the rest of the record, against the caller's budget.
  function jsonBytes(value) { return unescape(encodeURIComponent(JSON.stringify(value))).length; }
  // maxItems and maxBytes must be positive; entry.text is shortened in place.
  function fitTextToBytes(value, holder, field, maxBytes, noRoomMessage) {
    if (jsonBytes(value) <= maxBytes) return;
    const chars = Array.from(holder[field] || "");
    let low = 0, high = chars.length;
    while (low < high) {
      const middle = Math.ceil((low + high) / 2);
      holder[field] = chars.slice(0, middle).join("");
      if (jsonBytes(value) <= maxBytes) low = middle; else high = middle - 1;
    }
    holder[field] = chars.slice(0, low).join("");
    if (jsonBytes(value) > maxBytes) throw new Error(noRoomMessage);
  }
  function fitTextList(value, field, entry, maxItems, maxBytes, noRoomMessage) {
    value[field] = (value[field] || []).concat([entry]).slice(-maxItems);
    while (value[field].length > 1 && jsonBytes(value) > maxBytes) value[field].shift();
    if (jsonBytes(value) > maxBytes) {
      const chars = Array.from(entry.text);
      let low = 0, high = chars.length;
      while (low < high) {
        const middle = Math.ceil((low + high) / 2);
        entry.text = chars.slice(0, middle).join("");
        if (jsonBytes(value) <= maxBytes) low = middle; else high = middle - 1;
      }
      entry.text = chars.slice(0, low).join("");
      if (!entry.text || jsonBytes(value) > maxBytes) throw new Error(noRoomMessage);
    }
  }
`;

/**
 * Opt-in cards and draft-safe note saving. Cards use the caller's DOM, state,
 * task accessors and CSS classes; isAnswerLocked checks each request key and question.
 * questionOf, lockFor and answerOf customize question-bound task state.
 * saveTextEntry clears only the saved draft.
 */
export const SPACE_TASK_HELPERS = `
  // Clear a draft only if its save succeeds and the viewer has not edited it meanwhile.
  async function saveTextEntry({ text, draftId, drafts, canWrite, run, key, errorPrefix, save }) {
    if (!canWrite || !text) {
      if (draftId && (drafts[draftId] || "").trim() === text) drafts[draftId] = "";
      return true;
    }
    return run(key, async () => {
      await save();
      if (draftId && (drafts[draftId] || "").trim() === text) drafts[draftId] = "";
    }, errorPrefix);
  }

  function conversationCard(h, open, scheduleRender, rel, id, entries, afterGrid) {
    const fb = entries || [];
    if (!fb.length) return null;
    const key = "conversation/" + id;
    const expanded = !!open[key];
    return h("section", { class: "card", "aria-label": "Conversation", style: afterGrid ? "margin-top:14px" : "" },
      h("h3", {}, "Conversation"),
      (expanded ? fb : fb.slice(-3)).map((f) => h("div", { class: "item small-text" },
        h("span", { class: "muted" }, (f.kind === "agent" ? "Agent" : f.by || "You") + (f.at ? " · " + rel(f.at) : "") + (f.kind === "go" ? " · said go" : "") + ": "), f.text)),
      fb.length > 3 ? h("button", { type: "button", class: "small", "aria-expanded": expanded ? "true" : "false", onclick: () => { open[key] = !expanded; scheduleRender(); } }, expanded ? "Show fewer" : "Show all (" + fb.length + ")") : null);
  }

  // The caller supplies its DOM renderer, task state, styling classes and data access.
  function createTaskCards(options) {
    const { h, ui, busy, drafts, field, respondTask, refAttrs, badge, TASK, NEEDS, md, errLine,
      getTasks, getRelated, sentAnswers, waiting, rel, openSessionBtn, detailsBox } = options;
    const isAnswerLocked = options.isAnswerLocked || (() => false);
    const questionOf = options.questionOf || ((task) => {
      const v = task.value;
      return JSON.stringify([v.status, v.title || "", v.kind || "", v.ask || "", v.detail || "", v.options || [], v.asked_at || ""]);
    });
    const answerOf = options.answerOf || ((task) => {
      const sent = sentAnswers.get(task.id);
      return sent && sent.question === questionOf(task) ? sent.response : null;
    });
    const lockFor = options.lockFor || ((key, question) => key + ":" + question);
    function needsPanel(items) {
      return h("section", { class: "card attn attn-target", "aria-label": "Waiting on you" },
        h("h3", {}, "⚑ Waiting on you (" + items.length + ")"),
        h("p", { class: "sub small-text" }, "These are blocked until you answer. Approve, reject or reply here; the agent picks it up from there."),
        items.map(needsTask));
    }
    function needsTask(t) {
      const v = t.value;
      const key = "resp:" + t.id;
      const question = questionOf(t);
      const sending = busy.has(lockFor(key + ":save", question)) || busy.has(lockFor(key + ":a", question));
      const locked = sending || isAnswerLocked(key + ":a", question);
      const draftId = "resp-" + t.id;
      const draftKey = lockFor(draftId, question);
      const respond = (decision, text) => respondTask(t, decision, text);
      const controls = [];
      if (v.status === "needs_approval") {
        controls.push(field(draftId, { draftKey, multiline: true, placeholder: "Optional note for the agent", rows: 2, disabled: locked, "data-omnigent-requires": "action" }));
        controls.push(h("div", { class: "row", style: "margin-top:6px" },
          h("button", { type: "button", id: "approve-" + t.id, class: "primary", disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("approve", drafts[draftKey] || "") }, sending ? "Sending…" : "Approve"),
          h("button", { type: "button", disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("reject", drafts[draftKey] || "") }, "Reject")));
      } else {
        if ((v.options || []).length) controls.push(h("div", { class: "row", style: "margin-bottom:6px" },
          v.options.slice(0, 8).map((o, i) => h("button", { type: "button", id: "opt-" + t.id + "-" + i, disabled: locked, "data-omnigent-requires": "action", onclick: () => respond("answer", o) }, o))));
        controls.push(field(draftId, { draftKey, multiline: true, placeholder: v.status === "blocked" ? "Tell the agent how to unblock this" : (v.options || []).length ? "…or write your own answer" : "Your answer", rows: 2, disabled: locked, "data-omnigent-requires": "action" }));
        controls.push(h("div", { class: "row", style: "margin-top:6px" },
          h("button", { type: "button", class: "primary", disabled: locked, "data-omnigent-requires": "action", onclick: () => { const txt = (drafts[draftKey] || "").trim(); if (txt) respond("answer", txt); } }, sending ? "Sending…" : "Send answer")));
      }
      const flashing = ui.flash && ui.flash.id === t.id && ui.flash.until > Date.now();
      const hasAsk = typeof v.ask === "string" && !!v.ask.trim();
      return h("div", Object.assign({ class: "needs-item" + (flashing ? " flash" : ""), id: "needs-" + t.id }, refAttrs(t, v.title)),
        h("div", { class: "row" }, badge(TASK[v.status][0], "warn"), h("span", { class: "t" }, v.title)),
        hasAsk ? md(v.ask) : v.status === "blocked" && v.detail ? md(v.detail) : null,
        v.detail && (hasAsk || v.status !== "blocked") ? h("details", {}, h("summary", {}, "Details"), md(v.detail, "small-text")) : null,
        h("div", { style: "margin-top:6px" }, controls),
        errLine(key), errLine(key + ":a"));
    }
    // From a waiting task in the task list to its options in "Waiting on you".
    function goToAnswer(t) {
      ui.flash = { id: t.id, until: Date.now() + 2500 };
      const item = document.getElementById("needs-" + t.id);
      if (!item) return;
      item.classList.remove("flash");
      void item.offsetWidth; // restarts the highlight
      item.classList.add("flash");
      // Scrolls only this document, centering the options below the sticky top bar.
      const box = item.getBoundingClientRect();
      const top = (window.scrollY || 0) + box.top - Math.max(0, ((window.innerHeight || 0) - box.height) / 2);
      if (typeof window.scrollTo === "function") window.scrollTo(0, Math.max(0, Math.round(top)));
      const v = t.value;
      const first = document.getElementById(v.status === "needs_approval" ? "approve-" + t.id : (v.options || []).length ? "opt-" + t.id + "-0" : "resp-" + t.id);
      if (first && !first.disabled) first.focus({ preventScroll: true });
    }
    function tasksCard(c) {
      const list = getTasks(c);
      const pri = { needs_approval: 0, needs_input: 0, blocked: 1, running: 2, failed: 3, todo: 4, done: 5, skipped: 6 };
      const p = (t) => (pri[t.value.status] === undefined ? 9 : pri[t.value.status]);
      list.sort((a, b) => p(a) - p(b) || (a.value.order || 0) - (b.value.order || 0) || (b.updatedAt || "").localeCompare(a.updatedAt || ""));
      const activeList = list.filter((t) => !["done", "skipped"].includes(t.value.status));
      const finished = list.filter((t) => ["done", "skipped"].includes(t.value.status));
      const counts = {};
      for (const t of list) {
        const status = NEEDS.includes(t.value.status) && (t.value.response || answerOf(t)) ? "answered" : t.value.status;
        counts[status] = (counts[status] || 0) + 1;
      }
      const row = (t) => {
        const v = t.value, sx = TASK[v.status] || [v.status, ""];
        const hy = getRelated(t);
        const answered = NEEDS.includes(v.status) && (v.response || answerOf(t));
        const waits = waiting(t);
        return h("div", Object.assign({ class: "item" }, refAttrs(t, v.title)),
          h("div", { class: "row" }, waits
            ? h("button", { type: "button", class: "badge warn badge-button", title: "Go to its options in Waiting on you", onclick: () => goToAnswer(t) }, h("span", { class: "dot" }), sx[0] + " ↑")
            : badge(answered ? "Answered" : sx[0], answered ? "accent" : sx[1]), v.status === "running" ? h("span", { class: "spinner", "aria-hidden": "true" }) : null,
            h("span", { class: "t" }, v.title), h("span", { class: "muted small-text", style: "margin-left:auto" }, rel(v.updated_at || t.updatedAt))),
          hy ? h("div", { class: "muted small-text" }, "For: " + hy.value.title) : null,
          v.result ? h("div", { class: "sub small-text" }, v.result) : (v.detail && !NEEDS.includes(v.status) ? h("div", { class: "sub small-text" }, v.detail) : null),
          answered ? h("div", { class: "small-text sub" }, "You " + (answered.decision === "approve" ? "approved" : answered.decision === "reject" ? "rejected" : "answered") + (answered.text ? ": " + answered.text : "") + ". Waiting for the agent to continue.") : null,
          errLine("resp:" + t.id),
          waits
            ? h("div", { class: "row", style: "margin-top:6px" },
              h("button", { type: "button", class: "primary small", onclick: () => goToAnswer(t) }, v.status === "needs_approval" ? "Review and approve" : v.status === "blocked" ? "Unblock" : "Answer"),
              openSessionBtn(v.session_id))
            : v.session_id ? h("div", { style: "margin-top:4px" }, openSessionBtn(v.session_id)) : null);
      };
      const summary = Object.entries(counts).map(([k, n]) => n + " " + ((TASK[k] || [k])[0]).toLowerCase()).join(" · ");
      return h("div", { class: "card" },
        h("h3", {}, "Tasks"),
        h("p", { class: "muted small-text" }, summary || "No tasks yet."),
        activeList.map(row),
        finished.length ? detailsBox("finished", "Finished (" + finished.length + ")", finished.map(row), "") : null);
    }

    return { needsPanel, needsTask, goToAnswer, tasksCard };
  }
`;

/** Additional waiting states shown by a template alongside waiting tasks. */
export interface WaitingOnPersonGuideOptions {
  /** Additional clause beginning with punctuation, inserted after the panel mention. */
  additionalWaitingClause?: string;
  /** Optional template-specific question recheck before the response is written. */
  afterQuestionCheck?: string;
  /** Optional instructions for answering before the coordinator starts. */
  preStartAnswer?: string;
  /** Optional qualifier before the legacy-answer rule. */
  legacyAnswerQualifier?: string;
}

/** Template-specific work and record names for the shared parallel-work rules. */
export interface ParallelWorkGuideOptions {
  /** Noun for the coordinating session. */
  coordinator: string;
  /** Formatted names of the records the coordinator alone writes. */
  sharedRecords: string;
  /** Optional sentence introducing the workers, before the shared-writer rule. */
  workerIntro?: string;
  /** Optional clause, including its leading punctuation, after the shared-writer rule. */
  coordinationNote?: string;
  /** Optional template-specific bullet text, without the leading dash. */
  additionalBullets?: readonly string[];
  /** Set false only when the direct-child limitation is explained elsewhere. */
  explainDirectChildren?: boolean;
}

/** Names, lifecycle conditions, and optional stale signs for an hourly check. */
export interface StallCheckGuideOptions {
  /** Display name used in the timer note. */
  templateName: string;
  /** Noun for the child coordinating session. */
  coordinator: string;
  /** Singular noun identifying a unit of work. */
  workUnit: string;
  /** Phrase after the work noun describing when to create the timer. */
  startCondition: string;
  /** Phrase after the work noun describing when to cancel the timer. */
  stopCondition: string;
  /** Optional template-specific stale signs, before the common checks. */
  staleSigns?: string;
}

export function waitingOnPersonGuide(options: WaitingOnPersonGuideOptions = {}): string[] {
  return [
    "## Waiting on the person",
    "",
    'A task with status `needs_approval`, `needs_input`, or `blocked` and no `response` shows in "Waiting on you"' +
      (options.additionalWaitingClause || "") +
      '. Fill `ask` with the action, question or blocker. Give `needs_input` and `blocked` up to 8 `options`; free text is also allowed. Set `asked_at` to a new ISO 8601 UTC timestamp for each new question, changing its status, title, kind, ask, detail or options, or removing `response` to ask again. For question identity, compute SHA-256 lowercase hex of UTF-8 `JSON.stringify([status, title || "", kind || "", ask || "", detail || "", options || [], asked_at || ""])` (compact JSON, unescaped Unicode). Reject if only one `asked_at` is present, both timestamps differ, a supplied `question` digest differs, or both timestamps are absent and the digest is absent or differs. ' +
      (options.afterQuestionCheck || "") +
      "The page requests `respond_to_task` with a unique `answer_id`, then conditionally writes `response` (`{decision: approve|reject|answer, text, answer_id, at, by}`). Before acting, read the task; if it waits without a response, write it via sys_space_records with `if_version` (SDK `ifVersion`), re-reading on conflict. Act only when nonempty `response.answer_id` equals `params.answer_id`, or " +
      (options.legacyAnswerQualifier || "when") +
      " a legacy response has no `answer_id` and decision and text match. If another answer won, do not act. " +
      (options.preStartAnswer || "") +
      "`approve` continues, `reject` skips with a reason, and `answer` unblocks. A repeat after the task moved on is a no-op. To ask again, remove `response` first, or create a new task.",
    "",
  ];
}

export function workingInParallelGuide(options: ParallelWorkGuideOptions): string[] {
  return [
    "## Working in parallel",
    "",
    "Parallelize whenever the work splits into independent pieces, with the subagents or nested agents your harness offers, or child sessions (`sys_session_create`):",
    "",
    "- " +
      (options.workerIntro ? options.workerIntro + " " : "") +
      "Workers update their own tasks; one session, the " +
      options.coordinator +
      ", writes " +
      options.sharedRecords +
      (options.coordinationNote || "") +
      ".",
    ...(options.additionalBullets || []).map((bullet) => "- " + bullet),
    "- The approval rules still apply: a worker that needs approval asks through its own `needs_approval` task. The " +
      options.coordinator +
      " receives the task ID and answer from the space session and relays them with sys_session_send to the worker that owns the task; include `asked_at` and `answer_id` and recheck the question and authoritative response before acting. It continues the work itself if the worker has ended." +
      (options.explainDirectChildren === false
        ? ""
        : " sys_session_send only reaches direct children."),
    "",
  ];
}

export function checkingForStallsGuide(options: StallCheckGuideOptions): string[] {
  const coordinator = options.coordinator;
  const work = options.workUnit;
  return [
    "## Checking for stalls",
    "",
    "A copied " +
      work +
      "'s source timer is not this session's: clear its ID without cancelling it. Only the owning space session may run, cancel, or restart its hourly stall check with sys_timer_set. Its timers are saved on the server and wake it after its runner stops; a child session's timer is kept only in that runner, so the " +
      coordinator +
      " session must not own it.",
    "",
    "- When the " +
      work +
      " " +
      options.startCondition +
      ", cancel the timer in `stall_timer_id` if there is one (sys_timer_cancel), then call sys_timer_set with `seconds` 3600, `repeat` true and a note naming this " +
      options.templateName +
      "'s stall check, and save the returned `timer_id` in `stall_timer_id`. Keep one timer per " +
      work +
      ".",
    "- If the result says `durable` is false, or sys_timer_set is not available, the check lasts only while this session's runner is up, or not at all: say so in `status_note`.",
    "- When the timer fires, check records against reality: " +
      (options.staleSigns ? options.staleSigns + ", " : "") +
      "an ended or idle " +
      coordinator +
      " without a result (sys_session_get_info, sys_session_get_history), and queued or running space actions. Ask the " +
      coordinator +
      " via sys_session_send to inspect workers and record missing results. If it ended, inspect accessible worker history or start a new " +
      coordinator +
      " to reconcile; record missing results. Only the owner may restart its ended child; a send refusal is not proof it ended. Create a `needs_input` task when recovery fails; if all is progressing, stay quiet.",
    "- When the " +
      work +
      " " +
      options.stopCondition +
      ", including when a firing finds it so, cancel the timer and clear `stall_timer_id`.",
    "",
  ];
}

/** Question identity, answer identity, and random operation IDs. */
export const SPACE_QUESTION_HELPERS = `
  function recordBinding(doc, revision) {
    return { targetId: doc ? doc.id : null, createdAt: doc ? doc.createdAt || null : null, revision: revision ?? null };
  }
  function sameRecordBinding(binding, doc, revision) {
    const current = recordBinding(doc, revision);
    return !!binding && !!doc && binding.targetId === current.targetId && binding.createdAt === current.createdAt && binding.revision === current.revision;
  }
  function taskQuestion(value) {
    return JSON.stringify([value.status, value.title || "", value.kind || "", value.ask || "", value.detail || "", value.options || [], value.asked_at || ""]);
  }
  function questionDigest(value) {
    const input = unescape(encodeURIComponent(value));
    const length = Math.ceil((input.length + 9) / 64) * 64;
    const bytes = new Uint8Array(length);
    for (let i = 0; i < input.length; i++) bytes[i] = input.charCodeAt(i);
    bytes[input.length] = 128;
    const bits = input.length * 8;
    for (let i = 0; i < 8; i++) bytes[length - 1 - i] = Math.floor(bits / Math.pow(256, i)) & 255;
    const k = [
      0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
    ];
    const state = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    const rotr = (x, n) => (x >>> n) | (x << (32 - n));
    for (let offset = 0; offset < length; offset += 64) {
      const words = new Uint32Array(64);
      for (let i = 0; i < 16; i++) { const at = offset + i * 4; words[i] = ((bytes[at] << 24) | (bytes[at + 1] << 16) | (bytes[at + 2] << 8) | bytes[at + 3]) >>> 0; }
      for (let i = 16; i < 64; i++) {
        const x = words[i - 15], y = words[i - 2];
        words[i] = (words[i - 16] + (rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3)) + words[i - 7] + (rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10))) >>> 0;
      }
      let [a,b,c,d,e,f,g,h] = state;
      for (let i = 0; i < 64; i++) {
        const t1 = (h + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + k[i] + words[i]) >>> 0;
        const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
        h = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      const next = [a,b,c,d,e,f,g,h];
      for (let i = 0; i < 8; i++) state[i] = (state[i] + next[i]) >>> 0;
    }
    return state.map((part) => part.toString(16).padStart(8, "0")).join("");
  }
  function answerLock(key, question) { return key + ":" + question; }
  function randomId(prefix) {
    const bytes = new Uint8Array(16);
    document.defaultView.crypto.getRandomValues(bytes);
    return prefix + "-" + Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  }
  // A caller's compare-and-replace loop supplies the current document on each attempt.
  function applyFirstAnswer(value, doc, question, response, options) {
    if (options.adopt(doc)) return null;
    if (options.questionOf(value) !== question) {
      options.questionChanged(doc);
      throw Object.assign(new Error("The question changed. Review it before answering."), { code: "QUESTION_CHANGED" });
    }
    value.response = Object.assign({}, response);
    value.updated_at = options.now();
    options.fit(value);
    return value;
  }
  function sameAnswer(existing, response) {
    return existing.answer_id ? existing.answer_id === response.answer_id : existing.decision === response.decision && (existing.text || "") === response.text;
  }
`;

/** Opt-in bounded metric-chart scales, ticks and reference lines. */
export const SPACE_CHART_HELPERS = `
  const isNum = (value) => typeof value === "number" && isFinite(value);
  function niceTicks(lo, hi, count) {
    const span = hi - lo;
    if (!isNum(lo) || !isNum(hi) || !isNum(span) || span <= 0) return [];
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s > 0 && span / s <= count);
    if (!isNum(step) || step <= 0 || lo + step === lo) return [lo, hi];
    const first = Math.ceil(lo / step);
    if (!Number.isSafeInteger(first)) return [lo, hi];
    const out = [];
    for (let i = 0; i <= count + 1; i++) {
      const tick = (first + i) * step;
      if (!isNum(tick) || tick > hi + step * 1e-9) break;
      if (tick >= lo && (out.length === 0 || tick > out[out.length - 1])) out.push(tick);
    }
    return out;
  }
  function metricChartBounds(values) {
    const largest = Math.max(...values.map((value) => Math.abs(value)));
    const scale = largest > 1e150 ? largest : 1;
    let lo = Math.min(...values.map((value) => value / scale)), hi = Math.max(...values.map((value) => value / scale));
    if (lo === hi) { const margin = Math.abs(lo) * 0.1 || 1; lo -= margin; hi += margin; }
    const pad = (hi - lo) * 0.08;
    if (isNum(lo - pad) && isNum(hi + pad)) { lo -= pad; hi += pad; }
    return { lo, hi, scale };
  }
  function metricChartReferences(values) {
    const refs = [];
    if (isNum(values.baseline)) refs.push({ v: values.baseline, label: "Baseline", dash: "4 3" });
    if (isNum(values.target)) refs.push({ v: values.target, label: "Target", dash: "1 3" });
    if (isNum(values.threshold)) refs.push({ v: values.threshold, label: "Threshold", dash: "1 3" });
    return refs;
  }
`;
