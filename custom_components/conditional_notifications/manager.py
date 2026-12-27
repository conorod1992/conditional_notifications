"""Race-safe lifecycle manager for persistent event-driven notifications."""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import fields, replace
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConditionError, HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.template import Template, TemplateError
from homeassistant.util import dt as dt_util

from .async_utils import async_drain_on_cancel
from .conditions import (
    async_evaluate_conditions,
    is_unknown_state,
    numeric_matches,
    numeric_value,
    state_value,
    zone_matches,
)
from .const import DEFAULT_OPTIONS, DOMAIN, EVENTS, SIGNAL_CHANGED
from .delivery import DeliveryInterrupted, async_clear, async_deliver, async_render
from .lifecycle_events import LifecycleEvents
from .models import HistoryItem, NotificationRecord, duration_seconds, parse_datetime, utc_iso
from .preview import preview_trigger
from .reservations import DeliveryReservations
from .snapshots import runtime_snapshot
from .storage import NotificationStore
from .triggers import RuntimeSubscriptions, attach_trigger
from .validation import DefinitionError, validate_definition, validate_service_targets

_LOGGER = logging.getLogger(__name__)


class NotFound(HomeAssistantError):
    """Requested record was not found."""


class AmbiguousReference(HomeAssistantError):
    """A safe mutating lookup found multiple candidates."""

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        super().__init__("Reference is ambiguous")
        self.candidates = candidates


class RevisionConflict(HomeAssistantError):
    """A mutation was based on stale state or raced active delivery."""


class StorageUnconfirmed(HomeAssistantError):
    """The live change was published but HA did not confirm the write."""


class NotificationManager:
    """Own records, subscriptions, timers, history, and delivery transitions."""

    def __init__(self, hass: HomeAssistant, options: dict[str, Any]) -> None:
        self.hass = hass
        self.options = {**DEFAULT_OPTIONS, **options}
        self.store = NotificationStore(hass)
        self._runtimes: dict[str, RuntimeSubscriptions] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._subscribers: set[Any] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._shutting_down = False
        self._deliveries: dict[tuple[str, int], DeliveryReservations] = {}
        self._pending_resolutions: dict[tuple[str, int], dict[str, Any]] = {}

    def _task_store(self) -> set[asyncio.Task[Any]]:
        store = getattr(self, "_tasks", None)
        if store is None:
            store = set()
            self._tasks = store
        return store

    def _delivery_store(self) -> dict[tuple[str, int], DeliveryReservations]:
        store = getattr(self, "_deliveries", None)
        if store is None:
            store = {}
            self._deliveries = store
        return store

    def _pending_resolution_store(
        self,
    ) -> dict[tuple[str, int], dict[str, Any]]:
        store = getattr(self, "_pending_resolutions", None)
        if store is None:
            store = {}
            self._pending_resolutions = store
        return store

    def _is_shutting_down(self) -> bool:
        return bool(getattr(self, "_shutting_down", False))

    def require_available(self) -> None:
        """Reject stale handles retained across an entry reload."""
        if self._is_shutting_down():
            raise HomeAssistantError("Conditional Notifications is reloading")

    def _schedule_task(self, coroutine: Any) -> asyncio.Task[Any] | None:
        """Create a task owned by this manager so unload can cancel it safely."""
        if self._is_shutting_down():
            close = getattr(coroutine, "close", None)
            if close is not None:
                close()
            return None
        task = self.hass.async_create_task(coroutine, eager_start=True)
        self._task_store().add(task)
        task.add_done_callback(self._task_store().discard)
        return task

    def _require_current_record(self, record: NotificationRecord) -> NotificationRecord:
        self.require_available()
        current = self.store.records.get(record.id)
        if current is not record:
            raise NotFound(f"Conditional notification '{record.id}' no longer exists")
        return current

    @staticmethod
    def _require_expected_revision(
        record: NotificationRecord, expected_revision: int | None
    ) -> None:
        if expected_revision is not None and record.revision != expected_revision:
            raise RevisionConflict(
                "Conditional notification changed while it was being edited; "
                "reload it and try again"
            )

    def _ensure_not_delivering(self, record_id: str) -> None:
        if any(key[0] == record_id for key in self._delivery_store()):
            raise RevisionConflict(
                "Conditional notification is currently delivering; wait for delivery to "
                "finish and try again"
            )

    def _revision_live(self, record: NotificationRecord, revision: int) -> bool:
        """Check again after waiting for a lock, an owner lookup or rendering."""
        return (
            not self._is_shutting_down()
            and self.store.records.get(record.id) is record
            and record.revision == revision
        )

    @staticmethod
    def _deadline_reached(record: NotificationRecord) -> bool:
        """A busy event loop can resume a send before its expiry callback runs."""
        expires = parse_datetime(record.definition.get("expires_at"))
        return record.status == "expired" or (expires is not None and dt_util.now() >= expires)

    async def _async_authorize_occurrence(self, record: NotificationRecord, revision: int) -> bool:
        """Check the live revision and let the owner-aware manager recheck access."""
        return self._revision_live(record, revision)

    def _observer_revision(
        self, record_id: str, revision: int, observer: RuntimeSubscriptions | None
    ) -> int:
        """Follow presentation edits only while the same listener remains installed."""
        if (
            observer is not None
            and self._runtimes.get(record_id) is observer
            and not observer.cancelled
        ):
            return observer.revision
        return revision

    async def _async_authorize_callback(
        self, record: NotificationRecord, revision: int, observer: RuntimeSubscriptions | None
    ) -> int | None:
        """A cosmetic edit can land while HA is looking up the owner's permissions."""
        while not await self._async_authorize_occurrence(record, revision):
            current = self._observer_revision(record.id, revision, observer)
            if current == revision:
                return None
            revision = current
        return revision

    def _clear_delivery_state(self, record_id: str) -> list[asyncio.Task[Any]]:
        keys = [key for key in self._delivery_store() if key[0] == record_id]
        tasks: list[asyncio.Task[Any]] = []
        current_task = asyncio.current_task()
        for key in keys:
            reservations = self._delivery_store().pop(key)
            self._pending_resolution_store().pop(key, None)
            for _, task in reservations.pending.values():
                if task is not None and task is not current_task:
                    tasks.append(task)
        return tasks

    async def async_initialize(self) -> None:
        self._shutting_down = False
        await self.store.async_load()
        needs_save = self._prune_history()
        for record in list(self.store.records.values()):
            try:
                normalized = validate_definition(record.definition)
                self._validate_templates(normalized)
                normalized.pop("enabled", None)
                record.definition = normalized
                await self.async_rebuild(record, prove_current_durations=True)
            except (
                DefinitionError,
                HomeAssistantError,
                KeyError,
                TypeError,
                ValueError,
            ) as err:
                if runtime := self._runtimes.pop(record.id, None):
                    runtime.cancel()
                self.store.records.pop(record.id, None)
                self.store.invalid_records.append(record.as_dict())
                needs_save = True
                _LOGGER.warning(
                    "Ignoring invalid persisted Conditional Notifications record %s: %s",
                    record.id,
                    err,
                )
                continue
        if needs_save:
            await self.store.async_save()

    async def async_shutdown(self, *, save: bool = True) -> None:
        self._shutting_down = True
        for runtime in self._runtimes.values():
            runtime.cancel()
        self._runtimes.clear()

        tasks = set(self._task_store())
        # Service and WebSocket calls can own a reservation without being a
        # listener task. Finish their cancellation before taking the final snapshot.
        tasks.update(
            task
            for group in self._delivery_store().values()
            for _, task in group.pending.values()
            if task is not None and task is not asyncio.current_task()
        )
        if current_task := asyncio.current_task():
            tasks.discard(current_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._task_store().clear()
        self._delivery_store().clear()
        self._pending_resolution_store().clear()
        self._subscribers.clear()
        if save:
            await self.store.async_save()

    @callback
    def subscribe(self, listener: Any) -> Any:
        self._subscribers.add(listener)

        @callback
        def unsubscribe() -> None:
            self._subscribers.discard(listener)

        return unsubscribe

    def _broadcast(self, event: str, record: NotificationRecord | None, record_id: str) -> None:
        if self._is_shutting_down():
            return
        payload = {
            "event": event,
            "notification_id": record_id,
            "record": record.public_dict(dt_util.now()) if record else None,
            "owner_id": record.owner_id if record else None,
        }
        listeners = set(self._subscribers)
        domain_data = self.hass.data.get(DOMAIN, {})
        listeners.update(domain_data.get("subscribers", ()))
        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                # A stale panel must not interrupt delivery or other subscribers.
                _LOGGER.exception("Failed to notify a Conditional Notifications subscriber")
        async_dispatcher_send(self.hass, SIGNAL_CHANGED)

    def broadcast_reload(self) -> None:
        """Prompt persistent WebSocket subscribers to refresh after manager replacement."""
        self._broadcast("reloaded", None, "")

    @cached_property
    def _lifecycle_events(self) -> LifecycleEvents:
        return LifecycleEvents()

    def _event(
        self, event: str, record: NotificationRecord, trigger: dict[str, Any] | None = None
    ) -> None:
        if self._is_shutting_down():
            return
        if event in EVENTS:
            self.hass.bus.async_fire(
                f"{DOMAIN}_{event}",
                {
                    "notification_id": record.id,
                    "name": record.name,
                    "status": record.status,
                    **self._lifecycle_events.metadata(record.id, trigger),
                },
            )
        self._broadcast(event, record, record.id)

    def _add_history(
        self,
        record: NotificationRecord,
        event: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        if details and not self.options.get("retain_content", True):
            # Trigger attributes and provider errors can contain the message too.
            summary_fields = (
                "phase",
                "occurrence",
                "runtime_reset",
                "rejection_count",
                "first_rejected_at",
                "last_rejected_at",
            )
            details = {key: details[key] for key in summary_fields if key in details}
        self.store.add_history(
            HistoryItem.create(
                record.id, event, summary, runtime_snapshot(details), record.owner_id
            ),
            days=int(self.options["history_retention_days"]),
            maximum=int(self.options["history_max_records"]),
        )

    def _prune_history(self) -> bool:
        return bool(self.store.history) and self.store.prune_history(
            days=int(self.options["history_retention_days"]),
            maximum=int(self.options["history_max_records"]),
        )

    def _validate_templates(self, definition: dict[str, Any]) -> None:
        for field in (
            "title",
            "message",
            "expiry_title",
            "expiry_message",
            "resolved_title",
            "resolved_message",
        ):
            if source := definition.get(field):
                try:
                    Template(source, self.hass).ensure_valid()
                except (TemplateError, TypeError) as err:
                    raise DefinitionError(field, str(err)) from err

    def _lock(self, record_id: str) -> asyncio.Lock:
        return self._locks.setdefault(record_id, asyncio.Lock())

    def can_access(self, record: NotificationRecord, user_id: str | None, is_admin: bool) -> bool:
        return is_admin or record.owner_id is None or record.owner_id == user_id

    def _visible_history(
        self, user_id: str | None, is_admin: bool, notification_id: str | None
    ) -> list[HistoryItem]:
        """Apply ownership before counting, finding cursors or exposing results."""
        return [
            item
            for item in reversed(self.store.history)
            if (not notification_id or item.notification_id == notification_id)
            and (
                is_admin
                or item.owner_id == user_id
                or (
                    item.owner_id is None
                    and (record := self.store.records.get(item.notification_id)) is not None
                    and self.can_access(record, user_id, False)
                )
            )
        ]

    def history_for_user(
        self, user_id: str | None, is_admin: bool, notification_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return the full retained history for existing clients."""
        return [
            item.as_dict() for item in self._visible_history(user_id, is_admin, notification_id)
        ]

    def history_page_for_user(
        self,
        user_id: str,
        is_admin: bool,
        notification_id: str | None,
        *,
        limit: int,
        before: str | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        """Page by stable event ID. A missing cursor resets to the latest page."""
        rows = self._visible_history(user_id, is_admin, notification_id)
        cursor = before or since
        position = (
            next((i for i, row in enumerate(rows) if row.id == cursor), None) if cursor else None
        )
        reset = cursor is not None and (position is None or bool(since and position > limit))
        start = position + 1 if before and position is not None else 0
        stop = position if since and position is not None and not reset else start + limit
        page = rows[start:stop]
        return {
            "items": [item.as_dict() for item in page],
            "total": len(rows),
            "next_cursor": page[-1].id if page and stop < len(rows) else None,
            "reset": reset,
        }

    @staticmethod
    def _definition_is_semantic_change(
        old_definition: dict[str, Any], new_definition: dict[str, Any]
    ) -> bool:
        semantic_fields = {
            "triggers",
            "repeat_policy",
            "max_notifications",
            "available_from",
            "expires_at",
            "active_window",
            "cooldown",
            "debounce",
            "notify_on_expiry",
            "resolve_when",
            "clear_on_resolve",
        }
        return old_definition.get("conditions", []) != new_definition.get("conditions", []) or any(
            old_definition.get(key) != new_definition.get(key) for key in semantic_fields
        )

    @staticmethod
    def _completed_naturally(record: NotificationRecord) -> bool:
        policy = record.definition.get("repeat_policy")
        return record.notification_count > 0 and (
            policy == "once"
            or (
                policy == "limited"
                and record.notification_count >= int(record.definition.get("max_notifications", 0))
            )
        )

    def _cycle_finished(self, record: NotificationRecord) -> bool:
        """The last slot can still need its resolution listener."""
        return not record.active_occurrence and self._completed_naturally(record)

    def _reconcile_progress(self, record: NotificationRecord) -> None:
        """Preserve terminal cycles and an outstanding resolution across toggles."""
        if self._cycle_finished(record):
            record.enabled = record.paused = False
            if record.status not in {"resolved", "expired", "error"}:
                record.status = "disabled"
        elif record.enabled and not record.paused and record.active_occurrence:
            record.status = "active"

    @staticmethod
    def _reset_runtime_state(record: NotificationRecord) -> None:
        record.notification_count = 0
        record.qualifying_match_seen = False
        record.last_accepted_at = None
        record.last_trigger_at = None
        record.duration_matches = {}
        record.last_trigger = None
        record.last_ignored_reason = None
        record.last_delivery = []
        record.active_occurrence = False
        record.handled_expiry = None

    def list_records(
        self, user_id: str | None, is_admin: bool, query: str | None = None
    ) -> list[dict[str, Any]]:
        records = [r for r in self.store.records.values() if self.can_access(r, user_id, is_admin)]
        if query:
            term = query.casefold()
            records = [
                r
                for r in records
                if term in r.name.casefold()
                or term in (r.description or "").casefold()
                or term in (r.semantic_key or "").casefold()
                or any(
                    term in str(t.get("entity_id", "")).casefold()
                    for t in r.definition.get("triggers", [])
                )
            ]
        return [
            record.public_dict(dt_util.now())
            for record in sorted(records, key=lambda r: r.updated_at, reverse=True)
        ]

    def resolve(
        self,
        reference: str,
        user_id: str | None,
        is_admin: bool,
        *,
        entity_hint: str | None = None,
    ) -> NotificationRecord:
        available = [
            r for r in self.store.records.values() if self.can_access(r, user_id, is_admin)
        ]
        exact = [r for r in available if r.id == reference]
        if not exact:
            exact = [r for r in available if r.semantic_key and r.semantic_key == reference]
        if not exact:
            exact = [r for r in available if r.name.casefold() == reference.casefold()]
        if len(exact) > 1 and entity_hint:
            # A hint may disambiguate exact candidates, never substitute a
            # different notification for a misspelled or stale reference.
            narrowed = [
                r
                for r in exact
                if any(t.get("entity_id") == entity_hint for t in r.definition.get("triggers", []))
            ]
            if narrowed:
                exact = narrowed
        if not exact:
            raise NotFound(f"No conditional notification matches '{reference}'")
        if len(exact) > 1:
            raise AmbiguousReference(
                [{"id": r.id, "name": r.name, "status": r.status} for r in exact]
            )
        return exact[0]

    async def _async_validate_definition_for_owner(
        self, definition: dict[str, Any], owner_id: str | None
    ) -> dict[str, Any]:
        normalized = validate_definition(definition)
        self._validate_templates(normalized)
        return normalized

    async def _async_prepare_runtime(
        self, candidate: NotificationRecord, *, allow_current: bool = False
    ) -> RuntimeSubscriptions | None:
        """Optionally build observers without exposing an uncommitted revision."""
        return None

    def _retarget_runtime(self, runtime: RuntimeSubscriptions, revision: int) -> None:
        runtime.revision = revision

    async def _async_replace_record(
        self, record: NotificationRecord, candidate: NotificationRecord
    ) -> RuntimeSubscriptions | None:
        """Publish the new revision only after all fallible attachments succeed."""
        candidate.updated_at = utc_iso()
        candidate.revision = record.revision + 1
        self._reconcile_progress(candidate)
        runtime = await self._async_prepare_runtime(candidate)
        if runtime is not None and candidate.status == "retrying":
            candidate.status = "active" if candidate.active_occurrence else "watching"
        # Keep the live object's identity, and the candidate definitions used as
        # keys by native condition checkers. No suspension during the handover.
        for field in fields(record):
            setattr(record, field.name, getattr(candidate, field.name))
        if old := self._runtimes.pop(record.id, None):
            old.cancel()
        if runtime is not None:
            self._runtimes[record.id] = runtime
        return runtime

    async def _async_save_published(self) -> asyncio.CancelledError | StorageUnconfirmed | None:
        """Report cancellation or a failed write after finishing a live change.

        Once the live record has changed, HA may already have written it. The
        caller still needs to leave the mutation lock, install the timers or
        complete deletion, and notify subscribers before propagating cancellation.
        """
        saved, cancelled = await self._async_save_transition()
        if cancelled is not None or saved:
            return cancelled
        return StorageUnconfirmed(
            "Change applied in memory, but storage did not confirm the save. "
            "Check Home Assistant Repairs before restarting. Do not repeat the action."
        )

    async def _async_save_transition(
        self, *, resolution: NotificationRecord | None = None
    ) -> tuple[bool, asyncio.CancelledError | None]:
        """Defer cancellation for local cleanup, never for a new provider send."""
        try:
            saved = await self.store.async_save() is not False
        except asyncio.CancelledError as err:
            if self._is_shutting_down():
                raise
            return False, err
        finally:
            # The accepted resolution owns this notification until the lock
            # is released. Expiry during the write may suppress its message,
            # but must not leave the original alert behind.
            if resolution is not None and resolution.definition.get("clear_on_resolve", True):
                async_clear(self.hass, resolution.id)
        if not saved and resolution is not None and resolution.definition.get("resolved_message"):
            self._add_history(
                resolution,
                "delivery_failed",
                "Resolution message skipped because the change could not be saved",
                {"phase": "resolution"},
            )
        return saved, None

    def _change_result(
        self,
        event: str,
        record: NotificationRecord,
        deferred_error: asyncio.CancelledError | StorageUnconfirmed | None,
    ) -> dict[str, Any]:
        # Window setup can await a provider outside the mutation lock. A
        # concurrent deletion must remain the last event for that watch.
        if self.store.records.get(record.id) is record:
            self._event(event, record)
        if deferred_error is not None:
            raise deferred_error
        return record.public_dict(dt_util.now())

    async def _async_finish_change(
        self,
        record: NotificationRecord,
        runtime: RuntimeSubscriptions | None,
        *,
        allow_current: bool = False,
    ) -> None:
        """Evaluate windows and current states outside the record's mutation lock."""
        if runtime is None:
            if allow_current:
                await self.async_rebuild(record, allow_current=True)
            else:
                await self.async_rebuild(record)
            return
        if self._runtimes.get(record.id) is not runtime or runtime.cancelled:
            return
        if not await self._async_setup_window(record, runtime):
            return
        if record.definition.get("resolve_when"):
            await self._async_resolve_if_current(record)
        if (
            allow_current
            and self._runtimes.get(record.id) is runtime
            and record.definition.get("match_current_state")
        ):
            await self._async_match_current(record)

    @staticmethod
    def _check_new_deadline(definition: dict[str, Any]) -> None:
        deadline = parse_datetime(definition.get("expires_at"))
        if deadline is not None and deadline <= dt_util.now():
            raise DefinitionError("expires_at", "choose a future deadline or remove expiry")

    async def async_create(
        self, definition: dict[str, Any], owner_id: str | None
    ) -> dict[str, Any]:
        normalized = await self._async_validate_definition_for_owner(definition, owner_id)
        validate_service_targets(normalized)
        self._check_new_deadline(normalized)
        record = NotificationRecord.create(normalized, owner_id)
        record.enabled = bool(normalized.pop("enabled", True))
        if not record.enabled:
            record.status = "disabled"
        runtime = await self._async_prepare_runtime(record, allow_current=True)
        if runtime is not None:
            self._runtimes[record.id] = runtime
        self.store.records[record.id] = record
        self._add_history(record, "created", "Conditional notification created")
        deferred_error = await self._async_save_published()
        try:
            await self._async_finish_change(record, runtime, allow_current=True)
        except Exception:
            if runtime := self._runtimes.pop(record.id, None):
                runtime.cancel()
            self.store.records.pop(record.id, None)
            self.store.history = [
                item
                for item in self.store.history
                if not (item.notification_id == record.id and item.event == "created")
            ]
            await self.store.async_save()
            raise
        return self._change_result("created", record, deferred_error)

    async def async_update(
        self,
        record: NotificationRecord,
        changes: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        async with self._lock(record.id):
            self._require_current_record(record)
            self._require_expected_revision(record, expected_revision)
            self._ensure_not_delivering(record.id)
            merged = deepcopy(record.definition)
            # Omission remains a patch. Explicit null clears optional values,
            # including optional message templates that otherwise require strings.
            removable = {
                "description",
                "semantic_key",
                "cooldown",
                "debounce",
                "expires_at",
                "available_from",
                "active_window",
                "resolve_when",
                "expiry_message",
                "expiry_title",
                "resolved_message",
                "resolved_title",
                "match_current_state",
                "clear_on_resolve",
                "match_window",
                "max_notifications",
            }
            for key, value in changes.items():
                if key in removable and value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            merged["name"] = changes.get("name", record.name)
            normalized = await self._async_validate_definition_for_owner(merged, record.owner_id)
            validate_service_targets(normalized, record.definition)
            if parse_datetime(normalized.get("expires_at")) != parse_datetime(
                record.definition.get("expires_at")
            ):
                self._check_new_deadline(normalized)
            requested_enabled = bool(normalized.pop("enabled", record.enabled))
            semantic_change = self._definition_is_semantic_change(record.definition, normalized)
            naturally_completed = self._completed_naturally(record)
            previous_status = record.status
            abandoned_active_occurrence = semantic_change and record.active_occurrence
            candidate = replace(
                record,
                definition=normalized,
                name=normalized["name"],
                semantic_key=normalized.get("semantic_key"),
                description=normalized.get("description"),
            )
            change_enabled = "enabled" in changes and (
                semantic_change
                or (requested_enabled != record.enabled and not self._cycle_finished(record))
            )
            if change_enabled:
                candidate.enabled = requested_enabled
            elif semantic_change and (
                naturally_completed or previous_status in {"expired", "error"}
            ):
                candidate.enabled = True
            if semantic_change:
                self._reset_runtime_state(candidate)
            if semantic_change or change_enabled:
                candidate.status = (
                    "paused"
                    if candidate.paused
                    else ("watching" if candidate.enabled else "disabled")
                )
            if record.handled_expiry and parse_datetime(record.handled_expiry) == parse_datetime(
                normalized.get("expires_at")
            ):
                # Changing another field cannot replay an already consumed deadline.
                candidate.handled_expiry = record.handled_expiry
                candidate.status = "expired"
                candidate.enabled = False
                candidate.paused = False
            # Keep HA's running duration callbacks on a presentation-only edit.
            # Their observer definitions and compiled checkers must keep identity.
            live = self._runtimes.get(record.id)
            reuse = (
                live is not None
                and (getattr(live, "ready", False) or getattr(live, "awaiting_attachment", False))
                and not live.cancelled
                and not semantic_change
                and candidate.enabled == record.enabled
                and candidate.status == record.status
                and candidate.definition.get("match_current_state")
                == record.definition.get("match_current_state")
            )
            runtime: RuntimeSubscriptions | None
            if reuse and live is not None:
                for key in ("triggers", "conditions", "resolve_when"):
                    if key in record.definition:
                        normalized[key] = record.definition[key]
                record.definition = normalized
                record.name, record.description = candidate.name, candidate.description
                record.semantic_key = candidate.semantic_key
                record.updated_at = utc_iso()
                record.revision += 1
                self._retarget_runtime(live, record.revision)
                runtime = live
            else:
                runtime = await self._async_replace_record(record, candidate)
            self._add_history(
                record,
                "updated",
                "Definition updated; runtime progress reset"
                if semantic_change
                else "Definition updated",
                {"runtime_reset": semantic_change},
            )
            deferred_error = await self._async_save_published()
        if abandoned_active_occurrence:
            async_clear(self.hass, record.id)
        if not reuse:
            await self._async_finish_change(record, runtime)
        return self._change_result("updated", record, deferred_error)

    async def async_duplicate(
        self, record: NotificationRecord, owner_id: str | None, name: str | None = None
    ) -> dict[str, Any]:
        async with self._lock(record.id):
            self._require_current_record(record)
            definition = deepcopy(record.definition)
            definition["name"] = name or f"{record.name} copy"
            definition.pop("semantic_key", None)
        return await self.async_create(definition, owner_id)

    async def async_delete(self, record: NotificationRecord) -> dict[str, Any]:
        delivery_tasks: list[asyncio.Task[Any]] = []
        async with self._lock(record.id):
            self._require_current_record(record)
            if runtime := self._runtimes.pop(record.id, None):
                runtime.cancel()
            self.store.records.pop(record.id, None)
            delivery_tasks = self._clear_delivery_state(record.id)
            self._add_history(record, "deleted", "Conditional notification deleted")
            deferred_error = await self._async_save_published()
        for task in delivery_tasks:
            task.cancel()
        async_clear(self.hass, record.id)
        self.hass.bus.async_fire(
            f"{DOMAIN}_deleted", {"notification_id": record.id, "name": record.name}
        )
        self._broadcast("deleted", record, record.id)
        if deferred_error is not None:
            raise deferred_error
        return {"id": record.id, "deleted": True}

    def _already_watching(self, record: NotificationRecord) -> bool:
        """A repeated activation must not tear down running timers or partial matches."""
        runtime = self._runtimes.get(record.id)
        return bool(
            record.enabled
            and not record.paused
            and runtime
            and runtime.ready
            and not runtime.cancelled
        )

    async def async_set_paused(self, record: NotificationRecord, paused: bool) -> dict[str, Any]:
        async with self._lock(record.id):
            self._require_current_record(record)
            self._ensure_not_delivering(record.id)
            if record.status == "expired" or self._cycle_finished(record):
                return record.public_dict(dt_util.now())
            if not paused and self._already_watching(record):
                return record.public_dict(dt_util.now())
            candidate = replace(record, paused=paused)
            candidate.status = (
                "paused" if paused else ("watching" if candidate.enabled else "disabled")
            )
            runtime = await self._async_replace_record(record, candidate)
            event = "paused" if paused else "resumed"
            self._add_history(record, event, f"Conditional notification {event}")
            deferred_error = await self._async_save_published()
        await self._async_finish_change(record, runtime)
        return self._change_result(event, record, deferred_error)

    async def async_set_enabled(self, record: NotificationRecord, enabled: bool) -> dict[str, Any]:
        async with self._lock(record.id):
            self._require_current_record(record)
            self._ensure_not_delivering(record.id)
            if record.status == "expired" or self._cycle_finished(record):
                return record.public_dict(dt_util.now())
            if enabled and self._already_watching(record):
                return record.public_dict(dt_util.now())
            candidate = replace(record, enabled=enabled)
            if enabled and record.status == "error":
                candidate.last_ignored_reason = None
            candidate.status = (
                "paused" if candidate.paused else ("watching" if enabled else "disabled")
            )
            runtime = await self._async_replace_record(record, candidate)
            self._add_history(record, "updated", "Enabled" if enabled else "Disabled")
            deferred_error = await self._async_save_published()
        await self._async_finish_change(record, runtime)
        return self._change_result("updated", record, deferred_error)

    def _seed_current_duration(
        self,
        runtime: RuntimeSubscriptions,
        definition: dict[str, Any],
        index: int,
        accepted: Any,
    ) -> None:
        """Begin a fresh proof period for a currently true duration trigger."""
        seconds = duration_seconds(definition.get("for"))
        if not seconds or definition["type"] not in {"state", "numeric_state"}:
            return

        kind = definition["type"]
        entity_id = definition["entity_id"]
        attribute = definition.get("attribute")
        state = self.hass.states.get(entity_id)
        if state is None:
            return

        if kind == "state":
            if "to" not in definition:
                return
            value = state_value(state, attribute)
            if value is None or is_unknown_state(value) or value != definition["to"]:
                return
            context = {
                "type": "state",
                "trigger_index": index,
                "entity_id": entity_id,
                "friendly_name": state.attributes.get("friendly_name", entity_id),
                "from_state": None,
                "to_state": value,
                "attribute": attribute,
                "matched_current_state": True,
            }

            def still_matches(current: Any) -> bool:
                current_value = state_value(current, attribute)
                return (
                    current_value is not None
                    and not is_unknown_state(current_value)
                    and current_value == definition["to"]
                )

        else:
            value = numeric_value(state, attribute)
            if not numeric_matches(value, definition):
                return
            context = {
                "type": "numeric_state",
                "trigger_index": index,
                "entity_id": entity_id,
                "friendly_name": state.attributes.get("friendly_name", entity_id),
                "previous_value": None,
                "value": value,
                "above": definition.get("above"),
                "below": definition.get("below"),
                "attribute": attribute,
                "matched_current_state": True,
            }

            def still_matches(current: Any) -> bool:
                return numeric_matches(numeric_value(current, attribute), definition)

        runtime.guard_duration(index, entity_id, still_matches)

        def duration_done() -> None:
            current = self.hass.states.get(entity_id)
            if not still_matches(current):
                return
            current_context = deepcopy(context)
            current_context["timestamp"] = dt_util.now().isoformat()
            accepted(current_context)

        runtime.schedule_duration(index, seconds, duration_done)

    async def _async_setup_window(
        self, record: NotificationRecord, runtime: RuntimeSubscriptions
    ) -> bool:
        """Arm timers on the HA event loop and report whether to attach triggers."""

        def is_current() -> bool:
            return (
                not runtime.cancelled
                and self._runtimes.get(record.id) is runtime
                and self.store.records.get(record.id) is record
                and record.revision == runtime.revision
            )

        now = dt_util.now()
        expires = parse_datetime(record.definition.get("expires_at"))
        if record.expiry_handled():
            record.enabled = record.paused = record.active_occurrence = False
            record.status = "expired"
            self._runtimes.pop(record.id, None)
            runtime.cancel()
            return False
        if expires:
            delay = (expires - now).total_seconds()
            if delay <= 0:
                await self._async_expire(record.id, runtime.revision)
                return False

            @callback
            def expire(_: datetime) -> None:
                if is_current():
                    self._schedule_task(self._async_expire(record.id, runtime.revision))

            runtime.add(async_call_later(self.hass, delay, expire))

        if (
            not record.enabled
            or record.paused
            or record.status in {"expired", "disabled", "resolved", "error"}
        ):
            return False

        available = parse_datetime(record.definition.get("available_from"))
        if available and available > now:
            record.status = "watching"

            @callback
            def start_watching(_: datetime) -> None:
                if is_current():
                    self._schedule_task(self._async_start_watching(record, runtime))

            runtime.add(
                async_call_later(self.hass, (available - now).total_seconds(), start_watching)
            )
            return False
        return True

    async def _async_start_watching(
        self,
        record: NotificationRecord,
        runtime: RuntimeSubscriptions,
        *,
        allow_current: bool = True,
        restore: bool = False,
    ) -> None:
        """A scheduled start has no caller to report an attachment error to."""
        if self._runtimes.get(record.id) is not runtime or runtime.cancelled:
            return
        try:
            await self.async_rebuild(
                record, allow_current=allow_current, prove_current_durations=restore
            )
        except Exception:
            _LOGGER.exception("Cannot start scheduled notification %s", record.id)
            async with self._lock(record.id):
                if (
                    self._is_shutting_down()
                    or self.store.records.get(record.id) is not record
                    or record.revision != runtime.revision
                ):
                    return
                if failed := self._runtimes.pop(record.id, None):
                    failed.cancel()
                record.enabled = False
                record.status = "error"
                record.updated_at = utc_iso()
                record.last_ignored_reason = (
                    "Scheduled start failed. Check the triggers and owner permissions."
                )
                self._add_history(record, "error", record.last_ignored_reason)
                await self.store.async_save()
            self._broadcast("error", record, record.id)
        else:
            if self._revision_live(record, runtime.revision):
                self._broadcast("updated", record, record.id)

    async def async_rebuild(
        self,
        record: NotificationRecord,
        *,
        allow_current: bool = False,
        prove_current_durations: bool = False,
    ) -> None:
        if self._is_shutting_down():
            return
        current_record = self.store.records.get(record.id)
        if current_record is not record or current_record.revision != record.revision:
            return
        if old := self._runtimes.pop(record.id, None):
            old.cancel()
        runtime = RuntimeSubscriptions(self.hass, record.id, record.revision)
        self._runtimes[record.id] = runtime
        if not await self._async_setup_window(record, runtime):
            return
        for index, definition in enumerate(record.definition["triggers"]):

            def accepted(
                context: dict[str, Any],
                record_id: str = record.id,
                revision: int = record.revision,
            ) -> None:
                self._schedule_task(self._async_trigger(record_id, revision, context))

            attach_trigger(runtime, definition, index, accepted)
            if prove_current_durations or (
                allow_current
                and record.definition.get("match_current_state")
                and definition["type"] == "state"
            ):
                self._seed_current_duration(runtime, definition, index, accepted)
        if resolve_definition := record.definition.get("resolve_when"):

            def resolved(
                context: dict[str, Any],
                record_id: str = record.id,
                revision: int = record.revision,
            ) -> None:
                self._schedule_task(self._async_resolve(record_id, revision, context))

            attach_trigger(
                runtime,
                resolve_definition,
                len(record.definition["triggers"]),
                resolved,
            )
            await self._async_resolve_if_current(record)
        if allow_current and record.definition.get("match_current_state"):
            await self._async_match_current(record)

    def _resolution_projection(self, record: NotificationRecord) -> dict[str, Any] | None:
        """Return the state predicate we can safely recheck for a resolution."""
        return record.definition.get("resolve_when")

    def _current_resolution_context(self, record: NotificationRecord) -> dict[str, Any] | None:
        """Describe a currently satisfied transition-like resolution conservatively."""
        definition = self._resolution_projection(record)
        if not definition or not record.active_occurrence:
            return None
        if definition.get("type") not in {"state", "numeric_state", "zone"}:
            return None
        return self._resolution_context_for_state(
            record, definition, self.hass.states.get(definition.get("entity_id"))
        )

    def _resolution_context_for_state(
        self, record: NotificationRecord, definition: dict[str, Any], current: Any
    ) -> dict[str, Any] | None:
        """Evaluate the supplied snapshot, including intermediate queued states."""
        kind = definition.get("type")
        if kind not in {"state", "numeric_state", "zone"}:
            return None
        entity_id = definition["entity_id"]
        if not record.active_occurrence or current is None or is_unknown_state(current.state):
            return None
        matched = False
        actual: Any = None
        if kind == "state":
            if "to" not in definition:
                return None
            actual = state_value(current, definition.get("attribute"))
            matched = (
                actual is not None and not is_unknown_state(actual) and actual == definition["to"]
            )
        elif kind == "numeric_state":
            actual = numeric_value(current, definition.get("attribute"))
            matched = numeric_matches(actual, definition)
        else:
            zone = self.hass.states.get(definition["zone_entity_id"])
            if zone is None:
                return None
            try:
                inside = zone_matches(
                    self.hass,
                    definition["zone_entity_id"],
                    current,
                )
            except ConditionError:
                return None
            matched = inside if definition["event"] == "enter" else not inside
            actual = current.state
        if not matched:
            return None
        context = {
            "type": kind,
            "trigger_index": len(record.definition["triggers"]),
            "entity_id": entity_id,
            "friendly_name": current.attributes.get("friendly_name", entity_id),
            "current_value": actual,
            "matched_current_resolution": True,
            "timestamp": dt_util.now().isoformat(),
        }
        if kind == "state":
            context.update(from_state=None, to_state=actual, attribute=definition.get("attribute"))
        elif kind == "numeric_state":
            context.update(
                previous_value=None,
                value=actual,
                above=definition.get("above"),
                below=definition.get("below"),
                attribute=definition.get("attribute"),
            )
        else:
            context.update(
                zone_entity_id=definition["zone_entity_id"],
                zone=zone.attributes.get("friendly_name", definition["zone_entity_id"]),
                event=definition["event"],
            )
        return context

    async def _async_resolve_if_current(
        self, record: NotificationRecord, *, allow_delivery: bool = True
    ) -> None:
        if context := self._current_resolution_context(record):
            await self._async_resolve(
                record.id, record.revision, context, allow_delivery=allow_delivery
            )

    async def _async_match_current(self, record: NotificationRecord) -> None:
        for index, definition in enumerate(record.definition["triggers"]):
            if definition["type"] != "state" or "to" not in definition or definition.get("for"):
                continue
            state = self.hass.states.get(definition["entity_id"])
            value = state_value(state, definition.get("attribute"))
            if (
                state
                and value is not None
                and not is_unknown_state(value)
                and value == definition["to"]
            ):
                await self._async_trigger(
                    record.id,
                    record.revision,
                    {
                        "type": "state",
                        "trigger_index": index,
                        "entity_id": definition["entity_id"],
                        "friendly_name": state.attributes.get(
                            "friendly_name", definition["entity_id"]
                        ),
                        "from_state": None,
                        "to_state": value,
                        "attribute": definition.get("attribute"),
                        "timestamp": dt_util.now().isoformat(),
                        "matched_current_state": True,
                    },
                )
                return

    def _record_condition_rejection(
        self, record: NotificationRecord, results: Any, now: datetime
    ) -> None:
        """Replace the latest consecutive rejection so the cursor and sample stay fresh."""
        count = 1
        first = now.isoformat()
        history = self.store.history
        for index in range(len(history) - 1, -1, -1):
            entry = history[index]
            if entry.notification_id != record.id:
                continue
            if (
                entry.owner_id == record.owner_id
                and entry.event == "ignored"
                and record.last_ignored_reason == "A condition did not pass"
                and type(entry.details.get("rejection_count")) is int
                and isinstance(entry.details.get("first_rejected_at"), str)
            ):
                first = entry.details["first_rejected_at"]
                count += entry.details["rejection_count"]
                history.pop(index)
            break
        summary = "Trigger ignored because a condition did not pass"
        self._add_history(
            record,
            "ignored",
            summary if count == 1 else f"{summary} ({count} times)",
            {
                "conditions": results,
                "rejection_count": count,
                "first_rejected_at": first,
                "last_rejected_at": now.isoformat(),
            },
        )

    async def _async_persist_ignored(self, record: NotificationRecord, reason: str) -> None:
        record.last_ignored_reason = reason
        await self.store.async_save()
        self._broadcast("ignored", record, record.id)

    def _release_reservations(
        self, key: tuple[str, int], group: DeliveryReservations
    ) -> dict[str, Any] | None:
        if group.pending or self._delivery_store().get(key) is not group:
            return None
        self._delivery_store().pop(key)
        return self._pending_resolution_store().pop(key, None)

    async def _async_trigger(self, record_id: str, revision: int, trigger: dict[str, Any]) -> None:
        record = self.store.records.get(record_id)
        if record is None or not self._revision_live(record, revision):
            return
        observer = self._runtimes.get(record_id) if trigger.get("type") != "manual" else None
        group: DeliveryReservations | None = None
        sequence = 0
        delivered = False
        interrupted = False
        results: list[dict[str, Any]] | None = None
        pending_resolution: dict[str, Any] | None = None
        try:
            async with self._lock(record_id):
                revision = self._observer_revision(record_id, revision, observer)
                if not self._revision_live(record, revision) or not record.enabled or record.paused:
                    return
                delivery_key = (record_id, revision)
                now = dt_util.now()
                if not record.is_temporally_active(now) or record.status in {
                    "expired",
                    "disabled",
                    "resolved",
                }:
                    await self._async_persist_ignored(record, "Outside the active period")
                    return
                if record.active_occurrence:
                    await self._async_persist_ignored(
                        record, "Waiting for the active occurrence to resolve"
                    )
                    return
                if self._completed_naturally(record):
                    return
                if not self._lifecycle_events.accept(record_id, trigger):
                    return
                debounce = duration_seconds(record.definition.get("debounce"))
                last_trigger_at = parse_datetime(record.last_trigger_at)
                if (
                    debounce
                    and last_trigger_at
                    and now - last_trigger_at < timedelta(seconds=debounce)
                ):
                    await self._async_persist_ignored(record, "Ignored by debounce")
                    return
                record.last_trigger = runtime_snapshot(trigger)
                cooldown = duration_seconds(record.definition.get("cooldown"))
                last_accepted_at = parse_datetime(record.last_accepted_at)
                if (
                    cooldown
                    and last_accepted_at
                    and now - last_accepted_at < timedelta(seconds=cooldown)
                ):
                    await self._async_persist_ignored(record, "Cooldown is still active")
                    return
                conditions_passed, condition_results = async_evaluate_conditions(
                    self.hass, record.definition.get("conditions", []), now
                )
                if not conditions_passed:
                    self._record_condition_rejection(record, condition_results, now)
                    await self._async_persist_ignored(record, "A condition did not pass")
                    return
                record.last_trigger_at = now.isoformat()
                group = self._delivery_store().setdefault(
                    delivery_key, DeliveryReservations(record.last_accepted_at)
                )
                sequence = group.reserve(
                    record, now.isoformat(), group.duration_proofs(record, trigger, now)
                )
                record.qualifying_match_seen = True
                record.last_ignored_reason = None
                runtime = self._runtimes.get(record.id)
                record.active_occurrence = bool(record.definition.get("resolve_when")) and (
                    runtime is None or runtime.resolution_enabled
                )
                record.status = "active" if record.active_occurrence else "triggered"
                policy = record.definition["repeat_policy"]
                completed = policy == "once" or (policy == "limited" and record.remaining() == 0)
                if completed and not record.active_occurrence:
                    record.enabled = False
                    record.status = "disabled"
                occurrence = record.notification_count
                self._add_history(
                    record,
                    "matched",
                    f"Qualifying occurrence {occurrence}",
                    {"trigger": trigger, "conditions": condition_results, "occurrence": occurrence},
                )
                # Reserve the occurrence durably before provider side effects. A total
                # delivery/template failure rolls the count and completion state back.
                if await self.store.async_save() is False:
                    summary = "Notification skipped because the occurrence could not be saved"
                    results = [{"channel": "storage", "success": False, "error": summary}]
                    group.settle(record, sequence, keep=False, results=results)
                    self._release_reservations(delivery_key, group)
                    self._add_history(
                        record, "delivery_failed", summary, {"occurrence": occurrence}
                    )
                    # Replace any queued snapshot that included the failed reservation.
                    _, cancelled = await self._async_save_transition()
                    self._broadcast("delivery_failed", record, record_id)
                    if cancelled is not None:
                        raise cancelled
                    return
            try:
                title = await async_render(self.hass, record.definition["title"], trigger, record)
                message = await async_render(
                    self.hass, record.definition["message"], trigger, record
                )
                if not await self._async_authorize_occurrence(record, revision):
                    return
                if self._deadline_reached(record):
                    return
                # If an unexpected provider exception escapes, dispatch is uncertain.
                interrupted = True
                results = await async_deliver(
                    self.hass,
                    record,
                    title,
                    message,
                    self.options["delivery"],
                    is_current=lambda: self._revision_live(record, revision)
                    and not self._deadline_reached(record),
                )
                delivered = any(r["success"] for r in results)
                interrupted = any(r.get("uncertain") for r in results)
                if delivered:
                    event = "notification_sent"
                    summary = (
                        "Notification delivery completed"
                        if all(r["success"] for r in results)
                        else "Some delivery channels did not confirm delivery"
                    )
                elif interrupted:
                    event = "delivery_interrupted"
                    summary = "Delivery timed out. The reserved occurrence was retained."
                else:
                    event = "delivery_failed"
                    summary = "All delivery channels failed"
                details = {
                    "trigger": trigger,
                    "title": title,
                    "message": message,
                    "delivery": results,
                    "occurrence": occurrence,
                }
            except (TemplateError, TypeError, ValueError) as err:
                results = [{"channel": "template", "success": False, "error": str(err)[:300]}]
                delivered = False
                interrupted = False
                event = "template_error"
                summary = "Notification template could not be rendered"
                details = {
                    "trigger": trigger,
                    "error": str(err)[:300],
                    "occurrence": occurrence,
                }
            async with self._lock(record_id):
                if self.store.records.get(record_id) is not record or record.revision != revision:
                    return
                group.settle(record, sequence, keep=delivered or interrupted, results=results)
                pending_resolution = self._release_reservations(delivery_key, group)
                self._add_history(record, event, summary, details)
                resolution = self._apply_pending_resolution(record, pending_resolution)
                saved, cancelled = await self._async_save_transition(
                    resolution=record if resolution is not None else None
                )
            await self._async_finish_delivery(
                record, revision, trigger, event, resolution, allow_delivery=saved
            )
            if cancelled is not None:
                raise cancelled
        except asyncio.CancelledError as err:
            interrupted = isinstance(err, DeliveryInterrupted) or any(
                r.get("uncertain") for r in results or []
            )
            raise
        finally:
            if group is not None and sequence in group.pending:
                # A second cancellation while waiting for the lock must not
                # abandon an unsettled slot or erase its pending resolution.
                cleanup = self.hass.async_create_task(
                    self._async_finish_interrupted(
                        record,
                        delivery_key,
                        group,
                        sequence,
                        delivered,
                        interrupted,
                        results,
                        trigger,
                    ),
                    eager_start=True,
                )
                await async_drain_on_cancel(cleanup)

    async def _async_finish_delivery(
        self,
        record: NotificationRecord,
        revision: int,
        trigger: dict[str, Any],
        event: str,
        resolution: dict[str, Any] | None,
        *,
        allow_delivery: bool,
    ) -> None:
        """Publish the outcome before the resolution, even when both were saved together."""
        if not self._revision_live(record, revision):
            return
        if record.status != "expired" and self._deadline_reached(record):
            await self._async_expire(record.id, revision)
            return
        occurrence = record.notification_count
        if event == "notification_sent" and record.status != "expired":
            self._event("triggered", record, trigger)
        else:
            self._broadcast(event, record, record.id)

        # A listener can start another action immediately on the HA event loop.
        if not self._revision_live(record, revision) or record.notification_count != occurrence:
            return
        if resolution is not None:
            await self._async_finish_resolution(record, revision, resolution, allow_delivery)
        elif record.active_occurrence:
            await self._async_resolve_if_current(record, allow_delivery=allow_delivery)
        elif (
            not record.enabled
            and record.status == "disabled"
            and (record.id, revision) not in self._delivery_store()
        ):
            # Rebuilding an unchanged watch would cancel independent duration
            # timers and partial matches already collected for the next cycle.
            await self.async_rebuild(record)

    async def _async_finish_interrupted(
        self,
        record: NotificationRecord,
        key: tuple[str, int],
        group: DeliveryReservations,
        sequence: int,
        delivered: bool,
        interrupted: bool,
        results: list[dict[str, Any]] | None,
        trigger: dict[str, Any],
    ) -> None:
        """Settle a cancellation or a permission stop without reviving the watch."""
        async with self._lock(record.id):
            if (
                self.store.records.get(record.id) is not record
                or self._delivery_store().get(key) is not group
            ):
                return
            stopped = record.revision != key[1]
            if stopped and record.status != "error":
                group.pending.pop(sequence, None)
                self._release_reservations(key, group)
                return
            group.settle(
                record,
                sequence,
                keep=delivered or interrupted,
                results=None if stopped else results,
            )
            pending_resolution = self._release_reservations(key, group)
            if interrupted:
                event = "delivery_interrupted"
                summary = (
                    "Delivery interrupted after dispatch. The reserved occurrence was retained."
                )
            elif delivered:
                event = "notification_sent"
                summary = "Notification delivery completed"
            else:
                event = "delivery_interrupted"
                summary = "Delivery did not complete. The reserved occurrence was released."
            self._add_history(record, event, summary)
            resolution = (
                None if stopped else self._apply_pending_resolution(record, pending_resolution)
            )
            _, cancelled = await self._async_save_transition(
                resolution=record if resolution is not None else None
            )
            if stopped:
                self._broadcast("error", record, record.id)
        if not stopped:
            await self._async_finish_delivery(
                record, key[1], trigger, event, resolution, allow_delivery=False
            )
        if cancelled is not None:
            raise cancelled

    def _apply_pending_resolution(
        self, record: NotificationRecord, pending: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        # The listener already checked owner access when queueing this transition.
        # Save it with the delivery outcome so cancellation or unload cannot lose
        # a one-time event between writes. Sending still requires a fresh check.
        if (
            pending is not None
            and record.active_occurrence
            and self._can_apply_pending_resolution(record, pending)
            and self._record_resolution(record, pending)
        ):
            return pending
        return None

    def _record_resolution(self, record: NotificationRecord, trigger: dict[str, Any]) -> bool:
        """Apply one accepted resolution under the watch lock."""
        if self._deadline_reached(record) or not self._lifecycle_events.accept(record.id, trigger):
            return False
        record.active_occurrence = False
        policy = record.definition["repeat_policy"]
        complete = policy == "once" or (policy == "limited" and record.remaining() == 0)
        record.enabled = not complete
        record.status = "resolved" if complete else "watching"
        self._add_history(record, "resolved", "Active occurrence resolved", {"trigger": trigger})
        return True

    def _can_apply_pending_resolution(
        self, record: NotificationRecord, trigger: dict[str, Any]
    ) -> bool:
        """Retain a real transition and its variables while its proof is still valid."""
        definition = self._resolution_projection(record)
        if (
            definition is None
            or definition.get("type") in {"event", "named"}
            or (definition.get("type") == "state" and "to" not in definition)
        ):
            return True
        when = parse_datetime(trigger.get("timestamp"))
        state = self.hass.states.get(definition["entity_id"])
        # If it changed while a provider was busy, evaluate the new state
        # from scratch, including any required continuous duration.
        return (
            when is not None
            and state is not None
            and state.last_updated <= when
            and self._resolution_context_for_state(record, definition, state) is not None
        )

    async def _async_resolve(
        self, record_id: str, revision: int, trigger: dict[str, Any], *, allow_delivery: bool = True
    ) -> None:
        record = self.store.records.get(record_id)
        if (
            record is None
            or not record.active_occurrence
            or not self._revision_live(record, revision)
        ):
            return
        # A failed attempt can release its slot while the owner lookup waits.
        # Even the count and timestamp can be identical on the next attempt.
        inflight = (record_id, revision)
        reservation = self._delivery_store().get(inflight)
        occurrence = record.notification_count
        observer = self._runtimes.get(record_id)
        authorized = await self._async_authorize_callback(record, revision, observer)
        if authorized is None:
            return
        async with self._lock(record_id):
            revision = self._observer_revision(record_id, authorized, observer)
            inflight = (record_id, revision)
            if (
                not self._revision_live(record, revision)
                or not record.active_occurrence
                or record.notification_count != occurrence
                or (reservation is not None and reservation.rolled_back)
            ):
                return
            if inflight in self._delivery_store():
                self._pending_resolution_store()[inflight] = deepcopy(trigger)
                return
            if not self._record_resolution(record, trigger):
                return
            saved, cancelled = await self._async_save_transition(resolution=record)
        await self._async_finish_resolution(record, revision, trigger, saved and allow_delivery)
        if cancelled is not None:
            raise cancelled

    async def _async_finish_resolution(
        self,
        record: NotificationRecord,
        revision: int,
        trigger: dict[str, Any],
        allow_delivery: bool,
    ) -> None:
        occurrence = record.notification_count
        try:
            if (
                allow_delivery
                and (source := record.definition.get("resolved_message"))
                and self._resolution_is_current(record, revision, occurrence)
            ):
                await self._async_send_resolution(record, revision, occurrence, trigger, source)
        finally:
            # Delivery may be cancelled after the resolution is already on disk.
            if self._revision_live(record, revision) and self._deadline_reached(record):
                await self._async_expire(record.id, revision)
            elif self._resolution_is_current(record, revision, occurrence) and not record.enabled:
                await self.async_rebuild(record)
            if self._resolution_is_current(record, revision, occurrence):
                self._event(
                    "resolved",
                    record,
                    trigger if trigger.get("type") == "event" else record.last_trigger,
                )

    def _resolution_is_current(
        self, record: NotificationRecord, revision: int, occurrence: int
    ) -> bool:
        # Expiry and another occurrence can supersede a resolution without an edit.
        return (
            self._revision_live(record, revision)
            and record.notification_count == occurrence
            and not record.active_occurrence
            and record.status in {"watching", "resolved"}
            and not self._deadline_reached(record)
        )

    async def _async_send_resolution(
        self,
        record: NotificationRecord,
        revision: int,
        occurrence: int,
        trigger: dict[str, Any],
        source: str,
    ) -> None:
        record_id = record.id
        try:
            title = await async_render(
                self.hass,
                record.definition.get("resolved_title", f"Resolved: {record.name}"),
                trigger,
                record,
            )
            message = await async_render(self.hass, source, trigger, record)
            if not await self._async_authorize_occurrence(record, revision):
                return
            if not self._resolution_is_current(record, revision, occurrence):
                return
            results = await async_deliver(
                self.hass,
                record,
                title,
                message,
                self.options["delivery"],
                is_current=lambda: self._resolution_is_current(record, revision, occurrence),
            )
            if not any(result["success"] for result in results):
                async with self._lock(record_id):
                    if not self._resolution_is_current(record, revision, occurrence):
                        return
                    self._add_history(
                        record,
                        "delivery_failed",
                        "All resolution delivery channels failed",
                        {"phase": "resolution", "delivery": results},
                    )
                    await self.store.async_save()
        except (TemplateError, TypeError, ValueError) as err:
            async with self._lock(record_id):
                if not self._resolution_is_current(record, revision, occurrence):
                    return
                self._add_history(
                    record,
                    "template_error",
                    "Resolution template could not be rendered",
                    {"phase": "resolution", "error": str(err)[:300]},
                )
                await self.store.async_save()

    async def _async_expire(self, record_id: str, revision: int) -> None:
        record = self.store.records.get(record_id)
        if record is None or not self._revision_live(record, revision):
            return
        observer = self._runtimes.get(record_id)
        if (
            record.enabled
            and not record.paused
            and record.status != "retrying"
            and record.definition.get("notify_on_expiry")
            and not record.qualifying_match_seen
            and not record.expiry_handled()
        ):
            authorized = await self._async_authorize_callback(record, revision, observer)
            if authorized is None:
                return
            revision = authorized
        should_notify = False
        async with self._lock(record_id):
            revision = self._observer_revision(record_id, revision, observer)
            if (
                not self._revision_live(record, revision)
                or record.status == "expired"
                or record.expiry_handled()
            ):
                return
            should_notify = (
                record.enabled
                and not record.paused
                and bool(record.definition.get("notify_on_expiry"))
                and not record.qualifying_match_seen
                and record.status != "retrying"
            )
            clear_active = record.active_occurrence and record.definition.get(
                "clear_on_resolve", True
            )
            record.status = "expired"
            record.enabled = False
            record.active_occurrence = False
            record.paused = False
            record.handled_expiry = record.definition.get("expires_at")
            record.updated_at = utc_iso()
            self._add_history(record, "expired", "Observation window expired")
            saved, cancelled = await self._async_save_transition()
            if clear_active:
                async_clear(self.hass, record.id)
            if not saved and cancelled is None and should_notify:
                self._add_history(
                    record,
                    "delivery_failed",
                    "Expiry message skipped because the change could not be saved",
                    {"phase": "expiry"},
                )
            if runtime := self._runtimes.pop(record.id, None):
                runtime.cancel()
        try:
            if cancelled is not None:
                raise cancelled
            if saved and should_notify:
                await self._async_send_expiry(record, revision)
        finally:
            if self._revision_live(record, revision) and record.status == "expired":
                self._event("expired", record)

    async def _async_send_expiry(self, record: NotificationRecord, revision: int) -> None:
        record_id = record.id
        trigger = {"type": "expiry", "timestamp": dt_util.now().isoformat()}
        try:
            title = await async_render(
                self.hass,
                record.definition.get("expiry_title", f"Expired: {record.name}"),
                trigger,
                record,
            )
            message = await async_render(
                self.hass,
                record.definition.get("expiry_message", "No qualifying event occurred."),
                trigger,
                record,
            )
            if not await self._async_authorize_occurrence(record, revision):
                return
            results = await async_deliver(
                self.hass,
                record,
                title,
                message,
                self.options["delivery"],
                is_current=lambda: self._revision_live(record, revision)
                and record.status == "expired",
            )
            async with self._lock(record_id):
                if not self._revision_live(record, revision) or record.status != "expired":
                    return
                success = any(result["success"] for result in results)
                self._add_history(
                    record,
                    "expiry_notification" if success else "delivery_failed",
                    "No-event expiry notification sent"
                    if success
                    else "All no-event expiry delivery channels failed",
                    {"title": title, "message": message, "delivery": results},
                )
                await self.store.async_save()
        except (TemplateError, TypeError, ValueError) as err:
            async with self._lock(record_id):
                if not self._revision_live(record, revision) or record.status != "expired":
                    return
                self._add_history(
                    record,
                    "template_error",
                    "Expiry template failed",
                    {"error": str(err)[:300]},
                )
                await self.store.async_save()

    async def async_test(self, record: NotificationRecord) -> dict[str, Any]:
        self._require_current_record(record)
        revision = record.revision
        sample = not record.last_trigger
        trigger = record.last_trigger or preview_trigger(self.hass, record.definition)
        title = await async_render(self.hass, record.definition["title"], trigger, record)
        message = await async_render(self.hass, record.definition["message"], trigger, record)
        self._require_current_record(record)
        self._require_expected_revision(record, revision)
        if not await self._async_authorize_occurrence(record, revision):
            raise DefinitionError(
                "owner_id", "owner no longer has permission to observe this definition"
            )
        results = await async_deliver(
            self.hass,
            record,
            f"Test: {title}",
            message,
            self.options["delivery"],
            test=True,
            is_current=lambda: self._revision_live(record, revision),
        )
        return {
            "id": record.id,
            "test": True,
            "sample": sample,
            "title": title,
            "message": message,
            "delivery": results,
        }

    async def async_trigger_now(self, record: NotificationRecord) -> dict[str, Any]:
        self._require_current_record(record)
        await self._async_trigger(
            record.id,
            record.revision,
            {
                "type": "manual",
                "friendly_name": "Manual trigger",
                "timestamp": dt_util.now().isoformat(),
            },
        )
        current = self.store.records.get(record.id)
        return current.public_dict(dt_util.now()) if current else {"id": record.id, "deleted": True}

    async def async_clear_history(
        self, notification_id: str | None = None, *, clear_snapshots: bool = False
    ) -> dict[str, Any]:
        self.require_available()
        before = len(self.store.history)
        if notification_id is not None and not notification_id.strip():
            raise DefinitionError("notification_id", "cannot be blank")
        if clear_snapshots:
            targets = [
                record
                for record in self.store.records.values()
                if notification_id is None or notification_id == record.id
            ]
            for record in targets:
                self._ensure_not_delivering(record.id)
                if self._lock(record.id).locked():
                    raise RevisionConflict("A watch is being updated. Try again when it finishes.")
            for record in targets:
                record.last_trigger = None
                record.last_delivery = []
        if notification_id is not None:
            self.store.history = [
                item for item in self.store.history if item.notification_id != notification_id
            ]
        else:
            self.store.history.clear()
        removed = before - len(self.store.history)
        deferred_error = await self._async_save_published()
        if clear_snapshots:
            self.broadcast_reload()
        elif removed:
            self._broadcast("history_cleared", None, "")
        if deferred_error is not None:
            raise deferred_error
        return {"removed": removed}
