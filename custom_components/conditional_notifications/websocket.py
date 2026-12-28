"""Authenticated owner-aware WebSocket API for the panel."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .manager import (
    AmbiguousReference,
    DefinitionError,
    NotFound,
    RevisionConflict,
    StorageUnconfirmed,
)
from .models import NotificationRecord
from .native_manager import LifecycleNotificationManager
from .security import can_mutate_record, require_mutation_access

WS_TYPE = "conditional_notifications"


def _manager(hass: HomeAssistant) -> LifecycleNotificationManager:
    manager = hass.data.get(WS_TYPE, {}).get("manager")
    if manager is None:
        raise HomeAssistantError("Conditional Notifications is reloading")
    return manager


def _send_error(connection: websocket_api.ActiveConnection, msg_id: int, err: Exception) -> None:
    if isinstance(err, AmbiguousReference):
        connection.send_result(msg_id, {"error": "ambiguous", "candidates": err.candidates})
    elif isinstance(err, DefinitionError):
        connection.send_error(msg_id, "invalid_definition", f"{err.field}: {err.message}")
    elif isinstance(err, StorageUnconfirmed):
        connection.send_error(msg_id, "storage_unconfirmed", str(err))
    elif isinstance(err, RevisionConflict):
        connection.send_error(msg_id, "revision_conflict", str(err))
    elif isinstance(err, NotFound):
        connection.send_error(msg_id, "not_found", str(err))
    else:
        connection.send_error(msg_id, "operation_failed", str(err))


def _resolve(
    manager: LifecycleNotificationManager,
    connection: websocket_api.ActiveConnection,
    reference: str,
) -> NotificationRecord:
    return manager.resolve(reference, connection.user.id, connection.user.is_admin)


def _require_mutation(
    record: NotificationRecord, connection: websocket_api.ActiveConnection
) -> None:
    require_mutation_access(record, connection.user.id, connection.user.is_admin)


def _panel_record(
    record: NotificationRecord,
    connection: websocket_api.ActiveConnection,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep the caller's available controls in sync with server authorization."""
    return {
        **(snapshot if snapshot is not None else record.public_dict()),
        "can_manage": can_mutate_record(record, connection.user.id, connection.user.is_admin),
    }


@websocket_api.websocket_command(
    {vol.Required("type"): f"{WS_TYPE}/list", vol.Optional("query"): cv.string}
)
@websocket_api.async_response
async def ws_list(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    manager = _manager(hass)
    rows = manager.list_records(connection.user.id, connection.user.is_admin, msg.get("query"))
    connection.send_result(
        msg["id"],
        [_panel_record(manager.store.records[row["id"]], connection, row) for row in rows],
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{WS_TYPE}/get", vol.Required("notification_id"): cv.string}
)
@websocket_api.async_response
async def ws_get(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        connection.send_result(
            msg["id"],
            _panel_record(_resolve(_manager(hass), connection, msg["notification_id"]), connection),
        )
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{WS_TYPE}/create", vol.Required("definition"): dict}
)
@websocket_api.async_response
async def ws_create(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        connection.send_result(
            msg["id"], await _manager(hass).async_create(msg["definition"], connection.user.id)
        )
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS_TYPE}/update",
        vol.Required("notification_id"): cv.string,
        vol.Required("changes"): dict,
        vol.Optional("expected_revision"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    }
)
@websocket_api.async_response
async def ws_update(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        manager = _manager(hass)
        record = _resolve(manager, connection, msg["notification_id"])
        _require_mutation(record, connection)
        connection.send_result(
            msg["id"],
            await manager.async_update(
                record,
                msg["changes"],
                expected_revision=msg.get("expected_revision"),
            ),
        )
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS_TYPE}/action",
        vol.Required("notification_id"): cv.string,
        vol.Required("action"): vol.In(
            [
                "pause",
                "resume",
                "enable",
                "disable",
                "rearm",
                "delete",
                "test",
                "trigger_now",
                "duplicate",
            ]
        ),
        vol.Optional("name"): cv.string,
    }
)
@websocket_api.async_response
async def ws_action(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        manager = _manager(hass)
        record = _resolve(manager, connection, msg["notification_id"])
        action = msg["action"]
        if action != "duplicate":
            _require_mutation(record, connection)
        if action == "pause":
            result = await manager.async_set_paused(record, True)
        elif action == "resume":
            result = await manager.async_set_paused(record, False)
        elif action == "enable":
            result = await manager.async_set_enabled(record, True)
        elif action == "disable":
            result = await manager.async_set_enabled(record, False)
        elif action == "rearm":
            result = await manager.async_rearm(record)
        elif action == "delete":
            result = await manager.async_delete(record)
        elif action == "test":
            result = await manager.async_test(record)
        elif action == "trigger_now":
            result = await manager.async_trigger_now(record)
        else:
            result = await manager.async_duplicate(record, connection.user.id, msg.get("name"))
        connection.send_result(msg["id"], result)
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS_TYPE}/history",
        vol.Optional("notification_id"): cv.string,
        vol.Optional("limit"): vol.All(vol.Coerce(int), vol.Range(min=1, max=200)),
        vol.Exclusive("before", "cursor"): vol.All(cv.string, vol.Length(min=1, max=128)),
        vol.Exclusive("since", "cursor"): vol.All(cv.string, vol.Length(min=1, max=128)),
    }
)
@websocket_api.async_response
async def ws_history(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    manager = _manager(hass)
    notification_id = msg.get("notification_id")
    if notification_id and notification_id not in manager.store.records:
        try:
            notification_id = _resolve(manager, connection, notification_id).id
        except NotFound:
            # Retained history for a deleted notification is addressed by its ID.
            pass
        except Exception as err:
            _send_error(connection, msg["id"], err)
            return
    if notification_id:
        current = manager.store.records.get(notification_id)
        if current is not None and not manager.can_access(
            current, connection.user.id, connection.user.is_admin
        ):
            _send_error(connection, msg["id"], NotFound("Notification history was not found"))
            return
    if "limit" in msg or "before" in msg or "since" in msg:
        page = manager.history_page_for_user(
            connection.user.id,
            connection.user.is_admin,
            notification_id,
            limit=msg.get("limit", 200),
            before=msg.get("before"),
            since=msg.get("since"),
        )
        connection.send_result(msg["id"], page)
        return
    connection.send_result(
        msg["id"],
        manager.history_for_user(connection.user.id, connection.user.is_admin, notification_id),
    )


@websocket_api.websocket_command({vol.Required("type"): f"{WS_TYPE}/preferences"})
@websocket_api.async_response
async def ws_preferences(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    manager = _manager(hass)
    preferences = {**manager.options, "time_zone": hass.config.time_zone}
    if connection.user.is_admin:
        # An admin can edit another user's watch. Delivery still runs as its owner.
        owners = {record.owner_id for record in manager.store.records.values()}
        owners.update(
            item["owner_id"]
            for item in manager.store.invalid_records
            if isinstance(item.get("owner_id"), str)
        )
        preferences["admin_owner_ids"] = [
            user.id
            for user in await hass.auth.async_get_users()
            if user.id in owners and user.is_admin and user.is_active
        ]
    connection.send_result(msg["id"], preferences)


@websocket_api.websocket_command({vol.Required("type"): f"{WS_TYPE}/quarantine"})
@websocket_api.async_response
async def ws_quarantine(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    connection.send_result(
        msg["id"], _manager(hass).quarantined_for_user(connection.user.id, connection.user.is_admin)
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS_TYPE}/recover",
        vol.Optional("take_ownership"): bool,
        vol.Required("notification_id"): cv.string,
        vol.Required("definition"): dict,
    }
)
@websocket_api.async_response
async def ws_recover(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        connection.send_result(
            msg["id"],
            await _manager(hass).async_recover(
                msg["notification_id"],
                msg["definition"],
                connection.user.id,
                connection.user.is_admin,
                take_ownership=msg.get("take_ownership", False),
            ),
        )
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{WS_TYPE}/delete_quarantined",
        vol.Required("notification_id"): cv.string,
    }
)
@websocket_api.async_response
async def ws_delete_quarantined(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    try:
        await _manager(hass).async_delete_quarantined(
            msg["notification_id"], connection.user.id, connection.user.is_admin
        )
        connection.send_result(msg["id"], {"deleted": True})
    except Exception as err:
        _send_error(connection, msg["id"], err)


@websocket_api.websocket_command({vol.Required("type"): f"{WS_TYPE}/subscribe"})
@websocket_api.async_response
async def ws_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    subscribers = hass.data.setdefault(WS_TYPE, {}).setdefault("subscribers", set())

    def forward(payload: dict[str, Any]) -> None:
        manager = hass.data.get(WS_TYPE, {}).get("manager")
        record = (
            manager.store.records.get(payload["notification_id"])
            if manager is not None and payload.get("notification_id")
            else None
        )
        if (
            connection.user.is_admin
            or (
                manager is not None
                and record is not None
                and manager.can_access(record, connection.user.id, False)
            )
            or (record is None and payload.get("owner_id") in {None, connection.user.id})
        ):
            if record is not None and payload.get("record") is not None:
                payload = {
                    **payload,
                    "record": _panel_record(record, connection, payload["record"]),
                }
            connection.send_event(msg["id"], payload)

    subscribers.add(forward)

    @callback
    def unsubscribe() -> None:
        subscribers.discard(forward)

    connection.subscriptions[msg["id"]] = unsubscribe
    connection.send_result(msg["id"])


def async_register_websocket(hass: HomeAssistant) -> None:
    for command in (
        ws_list,
        ws_get,
        ws_create,
        ws_update,
        ws_action,
        ws_history,
        ws_preferences,
        ws_quarantine,
        ws_recover,
        ws_delete_quarantined,
        ws_subscribe,
    ):
        websocket_api.async_register_command(hass, command)
