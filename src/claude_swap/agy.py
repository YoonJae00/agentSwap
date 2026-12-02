"""Account slots for the Antigravity CLI (``agy``), behind ``cswap agy``.

agy 1.5.21 (verified from its Linux ELF binary) stores its login through
``codeassistclient.compositeTokenStorage`` (constructed by
``auth.NewCLITokenStorage("antigravity", <stateDir>, "antigravity")``), which
pairs two backends holding the same ``StoredToken`` JSON (``token`` with
``access_token``, ``refresh_token``, ``expiry``, plus ``auth_method`` and
``id_token_email``):

- Keyring (``zalando/go_keyring``): ``service="gemini"``,
  ``account="antigravity"`` (D-Bus Secret Service on Linux, Keychain on macOS).
- File: ``~/.gemini/antigravity-cli/antigravity-oauth-token`` (0600), resolved
  from ``os.UserHomeDir()`` + ``.gemini/antigravity-cli`` (unless
  ``ANTIGRAVITY_GEMINI_DIR`` is set).

Storage selection in ``compositeTokenStorage``:

- Setting ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` or ``true`` forces file-only
  mode (``forceFileFromEnv``) with no keyring reads or writes.
- Otherwise ``detectEnvironment`` runs ``shouldBypassKeyring`` (container,
  missing D-Bus session bus, SSH — with a darwin-specific check, Android, WSL)
  and checks the 1-hour timeout marker ``cache/antigravity-keyring-unavailable``
  (written atomically via ``keyring-marker-*`` only after a keyring timeout).
- When keyring is active, reads try keyring first (``loadFromKeyring``),
  healing missing metadata from the file (``healKeyringTokenFromFile``), and
  fall back to the file only when keyring has no token or errors/times out.
  Writes go to keyring first and purge the file on success
  (``saveTokenWithExistingFileState``). ``fileOwnsActiveToken`` is an in-memory
  predicate (file has a token and keyring does not), not an on-disk marker.

Unverified against a macOS binary: only the Linux ELF binary of agy 1.5.21 was
inspected; upstream ``zalando/go-keyring`` on macOS uses ``/usr/bin/security``
with ``go-keyring-base64:`` encoding and decodes both ``go-keyring-base64:``
and plain UTF-8 on read.

How cswap manages the live login per host:

- **macOS (Keychain)**: unless ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1|true`` or
  ``cache/antigravity-keyring-unavailable`` is active (< 1 hour old), cswap
  reads ``service="gemini"``, ``account="antigravity"`` via
  :mod:`claude_swap.macos_keychain` (``/usr/bin/security``), decoding
  ``go-keyring-base64:``, hex or raw UTF-8, and falls back to the token file
  when no Keychain item exists (or over SSH if Keychain is locked). Switching
  publishes to the same backend it read from; Keychain writes require an
  existing live Keychain item already prefixed with ``go-keyring-base64:``
  (refusing otherwise and suggesting ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1``),
  encode with ``go-keyring-base64:`` over stdin-only ``security -i`` (``-w``,
  never falling back to argv), read back the written item to verify exact
  equality, and on mismatch restore the previous item via the hex ``-X``
  writer (:func:`macos_keychain.set_password`) with a read-back verification
  before rolling back. Post-publish stale-file cleanup is best-effort.
- **Linux Secret Service**: probes ``NameHasOwner`` and
  ``ListActivatableNames`` for ``org.freedesktop.secrets`` (cached per manager)
  when D-Bus is present (not SSH/container/WSL/marker/force-file). Active or
  activatable Secret Service refuses live writes unless
  ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` is set or ``--allow-keyring`` is
  passed; probe failure emits a warning rather than silently assuming absent.
- **Scratch sign-in (``cswap agy login``)**: always sets
  ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` and drops ``DBUS_SESSION_BUS_ADDRESS``
  so scratch sign-ins never touch macOS Keychain or Linux Secret Service.

``id_token_email`` is the account identity here; cswap never decodes or posts
the token. One more file is account-scoped: ``cache/default_project_id.txt``,
the Google Cloud project agy resolved for the signed-in account on its first
run. It travels with the token so an account is never used with another
account's project. A slot without one gets no file, and agy resolves it again.
A value another slot already holds is not saved again: it was left by that
account.

Storage, under ``<backup root>/agy`` and separate from the Claude Code slots:

- ``accounts.json``: the slot numbers, account identities, policy and storage
  directory numbers. Moving accounts changes only this index.
- ``slots/<storage number>/``: each account's token, project and cached quota.
  Removal marks the index entry before deleting this directory so interrupted
  removals are excluded from rotation and can be retried by number.
- ``signin-*/``: the private scratch ``$HOME`` of a ``cswap agy login``.
  A completed login is retained here if it could not be saved.
- ``selected.json``: the identity selected by cswap, recorded before
  publishing the live credential so interrupted publications (including Ctrl-C
  during publication, which may arrive right after publication commits) resume
  on the next agy command or auto tick.
- ``slots/<storage number>/recovered/``: bounded archive (newest 5) of
  divergent or unordered credential generations; superseded generations with a
  strictly earlier expiry for the same account are not archived.

The store and sign-in locks are siblings of the backup root so purge cannot
unlink a lock held by another command. Purge takes the sign-in lock first.
The sign-in lock protects scratch lifetime, and the store lock protects local
state changes. A separate lock beside the live profile also covers quota
collection. It precedes the store lock and is shared across backup roots.
External agy processes do not take this lock.

Reconciliation and token-rotation limits:

- A switch saves the outgoing login, records the chosen slot identity, then
  publishes its project and token. If an external writer brings back another
  managed login, reconcile preserves it before restoring the selected login.
  If the live token carries a different ``refresh_token`` for another saved
  account and is not strictly older than its slot backup, reconcile treats it
  as an intentional direct sign-in: it archives the old backup, updates that
  slot and moves ``selected.json`` to that account instead of reverting it.
- Read-only commands (``list``, ``status``) skip reconciliation when the live
  lock is busy (for example during a 60s ``/quota`` run) and report the drift.
- Google OAuth desktop/CLI refresh tokens generally do not rotate on routine
  access-token refreshes. If a refresh token ever differs from a slot's saved
  copy, cswap logs a warning (without token material or email). If refresh
  tokens do rotate, cswap cannot recover a generation (B2) overwritten by an
  older process (A2) before the next reconcile, or a write racing between
  ``verify_live`` and publication.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from claude_swap import macos_keychain, paths, spawn
from claude_swap.exceptions import ClaudeSwitchError, MigrationError
from claude_swap.fsutil import atomic_write_bytes, sync_directory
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
KEYRING_MARKER_CACHE = Path("cache") / "antigravity-keyring-unavailable"
KEYRING_MARKER_TTL_S = 3600.0
KEYRING_SERVICE = "gemini"
KEYRING_ACCOUNT = "antigravity"
_GO_KEYRING_B64_PREFIX = "go-keyring-base64:"
_FORCE_FILE_ENV = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
_MAX_RECOVERED_PER_SLOT = 5
_SECRET_SERVICE_CACHE_TTL_S = 300.0
# Environment variables in agy 1.5.21 that point it at another state directory
# or project; a scratch sign-in drops them so it cannot reach the real ones.
_REDIRECTING_ENV = ("ANTIGRAVITY_GEMINI_DIR", "ANTIGRAVITY_PROJECT_ID", "GEMINI_DEFAULT_PROJECT")
QUOTA_TIMEOUT_S = 60.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PERCENT_RE = re.compile(r"^(\d+(?:\.\d+)?)%$")
_EMAIL_RE = re.compile(r"[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_QUOTA_GROUPS = {"Gemini Models", "Claude and GPT models"}
_QUOTA_LIMITS = {"Weekly Limit Remaining", "Five Hour Limit Remaining"}
_logger = logging.getLogger("claude-swap")


class AgyError(ClaudeSwitchError):
    """An agy account operation could not be done."""


class AgyLockBusy(AgyError):
    """Another cswap agy command holds a required lock."""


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


def _credential_expiry(data: bytes) -> datetime | None:
    token = _parse_login(data).get("token")
    expiry = token.get("expiry") if isinstance(token, dict) else None
    if not isinstance(expiry, str):
        return None
    try:
        parsed = datetime.fromisoformat(expiry)
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _refresh_token(data: bytes | None) -> str | None:
    token = _parse_login(data).get("token")
    if not isinstance(token, dict):
        return None
    refresh = token.get("refresh_token")
    return refresh.strip() if isinstance(refresh, str) and refresh.strip() else None


def _force_file_storage() -> bool:
    """Whether ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE`` disables keyring in agy."""
    return os.environ.get(_FORCE_FILE_ENV, "").strip().lower() in ("1", "true")


def _is_ssh_session() -> bool:
    return any(os.environ.get(name) for name in ("SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION"))


def _is_container_or_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore").lower()
        if any(marker in cgroup for marker in ("docker", "containerd", "kubepods")):
            return True
    except OSError:
        pass
    try:
        osrelease = Path("/proc/sys/kernel/osrelease").read_text(
            encoding="utf-8", errors="ignore"
        ).lower()
        if "microsoft" in osrelease or "wsl" in osrelease:
            return True
    except OSError:
        pass
    return False


def _linux_dbus_present() -> bool:
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "")
    if addr and addr not in ("none:", "disabled:"):
        return True
    try:
        bus = Path(f"/run/user/{os.getuid()}/bus")
        return stat.S_ISSOCK(bus.stat().st_mode)
    except (AttributeError, OSError):
        return False


def _linux_secret_service_state() -> str:
    """Detect Linux D-Bus Secret Service availability: ``active``, ``absent``, or ``unknown``.

    Mirrors ``codeassistclient.shouldBypassKeyring`` first so headless/SSH/
    container/WSL hosts never spawn a probe. Otherwise performs read-only D-Bus
    ``NameHasOwner`` and ``ListActivatableNames`` queries for
    ``org.freedesktop.secrets`` (catching installed-but-unstarted daemons like
    gnome-keyring) without unlocking or reading any keyring item.
    """
    if not sys.platform.startswith("linux"):
        return "absent"
    if _force_file_storage() or _is_ssh_session() or _is_container_or_wsl():
        return "absent"
    if not _linux_dbus_present():
        return "absent"
    probes = (
        (
            "busctl",
            [
                "busctl", "--user", "--no-pager", "call",
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "NameHasOwner", "s", "org.freedesktop.secrets",
            ],
            "b true",
            [
                "busctl", "--user", "--no-pager", "call",
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "ListActivatableNames",
            ],
        ),
        (
            "dbus-send",
            [
                "dbus-send", "--session", "--dest=org.freedesktop.DBus",
                "--type=method_call", "--print-reply", "/org/freedesktop/DBus",
                "org.freedesktop.DBus.NameHasOwner", "string:org.freedesktop.secrets",
            ],
            "boolean true",
            [
                "dbus-send", "--session", "--dest=org.freedesktop.DBus",
                "--type=method_call", "--print-reply", "/org/freedesktop/DBus",
                "org.freedesktop.DBus.ListActivatableNames",
            ],
        ),
    )
    for binary, owner_cmd, owner_match, activatable_cmd in probes:
        resolved = shutil.which(binary)
        if not resolved:
            continue
        try:
            owner_res = spawn.run(
                [resolved, *owner_cmd[1:]],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        if owner_res.returncode != 0:
            return "unknown"
        if owner_match in owner_res.stdout:
            return "active"
        try:
            act_res = spawn.run(
                [resolved, *activatable_cmd[1:]],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return "unknown"
        if act_res.returncode != 0:
            return "unknown"
        if '"org.freedesktop.secrets"' in act_res.stdout:
            return "active"
        return "absent"
    return "unknown"


def _linux_secret_service_active() -> bool:
    return _linux_secret_service_state() == "active"


def _decode_macos_keychain_token(raw: str) -> bytes:
    """Decode a macOS Keychain value written by ``zalando/go-keyring`` or raw JSON."""
    text = raw
    if len(text) >= 2 and len(text) % 2 == 0 and _HEX_RE.fullmatch(text):
        try:
            hex_bytes = bytes.fromhex(text)
            decoded_text = hex_bytes.decode("utf-8")
            if decoded_text.startswith(_GO_KEYRING_B64_PREFIX):
                text = decoded_text
            else:
                return hex_bytes
        except (ValueError, UnicodeDecodeError):
            pass
    if text.startswith(_GO_KEYRING_B64_PREFIX):
        payload = text[len(_GO_KEYRING_B64_PREFIX):]
        try:
            return base64.b64decode(payload, validate=True)
        except ValueError:
            return raw.encode("utf-8")
    return text.encode("utf-8")


def _encode_macos_keychain_token(data: bytes) -> str:
    """Encode token bytes as ``go-keyring-base64:<std-b64>`` for ``/usr/bin/security``.

    Uses ``zalando/go-keyring``'s native macOS encoding, which contains only
    ``[A-Za-z0-9+/=:-]`` — no quotes, backslashes, whitespace or control chars
    — so ``security -i`` ``-w`` never depends on quote-escaping semantics and
    ``security find-generic-password -w`` returns the exact string verbatim.
    Preserves ``data`` verbatim unless compacting pretty JSON is needed to fit
    within ``security -i``'s stdin line buffer.
    """
    encoded = _GO_KEYRING_B64_PREFIX + base64.b64encode(data).decode("ascii")
    if len(encoded) <= macos_keychain.SECURITY_STDIN_LINE_LIMIT - 128:
        return encoded
    obj = _parse_login(data)
    if obj:
        compact = json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return _GO_KEYRING_B64_PREFIX + base64.b64encode(compact).decode("ascii")
    return encoded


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
    """``agy`` on PATH, else default install locations (including Homebrew on macOS)."""
    found = shutil.which("agy")
    if found:
        return found
    candidates = [Path.home() / ".local" / "bin" / "agy"]
    if sys.platform == "darwin":
        candidates.extend([Path("/opt/homebrew/bin/agy"), Path("/usr/local/bin/agy")])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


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


def _format_utc_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        secret_service_checker: Callable[[], bool] | None = None,
        secret_service_state: Callable[[], str] | None = None,
    ):
        self.backup_dir = backup_dir if backup_dir is not None else paths.get_agy_backup_dir()
        self._uses_default_backup = backup_dir is None
        self.home = home
        self._agy_bin = agy_bin
        self._process_finder = process_finder
        self._secret_service_checker = secret_service_checker
        self._secret_service_state_fn = secret_service_state
        self._secret_service_cache: tuple[tuple, float, str] | None = None

    # -- paths ---------------------------------------------------------------

    @property
    def live_token_path(self) -> Path:
        return paths.get_agy_token_path(self.home)

    @property
    def live_project_path(self) -> Path:
        return paths.get_agy_cli_dir(self.home) / PROJECT_CACHE

    @property
    def live_keyring_marker_path(self) -> Path:
        return paths.get_agy_cli_dir(self.home) / KEYRING_MARKER_CACHE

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
            raise AgyLockBusy(busy)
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

    def _keyring_recently_unavailable(self) -> bool:
        """Whether agy's 1-hour keyring timeout marker is currently active."""
        try:
            st = self.live_keyring_marker_path.stat()
        except OSError:
            return False
        return (time.time() - st.st_mtime) < KEYRING_MARKER_TTL_S

    def _uses_macos_keychain(self) -> bool:
        return (
            sys.platform == "darwin"
            and not _force_file_storage()
            and not self._keyring_recently_unavailable()
        )

    def _linux_secret_service_status(self) -> str:
        """Cached Linux Secret Service state: ``active``, ``absent``, or ``unknown``."""
        if self._secret_service_checker is not None:
            return "active" if self._secret_service_checker() else "absent"
        if self._keyring_recently_unavailable():
            return "absent"
        env_key = (
            sys.platform,
            os.environ.get(_FORCE_FILE_ENV),
            os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
            os.environ.get("SSH_TTY"),
            os.environ.get("SSH_CLIENT"),
            os.environ.get("SSH_CONNECTION"),
        )
        now = time.monotonic()
        cached = self._secret_service_cache
        if cached is not None and cached[0] == env_key and (now - cached[1]) < _SECRET_SERVICE_CACHE_TTL_S:
            return cached[2]
        fn = self._secret_service_state_fn or _linux_secret_service_state
        state = fn()
        self._secret_service_cache = (env_key, now, state)
        return state

    def _is_linux_secret_service_active(self) -> bool:
        return self._linux_secret_service_status() == "active"

    def _require_no_linux_keyring(self, *, allow_keyring: bool = False) -> list[str]:
        state = self._linux_secret_service_status()
        if state == "absent":
            return []
        if state == "unknown":
            msg = (
                "Linux D-Bus session bus is present, but org.freedesktop.secrets could not be "
                "verified; set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 if a keyring daemon is installed."
            )
            _logger.warning(msg)
            return [msg]
        if allow_keyring:
            return [
                "Linux Secret Service (org.freedesktop.secrets) is active; agy prefers "
                "the keyring over the token file unless AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 is set."
            ]
        raise AgyError(
            "Linux Secret Service (org.freedesktop.secrets) is active, so agy prefers "
            "the keyring over the token file. Export AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 "
            "to use file-based switching, or pass --allow-keyring to proceed anyway."
        )

    def _read_live_login(self) -> tuple[bytes | None, str]:
        """Read the active agy login and report which backend held it.

        On macOS (unless ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE`` is set or the
        1-hour timeout marker is active), mirrors
        ``compositeTokenStorage.LoadStoredToken``: Keychain first
        (``service="gemini"``, ``account="antigravity"``), falling back to the
        token file when no Keychain item exists or over SSH when Keychain is
        locked.
        """
        if not self._uses_macos_keychain():
            return _read(self.live_token_path), "file"
        try:
            raw = macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        except macos_keychain.KEYCHAIN_ERRORS as exc:
            if _is_ssh_session():
                return _read(self.live_token_path), "file"
            raise AgyError(
                "Cannot read the agy login from macOS Keychain (locked or unavailable). "
                "Unlock Keychain or set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1."
            ) from exc
        if raw:
            return _decode_macos_keychain_token(raw), "keychain"
        file_token = _read(self.live_token_path)
        if file_token is not None:
            return file_token, "file"
        return None, "keychain"

    def live_email(self) -> str | None:
        self._require_default_live_home()
        token, _ = self._read_live_login()
        return token_email(token)

    @property
    def _selection_path(self) -> Path:
        return self.backup_dir / "selected.json"

    @staticmethod
    def _selection(account: AgyAccount) -> dict:
        return {
            "storageNumber": account.storage_number,
            "slotId": account.slot_id,
            **({"email": account.email} if account.slot_id is None else {}),
        }

    def _read_selection(self) -> dict | None:
        raw = _read(self._selection_path)
        if raw is None:
            return None
        try:
            selected = json.loads(raw)
        except ValueError:
            selected = None
        if not isinstance(selected, dict):
            raise AgyError("Cannot read the selected agy account")
        return selected

    def _write_selection(self, selection: dict | None) -> None:
        if selection is None:
            self._selection_path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(
                self._selection_path, json.dumps(selection).encode("utf-8"), follow_symlinks=False,
            )
        sync_directory(self.backup_dir)

    def _selection_change(
        self, accounts: list[AgyAccount]
    ) -> tuple[AgyAccount, AgyAccount, bytes, str] | None:
        selected = self._read_selection()
        if selected is None:
            return None
        wanted = next((a for a in accounts if self._selection(a) == selected), None)
        if wanted is None:
            return None
        token, backend = self._read_live_login()
        actual = self._by_email(accounts, token_email(token))
        if actual is None:
            return None
        if actual == wanted and token == _read(self._slot_dir(actual.storage_number) / TOKEN_NAME):
            return None
        return wanted, actual, token, backend

    @staticmethod
    def _is_fresh_direct_login(displaced: bytes, backup: bytes | None, owner: AgyAccount) -> bool:
        """Whether ``displaced`` looks like a fresh direct ``agy`` sign-in for ``owner``."""
        if backup is None or not _same(token_email(backup), owner.email):
            return False
        live_rt, saved_rt = _refresh_token(displaced), _refresh_token(backup)
        if live_rt is None or saved_rt is None or live_rt == saved_rt:
            return False
        found, saved = _credential_expiry(displaced), _credential_expiry(backup)
        if found is not None and saved is not None and found < saved:
            return False
        return True

    def reconcile(self, *, wait_idle: bool = False, skip_if_busy: bool = False) -> bool:
        """Repair a managed-account mismatch while preserving the displaced login.

        Returns False only when ``skip_if_busy=True`` and a required lock is
        currently held by another process (for example during ``agy -p /quota``).
        """
        if self._read_selection() is None:
            return True
        self._require_default_live_home()
        if self._selection_change(self.accounts()) is None:
            return True
        try:
            with self._live_locked(), self._locked():
                self._reconcile_locked(self.accounts(), wait_idle=wait_idle)
            return True
        except AgyLockBusy:
            if skip_if_busy:
                return False
            raise

    def _reconcile_locked(self, accounts: list[AgyAccount], *, wait_idle: bool = False) -> None:
        drift = self._selection_change(accounts)
        if drift is None:
            return
        wanted, actual, displaced, live_backend = drift
        if actual == wanted:
            self._rescue_displaced(actual, displaced)
            return
        actual_backup = _read(self._slot_dir(actual.storage_number) / TOKEN_NAME)
        if self._is_fresh_direct_login(displaced, actual_backup, actual):
            self._warn_if_refresh_changed(actual, actual_backup, displaced)
            if actual_backup is not None and actual_backup != displaced:
                self._archive_login(actual, actual_backup)
            self._store_slot(actual.storage_number, displaced, _read(self.live_project_path))
            sync_directory(self._slot_dir(actual.storage_number))
            self._write_selection(self._selection(actual))
            _logger.info(
                "Adopted fresh direct agy sign-in for slot %s (moved selection from slot %s)",
                actual.number, wanted.number,
            )
            return
        token, project = self._saved_login(wanted)
        if wait_idle:
            self._switch_process_warnings(wait_idle=True)
        self._rescue_displaced(actual, displaced)
        if wait_idle:
            self._switch_process_warnings(wait_idle=True)
        self._publish_live(token, project, expected=displaced, backend=live_backend)
        _logger.info("Restored agy slot %s after saving a login from slot %s",
                     wanted.number, actual.number)

    @staticmethod
    def _warn_if_refresh_changed(owner: AgyAccount, saved: bytes | None, candidate: bytes) -> None:
        old_rt, new_rt = _refresh_token(saved), _refresh_token(candidate)
        if old_rt is not None and new_rt is not None and old_rt != new_rt:
            _logger.warning(
                "agy slot %s refresh token differs from saved backup; "
                "concurrent rotation may invalidate the older copy",
                owner.number,
            )

    def _archive_login(self, owner: AgyAccount, data: bytes) -> None:
        folder = self._slot_dir(owner.storage_number) / "recovered"
        self._ensure_dir(folder)
        path = folder / f"{sha256(data).hexdigest()}.json"
        if _read(path) != data:
            atomic_write_bytes(path, data, follow_symlinks=False)
        else:
            try:
                os.utime(path, None)
            except OSError:
                pass
        self._prune_recovered(folder, keep=path, slot_number=owner.number)
        sync_directory(folder)
        sync_directory(folder.parent)

    @staticmethod
    def _prune_recovered(folder: Path, *, keep: Path, slot_number: int) -> None:
        entries: list[tuple[int, str, Path]] = []
        for entry in folder.glob("*.json"):
            if entry == keep:
                continue
            try:
                mtime_ns = entry.stat().st_mtime_ns
            except OSError:
                continue
            entries.append((mtime_ns, entry.name, entry))
        entries.sort(reverse=True)
        stale_entries = entries[_MAX_RECOVERED_PER_SLOT - 1:]
        if not stale_entries:
            return
        for _, _, stale in stale_entries:
            stale.unlink(missing_ok=True)
        _logger.warning(
            "Pruned %d oldest recovered agy login(s) in slot %s (keeping newest %d)",
            len(stale_entries),
            slot_number,
            _MAX_RECOVERED_PER_SLOT,
        )

    def _rescue_displaced(self, owner: AgyAccount, displaced: bytes) -> None:
        path = self._slot_dir(owner.storage_number) / TOKEN_NAME
        backup = _read(path)
        if backup == displaced:
            return
        same_owner = _same(token_email(backup), owner.email)
        old_rt, new_rt = _refresh_token(backup), _refresh_token(displaced)
        same_rt = old_rt is not None and old_rt == new_rt
        if same_owner:
            self._warn_if_refresh_changed(owner, backup, displaced)
        found = _credential_expiry(displaced)
        saved = _credential_expiry(backup) if backup is not None else None
        # Advance the slot on a strictly newer expiry of the same account.
        # Only skip archiving when the refresh token is unchanged (routine
        # access-token refresh); preserve backup if refresh_token differs.
        if same_owner and found is not None and saved is not None and found > saved:
            if not same_rt and backup is not None:
                self._archive_login(owner, backup)
            atomic_write_bytes(path, displaced)
            sync_directory(path.parent)
            return
        # Skip archiving a strictly older access-token copy with the same refresh token.
        if same_owner and found is not None and saved is not None and found < saved and same_rt:
            return
        self._archive_login(owner, displaced)

    def _save_outgoing(self, owner: AgyAccount, token: bytes, project: bytes | None) -> None:
        path = self._slot_dir(owner.storage_number) / TOKEN_NAME
        backup = _read(path)
        if _same(token_email(backup), owner.email) and backup != token:
            self._warn_if_refresh_changed(owner, backup, token)
            old_rt, new_rt = _refresh_token(backup), _refresh_token(token)
            same_rt = old_rt is not None and old_rt == new_rt
            found, saved = _credential_expiry(token), _credential_expiry(backup)
            if found is not None and saved is not None and found < saved:
                if not same_rt:
                    self._archive_login(owner, token)
                return
            if found is None or saved is None or found == saved or not same_rt:
                self._archive_login(owner, backup)
        self._store_slot(owner.storage_number, token, project)
        sync_directory(path.parent)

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

    def rows(self, *, reconcile: bool = False) -> list[dict]:
        """One JSON-ready row per slot, with ``active`` read from the live login.

        Strictly read-only by default (``reconcile=False``) so periodic reads
        (``cswap agy list --json``, menu bar snapshots, external usage plugins)
        never rewrite the live login or bypass ``requireIdle``. Any drift is
        reported via ``selected`` / ``reconcilePending``.
        """
        reconciled = self.reconcile(skip_if_busy=True) if reconcile else False
        accounts = self.accounts()
        live = self.live_email()
        drift = None if reconciled else self._selection_change(accounts)
        pending_wanted = drift[0] if drift is not None and drift[0] != drift[1] else None
        result = []
        for a in accounts:
            row: dict = {"number": a.number, "email": a.email, "active": _same(a.email, live)}
            if a.alias:
                row["alias"] = a.alias
            if pending_wanted is not None and a.number == pending_wanted.number:
                row["selected"] = True
                row["reconcilePending"] = True
            row["usage"] = self.cached_usage_json(a)
            result.append(row)
        return result

    def status(self) -> dict:
        reconciled = self.reconcile(skip_if_busy=True)
        self._require_default_live_home()
        accounts = self.accounts()
        live_token, backend = self._read_live_login()
        live = token_email(live_token)
        has_file = self.live_token_path.exists()
        account = self._by_email(accounts, live)
        pids = self._find_processes()
        drift = None if reconciled else self._selection_change(accounts)
        pending_wanted = drift[0] if drift is not None and drift[0] != drift[1] else None
        state: dict = {
            "loggedIn": live is not None,
            "loginFilePresent": has_file,
            "storageBackend": backend,
            "email": live,
            "number": account.number if account else None,
            "alias": account.alias if account else None,
            "managed": account is not None,
            "runningProcesses": None if pids is None else len(pids),
            "reconcilePending": pending_wanted is not None,
            "selectedNumber": pending_wanted.number if pending_wanted is not None else None,
        }
        ss_state = self._linux_secret_service_status()
        if ss_state == "active":
            state["keyringWarning"] = (
                "Linux Secret Service (org.freedesktop.secrets) is active; agy prefers "
                "the keyring over the token file unless AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 is set."
            )
        elif ss_state == "unknown":
            state["keyringWarning"] = (
                "Linux D-Bus session bus is present, but org.freedesktop.secrets could not be "
                "verified; set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 if a keyring daemon is installed."
            )
        return state

    # -- changes -------------------------------------------------------------

    def add(
        self, alias: str | None = None, *, allow_keyring: bool = False
    ) -> tuple[AgyAccount, bool]:
        """Save the live agy login into its slot, or a new one. Returns (slot, created)."""
        self._require_default_live_home()
        self._require_no_linux_keyring(allow_keyring=allow_keyring)
        normalized = self._check_alias(alias)
        with self._live_locked(), self._locked():
            self._reconcile_locked(self.accounts())
            token, backend = self._read_live_login()
            email = token_email(token)
            if email is None:
                where = (
                    "macOS Keychain or " + str(self.live_token_path)
                    if backend == "keychain"
                    else str(self.live_token_path)
                )
                raise AgyError(
                    f"agy is not signed in (no account in {where}); sign in with agy first"
                )
            selection = self._read_selection()
            account, created = self._save_login(email, token, _read(self.live_project_path), normalized)
            if selection is not None and selection != self._selection(account):
                self._write_selection(self._selection(account))
            return account, created

    def _save_login(
        self, email: str, token: bytes, project: bytes | None, alias: str | None,
        *, from_scratch: bool = False, allow_keyring: bool = False,
    ) -> tuple[AgyAccount, bool]:
        accounts = self._index()
        if alias is not None:
            self._check_alias_free(accounts, alias, email)
        existing = self._by_email(accounts, email)
        if existing is not None and existing.deleting:
            raise AgyError("Finish removing this agy account by slot number before saving it again")
        if from_scratch:
            live_token, live_backend = self._read_live_login()
            live = token_email(live_token)
            if live is None and _same(_identity_email(_parse_login(live_token)), email):
                raise AgyError(
                    "The live agy login for this account is incomplete. Stop agy and move "
                    "the live login file aside before restoring the retained sign-in or retrying"
                )
            if existing is not None or _same(live, email):
                self._require_default_live_home()
            if _same(live, email):
                self._require_no_linux_keyring(allow_keyring=allow_keyring)
                self._switch_process_warnings(wait_idle=True)
                # Publish live first. If the slot update fails, the new login
                # is still live and the next add or switch can save it.
                self._publish_live(token, project, expected=live_token, backend=live_backend)
        if existing is not None:
            if from_scratch:
                self._store_slot(existing.storage_number, token, project, from_scratch=True)
            else:
                self._save_outgoing(existing, token, project)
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

    def _switch_process_warnings(self, *, wait_idle: bool) -> list[str]:
        pids = self._find_processes()
        if pids is None:
            if wait_idle:
                raise AgyProcessesBusy("Could not check for running agy processes with idle-only switching")
            return ["Could not check for running agy processes. Restart existing sessions to ensure they use the selected login."]
        if pids and wait_idle:
            raise AgyProcessesBusy(
                f"{len(pids)} agy process(es) running (PID {', '.join(map(str, pids))}). "
                "Close them before replacing the live login."
            )
        if pids:
            return [
                f"{len(pids)} agy process(es) still running. New sessions can read the "
                "selected login. Restart existing sessions to ensure they use it."
            ]
        return []

    def _saved_login(self, account: AgyAccount) -> tuple[bytes, bytes | None]:
        slot = self._slot_dir(account.storage_number)
        token = _read(slot / TOKEN_NAME)
        if token is None or not _same(token_email(token), account.email):
            raise AgyTargetUnavailable(
                f"The saved login of agy Account {account.number} is missing, incomplete, "
                "or belongs to another account; sign in again with `cswap agy login`"
            )
        return token, _read(slot / PROJECT_NAME)

    def switch(
        self, identifier: str | None = None, *, force: bool = False,
        wait_idle: bool = False,
        expected: tuple[AgyAccount, AgyAccount] | None = None,
        allow_keyring: bool = False,
    ) -> dict:
        """Make a slot the live agy login.

        Records ``selected.json`` before publishing the live login. On a normal
        publication error before replacement, ``selected.json`` is rolled back.
        On ``KeyboardInterrupt`` during publication, ``selected.json`` is
        intentionally left pointing at the target because the signal may have
        arrived right after publication committed; the next agy command or auto
        tick finishes the switch cleanly.
        """
        self._require_default_live_home()
        if force and wait_idle:
            raise AgyError("Choose either --wait-idle or --force")
        keyring_warnings = self._require_no_linux_keyring(allow_keyring=allow_keyring)
        with self._live_locked(), self._locked():
            accounts = self.accounts()
            self._reconcile_locked(accounts, wait_idle=wait_idle)
            target = (
                self.next_account(accounts) if identifier is None
                else self.resolve(identifier, accounts)
            )
            warnings = [*keyring_warnings, *self._switch_process_warnings(wait_idle=wait_idle)]
            live_token, live_backend = self._read_live_login()
            live = token_email(live_token)
            if live_token is not None and live is None:
                if live_backend == "keychain":
                    raise AgyError(
                        "The live agy macOS Keychain item could not be decoded or uses an "
                        "unsupported format; refusing to overwrite it. "
                        "Set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 to use file-based switching instead."
                    )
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
                self._save_outgoing(outgoing, live_token, _read(self.live_project_path))
                self._write_selection(self._selection(target))
                return {"account": target, "changed": False, "warnings": warnings}

            token, project = self._saved_login(target)
            if outgoing is not None:
                self._save_outgoing(outgoing, live_token, _read(self.live_project_path))
            post_warnings = self._switch_process_warnings(wait_idle=wait_idle)
            if post_warnings:
                warnings = [*keyring_warnings, *post_warnings]
            previous = self._read_selection()
            try:
                self._write_selection(self._selection(target))
                publish_warnings = self._publish_live(
                    token, project, expected=live_token, backend=live_backend
                )
            except (AgyError, OSError):
                # A normal publication failure happens before replacement.
                # Leave intent recorded on Ctrl-C, when it may have committed.
                self._write_selection(previous)
                raise
            if publish_warnings:
                warnings = [*warnings, *publish_warnings]
            return {"account": target, "changed": True, "warnings": warnings}

    def _write_live_project(self, project: bytes | None) -> None:
        if project is None:
            self.live_project_path.unlink(missing_ok=True)
        else:
            self.live_project_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(self.live_project_path, project)

    def _publish_live(
        self,
        token: bytes,
        project: bytes | None,
        *,
        expected: bytes | None,
        backend: str | None = None,
    ) -> list[str]:
        if backend is None:
            _, backend = self._read_live_login()
        use_keychain = backend == "keychain" and self._uses_macos_keychain()
        if use_keychain and _is_ssh_session():
            try:
                macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
            except macos_keychain.KEYCHAIN_ERRORS:
                use_keychain = False

        if use_keychain:
            return self._publish_live_keychain(token, project, expected=expected)

        def verify_live() -> None:
            if _read(self.live_token_path) != expected:
                raise AgyError("The live agy login changed during publication; retry")

        previous_project = _read(self.live_project_path)
        self.live_token_path.parent.mkdir(parents=True, exist_ok=True)
        changed_project = False
        try:
            if project != previous_project:
                self._write_live_project(project)
                changed_project = True
            atomic_write_bytes(self.live_token_path, token, before_replace=verify_live)
        except (AgyError, OSError, KeyboardInterrupt) as exc:
            if isinstance(exc, KeyboardInterrupt) and project != previous_project:
                # A signal can arrive just after either rename has committed.
                changed_project = (
                    _read(self.live_token_path) != token
                    and _read(self.live_project_path) == project
                )
            if changed_project and _read(self.live_project_path) == project:
                try:
                    self._write_live_project(previous_project)
                except OSError as e:
                    raise AgyError(
                        "Could not restore the previous agy project cache after a failed switch"
                    ) from e
            raise
        return []

    @staticmethod
    def _restore_keychain_value(previous_raw: str | None) -> bool:
        """Restore the previous macOS Keychain value via hex ``-X`` and verify read-back."""
        try:
            if previous_raw is None:
                macos_keychain.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
                return macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT) is None
            macos_keychain.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, previous_raw)
            return macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT) == previous_raw
        except macos_keychain.KEYCHAIN_ERRORS:
            return False

    def _keychain_verify_failure(
        self, reason: str, previous_raw: str | None, expected: bytes | None
    ) -> AgyError:
        if self._restore_keychain_value(previous_raw):
            return AgyError(f"{reason}; restored previous login")
        previous_owner = self._by_email(self.accounts(), token_email(expected))
        slot_hint = (
            f" (slot {previous_owner.number} still holds the saved token)"
            if previous_owner is not None
            else ""
        )
        return AgyError(
            f"{reason} and restoring the previous Keychain item failed; "
            f"the live agy login may need re-login with `agy`{slot_hint}"
        )

    def _publish_live_keychain(
        self, token: bytes, project: bytes | None, *, expected: bytes | None
    ) -> list[str]:
        encoded = _encode_macos_keychain_token(token)
        stale_file = _read(self.live_token_path)
        previous_project = _read(self.live_project_path)
        changed_project = False
        try:
            try:
                previous_raw = macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
            except macos_keychain.KEYCHAIN_ERRORS as exc:
                raise AgyError(
                    "Cannot read the agy login from macOS Keychain (locked or unavailable). "
                    "Unlock Keychain or set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1."
                ) from exc
            current = _decode_macos_keychain_token(previous_raw) if previous_raw else None
            if current != expected:
                raise AgyError("The live agy login changed during publication; retry")
            if previous_raw is None:
                raise AgyError(
                    "No existing agy Keychain item was found to verify the Keychain encoding format. "
                    "Sign in with `agy` first or set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 to use file storage."
                )
            if not previous_raw.startswith(_GO_KEYRING_B64_PREFIX):
                raise AgyError(
                    "The existing agy macOS Keychain item does not use the expected "
                    f"'{_GO_KEYRING_B64_PREFIX}' encoding; refusing to overwrite it. "
                    "Set AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 to use file-based switching instead."
                )
            if project != previous_project:
                self._write_live_project(project)
                changed_project = True
            try:
                recheck_raw = macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
            except macos_keychain.KEYCHAIN_ERRORS as exc:
                raise AgyError(
                    "Cannot read the agy login from macOS Keychain (locked or unavailable)."
                ) from exc
            recheck = _decode_macos_keychain_token(recheck_raw) if recheck_raw else None
            if recheck != expected or recheck_raw != previous_raw:
                raise AgyError("The live agy login changed during publication; retry")
            try:
                macos_keychain.set_password_stdin_only(KEYRING_SERVICE, KEYRING_ACCOUNT, encoded)
            except macos_keychain.KEYCHAIN_ERRORS as exc:
                raise AgyError(
                    "Could not write the agy login to macOS Keychain (locked, unavailable, or oversized)"
                ) from exc
            # Mandatory read-back verification: ensure macOS `security -i` stored
            # the exact encoded value; on mismatch restore previous_raw and abort.
            try:
                readback = macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
            except macos_keychain.KEYCHAIN_ERRORS as exc:
                raise self._keychain_verify_failure(
                    "Could not verify the agy login written to macOS Keychain",
                    previous_raw,
                    expected,
                ) from exc
            if readback != encoded:
                raise self._keychain_verify_failure(
                    "macOS Keychain write verification failed (read-back mismatch)",
                    previous_raw,
                    expected,
                )
        except (AgyError, OSError, KeyboardInterrupt) as exc:
            if isinstance(exc, KeyboardInterrupt) and project != previous_project:
                try:
                    committed = macos_keychain.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT) == encoded
                except macos_keychain.KEYCHAIN_ERRORS:
                    committed = False
                changed_project = not committed and _read(self.live_project_path) == project
            if changed_project and _read(self.live_project_path) == project:
                try:
                    self._write_live_project(previous_project)
                except OSError as e:
                    raise AgyError(
                        "Could not restore the previous agy project cache after a failed switch"
                    ) from e
            raise

        # Post-publish stale-file cleanup is best-effort: Keychain already holds
        # the new login, so cleanup errors must warn and keep the file rather
        # than rolling back selected.json.
        cleanup_warnings: list[str] = []
        if stale_file is not None:
            try:
                if _read(self.live_token_path) == stale_file:
                    if stale_file == expected or stale_file == token:
                        self.live_token_path.unlink(missing_ok=True)
                    else:
                        file_email = token_email(stale_file)
                        owner = (
                            self._by_email(self.accounts(), file_email)
                            if file_email is not None
                            else None
                        )
                        if owner is not None:
                            slot_bytes = _read(self._slot_dir(owner.storage_number) / TOKEN_NAME)
                            if stale_file != slot_bytes:
                                self._rescue_displaced(owner, stale_file)
                            if _read(self.live_token_path) == stale_file:
                                self.live_token_path.unlink(missing_ok=True)
            except (AgyError, OSError):
                msg = (
                    "Switched macOS Keychain login, but could not archive or remove the "
                    "stale agy token file; keeping the file intact."
                )
                _logger.warning(msg)
                cleanup_warnings.append(msg)
        return cleanup_warnings

    def login(
        self, alias: str | None = None, *, allow_keyring: bool = False
    ) -> tuple[AgyAccount, bool]:
        """Run agy's own sign-in under a scratch ``$HOME`` and save what it stored.

        agy signs in when it starts without a login, so cswap starts plain
        ``agy`` with ``HOME`` pointing at an empty directory,
        ``AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`` set (isolating macOS Keychain
        and Linux Secret Service), and ``DBUS_SESSION_BUS_ADDRESS`` removed.
        After agy exits, save the login into its slot, also replacing the live
        copy if the account is already active. Keep completed logins whose save
        failed in their private scratch directory for recovery.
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
                env.pop("DBUS_SESSION_BUS_ADDRESS", None)
                env[_FORCE_FILE_ENV] = "1"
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
                    if sys.platform == "darwin" and discard:
                        raise AgyError(
                            "No agy sign-in was completed in the scratch profile; nothing was saved "
                            "(if agy wrote to macOS Keychain instead, run `cswap agy add`)"
                        )
                    raise AgyError("No agy sign-in was completed; nothing was saved")
                project = _read(paths.get_agy_cli_dir(scratch) / PROJECT_CACHE)
                with self._live_locked(), self._locked():
                    if not os.environ.get("ANTIGRAVITY_GEMINI_DIR"):
                        if not self._is_linux_secret_service_active() or allow_keyring:
                            self._reconcile_locked(self.accounts(), wait_idle=True)
                    result = self._save_login(
                        email, token, project, normalized,
                        from_scratch=True, allow_keyring=allow_keyring,
                    )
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

    def usage(self, *, allow_keyring: bool = False) -> tuple[AgyAccount | None, str, list[QuotaRow]]:
        """Run ``agy -p /quota`` for the live login. Returns (slot, email, rows).

        Only the live account: reading another one would mean running agy
        with that slot's token, which agy may refresh and rewrite.
        """
        self._require_default_live_home()
        self._require_no_linux_keyring(allow_keyring=allow_keyring)
        with self._live_locked():
            if self._read_selection() is not None:
                with self._locked():
                    self._reconcile_locked(self.accounts())
            attempted_at = time.time()
            account, email, rows = self._usage_locked()
            fetched_at = time.time()
            if account is not None:
                try:
                    with self._locked():
                        self._reconcile_locked(self.accounts())
                        self._record_quota(account, rows, fetched_at=fetched_at)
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
        extra = {"start_new_session": True} if sys.platform != "win32" else {}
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
                    **extra,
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

    def cached_quota_entry(self, account: AgyAccount) -> tuple[list[QuotaRow], str | None]:
        """Return cached Gemini quota rows and UTC ISO ``fetchedAt`` timestamp."""
        path = self._quota_path(account)
        raw = self._read_quota_json(path)
        fetched_at: str | None = None
        if isinstance(raw, dict):
            rows = raw.get("rows")
            if isinstance(raw.get("fetchedAt"), str):
                fetched_at = _reset_time(raw["fetchedAt"])
        elif isinstance(raw, list):
            rows = raw
        else:
            return [], None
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
        if not result:
            return [], None
        if fetched_at is None:
            try:
                mtime = path.stat().st_mtime
                if mtime > 0:
                    fetched_at = _format_utc_ts(mtime)
            except OSError:
                pass
        return result, fetched_at

    def cached_quota(self, account: AgyAccount) -> list[QuotaRow]:
        rows, _ = self.cached_quota_entry(account)
        return rows

    def cached_usage_json(self, account: AgyAccount) -> dict | None:
        """Cached Gemini 5-hour and weekly quota for ``cswap agy list --json``."""
        rows, fetched_at = self.cached_quota_entry(account)
        if not rows:
            return None
        by_limit = {row.limit: row for row in rows}
        usage: dict = {"fetchedAt": fetched_at}
        five_hour = by_limit.get("Five Hour Limit Remaining")
        if five_hour is not None:
            usage["fiveHour"] = {
                "usedPercent": five_hour.used_percent,
                "resetsAt": five_hour.resets_at,
            }
        weekly = by_limit.get("Weekly Limit Remaining")
        if weekly is not None:
            usage["weekly"] = {
                "usedPercent": weekly.used_percent,
                "resetsAt": weekly.resets_at,
            }
        return usage if ("fiveHour" in usage or "weekly" in usage) else None

    def _record_quota(
        self, account: AgyAccount, rows: list[QuotaRow], *, fetched_at: float | None = None
    ) -> None:
        # Resolve again after the subprocess. A move keeps the same storage
        # directory, while deletion or replacement invalidates this observation.
        current = self._by_email(self.accounts(), account.email)
        if current is not None and (
            current.storage_number, current.slot_id
        ) == (account.storage_number, account.slot_id):
            gemini = [row.to_json() for row in rows if row.group == "Gemini Models"]
            ts = time.time() if fetched_at is None else fetched_at
            payload = {
                "fetchedAt": _format_utc_ts(ts),
                "rows": gemini,
            }
            self._write_quota_json(self._quota_path(current), payload)

    def auto_snapshot(
        self, *, now: float, interval: float, dry_run: bool, wait_idle: bool = False
    ) -> tuple[AgyAccount | None, list[AgyAccount], bool]:
        """Refresh only the managed live login, with one attempt per interval.

        Reserve before fetching so a failed subprocess or a restarted loop
        still backs off. The live lock spans the fetch. The store lock covers
        only reservation and persistence. Returns ``(active, accounts, fetched)``.
        """
        if not dry_run:
            self._require_no_linux_keyring()
            self.reconcile(wait_idle=wait_idle)
        accounts = self.accounts()
        active = self._by_email(accounts, self.live_email()) if accounts else None
        if dry_run:
            drift = self._selection_change(accounts) if accounts else None
            return drift[0] if drift is not None else active, accounts, False
        if active is None or not self._poll_due(now, interval):
            return active, accounts, False
        with self._live_locked():
            with self._locked():
                accounts = self.accounts()
                self._reconcile_locked(accounts, wait_idle=wait_idle)
                active = self._by_email(accounts, self.live_email())
                if active is None or not self._poll_due(now, interval):
                    return active, accounts, False
                self._write_quota_json(self._poll_path, now)
            checked, _, rows = self._usage_locked()
            with self._locked():
                accounts = self.accounts()
                self._reconcile_locked(accounts, wait_idle=wait_idle)
                if checked is not None:
                    self._record_quota(checked, rows, fetched_at=now)
                return self._by_email(accounts, self.live_email()), accounts, True

    def _poll_due(self, now: float, interval: float) -> bool:
        last = self._read_quota_json(self._poll_path)
        if type(last) not in (int, float) or not 0 <= last <= now:
            return True
        return now - last >= interval
