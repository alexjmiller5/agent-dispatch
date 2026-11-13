"""Native Herdr backend. A named terminal and task label survive daemon restarts."""

import json
import subprocess

from .herdr import HerdrError


class Core:
    def __init__(self, executable="herdr-core"):
        self.executable = executable

    def rpc(self, method, **params):
        try:
            result = subprocess.run(
                [self.executable, "connect"],
                input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                + "\n",
                capture_output=True,
                text=True,
                timeout=75,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise HerdrError("unavailable", f"{type(error).__name__}: {error}") from None
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            raise HerdrError("unavailable", "Core returned no valid reply") from None
        if "error" in reply:
            error = reply["error"]
            raise HerdrError(error.get("data", {}).get("kind", "failed"), error["message"])
        if result.returncode or "result" not in reply:
            raise HerdrError("unavailable", "Core request failed")
        return reply["result"]

    def get(self, name, task):
        try:
            record = self.rpc("terminal.get", terminal=name)
        except HerdrError as error:
            if error.code == "not_found":
                raise HerdrError("agent_not_found", name) from None
            raise
        if record.get("state") != "live" or record.get("labels", {}).get("dispatch.task") != task:
            raise HerdrError(
                "unsafe_adoption", "Named terminal is finished or belongs to another task"
            )
        return record

    def start(self, name, spec, cwd, title, workspace, task):
        if not workspace:
            raise HerdrError("configuration", "Native dispatch requires an explicit Herdr space id")
        document = self.rpc("doc.get", name="herdr-app").get("value") or {}
        if not any(space.get("id") == workspace for space in document.get("spaces", [])):
            raise HerdrError("configuration", "Native Herdr space does not exist")
        argv = [spec.kind, *(["--no-daemon"] if spec.kind == "codex" else []), *spec.args()]
        record = self.rpc(
            "terminal.run",
            name=name,
            argv=argv,
            cwd=str(cwd),
            no_parent=True,
            no_notify=True,
            labels={"herdr.space": workspace, "dispatch.task": task, "session.title": title[:24]},
        )
        return record["address"]

    def ready(self, name):
        result = self.rpc("terminal.wait", terminal=name, timeout=60)
        if result.get("status") != "idle" or result.get("reason") != "status":
            raise HerdrError("not_ready", f"Native agent is not idle: {result.get('status')}")

    def prompt(self, name, text):
        result = self.rpc("terminal.send", terminal=name, text=text, **{"if": "idle"})
        if result.get("started") is not True:
            raise HerdrError(
                "uncertain_delivery",
                "Prompt submitted but no working acknowledgement; inspect terminal",
            )

    def close(self, terminal):
        # Preserve startup/trust/auth failures in the desktop for the user to resolve.
        pass
