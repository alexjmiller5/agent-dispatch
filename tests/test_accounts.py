import json

import pytest

from agent_dispatch import accounts
from agent_dispatch.accounts import Account, load, pick, run_argv


def write_config(tmp_path, **extra):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "min_percent": 5,
                "accounts": [
                    {"name": "claude-1", "provider": "claude"},
                    {"name": "claude-2", "provider": "claude", "home": "~/.claude-2"},
                    {"name": "codex-1", "provider": "codex", "home": "~/.codex"},
                ],
                **extra,
            }
        )
    )
    return path


def test_load_reads_accounts_in_order_and_expands_homes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(write_config(tmp_path))
    assert [a.name for a in config.accounts] == ["claude-1", "claude-2", "codex-1"]
    assert config.accounts[0].home is None
    assert config.accounts[1].home == str(tmp_path / ".claude-2")
    assert config.min_percent == 5


def test_load_without_config_has_one_default_account_per_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(tmp_path / "missing.json")
    assert [(a.name, a.provider) for a in config.accounts] == [
        ("claude-1", "claude"),
        ("codex-1", "codex"),
    ]


def test_env_sets_the_login_home_and_names_the_account(tmp_path):
    base = {"CLAUDE_CONFIG_DIR": "/elsewhere", "PATH": "/bin"}
    first = Account("claude-1", "claude", None).env(base)
    assert "CLAUDE_CONFIG_DIR" not in first and first["AGENT_ACCOUNT"] == "claude-1"
    second = Account("claude-2", "claude", "/h/.claude-2").env(base)
    assert second["CLAUDE_CONFIG_DIR"] == "/h/.claude-2" and second["PATH"] == "/bin"
    codex = Account("codex-1", "codex", "/h/.codex").env({})
    assert codex["CODEX_HOME"] == "/h/.codex" and codex["AGENT_ACCOUNT"] == "codex-1"


def test_pick_uses_the_first_account_with_usage_left():
    a1, a2 = Account("claude-1", "claude", None), Account("claude-2", "claude", "/x")
    left = {"claude-1": 3, "claude-2": 80}
    assert pick([a1, a2], 5, lambda a: left[a.name]) == (a2, {"claude-1": 3, "claude-2": 80})
    left["claude-1"] = 40
    chosen, seen = pick([a1, a2], 5, lambda a: left[a.name])
    assert chosen is a1 and seen == {"claude-1": 40}  # stops reading once one qualifies


def test_pick_returns_none_when_every_account_is_out_or_unmeasured():
    a1, a2 = Account("claude-1", "claude", None), Account("claude-2", "claude", "/x")
    chosen, seen = pick([a1, a2], 5, lambda a: {"claude-1": 0, "claude-2": None}[a.name])
    assert chosen is None and seen == {"claude-1": 0, "claude-2": None}


def test_run_argv_routes_to_a_pinned_account(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(write_config(tmp_path))
    account, argv = run_argv(config, ["claude", "--account", "claude-2", "--resume", "x"], None)
    assert account.name == "claude-2" and argv == ["claude", "--resume", "x"]


def test_run_argv_rejects_an_unknown_account(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(SystemExit, match="unknown account"):
        run_argv(load(write_config(tmp_path)), ["claude", "--account", "nope"], None)


def test_run_argv_routes_by_usage_and_refuses_when_all_are_out(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(write_config(tmp_path))
    left = {"claude-1": 0, "claude-2": 50}
    account, argv = run_argv(config, ["claude", "-p", "hi"], lambda a: left[a.name], {})
    assert account.name == "claude-2" and argv == ["claude", "-p", "hi"]
    left["claude-2"] = 1
    account, argv = run_argv(config, ["claude"], lambda a: left[a.name], {})
    assert account.name == "claude-1"  # all out: still starts, on the first account


def test_run_argv_execs_the_configured_real_command(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(write_config(tmp_path, commands={"claude": "/opt/bin/claude"}))
    _, argv = run_argv(config, ["claude", "--account", "claude-1", "-p", "x"], None)
    assert argv == ["/opt/bin/claude", "-p", "x"]


def test_run_argv_respects_a_home_the_caller_set_by_hand(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = load(write_config(tmp_path))
    by_hand = {"CLAUDE_CONFIG_DIR": "/somewhere"}
    assert run_argv(config, ["claude", "/login"], None, by_hand) == (None, ["claude", "/login"])
    # A home the router set earlier is re-routed for each new session.
    inherited = {"CLAUDE_CONFIG_DIR": "/h/.claude-2", "AGENT_ACCOUNT": "claude-2"}
    account, _ = run_argv(config, ["claude"], lambda a: 50, inherited)
    assert account.name == "claude-1"


def test_percent_reads_quota_axi_with_the_account_env(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    calls = []

    def fake_run(argv, env, **_):
        calls.append((argv, env))
        report = {
            "providers": [
                {
                    "provider": "codex",
                    "quotaSemantics": {
                        "effectiveAvailability": [
                            {
                                "scope": "all_models",
                                "status": "known",
                                "effectivePercentRemaining": 42,
                            }
                        ]
                    },
                }
            ]
        }
        return type("R", (), {"stdout": json.dumps(report), "returncode": 0})()

    monkeypatch.setattr(accounts.subprocess, "run", fake_run)
    account = Account("codex-2", "codex", "/h/.codex-2")
    assert accounts.percent(account) == 42
    assert accounts.percent(account) == 42  # second read comes from the short cache
    ((argv, env),) = calls
    assert argv[1:] == ["--provider", "codex", "--json"]
    assert env["CODEX_HOME"] == "/h/.codex-2"
    # Codex reads keep their stale fallback per account, never another account's.
    assert env["XDG_CACHE_HOME"].endswith("codex-2")
