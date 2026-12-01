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

- ``accounts.json``: the slots (number, email, alias, when added).
- ``slots/<num>/oauth-token`` and ``slots/<num>/default_project_id.txt``:
  each slot's copies, 0600.
- ``.lock``: held for every change to the above and to the live login.
- ``signin-*/``: the scratch ``$HOME`` of a ``cswap agy login``, present
  only while one runs.

A switch, under the lock: refuse while an agy process runs (it would write
its own login back over the new one at its next refresh) unless forced; copy
the live login into the slot whose email it carries, so a refreshed or
rotated token is not lost; write the target slot's token over the live file
by temp file and rename; replace or remove the live project cache. A live
login whose account has no slot is never overwritten: it would be the only
copy.

Which account is active is read from the live file on every call, never
stored, so a sign-in done with agy itself is reported as it is.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from claude_swap import paths, spawn
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.fsutil import atomic_write_bytes
from claude_swap.locking import FileLock
from claude_swap.models import normalize_alias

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


class AgyError(ClaudeSwitchError):
    """An agy account operation could not be done."""


@dataclass
class AgyAccount:
    number: int
    email: str
    alias: str | None = None
    added_at: str | None = None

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


def token_email(data: bytes | None) -> str | None:
    """The ``id_token_email`` of an agy login file, or None if it has none."""
    if not data:
        return None
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return None
    email = obj.get("id_token_email") if isinstance(obj, dict) else None
    if isinstance(email, str) and email.strip():
        return email.strip()
    return None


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
        return []
    try:
        result = spawn.run(
            ["ps", "-A", "-o", "pid=,comm="],
            capture_output=True,
            text=True,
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
        if not match:
            continue
        rows.append(QuotaRow(group, limit, float(match.group(1)), _reset_time(resets)))
    return rows


def _reset_time(value: str) -> str | None:
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if when.timestamp() <= 0:
        return None
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _sigint_to_child():
    """Let Ctrl-C reach only the child: quitting agy must not abort cswap."""
    try:
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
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

    @contextmanager
    def _locked(self):
        self._ensure_dir(self.backup_dir)
        lock = FileLock(self.backup_dir / ".lock", timeout=10.0)
        if not lock.acquire():
            raise AgyError("Another cswap agy command is running; try again")
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _ensure_dir(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(path, 0o700)

    def accounts(self) -> list[AgyAccount]:
        try:
            raw = json.loads(self.accounts_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as e:
            raise AgyError(f"Cannot read {self.accounts_path}: {e}") from e
        result = []
        for entry in raw.get("accounts", []) if isinstance(raw, dict) else []:
            try:
                result.append(
                    AgyAccount(
                        number=int(entry["number"]),
                        email=str(entry["email"]),
                        alias=entry.get("alias"),
                        added_at=entry.get("addedAt"),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(result, key=lambda a: a.number)

    def _save_accounts(self, accounts: list[AgyAccount]) -> None:
        payload = {
            "version": SCHEMA_VERSION,
            "accounts": [
                {
                    "number": a.number,
                    "email": a.email,
                    "alias": a.alias,
                    "addedAt": a.added_at,
                }
                for a in sorted(accounts, key=lambda a: a.number)
            ],
        }
        self._ensure_dir(self.backup_dir)
        atomic_write_bytes(
            self.accounts_path, (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        )

    def _store_slot(self, number: int, token: bytes, project: bytes | None) -> None:
        """Write a slot's token, and its project unless another slot holds it.

        A project id belongs to one account, so one another slot already has
        is a leftover from that account, not this one's.
        """
        if project is not None:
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

    # -- lookups -------------------------------------------------------------

    def live_email(self) -> str | None:
        return token_email(_read(self.live_token_path))

    def resolve(self, identifier: str, accounts: list[AgyAccount] | None = None) -> AgyAccount:
        """The slot named by number, alias or email."""
        accounts = self.accounts() if accounts is None else accounts
        ident = identifier.strip()
        for account in accounts:
            if ident.isdigit() and account.number == int(ident):
                return account
            if account.alias and account.alias == ident.lower():
                return account
            if _same(account.email, ident):
                return account
        raise AgyError(f"No agy account matches '{identifier}' (see `cswap agy list`)")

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
        normalized = self._check_alias(alias)
        with self._locked():
            token = _read(self.live_token_path)
            email = token_email(token)
            if email is None:
                raise AgyError(
                    "agy is not signed in (no account in "
                    f"{self.live_token_path}); sign in with agy first"
                )
            return self._save_login(email, token, _read(self.live_project_path), normalized)

    def _save_login(
        self, email: str, token: bytes, project: bytes | None, alias: str | None
    ) -> tuple[AgyAccount, bool]:
        accounts = self.accounts()
        if alias is not None:
            self._check_alias_free(accounts, alias, email)
        existing = self._by_email(accounts, email)
        if existing is not None:
            self._store_slot(existing.number, token, project)
            if alias is not None and existing.alias != alias:
                existing.alias = alias
                self._save_accounts(accounts)
            return existing, False
        number = max((a.number for a in accounts), default=0) + 1
        account = AgyAccount(
            number=number,
            email=email,
            alias=alias,
            added_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        self._store_slot(number, token, project)
        self._save_accounts([*accounts, account])
        return account, True

    @staticmethod
    def _check_alias(alias: str | None) -> str | None:
        if alias is None:
            return None
        try:
            return normalize_alias(alias)
        except ValueError as e:
            raise AgyError(str(e)) from e

    @staticmethod
    def _check_alias_free(accounts: list[AgyAccount], alias: str, email: str | None) -> None:
        for a in accounts:
            if a.alias == alias and not _same(a.email, email):
                raise AgyError(f"Alias '{alias}' is already used by agy {a.label()}")

    def set_alias(self, identifier: str, alias: str | None) -> AgyAccount:
        normalized = self._check_alias(alias)
        with self._locked():
            accounts = self.accounts()
            account = self.resolve(identifier, accounts)
            if normalized is not None:
                self._check_alias_free(accounts, normalized, account.email)
            account.alias = normalized
            self._save_accounts(accounts)
            return account

    def remove(self, identifier: str) -> AgyAccount:
        """Forget a slot. The live agy login is left as it is."""
        with self._locked():
            accounts = self.accounts()
            account = self.resolve(identifier, accounts)
            self._save_accounts([a for a in accounts if a.number != account.number])
            shutil.rmtree(self._slot_dir(account.number), ignore_errors=True)
            return account

    def next_account(self) -> AgyAccount:
        """The slot after the live one, wrapping round; the first if none is live."""
        accounts = self.accounts()
        if not accounts:
            raise AgyError("No agy accounts saved yet (`cswap agy add`)")
        current = self._by_email(accounts, self.live_email())
        if current is None:
            return accounts[0]
        index = accounts.index(current)
        return accounts[(index + 1) % len(accounts)]

    def switch(self, identifier: str | None = None, *, force: bool = False) -> dict:
        """Make a slot the live agy login. See the module docstring for the steps."""
        target = self.next_account() if identifier is None else self.resolve(identifier)
        warnings: list[str] = []
        pids = self._find_processes()
        if pids is None and not force:
            raise AgyError(
                "Could not check for running agy processes; close agy and "
                "retry, or pass --force"
            )
        if pids and not force:
            raise AgyError(
                f"{len(pids)} agy process(es) running (PID {', '.join(map(str, pids))}). "
                "agy writes its login back when it refreshes, which would undo the "
                "switch. Close them first, or pass --force."
            )
        if pids:
            warnings.append(
                f"{len(pids)} agy process(es) still running; they keep the old "
                "account and may write it back. Restart them."
            )

        with self._locked():
            accounts = self.accounts()
            target = self.resolve(str(target.number), accounts)
            live_token = _read(self.live_token_path)
            live = token_email(live_token)
            if live_token is not None and live is None:
                raise AgyError(
                    f"The live agy login ({self.live_token_path}) names no account, "
                    "so it cannot be saved before it is replaced. Move it aside first."
                )
            outgoing = self._by_email(accounts, live)
            if live is not None and outgoing is None:
                raise AgyError(
                    "The account agy is signed in to has no slot, and switching would "
                    "discard its only copy. Save it first with `cswap agy add`."
                )
            if outgoing is not None:
                self._store_slot(outgoing.number, live_token, _read(self.live_project_path))
            if outgoing is not None and outgoing.number == target.number:
                return {"account": target, "changed": False, "warnings": warnings}

            slot = self._slot_dir(target.number)
            token = _read(slot / TOKEN_NAME)
            if token is None or not _same(token_email(token), target.email):
                raise AgyError(
                    f"The saved login of agy {target.label()} is missing or belongs "
                    "to another account; sign in again with `cswap agy login`"
                )
            self.live_token_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(self.live_token_path, token)

            project = _read(slot / PROJECT_NAME)
            try:
                if project is not None:
                    self.live_project_path.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_bytes(self.live_project_path, project)
                else:
                    self.live_project_path.unlink(missing_ok=True)
            except OSError as e:
                warnings.append(f"Could not update {self.live_project_path}: {e}")
            return {"account": target, "changed": True, "warnings": warnings}

    def login(self, alias: str | None = None) -> tuple[AgyAccount, bool]:
        """Run agy's own sign-in under a scratch ``$HOME`` and save what it stored.

        agy signs in when it starts without a login, so cswap starts plain
        ``agy`` with ``HOME`` pointing at an empty directory; the live login
        and the real ``~/.gemini`` are not touched. Once the user has signed
        in and quit agy, the login it wrote there is saved into the slot of
        its account (or a new one) and the directory is deleted. A new slot
        is not made live.
        """
        normalized = self._check_alias(alias)
        agy = self.agy_bin()
        self._ensure_dir(self.backup_dir)
        scratch = Path(tempfile.mkdtemp(prefix="signin-", dir=self.backup_dir))
        try:
            env = dict(os.environ)
            for name in _REDIRECTING_ENV:
                env.pop(name, None)
            env["HOME"] = str(scratch)
            env["USERPROFILE"] = str(scratch)
            with _sigint_to_child():
                subprocess.run([agy], cwd=scratch, env=env, check=False)
            token = _read(paths.get_agy_token_path(scratch))
            email = token_email(token)
            if email is None:
                raise AgyError("No agy sign-in was completed; nothing was saved")
            project = _read(paths.get_agy_cli_dir(scratch) / PROJECT_CACHE)
            with self._locked():
                return self._save_login(email, token, project, normalized)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    # -- usage ---------------------------------------------------------------

    def usage(self) -> tuple[AgyAccount | None, str, list[QuotaRow]]:
        """Run ``agy -p /quota`` for the live login. Returns (slot, email, rows).

        Only the live account: reading another one would mean running agy
        with that slot's token, which agy may refresh and rewrite.
        """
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
                    timeout=QUOTA_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired as e:
                raise AgyError(f"agy -p /quota timed out after {QUOTA_TIMEOUT_S:.0f}s") from e
            except OSError as e:
                raise AgyError(f"Could not run agy: {e}") from e
        if result.returncode == 2:
            raise AgyError("agy /quota is not available for API key logins")
        if result.returncode != 0:
            raise AgyError(f"agy -p /quota failed (exit code {result.returncode})")
        rows = parse_quota(result.stdout)
        if not rows:
            raise AgyError("Could not read the agy /quota output")
        return account, email, rows
