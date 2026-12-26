import assert from "node:assert/strict";
import test from "node:test";

globalThis.HTMLElement = class {};
globalThis.customElements = { get: () => undefined, define: () => {} };

const { ConditionalNotificationsPanel } =
  await import("../../custom_components/conditional_notifications/frontend/conditional-notifications-panel-performance.js");
const panel = ConditionalNotificationsPanel.prototype;

function contextWith(overrides = {}) {
  const { hass, ...rest } = overrides;
  const context = Object.assign(
    Object.create(panel),
    {
      records: [],
      history: [],
      search: "",
      loading: true,
      loaded: false,
      render() {},
      loadPanelMetadata() {},
      showToast(message) {
        this.toastMessage = message;
      },
    },
    rest,
  );
  if (hass !== undefined) {
    // Tests exercise lifecycle methods directly; bypass the real custom-element
    // setter unless a test specifically covers the Home Assistant bootstrap path.
    Object.defineProperty(context, "hass", {
      value: hass,
      writable: true,
      configurable: true,
    });
  }
  return context;
}

function connection(overrides = {}) {
  return {
    addEventListener() {},
    removeEventListener() {},
    subscribeMessage: async () => () => {},
    ...overrides,
  };
}

test("Home Assistant property batching starts the first load", async () => {
  const wsCalls = [];
  const currentConnection = connection();
  const context = contextWith({
    shadowRoot: { querySelectorAll: () => [] },
  });

  context.setProperties({
    panel: { url_path: "conditional-notifications" },
    hass: {
      connection: currentConnection,
      callWS: async ({ type }) => {
        wsCalls.push(type);
        return type.endsWith("/list")
          ? [{ id: "one" }]
          : [{ event: "created" }];
      },
    },
    narrow: false,
    route: { path: "/conditional-notifications" },
  });

  assert.ok(
    context.loadPromise,
    "initial Home Assistant property batch should start loading",
  );
  await context.loadPromise;
  assert.equal(context.loaded, true);
  assert.equal(context.loading, false);
  assert.deepEqual(wsCalls, ["conditional_notifications/list"]);
});

test("direct hass assignment uses the same bootstrap path", async () => {
  const currentConnection = connection();
  const context = contextWith({
    shadowRoot: { querySelectorAll: () => [] },
  });

  context.hass = {
    connection: currentConnection,
    callWS: async ({ type }) => (type.endsWith("/list") ? [{ id: "one" }] : []),
  };

  assert.ok(context.loadPromise);
  await context.loadPromise;
  assert.equal(context.loaded, true);
});

test("initial data load does not wait for the live subscription", async () => {
  let resolveSubscription;
  const currentConnection = connection({
    subscribeMessage: () =>
      new Promise((resolve) => {
        resolveSubscription = resolve;
      }),
  });
  const context = contextWith({
    hass: {
      connection: currentConnection,
      callWS: async ({ type }) =>
        type.endsWith("/list") ? [{ id: "one" }] : [{ event: "created" }],
    },
  });

  await context.load();

  assert.equal(context.loaded, true);
  assert.equal(context.loading, false);
  assert.deepEqual(context.records, [{ id: "one" }]);
  assert.deepEqual(
    context.history,
    [],
    "history is loaded only when requested",
  );
  assert.ok(
    context.subscriptionPromise,
    "subscription should continue independently",
  );

  resolveSubscription(() => {});
  await context.subscriptionPromise;
});

test("failed initial data load becomes retryable instead of staying on skeletons", async () => {
  const currentConnection = connection();
  const context = contextWith({
    hass: {
      connection: currentConnection,
      callWS: async () => {
        throw new Error("socket unavailable");
      },
    },
  });

  await context.load();

  assert.equal(context.loaded, false);
  assert.equal(context.loading, false);
  assert.match(context.loadError, /socket unavailable/);
});

test("connection ready supersedes a stale initial load", async () => {
  const staleLoad = new Promise(() => {});
  const currentConnection = connection();
  const context = contextWith({
    loadPromise: staleLoad,
    loadGeneration: 1,
    hass: {
      connection: currentConnection,
      callWS: async ({ type }) =>
        type.endsWith("/list") ? [{ id: "fresh" }] : [{ event: "fresh" }],
    },
  });

  await context.handleConnectionReady();

  assert.equal(context.loaded, true);
  assert.deepEqual(context.records, [{ id: "fresh" }]);
  assert.deepEqual(context.history, [], "reconnection keeps history lazy");
});

test("connection ready supersedes a stale refresh and restores live updates", async () => {
  const staleRefresh = new Promise(() => {});
  let subscriptions = 0;
  const currentConnection = connection({
    subscribeMessage: async () => {
      subscriptions += 1;
      return () => {};
    },
  });
  const context = contextWith({
    loaded: true,
    refreshPromise: staleRefresh,
    refreshGeneration: 3,
    records: [{ id: "old" }],
    hass: {
      connection: currentConnection,
      callWS: async ({ type }) =>
        type.endsWith("/list") ? [{ id: "fresh" }] : [{ event: "fresh" }],
    },
  });

  await context.handleConnectionReady();

  assert.deepEqual(context.records, [{ id: "fresh" }]);
  assert.equal(subscriptions, 1);
  assert.equal(typeof context.unsubscribe, "function");
});

test("refresh failures preserve the last good data and are handled", async () => {
  const previousRecords = [{ id: "existing" }];
  const previousHistory = [{ event: "existing" }];
  const currentConnection = connection();
  const context = contextWith({
    records: previousRecords,
    history: previousHistory,
    loaded: true,
    hass: {
      connection: currentConnection,
      callWS: async () => {
        throw new Error("temporary disconnect");
      },
    },
  });

  await context.refresh();

  assert.equal(context.records, previousRecords);
  assert.equal(context.history, previousHistory);
  assert.match(context.toastMessage, /temporary disconnect/);
});

test("ready listener follows the active Home Assistant connection", () => {
  const calls = [];
  const first = {
    addEventListener: (name, handler) =>
      calls.push(["add-first", name, handler]),
    removeEventListener: (name, handler) =>
      calls.push(["remove-first", name, handler]),
  };
  const second = {
    addEventListener: (name, handler) =>
      calls.push(["add-second", name, handler]),
    removeEventListener: (name, handler) =>
      calls.push(["remove-second", name, handler]),
  };
  const context = contextWith({ hass: { connection: first } });

  context.attachConnectionReadyListener();
  context.attachConnectionReadyListener();
  context.hass = { connection: second };
  context.attachConnectionReadyListener();
  context.detachConnectionReadyListener();

  assert.deepEqual(
    calls.map(([action, name]) => [action, name]),
    [
      ["add-first", "ready"],
      ["remove-first", "ready"],
      ["add-second", "ready"],
      ["remove-second", "ready"],
    ],
  );
});

test("refresh keeps the canonical record list complete while searching", async () => {
  const calls = [];
  const currentConnection = connection();
  const context = contextWith({
    loaded: true,
    search: "door",
    hass: {
      connection: currentConnection,
      callWS: async (payload) => {
        calls.push(payload);
        return payload.type.endsWith("/list")
          ? [{ id: "door" }, { id: "window" }]
          : [];
      },
    },
  });

  await context.refresh();

  assert.deepEqual(calls[0], { type: "conditional_notifications/list" });
  assert.deepEqual(context.records, [{ id: "door" }, { id: "window" }]);
});

test("unchanged narrow property batches do not rebuild an open editor", () => {
  let renders = 0;
  const context = contextWith({
    _narrow: false,
    loaded: true,
    render() {
      renders += 1;
    },
    shadowRoot: { querySelectorAll: () => [] },
  });

  context.setProperties({ narrow: false });
  assert.equal(renders, 0);
  context.setProperties({ narrow: true });
  assert.equal(renders, 1);
});

test("late list responses cannot replace a live change or restore a deleted record", async () => {
  for (const operation of ["load", "refresh"]) {
    const { promise, resolve } = Promise.withResolvers();
    const context = contextWith({
      hass: { connection: connection(), callWS: () => promise },
    });
    const pending = context[operation]();
    context.applyLivePayload({
      event: "updated",
      record: { id: "a", revision: 2 },
    });
    context.applyLivePayload({ event: "deleted", notification_id: "b" });
    resolve([{ id: "a", revision: 1 }, { id: "b" }]);
    await pending;
    assert.deepEqual(context.records, [{ id: "a", revision: 2 }]);
  }
});

test("clearing history invalidates both in-flight pages and Details responses", async () => {
  const results = [];
  const context = contextWith({
    tab: "history",
    detailId: "a",
    hass: {
      connection: connection(),
      callWS: () => {
        const next = Promise.withResolvers();
        results.push(next);
        return next.promise;
      },
    },
  });
  const pending = [
    context.ensureHistoryLoaded(),
    context.loadDetailHistory("a"),
  ];
  context.applyLivePayload({ event: "history_cleared" });
  const empty = { items: [], total: 0 };
  results[2].resolve(empty);
  results[3].resolve(empty);
  await context.historyPromise;
  const stale = { items: [{ id: "old", notification_id: "a" }], total: 1 };
  results[0].resolve(stale);
  results[1].resolve(stale);
  await Promise.all(pending);
  assert.deepEqual(context.history, []);
  assert.deepEqual(context.detailHistory, []);
  assert.equal(context.historyTotal, 0);
});

test("a replacement subscription ignores messages from the old socket", async () => {
  const callbacks = [];
  const current = connection({
    subscribeMessage: async (receive) => {
      callbacks.push(receive);
      return () => {};
    },
  });
  const context = contextWith({
    loaded: true,
    hass: { connection: current, callWS: async () => [] },
  });
  await context.ensureSubscription();
  await context.handleConnectionReady();
  callbacks[1]({ event: "created", record: { id: "new" } });
  callbacks[0]({ event: "created", record: { id: "old" } });
  assert.deepEqual(context.records, [{ id: "new" }]);
});

test("a different signed-in user never inherits cached records, drafts, or repair responses", async () => {
  const { promise, resolve } = Promise.withResolvers();
  const context = contextWith({
    shadowRoot: { querySelectorAll: () => [] },
    _hass: {
      user: { id: "first" },
      connection: connection(),
      callWS: () => promise,
    },
    loaded: true,
    records: [{ id: "secret" }],
    history: [{ id: "old" }],
    editor: { id: "secret" },
    detailId: "secret",
    dirty: true,
    preferences: { private: true },
    quarantined: [{ id: "original" }],
    loadPanelMetadata: panel.loadPanelMetadata,
  });
  const old = context.loadPanelMetadata();
  context.hass = {
    user: { id: "second" },
    connection: connection(),
    callWS: async ({ type }) =>
      type.endsWith("/preferences") ? { private: false } : [],
  };
  assert.deepEqual(context.records, []);
  assert.deepEqual(context.history, []);
  assert.equal(context.editor, null);
  assert.equal(context.detailId, null);
  assert.equal(context.dirty, false);
  await context.loadPromise;
  await context.metadataPromise;
  resolve([{ id: "secret" }]);
  await old;
  assert.deepEqual(context.quarantined, []);
  assert.deepEqual(context.preferences, { private: false });
});

test("a deleted shared watch invalidates cached history even when viewing another tab", () => {
  const context = contextWith({
    tab: "active",
    history: [{ id: "shared" }],
    historyLoaded: true,
    records: [{ id: "shared" }],
    hass: { user: { id: "mine", is_admin: false }, connection: connection() },
  });
  context.applyLivePayload({
    event: "deleted",
    notification_id: "shared",
    owner_id: null,
  });
  assert.deepEqual(context.records, []);
  assert.deepEqual(context.history, []);
  assert.equal(context.historyLoaded, false);
});

test("a server reload supersedes an unfinished initial list and keeps live updates", async () => {
  const first = Promise.withResolvers();
  const second = Promise.withResolvers();
  const lists = [first, second];
  const context = contextWith({
    hass: { connection: connection(), callWS: () => lists.shift().promise },
  });
  const old = context.load();
  context.applyLivePayload({ event: "reloaded" });
  const replacement = context.refreshPromise || context.loadPromise;
  context.applyLivePayload({
    event: "updated",
    record: { id: "a", revision: 3 },
  });
  second.resolve([{ id: "a", revision: 2 }]);
  await replacement;
  first.resolve([{ id: "a", revision: 1 }, { id: "old" }]);
  await old;
  assert.equal(context.loading, false);
  assert.equal(context.loaded, true);
  assert.deepEqual(context.records, [{ id: "a", revision: 3 }]);
});

test("a fresh bootstrap invalidates a late refresh on the same socket", async () => {
  const old = Promise.withResolvers();
  let requests = 0;
  const context = contextWith({
    loaded: true,
    hass: {
      connection: connection(),
      callWS: () =>
        requests++ ? Promise.resolve([{ id: "current" }]) : old.promise,
    },
  });
  const stale = context.refresh();
  await context.load(true);
  old.resolve([{ id: "old" }]);
  await stale;
  assert.deepEqual(context.records, [{ id: "current" }]);
});

test("reconnect subscribes before the snapshot and releases the previous listener", async () => {
  const list = Promise.withResolvers();
  const listeners = new Set();
  const context = contextWith({
    loaded: true,
    hass: {
      connection: connection({
        subscribeMessage: async (cb) => {
          listeners.add(cb);
          return () => listeners.delete(cb);
        },
      }),
      callWS: () => list.promise,
    },
  });
  await context.ensureSubscription();
  const reconnected = context.handleConnectionReady();
  for (const receive of listeners)
    receive({ event: "created", record: { id: "new" } });
  list.resolve([]);
  await reconnected;
  assert.equal(listeners.size, 1);
  assert.deepEqual(context.records, [{ id: "new" }]);
});

test("an unavailable history page does not hide a successful list refresh", async () => {
  const context = contextWith({
    loaded: true,
    records: [{ id: "old" }],
    historyLoaded: true,
    history: [{ id: "saved" }],
    hass: {
      connection: connection(),
      callWS: async ({ type }) => {
        if (type.endsWith("/history")) throw new Error("history offline");
        return [{ id: "new" }];
      },
    },
  });
  await context.refresh();
  assert.deepEqual(context.records, [{ id: "new" }]);
  assert.deepEqual(context.history, [{ id: "saved" }]);
  assert.match(context.toastMessage, /history offline/);
});

test("an immediately rejected socket call cannot leave a completed load promise cached", async () => {
  let failed = true;
  const context = contextWith({
    hass: {
      connection: connection(),
      callWS: () => {
        if (failed) throw new Error("offline");
        return Promise.resolve([{ id: "retried" }]);
      },
    },
  });
  await context.load();
  assert.match(context.loadError, /offline/);
  failed = false;
  await context.load();
  assert.deepEqual(context.records, [{ id: "retried" }]);
});

test("synchronous disconnects during metadata and save stay retryable", async () => {
  let failed = true;
  const context = contextWith({
    hass: {
      connection: connection(),
      callWS: ({ type }) => {
        if (failed) throw new Error("offline");
        if (type.endsWith("/preferences"))
          return Promise.resolve({ loaded: true });
        return Promise.resolve([]);
      },
    },
    loadPanelMetadata: panel.loadPanelMetadata,
    validate: () => ({}),
    setEditorSavingState(value) {
      this.editorSaving = value;
    },
    closeEditor() {
      this.editor = null;
    },
    refresh: async () => {},
    updatePreview() {},
  });
  await context.loadPanelMetadata();
  assert.match(context.toastMessage, /offline/);
  context.editor = { definition: { triggers: [] } };
  await context.save();
  assert.equal(context.editorSaving, false);
  assert.ok(context.editor);
  failed = false;
  await context.loadPanelMetadata();
  await context.save();
  assert.deepEqual(context.preferences, { loaded: true });
  assert.equal(context.editor, null);
});

test("returning to History retries a failed update and retains the loaded rows", async () => {
  const calls = [];
  const context = contextWith({
    history: [{ id: "original" }],
    historyLoaded: true,
    hass: {
      connection: connection(),
      callWS: async (request) => {
        calls.push(request);
        if (calls.length === 1) throw new Error("offline");
        return { items: [{ id: "latest" }], total: 2 };
      },
    },
  });
  await context.ensureHistoryLoaded(true);
  assert.match(context.historyLoadError, /offline/);
  assert.deepEqual(context.history, [{ id: "original" }]);
  await context.ensureHistoryLoaded();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].since, "original");
  assert.deepEqual(context.history, [{ id: "latest" }, { id: "original" }]);
  assert.equal(context.historyLoadError, "");
});

test("reopening a watch removed while away avoids a stale history request", async () => {
  const requests = [];
  const context = contextWith({
    detailId: "gone",
    hass: {
      connection: connection(),
      callWS: async (request) => {
        requests.push(request.type);
        return [];
      },
    },
  });
  await context.load();
  assert.deepEqual(requests, ["conditional_notifications/list"]);
});
