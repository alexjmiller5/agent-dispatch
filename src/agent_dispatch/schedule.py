"""Incremental event-time location reduction over Soma's existing stream reader."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tzfpy import get_tz

from .handoffs import _sync, _sync_directory
from .hub import Hub, HubError, StreamReset


class LocationCalendar:
    def __init__(self, hub: Hub, stream: str, state_path: Path | None = None):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", stream):
            raise ValueError("Invalid location stream name")
        self.hub, self.stream, self.state_path = hub, stream, state_path
        self.refreshed_at = None
        self.state = None

    def _binding(self):
        return hashlib.sha256(json.dumps([self.hub.url, self.stream]).encode()).hexdigest()

    def _empty(self):
        return dict(
            version=1, binding=self._binding(), checkpoint=None, at=0, latest=None, pending=[]
        )

    def _load(self):
        if self.state_path is None:
            return self.state or self._empty()
        try:
            with self.state_path.open() as source:
                text = source.read(8_000_001)
            if len(text) > 8_000_000:
                raise ValueError("large")
            value = json.loads(text)
            if value["version"] != 1 or value["binding"] != self._binding():
                return self._empty()
            if (
                not isinstance(value["checkpoint"], str)
                or not value["checkpoint"]
                or type(value["at"]) not in (float, int)
                or not 0 <= value["at"] < float("inf")
                or not isinstance(value["pending"], list)
                or len(value["pending"]) > 10000
            ):
                raise ValueError("shape")
            for fix in [value["latest"], *value["pending"]]:
                if fix is None:
                    continue
                if (
                    not isinstance(fix, list)
                    or len(fix) != 4
                    or type(fix[0]) not in (int, float)
                    or not 0 < fix[0] < float("inf")
                    or not isinstance(fix[1], str)
                    or type(fix[2]) is not int
                    or fix[2] < 0
                    or not isinstance(fix[3], str)
                ):
                    raise ValueError("fix")
                ZoneInfo(fix[3])
            if any(fix is None for fix in value["pending"]):
                raise ValueError("pending")
            if (
                value["latest"] is not None
                and value["latest"][0] > value["at"]
                or any(fix[0] <= value["at"] for fix in value["pending"])
            ):
                raise ValueError("incoherent time")
            return value
        except FileNotFoundError:
            return self._empty()
        except (ValueError, KeyError, TypeError, ZoneInfoNotFoundError):
            return self._empty()

    def _save(self, state):
        text = json.dumps(state, allow_nan=False)
        if len(text) > 8_000_000 or len(state["pending"]) > 10000:
            raise HubError("location checkpoint capacity exceeded")
        if self.state_path is not None:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.state_path.parent, delete=False
            ) as out:
                temporary = Path(out.name)
                try:
                    out.write(text)
                    out.flush()
                    _sync(out.fileno())
                    os.replace(temporary, self.state_path)
                    _sync_directory(self.state_path.parent)
                finally:
                    temporary.unlink(missing_ok=True)
        self.state, self.refreshed_at = state, time.monotonic()

    def zone(self, now: datetime, *, fresh=False) -> ZoneInfo | None:
        if self.state_path is not None:
            self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Stable inode across atomic cache replacement; serialize daemon and preview.
        lock = (
            self.state_path.with_suffix(".lock").open("a")
            if self.state_path is not None
            else nullcontext()
        )
        with lock as handle:
            if handle is not None:
                fcntl.flock(handle, fcntl.LOCK_EX)
            state = self._load()
            rollback = state["latest"] is not None and now.timestamp() < state["latest"][0]
            if rollback:
                state = self._empty()
            if (
                not rollback
                and (self.state_path is None or state["checkpoint"] is not None)
                and not fresh
                and self.refreshed_at is not None
                and time.monotonic() - self.refreshed_at < 30
            ):
                return self._selection(state, now)
            for attempt in range(2):
                try:
                    state = self._drain(state, now)
                    self._save(state)
                    return self._selection(state, now)
                except StreamReset:
                    if attempt:
                        raise HubError("location checkpoint repeatedly reset") from None
                    state = self._empty()

    @staticmethod
    def _selection(state, now):
        eligible = [
            fix
            for fix in [state["latest"], *state["pending"]]
            if fix is not None and fix[0] <= now.timestamp()
        ]
        return ZoneInfo(max(eligible)[3]) if eligible else None

    def _drain(self, state, now):
        cursor, seen = state["checkpoint"], set()
        latest, pending = state["latest"], {}
        for fix in state["pending"]:
            candidate = tuple(fix)
            if candidate[0] <= now.timestamp():
                if latest is None or candidate > tuple(latest):
                    latest = candidate
            elif candidate > pending.get(candidate[0], ()):
                pending[candidate[0]] = candidate
        while True:
            if cursor in seen:
                raise HubError("repeated location stream cursor")
            seen.add(cursor)
            page = self.hub.stream_page(self.stream, cursor)
            if (
                not isinstance(page, dict)
                or not isinstance(page.get("entries"), list)
                or "next_cursor" not in page
            ):
                raise HubError("invalid location stream page")
            if self.state_path is not None and "checkpoint" not in page:
                raise HubError("location stream checkpoint unavailable")
            for entry in page["entries"]:
                try:
                    identity = entry["id"]
                    if not isinstance(identity, str) or not identity:
                        raise ValueError("identity")
                    value = json.loads(entry["body"])
                except (ValueError, KeyError, TypeError):
                    raise HubError("invalid location stream entry") from None
                for offset, record in enumerate(value if isinstance(value, list) else [value]):
                    fix = self.fix(record, datetime.max.replace(tzinfo=UTC))
                    if fix:
                        candidate = (fix[0], identity, offset, str(fix[1]))
                        if candidate[0] > now.timestamp():
                            pending[candidate[0]] = max(candidate, pending.get(candidate[0], ()))
                            if len(pending) > 10000:
                                raise HubError("location checkpoint capacity exceeded")
                        elif latest is None or candidate > tuple(latest):
                            latest = candidate
            following = page["next_cursor"]
            if following is None:
                checkpoint = page.get("checkpoint")
                if self.state_path is not None and (
                    not isinstance(checkpoint, str) or not checkpoint
                ):
                    raise HubError("location stream checkpoint unavailable")
                return dict(
                    version=1,
                    binding=self._binding(),
                    checkpoint=checkpoint,
                    at=now.timestamp(),
                    latest=latest,
                    pending=sorted(pending.values()),
                )
            if not isinstance(following, str) or not following:
                raise HubError("invalid location stream cursor")
            cursor = following

    @staticmethod
    def fix(record, now: datetime) -> tuple[float, ZoneInfo] | None:
        if not isinstance(record, dict) or record.get("_type") != "location":
            return None
        if record.get("source") not in (None, "owntracks"):
            return None
        tst, lat, lon = (record.get(k) for k in ("tst", "lat", "lon"))
        if any(type(v) not in (int, float) for v in (tst, lat, lon)):
            return None
        if not (0 < tst <= now.timestamp() and -90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        name = get_tz(lon, lat)
        try:
            return (tst, ZoneInfo(name)) if name else None
        except ZoneInfoNotFoundError:
            raise HubError(
                "location timezone is unavailable in the installed timezone database"
            ) from None
