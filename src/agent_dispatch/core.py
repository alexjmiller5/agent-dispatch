"""Native Herdr backend. A named terminal and task label survive daemon restarts."""

import json
import os
import shlex
import signal
import subprocess
import time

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

    def authenticated(self, kind):
        """Use the agent's native credential store in this launch context."""
        argv = [kind, "login", "status"] if kind == "codex" else [kind, "auth", "status", "--json"]
        try:
            result = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
            if result.returncode:
                return False
            if kind == "codex":
                return True
            status = json.loads(result.stdout)
            return isinstance(status, dict) and status.get("loggedIn") is True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return False

    def start(self, name, spec, cwd, title, workspace, task):
        if not self.authenticated(spec.kind):
            raise HerdrError("auth_pending", f"Waiting for {spec.kind} native sign-in")
        # One unresolved startup per provider, including across daemon restarts.
        for terminal in self.rpc("terminal.list").get("terminals", []):
            if (
                terminal.get("state") == "live"
                and terminal.get("labels", {}).get("dispatch.task")
                and not terminal.get("labels", {}).get("session.id")
                and (terminal.get("status") or {}).get("state") not in ("idle", "working", "done")
                and (
                    terminal.get("foreground", {}).get("name") == spec.kind
                    or (
                        spec.kind == "codex"
                        and terminal.get("labels", {}).get("dispatch.auth-restart")
                    )
                )
            ):
                raise HerdrError("auth_pending", f"Waiting for {spec.kind} startup")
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
            # Match the service's executable lookup even when Core started outside its shell.
            env={"PATH": os.environ.get("PATH", os.defpath)},
            no_parent=True,
            no_notify=True,
            labels={"herdr.space": workspace, "dispatch.task": task, "session.title": title[:24]},
        )
        return record["address"]

    def recover_auth(self, name):
        """A blank Codex process does not reload a sign-in completed elsewhere."""
        record = self.rpc("terminal.get", terminal=name)
        pending = record.get("labels", {}).get("dispatch.auth-restart")
        if pending:
            restart = json.loads(pending)
            if (
                record.get("foreground", {}).get("name") == "codex"
                and record.get("pid") != restart["pid"]
            ):
                self.rpc("terminal.label", terminal=name, labels={"dispatch.auth-restart": ""})
                return
            if restart["phase"] == "launching":
                raise HerdrError("not_ready", "Uncertain startup relaunch; inspect terminal")
        else:
            argv = record.get("argv") or []
            if (
                record.get("state") != "live"
                or record.get("status")
                or record.get("labels", {}).get("session.id")
                or not record.get("labels", {}).get("dispatch.task")
                or not argv
                or os.path.basename(argv[0]) != "codex"
                or record.get("foreground", {}).get("pid") != record.get("pid")
            ):
                return
            text = self.rpc("terminal.read", terminal=name).get("text", "")
            if "Choose how you want to use Codex." not in text or not self.authenticated("codex"):
                return
            restart = {"argv": argv, "pid": record["pid"], "phase": "stopping"}
            self.rpc(
                "terminal.label",
                terminal=name,
                labels={"dispatch.auth-restart": json.dumps(restart)},
            )
        if record.get("pid") == restart["pid"]:
            self.rpc("terminal.keep", terminal=name, keep=True)
            try:
                os.kill(record["pid"], signal.SIGTERM)
            except ProcessLookupError:
                raise HerdrError("not_ready", "Startup process changed") from None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            current = self.rpc("terminal.get", terminal=name)
            if current.get("pid") != restart["pid"] and current.get("foreground", {}).get(
                "name"
            ) in ("zsh", "bash", "sh", "fish"):
                restart["phase"] = "launching"
                self.rpc(
                    "terminal.label",
                    terminal=name,
                    labels={"dispatch.auth-restart": json.dumps(restart)},
                )
                self.rpc("terminal.send", terminal=name, text=shlex.join(restart["argv"]))
                return
            time.sleep(0.2)
        raise HerdrError("not_ready", "Waiting for startup shell recovery")

    def ready(self, name):
        self.recover_auth(name)
        result = self.rpc("terminal.wait", terminal=name, timeout=60)
        if result.get("status") != "idle" or result.get("reason") != "status":
            raise HerdrError("not_ready", f"Native agent is not idle: {result.get('status')}")
        self.rpc("terminal.label", terminal=name, labels={"dispatch.auth-restart": ""})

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
