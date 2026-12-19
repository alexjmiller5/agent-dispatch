"""Automatic scheduler through the real dispatcher, hub HTTP and durable receipts."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from agent_dispatch.dispatch import Dispatcher
from agent_dispatch.errors import BackendError
from agent_dispatch.hub import HubError
from fakes import FakeBackend, FakeHub
from test_dispatch import TASK, Quota, hub_for, settings


class Calendar:
    name = "America/New_York"
    error = None

    def zone(self, now, *, fresh=False):
        if self.error:
            raise self.error
        return ZoneInfo(self.name) if self.name else None


def setup(tmp_path, now="2026-12-01T10:00:00+00:00", **row):
    fake = FakeHub([{"id": TASK, "due_date": "2026-12-01", **row}])
    clock = [datetime.fromisoformat(now)]
    cal = Calendar()
    backend = FakeBackend()
    s = settings(tmp_path, due_tasks_enabled=True, due_tasks_since="2026-12-01")
    d = Dispatcher(hub_for(fake), s, backend, Quota(), clock=lambda: clock[0], calendar=cal)
    return d, fake, backend, clock, cal


def test_five_am_boundary_and_restart_never_launch_twice(tmp_path):
    d, f, h, clock, cal = setup(tmp_path, "2026-12-01T09:59:59+00:00")
    d.reconcile()
    assert not h.calls and not f.patches
    clock[0] = datetime.fromisoformat("2026-12-01T10:00:00+00:00")
    d.reconcile()
    assert h.tabs == 1 and f.rows[TASK]["dispatch"] == "Started"
    assert f.rows[TASK]["status"] == "To Do" and f.rows[TASK]["due_date"] == "2026-12-01"
    again = Dispatcher(d.hub, d.settings, h, Quota(), clock=lambda: clock[0], calendar=cal)
    again.reconcile()
    assert h.tabs == 1 and h.verbs().count("agent prompt") == 1


@pytest.mark.parametrize(
    ("due", "before", "after"),
    [
        ("2026-12-01T03:00:00-05:00", "2026-12-01T09:59:00+00:00", "2026-12-01T10:00:00+00:00"),
        ("2026-12-01T15:00:00-05:00", "2026-12-01T19:59:00+00:00", "2026-12-01T20:00:00+00:00"),
        ("2026-12-01T15:00:00", "2026-12-01T19:59:00+00:00", "2026-12-01T20:00:00+00:00"),
    ],
)
def test_explicit_times_are_not_advanced_to_five_am(tmp_path, due, before, after):
    d, f, h, clock, _ = setup(tmp_path, before, due_date=due)
    d.reconcile()
    assert not h.calls
    clock[0] = datetime.fromisoformat(after)
    d.reconcile()
    assert h.tabs == 1 and f.rows[TASK]["due_date"] == due


@pytest.mark.parametrize(
    "row",
    [
        {"lane": "Me"},
        {"lane": None},
        {"status": "In Progress"},
        {"status": "Completed"},
        {"status": "Canceled"},
        {"agent_sessions": "cd ~ && codex resume prior"},
        {"dispatch": "Started"},
        {"dispatch": "Failed"},
        {"deleted_at": "2026-12-01"},
        {"due_date": "2026-11-30"},
        {"due_date": None},
        {"due_date": "tomorrow"},
        {"due_date": False},
        {"notes": "ON HOLD\nAwait decision"},
        {"body": "# PAUSED"},
        {"blocked_by_ids": '["missing"]'},
        {"blocked_by_ids": "{}"},
    ],
)
def test_unsafe_or_previously_attempted_tasks_are_untouched(tmp_path, row):
    d, f, h, _, _ = setup(tmp_path, **row)
    d.reconcile()
    assert not h.calls and not f.patches


def test_overdue_recovery_keeps_original_date_and_preview_has_no_side_effects(tmp_path):
    d, f, h, _, _ = setup(tmp_path, "2026-12-03T02:00:00+00:00")
    assert [r["id"] for r in d.due_candidates()] == [TASK]
    assert not h.calls and not f.patches
    d.reconcile()
    assert h.tabs == 1 and f.rows[TASK]["due_date"] == "2026-12-01"


def test_feature_requires_explicit_activation_floor_and_defaults_off(tmp_path):
    with pytest.raises(ValidationError):
        settings(tmp_path, due_tasks_enabled=True)
    f = FakeHub([{"id": TASK, "due_date": "2000-01-01"}])
    h = FakeBackend()
    Dispatcher(hub_for(f), settings(tmp_path), h, Quota()).reconcile()
    assert not h.calls and not f.patches


def test_location_failure_holds_auto_but_does_not_stop_explicit_requests(tmp_path):
    d, f, h, _, c = setup(tmp_path)
    c.error = HubError("location read unavailable")
    d.reconcile()
    assert not h.calls and not f.patches
    f.edit(TASK, dispatch="Requested", due_date=None)
    d.reconcile()
    assert h.tabs == 1


def test_startup_edit_holds_delivery_and_reuses_blank_terminal(tmp_path):
    d, f, h, _, _ = setup(tmp_path)
    h.hooks["agent wait"] = lambda: f.edit(TASK, due_date="2026-12-02")
    d.reconcile()
    assert h.tabs == 1 and "agent prompt" not in h.verbs() and not f.patches
    h.hooks.clear()
    f.edit(TASK, due_date="2026-12-01")
    d.reconcile()
    assert h.tabs == 1 and h.verbs().count("agent prompt") == 1


def test_agent_starting_task_during_prompt_still_settles_delivery(tmp_path):
    d, f, h, _, _ = setup(tmp_path)
    h.hooks["agent prompt"] = lambda: f.edit(
        TASK, status="In Progress", agent_sessions="resume fixture"
    )
    d.reconcile()
    assert f.rows[TASK]["dispatch"] == "Started"


def test_uncertain_delivery_never_replays(tmp_path):
    d, f, h, clock, cal = setup(tmp_path)
    h.fail["agent prompt"] = BackendError("unknown", "ack lost")
    d.reconcile()
    h.fail.clear()
    Dispatcher(d.hub, d.settings, h, Quota(), clock=lambda: clock[0], calendar=cal).reconcile()
    assert h.tabs == 1 and h.verbs().count("agent prompt") == 1
    assert f.rows[TASK]["dispatch"] is None


def test_travel_and_dst_follow_the_resolved_iana_zone(tmp_path):
    d, f, h, clock, cal = setup(tmp_path, "2026-12-01T09:00:00+00:00")
    d.reconcile()
    assert not h.calls
    cal.name = "Europe/London"
    d.reconcile()
    assert h.tabs == 1


def test_no_quota_does_not_permanently_fail_an_automatic_task(tmp_path):
    d, f, h, _, _ = setup(tmp_path)
    d.quota = Quota(claude=0, codex=0)
    d.reconcile()
    assert not f.patches and h.tabs == 0
    d.quota = Quota()
    d.reconcile()
    assert h.tabs == 1


@pytest.mark.parametrize(
    ("day", "before", "after"),
    [
        ("2027-03-14", "2027-03-14T08:59:59+00:00", "2027-03-14T09:00:00+00:00"),
        ("2027-11-07", "2027-11-07T09:59:59+00:00", "2027-11-07T10:00:00+00:00"),
    ],
)
def test_dst_mornings_are_five_local_not_fixed_utc(tmp_path, day, before, after):
    d, f, h, clock, _ = setup(tmp_path, before, due_date=day)
    d.reconcile()
    assert not h.calls
    clock[0] = datetime.fromisoformat(after)
    d.reconcile()
    assert h.tabs == 1 and f.rows[TASK]["dispatch"] == "Started"


def test_delivered_receipt_recovers_after_task_was_started_and_process_died(tmp_path):
    d, f, h, clock, cal = setup(tmp_path, status="In Progress", agent_sessions="resume fixture")
    d.handoffs.write(TASK, "delivered", automatic=True)
    Dispatcher(d.hub, d.settings, h, Quota(), clock=lambda: clock[0], calendar=cal).reconcile()
    assert f.rows[TASK]["dispatch"] == "Started" and not h.calls


def test_deleted_delivered_task_remains_untouched(tmp_path):
    d, f, h, _, _ = setup(tmp_path, deleted_at="2026-12-01")
    d.handoffs.write(TASK, "delivered")
    d.reconcile()
    assert not h.calls and not f.patches


def test_location_to_agent_end_to_end_uses_event_time_and_own_credential(tmp_path):
    import httpx
    from agent_dispatch.hub import Hub
    from fakes import URL, TOKEN
    from test_schedule import fix, page

    d, f, h, clock, _ = setup(tmp_path, "2026-12-01T05:00:00+00:00")

    def respond(request):
        if request.url.path == "/v1/streams/location/records":
            assert request.headers["authorization"] == f"Bearer {TOKEN}"
            return httpx.Response(
                200, json={**page(fix(200, lat=51.5, lon=-0.1), fix(100)), "checkpoint": "c1"}
            )
        return f(request)

    hub = Hub(URL, lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(respond)))
    d = Dispatcher(hub, d.settings, h, Quota(), clock=lambda: clock[0])
    d.reconcile()
    assert f.rows[TASK]["dispatch"] == "Started" and h.tabs == 1


def test_new_explicit_request_remains_immediate_before_five_am(tmp_path):
    d, f, h, _, _ = setup(
        tmp_path, "2026-12-01T06:00:00+00:00", dispatch="Requested", due_date=None
    )
    d.reconcile()
    assert h.tabs == 1


def test_open_blocker_holds_then_closed_blocker_allows_dispatch(tmp_path):
    d, f, h, _, _ = setup(tmp_path, blocked_by_ids='["blocker"]')
    f.rows["blocker"] = f.row(id="blocker", status="To Do")
    d.reconcile()
    assert not h.calls
    f.edit("blocker", status="Completed")
    d.reconcile()
    assert h.tabs == 1


def test_due_preview_cli_never_enters_dispatch_lifecycle(tmp_path, monkeypatch, capsys):
    import agent_dispatch.main as main

    d, f, h, _, _ = setup(tmp_path)
    monkeypatch.setattr(main, "Settings", lambda **kw: d.settings)
    monkeypatch.setattr(main, "Hub", lambda *a: d.hub)
    monkeypatch.setattr(main, "Dispatcher", lambda *a: d)
    assert main.cli(["due-preview"]) == 0
    assert TASK in capsys.readouterr().out
    assert not h.calls and not f.patches


def test_location_credential_rejection_backs_off_across_tasks_and_passes(tmp_path):
    d, f, h, clock, cal = setup(tmp_path)
    calls = []

    def rejected(now):
        calls.append(now)
        raise HubError("location access denied", credential=True)

    cal.zone = rejected
    d.reconcile()
    d.reconcile()
    assert len(calls) == 1
    clock[0] = datetime.fromisoformat("2026-12-01T11:00:00+00:00")
    d.reconcile()
    assert len(calls) == 2 and not h.calls and not f.patches


@pytest.mark.parametrize("history", [[], {}, False, 0])
def test_malformed_agent_history_is_not_blank_history(tmp_path, history):
    d, f, h, _, _ = setup(tmp_path, agent_sessions=history)
    d.reconcile()
    assert not h.calls and not f.patches


def test_explicit_dispatch_withdrawn_during_prompt_stays_withdrawn_even_after_restart(tmp_path):
    d, f, h, _, _ = setup(tmp_path, dispatch="Requested", due_date=None)
    h.hooks["agent prompt"] = lambda: f.edit(TASK, dispatch=None)
    d.reconcile()
    d.reconcile()
    assert f.rows[TASK]["dispatch"] is None


def test_startup_failure_does_not_overwrite_new_human_lane(tmp_path):
    d, f, h, _, _ = setup(tmp_path)
    h.hooks["agent wait"] = lambda: f.edit(TASK, lane="Me", status="In Progress")
    h.fail["agent wait"] = BackendError("timeout", "timeout")
    d.reconcile()
    assert f.rows[TASK]["dispatch"] is None


def test_delivered_explicit_completed_task_settles_started_not_failed(tmp_path):
    d, f, h, _, _ = setup(tmp_path, dispatch="Requested", status="Completed")
    d.handoffs.write(TASK, "delivered")
    d.reconcile()
    assert f.rows[TASK]["dispatch"] == "Started" and not h.calls


def test_automatic_delivered_receipt_recovers_after_lane_change(tmp_path):
    d, f, h, _, _ = setup(tmp_path, lane="Me", status="In Progress")
    d.handoffs.write(TASK, "delivered", automatic=True)
    d.reconcile()
    assert f.rows[TASK]["dispatch"] == "Started" and not h.calls


def test_two_writers_cannot_deliver_same_blank_agent_twice(tmp_path, monkeypatch):
    d, f, h, clock, cal = setup(tmp_path)
    other = Dispatcher(d.hub, d.settings, h, Quota(), clock=lambda: clock[0], calendar=cal)
    write = d.handoffs.write

    def interleave(task, phase, **kw):
        if phase == "delivering":
            other.reconcile()
        return write(task, phase, **kw)

    monkeypatch.setattr(d.handoffs, "write", interleave)
    d.reconcile()
    assert h.verbs().count("agent prompt") == 1


def test_preview_refuses_missing_location_even_without_candidate_tasks(tmp_path):
    d, f, h, _, c = setup(tmp_path, status="Completed")
    c.name = None
    with pytest.raises(HubError):
        d.due_candidates()


def test_preview_cli_returns_nonzero_and_separates_diagnostics(tmp_path, monkeypatch, capsys):
    import agent_dispatch.main as main

    d, f, h, _, c = setup(tmp_path)
    c.error = HubError("denied", credential=True)
    monkeypatch.setattr(main, "Settings", lambda **kw: d.settings)
    monkeypatch.setattr(main, "Hub", lambda *a: d.hub)
    monkeypatch.setattr(main, "Dispatcher", lambda *a: d)
    assert main.cli(["due-preview"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "unavailable" in output.err


def test_extreme_due_timestamp_holds_one_task_instead_of_aborting_pass(tmp_path):
    d, f, h, _, _ = setup(tmp_path, due_date="0001-01-01T00:00:00+00:00")
    d.reconcile()
    assert not h.calls and not f.patches


def test_stalled_enter_rechecks_revision_after_dependency_or_location_reads(tmp_path, monkeypatch):
    d, f, h, _, _ = setup(tmp_path)
    h.fail["agent prompt"] = BackendError("agent_prompt_stalled", "staged")
    eligible = d.eligible

    def raced(row):
        result = eligible(row)
        if "agent prompt" in h.verbs():
            f.edit(TASK, notes="PAUSED")
        return result

    monkeypatch.setattr(d, "eligible", raced)
    d.reconcile()
    assert "pane keys" not in h.verbs() and f.rows[TASK]["dispatch"] is None


def test_clearing_settled_automatic_delivery_does_not_restore_dispatch(tmp_path):
    d, f, h, _, _ = setup(tmp_path)
    d.reconcile()
    f.edit(TASK, dispatch=None)
    d.reconcile()
    assert f.rows[TASK]["dispatch"] is None and h.verbs().count("agent prompt") == 1


def test_final_fresh_location_can_hold_a_task_that_cached_zone_would_launch(tmp_path):
    d, f, h, _, c = setup(tmp_path, "2026-12-01T05:00:00+00:00")
    c.name = "Europe/London"

    def zone(now, *, fresh=False):
        if fresh:
            c.name = "America/New_York"
        return ZoneInfo(c.name)

    c.zone = zone
    d.reconcile()
    assert "agent prompt" not in h.verbs() and not f.patches


def test_preview_uses_one_verified_time_and_location_snapshot(tmp_path):
    d, f, h, clock, _ = setup(tmp_path)
    from zoneinfo import ZoneInfo

    calls = []

    class Calendar:
        def zone(self, now, *, fresh=False):
            calls.append((now, fresh))
            if len(calls) > 1:
                raise HubError("index unavailable")
            return ZoneInfo("UTC")

    d.calendar = Calendar()
    assert [row["id"] for row in d.due_candidates()] == [TASK]
    assert len(calls) == 1
