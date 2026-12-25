"""Provision Rex workers and wait for native acceptance."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID, uuid4

from websockets.exceptions import WebSocketException

from .handoffs import Handoffs, durable_write
from .errors import BackendError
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
    def __init__(
        self,
        state_dir: Path,
        codex_socket: Path,
        rex_socket: Path,
        session: str,
        *,
        claude_enabled=False,
        create_session=False,
        prompt_file: Path | None = None,
    ):
        self.receipts = Handoffs(state_dir)
        self.workers = state_dir / "rex-workers"
        self.claude_enabled = claude_enabled
        self.prompt_file = prompt_file
        self.claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        self.codex_socket = codex_socket
        self.rex_socket = rex_socket
        self.create_session = create_session and not session.startswith("session:")
        if self.create_session:
            if not session.strip():
                raise ValueError("Rex requires a session label")
        elif not session.startswith("session:"):
            matches = self.matching_sessions(session)
            if len(matches) != 1:
                raise ValueError("Rex session label must resolve to exactly one match")
            (session,) = matches
        if not self.create_session:
            self.check_session_id(session)
        self.session = session

    @staticmethod
    def check_session_id(session):
        if not session.startswith("session:"):
            raise ValueError("Rex requires a full session ID")
        UUID(session.removeprefix("session:"))

    def matching_sessions(self, label):
        sessions = self.run_rex("ls", "--json")["sessions"]
        return [record["session_id"] for record in sessions if record["label"] == label]

    def resolve_session(self):
        if not self.create_session:
            return self.session
        try:
            receipt = f"rex-session:{self.identity()[1]}:{self.session}"
            with self.receipts.lock(receipt) as acquired:
                if not acquired:
                    raise BackendError("not_ready", "Rex session admission is in progress")
                matches = self.matching_sessions(self.session)
                if not matches and self.receipts.read(receipt) != "delivering":
                    self.receipts.write(receipt, "delivering")
                    try:
                        self.run_rex(
                            "api",
                            "call",
                            "session.create",
                            json.dumps({"label": self.session, "idempotency_key": str(uuid4())}),
                        )
                    except UNAVAILABLE:
                        pass  # Rediscover by exact label. An uncertain create is never repeated.
                    matches = self.matching_sessions(self.session)
                if len(matches) != 1:
                    raise BackendError("not_ready", "Rex session creation needs reconciliation")
                (session,) = matches
                self.check_session_id(session)
                if self.receipts.read(receipt) == "delivering":
                    self.receipts.write(receipt, "delivered")
                return session
        except UNAVAILABLE:
            raise BackendError("not_ready", "Rex session is unavailable") from None

    def worker_path(self, name):
        return self.workers / hashlib.sha256(name.encode()).hexdigest()

    def claude_authenticated(self, executable):
        result = subprocess.run(
            [executable, "auth", "status", "--json"],
            text=True,
            capture_output=True,
            check=False,
            timeout=15,
        )
        return result.returncode == 0 and json.loads(result.stdout).get("loggedIn") is True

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
            raise BackendError("agent_not_found", name) from None
        except UNAVAILABLE:
            raise BackendError("not_ready", "Cannot read the Rex worker receipt") from None
        try:
            self.check_session_id(worker["session"])
            if (task is not None and worker["task"] != task) or tuple(
                worker["sockets"]
            ) != self.identity():
                raise BackendError("not_ready", "Rex worker receipt needs reconciliation")
            if not worker.get("block"):
                if worker.get("kind") == "claude" and not worker.get("launched"):
                    return worker
                if not worker.get("thread"):
                    raise BackendError("not_ready", "Codex thread creation needs reconciliation")
                blocks = self.run_rex("block", "ls", "-s", worker["session"], "--json")["blocks"]
                matches = [block for block in blocks if block.get("label") == worker["label"]]
                if len(matches) != 1:
                    raise BackendError("not_ready", "No unique match for the pending Rex launch")
                self.record_block(path, worker, matches[0]["block_id"])
            return worker
        except UNAVAILABLE:
            raise BackendError("not_ready", "Cannot verify the Rex worker receipt") from None

    def reuse(self, name, task, prior_name, prior_task, session):
        """Bind a new delivery receipt to a live, previously dispatched Codex thread."""
        try:
            worker = self.get(prior_name, prior_task)
            if worker.get("kind") == "claude" or worker["session"] != session:
                return False
            self.ready(prior_name)
            thread = self.call_codex("thread/read", {"threadId": worker["thread"]})["thread"]
            if thread["id"] != worker["thread"] or thread["status"]["type"] not in (
                "idle",
                "active",
            ):
                return False
        except (BackendError, *UNAVAILABLE):
            return False
        durable_write(self.worker_path(name), json.dumps({**worker, "task": task}))
        return True

    def start(self, name, spec, cwd, title, workspace, task, *, session=None):
        if spec.kind != "codex" and not self.claude_enabled:
            raise BackendError("not_ready", "The Rex pilot only handles Codex")
        if not cwd.is_absolute() or not cwd.is_dir():
            raise BackendError("not_ready", "The launch directory is unavailable")
        executable = shutil.which(spec.kind)
        if not executable:
            raise BackendError("not_ready", f"{spec.kind} is unavailable")
        try:
            path = self.worker_path(name)
            if path.exists():
                raise BackendError("not_ready", "Rex worker already has a launch receipt")
            worker = {
                "task": task,
                "session": session or self.resolve_session(),
                "sockets": self.identity(),
                "cwd": str(cwd),
                "label": f"{title} [{uuid4().hex[:12]}]",
            }
            if spec.kind == "claude":
                worker.update(
                    kind="claude", thread=str(uuid4()), executable=executable, args=spec.args()
                )
                if router := shutil.which("agent-account"):
                    worker["launcher"] = [router, "run", "claude"]
                durable_write(path, json.dumps(worker))
                return None
            durable_write(path, json.dumps(worker))
            params = {"cwd": str(cwd)}
            if spec.model:
                params["model"] = spec.model
            if spec.effort:
                params["config"] = {"model_reasoning_effort": spec.effort}
            thread = self.call_codex("thread/start", params)["thread"]["id"]
            worker["thread"] = str(UUID(thread))
            durable_write(path, json.dumps(worker))
            # An empty thread has no rollout yet, so the TUI cannot resume it.
            self.call_codex(
                "thread/inject_items",
                {
                    "threadId": thread,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": "Agent Dispatch opened this session for a new task.",
                                }
                            ],
                        }
                    ],
                },
            )
            created = self.run_rex(
                "run",
                "-s",
                worker["session"],
                "-c",
                str(cwd),
                "--label",
                worker["label"],
                "--focus=false",
                "--keep-open",
                "--shell=none",
                "--json",
                "--",
                executable,
                "--remote",
                f"unix://{self.codex_socket}",
                "resume",
                thread,
            )
            (block,) = created["block_ids"]
            self.record_block(path, worker, block)
            return block
        except UNAVAILABLE:
            raise BackendError(
                "not_ready", "Rex launch needs reconciliation; do not retry"
            ) from None

    def ready(self, name):
        worker = self.get(name)
        if worker.get("kind") == "claude" and not worker.get("launched"):
            if not Path(worker["cwd"]).is_dir():
                raise BackendError("not_ready", "The launch directory is unavailable")
            try:
                if self.claude_authenticated(worker["executable"]):
                    return
            except UNAVAILABLE:
                pass
            raise BackendError("auth_pending", "Claude native sign-in is unavailable")
        try:
            result = self.run_rex(
                "api",
                "call",
                "-s",
                worker["block"],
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
        raise BackendError("not_ready", "The exact Rex block is unavailable")

    @staticmethod
    def title_guidance(worker):
        # Remote Codex starts before Rex creates its block, outside the pane's shell.
        block, thread = worker["block"], worker["thread"]
        try:
            status = subprocess.check_output(
                ["rex-tab-title", "--block", block, "--report-unnamed", "codex", thread],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if status.strip() != "unnamed":
            return ""
        return (
            "Once the original task is clear, name this tab with two Title Case words "
            "of at most 24 characters. Replace the example in "
            f"rex-tab-title --block {block} task 'Short Title' --resume-id {thread}. "
            "Keep that title on resumes and follow-ups. Preserve manual names.\n\n"
        )

    def bootstrap(self, worker, text, title="", extra=""):
        # Point the agent at the template, keeping the task body out of argv, Rex's block
        # command and the pane. The title gets its own line so the user can spot the task.
        if not (self.prompt_file and self.prompt_file.is_file()):
            return text.strip()
        shown = " ".join((title or "").split())
        return (
            "Agent Dispatch sent you one task:\n\n"
            + (f"{shown}\n\n" if shown else "")
            + f"soma `tasks` row {worker['task']}. "
            f"Read {self.prompt_file} and follow it; {{task_id}} there is that row."
            + (f"\n\n{extra.strip()}" if extra.strip() else "")
        )

    def prompt(self, name, text, title="", extra=""):
        self.ready(name)
        worker = self.get(name)
        if worker.get("kind") == "claude":
            return self.launch_claude(name, worker, self.bootstrap(worker, text, title, extra))
        text = (
            f"{self.bootstrap(worker, text, title, extra)}\n\n"
            f"Your interactive Codex terminal is Rex block {worker['block']}. "
            "Shell commands run from the Codex app-server and may lack REX_BLOCK."
            f"\n\n{self.title_guidance(worker)}"
        ).strip()
        try:
            status = submit(self.call_codex, self.receipts, worker["task"], worker["thread"], text)[
                "status"
            ]
        except UNAVAILABLE:
            status = "uncertain"
        if status != "accepted":
            raise BackendError("delivery_pending", f"Codex delivery is {status}")

    def launch_claude(self, name, worker, bootstrap):
        if worker.get("launched"):
            raise BackendError("delivery_pending", "Claude launch already attempted")
        try:
            worker.update(launched=True, bootstrap=bootstrap)
            path = self.worker_path(name)
            durable_write(path, json.dumps(worker))
            created = self.run_rex(
                "run",
                "-s",
                worker["session"],
                "-c",
                worker["cwd"],
                "--label",
                worker["label"],
                "--focus=false",
                "--keep-open",
                "--shell=none",
                "--json",
                "--",
                *(worker.get("launcher") or [worker["executable"]]),
                "--session-id",
                worker["thread"],
                *worker["args"],
                "--",
                bootstrap,
            )
            (block,) = created["block_ids"]
            self.record_block(path, worker, block)
        except UNAVAILABLE:
            raise BackendError("delivery_pending", "Claude launch needs reconciliation") from None
        raise BackendError("delivery_pending", "Waiting for Claude to accept its initial prompt")

    def claude_accepted(self, worker):
        if not worker.get("launched"):
            return False
        transcript_name = f"{UUID(worker['thread'])}.jsonl"
        paths = list((self.claude_home / "projects").glob(f"*/{transcript_name}"))
        if len(paths) != 1:
            return False
        with paths[0].open() as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    return False
                if item.get("type") != "user" or item.get("sessionId") != worker["thread"]:
                    continue
                content = item.get("message", {}).get("content")
                if isinstance(content, list):
                    content = "".join(
                        part["text"] for part in content if part.get("type") == "text"
                    )
                if content == worker["bootstrap"]:
                    return True
        return False

    def claude_worker(self, name, task):
        # The transcript alone proves a Claude delivery, so no socket-identity check here.
        try:
            worker = json.loads(self.worker_path(name).read_text())
        except UNAVAILABLE:
            return None
        if worker.get("task") == task and worker.get("kind") == "claude":
            return worker
        return None

    def never_sent(self, name, task):
        """A Claude worker is marked launched before Rex runs it; unmarked means unsent."""
        worker = self.claude_worker(name, task)
        return bool(worker) and not worker.get("launched")

    def delivery_accepted(self, name, task):
        if worker := self.claude_worker(name, task):
            return self.claude_accepted(worker)
        try:
            worker = self.get(name, task)
            return (
                submit(self.call_codex, self.receipts, task, worker["thread"])["status"]
                == "accepted"
            )
        except (BackendError, *UNAVAILABLE):
            return False

    def close(self, block):
        # The worker and its evidence stay available for exact reconciliation.
        pass
