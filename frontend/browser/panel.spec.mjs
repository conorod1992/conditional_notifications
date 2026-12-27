import { test, expect } from "@playwright/test";

const definition = (extra = {}) => ({
  name: "Door watch",
  triggers: [{ trigger: "state", entity_id: "binary_sensor.door", to: "on" }],
  conditions: [],
  title: "Door",
  message: "Opened",
  repeat_policy: "every",
  delivery: { use_defaults: true },
  ...extra,
});
const record = (id = "one", extra = {}) => ({
  id,
  name: extra.name || "Door watch",
  enabled: true,
  paused: false,
  status: "watching",
  revision: 1,
  notification_count: 0,
  currently_active: true,
  created_at: "2026-10-01T00:00:00Z",
  updated_at: "2026-10-01T00:00:00Z",
  definition: definition(extra),
});

test.beforeEach(async ({ page }) => {
  page.on("pageerror", (error) => {
    throw error;
  });
  await page.goto("/");
  await page.waitForFunction(() => typeof window.boot === "function");
});

async function boot(page, options = {}) {
  await page.evaluate((options) => window.boot(options), options);
  await expect(page.locator("#create")).toBeVisible();
  await expect(page.locator(".skeleton")).toHaveCount(0);
}
async function emit(page, id, value) {
  await page.evaluate(
    ({ id, value }) => {
      const selector = window.panel.shadowRoot.getElementById(id);
      selector.value = value;
      selector.dispatchEvent(
        new CustomEvent("value-changed", {
          detail: { value },
          bubbles: true,
          composed: true,
        }),
      );
    },
    { id, value },
  );
}

test("named rows keep their identity after a preceding native trigger is removed", async ({
  page,
}) => {
  const triggers = [
    { trigger: "state", entity_id: "binary_sensor.a", to: "on" },
    { trigger: "state", entity_id: "binary_sensor.b", to: "on" },
    { type: "named", trigger_id: "external_one" },
    { type: "named", trigger_id: "external_two" },
  ];
  await boot(page, { records: [record("one", { triggers })] });
  await page.locator('[data-edit="one"]').click();
  await emit(page, "native-ha-triggers", [triggers[1]]);
  await page.locator('[data-external-trigger-index="3"]').fill("changed_two");
  await page.locator('[data-remove-external-trigger="2"]').click();
  const names = await page.evaluate(() =>
    window.panel.editor.definition.triggers
      .filter((t) => t.type === "named")
      .map((t) => t.trigger_id),
  );
  expect(names).toEqual(["changed_two"]);
});

test("discarded resolution drafts cannot block the next notification", async ({
  page,
}) => {
  await boot(page, {
    records: [
      record("one", {
        resolve_when: {
          trigger: "state",
          entity_id: "binary_sensor.door",
          to: "off",
        },
      }),
      record("two", { name: "Other watch" }),
    ],
  });
  await page.locator('[data-edit="one"]').click();
  await emit(page, "native-ha-resolution", []);
  page.once("dialog", (dialog) => dialog.accept());
  await page.locator("#cancel-editor").click();
  await page.locator('[data-edit="two"]').click();
  await page.locator("#save-editor").click();
  await expect(page.locator("#save-editor")).toHaveCount(0);
  expect(
    await page.evaluate(() =>
      window.calls.some(
        (c) => c.type.endsWith("/update") && c.notification_id === "two",
      ),
    ),
  ).toBe(true);
});

test("untouched limited-count default is sent as three", async ({ page }) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.locator('input[value="limited"]').check();
  await expect(page.locator('[data-path="max_notifications"]')).toHaveValue(
    "3",
  );
  await page.locator("#save-editor").click();
  expect(
    await page.evaluate(
      () =>
        window.calls.find((c) => c.type.endsWith("/update")).changes
          .max_notifications,
    ),
  ).toBe(3);
});

test("keyboard actions invoke the button and card activation still opens details", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  const button = page.locator('.card [data-action="test"]');
  await button.focus();
  await page.keyboard.press("Enter");
  await expect
    .poll(() =>
      page.evaluate(
        () => window.calls.filter((c) => c.action === "test").length,
      ),
    )
    .toBe(1);
  await expect(page.locator(".detail-dialog")).toHaveCount(0);
  await page.locator(".card").focus();
  await page.keyboard.press("Enter");
  await expect(page.locator(".detail-dialog")).toBeVisible();
});

test("clearing a limited count stays visibly empty after another form change", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.locator('input[value="limited"]').check();
  await page.locator('[data-path="max_notifications"]').fill("");
  await page.locator('[data-path="delivery.use_defaults"]').uncheck();
  await expect(page.locator('[data-path="max_notifications"]')).toHaveValue("");
  await page.locator("#save-editor").click();
  await expect(page.locator(".editor-error-summary")).toContainText(
    "positive count",
  );
});

test("native edits update correlation and current-state eligibility immediately", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await expect(
    page.locator('#trigger-match-mode option[value="all_within"]'),
  ).toHaveJSProperty("disabled", true);
  await emit(page, "native-ha-triggers", [
    { trigger: "time", at: "09:00:00" },
    { trigger: "time", at: "10:00:00" },
  ]);
  await expect(
    page.locator('#trigger-match-mode option[value="all_within"]'),
  ).toHaveJSProperty("disabled", false);
  await expect(
    page.locator('[data-path="match_current_state"]'),
  ).toBeDisabled();
});

test("search retains focus and caret after the debounce render", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator("#search").fill("Door");
  await expect(page.locator("#search")).toBeFocused();
  await page.waitForTimeout(250);
  await expect(page.locator("#search")).toBeFocused();
  expect(
    await page.locator("#search").evaluate((el) => el.selectionStart),
  ).toBe(4);
});

test("history can show all retained records", async ({ page }) => {
  const history = Array.from({ length: 420 }, (_, i) => ({
    id: String(i),
    notification_id: "one",
    event: "matched",
    summary: `Match ${i}`,
    timestamp: "2026-10-01T00:00:00Z",
  }));
  await boot(page, { records: [record()], history });
  await page.locator('[data-tab="history"]').click();
  await expect(page.locator("#more-history")).toBeVisible();
  await expect(page.locator(".history-item")).toHaveCount(200);
  await page.locator("#more-history").click();
  await page.locator("#more-history").click();
  await expect(page.locator("#more-history")).toHaveCount(0);
  await expect(page.locator(".history-item")).toHaveCount(420);
  const requests = await page.evaluate(() =>
    window.calls.filter((call) => call.type.endsWith("/history")),
  );
  expect(requests.map((call) => call.limit)).toEqual([200, 200, 200]);
  expect(requests.map((call) => call.before)).toEqual([
    undefined,
    "199",
    "399",
  ]);
});

test("server validation remains visible in the relevant section", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.evaluate(() => (window.rejectSave = true));
  await page.locator("#save-editor").click();
  await expect(page.locator(".editor-error-summary")).toContainText(
    "When: Invalid duration",
  );
  await expect(page.locator(".editor-error-summary")).toBeFocused();
});

test("modal focus wraps and restores to the create button", async ({
  page,
}) => {
  await boot(page);
  await page.locator("#create").click();
  await page.locator("#save-editor").focus();
  await page.keyboard.press("Tab");
  await expect(page.locator("#close-editor")).toBeFocused();
  await page.locator("#cancel-editor").click();
  await expect(page.locator("#create")).toBeFocused();
});

test("repair status opens the existing definition and uses the recovery endpoint", async ({
  page,
}) => {
  await boot(page, {
    quarantined: [
      {
        id: "broken",
        name: "Broken watch",
        reason: "Validation failed at triggers.0",
        definition: definition(),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await page.getByRole("button", { name: "Inspect and repair" }).click();
  await page.locator("#save-editor").click();
  expect(
    await page.evaluate(() =>
      window.calls.some(
        (c) => c.type.endsWith("/recover") && c.notification_id === "broken",
      ),
    ),
  ).toBe(true);
});

test("delivery UI exposes compatible services and labels both timezones", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.locator('[data-path="delivery.use_defaults"]').uncheck();
  await expect(page.locator("#mobile-app-services")).toHaveCount(1);
  await expect(page.locator(".companion-compatibility")).toContainText(
    "title and message only",
  );
  await expect(page.locator(".timezone-note")).toContainText("Europe/Dublin");
});

test("keyboard Details loads the retained history", async ({ page }) => {
  await boot(page, {
    records: [record()],
    history: [
      {
        id: "history",
        notification_id: "one",
        event: "matched",
        summary: "Known historical alert",
        timestamp: "2026-10-01T00:00:00Z",
      },
    ],
  });
  await page.locator(".card").focus();
  await page.keyboard.press("Enter");
  await expect(page.locator(".detail-dialog")).toContainText(
    "Known historical alert",
  );
  expect(
    await page.evaluate(() =>
      window.calls.filter((call) => call.type.endsWith("/history")),
    ),
  ).toEqual([
    {
      type: "conditional_notifications/history",
      notification_id: "one",
      limit: 25,
    },
  ]);
});

test("history arriving asynchronously keeps focus inside Details", async ({
  page,
}) => {
  await boot(page, {
    records: [record()],
    history: [
      {
        id: "history",
        notification_id: "one",
        event: "matched",
        summary: "Known historical alert",
        timestamp: "2026-10-01T00:00:00Z",
      },
    ],
  });
  await page.evaluate(() => {
    window.delayHistory = true;
  });
  await page.locator('[data-details="one"]').click();
  await expect(page.locator("#close-details")).toBeFocused();
  await page.evaluate(() => window.releaseHistory());
  await expect(page.locator(".detail-dialog")).toContainText(
    "Known historical alert",
  );
  await expect(page.locator("#close-details")).toBeFocused();
});

test("a pending save cannot discard edits made after submitting", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.evaluate(() => {
    window.delaySave = true;
  });
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveAttribute("aria-busy", "true");
  await page.evaluate(() => window.panel.setProperties({ narrow: true }));
  await expect(page.locator(".dialog")).toHaveAttribute("aria-busy", "true");
  await expect(page.locator(".editor-body")).toHaveJSProperty("inert", true);
  await expect(page.locator("#cancel-editor")).toBeDisabled();
  await expect(
    page.locator('[data-path="title"]').click({ timeout: 300 }),
  ).rejects.toThrow();
  await page.keyboard.type("Would be lost");
  await expect(page.locator('[data-path="title"]')).toHaveValue("Door");
  await emit(page, "native-ha-triggers", [
    { trigger: "event", event_type: "late_change" },
  ]);
  expect(
    await page.evaluate(
      () => window.panel.editor.definition.triggers[0].trigger,
    ),
  ).toBe("state");
  await page.evaluate(() => window.releaseSave());
  await expect(page.locator(".dialog")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => window.calls.find((c) => c.type.endsWith("/update")).changes.title,
    ),
  ).toBe("Door");
  await page.locator('[data-edit="one"]').click();
  await expect(page.locator(".editor-body")).toHaveJSProperty("inert", false);
  await page.locator('[data-path="title"]').fill("Another edit");
  await expect(page.locator("#save-editor")).toBeEnabled();
});

test("repairing a malformed condition cannot crash or silently remove the guard", async ({
  page,
}) => {
  await boot(page, {
    quarantined: [
      {
        id: "broken",
        name: "Broken watch",
        reason: "Stored record needs repair",
        definition: definition({ conditions: [null] }),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await page.getByRole("button", { name: "Inspect and repair" }).click();
  await expect(page.locator("#save-editor")).toBeVisible();
  expect(
    await page.evaluate(() => window.panel.editor.definition.conditions.length),
  ).toBe(1);
  await page.locator("#save-editor").click();
  await expect(page.locator(".editor-error-summary")).toContainText("Only if");
  expect(
    await page.evaluate(() =>
      window.calls.some((c) => c.type.endsWith("/recover")),
    ),
  ).toBe(false);
});

test("editing one selector row preserves the other legacy triggers and conditions on save", async ({
  page,
}) => {
  const first = { type: "state", entity_id: "binary_sensor.a", to: "on" };
  const second = { type: "state", entity_id: "binary_sensor.b", to: "on" };
  const external = { type: "named", trigger_id: "guest" };
  const condition = {
    type: "state",
    entity_id: "binary_sensor.c",
    state: "on",
  };
  const other = {
    type: "state",
    entity_id: "binary_sensor.d",
    state: "on",
    negate: true,
  };
  await boot(page, {
    records: [
      record("one", {
        triggers: [first, external, second],
        conditions: [condition, other],
        message: "State {{ trigger.to_state }}",
      }),
    ],
  });
  await page.locator('[data-edit="one"]').click();
  const triggers = await page
    .locator("#native-ha-triggers")
    .evaluate((el) => el.value);
  const conditions = await page
    .locator("#native-ha-conditions")
    .evaluate((el) => el.value);
  triggers[0].to = "off";
  conditions[0].state = "off";
  await emit(page, "native-ha-triggers", triggers);
  await expect(page.locator(".preview")).toContainText(
    "trigger.to_state.state",
  );
  await emit(page, "native-ha-conditions", conditions);
  await page.locator("#save-editor").click();
  const changes = await page.evaluate(
    () => window.calls.find((c) => c.type.endsWith("/update")).changes,
  );
  expect(changes.triggers).toEqual([triggers[0], external, second]);
  expect(changes.conditions).toEqual([conditions[0], other]);
});

test("cleared editor fields are explicit, revision-checked removals", async ({
  page,
}) => {
  const values = {
    expires_at: "2099-01-01T10:12:00Z",
    description: "Remove this",
    cooldown: 30,
    active_window: { start: "12:00", end: "16:00", weekdays: ["monday"] },
    resolve_when: { type: "state", entity_id: "binary_sensor.door", to: "off" },
  };
  await boot(page, {
    records: [record("one", { ...values, notify_on_expiry: true })],
  });
  await page.locator('[data-edit="one"]').click();
  await page.evaluate(() => {
    const get = (selector) => window.panel.shadowRoot.querySelector(selector);
    for (const path of ["description", "expires_at"]) {
      const field = get('[data-path="' + path + '"]');
      field.value = "";
      field.dispatchEvent(new Event("input"));
    }
    get('[data-native-duration-path="cooldown"]').dispatchEvent(
      new CustomEvent("value-changed", { detail: { value: 0 } }),
    );
    get("#native-resolve-toggle").click();
    get("#recurring-toggle").click();
  });
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  const request = await page.evaluate(() =>
    window.calls.find((c) => c.type.endsWith("/update")),
  );
  expect(await page.evaluate(() => window.unboundPickers)).toEqual([]);
  expect(request.expected_revision).toBe(1);
  for (const key of Object.keys(values))
    expect(request.changes[key]).toBeNull();
  expect(request.changes.notify_on_expiry).toBe(false);
  expect(request.changes.enabled).toBeUndefined();
});

const success = { channel: "local", success: true };
const failure = { channel: "notify.phone", success: false, error: "offline" };
for (const [delivery, expected] of [
  [[success], "Delivery succeeded."],
  [[failure], "Delivery failed. notify.phone — offline"],
  [
    [success, failure],
    "1 of 2 delivery channels succeeded. notify.phone — offline",
  ],
  [[], "Test returned no delivery results."],
]) {
  test("Test feedback shows " + expected, async ({ page }) => {
    await boot(page, {
      records: [record()],
      testResult: { sample: true, delivery },
    });
    await page.locator('.card [data-action="test"]').click();
    await expect(page.locator(".toast")).toContainText(expected);
    if (delivery.length)
      await expect(page.locator(".toast")).toContainText("sample data");
  });
}

test("each watch has one management tab and only valid actions", async ({
  page,
}) => {
  const failed = {
    ...record("error"),
    status: "error",
    enabled: false,
    last_ignored_reason: "Restore access",
  };
  const done = {
    ...record("done", { repeat_policy: "once" }),
    status: "resolved",
    enabled: false,
    notification_count: 1,
  };
  const expired = { ...record("old"), status: "expired", enabled: false };
  const paused = { ...record("rest"), status: "paused", paused: true };
  const shared = { ...record("shared"), owner_id: null, can_manage: false };
  await boot(page, {
    records: [failed, done, expired, paused, shared],
    admin: false,
  });
  await expect(page.locator(".card")).toHaveCount(1);
  await expect(page.locator(".card")).toContainText("Shared · read only");
  await expect(page.locator(".card [data-action]")).toHaveCount(1);
  await expect(page.locator('[data-action="duplicate"]')).toBeVisible();
  await expect(page.locator("[data-edit]")).toHaveCount(0);
  await page.locator('[data-details="shared"]').click();
  await expect(page.locator(".detail-dialog")).toContainText(
    "Shared · read only",
  );
  await expect(
    page.locator("#detail-edit, #detail-rearm, .detail-dialog [data-action]"),
  ).toHaveCount(0);
  await page.locator("#close-details").click();
  await page.locator('[data-tab="paused"]').click();
  await expect(page.locator('[data-tab="paused"]')).toContainText("Inactive");
  await expect(page.locator(".card")).toHaveCount(3);
  await expect(
    page.locator('[data-id="rest"][data-action="resume"]'),
  ).toBeVisible();
  await expect(page.locator('[data-details-card="error"]')).toContainText(
    "Restore access",
  );
  await page.locator('[data-id="error"][data-action="enable"]').click();
  await expect(
    page.locator('[data-id="done"][data-action="enable"]'),
  ).toHaveCount(0);
  await page.locator('[data-details="done"]').click();
  page.once("dialog", (dialog) => dialog.accept());
  await page.locator("#detail-rearm").click();
  await page.locator("#close-details").click();
  expect(
    await page.evaluate(() =>
      window.calls.filter((c) => c.action).map((c) => c.action),
    ),
  ).toEqual(["enable", "rearm"]);
  await page.locator('[data-tab="expired"]').click();
  await expect(page.locator(".card")).toHaveCount(1);
  await expect(
    page.locator('[data-action="enable"], [data-action="pause"]'),
  ).toHaveCount(0);
  await page.locator('[data-details="old"]').click();
  await expect(page.locator("#detail-rearm")).toHaveCount(0);
});

test("card and details use the same all-within description", async ({
  page,
}) => {
  const triggers = ["a", "b"].map((name) => ({
    type: "state",
    entity_id: "binary_sensor." + name,
    to: "on",
  }));
  await boot(page, {
    records: [
      record("one", { triggers, match: "all_within", match_window: 30 }),
    ],
  });
  const summary = await page.locator(".card h3+p").textContent();
  expect(summary).toMatch(/All configured triggers within 30.*a.*and.*b/i);
  await page.locator('[data-details="one"]').click();
  await expect(page.locator(".detail-dialog")).toContainText(summary);
});

test("a service-only default warns an ordinary owner before saving", async ({
  page,
}) => {
  await boot(page, {
    records: [{ ...record(), owner_id: "user" }],
    admin: false,
    deliveryDefaults: {
      persistent_notification: false,
      notify_services: ["mobile_app_phone"],
    },
  });
  await page.locator('[data-edit="one"]').click();
  await expect(page.locator(".preview")).toContainText(
    "No usable delivery target",
  );
  await page.locator('[data-path="delivery.use_defaults"]').uncheck();
  await page.locator('[data-path="delivery.persistent_notification"]').check();
  await expect(page.locator(".preview")).toContainText("Home Assistant");
  await expect(page.locator(".preview")).not.toContainText(
    "No usable delivery target",
  );
});

test("malformed delivery values stay visible and require review before recovery", async ({
  page,
}) => {
  await boot(page, {
    quarantined: [
      {
        id: "broken",
        name: "Broken watch",
        reason: "Invalid destination",
        definition: definition({
          delivery: { use_defaults: false, notify_entities: "notify.phone" },
        }),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await page.getByRole("button", { name: "Inspect and repair" }).click();
  await expect(page.locator(".delivery-repair pre")).toContainText(
    "notify.phone",
  );
  await page.locator("#save-editor").click();
  await expect(page.locator(".editor-error-summary")).toContainText(
    "Review the corrected delivery",
  );
  expect(
    await page.evaluate(() =>
      window.calls.some((c) => c.type.endsWith("/recover")),
    ),
  ).toBe(false);
  await page.locator("#review-delivery").check();
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  const saved = await page.evaluate(() =>
    window.calls.find((c) => c.type.endsWith("/recover")),
  );
  expect(saved.definition.delivery.notify_entities).toEqual(["notify.phone"]);
});

test("live History gets only changes and forgets cleared rows", async ({
  page,
}) => {
  const row = {
    id: "first",
    notification_id: "one",
    event: "matched",
    summary: "Initial",
    timestamp: "2026-10-01T00:00:00Z",
  };
  await boot(page, { records: [record()], history: [row] });
  await page.locator('[data-tab="history"]').click();
  await expect(page.locator(".history-item")).toHaveCount(1);
  await page.evaluate(
    ({ row, record }) => {
      window.historyRows.unshift({
        ...row,
        id: "latest",
        summary: "Most recent",
      });
      window.pushUpdate({ event: "triggered", record });
    },
    { row, record: record() },
  );
  await expect(page.locator(".history-item")).toHaveCount(2);
  expect(
    await page.evaluate(
      () =>
        window.calls.filter((c) => c.type.endsWith("/history")).at(-1).since,
    ),
  ).toBe("first");
  await page.evaluate(() => {
    window.historyRows.length = 0;
    window.pushUpdate({ event: "history_cleared" });
  });
  await expect(page.locator(".history-item")).toHaveCount(0);
  await expect(page.locator(".skeleton")).toHaveCount(0);
  expect(
    await page.evaluate(
      () =>
        window.calls.filter((c) => c.type.endsWith("/history")).at(-1).since,
    ),
  ).toBeUndefined();
});

test("repair keeps malformed trigger, condition and resolution rows editable", async ({
  page,
}) => {
  await boot(page, {
    quarantined: [
      {
        id: "broken",
        name: "Door",
        definition: definition({
          triggers: [
            { type: "state", entity_id: 12, to: "on" },
            { type: "obsolete" },
          ],
          conditions: [{ type: "time", after: "09:00", weekdays: "monday" }],
          resolve_when: "malformed",
        }),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await page.getByRole("button", { name: "Inspect and repair" }).click();
  await expect(page.locator("#save-editor")).toBeVisible();
  await expect(page.locator(".definition-repair pre")).toContainText(
    "obsolete",
  );
  const triggers = await page
    .locator("#native-ha-triggers")
    .evaluate((el) => el.value);
  const conditions = await page
    .locator("#native-ha-conditions")
    .evaluate((el) => el.value);
  expect(triggers).toHaveLength(2);
  expect(triggers[0].entity_id).toBe("");
  expect(conditions[0].weekday).toEqual(["mon"]);
  await page.locator("#save-editor").click();
  expect(
    await page.evaluate(() =>
      window.calls.some((c) => c.type.endsWith("/recover")),
    ),
  ).toBe(false);
  await page.locator("#review-definition").check();
  await page.locator("#save-editor").click();
  expect(
    await page.evaluate(() =>
      window.calls.some((c) => c.type.endsWith("/recover")),
    ),
  ).toBe(false);
  await emit(page, "native-ha-triggers", definition().triggers);
  await emit(page, "native-ha-resolution", [
    { trigger: "state", entity_id: "binary_sensor.door", to: "off" },
  ]);
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  const saved = await page.evaluate(() =>
    window.calls.find((c) => c.type.endsWith("/recover")),
  );
  expect(saved.definition.resolve_when.to).toBe("off");
  expect(saved.definition.conditions[0].weekdays).toEqual(["monday"]);
});

test("repair lets the owner discard an invalid empty Companion configuration", async ({
  page,
}) => {
  await boot(page, {
    quarantined: [
      {
        id: "broken",
        name: "Door",
        definition: definition({
          delivery: { use_defaults: true, companion: "invalid" },
        }),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await page.getByRole("button", { name: "Inspect and repair" }).click();
  await expect(page.locator(".delivery-repair pre")).toContainText("invalid");
  await page.locator("#review-delivery").check();
  await page.locator("#save-editor").click();
  const saved = await page.evaluate(() =>
    window.calls.find((c) => c.type.endsWith("/recover")),
  );
  expect(saved.definition.delivery).toEqual({ use_defaults: true });
});

test("a broken custom service can be corrected without losing the watch", async ({
  page,
}) => {
  await boot(page, { records: [record()], admin: true });
  await page.locator('[data-edit="one"]').click();
  await page.locator('[data-path="delivery.use_defaults"]').uncheck();
  const field = page.locator("#mobile-app-services");
  await field.fill("notify.");
  await field.blur();
  await expect(page.locator(".preview")).toContainText(/invalid.*service/i);
  await page.locator("#save-editor").click();
  await expect(page.locator(".editor-error-summary")).toContainText(/service/i);
  expect(
    await page.evaluate(() =>
      window.calls.some((c) => c.type.endsWith("/update")),
    ),
  ).toBe(false);
  await field.fill("mobile_app_lab, notify.MOBILE_APP_LAB");
  await field.blur();
  await expect(page.locator(".preview")).toContainText("notify.mobile_app_lab");
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  expect(
    await page.evaluate(
      () => window.calls.filter((c) => c.type.endsWith("/update")).length,
    ),
  ).toBe(1);
});

test("editing a title keeps the working targets of an old mixed service list", async ({
  page,
}) => {
  const delivery = {
    use_defaults: false,
    notify_services: ["notify.", "mobile_app_lab"],
    persistent_notification: true,
  };
  await boot(page, { records: [record("one", { delivery })], admin: true });
  await page.locator('[data-edit="one"]').click();
  await expect(page.locator(".preview")).toContainText(/invalid.*service/i);
  await expect(page.locator(".preview")).toContainText("notify.mobile_app_lab");
  await page.locator('[data-path="title"]').fill("Updated");
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  const changes = await page.evaluate(
    () => window.calls.find((c) => c.type.endsWith("/update")).changes,
  );
  expect(changes.title).toBe("Updated");
  expect(changes.delivery).toEqual(delivery);
});

for (const view of ["history", "details"]) {
  test(`reattaching the panel restores the open ${view} view`, async ({
    page,
  }) => {
    const row = {
      id: "original",
      notification_id: "one",
      timestamp: "2026-10-01T10:00:00Z",
      event: "matched",
      summary: "First visit",
    };
    await boot(page, { records: [record()], history: [row] });
    const details = view === "details";
    await page
      .locator(details ? '[data-details="one"]' : '[data-tab="history"]')
      .click();
    const entries = page.locator(
      details ? ".detail-history-item" : ".history-item",
    );
    await expect(entries).toContainText("First visit");
    await page.evaluate((row) => {
      window.panel.remove();
      window.historyRows.splice(0, 1, {
        ...row,
        id: "latest",
        summary: "While away",
      });
      document.body.append(window.panel);
    }, row);
    await expect(entries).toContainText("While away");
    const requests = await page.evaluate(() =>
      window.calls.filter((c) => c.type.endsWith("/history")),
    );
    expect(requests).toHaveLength(2);
    expect(requests[1].notification_id).toBe(details ? "one" : undefined);
    expect(requests[1].since).toBeUndefined();
  });
}

test("quarantine deletion needs confirmation and disappears on refresh", async ({
  page,
}) => {
  await boot(page, {
    admin: false,
    quarantined: [
      {
        id: "bad",
        owner_id: "user",
        name: "Damaged",
        definition: definition(),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  await expect(page.getByText("Repair as my own")).toHaveCount(0);
  const remove = page.getByRole("button", { name: "Delete quarantined watch" });
  page.once("dialog", (dialog) => dialog.dismiss());
  await remove.click();
  await expect(remove).toBeVisible();
  page.once("dialog", (dialog) => dialog.accept());
  await remove.click();
  await expect(page.locator(".quarantine-warning")).toHaveCount(0);
  expect(
    await page.evaluate(() =>
      window.calls
        .filter((c) => c.type.endsWith("/delete_quarantined"))
        .map((c) => c.notification_id),
    ),
  ).toEqual(["bad"]);
});
test("admin can explicitly request ownership during quarantine repair", async ({
  page,
}) => {
  await boot(page, {
    deliveryDefaults: {
      persistent_notification: false,
      notify_services: ["mobile_app_phone"],
    },
    quarantined: [
      {
        id: "orphan",
        owner_id: "gone",
        name: "Missing owner",
        definition: definition(),
      },
    ],
  });
  await page.getByText("1 notification(s) need repair").click();
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Repair as my own" }).click();
  const preview = await page.evaluate(() =>
    window.panel.preview(window.panel.editor.definition),
  );
  expect(preview.destinations).toContain("mobile_app_phone");
  await page.locator("#save-editor").click();
  expect(
    await page.evaluate(() =>
      window.calls.find((c) => c.type.endsWith("/recover")),
    ),
  ).toMatchObject({ notification_id: "orphan", take_ownership: true });
});
test("native review includes thresholds, duration, units and missing entity advice", async ({
  page,
}) => {
  await boot(page);
  const preview = await page.evaluate(() => {
    window.panel.hass.states["sensor.test"] = {
      attributes: { unit_of_measurement: "°C" },
    };
    return window.panel.preview({
      triggers: [
        {
          trigger: "numeric_state",
          entity_id: "sensor.test",
          above: 0,
          below: 30,
          for: { minutes: 5 },
        },
        {
          trigger: "state",
          entity_id: "binary_sensor.typo",
          to: "on",
          for: 60,
        },
      ],
    });
  });
  expect(preview.watching).toContain(
    "above 0 °C and below 30 °C for 5 minutes",
  );
  expect(preview.watching).toContain("on for 1 minute");
  expect(preview.entities).toContain("binary_sensor.typo");
  expect(preview.entities).not.toContain("sensor.test");
});

test("applied changes with unconfirmed storage are not offered for resubmission", async ({
  page,
}) => {
  await boot(page, { records: [record()] });
  await page.locator('[data-edit="one"]').click();
  await page.evaluate(() => {
    const call = window.panel.hass.callWS;
    window.panel.hass.callWS = async (request) => {
      if (request.type.endsWith("/update"))
        throw {
          code: "storage_unconfirmed",
          message:
            "Change applied in memory, but storage did not confirm the save.",
        };
      return call(request);
    };
  });
  await page.locator("#save-editor").click();
  await expect(page.locator(".dialog")).toHaveCount(0);
  await expect(page.locator(".toast")).toContainText("storage did not confirm");
  await expect
    .poll(() =>
      page.evaluate(
        () => window.calls.filter((row) => row.type.endsWith("/list")).length,
      ),
    )
    .toBeGreaterThan(1);
});
