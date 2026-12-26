"""Bounded JSON snapshots for runtime data from Home Assistant's event loop."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from homeassistant.core import Context, Event, State


def runtime_snapshot(value: Any) -> Any:
    """Detach event objects before correlation, persistence or WebSocket delivery.

    Limit the whole tree, including keys, so a wide/cyclic payload can't expand
    exponentially. Never call repr on arbitrary integration objects.
    """
    nodes = 2048
    characters = 65536

    def text(raw: str) -> str:
        nonlocal characters
        limit = min(16384, characters)
        result = raw[:limit].encode("utf-8", "replace").decode()
        characters -= len(result)
        return result + "…" if len(raw) > limit else result

    def convert(item: Any, depth: int) -> Any:
        nonlocal nodes
        nodes -= 1
        if depth > 12:
            return "<truncated>"
        if item is None or isinstance(item, bool):
            return item
        if isinstance(item, Enum):
            return convert(item.value, depth + 1)
        if isinstance(item, str):
            return text(item)
        if isinstance(item, int):
            return int(item) if -(2**63) <= item < 2**64 else "<large integer>"
        if isinstance(item, float):
            return float(item) if math.isfinite(item) else str(item)
        if isinstance(item, datetime):
            return item.isoformat()
        if isinstance(item, timedelta):
            return item.total_seconds()
        if isinstance(item, State):
            item = item.as_dict()
        elif isinstance(item, Event):
            item = {
                "event_type": item.event_type,
                "origin": str(item.origin),
                "time_fired": item.time_fired,
                "context": item.context,
                "data": item.data,
            }
        elif isinstance(item, Context):
            item = {"id": item.id, "parent_id": item.parent_id, "user_id": item.user_id}
        if isinstance(item, Mapping):
            result = {}
            for key, child in item.items():
                if nodes <= 0 or characters <= 0:
                    break
                if isinstance(key, str) or (isinstance(key, int) and key.bit_length() <= 64):
                    name = text(str(key))
                    result[name] = convert(child, depth + 1)
            return result
        if isinstance(item, list | tuple | set | frozenset):
            values = []
            for child in item:
                if nodes <= 0 or characters <= 0:
                    break
                values.append(convert(child, depth + 1))
            return values
        return "<unsupported>"

    return convert(value, 0)
