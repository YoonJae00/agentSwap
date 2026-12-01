"""Account slots for the Antigravity CLI (``agy``), behind ``cswap agy``.

agy keeps its whole login in one file, ``~/.gemini/antigravity-cli/
antigravity-oauth-token`` (0600): a JSON object with ``token`` (access token,
refresh token, expiry), ``auth_method`` and ``id_token_email``. That last
field is the account's identity here; cswap never decodes or posts the token.
agy rewrites the file itself when it refreshes, so the copy in the live file
is always the freshest one for the signed-in account. All of this was read
from agy 1.5.21 on Linux.

One more file is account-scoped: ``cache/default_project_id.txt``, the Google
Cloud project agy resolved for the signed-in account on its first run. It
travels with the token so an account is never used with another account's
project. A slot without one gets no file, and agy resolves it again. A value
another slot already holds is not saved again: it was left by that account.

Storage, under ``<backup root>/agy`` and separate from the Claude Code slots:

- ``accounts.json``: the slot numbers, account identities, policy and storage
  directory numbers. Moving accounts changes only this index.
- ``slots/<storage number>/``: each account's token, project and cached quota.
  Removal marks the index entry before deleting this directory so interrupted
  removals are excluded from rotation and can be retried by number.
- ``signin-*/``: the private scratch ``$HOME`` of a ``cswap agy login``.
  A completed login is retained here if it could not be saved.

The store and sign-in locks are siblings of the backup root so purge cannot
unlink a lock held by another command. Purge takes the sign-in lock first.
The sign-in lock protects scratch lifetime, and the store lock protects local
state changes. A separate lock beside the live profile also covers quota
collection. It precedes the store lock and is shared across backup roots.
External agy processes do not take it and must stay stopped during a switch.

A switch, under the lock: refuse while an agy process runs (it would write
its own login back over the new one at its next refresh) unless forced; copy
the live login into the slot whose email it carries, so a refreshed or
rotated token is not lost; replace or remove the project cache, then publish
the target token by temp file and rename. If token publication fails, restore
the previous project cache. A live login whose account has no slot is never
overwritten: it would be the only copy.

Which account is active is read from the live file on every call, never
stored, so a sign-in done with agy itself is reported as it is.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from claude_swap import paths, spawn
from claude_swap.exceptions import ClaudeSwitchError, MigrationError
from claude_swap.fsutil import atomic_write_bytes
from claude_swap.locking import FileLock
from claude_swap.models import (
    normalize_account_priority,
    normalize_account_threshold,
    normalize_alias,
)

SCHEMA_VERSION = 1
TOKEN_NAME = "oauth-token"
PROJECT_NAME = "default_project_id.txt"
PROJECT_CACHE = Path("cache") / PROJECT_NAME
# Environment variables in agy 1.5.21 that point it at another state directory
# or project; a scratch sign-in drops them so it cannot reach the real ones.
_REDIRECTING_ENV = ("ANTIGRAVITY_GEMINI_DIR", "ANTIGRAVITY_PROJECT_ID", "GEMINI_DEFAULT_PROJECT")
QUOTA_TIMEOUT_S = 60.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PERCENT_RE = re.compile(r"^(\d+(?:\.\d+)?)%$")
_EMAIL_RE = re.compile(r"[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+")
_QUOTA_GROUPS = {"Gemini Models", "Claude and GPT models"}
_QUOTA_LIMITS = {"Weekly Limit Remaining", "Five Hour Limit Remaining"}
_logger = logging.getLogger("claude-swap")


class AgyError(ClaudeSwitchError):
    """An agy account operation could not be done."""


class AgyProcessesBusy(AgyError):
    """agy is running or its process state could not be verified."""


class AgyTargetUnavailable(AgyError):
    """The target has unusable saved credentials."""


@dataclass
class AgyAccount:
    number: int
    email: str
    storage_number: int
    alias: str | None = None
    added_at: str | None = None
    slot_id: str | None = None
    deleting: bool = False
    threshold: float | None = None
    priority: int = 0
    disabled: bool = False

    def label(self) -> str:
        return f"Account {self.number} ({self.email})"


@dataclass
class QuotaRow:
    """One row of ``agy -p /quota``: a model group, a limit, what is left."""

    group: str
    limit: str
    remaining_percent: float
    resets_at: str | None

    @property
    def used_percent(self) -> float:
        return min(100.0, max(0.0, 100.0 - self.remaining_percent))

    def to_json(self) -> dict:
        return {
            "group": self.group,
            "limit": self.limit,
            "remainingPercent": self.remaining_percent,
            "usedPercent": self.used_percent,
            "resetsAt": self.resets_at,
        }


def rotation_order(account: AgyAccount, active: AgyAccount | None) -> tuple[bool, int]:
    return active is not None and account.number <= active.number, account.number


def _parse_login(data: bytes | None) -> dict:
    if not data:
        return {}
    try:
        obj = json.loads(data)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _identity_email(obj: dict) -> str | None:
    email = obj.get("id_token_email")
    if isinstance(email, str) and _EMAIL_RE.fullmatch(email.strip()):
        return email.strip()
    return None


def token_email(data: bytes | None) -> str | None:
    """The account email of a structurally complete agy OAuth login."""
    obj = _parse_login(data)
    token = obj.get("token")
    if not isinstance(token, dict) or not all(
        isinstance(token.get(key), str) and token[key].strip()
        for key in ("access_token", "refresh_token")
    ):
        return None
    return _identity_email(obj)


def _same(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.lower() == b.lower()


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def find_agy_processes() -> list[int] | None:
    """PIDs of running ``agy`` processes; None when they cannot be listed.

    Matches the process name, as ``ps -A -o comm=`` reports it (the bare name
    on Linux, the executable path on macOS). Windows is not checked.
    """
    if sys.platform == "win32":
        return None
    try:
        result = spawn.run(
            ["ps", "-A", "-o", "pid=,comm="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    own = os.getpid()
    pids = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        if os.path.basename(parts[1].strip()) == "agy" and int(parts[0]) != own:
            pids.append(int(parts[0]))
    return pids


def find_agy_binary() -> str | None:
    """``agy`` on PATH, else the installer's default ``~/.local/bin/agy``."""
    found = shutil.which("agy")
    if found:
        return found
    default = Path.home() / ".local" / "bin" / "agy"
    return str(default) if default.is_file() else None


def parse_quota(stdout: str) -> list[QuotaRow]:
    """Parse the tab-separated table ``agy -p /quota`` prints.

    Each row is ``group<TAB>limit<TAB>NN%<TAB>reset time``, e.g.
    ``Gemini Models  Five Hour Limit Remaining  0%  2026-12-01T17:55:00Z``.
    The percentage is what remains. A group agy does not meter reports 100%
    with a reset time of 1970-01-01, which becomes None.
    """
    rows = []
    for line in _ANSI_RE.sub("", stdout).splitlines():
        cells = [cell.strip() for cell in line.split("\t")]
        if len(cells) != 4:
            continue
        group, limit, pct, resets = cells
        match = _PERCENT_RE.match(pct)
        if group not in _QUOTA_GROUPS or limit not in _QUOTA_LIMITS or not match:
            continue
        remaining = float(match.group(1))
        if 0 <= remaining <= 100:
            rows.append(QuotaRow(group, limit, remaining, _reset_time(resets)))
    return rows


def _reset_time(value: str) -> str | None:
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when.timestamp() > 0:
            return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        return None
    return None


@contextmanager
def _sigint_to_child():
    """Let Ctrl-C reach only the child: quitting agy must not abort cswap."""
    try:
        # A caught handler resets to default on exec, while SIG_IGN survives.
        previous = signal.signal(signal.SIGINT, lambda *_: None)
    except ValueError:  # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


class AgyManager:
    """The agy account slots and the live agy login."""

    def __init__(
        self,
        *,
        backup_dir: Path | None = None,
        home: Path | None = None,
        agy_bin: str | None = None,
        process_finder: Callable[[], list[int] | None] | None = None,
    ):
        self.backup_dir = backup_dir if backup_dir is not None else paths.get_agy_backup_dir()
        self._uses_default_backup = backup_dir is None
        self.home = home
        self._agy_bin = agy_bin
        self._process_finder = process_finder

    # -- paths ---------------------------------------------------------------

    @property
    def live_token_path(self) -> Path:
        return paths.get_agy_token_path(self.home)

    @property
    def live_project_path(self) -> Path:
        return paths.get_agy_cli_dir(self.home) / PROJECT_CACHE

    @property
    def accounts_path(self) -> Path:
        return self.backup_dir / "accounts.json"

    def _slot_dir(self, number: int) -> Path:
        return self.backup_dir / "slots" / str(number)

    def _find_processes(self) -> list[int] | None:
        return (self._process_finder or find_agy_processes)()

    def agy_bin(self) -> str:
        found = self._agy_bin or find_agy_binary()
        if not found:
            raise AgyError("agy was not found on PATH or at ~/.local/bin/agy")
        return found

    # -- storage -------------------------------------------------------------

    def _backup_lock_path(self, name: str) -> Path:
        root = self.backup_dir.parent
        return root.with_name(f".{root.name}.agy-{name}.lock")

    @staticmethod
    @contextmanager
    def _take_lock(path: Path, *, timeout: float, busy: str):
        lock = FileLock(path, timeout=timeout)
        if not lock.acquire():
            raise AgyError(busy)
        try:
            yield
        finally:
            lock.release()

    @contextmanager
    def _locked(self):
        with self._take_lock(
            self._backup_lock_path("store"), timeout=10, busy="Another cswap agy command is running"
        ):
            self._prepare_backup()
            yield

    def _signin_lock(self):
        return self._take_lock(
            self._backup_lock_path("signin"),
            timeout=0,
            busy="An agy sign-in or cswap purge is running; try again",
        )

    def _live_locked(self):
        profile = self.live_token_path.parent.resolve()
        return self._take_lock(
            profile.with_name(f".{profile.name}.cswap-live.lock"),
            timeout=0,
            busy="Another command is using the live agy profile; try again",
        )

    @contextmanager
    def purge_lock(self):
        """Keep purge out of sign-in scratch and serialize it with slot changes."""
        with self._signin_lock(), self._take_lock(
            self._backup_lock_path("store"),
            timeout=0,
            busy="Another cswap agy command is running; retry purge",
        ):
            yield

    def _prepare_backup(self) -> None:
        if self._uses_default_backup:
            try:
                paths.migrate_legacy_backup_dir(self.backup_dir.parent)
            except MigrationError:
                raise AgyError(
                    "Claude backup migration failed. Check the backup locations before retrying."
                ) from None
        self._ensure_dir(self.backup_dir)

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(path, 0o700)

    def _index(self) -> list[AgyAccount]:
        try:
            raw = json.loads(self.accounts_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            raise AgyError("Cannot read the agy account list") from e
        result = []
        for entry in raw.get("accounts", []) if isinstance(raw, dict) else []:
            try:
                number = int(entry["number"])
                storage = int(entry.get("storageNumber", number))
                if min(number, storage) < 1:
                    continue
                result.append(
                    AgyAccount(
                        number=number,
                        email=str(entry["email"]),
                        storage_number=storage,
                        alias=entry.get("alias"),
                        added_at=entry.get("addedAt"),
                        slot_id=entry.get("slotId"),
                        deleting=entry.get("deleting") is True,
                        threshold=self._policy_value(
                            normalize_account_threshold, entry.get("threshold"), None
                        ),
                        priority=self._policy_value(normalize_account_priority, entry.get("priority"), 0),
                        disabled=entry.get("disabled") is True,
                    )
                )
            except (KeyError, OverflowError, TypeError, ValueError):
                continue
        return sorted(result, key=lambda a: a.number)

    @staticmethod
    def _policy_value(normalize, value, default):
        try:
            return normalize(value)
        except (ValueError, OverflowError):
            return default

    def _is_available(self, account: AgyAccount) -> bool:
        return not account.deleting and (self._slot_dir(account.storage_number) / TOKEN_NAME).is_file()

    def accounts(self) -> list[AgyAccount]:
        return [account for account in self._index() if self._is_available(account)]

    def _save_accounts(self, accounts: list[AgyAccount]) -> None:
        payload = {
            "version": SCHEMA_VERSION,
            "accounts": [
                {
                    "number": a.number,
                    "email": a.email,
                    "alias": a.alias,
                    "addedAt": a.added_at,
                    "slotId": a.slot_id,
                    **({"storageNumber": a.storage_number} if a.storage_number != a.number else {}),
                    **({"deleting": True} if a.deleting else {}),
                    **({"threshold": a.threshold} if a.threshold is not None else {}),
                    **({"priority": a.priority} if a.priority else {}),
                    **({"disabled": True} if a.disabled else {}),
                }
                for a in sorted(accounts, key=lambda a: a.number)
            ],
        }
        self._ensure_dir(self.backup_dir)
        atomic_write_bytes(
            self.accounts_path, (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        )

    def _store_slot(
        self, number: int, token: bytes, project: bytes | None, *, from_scratch: bool = False
    ) -> None:
        """Write a slot's token, and its project unless another slot holds it.

        A project id belongs to one account, so one another slot already has
        is a leftover from that account, not this one's.
        """
        if project is not None and not from_scratch:
            for other in (self.backup_dir / "slots").glob("*"):
                if other.name != str(number) and _read(other / PROJECT_NAME) == project:
                    project = None
                    break
        slot = self._slot_dir(number)
        self._ensure_dir(slot)
        if _read(slot / TOKEN_NAME) != token:
            atomic_write_bytes(slot / TOKEN_NAME, token)
        if project is not None and _read(slot / PROJECT_NAME) != project:
            atomic_write_bytes(slot / PROJECT_NAME, project)
        elif project is None and from_scratch:
            (slot / PROJECT_NAME).unlink(missing_ok=True)

    # -- lookups -------------------------------------------------------------

    @staticmethod
    def _require_default_live_home() -> None:
        if os.environ.get("ANTIGRAVITY_GEMINI_DIR"):
            raise AgyError("Unset ANTIGRAVITY_GEMINI_DIR before managing the live agy login")

    def live_email(self) -> str | None:
        self._require_default_live_home()
        return token_email(_read(self.live_token_path))

    def resolve(self, identifier: str, accounts: list[AgyAccount] | None = None) -> AgyAccount:
        """The slot named by number, alias or email."""
        accounts = self.accounts() if accounts is None else accounts
        ident = identifier.strip()
        try:
            number = int(ident) if ident.isdecimal() else None
        except ValueError:
            number = None
        for account in accounts:
            if account.number == number:
                return account
            if account.alias and account.alias == ident.lower():
                return account
            if _same(account.email, ident):
                return account
        raise AgyError("No agy account matches that identifier (see `cswap agy list`)")

    def _by_email(self, accounts: list[AgyAccount], email: str | None) -> AgyAccount | None:
        return next((a for a in accounts if _same(a.email, email)), None)

    def rows(self) -> list[dict]:
        """One JSON-ready row per slot, with ``active`` read from the live login."""
        live = self.live_email()
        result = []
        for a in self.accounts():
            row = {"number": a.number, "email": a.email, "active": _same(a.email, live)}
            if a.alias:
                row["alias"] = a.alias
            result.append(row)
        return result

    def status(self) -> dict:
        live = self.live_email()
        has_file = self.live_token_path.exists()
        account = self._by_email(self.accounts(), live)
        pids = self._find_processes()
        return {
            "loggedIn": live is not None,
            "loginFilePresent": has_file,
            "email": live,
            "number": account.number if account else None,
            "alias": account.alias if account else None,
            "managed": account is not None,
            "runningProcesses": None if pids is None else len(pids),
        }

    # -- changes -------------------------------------------------------------

    def add(self, alias: str | None = None) -> tuple[AgyAccount, bool]:
        """Save the live agy login into its slot, or a new one. Returns (slot, created)."""
        self._require_default_live_home()
        normalized = self._check_alias(alias)
        with self._live_locked(), self._locked():
            token = _read(self.live_token_path)
            email = token_email(token)
            if email is None:
                raise AgyError(
                    "agy is not signed in (no account in "
                    f"{self.live_token_path}); sign in with agy first"
                )
            return self._save_login(email, token, _read(self.live_project_path), normalized)

    def _save_login(
        self, email: str, token: bytes, project: bytes | None, alias: str | None,
        *, from_scratch: bool = False,
    ) -> tuple[AgyAccount, bool]:
        accounts = self._index()
        if alias is not None:
            self._check_alias_free(accounts, alias, email)
        existing = self._by_email(accounts, email)
        if existing is not None and existing.deleting:
            raise AgyError("Finish removing this agy account by slot number before saving it again")
        if from_scratch:
            live_token = _read(self.live_token_path)
            live = token_email(live_token)
            if live is None and _same(_identity_email(_parse_login(live_token)), email):
                raise AgyError(
                    "The live agy login for this account is incomplete. Stop agy and move "
                    "the live login file aside before restoring the retained sign-in or retrying"
                )
            if existing is not None or _same(live, email):
                self._require_default_live_home()
            if _same(live, email):
                self._switch_process_warnings(force=False)
                # Publish live first. If the slot update fails, the new login
                # is still live and the next add or switch can save it.
                self._publish_live(token, project)
        if existing is not None:
            self._store_slot(existing.storage_number, token, project, from_scratch=from_scratch)
            if alias is not None and existing.alias != alias:
                existing.alias = alias
                self._save_accounts(accounts)
            return existing, False
        # An interrupted accounts.json write can leave the only copy of a
        # login in an unindexed slot. Allocate beyond on-disk slots too.
        slots = self.backup_dir / "slots"
        occupied = [int(slot.name) for slot in slots.glob("*") if slot.name.isdecimal()]
        storage = max(occupied + [a.storage_number for a in accounts], default=0) + 1
        number = max([storage - 1, *(a.number for a in accounts)]) + 1
        account = AgyAccount(
            number=number,
            email=email,
            storage_number=storage,
            alias=alias,
            added_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            slot_id=uuid4().hex,
        )
        self._store_slot(storage, token, project, from_scratch=from_scratch)
        try:
            self._save_accounts([*accounts, account])
        except OSError as e:
            raise AgyError(
                f"Could not index agy account; its login is preserved in slots/{storage}"
            ) from e
        return account, True

    @staticmethod
    def _check_alias(alias: str | None) -> str | None:
        if alias is None:
            return None
        try:
            return normalize_alias(alias)
        except ValueError as e:
            raise AgyError(
                "Alias must use letters, digits, '-', '_' or '.', cannot start with '-', "
                "and cannot be purely numeric"
            ) from e

    @staticmethod
    def _check_alias_free(accounts: list[AgyAccount], alias: str, email: str | None) -> None:
        for a in accounts:
            if a.alias == alias and not _same(a.email, email):
                raise AgyError(f"Alias is already used by agy Account {a.number}")

    def set_alias(self, identifier: str, alias: str | None) -> AgyAccount:
        normalized = self._check_alias(alias)
        with self._locked():
            accounts = self._index()
            account = self.resolve(identifier, [a for a in accounts if self._is_available(a)])
            if normalized is not None:
                self._check_alias_free(accounts, normalized, account.email)
            account.alias = normalized
            self._save_accounts(accounts)
            return account

    def move(self, identifier: str, destination: int) -> tuple[int, bool]:
        """Assign a display slot by atomically publishing the account index."""
        if destination < 1:
            raise AgyError("Destination must be a positive slot number")
        with self._locked():
            accounts = self._index()
            source = self.resolve(identifier, [a for a in accounts if self._is_available(a)])
            limit = max(99, accounts[-1].number)
            if destination > limit:
                raise AgyError(f"Destination must be between 1 and {limit}")
            target = next((a for a in accounts if a.number == destination), None)
            if target is source:
                return source.number, False
            if target is not None and not self._is_available(target):
                raise AgyError(f"Finish removing agy slot {destination} before moving to it")
            accounts[accounts.index(source)] = replace(source, number=destination)
            if target is not None:
                accounts[accounts.index(target)] = replace(target, number=source.number)
            self._save_accounts(accounts)
            return source.number, target is not None

    def set_auto_policy(
        self, identifier: str, *, threshold: str | None, priority: str | None, disabled: bool | None,
    ) -> AgyAccount:
        with self._locked():
            accounts = self._index()
            account = self.resolve(identifier, [a for a in accounts if self._is_available(a)])
            try:
                if threshold is not None:
                    account.threshold = (
                        None if threshold == "default" else normalize_account_threshold(threshold)
                    )
                if priority is not None:
                    account.priority = normalize_account_priority(priority)
            except (ValueError, OverflowError):
                raise AgyError("Invalid agy threshold or priority (see `cswap agy policy --help`)") from None
            if disabled is not None:
                account.disabled = disabled
            self._save_accounts(accounts)
            return account

    def removal_account(self, identifier: str) -> AgyAccount:
        return self.resolve(identifier, self._index())

    def remove(self, identifier: str, *, expected: AgyAccount | None = None) -> AgyAccount:
        """Forget a slot. The live agy login is left as it is."""
        with self._locked():
            accounts = self._index()
            account = self.resolve(identifier, accounts)
            if expected is not None and (
                not _same(account.email, expected.email)
                or account.slot_id != expected.slot_id
                or account.storage_number != expected.storage_number
            ):
                raise AgyError("The agy slot changed during confirmation; retry removal")
            slot = self._slot_dir(account.storage_number)
            if not account.deleting:
                account.deleting = True
                self._save_accounts(accounts)
            try:
                try:
                    slot.lstat()
                except FileNotFoundError:
                    # An earlier attempt may have removed the files before the index write.
                    pass
                else:
                    shutil.rmtree(slot)
            except OSError:
                raise AgyError(
                    f"Could not remove agy slot {account.number}; check permissions and retry"
                ) from None
            self._save_accounts([a for a in accounts if a.number != account.number])
            return account

    def next_account(self, accounts: list[AgyAccount] | None = None) -> AgyAccount:
        """The slot after the live one, wrapping round; the first if none is live."""
        accounts = self.accounts() if accounts is None else accounts
        if not accounts:
            raise AgyError("No agy accounts saved yet (`cswap agy add`)")
        current = self._by_email(accounts, self.live_email())
        eligible = [account for account in accounts if not account.disabled]
        if not eligible:
            raise AgyError("No agy accounts enabled for rotation")
        return min(eligible, key=lambda a: rotation_order(a, current))

    def _switch_process_warnings(self, *, force: bool) -> list[str]:
        pids = self._find_processes()
        if pids is None:
            if force:
                return ["Could not verify agy is stopped. Running processes may restore the old login."]
            raise AgyProcessesBusy(
                "Could not check for running agy processes; close agy before replacing the live login"
            )
        if pids and not force:
            raise AgyProcessesBusy(
                f"{len(pids)} agy process(es) running (PID {', '.join(map(str, pids))}). "
                "Close them before replacing the live login."
            )
        if pids:
            return [
                f"{len(pids)} agy process(es) still running; they keep the old "
                "account and may write it back. Restart them."
            ]
        return []

    def switch(
        self, identifier: str | None = None, *, force: bool = False,
        expected: tuple[AgyAccount, AgyAccount] | None = None,
    ) -> dict:
        """Make a slot the live agy login. See the module docstring for the steps."""
        self._require_default_live_home()
        with self._live_locked(), self._locked():
            accounts = self.accounts()
            target = (
                self.next_account(accounts) if identifier is None
                else self.resolve(identifier, accounts)
            )
            warnings = self._switch_process_warnings(force=force)
            live_token = _read(self.live_token_path)
            live = token_email(live_token)
            if live_token is not None and live is None:
                raise AgyError(
                    "The live agy login names no account or has incomplete OAuth credentials. "
                    "Move it aside before switching."
                )
            outgoing = self._by_email(accounts, live)
            if expected is not None and (outgoing, target) != expected:
                raise AgyError("The agy accounts changed during auto-switch; retry")
            if live is not None and outgoing is None:
                raise AgyError(
                    "The account agy is signed in to has no slot, and switching would "
                    "discard its only copy. Save it first with `cswap agy add`."
                )
            if outgoing is not None and outgoing.number == target.number:
                self._store_slot(outgoing.storage_number, live_token, _read(self.live_project_path))
                return {"account": target, "changed": False, "warnings": warnings}

            slot = self._slot_dir(target.storage_number)
            token = _read(slot / TOKEN_NAME)
            if token is None or not _same(token_email(token), target.email):
                raise AgyTargetUnavailable(
                    f"The saved login of agy Account {target.number} is missing, incomplete, "
                    "or belongs to another account; sign in again with `cswap agy login`"
                )
            project = _read(slot / PROJECT_NAME)
            if outgoing is not None:
                self._store_slot(outgoing.storage_number, live_token, _read(self.live_project_path))
            warnings = self._switch_process_warnings(force=force) or warnings
            if _read(self.live_token_path) != live_token:
                raise AgyError("The live agy login changed during the switch; retry")
            self._publish_live(token, project)
            return {"account": target, "changed": True, "warnings": warnings}

    def _write_live_project(self, project: bytes | None) -> None:
        if project is None:
            self.live_project_path.unlink(missing_ok=True)
        else:
            self.live_project_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(self.live_project_path, project)

    def _publish_live(self, token: bytes, project: bytes | None) -> None:
        previous_project = _read(self.live_project_path)
        self.live_token_path.parent.mkdir(parents=True, exist_ok=True)
        changed_project = False
        try:
            if project != previous_project:
                self._write_live_project(project)
                changed_project = True
            atomic_write_bytes(self.live_token_path, token)
        except (OSError, KeyboardInterrupt) as exc:
            if isinstance(exc, KeyboardInterrupt) and project != previous_project:
                # A signal can arrive just after either rename has committed.
                changed_project = (
                    _read(self.live_token_path) != token
                    and _read(self.live_project_path) == project
                )
            if changed_project:
                try:
                    self._write_live_project(previous_project)
                except OSError as e:
                    raise AgyError(
                        "Could not restore the previous agy project cache after a failed switch"
                    ) from e
            raise

    def login(self, alias: str | None = None) -> tuple[AgyAccount, bool]:
        """Run agy's own sign-in under a scratch ``$HOME`` and save what it stored.

        agy signs in when it starts without a login, so cswap starts plain
        ``agy`` with ``HOME`` pointing at an empty directory. After agy exits,
        save the login into its slot, also replacing the live copy if the
        account is already active. Keep completed logins whose save failed
        in their private scratch directory for recovery.
        """
        normalized = self._check_alias(alias)
        agy = self.agy_bin()
        with self._signin_lock():
            with self._locked():
                scratch = Path(tempfile.mkdtemp(prefix="signin-", dir=self.backup_dir))
            discard = False
            try:
                env = dict(os.environ)
                for name in _REDIRECTING_ENV:
                    env.pop(name, None)
                env["HOME"] = str(scratch)
                env["USERPROFILE"] = str(scratch)
                with _sigint_to_child():
                    subprocess.run([agy], cwd=scratch, env=env, check=False)
                token_path = paths.get_agy_token_path(scratch)
                token = _read(token_path)
                if token is None:
                    try:
                        token_path.lstat()
                    except FileNotFoundError:
                        discard = True
                email = token_email(token)
                if email is None:
                    raise AgyError("No agy sign-in was completed; nothing was saved")
                project = _read(paths.get_agy_cli_dir(scratch) / PROJECT_CACHE)
                with self._live_locked(), self._locked():
                    result = self._save_login(email, token, project, normalized, from_scratch=True)
                discard = True
                return result
            except (ClaudeSwitchError, OSError) as e:
                if not discard:
                    reason = str(e) if isinstance(e, ClaudeSwitchError) else "Could not save agy sign-in"
                    raise AgyError(f"{reason}. Sign-in kept in agy/{scratch.name}") from e
                raise
            finally:
                if discard:
                    try:
                        shutil.rmtree(scratch)
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        raise AgyError(f"Could not remove agy scratch directory agy/{scratch.name}") from e

    # -- usage ---------------------------------------------------------------

    def usage(self) -> tuple[AgyAccount | None, str, list[QuotaRow]]:
        """Run ``agy -p /quota`` for the live login. Returns (slot, email, rows).

        Only the live account: reading another one would mean running agy
        with that slot's token, which agy may refresh and rewrite.
        """
        self._require_default_live_home()
        with self._live_locked():
            attempted_at = time.time()
            account, email, rows = self._usage_locked()
            if account is not None:
                try:
                    with self._locked():
                        self._record_quota(account, rows)
                        self._write_quota_json(self._poll_path, attempted_at)
                except (AgyError, OSError):
                    _logger.warning("Could not cache the agy quota reading")
            return account, email, rows

    def _usage_locked(self) -> tuple[AgyAccount | None, str, list[QuotaRow]]:
        email = self.live_email()
        if email is None:
            raise AgyError("agy is not signed in")
        account = self._by_email(self.accounts(), email)
        agy = self.agy_bin()
        with tempfile.TemporaryDirectory(prefix="cswap-agy-quota-") as cwd:
            try:
                result = subprocess.run(
                    [agy, "-p", "/quota"],
                    cwd=cwd,
                    env={**os.environ, "NO_COLOR": "1"},
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=QUOTA_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired as e:
                raise AgyError(f"agy -p /quota timed out after {QUOTA_TIMEOUT_S:.0f}s") from e
            except OSError as e:
                raise AgyError("Could not run agy") from e
        if result.returncode == 0 and not _same(self.live_email(), email):
            raise AgyError("The live agy account changed during quota collection; retry")
        if result.returncode == 2:
            raise AgyError("agy /quota is not available for API key logins")
        if result.returncode != 0:
            raise AgyError(f"agy -p /quota failed (exit code {result.returncode})")
        rows = parse_quota(result.stdout)
        if not rows:
            raise AgyError("Could not read the agy /quota output")
        return account, email, rows

    @property
    def _poll_path(self) -> Path:
        return self.backup_dir / "quota-attempt.json"

    @staticmethod
    def _read_quota_json(path: Path):
        try:
            return json.loads(path.read_bytes())
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_quota_json(path: Path, data) -> None:
        atomic_write_bytes(path, (json.dumps(data, indent=2) + "\n").encode("utf-8"))

    def _quota_path(self, account: AgyAccount) -> Path:
        return self._slot_dir(account.storage_number) / "quota.json"

    def cached_quota(self, account: AgyAccount) -> list[QuotaRow]:
        rows = self._read_quota_json(self._quota_path(account))
        result = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            limit = row.get("limit")
            pct = row.get("remainingPercent")
            if (
                limit in ("Weekly Limit Remaining", "Five Hour Limit Remaining")
                and type(pct) in (int, float) and 0 <= pct <= 100
            ):
                reset = row.get("resetsAt")
                result.append(QuotaRow(
                    "Gemini Models", limit, pct, _reset_time(reset) if isinstance(reset, str) else None
                ))
        return result

    def _record_quota(self, account: AgyAccount, rows: list[QuotaRow]) -> None:
        # Resolve again after the subprocess. A move keeps the same storage
        # directory, while deletion or replacement invalidates this observation.
        current = self._by_email(self.accounts(), account.email)
        if current is not None and (
            current.storage_number, current.slot_id
        ) == (account.storage_number, account.slot_id):
            gemini = [row.to_json() for row in rows if row.group == "Gemini Models"]
            self._write_quota_json(self._quota_path(current), gemini)

    def auto_snapshot(
        self, *, now: float, interval: float, dry_run: bool
    ) -> tuple[AgyAccount | None, list[AgyAccount]]:
        """Refresh only the managed live login, with one attempt per interval.

        Reserve before fetching so a failed subprocess or a restarted loop
        still backs off. The live lock spans the fetch. The store lock covers
        only reservation and persistence.
        """
        accounts = self.accounts()
        active = self._by_email(accounts, self.live_email()) if accounts else None
        if dry_run or active is None or not self._poll_due(now, interval):
            return active, accounts
        with self._live_locked():
            with self._locked():
                accounts = self.accounts()
                active = self._by_email(accounts, self.live_email())
                if active is None or not self._poll_due(now, interval):
                    return active, accounts
                self._write_quota_json(self._poll_path, now)
            checked, _, rows = self._usage_locked()
            with self._locked():
                if checked is not None:
                    self._record_quota(checked, rows)
                accounts = self.accounts()
                return self._by_email(accounts, self.live_email()), accounts

    def _poll_due(self, now: float, interval: float) -> bool:
        last = self._read_quota_json(self._poll_path)
        if type(last) not in (int, float) or not 0 <= last <= now:
            return True
        return now - last >= interval
