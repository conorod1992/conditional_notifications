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
    _sequence: int = 0
    _last_confirmed: int = 0
    _last_result: int = 0

    @property
    def rolled_back(self) -> bool:
        """All attempts in this group ended without retaining an occurrence."""
        return not self.pending and not self._last_confirmed

    def reserve(self, record: NotificationRecord, accepted_at: str) -> int:
        self._sequence += 1
        self.pending[self._sequence] = (accepted_at, asyncio.current_task())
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
