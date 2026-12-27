"""Panel contract tests using real service helpers, storage, and WebSocket schemas."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from custom_components.conditional_notifications import delivery
from custom_components.conditional_notifications import websocket as ws
from custom_components.conditional_notifications.const import DOMAIN
from custom_components.conditional_notifications.llm import (
    ConditionalNotificationsAPI,
    CreateTool,
    ListTool,
)
from custom_components.conditional_notifications.models import HistoryItem, NotificationRecord
from custom_components.conditional_notifications.native_manager import LifecycleNotificationManager
from custom_components.conditional_notifications.validation import DefinitionError
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

import test_reliability
from test_manager import FakeHass, FakeStore, definition
from test_reliability import DOOR, create, on_disk, ordinary_user

manager = test_reliability.manager
pytestmark = pytest.mark.asyncio


def connection(user_id="owner", *, admin=False):
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id, is_admin=admin),
        send_result=Mock(),
        send_error=Mock(),
        send_event=Mock(),
        subscriptions={},
    )


async def request(instance, client, handler, **data):
    msg = {"id": 5, "type": handler._ws_command, **data}
    if handler._ws_schema:
        msg = handler._ws_schema(msg)
    client.send_result.reset_mock()
    client.send_error.reset_mock()
    await handler.__wrapped__(instance.hass, client, msg)
    if client.send_error.called:
        return {"error": client.send_error.call_args.args[1]}
    return client.send_result.call_args.args[1]


async def test_history_pages_do_not_leak_private_rows_or_counts(manager):
    ordinary_user(manager)
    mine = await create(manager, "owner")
    other = await create(manager, "other")
    shared = await create(manager)
    for i in range(7):
        manager._add_history(mine, "matched", f"My event {i}")
        manager._add_history(other, "matched", f"Other event {i}")
    owner = connection()
    legacy = await request(manager, owner, ws.ws_history)
    assert isinstance(legacy, list) and len(legacy) == 9
    assert {row["notification_id"] for row in legacy} == {mine.id, shared.id}
    page = await request(manager, owner, ws.ws_history, limit=3)
    assert page["items"] == legacy[:3] and page["total"] == 9
    manager._add_history(mine, "matched", "New event")
    second = await request(manager, owner, ws.ws_history, limit=3, before=page["next_cursor"])
    assert second["items"] == legacy[3:6]
    changes = await request(manager, owner, ws.ws_history, limit=3, since=legacy[0]["id"])
    assert [row["summary"] for row in changes["items"]] == ["New event"]
    assert changes["total"] == 10
    private_cursor = next(
        row.id for row in manager.store.history if row.notification_id == other.id
    )
    stale = await request(manager, owner, ws.ws_history, limit=2, before=private_cursor)
    assert stale["reset"] and stale["items"][0]["summary"] == "New event"
    denied = await request(manager, owner, ws.ws_history, limit=2, notification_id=other.id)
    assert denied == {"error": "not_found"}
    admin = await request(manager, connection(admin=True), ws.ws_history, limit=2)
    assert admin["total"] == 18
    await manager.async_delete(mine)
    retained = await request(manager, owner, ws.ws_history, limit=1, notification_id=mine.id)
    assert retained["items"][0]["event"] == "deleted"
    invisible = await request(
        manager, connection("other"), ws.ws_history, limit=1, notification_id=mine.id
    )
    assert invisible["total"] == 0


@pytest.mark.parametrize(
    "data", [{"limit": 0}, {"limit": 201}, {"before": "a", "since": "b"}, {"since": ""}]
)
async def test_history_page_schema_rejects_bad_requests(manager, data):
    with pytest.raises(vol.Invalid):
        await request(manager, connection(), ws.ws_history, **data)


async def test_retention_rebases_stale_cursors(manager):
    record = await create(manager)
    initial = manager.store.history[0].id
    for i in range(4):
        manager._add_history(record, "updated", str(i))
    page = manager.history_page_for_user("owner", False, None, limit=2, since=initial)
    assert page["reset"] and [row["summary"] for row in page["items"]] == ["3", "2"]
    await manager.async_clear_history()
    empty = manager.history_page_for_user("owner", False, None, limit=2, before=page["next_cursor"])
    assert empty == {"items": [], "total": 0, "next_cursor": None, "reset": True}


async def test_management_flags_and_live_updates_are_connection_specific(manager):
    ordinary_user(manager)
    mine = await create(manager, "owner")
    shared = await create(manager)
    private = await create(manager, "other")
    owner, admin = connection(), connection("admin", admin=True)
    records = await request(manager, owner, ws.ws_list)
    assert {record["id"]: record["can_manage"] for record in records} == {
        mine.id: True,
        shared.id: False,
    }
    assert (await request(manager, admin, ws.ws_get, notification_id=shared.id))["can_manage"]
    assert (await request(manager, owner, ws.ws_action, notification_id=shared.id, action="test"))[
        "error"
    ] == "operation_failed"
    for client in (owner, admin):
        ws.ws_subscribe(manager.hass, client, {"id": 5, "type": f"{DOMAIN}/subscribe"})
    manager._broadcast("updated", shared, shared.id)
    assert not owner.send_event.call_args.args[1]["record"]["can_manage"]
    assert admin.send_event.call_args.args[1]["record"]["can_manage"]
    manager._broadcast("updated", private, private.id)
    assert owner.send_event.call_count == 1 and admin.send_event.call_count == 2
    for client in (owner, admin):
        client.subscriptions[5]()
    assert not manager.hass.data[DOMAIN]["subscribers"]


async def test_patch_omission_then_editor_removals_survive_reload(manager):
    ordinary_user(manager)
    now = dt_util.now()
    options = {
        "description": "remove this",
        "cooldown": 10,
        "debounce": 2,
        "available_from": (now - timedelta(days=1)).isoformat(),
        "expires_at": (now + timedelta(days=1)).isoformat(),
        "active_window": {"start": "09:00", "end": "11:00", "weekdays": ["monday"]},
        "resolve_when": DOOR,
        "expiry_message": "Nothing",
        "resolved_message": "Cleared",
    }
    record = await create(manager, "owner", notify_on_expiry=True, **options)
    await manager.async_update(record, {"message": "Other message"})
    assert all(record.definition[key] for key in options)
    changes = {key: None for key in options}
    changes["notify_on_expiry"] = False
    result = await request(
        manager,
        connection(),
        ws.ws_update,
        notification_id=record.id,
        expected_revision=record.revision,
        changes=changes,
    )
    assert result["revision"] == 3
    assert not set(options).intersection(result["definition"])
    assert (
        await request(
            manager,
            connection(),
            ws.ws_update,
            notification_id=record.id,
            expected_revision=2,
            changes={"message": "stale"},
        )
    )["error"] == "revision_conflict"
    await manager.async_shutdown()
    await manager.async_initialize()
    restored = manager.store.records[record.id]
    assert restored.description is None
    assert not set(options).intersection(restored.definition)
    assert restored.definition["message"] == "Other message"


@pytest.mark.parametrize(
    "options",
    [
        {"cooldown": 60},
        {"resolve_when": DOOR},
        {"repeat_policy": "limited", "max_notifications": 1},
    ],
)
async def test_cosmetic_changes_preserve_cooldown_resolution_and_count(manager, options):
    record = await create(manager, **options)
    await manager.async_trigger_now(record)
    before = record.as_dict()
    await manager.async_update(record, {"title": "Edited", "conditions": []})
    for key in ("notification_count", "last_accepted_at", "active_occurrence", "enabled", "status"):
        assert getattr(record, key) == before[key]
    assert not manager.store.history[-1].details["runtime_reset"]


async def test_duplicate_and_missing_ids_can_be_repaired_without_overwrite(manager):
    ordinary_user(manager)
    original = await create(manager, "owner")
    item = original.as_dict()
    missing = {**item, "name": "Missing"}
    missing.pop("id")
    await manager.store._store.async_save(
        {"records": [item, {**item, "name": "Duplicate"}, missing]}
    )
    await manager.async_shutdown(save=False)
    await manager.async_initialize()
    repairs = manager.quarantined_for_user("owner", False)
    assert len({row["id"] for row in repairs} | {original.id}) == 3
    assert not manager.quarantined_for_user("other", False)
    saved = await manager.store._store.async_load()
    assert {row["id"] for row in saved["invalid_records"]} == {row["id"] for row in repairs}
    for repair in repairs:
        with pytest.raises(DefinitionError):
            await manager.async_recover(repair["id"], {}, "owner", False)
        result = await manager.async_recover(repair["id"], repair["definition"], "owner", False)
        assert result["id"] == repair["id"] and result["owner_id"] == "owner"
    assert not manager.store.invalid_records
    assert len(on_disk(manager)) == 3
    assert manager.store.records[original.id].as_dict() == item


async def test_staged_listener_changes_remove_old_test_bus_listeners(monkeypatch):
    hass = FakeHass()
    monkeypatch.setattr(
        "custom_components.conditional_notifications.manager.NotificationStore",
        lambda _: FakeStore(),
    )
    instance = LifecycleNotificationManager(hass, {})
    instance._event = Mock()
    record = NotificationRecord.create(definition(), None)
    instance.store.records[record.id] = record
    await instance.async_update(record, {"title": "Edited"})
    assert hass.bus.listeners
    await instance.async_set_enabled(record, False)
    assert not hass.bus.listeners
    await instance.async_shutdown()


async def test_public_and_storage_snapshots_survive_later_writes(manager):
    record = await create(manager)
    snapshot = record.storage_snapshot()
    public = record.public_dict()
    public["definition"]["title"] = "Client edit"
    await manager.async_update(record, {"title": "Later edit"})
    await manager.async_trigger_now(record)
    assert snapshot["definition"]["title"] == "Kitchen"
    assert snapshot["notification_count"] == 0 and snapshot["last_delivery"] == []
    old = HistoryItem.create(record.id, "old", "Old")
    old.timestamp = (dt_util.now() - timedelta(days=60)).isoformat()
    manager.store.history.append(old)
    assert manager.store.prune_history(days=30, maximum=100)
    assert old not in manager.store.history


async def test_duplicate_delivery_targets_are_collapsed(manager, monkeypatch):
    record = await create(
        manager,
        delivery={
            "use_defaults": False,
            "notify_entities": ["notify.kitchen", "notify.kitchen"],
            "notify_services": ["mobile_app_phone", "notify.mobile_app_phone"],
            "assist_satellites": ["assist_satellite.room", "assist_satellite.room"],
        },
    )
    send = AsyncMock()
    monkeypatch.setattr(delivery, "_async_service_call", send)
    for target in ("notify.kitchen", "assist_satellite.room"):
        manager.hass.states.async_set(target, "unknown")
    results = await delivery.async_deliver(manager.hass, record, "Door", "Open", {})
    assert send.await_count == 3
    assert {row["channel"] for row in results} == {
        "notify.kitchen",
        "notify.mobile_app_phone",
        "assist_satellite.room",
    }


async def test_snapshot_purge_is_optional_scoped_and_preserves_progress(manager):
    first = await create(manager)
    second = await create(manager)
    await manager.async_trigger_now(first)
    await manager.async_trigger_now(second)
    await manager.async_clear_history(second.id)
    assert second.last_trigger and second.last_delivery
    await manager.hass.services.async_call(
        DOMAIN,
        "clear_history",
        {"notification_id": first.id, "clear_snapshots": True},
        blocking=True,
    )
    assert first.last_trigger is None and not first.last_delivery
    assert second.last_trigger and second.last_delivery
    assert first.notification_count == second.notification_count == 1
    assert first.last_accepted_at is not None
    saved = {item["id"]: item for item in on_disk(manager)}
    assert saved[first.id]["last_trigger"] is None
    assert saved[second.id]["last_delivery"] == second.last_delivery


async def test_voice_tools_can_require_a_signed_in_user(manager):
    source = llm.LLMContext(
        platform="test", context=None, language="en", assistant="conversation", device_id=None
    )
    api = ConditionalNotificationsAPI(hass=manager.hass, manager=manager)
    tools = (await api.async_get_api_instance(source)).tools
    assert len(tools) == 5 and all(tool.integration == DOMAIN for tool in tools)
    manager.options["allow_userless_llm"] = False
    assert not (await api.async_get_api_instance(source)).tools
    with pytest.raises(HomeAssistantError, match="signed-in"):
        await CreateTool(manager).async_call(
            manager.hass, SimpleNamespace(tool_args={"definition": {}}), source
        )
    assert not manager.store.records


async def test_llm_list_does_not_expose_definitions_or_payloads(manager):
    record = await create(manager)
    await manager.async_trigger_now(record)
    result = await ListTool(manager).async_call(
        manager.hass, SimpleNamespace(tool_args={}), SimpleNamespace(context=None)
    )
    if hasattr(llm, "ToolResult"):
        assert isinstance(result, llm.ToolResult) and not result.error
    row = getattr(result, "data", result)["notifications"][0]
    assert row["id"] == record.id
    assert row["notification_count"] == 1 and row["status"] == "watching"
    assert not {"definition", "last_trigger", "last_delivery"}.intersection(row)


async def test_delivery_preview_uses_owner_privileges_only_for_visible_watches(manager):
    ordinary_user(manager)
    await create(manager, "owner")
    await create(manager, "other")
    manager.hass.auth.async_get_users = AsyncMock(
        return_value=[
            SimpleNamespace(id="owner", is_admin=False, is_active=True),
            SimpleNamespace(id="other", is_admin=True, is_active=True),
            SimpleNamespace(id="unrelated", is_admin=True, is_active=True),
        ]
    )
    ordinary = await request(manager, connection(), ws.ws_preferences)
    assert "admin_owner_ids" not in ordinary
    manager.hass.auth.async_get_users.assert_not_awaited()
    admin = await request(manager, connection(admin=True), ws.ws_preferences)
    assert admin["admin_owner_ids"] == ["other"]


async def test_repair_does_not_convert_malformed_owner_to_system_context(manager):
    record = await create(manager)
    item = {**record.as_dict(), "id": "invalid", "owner_id": []}
    manager.store.invalid_records.append(item)
    with pytest.raises(DefinitionError, match="invalid owner"):
        await manager.async_recover("invalid", record.definition, "admin", True)
    assert item in manager.store.invalid_records
    assert "invalid" not in manager.store.records


@pytest.mark.parametrize("at_runtime", [True, False])
async def test_permission_loss_across_reload_keeps_a_recoverable_watch(manager, at_runtime):
    owner = ordinary_user(manager)
    complete = await create(manager, "owner", triggers=[DOOR], repeat_policy="once")
    await manager.async_trigger_now(complete)
    record = await create(
        manager, "owner", triggers=[DOOR], repeat_policy="limited", max_notifications=2
    )
    await manager.async_trigger_now(record)
    assert record.notification_count == 1
    owner.permissions.access_all_entities = lambda _: False
    owner.permissions.check_entity = lambda *_: False
    if at_runtime:
        with pytest.raises(DefinitionError):
            await manager.async_test(record)
    await manager.async_shutdown()
    await manager.async_initialize()
    restored = manager.store.records[record.id]
    finished = manager.store.records[complete.id]
    assert finished.status == "disabled" and not finished.enabled
    assert finished.notification_count == 1
    assert restored.status == "error" and not restored.enabled
    assert not manager.store.invalid_records and record.id not in manager._runtimes
    assert restored.remaining() == 1
    assert len([item for item in manager.store.history if item.event == "error"]) == 1
    with pytest.raises(DefinitionError):
        await manager.async_set_enabled(restored, True)
    owner.permissions.check_entity = lambda *_: True
    await manager.async_set_enabled(restored, True)
    assert not restored.last_ignored_reason and restored.remaining() == 1
    manager.hass.states.async_set(DOOR["entity_id"], "off")
    manager.hass.states.async_set(DOOR["entity_id"], "on")
    await manager.hass.async_block_till_done()
    assert restored.remaining() == 0 and not restored.enabled


async def test_tools_from_an_old_session_cannot_access_an_unloaded_manager(manager):
    await create(manager)
    source = llm.LLMContext(
        platform="test", context=None, language="en", assistant="conversation", device_id=None
    )
    api = ConditionalNotificationsAPI(hass=manager.hass, manager=manager)
    old = await api.async_get_api_instance(source)
    await manager.async_shutdown()
    for tool in old.tools:
        with pytest.raises(HomeAssistantError, match="reloading"):
            await tool.async_call(manager.hass, SimpleNamespace(tool_args={}), source)
    assert len(on_disk(manager)) == 1
