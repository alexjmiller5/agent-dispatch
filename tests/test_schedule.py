"""Real hub pagination and offline zone lookup; all coordinates are synthetic fixtures."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from agent_dispatch.hub import Hub, HubError

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def fix(tst, lat=40.7, lon=-74.0, **extra):
    return {"_type": "location", "tst": tst, "lat": lat, "lon": lon, **extra}


def calendar(pages):
    from agent_dispatch.schedule import LocationCalendar

    calls = []

    def respond(request):
        assert request.url.path == "/v1/streams/location/records"
        assert request.headers["authorization"] == "Bearer fixture"
        cursor = request.url.params.get("cursor")
        calls.append(cursor)
        value = pages[cursor]
        if isinstance(value, int):
            return httpx.Response(value)
        return httpx.Response(200, json=value)

    hub = Hub(
        "https://hub.example",
        lambda: "fixture",
        httpx.Client(transport=httpx.MockTransport(respond)),
    )
    return LocationCalendar(hub, "location"), calls


def page(*records, next_cursor=None):
    return {
        "entries": [{"id": str(i), "body": json.dumps(r)} for i, r in enumerate(records)],
        "next_cursor": next_cursor,
    }


def test_newest_event_wins_over_arrival_and_old_fix_remains_usable():
    c, calls = calendar({None: page(fix(100), fix(200, lat=51.5, lon=-0.1), fix(150))})
    assert str(c.zone(NOW)) == "Europe/London"
    assert str(c.zone(NOW)) == "Europe/London"
    assert calls == [None]


def test_overlap_final_page_and_reconstruct_on_restart():
    pages = {None: page(fix(100), next_cursor="p2"), "p2": page(fix(200, lat=51.5, lon=-0.1))}
    c, calls = calendar(pages)
    assert str(c.zone(NOW)) == "Europe/London"
    pages["p2"] = page(fix(200, lat=51.5, lon=-0.1), fix(150))
    assert str(c.zone(NOW, fresh=True)) == "Europe/London"
    assert calls == [None, "p2", None, "p2"]
    restarted, _ = calendar(pages)
    assert str(restarted.zone(NOW)) == "Europe/London"


def test_partial_page_failure_does_not_advance_checkpoint_or_selection():
    pages = {None: page(fix(100)), "p2": 503}
    c, calls = calendar(pages)
    assert str(c.zone(NOW)) == "America/New_York"
    pages[None] = page(fix(200, lat=51.5, lon=-0.1), next_cursor="p2")
    with pytest.raises(HubError):
        c.zone(NOW, fresh=True)
    pages[None] = page(fix(150))
    assert str(c.zone(NOW, fresh=True)) == "America/New_York"
    assert calls == [None, None, "p2", None]


@pytest.mark.parametrize(
    "bad",
    [
        fix(True),
        fix(float("inf")),
        fix(NOW.timestamp() + 1),
        fix(100, lat=91),
        fix(100, lon=-181),
        fix(100, lat=False),
        fix(100, source="google_timeline"),
        {"lat": 40.7, "lon": -74, "tst": 100},
    ],
)
def test_invalid_future_or_imported_records_do_not_supply_a_zone(bad):
    c, _ = calendar({None: page(bad)})
    assert c.zone(NOW) is None


def test_repeated_cursor_and_malformed_pages_fail_closed():
    c, _ = calendar(
        {None: page(fix(100), next_cursor="p2"), "p2": page(fix(200), next_cursor="p2")}
    )
    with pytest.raises(HubError):
        c.zone(NOW)


@pytest.mark.parametrize("status", [401, 403, 404, 503])
def test_read_failures_never_fall_back_to_an_operator_credential(status):
    c, _ = calendar({None: status})
    with pytest.raises(HubError):
        c.zone(NOW)


@pytest.mark.parametrize(
    "bad",
    [
        {"entries": []},
        {"entries": {}, "next_cursor": None},
        {"entries": [None], "next_cursor": None},
    ],
)
def test_malformed_page_cannot_attest_a_complete_location_scan(bad):
    c, _ = calendar({None: bad})
    with pytest.raises(HubError):
        c.zone(NOW)


def test_new_landing_behind_old_cursor_is_seen_before_delivery():
    pages = {None: page(fix(100), next_cursor="p2"), "p2": page(fix(200, lat=51.5, lon=-0.1))}
    c, _ = calendar(pages)
    assert str(c.zone(NOW)) == "Europe/London"
    pages[None] = page(fix(300), next_cursor="p2")
    assert str(c.zone(NOW, fresh=True)) == "America/New_York"


def test_oversized_pages_retry_same_cursor_at_smaller_limit():
    from agent_dispatch.schedule import LocationCalendar

    limits = []

    def respond(request):
        limit = int(request.url.params["limit"])
        limits.append(limit)
        if limit > 1:
            return httpx.Response(413)
        return httpx.Response(200, json=page(fix(100)))

    hub = Hub(
        "https://hub.example",
        lambda: "fixture",
        httpx.Client(transport=httpx.MockTransport(respond)),
    )
    assert str(LocationCalendar(hub, "location").zone(NOW)) == "America/New_York"
    assert limits == [20, 10, 5, 2, 1]


def test_huge_json_integer_does_not_poison_valid_fix_selection():
    c, _ = calendar({None: page(fix(10**320), fix(100))})
    assert str(c.zone(NOW)) == "America/New_York"


def test_incremental_checkpoint_survives_restart_and_promotes_future_fix(tmp_path):
    from datetime import timedelta
    from agent_dispatch.schedule import LocationCalendar

    future = fix(NOW.timestamp() + 1, lat=51.5, lon=-0.1)
    pages = {
        None: {**page(fix(100), future), "checkpoint": "c1"},
        "c1": {**page(), "checkpoint": "c1"},
    }
    first, calls = calendar(pages)
    first.state_path = tmp_path / "location.json"
    assert str(first.zone(NOW)) == "America/New_York"
    second = LocationCalendar(first.hub, "location", first.state_path)
    assert str(second.zone(NOW + timedelta(seconds=2))) == "Europe/London"
    assert calls == [None, "c1"]
    assert '"lat"' not in first.state_path.read_text()


def test_incremental_partial_failure_never_saves_new_checkpoint(tmp_path):
    pages = {
        None: {**page(fix(100)), "checkpoint": "c1"},
        "c1": {**page(fix(200), next_cursor="p2"), "checkpoint": None},
        "p2": 503,
    }
    first, calls = calendar(pages)
    first.state_path = tmp_path / "location.json"
    first.zone(NOW)
    original = first.state_path.read_bytes()
    with pytest.raises(HubError):
        first.zone(NOW, fresh=True)
    assert first.state_path.read_bytes() == original
    pages["c1"] = {**page(fix(300)), "checkpoint": "c2"}
    first.zone(NOW, fresh=True)
    assert calls == [None, "c1", "p2", "c1"]


@pytest.mark.parametrize("reset_status", [400, 409])
def test_clock_rollback_replays_and_generation_reset_rebuilds(tmp_path, reset_status):
    from datetime import timedelta

    pages = {
        None: {**page(fix(NOW.timestamp()), fix(100, lat=51.5, lon=-0.1)), "checkpoint": "c1"},
        "c1": reset_status,
    }
    first, calls = calendar(pages)
    first.state_path = tmp_path / "location.json"
    assert str(first.zone(NOW)) == "America/New_York"
    assert str(first.zone(NOW - timedelta(seconds=1), fresh=True)) == "Europe/London"
    assert calls == [None, None]
    assert str(first.zone(NOW, fresh=True)) == "America/New_York"
    assert calls[-2:] == ["c1", None]


def test_persistent_calendar_requires_checkpoint_before_attesting(tmp_path):
    first, _ = calendar({None: page(fix(100))})
    first.state_path = tmp_path / "location.json"
    with pytest.raises(HubError, match="checkpoint"):
        first.zone(NOW)
    assert not first.state_path.exists()


def test_corrupt_cache_replays_and_failed_replay_keeps_original_bytes(tmp_path):
    c, calls = calendar({None: 503})
    c.state_path = tmp_path / "location.json"
    c.state_path.write_text("{broken")
    with pytest.raises(HubError):
        c.zone(NOW)
    assert calls == [None]
    assert c.state_path.read_text() == "{broken"


def test_mature_pending_is_promoted_before_capacity_check(tmp_path):
    from datetime import timedelta

    pages = {
        None: {
            **page([fix(NOW.timestamp() + 1 + i / 10000) for i in range(10000)]),
            "checkpoint": "c1",
        },
        "c1": {**page(fix(NOW.timestamp() + 3)), "checkpoint": "c2"},
    }
    c, _ = calendar(pages)
    c.state_path = tmp_path / "location.json"
    assert c.zone(NOW) is None
    assert str(c.zone(NOW + timedelta(seconds=2), fresh=True)) == "America/New_York"
    assert len(json.loads(c.state_path.read_text())["pending"]) == 1
