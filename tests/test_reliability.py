"""End-to-end regression tests with HA helpers, temporary storage and stub providers."""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from custom_components import conditional_notifications as integration
from custom_components.conditional_notifications import delivery
from custom_components.conditional_notifications import manager as core
from custom_components.conditional_notifications.const import DOMAIN
from custom_components.conditional_notifications.llm import ActionTool, CreateTool
from custom_components.conditional_notifications.models import NotificationRecord
from custom_components.conditional_notifications.optimized_manager import (
    LifecycleNotificationManager,
)
from custom_components.conditional_notifications.services import (
    async_register_services,
    async_unregister_services,
)
from custom_components.conditional_notifications.snapshots import runtime_snapshot
from custom_components.conditional_notifications.storage import NotificationStore
from custom_components.conditional_notifications.validation import DefinitionError
from homeassistant import loader
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition, llm, trigger
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

pytestmark = pytest.mark.asyncio
OK = [{"channel": "stub", "success": True}]
DOOR = {"type": "state", "entity_id": "binary_sensor.door", "to": "on"}
SIGNAL = {"type": "named", "trigger_id": "review"}


@pytest.fixture
async def manager(tmp_path, monkeypatch):
    """Use the same HA components as tests/test_review_regressions, with the production manager."""
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    await trigger.async_setup(hass)
    await condition.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    await er.async_load(hass, load_empty=True)
    instance = LifecycleNotificationManager(hass, {})
    hass.data[DOMAIN] = {"manager": instance}
    monkeypatch.setattr(core, "async_deliver", AsyncMock(return_value=OK))
    async_register_services(hass, instance)
    yield instance
    await instance.async_shutdown()
    await hass.async_stop(force=True)


def ordinary_user(manager):
    user = SimpleNamespace(
        is_admin=False,
        is_active=True,
        permissions=SimpleNamespace(
            access_all_entities=lambda _: True, check_entity=lambda *_: True
        ),
    )
    manager.hass.auth = SimpleNamespace(async_get_user=AsyncMock(return_value=user))
    return user


async def create(manager, owner=None, **changes):
    definition = {
        "name": "Kitchen motion",
        "title": "Kitchen",
        "message": "Activity",
        "triggers": [SIGNAL],
        "repeat_policy": "every",
        **changes,
    }
    data = await manager.async_create(definition, owner)
    return manager.store.records[data["id"]]


def on_disk(manager):
    return json.loads(Path(manager.store._store.path).read_text(encoding="utf-8"))["data"][
        "records"
    ]


async def test_runtime_payload_cannot_prevent_future_saves(manager):
    first = await create(manager, triggers=[{"type": "event", "event_type": "local_signal"}])
    manager.hass.bus.async_fire("local_signal", {"answer": b"abc"})
    await manager.hass.async_block_till_done()
    second = await create(manager, name="Independent watch")
    saved = {item["id"]: item["notification_count"] for item in on_disk(manager)}
    assert saved == {first.id: 1, second.id: 0}
    loaded = NotificationStore(manager.hass)
    await loaded.async_load()
    assert loaded.records[first.id].last_trigger["event_data"] == {"answer": "<unsupported>"}
    assert second.id in loaded.records


async def test_wrong_llm_reference_is_not_a_mutation(manager):
    record = await create(manager, triggers=[DOOR])
    tool = ActionTool(manager)
    context = llm.LLMContext(
        platform="test", context=None, language="en", assistant="conversation", device_id=None
    )
    response = await tool.async_call(
        manager.hass,
        llm.ToolInput(
            tool_name="ManageConditionalNotification",
            tool_args=tool.parameters(
                {
                    "action": "pause",
                    "reference": "Unrelated name",
                    "entity_hint": DOOR["entity_id"],
                }
            ),
        ),
        context,
    )
    assert not record.paused
    if hasattr(llm, "ToolResult"):
        assert isinstance(response, llm.ToolResult) and response.error
    assert getattr(response, "data", response)["error"] == "not_found"


@pytest.mark.parametrize("reference", ["", "  ", "\n\t"])
async def test_blank_reference_is_not_clear_all(manager, reference):
    await create(manager)
    await create(manager, name="Second")
    with pytest.raises(HomeAssistantError, match="cannot be blank"):
        await manager.hass.services.async_call(
            DOMAIN,
            "clear_history",
            {"notification_id": reference},
            blocking=True,
            return_response=True,
        )
    with pytest.raises(DefinitionError):
        await manager.async_clear_history(reference)
    assert len(manager.store.history) == 2


async def test_named_service_and_delivery_control(manager):
    record = await create(manager, repeat_policy="once")
    await manager.hass.services.async_call(
        DOMAIN, "fire_named_trigger", {"trigger_id": "review"}, blocking=True
    )
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1 and not record.enabled
    assert core.async_deliver.await_count == 1
    assert on_disk(manager)[0]["notification_count"] == 1


async def test_exact_candidates_only(manager):
    first = await create(manager, triggers=[DOOR])
    other = await create(manager)
    assert manager.resolve(first.name, None, False, entity_hint=DOOR["entity_id"]) is first
    with pytest.raises(core.AmbiguousReference):
        manager.resolve(other.name, None, False, entity_hint="sensor.missing")


async def test_history_clear_explicit_scope_and_refresh(manager):
    first = await create(manager)
    other = await create(manager, name="Second")
    changes = []
    manager.subscribe(changes.append)
    result = await manager.hass.services.async_call(
        DOMAIN, "clear_history", {"notification_id": first.id}, blocking=True, return_response=True
    )
    assert result == {"removed": 1}
    assert [item.notification_id for item in manager.store.history] == [other.id]
    assert changes[-1]["event"] == "history_cleared"
    assert changes[-1]["record"] is None
    result = await manager.hass.services.async_call(
        DOMAIN, "clear_history", {}, blocking=True, return_response=True
    )
    assert result == {"removed": 1}
    assert not manager.store.history


async def test_private_history_omits_raw_context(manager):
    manager.options["retain_content"] = False
    await create(
        manager, triggers=[{"type": "event", "event_type": "local_signal"}], message="private text"
    )
    manager.hass.bus.async_fire("local_signal", {"nested": {"value": "private attribute"}})
    await manager.hass.async_block_till_done()
    items = manager.history_for_user(None, True)
    assert items[0]["event"] == "notification_sent"
    assert items[0]["details"] == {"occurrence": 1}
    assert "private" not in json.dumps(items)


async def test_bounded_snapshot_covers_cycles_and_non_json_values():
    value = {"bad": float("inf"), "big": 2**80, "text": "\ud800", "items": []}
    value["items"].append(value)
    rendered = json.dumps(runtime_snapshot(value), allow_nan=False, ensure_ascii=False).encode()
    assert b"<truncated>" in rendered
    assert b"<large integer>" in rendered
    assert len(runtime_snapshot(["a"] * 5000)) < 2100
    assert len(runtime_snapshot("x" * 100000)) < 20000


async def test_reject_unsavable_configuration_before_creation(manager):
    with pytest.raises(DefinitionError):
        await create(
            manager, triggers=[{"type": "event", "event_type": "test", "event_data": {"bad": b"x"}}]
        )
    assert not manager.store.records


@pytest.mark.parametrize("bad_data", [{"records": {}}, {"history": "bad"}, []])
async def test_invalid_store_envelope_cannot_be_overwritten(manager, bad_data):
    store = NotificationStore(manager.hass)
    store._store = SimpleNamespace(
        async_load=AsyncMock(return_value=bad_data), async_save=AsyncMock()
    )
    with pytest.raises(HomeAssistantError):
        await store.async_load()
    store._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("kind", ["type", "trigger"])
async def test_independent_timer_survives_delivery(manager, kind):
    hass = manager.hass
    hass.states.async_set("binary_sensor.door", "off")
    door = {kind: "state", "entity_id": "binary_sensor.door", "to": "on", "for": 1}
    record = await create(
        manager, triggers=[door, {"trigger": "event", "event_type": "local_signal"}]
    )
    hass.states.async_set("binary_sensor.door", "on")
    await hass.async_block_till_done()
    hass.bus.async_fire("local_signal")
    await hass.async_block_till_done()
    assert record.notification_count == 1
    await asyncio.sleep(1.35)
    await hass.async_block_till_done()
    assert record.notification_count == 2


async def test_failed_edit_preserves_working_watch(manager):
    record = await create(manager)
    old_revision = record.revision
    before = on_disk(manager)
    history = list(manager.store.history)
    original = manager._runtimes[record.id]
    with pytest.raises(DefinitionError):
        await manager.async_update(
            record, {"triggers": [{"trigger": "event", "event_type": "{{ 1 / 0 }}"}]}
        )
    assert on_disk(manager)[0]["revision"] == old_revision
    assert on_disk(manager) == before
    assert manager.store.history == history
    assert manager._runtimes[record.id] is original and not original.cancelled
    await manager.hass.services.async_call(
        DOMAIN, "fire_named_trigger", {"trigger_id": "review"}, blocking=True
    )
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1


async def test_rejected_enable_cannot_report_watching(manager):
    owner = ordinary_user(manager)
    record = await create(manager, "owner", triggers=[DOOR])
    owner.is_active = False
    await manager.async_trigger_now(record)
    assert not record.enabled
    with pytest.raises(DefinitionError):
        await manager.async_set_enabled(record, True)
    assert not record.enabled and record.status == "error"


async def test_partial_group_must_not_silently_succeed(manager):
    baseline = manager.hass.bus.async_listeners().get("local_two", 0)
    with pytest.raises(DefinitionError):
        await create(
            manager,
            triggers=[
                {
                    "triggers": [
                        {"trigger": "event", "event_type": "local_one", "enabled": "{{ 1 / 0 }}"},
                        {"trigger": "event", "event_type": "local_two"},
                    ]
                }
            ],
        )

    assert manager.hass.bus.async_listeners().get("local_two", 0) == baseline
    assert not manager.store.records and not manager.store.history


async def test_setup_retry_cannot_leave_two_listeners(manager, monkeypatch):
    """Simulate a platform setup error after the integration has attached its watches."""
    hass = manager.hass
    await create(manager, triggers=[{"type": "event", "event_type": "local_signal"}])
    await manager.async_shutdown()
    async_unregister_services(hass)
    hass.data.pop(DOMAIN)
    callbacks = []
    entry = SimpleNamespace(
        options={"panel_enabled": False},
        async_on_unload=callbacks.append,
        add_update_listener=lambda _: lambda: None,
    )
    monkeypatch.setattr(integration, "async_register_llm_api", lambda *_: lambda: None)
    monkeypatch.setattr(integration, "async_register_websocket", lambda *_: None)
    monkeypatch.setattr(
        ConfigEntries,
        "async_forward_entry_setups",
        AsyncMock(side_effect=[RuntimeError("test platform failure"), None]),
    )
    with pytest.raises(RuntimeError, match="test platform failure"):
        await integration.async_setup_entry(hass, entry)
    failed = entry.runtime_data
    assert not failed._runtimes
    assert "manager" not in hass.data[DOMAIN]
    assert not hass.services.has_service(DOMAIN, "fire_named_trigger")
    # Mirror Home Assistant running registered cleanup callbacks on setup failure.
    while callbacks:
        result = callbacks.pop()()
        if asyncio.iscoroutine(result):
            await result
    try:
        assert await integration.async_setup_entry(hass, entry)
        from homeassistant.core import CoreState

        hass.set_state(CoreState.running)
        hass.bus.async_fire("homeassistant_started")
        await hass.async_block_till_done()
        hass.bus.async_fire("local_signal")
        await hass.async_block_till_done()
        assert core.async_deliver.await_count == 1
    finally:
        await failed.async_shutdown()
        await entry.runtime_data.async_shutdown()


async def test_next_pair_can_start_during_delivery(manager, monkeypatch):
    record = await create(
        manager,
        match="all_within",
        match_window=30,
        triggers=[SIGNAL, {"type": "named", "trigger_id": "other"}],
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def deliver(*args, **kwargs):
        started.set()
        await release.wait()
        return OK

    monkeypatch.setattr(core, "async_deliver", deliver)

    async def signal(index):
        await manager._async_trigger(
            record.id, record.revision, {"type": "named", "trigger_index": index}
        )

    await signal(0)
    first = asyncio.create_task(signal(1))
    await asyncio.wait_for(started.wait(), 3)
    second = asyncio.create_task(signal(0))
    try:
        await asyncio.wait([second], timeout=1)
    finally:
        release.set()
        await asyncio.gather(first, second)
    await signal(1)
    assert record.notification_count == 2


async def test_failed_setup_during_load_keeps_storage_and_existing_registrations(
    manager, monkeypatch
):
    hass = manager.hass
    await create(manager)
    before = on_disk(manager)
    failed = LifecycleNotificationManager(hass, {})
    failed.store.async_load = AsyncMock(side_effect=RuntimeError("cannot read file"))
    failed.store.async_save = AsyncMock()
    monkeypatch.setattr(integration, "LifecycleNotificationManager", lambda *_: failed)
    with pytest.raises(RuntimeError, match="cannot read"):
        await integration.async_setup_entry(hass, SimpleNamespace(options={}))
    assert failed._is_shutting_down()
    failed.store.async_save.assert_not_awaited()
    assert hass.data[DOMAIN]["manager"] is manager
    assert hass.services.has_service(DOMAIN, "fire_named_trigger")
    assert on_disk(manager) == before


async def test_delayed_attachment_failure_is_visible_and_persisted(manager, monkeypatch):
    available = dt_util.now() + timedelta(hours=1)
    record = await create(
        manager,
        available_from=available.isoformat(),
        triggers=[{"trigger": "event", "event_type": "{{ 1 / 0 }}"}],
    )
    runtime = manager._runtimes[record.id]
    monkeypatch.setattr(dt_util, "now", lambda: available + timedelta(seconds=1))
    await manager._async_start_watching(record, runtime)
    assert not record.enabled and record.status == "error"
    assert record.id not in manager._runtimes
    assert manager.store.history[-1].event == "error"
    assert on_disk(manager)[0]["status"] == "error"


@pytest.mark.parametrize("operation", ["resume", "rearm"])
async def test_revoked_access_cannot_restart_a_paused_watch(manager, operation):
    owner = ordinary_user(manager)
    record = await create(manager, "owner", triggers=[DOOR])
    await manager.async_set_paused(record, True)
    before = on_disk(manager)
    owner.is_active = False
    with pytest.raises(DefinitionError):
        if operation == "resume":
            await manager.async_set_paused(record, False)
        else:
            await manager.async_rearm(record)
    assert record.paused and record.status == "paused"
    assert on_disk(manager) == before


async def test_cancelled_edit_unwinds_only_new_subscriptions(manager, monkeypatch):
    record = await create(manager)
    runtime = manager._runtimes[record.id]
    before = on_disk(manager)
    started = asyncio.Event()
    cleanup = Mock()

    async def attach(candidate, *args):
        candidate.add(cleanup)
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.native_manager.async_attach_native_trigger",
        attach,
    )
    edit = asyncio.create_task(
        manager.async_update(
            record, {"triggers": [{"trigger": "event", "event_type": "local_signal"}]}
        )
    )
    await asyncio.wait_for(started.wait(), 3)
    edit.cancel()
    with pytest.raises(asyncio.CancelledError):
        await edit
    cleanup.assert_called_once()
    assert manager._runtimes[record.id] is runtime and not runtime.cancelled
    assert on_disk(manager) == before


async def test_failed_edit_preserves_alert_and_resolution_listener(manager, monkeypatch):
    clear = Mock()
    monkeypatch.setattr(core, "async_clear", clear)
    record = await create(manager, resolve_when={"type": "event", "event_type": "local_clear"})
    await manager.async_trigger_now(record)
    assert record.active_occurrence
    with pytest.raises(DefinitionError):
        await manager.async_update(
            record, {"resolve_when": {"trigger": "event", "event_type": "{{ 1 / 0 }}"}}
        )
    clear.assert_not_called()
    assert record.active_occurrence
    manager.hass.bus.async_fire("local_clear")
    await manager.hass.async_block_till_done()
    assert not record.active_occurrence
    clear.assert_called_once_with(manager.hass, record.id)


async def test_successful_edit_detaches_old_revision_only(manager):
    record = await create(manager, triggers=[{"trigger": "event", "event_type": "first"}])
    old = manager._runtimes[record.id]
    await manager.async_update(record, {"triggers": [{"trigger": "event", "event_type": "second"}]})
    assert old.cancelled
    manager.hass.bus.async_fire("first")
    manager.hass.bus.async_fire("second")
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1
    assert manager._runtimes[record.id].revision == record.revision == 2


async def test_only_one_expiry_per_cycle(manager):
    record = await create(
        manager, expires_at=(dt_util.now() + timedelta(days=1)).isoformat(), notify_on_expiry=True
    )
    await manager._async_expire(record.id, record.revision)
    assert core.async_deliver.await_count == 1
    await manager.async_set_enabled(record, False)
    assert core.async_deliver.await_count == 1


async def test_template_math_failure_rolls_back_once(manager):
    ordinary_user(manager)
    record = await create(manager, "owner", message="{{ 1 / 0 }}", repeat_policy="once")
    await manager.async_trigger_now(record)
    assert record.notification_count == 0 and record.enabled
    assert manager.store.history[-1].event == "template_error"
    assert not core.async_deliver.called


@pytest.mark.parametrize("key", ["type", "trigger"])
async def test_event_cannot_consume_its_own_repeat_budget(manager, key):
    # Always bounded. Do not remove the limit in this test.
    record = await create(
        manager,
        triggers=[{key: "event", "event_type": f"{DOMAIN}_triggered"}],
        repeat_policy="limited",
        max_notifications=3,
    )
    await manager.async_trigger_now(record)
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1


async def test_slow_failure_cannot_strand_limited_watch(manager, monkeypatch):
    record = await create(manager, repeat_policy="limited", max_notifications=2)
    started, release = asyncio.Event(), asyncio.Event()

    async def deliver(*args, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
            return [{"channel": "first", "success": False}]
        return OK

    monkeypatch.setattr(core, "async_deliver", deliver)
    first = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    second = asyncio.create_task(manager.async_trigger_now(record))
    try:
        # A future implementation could serialize sends. Give it a bounded wait.
        await asyncio.wait([second], timeout=1)
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert record.enabled and record.remaining() == 1
    assert record.last_delivery == OK
    assert manager._runtimes[record.id].ready
    await manager.hass.services.async_call(
        DOMAIN, "fire_named_trigger", {"trigger_id": "review"}, blocking=True
    )
    await manager.hass.async_block_till_done()
    assert record.notification_count == 2 and not record.enabled


async def test_shutdown_after_success_keeps_reservation(manager, monkeypatch):
    record = await create(manager, repeat_policy="once")
    save = manager.store.async_save
    called = asyncio.Event()

    async def block_once():
        if manager.store.history[-1].event == "notification_sent" and not called.is_set():
            called.set()
            await asyncio.Event().wait()
        await save()

    monkeypatch.setattr(manager.store, "async_save", block_once)
    manager._schedule_task(manager.async_trigger_now(record))
    await asyncio.wait_for(called.wait(), 3)
    await asyncio.wait_for(manager.async_shutdown(), 3)
    assert core.async_deliver.await_count == 1
    saved = on_disk(manager)[0]
    assert (saved["notification_count"], saved["enabled"]) == (1, False)


@pytest.mark.parametrize("first_success", [True, False])
@pytest.mark.parametrize("second_success", [True, False])
@pytest.mark.parametrize("first_finishes_last", [False, True])
async def test_settlement_order_with_same_timestamp(
    manager, monkeypatch, first_success, second_success, first_finishes_last
):
    """The latest result and count are independent of provider completion order."""
    record = await create(manager, repeat_policy="limited", max_notifications=2)
    fixed = dt_util.now()
    monkeypatch.setattr(dt_util, "now", lambda: fixed)
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    outcomes = [
        [{"channel": "first", "success": first_success}],
        [{"channel": "second", "success": second_success}],
    ]
    calls = iter(range(2))

    async def deliver(*args, **kwargs):
        index = next(calls)
        started[index].set()
        await release[index].wait()
        return outcomes[index]

    monkeypatch.setattr(core, "async_deliver", deliver)
    tasks = []
    try:
        for i in range(2):
            tasks.append(asyncio.create_task(manager.async_trigger_now(record)))
            await asyncio.wait_for(started[i].wait(), 3)
        assert not record.enabled
        assert on_disk(manager)[0]["notification_count"] == 2
        for index in (1, 0) if first_finishes_last else (0, 1):
            release[index].set()
            await asyncio.wait_for(tasks[index], 3)
    finally:
        for gate in release:
            gate.set()
        await asyncio.gather(*tasks)
    count = int(first_success) + int(second_success)
    assert record.notification_count == count
    assert record.last_delivery == outcomes[1]
    assert record.last_accepted_at == (fixed.isoformat() if count else None)
    assert record.enabled == (count < 2)
    assert manager._runtimes[record.id].ready == record.enabled
    assert not manager._delivery_store()
    assert on_disk(manager)[0] == record.as_dict()


async def test_failed_attempt_restores_previous_accepted_time(manager):
    record = await create(manager)
    await manager.async_trigger_now(record)
    accepted = record.last_accepted_at
    core.async_deliver.return_value = [{"success": False, "channel": "offline"}]
    await manager.async_trigger_now(record)
    assert record.last_accepted_at == accepted
    assert record.notification_count == 1


async def test_cancelled_final_write_after_failure_does_not_double_rollback(manager, monkeypatch):
    record = await create(manager)
    await manager.async_trigger_now(record)
    core.async_deliver.return_value = [{"success": False, "channel": "offline"}]
    save = manager.store.async_save
    called = asyncio.Event()

    async def block_once():
        if manager.store.history[-1].event == "delivery_failed" and not called.is_set():
            called.set()
            await asyncio.Event().wait()
        await save()

    monkeypatch.setattr(manager.store, "async_save", block_once)
    manager._schedule_task(manager.async_trigger_now(record))
    await asyncio.wait_for(called.wait(), 3)
    await asyncio.wait_for(manager.async_shutdown(), 3)
    assert on_disk(manager)[0]["notification_count"] == 1


async def test_interrupted_real_channels_preserve_reservation(manager, monkeypatch):
    manager.hass.states.async_set("notify.phone", "unknown")
    record = await create(
        manager,
        repeat_policy="once",
        delivery={
            "use_defaults": False,
            "persistent_notification": True,
            "notify_entities": ["notify.phone"],
        },
    )
    started = asyncio.Event()
    create_notification = Mock()

    async def blocked(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(delivery.persistent_notification, "async_create", create_notification)
    monkeypatch.setattr(delivery, "_async_service_call", blocked)
    monkeypatch.setattr(core, "async_deliver", delivery.async_deliver)
    manager._schedule_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.wait_for(manager.async_shutdown(), 3)
    create_notification.assert_called_once()
    assert manager.store.history[-1].event == "delivery_interrupted"
    assert on_disk(manager)[0]["notification_count"] == 1
    assert not record.enabled


async def test_expiry_during_failed_delivery_stays_terminal(manager, monkeypatch):
    record = await create(
        manager,
        repeat_policy="once",
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def deliver(*args, **kwargs):
        started.set()
        await release.wait()
        return [{"success": False, "channel": "offline"}]

    monkeypatch.setattr(core, "async_deliver", deliver)
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    try:
        await manager._async_expire(record.id, record.revision)
    finally:
        release.set()
        await task
    assert not record.enabled and not record.active_occurrence
    assert record.status == "expired"
    assert record.qualifying_match_seen and not record.notification_count
    assert record.id not in manager._runtimes


async def test_expiry_consumed_across_actions_updates_and_reload(manager):
    deadline = (dt_util.now() + timedelta(days=1)).isoformat()
    record = await create(manager, expires_at=deadline, notify_on_expiry=True)
    await manager._async_expire(record.id, record.revision)
    for toggle in (True, False):
        await manager.async_set_paused(record, toggle)
        await manager.async_set_enabled(record, toggle)
    await manager.async_update(record, {"title": "Changed", "enabled": True})
    await manager.async_update(record, {"cooldown": 10})
    assert record.status == "expired" and not record.enabled
    assert record.handled_expiry == deadline
    await manager.async_shutdown()
    await manager.async_initialize()
    restored = manager.store.records[record.id]
    assert restored.status == "expired" and restored.expiry_handled()
    assert core.async_deliver.await_count == 1
    await manager.async_update(
        restored, {"expires_at": (dt_util.now() + timedelta(days=1)).isoformat()}
    )
    assert restored.enabled and not restored.expiry_handled()
    await asyncio.gather(*(manager._async_expire(restored.id, restored.revision) for _ in range(3)))
    assert core.async_deliver.await_count == 2


async def test_mixed_event_chain_visits_each_watch_once(manager):
    records = [
        await create(
            manager,
            name=f"Listener {index}",
            triggers=[{key: "event", "event_type": f"{DOMAIN}_triggered"}],
            repeat_policy="limited",
            max_notifications=4,
        )
        for index, key in enumerate(("trigger", "type", "trigger"))
    ]
    await manager.async_trigger_now(records[0])
    await manager.hass.async_block_till_done()
    assert [record.notification_count for record in records] == [1, 1, 1]
    assert core.async_deliver.await_count == 3


async def test_failed_send_cannot_trigger_another_watch(manager):
    origin = await create(manager)
    other = await create(
        manager,
        triggers=[{"trigger": "event", "event_type": f"{DOMAIN}_triggered"}],
        repeat_policy="once",
    )
    core.async_deliver.side_effect = [[{"success": False, "channel": "offline"}], OK]
    await manager.async_trigger_now(origin)
    await manager.hass.async_block_till_done()
    assert core.async_deliver.await_count == 1
    assert other.notification_count == 0


@pytest.mark.parametrize("phase", ["expiry", "resolution"])
async def test_restricted_template_exception_in_other_phases(manager, phase):
    ordinary_user(manager)
    if phase == "expiry":
        record = await create(
            manager,
            "owner",
            expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
            notify_on_expiry=True,
            expiry_message="{{ 1 / 0 }}",
        )
        await manager._async_expire(record.id, record.revision)
        assert record.status == "expired"
        core.async_deliver.assert_not_awaited()
    else:
        record = await create(manager, "owner", resolve_when=DOOR, resolved_message="{{ 1 / 0 }}")
        await manager.async_trigger_now(record)
        manager.hass.states.async_set("binary_sensor.door", "off")
        manager.hass.states.async_set("binary_sensor.door", "on")
        await manager.hass.async_block_till_done()
        assert record.status == "watching"
        core.async_deliver.assert_awaited_once()
    assert manager.store.history[-1].event == "template_error"


async def test_old_expired_record_without_marker_remains_terminal(manager):
    record = await create(
        manager, expires_at=(dt_util.now() + timedelta(hours=1)).isoformat(), notify_on_expiry=True
    )
    await manager._async_expire(record.id, record.revision)
    data = record.as_dict()
    data.pop("handled_expiry")
    restored = NotificationRecord.from_dict(data)
    assert restored.expiry_handled()
    manager.store.records[restored.id] = restored
    await manager.async_rebuild(restored)
    await manager.async_set_enabled(restored, True)
    assert not restored.enabled and restored.status == "expired"
    assert core.async_deliver.await_count == 1


async def test_cancel_before_dispatch_restores_previous_slot(manager, monkeypatch):
    record = await create(manager, repeat_policy="limited", max_notifications=2)
    await manager.async_trigger_now(record)
    accepted = record.last_accepted_at
    started = asyncio.Event()

    async def render(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(core, "async_render", render)
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    await asyncio.wait_for(manager.async_shutdown(), 3)
    assert task.cancelled()
    assert record.last_accepted_at == accepted
    assert record.enabled and record.notification_count == 1
    assert on_disk(manager)[0]["notification_count"] == 1
    core.async_deliver.assert_awaited_once()


async def test_named_trigger_with_panel_defaults(manager):
    ordinary_user(manager)
    record = await create(
        manager,
        "owner",
        title="{{ trigger.friendly_name }}",
        message="{{ trigger.friendly_name }} matched at {{ trigger.timestamp.strftime('%H:%M') }}.",
    )
    assert (await manager.async_test(record))["delivery"][0]["success"]
    await manager.hass.services.async_call(
        DOMAIN, "fire_named_trigger", {"trigger_id": "review"}, blocking=True
    )
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1, record.last_delivery


async def test_resolution_respects_native_transformation(manager, monkeypatch):
    clear = Mock()
    monkeypatch.setattr(core, "async_clear", clear)
    manager.hass.states.async_set("sensor.temperature", "1")
    record = await create(
        manager,
        resolve_when={
            "trigger": "numeric_state",
            "entity_id": "sensor.temperature",
            "below": 5,
            "value_template": "{{ state.state | float * 10 }}",
        },
    )
    await manager.async_trigger_now(record)
    assert record.active_occurrence
    clear.assert_not_called()
    manager.hass.states.async_set("sensor.temperature", "0.1")
    await manager.hass.async_block_till_done()
    assert not record.active_occurrence
    clear.assert_called_once_with(manager.hass, record.id)


@pytest.mark.parametrize("enabled", [False, "{{ false }}"])
async def test_disabled_resolution_cannot_block_repeats(manager, enabled):
    record = await create(
        manager,
        resolve_when={
            "trigger": "state",
            "enabled": enabled,
            "entity_id": "binary_sensor.door",
            "to": "off",
        },
    )
    await manager.async_trigger_now(record)
    await manager.async_trigger_now(record)
    assert record.notification_count == 2


async def test_current_match_preserves_explicit_id(manager):
    manager.hass.states.async_set("binary_sensor.door", "on")
    record = await create(
        manager,
        triggers=[
            {"trigger": "state", "entity_id": "binary_sensor.door", "to": "on", "id": "arrived"}
        ],
        match_current_state=True,
        conditions=[{"condition": "trigger", "id": ["arrived"]}],
    )
    assert record.notification_count == 1, record.last_trigger


async def test_native_variables_reach_conditions(manager):
    record = await create(
        manager,
        triggers=[
            {"trigger": "event", "event_type": "local_signal", "variables": {"is_ready": True}}
        ],
        conditions=[{"condition": "template", "value_template": "{{ is_ready }}"}],
    )
    manager.hass.bus.async_fire("local_signal")
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1, record.last_trigger


async def test_readme_freezer_message_on_native_trigger(manager):
    ordinary_user(manager)
    manager.hass.states.async_set("sensor.temperature", "-11")
    record = await create(
        manager,
        "owner",
        triggers=[{"trigger": "numeric_state", "entity_id": "sensor.temperature", "above": -10}],
        message="The freezer is {{ trigger.value }} degrees",
    )
    sample = await manager.async_test(record)
    assert sample["sample"] and sample["message"] == "The freezer is -11.0 degrees"
    manager.hass.states.async_set("sensor.temperature", "-5")
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1, record.last_delivery
    assert record.last_trigger["value"] == -5
    assert record.last_trigger["previous_value"] == -11
    assert record.last_trigger["above"] == -10
    assert core.async_deliver.call_args.args[3] == "The freezer is -5.0 degrees"
    assert not (await manager.async_test(record))["sample"]


@pytest.mark.parametrize("duration", [False, True])
async def test_native_current_match_with_singleton_entity_live_variables_and_id(
    manager, monkeypatch, duration
):
    hass = manager.hass
    hass.states.async_set("binary_sensor.door", "on", {"friendly_name": "Door"})
    timers = []

    def schedule(_hass, seconds, callback):
        timers.append((seconds, callback))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", schedule
    )
    source = {
        "trigger": "state",
        "entity_id": ["binary_sensor.door"],
        "id": "opened",
        "to": "on",
        "variables": {"ready": "{{ trigger.to_state.state == 'on' }}"},
    }
    if duration:
        source["for"] = {"seconds": 2}
    record = await create(
        manager,
        triggers=[source],
        match_current_state=True,
        conditions=[
            {"condition": "trigger", "id": "opened"},
            {
                "condition": "template",
                "value_template": "{{ ready and trigger.to_state.last_changed.isoformat() is string }}",
            },
        ],
    )
    if duration:
        assert len(timers) == 1 and record.notification_count == 0
        assert timers[0][0] == 2
        timers[0][1](dt_util.now())
        await hass.async_block_till_done()
    assert record.notification_count == 1
    assert record.last_trigger["matched_current_state"] is True
    assert record.last_trigger["id"] == "opened"
    assert record.last_trigger["variables"]["ready"] is True
    assert on_disk(manager)[0]["last_trigger"]["to_state"]["state"] == "on"


async def test_native_default_id_is_the_notification_slot(manager):
    record = await create(
        manager,
        triggers=[SIGNAL, {"trigger": "event", "event_type": "local_signal"}],
        conditions=[{"condition": "trigger", "id": ["1"]}],
        message="{{ trigger.event_type }} {{ trigger.event_data.level }}",
    )
    manager.hass.bus.async_fire("local_signal", {"level": 12})
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1
    assert record.last_trigger["id"] == "1"
    assert record.last_trigger["trigger_index"] == 1
    assert core.async_deliver.call_args.args[3] == "local_signal 12"


@pytest.mark.parametrize("key", ["type", "trigger"])
async def test_first_test_uses_event_fields_without_changing_progress(manager, key):
    record = await create(
        manager,
        triggers=[{key: "event", "event_type": "local_signal", "event_data": {"mode": "busy"}}],
        title="{{ trigger.friendly_name }}",
        message="{{ trigger.event_type }} {{ trigger.event_data.mode }}",
    )
    before = record.as_dict()
    preview = await manager.async_test(record)
    assert preview["title"] == "local_signal"
    assert preview["message"] == "local_signal busy"
    assert record.as_dict() == before
    manager.hass.bus.async_fire("local_signal", {"mode": "busy"})
    await manager.hass.async_block_till_done()
    assert core.async_deliver.call_args.args[2:4] == (preview["title"], preview["message"])


@pytest.mark.parametrize("key", ["type", "trigger"])
async def test_unavailable_state_cannot_match_stale_attribute(manager, key):
    hass = manager.hass
    hass.states.async_set("sensor.power", "unavailable", {"mode": "active"})
    record = await create(
        manager,
        match_current_state=True,
        triggers=[{key: "state", "entity_id": "sensor.power", "attribute": "mode", "to": "active"}],
    )
    assert record.notification_count == 0
    hass.states.async_set("sensor.power", "ok", {"mode": "idle"})
    hass.states.async_set("sensor.power", "unavailable", {"mode": "active"})
    await hass.async_block_till_done()
    assert record.notification_count == 0
    hass.states.async_set("sensor.power", "ok", {"mode": "idle"})
    hass.states.async_set("sensor.power", "ok", {"mode": "active"})
    await hass.async_block_till_done()
    assert record.notification_count == 1


async def test_numeric_attribute_aliases_and_live_state_survive_transition(manager):
    manager.hass.states.async_set("sensor.unit", "ok", {"power": "0"})
    record = await create(
        manager,
        triggers=[
            {
                "trigger": "numeric_state",
                "entity_id": "sensor.unit",
                "attribute": "power",
                "above": 5,
            }
        ],
        conditions=[
            {
                "condition": "template",
                "value_template": "{{ trigger.to_state.state == 'ok' and trigger.to_state.last_updated.isoformat() is string }}",
            }
        ],
    )
    manager.hass.states.async_set("sensor.unit", "ok", {"power": "12.5"})
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1
    assert record.last_trigger["value"] == 12.5
    assert record.last_trigger["previous_value"] == 0


async def test_transformed_duration_is_not_proven_from_raw_state_on_restart(manager):
    manager.hass.states.async_set("sensor.temperature", "1")
    record = await create(
        manager,
        triggers=[
            {
                "trigger": "numeric_state",
                "entity_id": "sensor.temperature",
                "below": 5,
                "value_template": "{{ state.state | float * 10 }}",
                "for": 30,
            }
        ],
    )
    await manager.async_rebuild(record, prove_current_durations=True)
    assert not manager._runtimes[record.id]._duration


async def test_preexisting_disabled_resolution_is_released_on_restart(manager):
    record = await create(
        manager,
        resolve_when={
            "trigger": "state",
            "entity_id": "binary_sensor.door",
            "to": "off",
            "enabled": False,
        },
    )
    # Prior versions could persist a wait with no resolution listener.
    record.notification_count = 1
    record.active_occurrence = True
    record.status = "active"
    await manager.async_shutdown()
    await manager.async_initialize()
    restored = manager.store.records[record.id]
    assert restored.status == "watching" and not restored.active_occurrence
    assert not on_disk(manager)[0]["active_occurrence"]
    await manager.async_trigger_now(restored)
    assert restored.notification_count == 2


async def test_live_native_variables_do_not_leak_into_another_slot(manager):
    record = await create(
        manager,
        triggers=[
            {"trigger": "event", "event_type": "local_a", "variables": {"is_ready": True}},
            {"trigger": "event", "event_type": "local_b"},
        ],
        conditions=[{"condition": "template", "value_template": "{{ is_ready | default(false) }}"}],
    )
    manager.hass.bus.async_fire("local_a")
    manager.hass.bus.async_fire("local_b")
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1
    assert core.async_deliver.await_count == 1
    assert "variables" not in on_disk(manager)[0]["last_trigger"]


async def test_title_only_edit_from_panel_preserves_progress(manager):
    record = await create(manager, repeat_policy="once")
    await manager.async_trigger_now(record)
    assert not record.enabled
    # The panel fills in an empty conditions list when a service did not supply one.
    await manager.async_update(record, {**record.definition, "conditions": [], "title": "Renamed"})
    assert (record.enabled, record.notification_count) == (False, 1)


@pytest.mark.parametrize("policy", ["once", "limited"])
@pytest.mark.parametrize("operation", ["enable", "patch", "restore"])
async def test_exhausted_watch_requires_explicit_rearm(manager, policy, operation):
    record = await create(manager, repeat_policy=policy, max_notifications=1)
    await manager.async_trigger_now(record)
    if operation == "enable":
        await manager.async_set_enabled(record, True)
    elif operation == "patch":
        await manager.async_update(record, {"enabled": True, "title": "New title"})
    else:
        # Old versions could persist a completed watch as enabled.
        record.enabled = True
        record.status = "watching"
        await manager.async_shutdown()
        await manager.async_initialize()
        record = manager.store.records[record.id]
    await manager.async_trigger_now(record)
    assert core.async_deliver.await_count == 1
    assert not record.enabled and record.notification_count == 1
    assert not on_disk(manager)[0]["enabled"]
    assert not manager._runtimes[record.id].ready
    await manager.async_rearm(record)
    await manager.async_trigger_now(record)
    assert core.async_deliver.await_count == 2


async def test_reenable_preserves_active_resolution_on_last_slot(manager):
    record = await create(manager, repeat_policy="once", resolve_when=DOOR)
    await manager.async_trigger_now(record)
    assert record.active_occurrence
    await manager.async_set_enabled(record, False)
    await manager.async_set_enabled(record, True)
    assert record.active_occurrence and record.enabled and record.status == "active"
    manager.hass.states.async_set(DOOR["entity_id"], "on")
    await manager.hass.async_block_till_done()
    assert record.status == "resolved" and not record.enabled
    assert core.async_deliver.await_count == 1


async def test_stale_manual_trigger_waiting_for_lock_cannot_send_after_unload(manager):
    record = await create(manager)
    async with manager._lock(record.id):
        pending = asyncio.create_task(manager.async_trigger_now(record))
        await asyncio.sleep(0)
        assert not pending.done()
        await manager.async_shutdown()
    await pending
    core.async_deliver.assert_not_awaited()
    assert on_disk(manager)[0]["notification_count"] == 0


@pytest.mark.parametrize("phase", ["test", "resolution", "expiry"])
async def test_superseded_render_cannot_send_to_replacement_targets(manager, monkeypatch, phase):
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
        core.async_deliver.reset_mock()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def render(*args):
        entered.set()
        await finish.wait()
        return "Text for the original destination"

    monkeypatch.setattr(core, "async_render", render)
    if phase == "resolution":
        operation = manager._async_resolve(record.id, record.revision, {"type": "state"})
    elif phase == "expiry":
        operation = manager._async_expire(record.id, record.revision)
    else:
        operation = manager.async_test(record)
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await manager.async_update(
            record, {"delivery": {"use_defaults": False, "notify_entities": ["notify.new"]}}
        )
    finally:
        finish.set()
    if phase == "test":
        with pytest.raises(core.RevisionConflict):
            await task
    else:
        await task
    core.async_deliver.assert_not_awaited()


@pytest.mark.parametrize("phase", ["expiry", "resolution"])
async def test_waiting_transition_stops_at_shutdown(manager, phase):
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(hours=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
        core.async_deliver.reset_mock()
        operation = manager._async_resolve(record.id, record.revision, {"type": "state"})
    else:
        operation = manager._async_expire(record.id, record.revision)
    async with manager._lock(record.id):
        pending = asyncio.create_task(operation)
        await asyncio.sleep(0)
        assert not pending.done()
        await manager.async_shutdown()
        saved = on_disk(manager)
    await pending
    core.async_deliver.assert_not_awaited()
    assert on_disk(manager) == saved


async def test_native_fragment_is_checked_for_storage_after_placeholder_replacement(manager):
    record = await create(manager)
    with pytest.raises(DefinitionError):
        await create(
            manager, triggers=[{"trigger": "event", "event_type": "local", "alias": "\ud800"}]
        )
    await manager.async_update(record, {"title": "After invalid input"})
    assert on_disk(manager)[0]["definition"]["title"] == "After invalid input"


async def test_a_bad_duration_in_storage_does_not_block_other_watches(manager):
    healthy = await create(manager)
    broken = await create(manager)
    broken.definition["cooldown"] = 1e100
    await manager.async_shutdown()
    await manager.async_initialize()
    assert manager.store.invalid_records[0]["id"] == broken.id
    await manager.async_trigger_now(manager.store.records[healthy.id])
    assert core.async_deliver.await_count == 1


@pytest.mark.parametrize("failure", [WriteError("disk full"), OSError("no space")])
async def test_unwritten_reservation_never_reaches_provider_and_recovers(
    manager, monkeypatch, failure
):
    record = await create(manager, repeat_policy="once")
    issues = ir.async_get(manager.hass)
    with monkeypatch.context() as patch:
        patch.setattr(manager.store._store, "_write_prepared_data", Mock(side_effect=failure))
        await manager.async_trigger_now(record)
        core.async_deliver.assert_not_awaited()
        assert record.notification_count == 0 and record.enabled
        assert record.last_delivery[0]["channel"] == "storage"
        assert not record.last_delivery[0]["success"]
        assert on_disk(manager)[0]["notification_count"] == 0
        assert issues.async_get_issue(DOMAIN, "storage_write_failed") is not None
    await manager.async_trigger_now(record)
    assert on_disk(manager)[0]["notification_count"] == 1
    assert not record.enabled
    core.async_deliver.assert_awaited_once()
    assert issues.async_get_issue(DOMAIN, "storage_write_failed") is None


async def test_damaged_history_ids_can_still_page_after_reload(manager):
    record = await create(manager)
    for i in range(3):
        manager._add_history(record, "updated", str(i))
    manager.store.history[0].id = "a" * 129
    manager.store.history[1].id = manager.store.history[2].id
    await manager.async_shutdown()
    await manager.async_initialize()
    ids = []
    before = None
    for _ in range(4):
        page = manager.history_page_for_user("admin", True, None, limit=1, before=before)
        ids.append(page["items"][0]["id"])
        before = page["next_cursor"]
    assert before is None and len(set(ids)) == 4 and all(len(key) <= 128 for key in ids)
    saved = json.loads(Path(manager.store._store.path).read_text())["data"]["history"]
    assert [row["id"] for row in reversed(saved)] == ids


@pytest.mark.parametrize("phase", ["resolution", "expiry"])
async def test_secondary_send_waits_for_durable_transition(manager, monkeypatch, phase):
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
        core.async_deliver.reset_mock()
    with monkeypatch.context() as patch:
        patch.setattr(
            manager.store._store, "_write_prepared_data", Mock(side_effect=WriteError("disk full"))
        )
        if phase == "expiry":
            await manager._async_expire(record.id, record.revision)
        else:
            await manager._async_resolve(record.id, record.revision, {"type": "state"})
        core.async_deliver.assert_not_awaited()
        assert manager.store.history[-1].event == "delivery_failed"
        assert manager.store.history[-1].details["phase"] == phase
    # A new manager still shares the HA issue registry and must clear a stale warning.
    assert ir.async_get(manager.hass).async_get_issue(DOMAIN, "storage_write_failed") is not None
    other = NotificationStore(manager.hass)
    await other.async_load()
    await other.async_save()
    assert ir.async_get(manager.hass).async_get_issue(DOMAIN, "storage_write_failed") is None


@pytest.mark.parametrize("field", ["last_accepted_at", "last_trigger_at"])
async def test_extreme_persisted_time_cannot_break_the_list_or_trigger(manager, field):
    record = await create(manager, cooldown=120, debounce=120)
    setattr(record, field, "9999-12-31T23:59:59+00:00")
    assert record.public_dict()["next_eligible_at"] is None
    await manager.async_trigger_now(record)
    core.async_deliver.assert_not_awaited()
    assert record.last_ignored_reason


async def test_cancelled_reservation_cannot_overwrite_its_rollback(manager, monkeypatch):
    record = await create(manager, repeat_policy="once")
    store = manager.store._store
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = asyncio.Event()
    write = store._write_prepared_data

    def slow_disk(*args):
        if not started.is_set():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            write(*args)
            loop.call_soon_threadsafe(finished.set)
            return
        write(*args)

    monkeypatch.setattr(store, "_write_prepared_data", slow_disk)
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    try:
        # Without serialization the rollback finishes while the first write
        # is still in the executor, and the original reservation wins on disk.
        await asyncio.wait({task}, timeout=0.1)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(finished.wait(), 3)
    core.async_deliver.assert_not_awaited()
    assert record.notification_count == on_disk(manager)[0]["notification_count"] == 0


def revoke_observation(owner):
    owner.permissions.access_all_entities = lambda _: False
    owner.permissions.check_entity = lambda *_: False


async def test_expiry_after_owner_loses_entity_access(manager):
    owner = ordinary_user(manager)
    record = await create(
        manager,
        "owner",
        triggers=[DOOR],
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
    )
    revoke_observation(owner)
    await manager._async_expire(record.id, record.revision)
    core.async_deliver.assert_not_awaited()
    assert record.status == "error" and not record.enabled
    assert record.id not in manager._runtimes
    assert on_disk(manager)[0]["status"] == "error"


@pytest.mark.parametrize("phase", ["render", "stopped", "failed", "delivered"])
async def test_access_change_while_sending_preserves_only_sent_slots(manager, monkeypatch, phase):
    owner = ordinary_user(manager)
    record = await create(
        manager, "owner", triggers=[DOOR], repeat_policy="limited", max_notifications=2
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        if phase in {"render", "stopped"}:
            return "Title"
        return OK if phase == "delivered" else [{"channel": "stub", "success": False}]

    if phase in {"render", "stopped"}:
        monkeypatch.setattr(core, "async_render", hold)
    else:
        core.async_deliver.side_effect = hold
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    revoke_observation(owner)
    try:
        if phase != "render":
            with pytest.raises(DefinitionError):
                await manager.async_test(record)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    if phase in {"render", "stopped"}:
        core.async_deliver.assert_not_awaited()
    assert record.status == "error" and not record.enabled
    assert (
        record.notification_count
        == on_disk(manager)[0]["notification_count"]
        == int(phase == "delivered")
    )
    assert not manager._delivery_store()
    assert bool(record.last_accepted_at) == (phase == "delivered")
    owner.permissions.access_all_entities = lambda _: True
    owner.permissions.check_entity = lambda *_: True
    await manager.async_set_enabled(record, True)
    assert record.enabled and record.remaining() == (1 if phase == "delivered" else 2)


@pytest.mark.parametrize("removed", [True, False])
async def test_delivery_stops_if_owner_is_no_longer_active(manager, monkeypatch, removed):
    owner = ordinary_user(manager)
    record = await create(manager, "owner")
    if removed:
        manager.hass.auth.async_get_user.return_value = None
    else:
        owner.is_active = False
        owner.is_admin = True
    post = Mock()
    monkeypatch.setattr(delivery.persistent_notification, "async_create", post)
    send = AsyncMock()
    monkeypatch.setattr(delivery, "_async_service_call", send)
    results = await delivery.async_deliver(
        manager.hass,
        record,
        "Alert",
        "Activity",
        {
            "persistent_notification": True,
            "notify_services": ["mobile_app_test"],
            "notify_entities": ["notify.test"],
        },
    )
    post.assert_not_called()
    send.assert_not_awaited()
    assert results and not any(item["success"] for item in results)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("kind", ["state", "numeric_state"])
@pytest.mark.parametrize("duration", [False, True])
async def test_current_resolution_supplies_the_template_context(
    manager, monkeypatch, native, kind, duration
):
    timers = []

    def schedule(_hass, seconds, callback):
        timers.append((seconds, callback))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", schedule
    )
    manager.hass.states.async_set("sensor.door", "closed", {"friendly_name": "Door", "level": 1})
    source = {"trigger" if native else "type": kind, "entity_id": "sensor.door"}
    message = "{{ trigger.friendly_name }} {{ trigger.trigger_index }} "
    if kind == "state":
        source["to"] = "closed"
        message += "{{ trigger.to_state.state }}" if native else "{{ trigger.to_state }}"
        expected = "Door 1 closed"
    else:
        source.update(attribute="level", below=3)
        message += "{{ trigger.value | int }} {{ trigger.below | int }}"
        expected = "Door 1 1 3"
    if native:
        source.update(id="clear", variables={"label": "{{ trigger.to_state.state | upper }}"})
        message += " {{ trigger.id }} {{ trigger.variables.label }}"
        expected += " clear CLOSED"
    if duration:
        source["for"] = {"seconds": 2}
    record = await create(manager, resolve_when=source, resolved_message=message)
    await manager.async_trigger_now(record)
    if duration:
        assert record.active_occurrence and len(timers) == 1
        assert timers[0][0] == 2
        timers[0][1](dt_util.now())
        await manager.hass.async_block_till_done()
    assert not record.active_occurrence
    assert core.async_deliver.await_count == 2
    assert core.async_deliver.await_args.args[3] == expected
    details = manager.store.history[-1].details["trigger"]
    assert details["matched_current_resolution"] and details["current_value"] in ("closed", 1)


@pytest.mark.parametrize("still_true", [False, True])
async def test_resolution_during_delivery_keeps_transition_data_only_while_true(
    manager, still_true
):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold_first(*args, **kwargs):
        started.set()
        await release.wait()
        return OK

    core.async_deliver.side_effect = hold_first
    manager.hass.states.async_set("binary_sensor.door", "on")
    record = await create(
        manager,
        resolve_when={
            "trigger": "state",
            "id": "closed",
            "entity_id": "binary_sensor.door",
            "to": "off",
        },
        resolved_message="{{ trigger.id }} {{ trigger.from_state.state }} to {{ trigger.to_state.state }}",
    )
    pending = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    try:
        manager.hass.states.async_set("binary_sensor.door", "off")
        await manager.hass.async_block_till_done()
        assert manager._pending_resolution_store()
        if not still_true:
            manager.hass.states.async_set("binary_sensor.door", "on")
            await manager.hass.async_block_till_done()
    finally:
        release.set()
        await asyncio.wait_for(pending, 3)
    assert record.active_occurrence != still_true
    if still_true:
        assert core.async_deliver.await_count == 2
        assert core.async_deliver.await_args.args[3] == "closed on to off"
    else:
        core.async_deliver.assert_awaited_once()


@pytest.mark.parametrize("native", [False, True])
async def test_current_zone_resolution_includes_zone_and_person(manager, native):
    manager.hass.states.async_set(
        "zone.work", "0", {"friendly_name": "Work", "latitude": 51, "longitude": -8, "radius": 120}
    )
    manager.hass.states.async_set(
        "person.alex", "work", {"in_zones": ["zone.work"], "friendly_name": "Alex"}
    )
    definition = {
        "trigger" if native else "type": "zone",
        "entity_id": "person.alex",
        "zone" if native else "zone_entity_id": "zone.work",
        "event": "enter",
    }
    message = "{{ trigger.friendly_name }} {{ trigger.event }} "
    message += "{{ trigger.zone.attributes.friendly_name }}" if native else "{{ trigger.zone }}"
    record = await create(manager, resolve_when=definition, resolved_message=message)
    await manager.async_trigger_now(record)
    assert not record.active_occurrence
    assert core.async_deliver.await_args.args[3] == "Alex enter Work"


async def test_replaced_duration_ignores_queued_callback(manager, monkeypatch):
    timers = []

    def schedule(_hass, _seconds, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", schedule
    )
    manager.hass.states.async_set("binary_sensor.door", "off")
    record = await create(manager, triggers=[{**DOOR, "for": 10}])
    for state in ("on", "off", "on"):
        manager.hass.states.async_set("binary_sensor.door", state)
        await manager.hass.async_block_till_done()
    assert len(timers) == 2
    timers[0](dt_util.now())
    await manager.hass.async_block_till_done()
    core.async_deliver.assert_not_awaited()
    timers[1](dt_util.now())
    await manager.hass.async_block_till_done()
    assert record.notification_count == 1


async def test_out_of_range_numeric_attribute_cannot_break_an_active_watch(manager):
    manager.hass.states.async_set("sensor.level", "ok", {"load": 10**400})
    record = await create(
        manager,
        resolve_when={
            "type": "numeric_state",
            "entity_id": "sensor.level",
            "attribute": "load",
            "below": 10,
        },
    )
    await manager.async_trigger_now(record)
    assert record.active_occurrence
    manager.hass.states.async_set("sensor.level", "ok", {"load": 1})
    await manager.hass.async_block_till_done()
    assert not record.active_occurrence


async def test_scheduled_start_updates_subscribers_without_waiting_for_a_trigger(
    manager, monkeypatch
):
    available = dt_util.now() + timedelta(hours=1)
    record = await create(manager, available_from=available.isoformat())
    runtime = manager._runtimes[record.id]
    events = []
    manager.subscribe(events.append)
    assert record.public_dict()["currently_active"] is False
    monkeypatch.setattr(dt_util, "now", lambda: available + timedelta(seconds=1))
    await manager._async_start_watching(record, runtime)
    assert len(events) == 1
    assert events[0]["notification_id"] == record.id
    assert events[0]["record"]["currently_active"]
    assert events[0]["record"]["notification_count"] == 0
    assert manager.store.history[-1].event == "created"
    core.async_deliver.assert_not_awaited()


async def test_repair_never_persists_both_the_original_and_live_record(manager, monkeypatch):
    record = await create(manager)
    broken = record.as_dict()
    await manager.async_delete(record)
    broken["definition"]["triggers"] = []
    manager.store.invalid_records.append(broken)
    manager.store.invalid_reasons[record.id] = "Invalid triggers"
    await manager.store.async_save()
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        return OK

    core.async_deliver.side_effect = hold
    # The deadline is valid at submission but passes before attachment.
    deadline = dt_util.now() + timedelta(hours=1)
    prepare = manager._async_prepare_runtime

    async def at_deadline(*args, **kwargs):
        monkeypatch.setattr(dt_util, "now", lambda: deadline)
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(manager, "_async_prepare_runtime", at_deadline)
    definition = {
        **record.definition,
        "expires_at": deadline.isoformat(),
        "notify_on_expiry": True,
    }
    task = asyncio.create_task(manager.async_recover(record.id, definition, "admin", True))
    await asyncio.wait_for(started.wait(), 3)
    snapshot = json.loads(Path(manager.store._store.path).read_text())["data"]
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(snapshot["records"]) == 1 and snapshot["records"][0]["status"] == "expired"
    assert not snapshot["invalid_records"] and not snapshot["invalid_reasons"]
    assert manager.store.records[record.id].status == "expired"
    assert not manager.store.invalid_records
    await manager.async_shutdown()
    await manager.async_initialize()
    assert manager.store.records[record.id].status == "expired"
    core.async_deliver.assert_awaited_once()


async def test_failed_activation_restores_the_original_repair_and_reason(manager, monkeypatch):
    record = await create(manager)
    broken = record.as_dict()
    await manager.async_delete(record)
    broken["definition"]["triggers"] = []
    manager.store.invalid_records.append(broken)
    manager.store.invalid_reasons[record.id] = "Invalid triggers"
    await manager.store.async_save()

    async def fail_activation(*args, **kwargs):
        # A concurrent write may have captured the record during activation.
        await manager.store.async_save()
        raise HomeAssistantError("Cannot activate")

    monkeypatch.setattr(manager, "_async_finish_change", fail_activation)
    with pytest.raises(HomeAssistantError, match="Cannot activate"):
        await manager.async_recover(record.id, record.definition, "admin", True)
    assert record.id not in manager._runtimes
    assert record.id not in manager.store.records
    data = json.loads(Path(manager.store._store.path).read_text())["data"]
    assert not data["records"]
    assert data["invalid_records"] == [broken]
    assert data["invalid_reasons"] == {record.id: "Invalid triggers"}


@pytest.mark.parametrize("operation", ["create", "update", "pause", "disable", "rearm"])
async def test_cancel_after_publish_keeps_start_and_expiry_timers(manager, monkeypatch, operation):
    timers = []

    def schedule(_hass, _delay, callback):
        timers.append(callback)
        return lambda: timers.remove(callback)

    monkeypatch.setattr(core, "async_call_later", schedule)
    now = dt_util.now()
    schedule_fields = {
        "available_from": (now + timedelta(hours=1)).isoformat(),
        "expires_at": (now + timedelta(hours=2)).isoformat(),
    }
    if operation == "create":
        change = create(manager, **schedule_fields)
    else:
        record = await create(manager, **schedule_fields)
        assert len(timers) == 2
        if operation == "update":
            change = manager.async_update(record, {"title": "Changed"})
        elif operation == "pause":
            change = manager.async_set_paused(record, True)
        elif operation == "disable":
            change = manager.async_set_enabled(record, False)
        else:
            change = manager.async_rearm(record)

    written = asyncio.Event()
    save = manager.store.async_save

    async def hold_after_write():
        result = await save()
        if not written.is_set():
            written.set()
            await asyncio.Event().wait()
        return result

    monkeypatch.setattr(manager.store, "async_save", hold_after_write)
    task = asyncio.create_task(change)
    await asyncio.wait_for(written.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    await manager.hass.async_block_till_done()
    (stored,) = on_disk(manager)
    assert len(timers) == (1 if operation in {"pause", "disable"} else 2)
    assert manager._runtimes[stored["id"]].revision == stored["revision"]
    monkeypatch.setattr(dt_util, "now", lambda: now + timedelta(hours=3))
    timers[0](dt_util.now())
    await manager.hass.async_block_till_done()
    assert on_disk(manager)[0]["status"] == "expired"
    assert not timers
    core.async_deliver.assert_not_awaited()


async def test_cancelled_deletion_still_dismisses_and_broadcasts(manager, monkeypatch):
    record = await create(manager)
    clear = Mock()
    monkeypatch.setattr(core, "async_clear", clear)
    events = []
    manager.subscribe(events.append)
    save = manager.store.async_save

    async def cancel_after_write():
        await save()
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(manager.store, "async_save", cancel_after_write)
        with pytest.raises(asyncio.CancelledError):
            await manager.async_delete(record)
    assert not on_disk(manager)
    clear.assert_called_once_with(manager.hass, record.id)
    assert events[-1]["event"] == "deleted"


async def test_cancelled_waiting_writer_cannot_leave_a_published_watch_unsaved(manager):
    record = await create(manager)
    # Simulate another watch holding HA's store lock while the edit is published.
    async with manager.store._store._write_lock:
        task = asyncio.create_task(manager.async_update(record, {"title": "After"}))
        for _ in range(10):
            if record.definition["title"] == "After":
                break
            await asyncio.sleep(0)
        assert record.definition["title"] == "After"
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert on_disk(manager)[0]["definition"]["title"] == "After"


@pytest.mark.parametrize("defaults", [False, True])
async def test_notify_service_aliases_call_the_real_ha_registry_once(manager, defaults):
    calls = []

    async def receive(call):
        calls.append(call.service)

    manager.hass.services.async_register("notify", "mobile_app_lab", receive)
    targets = {
        "notify_services": ["Mobile_App_Lab", "notify.mobile_app_lab", "notify.MOBILE_APP_LAB"]
    }
    record = await create(
        manager, delivery={"use_defaults": defaults, **({} if defaults else targets)}
    )
    result = await delivery.async_deliver(manager.hass, record, "Alert", "Lab", targets)
    assert calls == ["mobile_app_lab"]
    assert result == [{"channel": "notify.mobile_app_lab", "success": True}]


async def test_concurrent_notify_targets_have_independent_ha_service_events(manager):
    events = []
    calls = []

    async def receive(call):
        calls.append(call.data["entity_id"])

    async def observe(event):
        if event.data.get("domain") == "notify":
            events.append(event.data["service_data"])

    manager.hass.services.async_register("notify", "send_message", receive)
    remove = manager.hass.bus.async_listen("call_service", observe)
    targets = ["notify.kitchen", "notify.hall"]
    for target in targets:
        manager.hass.states.async_set(target, "unknown")
    try:
        record = await create(manager, delivery={"use_defaults": False, "notify_entities": targets})
        result = await delivery.async_deliver(manager.hass, record, "Alert", "Lab", {})
        await manager.hass.async_block_till_done()
    finally:
        remove()
    assert all(row["success"] for row in result)
    assert sorted(calls) == sorted(targets)
    assert sorted(data["entity_id"] for data in events) == sorted(targets)


async def test_each_mobile_service_receives_independent_companion_buttons(manager):
    received = {}

    async def receive(call):
        actions = call.data["data"]["actions"]
        received[call.service] = actions[0]["title"]
        actions[0]["title"] = "Already handled"

    for target in ("alpha", "beta"):
        manager.hass.services.async_register("notify", target, receive)
    record = await create(
        manager,
        delivery={
            "use_defaults": False,
            "notify_services": ["alpha", "beta"],
            "companion": {"actions": [{"title": "Open", "uri": "/lab"}]},
        },
    )
    result = await delivery.async_deliver(manager.hass, record, "Alert", "Lab", {})
    assert all(row["success"] for row in result)
    assert received == {"alpha": "Open", "beta": "Open"}


@pytest.mark.parametrize(
    "target", ["", " ", "notify.", "notify.phone.one", "mobile app lab", "mobile_app_lab\n"]
)
async def test_reject_malformed_custom_service_before_publish(manager, target):
    invalid = {"use_defaults": False, "notify_services": [target]}
    with pytest.raises(DefinitionError) as err:
        await create(manager, delivery=invalid)
    assert err.value.field == "delivery.notify_services"
    assert not manager.store.records
    record = await create(manager)
    with pytest.raises(DefinitionError):
        await manager.async_update(record, {"delivery": invalid})
    assert record.revision == 1
    assert record.definition["delivery"] == {"use_defaults": True}


async def test_old_watch_with_an_invalid_service_keeps_its_working_channels(manager):
    record = await create(manager)
    record.definition["delivery"] = {
        "use_defaults": False,
        "notify_services": ["notify.", "mobile_app_lab"],
        "persistent_notification": True,
    }
    await manager.async_shutdown()
    await manager.async_initialize()
    restored = manager.store.records[record.id]
    await manager.async_update(restored, {"title": "New title"})
    assert restored.definition["delivery"] == record.definition["delivery"]
    assert restored.enabled and not manager.store.invalid_records

    received = []

    async def receive(call):
        received.append(call.service)

    manager.hass.services.async_register("notify", "mobile_app_lab", receive)
    results = await delivery.async_deliver(manager.hass, restored, "Alert", "Lab", {})
    assert received == ["mobile_app_lab"]
    by_channel = {row["channel"]: row["success"] for row in results}
    assert by_channel["notify.mobile_app_lab"] and not by_channel["notify."]


async def test_invalid_hidden_targets_cannot_be_activated_or_restored(manager):
    invalid = {"use_defaults": True, "notify_services": ["notify."]}
    record = await create(manager, delivery=invalid)
    custom = {**invalid, "use_defaults": False}
    with pytest.raises(DefinitionError, match="notify service"):
        await manager.async_update(record, {"delivery": custom})
    assert record.definition["delivery"]["use_defaults"]
    broken = record.as_dict()
    await manager.async_delete(record)
    broken["definition"]["delivery"] = custom
    manager.store.invalid_records.append(broken)
    with pytest.raises(DefinitionError, match="notify service"):
        await manager.async_recover(record.id, broken["definition"], "admin", True)
    assert manager.store.invalid_records == [broken] and not manager.store.records
    corrected = {**custom, "notify_services": ["Notify.Mobile_App_Lab"]}
    await manager.async_recover(
        record.id, {**record.definition, "delivery": corrected}, "admin", True
    )
    assert not manager.store.invalid_records and manager.store.records[record.id].enabled


@pytest.mark.parametrize("clear_snapshots", [False, True])
async def test_cancelled_history_clear_updates_other_panels(manager, clear_snapshots):
    record = await create(manager)
    await manager.async_trigger_now(record)
    changes = []
    manager.subscribe(changes.append)
    async with manager.store._store._write_lock:
        task = asyncio.create_task(
            manager.async_clear_history(record.id, clear_snapshots=clear_snapshots)
        )
        await asyncio.sleep(0)
        assert not manager.store.history
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    loaded = NotificationStore(manager.hass)
    await loaded.async_load()
    assert not loaded.history
    assert bool(loaded.records[record.id].last_trigger) is not clear_snapshots
    assert [change["event"] for change in changes] == [
        "reloaded" if clear_snapshots else "history_cleared"
    ]


async def test_cancelled_recovery_updates_other_panels(manager):
    original = await create(manager)
    await manager.async_delete(original)
    broken = original.as_dict()
    broken["definition"]["triggers"] = []
    manager.store.invalid_records.append(broken)
    await manager.store.async_save()
    changes = []
    manager.subscribe(changes.append)
    async with manager.store._store._write_lock:
        task = asyncio.create_task(
            manager.async_recover(original.id, original.definition, "admin", True)
        )
        for _ in range(20):
            if manager.store.history[-1].event == "recovered":
                break
            await asyncio.sleep(0)
        assert manager.store.history[-1].event == "recovered"
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    loaded = NotificationStore(manager.hass)
    await loaded.async_load()
    assert not loaded.invalid_records and original.id in loaded.records
    assert [change["event"] for change in changes] == ["recovered"]
    assert changes[0]["record"]["id"] == original.id


@pytest.mark.parametrize("operation", ["create", "update"])
async def test_deleted_during_expiry_is_not_republished(manager, operation, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        return OK

    core.async_deliver.side_effect = hold
    deadline = dt_util.now() + timedelta(days=1)
    finish = manager._async_finish_change

    async def cross_deadline(*args, **kwargs):
        monkeypatch.setattr(dt_util, "now", lambda: deadline)
        await finish(*args, **kwargs)

    expiry = {
        "expires_at": deadline.isoformat(),
        "notify_on_expiry": True,
    }
    if operation == "update":
        change = manager.async_update(await create(manager), expiry)
    else:
        change = manager.async_create(
            {"name": "Time", "title": "Time", "message": "End", "triggers": [SIGNAL], **expiry},
            None,
        )
    events = []
    manager.subscribe(events.append)
    monkeypatch.setattr(manager, "_async_finish_change", cross_deadline)
    task = asyncio.create_task(change)
    try:
        await asyncio.wait_for(started.wait(), 3)
        record = next(iter(manager.store.records.values()))
        await manager.async_delete(record)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert not manager.store.records and not on_disk(manager)
    assert [item["event"] for item in events] == ["deleted"]


@pytest.mark.parametrize("phase", ["expired", "resolved"])
@pytest.mark.parametrize("during", ["write", "delivery"])
async def test_cancelled_transition_finishes_local_cleanup(manager, monkeypatch, phase, during):
    record = await create(
        manager,
        repeat_policy="once",
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if phase == "resolved":
        await manager.async_trigger_now(record)
        core.async_deliver.reset_mock()
        change = manager._async_resolve(record.id, record.revision, {"type": "state"})
    else:
        change = manager._async_expire(record.id, record.revision)

    events = []
    manager.subscribe(events.append)
    clear = Mock()
    monkeypatch.setattr(core, "async_clear", clear)
    runtime = manager._runtimes[record.id]
    started = asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    core.async_deliver.side_effect = hold
    if during == "write":
        async with manager.store._store._write_lock:
            task = asyncio.create_task(change)
            await asyncio.sleep(0)
            assert record.status == phase
            task.cancel()
            await asyncio.sleep(0)
    else:
        task = asyncio.create_task(change)
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert on_disk(manager)[0]["status"] == phase
    assert runtime.cancelled
    if phase == "resolved":
        clear.assert_called_once_with(manager.hass, record.id)
    assert [item["event"] for item in events] == [phase]
    assert events[0]["record"]["status"] == phase
    assert core.async_deliver.await_count == int(during == "delivery")


@pytest.mark.parametrize("during", ["render", "delivery"])
@pytest.mark.parametrize("superseded_by", ["expiry", "next_cycle"])
async def test_superseded_resolution(manager, monkeypatch, during, superseded_by):
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    await manager.async_trigger_now(record)
    core.async_deliver.reset_mock()
    events = []
    manager.subscribe(events.append)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
        return "Text" if during == "render" else OK

    if during == "render":
        monkeypatch.setattr(core, "async_render", hold)
    else:
        core.async_deliver.side_effect = hold
    task = asyncio.create_task(
        manager._async_resolve(record.id, record.revision, {"type": "state"})
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        if superseded_by == "expiry":
            await manager._async_expire(record.id, record.revision)
            expected = "expired"
        else:
            await manager.async_trigger_now(record)
            await manager._async_resolve(record.id, record.revision, {"type": "state"})
            assert record.notification_count == 2 and not record.active_occurrence
            expected = "watching"
        events.clear()
        core.async_deliver.reset_mock()
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert record.status == on_disk(manager)[0]["status"] == expected
    core.async_deliver.assert_not_awaited()
    assert not events


async def test_resolution_waiting_on_owner_lookup_cannot_clear_a_new_alert(manager, monkeypatch):
    record = await create(manager, resolve_when=DOOR)
    await manager.async_trigger_now(record)
    started, release = asyncio.Event(), asyncio.Event()
    check = manager._async_check_observation_access

    async def hold_first(watch):
        if not started.is_set():
            started.set()
            await release.wait()
        await check(watch)

    monkeypatch.setattr(manager, "_async_check_observation_access", hold_first)
    pending = asyncio.create_task(
        manager._async_resolve(record.id, record.revision, {"type": "state"})
    )
    try:
        await asyncio.wait_for(started.wait(), 3)
        await manager._async_resolve(record.id, record.revision, {"type": "state"})
        await manager.async_trigger_now(record)
        assert record.notification_count == 2 and record.active_occurrence
    finally:
        release.set()
        await asyncio.wait_for(pending, 3)
    assert record.active_occurrence and on_disk(manager)[0]["active_occurrence"]


@pytest.mark.parametrize("phase", ["test", "resolution", "expiry"])
async def test_owner_lookup_finishing_after_delete_cannot_deliver(manager, monkeypatch, phase):
    ordinary_user(manager)
    record = await create(
        manager,
        "owner",
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
        operation = manager._async_resolve(record.id, record.revision, {"type": "state"})
    elif phase == "test":
        operation = manager.async_test(record)
    else:
        operation = manager._async_expire(record.id, record.revision)
    started, release = asyncio.Event(), asyncio.Event()
    identity = delivery._delivery_identity

    async def hold(*args):
        started.set()
        await release.wait()
        return await identity(*args)

    send = AsyncMock()
    post = Mock()
    manager.options["delivery"] = {
        "persistent_notification": True,
        "notify_entities": ["notify.phone"],
    }
    monkeypatch.setattr(delivery.persistent_notification, "async_create", post)
    monkeypatch.setattr(delivery, "_async_service_call", send)
    monkeypatch.setattr(delivery, "_delivery_identity", hold)
    monkeypatch.setattr(core, "async_deliver", delivery.async_deliver)
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(started.wait(), 3)
        await manager.async_delete(record)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    send.assert_not_awaited()
    post.assert_not_called()
    assert not on_disk(manager)


async def test_expiry_during_render_prevents_dispatch_and_releases_slot(manager, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        started.set()
        await release.wait()
        return "Text"

    record = await create(manager, expires_at=(dt_util.now() + timedelta(days=1)).isoformat())
    monkeypatch.setattr(core, "async_render", hold)
    task = asyncio.create_task(manager.async_trigger_now(record))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await manager._async_expire(record.id, record.revision)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    core.async_deliver.assert_not_awaited()
    assert record.status == "expired" and record.qualifying_match_seen
    assert record.notification_count == on_disk(manager)[0]["notification_count"] == 0


async def test_remaining_channels_recheck_watch_after_local_delivery(manager, monkeypatch):
    record = await create(manager)
    post = Mock()
    send = AsyncMock()
    monkeypatch.setattr(delivery.persistent_notification, "async_create", post)
    monkeypatch.setattr(delivery, "_async_service_call", send)
    results = await delivery.async_deliver(
        manager.hass,
        record,
        "Lab",
        "Ready",
        {
            "persistent_notification": True,
            "notify_entities": ["notify.phone"],
            "assist_satellites": ["assist_satellite.lab"],
            "notify_services": ["mobile_app_home"],
        },
        is_current=lambda: not post.called,
    )
    post.assert_called_once()
    send.assert_not_awaited()
    assert [row["success"] for row in results] == [True, False, False, False]


@pytest.mark.parametrize("outcome", ["sent", "failed", "queued_resolution"])
async def test_cancelled_final_write_publishes_and_keeps_resolution(manager, outcome):
    queued = outcome == "queued_resolution"
    record = await create(
        manager,
        repeat_policy="once",
        **({"resolve_when": DOOR, "resolved_message": "Cleared"} if queued else {}),
    )
    runtime = manager._runtimes[record.id]
    events = []
    manager.subscribe(events.append)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        return OK if outcome != "failed" else [{"channel": "stub", "success": False}]

    core.async_deliver.side_effect = hold
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    if queued:
        manager.hass.states.async_set("binary_sensor.door", "on")
        await manager.hass.async_block_till_done()
        assert manager._pending_resolution_store()
    async with manager.store._store._write_lock:
        release.set()
        for _ in range(20):
            if not manager._delivery_store():
                break
            await asyncio.sleep(0)
        assert not manager._delivery_store() and not task.done()
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    expected_events = {
        "sent": ["triggered"],
        "failed": ["delivery_failed"],
        "queued_resolution": ["triggered", "resolved"],
    }
    assert [item["event"] for item in events] == expected_events[outcome]
    assert (
        record.notification_count
        == on_disk(manager)[0]["notification_count"]
        == int(outcome != "failed")
    )
    assert events[-1]["record"]["status"] == on_disk(manager)[0]["status"]
    assert runtime.cancelled == (outcome != "failed")
    assert not record.active_occurrence and not manager._pending_resolution_store()
    core.async_deliver.assert_awaited_once()


@pytest.mark.parametrize("phase", ["render", "sent", "interrupted"])
async def test_second_cancellation_cannot_abandon_a_reserved_slot(manager, monkeypatch, phase):
    record = await create(
        manager,
        repeat_policy="once",
        resolve_when={"type": "event", "event_type": "local_clear"},
        resolved_message="Cleared",
    )
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError as err:
            if phase == "interrupted":
                raise delivery.DeliveryInterrupted from err
            raise
        return OK

    if phase == "render":
        monkeypatch.setattr(core, "async_render", hold)
    else:
        core.async_deliver.side_effect = hold
    task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(started.wait(), 3)
    await manager._async_resolve(
        record.id, record.revision, {"type": "event", "event_type": "local_clear"}
    )
    assert manager._pending_resolution_store()
    async with manager._lock(record.id):
        if phase == "sent":
            release.set()
            await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not manager._delivery_store() and not manager._pending_resolution_store()
    assert not record.active_occurrence
    assert (
        record.notification_count
        == on_disk(manager)[0]["notification_count"]
        == int(phase != "render")
    )
    assert on_disk(manager)[0]["status"] == ("watching" if phase == "render" else "resolved")
    assert core.async_deliver.await_count == int(phase != "render")
    if phase == "sent":
        assert record.last_delivery == OK


async def test_immediate_resolution_follows_trigger_event(manager):
    manager.hass.states.async_set("binary_sensor.door", "on")
    record = await create(manager, resolve_when=DOOR, repeat_policy="once")
    events = []
    manager.subscribe(events.append)
    await manager.async_trigger_now(record)
    assert [(item["event"], item["record"]["status"]) for item in events] == [
        ("triggered", "active"),
        ("resolved", "resolved"),
    ]


async def test_delivery_finishing_after_expiry_does_not_fire_a_late_trigger(manager):
    record = await create(manager, expires_at=(dt_util.now() + timedelta(days=1)).isoformat())
    started, release = asyncio.Event(), asyncio.Event()
    events = []
    manager.subscribe(events.append)

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        return OK

    core.async_deliver.side_effect = hold
    task = asyncio.create_task(manager.async_trigger_now(record))
    try:
        await asyncio.wait_for(started.wait(), 3)
        await manager._async_expire(record.id, record.revision)
    finally:
        release.set()
        await asyncio.wait_for(task, 3)
    assert record.status == "expired" and record.notification_count == 1
    assert [item["event"] for item in events] == ["expired", "notification_sent"]
    assert events[-1]["record"]["last_delivery"] == OK


@pytest.mark.parametrize("shutdown", [False, True])
async def test_queued_event_survives_cancellation_before_resolution_send(
    manager, monkeypatch, shutdown
):
    record = await create(
        manager,
        repeat_policy="once",
        resolve_when={"type": "event", "event_type": "local_clear"},
        resolved_message="Cleared",
    )
    rechecking = asyncio.Event()
    check = manager._async_check_observation_access

    async def hold(watch):
        if watch.last_delivery:
            rechecking.set()
            await asyncio.Event().wait()
        await check(watch)

    async def send(*args, **kwargs):
        await manager._async_resolve(
            record.id, record.revision, {"type": "event", "event_type": "local_clear"}
        )
        assert manager._pending_resolution_store()
        return OK

    monkeypatch.setattr(manager, "_async_check_observation_access", hold)
    core.async_deliver.side_effect = send
    task = manager._schedule_task(manager.async_trigger_now(record))
    await asyncio.wait_for(rechecking.wait(), 3)
    if shutdown:
        await asyncio.wait_for(manager.async_shutdown(), 3)
    else:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    loaded = NotificationStore(manager.hass)
    await loaded.async_load()
    assert loaded.records[record.id].status == "resolved"
    assert not loaded.records[record.id].active_occurrence
    assert [row.event for row in loaded.history[-2:]] == ["notification_sent", "resolved"]
    core.async_deliver.assert_awaited_once()


async def test_failed_save_of_queued_resolution_skips_follow_up(manager, monkeypatch):
    record = await create(
        manager,
        repeat_policy="once",
        resolve_when={"type": "event", "event_type": "local_clear"},
        resolved_message="Cleared",
    )
    save = manager.store.async_save

    async def fail_outcome():
        if record.last_delivery:
            return False
        return await save()

    async def send(*args, **kwargs):
        await manager._async_resolve(
            record.id, record.revision, {"type": "event", "event_type": "local_clear"}
        )
        return OK

    monkeypatch.setattr(manager.store, "async_save", fail_outcome)
    core.async_deliver.side_effect = send
    await manager.async_trigger_now(record)
    assert record.status == "resolved"
    assert manager.store.history[-1].event == "delivery_failed"
    assert manager.store.history[-1].details == {"phase": "resolution"}
    core.async_deliver.assert_awaited_once()


async def test_closed_live_subscriber_cannot_interrupt_a_transition(manager, caplog):
    def disconnected(payload):
        raise ConnectionError("Panel closed")

    manager.hass.data[DOMAIN]["subscribers"] = {disconnected}
    events = []
    manager.subscribe(events.append)
    manager.hass.states.async_set("binary_sensor.door", "on")
    record = await create(manager, repeat_policy="once", resolve_when=DOOR)
    await manager.async_trigger_now(record)
    assert record.status == on_disk(manager)[0]["status"] == "resolved"
    assert [item["event"] for item in events] == ["created", "triggered", "resolved"]
    assert "Failed to notify a Conditional Notifications subscriber" in caplog.text


@pytest.mark.parametrize("phase", ["render", "identity", "provider"])
@pytest.mark.parametrize("resolving", [False, True])
async def test_deadline_wins_even_before_timer_runs(manager, monkeypatch, phase, resolving):
    deadline = dt_util.now() + timedelta(days=1)
    record = await create(
        manager,
        expires_at=deadline.isoformat(),
        repeat_policy="once",
        resolve_when=DOOR,
        resolved_message="Back to normal",
    )
    if resolving:
        await manager.async_trigger_now(record)
    events = []
    manager.subscribe(events.append)
    identity = delivery._delivery_identity

    def advance_clock(*args, **kwargs):
        monkeypatch.setattr(dt_util, "now", lambda *args, **kwargs: deadline)

    async def lookup(*args):
        if phase == "identity":
            advance_clock()
        return await identity(*args)

    async def render(*args):
        if phase == "render":
            advance_clock()
        return "Text"

    post = Mock(side_effect=advance_clock)
    monkeypatch.setattr(core, "async_render", render)
    monkeypatch.setattr(delivery, "_delivery_identity", lookup)
    monkeypatch.setattr(delivery.persistent_notification, "async_create", post)
    monkeypatch.setattr(core, "async_deliver", delivery.async_deliver)
    if resolving:
        await manager._async_resolve(record.id, record.revision, {"type": "state"})
    else:
        await manager.async_trigger_now(record)

    assert post.call_count == int(phase == "provider")
    assert record.notification_count == int(resolving or phase == "provider")
    assert record.status == on_disk(manager)[0]["status"] == "expired"
    await manager._async_expire(record.id, record.revision)
    assert [item["event"] for item in events] == ["expired"]
    assert not manager._delivery_store()


@pytest.mark.parametrize("keep_first", [False, True])
async def test_pending_owner_check_only_resolves_the_original_attempt(
    manager, monkeypatch, keep_first
):
    """Retry the same slot at the same timestamp while an earlier check waits."""
    record = await create(manager, resolve_when=DOOR, repeat_policy="once")
    now = dt_util.now()
    monkeypatch.setattr(dt_util, "now", lambda *args, **kwargs: now)
    sending, finish = asyncio.Event(), asyncio.Event()
    checking, release = asyncio.Event(), asyncio.Event()
    authorize = manager._async_check_observation_access

    async def provider(*args, **kwargs):
        sending.set()
        await finish.wait()
        return [{"channel": "stub", "success": keep_first}]

    async def check(watch):
        if not checking.is_set():
            checking.set()
            await release.wait()
        await authorize(watch)

    core.async_deliver.side_effect = provider
    delivery_task = asyncio.create_task(manager.async_trigger_now(record))
    await asyncio.wait_for(sending.wait(), 3)
    monkeypatch.setattr(manager, "_async_check_observation_access", check)
    resolving = asyncio.create_task(
        manager._async_resolve(record.id, record.revision, {"type": "state"})
    )
    try:
        await asyncio.wait_for(checking.wait(), 3)
        finish.set()
        await asyncio.wait_for(delivery_task, 3)
        if not keep_first:
            assert record.notification_count == 0
            core.async_deliver.side_effect = None
            await manager.async_trigger_now(record)
        assert record.notification_count == 1 and record.active_occurrence
    finally:
        finish.set()
        release.set()
        await asyncio.wait_for(resolving, 3)

    assert record.status == ("resolved" if keep_first else "active")
    assert on_disk(manager)[0]["active_occurrence"] is not keep_first


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("queued", [False, True])
async def test_expiry_during_resolution_save_preserves_the_cleanup_policy(
    manager, monkeypatch, clear, queued
):
    deadline = dt_util.now() + timedelta(days=1)
    record = await create(
        manager,
        expires_at=deadline.isoformat(),
        repeat_policy="once",
        resolve_when={"type": "event", "event_type": "closed"},
        clear_on_resolve=clear,
        resolved_message="Back to normal",
    )
    save = manager.store.async_save
    dismiss = Mock()
    monkeypatch.setattr(core, "async_clear", dismiss)
    resolution = {"type": "event", "event_type": "closed"}

    async def expire_during_save():
        saved = await save()
        if record.status == "resolved":
            monkeypatch.setattr(dt_util, "now", lambda *args, **kwargs: deadline)
        return saved

    async def deliver(*args, **kwargs):
        if queued:
            await manager._async_resolve(record.id, record.revision, resolution)
        return OK

    monkeypatch.setattr(manager.store, "async_save", expire_during_save)
    core.async_deliver.side_effect = deliver
    await manager.async_trigger_now(record)
    if not queued:
        await manager._async_resolve(record.id, record.revision, resolution)
    assert record.status == on_disk(manager)[0]["status"] == "expired"
    assert dismiss.call_count == int(clear)
    if clear:
        dismiss.assert_called_once_with(manager.hass, record.id)
    assert core.async_deliver.await_count == 1


@pytest.mark.parametrize("target", ["notify.phone", "assist_satellite.room"])
async def test_unavailable_target_releases_slot_and_unknown_can_send(manager, monkeypatch, target):
    key = "notify_entities" if target.startswith("notify.") else "assist_satellites"
    record = await create(
        manager, repeat_policy="once", delivery={"use_defaults": False, key: [target]}
    )
    send = AsyncMock()
    monkeypatch.setattr(core, "async_deliver", delivery.async_deliver)
    monkeypatch.setattr(delivery, "_async_service_call", send)
    for state in (None, "unavailable", "unknown"):
        if state:
            manager.hass.states.async_set(target, state)
        await manager.async_trigger_now(record)
        assert record.notification_count == send.await_count == int(state == "unknown")
        assert record.last_delivery[0]["success"] == (state == "unknown")


@pytest.mark.parametrize("mixed", [False, True])
async def test_timeout_keeps_one_shot_slot_without_replaying_channels(manager, monkeypatch, mixed):
    record = await create(
        manager,
        repeat_policy="once",
        delivery={
            "use_defaults": False,
            "persistent_notification": mixed,
            "notify_services": ["mobile_app_lab"],
        },
    )
    send = AsyncMock(side_effect=TimeoutError())
    post = Mock()
    monkeypatch.setattr(core, "async_deliver", delivery.async_deliver)
    monkeypatch.setattr(delivery, "_async_service_call", send)
    monkeypatch.setattr(delivery.persistent_notification, "async_create", post)
    for _ in range(2):
        await manager.async_trigger_now(record)
    assert record.last_delivery[-1]["uncertain"] and not record.last_delivery[-1]["success"]
    assert send.await_count == 1 and post.call_count == int(mixed)
    assert record.notification_count == on_disk(manager)[0]["notification_count"] == 1
    assert not record.enabled
    assert manager.store.history[-1].event == (
        "notification_sent" if mixed else "delivery_interrupted"
    )


async def test_bad_voice_date_returns_correctable_tool_error(manager):
    tool = CreateTool(manager)
    definition = dict(
        name="Door",
        title="Door",
        message="Open",
        triggers=[SIGNAL],
        expires_at="2032-01-02T03:04:05",
    )
    result = await tool.async_call(
        manager.hass,
        llm.ToolInput(tool_name=tool.name, tool_args={"definition": definition}),
        SimpleNamespace(context=None),
    )
    if hasattr(llm, "ToolResult"):
        assert result.error
        result = result.data
    assert result["error"] == "invalid_definition" and result["field"] == "expires_at"
    assert not manager.store.records


@pytest.mark.parametrize("operation", ["pause", "disable"])
async def test_inactive_deadline_ends_without_no_event_message(manager, operation):
    r = await create(
        manager, expires_at=(dt_util.now() + timedelta(days=1)).isoformat(), notify_on_expiry=True
    )
    if operation == "pause":
        await manager.async_set_paused(r, True)
    else:
        await manager.async_set_enabled(r, False)
    await manager._async_expire(r.id, r.revision)
    assert r.expiry_handled() and r.status == "expired"
    core.async_deliver.assert_not_awaited()


async def test_new_and_duplicated_elapsed_deadlines_do_not_alert(manager):
    past = (dt_util.now() - timedelta(minutes=1)).isoformat()
    with pytest.raises(DefinitionError, match="future"):
        await create(manager, expires_at=past, notify_on_expiry=True)
    r = await create(manager)
    with pytest.raises(DefinitionError, match="future"):
        await manager.async_update(r, {"expires_at": past})
    r.definition.update(expires_at=past, notify_on_expiry=True)
    with pytest.raises(DefinitionError, match="future"):
        await manager.async_duplicate(r, None)
    assert len(manager.store.records) == 1
    core.async_deliver.assert_not_awaited()


@pytest.mark.parametrize("native", [False, True])
async def test_startup_waits_then_accepts_a_real_edge(manager, native):
    from homeassistant.core import CoreState

    h = manager.hass
    trigger = {
        "trigger" if native else "type": "state",
        "entity_id": "binary_sensor.door",
        "to": "on",
    }
    r = await create(manager, triggers=[trigger])
    await manager.async_shutdown()
    h.set_state(CoreState.starting)
    await manager.async_initialize()
    h.states.async_set("binary_sensor.door", "unavailable")
    h.states.async_set("binary_sensor.door", "on")
    await h.async_block_till_done()
    h.set_state(CoreState.running)
    h.bus.async_fire("homeassistant_started")
    await h.async_block_till_done()
    core.async_deliver.assert_not_awaited()
    h.states.async_set("binary_sensor.door", "off")
    h.states.async_set("binary_sensor.door", "on")
    await h.async_block_till_done()
    assert manager.store.records[r.id].notification_count == 1


async def test_temporary_attachment_retries_with_backoff_and_stops_on_delete(manager, monkeypatch):
    from custom_components.conditional_notifications import native_manager

    timers = []

    def later(hass, seconds, callback):
        timers.append((seconds, callback))
        return Mock()

    monkeypatch.setattr(native_manager, "async_call_later", later)
    r = await create(manager, triggers=[{"trigger": "event", "event_type": "lab_retry"}])
    await manager.async_shutdown()
    attach = native_manager.async_attach_native_trigger
    monkeypatch.setattr(
        native_manager,
        "async_attach_native_trigger",
        AsyncMock(side_effect=HomeAssistantError("not loaded")),
    )
    await manager.async_initialize()
    restored = manager.store.records[r.id]
    assert restored.status == "retrying" and not manager.store.invalid_records
    timers[0][1](None)
    await manager.hass.async_block_till_done()
    assert [delay for delay, _ in timers] == [5, 10]
    monkeypatch.setattr(native_manager, "async_attach_native_trigger", attach)
    timers[1][1](None)
    await manager.hass.async_block_till_done()
    manager.hass.bus.async_fire("lab_retry")
    await manager.hass.async_block_till_done()
    assert restored.notification_count == 1
    await manager.async_delete(restored)
    timers[1][1](None)
    await manager.hass.async_block_till_done()
    assert not manager._runtimes


async def test_title_edit_keeps_pending_duration_and_reload_does_not_repeat(manager, monkeypatch):
    timers = []

    def schedule(_hass, _seconds, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", schedule
    )
    h = manager.hass
    h.states.async_set("binary_sensor.door", "off")
    r = await create(
        manager, triggers=[{**DOOR, "for": 60}, {"type": "event", "event_type": "other_match"}]
    )
    h.states.async_set("binary_sensor.door", "on")
    await h.async_block_till_done()
    await manager.async_update(r, {"title": "Updated"})
    assert len(timers) == 1
    timers[0](dt_util.now())
    await h.async_block_till_done()
    assert r.notification_count == 1 and core.async_deliver.await_args.args[2] == "Updated"
    h.bus.async_fire("other_match")
    await h.async_block_till_done()
    assert r.notification_count == 2
    await manager.async_shutdown()
    await manager.async_initialize()
    assert len(timers) == 1
    h.states.async_set("binary_sensor.door", "off")
    h.states.async_set("binary_sensor.door", "on")
    await h.async_block_till_done()
    assert len(timers) == 2


async def test_future_start_honours_current_match(manager, monkeypatch):
    start = dt_util.now() + timedelta(hours=1)
    manager.hass.states.async_set("binary_sensor.door", "on")
    r = await create(
        manager, triggers=[DOOR], match_current_state=True, available_from=start.isoformat()
    )
    monkeypatch.setattr(dt_util, "now", lambda: start)
    await manager._async_start_watching(r, manager._runtimes[r.id])
    assert r.notification_count == 1


async def test_condition_rejection_does_not_consume_debounce(manager):
    r = await create(
        manager,
        debounce=60,
        conditions=[{"type": "state", "entity_id": "binary_sensor.door", "state": "on"}],
    )
    await manager.async_trigger_now(r)
    manager.hass.states.async_set("binary_sensor.door", "on")
    await manager.async_trigger_now(r)
    assert r.notification_count == 1


@pytest.mark.parametrize("clear", [False, True])
async def test_expiry_dismisses_active_local_alert_according_to_policy(manager, monkeypatch, clear):
    dismiss = Mock()
    monkeypatch.setattr(core, "async_clear", dismiss)
    r = await create(
        manager,
        resolve_when=DOOR,
        clear_on_resolve=clear,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
    )
    await manager.async_trigger_now(r)
    await manager._async_expire(r.id, r.revision)
    assert dismiss.call_count == int(clear)


async def test_condition_burst_is_bounded_and_survives_reload(manager, monkeypatch):
    other = await create(manager)
    watch = await create(
        manager, conditions=[{"type": "state", "entity_id": "sensor.test", "state": "ok"}]
    )
    manager.options["retain_content"] = False
    manager.options["history_max_records"] = 4
    save = AsyncMock(wraps=manager.store.async_save)
    monkeypatch.setattr(manager.store, "async_save", save)
    for _ in range(500):
        await manager.async_trigger_now(watch)
    assert save.await_count == 1
    await manager.async_shutdown()
    await manager.async_initialize()
    assert manager.store.history_for(other.id)
    rows = [row for row in manager.store.history_for(watch.id) if row["event"] == "ignored"]
    assert len(rows) == 1
    details = rows[0]["details"]
    assert details["rejection_count"] == 500
    assert details["first_rejected_at"] <= details["last_rejected_at"]
    assert "conditions" not in details


async def test_delete_quarantined_is_scoped_and_restores_on_failed_save(manager, monkeypatch):
    record = await create(manager)
    item = {"id": "broken", "owner_id": "owner", "definition": {}}
    manager.store.invalid_records.append(item)
    manager.store.invalid_reasons["broken"] = "bad"
    manager._refresh_repair_issue()
    issues = ir.async_get(manager.hass)
    assert issues.async_get_issue(DOMAIN, "watch_attention")
    with pytest.raises(core.NotFound):
        await manager.async_delete_quarantined("broken", "other", False)
    with monkeypatch.context() as patch:
        patch.setattr(manager.store, "async_save", AsyncMock(return_value=False))
        with pytest.raises(HomeAssistantError):
            await manager.async_delete_quarantined("broken", "owner", False)
    assert manager.store.invalid_records == [item]
    assert manager.store.invalid_reasons["broken"] == "bad"
    await manager.async_delete_quarantined("broken", "owner", False)
    assert issues.async_get_issue(DOMAIN, "watch_attention") is None
    await manager.async_shutdown()
    await manager.async_initialize()
    assert not manager.store.invalid_records and record.id in manager.store.records


async def test_ownership_repair_requires_deleted_owner_and_explicit_active_admin(manager):
    r = await create(manager)
    item = {**r.as_dict(), "owner_id": "former"}
    await manager.async_delete(r)
    manager.store.invalid_records.append(item)
    admin = SimpleNamespace(is_admin=True, is_active=True)
    users = {"admin": admin, "former": SimpleNamespace(is_admin=False, is_active=False)}
    manager.hass.auth = SimpleNamespace(async_get_user=AsyncMock(side_effect=users.get))
    with pytest.raises(DefinitionError):
        await manager.async_recover(r.id, r.definition, "admin", True, take_ownership=True)
    with pytest.raises(DefinitionError):
        await manager.async_recover(r.id, r.definition, "former", False, take_ownership=True)
    del users["former"]
    with pytest.raises(DefinitionError):
        await manager.async_recover(r.id, r.definition, "admin", True)
    with pytest.raises(DefinitionError):
        await manager.async_recover(
            r.id, {**r.definition, "triggers": []}, "admin", True, take_ownership=True
        )
    assert manager.store.invalid_records == [item]
    await manager.async_recover(r.id, r.definition, "admin", True, take_ownership=True)
    assert not manager.store.invalid_records
    assert manager.store.records[r.id].owner_id == "admin"
    assert on_disk(manager)[0]["owner_id"] == "admin"


async def test_removal_requires_explicit_purge(manager):
    r = await create(manager)
    await manager.async_shutdown()
    entry = SimpleNamespace(options={})
    await integration.async_remove_entry(manager.hass, entry)
    assert on_disk(manager)[0]["id"] == r.id
    entry.options["delete_data_on_remove"] = True
    await integration.async_remove_entry(manager.hass, entry)
    store = NotificationStore(manager.hass)
    await store.async_load()
    assert not store.records and not store.history


async def test_warning_checks_only_visible_entities_and_omits_elapsed_cooldown(manager):
    from custom_components.conditional_notifications.llm import _with_entity_warnings

    user = ordinary_user(manager)
    user.permissions.check_entity = lambda entity, _: entity != "sensor.hidden"
    r = await create(manager, cooldown=60)
    now = dt_util.now()
    r.last_accepted_at = (now - timedelta(seconds=60)).isoformat()
    result = r.public_dict(now)
    assert result["next_eligible_at"] is None
    result["definition"]["triggers"] = [
        {"entity_id": ["sensor.hidden", "sensor.typo", "sensor.present"]}
    ]
    manager.hass.states.async_set("sensor.present", "on")
    result = await _with_entity_warnings(manager.hass, result, "user")
    assert result["warnings"] == ["Check entity IDs that are not currently loaded: sensor.typo"]


@pytest.mark.parametrize("event", ["trigger", "resolve", "expire"])
@pytest.mark.parametrize("replace_observer", [False, True])
async def test_callback_queued_during_edit(manager, monkeypatch, event, replace_observer):
    r = await create(
        manager, resolve_when=DOOR, expires_at=(dt_util.now() + timedelta(days=1)).isoformat()
    )
    if event == "resolve":
        await manager.async_trigger_now(r)
    validate = manager._async_validate_definition_for_owner
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        await release.wait()
        return await validate(*args)

    monkeypatch.setattr(manager, "_async_validate_definition_for_owner", hold)
    changes = {"title": "New"}
    if replace_observer:
        changes["triggers"] = [{"type": "named", "trigger_id": "replacement"}]
    edit = asyncio.create_task(manager.async_update(r, changes))
    await entered.wait()
    context = {"type": "named", "trigger_index": 0}
    callback = manager._async_trigger if event == "trigger" else manager._async_resolve
    operation = (
        manager._async_expire(r.id, r.revision)
        if event == "expire"
        else callback(r.id, r.revision, context)
    )
    waiting = asyncio.create_task(operation)
    await asyncio.sleep(0)
    assert not waiting.done()
    release.set()
    await edit
    await waiting
    if replace_observer:
        assert r.notification_count == 0 and r.status == "watching"
    elif event == "expire":
        assert r.status == "expired"
    elif event == "resolve":
        assert not r.active_occurrence
    else:
        assert r.notification_count == 1 and core.async_deliver.await_args.args[2] == "New"


@pytest.mark.parametrize("new_edge", [False, True])
async def test_correlated_duration_reload_keeps_all_matches(manager, new_edge):
    r = await create(
        manager, triggers=[{**DOOR, "for": 60}, SIGNAL], match="all_within", match_window=30
    )
    manager.hass.states.async_set("binary_sensor.door", "on")
    await manager._async_trigger(
        r.id,
        r.revision,
        {"type": "state", "trigger_index": 0, "timestamp": dt_util.now().isoformat()},
    )
    if new_edge:
        manager.hass.states.async_set("binary_sensor.door", "off")
        manager.hass.states.async_set("binary_sensor.door", "on")
        await manager.hass.async_block_till_done()
    await manager._async_trigger(r.id, r.revision, {"type": "named", "trigger_index": 1})
    assert r.notification_count == 1
    await manager.async_shutdown()
    await manager.async_initialize()
    assert (0 in manager._runtimes[r.id]._duration) is new_edge


async def test_repair_rejects_an_elapsed_deadline_before_activation(manager):
    r = await create(manager)
    item = r.as_dict()
    await manager.async_delete(r)
    manager.store.invalid_records.append(item)
    edited = {
        **r.definition,
        "expires_at": (dt_util.now() - timedelta(minutes=1)).isoformat(),
        "notify_on_expiry": True,
    }
    with pytest.raises(DefinitionError, match="future"):
        await manager.async_recover(r.id, edited, "admin", True)
    assert manager.store.invalid_records == [item] and r.id not in manager.store.records
    core.async_deliver.assert_not_awaited()


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("attribute", [False, True])
async def test_duration_reloads_follow_continuous_predicate(
    manager, monkeypatch, native, attribute
):
    entity = "sensor.duration"
    timers = []

    def capture(_hass, _delay, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", capture
    )

    def set_value(value, flag="on"):
        manager.hass.states.async_set(entity, str(value), {"flag": flag})

    set_value(11)
    definition = {
        "entity_id": entity,
        "for": 60,
        "trigger" if native else "type": "state" if attribute else "numeric_state",
    }
    definition.update({"attribute": "flag", "to": "on"} if attribute else {"above": 10})
    r = await create(manager, triggers=[definition])
    await manager._async_trigger(
        r.id,
        r.revision,
        {
            "type": "state" if attribute else "numeric_state",
            "trigger_index": 0,
            "entity_id": entity,
        },
    )
    assert r.notification_count == 1
    set_value(12)
    await manager.hass.async_block_till_done()
    await manager.async_shutdown()
    await manager.async_initialize()
    assert not manager._runtimes[r.id]._duration
    set_value(9, "off")
    set_value(13)
    await manager.hass.async_block_till_done()
    await manager.async_shutdown()
    await manager.async_initialize()
    assert 0 in manager._runtimes[r.id]._duration


@pytest.mark.parametrize("success", [True, False])
async def test_numeric_continuity_during_provider_call(manager, success):
    entity = "sensor.inflight"
    manager.hass.states.async_set(entity, "11")
    r = await create(
        manager, triggers=[{"type": "numeric_state", "entity_id": entity, "above": 10, "for": 60}]
    )

    async def hold(*args, **kwargs):
        manager.hass.states.async_set(entity, "12")
        await asyncio.sleep(0)
        return [{"channel": "local", "success": success}]

    core.async_deliver.side_effect = hold
    await manager._async_trigger(
        r.id, r.revision, {"type": "numeric_state", "trigger_index": 0, "entity_id": entity}
    )
    await manager.async_shutdown()
    await manager.async_initialize()
    assert (0 in manager._runtimes[r.id]._duration) is not success


@pytest.mark.parametrize("revoke", [False, True])
async def test_edit_during_callback_permission_lookup(manager, monkeypatch, revoke):
    ordinary_user(manager)
    r = await create(manager, "owner", triggers=[DOOR])
    check = manager._async_check_observation_access
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        if not started.is_set():
            started.set()
            await release.wait()
        await check(*args)

    monkeypatch.setattr(manager, "_async_check_observation_access", hold)
    waiting = asyncio.create_task(
        manager._async_trigger(r.id, r.revision, {"type": "state", "trigger_index": 0})
    )
    await asyncio.wait_for(started.wait(), 3)
    try:
        await manager.async_update(r, {"title": "Updated"})
        if revoke:
            manager.hass.auth.async_get_user.return_value = None
    finally:
        release.set()
        await waiting
    if revoke:
        assert r.status == "error" and not r.enabled
        core.async_deliver.assert_not_awaited()
    else:
        assert r.notification_count == 1 and core.async_deliver.await_args.args[2] == "Updated"


@pytest.mark.parametrize(
    "operation", ["create", "update", "pause", "disable", "delete", "rearm", "clear", "recover"]
)
async def test_storage_failure_is_not_reported_as_a_successful_mutation(
    manager, monkeypatch, operation
):
    r = await create(manager)
    if operation == "recover":
        item = r.as_dict()
        await manager.async_delete(r)
        manager.store.invalid_records.append(item)
        await manager.store.async_save()
    before = on_disk(manager)
    with monkeypatch.context() as patch:
        patch.setattr(
            manager.store._store, "_write_prepared_data", Mock(side_effect=WriteError("disk full"))
        )
        with pytest.raises(HomeAssistantError, match="storage"):
            if operation == "create":
                await create(manager, name="Second")
            elif operation == "update":
                await manager.async_update(r, {"title": "Updated"})
            elif operation == "pause":
                await manager.async_set_paused(r, True)
            elif operation == "disable":
                await manager.async_set_enabled(r, False)
            elif operation == "delete":
                await manager.async_delete(r)
            elif operation == "rearm":
                await manager.async_rearm(r)
            elif operation == "clear":
                await manager.async_clear_history(None)
            else:
                await manager.async_recover(r.id, r.definition, "admin", True)
    assert on_disk(manager) == before
    assert ir.async_get(manager.hass).async_get_issue(DOMAIN, "storage_write_failed")
    assert await manager.store.async_save()
    assert not ir.async_get(manager.hass).async_get_issue(DOMAIN, "storage_write_failed")
    assert {row["id"] for row in on_disk(manager)} == set(manager.store.records)
    for record in manager.store.records.values():
        assert manager._runtimes[record.id].ready == (record.enabled and not record.paused)


@pytest.mark.parametrize("operation", ["enable", "resume"])
async def test_repeated_activation_preserves_pending_timer(manager, monkeypatch, operation):
    timers = []

    def capture(_hass, _delay, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", capture
    )
    h = manager.hass
    h.states.async_set("binary_sensor.door", "off")
    r = await create(manager, triggers=[{**DOOR, "for": 60}])
    h.states.async_set("binary_sensor.door", "on")
    await h.async_block_till_done()
    assert len(timers) == 1
    if operation == "enable":
        await manager.async_set_enabled(r, True)
    else:
        await manager.async_set_paused(r, False)
    timers[0](dt_util.now())
    await h.async_block_till_done()
    assert r.notification_count == 1


async def test_voice_storage_failure_identifies_applied_creation(manager, monkeypatch):
    tool = CreateTool(manager)
    definition = dict(name="Door", title="Door", message="Open", triggers=[SIGNAL])
    with monkeypatch.context() as patch:
        patch.setattr(manager.store, "async_save", AsyncMock(return_value=False))
        result = await tool.async_call(
            manager.hass,
            llm.ToolInput(tool_name=tool.name, tool_args={"definition": definition}),
            SimpleNamespace(context=None),
        )
    if hasattr(llm, "ToolResult"):
        assert result.error
        result = result.data
    assert result["error"] == "storage_unconfirmed" and result["applied"] is True
    assert len(manager.store.records) == 1
    assert "Do not repeat" in result["message"]


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("include_enabled", [False, True])
async def test_edit_preserves_already_matching_resolution_timer(
    manager, monkeypatch, native, include_enabled
):
    timers = []

    def capture(_hass, _delay, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", capture
    )
    h = manager.hass
    h.states.async_set("binary_sensor.door", "on")
    resolution = {
        "trigger" if native else "type": "state",
        "entity_id": "binary_sensor.door",
        "to": "on",
        "for": 60,
    }
    r = await create(manager, resolve_when=resolution, resolved_message="Cleared")
    await manager.async_trigger_now(r)
    assert r.active_occurrence and len(timers) == 1
    changes = {"title": "New title", "resolved_message": "New cleared message"}
    if include_enabled:
        changes["enabled"] = True
    await manager.async_update(r, changes)
    assert len(timers) == 1
    timers[0](dt_util.now())
    await h.async_block_till_done()
    assert not r.active_occurrence and r.status == "watching"
    assert core.async_deliver.await_count == 2
    assert core.async_deliver.await_args.args[3] == "New cleared message"


async def test_replaced_resolution_rule_ignores_old_duration_callback(manager, monkeypatch):
    timers = []

    def capture(_hass, _delay, callback):
        timers.append(callback)
        return Mock()

    monkeypatch.setattr(
        "custom_components.conditional_notifications.triggers.async_call_later", capture
    )
    h = manager.hass
    h.states.async_set("binary_sensor.door", "on")
    r = await create(manager, resolve_when={**DOOR, "for": 60})
    await manager.async_trigger_now(r)
    await manager.async_update(r, {"resolve_when": {**DOOR, "for": 120}})
    await manager.async_trigger_now(r)
    assert len(timers) == 2
    timers[0](dt_util.now())
    await h.async_block_till_done()
    assert r.active_occurrence
    timers[1](dt_util.now())
    await h.async_block_till_done()
    assert not r.active_occurrence


@pytest.mark.parametrize("spelling", ["trigger", "platform", "group", "resolution"])
async def test_scheduled_calendar_retries_supported_forms(manager, monkeypatch, spelling):
    from custom_components.conditional_notifications import native_manager

    calendar = {
        "platform" if spelling in ("platform", "resolution") else "trigger": "calendar",
        "entity_id": "calendar.work",
        "event": "start",
        "offset": "00:00:00",
    }
    event = {"trigger": "event", "event_type": "scheduled_other"}
    fields = {"triggers": [calendar]}
    if spelling == "group":
        fields = {"triggers": [{"triggers": [event, calendar]}]}
    elif spelling == "resolution":
        fields = {"triggers": [event], "resolve_when": calendar}
    start = dt_util.now() + timedelta(hours=1)
    r = await create(manager, available_from=start.isoformat(), **fields)
    timers = []

    def later(_hass, delay, callback):
        timers.append((delay, callback))
        return Mock()

    monkeypatch.setattr(native_manager, "async_call_later", later)
    monkeypatch.setattr(dt_util, "now", lambda: start)
    await manager._async_start_watching(r, manager._runtimes[r.id])
    assert r.enabled and r.status == "retrying"
    assert len(timers) == 1 and timers[0][0] == 5
    assert not manager.hass.bus.async_listeners().get("scheduled_other")
    await manager.async_delete(r)
    timers[0][1](None)
    await manager.hass.async_block_till_done()
    assert r.id not in manager._runtimes


@pytest.mark.parametrize("match_current", [False, True])
async def test_calendar_retry_preserves_scheduled_duration_policy(
    manager, monkeypatch, match_current
):
    from custom_components.conditional_notifications import native_manager

    start = dt_util.now() + timedelta(hours=1)
    manager.hass.states.async_set("binary_sensor.door", "on")
    r = await create(
        manager,
        available_from=start.isoformat(),
        match_current_state=match_current,
        triggers=[
            {
                "trigger": "calendar",
                "entity_id": "calendar.work",
                "event": "start",
                "offset": "00:00:00",
            },
            {**DOOR, "for": 60},
        ],
    )
    monkeypatch.setattr(dt_util, "now", lambda: start)
    retry = Mock(return_value=Mock())
    monkeypatch.setattr(native_manager, "async_call_later", retry)
    await manager._async_start_watching(r, manager._runtimes[r.id])
    assert r.status == "retrying"
    await manager.async_update(r, {"title": "Updated during retry"})
    retry.assert_called_once()
    monkeypatch.setattr(native_manager, "async_attach_native_trigger", AsyncMock())
    retry.call_args.args[2](None)
    await manager.hass.async_block_till_done()
    assert r.status == "watching"
    assert (1 in manager._runtimes[r.id]._duration) is match_current


async def test_calendar_does_not_mask_an_unrelated_bad_scheduled_trigger(manager, monkeypatch):
    start = dt_util.now() + timedelta(hours=1)
    r = await create(
        manager,
        available_from=start.isoformat(),
        triggers=[
            {"trigger": "event", "event_type": "{{ 1 / 0 }}"},
            {
                "trigger": "calendar",
                "entity_id": "calendar.work",
                "event": "start",
                "offset": "00:00:00",
            },
        ],
    )
    monkeypatch.setattr(dt_util, "now", lambda: start)
    await manager._async_start_watching(r, manager._runtimes[r.id])
    assert not r.enabled and r.status == "error"


@pytest.mark.parametrize("match_current", [False, True])
@pytest.mark.parametrize("edit", [False, True])
async def test_created_during_startup_respects_requested_duration_policy(
    manager, match_current, edit, caplog
):
    from homeassistant.core import CoreState

    h = manager.hass
    h.set_state(CoreState.starting)
    h.states.async_set("binary_sensor.door", "on")
    r = await create(manager, match_current_state=match_current, triggers=[{**DOOR, "for": 60}])
    if edit:
        await manager.async_update(r, {"title": "Updated before startup"})
    assert not manager._runtimes[r.id]._duration
    h.set_state(CoreState.running)
    h.bus.async_fire("homeassistant_started")
    await h.async_block_till_done()
    assert manager._runtimes[r.id].ready
    assert (0 in manager._runtimes[r.id]._duration) is match_current
    assert "Unable to remove unknown job listener" not in caplog.text


@pytest.mark.parametrize("calendar_first", [False, True])
async def test_mixed_calendar_does_not_hide_broken_sibling(manager, monkeypatch, calendar_first):
    start = dt_util.now() + timedelta(hours=1)
    branches = [
        {"trigger": "event", "event_type": "local_good"},
        {"trigger": "event", "event_type": "{{ 1 / 0 }}"},
    ]
    branches.insert(
        0 if calendar_first else 2,
        {
            "trigger": "calendar",
            "entity_id": "calendar.work",
            "event": "start",
            "offset": "00:00:00",
        },
    )
    r = await create(manager, available_from=start.isoformat(), triggers=[{"triggers": branches}])
    monkeypatch.setattr(dt_util, "now", lambda: start)
    await manager._async_start_watching(r, manager._runtimes[r.id])
    assert not r.enabled and r.status == "error"
    assert not manager.hass.bus.async_listeners().get("local_good")


@pytest.mark.parametrize("mixed", [False, True])
async def test_grouped_numeric_attribute_uses_firing_branch(manager, mixed):
    h = manager.hass
    h.states.async_set("sensor.room", "100", {"temperature": 15})
    first = (
        {
            "trigger": "calendar",
            "entity_id": "calendar.work",
            "event": "start",
            "offset": "00:00:00",
            "enabled": "{{ false }}",
        }
        if mixed
        else {"trigger": "event", "event_type": "local_other"}
    )
    numeric = {
        "trigger": "numeric_state",
        "entity_id": "sensor.room",
        "attribute": "temperature",
        "above": 20,
        "id": "hot",
    }
    r = await create(
        manager,
        triggers=[{"triggers": [first, numeric]}],
        message="Temperature {{ trigger.value }}",
    )
    h.states.async_set("sensor.room", "100", {"temperature": 25})
    await h.async_block_till_done()
    assert r.notification_count == 1
    assert r.last_trigger["idx"] == "1"
    assert r.last_trigger["id"] == "hot"
    assert r.last_trigger["trigger_index"] == 0
    assert r.last_trigger["value"] == 25
    assert r.last_trigger["previous_value"] == 15
    assert core.async_deliver.call_args.args[3] == "Temperature 25.0"


async def test_grouped_numeric_resolution_uses_attribute(manager):
    h = manager.hass
    h.states.async_set("sensor.room", "100", {"temperature": 25})
    numeric = {
        "trigger": "numeric_state",
        "entity_id": "sensor.room",
        "attribute": "temperature",
        "below": 20,
    }
    r = await create(
        manager,
        resolve_when={"triggers": [numeric]},
        resolved_message="Cooled to {{ trigger.value }}",
    )
    await manager.async_trigger_now(r)
    assert r.active_occurrence
    h.states.async_set("sensor.room", "100", {"temperature": 15})
    await h.async_block_till_done()
    assert not r.active_occurrence
    assert core.async_deliver.call_args.args[3] == "Cooled to 15.0"


@pytest.mark.parametrize("phase", ["resolution", "expiry"])
@pytest.mark.parametrize("outcome", ["success", "failed", "partial", "timeout", "template"])
async def test_followup_delivery_outcome(manager, phase, outcome):
    message = "{{ 1 / 0 }}" if outcome == "template" else "Follow-up"
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        expiry_message=message,
        resolve_when=DOOR,
        resolved_message=message,
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
    good = {"channel": "notify.phone", "success": True}
    bad = {"channel": "notify.speaker", "success": False, "error": "offline"}
    results = {
        "success": [good],
        "failed": [bad],
        "partial": [good, bad],
        "timeout": [{**bad, "error": "timed out", "uncertain": True}],
        "template": [],
    }[outcome]
    core.async_deliver.return_value = results
    if phase == "resolution":
        await manager._async_resolve(record.id, record.revision, {"type": "state"})
    else:
        await manager._async_expire(record.id, record.revision)
    row = manager.store.history[-1]
    if outcome == "template":
        assert record.last_delivery[0]["channel"] == "template"
        assert not record.last_delivery[0]["success"]
        assert row.event == "template_error"
    else:
        assert record.last_delivery == results
        assert row.details["delivery"] == results
        if outcome == "timeout":
            assert row.event == "delivery_interrupted"
            assert "unconfirmed" in row.summary.lower()
        elif outcome == "failed":
            assert row.event == "delivery_failed"
        else:
            assert row.event == f"{phase}_notification"
            if outcome == "partial":
                assert "1 of 2" in row.summary
    assert row.details["phase"] == phase
    assert on_disk(manager)[0]["last_delivery"] == record.last_delivery
    assert record.notification_count == (1 if phase == "resolution" else 0)


@pytest.mark.parametrize("superseded_by", ["failed_alert", "clear_snapshots", "during_render"])
async def test_late_followup_delivery_cannot_replace_newer_snapshot(
    manager, monkeypatch, superseded_by
):
    record = await create(manager, resolve_when=DOOR, resolved_message="Cleared")
    await manager.async_trigger_now(record)
    entered, finish = asyncio.Event(), asyncio.Event()
    failure = [{"channel": "notify.phone", "success": False, "error": "offline"}]

    render = core.async_render

    async def slow_render(hass, source, *args):
        if source == "Cleared" and superseded_by == "during_render":
            entered.set()
            await finish.wait()
        return await render(hass, source, *args)

    monkeypatch.setattr(core, "async_render", slow_render)

    async def send(_hass, _record, _title, message, *_args, **_kwargs):
        if message == "Cleared":
            assert superseded_by != "during_render"
            entered.set()
            await finish.wait()
            return OK
        return failure

    core.async_deliver.side_effect = send
    pending = asyncio.create_task(
        manager._async_resolve(record.id, record.revision, {"type": "state"})
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if superseded_by != "clear_snapshots":
            await manager.async_trigger_now(record)
            expected = failure
        else:
            await manager.async_clear_history(record.id, clear_snapshots=True)
            expected = []
    finally:
        finish.set()
        await pending
    assert record.notification_count == 1
    assert record.last_delivery == expected == on_disk(manager)[0]["last_delivery"]
    assert not any(row.event == "resolution_notification" for row in manager.store.history)


@pytest.mark.parametrize("phase", ["resolution", "expiry"])
async def test_followup_delivery_respects_history_privacy(manager, phase):
    manager.options["retain_content"] = False
    record = await create(
        manager,
        expires_at=(dt_util.now() + timedelta(days=1)).isoformat(),
        notify_on_expiry=True,
        resolve_when=DOOR,
        resolved_message="Cleared",
    )
    if phase == "resolution":
        await manager.async_trigger_now(record)
    core.async_deliver.return_value = [
        *OK,
        {"channel": "notify.phone", "success": False, "error": "private provider data"},
    ]
    if phase == "resolution":
        await manager._async_resolve(record.id, record.revision, {"type": "state"})
    else:
        await manager._async_expire(record.id, record.revision)
    assert manager.store.history[-1].details == {"phase": phase}
    assert "private provider data" not in manager.store.history[-1].summary


@pytest.mark.parametrize("correlated", [False, True])
async def test_permission_lookup_cannot_move_a_signal_into_opening_hours(
    manager, monkeypatch, correlated
):
    fields = {}
    if correlated:
        fields = {
            "triggers": [SIGNAL, {"type": "named", "trigger_id": "other"}],
            "match": "all_within",
            "match_window": 30,
        }
    record = await create(manager, active_window={"start": "09:00", "end": "17:00"}, **fields)
    opening = dt_util.now().replace(hour=9, minute=0, second=0, microsecond=0)
    now = opening - timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    check = manager._async_check_observation_access

    async def delayed(watch):
        nonlocal now
        await check(watch)
        now = opening

    monkeypatch.setattr(manager, "_async_check_observation_access", delayed)

    async def signal(index):
        await manager._async_trigger(
            record.id, record.revision, {"type": "named", "trigger_index": index}
        )

    await signal(0)
    if correlated:
        await signal(1)
    assert record.notification_count == 0
    await signal(0)
    assert record.notification_count == 1


@pytest.mark.parametrize("gap", [29, 30, 31])
async def test_correlation_uses_signal_time_across_slow_permission_checks(
    manager, monkeypatch, gap
):
    record = await create(
        manager,
        match="all_within",
        match_window=30,
        triggers=[SIGNAL, {"type": "named", "trigger_id": "other"}],
    )
    start = now = dt_util.now()
    monkeypatch.setattr(dt_util, "now", lambda: now)
    entered, release = asyncio.Event(), asyncio.Event()
    check = manager._async_check_observation_access

    async def delay_first(watch):
        await check(watch)
        if not entered.is_set():
            entered.set()
            await release.wait()

    monkeypatch.setattr(manager, "_async_check_observation_access", delay_first)

    async def signal(index):
        await manager._async_trigger(
            record.id, record.revision, {"type": "named", "trigger_index": index}
        )

    first = asyncio.create_task(signal(0))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        now = start + timedelta(seconds=gap)
        await signal(1)
    finally:
        release.set()
        await first
    if gap > 30:
        assert record.notification_count == 0
        await signal(0)
    else:
        assert record.last_trigger["correlation"]["first_trigger_at"] == start.isoformat()
    assert record.notification_count == 1


@pytest.mark.parametrize("revoke", [False, True])
async def test_delayed_owner_lookup_rechecks_access_and_closing_time(manager, monkeypatch, revoke):
    h = manager.hass
    owner = ordinary_user(manager)
    record = await create(
        manager, "owner", triggers=[DOOR], active_window={"start": "09:00", "end": "17:00"}
    )
    closing = dt_util.now().replace(hour=17, minute=0, second=0, microsecond=0)
    now = closing - timedelta(seconds=1)
    monkeypatch.setattr(dt_util, "now", lambda: now)
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(user_id):
        entered.set()
        await release.wait()
        return owner

    h.auth.async_get_user.side_effect = lookup
    h.states.async_set("binary_sensor.door", "off")
    h.states.async_set("binary_sensor.door", "on")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if revoke:
            owner.is_active = False
        else:
            now = closing
    finally:
        release.set()
        await h.async_block_till_done()
    core.async_deliver.assert_not_awaited()
    assert record.notification_count == 0
    assert record.status == ("error" if revoke else "watching")
