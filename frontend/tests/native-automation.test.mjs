import assert from "node:assert/strict";
import test from "node:test";

globalThis.HTMLElement = class {};
const registry = new Map();
globalThis.customElements = {
  get: name => registry.get(name),
  define: (name, value) => registry.set(name, value),
  whenDefined: () => new Promise(() => {}),
};

const {
  constrainNativeAutomationTree,
  ensureNativeAutomationTranslations,
  mergeNativeConditions,
  mergeNativeTriggers,
  simpleCurrentStateCandidate,
  syncNativeAutomationSelectorValue,
  toNativeCondition,
  toNativeTrigger,
} = await import("../../custom_components/conditional_notifications/frontend/conditional-notifications-panel-native-automation.js");

test("legacy triggers convert to native HA syntax without changing named triggers", () => {
  assert.deepEqual(
    toNativeTrigger({
      type:"state",
      entity_id:"binary_sensor.door",
      from:"off",
      to:"on",
      for:30,
    }),
    {
      trigger:"state",
      entity_id:"binary_sensor.door",
      from:"off",
      to:"on",
      for:30,
    },
  );
  assert.deepEqual(
    toNativeTrigger({
      type:"zone",
      entity_id:"person.conor",
      zone_entity_id:"zone.home",
      event:"enter",
    }),
    {
      trigger:"zone",
      entity_id:"person.conor",
      zone:"zone.home",
      event:"enter",
    },
  );
  assert.equal(toNativeTrigger({type:"named",trigger_id:"external"}), null);
});

test("legacy conditions convert to HA conditions including negation and weekdays", () => {
  assert.deepEqual(
    toNativeCondition({
      type:"state",
      entity_id:"person.conor",
      state:"home",
      negate:true,
    }),
    {
      condition:"not",
      conditions:[{condition:"state",entity_id:"person.conor",state:"home"}],
    },
  );
  assert.deepEqual(
    toNativeCondition({
      type:"time",
      after:"09:00",
      before:"17:00",
      weekdays:["monday","friday"],
    }),
    {
      condition:"time",
      after:"09:00",
      before:"17:00",
      weekday:["mon","fri"],
    },
  );
});

test("native editor changes preserve external trigger slots", () => {
  const existing = [
    {type:"named",trigger_id:"before"},
    {type:"state",entity_id:"binary_sensor.old",to:"on"},
    {type:"named",trigger_id:"after"},
  ];
  const replacement = [
    {trigger:"time",at:"08:00:00"},
    {trigger:"sun",event:"sunset"},
  ];
  assert.deepEqual(mergeNativeTriggers(existing,replacement),[
    {type:"named",trigger_id:"before"},
    {trigger:"time",at:"08:00:00"},
    {type:"named",trigger_id:"after"},
    {trigger:"sun",event:"sunset"},
  ]);
});

test("current-state option is limited to simple state triggers", () => {
  assert.equal(simpleCurrentStateCandidate({type:"state",entity_id:"binary_sensor.door",to:"on"}),true);
  assert.equal(simpleCurrentStateCandidate({trigger:"state",entity_id:"binary_sensor.door",to:["on","off"]}),false);
  assert.equal(simpleCurrentStateCandidate({trigger:"time",at:"08:00:00"}),false);
});

test("already-native trigger groups are preserved for backend OR semantics", () => {
  const group = {
    triggers:[
      {trigger:"state",entity_id:"binary_sensor.a",to:"on"},
      {trigger:"state",entity_id:"binary_sensor.b",to:"on"},
    ],
  };
  assert.deepEqual(toNativeTrigger(group),group);
  assert.notEqual(toNativeTrigger(group),group);
});


test("native HA selectors receive emitted values back immediately", () => {
  const selector = {value:undefined};
  const emitted = [{trigger:"time",at:"08:00:00"}];

  syncNativeAutomationSelectorValue(selector, emitted);

  assert.deepEqual(selector.value, emitted);
  assert.notEqual(selector.value, emitted);
  emitted[0].at = "09:00:00";
  assert.equal(selector.value[0].at, "08:00:00");
});


test("native field edits keep HA's already-updated automation list instance", () => {
  const renderedValue = [{trigger:"state",entity_id:"light.kitchen",to:"on"}];
  let renderedAssignments = 0;
  const list = {
    localName:"ha-automation-trigger",
    get triggers() { return renderedValue; },
    set triggers(_value) { renderedAssignments += 1; },
    shadowRoot:null,
  };
  const specialized = {
    localName:"ha-selector-trigger",
    shadowRoot:{querySelectorAll:() => [list]},
  };
  const selectorValue = [{trigger:"state",entity_id:"light.kitchen",to:"off"}];
  const selector = {
    value:selectorValue,
    shadowRoot:{querySelectorAll:() => [specialized]},
  };

  syncNativeAutomationSelectorValue(selector, renderedValue);

  assert.equal(selector.value, selectorValue);
  assert.deepEqual(selector.value, renderedValue);
  assert.equal(renderedAssignments, 0);
});

test("native automation translations load once before the editor opens", async () => {
  let calls = 0;
  let finishLoad;
  const pending = new Promise(resolve => { finishLoad = resolve; });
  const instance = {
    hass:{
      loadFragmentTranslation:key => {
        calls += 1;
        assert.equal(key, "config");
        return pending;
      },
    },
  };

  const first = ensureNativeAutomationTranslations(instance);
  const second = ensureNativeAutomationTranslations(instance);
  assert.equal(first, second);
  assert.equal(calls, 1);

  finishLoad();
  await first;
  await ensureNativeAutomationTranslations(instance);
  assert.equal(calls, 1);
});


test("embedded native automation hosts are constrained to their container", () => {
  const card = {localName:"ha-card", style:{}, shadowRoot:null};
  const ignored = {localName:"span", style:{}, shadowRoot:null};
  const nestedRoot = {querySelectorAll:() => [card, ignored]};
  const row = {localName:"ha-automation-trigger-row", style:{}, shadowRoot:nestedRoot};
  const root = {querySelectorAll:() => [row]};

  constrainNativeAutomationTree(root);

  assert.equal(row.style.minWidth, "0");
  assert.equal(row.style.maxWidth, "100%");
  assert.equal(row.style.width, "100%");
  assert.equal(row.style.boxSizing, "border-box");
  assert.equal(card.style.maxWidth, "100%");
  assert.deepEqual(ignored.style, {});
});

test("HA platform trigger and condition gutters are neutralized", () => {
  const triggerPlatform = {
    localName:"ha-automation-trigger-platform",
    style:{},
    shadowRoot:null,
    getRootNode:() => ({host:{localName:"ha-automation-trigger-editor"}}),
  };
  const conditionPlatform = {
    localName:"ha-automation-condition-platform",
    style:{},
    shadowRoot:null,
    getRootNode:() => ({host:{localName:"ha-automation-condition-editor"}}),
  };
  const ignored = {localName:"span", style:{}, shadowRoot:null};
  const root = {querySelectorAll:() => [triggerPlatform, conditionPlatform, ignored]};

  constrainNativeAutomationTree(root);

  assert.equal(triggerPlatform.style.marginInline, "8px");
  assert.equal(conditionPlatform.style.marginInline, "8px");
  assert.deepEqual(ignored.style, {});
});

test("structural condition changes rerender when HA shares the selector array", () => {
  const shared = [{condition:"state",entity_id:"light.kitchen",state:"on"}];
  let renderedValue = shared;
  let renderedAssignments = 0;
  const list = {
    localName:"ha-automation-condition",
    get conditions() { return renderedValue; },
    set conditions(value) {
      renderedAssignments += 1;
      renderedValue = value;
    },
    shadowRoot:null,
  };
  const specialized = {
    localName:"ha-selector-condition",
    shadowRoot:{querySelectorAll:() => [list]},
  };
  const selector = {
    value:shared,
    shadowRoot:{querySelectorAll:() => [specialized]},
  };
  const emitted = [
    {condition:"state",entity_id:"light.kitchen",state:"on"},
    {condition:"time",after:"08:00:00"},
  ];

  syncNativeAutomationSelectorValue(selector, emitted);

  assert.equal(renderedAssignments, 1);
  assert.deepEqual(selector.value, emitted);
  assert.deepEqual(renderedValue, emitted);
  assert.notEqual(renderedValue, selector.value);
});


test("reordered and repeated rows keep their original dialect one time each", () => {
  const door = { type: "state", entity_id: "binary_sensor.door", to: "on" };
  const freezer = { type: "numeric_state", entity_id: "sensor.cold", above: -5 };
  const named = { type: "named", trigger_id: "external" };
  const nativeDoor = toNativeTrigger(door);
  const nativeFreezer = toNativeTrigger(freezer);
  const edited = { ...nativeDoor, to: "off" };
  const reordered = { above: -5, entity_id: "sensor.cold", trigger: "numeric_state" };
  const result = mergeNativeTriggers(
    [door, named, freezer, nativeDoor],
    [reordered, edited, nativeDoor, nativeFreezer],
  );
  assert.deepEqual(result, [freezer, named, edited, nativeDoor, nativeFreezer]);
  assert.equal(result[1], named);
  assert.notEqual(result[2], edited);
  assert.deepEqual(mergeNativeTriggers([door, named, freezer], [nativeFreezer]), [freezer, named]);
});

test("only edited condition rows adopt native syntax", () => {
  const day = { type: "time", after: "09:00", weekdays: ["monday"] };
  const away = { type: "state", entity_id: "person.owner", state: "home", negate: true };
  const edited = { ...toNativeCondition(day), after: "10:00" };
  const result = mergeNativeConditions([day, away], [toNativeCondition(away), edited]);
  assert.deepEqual(result, [away, edited]);
  assert.deepEqual(mergeNativeConditions(result, [edited]), [edited]);
});

test("immediate matching accepts exactly one available entity and a static positive rule", () => {
  const trigger = { trigger: "state", entity_id: ["binary_sensor.a"], to: "on" };
  assert.equal(simpleCurrentStateCandidate(trigger), true);
  assert.equal(simpleCurrentStateCandidate({ ...trigger, enabled: false }), false);
  assert.equal(simpleCurrentStateCandidate({ ...trigger, entity_id: ["binary_sensor.a", "binary_sensor.b"] }), false);
  assert.equal(simpleCurrentStateCandidate({ ...trigger, not_from: "off" }), false);
});
