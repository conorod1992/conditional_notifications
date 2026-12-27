# Conditional Notifications

**Conditional Notifications** is a custom integration for Home Assistant that lets you create notifications which wait for something to happen.

For example:

- notify me the next time the kitchen detects motion;
- tell me if the front door opens while I am away;
- alert me when the freezer becomes too warm;
- notify me if **nothing** happens before a deadline;
- keep notifying me when something happens, with an optional cooldown between alerts.

You create and manage these from a **Conditional Notifications** panel in the Home Assistant sidebar. No YAML configuration is required.

> A normal reminder says **“tell me at 10:00.”**  
> A conditional notification says **“tell me when this happens.”**

## What can it do?

A conditional notification can watch for:

- an entity changing state;
- a sensor entering a numeric range;
- a person or device entering or leaving a zone;
- a Home Assistant event;
- a named trigger fired by another automation, script, integration, or action.

You can also add:

- multiple triggers — notify when **any** happens, or require **all** of them within a chosen time window;
- conditions — only notify if **all** conditions are true;
- start and expiry times;
- recurring time windows;
- cooldowns and debounce;
- a minimum duration, such as “only if the door stays open for 5 minutes”;
- one-off, repeating, or limited-count notifications;
- an optional notification when the watch expires without anything happening;
- automatic resolution when the problem clears.

Notifications can be delivered as Home Assistant persistent notifications, through `notify` entities such as the Companion App, or both.

## Installation

### HACS

If you already use HACS:

1. Open **HACS** in Home Assistant.
2. Select the **three-dot menu** in the top-right corner.
3. Choose **Custom repositories**.
4. Add:

   ```text
   https://github.com/conorod1992/conditional_notifications
   ```

5. Select **Integration** as the repository type.
6. Select **Add**.
7. Find **Conditional Notifications** in HACS and download it.
8. Restart Home Assistant.
9. Go to **Settings → Devices & services**.
10. Select **Add integration**, search for **Conditional Notifications**, and add it.

Home Assistant **2026.6.0 or newer** is required.

> New to custom HACS repositories? Adding a custom repository simply tells HACS where to find an integration which is not in its normal catalogue. HACS still handles downloading and updating it for you.

### Manual installation

1. Download or clone this repository.
2. Copy the folder:

   ```text
   custom_components/conditional_notifications
   ```

   into the `custom_components` folder inside your Home Assistant configuration directory.

3. Restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration**.
5. Search for **Conditional Notifications** and add it.

No YAML configuration is required.

## Getting started

After adding the integration, a **Conditional Notifications** item appears in the Home Assistant sidebar.

The panel contains:

- **Active** — notifications currently waiting for something to happen
- **Inactive** — paused, disabled, completed and failed watches
- **History** — previous activity and notification results
- **Expired** — watches which reached their expiry time.

### Create your first conditional notification

A simple state-based notification only needs a few things:

1. Select **Create** in the Conditional Notifications panel.
2. Give it a name.
3. Choose an entity.
4. Choose the state you want to watch for.
5. Enter the notification title and message.
6. Save it.

For example:

> **Name:** Next kitchen motion  
> **Entity:** Kitchen motion sensor  
> **State:** On  
> **Message:** Motion was detected in the kitchen.

The panel shows a plain-English summary before you save, so you can check what the notification will watch for.

You do not need to configure the advanced options unless you need them.

## A few useful examples

### Notify me the next time motion is detected

```yaml
name: Next kitchen motion
triggers:
  - type: state
    entity_id: binary_sensor.kitchen_motion
    to: "on"
title: Kitchen motion
message: "{{ trigger.friendly_name }} detected motion at {{ trigger.timestamp }}."
repeat_policy: once
```

This triggers once, then stops.

### Notify me if either of two motion sensors activates

```yaml
name: Upstairs motion this weekend
match: any
triggers:
  - type: state
    entity_id: binary_sensor.study_motion
    to: "on"
  - type: state
    entity_id: binary_sensor.bedroom_motion
    to: "on"
expires_at: "2026-08-30T18:00:00+01:00"
title: Upstairs motion
message: "{{ trigger.friendly_name }} detected motion."
repeat_policy: once
```

With `match: any`, **any one** of the triggers can satisfy the notification.

### Notify me when several signals happen close together

```yaml
name: Front door activity
match: all_within
match_window: 30
triggers:
  - type: state
    entity_id: binary_sensor.front_door
    to: "on"
  - type: state
    entity_id: binary_sensor.hall_motion
    to: "on"
title: Front door activity
message: The door and hall motion were both detected within 30 seconds.
repeat_policy: every
```

With `match: all_within`, every configured trigger must occur within the chosen window. The order does not matter. The window uses the time each signal arrived, even when permission checks finish out of order or the clocks go back. If one signal becomes too old before the others occur, it is discarded from the current correlation window.

### Notify me when the front door opens, but only while I am away

```yaml
name: Front door while away
triggers:
  - type: state
    entity_id: binary_sensor.front_door
    to: "on"
conditions:
  - type: state
    entity_id: person.conor
    state: not_home
title: Front door opened
message: The front door opened while you were away.
repeat_policy: every
cooldown: 1200
```

This can notify repeatedly, but the 1200-second cooldown prevents another accepted notification for 20 minutes.

### Notify me if the freezer becomes too warm

```yaml
name: Freezer too warm
triggers:
  - type: numeric_state
    entity_id: sensor.freezer_temperature
    above: -10
resolve_when:
  type: numeric_state
  entity_id: sensor.freezer_temperature
  below: -12
title: Freezer is too warm
message: "The freezer is {{ trigger.value }}°C."
repeat_policy: every
clear_on_resolve: true
```

This also defines a resolution condition. When the temperature falls below `-12`, the active problem is considered resolved.

If the notification was delivered as a persistent Home Assistant notification, `clear_on_resolve: true` can dismiss that persistent notification automatically.

### Notify me if nothing happened before a deadline

Create a normal trigger, set an expiry time, then enable **Notify on expiry**.

Equivalent definition:

```yaml
notify_on_expiry: true
expiry_title: Kitchen check
expiry_message: No kitchen motion was detected before 10:00.
```

A “no event” notification is sent only if no qualifying occurrence was accepted before the watch expired.

## Native Home Assistant configuration

The panel embeds Home Assistant's trigger and condition editors. Existing `type:` definitions continue to work; editing a legacy fragment through the native editor converts only that fragment. Native definitions use `trigger:` and `condition:`. Native trigger groups count as one correlation slot and use OR semantics within that slot.

Native conditions receive Home Assistant's live trigger objects and rendered trigger variables. An explicit trigger ID is preserved. Without one, the ID is the zero-based slot number as a string, including any external trigger slots. Branches in one group share that default ID.

Current-state matching supports one entity, including a one-item entity list. Transformed numeric values, dynamic durations and other rules that cannot be checked faithfully wait for Home Assistant's own trigger. An unavailable or unknown entity cannot qualify through a retained attribute. A disabled resolution listener leaves repeat deliveries available. Expiry ends any active occurrence.

Administrators can use Home Assistant's available native trigger and condition types. Non-admin owners are limited to observers that can be checked against their entity/event read permissions. Native observer templates, including trigger variables and templated durations, require an administrator. Registry UUID references are resolved before checking permissions.

See [Native automation configuration](docs/NATIVE_AUTOMATION.md) for stored shapes and the permission boundary. This remains a notification integration: it does not execute arbitrary action sequences, reminders, or deferred actions.

## Trigger types

### State

Watches an entity for a real state change.

Examples include:

- a binary sensor changing to `on`;
- a light changing to `off`;
- a person changing to `not_home`;
- an attribute changing to a particular value.

A normal state trigger waits for a **transition**. If the entity is already in the target state when you create the notification, it does not immediately count as a new occurrence.

If you specifically want the current state to be checked when creating a new notification, enable **Match current state immediately**.

`unknown` and `unavailable` do not count as matching states.

### Numeric state

Watches a numeric sensor for entry into a range.

For example:

- temperature rises above 25;
- battery level falls below 20;
- humidity moves between two limits.

One or both of `above` and `below` can be used.

The notification triggers when the value **enters** the matching range, rather than repeatedly firing while it remains there.

### Zone

Watches for an entity entering or leaving a Home Assistant zone.

For example:

- a person arrives home;
- a device leaves the home zone;
- a person enters a work zone.

### Event

Watches for a Home Assistant event.

You can optionally match selected fields from the event data. The fired event may contain additional fields without preventing a match.

This is mainly useful for more advanced Home Assistant setups or for events fired by another integration.

### Named trigger

A named trigger is an integration-owned trigger ID which you can fire using:

```text
conditional_notifications.fire_named_trigger
```

This is useful when another automation, script, or integration should signal a conditional notification without tying it directly to an entity state.

## Conditions

Conditions are optional extra checks.

A trigger must happen first, then **all** configured conditions must pass before the notification is accepted.

Supported conditions are:

- state;
- numeric state;
- zone;
- local time or time window.

For example:

> Notify me when the front door opens **only if I am away**.

The front-door state change is the trigger. Your presence state is the condition.

Legacy definitions support the bounded conditions listed here. Native Home Assistant conditions follow the administrator and entity-permission rules described above. Neither format executes arbitrary action sequences.

## Repeating notifications

You can choose how often a notification may be accepted.

### Once

Notify on the first qualifying occurrence, then stop.

### Every trigger

Continue watching and allow future qualifying occurrences.

### Limited

Allow a fixed number of accepted notifications, then stop.

The remaining count is saved and survives a Home Assistant restart. If template rendering fails or every delivery channel fails, that attempt does not consume the repeat count. A qualifying trigger still counts as having happened for no-event expiry handling, so a provider failure does not turn into a misleading “nothing happened” alert.

While sends overlap, each pending send holds one slot. A failure frees only its own slot. The latest outcome follows the order in which the watch accepted the triggers, even if an earlier provider call finishes last.

## Timing controls

### Cooldown

A cooldown sets the minimum time after an accepted notification before another one may be accepted.

Example:

> Notify me every time the door opens, but no more than once every 20 minutes.

### Debounce

Debounce suppresses rapid repeated matches. A trigger rejected by a condition does not start the debounce interval.

This can be useful for noisy sensors or events which may fire several times in quick succession.

### Minimum duration

A trigger can be required to remain true for a minimum time before it qualifies.

Example:

> Notify me if the garage door stays open for 5 minutes.

If the state stops matching before the duration is reached, the pending occurrence is cancelled.

### Availability and expiry

New watches and duplicates need a future expiry or no expiry. A paused or disabled watch still expires on schedule, without a no-event message. Expiring an active occurrence clears its local persistent notification when **Clear on resolve** is enabled. Each deadline is handled once, including across reloads. Changing the title, pausing or toggling an expired watch cannot send the expiry message again. Set a new future deadline or remove the expired deadline to watch again.

You can limit when a notification is active using:

- `available_from` — do not accept occurrences before this time;
- `expires_at` — stop watching after this time;
- recurring local-time windows.

Dates and times entered directly in definitions must include their timezone offset, for example:

```text
2026-08-30T18:00:00+01:00
```

The panel handles normal user-facing date and time entry for you.

Recurring windows use the timezone configured in Home Assistant.

Overnight windows are supported. For example, a window from 22:00 to 07:00 continues through midnight into the following morning.

## Notification delivery

By default, Conditional Notifications can use a Home Assistant persistent notification.

You can change the integration-wide defaults under:

**Settings → Devices & services → Conditional Notifications → Configure**

Use these settings to choose which features are available.

- Show or hide the sidebar panel.
- Choose persistent notifications, notify targets and voice satellites.
- Set history limits and choose whether to retain notification content and event details.
- Allow or block voice tools for requests without a signed-in user.

New notifications default to **Use my notification defaults**, so you do not need to choose the same delivery method every time.

Individual notifications can instead choose their own delivery targets.

Modern Home Assistant `notify` entities are supported using `notify.send_message` for title and message delivery. Administrator-owned watches can also select Companion App `notify.mobile_app_*` service targets in custom delivery or integration defaults. Existing legacy `notify.*` targets remain supported.

Assist satellite entities can be selected for voice announcements. They receive the message through `assist_satellite.announce`; the title is not spoken.

The editor preview lists the effective destinations and warns if the owner has no usable target. It cannot verify that a device is online. Each distinct target within a channel is tried once. For example, `mobile_app_phone` and `notify.MOBILE_APP_PHONE` refer to the same service. New or changed custom service names must match Home Assistant’s service format. If an older watch contains a malformed service name, its other channels keep working while you correct it. A failed channel does not prevent delivery to the others.

### Companion App options

For compatible Companion App **service targets**, an individual conditional notification can optionally add:

- a destination to open when the notification itself is tapped;
- up to three action buttons;
- buttons which either open a link or fire a named Companion App notification-action event that another Home Assistant automation can handle.

Home Assistant-relative destinations must begin with a single `/`, such as `/lovelace/security`. Full `http://` and `https://` URLs are also accepted.

These options are deliberately bounded. Conditional Notifications does **not** expose an arbitrary Companion App `data` object, arbitrary service calls, command URIs, or unrestricted notification payload fields.

Notify entities send title and message only, so they do not receive Companion tap links or buttons. The panel explains this distinction and lets administrators select compatible service targets. Configuring extras without a service target produces an explicit compatibility result instead of silently dropping them. Android and iOS tap destinations are populated together.

If a service target does not support Companion options, that channel may report a delivery failure; other configured channels are still attempted independently.

### Test delivery

The **Test** option renders and sends the notification using the real configured delivery channels.

The panel reports whether all, some or none of the channels succeeded. It shows the first failed channel and the provider's error when available. Success means that Home Assistant accepted the request. It cannot confirm that a person saw the alert.

Test uses the latest trigger when available. Before the first occurrence it uses a sample of the first configured trigger, including the configured named signal, event filters or current numeric reading when available. A sample cannot predict arbitrary event fields or execute a future trigger's variables.

A test does **not**:

- increase the notification count;
- satisfy a trigger;
- add a normal occurrence to the watch history.

## Automatic resolution

Some notifications represent a temporary problem rather than a single event.

For example:

> Alert me when the freezer is above -10 °C, and consider the problem resolved when it falls below -12 °C.

Use `resolve_when` to define the resolution condition.

If `clear_on_resolve` is enabled, Conditional Notifications can dismiss the persistent Home Assistant notification that it created for that occurrence.

It cannot retract a phone push notification which has already been delivered by another provider.

## Templates

Notification titles and messages can use Home Assistant templates.

For example:

```yaml
message: "{{ trigger.friendly_name }} detected motion at {{ trigger.timestamp }}."
```

Conditional Notifications provides a `trigger` object containing useful information about the occurrence.

Common fields include:

### All trigger types

- `type`
- `friendly_name` (the entity name, event type, external signal name or trigger kind)
- `trigger_index`
- `timestamp`

### State triggers

For legacy state triggers, `from_state` and `to_state` are scalar values. For native ones they are Home Assistant state snapshots. For example, use `{{ trigger.to_state.state }}` when a new state exists. Check for a missing previous state on initial matches.

- `entity_id`
- `friendly_name`
- `from_state`
- `to_state`
- `attribute`

### Numeric-state triggers

The numeric aliases expose readings from the state or selected attribute, before any native `value_template` transformation.

- `value`
- `previous_value`
- `above`
- `below`
- `attribute`

### Event triggers

- `event_type`
- `event_data`

### Zone triggers

- `entity_id`
- `zone_entity_id`
- `zone`
- `event`

### Named triggers

- `trigger_id`
- `event_data`

For a completed `all_within` correlation, the trigger object also contains `matched_triggers` with the individual trigger contexts and `correlation` with the configured window and first/last match times.

A `notification` object is also available with the notification's current structured status.

For non-admin owners, templates run in a sandbox containing `trigger` and `notification`, standard Jinja filters, safe `now()`/`utcnow()` time helpers, and no Home Assistant state/registry globals. For example, use `{{ trigger.timestamp.strftime('%H:%M') }}` for the occurrence time. Calls such as `states()` and `state_attr()` are available only to administrator-owned or internal system-owned watches. Rendering rechecks the current owner identity, including after permission changes.

Template syntax is checked when the notification is saved. If rendering later fails for a particular occurrence, the failure is recorded without stopping the rest of the integration.

## Home Assistant actions

Conditional Notifications provides Home Assistant actions under the `conditional_notifications` domain:

- `create`
- `get`
- `list`
- `update`
- `delete`
- `pause`
- `resume`
- `rearm`
- `enable`
- `disable`
- `duplicate`
- `test`
- `trigger_now`
- `fire_named_trigger`
- `clear_history`

These are useful when another automation, script, integration, or advanced workflow needs to manage conditional notifications.

Create and update use the same definition format as the sidebar panel. For updates, omitted fields keep their saved values. Set an optional field such as `cooldown` or `resolve_when` to `null` to remove it. When clearing `expires_at`, also set `notify_on_expiry` to `false`. The editor sends these changes automatically. Changing only the title or message keeps the count, cooldown and any pending resolution.

Existing notifications can be referenced by their ID, semantic key, or exact name. If a reference could mean more than one notification, the integration returns possible matches rather than guessing.

An entity hint in a conversation can narrow an ambiguous exact match. An unknown reference always fails, even when the hinted entity has just one watch. To clear a single watch’s history, supply its ID. Blank references are rejected. Only an administrator or internal automation can omit the reference to clear all history.

By default, `clear_history` keeps each watch's latest trigger and delivery details. Set `clear_snapshots: true` to remove those details too. Counts, timing and active occurrences are preserved. Wait for any in-progress send to finish before clearing snapshots.

### `test` versus `trigger_now`

These are deliberately different:

- `test` only tests rendering and delivery;
- `trigger_now` submits a manual occurrence through the normal timing, condition, debounce, cooldown, and repeat checks.

## Voice and LLM tools

Conditional Notifications also registers a Home Assistant LLM API.

If you use a compatible Home Assistant conversation agent, you can select the **Conditional Notifications** LLM API in that agent's LLM API options.

It provides structured tools which can create, inspect, list, update, pause, resume, enable, disable, re-arm, duplicate, test, and delete conditional notifications. `ListConditionalNotifications` returns summaries including IDs, status and progress. Use `GetConditionalNotification` for the full definition and latest result.

The LLM tools are deliberately limited to Conditional Notifications definitions. They cannot use this integration as a way to run arbitrary Home Assistant services or arbitrary action sequences.

If you do not use an LLM or voice assistant, you can ignore this section completely.

## What happens after a restart?

Your notification definitions and important progress are stored by the integration.

After Home Assistant restarts, Conditional Notifications recreates the listeners and timers it needs and continues watching.

Saved information includes items such as:

- whether a notification is enabled or paused;
- accepted-notification counts;
- limited-notification remaining counts;
- cooldown timing;
- active resolution state;
- expiry state;
- whether a qualifying occurrence has already happened for no-event handling;
- bounded history.

For minimum-duration checks, the integration takes a conservative approach after a restart: time which elapsed before the restart is not assumed to have been continuously proven. This prevents a restart from creating a false duration-based occurrence.

Partial `all_within` correlations are also deliberately cleared on restart or listener rebuild. A complete fresh set of matching triggers must occur after listeners are active again, so events on opposite sides of downtime are never joined together.

An ordinary repeat delivery keeps the same listeners. Other pending durations and the next partial `all_within` match continue across that delivery. An edit that needs new listeners replaces the old ones only after Home Assistant accepts the whole set. If attachment fails at a scheduled start, the watch is disabled and History records the error.

## Status and history

The detail view can show information such as:

- whether the notification is currently eligible to fire;
- whether it is active, paused, disabled, or expired;
- expiry time;
- next cooldown eligibility;
- notification count and remaining count;
- last trigger;
- most recent reason an occurrence was ignored;
- active resolution state;
- delivery results.

History may include events such as:

- creation and editing;
- trigger matches;
- condition rejection;
- notification delivery;
- template or delivery failures;
- resolution;
- pause and resume;
- expiry;
- no-event notification delivery.

History is bounded by both age and a maximum record count. Age retention is also checked hourly while idle. The panel fetches the latest 200 visible records first. Search filters the loaded records. Select **Load more history** to include older entries. Details fetches up to 25 recent entries for the selected watch independently.

Use **Inactive** to find watches that need attention. **Enable** resumes a disabled watch after a permissions or configuration problem has been corrected. It keeps the count and any pending resolution. Once a watch has used its last slot and finished resolving, use **Re-arm** in Details to start a fresh cycle. Edit an expired watch's deadline to start watching again.

The optional **Active** sensor (often `sensor.active` on a fresh install, check the integration’s Entities page for its assigned ID) contains only small summary information. Conditional notification definitions are not stored in that entity's attributes or written into Recorder rows.

## Multiple users and security

Conditional Notifications uses Home Assistant's authenticated user identity.

Normal users can manage their own conditional notifications. They can also view and duplicate shared system watches. Home Assistant administrators may manage all records.

Observation permissions are checked at startup, before accepting triggers, resolutions and tests, and before sending messages, including no-event expiry alerts. If the owner loses access, the watch stops with an error. It stays in **Inactive** across restarts and keeps its progress. A skipped send or a confirmed failure releases its slot. A send already accepted by a provider still counts. Restore the required permissions and re-enable the watch to resume observation.

Browser and LLM requests use the authenticated Home Assistant user; they cannot simply provide a different owner ID.

Actions and voice requests without a Home Assistant user context create shared system-owned records. Shared definitions and their retained history are visible to signed-in users while the watch exists. The panel labels these watches as **Shared** and hides management controls for ordinary users.

By default, voice requests without an identified user can manage shared watches with system privileges, including full Home Assistant templates and legacy notify services. Only expose this API to trusted agents and satellites. Turn off **Allow notification tools without a signed-in user** in Configure to require an identified user for these tools. This setting leaves internal Home Assistant automations unchanged.

Turning off content retention omits rendered content, trigger payloads, condition values and provider errors from new history entries. It does not erase existing history or the latest trigger and delivery details on each watch. Runtime snapshots are bounded in size. Unsupported event objects are replaced with a placeholder so they cannot prevent other watches from being saved.

Diagnostics contain only limited aggregate information and preferences. They do not include full conditional-notification definitions, notification content, tokens, or webhook IDs.

## Troubleshooting

### It did not notify me

Open the notification's detail/status view and check:

- whether it is currently active;
- its availability or expiry;
- condition results;
- cooldown;
- the last ignored reason;
- delivery results.

### The entity was already in the target state

Normal state triggers wait for a **change into** the target state.

If you want a newly created notification to check the entity's current state immediately, enable **Match current state immediately**.

### A `for` / minimum-duration trigger did not complete

Any transition which stops matching cancels the pending duration check.

A Home Assistant restart also conservatively resets unproven elapsed duration.

### Phone delivery failed

Check the selected `notify` entity or service in **Developer Tools → Actions**.

If desired, keep Home Assistant persistent notifications enabled as an additional delivery channel.

### The sidebar panel is missing

Go to:

**Settings → Devices & services → Conditional Notifications → Configure**

and make sure the panel is enabled.

Reload the integration if necessary.

### A notification disappeared after reload

The panel shows a **notifications need repair** notice for quarantined records visible to your account. Select **Inspect and repair**, correct the definition, and save. If a damaged field needs a new format, the editor shows the original value for comparison. Review the changes and correct or remove any incomplete rows before saving. Before saving a repair, remove any past deadline or choose a future one. A standard repair preserves the original owner and begins a fresh observation cycle. The watch keeps its ID unless that ID was missing, invalid or duplicated. In those cases the integration assigns a new ID so the repair cannot overwrite another watch. Validation failures leave the original quarantined record intact. Diagnostics include the quarantine count without including definitions or notification content.

An owner or administrator can permanently delete a quarantined watch after confirmation. Its history follows the normal retention settings. If the owner account was deleted, an active administrator can choose **Repair as my own**. Carefully review the templates, triggers and destinations before saving because the repaired definition will run with your permissions. An existing account, including an inactive one, cannot be replaced this way. Home Assistant Repairs flags quarantined watches and repeated attachment failures without listing private watch details.

The panel and voice tools warn about explicit entity IDs that are not visible or have not loaded. This does not block saving. Check the ID if the entity remains missing after startup.

Repeated condition failures for the same watch are grouped into one history entry with a count, first and last times, and the most recent condition results if content retention is enabled. The first rejection is saved immediately. Further updates in the same burst are saved at most once per five seconds unless another change flushes the store.

### Removing the integration

Reloads and restarts keep watches and history. By default, removing and re-adding the integration also restores stored watches, which can resume sending. To erase the integration’s stored watches, quarantined definitions and history, enable **Permanently delete all saved watches and history when removing this integration** in its options before removing it. Existing Home Assistant backups are unaffected.

After upgrading, refresh any open panel tabs so they load the new version of all panel modules.

Malformed trigger or condition entries remain visible as incomplete fields that require correction. If delivery settings were malformed, compare the original values shown in the editor with the corrected destinations and confirm that you have reviewed them. The editor holds its submitted values while a save is pending.

Dates in the editor use the browser timezone. Recurring hours use Home Assistant's configured timezone; the editor displays both timezone names.

### A template failed

Test the template in **Developer Tools → Template** and use the supported `trigger` fields documented above.

## Technical design notes

The following details are mainly relevant to developers, contributors, or anyone interested in how the integration avoids duplicate or unsafe behaviour.

Conditional Notifications stores its records in Home Assistant's versioned storage. Runtime listeners and timers are reconstructed when the config entry is loaded.

If Home Assistant cannot write the store, check **Settings → System → Repairs** and the Home Assistant logs. Recent changes remain in memory and may be lost on restart. If a change was applied but the save was unconfirmed, check the current watch list before taking further action. Repeating a create or duplicate request can add a second watch. The WebSocket API and voice tools report `storage_unconfirmed` for these changes. If a watch cannot save its occurrence count, it skips that send and releases the slot. The watch also skips resolution and expiry messages when it cannot save those changes. After correcting storage, save a watch to verify that the warning clears. This does not replay missed messages.

The `conditional_notifications/history` WebSocket command still returns an array when no paging options are supplied. A `limit` of 1–200 or a cursor requests a page containing `items`, `total`, `next_cursor` and `reset`. Use `before` for older entries or `since` for newer ones, passing an event ID. The server applies ownership filters first. Replace cached rows when `reset` is true.

Each notification record has its own lock and revision number. Runtime cancellation also invalidates late attachment results and immediately removes late subscriptions. Changing the trigger rules or deleting a watch invalidates its previous listeners. Cosmetic changes preserve pending trigger and auto-resolution timers, including when a watch is waiting for startup or a calendar retry. A scheduled start honors **Match current state**.

Restored watches attach observers after Home Assistant starts. If an observer such as a calendar is temporarily unavailable, its watch shows **Retrying** and retries after 5 seconds, doubling the interval up to 5 minutes. An expiry during retry does not send a no-event message.

Missing and unavailable notification entities count as failed targets. A provider timeout means delivery is uncertain. The watch retains the slot to avoid repeating an alert that might already have arrived. **Last delivery** in Details shows the latest channel results, including resolution and no-event expiry messages. History distinguishes partial delivery from total failure and unconfirmed timeouts. Follow-up messages do not consume additional occurrences.

The integration saves the occurrence count before calling providers. It releases that slot on a known total failure. If shutdown interrupts provider dispatch, a channel might already have accepted the message. History records the interruption and the count stays reserved to avoid duplicate sends. A crash after reservation also retains that count. The integration does not automatically retry delivery.

Watches can listen for another watch's lifecycle events. Each watch participates at most once in a recent chain, with a limit of 16 hops. Only successful deliveries emit `conditional_notifications_triggered`.

The integration rechecks the watch before dispatch. If it expires while the message is being rendered, the send is skipped. A provider may still finish a send that was already in progress. That result appears in History without firing a late trigger event for the expired watch.

When a resolution arrives during delivery and still applies, the integration saves it with the outcome. It publishes the trigger before the resolution. A newer alert supersedes a pending resolution message for the previous alert.

The integration deliberately supports a bounded set of trigger and condition definitions rather than arbitrary action execution.

## Development

```bash
python -m pip install -r requirements_test.txt
ruff format --check .
ruff check .
mypy custom_components/conditional_notifications
pytest
cd frontend
npm ci
npx playwright install chromium
npm run lint
npm test
npm run test:browser
npm run build
```

CI runs backend tests against Home Assistant 2026.6.0, 2026.7.3, and 2026.10.4, plus browser regressions, ESLint, HACS, and hassfest validation. Update the current-version matrix entry when adopting a newer HA release.

The browser fixture exercises the actual panel modules and DOM events with a small HA connection/selector contract fixture; it does not require a live Home Assistant instance. Backend native-runtime regressions use Home Assistant's real trigger, condition, entity registry, and template helpers.

Frontend features use explicit class inheritance; only the final composed panel registers the custom element. Loading, refresh, and live subscription each have one implementation. Stable data attributes identify editor sections instead of translated heading text.

The committed frontend panel is a dependency-free ES module and the build is expected to be idempotent; CI fails if rebuilding changes the committed output.

## License

MIT
