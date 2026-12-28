"""Conservative structured LLM API for voice and conversation agents."""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable
from typing import Any, override

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util.json import JsonObjectType

from .const import DOMAIN, NAME
from .lifecycle import LifecycleNotificationManager
from .manager import AmbiguousReference, NotFound, StorageUnconfirmed
from .models import NotificationRecord
from .security import MutationForbidden, require_mutation_access
from .validation import DefinitionError

_TRIGGER_SCHEMA = vol.Schema(
    {
        vol.Optional("type"): vol.In(["state", "numeric_state", "zone", "event", "named"]),
        vol.Optional("trigger"): str,
        vol.Optional("entity_id"): vol.Any(str, [str]),
        vol.Optional("to"): str,
        vol.Optional("from"): str,
        vol.Optional("above"): vol.Any(int, float, str),
        vol.Optional("below"): vol.Any(int, float, str),
        vol.Optional("trigger_id"): str,
        vol.Optional("event_type"): str,
    },
    extra=vol.ALLOW_EXTRA,
)
_DEFINITION_FIELDS = {
    "name": str,
    "title": str,
    "message": str,
    "triggers": [_TRIGGER_SCHEMA],
    "conditions": [dict],
    "repeat_policy": vol.In(["once", "every", "limited"]),
    "max_notifications": int,
    "cooldown": vol.Any(int, float, dict),
    "debounce": vol.Any(int, float, dict),
    "match": vol.In(["any", "all_within"]),
    "match_window": vol.Any(int, float, dict),
    "delivery": dict,
    "available_from": str,
    "expires_at": str,
    "active_window": dict,
    "resolve_when": _TRIGGER_SCHEMA,
    "clear_on_resolve": bool,
    "match_current_state": bool,
    "notify_on_expiry": bool,
    "expiry_title": str,
    "expiry_message": str,
    "resolved_title": str,
    "resolved_message": str,
    "description": str,
    "semantic_key": str,
    "enabled": bool,
}


def _definition_schema(*, partial: bool = False) -> vol.Schema:
    return vol.Schema(
        {
            (
                vol.Required(key)
                if not partial and key in {"name", "title", "message", "triggers"}
                else vol.Optional(key)
            ): value
            for key, value in _DEFINITION_FIELDS.items()
        }
    )


async def _identity(hass: HomeAssistant, context: llm.LLMContext) -> tuple[str | None, bool]:
    user_id = context.context.user_id if context.context else None
    if user_id is None:
        return None, False
    user = await hass.auth.async_get_user(user_id)
    return user_id, bool(user and user.is_admin)


class _Tool(llm.Tool):
    integration = DOMAIN
    manager: LifecycleNotificationManager

    def __init__(self, manager: LifecycleNotificationManager) -> None:
        self.manager = manager

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> llm.ToolResult | JsonObjectType:
        """Use structured tool responses when supported by Home Assistant."""
        self.manager.require_available()
        try:
            data = await self._async_execute(hass, tool_input, llm_context)
        except DefinitionError as err:
            data = {"error": "invalid_definition", "field": err.field, "message": err.message}
        except StorageUnconfirmed as err:
            data = {"error": "storage_unconfirmed", "message": str(err), "applied": True}
        if hasattr(llm, "ToolResult"):
            return llm.ToolResult(data=data, error=bool(data.get("error")))
        return data

    @abstractmethod
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        """Run a notification operation for the authenticated caller."""

    async def identity(
        self, hass: HomeAssistant, context: llm.LLMContext
    ) -> tuple[str | None, bool]:
        identity = await _identity(hass, context)
        self.manager.require_available()
        if identity[0] is None and not self.manager.options.get("allow_userless_llm", True):
            raise HomeAssistantError("A signed-in user is required for notification tools")
        return identity

    async def record(
        self,
        hass: HomeAssistant,
        args: dict[str, Any],
        context: llm.LLMContext,
        *,
        write: bool = False,
    ) -> NotificationRecord | dict[str, Any]:
        user_id, is_admin = await self.identity(hass, context)
        try:
            record = self.manager.resolve(
                args["reference"], user_id, is_admin, entity_hint=args.get("entity_hint")
            )
            if write:
                require_mutation_access(record, user_id, is_admin)
            return record
        except AmbiguousReference as err:
            return {"error": "ambiguous", "candidates": err.candidates}
        except NotFound as err:
            return {"error": "not_found", "message": str(err)}
        except MutationForbidden as err:
            return {"error": "forbidden", "message": str(err)}


async def _with_entity_warnings(
    hass: HomeAssistant, result: JsonObjectType, user_id: str | None
) -> JsonObjectType:
    """Only check explicit entity IDs visible to this caller, never event payloads."""
    definition = result.get("definition")
    if not isinstance(definition, dict):
        return result
    caller = await hass.auth.async_get_user(user_id) if user_id else None
    if user_id and (caller is None or not caller.is_active):
        return result
    missing = set()
    for row in [
        *definition.get("triggers", []),
        *definition.get("conditions", []),
        definition.get("resolve_when"),
    ]:
        if not isinstance(row, dict) or row.get("enabled") is False:
            continue
        ids = row.get("entity_id")
        for entity in ids if isinstance(ids, list) else [ids]:
            if not isinstance(entity, str) or "." not in entity or "{" in entity:
                continue
            if (
                caller
                and not caller.is_admin
                and not caller.permissions.check_entity(entity, POLICY_READ)
            ):
                continue
            if hass.states.get(entity) is None:
                missing.add(entity)
    if missing:
        result["warnings"] = [
            "Check entity IDs that are not currently loaded: " + ", ".join(sorted(missing))
        ]
    return result


class CreateTool(_Tool):
    name = "CreateConditionalNotification"
    description = "Create a bounded event-driven notification from a normalized definition; never submit automation YAML."
    parameters = vol.Schema({vol.Required("definition"): _definition_schema()})

    @override
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        user_id, _ = await self.identity(hass, llm_context)
        result = await self.manager.async_create(tool_input.tool_args["definition"], user_id)
        return await _with_entity_warnings(hass, result, user_id)


class ListTool(_Tool):
    name = "ListConditionalNotifications"
    description = "List matching notification summaries. Use GetConditionalNotification for a complete definition."
    parameters = vol.Schema({vol.Optional("query"): str})

    @override
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        user_id, is_admin = await self.identity(hass, llm_context)
        rows = self.manager.list_records(user_id, is_admin, tool_input.tool_args.get("query"))
        fields = (
            "id",
            "name",
            "semantic_key",
            "status",
            "enabled",
            "paused",
            "notification_count",
            "remaining_notifications",
            "currently_active",
            "next_eligible_at",
            "active_occurrence",
        )
        # Definitions, templates and event payloads are only needed on inspection.
        return {"notifications": [{key: row.get(key) for key in fields} for row in rows]}


class GetTool(_Tool):
    name = "GetConditionalNotification"
    description = "Inspect one notification by exact ID, semantic key, or exact name."
    parameters = vol.Schema({vol.Required("reference"): str, vol.Optional("entity_hint"): str})

    @override
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        record = await self.record(hass, tool_input.tool_args, llm_context)
        return record if isinstance(record, dict) else record.public_dict()


class UpdateTool(_Tool):
    name = "UpdateConditionalNotification"
    description = "Update bounded fields on one unambiguous existing notification."
    parameters = vol.Schema(
        {
            vol.Required("reference"): str,
            vol.Required("changes"): _definition_schema(partial=True),
            vol.Optional("entity_hint"): str,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        record = await self.record(hass, tool_input.tool_args, llm_context, write=True)
        if isinstance(record, dict):
            return record
        user_id, _ = await self.identity(hass, llm_context)
        result = await self.manager.async_update(record, tool_input.tool_args["changes"])
        return await _with_entity_warnings(hass, result, user_id)


class ActionTool(_Tool):
    name = "ManageConditionalNotification"
    description = "Pause, resume, enable, disable, re-arm, delete, duplicate, or test one unambiguous notification."
    parameters = vol.Schema(
        {
            vol.Required("reference"): str,
            vol.Required("action"): vol.In(
                [
                    "pause",
                    "resume",
                    "enable",
                    "disable",
                    "rearm",
                    "delete",
                    "duplicate",
                    "test",
                ]
            ),
            vol.Optional("entity_hint"): str,
            vol.Optional("name"): str,
        }
    )

    @override
    async def _async_execute(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> JsonObjectType:
        args = tool_input.tool_args
        action = args["action"]
        record = await self.record(hass, args, llm_context, write=action != "duplicate")
        if isinstance(record, dict):
            return record
        if action == "pause":
            return await self.manager.async_set_paused(record, True)
        if action == "resume":
            return await self.manager.async_set_paused(record, False)
        if action == "enable":
            return await self.manager.async_set_enabled(record, True)
        if action == "disable":
            return await self.manager.async_set_enabled(record, False)
        if action == "rearm":
            return await self.manager.async_rearm(record)
        if action == "delete":
            return await self.manager.async_delete(record)
        if action == "test":
            return await self.manager.async_test(record)
        if action == "duplicate":
            user_id, _ = await self.identity(hass, llm_context)
            return await self.manager.async_duplicate(record, user_id, args.get("name"))
        return {"error": "invalid_action", "message": "Unsupported notification action"}


class ConditionalNotificationsAPI(llm.API):
    def __init__(self, *, hass: HomeAssistant, manager: LifecycleNotificationManager) -> None:
        super().__init__(hass=hass, id=DOMAIN, name=NAME)
        self.manager = manager

    @override
    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        if not self.manager.options.get("allow_userless_llm", True) and (
            llm_context.context is None or llm_context.context.user_id is None
        ):
            return llm.APIInstance(
                api=self,
                api_prompt="Notification tools require a signed-in user.",
                llm_context=llm_context,
                tools=[],
            )
        return llm.APIInstance(
            api=self,
            api_prompt=(
                "Use these tools for requests to notify the user when an event happens. Use only bounded definitions "
                "with entity IDs; never create automation YAML. Mutations must use an exact, unambiguous reference."
                ' A minimal definition is {"name":"Door opened","triggers":[{"type":"state",'
                '"entity_id":"binary_sensor.front_door","to":"on"}],"title":"Door",'
                '"message":"The front door opened","repeat_policy":"once"}. '
                "Use only these notification definitions; do not create reminders or deferred actions. "
                "For non-admin users, message templates can use trigger and notification data only."
            ),
            llm_context=llm_context,
            tools=[
                CreateTool(self.manager),
                ListTool(self.manager),
                GetTool(self.manager),
                UpdateTool(self.manager),
                ActionTool(self.manager),
            ],
        )


def async_register_llm_api(
    hass: HomeAssistant, manager: LifecycleNotificationManager
) -> Callable[[], None]:
    return llm.async_register_api(hass, ConditionalNotificationsAPI(hass=hass, manager=manager))
