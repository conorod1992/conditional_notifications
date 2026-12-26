"""End-to-end regression tests with HA helpers, temporary storage and stub providers."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from custom_components import conditional_notifications as integration
from custom_components.conditional_notifications import manager as core
from custom_components.conditional_notifications.const import DOMAIN
from custom_components.conditional_notifications.llm import ActionTool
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
from homeassistant.util import dt as dt_util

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
    assert response["error"] == "not_found"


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
