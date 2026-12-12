// Portable implementation of `window.omnigent`, injected as an inline script ahead of an
// uploaded app's HTML inside the sandboxed frame. The frame's CSP blocks network requests
// (`connect-src 'none'`) and it loads no external scripts, so the SDK travels as source
// text. It is plain ES2018 with no imports: bundler helpers or coverage counters would
// not exist inside the frame. `omnigentSdkTypes.ts` declares its public surface.
//
// Keep this source free of backticks, `${`, backslashes, and the sequence `</script`:
// it is embedded in a template literal and then in an HTML script element.

import { SPACE_THEME_TOKEN_NAMES } from "./spaceDesignKit";
import {
  SPACE_CONNECT_MESSAGE_TYPE,
  SPACE_HELLO_MESSAGE_TYPE,
  SPACE_LEAVING_MESSAGE_TYPE,
  SPACE_LIMITS,
  SPACE_METHOD_CAPABILITY,
  SPACE_MUTATING_METHODS,
  SPACE_PROJECT_ID_PATTERN,
  SPACE_PROTOCOL_VERSION,
  SPACE_REPORT_MESSAGE_TYPE,
} from "./spaceProtocol";

export const OMNIGENT_SDK_RUNTIME_SOURCE = `(function (config) {
  'use strict';
  // WebRTC opens connections the frame's CSP does not cover, so its constructors go before the
  // space's script runs. Best effort: a nested about:blank frame the space creates has its own.
  ['RTCPeerConnection', 'webkitRTCPeerConnection', 'mozRTCPeerConnection', 'RTCIceTransport'].forEach(function (name) {
    try {
      Object.defineProperty(window, name, { value: undefined, writable: false, configurable: false });
    } catch (error) {
      // A browser without it, or one that does not allow redefining it.
    }
  });
  var LIMITS = config.limits;
  var PROTOCOL = config.protocol;
  var METHOD_CAPABILITY = config.methodCapability;
  var MUTATING = config.mutatingMethods;
  var PROJECT_ID_PATTERN = new RegExp(config.projectIdPattern);
  var KEY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.:-]*$/;
  var RETRYABLE_CODES = ['UNAVAILABLE', 'DEADLINE_EXCEEDED', 'RESOURCE_EXHAUSTED'];
  var MAY_HAVE_APPLIED = ' The change may still have been applied; retry with the same idempotency key.';
  var TERMINAL_WATCH_CODES = ['PERMISSION_DENIED', 'UNSUPPORTED', 'REVISION_CHANGED', 'INVALID_ARGUMENT', 'UNAUTHENTICATED'];
  var trustedSources = [window.parent];
  if (window.parent && window.parent.parent && window.parent.parent !== window.parent) {
    trustedSources.push(window.parent.parent);
  }

  class OmnigentError extends Error {
    constructor(code, message, retryable, operationId) {
      super(message);
      Object.defineProperty(this, 'name', { value: 'OmnigentError' });
      this.code = code;
      this.retryable = Boolean(retryable);
      if (operationId) {
        this.operationId = operationId;
      }
    }
  }

  var port = null;
  var initContext = null;
  var connectWaiters = [];
  var clientPromise = null;
  var client = null;
  var disposed = false;
  var pending = new Map();
  // Whether the viewer's decision on letting the space see their sessions is open. Session calls
  // made meanwhile, and those already waiting, have no deadline until it is made.
  var consentHeld = false;
  var watches = new Set();
  // Viewer-wide action watches; a request queued from this page wakes each one.
  var actionWakers = new Set();
  // All action watches, including watches for specific IDs.
  var actionWatches = new Set();
  var startingRefresh = null;
  var deliveredActions = new Map();
  // When this page last queued an action; a viewer watch created soon after starts on the requested cadence.
  var lastActionSubmittedAt = null;
  function wakeActionWatches() {
    Array.from(actionWakers).forEach(function (wake) {
      wake();
    });
  }
  var requestCounter = 0;
  // Pages an earlier frame read, each used by at most one watch and dropped by any write.
  var seeds = [];

  function randomKey() {
    var bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    var out = '';
    for (var i = 0; i < bytes.length; i += 1) {
      out += (bytes[i] + 256).toString(16).slice(1);
    }
    return out;
  }

  function byteLength(value) {
    try {
      var json = JSON.stringify(value);
      return json === undefined ? -1 : new TextEncoder().encode(json).length;
    } catch (error) {
      return -1;
    }
  }

  function isJsonDocumentValue(value) {
    var remaining = LIMITS.maxJsonNodes;
    function visit(entry, depth) {
      remaining -= 1;
      if (remaining < 0 || depth > LIMITS.maxJsonDepth) return false;
      if (entry === null || typeof entry === 'string' || typeof entry === 'boolean') return true;
      if (typeof entry === 'number') {
        return Number.isFinite(entry) && (!Number.isInteger(entry) || Number.isSafeInteger(entry));
      }
      if (Array.isArray(entry)) {
        for (var i = 0; i < entry.length; i += 1) {
          if (!visit(entry[i], depth + 1)) return false;
        }
        return true;
      }
      if (typeof entry !== 'object') return false;
      var prototype = Object.getPrototypeOf(entry);
      if (prototype !== Object.prototype && prototype !== null) return false;
      var keys = Object.keys(entry);
      for (var j = 0; j < keys.length; j += 1) {
        if (!visit(entry[keys[j]], depth + 1)) return false;
      }
      return true;
    }
    try { return visit(value, 0); } catch (error) { return false; }
  }

  function clamp(value, fallback, min, max) {
    var number = typeof value === 'number' && isFinite(value) ? value : fallback;
    return Math.min(Math.max(number, min), max);
  }

  // A rejection made before anything is sent: the server never saw the call.
  function rejected(code, message, operationId) {
    var error = new OmnigentError(code, message, false, operationId);
    error.notSent = true;
    var promise = Promise.reject(error);
    promise.notSent = true;
    promise.notSentError = error;
    return promise;
  }

  // Values keep non-ASCII text (font family names) but no control characters, escapes, braces,
  // semicolons or angle brackets, and no url(), so a value cannot end its declaration or name a resource.
  function themeValueAllowed(value) {
    if (typeof value !== 'string' || value.length === 0 || value.length > 300) return false;
    for (var index = 0; index < value.length; index += 1) {
      var code = value.charCodeAt(index);
      if (code < 32 || code === 127 || code === 92 || ';{}<>'.indexOf(value.charAt(index)) !== -1) return false;
    }
    return value.toLowerCase().indexOf('url(') === -1;
  }

  // The token values sit in a stylesheet before the page's own styles, so a page's :root rule wins.
  // A live change also updates client.ui.colorScheme; the connect-time scheme is the host's own.
  function applyTheme(theme, changesScheme) {
    var scheme = theme.colorScheme === 'dark' ? 'dark' : 'light';
    var tokens = theme.tokens && typeof theme.tokens === 'object' ? theme.tokens : {};
    var declarations = '';
    config.themeTokens.forEach(function (name) {
      if (themeValueAllowed(tokens[name])) {
        declarations += name + ':' + tokens[name] + ';';
      }
    });
    if (changesScheme && initContext !== null) {
      initContext.colorScheme = scheme;
    }
    var style = typeof document !== 'undefined' && document.getElementById ? document.getElementById('omni-theme') : null;
    if (style) {
      style.textContent = ':root{' + declarations + '--omni-scheme:' + scheme + ';}';
    }
  }

  function onPortMessage(event) {
    var data = event.data;
    if (!data || typeof data !== 'object' || data.v !== PROTOCOL) {
      return;
    }
    if (data.kind === 'init' && initContext === null && data.context && typeof data.context === 'object') {
      initContext = data.context;
      // Off screen at connect: nothing polls until the page shows.
      hostHidden = data.context.hidden === true;
      applyVisibility();
      seeds = Array.isArray(data.context.cachedReads) ? data.context.cachedReads.slice() : [];
      if (data.context.theme) {
        applyTheme(data.context.theme, false);
      }
      startPermissionGuards(initContext);
      var waiters = connectWaiters;
      connectWaiters = [];
      waiters.forEach(function (waiter) {
        waiter();
      });
      return;
    }
    if (data.kind === 'event' && data.event === 'agent.starting' && typeof data.starting === 'boolean') {
      setAgentStarting(data.starting);
      return;
    }
    if (data.kind === 'event' && data.event === 'sessions.consent' && typeof data.pending === 'boolean') {
      holdSessionDeadlines(data.pending);
      return;
    }
    if (data.kind === 'event' && data.event === 'ui.theme' && data.theme && typeof data.theme === 'object') {
      applyTheme(data.theme, true);
      return;
    }
    if (data.kind === 'event' && data.event === 'ui.visibility' && typeof data.hidden === 'boolean') {
      setHostHidden(data.hidden);
      return;
    }
    if (data.kind === 'event' && data.event === 'space.push' && typeof data.live === 'boolean') {
      setPushLive(data.live);
      return;
    }
    if (data.kind === 'event' && data.event === 'space.snapshot' && data.collections && typeof data.collections === 'object') {
      deliverSnapshot(data.collections);
      return;
    }
    if (data.kind === 'event' && data.event === 'space.changes' && Array.isArray(data.changed)) {
      deliverChanges(data.changed, data.resync === true, false, data.entries && typeof data.entries === 'object' ? data.entries : null);
      return;
    }
    if (data.kind === 'event' && data.event === 'sessions.pendingInput' && Array.isArray(data.items)) {
      deliverPendingInput(data.items, data.answered);
      return;
    }
    if (data.kind === 'event' && data.event === 'sessions.pendingInputClosed' && typeof data.token === 'string') {
      settlePendingInputShown(data.token, data.answered === true);
      return;
    }
    if (data.kind === 'event' && data.event === 'sessions.pendingInputFocus' && typeof data.token === 'string') {
      restorePendingInputFocus(data.token);
      return;
    }
    if (data.kind !== 'response' || typeof data.id !== 'string') {
      return;
    }
    var entry = pending.get(data.id);
    if (!entry) {
      return;
    }
    entry.settle();
    if (data.ok === true) {
      entry.resolve(data.result);
    } else {
      var error = data.error && typeof data.error === 'object' ? data.error : {};
      var code = typeof error.code === 'string' ? error.code : 'INTERNAL';
      var message = typeof error.message === 'string' ? error.message : 'Request failed';
      if (entry.mutating && error.mayHaveApplied === true) message += MAY_HAVE_APPLIED;
      var retryable = !entry.mutating && RETRYABLE_CODES.indexOf(code) !== -1;
      var failure = new OmnigentError(code, message, retryable, entry.operationId);
      if (typeof error.requestId === 'string') {
        failure.requestId = error.requestId;
      }
      entry.reject(failure);
    }
  }

  function onWindowMessage(event) {
    if (port !== null || disposed || trustedSources.indexOf(event.source) === -1) {
      return;
    }
    var data = event.data;
    if (!data || data.type !== config.connectType || data.nonce !== config.nonce || data.frameId !== config.frameId) {
      return;
    }
    if (!event.ports || event.ports.length !== 1) {
      return;
    }
    window.removeEventListener('message', onWindowMessage);
    port = event.ports[0];
    port.onmessage = onPortMessage;
    startSelectionReports();
  }

  // Text the viewer selects, or an element they Alt+click, goes to Omnigent, which offers the
  // session's Reply and Ask in side chat for it. The nearest [data-omnigent-ref] names what was
  // selected (with [data-omnigent-label]); \`occurrence\` tells repeated text in it apart.
  var lastSelection = null;
  var selectionTimer = null;
  // Whether the current pointer gesture has already reported the selection it left behind.
  var reportedThisGesture = false;
  // A selection that is still changing (a drag, a handle, Shift+arrows) is reported once it pauses.
  var SELECTION_PAUSE_MS = 250;
  // Boundary points of the range Escape dismissed. The page reapplying that same range is not a change.
  var dismissedRange = null;
  // Boundary points of the selection last reported, which identify it.
  var lastBounds = null;
  function boundsOf(range) {
    return { startContainer: range.startContainer, startOffset: range.startOffset, endContainer: range.endContainer, endOffset: range.endOffset };
  }
  function sameBounds(first, second) {
    return first !== null && second !== null && first.startContainer === second.startContainer && first.startOffset === second.startOffset && first.endContainer === second.endContainer && first.endOffset === second.endOffset;
  }
  // Dismisses the actions for the selection in view, which stays dismissed until it really changes.
  function dismissSelection() {
    var selected = window.getSelection ? window.getSelection() : null;
    dismissedRange = selected && !selected.isCollapsed && selected.rangeCount > 0 ? boundsOf(selected.getRangeAt(0)) : null;
    sendSelection(null);
  }
  function selectionScope(node) {
    var element = node && node.nodeType === 1 ? node : node && node.parentElement;
    return element && element.closest ? element.closest('[data-omnigent-ref]') : null;
  }
  function rectOf(target) {
    var rect = target && target.getBoundingClientRect ? target.getBoundingClientRect() : null;
    return rect ? { x: rect.left, y: rect.top, width: rect.width, height: rect.height } : { x: 0, y: 0, width: 0, height: 0 };
  }
  function occurrenceIn(scope, range, text) {
    try {
      var before = document.createRange();
      before.setStart(scope || document.body, 0);
      before.setEnd(range.startContainer, range.startOffset);
      var preceding = before.toString();
      var count = 1;
      var index = preceding.indexOf(text);
      while (index !== -1) {
        count += 1;
        index = preceding.indexOf(text, index + text.length);
      }
      return count;
    } catch (error) {
      return 1;
    }
  }
  // Sends a selection unless it is the one already reported. Identity is the text and where it sits,
  // not its rectangle: the same range at new coordinates (after a scroll) is not a new selection.
  function sendSelection(selection, bounds) {
    var identity = selection === null ? 'null' : JSON.stringify([selection.text, selection.occurrence, selection.ref || null, selection.label || null]);
    var sameRange = bounds ? sameBounds(bounds, lastBounds) : true;
    if ((identity === lastSelection && sameRange) || port === null || disposed) {
      return;
    }
    lastSelection = identity;
    lastBounds = bounds || null;
    reportedThisGesture = true;
    call('ui.v1.selection', { selection: selection }, {}).then(null, function () {});
  }
  function describe(scope, text, rect, occurrence) {
    var selection = { text: text.slice(0, 4000), rect: rect, occurrence: occurrence };
    if (scope) {
      selection.ref = String(scope.getAttribute('data-omnigent-ref')).slice(0, 200);
      var label = scope.getAttribute('data-omnigent-label');
      if (label) selection.label = label.slice(0, 200);
    }
    return selection;
  }
  function reportSelection() {
    selectionTimer = null;
    var selected = window.getSelection ? window.getSelection() : null;
    var text = selected && !selected.isCollapsed && selected.rangeCount > 0 ? selected.toString().trim() : '';
    if (!text) {
      sendSelection(null);
      return;
    }
    var range = selected.getRangeAt(0);
    var node = range.commonAncestorContainer;
    var element = node && node.nodeType === 1 ? node : node && node.parentElement;
    if (element && element.closest && element.closest('input, textarea, [contenteditable="true"]')) {
      sendSelection(null);
      return;
    }
    // A range Escape dismissed stays dismissed, however the release that reports it arrives.
    var bounds = boundsOf(range);
    if (sameBounds(bounds, dismissedRange)) return;
    var scope = selectionScope(node);
    sendSelection(describe(scope, text, rectOf(range), occurrenceIn(scope, range, text)), bounds);
  }
  function scheduleSelectionReport(delay) {
    clearTimeout(selectionTimer);
    selectionTimer = setTimeout(reportSelection, delay);
  }
  // A pointer release reports a selection that is still waiting for its pause. With nothing pending
  // it sends nothing, so the release does not repeat what selectionchange already reported.
  function flushSelectionReport() {
    if (selectionTimer !== null) scheduleSelectionReport(0);
  }
  function startSelectionReports() {
    if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') {
      return;
    }
    // A new mouse selection is reported even when it matches the last one, so the host shows its
    // buttons again after it dismissed them; a gesture that already reported its selection does not
    // repeat it, and "nothing selected" is not repeated either.
    function beginPointerGesture() {
      reportedThisGesture = false;
      dismissedRange = null;
    }
    function forgetSelection() {
      if (!reportedThisGesture && lastSelection !== 'null') lastSelection = null;
    }
    document.addEventListener('pointerdown', beginPointerGesture, true);
    // Escape dismisses the actions for the current selection; scrolling does not.
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        clearTimeout(selectionTimer);
        selectionTimer = null;
        dismissSelection();
      }
    });
    document.addEventListener('mouseup', function () {
      forgetSelection();
      scheduleSelectionReport(0);
    });
    document.addEventListener('pointerup', flushSelectionReport);
    document.addEventListener('touchend', flushSelectionReport);
    // A keyboard selection (Ctrl+A, Shift+arrows) reaches here through selectionchange, which fires
    // without any key release. A Shift release only reports a change still waiting for its pause.
    document.addEventListener('keyup', function (event) {
      if (event.shiftKey || event.key === 'Shift') {
        flushSelectionReport();
      }
    });
    document.addEventListener('selectionchange', function () {
      var selected = window.getSelection ? window.getSelection() : null;
      if (!selected || selected.isCollapsed) {
        dismissedRange = null;
        scheduleSelectionReport(100);
        return;
      }
      var current = selected.rangeCount > 0 ? boundsOf(selected.getRangeAt(0)) : null;
      if (sameBounds(current, dismissedRange)) return;
      dismissedRange = null;
      scheduleSelectionReport(SELECTION_PAUSE_MS);
    });
    document.addEventListener(
      'click',
      function (event) {
        if (!event.altKey || !event.target || !event.target.closest) return;
        var target = event.target.closest('[data-omnigent-ref]') || event.target;
        var text = (target.getAttribute('data-omnigent-label') || target.innerText || target.textContent || '').trim();
        if (!text) return;
        event.preventDefault();
        event.stopPropagation();
        var scope = target.hasAttribute('data-omnigent-ref') ? target : selectionScope(target);
        sendSelection(describe(scope, text, rectOf(target), 1));
      },
      true
    );
  }

  // Omnigent keeps a page it took off screen running, to show it again at once. Its polls wait
  // meanwhile, so a page nobody sees asks the server nothing, and all run once it shows again.
  // Hidden: off screen to the host, or a hidden document. Nothing polls while hidden.
  var hostHidden = false;
  var shownWaiters = [];
  function pageHidden() {
    return hostHidden || (typeof document !== 'undefined' && document.visibilityState === 'hidden');
  }
  var pageWasHidden = pageHidden();
  function setHostHidden(hidden) {
    hostHidden = hidden;
    applyVisibility();
  }
  function applyVisibility() {
    var hidden = pageHidden();
    if (hidden === pageWasHidden) {
      return;
    }
    pageWasHidden = hidden;
    if (hidden) {
      clearTimeout(changeFeed.timer);
      changeFeed.timer = null;
      feedWatchers.forEach(function (record) {
        record.hide();
      });
      actionWatches.forEach(function (watch) {
        watch.hide();
      });
      return;
    }
    // Shown: polls held while it was off screen go out, then the change feed answers at once, and
    // each watch reads now if it cannot trust its last read (see record.shown).
    var waiters = shownWaiters;
    shownWaiters = [];
    waiters.forEach(function (waiter) {
      waiter();
    });
    checkChanges();
    feedWatchers.forEach(function (record) {
      record.shown();
    });
    watches.forEach(function (handle) {
      if (typeof handle.resume === 'function') {
        handle.resume();
      }
    });
  }
  if (typeof document !== 'undefined' && document.addEventListener) {
    document.addEventListener('visibilitychange', applyVisibility);
  }
  // A poll's call: sent now, or once the page shows again. One sent as the page left the screen
  // is turned away by Omnigent, which is no failure: it is asked again once the page shows.
  // onSend runs each time the read is actually sent, which a read held while the page is hidden does later.
  function pollCall(method, params, options, watchRead, onSend) {
    if (!pageHidden()) {
      if (onSend) {
        onSend();
      }
      return call(method, params, options, undefined, watchRead).then(null, function (error) {
        if (pageHidden() && error && error.code === 'UNAVAILABLE') {
          return pollCall(method, params, options, watchRead, onSend);
        }
        throw error;
      });
    }
    var signal = options && options.signal;
    return new Promise(function (resolve, reject) {
      // A poll cancelled while it waits (its watch was disposed) stops waiting then, rather
      // than being kept until the page shows.
      function cancelled() {
        var at = shownWaiters.indexOf(shown);
        if (at !== -1) {
          shownWaiters.splice(at, 1);
        }
        reject(new OmnigentError('CANCELLED', 'The call was cancelled', false));
      }
      function shown() {
        if (signal) {
          signal.removeEventListener('abort', cancelled);
        }
        resolve();
      }
      if (signal && signal.aborted) {
        cancelled();
        return;
      }
      shownWaiters.push(shown);
      if (signal) {
        signal.addEventListener('abort', cancelled);
      }
    }).then(function () {
      return pollCall(method, params, options, watchRead, onSend);
    });
  }

  function call(method, params, options, operationId, watchRead) {
    options = options || {};
    if (MUTATING.indexOf(method) !== -1) {
      seeds = [];
    }
    if (disposed) {
      return rejected('DISPOSED', 'The Omnigent client was disposed', operationId);
    }
    if (port === null || initContext === null) {
      return rejected('UNAVAILABLE', 'The Omnigent host is not connected', operationId);
    }
    var capability = METHOD_CAPABILITY[method];
    if (capability === undefined || (capability !== null && initContext.capabilities.indexOf(capability) === -1)) {
      return rejected('UNSUPPORTED', 'This app revision does not have the ' + capability + ' capability', operationId);
    }
    if (options.signal && options.signal.aborted) {
      return rejected('CANCELLED', 'The call was cancelled', operationId);
    }
    if (method === 'agent.v1.request' && agentStarting) {
      return rejected('UNAVAILABLE', 'Your space session is starting. Try again once it has.', operationId);
    }
    if (pending.size >= LIMITS.maxInFlightRequests) {
      return rejected('RESOURCE_EXHAUSTED', 'Too many calls in flight', operationId);
    }
    if ((method === 'data.v1.create' || method === 'data.v1.replace') && !isJsonDocumentValue(params.value)) {
      return rejected('INVALID_ARGUMENT', 'Document value must be finite, bounded JSON without implicit conversions', operationId);
    }
    requestCounter += 1;
    var id = 'r' + requestCounter + '_' + randomKey().slice(0, 8);
    var deadlineMs = clamp(options.timeoutMs, LIMITS.defaultDeadlineMs, LIMITS.minDeadlineMs, LIMITS.maxDeadlineMs);
    var message = { v: PROTOCOL, kind: 'request', id: id, method: method, params: params, deadlineMs: deadlineMs };
    if (watchRead === true) {
      // Tells the host this read belongs to a watch, whose result it may keep for a later frame.
      message.watch = true;
    }
    var size = byteLength(message);
    if (size < 0) {
      return rejected('INVALID_ARGUMENT', 'The request is not JSON-serializable', operationId);
    }
    // Send what was measured: JSON drops undefined properties (an omitted optional argument),
    // which a structured clone would keep and the host refuses.
    message = JSON.parse(JSON.stringify(message));
    if (size > LIMITS.maxMessageBytes) {
      return rejected('INVALID_ARGUMENT', 'The request exceeds ' + LIMITS.maxMessageBytes + ' bytes', operationId);
    }
    var mutating = MUTATING.indexOf(method) !== -1;
    return new Promise(function (resolve, reject) {
      var timer = null;
      var onAbort = null;
      var sessionCall = method.indexOf('sessions.v1.') === 0 || method.indexOf('tickets.v1.') === 0;
      var entry = {
        method: method,
        sessionCall: sessionCall,
        mutating: mutating,
        operationId: operationId,
        resolve: resolve,
        reject: reject,
        settle: function () {
          pending.delete(id);
          clearTimeout(timer);
          timer = null;
          if (onAbort && options.signal) {
            options.signal.removeEventListener('abort', onAbort);
          }
        },
        hold: function () {
          clearTimeout(timer);
          timer = null;
        },
        release: function () {
          if (timer === null && pending.has(id)) arm();
        },
      };
      function abandon(code, text) {
        entry.settle();
        if (port !== null) {
          try { port.postMessage({ v: PROTOCOL, kind: 'cancel', id: id }); } catch (error) {
            // Cancellation is best-effort; a failed notice must not prevent local settlement.
          }
        }
        var outcome = mutating ? MAY_HAVE_APPLIED : '';
        reject(new OmnigentError(code, text + outcome, !mutating && code === 'DEADLINE_EXCEEDED', operationId));
      }
      function arm() {
        timer = setTimeout(function () {
          abandon('DEADLINE_EXCEEDED', 'The call did not finish within ' + deadlineMs + ' ms.');
        }, deadlineMs);
      }
      // A session or ticket call waits for the viewer's decision with no deadline, as the host's does.
      if (!(sessionCall && consentHeld)) arm();
      if (options.signal) {
        onAbort = function () {
          abandon('CANCELLED', 'The call was cancelled.');
        };
        options.signal.addEventListener('abort', onAbort);
      }
      pending.set(id, entry);
      try {
        port.postMessage(message);
      } catch (error) {
        entry.settle();
        var code = error && error.name === 'DataCloneError' ? 'INVALID_ARGUMENT' : 'UNAVAILABLE';
        reject(new OmnigentError(code, 'The request could not be sent to Omnigent', !mutating && code === 'UNAVAILABLE', operationId));
      }
    });
  }

  // The viewer's decision on letting the space see their sessions opened or closed.
  function holdSessionDeadlines(held) {
    consentHeld = held;
    pending.forEach(function (entry) {
      if (!entry.sessionCall) return;
      if (held) entry.hold();
      else entry.release();
    });
  }

  function operationIdFrom(options) {
    var key = options && options.idempotencyKey;
    if (key === undefined) {
      return randomKey();
    }
    if (typeof key !== 'string' || key.length === 0 || key.length > LIMITS.maxOperationIdLength || !KEY_PATTERN.test(key)) {
      throw new OmnigentError('INVALID_ARGUMENT', 'idempotencyKey must be 1-' + LIMITS.maxOperationIdLength + ' characters of A-Z, a-z, 0-9, _ . : -, starting with a letter or digit');
    }
    return key;
  }

  function requireString(value, label, maxLength) {
    var limit = maxLength === undefined ? LIMITS.maxIdentifierLength : maxLength;
    if (typeof value !== 'string' || value.length === 0 || value.length > limit) {
      throw new OmnigentError('INVALID_ARGUMENT', label + ' must be a non-empty string of at most ' + limit + ' characters');
    }
    return value;
  }

  function guarded(run) {
    try {
      return run();
    } catch (error) {
      return Promise.reject(error);
    }
  }

  // Takes the seed for this collection and limit: a seed serves one watch, used or not. It must
  // hold items and not be expired by this frame's clock; otherwise the watch starts loading.
  function takeSeed(name, limit) {
    for (var i = 0; i < seeds.length; i += 1) {
      var read = seeds[i];
      if (read && read.method === 'data.v1.list' && read.params && read.params.collection === name &&
          read.params.limit === limit && read.params.cursor === undefined) {
        seeds.splice(i, 1);
        var expiresAt = typeof read.expiresAt === 'string' ? Date.parse(read.expiresAt) : NaN;
        if (read.result && Array.isArray(read.result.items) && read.result.items.length > 0 &&
            expiresAt > Date.now()) {
          return {
            items: read.result.items,
            nextCursor: typeof read.result.nextCursor === 'string' ? read.result.nextCursor : null,
            readAt: typeof read.readAt === 'string' ? read.readAt : null,
          };
        }
        return null;
      }
    }
    return null;
  }

  // One periodic change check per frame, shared by its collection watches. Checks run fast after
  // activity (CHANGE_CHECK_FAST_MS) and idle otherwise; none while the page is hidden.
  var CHANGE_CHECK_FAST_MS = 3000;
  var CHANGE_CHECK_IDLE_MS = 30000;
  var CHANGE_FAST_WINDOW_MS = 120000;
  var CHANGE_SAFETY_MS = 300000;
  var CADENCE_JITTER = 0.1;
  var changeFeed = { state: 'idle', cursor: null, timer: null, dueAt: 0, controller: null, failures: 0, generation: 0, periodic: true };
  var changeFastUntil = 0;
  var feedWatchers = new Set();
  // Whether the host's push stream is live; while it is, the periodic change checks stay off.
  var pushLive = false;

  // Spreads a delay by CADENCE_JITTER either way, so many frames do not check at the same moment.
  function jittered(delayMs) {
    return Math.round(delayMs * (1 - CADENCE_JITTER + 2 * CADENCE_JITTER * Math.random()));
  }

  function agentActionOpen() {
    return Array.from(actionWatches).some(function (watch) {
      return watch.open();
    });
  }

  function changeCheckDelay() {
    if (agentActionOpen() || Date.now() < changeFastUntil) {
      return CHANGE_CHECK_FAST_MS;
    }
    return jittered(CHANGE_CHECK_IDLE_MS);
  }

  function scheduleChangeCheck(delay) {
    clearTimeout(changeFeed.timer);
    changeFeed.timer = null;
    // A check in flight schedules the next one when it answers.
    if (!changeFeed.periodic || feedWatchers.size === 0 || changeFeed.state === 'unsupported' ||
        changeFeed.controller !== null || pageHidden()) {
      return;
    }
    changeFeed.dueAt = Date.now() + delay;
    changeFeed.timer = setTimeout(checkChanges, delay);
  }

  // Pulls the next check forward to the fast cadence, and never pushes a pending one back.
  function hastenChangeCheck() {
    if (changeFeed.state === 'failing') {
      return;
    }
    if (changeFeed.timer === null || changeFeed.dueAt > Date.now() + CHANGE_CHECK_FAST_MS) {
      scheduleChangeCheck(CHANGE_CHECK_FAST_MS);
    }
  }

  // Turns the periodic checks off, for a push source that delivers its changes through deliverChanges.
  function stopPeriodicChangeChecks() {
    changeFeed.periodic = false;
    clearTimeout(changeFeed.timer);
    changeFeed.timer = null;
  }

  function startPeriodicChangeChecks() {
    changeFeed.periodic = true;
    if (feedWatchers.size === 0 || changeFeed.state === 'unsupported') {
      return;
    }
    if (changeFeed.state === 'idle') {
      changeFeed.state = 'unknown';
      checkChanges();
      return;
    }
    scheduleChangeCheck(changeCheckDelay());
  }

  // The host reports whether push delivers this frame's changes. Live push replaces the periodic checks.
  // While push is live, the stream's snapshots reconcile the watches, so no watch keeps a safety read.
  function setPushLive(live) {
    if (live === pushLive) {
      return;
    }
    pushLive = live;
    if (live) {
      stopPeriodicChangeChecks();
      // A watch deferred for a bootstrap check that never started would wait forever; the stream now covers it.
      if (changeFeed.controller === null) {
        feedWatchers.forEach(function (record) {
          if (record.deferred) {
            record.deferred = false;
            record.poll();
          }
        });
      }
      feedWatchers.forEach(function (record) {
        record.pauseSafety();
      });
    } else {
      startPeriodicChangeChecks();
      feedWatchers.forEach(function (record) {
        record.resumeSafety();
      });
    }
  }


  // Re-reads the watches that are waiting for their first read, and those whose collection moved.
  function rearmWatches() {
    feedWatchers.forEach(function (record) {
      record.rearm();
    });
  }

  function releaseWatches(changed, resync) {
    feedWatchers.forEach(function (record) {
      if (record.deferred || resync || (changed && changed.indexOf(record.collection) !== -1)) {
        record.deferred = false;
        record.poll();
      }
    });
  }

  // Every change report, from the periodic check or a later push source, comes through here. The
  // first answer only sets the cursor, so it does not count as a change.
  function deliverChanges(changed, resync, firstAnswer, entries) {
    var moved = resync || (changed || []).some(function (name) {
      return Array.from(feedWatchers).some(function (record) {
        return record.collection === name;
      });
    });
    if (moved && !firstAnswer) {
      changeFastUntil = Date.now() + CHANGE_FAST_WINDOW_MS;
    }
    if (!entries) {
      releaseWatches(changed, resync);
    } else {
      // A push frame names each changed record: a watch whose held records already match needs no read.
      feedWatchers.forEach(function (record) {
        var listed = (changed || []).indexOf(record.collection) !== -1;
        if (resync || record.deferred || record.pendingWhileHidden || (listed && record.differs(entries[record.collection]))) {
          record.deferred = false;
          record.poll();
        }
      });
    }
    feedWatchers.forEach(function (record) {
      record.safetyDue();
    });
  }

  // A push snapshot names each subscribed collection's first records. A watch re-reads only when its
  // own first page differs; until then it keeps showing what it has.
  function deliverSnapshot(collections) {
    feedWatchers.forEach(function (record) {
      if (record.deferred || record.pendingWhileHidden || record.differsFromSnapshot(collections[record.collection])) {
        record.deferred = false;
        record.poll();
      }
    });
  }

  function watchesOf(name) {
    return Array.from(feedWatchers).filter(function (record) {
      return record.collection === name;
    });
  }

  // A write from this page shows at once in each watch of its collection until the server answers.
  // Every watch registers the operation before any listener runs, so reentrant writes cannot split them.
  function beginOptimistic(name, write) {
    var records = watchesOf(name);
    records.forEach(function (record) {
      record.beginWrite(write);
    });
    records.forEach(function (record) {
      record.publish();
    });
  }

  function settleOptimistic(name, write, settled, answeredAt) {
    var records = watchesOf(name);
    var rereads = records.map(function (record) {
      return record.endWrite(write, settled, false, answeredAt);
    });
    records.forEach(function (record) {
      record.publish();
    });
    records.forEach(function (record, index) {
      if (rereads[index]) {
        record.poll();
      }
    });
  }

  function rollbackOptimistic(name, write, skipRead) {
    var records = watchesOf(name);
    records.forEach(function (record) {
      record.endWrite(write, null, true);
    });
    records.forEach(function (record) {
      record.publish();
    });
    if (skipRead) {
      return;
    }
    records.forEach(function (record) {
      record.poll();
    });
  }

  // The write's pending view of a record, which the server's answer replaces. Its version is unknown until then.
  function pendingItem(id, value) {
    return { id: id, value: value, version: null };
  }

  // The latest write queued on each record a page has created but the server has not answered yet.
  var writeChains = new Map();
  // Orders write answers against reads: a read sent after an answer reflects it.
  var operationSeq = 0;
  function chainKey(name, id) {
    return JSON.stringify([name, id]);
  }

  function deferredValue() {
    var out = {};
    out.promise = new Promise(function (resolve, reject) {
      out.resolve = resolve;
      out.reject = reject;
    });
    // A failure reaches the writes queued behind it through their own promises.
    out.promise.catch(function () {});
    return out;
  }

  // A queued write goes out with the server's ID and version from the write it waits for.
  // A queued write's transport target comes from the write it waits for; its logical ID stays until settlement.
  function retargetWrite(write, answer) {
    write.serverId = answer.id;
    if (write.kind !== 'create') {
      write.ifVersion = answer.version;
    }
  }

  // Queues a replace or delete behind the pending create of its record, if there is one.
  function queueBehindPending(name, id, write) {
    var key = chainKey(name, id);
    var previous = writeChains.get(key);
    if (previous === undefined) {
      return false;
    }
    previous.followers = (previous.followers || []).concat([write]);
    write.waitFor = previous.done.promise;
    write.predecessor = previous;
    write.chainKey = key;
    if (previous.answer !== undefined) {
      retargetWrite(write, previous.answer);
    }
    writeChains.set(key, write);
    return true;
  }

  // Opens write.ready once the write it currently waits for answers. A later link supersedes an earlier one.
  function linkReady(write) {
    var token = {};
    write.linkToken = token;
    write.waitFor.then(function () {
      if (write.linkToken === token) write.ready.resolve();
    }, function (error) {
      if (write.linkToken === token) write.ready.reject(error);
    });
  }

  // A queued write cancelled before it was sent leaves the chain: its followers wait for its predecessor instead.
  function detachQueued(write) {
    var previous = write.predecessor;
    if (previous !== undefined) {
      previous.followers = (previous.followers || []).filter(function (follower) {
        return follower !== write;
      }).concat(write.followers || []);
    }
    (write.followers || []).forEach(function (follower) {
      follower.waitFor = write.waitFor;
      follower.predecessor = previous;
      // An already-answered predecessor's identity and version go to the followers before they are released.
      if (previous !== undefined && previous.answer !== undefined) {
        retargetWrite(follower, previous.answer);
      }
      linkReady(follower);
    });
    if (writeChains.get(write.chainKey) === write) {
      if (previous !== undefined && !previous.settled && !previous.failed) {
        writeChains.set(write.chainKey, previous);
      } else {
        writeChains.delete(write.chainKey);
      }
    }
  }

  // Applies one write to a page of records. Used for the pending view and for the settled server answer.
  function applyWriteToItems(items, write) {
    if (write.kind === 'delete') {
      return items.filter(function (item) {
        return item.id !== write.id;
      });
    }
    if (write.kind === 'create') {
      // The server lists records oldest first, so a new record goes last.
      return items.filter(function (item) {
        return item.id !== write.item.id;
      }).concat([write.item]);
    }
    // A settled replace is the server's record. A pending one keeps the record's version and metadata.
    return items.map(function (item) {
      if (item.id !== write.id) return item;
      return write.settled ? write.item : Object.assign({}, item, { value: write.item.value });
    });
  }

  // Dependent writes queued behind this one take the record's settled identity, however deep they sit.
  function propagateServerId(write, id) {
    (write.followers || []).forEach(function (follower) {
      follower.serverId = id;
      propagateServerId(follower, id);
    });
  }

  // At settlement, the projections of the queued writes move from the temporary ID to the server's.
  function switchIdentity(write) {
    (write.followers || []).forEach(function (follower) {
      follower.id = follower.serverId || follower.id;
      if (follower.item) {
        follower.item = Object.assign({}, follower.item, { id: follower.id });
      }
      switchIdentity(follower);
    });
  }

  // Sends a write that shows at once in its collection's watches. The answer settles the view; a failure rolls it back.
  // The start function sends the write; a queued write sends once the write it waits for has answered.
  // Resolves once the write this one waits for has answered; rejects with CANCELLED if the caller aborts first.
  function waitForPredecessor(write, signal) {
    return new Promise(function (resolve, reject) {
      write.ready.promise.then(function () {
        if (signal) signal.removeEventListener('abort', onAbort);
        resolve();
      }, function (error) {
        if (signal) signal.removeEventListener('abort', onAbort);
        reject(error);
      });
      function onAbort() {
        var cancelled = new OmnigentError('CANCELLED', 'The call was cancelled', false);
        cancelled.beforeSend = true;
        reject(cancelled);
      }
      if (signal && signal.aborted) {
        onAbort();
        return;
      }
      if (signal) {
        signal.addEventListener('abort', onAbort, { once: true });
      }
    });
  }

  function sendOptimistic(name, write, start) {
    var key = chainKey(name, write.id);
    // Set before any watch listener runs, since a listener may queue a write behind this one.
    var done = deferredValue();
    write.done = done;
    write.ready = deferredValue();
    if (write.waitFor) {
      linkReady(write);
    }
    var pending;
    try {
      pending = write.waitFor ? waitForPredecessor(write, write.signal).then(function () {
        return start();
      }) : start();
    } catch (error) {
      if (writeChains.get(key) === write) {
        writeChains.delete(key);
      }
      done.reject(error);
      throw error;
    }
    if (pending.notSent === true) {
      // Refused before it was sent: nothing to show, and nothing for the watches to reconcile.
      if (writeChains.get(key) === write) {
        writeChains.delete(key);
      }
      done.reject(pending.notSentError);
      return pending;
    }
    // The request is sent before the watches show the pending view, as before optimistic writes.
    beginOptimistic(name, write);
    return pending.then(function (result) {
      write.answer = result;
      (write.followers || []).forEach(function (follower) {
        retargetWrite(follower, result);
      });
      if (result && typeof result.id === 'string') {
        propagateServerId(write, result.id);
      }
      done.resolve(result);
      var serverTargetId = write.serverId || write.id;
      var settled = write.kind === 'delete' ? { kind: 'delete', id: serverTargetId } : { kind: write.kind, id: write.kind === 'create' ? result.id : serverTargetId, item: result, settled: true };
      var answeredAt = ++operationSeq;
      // Watches show the answer after the caller has it, so the caller can act on it before a watch does.
      setTimeout(function () {
        write.settled = true;
        if (writeChains.get(key) === write) {
          writeChains.delete(key);
        }
        switchIdentity(write);
        settleOptimistic(name, write, settled, answeredAt);
      }, 0);
      return afterOwnWrite(name)(result);
    }, function (error) {
      // A queued write that was never sent, cancelled or refused, leaves the chain so its followers go on.
      if (error && (error.beforeSend || error.notSent)) {
        detachQueued(write);
      }
      write.failed = true;
      if (writeChains.get(key) === write) {
        writeChains.delete(key);
      }
      done.reject(error);
      rollbackOptimistic(name, write, error && error.notSent === true);
      throw error;
    });
  }

  // This frame's successful write: its collection's watches read it now, and checks run fast for a while.
  function noteOwnWrite(name) {
    changeFastUntil = Date.now() + CHANGE_FAST_WINDOW_MS;
    feedWatchers.forEach(function (record) {
      if (record.collection === name) {
        record.ownWrite();
      }
    });
    hastenChangeCheck();
  }

  // Passes a successful write's result on, after this frame's watches of its collection read it.
  function afterOwnWrite(name) {
    return function (result) {
      noteOwnWrite(name);
      return result;
    };
  }

  function checkChanges() {
    changeFeed.timer = null;
    if (changeFeed.controller !== null || feedWatchers.size === 0 || changeFeed.state === 'unsupported' || pageHidden() || pushLive) {
      return;
    }
    var generation = changeFeed.generation;
    var controller = new AbortController();
    changeFeed.controller = controller;
    var params = changeFeed.cursor === null ? {} : { since: changeFeed.cursor };
    pollCall('data.v1.changes', params, { signal: controller.signal }).then(
      function (answer) {
        if (generation !== changeFeed.generation) {
          return;
        }
        changeFeed.controller = null;
        changeFeed.failures = 0;
        var firstAnswer = changeFeed.cursor === null;
        changeFeed.state = 'live';
        changeFeed.cursor = answer.cursor;
        deliverChanges(answer.changed, answer.resync, firstAnswer);
        scheduleChangeCheck(answer.more ? 0 : changeCheckDelay());
      },
      function (error) {
        if (generation !== changeFeed.generation) {
          return;
        }
        changeFeed.controller = null;
        if (error && (error.code === 'DISPOSED' || error.code === 'CANCELLED')) {
          return;
        }
        if (error && TERMINAL_WATCH_CODES.indexOf(error.code) !== -1) {
          // Unsupported, or refused for good: stop checking, and watches use their own intervals.
          changeFeed.state = 'unsupported';
          releaseWatches(null, false);
          rearmWatches();
          return;
        }
        changeFeed.failures += 1;
        changeFeed.state = 'failing';
        releaseWatches(null, false);
        rearmWatches();
        scheduleChangeCheck(Math.min(CHANGE_CHECK_FAST_MS * Math.pow(2, changeFeed.failures), LIMITS.maxWatchBackoffMs));
      }
    );
  }

  function startWatchRead(record) {
    feedWatchers.add(record);
    if (changeFeed.state === 'idle' && !pushLive) {
      changeFeed.state = 'unknown';
      checkChanges();
    }
    // Wait only for a check that is in flight; a bootstrap that never started must not hold the watch.
    if (changeFeed.state === 'unknown' && (!pushLive || changeFeed.controller !== null)) {
      record.deferred = true;
    } else {
      record.poll();
    }
  }

  function stopChangeFeedIfIdle() {
    if (feedWatchers.size > 0) {
      return;
    }
    clearTimeout(changeFeed.timer);
    changeFeed.timer = null;
    if (changeFeed.controller !== null) {
      changeFeed.controller.abort();
      changeFeed.controller = null;
    }
    changeFeed.generation += 1;
    if (changeFeed.state !== 'unsupported') {
      changeFeed.state = 'idle';
    }
  }

  function makeCollection(name) {
    requireString(name, 'Collection name');
    var collection = {
      name: name,
      get: function (id, options) {
        return guarded(function () {
          return call('data.v1.get', { collection: name, id: requireString(id, 'id') }, options);
        });
      },
      list: function (page, options) {
        return guarded(function () {
          page = page || {};
          var params = { collection: name, limit: clamp(page.limit, LIMITS.maxListLimit, 1, LIMITS.maxListLimit) };
          // nextCursor is null at the end of the pages, so a null cursor means the first page;
          // treat it like an omitted cursor so nextCursor can be passed back directly.
          if (page.cursor !== undefined && page.cursor !== null) {
            params.cursor = requireString(page.cursor, 'cursor', 4096);
          }
          return call('data.v1.list', params, options);
        });
      },
      create: function (value, options) {
        return guarded(function () {
          var operationId = operationIdFrom(options);
          var params = { collection: name, value: value, operationId: operationId };
          var localId = options && options.id !== undefined ? requireString(options.id, 'id') : 'pending-' + randomKey();
          if (options && options.id !== undefined) {
            params.id = localId;
          }
          var write = { kind: 'create', id: localId, item: pendingItem(localId, value) };
          writeChains.set(chainKey(name, localId), write);
          return sendOptimistic(name, write, function () {
            return call('data.v1.create', params, options, operationId);
          });
        });
      },
      replace: function (id, value, options) {
        return guarded(function () {
          var operationId = operationIdFrom(options);
          var targetId = requireString(id, 'id');
          // A record whose create is pending takes its version from that create, so the caller's is not needed.
          var queued = writeChains.has(chainKey(name, targetId));
          var ifVersion = queued ? null : requireString(options && options.ifVersion, 'ifVersion', 4096);
          var write = { kind: 'replace', id: targetId, ifVersion: ifVersion, item: pendingItem(targetId, value) };
          queueBehindPending(name, targetId, write);
          write.signal = options && options.signal;
          return sendOptimistic(name, write, function () {
            return call('data.v1.replace', {
              collection: name,
              id: write.serverId || write.id,
              value: value,
              ifVersion: write.ifVersion,
              operationId: operationId,
            }, options, operationId);
          });
        });
      },
      delete: function (id, options) {
        return guarded(function () {
          var operationId = operationIdFrom(options);
          var targetId = requireString(id, 'id');
          var queued = writeChains.has(chainKey(name, targetId));
          var ifVersion = queued ? null : requireString(options && options.ifVersion, 'ifVersion', 4096);
          var write = { kind: 'delete', id: targetId, ifVersion: ifVersion };
          queueBehindPending(name, targetId, write);
          write.signal = options && options.signal;
          return sendOptimistic(name, write, function () {
            return call('data.v1.delete', {
              collection: name,
              id: write.serverId || write.id,
              ifVersion: write.ifVersion,
              operationId: operationId,
            }, options, operationId);
          });
        });
      },
      watch: function (listener, options) {
        // watch(options, listener) is a common guess; the order is unambiguous.
        if (typeof listener !== 'function' && typeof options === 'function') {
          var swapped = listener;
          listener = options;
          options = swapped;
        }
        if (typeof listener !== 'function') {
          throw new OmnigentError('INVALID_ARGUMENT', 'collection.watch needs a listener function. ' + COLLECTION_WATCH_USAGE);
        }
        options = options && typeof options === 'object' ? options : {};
        var intervalMs = clamp(options.intervalMs, 2000, LIMITS.minWatchIntervalMs, LIMITS.maxWatchIntervalMs);
        var limit = clamp(options.limit, LIMITS.maxListLimit, 1, LIMITS.maxListLimit);
        var active = true;
        var failures = 0;
        var timer = null;
        // When the pending timer fires, and when the last successful read finished.
        var dueAt = null;
        var lastReadAt = null;
        var controller = null;
        var inFlight = false;
        var dirty = false;
        // A read due while the page is hidden waits for it to show.
        var pendingWhileHidden = false;
        // When the safety read is due: a jittered interval after the last read finished.
        var safetyAt = null;
        // Set by a terminal error: the watch stops for good, and no later notice restarts it.
        var stopped = false;
        var snapshot = { status: 'loading', items: [], nextCursor: null, updatedAt: null, error: null };
        // A page an earlier frame of this app read with the same arguments shows at once, live
        // and marked cached, until this watch's own first read replaces or discards it.
        var remembered = takeSeed(name, limit);
        // The records as the last read saw them, and this page's writes the server has not answered yet.
        var baseItems = remembered !== null ? remembered.items : [];
        // The continuation of the page held in baseItems; a page with one has records past it.
        var baseNextCursor = remembered !== null ? remembered.nextCursor : null;
        // A settled create joins a page only when that page is complete: no continuation, and room under the limit.
        function appendFits(items, nextCursor) {
          return nextCursor === null && items.length < limit;
        }
        // Orders write answers against reads: a read sent after an answer reflects it.
        var completedReadSent = 0;
        // The send time of the read under way, so a settlement can reuse a read that already follows its answer.
        var inFlightSent = 0;
        // Settled answers that the last completed read may not reflect, in order.
        var unreconciled = [];
        var pendingWrites = [];
        if (remembered !== null) {
          snapshot = { status: 'live', items: remembered.items, nextCursor: remembered.nextCursor, updatedAt: remembered.readAt, error: null, cached: true };
        }
        // Settled records only: a pending create is listed in the pending list, not in items.
        function shownItems() {
          return pendingWrites.reduce(function (items, write) {
            return write.kind === 'create' ? items : applyWriteToItems(items, write);
          }, baseItems);
        }
        // The pending creates, with the value a queued replace or delete has left them at.
        function shownPending() {
          var entries = [];
          pendingWrites.forEach(function (write) {
            if (write.kind === 'create') {
              entries.push({ id: write.id, value: write.item.value });
            } else if (write.kind === 'replace') {
              entries.forEach(function (entry) {
                if (entry.id === write.id) entry.value = write.item.value;
              });
            } else {
              entries = entries.filter(function (entry) {
                return entry.id !== write.id;
              });
            }
          });
          return entries;
        }
        function emit() {
          snapshot = Object.assign({}, snapshot, { items: shownItems(), pending: shownPending() });
          var frozen = Object.freeze(Object.assign({}, snapshot));
          try {
            listener(frozen);
          } catch (error) {
            setTimeout(function () {
              throw error;
            }, 0);
          }
        }
        // Nothing is armed while the page is hidden; showing it reads what is due (see record.shown).
        function armAt(dueMs) {
          clearTimeout(timer);
          timer = null;
          dueAt = null;
          if (!active || pageHidden()) {
            return;
          }
          timer = setTimeout(poll, Math.max(0, dueMs - Date.now()));
          dueAt = dueMs;
        }
        // Moves the pending read earlier, never later, so a failure cannot postpone a read that is due.
        function armAtOrEarlier(dueMs) {
          if (!active || stopped || inFlight) {
            return;
          }
          if (timer !== null && dueAt <= dueMs) {
            return;
          }
          armAt(dueMs);
        }
        function schedule(delay) {
          armAt(Date.now() + delay);
        }
        // While the change feed answers, a watch reads on a change, and at least every CHANGE_SAFETY_MS
        // of its last read, whatever its interval.
        function scheduleSafetyRead() {
          if (safetyAt !== null) {
            armAt(safetyAt);
          }
        }
        function poll() {
          timer = null;
          if (!active || stopped) {
            return;
          }
          if (inFlight) {
            dirty = true;
            return;
          }
          if (pageHidden()) {
            pendingWhileHidden = true;
            return;
          }
          pendingWhileHidden = false;
          dirty = false;
          inFlight = true;
          controller = new AbortController();
          var sentAt = 0;
          pollCall('data.v1.list', { collection: name, limit: limit }, { signal: controller.signal }, true, function () {
            sentAt = ++operationSeq;
            inFlightSent = sentAt;
          }).then(
            function (page) {
              inFlight = false;
              if (!active) {
                return;
              }
              completedReadSent = sentAt;
              failures = 0;
              lastReadAt = Date.now();
              // Under live push the stream reconciles the watch, so it sets no safety read.
              safetyAt = pushLive ? null : lastReadAt + jittered(CHANGE_SAFETY_MS);
              // A read sent before an answer does not reflect it, so that answer is reapplied over the page.
              var pageItems = page.items;
              unreconciled.forEach(function (entry) {
                if (entry.answeredAt <= sentAt) return;
                if (entry.settled.kind === 'create' && !appendFits(pageItems, page.nextCursor)) {
                  // The page cannot take the record; a follow-up read brings it up to date.
                  dirty = true;
                  return;
                }
                pageItems = applyWriteToItems(pageItems, entry.settled);
              });
              unreconciled = unreconciled.filter(function (entry) {
                return entry.answeredAt > sentAt;
              });
              baseItems = pageItems;
              baseNextCursor = page.nextCursor;
              snapshot = {
                status: 'live',
                items: page.items,
                nextCursor: page.nextCursor,
                updatedAt: new Date().toISOString(),
                error: null,
              };
              emit();
              if (dirty) {
                dirty = false;
                poll();
              } else if (changeFeed.state === 'unsupported' && !pushLive) {
                // A peer without the feed polls at the watch's own interval.
                schedule(intervalMs);
              } else {
                // Live, or failing: the safety read still applies, whatever the interval.
                scheduleSafetyRead();
              }
            },
            function (error) {
              inFlight = false;
              if (!active || (error && (error.code === 'DISPOSED' || error.code === 'CANCELLED'))) {
                return;
              }
              failures += 1;
              var terminal = !error || TERMINAL_WATCH_CODES.indexOf(error.code) !== -1;
              if (snapshot.cached) {
                // Cached items are not shown as valid once the read they stood in for failed.
                baseItems = [];
                baseNextCursor = null;
                snapshot = { status: 'loading', items: [], nextCursor: null, updatedAt: null, error: null };
              }
              snapshot = {
                status: terminal || failures >= LIMITS.watchStaleAfterFailures ? 'stale' : 'reconnecting',
                items: snapshot.items,
                nextCursor: snapshot.nextCursor,
                updatedAt: snapshot.updatedAt,
                error: error instanceof OmnigentError ? error : new OmnigentError('INTERNAL', String(error)),
              };
              emit();
              if (terminal) {
                stopAfterTerminalError();
              } else {
                // A change that arrived meanwhile is read at the retry, not before it.
                schedule(Math.min(intervalMs * Math.pow(2, failures), LIMITS.maxWatchBackoffMs));
              }
            }
          );
        }
        function stopAfterTerminalError() {
          stopped = true;
          dirty = false;
          clearTimeout(timer);
          feedWatchers.delete(record);
          stopChangeFeedIfIdle();
        }
        var record = {
          collection: name,
          deferred: false,
          // Whether a snapshot's records for this collection differ from the first page this watch holds.
          // The snapshot is the collection's first records for the largest limit any watch asks for, so
          // this watch compares only the prefix its own limit covers.
          differsFromSnapshot: function (entries) {
            // A read under way replaces the held page, so it is compared as out of date.
            if (inFlight || lastReadAt === null || failures > 0 || !Array.isArray(entries)) {
              return true;
            }
            var own = entries.slice(0, limit);
            if (own.length !== baseItems.length) {
              return true;
            }
            return own.some(function (entry, index) {
              return baseItems[index].id !== entry.id || baseItems[index].version !== entry.version;
            });
          },
          // Whether a push frame's entries leave this record's held read out of date.
          differs: function (entries) {
            if (inFlight || lastReadAt === null || failures > 0 || !Array.isArray(entries) || entries.length === 0) {
              return true;
            }
            return entries.some(function (entry) {
              var held = baseItems.find(function (item) {
                return item.id === entry.id;
              });
              return entry.deleted ? held !== undefined : held === undefined || held.version !== entry.version;
            });
          },
          // Push is live: periodic reads stop. A read already retrying keeps its backoff.
          pauseSafety: function () {
            if (timer !== null && failures === 0) {
              clearTimeout(timer);
              timer = null;
              dueAt = null;
            }
            safetyAt = null;
          },
          // Push went down: periodic reads resume, on the watch's interval or its five-minute safety read.
          resumeSafety: function () {
            // A failing watch keeps its retry backoff, as rearm does.
            if (!active || stopped || lastReadAt === null || failures > 0) {
              return;
            }
            if (changeFeed.state === 'unsupported') {
              armAtOrEarlier(lastReadAt + intervalMs);
              return;
            }
            safetyAt = lastReadAt + jittered(CHANGE_SAFETY_MS);
            armAtOrEarlier(safetyAt);
          },
          beginWrite: function (write) {
            pendingWrites.push(write);
          },
          // Shows the current state to the listener, when the watch is live.
          publish: function () {
            // Pending changes show while the watch is still loading its first page; the status stays loading.
            if (active && !stopped) {
              emit();
            }
          },
          // Applies an answer or a rollback to the watch's records; returns whether a read must follow.
          endWrite: function (write, settled, rollback, answeredAt) {
            var at = pendingWrites.indexOf(write);
            if (at !== -1) {
              pendingWrites.splice(at, 1);
            }
            var reread = Boolean(rollback);
            if (settled) {
              if (completedReadSent > answeredAt) {
                // A read sent after the answer already reflects it; applying the answer now would undo that read.
              } else if (settled.kind === 'create' && !appendFits(baseItems, baseNextCursor)) {
                // An incomplete page cannot take the record; a read brings the page up to date, and one already
                // under way after this answer does that.
                reread = !(inFlight && inFlightSent > answeredAt);
              } else {
                baseItems = applyWriteToItems(baseItems, settled);
                unreconciled.push({ settled: settled, answeredAt: answeredAt });
              }
            }
            return reread;
          },
          poll: function () {
            // A read the feed or a write asks for waits for the first answer, which releases it.
            if (stopped || record.deferred) {
              return;
            }
            // A failing watch reads at its retry, so a change only marks it to be read then.
            if (failures > 0) {
              dirty = true;
              return;
            }
            clearTimeout(timer);
            poll();
          },
          // The page shows again: a watch that cannot trust its last read reads now, and any other
          // waits for its safety read. A read already under way is the one that waited.
          shown: function () {
            if (!active || stopped || record.deferred || inFlight) {
              return;
            }
            // Under live push the stream covers the watch, so only a read that is actually pending or retrying polls.
            if (pendingWhileHidden || failures > 0 || (!pushLive && (changeFeed.state === 'unsupported' || changeFeed.state === 'failing'))) {
              clearTimeout(timer);
              timer = null;
              poll();
              return;
            }
            if (safetyAt !== null) {
              armAtOrEarlier(safetyAt);
            }
          },
          // This page's successful write shows the server is reachable: read now, past any retry backoff.
          ownWrite: function () {
            if (stopped || record.deferred) {
              return;
            }
            failures = 0;
            clearTimeout(timer);
            timer = null;
            poll();
          },
          hide: function () {
            clearTimeout(timer);
            timer = null;
            dueAt = null;
          },
          // The watch's own interval, counted from its last read, once the feed stops answering.
          rearm: function () {
            // A watch whose own reads are failing keeps its retry backoff.
            if (record.deferred || failures > 0 || pushLive) {
              return;
            }
            if (changeFeed.state === 'unsupported') {
              armAtOrEarlier((lastReadAt === null ? Date.now() : lastReadAt) + intervalMs);
              return;
            }
            armAtOrEarlier(safetyAt === null ? Date.now() : safetyAt);
          },
          // The safety deadline, counted from the last read, once the feed answers again.
          safetyDue: function () {
            if (record.deferred || lastReadAt === null || failures > 0 || safetyAt === null) {
              return;
            }
            armAtOrEarlier(safetyAt);
          },
        };
        var handle = {
          dispose: function () {
            if (!active) {
              return;
            }
            active = false;
            clearTimeout(timer);
            if (controller) {
              controller.abort();
            }
            watches.delete(handle);
            feedWatchers.delete(record);
            stopChangeFeedIfIdle();
          },
        };
        watches.add(handle);
        emit();
        startWatchRead(record);
        return Object.freeze(handle);
      },
    };
    return Object.freeze(collection);
  }

  var COLLECTION_WATCH_USAGE = 'Call collection.watch(function (snapshot) { ... }, { intervalMs: 2000 }); it returns { dispose }. ' +
    'Each snapshot is { status, items, nextCursor, updatedAt, error }: status is loading, live, reconnecting or stale, ' +
    'and a first snapshot with cached: true is the page read on an earlier load, shown while the new read is on its way (never create records because something is missing from it), ' +
    'and items holds the first page of records as { id, version, value, createdAt, updatedAt, createdBy, updatedBy }.';
  var ACTION_WATCH_USAGE = 'Call client.agent.watch(function (snapshot) { ... }, { actionIds: [receipt.actionId] }), ' +
    'or receipt.watch(function (snapshot) { ... }) on what agent.request resolves with; it returns { refresh, dispose }. ' +
    'Each snapshot is { status, items, action, updatedAt, error }: status is the watch state (loading, live, reconnecting or stale), ' +
    'items holds one { id, status, reason, summary, sessionId, requestedAt } per action, and action is that item when one action is watched. ' +
    'An action status is pending, queued, running or needs_input while it runs, and done, failed, cancelled, finished_unreported or interrupted once it ended.';

  function actionIdOf(value) {
    if (typeof value === 'string' && value !== '') {
      return value;
    }
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      if (typeof value.actionId === 'string') {
        return value.actionId;
      }
      if (typeof value.action_id === 'string') {
        return value.action_id;
      }
    }
    return null;
  }
  function actionIdsOf(value) {
    var one = actionIdOf(value);
    if (one !== null) {
      return [one];
    }
    if (Array.isArray(value)) {
      var ids = value.map(actionIdOf);
      return ids.every(function (id) { return id !== null; }) ? ids : null;
    }
    return null;
  }
  // The documented form is watch(listener, { actionIds }). The forms pages often guess are
  // unambiguous, so they work too: watch(actionId, listener), watch(listener, actionId),
  // watch(receipt, listener), and { actionId } or a single string in the options.
  function actionWatchArguments(first, second, third) {
    var listener;
    var target;
    var options;
    if (typeof first === 'function') {
      listener = first;
      target = second;
      options = third;
    } else if (typeof second === 'function') {
      listener = second;
      target = first;
      options = third;
    } else {
      throw new OmnigentError('INVALID_ARGUMENT', 'agent.watch needs a listener function; it is not an async iterator. ' + ACTION_WATCH_USAGE);
    }
    options = options && typeof options === 'object' ? options : {};
    var ids = null;
    if (target !== undefined && target !== null) {
      ids = actionIdsOf(target);
      if (ids === null) {
        if (typeof target !== 'object' || Array.isArray(target)) {
          throw new OmnigentError('INVALID_ARGUMENT', 'agent.watch got an action ID it cannot read. ' + ACTION_WATCH_USAGE);
        }
        options = Object.assign({}, target, options);
      }
    }
    if (ids === null) {
      var given = options.actionIds !== undefined ? options.actionIds : options.actionId;
      ids = given === undefined ? [] : actionIdsOf(given);
      if (ids === null) {
        throw new OmnigentError('INVALID_ARGUMENT', 'agent.watch options.actionIds must be a list of action IDs. ' + ACTION_WATCH_USAGE);
      }
    }
    return { listener: listener, options: { actionIds: ids, intervalMs: options.intervalMs } };
  }

  // Action progress is polled at the requested interval only while an action is open. Otherwise it
  // is checked this often, and a request queued from this page brings the fast cadence back at once.
  var IDLE_ACTION_POLL_MS = 30000;
  // After a request from this page, the requested cadence holds this long even if the first answer shows no action.
  var ACTION_WAKE_WINDOW_MS = 60000;
  var MAX_DELIVERED_ACTIONS = 100;
  // A sent receipt outruns a pending progress snapshot; keep the correction bounded.
  function rememberDelivery(id) {
    deliveredActions.delete(id);
    deliveredActions.set(id, Date.now());
    while (deliveredActions.size > MAX_DELIVERED_ACTIONS) deliveredActions.delete(deliveredActions.keys().next().value);
  }
  function actionProgressItems(items) {
    var now = Date.now();
    deliveredActions.forEach(function (at, id) { if (now - at >= ACTION_WAKE_WINDOW_MS) deliveredActions.delete(id); });
    return items.map(function (item) {
      if (!item || typeof item.id !== 'string' || !deliveredActions.has(item.id)) return item;
      if (item.status !== 'pending') return item;
      return Object.assign({}, item, { status: 'queued' });
    });
  }
  function actionProgress(result) {
    return Object.assign({}, result, { items: actionProgressItems(result.items || []) });
  }
  // Any other status an item reports, including not_found, counts as finished.
  var OPEN_ACTION_STATUSES = ['pending', 'queued', 'running', 'needs_input'];
  function actionIsSettled(items, actionIds) {
    function settled(item) {
      return item !== undefined && item !== null && OPEN_ACTION_STATUSES.indexOf(item.status) === -1;
    }
    if (actionIds.length === 0) {
      return items.every(settled);
    }
    // An action the answer does not name yet counts as open, so a new one is never left on the idle cadence.
    return actionIds.every(function (id) {
      return settled(
        items.find(function (item) {
          return item && item.id === id;
        }),
      );
    });
  }

  // Polls action progress, which Omnigent derives from the sessions doing the work.
  function watchActions(listener, options) {
    var intervalMs = clamp(options.intervalMs, 3000, LIMITS.minWatchIntervalMs, LIMITS.maxWatchIntervalMs);
    var actionIds = options.actionIds.slice();
    var active = true;
    var failures = 0;
    var timer = null;
    var controller = null;
    // Starts fast: the first answer says whether an action is open, and until one arrives it stays unconfirmed.
    var openAction = true;
    var answered = false;
    var wakeUntil = actionIds.length === 0 && lastActionSubmittedAt !== null ? lastActionSubmittedAt + ACTION_WAKE_WINDOW_MS : 0;
    var snapshot = { status: 'loading', items: [], updatedAt: null, error: null };
    var refreshWaiters = [];
    function finishRefreshWaiters() {
      var waiters = refreshWaiters.splice(0);
      waiters.forEach(function (done) { done(); });
    }
    function cadence() {
      return openAction || Date.now() < wakeUntil ? intervalMs : Math.max(intervalMs, IDLE_ACTION_POLL_MS);
    }
    function watchedAction(items) {
      if (actionIds.length !== 1) {
        return null;
      }
      for (var i = 0; i < items.length; i += 1) {
        if (items[i] && items[i].id === actionIds[0]) {
          return items[i];
        }
      }
      return null;
    }
    function emit() {
      var items = actionProgressItems(snapshot.items);
      var frozen = Object.freeze(Object.assign({}, snapshot, { items: items, action: watchedAction(items) }));
      try {
        listener(frozen);
      } catch (error) {
        setTimeout(function () {
          throw error;
        }, 0);
      }
    }
    function schedule(delay) {
      if (!active || pageHidden()) {
        return;
      }
      timer = setTimeout(poll, delay);
    }
    // Each poll's number; only the latest may emit and schedule the next, so a listener that
    // calls refresh() leaves one poll running.
    var generation = 0;
    // Whether a progress read is outstanding; a visibility resume leaves that read to deliver.
    var readInFlight = false;
    function poll() {
      // Off screen, nothing is read; the page showing again refreshes every action watch.
      if (!active || pageHidden()) {
        return;
      }
      generation += 1;
      var mine = generation;
      readInFlight = true;
      controller = new AbortController();
      pollCall('agent.v1.progress', { actionIds: actionIds }, { signal: controller.signal }).then(
        function (result) {
          if (mine === generation) {
            readInFlight = false;
          }
          if (!active || mine !== generation) {
            return;
          }
          failures = 0;
          answered = true;
          openAction = !actionIsSettled(result.items, actionIds);
          snapshot = { status: 'live', items: result.items, updatedAt: new Date().toISOString(), error: null };
          // An open action moves the change checks to their fast cadence at once.
          if (openAction) {
            hastenChangeCheck();
          }
          emit();
          finishRefreshWaiters();
          if (mine === generation) {
            schedule(cadence());
          }
        },
        function (error) {
          if (mine === generation) {
            readInFlight = false;
          }
          if (!active || mine !== generation || (error && (error.code === 'DISPOSED' || error.code === 'CANCELLED'))) {
            return;
          }
          failures += 1;
          var terminal = !error || TERMINAL_WATCH_CODES.indexOf(error.code) !== -1;
          // A watch that stopped reading no longer counts as open; a failed read leaves its cadence as it was.
          if (terminal) {
            openAction = false;
          }
          snapshot = {
            status: terminal || failures >= LIMITS.watchStaleAfterFailures ? 'stale' : 'reconnecting',
            items: snapshot.items,
            updatedAt: snapshot.updatedAt,
            error: error instanceof OmnigentError ? error : new OmnigentError('INTERNAL', String(error)),
          };
          emit();
          finishRefreshWaiters();
          if (!terminal && mine === generation) {
            schedule(Math.min(cadence() * Math.pow(2, failures), LIMITS.maxWatchBackoffMs));
          }
        }
      );
    }
    var handle = {
      // Polls again now, for example right after a request so its first status shows at once.
      refresh: function () {
        if (!active) {
          return;
        }
        clearTimeout(timer);
        if (controller) {
          controller.abort();
        }
        poll();
      },
      // The page shows again: reads now, unless one is already outstanding and will deliver.
      resume: function () {
        if (!active || readInFlight) {
          return;
        }
        clearTimeout(timer);
        poll();
      },
      dispose: function () {
        if (!active) {
          return;
        }
        active = false;
        clearTimeout(timer);
        if (controller) {
          controller.abort();
        }
        watches.delete(handle);
        actionWakers.delete(wake);
        actionWatches.delete(actionWatch);
        finishRefreshWaiters();
      },
    };
    var actionWatch = {
      // Whether the action this watch follows is still open, which keeps change checks fast.
      // Open for the change checks only once a progress answer has confirmed it; until then the checks stay idle.
      open: function () {
        return active && openAction && answered;
      },
      hide: function () {
        clearTimeout(timer);
        timer = null;
      },
      delivered: function (id) {
        if (!active || (actionIds.length && actionIds.indexOf(id) === -1)) return;
        emit();
        handle.refresh();
      },
      afterStarting: function (done, alreadyPolling) {
        if (!active) { done(); return; }
        refreshWaiters.push(done);
        if (alreadyPolling) return;
        snapshot = Object.assign({}, snapshot, { status: 'loading', error: null });
        emit();
        handle.refresh();
      },
    };
    actionWatches.add(actionWatch);
    // A request queued from this page: the viewer's own actions may now be open, so poll at the
    // requested cadence and check now.
    function wake() {
      if (!active) {
        return;
      }
      wakeUntil = Date.now() + ACTION_WAKE_WINDOW_MS;
      openAction = true;
      handle.refresh();
    }
    if (actionIds.length === 0) {
      actionWakers.add(wake);
    }
    watches.add(handle);
    emit();
    poll();
    if (active && startingRefresh) holdStartingForWatch(actionWatch, startingRefresh, true);
    return Object.freeze(handle);
  }

  // Which of the viewer's sessions wait for their answer: the host pushes changes once a listener
  // subscribed. Only IDs, kinds, counts and times arrive; the host shows and takes the answer.
  var pendingInputListeners = [];
  var pendingInputItems = null;
  // Counts the host's reports, so a listener's first call never brings an older one after a newer.
  var pendingInputReports = 0;
  var pendingInputSubscribing = false;
  function copyPendingInput(items) {
    return Object.freeze(items.map(function (item) { return Object.freeze(Object.assign({}, item)); }));
  }
  var pendingInputChips = new Set();
  var pendingInputChipStyleInstalled = false;
  function ensurePendingInputChipStyle() {
    if (pendingInputChipStyleInstalled || typeof document === 'undefined' || !document.head) return;
    pendingInputChipStyleInstalled = true;
    var style = document.createElement('style');
    // :where keeps zero specificity so a space's own stylesheet can override when needed.
    style.textContent =
      ':where(button[data-omnigent-pending-input-chip]){display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:999px;border:1px solid color-mix(in srgb,var(--omni-warning,#d97706) 45%,transparent);background:color-mix(in srgb,var(--omni-warning,#d97706) 14%,transparent);color:var(--omni-warning,#b45309);font:inherit;font-size:12px;font-weight:600;line-height:1.4;cursor:pointer;white-space:nowrap}' +
      ':where(button[data-omnigent-pending-input-chip]:hover:not(:disabled)){background:color-mix(in srgb,var(--omni-warning,#d97706) 24%,transparent)}' +
      ':where(button[data-omnigent-pending-input-chip]:focus-visible){outline:2px solid var(--omni-warning,#d97706);outline-offset:2px}' +
      ':where(button[data-omnigent-pending-input-chip]:disabled){opacity:0.6;cursor:default}' +
      ':where(button[data-omnigent-pending-input-chip][hidden]){display:none}' +
      ':where(button[data-omnigent-pending-input-chip])>:where([data-omnigent-pending-input-dot]){width:6px;height:6px;border-radius:50%;background:currentColor;flex-shrink:0}';
    document.head.appendChild(style);
  }
  function pendingInputLabelFor(item, fallback) {
    if (item && item.kind === 'permission') return 'Needs approval';
    if (item && item.kind === 'question') return 'Needs answer';
    return fallback;
  }
  var pendingInputChipObserver = null;
  function nodeWasRemoved(records, target) {
    for (var i = 0; i < records.length; i += 1) {
      var removed = records[i].removedNodes;
      for (var j = 0; j < removed.length; j += 1) {
        var node = removed[j];
        if (node === target || (node && typeof node.contains === 'function' && node.contains(target))) {
          return true;
        }
      }
    }
    return false;
  }
  function stopPendingInputChipObserverIfEmpty() {
    if (pendingInputChips.size === 0 && pendingInputChipObserver !== null) {
      pendingInputChipObserver.disconnect();
      pendingInputChipObserver = null;
    }
  }
  function ensurePendingInputChipObserver() {
    if (pendingInputChipObserver !== null || typeof MutationObserver !== 'function') return;
    if (typeof document === 'undefined' || !document.documentElement) return;
    pendingInputChipObserver = new MutationObserver(function (records) {
      Array.from(pendingInputChips).forEach(function (entry) {
        var button = chipButtonOf(entry);
        if (!button) {
          dropPendingInputChip(entry);
          return;
        }
        if (button.isConnected) {
          entry.seenConnected = true;
          return;
        }
        if (entry.seenConnected || nodeWasRemoved(records, button)) {
          dropPendingInputChip(entry);
        }
      });
    });
    pendingInputChipObserver.observe(document.documentElement, { childList: true, subtree: true });
  }
  function chipButtonOf(entry) {
    return entry.buttonRef ? entry.buttonRef.deref() || null : entry.button;
  }
  function dropPendingInputChip(entry) {
    pendingInputChips.delete(entry);
    if (entry.unsubscribe) {
      entry.unsubscribe();
      entry.unsubscribe = null;
    }
    stopPendingInputChipObserverIfEmpty();
  }
  function syncPendingInputChip(entry, items) {
    var button = chipButtonOf(entry);
    if (!button) {
      dropPendingInputChip(entry);
      return;
    }
    if (button.isConnected) {
      entry.seenConnected = true;
    } else if (entry.seenConnected) {
      dropPendingInputChip(entry);
      return;
    }
    var match = null;
    if (Array.isArray(items)) {
      for (var i = 0; i < items.length; i += 1) {
        if (items[i] && items[i].sessionId === entry.sessionId) {
          match = items[i];
          break;
        }
      }
    }
    var labelNode = button.lastChild;
    if (labelNode) {
      labelNode.textContent = pendingInputLabelFor(match, entry.fallbackLabel);
    }
    if (!entry.alwaysShow) {
      button.hidden = match === null;
    }
  }
  function pruneDisconnectedChips() {
    Array.from(pendingInputChips).forEach(function (entry) {
      var button = chipButtonOf(entry);
      if (!button) {
        dropPendingInputChip(entry);
      } else if (button.isConnected) {
        entry.seenConnected = true;
      } else if (entry.seenConnected) {
        dropPendingInputChip(entry);
      }
    });
  }
  function syncPendingInputChips(items) {
    Array.from(pendingInputChips).forEach(function (entry) {
      syncPendingInputChip(entry, items);
    });
  }
  function makePendingInputChip(sessionId, options, interactive) {
    if (typeof sessionId !== 'string' || !sessionId) {
      throw new TypeError('pendingInputChip needs a sessionId');
    }
    pruneDisconnectedChips();
    options = options || {};
    ensurePendingInputChipStyle();
    var fallbackLabel = typeof options.label === 'string' && options.label.trim() ? options.label.trim() : 'Needs response';
    var alwaysShow = options.alwaysShow === true;
    var button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('data-omnigent-pending-input-chip', '');
    button.setAttribute('data-session-id', sessionId);
    button.setAttribute('aria-haspopup', 'dialog');
    var dot = document.createElement('span');
    dot.setAttribute('data-omnigent-pending-input-dot', '');
    dot.setAttribute('aria-hidden', 'true');
    var labelNode = document.createElement('span');
    labelNode.setAttribute('data-omnigent-pending-input-label', '');
    labelNode.textContent = fallbackLabel;
    button.appendChild(dot);
    button.appendChild(labelNode);
    if (!interactive) {
      button.disabled = true;
      button.hidden = !alwaysShow;
      return button;
    }
    var useWeakRef = typeof WeakRef === 'function';
    var entry = {
      sessionId: sessionId,
      fallbackLabel: fallbackLabel,
      alwaysShow: alwaysShow,
      buttonRef: useWeakRef ? new WeakRef(button) : null,
      button: useWeakRef ? null : button,
      seenConnected: false,
      unsubscribe: null,
    };
    var opening = false;
    button.addEventListener('click', function () {
      if (opening || disposed) return;
      opening = true;
      showPendingInput(sessionId, { anchor: button }).then(
        function (result) {
          opening = false;
          if (typeof options.onClose === 'function') {
            try { options.onClose(result); } catch (thrown) { setTimeout(function () { throw thrown; }, 0); }
          }
        },
        function (error) {
          opening = false;
          if (typeof options.onError === 'function') {
            try { options.onError(error); } catch (thrown) { setTimeout(function () { throw thrown; }, 0); }
          }
        },
      );
    });
    pendingInputChips.add(entry);
    ensurePendingInputChipObserver();
    syncPendingInputChip(entry, pendingInputItems);
    if (!alwaysShow) {
      entry.unsubscribe = onPendingInputChange(function () {}, typeof options.onError === 'function' ? options.onError : undefined);
    }
    return button;
  }

  var noPendingInputChange = Object.freeze({ answeredSessionIds: Object.freeze([]) });
  function deliverPendingInput(items, answered) {
    pendingInputReports += 1;
    pendingInputItems = copyPendingInput(items);
    syncPendingInputChips(pendingInputItems);
    var answeredIds = Array.isArray(answered) ? answered.filter(function (id) { return typeof id === 'string'; }) : [];
    var change = Object.freeze({ answeredSessionIds: Object.freeze(answeredIds) });
    pendingInputListeners.slice().forEach(function (entry) {
      try { entry.listener(pendingInputItems, change); } catch (error) { setTimeout(function () { throw error; }, 0); }
    });
  }
  function onPendingInputChange(listener, onError) {
    if (typeof listener !== 'function') {
      throw new TypeError('onPendingInputChange needs a function');
    }
    var entry = { listener: listener, onError: typeof onError === 'function' ? onError : null };
    pendingInputListeners.push(entry);
    if (pendingInputItems !== null) {
      var current = pendingInputItems;
      var report = pendingInputReports;
      setTimeout(function () {
        // A newer report already reached this listener: the one it was added with is out of date.
        if (report === pendingInputReports && pendingInputListeners.indexOf(entry) !== -1) listener(current, noPendingInputChange);
      }, 0);
    } else if (!pendingInputSubscribing) {
      pendingInputSubscribing = true;
      call('sessions.v1.pendingInput', { subscribe: true }, {}).then(function (result) {
        pendingInputSubscribing = false;
        deliverPendingInput((result && result.items) || []);
      }, function (error) {
        pendingInputSubscribing = false;
        // One listener's failing handler doesn't keep the failure from the others.
        pendingInputListeners.slice().forEach(function (other) {
          if (!other.onError) return;
          try { other.onError(error); } catch (thrown) { setTimeout(function () { throw thrown; }, 0); }
        });
      });
    }
    return function unsubscribe() {
      var index = pendingInputListeners.indexOf(entry);
      if (index !== -1) pendingInputListeners.splice(index, 1);
    };
  }
  // The answer UI Omnigent opened for showPendingInput, by token, until it closes. Its trigger is the
  // element that had focus when it was asked for; it takes focus back when the host asks.
  var pendingInputShown = new Map();
  var pendingFocusReturn = new Map();
  function applyPendingInputFocus(shown) {
    // Leave focus alone once the viewer has moved it inside the space, or the client is gone.
    var active = document.activeElement;
    var stillWhereSheetLeftIt =
      !active || active === document.body || active === document.documentElement || active === shown.trigger;
    if (disposed || !stillWhereSheetLeftIt) return;
    var target = focusReturnTarget(shown);
    if (target && typeof target.focus === 'function') target.focus({ preventScroll: true });
  }
  function restorePendingInputFocus(token) {
    var shown = pendingFocusReturn.get(token);
    if (!shown) return;
    pendingFocusReturn.delete(token);
    applyPendingInputFocus(shown);
  }
  function settlePendingInputShown(token, answered) {
    var shown = pendingInputShown.get(token);
    if (!shown) return;
    pendingInputShown.delete(token);
    shown.resolve(Object.freeze({ answered: answered }));
    if (!disposed) {
      pendingFocusReturn.clear();
      pendingFocusReturn.set(token, shown);
    }
  }
  // The space can re-render the control that opened the answer UI, so its old node may be gone; the
  // interactive element now at the same spot is the control the viewer used.
  function focusReturnTarget(shown) {
    if (
      shown.trigger &&
      shown.trigger.isConnected &&
      shown.trigger !== document.body &&
      shown.trigger !== document.documentElement
    ) {
      return shown.trigger;
    }
    var rect = shown.rect;
    if (!rect || typeof document.elementFromPoint !== 'function') return null;
    var at = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
    return at && at.closest ? at.closest('button, a[href], input, select, textarea, [tabindex]') : null;
  }
  function showPendingInput(sessionId, options) {
    options = options || {};
    var anchor = options.anchor;
    if (!anchor || typeof anchor.getBoundingClientRect !== 'function') {
      return rejected('INVALID_ARGUMENT', 'showPendingInput needs an anchor element');
    }
    var active = document.activeElement;
    // Prefer the supplied anchor when focus remained on body/root (e.g. pointer clicks in WebKit).
    var trigger =
      active && active !== document.body && active !== document.documentElement ? active : anchor;
    var rect = rectOf(anchor);
    return call('sessions.v1.showPendingInput', { sessionId: sessionId, rect: rect }, options).then(function (result) {
      var token = result && result.token;
      if (typeof token !== 'string') {
        throw new OmnigentError('INTERNAL', 'The host answered without a token', false);
      }
      return new Promise(function (resolve) { pendingInputShown.set(token, { resolve: resolve, trigger: trigger, rect: rect }); });
    });
  }

  function dispose() {
    if (disposed) {
      return;
    }
    disposed = true;
    Array.from(pendingInputShown.keys()).forEach(function (token) {
      settlePendingInputShown(token, false);
    });
    pendingFocusReturn.clear();
    Array.from(pendingInputChips).forEach(function (entry) {
      dropPendingInputChip(entry);
    });
    stopPendingInputChipObserverIfEmpty();
    pendingInputListeners = [];
    Array.from(watches).forEach(function (watch) {
      watch.dispose();
    });
    Array.from(pending.entries()).forEach(function (pair) {
      var entry = pair[1];
      entry.settle();
      if (port !== null) {
        port.postMessage({ v: PROTOCOL, kind: 'cancel', id: pair[0] });
      }
      entry.reject(new OmnigentError('DISPOSED', 'The Omnigent client was disposed', false, entry.operationId));
    });
    window.removeEventListener('message', onWindowMessage);
    if (port !== null) {
      port.close();
    }
  }

  // Keep marked controls disabled, with a reason, when the viewer lacks access.
  var BLOCKED_REASONS = {
    write: 'You can view this space but not change it.',
    writeCapability: 'This space cannot change its records.',
    ownWrite: 'You can view this space but not keep your own records in it.',
    action: 'Running actions needs Can edit access to this space.',
    previewAction: 'Actions run once you use this template.',
  };
  var DISABLEABLE = ['BUTTON', 'SELECT', 'FIELDSET', 'OPTGROUP', 'OPTION'];
  var TYPED_INPUTS = ['text', 'search', 'email', 'url', 'tel', 'password', 'number', 'date', 'time', 'datetime-local', 'month', 'week'];
  var BLOCKED_EVENTS = ['click', 'dblclick', 'auxclick', 'dragstart', 'drop', 'paste', 'cut', 'input', 'change', 'submit'];

  // While the viewer's space session is being created, controls that run an action wait: the
  // session carries the requests made before Create session, and another would ask for a second
  // one. Only clicks are held and the root marked; the page's own disabled state is left alone,
  // so nothing needs restoring when the session is ready.
  var agentStarting = false;
  var startingGeneration = 0;
  var startingListeners = [];
  var startingGuardInstalled = false;
  function holdActionWhileStarting(event) {
    if (!agentStarting) {
      return;
    }
    var target = event.target;
    var control = target && target.closest ? target.closest('[data-omnigent-requires~="action"]') : null;
    if (!control) {
      return;
    }
    if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') {
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  function publishAgentStarting(starting) {
    if (starting === agentStarting) return;
    agentStarting = starting;
    if (typeof document !== 'undefined' && document.documentElement) {
      if (!startingGuardInstalled && typeof document.addEventListener === 'function') {
        startingGuardInstalled = true;
        ['click', 'dblclick', 'submit', 'keydown'].forEach(function (type) {
          document.addEventListener(type, holdActionWhileStarting, true);
        });
        if (document.head) {
          var style = document.createElement('style');
          // :where keeps this at zero specificity, so the app's own styles win.
          style.textContent = ':where([data-omnigent-session-starting] [data-omnigent-requires~="action"]) { opacity: 0.55; cursor: progress; }';
          document.head.appendChild(style);
        }
      }
      if (starting) {
        document.documentElement.setAttribute('data-omnigent-session-starting', '');
        document.documentElement.setAttribute('aria-busy', 'true');
      } else {
        document.documentElement.removeAttribute('data-omnigent-session-starting');
        document.documentElement.removeAttribute('aria-busy');
      }
    }
    startingListeners.slice().forEach(function (listener) {
      try { listener(starting); } catch (error) { /* A failing listener can't stop the others. */ }
    });
  }
  function finishStartingRefresh(batch) {
    if (!batch.collecting && !batch.remaining && startingRefresh === batch && batch.generation === startingGeneration) {
      clearTimeout(batch.timer);
      startingRefresh = null;
      publishAgentStarting(false);
    }
  }
  function holdStartingForWatch(watch, batch, alreadyPolling) {
    batch.remaining += 1;
    watch.afterStarting(function () { batch.remaining -= 1; finishStartingRefresh(batch); }, alreadyPolling);
  }
  function setAgentStarting(starting) {
    var generation = ++startingGeneration;
    if (startingRefresh) clearTimeout(startingRefresh.timer);
    if (starting) { startingRefresh = null; publishAgentStarting(true); return; }
    if (!agentStarting) return;
    // Keep the guard until the watches answer, but never beyond one request deadline.
    var batch = { generation: generation, remaining: 0, collecting: true, timer: null };
    startingRefresh = batch;
    batch.timer = setTimeout(function () {
      if (startingRefresh === batch && generation === startingGeneration) {
        startingRefresh = null;
        publishAgentStarting(false);
      }
    }, LIMITS.defaultDeadlineMs);
    Array.from(actionWatches).forEach(function (watch) { holdStartingForWatch(watch, batch); });
    batch.collecting = false;
    finishStartingRefresh(batch);
  }
  var guardContext = null;
  function blockedReason(context, requirement) {
    if (!context) {
      return null;
    }
    if (requirement === 'write') {
      if (!context.permissions || !context.permissions.writeData) {
        return BLOCKED_REASONS.write;
      }
      return (context.capabilities || []).indexOf('data.write') === -1 ? BLOCKED_REASONS.writeCapability : null;
    }
    // Changes only the viewer's own records of a per-viewer collection.
    if (requirement === 'own-write') {
      if (!context.permissions || !(context.permissions.writeOwnData || context.permissions.writeData)) {
        return BLOCKED_REASONS.ownWrite;
      }
      return (context.capabilities || []).indexOf('data.write') === -1 ? BLOCKED_REASONS.writeCapability : null;
    }
    if (requirement === 'action') {
      if (context.preview === true) {
        return BLOCKED_REASONS.previewAction;
      }
      return context.permissions && context.permissions.publish ? null : BLOCKED_REASONS.action;
    }
    return null;
  }
  function elementBlockedReason(element) {
    var requirements = (element.getAttribute('data-omnigent-requires') || '').split(' ');
    for (var i = 0; i < requirements.length; i += 1) {
      var reason = blockedReason(guardContext, requirements[i]);
      if (reason) {
        return reason;
      }
    }
    return null;
  }
  function typedInput(element) {
    return element.tagName === 'TEXTAREA' || (element.tagName === 'INPUT' && TYPED_INPUTS.indexOf((element.type || 'text').toLowerCase()) !== -1);
  }
  function guardElement(element) {
    if (!element || element.nodeType !== 1 || !element.hasAttribute('data-omnigent-requires')) {
      return;
    }
    var reason = elementBlockedReason(element);
    if (!reason) {
      return;
    }
    // Only change what differs: every attribute write is observed, and an unchanged one would loop.
    if (!element.hasAttribute('data-omnigent-blocked')) {
      element.setAttribute('data-omnigent-blocked', '');
    }
    if (element.getAttribute('aria-disabled') !== 'true') {
      element.setAttribute('aria-disabled', 'true');
    }
    if (element.getAttribute('title') !== reason) {
      element.setAttribute('title', reason);
    }
    if (typedInput(element)) {
      // Read-only keeps the text selectable, so a viewer can still quote or comment on it.
      if (!element.readOnly) {
        element.readOnly = true;
      }
    } else if ((DISABLEABLE.indexOf(element.tagName) !== -1 || element.tagName === 'INPUT') && !element.disabled) {
      element.disabled = true;
    }
    if (element.getAttribute('contenteditable') !== null && element.getAttribute('contenteditable') !== 'false') {
      element.setAttribute('contenteditable', 'false');
    }
    if (element.getAttribute('draggable') === 'true') {
      element.setAttribute('draggable', 'false');
    }
  }
  function guardTree(node) {
    if (!node || node.nodeType !== 1) {
      return;
    }
    guardElement(node);
    var marked = node.querySelectorAll('[data-omnigent-requires]');
    for (var i = 0; i < marked.length; i += 1) {
      guardElement(marked[i]);
    }
  }
  function blockEvent(event) {
    var target = event.target;
    var blocked = target && target.closest ? target.closest('[data-omnigent-blocked]') : null;
    if (!blocked) {
      return;
    }
    if (event.type === 'keydown' && event.key !== 'Enter' && event.key !== ' ') {
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
  }
  function startPermissionGuards(context) {
    if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function' || typeof MutationObserver !== 'function') {
      return;
    }
    guardContext = context;
    if (!blockedReason(context, 'write') && !blockedReason(context, 'action')) {
      return;
    }
    BLOCKED_EVENTS.concat(['keydown']).forEach(function (type) {
      document.addEventListener(type, blockEvent, true);
    });
    if (document.head) {
      var style = document.createElement('style');
      // :where keeps this at zero specificity, so the app's own styles win.
      style.textContent = ':where([data-omnigent-blocked]) { opacity: 0.55; cursor: not-allowed; }';
      document.head.appendChild(style);
    }
    guardTree(document.documentElement);
    new MutationObserver(function (records) {
      records.forEach(function (record) {
        if (record.type === 'attributes') {
          guardElement(record.target);
        } else {
          record.addedNodes.forEach(guardTree);
        }
      });
    }).observe(document.documentElement, {
      subtree: true,
      childList: true,
      attributes: true,
      attributeFilter: ['data-omnigent-requires', 'disabled', 'readonly', 'contenteditable', 'draggable', 'title', 'aria-disabled'],
    });
  }

  function makeClient(context) {
    var capabilities = Object.freeze(context.capabilities.slice());
    function hasCapability(capability) {
      return capabilities.indexOf(capability) !== -1;
    }
    return Object.freeze({
      context: Object.freeze({
        app: Object.freeze({ id: context.app.id, name: context.app.name }),
        revisionId: context.revisionId,
        viewer: Object.freeze({ id: context.viewer.id, displayName: context.viewer.displayName }),
        permissions: Object.freeze({
          writeData: Boolean(context.permissions.writeData),
          writeOwnData: Boolean(context.permissions.writeOwnData || context.permissions.writeData),
          publish: Boolean(context.permissions.publish),
        }),
        preview: context.preview === true,
      }),
      capabilities: capabilities,
      hasCapability: hasCapability,
      can: function (requirement) {
        return blockedReason(context, requirement) === null;
      },
      data: Object.freeze({ collection: makeCollection }),
      tickets: Object.freeze({
        // Only a Home space of a Factory project has a project to read; it is bound by the host.
        canRead: hasCapability('tickets.read') && context.ticketsAvailable === true,
        // A space may name any project it knows the ID of; the viewer decides for each one.
        canReadProjects: hasCapability('tickets.read') && context.ticketProjectsAvailable === true,
        summary: function (options) {
          return call('tickets.v1.summary', {}, options);
        },
        list: function (params, options) {
          return call('tickets.v1.list', params || {}, options);
        },
        forProject: function (projectId) {
          if (typeof projectId !== 'string' || !PROJECT_ID_PATTERN.test(projectId)) {
            throw new OmnigentError('INVALID_ARGUMENT', 'projectId must be 1-128 characters of A-Z, a-z, 0-9, _ . : -');
          }
          return Object.freeze({
            summary: function (options) {
              return call('tickets.v1.summary', { projectId: projectId }, options);
            },
            list: function (params, options) {
              return call('tickets.v1.list', Object.assign({}, params || {}, { projectId: projectId }), options);
            },
          });
        },
      }),
      sessions: Object.freeze({
        canList: hasCapability('sessions.read'),
        list: function (params, options) {
          return call('sessions.v1.list', params || {}, options);
        },
        pendingInput: function (options) {
          return call('sessions.v1.pendingInput', {}, options);
        },
        onPendingInputChange: onPendingInputChange,
        showPendingInput: showPendingInput,
        pendingInputChip: function (sessionId, options) {
          return makePendingInputChip(sessionId, options, hasCapability('sessions.read') && context.preview !== true);
        },
      }),
      navigation: Object.freeze({
        newSession: function (params, options) {
          params = params || {};
          return call('navigation.v1.newSession', { prompt: params.prompt, display: params.display }, options);
        },
        openSession: function (sessionId, options) {
          options = options || {};
          return call('navigation.v1.openSession', { sessionId: sessionId, display: options.display }, options);
        },
        newAutomation: function (params, options) {
          params = params || {};
          return call(
            'navigation.v1.newAutomation',
            { name: params.name, prompt: params.prompt, schedule: params.schedule, display: params.display },
            options,
          );
        },
        openUrl: function (url, options) {
          return call('navigation.v1.openUrl', { url: url }, options);
        },
      }),
      agent: Object.freeze({
        request: function (action, params, options) {
          // A retry passes the failed call's key (error.operationId, or its own
          // idempotencyKey) and gets the first request's receipt, never a second action.
          var operationId = operationIdFrom(options);
          var submitted = call('agent.v1.request', { action: action, params: params || {}, operationId: operationId }, options, operationId);
          // Wake at submission: the host can hold the response until delivery, and the server may record the action even if the response fails.
          lastActionSubmittedAt = Date.now();
          wakeActionWatches();
          return submitted.then(function (receipt) {
            if (!receipt || typeof receipt.actionId !== 'string') {
              return receipt;
            }
            var actionId = receipt.actionId;
            if (receipt.delivery === 'sent' || receipt.delivery === 'merged') {
              rememberDelivery(actionId);
              Array.from(actionWatches).forEach(function (watch) { watch.delivered(actionId); });
            }
            // The receipt can follow its own action: receipt.watch(listener).
            return Object.freeze(Object.assign({}, receipt, {
              id: actionId,
              watch: function (listener, watchOptions) {
                var watched = actionWatchArguments(listener, watchOptions);
                return watchActions(watched.listener, { actionIds: [actionId], intervalMs: watched.options.intervalMs });
              },
            }));
          });
        },
        progress: function (actionIds, options) {
          return call('agent.v1.progress', { actionIds: actionIds || [] }, options).then(actionProgress);
        },
        watch: function (first, second, third) {
          var watched = actionWatchArguments(first, second, third);
          return watchActions(watched.listener, watched.options);
        },
        starting: function () {
          return agentStarting;
        },
        onStarting: function (listener) {
          if (typeof listener !== 'function') {
            throw new OmnigentError('INVALID_ARGUMENT', 'onStarting needs a listener function');
          }
          startingListeners.push(listener);
          return function () {
            var index = startingListeners.indexOf(listener);
            if (index !== -1) {
              startingListeners.splice(index, 1);
            }
          };
        },
      }),
      ui: Object.freeze({
        // Live: a theme change the host sends updates it.
        get colorScheme() {
          return context.colorScheme === 'dark' ? 'dark' : 'light';
        },
        blockedReason: function (requirement) {
          return blockedReason(context, requirement);
        },
      }),
      dispose: dispose,
    });
  }

  function connect(options) {
    if (disposed) {
      return rejected('DISPOSED', 'The Omnigent client was disposed');
    }
    if (clientPromise !== null) {
      return clientPromise;
    }
    var timeoutMs = clamp(options && options.timeoutMs, LIMITS.connectTimeoutMs, LIMITS.minDeadlineMs, LIMITS.maxDeadlineMs);
    clientPromise = new Promise(function (resolve, reject) {
      function ready() {
        clearTimeout(timer);
        if (client === null) {
          client = makeClient(initContext);
        }
        resolve(client);
      }
      var timer = setTimeout(function () {
        connectWaiters = connectWaiters.filter(function (waiter) {
          return waiter !== ready;
        });
        clientPromise = null;
        reject(new OmnigentError('UNAVAILABLE', 'The Omnigent host did not connect within ' + timeoutMs + ' ms', true));
      }, timeoutMs);
      if (initContext !== null) {
        ready();
      } else {
        connectWaiters.push(ready);
      }
    });
    return clientPromise;
  }

  Object.defineProperty(window, 'omnigent', {
    value: Object.freeze({
      version: 1,
      connect: connect,
      isOmnigentError: function (error) {
        return error instanceof OmnigentError;
      },
    }),
    writable: false,
    configurable: false,
    enumerable: true,
  });
  window.addEventListener('message', onWindowMessage);
  // Best effort: reports a leave attempt before the document goes, so the host can stop the frame
  // early. The host also stops the frame when a second document loads, so this is not required.
  window.addEventListener('beforeunload', function () {
    window.parent.postMessage({ type: config.leavingType, frameId: config.frameId, nonce: config.nonce }, '*');
  }, true);
  // Errors in this document are reported to the host by enumerated value only: never a message,
  // stack, URL or source text. The host checks each value again before it reaches the server.
  var errorNames = ['Error', 'TypeError', 'ReferenceError', 'SyntaxError', 'RangeError'];
  var policyDirectives = ['default-src', 'script-src', 'style-src', 'img-src', 'font-src', 'media-src', 'connect-src', 'frame-src', 'child-src', 'worker-src', 'object-src', 'form-action', 'manifest-src', 'base-uri'];
  var reportsSent = 0;
  function reportFrameError(category, detail) {
    if (reportsSent >= 5) return;
    reportsSent += 1;
    var message = { type: config.reportType, frameId: config.frameId, nonce: config.nonce, category: category };
    if (detail !== undefined) message.detail = detail;
    window.parent.postMessage(message, '*');
  }
  function errorDetail(value) {
    var name = value && typeof value.name === 'string' ? value.name : '';
    return errorNames.indexOf(name) >= 0 ? name : 'other';
  }
  window.addEventListener('error', function (event) {
    reportFrameError('script_error', errorDetail(event.error));
  });
  window.addEventListener('unhandledrejection', function (event) {
    reportFrameError('script_error', errorDetail(event.reason));
  });
  window.addEventListener('securitypolicyviolation', function (event) {
    // The directive's base name only, never the blocked URI.
    var directive = String(event.violatedDirective || '').split(' ')[0].replace(/-(elem|attr)$/, '');
    reportFrameError('policy_blocked', policyDirectives.indexOf(directive) >= 0 ? directive : 'other');
  });
  window.parent.postMessage({ type: config.helloType, frameId: config.frameId, nonce: config.nonce }, '*');
})`;

export interface OmnigentSdkBootstrapConfig {
  /** The sandbox iframe's element id; its messages are matched on it. */
  frameId: string;
  /** Per-mount random value the host checks in the hello and the frame checks in the connect message. */
  nonce: string;
}

// JSON is not safe inside an HTML script element as-is: `<` could close it, and U+2028/U+2029
// end statements in pre-ES2019 parsers.
function toInlineScriptJson(value: unknown): string {
  return JSON.stringify(value)
    .replace(/</g, "\\u003c")
    .split(String.fromCharCode(0x2028))
    .join("\\u2028")
    .split(String.fromCharCode(0x2029))
    .join("\\u2029");
}

/** The inline script that installs `window.omnigent` and starts the handshake. */
export function buildOmnigentSdkBootstrapScript({
  frameId,
  nonce,
}: OmnigentSdkBootstrapConfig): string {
  const config = {
    frameId,
    nonce,
    protocol: SPACE_PROTOCOL_VERSION,
    helloType: SPACE_HELLO_MESSAGE_TYPE,
    leavingType: SPACE_LEAVING_MESSAGE_TYPE,
    reportType: SPACE_REPORT_MESSAGE_TYPE,
    connectType: SPACE_CONNECT_MESSAGE_TYPE,
    limits: SPACE_LIMITS,
    methodCapability: SPACE_METHOD_CAPABILITY,
    mutatingMethods: Array.from(SPACE_MUTATING_METHODS),
    projectIdPattern: SPACE_PROJECT_ID_PATTERN.source,
    themeTokens: SPACE_THEME_TOKEN_NAMES,
  };
  return `${OMNIGENT_SDK_RUNTIME_SOURCE}(${toInlineScriptJson(config)});`;
}
