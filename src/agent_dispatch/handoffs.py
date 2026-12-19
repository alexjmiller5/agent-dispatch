"""Private delivery phases, retained before handing work to an external agent."""

import fcntl
import hashlib
import json
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import sys

PHASES = {"blank", "delivering", "delivered"}


def _sync(fd: int) -> None:
    os.fsync(fd)
    if sys.platform == "darwin":
        # Darwin fsync alone does not request a device-cache flush.
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _sync(fd)
    finally:
        os.close(fd)


class Handoffs:
    def __init__(self, state_dir: Path):
        self.directory = state_dir / "handoffs"

    def path(self, task: str) -> Path:
        return self.directory / hashlib.sha256(task.encode()).hexdigest()

    def record(self, task: str) -> dict | None:
        try:
            text = self.path(task).read_text()
        except FileNotFoundError:
            return None
        if text in PHASES:
            return {"phase": text, "automatic": False, "settled": False}
        try:
            value = json.loads(text)
            if (
                value["task"] != task
                or value["phase"] not in PHASES
                or value["automatic"] is not True
                or type(value["settled"]) is not bool
            ):
                raise ValueError("invalid receipt")
            return value
        except (ValueError, KeyError, TypeError):
            raise ValueError("Invalid retained handoff; refusing to resend work") from None

    def read(self, task: str) -> str | None:
        value = self.record(task)
        return value["phase"] if value else None

    def pending_automatic(self):
        if self.directory.exists():
            for path in self.directory.iterdir():
                if len(path.name) != 64:
                    continue
                text = path.read_text()
                if text in PHASES:
                    continue
                value = json.loads(text)
                task = value["task"]
                if path != self.path(task):
                    raise ValueError("Invalid retained task identity")
                record = self.record(task)
                # A delivering receipt stays pending after its agent starts the task.
                if record["automatic"] and not record["settled"] and record["phase"] != "blank":
                    yield task

    @contextmanager
    def lock(self, task: str):
        # A stable lock inode, separate from receipts replaced atomically. Never unlink it.
        directory = self.directory.parent / "locks"
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / self.path(task).name).open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)

    def write(self, task: str, phase: str, *, automatic=None, settled=False) -> None:
        previous = self.record(task)
        if automatic is None:
            automatic = bool(previous and previous["automatic"])
        text = (
            json.dumps({"task": task, "phase": phase, "automatic": True, "settled": settled})
            if automatic
            else phase
        )
        durable_write(self.path(task), text)


def durable_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _sync_directory(path.parent.parent)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            _sync(stream.fileno())
            os.replace(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)
