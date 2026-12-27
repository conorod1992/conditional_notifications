"""Native Home Assistant automation support layered onto notification lifecycle."""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import CoreState, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .conditions import is_unknown_state, numeric_matches, numeric_value, state_value
from .const import DOMAIN
from .lifecycle import LifecycleNotificationManager as LegacyLifecycleNotificationManager
from .manager import NotFound
from .models import NotificationRecord, parse_datetime, utc_iso
from .native_automation import (
    CalendarAttachmentError,
    async_attach_native_resolution_trigger,
    async_attach_native_trigger,
    async_build_native_condition_checkers,
    async_validate_native_definition,
    is_native_trigger,
    legacy_trigger_view,
    normalize_native_trigger_context,
)
from .native_context import CURRENT_CONDITION_CHECKERS, CURRENT_TRIGGER
from .native_security import async_validate_native_observation_access
from .native_validation import validate_definition
from .security import async_validate_observation_access
from .triggers import RuntimeSubscriptions, attach_trigger
from .validation import DefinitionError, validate_service_targets

_LOGGER = logging.getLogger(__name__)


class LifecycleNotificationManager(LegacyLifecycleNotificationManager):
    """Use HA-native trigger/condition machinery while preserving notification lifecycle."""

    defer_before_start = False

    def _waiting_for_start(self) -> bool:
        return getattr(self.hass, "state", None) is CoreState.starting or (
            self.defer_before_start and self.hass.state is CoreState.not_running
        )

    async def _async_check_observation_access(self, record: NotificationRecord) -> None:
        await async_validate_observation_access(self.hass, record.definition, record.owner_id)
        await async_validate_native_observation_access(
            self.hass, record.definition, record.owner_id
        )

    def _stop_observation(self, record: NotificationRecord) -> None:
        """Keep valid watches recoverable after a change in owner permissions."""
        if runtime := self._runtimes.pop(record.id, None):
            runtime.cancel()
        record.revision += 1
        record.enabled = False
        record.status = "error"
        record.updated_at = utc_iso()
        record.last_ignored_reason = "Observation stopped because owner permissions changed"
        self._add_history(record, "error", record.last_ignored_reason)

    async def _async_authorize_occurrence(self, record: NotificationRecord, revision: int) -> bool:
        """Stop before recording data if an owner's observation rights changed."""
        if not self._revision_live(record, revision):
            return False
        try:
            await self._async_check_observation_access(record)
        except DefinitionError:
            async with self._lock(record.id):
                if not self._revision_live(record, revision):
                    return False
                self._stop_observation(record)
                await self.store.async_save()
            self._broadcast("error", record, record.id)
            return False
        return self._revision_live(record, revision)

    async def _async_validate_definition(self, definition: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_definition(definition)
        await async_validate_native_definition(self.hass, normalized)
        self._validate_templates(normalized)
        return normalized

    async def _async_validate_definition_for_owner(
        self, definition: dict[str, Any], owner_id: str | None
    ) -> dict[str, Any]:
        normalized = await self._async_validate_definition(definition)
        await async_validate_observation_access(self.hass, normalized, owner_id)
        await async_validate_native_observation_access(self.hass, normalized, owner_id)
        return normalized

    async def async_initialize(self) -> None:
        """Load both legacy and native definitions without migrating stored records."""
        self._shutting_down = False
        await self.store.async_load()
        needs_save = self._prune_history() or getattr(self.store, "repair_ids_changed", False)
        for record in list(self.store.records.values()):
            try:
                normalized = await self._async_validate_definition(record.definition)
                normalized.pop("enabled", None)
                record.definition = normalized
                previous = (record.enabled, record.paused, record.status)
                self._reconcile_progress(record)
                needs_save |= previous != (record.enabled, record.paused, record.status)
                try:
                    await self._async_check_observation_access(record)
                except DefinitionError:
                    # A permissions change doesn't invalidate the saved definition.
                    # Do not attach triggers or expiry timers until access returns.
                    if record.enabled or (
                        record.status not in {"error", "expired"}
                        and not self._cycle_finished(record)
                    ):
                        self._stop_observation(record)
                        needs_save = True
                    continue
                previously_active = record.active_occurrence
                await self.async_rebuild(record, prove_current_durations=True)
                needs_save |= previously_active != record.active_occurrence
            except (
                DefinitionError,
                HomeAssistantError,
                KeyError,
                OverflowError,
                TypeError,
                ValueError,
            ) as err:
                if runtime := self._runtimes.pop(record.id, None):
                    runtime.cancel()
                self.store.records.pop(record.id, None)
                self.store.invalid_records.append(record.as_dict())
                field = err.field if isinstance(err, DefinitionError) else "definition"
                self.store.invalid_reasons[record.id] = f"Validation failed at {field}"
                needs_save = True
                _LOGGER.warning(
                    "Ignoring invalid persisted Conditional Notifications record %s: %s",
                    record.id,
                    err,
                )
        self._refresh_repair_issue()
        if needs_save:
            await self.store.async_save()

        @callback
        def prune_history(_: datetime) -> None:
            self._schedule_task(self._async_prune_retained_history())

        self._retention_unsubscribe = async_track_time_interval(
            self.hass, prune_history, timedelta(hours=1)
        )

    async def _async_prune_retained_history(self) -> None:
        if self._prune_history():
            await self.store.async_save()
            self._broadcast("history_pruned", None, "")

    def quarantined_for_user(self, user_id: str | None, is_admin: bool) -> list[dict[str, Any]]:
        """Return repairable definitions only to their owner or an administrator."""
        return [
            {
                "id": item.get("id"),
                "owner_id": item.get("owner_id"),
                "name": item.get("name", "Invalid notification"),
                "definition": deepcopy(item.get("definition", {})),
                "reason": self.store.invalid_reasons.get(
                    str(item.get("id")), "Stored record needs repair"
                ),
            }
            for item in self.store.invalid_records
            if is_admin or (user_id is not None and item.get("owner_id") == user_id)
        ]

    def _refresh_repair_issue(self) -> None:
        """One anonymous issue, without disclosing names or entity IDs."""
        needed = bool(self.store.invalid_records) or any(
            runtime.retry_delay >= 20 for runtime in self._runtimes.values()
        )
        if needed == getattr(self, "_repair_issue", False):
            return
        self._repair_issue = needed
        if needed:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "watch_attention",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="watch_attention",
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "watch_attention")

    def _broadcast(self, event: str, record: NotificationRecord | None, record_id: str) -> None:
        if getattr(self, "_repair_issue", False):
            self._refresh_repair_issue()
        super()._broadcast(event, record, record_id)

    def _quarantined_item(
        self, record_id: str, user_id: str | None, is_admin: bool
    ) -> dict[str, Any]:
        self.require_available()
        item = next(
            (item for item in self.store.invalid_records if item.get("id") == record_id), None
        )
        if item is None or not (
            is_admin or (user_id is not None and item.get("owner_id") == user_id)
        ):
            raise NotFound("Quarantined notification was not found")
        return item

    async def async_delete_quarantined(
        self, record_id: str, user_id: str | None, is_admin: bool
    ) -> None:
        """Only remove the selected invalid record. History follows retention."""
        async with self._lock(f"quarantine:{record_id}"):
            item = self._quarantined_item(record_id, user_id, is_admin)
            self.store.invalid_records.remove(item)
            reason = self.store.invalid_reasons.pop(record_id, None)
            try:
                if await self.store.async_save() is False:
                    raise HomeAssistantError("Could not save the deletion")
            except BaseException:
                self.store.invalid_records.append(item)
                if reason is not None:
                    self.store.invalid_reasons[record_id] = reason
                await self._async_save_transition()
                raise
            self._refresh_repair_issue()
            self.broadcast_reload()

    async def async_recover(
        self,
        record_id: str,
        definition: dict[str, Any],
        user_id: str | None,
        is_admin: bool,
        *,
        take_ownership: bool = False,
    ) -> dict[str, Any]:
        """Keep the original owner unless an active admin explicitly adopts an orphan."""
        async with self._lock(f"quarantine:{record_id}"):
            item = self._quarantined_item(record_id, user_id, is_admin)
            if record_id in self.store.records:
                raise DefinitionError("id", "a live record already uses this ID")
            owner_id = item.get("owner_id")
            if owner_id is not None and (not isinstance(owner_id, str) or not owner_id.strip()):
                raise DefinitionError("owner_id", "cannot restore a watch with an invalid owner")
            if take_ownership:
                admin = (
                    await self.hass.auth.async_get_user(user_id) if is_admin and user_id else None
                )
                if admin is None or not admin.is_admin or not admin.is_active:
                    raise DefinitionError(
                        "owner_id", "only an active administrator can take ownership"
                    )
                if owner_id is None or await self.hass.auth.async_get_user(owner_id) is not None:
                    raise DefinitionError("owner_id", "only a deleted user's watch can be adopted")
                owner_id = user_id
            normalized = await self._async_validate_definition_for_owner(definition, owner_id)
            validate_service_targets(normalized)
            self._check_new_deadline(normalized)
            record = NotificationRecord.create(normalized, owner_id)
            record.id = record_id
            record.enabled = bool(normalized.pop("enabled", True))
            record.status = "watching" if record.enabled else "disabled"
            runtime = await self._async_prepare_runtime(record)
            if runtime is not None:
                self._runtimes[record.id] = runtime
            # Activation may itself persist an elapsed deadline. Publish the
            # change as a single move before any writer can observe it.
            self.store.invalid_records.remove(item)
            reason = self.store.invalid_reasons.pop(record_id, None)
            self.store.records[record.id] = record
            try:
                await self._async_finish_change(record, runtime)
            except BaseException:
                if self.store.records.get(record_id) is record:
                    if record.expiry_handled():
                        # The expiry provider may already have accepted the send.
                        self._broadcast("recovered", record, record_id)
                    else:
                        self.store.records.pop(record_id)
                        if runtime := self._runtimes.pop(record_id, None):
                            runtime.cancel()
                        self.store.invalid_records.append(item)
                        if reason is not None:
                            self.store.invalid_reasons[record_id] = reason
                        await self.store.async_save()
                raise
            self._require_current_record(record)
            self._add_history(
                record, "recovered", "Quarantined notification repaired; progress reset"
            )
            deferred_error = await self._async_save_published()
        self._refresh_repair_issue()
        if self.store.records.get(record_id) is record:
            self._broadcast("recovered", record, record.id)
        if deferred_error is not None:
            raise deferred_error
        return record.public_dict(dt_util.now())

    async def async_shutdown(self, *, save: bool = True) -> None:
        if unsubscribe := getattr(self, "_retention_unsubscribe", None):
            unsubscribe()
            self._retention_unsubscribe = None
        await super().async_shutdown(save=save)
        if getattr(self, "_repair_issue", False):
            ir.async_delete_issue(self.hass, DOMAIN, "watch_attention")
            self._repair_issue = False

    async def _async_prepare_runtime(
        self, candidate: NotificationRecord, *, allow_current: bool = False
    ) -> RuntimeSubscriptions | None:
        """Attach against a detached runtime. Callbacks ignore it until publication."""
        self.require_available()
        if (
            self._waiting_for_start()
            or not candidate.enabled
            or candidate.paused
            or candidate.expiry_handled()
        ):
            return None
        await self._async_check_observation_access(candidate)
        self.require_available()
        now = dt_util.now()
        expires = parse_datetime(candidate.definition.get("expires_at"))
        available = parse_datetime(candidate.definition.get("available_from"))
        if (expires and expires <= now) or (available and available > now):
            return None

        runtime = RuntimeSubscriptions(self.hass, candidate.id, candidate.revision)
        try:
            await self._async_attach_observers(candidate, runtime, allow_current, False)
            if self._is_shutting_down():
                raise HomeAssistantError("Conditional Notifications is unloading")
        except BaseException:
            runtime.cancel()
            raise
        return runtime

    def _track_continuous_match(
        self, runtime: RuntimeSubscriptions, definition: dict[str, Any], index: int
    ) -> None:
        """A new sensor reading need not end a previously delivered duration."""
        key = str(index)
        attribute = definition.get("attribute")

        def matches(state: State) -> bool:
            if definition["type"] == "numeric_state":
                return numeric_matches(numeric_value(state, attribute), definition)
            value = state_value(state, attribute)
            return (
                value is not None and not is_unknown_state(value) and value == definition.get("to")
            )

        @callback
        def changed(event: Event) -> None:
            if (
                runtime.cancelled
                or not runtime.ready
                or self._runtimes.get(runtime.notification_id) is not runtime
            ):
                return
            record = self.store.records.get(runtime.notification_id)
            if record is None or key not in record.duration_matches:
                return
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if old is None or new is None or not matches(old) or not matches(new):
                return
            previous = old.last_updated if attribute else old.last_changed
            current = new.last_updated if attribute else new.last_changed
            proof = parse_datetime(record.duration_matches[key])
            # Only extend a continuous chain. A gap must start a fresh timer.
            # The next normal save (including unload) checkpoints this update.
            if proof is not None and previous <= proof < current:
                stamp = current.isoformat()
                record.duration_matches = {**record.duration_matches, key: stamp}
                if group := self._delivery_store().get((record.id, record.revision)):
                    group.extend_duration(key, previous.isoformat(), stamp)

        runtime.add(async_track_state_change_event(self.hass, [definition["entity_id"]], changed))

    def _seed_current_duration(
        self,
        runtime: RuntimeSubscriptions,
        definition: dict[str, Any],
        index: int,
        accepted: Any,
    ) -> None:
        projected = legacy_trigger_view(definition)
        if projected is None:
            return
        # A reload is not a new edge if this exact state already delivered.
        record = self.store.records.get(runtime.notification_id)
        if record and projected.get("entity_id"):
            state = self.hass.states.get(projected["entity_id"])
            accepted_at = parse_datetime(record.duration_matches.get(str(index)))
            if state is not None and accepted_at is not None:
                since = state.last_updated if projected.get("attribute") else state.last_changed
                if since <= accepted_at:
                    return
        if not is_native_trigger(definition):
            super()._seed_current_duration(runtime, projected, index, accepted)
            return

        def native_duration(context: dict[str, Any]) -> None:
            if variables := self._current_variables(runtime, definition, context, index):
                accepted(
                    normalize_native_trigger_context(self.hass, variables, index, definition),
                    native_variables=variables,
                )

        super()._seed_current_duration(runtime, projected, index, native_duration)

    def _current_variables(
        self,
        runtime: RuntimeSubscriptions | None,
        source: dict[str, Any],
        context: dict[str, Any],
        index: int,
    ) -> dict[str, Any] | None:
        """Use the same trigger identity, live state and HA variables for current matches."""
        state = self.hass.states.get(context["entity_id"])
        if state is None or is_unknown_state(state.state):
            return None
        variables: dict[str, Any] = {
            "trigger": {
                **context,
                "platform": context["type"],
                "from_state": None,
                "to_state": state,
                "id": source.get("id", str(index)),
                "idx": str(index),
                "alias": source.get("alias"),
            }
        }
        if context["type"] == "zone":
            variables["trigger"]["zone"] = self.hass.states.get(context["zone_entity_id"])
        if runtime is not None and (script := runtime.native_variables.get(index)):
            try:
                variables.update(script.async_render(self.hass, variables))
            except HomeAssistantError:
                _LOGGER.warning(
                    "Unable to render current-state variables for trigger %s", index, exc_info=True
                )
                return None
        return variables

    def _resolution_projection(self, record: NotificationRecord) -> dict[str, Any] | None:
        source = record.definition.get("resolve_when")
        return legacy_trigger_view(source) if isinstance(source, dict) else None

    def _defer_attachment(
        self,
        record: NotificationRecord,
        runtime: RuntimeSubscriptions,
        allow_current: bool,
        restore: bool,
    ) -> None:
        """Keep the original start policy through startup, retries and cosmetic edits."""
        runtime.awaiting_attachment = True

        @callback
        def start(_: HomeAssistant | datetime) -> None:
            if runtime.cancelled or not runtime.awaiting_attachment:
                return
            # Eager rebuild may cancel the old runtime inside this callback.
            # HA has already consumed its one-shot listener at that point.
            runtime.awaiting_attachment = False
            self._schedule_task(
                self._async_start_watching(
                    record, runtime, allow_current=allow_current, restore=restore
                )
            )

        unsubscribe = (
            async_call_later(self.hass, runtime.retry_delay, start)
            if runtime.retry_delay
            else async_at_started(self.hass, start)
        )

        def cancel_pending() -> None:
            if runtime.awaiting_attachment:
                runtime.awaiting_attachment = False
                unsubscribe()

        runtime.add(cancel_pending)

    async def async_rebuild(
        self,
        record: NotificationRecord,
        *,
        allow_current: bool = False,
        prove_current_durations: bool = False,
    ) -> None:
        """Attach legacy and HA-native subscriptions into one revision-owned runtime."""
        revision = record.revision
        try:
            if record.enabled and not record.paused:
                await self._async_check_observation_access(record)
        except DefinitionError:
            if (
                self.store.records.get(record.id) is record
                and record.revision == revision
                and (runtime := self._runtimes.pop(record.id, None))
            ):
                runtime.cancel()
            raise
        if self._is_shutting_down():
            return
        current_record = self.store.records.get(record.id)
        if current_record is not record or current_record.revision != revision:
            return
        self._clear_correlation(record.id)
        old = self._runtimes.pop(record.id, None)
        delay = old.retry_delay if old else 0
        if old:
            old.cancel()
        runtime = RuntimeSubscriptions(self.hass, record.id, record.revision)
        self._runtimes[record.id] = runtime

        try:
            if not await self._async_setup_window(record, runtime):
                return

            if self._waiting_for_start():
                self._defer_attachment(record, runtime, allow_current, prove_current_durations)
                return

            try:
                await self._async_attach_observers(
                    record, runtime, allow_current, prove_current_durations
                )
            except (DefinitionError, HomeAssistantError, KeyError) as err:
                # Validation succeeded earlier. An unavailable observer during
                # restoration must not permanently quarantine its definition.
                if not prove_current_durations and not isinstance(err, CalendarAttachmentError):
                    raise
                if self._runtimes.get(record.id) is not runtime or runtime.cancelled:
                    return
                runtime.cancel()
                retry = RuntimeSubscriptions(self.hass, record.id, revision)
                self._runtimes[record.id] = retry
                retry.retry_delay = min(300, max(5, delay * 2))
                record.status = "retrying"
                self._refresh_repair_issue()
                if not delay:
                    _LOGGER.warning("Will retry attaching watch %s: %s", record.id, err)
                if not await self._async_setup_window(record, retry):
                    return

                self._defer_attachment(record, retry, allow_current, prove_current_durations)
                self._broadcast("updated", record, record.id)
                return
            if runtime.cancelled or self._runtimes.get(record.id) is not runtime:
                return
            self._refresh_repair_issue()
            if record.status == "retrying":
                record.status = "active" if record.active_occurrence else "watching"
                await self.store.async_save()
                if runtime.cancelled or not self._revision_live(record, revision):
                    return
            if record.definition.get("resolve_when"):
                await self._async_resolve_if_current(record)
                if runtime.cancelled or self._runtimes.get(record.id) is not runtime:
                    runtime.cancel()
                    return

            if allow_current and record.definition.get("match_current_state"):
                await self._async_match_current(record)
        except BaseException:
            current = self._runtimes.get(record.id)
            if current is runtime:
                self._runtimes.pop(record.id, None)
            runtime.cancel()
            raise

    async def _async_attach_observers(
        self,
        record: NotificationRecord,
        runtime: RuntimeSubscriptions,
        allow_current: bool,
        prove_current_durations: bool,
    ) -> None:
        """Own every attachment, and ignore events until the whole set is ready."""
        runtime.native_condition_checkers = await async_build_native_condition_checkers(
            self.hass,
            runtime,
            record.definition.get("conditions", []),
        )
        if runtime.cancelled:
            return

        for index, definition in enumerate(record.definition["triggers"]):

            def accepted(
                context: dict[str, Any],
                record_id: str = record.id,
                *,
                native_variables: dict[str, Any] | None = None,
            ) -> None:
                if (
                    runtime.ready
                    and not runtime.cancelled
                    and self._runtimes.get(record_id) is runtime
                ):
                    self._schedule_task(
                        self._async_trigger(
                            record_id, runtime.revision, context, native_variables=native_variables
                        )
                    )

            if is_native_trigger(definition):
                await async_attach_native_trigger(runtime, definition, index, accepted, record.name)
                if runtime.cancelled:
                    return
            else:
                attach_trigger(runtime, definition, index, accepted)

            projected = legacy_trigger_view(definition)
            if (
                projected
                and projected.get("for")
                and (
                    projected["type"] == "numeric_state"
                    or (projected["type"] == "state" and projected.get("attribute"))
                )
            ):
                self._track_continuous_match(runtime, projected, index)
            if projected is not None and (
                prove_current_durations
                or (
                    allow_current
                    and record.definition.get("match_current_state")
                    and projected.get("type") == "state"
                )
            ):
                self._seed_current_duration(runtime, definition, index, accepted)

        if resolve_definition := record.definition.get("resolve_when"):

            def resolved(
                context: dict[str, Any],
                record_id: str = record.id,
            ) -> None:
                if (
                    runtime.ready
                    and not runtime.cancelled
                    and self._runtimes.get(record_id) is runtime
                ):
                    self._schedule_task(self._async_resolve(record_id, runtime.revision, context))

            resolution_index = len(record.definition["triggers"])
            if is_native_trigger(resolve_definition):
                runtime.resolution_enabled = await async_attach_native_resolution_trigger(
                    runtime,
                    resolve_definition,
                    resolution_index,
                    resolved,
                    record.name,
                )
                if runtime.cancelled:
                    return
                if not runtime.resolution_enabled and record.active_occurrence:
                    # Previously stored watches can be waiting on a disabled listener.
                    record.active_occurrence = False
                    record.enabled = not self._completed_naturally(record)
                    record.status = "watching" if record.enabled else "disabled"
            else:
                attach_trigger(runtime, resolve_definition, resolution_index, resolved)
        runtime.ready = True

    async def _async_trigger(
        self,
        record_id: str,
        revision: int,
        trigger: dict[str, Any],
        *,
        native_variables: dict[str, Any] | None = None,
    ) -> None:
        """Apply correlation, then expose the final trigger to native conditions."""
        if self._is_shutting_down():
            return
        record = self.store.records.get(record_id)
        if record is None or record.revision != revision or not record.enabled or record.paused:
            return
        # Owner lookup can suspend or finish out of order. Use the local
        # observation time for window membership, before any permission wait.
        observed_at = dt_util.now()
        observer = self._runtimes.get(record_id) if trigger.get("type") != "manual" else None
        authorized = await self._async_authorize_callback(record, revision, observer)
        if authorized is None:
            return
        revision = authorized

        final_trigger = trigger
        if trigger.get("type") != "manual" and record.definition.get("match", "any") != "any":
            if not record.enabled or record.paused:
                return
            correlated = self._correlate_trigger(record, trigger, observed_at)
            if correlated is None:
                return
            final_trigger = correlated

        runtime = self._runtimes.get(record_id)
        checkers = (
            getattr(runtime, "native_condition_checkers", {})
            if runtime is not None and runtime.revision == revision
            else {}
        )
        # Native checkers can inspect HA State/Event objects and rendered run
        # variables. Only the detached snapshot goes to storage and delivery.
        condition_trigger = final_trigger
        if native_variables:
            condition_trigger = {
                **final_trigger,
                **native_variables.get("trigger", {}),
                "variables": {
                    key: value for key, value in native_variables.items() if key != "trigger"
                },
            }
        trigger_token = CURRENT_TRIGGER.set(condition_trigger)
        checker_token = CURRENT_CONDITION_CHECKERS.set(checkers)
        try:
            await self._async_process_trigger(record_id, revision, final_trigger, observed_at)
        finally:
            CURRENT_CONDITION_CHECKERS.reset(checker_token)
            CURRENT_TRIGGER.reset(trigger_token)

    async def async_test(self, record: NotificationRecord) -> dict[str, Any]:
        self._require_current_record(record)
        if not await self._async_authorize_occurrence(record, record.revision):
            raise DefinitionError(
                "owner_id", "owner no longer has permission to observe this definition"
            )
        return await super().async_test(record)

    def _current_resolution_context(self, record: NotificationRecord) -> dict[str, Any] | None:
        """Use the same native identity and variables as a live resolution."""
        context = super()._current_resolution_context(record)
        if context is None:
            return None
        source = record.definition["resolve_when"]
        if not is_native_trigger(source):
            return context
        index = context["trigger_index"]
        variables = self._current_variables(self._runtimes.get(record.id), source, context, index)
        return (
            normalize_native_trigger_context(self.hass, variables, index, source)
            if variables
            else None
        )

    async def _async_match_current(self, record: NotificationRecord) -> None:
        """Seed projectable state triggers without inventing semantics for other HA types."""
        correlated = record.definition.get("match", "any") == "all_within"
        for index, source in enumerate(record.definition["triggers"]):
            definition = legacy_trigger_view(source)
            if (
                definition is None
                or definition.get("type") != "state"
                or "to" not in definition
                or definition.get("for")
            ):
                continue
            state = self.hass.states.get(definition["entity_id"])
            value = state_value(state, definition.get("attribute"))
            if (
                state
                and value is not None
                and not is_unknown_state(value)
                and value == definition["to"]
            ):
                context = {
                    "type": "state",
                    "trigger_index": index,
                    "entity_id": definition["entity_id"],
                    "friendly_name": state.attributes.get("friendly_name", definition["entity_id"]),
                    "from_state": None,
                    "to_state": value,
                    "attribute": definition.get("attribute"),
                    "timestamp": dt_util.now().isoformat(),
                    "matched_current_state": True,
                }
                if is_native_trigger(source):
                    variables = self._current_variables(
                        self._runtimes.get(record.id), source, context, index
                    )
                    if variables is None:
                        continue
                    await self._async_trigger(
                        record.id,
                        record.revision,
                        normalize_native_trigger_context(self.hass, variables, index, source),
                        native_variables=variables,
                    )
                else:
                    await self._async_trigger(record.id, record.revision, context)
                if not correlated:
                    return
