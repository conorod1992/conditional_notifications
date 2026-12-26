"""Build representative template fields for Test before a watch has fired."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conditions import numeric_value, state_value
from .native_automation import is_native_trigger, trigger_kind
from .snapshots import runtime_snapshot


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def preview_trigger(hass: HomeAssistant, definition: dict[str, Any]) -> dict[str, Any]:
    """Use a sample of the first configured trigger without evaluating observers."""
    source = _first(definition.get("triggers")) or {}
    while trigger_kind(source) == "group":
        source = _first(source["triggers"]) or {}
    kind = trigger_kind(source) or "test"
    trigger: dict[str, Any] = {
        "type": kind,
        "trigger_index": 0,
        "timestamp": dt_util.now().isoformat(),
        "friendly_name": kind.replace("_", " ").title(),
        "test": True,
    }
    native = is_native_trigger(source)
    if native:
        trigger.update(id=source.get("id", "0"), idx="0", platform=kind, alias=source.get("alias"))
    if kind == "named":
        trigger.update(
            trigger_id=source["trigger_id"], event_data={}, friendly_name=source["trigger_id"]
        )
    if kind == "event":
        event_type = _first(source.get("event_type")) or "Event"
        data = source.get("event_data", {})
        trigger.update(event_type=event_type, event_data=data, friendly_name=event_type)
        if native:
            trigger["event"] = {"event_type": event_type, "data": data}
    entity_id = _first(source.get("entity_id"))
    if isinstance(entity_id, str) and "." in entity_id:
        state = hass.states.get(entity_id)
        trigger["entity_id"] = entity_id
        trigger["friendly_name"] = (
            state.attributes.get("friendly_name", entity_id) if state else entity_id
        )
        if kind in {"state", "numeric_state"}:
            attribute = source.get("attribute")
            trigger["attribute"] = attribute
            value = state_value(state, attribute)
            if kind == "numeric_state":
                number = numeric_value(state, attribute)
                value = number if number is not None else 0
                trigger.update(
                    value=value,
                    previous_value=None,
                    above=source.get("above"),
                    below=source.get("below"),
                )
            elif "to" in source:
                value = _first(source["to"])
            if native:
                trigger["from_state"] = None
                trigger["to_state"] = {
                    "entity_id": entity_id,
                    "state": state.state if attribute and state else str(value),
                    "attributes": {attribute: value} if attribute else {},
                }
            else:
                trigger.update(from_state=source.get("from"), to_state=value)
        elif kind == "zone":
            zone = _first(source.get("zone_entity_id", source.get("zone")))
            trigger.update(zone_entity_id=zone, zone=zone, event=source.get("event"))
    return runtime_snapshot(trigger)
