"""Adapters for Home Assistant-native trigger and condition configurations."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from typing import Any

import voluptuous as vol
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import condition as condition_helper
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import trigger as trigger_helper
from homeassistant.helpers.condition import ConditionChecker
from homeassistant.util import dt as dt_util

from .conditions import is_unknown_state, numeric_value
from .const import DOMAIN
from .models import duration_seconds
from .snapshots import runtime_snapshot
from .validation import DefinitionError

_LOGGER = logging.getLogger(__name__)


class CalendarAttachmentError(DefinitionError):
    """HA could not attach a validated trigger slot containing a calendar."""


def is_native_trigger(definition: dict[str, Any]) -> bool:
    """Return whether a trigger uses Home Assistant's native trigger schema."""
    return (
        "trigger" in definition
        or "platform" in definition
        or ("triggers" in definition and "type" not in definition)
    )


def is_native_condition(definition: dict[str, Any]) -> bool:
    """Return whether a condition uses Home Assistant's native condition schema."""
    return "condition" in definition


def trigger_kind(definition: dict[str, Any] | None) -> str | None:
    """Return the semantic trigger kind for legacy or HA-native definitions."""
    if not definition:
        return None
    if is_native_trigger(definition):
        if (
            "triggers" in definition
            and "trigger" not in definition
            and "platform" not in definition
        ):
            return "group"
        value = definition.get("trigger", definition.get("platform"))
        return value if isinstance(value, str) else None
    value = definition.get("type")
    return value if isinstance(value, str) else None


def legacy_trigger_view(definition: dict[str, Any]) -> dict[str, Any] | None:
    """Project simple HA triggers into the legacy shape used by current-state logic.

    Native triggers remain fully native for subscription purposes; this conservative
    projection only enables lifecycle features whose meaning is well-defined for a
    single state, numeric-state, zone, or event trigger.
    """
    if not is_native_trigger(definition):
        return definition

    if definition.get("enabled", True) is not True:
        return None
    if any(field in definition for field in ("value_template", "not_from", "not_to")):
        # HA alone can prove these predicates. Comparing the raw value can
        # dismiss a notification whose transformed value is still out of range.
        return None

    kind = trigger_kind(definition)
    if kind not in {"state", "numeric_state", "zone", "event"}:
        return None

    result: dict[str, Any] = {"type": kind}
    if kind in {"state", "numeric_state", "zone"}:
        entity_id = definition.get("entity_id")
        if isinstance(entity_id, list) and len(entity_id) == 1:
            entity_id = entity_id[0]
        if not isinstance(entity_id, str) or "." not in entity_id:
            return None
        result["entity_id"] = entity_id

    if kind in {"state", "numeric_state"}:
        for key in ("attribute", "for"):
            if key in definition:
                result[key] = deepcopy(definition[key])
        if "for" in result:
            try:
                # Dynamic durations belong exclusively to HA's native listener.
                seconds = duration_seconds(cv.positive_time_period(result["for"]).total_seconds())
            except (vol.Invalid, TypeError, ValueError, OverflowError):
                return None
            result["for"] = seconds

    if kind == "state":
        for key in ("from", "to"):
            if key not in definition:
                continue
            value = definition[key]
            if not isinstance(value, str | int | float | bool) and value is not None:
                return None
            result[key] = value
    elif kind == "numeric_state":
        for key in ("above", "below"):
            if key not in definition:
                continue
            value = definition[key]
            if not isinstance(value, int | float) or isinstance(value, bool):
                return None
            result[key] = value
    elif kind == "zone":
        zone = definition.get("zone")
        if not isinstance(zone, str):
            return None
        result["zone_entity_id"] = zone
        result["event"] = definition.get("event")
    else:
        result["event_type"] = definition.get("event_type")
        if "event_data" in definition:
            result["event_data"] = deepcopy(definition["event_data"])

    return result


def _definition_error(path: str, err: Exception) -> DefinitionError:
    message = str(err).strip() or err.__class__.__name__
    return DefinitionError(path, message)


async def async_prepare_native_trigger(
    hass: HomeAssistant,
    definition: dict[str, Any],
    path: str,
) -> list[dict[str, Any]]:
    """Validate one stored native trigger/group using Home Assistant itself."""
    try:
        base = cv.TRIGGER_SCHEMA([deepcopy(definition)])
        validated = await trigger_helper.async_validate_trigger_config(hass, base)
    except (vol.Invalid, HomeAssistantError, KeyError, TypeError, ValueError, OverflowError) as err:
        raise _definition_error(path, err) from err
    if not validated:
        raise DefinitionError(path, "must contain at least one trigger")
    return validated


async def async_prepare_native_condition(
    hass: HomeAssistant,
    definition: dict[str, Any],
    path: str,
) -> dict[str, Any]:
    """Validate one stored native condition using Home Assistant itself."""
    try:
        base = cv.CONDITIONS_SCHEMA([deepcopy(definition)])
        validated = await condition_helper.async_validate_conditions_config(hass, base)
    except (vol.Invalid, HomeAssistantError, KeyError, TypeError, ValueError, OverflowError) as err:
        raise _definition_error(path, err) from err
    if len(validated) != 1:
        raise DefinitionError(path, "must describe exactly one Home Assistant condition")
    return validated[0]


async def async_validate_native_definition(hass: HomeAssistant, definition: dict[str, Any]) -> None:
    """Preflight all native automation fragments before durable mutation."""
    for index, trigger in enumerate(definition.get("triggers", [])):
        if is_native_trigger(trigger):
            await async_prepare_native_trigger(hass, trigger, f"triggers.{index}")

    for index, condition in enumerate(definition.get("conditions", [])):
        if is_native_condition(condition):
            await async_prepare_native_condition(hass, condition, f"conditions.{index}")

    resolve_when = definition.get("resolve_when")
    if isinstance(resolve_when, dict) and is_native_trigger(resolve_when):
        prepared = await async_prepare_native_trigger(hass, resolve_when, "resolve_when")
        if len(prepared) != 1:
            raise DefinitionError(
                "resolve_when", "must describe exactly one Home Assistant trigger"
            )


def normalize_native_trigger_context(
    hass: HomeAssistant,
    run_variables: dict[str, Any],
    index: int,
    definition: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the bounded trigger snapshot used by lifecycle/history/templates."""
    raw_trigger = run_variables.get("trigger", {})
    trigger = runtime_snapshot(raw_trigger)
    if not isinstance(trigger, dict):
        trigger = {"value": trigger}

    platform = trigger.get("platform") or trigger.get("trigger") or "home_assistant"
    trigger["type"] = str(platform)
    trigger.setdefault("id", str(index))
    trigger["trigger_index"] = index
    trigger["timestamp"] = dt_util.now().isoformat()
    definition = definition or {}
    if platform in ("state", "numeric_state"):
        attribute = trigger.setdefault("attribute", definition.get("attribute"))
        if platform == "numeric_state":
            for key in ("above", "below"):
                trigger.setdefault(key, definition.get(key))
            for key, source in (("value", "to_state"), ("previous_value", "from_state")):
                state = raw_trigger.get(source)
                trigger[key] = numeric_value(state, attribute) if hasattr(state, "state") else None
    elif platform == "event" and isinstance(event := trigger.get("event"), dict):
        trigger["event_type"] = event.get("event_type")
        trigger["event_data"] = event.get("data", {})
        trigger["friendly_name"] = event.get("event_type") or "Event"
    elif platform == "zone" and isinstance(zone := trigger.get("zone"), dict):
        trigger["zone_entity_id"] = zone.get("entity_id")

    if "friendly_name" not in trigger:
        entity_id = trigger.get("entity_id")
        if isinstance(entity_id, str):
            state = hass.states.get(entity_id)
            trigger["friendly_name"] = (
                state.attributes.get("friendly_name", entity_id) if state else entity_id
            )
        else:
            trigger["friendly_name"] = str(platform).replace("_", " ").title()

    extra_variables = {key: value for key, value in run_variables.items() if key != "trigger"}
    if extra_variables:
        trigger["variables"] = runtime_snapshot(extra_variables)
    return trigger


async def _async_initialize_native(
    runtime: Any, validated: list[dict[str, Any]], action: Any, name: str, path: str
) -> bool:
    """Finish an attachment batch safely even if its caller is cancelled."""
    failed = False

    def log_callback(level: int, message: str, **kwargs: Any) -> None:
        nonlocal failed
        failed |= level >= logging.ERROR
        _LOGGER.log(level, "%s: %s", name, message, **kwargs)

    task = runtime.hass.async_create_task(
        trigger_helper.async_initialize_triggers(
            runtime.hass, validated, action, DOMAIN, name, log_callback
        ),
        eager_start=True,
    )
    try:
        remove = await asyncio.shield(task)
    except asyncio.CancelledError:
        runtime.cancel()

        def dispose_late_result(completed: asyncio.Task[Any]) -> None:
            if completed.cancelled():
                return
            try:
                remove = completed.result()
            except Exception:
                _LOGGER.exception("Native trigger attachment failed during cancellation")
            else:
                if remove is not None:
                    runtime.add(remove)

        task.add_done_callback(dispose_late_result)
        raise
    if remove is not None:
        runtime.add(remove)
    # A group can return a remover for *some* branches and log errors for
    # others. The owning runtime will unwind all successful attachments.
    if failed:
        # HA flattens groups and normalizes trigger/platform aliases during
        # validation. Classify just this slot, not the watch's other triggers.
        if any(
            trigger_kind(branch) == "calendar" and branch.get("enabled") is not False
            for branch in validated
        ):
            raise CalendarAttachmentError(
                path, "Home Assistant did not attach the calendar trigger"
            )
        raise DefinitionError(path, "Home Assistant did not attach the trigger")
    # None without errors means all fragments were intentionally disabled.
    return remove is not None


def _unavailable_attribute(variables: dict[str, Any], definition: dict[str, Any]) -> bool:
    raw = variables.get("trigger", {})
    return bool(raw.get("attribute") or definition.get("attribute")) and is_unknown_state(
        getattr(raw.get("to_state"), "state", None)
    )


async def async_attach_native_trigger(
    runtime: Any,
    definition: dict[str, Any],
    index: int,
    accepted: Any,
    name: str,
) -> None:
    """Attach one native HA trigger/group to a Conditional Notifications slot."""
    if definition.get("enabled") is False:
        return
    hass: HomeAssistant = runtime.hass
    validated = await async_prepare_native_trigger(hass, definition, f"triggers.{index}")
    # HA initializes each slot separately, so its implicit ID would always
    # start at zero. Branches in an OR group share the parent slot by default.
    branches = {str(position): branch for position, branch in enumerate(validated)}
    for branch in validated:
        branch.setdefault("id", str(index))
    if len(validated) == 1 and "variables" in validated[0]:
        runtime.native_variables[index] = validated[0]["variables"]

    async def action(run_variables: dict[str, Any], context: Context | None = None) -> None:
        del context
        # HA reports the flattened branch position even when branches share
        # an ID. Attribute-based numeric triggers omit the attribute at runtime.
        position = run_variables.get("trigger", {}).get("idx")
        branch = branches.get(str(position), definition)
        if _unavailable_attribute(run_variables, branch):
            return
        accepted(
            normalize_native_trigger_context(hass, run_variables, index, branch),
            native_variables=run_variables,
        )

    path = f"triggers.{index}"
    calendars = [trigger_kind(branch) == "calendar" for branch in validated]
    if any(calendars) and not all(calendars):
        # HA logs errors for the entire batch. Attach non-calendar siblings
        # first so their failures cannot be mistaken for a late calendar.
        # Disabled placeholders preserve trigger.idx and template variables.
        for calendar_batch in (False, True):
            batch = [
                branch if is_calendar == calendar_batch else {**branch, "enabled": False}
                for branch, is_calendar in zip(validated, calendars, strict=True)
            ]
            await _async_initialize_native(runtime, batch, action, name, path)
            if runtime.cancelled:
                return
    else:
        await _async_initialize_native(runtime, validated, action, name, path)


async def async_attach_native_resolution_trigger(
    runtime: Any,
    definition: dict[str, Any],
    index: int,
    accepted: Any,
    name: str,
) -> bool:
    """Attach the single native HA trigger used for auto-resolution."""
    if definition.get("enabled") is False:
        return False
    hass: HomeAssistant = runtime.hass
    validated = await async_prepare_native_trigger(hass, definition, "resolve_when")
    if len(validated) != 1:
        raise DefinitionError("resolve_when", "must describe exactly one Home Assistant trigger")

    async def action(run_variables: dict[str, Any], context: Context | None = None) -> None:
        del context
        if not _unavailable_attribute(run_variables, validated[0]):
            accepted(normalize_native_trigger_context(hass, run_variables, index, validated[0]))

    validated[0].setdefault("id", str(index))
    if "variables" in validated[0]:
        runtime.native_variables[index] = validated[0]["variables"]
    return await _async_initialize_native(
        runtime, validated, action, f"{name} resolution", "resolve_when"
    )


async def async_build_native_condition_checkers(
    hass: HomeAssistant,
    runtime: Any,
    conditions: list[dict[str, Any]],
) -> dict[int, ConditionChecker]:
    """Build and lifecycle-own native condition checkers by object identity."""
    checkers: dict[int, ConditionChecker] = {}
    for index, definition in enumerate(conditions):
        if not is_native_condition(definition):
            continue
        validated = await async_prepare_native_condition(hass, definition, f"conditions.{index}")
        checker = await condition_helper.async_from_config(hass, validated)
        checkers[id(definition)] = checker
        runtime.add(checker.async_unload)
    return checkers
