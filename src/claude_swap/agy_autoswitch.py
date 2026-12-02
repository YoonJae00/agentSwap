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
    AgyAccount, AgyError, AgyLockBusy, AgyManager, AgyProcessesBusy, AgyTargetUnavailable,
    QuotaRow, rotation_order,
)
from claude_swap.autoswitch import AutoSwitchEvent, TickOutcome, pct_label
from claude_swap.settings import (
    AgyAutoSwitchSettings,
    load_agy_autoswitch_settings,
    settings_stamp,
)

_logger = logging.getLogger("claude-swap")

_LIMIT_ORDER = (
    ("Five Hour Limit Remaining", "5h"),
    ("Weekly Limit Remaining", "7d"),
)
_LIMIT_LABELS = dict(_LIMIT_ORDER)


def _format_windows(wins: dict[str, float]) -> str:
    return " · ".join(f"{label} {pct:.0f}%" for label, pct in wins.items())


def _account_ref(account: AgyAccount) -> dict:
    ref: dict = {"number": account.number}
    if account.alias:
        ref["alias"] = account.alias
    return ref


@dataclass(frozen=True)
class AgyPollEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "agy-poll"
    active: int
    windows_pct: dict[str, dict[str, float]]
    others: tuple[dict, ...]
    threshold: float
    active_alias: str | None = None
    weekly_threshold: float | None = None
    fetched_at: str | None = None

    @property
    def outcome(self) -> TickOutcome:
        return TickOutcome.NO_ACTION

    def _fields(self) -> dict:
        fields: dict = {
            "provider": "agy",
            "active": self.active,
            "windowsPct": self.windows_pct,
            "others": list(self.others),
            "threshold": self.threshold,
        }
        if self.active_alias:
            fields["activeAlias"] = self.active_alias
        if self.weekly_threshold is not None:
            fields["weeklyThreshold"] = self.weekly_threshold
        if self.fetched_at is not None:
            fields["fetchedAt"] = self.fetched_at
        return fields

    def human(self) -> str:
        num = self.active
        alias = f" [{self.active_alias}]" if self.active_alias else ""
        active_wins = self.windows_pct.get(str(num))
        used = f"{_format_windows(active_wins)} used" if active_wins else "usage unknown"
        if self.weekly_threshold is not None and self.weekly_threshold != self.threshold:
            line = (
                f"(switch at {pct_label(self.threshold)}%, "
                f"7d {pct_label(self.weekly_threshold)}%)"
            )
        else:
            line = f"(switch at {pct_label(self.threshold)}%)"
        other_parts = []
        for peer in self.others:
            p_alias = f" [{peer['alias']}]" if peer.get("alias") else ""
            p_disabled = " (disabled)" if peer.get("disabled") else ""
            p_wins = peer.get("windowsPct")
            p_usage = _format_windows(p_wins) if p_wins else "?"
            other_parts.append(f"#{peer['number']}{p_alias}{p_disabled}: {p_usage}")
        tail = f" | others: {', '.join(other_parts)}" if other_parts else ""
        return f"agy Account {num}{alias}: {used} {line}{tail}"


@dataclass(frozen=True)
class AgyNoSwitchEvent(AutoSwitchEvent):
    kind: ClassVar[str] = "agy-no-switch"
    active: int
    reason: str
    detail: str = ""

    @property
    def outcome(self) -> TickOutcome:
        return TickOutcome.NO_ACTION

    def _fields(self) -> dict:
        return {
            "provider": "agy",
            "active": self.active,
            "reason": self.reason,
            "detail": self.detail,
        }

    def human(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"agy no switch: {self.reason}{suffix}"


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
        self._last_poll_key: tuple | None = None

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
            self._last_poll_key = None

    def tick(self) -> AgyAutoEvent | None:
        events = self.tick_events()
        return next((event for event in events if isinstance(event, AgyAutoEvent)), None)

    def tick_events(self) -> list[AutoSwitchEvent]:
        try:
            self._maybe_reload_settings()
        except Exception:
            event = self._dedupe_event(
                AgyAutoEvent("error", "could not reload agy auto-switch settings")
            )
            return [event] if event is not None else []
        if not self.settings.enabled:
            return []
        try:
            return self._evaluate_events(self.clock())
        except AgyLockBusy:
            event = self._dedupe_event(
                AgyAutoEvent("pending", "another cswap agy command holds the live profile; retrying next tick")
            )
            return [event] if event is not None else []
        except AgyProcessesBusy:
            event = self._dedupe_event(
                AgyAutoEvent("pending", "restoring the selected login is pending until agy is stopped")
            )
            return [event] if event is not None else []
        except AgyError as exc:
            event = self._dedupe_event(AgyAutoEvent("error", str(exc)))
            return [event] if event is not None else []
        except Exception:
            event = self._dedupe_event(AgyAutoEvent("error", "could not evaluate agy auto-switch"))
            return [event] if event is not None else []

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
                events = self.tick_events()
            except Exception:
                err = self._dedupe_event(
                    AgyAutoEvent("error", "could not evaluate agy auto-switch")
                )
                events = [err] if err is not None else []
            for event in events:
                try:
                    emit(event)
                except Exception:
                    _logger.warning("Could not emit agy auto-switch event; continuing loop")
            if stop_event.is_set():
                break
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

    @classmethod
    def _window_map(cls, rows: list[QuotaRow], now: float) -> dict[str, float]:
        by_limit = {
            row.limit: row.used_percent
            for row in rows
            if not cls._reset_passed(row, now)
        }
        return {
            short: by_limit[limit]
            for limit, short in _LIMIT_ORDER
            if limit in by_limit
        }

    def _build_poll_event(
        self,
        active: AgyAccount,
        accounts: list[AgyAccount],
        active_rows: list[QuotaRow],
        fetched_at: str | None,
        now: float,
    ) -> AgyPollEvent:
        windows_pct: dict[str, dict[str, float]] = {}
        active_wins = self._window_map(active_rows, now)
        if active_wins:
            windows_pct[str(active.number)] = active_wins
        others = []
        for peer in accounts:
            if peer == active:
                continue
            peer_wins = self._window_map(self.manager.cached_quota(peer), now)
            if peer_wins:
                windows_pct[str(peer.number)] = peer_wins
            entry = _account_ref(peer)
            if peer.disabled:
                entry["disabled"] = True
            entry["windowsPct"] = peer_wins
            others.append(entry)
        effective_threshold = (
            active.threshold if active.threshold is not None else self.settings.threshold
        )
        return AgyPollEvent(
            active=active.number,
            active_alias=active.alias,
            windows_pct=windows_pct,
            others=tuple(others),
            threshold=effective_threshold,
            weekly_threshold=self.settings.weekly_threshold,
            fetched_at=fetched_at,
        )

    def _below_threshold_detail(self, active: AgyAccount, usage: list[QuotaRow]) -> str:
        if not usage:
            return ""
        binding = min(
            usage,
            key=lambda row: (
                self._threshold(active, row) - row.used_percent,
                0 if row.limit == "Five Hour Limit Remaining" else 1,
            ),
        )
        label = _LIMIT_LABELS[binding.limit]
        line = self._threshold(active, binding)
        return f"{label} {pct_label(binding.used_percent)}% < {pct_label(line)}%"

    def _evaluate_events(self, now: float) -> list[AutoSwitchEvent]:
        active, accounts, fetched = self.manager.auto_snapshot(
            now=now, interval=self.settings.interval_seconds, dry_run=self.dry_run,
            wait_idle=self.settings.require_idle,
        )
        if active is None:
            self._last_event = None
            return []
        active_rows, fetched_at = self.manager.cached_quota_entry(active)
        usage = [r for r in active_rows if not self._reset_passed(r, now)]
        if not any(r.used_percent >= self._threshold(active, r) for r in usage):
            self._last_event = None
            if not fetched and not (self.dry_run and usage):
                return []
            poll_event = self._build_poll_event(active, accounts, active_rows, fetched_at, now)
            reason = "below-threshold" if usage else "no-quota"
            detail = self._below_threshold_detail(active, usage)
            no_switch = AgyNoSwitchEvent(active.number, reason, detail)
            poll_key = (poll_event._fields(), no_switch._fields())
            if not fetched and poll_key == self._last_poll_key:
                return []
            self._last_poll_key = poll_key
            return [poll_event, no_switch]

        action = self._select_and_switch(active, accounts, usage, now)
        if fetched:
            poll_event = self._build_poll_event(active, accounts, active_rows, fetched_at, now)
            self._last_poll_key = (poll_event._fields(),)
            self._last_event = action
            return [poll_event, action]
        deduped = self._dedupe_event(action)
        return [deduped] if deduped is not None else []

    def _select_and_switch(
        self, active: AgyAccount, accounts: list[AgyAccount], usage: list[QuotaRow], now: float
    ) -> AgyAutoEvent:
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
            except AgyLockBusy:
                return AgyAutoEvent(
                    "pending", "switch pending while another cswap agy command holds the live profile",
                    active.number, target.number, exhausted,
                )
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
