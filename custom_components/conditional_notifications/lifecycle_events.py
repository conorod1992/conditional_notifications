"""Bound causal chains of lifecycle events published to the Home Assistant bus."""

from __future__ import annotations

from collections import OrderedDict
from typing import Any
from uuid import uuid4

from .const import DOMAIN, EVENTS

_LIFECYCLE_EVENTS = {f"{DOMAIN}_{event}" for event in EVENTS}
_MAX_CHAINS = 512
_MAX_HOPS = 16


def _source(trigger: dict[str, Any]) -> dict[str, Any]:
    """Read the legacy or native event envelope, never arbitrary user variables."""
    event = trigger.get("event")
    if isinstance(event, dict):
        kind, data = event.get("event_type"), event.get("data")
    else:
        kind, data = trigger.get("event_type"), trigger.get("event_data")
    if isinstance(kind, str) and kind in _LIFECYCLE_EVENTS and isinstance(data, dict):
        return data
    return {}


def _sources(trigger: dict[str, Any]) -> list[dict[str, Any]]:
    matched = trigger.get("matched_triggers")
    if isinstance(matched, list) and trigger.get("correlation"):
        return [_source(item) for item in matched if isinstance(item, dict)]
    return [_source(trigger)]


class LifecycleEvents:
    """Let different watches subscribe to each other, once each per cause."""

    def __init__(self) -> None:
        self._seen: OrderedDict[str, set[str]] = OrderedDict()

    def _remember(self, cause: str, record_id: str) -> None:
        self._seen.setdefault(cause, set()).add(record_id)
        self._seen.move_to_end(cause)
        if len(self._seen) > _MAX_CHAINS:
            self._seen.popitem(last=False)

    def accept(self, record_id: str, trigger: dict[str, Any]) -> bool:
        sources = _sources(trigger)
        for data in sources:
            if data.get("notification_id") == record_id:
                return False
            cause = data.get("cause_id")
            if isinstance(cause, str) and record_id in self._seen.get(cause, ()):
                return False
            hops = data.get("hops", 0)
            if isinstance(hops, int) and hops >= _MAX_HOPS:
                return False
        for data in sources:
            if isinstance(cause := data.get("cause_id"), str):
                self._remember(cause, record_id)
        return True

    def metadata(self, record_id: str, trigger: dict[str, Any] | None) -> dict[str, Any]:
        parent = next((data for data in _sources(trigger or {}) if data), {})
        cause = parent.get("cause_id")
        if not isinstance(cause, str):
            cause = uuid4().hex
        hops = parent.get("hops")
        self._remember(cause, record_id)
        return {"cause_id": cause, "hops": (hops + 1 if isinstance(hops, int) else 1)}
