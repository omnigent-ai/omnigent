// In-memory host for the space preview: it answers the SDK's calls over the frame's MessagePort.
// It does not enforce record schemas, constraints, or session access; inject those
// with `failures`. The API is documented in references/local-preview.md.
(function () {
  'use strict';

  var MAX_ACTION_PROGRESS_ITEMS = 10;
  // Keys come from callers (collection names, idempotency keys, action names), so the maps have no
  // prototype: a key such as "constructor" is an ordinary entry, not an inherited property.
  var PAGE_LIMIT = 100;
  // Tickets come 50 at most per page, as from the server.
  var TICKET_PAGE_LIMIT = 50;
  function table() {
    return Object.create(null);
  }
  var state = {
    recordCounter: 0,
    contract: null,
    frameElement: null,
    port: null,
    connected: false,
    context: null,
    seed: null,
    collections: table(),
    operations: table(),
    changes: [],
    changeSeq: 0,
    actions: [],
    actionIds: table(),
    actionCounter: 0,
    latencyMs: 0,
    failures: [],
    outcomes: table(),
    hold: false,
    held: [],
    cancelled: table(),
    log: [],
    received: [],
    reports: [],
    navigations: [],
    timers: [],
    documentCounter: 0,
    hidden: false,
    ticketConsent: 'granted',
    holdNext: null,
    pendingByMethod: table(),
    counted: table(), // request id -> method, while it counts as pending
    peakByMethod: table(),
  };

  function now() {
    return new Date().toISOString();
  }

  function clone(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
  }

  function documentOf(collection, doc) {
    return {
      id: doc.id,
      value: clone(doc.value),
      version: doc.version,
      createdAt: doc.createdAt,
      updatedAt: doc.updatedAt,
      createdBy: doc.createdBy,
      updatedBy: doc.updatedBy,
    };
  }

  function collectionOf(name) {
    if (!state.collections[name]) state.collections[name] = [];
    return state.collections[name];
  }

  function findDocument(name, id) {
    var docs = collectionOf(name);
    for (var index = 0; index < docs.length; index += 1) {
      if (docs[index].id === id) return docs[index];
    }
    return null;
  }

  function nextVersion() {
    state.documentCounter += 1;
    return 'v' + state.documentCounter;
  }

  // A record ID that no live record in the collection has. Idempotency keys never shape IDs.
  function nextRecordId(name) {
    var candidate;
    do {
      state.recordCounter += 1;
      candidate = 'rec-' + state.recordCounter;
    } while (findDocument(name, candidate));
    return candidate;
  }

  function recordChange(name) {
    state.changeSeq += 1;
    state.changes.push({ seq: state.changeSeq, collection: name });
  }

  function failure(code, message, extra) {
    var error = { code: code, message: message };
    if (extra) Object.keys(extra).forEach(function (key) { error[key] = extra[key]; });
    return { failed: true, error: error };
  }

  function seedCollections(seed) {
    var collections = seed.collections || {};
    Object.keys(collections).forEach(function (name) {
      collectionOf(name);
      collections[name].forEach(function (entry) {
        var stamp = now();
        state.collections[name].push({
          id: entry.id,
          value: clone(entry.value),
          version: nextVersion(),
          createdAt: stamp,
          updatedAt: stamp,
          createdBy: 'seed',
          updatedBy: 'seed',
        });
      });
    });
  }

  // The first page of a collection, as a live list read returns it; cached snapshots use it too.
  function pageOf(name, start, limit) {
    var docs = collectionOf(name);
    var items = docs.slice(start, start + limit).map(function (doc) { return documentOf(name, doc); });
    return { items: items, nextCursor: start + limit < docs.length ? String(start + limit) : null };
  }

  function cachedReadsFor(seed) {
    var entries = (seed.cachedCollections || []).map(function (entry) {
      return typeof entry === 'string' ? { collection: entry, limit: PAGE_LIMIT } : entry;
    });
    // The first page of a watch, as an earlier load of this page read it; the frame shows it at once.
    return entries
      .filter(function (entry) { return collectionOf(entry.collection).length > 0; })
      .map(function (entry) {
        return {
          method: 'data.v1.list',
          params: { collection: entry.collection, limit: entry.limit },
          result: pageOf(entry.collection, 0, entry.limit),
          readAt: now(),
          expiresAt: new Date(Date.now() + 3600 * 1000).toISOString(),
        };
      });
  }

  function reply(id, outcome) {
    var message = { v: 1, kind: 'response', id: id };
    if (outcome.failed) {
      message.ok = false;
      message.error = outcome.error;
    } else {
      message.ok = true;
      message.result = outcome.result;
    }
    state.port.postMessage(message);
  }

  function later(milliseconds, callback) {
    var timer = setTimeout(function () {
      state.timers = state.timers.filter(function (item) { return item !== timer; });
      callback();
    }, milliseconds);
    state.timers.push(timer);
  }

  function takeFailure(method) {
    for (var index = 0; index < state.failures.length; index += 1) {
      var rule = state.failures[index];
      if (rule.method === method && rule.count > 0) {
        rule.count -= 1;
        return rule;
      }
    }
    return null;
  }

  function sessionsOf(seed) {
    return (seed.sessions || []).map(function (session) { return clone(session); });
  }

  // Receipts are keyed by operation ID; the digest is what the same ID must match to replay.
  function own(map, key) {
    return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
  }

  // One canonical form for both digests: object keys sorted at every depth, array order kept, so
  // a retry whose object keys arrive in another order is the same request (as on the server).
  function canonical(value) {
    if (value === null || typeof value !== 'object') return JSON.stringify(value === undefined ? null : value);
    if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
    return '{' + Object.keys(value).sort().map(function (key) {
      return JSON.stringify(key) + ':' + canonical(value[key]);
    }).join(',') + '}';
  }

  function requestDigest(method, params) {
    return canonical([
      method,
      params.collection === undefined ? null : params.collection,
      params.id === undefined ? null : params.id,
      params.ifVersion === undefined ? null : params.ifVersion,
      params.value === undefined ? null : params.value,
    ]);
  }

  function actionDigest(params) {
    return canonical([params.action, params.params === undefined ? null : params.params]);
  }

  function writeDocument(method, params) {
    var name = params.collection;
    if (!state.seed.permissions || state.seed.permissions.writeData !== true) {
      return failure('PERMISSION_DENIED', 'This viewer cannot change shared records here.');
    }
    var receipt = params.operationId ? own(state.operations, params.operationId) : null;
    if (receipt) {
      // The server identifies an operation by its ID and a digest of the whole request; the
      // same ID with another request is a conflict, never a replay of the first result.
      if (receipt.digest !== requestDigest(method, params)) {
        return failure('CONFLICT', 'That operation ID was already used for a different request.');
      }
      return { result: clone(receipt.result) };
    }
    var stamp = now();
    var viewerId = state.context.viewer.id;
    var result;
    if (method === 'data.v1.create') {
      var id = params.id || nextRecordId(name);
      if (findDocument(name, id)) return failure('CONFLICT', 'A record with that ID already exists.');
      var created = {
        id: id, value: clone(params.value), version: nextVersion(),
        createdAt: stamp, updatedAt: stamp, createdBy: viewerId, updatedBy: viewerId,
      };
      collectionOf(name).push(created);
      result = documentOf(name, created);
    } else if (method === 'data.v1.replace') {
      var existing = findDocument(name, params.id);
      if (!existing) return failure('NOT_FOUND', 'No live record has that ID.');
      if (existing.version !== params.ifVersion) {
        return failure('CONFLICT', 'The record changed since it was read.');
      }
      existing.value = clone(params.value);
      existing.version = nextVersion();
      existing.updatedAt = stamp;
      existing.updatedBy = viewerId;
      result = documentOf(name, existing);
    } else {
      var target = findDocument(name, params.id);
      if (!target) return failure('NOT_FOUND', 'No live record has that ID.');
      if (target.version !== params.ifVersion) {
        return failure('CONFLICT', 'The record changed since it was read.');
      }
      collectionOf(name).splice(collectionOf(name).indexOf(target), 1);
      result = { id: target.id, version: nextVersion(), deleted: true };
    }
    recordChange(name);
    if (params.operationId) {
      state.operations[params.operationId] = { digest: requestDigest(method, params), result: clone(result) };
    }
    return { result: result };
  }

  function actionProgress(entry) {
    return {
      id: entry.id,
      status: entry.status,
      reason: null,
      action: entry.action,
      params: clone(entry.params),
      summary: entry.summary,
      sessionId: null,
      sessionIds: [],
      requestedAt: entry.requestedAt,
    };
  }

  function setActionStatus(entry, status, summary) {
    entry.status = status;
    if (summary !== undefined) entry.summary = summary;
  }

  function requestAction(params) {
    var declared = state.seed.actions || {};
    if (!Object.prototype.hasOwnProperty.call(declared, params.action)) {
      return failure('INVALID_ARGUMENT', 'The revision does not declare the action ' + params.action + '.');
    }
    if (!state.seed.permissions || state.seed.permissions.publish !== true) {
      return failure('PERMISSION_DENIED', 'Running actions needs Can edit access to this space.');
    }
    var previous = params.operationId ? own(state.actionIds, params.operationId) : null;
    if (previous) {
      if (previous.digest !== actionDigest(params)) {
        return failure('CONFLICT', 'That operation ID was already used for a different request.');
      }
      // The first receipt, as sdk.md documents for a retried request.
      return { result: clone(previous.receipt) };
    }
    state.actionCounter += 1;
    var actionId = 'action-' + state.actionCounter;
    var entry = {
      id: actionId,
      action: params.action,
      params: params.params || {},
      status: 'pending',
      summary: null,
      requestedAt: now(),
    };
    state.actions.push(entry);
    var receipt = { actionId: actionId, id: actionId, delivery: 'sent' };
    if (params.operationId) {
      state.actionIds[params.operationId] = { digest: actionDigest(params), receipt: receipt };
    }
    var outcome = state.outcomes[params.action] || declared[params.action] || {};
    var delay = typeof outcome.delayMs === 'number' ? outcome.delayMs : 1200;
    later(200, function () { if (entry.status === 'pending') setActionStatus(entry, 'running'); });
    if (outcome.outcome !== 'hang') {
      later(delay, function () {
        if (outcome.outcome === 'failed') {
          setActionStatus(entry, 'failed', outcome.summary || 'The synthetic action failed.');
        } else {
          setActionStatus(entry, 'done', outcome.summary || 'Synthetic summary.');
        }
      });
    }
    return { result: clone(receipt) };
  }

  // Named IDs answer in request order, and an unknown ID is a not_found item (as the service
  // answers it), so a page watching that ID settles. With no IDs, the viewer's recent actions.
  function progressFor(params) {
    var ids = params.actionIds || [];
    if (ids.length === 0) {
      return { result: { items: state.actions.slice(-MAX_ACTION_PROGRESS_ITEMS).map(actionProgress) } };
    }
    var items = [];
    ids.forEach(function (id, index) {
      if (ids.indexOf(id) !== index) return; // a repeated ID is answered once
      var entry = state.actions.filter(function (item) { return item.id === id; })[0];
      items.push(entry ? actionProgress(entry) : {
        id: id, status: 'not_found', reason: null, action: null, params: null, summary: null,
        sessionId: null, sessionIds: [], requestedAt: null,
      });
    });
    return { result: { items: items } };
  }

  function dispatch(message) {
    var method = message.method;
    var params = message.params || {};
    var outcome;
    var rule = takeFailure(method);
    if (rule) {
      if (rule.appliedButLost && (method.indexOf('data.v1.') === 0 || method === 'agent.v1.request')) {
        var applied = method === 'agent.v1.request' ? requestAction(params) : writeOrRead(method, params);
        if (applied && applied.result !== undefined) {
          return failure(rule.code, rule.message || 'The response was lost.', { mayHaveApplied: true });
        }
      }
      return failure(rule.code, rule.message || 'Injected failure.', { mayHaveApplied: rule.mayHaveApplied === true });
    }
    outcome = writeOrRead(method, params);
    return outcome;
  }

  // Seeded tickets: { stages: [{id, name, outcome}], items: [{..., stageId, updatedAgoSeconds}] }.
  // Like the real host, a read fails while the space is hidden (UNAVAILABLE) or declined.
  function ticketsRead(method, params) {
    if (state.hidden) {
      return failure('UNAVAILABLE', 'Show this space to read tickets.');
    }
    if (state.ticketConsent === 'denied') {
      return failure('PERMISSION_DENIED', 'The viewer did not allow this space to read tickets.');
    }
    var seeded = state.seed.tickets || { stages: [], items: [] };
    var stamp = Math.floor(Date.now() / 1000);
    var items = (seeded.items || []).map(function (item, index) {
      var out = clone(item);
      out.id = out.id || 'ticket-' + (index + 1);
      out.number = out.number === undefined ? index + 1 : out.number;
      out.needsInput = out.needsInput === true;
      out.assignee = out.assignee || null;
      out.ownedByViewer = out.ownedByViewer === true;
      out.ownerKey = out.ownerKey || null;
      out.updatedAt = stamp - (out.updatedAgoSeconds || 0);
      delete out.updatedAgoSeconds;
      // Pages are newest-created first, as the server's are; seed order stands in for creation
      // order unless an item gives createdAgoSeconds.
      out.createdOrder = out.createdAgoSeconds === undefined ? index : out.createdAgoSeconds;
      delete out.createdAgoSeconds;
      return out;
    }).sort(function (a, b) { return a.createdOrder - b.createdOrder; });
    if (method === 'tickets.v1.summary') {
      return { result: { stages: (seeded.stages || []).map(function (stage) {
        return {
          id: stage.id, name: stage.name, outcome: stage.outcome || null,
          count: items.filter(function (item) { return item.stageId === stage.id; }).length,
          more: false,
        };
      }) } };
    }
    var matching = items.filter(function (item) { return !params.stageId || item.stageId === params.stageId; });
    var start = params.cursor ? Number(params.cursor) : 0;
    var limit = Math.min(params.limit || TICKET_PAGE_LIMIT, TICKET_PAGE_LIMIT);
    var next = start + limit < matching.length ? String(start + limit) : null;
    var page = matching.slice(start, start + limit).map(function (item) {
      var out = clone(item);
      delete out.createdOrder;
      return out;
    });
    return { result: { items: page, nextCursor: next } };
  }

  function writeOrRead(method, params) {
    switch (method) {
      case 'data.v1.get': {
        var found = findDocument(params.collection, params.id);
        return { result: found ? documentOf(params.collection, found) : null };
      }
      case 'data.v1.list': {
        var start = params.cursor ? Number(params.cursor) : 0;
        return { result: pageOf(params.collection, start, params.limit || PAGE_LIMIT) };
      }
      case 'data.v1.changes': {
        if (params.since === undefined) {
          return { result: { cursor: String(state.changeSeq), changed: [], resync: false, more: false } };
        }
        var since = Number(params.since);
        var changed = [];
        state.changes.forEach(function (change) {
          if (change.seq > since && changed.indexOf(change.collection) === -1) changed.push(change.collection);
        });
        return { result: { cursor: String(state.changeSeq), changed: changed, resync: false, more: false } };
      }
      case 'data.v1.create':
      case 'data.v1.replace':
      case 'data.v1.delete':
        return writeDocument(method, params);
      case 'agent.v1.request':
        return requestAction(params);
      case 'agent.v1.progress':
        return progressFor(params);
      case 'sessions.v1.list':
        return { result: { items: sessionsOf(state.seed), nextCursor: null } };
      case 'sessions.v1.pendingInput':
        return { result: { items: clone(state.seed.pendingInput || []) } };
      case 'sessions.v1.showPendingInput':
        return { result: { answered: false } };
      case 'tickets.v1.summary':
      case 'tickets.v1.list':
        return ticketsRead(method, params);
      case 'navigation.v1.newSession':
      case 'navigation.v1.openSession':
      case 'navigation.v1.newAutomation':
      case 'navigation.v1.openUrl':
        state.navigations.push({ method: method, params: clone(params), at: now() });
        return { result: { opened: true } };
      case 'ui.v1.selection':
        return { result: null };
      default:
        return failure('UNSUPPORTED', 'The preview host does not implement ' + method + '.');
    }
  }

  // A request stops counting as pending exactly once: when it is answered or when it is cancelled.
  function settle(id) {
    var method = state.counted[id];
    if (method === undefined) return;
    delete state.counted[id];
    state.pendingByMethod[method] -= 1;
  }

  function run(message) {
    if (state.cancelled[message.id]) return;
    var outcome = dispatch(message);
    state.log.push({
      at: now(),
      method: message.method,
      ok: !outcome.failed,
      code: outcome.failed ? outcome.error.code : null,
    });
    if (state.cancelled[message.id]) return;
    settle(message.id);
    reply(message.id, outcome);
  }

  function handlePortMessage(event) {
    var message = event.data;
    if (!message || message.v !== 1) return;
    if (message.kind === 'cancel') {
      state.cancelled[message.id] = true;
      settle(message.id);
      state.held = state.held.filter(function (item) { return item.id !== message.id; });
      return;
    }
    if (message.kind !== 'request') return;
    state.received.push({ at: now(), method: message.method });
    state.counted[message.id] = message.method;
    state.pendingByMethod[message.method] = (state.pendingByMethod[message.method] || 0) + 1;
    state.peakByMethod[message.method] = Math.max(
      state.peakByMethod[message.method] || 0, state.pendingByMethod[message.method]);
    if (state.holdNext && state.holdNext.method === message.method && state.holdNext.count > 0) {
      state.holdNext.count -= 1;
      state.held.push(message);
      return;
    }
    if (state.hold) {
      state.held.push(message);
      return;
    }
    if (state.latencyMs > 0) {
      later(state.latencyMs, function () { run(message); });
    } else {
      run(message);
    }
  }

  function onWindowMessage(event) {
    var data = event.data;
    if (!data || typeof data !== 'object' || !state.contract) return;
    var types = state.contract.bootstrapConfig;
    if (!state.frameElement || event.source !== state.frameElement.contentWindow) return;
    if (data.frameId !== state.frameId || data.nonce !== state.nonce) return;
    if (data.type === types.helloType && !state.connected) {
      var channel = new MessageChannel();
      state.port = channel.port1;
      channel.port1.onmessage = handlePortMessage;
      state.connected = true;
      state.frameElement.contentWindow.postMessage(
        { type: types.connectType, frameId: state.frameId, nonce: state.nonce },
        '*',
        [channel.port2],
      );
      channel.port1.postMessage({ v: 1, kind: 'init', context: state.context });
    } else if (data.type === types.reportType) {
      state.reports.push({ at: now(), category: data.category, detail: data.detail });
    } else if (data.type === types.leavingType) {
      state.reports.push({ at: now(), category: 'leaving', detail: null });
    }
  }

  function mount(options) {
    state.contract = options.contract;
    state.frameId = options.frameId;
    state.nonce = options.nonce;
    state.context = options.context;
    state.seed = options.seed || {};
    seedCollections(state.seed);
    state.hidden = options.context && options.context.hidden === true;
    state.ticketConsent = state.seed.ticketConsent === 'denied' ? 'denied' : 'granted';
    if (options.context) {
      options.context.cachedReads = cachedReadsFor(state.seed);
    }
    window.addEventListener('message', onWindowMessage);
    var frame = document.createElement('iframe');
    frame.id = options.frameId;
    frame.title = 'Space content';
    frame.setAttribute('sandbox', options.contract.sandbox);
    frame.setAttribute('allow', '');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.style.cssText = 'border:0;width:100%;display:block;height:100vh';
    frame.srcdoc = options.srcdoc;
    document.body.appendChild(frame);
    state.frameElement = frame;
  }

  window.OmnigentPreviewHost = {
    mount: mount,
    configure: function (settings) {
      if (typeof settings.latencyMs === 'number') state.latencyMs = settings.latencyMs;
      if (Array.isArray(settings.failures)) {
        settings.failures.forEach(function (rule) {
          var count = rule.count === undefined ? 1 : rule.count;
          if (typeof count !== 'number' || !(count >= 1)) {
            throw new Error('a failure rule count must be at least 1');
          }
          state.failures.push({
            method: rule.method, code: rule.code, count: count,
            message: rule.message, appliedButLost: rule.appliedButLost === true,
          });
        });
      }
      if (settings.tickets) {
        // Replaces the seeded tickets, so a test can change what later reads see.
        state.seed.tickets = clone(settings.tickets);
      }
      if (typeof settings.hidden === 'boolean') {
        state.hidden = settings.hidden;
        if (state.port) state.port.postMessage({ v: 1, kind: 'event', event: 'ui.visibility', hidden: settings.hidden });
      }
      if (settings.ticketConsent === 'granted' || settings.ticketConsent === 'denied') {
        state.ticketConsent = settings.ticketConsent;
      }
      if (settings.holdNext) {
        // Holds the next `count` requests of `method` until release(); others are answered at once.
        state.holdNext = { method: settings.holdNext.method, count: settings.holdNext.count };
      }
      if (typeof settings.hold === 'boolean') {
        state.hold = settings.hold;
        if (!state.hold) window.OmnigentPreviewHost.release();
      }
      if (settings.outcomes) {
        Object.keys(settings.outcomes).forEach(function (action) {
          state.outcomes[action] = settings.outcomes[action];
        });
      }
      if (settings.theme && state.port) {
        state.port.postMessage({ v: 1, kind: 'event', event: 'ui.theme', theme: settings.theme });
      }
      if (typeof settings.height === 'number' && state.frameElement) {
        state.frameElement.style.height = settings.height + 'px';
      }
    },
    // Delivers the held answers. Holding stops here unless `keepHolding` asks to keep it on.
    release: function (options) {
      if (!(options && options.keepHolding === true)) state.hold = false;
      var held = state.held;
      state.held = [];
      held.forEach(function (message) {
        if (state.latencyMs > 0) later(state.latencyMs, function () { run(message); });
        else run(message);
      });
    },
    connected: function () { return state.connected; },
    log: function () { return clone(state.log); },
    reports: function () { return clone(state.reports); },
    navigations: function () { return clone(state.navigations); },
    received: function () { return clone(state.received); },
    // The most requests of `method` that were unanswered at once.
    peakPending: function (method) { return state.peakByMethod[method] || 0; },
    state: function () {
      var out = {};
      Object.keys(state.collections).forEach(function (name) {
        out[name] = state.collections[name].map(function (doc) { return documentOf(name, doc); });
      });
      return out;
    },
  };
})();
