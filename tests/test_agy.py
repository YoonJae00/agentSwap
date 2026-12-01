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


def _token(email: str, secret: str, expiry: str = "2026-12-01T00:00:00Z") -> bytes:
    return json.dumps(
        {
            "token": {
                "access_token": f"access-{secret}",
                "token_type": "Bearer",
                "refresh_token": f"refresh-{secret}",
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
            {"number": 1, "email": "a@example.com", "active": False, "alias": "work"},
            {"number": 2, "email": "b@example.com", "active": True},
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
        payload = json.loads(out)
        assert (payload["event"], payload["status"], payload["target"]) == ("agy-auto", "switched", 1)
        assert "@example.com" not in out
        assert manager.status()["number"] == 1
        quota.assert_called_once()


def test_reconcile_rescues_newer_displaced_token_and_restores_selection(manager, temp_home, capsys):
    _two_accounts(manager, temp_home)
    manager.switch("work")
    winner = _live(temp_home)
    rotated = _token("b@example.com", "B2", "2026-12-05T00:00:00Z")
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
    fresh = _token("b@example.com", "B-fresh", "2026-12-06T00:00:00Z")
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
    rotated = _token("b@example.com", "B2", "2026-12-05T00:00:00Z")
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
        successor = _token("b@example.com", "B2", "2026-12-05T00:00:00Z")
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
    first = _token("b@example.com", "B2", "2026-12-05T00:00:00Z")
    second = _token("b@example.com", "B3", "2026-12-06T00:00:00Z")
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
    successor = _token("a@example.com", "A2", "2026-12-06T00:00:00Z")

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
