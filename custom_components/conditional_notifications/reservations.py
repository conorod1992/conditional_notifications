"""Settle overlapping deliveries in acceptance order, independent of provider latency."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .models import NotificationRecord, parse_datetime
from .snapshots import runtime_snapshot


@dataclass(slots=True)
class DeliveryReservations:
    """One watch revision, retained only while it has unfinished deliveries.

    The stored count includes reservations so a restart never reuses a slot
    just because the provider hasn't returned yet. Sequence numbers also work
    when two occurrences share the same timestamp.
    """

    confirmed_at: str | None
    pending: dict[int, tuple[str, asyncio.Task[Any] | None]] = field(default_factory=dict)
    _durations: dict[int, dict[str, str]] = field(default_factory=dict)
    _confirmed_matches: dict[str, str] | None = None
    _sequence: int = 0
    _last_confirmed: int = 0
    _last_result: int = 0

    @property
    def rolled_back(self) -> bool:
        """All attempts in this group ended without retaining an occurrence."""
        return not self.pending and not self._last_confirmed

    @staticmethod
    def duration_proofs(
        record: NotificationRecord, trigger: dict[str, Any], now: datetime
    ) -> dict[str, str]:
        """Checkpoint each duration when it matched, not when the last input arrived."""
        if trigger.get("type") == "manual":
            return {}
        sources = (
            trigger["matched_triggers"]
            if record.definition.get("match") == "all_within"
            else [trigger]
        )
        definitions = record.definition["triggers"]
        proofs = {}
        for source in sources:
            index = source.get("trigger_index")
            if (
                type(index) is not int
                or not 0 <= index < len(definitions)
                or not definitions[index].get("for")
            ):
                continue
            stamp = parse_datetime(source.get("timestamp")) or now
            proofs[str(index)] = dt_util.as_utc(stamp).isoformat()
        return proofs

    def reserve(
        self, record: NotificationRecord, accepted_at: str, proofs: dict[str, str] | None = None
    ) -> int:
        self._sequence += 1
        self.pending[self._sequence] = (accepted_at, asyncio.current_task())
        if proofs:
            if self._confirmed_matches is None:
                self._confirmed_matches = record.duration_matches.copy()
            self._durations[self._sequence] = proofs
            record.duration_matches = {**record.duration_matches, **proofs}
        record.notification_count += 1
        record.last_accepted_at = accepted_at
        return self._sequence

    def extend_duration(self, key: str, previous: str, current: str) -> None:
        """Carry a continuous reading through settlement, including out-of-order failures."""
        if self._confirmed_matches is None:
            return
        for proofs in (self._confirmed_matches, *self._durations.values()):
            if previous <= proofs.get(key, "") < current:
                proofs[key] = current

    def settle(
        self,
        record: NotificationRecord,
        sequence: int,
        *,
        keep: bool,
        results: list[dict[str, Any]] | None,
    ) -> None:
        """Release only known failures. Expiry always wins over a late result."""
        accepted_at, _ = self.pending.pop(sequence)
        # Keep each continuous match independent of other triggers, including
        # overlapping attempts that settle in reverse order.
        if proofs := self._durations.pop(sequence, None):
            assert self._confirmed_matches is not None
            if keep:
                for key, stamp in proofs.items():
                    self._confirmed_matches[key] = max(stamp, self._confirmed_matches.get(key, ""))
            matches = self._confirmed_matches.copy()
            for pending in self._durations.values():
                for key, stamp in pending.items():
                    matches[key] = max(matches.get(key, ""), stamp)
            record.duration_matches = matches
        if results is not None and sequence > self._last_result:
            self._last_result = sequence
            record.last_delivery = runtime_snapshot(results)
        if keep:
            if sequence > self._last_confirmed:
                self._last_confirmed = sequence
                self.confirmed_at = accepted_at
        else:
            record.notification_count = max(0, record.notification_count - 1)
            record.active_occurrence = False

        latest = next(reversed(self.pending), 0)
        record.last_accepted_at = (
            self.pending[latest][0] if latest > self._last_confirmed else self.confirmed_at
        )
        if record.status in {"expired", "error"} or record.active_occurrence:
            return

        policy = record.definition["repeat_policy"]
        complete = (policy == "once" and record.notification_count > 0) or (
            policy == "limited" and record.remaining() == 0
        )
        record.enabled = not complete
        record.status = "disabled" if complete else ("triggered" if self.pending else "watching")
