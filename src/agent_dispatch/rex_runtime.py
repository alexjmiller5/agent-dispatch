"""Provision opted-in Codex workers in Rex and wait for native acceptance."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

from websockets.exceptions import WebSocketException

from .handoffs import Handoffs, durable_write
from .herdr import HerdrError
from .rex_codex import ProtocolError, codex_rpc, socket_identity, submit

UNAVAILABLE = (
    OSError,
    ValueError,
    TimeoutError,
    KeyError,
    TypeError,
    ProtocolError,
    WebSocketException,
    subprocess.SubprocessError,
)


class RexCodex:
    def __init__(self, state_dir: Path, codex_socket: Path, rex_socket: Path, session: str):
        if not session.startswith("session:"):
            raise ValueError("Rex requires a full session ID")
        UUID(session.removeprefix("session:"))
        self.receipts = Handoffs(state_dir)
        self.workers = state_dir / "rex-workers"
        self.codex_socket = codex_socket
        self.rex_socket = rex_socket
        self.session = session

    def worker_path(self, name):
        return self.workers / hashlib.sha256(name.encode()).hexdigest()

    def identity(self):
        return (socket_identity(self.codex_socket), socket_identity(self.rex_socket))

    def call_codex(self, method, params):
        with codex_rpc(self.codex_socket) as rpc:
            return rpc(method, params)

    def run_rex(self, *args):
        result = subprocess.run(
            [
                "rex",
                "--autostart=false",
                "-S",
                self.rex_socket.as_uri().replace("file:", "unix:", 1),
                *args,
            ],
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        return json.loads(result.stdout)

    @staticmethod
    def record_block(path, worker, block):
        if not block.startswith("block:"):
            raise ValueError("missing full block ID")
        UUID(block.removeprefix("block:"))
        worker["block"] = block
        durable_write(path, json.dumps(worker))

    def get(self, name, task=None):
        path = self.worker_path(name)
        try:
            worker = json.loads(path.read_text())
        except FileNotFoundError:
            raise HerdrError("agent_not_found", name) from None
        except UNAVAILABLE:
            raise HerdrError("not_ready", "Cannot read the Rex worker receipt") from None
        try:
            if (
                worker["session"] != self.session
                or (task is not None and worker["task"] != task)
                or tuple(worker["sockets"]) != self.identity()
            ):
                raise HerdrError("not_ready", "Rex worker receipt needs reconciliation")
            if not worker.get("block"):
                if not worker.get("thread"):
                    raise HerdrError("not_ready", "Codex thread creation needs reconciliation")
                blocks = self.run_rex("block", "ls", "-s", self.session, "--json")["blocks"]
                matches = [block for block in blocks if block.get("label") == worker["label"]]
                if len(matches) != 1:
                    raise HerdrError("not_ready", "No unique match for the pending Rex launch")
                self.record_block(path, worker, matches[0]["block_id"])
            return worker
        except UNAVAILABLE:
            raise HerdrError("not_ready", "Cannot verify the Rex worker receipt") from None

    def start(self, name, spec, cwd, title, workspace, task):
        if spec.kind != "codex":
            raise HerdrError("not_ready", "The Rex runtime only handles Codex")
        if not cwd.is_absolute() or not cwd.is_dir():
            raise HerdrError("not_ready", "The launch directory is unavailable")
        codex = shutil.which("codex")
        if not codex:
            raise HerdrError("not_ready", "Codex is unavailable")
        try:
            path = self.worker_path(name)
            if path.exists():
                raise HerdrError("not_ready", "Rex worker already has a launch receipt")
            worker = {
                "task": task,
                "session": self.session,
                "sockets": self.identity(),
                "cwd": str(cwd),
                "label": f"{title} [{uuid4().hex[:12]}]",
            }
            durable_write(path, json.dumps(worker))
            params = {"cwd": str(cwd)}
            if spec.model:
                params["model"] = spec.model
            if spec.effort:
                params["config"] = {"model_reasoning_effort": spec.effort}
            thread = self.call_codex("thread/start", params)["thread"]["id"]
            worker["thread"] = str(UUID(thread))
            durable_write(path, json.dumps(worker))
            created = self.run_rex(
                "run",
                "-s",
                self.session,
                "-c",
                str(cwd),
                "--label",
                worker["label"],
                "--focus=false",
                "--shell=none",
                "--json",
                "--",
                codex,
                "--remote",
                f"unix://{self.codex_socket}",
                "resume",
                thread,
            )
            (block,) = created["block_ids"]
            self.record_block(path, worker, block)
            return block
        except UNAVAILABLE:
            raise HerdrError("not_ready", "Rex launch needs reconciliation; do not retry") from None

    def ready(self, name):
        worker = self.get(name)
        try:
            result = self.run_rex(
                "api",
                "call",
                "-s",
                self.session,
                "com.superlogical.terminal.process",
                json.dumps({"block_id": worker["block"]}),
            )
            process = result["foreground"] or {}
            if (
                process.get("name") == "codex"
                and process.get("user_id") == os.geteuid()
                and Path(process["cwd"]).resolve() == Path(worker["cwd"]).resolve()
            ):
                return
        except UNAVAILABLE:
            pass
        raise HerdrError("not_ready", "The exact Rex block is unavailable")

    def prompt(self, name, text):
        self.ready(name)
        worker = self.get(name)
        try:
            status = submit(self.call_codex, self.receipts, worker["task"], worker["thread"], text)[
                "status"
            ]
        except UNAVAILABLE:
            status = "uncertain"
        if status != "accepted":
            raise HerdrError("delivery_pending", f"Codex delivery is {status}")

    def delivery_accepted(self, name, task):
        try:
            worker = self.get(name, task)
            return (
                submit(self.call_codex, self.receipts, task, worker["thread"])["status"]
                == "accepted"
            )
        except (HerdrError, *UNAVAILABLE):
            return False

    def close(self, block):
        # The worker and its evidence stay available for exact reconciliation.
        pass
