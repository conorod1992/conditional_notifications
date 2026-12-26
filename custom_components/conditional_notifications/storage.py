"""Versioned persistence for definitions and bounded history."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any
from uuid import uuid4

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from .const import DOMAIN, STORAGE_KEY, STORAGE_VERSION
from .models import HistoryItem, NotificationRecord, parse_datetime

_LOGGER = logging.getLogger(__name__)


@lru_cache(maxsize=8192)
def _history_time(timestamp: str) -> datetime | None:
    """Only cache parsed timestamps. Do not retain pruned payloads or records."""
    return parse_datetime(timestamp)


class _VersionedStore(Store[dict[str, Any]]):
    """Track write failures before HA logs them and returns from async_save."""

    _write_failed: bool | None = None

    async def async_save_confirmed(self, data: dict[str, Any]) -> bool:
        """Complete a queued or running write before propagating cancellation."""

        async def save() -> bool:
            await self.async_save(data)
            # Read the outcome in this task, before another write can finish.
            return (
                self._write_failed is False
                and not self._read_only
                and self.hass.state is not CoreState.stopping
            )

        # Cancelling while waiting for HA's lock can abandon a queued snapshot.
        # Once the executor starts, cancellation cannot stop the atomic rename.
        # Shield both stages so a later rollback is always written last.
        write = self.hass.async_create_task(save(), eager_start=True)
        try:
            return await asyncio.shield(write)
        except asyncio.CancelledError:
            # A caller cancellation and entry unload can both cancel this task.
            draining = asyncio.gather(write, return_exceptions=True)
            while not draining.done():
                try:
                    await asyncio.shield(draining)
                except asyncio.CancelledError:
                    continue
            raise

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        # HA's Store coalesces snapshots and catches serialization and disk
        # errors around this hook. Leave its lock and atomic writes intact.
        try:
            await super()._async_write_data(data)
        except (SerializationError, WriteError, OSError) as err:
            if not self._write_failed:
                self._write_failed = True
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    "storage_write_failed",
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="storage_write_failed",
                )
            if isinstance(err, OSError):
                raise WriteError(str(err)) from err
            raise
        # A previous manager may have raised the issue before an entry reload.
        if self._write_failed is not False:
            self._write_failed = False
            ir.async_delete_issue(self.hass, DOMAIN, "storage_write_failed")

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        if old_major_version == 0:
            return {
                "records": old_data.get("records", old_data.get("watches", [])),
                "history": old_data.get("history", []),
            }
        raise NotImplementedError


class NotificationStore:
    """Own the single atomic versioned storage document."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = _VersionedStore(
            hass, STORAGE_VERSION, STORAGE_KEY, atomic_writes=True
        )
        self.records: dict[str, NotificationRecord] = {}
        self.invalid_records: list[dict[str, Any]] = []
        self.invalid_reasons: dict[str, str] = {}
        self.history: list[HistoryItem] = []

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            data = {}
        if not isinstance(data, dict) or any(
            not isinstance(data.get(key, []), list)
            for key in ("records", "invalid_records", "history")
        ):
            # Never replace an unreadable document with an empty store.
            raise HomeAssistantError("Invalid Conditional Notifications storage envelope")
        reasons = data.get("invalid_reasons")
        self.invalid_reasons = {
            key: value
            for key, value in (reasons.items() if isinstance(reasons, dict) else ())
            if isinstance(key, str) and isinstance(value, str)
        }
        self.records = {}
        self.invalid_records = [
            item for item in data.get("invalid_records", []) if isinstance(item, dict)
        ]
        for item in data.get("records", []):
            try:
                if not isinstance(item, dict) or not item.get("id"):
                    raise ValueError("record must be an object with an id")
                record = NotificationRecord.from_dict(item)
            except (TypeError, ValueError) as err:
                if isinstance(item, dict):
                    self.invalid_records.append(item)
                _LOGGER.warning("Ignoring malformed Conditional Notifications record: %s", err)
                continue
            if record.id in self.records:
                self.invalid_records.append(item)
                _LOGGER.warning(
                    "Ignoring duplicate Conditional Notifications record id %s", record.id
                )
                continue
            self.records[record.id] = record

        self.repair_ids_changed = False
        used_ids = set(self.records)
        for item in self.invalid_records:
            original = item.get("id")
            if not isinstance(original, str) or not original.strip() or original in used_ids:
                # Never key a repair by the ID of a different (possibly live)
                # watch. The replacement key becomes the restored watch's ID.
                item["original_id"] = original
                item["id"] = uuid4().hex
                self.invalid_reasons[item["id"]] = "Stored ID is missing or duplicated"
                self.repair_ids_changed = True
            used_ids.add(item["id"])

        self.history = []
        cursor_ids: set[str] = set()
        for item in data.get("history", []):
            try:
                if not isinstance(item, dict):
                    raise ValueError("history item must be an object")
                history_item = HistoryItem(**{"id": "", **item})
                if (
                    not isinstance(history_item.details, dict)
                    or not all(
                        isinstance(value, str) and value
                        for value in (
                            history_item.notification_id,
                            history_item.event,
                            history_item.summary,
                        )
                    )
                    or (
                        history_item.owner_id is not None
                        and not isinstance(history_item.owner_id, str)
                    )
                ):
                    raise ValueError("invalid history fields")
                if (
                    not isinstance(history_item.timestamp, str)
                    or _history_time(history_item.timestamp) is None
                ):
                    raise ValueError("history timestamp is required")
                # The paging API needs a distinct, usable cursor for every row.
                cursor = history_item.id
                if (
                    not isinstance(cursor, str)
                    or not cursor.strip()
                    or len(cursor) > 128
                    or cursor in cursor_ids
                ):
                    history_item.id = uuid4().hex
                    self.repair_ids_changed = True
                cursor_ids.add(history_item.id)
                self.history.append(history_item)
            except (TypeError, ValueError) as err:
                _LOGGER.warning(
                    "Ignoring malformed Conditional Notifications history item: %s", err
                )

    async def async_save(self) -> bool:
        """Report whether a subsequent provider call has a durable reservation."""
        data = {
            "records": [record.storage_snapshot() for record in self.records.values()],
            "invalid_records": list(self.invalid_records),
            "invalid_reasons": dict(self.invalid_reasons),
            "history": [item.as_dict() for item in self.history],
        }
        if isinstance(self._store, _VersionedStore):
            return await self._store.async_save_confirmed(data)
        await self._store.async_save(data)
        return True

    def add_history(self, item: HistoryItem, *, days: int, maximum: int) -> None:
        self.history.append(item)
        self.prune_history(days=days, maximum=maximum)

    def prune_history(self, *, days: int, maximum: int) -> bool:
        """Apply retention even when no new occurrence has been recorded."""
        before = len(self.history)
        cutoff = datetime.now().astimezone() - timedelta(days=days)
        retained: list[HistoryItem] = []
        for entry in self.history:
            timestamp = _history_time(entry.timestamp)
            if timestamp is not None and timestamp >= cutoff:
                retained.append(entry)
        self.history = retained[-maximum:]
        return len(self.history) != before

    def history_for(self, notification_id: str | None = None) -> list[dict[str, Any]]:
        items = self.history
        if notification_id:
            items = [item for item in items if item.notification_id == notification_id]
        return [item.as_dict() for item in reversed(items)]
