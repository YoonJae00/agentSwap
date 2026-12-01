"""Path resolution for Claude Code config and credential files.

Mirrors claude-code's own resolution so cswap reads and writes the same files
claude-code does. Key rules (from claude-code source):

- Config home: ``CLAUDE_CONFIG_DIR`` if set, else ``~/.claude``.
- Global config: ``<config_home>/.config.json`` (legacy) if it is a regular
  file that is non-empty, or empty and writable with no ``.claude.json`` (the
  rule of claude-code 2.1.299), otherwise
  ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``. Note the asymmetry:
  ``.claude.json`` sits at homedir by default, not inside ``.claude/``.
- Credentials: ``.credentials.json`` in the secure-storage directory, which is
  ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` when that is defined (empty means
  ``~/.claude``) and the config home otherwise.

Also resolves the cswap backup root, which on Linux/WSL follows the XDG Base
Directory Specification (``$XDG_DATA_HOME/claude-swap``) and falls back to the
legacy ``~/.claude-swap-backup`` on macOS/Windows.

References:
- claude-code utils/env.ts getGlobalClaudeFile
- claude-code utils/secureStorage/plainTextStorage.ts getStoragePath
- XDG Base Directory Specification: https://specifications.freedesktop.org/basedir-spec/basedir-spec-latest.html
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
from hashlib import file_digest
from pathlib import Path

from claude_swap.exceptions import MigrationError
from claude_swap.fsutil import atomic_write_bytes
from claude_swap.locking import FileLock
from claude_swap.models import Platform

LEGACY_BACKUP_DIRNAME = ".claude-swap-backup"


def get_claude_config_home() -> Path:
    """Return the Claude config home directory (CLAUDE_CONFIG_DIR or ~/.claude)."""
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return Path(env)
    return Path.home() / ".claude"


def _pick_global_config(legacy: Path, global_cfg: Path) -> Path:
    """Claude Code 2.1.299's choice between ``.config.json`` and ``.claude.json``."""
    try:
        st = legacy.stat()  # follows symlinks; an error makes the global file win
    except OSError:
        return global_cfg
    if stat.S_ISREG(st.st_mode) and (
        st.st_size > 0 or (st.st_mode & 0o222 and not os.path.exists(global_cfg))
    ):
        return legacy
    return global_cfg


def get_global_config_path() -> Path:
    """Return the path to the global Claude config file.

    Returns the legacy ``<config_home>/.config.json`` if Claude Code would use
    it (see :func:`_pick_global_config`), else
    ``(CLAUDE_CONFIG_DIR || $HOME)/.claude.json``.
    """
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(env) if env else Path.home()
    return _pick_global_config(
        get_claude_config_home() / ".config.json", base / ".claude.json"
    )


def get_default_claude_config_home() -> Path:
    """Return the *default* profile's config home, ignoring ``CLAUDE_CONFIG_DIR``.

    ``_read_capture_credentials`` has to tell an env var that names the default
    profile from one that names another, since only the former's credential is
    the active store's.
    """
    return Path.home() / ".claude"


def get_default_global_config_path() -> Path:
    """Return the global config path of the *default* profile.

    Same legacy fallback as :func:`get_global_config_path`, but deliberately
    ignores ``CLAUDE_CONFIG_DIR``: callers that mirror the user's real profile
    (session sharing) must not source from another session when invoked from
    inside one.
    """
    return _pick_global_config(
        get_default_claude_config_home() / ".config.json", Path.home() / ".claude.json"
    )


def get_credentials_path() -> Path:
    """Return the path to the Claude credentials file.

    Claude Code (2.1.322) keeps the file in its secure-storage directory:
    ``CLAUDE_SECURESTORAGE_CONFIG_DIR`` when that is defined, where an empty
    value selects the default profile's ``~/.claude``, and the config home
    otherwise. Its Keychain item is named from the same variable (see
    ``credentials._active_oauth_keychain_services``), so the file and the item
    always belong to one profile.
    """
    secure_env = os.environ.get("CLAUDE_SECURESTORAGE_CONFIG_DIR")
    if secure_env is None:
        return get_claude_config_home() / ".credentials.json"
    secure_home = Path(secure_env) if secure_env else get_default_claude_config_home()
    return secure_home / ".credentials.json"


def get_legacy_backup_root() -> Path:
    """Return the legacy (pre-XDG) backup root: ``~/.claude-swap-backup``."""
    return Path.home() / LEGACY_BACKUP_DIRNAME


def get_backup_root() -> Path:
    """Return the cswap backup root for the current platform.

    Linux/WSL: ``$XDG_DATA_HOME/claude-swap`` (default ``~/.local/share/claude-swap``).
    macOS/Windows/unknown: ``~/.claude-swap-backup`` (legacy layout).

    Per the XDG spec, ``$XDG_DATA_HOME`` is ignored when unset, empty, or
    non-absolute. A leading ``~`` is expanded so values like ``~/data`` set
    via systemd unit files or Dockerfiles (which don't get shell expansion)
    still work.
    """
    if Platform.detect() in (Platform.LINUX, Platform.WSL):
        xdg = os.environ.get("XDG_DATA_HOME", "")
        if xdg:
            xdg_path = Path(os.path.expanduser(xdg))
            if xdg_path.is_absolute():
                return xdg_path / "claude-swap"
        return Path.home() / ".local" / "share" / "claude-swap"
    return get_legacy_backup_root()


def get_agy_cli_dir(home: Path | None = None) -> Path:
    """Return the Antigravity CLI (``agy``) state directory.

    ``~/.gemini/antigravity-cli``, where agy 1.5.21 on Linux keeps its login
    (``antigravity-oauth-token``) and its ``cache/``. ``home`` stands in for
    ``$HOME``, for a scratch profile.
    """
    return (home if home is not None else Path.home()) / ".gemini" / "antigravity-cli"


def get_agy_token_path(home: Path | None = None) -> Path:
    """Return the file agy keeps its OAuth login in."""
    return get_agy_cli_dir(home) / "antigravity-oauth-token"


def get_agy_backup_dir() -> Path:
    """Return where cswap keeps its agy account slots: ``<backup root>/agy``."""
    return get_backup_root() / "agy"


# Names that any prior cswap run may have created in the backup root without
# user data being present (logger output, update-check + usage cache). The
# migration treats a target containing only these as effectively empty, since
# wiping them loses no real state.
_THROWAWAY_NAMES = {"cache"}
_THROWAWAY_PREFIXES = ("claude-swap.log",)


def _target_has_meaningful_data(target: Path) -> bool:
    """Return True if target contains anything beyond throwaway artifacts."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    for entry in entries:
        if entry.name in _THROWAWAY_NAMES:
            continue
        if any(entry.name.startswith(p) for p in _THROWAWAY_PREFIXES):
            continue
        return True
    return False


def _wipe_throwaway_artifacts(target: Path) -> None:
    """Remove cache dir / log files so the legacy backup can land on target."""
    try:
        entries = list(target.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    target.rmdir()


def migration_flag_for(target: Path) -> Path:
    """Return the migration phase file beside the backup root."""
    return target.parent / f".{target.name}.migrating"


_VERIFIED_COPY = b"verified-copy\n"


def migrate_legacy_backup_dir(target: Path) -> bool:
    """Move the legacy backup directory to ``target`` if needed.

    A sibling lock serializes moves. A same-filesystem move is a rename.
    Across filesystems, copy to a sibling directory, verify it against the
    source, then record that it is ready and rename it onto the destination.
    After publication, the phase file directs retries to finish source cleanup
    and preserve the published copy.

    An empty phase file can also come from a move without a verified copy.
    Preserve destination slot data in that ambiguous state. Without a phase
    file, a destination holding anything beyond caches and logs is a collision.
    Returns True when this call moves data or finishes source cleanup.
    """
    legacy = get_legacy_backup_root()
    try:
        same_path = legacy.resolve() == target.resolve()
    except OSError:
        same_path = legacy == target
    if same_path:
        return False

    flag = migration_flag_for(target)

    if not legacy.exists() and not flag.exists():
        return False

    lock = FileLock(flag.with_suffix(".migration.lock"))
    try:
        if not lock.acquire():
            raise MigrationError("Another backup migration is running; try again")
        return _migrate_pending_legacy(legacy, target, flag)
    except OSError as exc:
        raise MigrationError(f"Migration of {legacy} → {target} failed: {exc}") from exc
    finally:
        lock.release()


def _migrate_pending_legacy(legacy: Path, target: Path, flag: Path) -> bool:
    staged = flag.with_suffix(".migration-copy")
    if flag.exists() and flag.read_bytes() == _VERIFIED_COPY:
        return _finish_cross_device_move(legacy, target, staged, flag)

    if not legacy.exists():
        flag.unlink(missing_ok=True)
        return False

    if flag.exists():
        if any(os.path.lexists(target / name) for name in ("agy", "configs", "credentials")):
            raise MigrationError(
                f"Interrupted migration from {legacy} found account data in {target}. "
                "Both backups were kept for recovery."
            )
        if target.exists():
            shutil.rmtree(target)
    elif target.exists():
        if _target_has_meaningful_data(target):
            raise MigrationError(
                f"Both legacy ({legacy}) and new ({target}) backup paths exist. "
                f"Refusing to merge or overwrite — inspect both and remove the "
                f"stale one manually before re-running."
            )
        _wipe_throwaway_artifacts(target)

    target.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()
    if os.path.lexists(staged):
        shutil.rmtree(staged)
    try:
        legacy.rename(target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copytree(legacy, staged, symlinks=True)
        _verify_backup_copy(legacy, staged)
        atomic_write_bytes(flag, _VERIFIED_COPY)
        return _finish_cross_device_move(legacy, target, staged, flag)
    flag.unlink()
    return True


def _verify_backup_copy(source: Path, copied: Path) -> None:
    """Check the staged tree and flush it before allowing source removal."""
    originals = {entry.name: entry for entry in source.iterdir()}
    if originals.keys() != {entry.name for entry in copied.iterdir()}:
        raise OSError(errno.EIO, "Staged backup does not match the source")
    for name, original in originals.items():
        destination = copied / name
        if original.is_symlink() and destination.is_symlink():
            if os.readlink(original) == os.readlink(destination):
                continue
        elif not original.is_symlink() and not destination.is_symlink():
            if original.is_dir() and destination.is_dir():
                _verify_backup_copy(original, destination)
                continue
            if original.is_file() and destination.is_file():
                with original.open("rb") as src, destination.open("rb") as dst:
                    if file_digest(src, "sha256").digest() == file_digest(dst, "sha256").digest():
                        if os.name != "nt":
                            os.fsync(dst.fileno())
                        continue
        raise OSError(errno.EIO, "Staged backup does not match the source")
    _sync_migration_directory(copied)


def _sync_migration_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _finish_cross_device_move(legacy: Path, target: Path, staged: Path, flag: Path) -> bool:
    publish = os.path.lexists(staged)
    if publish:
        if os.path.lexists(target) or staged.is_symlink() or not staged.is_dir():
            raise MigrationError("Unexpected backup paths during migration. Both backups were kept.")
        staged.rename(target)
    elif target.is_symlink() or not target.is_dir():
        raise MigrationError("Could not locate the verified backup. The legacy backup was kept.")

    # Make the publication and its phase durable before deleting anything.
    _sync_migration_directory(target.parent)
    cleanup = os.path.lexists(legacy)
    if cleanup:
        if legacy.is_symlink():
            legacy.unlink()
        else:
            shutil.rmtree(legacy)
    _sync_migration_directory(legacy.parent)
    flag.unlink()
    return publish or cleanup
