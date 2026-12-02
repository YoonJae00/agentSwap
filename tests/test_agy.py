"""Tests for the agy (Antigravity CLI) account slots and `cswap agy`."""

from __future__ import annotations

import base64
import json
import os
import stat
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from claude_swap import agy as agy_module, cli, paths
from claude_swap.agy import AgyError, AgyManager, QuotaRow, parse_quota, token_email
from claude_swap.agy_autoswitch import AgyAutoSwitch
from claude_swap.autoswitch import TickOutcome
from claude_swap.exceptions import MigrationError
from claude_swap.models import Platform
from claude_swap.settings import AgyAutoSwitchSettings, set_setting
from claude_swap.switcher import ClaudeAccountSwitcher

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake agy is a POSIX script")


def _token(
    email: str,
    secret: str,
    expiry: str = "2026-12-01T00:00:00Z",
    *,
    refresh: str | None = None,
) -> bytes:
    return json.dumps(
        {
            "token": {
                "access_token": f"access-{secret}",
                "token_type": "Bearer",
                "refresh_token": f"refresh-{secret if refresh is None else refresh}",
                "expiry": expiry,
                "expires_in": 3599,
            },
            "auth_method": "oauth",
            "id_token_email": email,
        }
    ).encode()


def _sign_in(home: Path, email: str, secret: str, project: str | None = None) -> None:
    token_path = paths.get_agy_token_path(home)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_bytes(_token(email, secret))
    if project is not None:
        cache = paths.get_agy_cli_dir(home) / "cache" / "default_project_id.txt"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(project)


def _live(home: Path) -> bytes:
    return paths.get_agy_token_path(home).read_bytes()


def _project(home: Path) -> Path:
    return paths.get_agy_cli_dir(home) / "cache" / "default_project_id.txt"


@pytest.fixture
def manager(temp_home):
    return AgyManager(home=temp_home, process_finder=lambda: [])


def _two_accounts(manager, home):
    _sign_in(home, "a@example.com", "A1", project="proj-a")
    manager.add(alias="work")
    _sign_in(home, "b@example.com", "B1")
    manager.add()


def test_token_email_reads_identity_and_rejects_garbage():
    assert token_email(_token("a@example.com", "x")) == "a@example.com"
    assert token_email(b"{}") is None
    assert token_email(b"not json") is None
    assert token_email(None) is None
    assert token_email(b'{"id_token_email": "  "}') is None


def test_parse_quota_reads_rows_and_drops_epoch_resets():
    out = (
        "\x1b[1mGemini Models\tWeekly Limit Remaining\t49%\t2026-12-08T07:10:49Z\x1b[0m\n"
        "Gemini Models\tFive Hour Limit Remaining\t0%\t2026-12-01T17:55:00Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
        "some other line\n"
    )
    rows = parse_quota(out)
    assert [(r.group, r.limit, r.remaining_percent) for r in rows] == [
        ("Gemini Models", "Weekly Limit Remaining", 49.0),
        ("Gemini Models", "Five Hour Limit Remaining", 0.0),
        ("Claude and GPT models", "Weekly Limit Remaining", 100.0),
    ]
    assert rows[0].used_percent == 51.0
    assert rows[1].resets_at == "2026-12-01T17:55:00Z"
    assert rows[2].resets_at is None


def test_add_saves_live_login_in_a_private_slot(manager, temp_home):
    _sign_in(temp_home, "a@example.com", "A1", project="proj-a")
    account, created = manager.add(alias="Work")
    assert created and account.number == 1 and account.alias == "work"

    slot = manager.backup_dir / "slots" / "1"
    assert (slot / "oauth-token").read_bytes() == _live(temp_home)
    assert (slot / "default_project_id.txt").read_text() == "proj-a"
    if sys.platform != "win32":
        assert stat.S_IMODE((slot / "oauth-token").stat().st_mode) == 0o600
        assert stat.S_IMODE(manager.backup_dir.stat().st_mode) == 0o700
    # The slot list holds no token material.
    assert "A1" not in manager.accounts_path.read_text()

    _sign_in(temp_home, "A@example.com", "A2")
    again, created = manager.add()
    assert not created and again.number == 1
    assert (slot / "oauth-token").read_bytes() == _live(temp_home)
    assert len(manager.accounts()) == 1


def test_add_without_a_login_fails(manager):
    with pytest.raises(AgyError, match="not signed in"):
        manager.add()


def test_switch_saves_outgoing_login_and_swaps_project_cache(manager, temp_home):
    _two_accounts(manager, temp_home)
    # b is live now; the project cache still holds a's project on disk.
    _project(temp_home).write_text("proj-a")
    # agy rotated b's token after it was added.
    _sign_in(temp_home, "b@example.com", "B2")

    result = manager.switch("work")
    assert result["changed"] and result["account"].email == "a@example.com"
    assert token_email(_live(temp_home)) == "a@example.com"
    assert _project(temp_home).read_text() == "proj-a"
    slot_b = manager.backup_dir / "slots" / "2"
    assert b"B2" in (slot_b / "oauth-token").read_bytes()

    manager.switch("b@example.com")
    assert b"B2" in _live(temp_home)
    # b has no project of its own; agy resolves it again.
    assert not _project(temp_home).exists()
    assert [r["active"] for r in manager.rows()] == [False, True]


def test_switch_without_target_rotates(manager, temp_home):
    _two_accounts(manager, temp_home)
    assert manager.switch()["account"].number == 1
    assert manager.switch()["account"].number == 2


def test_switch_to_live_account_changes_nothing(manager, temp_home):
    _two_accounts(manager, temp_home)
    before = _live(temp_home)
    result = manager.switch("2")
    assert not result["changed"]
    assert _live(temp_home) == before


def test_switch_allows_running_agy_by_default_and_can_require_idle(temp_home):
    manager = AgyManager(home=temp_home, process_finder=lambda: [4242])
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="4242"):
        manager.switch("1", wait_idle=True)
    assert token_email(_live(temp_home)) == "b@example.com"

    result = manager.switch("1")
    assert result["changed"] and result["warnings"]
    assert token_email(_live(temp_home)) == "a@example.com"


def test_wait_idle_refuses_when_processes_cannot_be_listed(temp_home):
    manager = AgyManager(home=temp_home, process_finder=lambda: None)
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="Could not check"):
        manager.switch("1", wait_idle=True)


def test_switch_never_overwrites_an_unsaved_login(manager, temp_home):
    _two_accounts(manager, temp_home)
    _sign_in(temp_home, "c@example.com", "C1")
    with pytest.raises(AgyError, match="cswap agy add"):
        manager.switch("1", force=True)
    assert b"C1" in _live(temp_home)

    paths.get_agy_token_path(temp_home).write_bytes(b"{}")
    with pytest.raises(AgyError, match="names no account"):
        manager.switch("1")


def test_switch_when_logged_out_installs_target(manager, temp_home):
    _two_accounts(manager, temp_home)
    paths.get_agy_token_path(temp_home).unlink()
    manager.switch("1")
    assert token_email(_live(temp_home)) == "a@example.com"


def test_switch_rejects_a_slot_holding_another_account(manager, temp_home):
    _two_accounts(manager, temp_home)
    (manager.backup_dir / "slots" / "1" / "oauth-token").write_bytes(_token("x@example.com", "X"))
    with pytest.raises(AgyError, match="belongs"):
        manager.switch("1")
    assert token_email(_live(temp_home)) == "b@example.com"


def test_alias_rules(manager, temp_home):
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="already used"):
        manager.set_alias("2", "work")
    with pytest.raises(AgyError):
        manager.set_alias("2", "123")
    assert manager.set_alias("2", "home").alias == "home"
    assert manager.resolve("HOME").number == 2
    assert manager.set_alias("2", None).alias is None
    with pytest.raises(AgyError, match="No agy account"):
        manager.resolve("nobody")


def test_remove_forgets_slot_and_leaves_live_login(manager, temp_home):
    _two_accounts(manager, temp_home)
    before = _live(temp_home)
    removed = manager.remove("b@example.com")
    assert removed.number == 2
    assert not (manager.backup_dir / "slots" / "2").exists()
    assert _live(temp_home) == before
    assert [a.number for a in manager.accounts()] == [1]
    # Numbers are not reused while a higher one exists; a new add takes max+1.
    account, _ = manager.add()
    assert account.number == 2


def _fake_agy(tmp_path: Path, body: str) -> str:
    script = tmp_path / "bin" / "agy"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    script.chmod(0o755)
    return str(script)


@posix_only
def test_login_runs_agy_in_scratch_home_and_saves_new_slot(temp_home, tmp_path):
    agy = _fake_agy(
        tmp_path,
        """
        import json, os, pathlib
        home = pathlib.Path(os.environ["HOME"])
        assert pathlib.Path.cwd() == home
        assert "ANTIGRAVITY_GEMINI_DIR" not in os.environ
        d = home / ".gemini" / "antigravity-cli"
        (d / "cache").mkdir(parents=True)
        (d / "antigravity-oauth-token").write_text(json.dumps(
            {"token": {"access_token": "ACCESS", "refresh_token": "NEW"},
             "id_token_email": "new@example.com"}))
        (d / "cache" / "default_project_id.txt").write_text("proj-new")
        """,
    )
    manager = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    _sign_in(temp_home, "a@example.com", "A1")
    manager.add()
    before = _live(temp_home)

    with patch.dict(os.environ, {"ANTIGRAVITY_GEMINI_DIR": str(temp_home / ".gemini")}):
        account, created = manager.login(alias="second")

    assert created and account.number == 2 and account.alias == "second"
    assert _live(temp_home) == before
    slot = manager.backup_dir / "slots" / "2"
    assert b"NEW" in (slot / "oauth-token").read_bytes()
    assert (slot / "default_project_id.txt").read_text() == "proj-new"
    assert not list(manager.backup_dir.glob("signin-*"))


@posix_only
def test_login_without_sign_in_saves_nothing(temp_home, tmp_path):
    agy = _fake_agy(tmp_path, "raise SystemExit(0)\n")
    manager = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    with pytest.raises(AgyError, match="No agy sign-in"):
        manager.login()
    assert manager.accounts() == []
    assert not list(manager.backup_dir.glob("signin-*"))


@posix_only
def test_usage_runs_quota_for_live_account(temp_home, tmp_path):
    agy = _fake_agy(
        tmp_path,
        """
        import sys
        assert sys.argv[1:] == ["-p", "/quota"]
        print("Gemini Models\\tFive Hour Limit Remaining\\t25%\\t2026-12-01T17:55:00Z")
        """,
    )
    manager = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    _sign_in(temp_home, "a@example.com", "A1")
    manager.add()
    account, email, rows = manager.usage()
    assert account.number == 1 and email == "a@example.com"
    assert rows[0].used_percent == 75.0


@posix_only
def test_usage_reports_api_key_login(temp_home, tmp_path):
    agy = _fake_agy(tmp_path, "raise SystemExit(2)\n")
    manager = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    _sign_in(temp_home, "a@example.com", "A1")
    with pytest.raises(AgyError, match="API key"):
        manager.usage()


def _run_cli(argv, capsys):
    with patch.object(sys, "argv", ["cswap", *argv]):
        try:
            cli.main()
            code = 0
        except SystemExit as e:
            code = e.code
    out = capsys.readouterr()
    return code, out.out, out.err


def test_cli_never_prints_tokens_and_json_shapes(temp_home, capsys):
    _sign_in(temp_home, "a@example.com", "SECRET1")
    with patch("claude_swap.agy.find_agy_processes", return_value=[]):
        code, out, err = _run_cli(["agy", "add", "--alias", "work"], capsys)
        assert code == 0
        _sign_in(temp_home, "b@example.com", "SECRET2")
        assert _run_cli(["agy", "add"], capsys)[0] == 0

        code, out, _ = _run_cli(["agy", "list", "--json"], capsys)
        assert code == 0
        data = json.loads(out)
        assert data["schemaVersion"] == 1
        assert data["accounts"] == [
            {"number": 1, "email": "a@example.com", "active": False, "alias": "work", "usage": None},
            {"number": 2, "email": "b@example.com", "active": True, "usage": None},
        ]

        code, out, _ = _run_cli(["agy", "status", "--json"], capsys)
        state = json.loads(out)
        assert state["number"] == 2 and state["managed"] and state["runningProcesses"] == 0

        code, out, err = _run_cli(["agy", "switch", "work", "--json"], capsys)
        assert code == 0 and json.loads(out)["changed"] is True

        texts = []
        for argv in (["agy"], ["agy", "status"], ["agy", "switch"], ["agy", "rm", "2", "-y"]):
            code, out, err = _run_cli(argv, capsys)
            assert code == 0, err
            texts.append(out + err)
    for text in texts:
        assert "SECRET" not in text and "refresh-" not in text and "access-" not in text


def test_cli_error_is_json_with_json_flag(temp_home, capsys):
    code, out, _ = _run_cli(["agy", "switch", "9", "--json"], capsys)
    assert code == 1
    assert json.loads(out)["error"]["type"] == "AgyError"


def test_agy_commands_leave_claude_data_alone(temp_home, capsys):
    """Only <backup root>/agy is written; the Claude slots and config are not."""
    _sign_in(temp_home, "a@example.com", "A1")
    claude_before = sorted(p.relative_to(temp_home) for p in (temp_home / ".claude").rglob("*"))
    with patch("claude_swap.agy.find_agy_processes", return_value=[]):
        assert _run_cli(["agy", "add"], capsys)[0] == 0
    root = paths.get_backup_root()
    assert sorted(p.name for p in root.iterdir()) == ["agy"]
    assert not (temp_home / ".claude.json").exists()
    assert sorted(p.relative_to(temp_home) for p in (temp_home / ".claude").rglob("*")) == claude_before


@pytest.mark.parametrize("interrupted", [False, True])
def test_agy_add_preserves_legacy_claude_slots_and_list_json(
    temp_home, monkeypatch, capsys, interrupted
):
    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    monkeypatch.setenv("XDG_DATA_HOME", str(temp_home / "xdg"))
    legacy = paths.get_legacy_backup_root()
    root = paths.get_backup_root()
    roster = {"activeAccountNumber": 1, "sequence": [1, 2], "accounts": {}}
    backups = {}
    for number in (1, 2):
        email = f"claude{number}@example.com"
        identity = {"emailAddress": email, "accountUuid": f"user-{number}"}
        roster["accounts"][str(number)] = {
            "email": email, "uuid": f"user-{number}", "organizationUuid": "",
        }
        backups[f"configs/.claude-config-{number}-{email}.json"] = json.dumps(
            {"oauthAccount": identity}
        ).encode()
        backups[f"credentials/.creds-{number}-{email}.enc"] = base64.b64encode(
            json.dumps({"claudeAiOauth": {"accessToken": f"fake-claude-{number}"}}).encode()
        )
    backups["sequence.json"] = json.dumps(roster).encode()
    for name, data in backups.items():
        path = legacy / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    config = temp_home / ".claude.json"
    config.write_bytes(backups["configs/.claude-config-1-claude1@example.com.json"])
    creds = temp_home / ".claude" / ".credentials.json"
    creds.write_bytes(base64.b64decode(backups["credentials/.creds-1-claude1@example.com.enc"]))
    live_before = config.read_bytes(), creds.read_bytes()
    if interrupted:
        root.mkdir(parents=True)
        (root / "cache").mkdir()
        paths.migration_flag_for(root).touch()

    _sign_in(temp_home, "agy@example.com", "AGY")
    assert _run_cli(["agy", "add"], capsys)[0] == 0
    assert not legacy.exists()
    assert not paths.migration_flag_for(root).exists()
    assert (root / "agy" / "slots" / "1" / "oauth-token").is_file()
    assert all((root / name).read_bytes() == data for name, data in backups.items())

    with patch("claude_swap.update_check.check_for_update", return_value=None):
        code, out, err = _run_cli(["list", "--json"], capsys)
    assert code == 0, err
    data = json.loads(out)
    assert data["schemaVersion"] == 1
    assert data["activeAccountNumber"] == 1
    assert [row["email"] for row in data["accounts"]] == [
        "claude1@example.com", "claude2@example.com",
    ]
    assert all((root / name).read_bytes() == value for name, value in backups.items())
    assert (config.read_bytes(), creds.read_bytes()) == live_before


def test_agy_and_claude_serialize_pending_backup_migration(temp_home, monkeypatch):
    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    legacy = paths.get_legacy_backup_root()
    legacy.mkdir()
    (legacy / "sequence.json").write_text("legacy roster")
    root = paths.get_backup_root()
    _sign_in(temp_home, "agy@example.com", "AGY")
    manager = AgyManager(home=temp_home, process_finder=lambda: [])
    rename = os.rename
    copying = Event()
    release = Event()

    def paused_rename(source, target):
        if copying.is_set():
            raise OSError("concurrent migration")
        target.mkdir()
        copying.set()
        assert release.wait(5)
        target.rmdir()
        return rename(source, target)

    with patch.object(os, "rename", side_effect=paused_rename), ThreadPoolExecutor(2) as pool:
        agy = pool.submit(manager.add)
        try:
            assert copying.wait(5)
            claude = pool.submit(paths.migrate_legacy_backup_dir, root)
            with pytest.raises(TimeoutError):
                claude.result(timeout=0.2)
        finally:
            release.set()
        assert agy.result()[1]
        assert claude.result() is False
    assert (root / "sequence.json").read_text() == "legacy roster"


def test_migration_resume_refuses_to_discard_preexisting_agy_data(temp_home, monkeypatch):
    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    legacy = paths.get_legacy_backup_root()
    legacy.mkdir()
    (legacy / "sequence.json").write_text("legacy roster")
    root = paths.get_backup_root()
    existing = root / "agy" / "slots" / "1" / "oauth-token"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(_token("a@example.com", "A1"))
    paths.migration_flag_for(root).touch()

    with pytest.raises(MigrationError):
        paths.migrate_legacy_backup_dir(root)
    assert (legacy / "sequence.json").read_text() == "legacy roster"
    assert existing.read_bytes() == _token("a@example.com", "A1")


def test_switch_cannot_overwrite_new_login_for_active_account(manager, temp_home):
    _two_accounts(manager, temp_home)

    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "b@example.com", "B2", project="proj-b")

    with patch.object(manager, "agy_bin", return_value="fake-agy"), \
         patch.object(agy_module.subprocess, "run", side_effect=sign_in):
        account, created = manager.login()
    assert account.number == 2 and not created
    assert _live(temp_home) == _token("b@example.com", "B2")
    manager.switch("1")
    manager.switch("2")
    assert _live(temp_home) == _token("b@example.com", "B2")
    assert _project(temp_home).read_text() == "proj-b"


def test_active_relogin_retains_scratch_if_agy_still_running(manager, temp_home):
    _two_accounts(manager, temp_home)

    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "b@example.com", "B2")

    with patch.object(manager, "agy_bin", return_value="fake-agy"), \
         patch.object(agy_module.subprocess, "run", side_effect=sign_in), \
         patch.object(manager, "_find_processes", return_value=[4242]):
        with pytest.raises(AgyError, match="Sign-in kept"):
            manager.login()
    scratch, = manager.backup_dir.glob("signin-*")
    assert _live(scratch) == _token("b@example.com", "B2")
    assert _live(temp_home) == _token("b@example.com", "B1")
    assert (manager.backup_dir / "slots" / "2" / "oauth-token").read_bytes() == _live(temp_home)


def test_unindexed_login_survives_next_add(manager, temp_home):
    _sign_in(temp_home, "a@example.com", "A1")
    with patch.object(manager, "_save_accounts", side_effect=OSError("index write failed")):
        with pytest.raises((AgyError, OSError)):
            manager.add()
    orphan = manager.backup_dir / "slots" / "1" / "oauth-token"
    assert orphan.read_bytes() == _token("a@example.com", "A1")
    _sign_in(temp_home, "b@example.com", "B1")
    account, created = manager.add()
    assert created and account.number != 1
    assert orphan.read_bytes() == _token("a@example.com", "A1")


@pytest.mark.parametrize("malformed_slot", ["live", "target"])
def test_switch_refuses_incomplete_tokens(manager, temp_home, malformed_slot):
    _two_accounts(manager, temp_home)
    outgoing = manager.backup_dir / "slots" / "2" / "oauth-token"
    before = outgoing.read_bytes()
    if malformed_slot == "live":
        manager.live_token_path.write_bytes(b'{"id_token_email":"b@example.com"}')
    else:
        target = manager.backup_dir / "slots" / "1" / "oauth-token"
        target.write_bytes(b'{"id_token_email":"a@example.com","token":{}}')
    live = _live(temp_home)
    with pytest.raises(AgyError):
        manager.switch("1")
    assert outgoing.read_bytes() == before
    assert _live(temp_home) == live


def test_switch_checks_processes_after_acquiring_lock(manager, temp_home):
    _two_accounts(manager, temp_home)
    locked = manager._locked
    pids = []

    @contextmanager
    def start_agy_when_lock_is_taken():
        with locked():
            pids.append(4242)
            yield

    with patch.object(manager, "_locked", start_agy_when_lock_is_taken), \
         patch.object(manager, "_find_processes", side_effect=lambda: pids.copy()):
        with pytest.raises(AgyError, match="4242"):
            manager.switch("1", wait_idle=True)
    assert token_email(_live(temp_home)) == "b@example.com"


def test_unknown_process_state_warns_by_default(temp_home):
    with patch.object(agy_module.sys, "platform", "win32"):
        assert agy_module.find_agy_processes() is None
    manager = AgyManager(home=temp_home, process_finder=lambda: None)
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="Could not check"):
        manager.switch("1", wait_idle=True)
    assert manager.switch("1")["warnings"]


@pytest.mark.parametrize("replacement", ["b@example.com", "c@example.com"])
def test_remove_rejects_slot_reassigned_during_confirmation(manager, temp_home, capsys, replacement):
    _two_accounts(manager, temp_home)

    def replace_slot(prompt):
        manager.remove("2")
        _sign_in(temp_home, replacement, "NEW")
        assert manager.add()[0].number == 2
        return "y"

    with patch.object(sys.stdin, "isatty", return_value=True), \
         patch("builtins.input", side_effect=replace_slot):
        assert _run_cli(["agy", "remove", "2"], capsys)[0] == 1
    assert manager.resolve("2").email == replacement
    assert (manager.backup_dir / "slots" / "2" / "oauth-token").read_bytes() == _live(temp_home)


@pytest.mark.parametrize(
    "failure", ["read-project", "write-project", "write-token", "write-token-interrupted"]
)
def test_switch_keeps_live_token_and_project_together_on_failure(manager, temp_home, failure):
    _two_accounts(manager, temp_home)
    _project(temp_home).write_text("proj-b")
    token_before = _live(temp_home)
    project_before = _project(temp_home).read_bytes()
    target_project = manager.backup_dir / "slots" / "1" / agy_module.PROJECT_NAME
    read = agy_module._read
    write = agy_module.atomic_write_bytes
    failed = False

    def read_file(path):
        if failure == "read-project" and path == target_project:
            raise OSError("cannot read target project")
        return read(path)

    def write_file(path, data, **kwargs):
        nonlocal failed
        if failure == "write-token-interrupted" and path == manager.live_token_path:
            raise KeyboardInterrupt
        if not failed and (
            (failure == "write-project" and path == manager.live_project_path)
            or (failure == "write-token" and path == manager.live_token_path)
        ):
            failed = True
            raise OSError("cannot publish live file")
        return write(path, data, **kwargs)

    with patch.object(agy_module, "_read", side_effect=read_file), \
         patch.object(agy_module, "atomic_write_bytes", side_effect=write_file):
        expected = KeyboardInterrupt if failure == "write-token-interrupted" else (AgyError, OSError)
        with pytest.raises(expected):
            manager.switch("1")
    assert _live(temp_home) == token_before
    assert _project(temp_home).read_bytes() == project_before


def test_live_commands_reject_redirected_agy_home(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)
    before = _live(temp_home)
    monkeypatch.setenv("ANTIGRAVITY_GEMINI_DIR", str(temp_home / "redirected"))
    with patch.object(manager, "agy_bin") as binary, \
         patch.object(agy_module.subprocess, "run") as run:
        for operation in (manager.add, manager.rows, manager.status, manager.usage,
                          lambda: manager.switch("1", force=True)):
            with pytest.raises(AgyError, match="ANTIGRAVITY_GEMINI_DIR"):
                operation()
        binary.assert_not_called()
        run.assert_not_called()
    assert _live(temp_home) == before


def test_purge_refuses_during_agy_login_then_removes_backups(manager, temp_home):
    switcher = ClaudeAccountSwitcher()
    _sign_in(temp_home, "a@example.com", "A1")
    manager.add()
    before = _live(temp_home)

    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "b@example.com", "B1")
        scratch_token = paths.get_agy_token_path(cwd)
        with patch("builtins.input", return_value="y"):
            with pytest.raises(AgyError, match="agy"):
                switcher.purge()
        assert scratch_token.is_file()

    with patch.object(manager, "agy_bin", return_value="fake-agy"), \
         patch.object(agy_module.subprocess, "run", side_effect=sign_in):
        manager.login()
    assert manager.resolve("2").email == "b@example.com"
    with patch("builtins.input", return_value="y"):
        switcher.purge()
    assert not manager.backup_dir.exists()
    assert _live(temp_home) == before


@posix_only
def test_login_child_does_not_inherit_ignored_sigint(temp_home, tmp_path):
    agy = _fake_agy(
        tmp_path,
        """
        import json, os, pathlib, signal
        assert signal.getsignal(signal.SIGINT) != signal.SIG_IGN
        directory = pathlib.Path.home() / ".gemini" / "antigravity-cli"
        directory.mkdir(parents=True)
        (directory / "antigravity-oauth-token").write_text(json.dumps(
            {"token": {"access_token": "A", "refresh_token": "R"}, "id_token_email": "a@example.com"}))
        os.kill(os.getpid(), signal.SIGINT)
        raise AssertionError("SIGINT should have ended agy")
        """,
    )
    manager = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    assert manager.login()[1]
    assert not list(manager.backup_dir.glob("signin-*"))


def test_login_reports_scratch_cleanup_failure(manager, temp_home):
    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "a@example.com", "A1")

    def cannot_remove_scratch(path, *, ignore_errors=False):
        if not ignore_errors:
            raise PermissionError("scratch cleanup failed")

    with patch.object(manager, "agy_bin", return_value="fake-agy"), \
         patch.object(agy_module.subprocess, "run", side_effect=sign_in), \
         patch.object(agy_module.shutil, "rmtree", side_effect=cannot_remove_scratch):
        with pytest.raises(AgyError, match="remove.*scratch"):
            manager.login()
    assert manager.resolve("1").email == "a@example.com"


def test_agy_errors_redact_email_and_quota_rejects_untrusted_labels(manager, temp_home, capsys):
    _two_accounts(manager, temp_home)
    secret_email = "a@example.com"
    for argv in (["agy", "switch", "unknown@example.com", "--json"],
                 ["agy", "alias", "2", "work"]):
        code, out, err = _run_cli(argv, capsys)
        assert code == 1
        assert "@example.com" not in out + err

    slot = manager.backup_dir / "slots" / "1" / "oauth-token"
    slot.write_bytes(_token("unexpected@example.com", "SECRET"))
    with patch.object(agy_module, "find_agy_processes", return_value=[]):
        code, out, err = _run_cli(["agy", "switch", "1", "--json"], capsys)
    assert code == 1
    assert secret_email not in out + err and "SECRET" not in out + err
    quota = f"{secret_email}\tACCESS-SECRET\t50%\t2026-12-08T07:10:49Z"
    assert parse_quota(quota) == []

    code, out, err = _run_cli(["agy", "switch", "1", secret_email], capsys)
    assert code == 2
    assert secret_email not in out + err


def test_login_retains_token_if_interrupted_restoring_sigint(manager, monkeypatch):
    @contextmanager
    def interrupted_signal_restore():
        yield
        raise KeyboardInterrupt

    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "new@example.com", "NEW")

    monkeypatch.setattr(agy_module, "_sigint_to_child", interrupted_signal_restore)
    monkeypatch.setattr(agy_module.subprocess, "run", sign_in)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")
    with pytest.raises(KeyboardInterrupt):
        manager.login()
    scratch, = manager.backup_dir.glob("signin-*")
    assert _live(scratch) == _token("new@example.com", "NEW")
    assert manager.accounts() == []


def test_login_keeps_existing_incomplete_scratch_token(manager, monkeypatch):
    def sign_in(*args, cwd, **kwargs):
        path = paths.get_agy_token_path(cwd)
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{"id_token_email":"new@example.com"}')

    monkeypatch.setattr(agy_module.subprocess, "run", sign_in)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")
    with pytest.raises(AgyError, match="Sign-in kept"):
        manager.login()
    scratch, = manager.backup_dir.glob("signin-*")
    assert _live(scratch) == b'{"id_token_email":"new@example.com"}'


def test_same_account_relogin_reports_incomplete_live_and_keeps_both(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)
    old_slot = manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME
    incomplete = b'{"id_token_email":"b@example.com","token":{"access_token":"old"}}'
    manager.live_token_path.write_bytes(incomplete)

    def sign_in(*args, cwd, **kwargs):
        _sign_in(cwd, "b@example.com", "NEW")

    monkeypatch.setattr(agy_module.subprocess, "run", sign_in)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")
    with pytest.raises(AgyError, match="incomplete.*move|incomplete.*Move") as error:
        manager.login()
    assert "Sign-in kept" in str(error.value)
    assert _live(temp_home) == incomplete
    assert old_slot.read_bytes() == _token("b@example.com", "B1")
    scratch, = manager.backup_dir.glob("signin-*")
    assert _live(scratch) == _token("b@example.com", "NEW")


def test_usage_cannot_overlap_switch_even_with_force(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)
    usage_started = Event()
    release_usage = Event()

    def quota(*args, **kwargs):
        usage_started.set()
        assert release_usage.wait(5)
        return agy_module.subprocess.CompletedProcess(
            args, 0, "Gemini Models\tWeekly Limit Remaining\t49%\t2026-12-08T07:10:49Z"
        )

    # Different XDG roots may still manage the same default live profile.
    switcher = AgyManager(
        home=temp_home, backup_dir=temp_home / "other-root" / "agy", process_finder=lambda: []
    )
    assert switcher.add()[1]
    _sign_in(temp_home, "a@example.com", "A1")
    assert switcher.add()[1]
    monkeypatch.setattr(agy_module.subprocess, "run", quota)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(manager.usage)
        try:
            assert usage_started.wait(5)
            with pytest.raises(AgyError, match="live agy profile"):
                switcher.switch("1", force=True)
            assert _live(temp_home) == _token("a@example.com", "A1")
        finally:
            release_usage.set()
        assert reading.result()[1] == "a@example.com"
    assert switcher.switch("1")["changed"]


def test_usage_refuses_quota_when_external_login_changed(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)

    def quota(*args, **kwargs):
        _sign_in(temp_home, "a@example.com", "A1")
        return agy_module.subprocess.CompletedProcess(
            args, 0, "Gemini Models\tWeekly Limit Remaining\t49%\t2026-12-08T07:10:49Z"
        )

    monkeypatch.setattr(agy_module.subprocess, "run", quota)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")
    with pytest.raises(AgyError, match="changed during"):
        manager.usage()


def test_agy_migration_failure_does_not_print_credential_path(temp_home, monkeypatch, capsys):
    email = "private-claude@example.com"

    def fail_copy(target):
        raise MigrationError(f"Copy failed for credentials/.creds-1-{email}.enc")

    monkeypatch.setattr(paths, "migrate_legacy_backup_dir", fail_copy)
    _sign_in(temp_home, "agy@example.com", "AGY")
    code, out, err = _run_cli(["agy", "add"], capsys)
    assert code == 1
    assert "migration" in (out + err).lower()
    assert email not in out + err


def test_remove_reports_failure_and_keeps_slot_addressable(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)
    slot = manager.backup_dir / "slots" / "2"
    token = slot / agy_module.TOKEN_NAME
    rmtree = agy_module.shutil.rmtree

    def fail_remove(path, *, ignore_errors=False):
        if path == slot:
            if not ignore_errors:
                raise PermissionError("simulated denial")
            return
        return rmtree(path, ignore_errors=ignore_errors)

    with monkeypatch.context() as patcher:
        patcher.setattr(agy_module.shutil, "rmtree", fail_remove)
        with pytest.raises(AgyError, match="remove.*slot"):
            manager.remove("2")
    assert manager.removal_account("2").email == "b@example.com"
    assert token.read_bytes() == _token("b@example.com", "B1")
    assert [row["number"] for row in manager.rows()] == [1]
    assert manager.remove("2").number == 2
    assert not slot.exists()


def test_remove_can_retry_after_index_write_fails(manager, temp_home):
    _two_accounts(manager, temp_home)
    slot = manager.backup_dir / "slots" / "2"
    save = manager._save_accounts

    def fail_final_save(accounts):
        if len(accounts) == 1:
            raise OSError("index write failed")
        save(accounts)

    with patch.object(manager, "_save_accounts", side_effect=fail_final_save):
        with pytest.raises(OSError):
            manager.remove("2")
    assert not slot.exists()
    assert [row["number"] for row in manager.rows()] == [1]
    assert manager.next_account().number == 1
    assert manager.remove("2").number == 2
    assert [account.number for account in manager.accounts()] == [1]


def test_move_swaps_and_relocates_accounts_without_touching_live_login(
    manager, temp_home, capsys,
):
    _two_accounts(manager, temp_home)
    before = _live(temp_home)
    quota = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 77, None)]
    with patch.object(manager, "_usage_locked", return_value=(manager.resolve("2"), "fake", quota)):
        assert manager.usage()[2] == quota
    with patch.object(agy_module, "find_agy_processes", return_value=[123]) as processes:
        assert _run_cli(["agy", "move", "work", "2"], capsys)[0] == 0
        processes.assert_not_called()
    assert [(row["number"], row["active"]) for row in manager.rows()] == [(1, True), (2, False)]
    assert manager.cached_quota(manager.resolve("1")) == quota
    assert manager.cached_quota(manager.resolve("work")) == []
    manager.move("work", 5)
    assert manager.resolve("work").number == 5
    assert _live(temp_home) == before
    manager.switch("5")
    assert _live(temp_home) == _token("a@example.com", "A1")
    manager.switch("1")
    assert _live(temp_home) == before


def test_move_index_write_failure_preserves_both_tokens(manager, temp_home):
    _two_accounts(manager, temp_home)
    before = manager.accounts_path.read_bytes()
    with patch.object(manager, "_save_accounts", side_effect=OSError("write failed")):
        with pytest.raises(OSError):
            manager.move("work", 2)
    assert manager.accounts_path.read_bytes() == before
    manager.switch("work")
    assert _live(temp_home) == _token("a@example.com", "A1")
    manager.switch("2")
    assert _live(temp_home) == _token("b@example.com", "B1")


def test_agy_auto_waits_at_exhaustion_and_retries_from_cache(manager, temp_home, monkeypatch):
    _two_accounts(manager, temp_home)
    active = manager.resolve("2")
    rows = parse_quota("Gemini Models\tFive Hour Limit Remaining\t0%\t2099-01-01T00:00:00Z")
    monkeypatch.setattr(manager, "_process_finder", lambda: [123])
    with patch.object(manager, "_usage_locked", return_value=(active, active.email, rows)) as quota:
        engine = AgyAutoSwitch(manager, AgyAutoSwitchSettings(enabled=True, require_idle=True))
        event = engine.tick()
        assert event.status == "pending"
        assert event.exhausted
        assert "Warning:" in event.human()
        assert engine.tick() is None
        assert manager.status()["number"] == 2
        monkeypatch.setattr(manager, "_process_finder", lambda: [])
        assert engine.tick().status == "switched"
        assert manager.status()["number"] == 1
        assert quota.call_count == 1


def test_agy_auto_respects_weekly_lines_priority_disable_and_cached_resets(
    manager, temp_home,
):
    _two_accounts(manager, temp_home)
    _sign_in(temp_home, "c@example.com", "C1")
    manager.add()
    active = manager.resolve("3")
    a = manager.resolve("1")
    b = manager.resolve("2")
    settings = AgyAutoSwitchSettings(enabled=True, threshold=90, weekly_threshold=95)
    five_hour = QuotaRow("Gemini Models", "Five Hour Limit Remaining", 25, None)
    weekly = QuotaRow("Gemini Models", "Weekly Limit Remaining", 4, "2027-01-01T00:00:00Z")
    now = 1798000000.0
    with manager._locked():
        manager._record_quota(a, [weekly])
        manager._record_quota(b, [five_hour])
    manager.set_auto_policy("1", threshold=None, priority="20", disabled=None)
    manager.set_auto_policy("2", threshold=None, priority="10", disabled=True)
    engine = AgyAutoSwitch(manager, settings, clock=lambda: now)
    with patch.object(manager, "_usage_locked", return_value=(active, active.email, [weekly])) as quota:
        assert engine.tick().status == "blocked"
        assert manager.status()["number"] == 3
        manager.set_auto_policy("2", threshold=None, priority=None, disabled=False)
        manager.move("1", 2)
        # The candidate's weekly reset passes. Its last 96% reading no longer
        # bars it, so its higher priority wins even after it moved to slot 2.
        now = 1798800000.0
        still_used = QuotaRow("Gemini Models", "Weekly Limit Remaining", 4, "2027-01-08T00:00:00Z")
        quota.return_value = (active, active.email, [still_used])
        assert engine.tick().target == 2
        assert quota.call_count == 2
    assert manager.status()["number"] == 2


def test_agy_auto_failed_poll_is_throttled_across_instances(manager, temp_home):
    _two_accounts(manager, temp_home)
    settings = AgyAutoSwitchSettings(enabled=True)
    now = 1000.0
    with patch.object(manager, "_usage_locked", side_effect=AgyError("quota failed")) as quota:
        assert AgyAutoSwitch(manager, settings, clock=lambda: now).tick().status == "error"
        now += 299
        assert AgyAutoSwitch(manager, settings, clock=lambda: now).tick() is None
        assert quota.call_count == 1
        now += 1
        assert AgyAutoSwitch(manager, settings, clock=lambda: now).tick().status == "error"
        assert quota.call_count == 2


def test_auto_cli_opt_in_and_dry_run(manager, temp_home, capsys):
    class ClaudeEngine:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            return TickOutcome.NO_ACTION

    _two_accounts(manager, temp_home)
    active = manager.resolve("2")
    rows = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 0, None)]
    root = manager.backup_dir.parent
    args = ["auto", "--once", "--json"]
    with patch("claude_swap.autoswitch.AutoSwitchEngine", ClaudeEngine), \
         patch.object(AgyManager, "_usage_locked", return_value=(active, active.email, rows)) as quota, \
         patch.object(agy_module, "find_agy_processes", return_value=[]):
        assert _run_cli(args, capsys)[0] == 2
        quota.assert_not_called()
        assert not manager._poll_path.exists()
        set_setting(root, "agy.autoswitch.enabled", "true")
        with manager._locked():
            manager._record_quota(active, rows)
        before = _live(temp_home)
        code, out, _ = _run_cli([*args, "--dry-run"], capsys)
        assert code == 0
        assert json.loads(out)["status"] == "dry-run"
        assert _live(temp_home) == before
        quota.assert_not_called()
        assert not manager._poll_path.exists()
        code, out, _ = _run_cli(args, capsys)
        assert code == 0
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert [e["event"] for e in events] == ["agy-poll", "agy-auto"]
        payload = events[1]
        assert (payload["event"], payload["status"], payload["target"]) == ("agy-auto", "switched", 1)
        assert "@example.com" not in out
        assert manager.status()["number"] == 1
        quota.assert_called_once()


def test_reconcile_rescues_newer_displaced_token_and_restores_selection(manager, temp_home, capsys):
    _two_accounts(manager, temp_home)
    manager.switch("work")
    winner = _live(temp_home)
    rotated = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(rotated)
    assert _run_cli(["agy", "move", "work", "5"], capsys)[0] == 0
    assert _live(temp_home) == rotated
    code, out, _ = _run_cli(["agy", "status", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["number"] == 5
    assert _live(temp_home) == winner
    assert (manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME).read_bytes() == rotated
    assert _project(temp_home).read_text() == "proj-a"


def test_reconcile_archives_unordered_token_and_keeps_newer_backup(manager, temp_home):
    _two_accounts(manager, temp_home)
    fresh = _token("b@example.com", "B-fresh", "2026-12-06T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(fresh)
    manager.switch("1")
    stale = _token("b@example.com", "B-stale", "2026-12-05T00:00:00Z")
    manager.live_token_path.write_bytes(stale)
    assert manager.status()["number"] == 1
    assert (manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME).read_bytes() == fresh
    recovered = manager.backup_dir / "slots" / "2" / "recovered"
    assert [p.read_bytes() for p in recovered.iterdir()] == [stale]


def test_reconcile_will_not_publish_if_rescue_fails(manager, temp_home):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    rotated = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(rotated)
    with patch.object(manager, "_rescue_displaced", side_effect=OSError("cannot write backup")):
        with pytest.raises(OSError):
            manager.status()
    assert _live(temp_home) == rotated
    assert manager.status()["number"] == 1


def test_auto_switches_while_running_and_reconciles_before_next_quota(manager, temp_home):
    _two_accounts(manager, temp_home)
    clock = [1000.]
    active = manager.resolve("2")
    exhausted = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 0, None)]
    engine = AgyAutoSwitch(manager, AgyAutoSwitchSettings(enabled=True), clock=lambda: clock[0])
    with patch.object(manager, "_find_processes", return_value=[123]), \
         patch.object(manager, "_usage_locked", return_value=(active, active.email, exhausted)) as quota:
        event = engine.tick()
        assert event.status == "switched" and event.warnings
        selected = _live(temp_home)
        successor = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
        manager.live_token_path.write_bytes(successor)
        clock[0] += 1
        assert engine.tick() is None
        assert _live(temp_home) == selected
        assert (manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME).read_bytes() == successor
        quota.assert_called_once()


def test_reconcile_leaves_unmanaged_login_available_to_add(manager, temp_home):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    _sign_in(temp_home, "c@example.com", "C1")
    unmanaged = _live(temp_home)
    assert not manager.status()["managed"]
    assert _live(temp_home) == unmanaged
    account, _ = manager.add()
    assert manager.status()["number"] == account.number
    assert _live(temp_home) == unmanaged


def test_reconcile_retries_when_another_token_arrives_during_publication(manager, temp_home):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    first = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
    second = _token("b@example.com", "B3", "2026-12-06T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(first)
    writer = agy_module.atomic_write_bytes

    def rotate_after_preparing_file(path, data, **kwargs):
        if path == manager.live_token_path:
            check = kwargs["before_replace"]

            def rotate_then_check():
                manager.live_token_path.write_bytes(second)
                check()

            kwargs["before_replace"] = rotate_then_check
        return writer(path, data, **kwargs)

    with patch.object(agy_module, "atomic_write_bytes", side_effect=rotate_after_preparing_file):
        with pytest.raises(AgyError, match="changed during publication"):
            manager.reconcile()
    assert _live(temp_home) == second
    slot = manager.backup_dir / "slots" / "2"
    assert (slot / agy_module.TOKEN_NAME).read_bytes() == first
    assert manager.status()["number"] == 1
    assert (slot / agy_module.TOKEN_NAME).read_bytes() == second


def test_quota_saves_selected_rotation_before_an_old_account_reappears(manager, temp_home):
    _two_accounts(manager, temp_home)
    selected = manager.switch("1")["account"]
    successor = _token("a@example.com", "A2", "2026-12-06T00:00:00Z", refresh="A1")

    def quota():
        manager.live_token_path.write_bytes(successor)
        return selected, selected.email, [QuotaRow("Gemini Models", "Weekly Limit Remaining", 44, None)]

    with patch.object(manager, "_usage_locked", side_effect=quota):
        manager.usage()
    _sign_in(temp_home, "b@example.com", "B1")
    assert manager.status()["number"] == 1
    assert _live(temp_home) == successor


def test_switch_recovers_selection_after_interrupted_publication(manager, temp_home):
    _two_accounts(manager, temp_home)
    with patch.object(manager, "_publish_live", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            manager.switch("1")
    assert token_email(_live(temp_home)) == "b@example.com"
    assert manager.status()["number"] == 1
    assert _live(temp_home) == _token("a@example.com", "A1")


# -- macOS / keyring / review-fix coverage ----------------------------------


def _b64_kc(data: bytes) -> str:
    return "go-keyring-base64:" + base64.b64encode(data).decode("ascii")


def test_macos_keychain_add_switch_status_and_go_keyring_base64_decode(
    manager, temp_home, monkeypatch, block_real_keychain
):
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_a))
    assert not manager.live_token_path.exists()

    state = manager.status()
    assert state["loggedIn"] and state["email"] == "a@example.com"
    assert state["storageBackend"] == "keychain" and not state["loginFilePresent"]

    acc_a, created = manager.add(alias="work")
    assert created and acc_a.number == 1

    # Seed Account B as hex-encoded (simulating security -w hex output for multiline JSON)
    # to confirm read/add decodes hex Keychain items.
    tok_b_pretty = json.dumps(json.loads(_token("b@example.com", "B1")), indent=2).encode()
    block_real_keychain.set_password("gemini", "antigravity", tok_b_pretty.hex())
    acc_b, created = manager.add()
    assert created and acc_b.number == 2

    # Switch only writes go-keyring-base64: when the live Keychain item already uses it.
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_b_pretty))
    # Leave a stale same-account file on disk to verify Keychain switch cleans it up.
    manager.live_token_path.parent.mkdir(parents=True, exist_ok=True)
    manager.live_token_path.write_bytes(tok_b_pretty)

    res = manager.switch("work")
    assert res["changed"] and res["account"].number == 1
    stored = block_real_keychain.get_password("gemini", "antigravity")
    assert stored is not None and stored.startswith("go-keyring-base64:")
    assert '"' not in stored and "\\" not in stored and "\n" not in stored
    assert token_email(agy_module._decode_macos_keychain_token(stored)) == "a@example.com"
    assert not manager.live_token_path.exists()

    # Switching back to B writes go-keyring-base64 without quotes/escapes even for pretty JSON.
    res_b = manager.switch("2")
    assert res_b["changed"]
    stored_b = block_real_keychain.get_password("gemini", "antigravity")
    assert stored_b is not None and stored_b.startswith("go-keyring-base64:")
    assert '"' not in stored_b and "\\" not in stored_b and "\n" not in stored_b
    assert token_email(agy_module._decode_macos_keychain_token(stored_b)) == "b@example.com"


def test_macos_keychain_locked_refuses_locally_but_falls_back_over_ssh(
    manager, temp_home, monkeypatch
):
    from claude_swap.macos_keychain import KeychainError

    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    for var in ("SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        agy_module.macos_keychain,
        "get_password",
        lambda *a, **k: (_ for _ in ()).throw(KeychainError("locked")),
    )
    _sign_in(temp_home, "a@example.com", "A1")
    with pytest.raises(AgyError, match="macOS Keychain"):
        manager.status()
    with pytest.raises(AgyError, match="macOS Keychain"):
        manager.add()

    # Over SSH with locked Keychain, fall back to file (mirroring agy's sshDetector).
    monkeypatch.setenv("SSH_CONNECTION", "1.2.3.4 1234 5.6.7.8 22")
    state = manager.status()
    assert state["loggedIn"] and state["storageBackend"] == "file"
    assert manager.add()[1]


def test_macos_keychain_publish_failure_rolls_back_project_and_preserves_foreign_file(
    manager, temp_home, monkeypatch, block_real_keychain
):
    from claude_swap.macos_keychain import KeychainError

    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    tok_a = _token("a@example.com", "A1")
    tok_b = _token("b@example.com", "B1")
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_a))
    _project(temp_home).parent.mkdir(parents=True, exist_ok=True)
    _project(temp_home).write_text("proj-a")
    manager.add()
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_b))
    _project(temp_home).write_text("proj-b")
    manager.add()

    # Keychain write error rolls back project cache and selection.
    with patch.object(
        agy_module.macos_keychain, "set_password_stdin_only", side_effect=KeychainError("denied")
    ):
        with pytest.raises(AgyError, match="macOS Keychain"):
            manager.switch("1")
    assert _project(temp_home).read_text() == "proj-b"
    assert manager.status()["number"] == 2

    # A stray file belonging to an unrelated third account is never deleted on Keychain switch.
    foreign = _token("c@example.com", "C1")
    manager.live_token_path.parent.mkdir(parents=True, exist_ok=True)
    manager.live_token_path.write_bytes(foreign)
    assert manager.switch("1")["changed"]
    assert manager.live_token_path.read_bytes() == foreign


def test_macos_force_file_env_bypasses_keychain(manager, temp_home, monkeypatch, block_real_keychain):
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.setenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "1")
    block_real_keychain.set_password("gemini", "antigravity", _token("kc@example.com", "KC").decode())
    _sign_in(temp_home, "file@example.com", "FILE")
    state = manager.status()
    assert state["storageBackend"] == "file" and state["email"] == "file@example.com"


def test_macos_process_detection_and_homebrew_binary_fallback(tmp_path, monkeypatch):
    fake_ps = agy_module.subprocess.CompletedProcess(
        ["ps"],
        0,
        stdout=(
            "  101 /Users/First Last/.local/bin/agy\n"
            "  202 /opt/homebrew/bin/agy\n"
            "  303 /usr/bin/python3\n"
        ),
        stderr="",
    )
    with patch.object(agy_module.sys, "platform", "darwin"), \
         patch.object(agy_module.spawn, "run", return_value=fake_ps):
        assert agy_module.find_agy_processes() == [101, 202]

    brew_bin = Path("/opt/homebrew/bin/agy")
    real_is_file = Path.is_file
    with patch.object(agy_module.sys, "platform", "darwin"), \
         patch.object(agy_module.shutil, "which", return_value=None), \
         patch.object(Path, "is_file", lambda self: self == brew_bin or real_is_file(self)):
        assert agy_module.find_agy_binary() == str(brew_bin)


def test_linux_secret_service_blocks_writes_unless_force_file_or_allow_keyring(
    temp_home, capsys
):
    manager = AgyManager(
        home=temp_home,
        process_finder=lambda: [],
        secret_service_checker=lambda: True,
    )
    _sign_in(temp_home, "a@example.com", "A1")
    state = manager.status()
    assert state["loggedIn"] and "keyringWarning" in state

    with pytest.raises(AgyError, match="AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1"):
        manager.add()
    assert manager.add(allow_keyring=True)[1]

    _sign_in(temp_home, "b@example.com", "B1")
    assert manager.add(allow_keyring=True)[1]

    with pytest.raises(AgyError, match="--allow-keyring"):
        manager.switch("1")
    with pytest.raises(AgyError, match="AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1"):
        manager.usage()
    with pytest.raises(AgyError, match="AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1"):
        manager.auto_snapshot(now=1000.0, interval=300.0, dry_run=False)

    res = manager.switch("1", allow_keyring=True)
    assert res["changed"] and any("Secret Service" in w for w in res["warnings"])


def test_login_isolates_dbus_and_forces_file_storage_on_linux_and_macos(
    manager, temp_home, monkeypatch, block_real_keychain
):
    seen_env = {}

    def fake_run(cmd, *, cwd, env, check):
        seen_env.clear()
        seen_env.update(env)
        _sign_in(cwd, "new@example.com", "NEW")

    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setattr(agy_module.subprocess, "run", fake_run)
    monkeypatch.setattr(manager, "agy_bin", lambda: "fake-agy")

    # Linux: drops DBUS_SESSION_BUS_ADDRESS and forces file token storage.
    acc, created = manager.login()
    assert created and acc.email == "new@example.com"
    assert "DBUS_SESSION_BUS_ADDRESS" not in seen_env
    assert seen_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"

    # macOS: does not touch live Keychain when signing in to a new account.
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    live_kc = _token("live@example.com", "LIVE").decode()
    block_real_keychain.set_password("gemini", "antigravity", live_kc)
    acc2, created2 = manager.login()
    assert not created2 and acc2.email == "new@example.com"
    assert seen_env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] == "1"
    assert block_real_keychain.get_password("gemini", "antigravity") == live_kc

    # macOS error hint when agy exits without writing to scratch file.
    monkeypatch.setattr(agy_module.subprocess, "run", lambda *a, **k: None)
    with pytest.raises(AgyError, match="cswap agy add"):
        manager.login()


def test_normal_refresh_does_not_bloat_recovered_and_archive_caps_at_five(manager, temp_home):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    slot_a = manager.backup_dir / "slots" / "1"
    recovered = slot_a / "recovered"

    # 10 consecutive hourly refreshes with same refresh_token and strictly later expiry: 0 archives.
    for hour in range(2, 12):
        refreshed = _token("a@example.com", f"A{hour}", f"2026-12-01T{hour:02d}:00:00Z", refresh="A1")
        manager.live_token_path.write_bytes(refreshed)
        manager.reconcile()
    assert not recovered.exists()
    assert b"access-A11" in (slot_a / agy_module.TOKEN_NAME).read_bytes()

    # A strictly older copy with the SAME refresh token is not archived either.
    stale_same_rt = _token("a@example.com", "A3", "2026-12-01T03:00:00Z", refresh="A1")
    manager.live_token_path.write_bytes(stale_same_rt)
    manager.reconcile()
    assert not recovered.exists()

    # 8 uncertain generations (equal expiry, different access tokens) cap recovered/ at 5 files.
    for idx in range(8):
        same_exp = _token("a@example.com", f"EQ{idx}", "2026-12-01T11:00:00Z", refresh="A1")
        manager.live_token_path.write_bytes(same_exp)
        manager.reconcile()
    assert len(list(recovered.glob("*.json"))) == agy_module._MAX_RECOVERED_PER_SLOT


def test_refresh_token_change_logs_warning_without_leaking_secrets(manager, temp_home, caplog):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    rotated_rt = _token("a@example.com", "NEWSECRET", "2026-12-05T00:00:00Z", refresh="ROTATED-RT")
    manager.live_token_path.write_bytes(rotated_rt)
    with caplog.at_level("WARNING", logger="claude-swap"):
        manager.reconcile()
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("refresh token differs" in msg for msg in warnings)
    combined = "\n".join(warnings)
    assert "NEWSECRET" not in combined and "ROTATED-RT" not in combined and "a@example.com" not in combined


def test_readonly_list_and_status_skip_reconcile_when_live_lock_busy(manager, temp_home, capsys):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    # Simulate an old process for B overwriting the live file while another command holds the live lock.
    drifted = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(drifted)

    with manager._live_locked():
        # Read-only status and list must NOT fail while live lock is busy; they report the drift.
        code, out, err = _run_cli(["agy", "status", "--json"], capsys)
        assert code == 0, err
        st = json.loads(out)
        assert st["number"] == 2 and st["reconcilePending"] is True and st["selectedNumber"] == 1

        code, out, err = _run_cli(["agy", "status"], capsys)
        assert code == 0 and "pending reconcile" in out

        code, out, err = _run_cli(["agy", "list", "--json"], capsys)
        assert code == 0, err
        rows = json.loads(out)["accounts"]
        assert rows[0]["selected"] is True and rows[0]["reconcilePending"] is True
        assert rows[1]["active"] is True

        code, out, err = _run_cli(["agy", "list"], capsys)
        assert code == 0 and "reconcile pending" in out

    # Once the live lock is free, status reconciles normally.
    st_after = manager.status()
    assert st_after["number"] == 1 and st_after["reconcilePending"] is False


def test_reconcile_adopts_direct_login_with_new_refresh_token_without_losing_old(manager, temp_home):
    _two_accounts(manager, temp_home)
    manager.switch("1")
    old_b = (manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME).read_bytes()
    direct_b = _token("b@example.com", "B-direct", "2026-12-05T00:00:00Z", refresh="B-NEW-GRANT")
    manager.live_token_path.write_bytes(direct_b)

    # Reconcile adopts B instead of reverting to A, and preserves old B in recovered/.
    st = manager.status()
    assert st["number"] == 2 and st["email"] == "b@example.com"
    assert _live(temp_home) == direct_b
    assert (manager.backup_dir / "slots" / "2" / agy_module.TOKEN_NAME).read_bytes() == direct_b
    recovered = manager.backup_dir / "slots" / "2" / "recovered"
    assert any(p.read_bytes() == old_b for p in recovered.glob("*.json"))


def test_agy_autoswitch_reloads_settings_dynamically(manager, temp_home):
    _two_accounts(manager, temp_home)
    root = manager.backup_dir.parent
    active = manager.resolve("2")
    exhausted = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 0, None)]
    with manager._locked():
        manager._record_quota(active, exhausted)

    engine = AgyAutoSwitch(
        manager,
        AgyAutoSwitchSettings(enabled=False),
        clock=lambda: 1000.0,
        backup_root=root,
    )
    with patch.object(manager, "_usage_locked", return_value=(active, active.email, exhausted)) as quota:
        assert engine.tick() is None
        quota.assert_not_called()

        # Enable agy.autoswitch dynamically without recreating the engine.
        set_setting(root, "agy.autoswitch.enabled", "true")
        settings_file = root / "settings.json"
        st = settings_file.stat()
        os.utime(settings_file, (st.st_atime + 2, st.st_mtime + 2))
        event = engine.tick()
        assert event is not None and event.status == "switched" and event.target == 1

        # Disable again dynamically.
        set_setting(root, "agy.autoswitch.enabled", "false")
        st2 = settings_file.stat()
        os.utime(settings_file, (st2.st_atime + 4, st2.st_mtime + 4))
        assert engine.tick() is None


def test_auto_loop_runs_agy_independently_of_claude_sleep_and_stops_cleanly(
    manager, temp_home, capsys
):
    _two_accounts(manager, temp_home)
    root = manager.backup_dir.parent
    active = manager.resolve("2")
    exhausted = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 0, None)]
    set_setting(root, "agy.autoswitch.enabled", "true")
    with manager._locked():
        manager._record_quota(active, exhausted)

    agy_switched = Event()

    class BlockingClaudeEngine:
        def __init__(self, *args, **kwargs):
            pass

        def stop(self):
            agy_switched.set()

        def run_loop(self):
            # Simulate Claude sleeping 600s; wait until agy thread completes its switch!
            assert agy_switched.wait(5.0), "agy loop did not run while Claude slept"
            return 0

    real_switch = AgyManager.switch

    def tracking_switch(self, *args, **kwargs):
        result = real_switch(self, *args, **kwargs)
        agy_switched.set()
        return result

    with patch("claude_swap.autoswitch.AutoSwitchEngine", BlockingClaudeEngine), \
         patch.object(AgyManager, "_usage_locked", return_value=(active, active.email, exhausted)), \
         patch.object(AgyManager, "switch", tracking_switch), \
         patch.object(agy_module, "find_agy_processes", return_value=[]):
        code, out, err = _run_cli(["auto", "--json"], capsys)
    assert code == 0, err
    events = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert any(e.get("event") == "agy-auto" and e.get("status") == "switched" for e in events)
    assert manager.status()["number"] == 1


# -- 2nd review: must-fix 1, should-fix 5, nit 3 ----------------------------


def test_macos_keychain_switch_preserves_distinct_same_account_and_unreadable_files(
    manager, temp_home, monkeypatch, block_real_keychain
):
    """Must-fix: never unlink a live file with a different refresh token or unreadable bytes."""
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)

    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    tok_b = _token("b@example.com", "B1", "2026-12-01T00:00:00Z")
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_a))
    manager.add()
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_b))
    manager.add()

    # Case 1: File holds a DIFFERENT grant (new refresh token) for the SAME email as outgoing B.
    # It is the ONLY copy of that refresh token — switch must rescue it before unlinking!
    only_copy = _token("b@example.com", "B-FILE-ONLY", "2026-12-05T00:00:00Z", refresh="B-UNIQUE-RT")
    manager.live_token_path.parent.mkdir(parents=True, exist_ok=True)
    manager.live_token_path.write_bytes(only_copy)

    assert manager.switch("1")["changed"]
    assert not manager.live_token_path.exists()
    slot_b = manager.backup_dir / "slots" / "2"
    # Slot B was updated with only_copy AND old B1 was preserved in recovered/.
    assert (slot_b / agy_module.TOKEN_NAME).read_bytes() == only_copy
    recovered_b = [p.read_bytes() for p in (slot_b / "recovered").glob("*.json")]
    assert tok_b in recovered_b

    # Case 2: Unreadable/malformed file on disk must NEVER be unlinked on Keychain switch.
    corrupt = b"not-valid-json-keep-me"
    manager.live_token_path.write_bytes(corrupt)
    assert manager.switch("2")["changed"]
    assert manager.live_token_path.read_bytes() == corrupt


def test_macos_publishes_to_same_backend_as_read_and_honors_timeout_marker(
    manager, temp_home, monkeypatch, block_real_keychain
):
    """Should-fix 1: if read came from file (no Keychain item or fresh timeout marker),
    publish back to file without creating a new Keychain item."""
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)

    # Case A: Keychain empty, file holds live login -> switch stays in file backend.
    _sign_in(temp_home, "a@example.com", "A1")
    manager.add()
    _sign_in(temp_home, "b@example.com", "B1")
    manager.add()
    assert manager.status()["storageBackend"] == "file"
    assert manager.switch("1")["changed"]
    assert block_real_keychain.get_password("gemini", "antigravity") is None
    assert token_email(_live(temp_home)) == "a@example.com"

    # Case B: Keychain has an item, but fresh <1h timeout marker exists -> file mode wins.
    block_real_keychain.set_password("gemini", "antigravity", _token("b@example.com", "B1").decode())
    marker = paths.get_agy_cli_dir(temp_home) / "cache" / "antigravity-keyring-unavailable"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("2026-12-01T00:00:00Z")
    st = manager.status()
    assert st["storageBackend"] == "file" and st["email"] == "a@example.com"
    assert manager.switch("2")["changed"]
    assert token_email(_live(temp_home)) == "b@example.com"


def test_different_refresh_token_with_later_expiry_still_archives_previous_backup(
    manager, temp_home
):
    """Should-fix 2: if refresh_token differs, even a strictly later expiry must archive
    the old slot backup (both in _rescue_displaced and _save_outgoing)."""
    _two_accounts(manager, temp_home)
    slot_a = manager.backup_dir / "slots" / "1"
    slot_b = manager.backup_dir / "slots" / "2"
    old_a = (slot_a / agy_module.TOKEN_NAME).read_bytes()
    old_b = (slot_b / agy_module.TOKEN_NAME).read_bytes()

    # Path 1: _rescue_displaced (same account live, later expiry, DIFFERENT refresh token).
    manager.switch("1")
    newer_diff_rt = _token("a@example.com", "A2", "2026-12-05T00:00:00Z", refresh="A-NEW-RT")
    manager.live_token_path.write_bytes(newer_diff_rt)
    manager.reconcile()
    assert (slot_a / agy_module.TOKEN_NAME).read_bytes() == newer_diff_rt
    assert any(p.read_bytes() == old_a for p in (slot_a / "recovered").glob("*.json"))

    # Path 2: _save_outgoing (switch away from B when B has later expiry and DIFFERENT refresh token).
    manager.switch("2")
    newer_b_diff_rt = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B-NEW-RT")
    manager.live_token_path.write_bytes(newer_b_diff_rt)
    manager.switch("1")
    assert (slot_b / agy_module.TOKEN_NAME).read_bytes() == newer_b_diff_rt
    assert any(p.read_bytes() == old_b for p in (slot_b / "recovered").glob("*.json"))


def test_agy_autoswitch_run_loop_survives_reload_and_emit_errors(manager, temp_home):
    """Should-fix 4: exceptions in _maybe_reload_settings or emit must not kill run_loop."""
    _two_accounts(manager, temp_home)
    root = manager.backup_dir.parent
    active = manager.resolve("2")
    exhausted = [QuotaRow("Gemini Models", "Weekly Limit Remaining", 0, None)]
    with manager._locked():
        manager._record_quota(active, exhausted)

    engine = AgyAutoSwitch(
        manager,
        AgyAutoSwitchSettings(enabled=True),
        dry_run=True,
        clock=lambda: 1000.0,
        backup_root=root,
    )
    stop = Event()
    emitted = []
    reload_calls = [0]

    def flaky_reload():
        reload_calls[0] += 1
        if reload_calls[0] == 1:
            raise OSError("transient settings read failure")

    def flaky_emit(ev):
        emitted.append(ev)
        if len(emitted) == 1:
            raise BrokenPipeError("stdout closed")
        stop.set()

    with patch.object(engine, "_maybe_reload_settings", side_effect=flaky_reload):
        engine.run_loop(stop, flaky_emit, poll_interval=0.05)

    # First tick hit reload error -> emitted error event (which raised BrokenPipeError),
    # loop stayed alive and emitted the second tick's dry-run switch event!
    assert len(emitted) >= 2
    assert emitted[0].status == "error"
    assert emitted[1].status == "dry-run"


@pytest.mark.no_keychain_fake
def test_linux_secret_service_checks_activatable_names_warns_on_probe_failure_and_caches(
    temp_home, monkeypatch, caplog
):
    """Should-fix 5 + Nit 1: detect ListActivatableNames, warn on probe error, cache per manager."""
    monkeypatch.setattr(agy_module.sys, "platform", "linux")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    for var in ("SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION", "WSL_DISTRO_NAME", "WSL_INTEROP"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setattr(agy_module, "_is_container_or_wsl", lambda: False)
    monkeypatch.setattr(agy_module.shutil, "which", lambda name: "/usr/bin/busctl" if name == "busctl" else None)

    # 1. NameHasOwner returns false, but ListActivatableNames includes org.freedesktop.secrets -> active!
    def activatable_probe(cmd, **kwargs):
        if "NameHasOwner" in cmd:
            return agy_module.subprocess.CompletedProcess(cmd, 0, "b false\n", "")
        if "ListActivatableNames" in cmd:
            return agy_module.subprocess.CompletedProcess(
                cmd, 0, 'as 2 "org.freedesktop.DBus" "org.freedesktop.secrets"\n', ""
            )
        raise AssertionError(cmd)

    with patch.object(agy_module.spawn, "run", side_effect=activatable_probe):
        assert agy_module._linux_secret_service_state() == "active"

    # 2. Probe failure returns "unknown" and emits warning in status/switch instead of silently ignoring.
    with patch.object(agy_module.spawn, "run", side_effect=OSError("busctl failed")):
        assert agy_module._linux_secret_service_state() == "unknown"

    calls = [0]

    def counting_state():
        calls[0] += 1
        return "unknown"

    mgr = AgyManager(home=temp_home, process_finder=lambda: [], secret_service_state=counting_state)
    _sign_in(temp_home, "a@example.com", "A1")
    with caplog.at_level("WARNING", logger="claude-swap"):
        st1 = mgr.status()
        st2 = mgr.status()
    assert "keyringWarning" in st1 and "could not be verified" in st1["keyringWarning"]
    assert st2["keyringWarning"] == st1["keyringWarning"]
    # Cached: second call did not re-run the probe.
    assert calls[0] == 1


def test_prune_recovered_logs_warning_without_leaking_secrets(manager, temp_home, caplog):
    """Nit 2: pruning old recovered/ entries emits a warning log with no secrets/emails."""
    _two_accounts(manager, temp_home)
    manager.switch("1")
    with caplog.at_level("WARNING", logger="claude-swap"):
        for idx in range(7):
            same_exp = _token("a@example.com", f"PRUNE{idx}", "2026-12-01T00:00:00Z", refresh="A1")
            manager.live_token_path.write_bytes(same_exp)
            manager.reconcile()
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("Pruned" in m and "slot 1" in m for m in msgs)
    joined = "\n".join(msgs)
    assert "PRUNE" not in joined and "a@example.com" not in joined


@posix_only
def test_auto_loop_exit_lets_inflight_quota_finish_without_sigterm(temp_home, tmp_path, capsys):
    """Items 3 & 4: cswap auto exit lets an in-flight agy -p /quota finish without SIGTERM."""
    started = tmp_path / "started"
    finished = tmp_path / "finished"
    agy = _fake_agy(
        tmp_path,
        f"""
        import pathlib, signal, time
        finished_path = pathlib.Path({str(finished)!r})
        def on_term(*_):
            finished_path.write_text("killed")
            raise SystemExit(143)
        signal.signal(signal.SIGTERM, on_term)
        pathlib.Path({str(started)!r}).write_text("up")
        time.sleep(0.25)
        finished_path.write_text("done")
        print("Gemini Models\\tFive Hour Limit Remaining\\t50%\\t2099-01-01T00:00:00Z")
        """,
    )
    mgr = AgyManager(home=temp_home, agy_bin=agy, process_finder=lambda: [])
    _two_accounts(mgr, temp_home)
    root = mgr.backup_dir.parent
    set_setting(root, "agy.autoswitch.enabled", "true")

    class ShortClaudeEngine:
        def __init__(self, *args, **kwargs):
            pass

        def stop(self):
            pass

        def run_loop(self):
            # Exit Claude's loop while `agy -p /quota` is actively running.
            deadline = agy_module.time.monotonic() + 5.0
            while not started.exists() and agy_module.time.monotonic() < deadline:
                agy_module.time.sleep(0.02)
            assert started.exists()
            return 0

    with patch("claude_swap.autoswitch.AutoSwitchEngine", ShortClaudeEngine), \
         patch.object(agy_module, "find_agy_binary", return_value=agy), \
         patch.object(agy_module, "find_agy_processes", return_value=[]):
        code, out, err = _run_cli(["auto", "--json"], capsys)

    assert code == 0, err
    assert finished.read_text() == "done"
    assert mgr.cached_quota(mgr.resolve("2"))


@pytest.mark.no_keychain_fake
def test_macos_keychain_readback_mismatch_restores_previous_and_rolls_back_switch(
    temp_home, monkeypatch
):
    """Fake `security` returning rc 0 with mangled data restores via `-X` hex and rolls back."""
    import shlex

    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    monkeypatch.setattr(agy_module, "_linux_secret_service_state", lambda: "absent")

    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    tok_b = _token("b@example.com", "B1", "2026-12-01T00:00:00Z")
    raw_a = _b64_kc(tok_a)
    raw_b = _b64_kc(tok_b)

    kc_store: dict[tuple[str, str], str] = {}
    corrupt_next_write = [False]
    seen_stdin_lines: list[str] = []
    write_modes: list[str] = []

    def fake_security(cmd, *, input=None, **kwargs):
        assert cmd[0] == "/usr/bin/security"
        if cmd[1] == "find-generic-password":
            acct = cmd[cmd.index("-a") + 1]
            svc = cmd[cmd.index("-s") + 1]
            val = kc_store.get((svc, acct))
            if val is None:
                return agy_module.subprocess.CompletedProcess(cmd, 44, "", "not found")
            return agy_module.subprocess.CompletedProcess(cmd, 0, val + "\n", "")
        if cmd[1] == "-i":
            assert input is not None
            seen_stdin_lines.append(input)
            parts = shlex.split(input)
            acct = parts[parts.index("-a") + 1]
            svc = parts[parts.index("-s") + 1]
            if "-X" in parts:
                write_modes.append("-X")
                val = bytes.fromhex(parts[parts.index("-X") + 1]).decode("utf-8")
            else:
                write_modes.append("-w")
                val = parts[parts.index("-w") + 1]
            if corrupt_next_write[0]:
                corrupt_next_write[0] = False
                kc_store[(svc, acct)] = val + "-CORRUPTED"
            else:
                kc_store[(svc, acct)] = val
            return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1] == "add-generic-password":
            acct = cmd[cmd.index("-a") + 1]
            svc = cmd[cmd.index("-s") + 1]
            assert "-X" in cmd
            write_modes.append("-X")
            kc_store[(svc, acct)] = bytes.fromhex(cmd[cmd.index("-X") + 1]).decode("utf-8")
            return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1] == "delete-generic-password":
            acct = cmd[cmd.index("-a") + 1]
            svc = cmd[cmd.index("-s") + 1]
            kc_store.pop((svc, acct), None)
            return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected security cmd: {cmd}")

    monkeypatch.setattr("claude_swap.macos_keychain.subprocess.run", fake_security)
    mgr = AgyManager(home=temp_home, process_finder=lambda: [])

    kc_store[("gemini", "antigravity")] = raw_a
    _project(temp_home).parent.mkdir(parents=True, exist_ok=True)
    _project(temp_home).write_text("proj-a")
    mgr.add()

    kc_store[("gemini", "antigravity")] = raw_b
    _project(temp_home).write_text("proj-b")
    mgr.add()

    # Corrupt the write of A -> must detect read-back mismatch, restore raw_b via -X, rollback.
    corrupt_next_write[0] = True
    with pytest.raises(AgyError, match="verification failed.*restored previous login"):
        mgr.switch("1")

    assert write_modes == ["-w", "-X"]
    assert kc_store[("gemini", "antigravity")] == raw_b
    assert _project(temp_home).read_text() == "proj-b"
    assert mgr.status()["number"] == 2

    # Happy path: quote-free go-keyring-base64 value passes read-back verification cleanly.
    res = mgr.switch("1")
    assert res["changed"] and res["account"].number == 1
    assert kc_store[("gemini", "antigravity")] == raw_a
    assert all('\\"' not in line for line in seen_stdin_lines)


def test_macos_keychain_cleanup_failure_warns_keeps_file_and_succeeds(
    manager, temp_home, monkeypatch, block_real_keychain
):
    """Item 2: post-publish stale-file cleanup failure warns and keeps file without rolling back switch."""
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)

    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    tok_b = _token("b@example.com", "B1", "2026-12-01T00:00:00Z")
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_a))
    manager.add()
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_b))
    manager.add()

    distinct_file = _token("b@example.com", "B-FILE", "2026-12-05T00:00:00Z", refresh="B-FILE-RT")
    manager.live_token_path.parent.mkdir(parents=True, exist_ok=True)
    manager.live_token_path.write_bytes(distinct_file)

    with patch.object(manager, "_rescue_displaced", side_effect=OSError("disk full")):
        res = manager.switch("1")

    assert res["changed"] and res["account"].number == 1
    assert any("stale agy token file" in w for w in res["warnings"])
    # Live Keychain and selection both point to slot 1; stale file was kept intact!
    stored = block_real_keychain.get_password("gemini", "antigravity")
    assert token_email(agy_module._decode_macos_keychain_token(stored)) == "a@example.com"
    assert manager.live_token_path.read_bytes() == distinct_file
    assert manager.status()["number"] == 1


def test_macos_keychain_switch_requires_go_keyring_base64_prefix(
    manager, temp_home, monkeypatch, block_real_keychain
):
    """Mac Keychain switch only writes go-keyring-base64: when previous_raw already has that prefix."""
    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)

    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    tok_b = _token("b@example.com", "B1", "2026-12-01T00:00:00Z")
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_a))
    _project(temp_home).parent.mkdir(parents=True, exist_ok=True)
    _project(temp_home).write_text("proj-a")
    manager.add()
    block_real_keychain.set_password("gemini", "antigravity", _b64_kc(tok_b))
    _project(temp_home).write_text("proj-b")
    manager.add()

    # 1. Existing item has go-keyring-base64: -> switch succeeds.
    assert manager.switch("1")["changed"]
    assert block_real_keychain.get_password("gemini", "antigravity") == _b64_kc(tok_a)
    assert _project(temp_home).read_text() == "proj-a"
    assert manager.switch("2")["changed"]
    assert _project(temp_home).read_text() == "proj-b"
    assert manager.status()["number"] == 2

    # 2. Raw JSON, hex, or other unknown previous_raw -> refuse with no change.
    for label, raw_val in [
        ("raw", tok_b.decode()),
        ("hex", tok_b.hex()),
        ("hex-b64", _b64_kc(tok_b).encode("utf-8").hex()),
        ("other", "custom-format:" + base64.b64encode(tok_b).decode("ascii")),
    ]:
        block_real_keychain.set_password("gemini", "antigravity", raw_val)
        _project(temp_home).write_text("proj-b")
        with pytest.raises(AgyError, match="AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1"):
            manager.switch("1")
        assert block_real_keychain.get_password("gemini", "antigravity") == raw_val, label
        assert _project(temp_home).read_text() == "proj-b", label
        assert manager._read_selection()["storageNumber"] == 2, label

    # 3. Missing Keychain item (and no live file) -> refuse with no change.
    block_real_keychain.delete_password("gemini", "antigravity")
    manager.live_token_path.unlink(missing_ok=True)
    with pytest.raises(AgyError, match="AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1"):
        manager.switch("1")
    assert block_real_keychain.get_password("gemini", "antigravity") is None
    assert _project(temp_home).read_text() == "proj-b"
    assert manager._read_selection()["storageNumber"] == 2


@pytest.mark.no_keychain_fake
def test_macos_keychain_restore_failure_reports_relogin_and_slot(temp_home, monkeypatch):
    """When hex -X restore or its read-back fails, report re-login guidance and the saved slot."""
    import shlex

    monkeypatch.setattr(agy_module.sys, "platform", "darwin")
    monkeypatch.delenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", raising=False)
    monkeypatch.setattr(agy_module, "_linux_secret_service_state", lambda: "absent")

    tok_a = _token("a@example.com", "A1", "2026-12-01T00:00:00Z")
    tok_b = _token("b@example.com", "B1", "2026-12-01T00:00:00Z")
    raw_a = _b64_kc(tok_a)
    raw_b = _b64_kc(tok_b)

    kc_store: dict[tuple[str, str], str] = {}
    mode = ["corrupt_both"]  # "corrupt_both" | "fail_restore_write"
    write_modes: list[str] = []

    def fake_security(cmd, *, input=None, **kwargs):
        assert cmd[0] == "/usr/bin/security"
        if cmd[1] == "find-generic-password":
            acct = cmd[cmd.index("-a") + 1]
            svc = cmd[cmd.index("-s") + 1]
            val = kc_store.get((svc, acct))
            if val is None:
                return agy_module.subprocess.CompletedProcess(cmd, 44, "", "not found")
            return agy_module.subprocess.CompletedProcess(cmd, 0, val + "\n", "")
        if cmd[1] == "-i":
            assert input is not None
            parts = shlex.split(input)
            acct = parts[parts.index("-a") + 1]
            svc = parts[parts.index("-s") + 1]
            if "-X" in parts:
                write_modes.append("-X")
                if mode[0] == "fail_restore_write":
                    return agy_module.subprocess.CompletedProcess(cmd, 1, "", "keychain locked")
                val = bytes.fromhex(parts[parts.index("-X") + 1]).decode("utf-8")
                kc_store[(svc, acct)] = val + "-STILL-CORRUPT"
                return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
            write_modes.append("-w")
            val = parts[parts.index("-w") + 1]
            kc_store[(svc, acct)] = val + "-CORRUPT"
            return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[1] == "add-generic-password":
            assert "-X" in cmd
            write_modes.append("-X")
            if mode[0] == "fail_restore_write":
                return agy_module.subprocess.CompletedProcess(cmd, 1, "", "keychain locked")
            acct = cmd[cmd.index("-a") + 1]
            svc = cmd[cmd.index("-s") + 1]
            val = bytes.fromhex(cmd[cmd.index("-X") + 1]).decode("utf-8")
            kc_store[(svc, acct)] = val + "-STILL-CORRUPT"
            return agy_module.subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected security cmd: {cmd}")

    monkeypatch.setattr("claude_swap.macos_keychain.subprocess.run", fake_security)
    mgr = AgyManager(home=temp_home, process_finder=lambda: [])

    kc_store[("gemini", "antigravity")] = raw_a
    _project(temp_home).parent.mkdir(parents=True, exist_ok=True)
    _project(temp_home).write_text("proj-a")
    mgr.add()

    kc_store[("gemini", "antigravity")] = raw_b
    _project(temp_home).write_text("proj-b")
    mgr.add()

    # Case 1: restore write returns rc 0, but read-back still mismatches previous_raw.
    mode[0] = "corrupt_both"
    write_modes.clear()
    with pytest.raises(AgyError) as exc_info:
        mgr.switch("1")
    msg = str(exc_info.value)
    assert "re-login with `agy`" in msg
    assert "slot 2" in msg
    assert "b@example.com" not in msg and "B1" not in msg
    assert write_modes == ["-w", "-X"]
    assert _project(temp_home).read_text() == "proj-b"
    assert mgr._read_selection() is None

    # Case 2: restore write itself fails with non-zero exit code.
    kc_store[("gemini", "antigravity")] = raw_b
    mode[0] = "fail_restore_write"
    write_modes.clear()
    with pytest.raises(AgyError) as exc_info2:
        mgr.switch("1")
    msg2 = str(exc_info2.value)
    assert "re-login with `agy`" in msg2
    assert "slot 2" in msg2
    assert "b@example.com" not in msg2 and "B1" not in msg2
    assert write_modes == ["-w", "-X"]
    assert _project(temp_home).read_text() == "proj-b"
    assert mgr._read_selection() is None


# -- agy usage visibility (list cache + auto status lines) -------------------


def test_agy_list_json_and_human_show_cached_quota_without_running_agy(
    manager, temp_home, capsys
):
    _sign_in(temp_home, "main@example.com", "A1")
    manager.add(alias="main")
    _sign_in(temp_home, "sub@example.com", "B1")
    manager.add(alias="sub")
    _sign_in(temp_home, "never@example.com", "C1")
    manager.add()
    manager.switch("sub")

    main_acc = manager.resolve("main")
    sub_acc = manager.resolve("sub")
    with manager._locked():
        manager._record_quota(
            main_acc,
            [
                QuotaRow("Gemini Models", "Five Hour Limit Remaining", 100.0, "2020-01-01T00:00:00Z"),
                QuotaRow("Gemini Models", "Weekly Limit Remaining", 60.0, "2099-01-08T00:00:00Z"),
            ],
            fetched_at=1796179000.0,
        )
        manager._record_quota(
            sub_acc,
            [
                QuotaRow("Gemini Models", "Five Hour Limit Remaining", 92.0, "2099-01-01T05:00:00Z"),
                QuotaRow("Gemini Models", "Weekly Limit Remaining", 79.0, "2099-01-08T00:00:00Z"),
                QuotaRow("Claude and GPT models", "Weekly Limit Remaining", 100.0, None),
            ],
            fetched_at=1796179175.0,
        )

    with patch.object(agy_module, "find_agy_processes", return_value=[]), \
         patch.object(agy_module.subprocess, "run", side_effect=AssertionError("must not run agy")):
        code, out, err = _run_cli(["agy", "list", "--json"], capsys)
        assert code == 0, err
        data = json.loads(out)
        assert data["schemaVersion"] == 1
        by_num = {row["number"]: row for row in data["accounts"]}
        assert by_num[1]["usage"] == {
            "fetchedAt": "2026-12-02T02:36:40Z",
            "fiveHour": {"usedPercent": 0.0, "resetsAt": "2020-01-01T00:00:00Z"},
            "weekly": {"usedPercent": 40.0, "resetsAt": "2099-01-08T00:00:00Z"},
        }
        assert by_num[2]["active"] is True
        assert by_num[2]["usage"] == {
            "fetchedAt": "2026-12-02T02:39:35Z",
            "fiveHour": {"usedPercent": 8.0, "resetsAt": "2099-01-01T05:00:00Z"},
            "weekly": {"usedPercent": 21.0, "resetsAt": "2099-01-08T00:00:00Z"},
        }
        assert by_num[3]["usage"] is None

        code, human_out, err = _run_cli(["agy", "list"], capsys)
        assert code == 0, err
        lines = [line for line in human_out.splitlines() if line.strip()]
        assert any("1: main@example.com" in line and "5h ? · 7d 40%" in line for line in lines)
        assert any("2: sub@example.com" in line and "5h 8% · 7d 21%" in line for line in lines)
        assert any("3: never@example.com" in line and "5h" not in line and "7d" not in line for line in lines)


def test_agy_cached_quota_reads_legacy_list_format_with_mtime_fetched_at(manager, temp_home):
    _two_accounts(manager, temp_home)
    acc = manager.resolve("2")
    legacy_rows = [
        QuotaRow("Gemini Models", "Five Hour Limit Remaining", 80.0, "2099-01-01T05:00:00Z").to_json(),
        QuotaRow("Gemini Models", "Weekly Limit Remaining", 55.0, "2099-01-08T00:00:00Z").to_json(),
    ]
    quota_path = manager._quota_path(acc)
    quota_path.write_text(json.dumps(legacy_rows), encoding="utf-8")
    os.utime(quota_path, (1796179175, 1796179175))

    usage = manager.cached_usage_json(acc)
    assert usage == {
        "fetchedAt": "2026-12-02T02:39:35Z",
        "fiveHour": {"usedPercent": 20.0, "resetsAt": "2099-01-01T05:00:00Z"},
        "weekly": {"usedPercent": 45.0, "resetsAt": "2099-01-08T00:00:00Z"},
    }


def test_agy_auto_below_threshold_emits_on_fresh_fetch_dedupes_between_and_hides_emails(
    manager, temp_home
):
    _sign_in(temp_home, "main-secret@example.com", "A1")
    manager.add(alias="main")
    _sign_in(temp_home, "sub-secret@example.com", "B1")
    manager.add(alias="sub")

    main_acc = manager.resolve("main")
    sub_acc = manager.resolve("sub")
    with manager._locked():
        manager._record_quota(
            main_acc,
            [
                QuotaRow("Gemini Models", "Five Hour Limit Remaining", 100.0, "2099-01-01T05:00:00Z"),
                QuotaRow("Gemini Models", "Weekly Limit Remaining", 60.0, "2099-01-08T00:00:00Z"),
            ],
            fetched_at=1796178000.0,
        )

    fresh_rows = [
        QuotaRow("Gemini Models", "Weekly Limit Remaining", 79.0, "2099-01-08T00:00:00Z"),
        QuotaRow("Gemini Models", "Five Hour Limit Remaining", 92.0, "2099-01-01T05:00:00Z"),
    ]
    clock = [1796179175.0]
    engine = AgyAutoSwitch(
        manager,
        AgyAutoSwitchSettings(enabled=True, threshold=90.0, interval_seconds=300.0),
        clock=lambda: clock[0],
    )
    with patch.object(manager, "_usage_locked", return_value=(sub_acc, sub_acc.email, fresh_rows)) as quota:
        # Tick 1 (t=0): fresh quota fetched -> emits poll + below-threshold no-switch.
        events1 = engine.tick_events()
        assert quota.call_count == 1
        assert [e.kind for e in events1] == ["agy-poll", "agy-no-switch"]
        assert events1[0].human() == (
            "agy Account 2 [sub]: 5h 8% · 7d 21% used (switch at 90%) "
            "| others: #1 [main]: 5h 0% · 7d 40%"
        )
        assert events1[1].human() == "agy no switch: below-threshold (7d 21% < 90%)"
        assert events1[0].outcome == TickOutcome.NO_ACTION
        assert events1[1].outcome == TickOutcome.NO_ACTION
        poll_json = events1[0].to_json()
        no_switch_json = events1[1].to_json()
        assert poll_json["provider"] == "agy"
        assert poll_json["active"] == 2
        assert poll_json["activeAlias"] == "sub"
        assert poll_json["windowsPct"] == {"2": {"5h": 8.0, "7d": 21.0}, "1": {"5h": 0.0, "7d": 40.0}}
        assert poll_json["fetchedAt"] == "2026-12-02T02:39:35Z"
        assert no_switch_json["active"] == 2
        assert no_switch_json["reason"] == "below-threshold"
        assert no_switch_json["detail"] == "7d 21% < 90%"
        for text in (
            events1[0].human(), events1[1].human(),
            json.dumps(poll_json), json.dumps(no_switch_json),
        ):
            assert "example.com" not in text

        # Intermediate ticks before 300s interval -> silent (no spam between fetches).
        for dt in (15.0, 60.0, 299.0):
            clock[0] = 1796179175.0 + dt
            assert engine.tick_events() == []
        assert quota.call_count == 1

        # Next fresh fetch at +300s -> emits again even if percentages are unchanged.
        clock[0] = 1796179175.0 + 300.0
        events2 = engine.tick_events()
        assert quota.call_count == 2
        assert [e.kind for e in events2] == ["agy-poll", "agy-no-switch"]
        assert events2[0].to_json()["fetchedAt"] == "2026-12-02T02:44:35Z"


def test_agy_auto_dry_run_below_threshold_emits_once_and_dedupes(manager, temp_home):
    _two_accounts(manager, temp_home)
    sub_acc = manager.resolve("2")
    with manager._locked():
        manager._record_quota(
            sub_acc,
            [QuotaRow("Gemini Models", "Five Hour Limit Remaining", 85.0, "2099-01-01T05:00:00Z")],
            fetched_at=1796179175.0,
        )
    engine = AgyAutoSwitch(
        manager,
        AgyAutoSwitchSettings(enabled=True, threshold=90.0, weekly_threshold=95.0),
        dry_run=True,
        clock=lambda: 1796179200.0,
    )
    events1 = engine.tick_events()
    assert [e.kind for e in events1] == ["agy-poll", "agy-no-switch"]
    assert "switch at 90%, 7d 95%" in events1[0].human()
    assert "5h 15% < 90%" in events1[1].human()
    assert engine.tick_events() == []


def test_auto_cli_startup_line_and_below_threshold_once(manager, temp_home, capsys):
    class ShortClaudeEngine:
        def __init__(self, *args, **kwargs):
            pass

        def tick(self):
            return TickOutcome.NO_ACTION

        def stop(self):
            pass

        def run_loop(self):
            return 0

    _sign_in(temp_home, "main@example.com", "A1")
    manager.add(alias="main")
    _sign_in(temp_home, "sub@example.com", "B1")
    manager.add(alias="sub")
    sub_acc = manager.resolve("sub")
    root = manager.backup_dir.parent

    fresh_rows = [
        QuotaRow("Gemini Models", "Five Hour Limit Remaining", 92.0, "2099-01-01T05:00:00Z"),
        QuotaRow("Gemini Models", "Weekly Limit Remaining", 79.0, "2099-01-08T00:00:00Z"),
    ]

    with patch("claude_swap.autoswitch.AutoSwitchEngine", ShortClaudeEngine), \
         patch.object(AgyManager, "_usage_locked", return_value=(sub_acc, sub_acc.email, fresh_rows)), \
         patch.object(agy_module, "find_agy_processes", return_value=[]):
        # Loop startup line when agy auto-switch is off.
        code, out, err = _run_cli(["auto"], capsys)
        assert code == 0, err
        assert "agy auto-switch: off (enable with cswap config set agy.autoswitch.enabled true)" in out

        # Enable agy auto-switch and check loop startup line.
        set_setting(root, "agy.autoswitch.enabled", "true")
        code, out, err = _run_cli(["auto"], capsys)
        assert code == 0, err
        assert "agy auto-switch: on (threshold 90%, every 300s)" in out

        # `--once` below threshold exits 2 (NO_ACTION) and prints status + no-switch without emails.
        manager._poll_path.unlink(missing_ok=True)
        code, out, err = _run_cli(["auto", "--once"], capsys)
        assert code == 2, err
        assert "agy Account 2 [sub]: 5h 8% · 7d 21% used (switch at 90%)" in out
        assert "agy no switch: below-threshold (7d 21% < 90%)" in out
        assert "@example.com" not in out

        # `--once --json` below threshold exits 2 and emits agy-poll + agy-no-switch JSONL.
        manager._poll_path.unlink(missing_ok=True)
        code, out, err = _run_cli(["auto", "--once", "--json"], capsys)
        assert code == 2, err
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert [e["event"] for e in events] == ["agy-poll", "agy-no-switch"]
        assert "@example.com" not in out


def test_agy_list_never_reconciles_drifted_live_login(manager, temp_home, capsys):
    """Read-only agy list / rows() must not rewrite the live login even when locks are free."""
    _two_accounts(manager, temp_home)
    manager.switch("1")
    drifted = _token("b@example.com", "B2", "2026-12-05T00:00:00Z", refresh="B1")
    manager.live_token_path.write_bytes(drifted)

    # Even with no live lock held, `rows()` and `cswap agy list --json` must not mutate live login.
    rows = manager.rows()
    assert _live(temp_home) == drifted
    assert rows[0]["selected"] is True and rows[0]["reconcilePending"] is True
    assert rows[1]["active"] is True

    code, out, err = _run_cli(["agy", "list", "--json"], capsys)
    assert code == 0, err
    assert _live(temp_home) == drifted
    parsed = json.loads(out)["accounts"]
    assert parsed[0]["selected"] is True and parsed[0]["reconcilePending"] is True


def test_agy_autoswitch_treats_lock_busy_as_pending_not_error(manager, temp_home):
    from claude_swap.agy import AgyLockBusy

    _two_accounts(manager, temp_home)
    active = manager.resolve("2")
    engine = AgyAutoSwitch(manager, AgyAutoSwitchSettings(enabled=True), clock=lambda: 1000.0)

    # Lock contention during auto_snapshot -> quiet pending (not error).
    with patch.object(manager, "auto_snapshot", side_effect=AgyLockBusy("busy")):
        event = engine.tick()
        assert event is not None
        assert event.status == "pending"
        assert event.exhausted is False

    # Lock contention during switch -> pending (not error).
    over = [QuotaRow("Gemini Models", "Five Hour Limit Remaining", 5.0, "2099-01-01T05:00:00Z")]
    with manager._locked():
        manager._record_quota(active, over, fetched_at=1000.0)
    engine2 = AgyAutoSwitch(manager, AgyAutoSwitchSettings(enabled=True), clock=lambda: 1000.0)
    with patch.object(manager, "auto_snapshot", return_value=(active, manager.accounts(), False)), \
         patch.object(manager, "switch", side_effect=AgyLockBusy("busy")):
        event2 = engine2.tick()
        assert event2 is not None
        assert event2.status == "pending"
        assert event2.exhausted is False
