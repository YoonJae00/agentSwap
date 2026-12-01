"""Tests for the agy (Antigravity CLI) account slots and `cswap agy`."""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import cli, paths
from claude_swap.agy import AgyError, AgyManager, parse_quota, token_email

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake agy is a POSIX script")


def _token(email: str, secret: str) -> bytes:
    return json.dumps(
        {
            "token": {
                "access_token": f"access-{secret}",
                "token_type": "Bearer",
                "refresh_token": f"refresh-{secret}",
                "expiry": "2026-12-01T00:00:00Z",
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


def test_switch_refuses_while_agy_runs_unless_forced(temp_home):
    manager = AgyManager(home=temp_home, process_finder=lambda: [4242])
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="4242"):
        manager.switch("1")
    assert token_email(_live(temp_home)) == "b@example.com"

    result = manager.switch("1", force=True)
    assert result["changed"] and result["warnings"]
    assert token_email(_live(temp_home)) == "a@example.com"


def test_switch_refuses_when_processes_cannot_be_listed(temp_home):
    manager = AgyManager(home=temp_home, process_finder=lambda: None)
    _two_accounts(manager, temp_home)
    with pytest.raises(AgyError, match="Could not check"):
        manager.switch("1")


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
            {"token": {"refresh_token": "NEW"}, "id_token_email": "new@example.com"}))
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
