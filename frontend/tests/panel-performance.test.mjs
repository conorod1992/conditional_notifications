import assert from "node:assert/strict";
import test from "node:test";

globalThis.HTMLElement = class {};
const registry = new Map();
globalThis.customElements = {
  get: (name) => registry.get(name),
  define: (name, value) => registry.set(name, value),
  whenDefined: () => new Promise(() => {}),
};

const { patchRecords, applyHistoryPage, effectiveDelivery } =
  await import("../../custom_components/conditional_notifications/frontend/conditional-notifications-panel-performance.js");

test("live record payloads patch one record without requiring a list refresh", () => {
  const records = [
    { id: "a", name: "A", updated_at: "2026-09-02T09:00:00+00:00" },
    { id: "b", name: "B", updated_at: "2026-09-02T10:00:00+00:00" },
  ];
  const result = patchRecords(records, {
    event: "updated",
    notification_id: "a",
    record: {
      id: "a",
      name: "A changed",
      updated_at: "2026-09-02T11:00:00+00:00",
    },
  });

  assert.equal(result.requiresRefresh, false);
  assert.deepEqual(
    result.records.map((item) => item.id),
    ["a", "b"],
  );
  assert.equal(result.records[0].name, "A changed");
  assert.equal(records[0].name, "A");
});

test("delete payload removes the record even though the backend includes its final snapshot", () => {
  const result = patchRecords([{ id: "a" }, { id: "b" }], {
    event: "deleted",
    notification_id: "a",
    record: { id: "a" },
  });
  assert.equal(result.requiresRefresh, false);
  assert.deepEqual(result.records, [{ id: "b" }]);
});

test("reload and malformed payloads fail safe to a full refresh", () => {
  const records = [{ id: "a" }];
  assert.equal(
    patchRecords(records, { event: "reloaded" }).requiresRefresh,
    true,
  );
  assert.equal(
    patchRecords(records, { event: "updated" }).requiresRefresh,
    true,
  );
});

test("history merges new and older pages, trims retention and rebases a missing cursor", () => {
  const panel = {};
  const page = (ids, total, reset = false) => ({
    items: ids.map((id) => ({ id })),
    total,
    reset,
  });
  applyHistoryPage(panel, page(["d", "c"], 4), {});
  assert.equal(panel.historyCursor, "c");
  applyHistoryPage(panel, page(["e"], 5), { since: "d" });
  assert.equal(panel.historyCursor, "c");
  applyHistoryPage(panel, page(["b", "a"], 5), { before: "c" });
  assert.deepEqual(
    panel.history.map((row) => row.id),
    ["e", "d", "c", "b", "a"],
  );
  assert.equal(panel.historyCursor, null);
  applyHistoryPage(panel, page(["f"], 5), { since: "e" });
  assert.deepEqual(
    panel.history.map((row) => row.id),
    ["f", "e", "d", "c", "b"],
  );
  applyHistoryPage(panel, page(["z"], 1, true), { since: "f" });
  assert.deepEqual(panel.history, [{ id: "z" }]);
  assert.equal(panel.historyTotal, 1);
});

test("delivery preview distinguishes inherited, unavailable and deduplicated targets", () => {
  const definition = { delivery: { use_defaults: true } };
  const preferences = {
    delivery: { notify_services: ["phone", "notify.phone"] },
  };
  assert.match(
    effectiveDelivery(definition, preferences, false).warning,
    /No usable/,
  );
  assert.deepEqual(effectiveDelivery(definition, preferences, true), {
    destinations: "notify.phone",
  });
  assert.match(
    effectiveDelivery(definition, { delivery: {} }, true).warning,
    /No delivery target/,
  );
  const own = {
    delivery: {
      use_defaults: false,
      notify_entities: ["notify.a", "notify.a"],
    },
  };
  assert.equal(
    effectiveDelivery(own, preferences, false).destinations,
    "notify.a",
  );
});

test("delivery preview matches Home Assistant service casing and ignores malformed names", () => {
  const definition = {
    delivery: {
      use_defaults: false,
      notify_services: ["Phone", "notify.PHONE", "notify.phone"],
    },
  };
  assert.deepEqual(effectiveDelivery(definition, {}, true), {
    destinations: "notify.phone",
  });
  definition.delivery.notify_services = [
    "notify.",
    "Bad service",
    "notify.too.many",
  ];
  const preview = effectiveDelivery(definition, {}, true);
  assert.equal(preview.destinations, "None");
  assert.match(preview.warning, /invalid.*service/i);
});
