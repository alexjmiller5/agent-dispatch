"""agent-account: run Claude or Codex on a signed-in account that has usage left.

Accounts come from $AGENT_ACCOUNTS_CONFIG or $XDG_CONFIG_HOME/agent-accounts/config.json:

    {"min_percent": 5, "accounts": [
      {"name": "claude-1", "provider": "claude"},
      {"name": "claude-2", "provider": "claude", "home": "~/.claude-2"}]}

Order is preference: `run` uses the first account of the provider with at least
min_percent left. A home of null is the agent's default login. Usage comes from
quota-axi, read with each account's CLAUDE_CONFIG_DIR / CODEX_HOME.

    agent-account status [--json]
    agent-account run claude|codex [--account NAME] [agent args...]
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PROVIDERS = ("claude", "codex")
HOME_VARIABLE = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
CACHE_SECONDS = 60


@dataclass(frozen=True)
class Account:
    name: str
    provider: str
    home: str | None

    def env(self, base) -> dict[str, str]:
        env = dict(base)
        variable = HOME_VARIABLE[self.provider]
        env.pop(variable, None)
        if self.home:
            env[variable] = self.home
        env["AGENT_ACCOUNT"] = self.name
        return env


@dataclass(frozen=True)
class Config:
    accounts: list[Account]
    min_percent: float
    commands: dict[str, str]  # provider -> the real agent executable

    def of(self, provider: str) -> list[Account]:
        return [a for a in self.accounts if a.provider == provider]


def config_path() -> Path:
    if explicit := os.environ.get("AGENT_ACCOUNTS_CONFIG"):
        return Path(explicit)
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "agent-accounts" / "config.json"


def load(path: Path | None = None) -> Config:
    try:
        raw = json.loads((path or config_path()).read_text())
    except FileNotFoundError:
        raw = {"accounts": [{"name": f"{p}-1", "provider": p} for p in PROVIDERS]}
    accounts = []
    for item in raw["accounts"]:
        if item["provider"] not in PROVIDERS:
            raise ValueError(f"unknown provider {item['provider']!r}")
        home = item.get("home")
        accounts.append(
            Account(item["name"], item["provider"], os.path.expanduser(home) if home else None)
        )
    return Config(accounts, float(raw.get("min_percent", 5)), dict(raw.get("commands") or {}))


def parse_quota(text: str) -> dict[str, float | None]:
    """quota-axi --json -> {provider: effective percent left across all models}."""
    try:
        providers = json.loads(text)["providers"]
    except (ValueError, KeyError, TypeError):
        return {}
    out = {}
    for provider in providers:
        known = [
            a.get("effectivePercentRemaining")
            for a in (provider.get("quotaSemantics") or {}).get("effectiveAvailability") or []
            if a.get("scope") == "all_models" and a.get("status") == "known"
        ]
        out[provider.get("provider")] = known[0] if known else None
    return out


def _cache_root() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")


def percent(account: Account, quota_axi: str = "quota-axi") -> float | None:
    """Percent left on one account, or None when unmeasured. Cached briefly so
    every `cc` start does not wait on the network."""
    cache = _cache_root() / "agent-account" / f"{account.name}.json"
    try:
        cached = json.loads(cache.read_text())
        if cached["home"] == account.home and time.time() - cached["at"] < CACHE_SECONDS:
            return cached["percent"]
    except (OSError, ValueError, KeyError):
        pass
    env = account.env(os.environ)
    if account.provider == "codex":
        # quota-axi keeps one stale-fallback cache per user; Codex snapshots carry
        # no account identity, so each Codex account gets its own.
        env["XDG_CACHE_HOME"] = str(_cache_root() / "agent-account" / "quota-axi" / account.name)
        env.setdefault("CODEX_HOME", str(Path.home() / ".codex"))
    try:
        result = subprocess.run(
            [quota_axi, "--provider", account.provider, "--json"],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = parse_quota(result.stdout).get(account.provider)
    if value is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"home": account.home, "at": time.time(), "percent": value}))
    return value


def pick(
    accounts: list[Account], floor: float, read: Callable[[Account], float | None]
) -> tuple[Account | None, dict[str, float | None]]:
    """First account in preference order with at least `floor` percent left."""
    seen = {}
    for account in accounts:
        seen[account.name] = left = read(account)
        if left is not None and left >= floor:
            return account, seen
    return None, seen


def describe(seen: dict[str, float | None]) -> str:
    return ", ".join(
        f"{n} {v:g}%" if v is not None else f"{n} not measured" for n, v in seen.items()
    )


def run_argv(config: Config, args: list[str], read, env=None) -> tuple[Account | None, list[str]]:
    """Parse `run` arguments into (account, agent argv). None: leave the
    environment as the caller set it."""
    env = os.environ if env is None else env
    if not args or args[0] not in PROVIDERS:
        raise SystemExit("usage: agent-account run claude|codex [--account NAME] [args...]")
    provider, rest = args[0], args[1:]
    command = [config.commands.get(provider, provider)]
    candidates = config.of(provider)
    if rest[:1] == ["--account"]:
        name = rest[1] if len(rest) > 1 else ""
        chosen = [a for a in candidates if a.name == name]
        if not chosen:
            raise SystemExit(
                f"unknown account {name!r}; known: {', '.join(a.name for a in candidates)}"
            )
        return chosen[0], [*command, *rest[2:]]
    if env.get(HOME_VARIABLE[provider]) and not env.get("AGENT_ACCOUNT"):
        return None, [*command, *rest]  # a home the caller chose by hand
    account, seen = pick(candidates, config.min_percent, read)
    if account is None:
        # Still start, so sign-in and the agent's own limit message stay reachable.
        account = candidates[0]
        print(
            f"agent-account: no {provider} account has {config.min_percent:g}% left "
            f"({describe(seen)}); using {account.name}",
            file=sys.stderr,
        )
    return account, [*command, *rest]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    config = load()
    if argv[:1] == ["status"]:
        rows = [
            {"name": a.name, "provider": a.provider, "home": a.home, "percent_left": percent(a)}
            for a in config.accounts
        ]
        if "--json" in argv:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                left = row["percent_left"]
                print(
                    f"{row['name']:<12} {left:g}% left"
                    if left is not None
                    else f"{row['name']:<12} not measured"
                )
        return 0
    if argv[:1] == ["run"]:
        account, command = run_argv(config, argv[1:], percent)
        env = account.env(os.environ) if account else os.environ
        os.execvpe(command[0], command, env)
    print(__doc__, file=sys.stderr)
    return 2


def cli() -> int:
    return main()
