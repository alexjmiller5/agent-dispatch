"""Persistent rules that produce ordinary requested tasks, independent of launching them."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from importlib.resources import files
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal
from uuid import UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .config import CredentialError, Settings, resolve_token
from .handoffs import Handoffs, _sync, _sync_directory
from .hub import Hub, HubError


class Definition(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Disk(Definition):
    type: Literal["disk"]
    path: Path
    below_bytes: int = Field(gt=0)
    rearm_bytes: int = Field(gt=0)
    step_bytes: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_bounds(self):
        if not self.path.is_absolute() or self.rearm_bytes <= self.below_bytes:
            raise ValueError("disk requires an absolute path and rearm_bytes above below_bytes")
        return self


class Schedule(Definition):
    type: Literal["schedule"]
    time: time
    timezone: str
    weekdays: set[Annotated[int, Field(ge=0, le=6)]] = Field(
        default_factory=lambda: set(range(7)), min_length=1
    )
    catchup_seconds: int = Field(default=900, ge=60, le=86400)

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (KeyError, ValueError):
            raise ValueError("schedule requires an IANA timezone") from None
        return value

    @field_validator("time")
    @classmethod
    def wall_clock(cls, value):
        if value.tzinfo or value.second or value.microsecond:
            raise ValueError("schedule time must be local HH:MM")
        return value


class Command(Definition):
    type: Literal["command"]
    argv: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    timeout_seconds: int = Field(default=15, ge=1, le=60)
    format: Literal["json", "exit-status"] = "json"


class Trigger(Definition):
    source: Annotated[Disk | Schedule | Command, Field(discriminator="type")]
    task_template: str = Field(min_length=1, max_length=128)


class Reading(Definition):
    state: Literal["matched", "clear", "hold", "unavailable", "event"]
    id: str | None = Field(default=None, min_length=1, max_length=256)
    free_bytes: int | None = None

    @model_validator(mode="after")
    def event_key(self):
        if (self.state == "event") != (self.id is not None):
            raise ValueError("only event readings require an id")
        return self


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def observe(source: Disk | Schedule | Command, now: datetime) -> Reading:
    if isinstance(source, Disk):
        available = free_bytes(source.path)
        if available < source.below_bytes or (
            source.step_bytes and available == source.below_bytes
        ):
            state = "matched"
        elif available >= source.rearm_bytes:
            state = "clear"
        else:
            state = "hold"
        return Reading(state=state, free_bytes=available)
    if isinstance(source, Schedule):
        zone = ZoneInfo(source.timezone)
        today = now.astimezone(zone).date()
        for day in (today, today - timedelta(days=1)):
            if day.weekday() not in source.weekdays:
                continue
            occurrence = datetime.combine(day, source.time, zone).astimezone(UTC)
            if occurrence.astimezone(zone).time() != source.time:
                continue  # This wall time does not exist during the spring clock change.
            if 0 <= (now - occurrence).total_seconds() <= source.catchup_seconds:
                return Reading(state="event", id=occurrence.isoformat())
        return Reading(state="hold")
    try:
        result = subprocess.run(
            source.argv,
            stdout=subprocess.PIPE if source.format == "json" else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=source.timeout_seconds,
            check=False,
        )
        if source.format == "exit-status":
            return Reading(state={0: "matched", 1: "clear"}.get(result.returncode, "unavailable"))
        if result.returncode or len(result.stdout) > 16384:
            raise ValueError("unsuccessful command or oversized output")
        return Reading.model_validate_json(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("trigger command failed or returned an invalid reading") from None


POLICY_CONFIG = json.loads(
    files("agent_dispatch").joinpath("task_creation_policy.json").read_text()
)
POLICY_REF = {
    "id": "agent-dispatch-tasks-v1",
    "revision": hashlib.sha256(
        json.dumps(POLICY_CONFIG, separators=(",", ":")).encode()
    ).hexdigest(),
}


TEMPLATE_FIELDS = ("title", "notes", "body", "links", "tags", "project_ids", "blocked_by_ids")


class Runner:
    def __init__(
        self,
        name: str,
        rule: Trigger,
        directory: Path,
        hub: Hub,
        timezone: str | None,
        day_start_minutes: int,
    ):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
            raise ValueError("invalid trigger name")
        self.name, self.rule, self.hub = name, rule, hub
        self.directory = directory / "triggers"
        self.path = self.directory / (name + ".json")
        self.binding = hashlib.sha256(
            json.dumps([hub.url, name, rule.source.type]).encode()
        ).hexdigest()
        self.locks = Handoffs(self.directory)
        self.timezone, self.day_start_minutes = timezone, day_start_minutes

    def status(self) -> dict:
        try:
            state = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        if state["binding"] != self.binding:
            raise ValueError(
                "trigger hub or source type changed; use a new rule name to preserve receipts"
            )
        return state

    def save(self, state: dict) -> None:
        with NamedTemporaryFile(mode="w", dir=self.directory, delete=False) as out:
            temporary = Path(out.name)
            try:
                json.dump(state, out)
                out.flush()
                _sync(out.fileno())
                os.replace(temporary, self.path)
                _sync_directory(self.directory)
            finally:
                temporary.unlink(missing_ok=True)

    def preview(self, now: datetime) -> dict:
        return observe(self.rule.source, now).model_dump(exclude_none=True)

    def tick(self, now: datetime) -> dict:
        with self.locks.lock(self.path.name) as acquired:
            if not acquired:
                return self.status()
            state = self.status() or {"binding": self.binding, "task": None, "condition": None}
            if state.get("pending"):
                self.deliver(state)
            reading = self.preview(now)
            state.update(reading=reading, checked_at=now.isoformat())
            incident = state["condition"]
            source = self.rule.source
            if isinstance(source, Disk) and source.step_bytes:
                self.disk_step(state, source, now)
            elif reading["state"] == "clear" and incident and self.ended(incident):
                state.update(condition=None, task=None)
            elif reading["state"] == "matched":
                if incident is None:
                    incident = self.prepare(state, "condition:" + uuid4().hex, now)
                    state["condition"] = incident
                state["task"] = incident
            elif reading["state"] == "event":
                occurrence = self.occurrence("event:" + reading["id"])
                if state["task"] != self.task_id(occurrence):
                    self.prepare(state, "event:" + reading["id"], now)
            self.save(state)
            if state.get("pending"):
                self.deliver(state)
            return state

    def disk_step(self, state: dict, source: Disk, now: datetime) -> None:
        reading, prior = state["reading"], state["condition"]
        if prior:
            state["workers"] = list(dict.fromkeys([prior, *state.get("workers", [])]))[:32]
        if reading["state"] == "clear":
            state.pop("waiting_bytes", None)
            state.pop("level_bytes", None)
            state.pop("previous_task", None)
            if prior and self.ended(prior):
                state.update(task=None, condition=None)
            return
        if reading["state"] != "matched":
            return
        step = source.step_bytes
        # Round up to the lowest crossed positive threshold. Never replay skipped levels.
        drops = min(
            (source.below_bytes - reading["free_bytes"]) // step, (source.below_bytes - 1) // step
        )
        level = source.below_bytes - drops * step
        level = min(level, state.get("waiting_bytes", level))
        if level >= state.get("level_bytes", source.rearm_bytes):
            return
        if prior and not self.ended(prior):
            state["waiting_bytes"] = level
            return
        state.pop("waiting_bytes", None)
        state.update(previous_task=prior, level_bytes=level)
        state["condition"] = self.prepare(state, "condition:" + uuid4().hex, now)

    def ended(self, task: str) -> bool:
        rows = self.hub.rows("tasks", ["id", "status", "dispatch", "deleted_at"], {"id": task})
        return bool(
            rows
            and (
                rows[0].get("deleted_at")
                or rows[0].get("dispatch") == "Failed"
                or rows[0].get("status") in {"Completed", "Canceled"}
            )
        )

    def occurrence(self, identity: str) -> str:
        return json.dumps([self.name, identity], ensure_ascii=False, separators=(",", ":"))

    def task_id(self, occurrence: str) -> str:
        identity = ["v1", POLICY_CONFIG["sourceKind"], self.rule.task_template, occurrence]
        return uuid5(
            UUID(POLICY_CONFIG["namespace"]),
            json.dumps(identity, ensure_ascii=False, separators=(",", ":")),
        ).hex

    def prepare(self, state: dict, identity: str, now: datetime) -> str:
        rows = self.hub.rows(
            "tasks", ["id", "deleted_at", *TEMPLATE_FIELDS], {"id": self.rule.task_template}
        )
        if not rows or rows[0].get("deleted_at") or not rows[0].get("title"):
            raise HubError("trigger task template is missing, deleted, or untitled")
        template = rows[0]
        local = now.astimezone(ZoneInfo(self.timezone)) if self.timezone else now.astimezone()
        day = (local - timedelta(minutes=self.day_start_minutes)).date().isoformat()
        occurrence = self.occurrence(identity)
        task = self.task_id(occurrence)
        values = {
            key: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if isinstance(value, (dict, list))
            else value
            for key in TEMPLATE_FIELDS
            if (value := template.get(key)) is not None
        }
        values.update(
            status="To Do", lane="AI", priority="High", dispatch="Requested", due_date=day
        )
        state.update(
            task=task,
            pending={
                "policy": POLICY_REF,
                "sourceId": self.rule.task_template,
                "occurrenceKey": occurrence,
                "target": {"kind": "generated", "id": task},
                "updatedAt": now.astimezone(UTC)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z"),
                "values": values,
            },
        )
        return task

    def deliver(self, state: dict) -> None:
        self.hub.create_task(state["pending"])
        del state["pending"]
        self.save(state)


def trigger_cli(args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-dispatch trigger")
    parser.add_argument("operation", choices=["preview", "status", "run", "remember"])
    parser.add_argument("name")
    parser.add_argument("--task", type=UUID)
    opts = parser.parse_args(args)
    if bool(opts.task) != (opts.operation == "remember"):
        parser.error("remember requires --task and only remember accepts it")
    settings = Settings()
    try:
        rules = json.loads(settings.trigger_file.read_text()) if settings.trigger_file else {}
        if not isinstance(rules, dict):
            raise ValueError("trigger file must contain a JSON object")
        if opts.name not in rules:
            print("unknown trigger rule", file=sys.stderr)
            return 2
        rule = Trigger.model_validate(rules[opts.name])
        hub = Hub(settings.hub_url, lambda: resolve_token(settings))
        with hub.http:
            runner = Runner(
                opts.name,
                rule,
                settings.state_dir,
                hub,
                settings.time_zone,
                settings.day_start_minutes,
            )
            if opts.operation == "remember":
                if not isinstance(rule.source, Disk) or not rule.source.step_bytes:
                    raise ValueError("only stepped disk rules reuse workers")
                with runner.locks.lock(runner.path.name) as acquired:
                    if not acquired or not (state := runner.status()):
                        raise ValueError("rule is busy or has no state")
                    state["workers"] = list(
                        dict.fromkeys([opts.task.hex, *state.get("workers", [])])
                    )[:32]
                    runner.save(state)
            elif opts.operation == "preview":
                print(json.dumps(runner.preview(datetime.now(UTC))))
            elif opts.operation == "status":
                print(json.dumps({k: v for k, v in runner.status().items() if k != "pending"}))
            else:
                runner.tick(datetime.now(UTC))
    except (OSError, HubError, CredentialError, ValueError) as error:
        print(f"trigger {opts.name}: {error}", file=sys.stderr)
        return 1
    return 0
