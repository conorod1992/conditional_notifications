"""Settle overlapping deliveries in acceptance order, independent of provider latency."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from .models import NotificationRecord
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
    _durations: dict[int, str] = field(default_factory=dict)
    _confirmed_matches: dict[str, str] | None = None
    _sequence: int = 0
    _last_confirmed: int = 0
    _last_result: int = 0

    @property
    def rolled_back(self) -> bool:
        """All attempts in this group ended without retaining an occurrence."""
        return not self.pending and not self._last_confirmed

    def reserve(
        self, record: NotificationRecord, accepted_at: str, duration_key: str | None = None
    ) -> int:
        self._sequence += 1
        self.pending[self._sequence] = (accepted_at, asyncio.current_task())
        if duration_key is not None:
            if self._confirmed_matches is None:
                self._confirmed_matches = record.duration_matches
            self._durations[self._sequence] = duration_key
            record.duration_matches = {**record.duration_matches, duration_key: accepted_at}
        record.notification_count += 1
        record.last_accepted_at = accepted_at
        return self._sequence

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
        if (key := self._durations.pop(sequence, None)) is not None:
            assert self._confirmed_matches is not None
            if keep:
                self._confirmed_matches = {
                    **self._confirmed_matches,
                    key: max(accepted_at, self._confirmed_matches.get(key, "")),
                }
            matches = self._confirmed_matches.copy()
            for seq, pending_key in self._durations.items():
                matches[pending_key] = max(matches.get(pending_key, ""), self.pending[seq][0])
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
