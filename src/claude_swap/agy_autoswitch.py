"""Decide agy auto-switches for the ``cswap auto`` CLI.

Only the live login gets sampled. A recorded reset lets an inactive slot's
cached window qualify again. A slot without a reading is eligible behind a
known usable account in the same priority tier. Switches recheck the live
and target identities and the agy process state under the normal locks.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from claude_swap.agy import (
    AgyAccount, AgyError, AgyManager, AgyProcessesBusy, AgyTargetUnavailable,
    QuotaRow, rotation_order,
)
from claude_swap.autoswitch import AutoSwitchEvent, TickOutcome
from claude_swap.settings import (
    AgyAutoSwitchSettings,
    load_agy_autoswitch_settings,
    settings_stamp,
)

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class AgyAutoEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "agy-auto"
    status: str
    message: str
    active: int | None = None
    target: int | None = None
    exhausted: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def outcome(self) -> TickOutcome:
        if self.status in ("switched", "dry-run"):
            return TickOutcome.SWITCHED
        if self.status == "error":
            return TickOutcome.ERROR
        return TickOutcome.BLOCKED

    def _fields(self) -> dict:
        return {
            "provider": "agy", "status": self.status, "message": self.message,
            "active": self.active, "target": self.target, "exhausted": self.exhausted,
            "warnings": list(self.warnings),
        }

    def human(self) -> str:
        prefix = "Warning: agy Gemini quota exhausted; " if self.exhausted and self.status in (
            "pending", "blocked", "error",
        ) else "agy: "
        warning = " Warning: " + " ".join(self.warnings) if self.warnings else ""
        return prefix + self.message + warning


class AgyAutoSwitch:
    def __init__(
        self, manager: AgyManager, settings: AgyAutoSwitchSettings, *,
        dry_run: bool = False, clock: Callable[[], float] = time.time,
        backup_root: Path | None = None,
    ):
        self.manager = manager
        self.settings = settings
        self.dry_run = dry_run
        self.clock = clock
        self._backup_root = backup_root
        self._settings_stamp = (
            settings_stamp(backup_root) if backup_root is not None else None
        )
        self._last_event: AgyAutoEvent | None = None

    def _maybe_reload_settings(self) -> None:
        if self._backup_root is None:
            return
        stamp = settings_stamp(self._backup_root)
        if stamp == self._settings_stamp:
            return
        self._settings_stamp = stamp
        self.settings = load_agy_autoswitch_settings(self._backup_root)
        if not self.settings.enabled:
            self._last_event = None

    def tick(self) -> AgyAutoEvent | None:
        try:
            self._maybe_reload_settings()
        except Exception:
            event = AgyAutoEvent("error", "could not reload agy auto-switch settings")
            return self._dedupe_event(event)
        if not self.settings.enabled:
            return None
        try:
            event = self._evaluate(self.clock())
        except AgyProcessesBusy:
            event = AgyAutoEvent("pending", "restoring the selected login is pending until agy is stopped")
        except AgyError as exc:
            event = AgyAutoEvent("error", str(exc))
        except Exception:
            event = AgyAutoEvent("error", "could not evaluate agy auto-switch")
        return self._dedupe_event(event)

    def _dedupe_event(self, event: AgyAutoEvent | None) -> AgyAutoEvent | None:
        repeated = (
            event is not None and self._last_event is not None
            and event._fields() == self._last_event._fields()
        )
        self._last_event = event
        return None if repeated else event

    def run_loop(
        self,
        stop_event: threading.Event,
        emit: Callable[[AutoSwitchEvent], None],
        *,
        poll_interval: float = 15.0,
    ) -> None:
        """Tick independently of Claude's loop until ``stop_event`` is set."""
        cadence = max(poll_interval, 0.05)
        while not stop_event.is_set():
            try:
                event = self.tick()
            except Exception:
                event = self._dedupe_event(
                    AgyAutoEvent("error", "could not evaluate agy auto-switch")
                )
            if event is not None and not stop_event.is_set():
                try:
                    emit(event)
                except Exception:
                    _logger.warning("Could not emit agy auto-switch event; continuing loop")
            try:
                delay = (
                    min(cadence, self.settings.interval_seconds)
                    if self.settings.enabled
                    else cadence
                )
            except Exception:
                delay = cadence
            stop_event.wait(delay)

    def _threshold(self, account: AgyAccount, row: QuotaRow) -> float:
        if row.limit == "Weekly Limit Remaining" and self.settings.weekly_threshold is not None:
            return self.settings.weekly_threshold
        return account.threshold if account.threshold is not None else self.settings.threshold

    @staticmethod
    def _reset_passed(row: QuotaRow, now: float) -> bool:
        return row.resets_at is not None and datetime.fromisoformat(row.resets_at).timestamp() <= now

    def _evaluate(self, now: float) -> AgyAutoEvent | None:
        active, accounts = self.manager.auto_snapshot(
            now=now, interval=self.settings.interval_seconds, dry_run=self.dry_run,
            wait_idle=self.settings.require_idle,
        )
        if active is None:
            return None
        usage = [r for r in self.manager.cached_quota(active) if not self._reset_passed(r, now)]
        if not any(r.used_percent >= self._threshold(active, r) for r in usage):
            return None
        exhausted = any(r.used_percent >= 100 for r in usage)
        candidates = []
        for peer in accounts:
            if peer == active or peer.disabled:
                continue
            rows = self.manager.cached_quota(peer)
            if any(
                r.used_percent >= self._threshold(peer, r) and not self._reset_passed(r, now)
                for r in rows
            ):
                continue
            rank = (-peer.priority, not rows, *rotation_order(peer, active))
            candidates.append((rank, peer))

        for _, target in sorted(candidates, key=lambda candidate: candidate[0]):
            if self.dry_run:
                return AgyAutoEvent(
                    "dry-run", f"would switch from slot {active.number} to slot {target.number}",
                    active.number, target.number, exhausted,
                )
            try:
                result = self.manager.switch(
                    str(target.number), expected=(active, target), wait_idle=self.settings.require_idle,
                )
            except AgyTargetUnavailable:
                continue
            except AgyProcessesBusy:
                return AgyAutoEvent(
                    "pending", "switch pending until agy is stopped and its process state can be verified",
                    active.number, target.number, exhausted,
                )
            except (AgyError, OSError):
                return AgyAutoEvent(
                    "error", "could not switch agy accounts; retrying next tick",
                    active.number, target.number, exhausted,
                )
            return AgyAutoEvent(
                "switched", f"switched from slot {active.number} to slot {target.number}",
                active.number, target.number, exhausted, tuple(result["warnings"]),
            )
        return AgyAutoEvent(
            "blocked", "no eligible saved agy account", active.number, exhausted=exhausted,
        )
