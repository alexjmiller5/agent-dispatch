"""The Herdr CLI as a function: herdr("tab", "create", ...) returns parsed JSON
(plain text for `agent read`) or raises HerdrError with Herdr's error code."""

import json
import subprocess


class HerdrError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


class Herdr:
    def __init__(self, executable: str, session: str):
        self.base = [executable, "--session", session]

    def __call__(self, *args: str):
        try:
            result = subprocess.run(
                [*self.base, *args], capture_output=True, text=True, timeout=180, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise HerdrError("unavailable", f"{type(error).__name__}: {error}") from None
        if result.returncode:
            text = (result.stderr or result.stdout).strip()
            try:
                error = json.loads(text)["error"]
                raise HerdrError(error["code"], error["message"])
            except (ValueError, KeyError, TypeError):
                raise HerdrError("failed", text[:300]) from None
        if args[:2] == ("agent", "read"):
            return result.stdout
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def get(self, name, task):
        return self("agent", "get", name)

    def start(self, name, spec, cwd, title, workspace, task):
        destination = ("--workspace", workspace) if workspace else ()
        created = self(
            "tab",
            "create",
            *destination,
            "--cwd",
            str(cwd),
            "--label",
            title,
            "--no-focus",
        )
        tab = created["result"]["tab"]["tab_id"]
        pane = created["result"]["root_pane"]["pane_id"]
        try:
            self(
                "agent",
                "start",
                name,
                "--kind",
                spec.kind,
                "--pane",
                pane,
                "--timeout",
                "90000",
                "--",
                *spec.args(),
            )
        except HerdrError:
            self.close(tab)
            raise
        return tab

    def ready(self, name):
        self("agent", "wait", name, "--until", "idle", "--timeout", "90000")

    def prompt(self, name, text):
        self("agent", "prompt", name, text, "--wait", "--until", "working", "--timeout", "30000")

    def enter(self, name):
        self("agent", "send-keys", name, "enter")

    def close(self, tab):
        try:
            self("tab", "close", tab)
        except HerdrError:
            pass
