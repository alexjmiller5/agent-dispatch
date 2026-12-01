"""Local task calendar from live fixes, selected by event time rather than arrival."""

import json
import time
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tzfpy import get_tz

from .hub import Hub, HubError


class LocationCalendar:
    def __init__(self, hub: Hub, stream: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", stream):
            raise ValueError("Invalid location stream name")
        self.hub, self.stream = hub, stream
        self.refreshed_at = None
        self.latest: tuple[float, ZoneInfo] | None = None

    def zone(self, now: datetime, *, fresh=False) -> ZoneInfo | None:
        if (
            not fresh
            and self.refreshed_at is not None
            and time.monotonic() - self.refreshed_at < 30
        ):
            return self.latest[1] if self.latest else None
        cursor, latest, seen = None, None, set()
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
            for entry in page["entries"]:
                try:
                    value = json.loads(entry["body"])
                except (ValueError, KeyError, TypeError):
                    raise HubError("invalid location stream entry") from None
                for record in value if isinstance(value, list) else [value]:
                    candidate = self.fix(record, now)
                    if candidate and (latest is None or candidate[0] > latest[0]):
                        latest = candidate
            following = page.get("next_cursor")
            if following is None:
                self.latest, self.refreshed_at = latest, time.monotonic()
                return latest[1] if latest else None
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
