import json
import sys
from datetime import UTC, datetime

import httpx
import pytest

from agent_dispatch.hub import Hub, HubError
from agent_dispatch.triggers import Runner, Trigger
from fakes import TOKEN, FakeHub


NOW = datetime(2026, 12, 14, 14, 0, tzinfo=UTC)


@pytest.fixture
def rig(tmp_path):
    tasks = FakeHub([{"id": "template", "title": "Free disk space", "notes": "One safe pass."}])
    hub = Hub(
        "https://hub.example", lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(tasks))
    )

    def make(source, name="rule"):
        return Runner(
            name, Trigger(source=source, task_template="template"), tmp_path, hub, "UTC", 0
        )

    return tasks, make


def test_disk_restart_hysteresis_and_prior_task_completion(rig, monkeypatch):
    tasks, make = rig
    source = {
        "type": "disk",
        "path": "/",
        "below_bytes": 2_000_000_000,
        "rearm_bytes": 3_000_000_000,
    }
    free = 1_999_999_999
    monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: free)
    runner = make(source)
    assert runner.preview(NOW)["state"] == "matched"
    assert runner.status() == {}
    first = runner.tick(NOW)["task"]
    assert tasks.rows[first]["dispatch"] == "Requested"
    assert tasks.rows[first]["status"] == "To Do"
    assert tasks.rows[first]["priority"] == "High"
    assert tasks.rows[first]["notes"] == "One safe pass."
    assert make(source).tick(NOW)["task"] == first
    free = 3_000_000_000
    assert runner.tick(NOW)["task"] == first
    tasks.rows[first]["status"] = "Completed"
    free = 2_999_999_999
    assert runner.tick(NOW)["task"] == first
    free = 3_000_000_000
    assert runner.tick(NOW)["task"] is None
    free = 2_000_000_000
    assert runner.tick(NOW)["task"] is None
    free -= 1
    assert runner.tick(NOW)["task"] != first
    assert tasks.inserts == 2


def test_lost_insert_reply_retries_same_task_after_restart(rig, monkeypatch):
    tasks, make = rig
    source = {"type": "disk", "path": "/", "below_bytes": 2, "rearm_bytes": 3}
    monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: 1)
    tasks.lost_insert_reply = True
    with pytest.raises(HubError):
        make(source).tick(NOW)
    pending = make(source).status()["task"]
    assert pending in tasks.rows
    assert make(source).tick(NOW)["task"] == pending
    assert len(tasks.rows) == 2
    assert tasks.inserts == 2


def test_schedule_local_time_and_limited_catchup(rig):
    tasks, make = rig
    source = {
        "type": "schedule",
        "time": "09:00",
        "timezone": "America/New_York",
        "weekdays": [0],
        "catchup_seconds": 900,
    }
    runner = make(source)
    assert runner.tick(NOW.replace(hour=13, minute=59))["task"] is None
    first = runner.tick(NOW.replace(minute=12))["task"]
    assert first in tasks.rows
    assert make(source).tick(NOW.replace(minute=14))["task"] == first
    assert tasks.inserts == 1
    assert make(source, "new-rule").tick(NOW.replace(minute=16))["task"] is None


def test_command_event_replay_failure_and_recovery(rig, tmp_path):
    tasks, make = rig
    data = tmp_path / "result.json"
    source = {
        "type": "command",
        "argv": [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; print(Path(sys.argv[1]).read_text())",
            str(data),
        ],
    }
    runner = make(source)
    data.write_text('{"state":"event","id":"run-1"}')
    first = runner.tick(NOW)["task"]
    data.write_text("invalid output")
    with pytest.raises(ValueError, match="command"):
        runner.tick(NOW)
    assert runner.status()["task"] == first
    data.write_text('{"state":"event","id":"run-2"}')
    second = runner.tick(NOW)["task"]
    assert second != first
    data.write_text('{"state":"event","id":"run-1"}')
    assert make(source).tick(NOW)["task"] == first
    assert len(tasks.rows) == 3


def test_cli_preview_is_local_and_does_not_create_state(monkeypatch, tmp_path, capsys):
    from agent_dispatch.main import cli

    rules = tmp_path / "rules.json"
    rules.write_text(
        json.dumps(
            {
                "space": {
                    "source": {"type": "disk", "path": "/", "below_bytes": 10, "rearm_bytes": 20},
                    "task_template": "template",
                }
            }
        )
    )
    state = tmp_path / "state"
    monkeypatch.setenv("AGENT_DISPATCH_TRIGGER_FILE", str(rules))
    monkeypatch.setenv("AGENT_DISPATCH_STATE_DIR", str(state))
    monkeypatch.setenv("AGENT_DISPATCH_HUB_URL", "https://hub.example")
    monkeypatch.setenv("AGENT_DISPATCH_SUBSCRIPTION_ID", "fake")
    monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: 5)
    assert cli(["trigger", "preview", "space"]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "matched", "free_bytes": 5}
    assert not state.exists()
    assert cli(["trigger", "status", "space"]) == 0
    assert json.loads(capsys.readouterr().out) == {}
    assert cli(["trigger", "preview", "missing"]) == 2


def test_existing_exit_status_check_can_be_used_without_a_wrapper(rig):
    tasks, make = rig
    source = {
        "type": "command",
        "format": "exit-status",
        "argv": [sys.executable, "-c", "raise SystemExit(0)"],
    }
    first = make(source).tick(NOW)["task"]
    assert first in tasks.rows
    source["argv"][-1] = "raise SystemExit(2)"
    assert make(source).tick(NOW)["task"] == first
    source["argv"][-1] = "raise SystemExit(1)"
    tasks.rows[first]["status"] = "Completed"
    assert make(source).tick(NOW)["task"] is None


def test_scheduled_task_reaches_normal_dispatcher_exactly_once(tmp_path):
    from test_dispatch import dispatcher, run_watch

    fake = FakeHub([{"id": "template", "title": "Weekly review", "notes": "Review the week."}])
    dispatch, backend, _ = dispatcher(tmp_path, fake)
    source = {"type": "schedule", "time": "14:00", "timezone": "UTC"}
    configured = Trigger(source=source, task_template="template")
    rule = Runner("weekly", configured, tmp_path, dispatch.hub, "UTC", 0)
    task = rule.tick(NOW)["task"]
    run_watch(dispatch, fake, iterations=2)
    assert fake.rows[task]["dispatch"] == "Started"
    assert task in backend.call("agent prompt")[3]
    assert rule.tick(NOW)["task"] == task
    run_watch(dispatch, fake, iterations=2)
    assert backend.verbs().count("agent prompt") == 1


def test_check_can_be_updated_without_rearming_a_live_incident(rig, monkeypatch):
    tasks, make = rig
    source = {"type": "disk", "path": "/", "below_bytes": 2, "rearm_bytes": 3}
    monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: 1)
    first = make(source).tick(NOW)["task"]
    source["below_bytes"] = 3
    source["rearm_bytes"] = 4
    assert make(source).tick(NOW)["task"] == first
    assert tasks.inserts == 1


def test_task_identity_matches_soma_policy_vector(rig):
    _, make = rig
    rule = make({"type": "schedule", "time": "14:00", "timezone": "UTC"}, "weekly")
    identity = rule.occurrence("event:2026-12-14T14:00:00+00:00")
    assert rule.task_id(identity) == "85f873b3c72c50e39ff9e6c6974cd06e"


def test_disk_steps_restart_coalesce_and_reset(rig, monkeypatch):
    tasks, make = rig
    source = dict(type="disk", path="/", below_bytes=50, rearm_bytes=60, step_bytes=10)

    def tick(free):
        monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: free)
        return make(source).tick(NOW)["task"]

    assert tick(51) is None
    first = tick(50)
    assert first and tick(40) == tick(28) == first
    tasks.edit(first, status="Completed")
    second = tick(39)
    assert second != first and tasks.inserts == 2
    assert make(source).status()["previous_task"] == first
    tasks.edit(second, status="Completed")
    assert tick(59) == tick(30) == tick(21) == second
    third = tick(20)
    assert third != second
    tasks.edit(third, status="Completed")
    fourth = tick(9)
    tasks.edit(fourth, status="Completed")
    assert fourth != third and tick(0) == fourth
    assert tick(60) is None
    assert tick(27) != fourth
    assert not make(source).status().get("previous_task")
    assert make(source).status()["workers"][:2] == [fourth, third]
    assert tasks.inserts == 5


def test_disk_five_steps(rig, monkeypatch):
    tasks, make = rig
    source = dict(type="disk", path="/", below_bytes=5, rearm_bytes=6, step_bytes=1)
    for free in (5, 4, 3, 2, 1):
        monkeypatch.setattr("agent_dispatch.triggers.free_bytes", lambda path: free)
        task = make(source).tick(NOW)["task"]
        tasks.edit(task, status="Completed")
        assert make(source).tick(NOW)["task"] == task
    assert tasks.inserts == 5


def test_remember_cleanup_worker_without_firing(rig, tmp_path, monkeypatch):
    from agent_dispatch.main import cli

    tasks, make = rig
    source = dict(type="disk", path="/", below_bytes=5, rearm_bytes=6, step_bytes=1)
    runner = make(source)
    runner.tick(NOW)
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rule": {"source": source, "task_template": "template"}}))
    monkeypatch.setenv("AGENT_DISPATCH_TRIGGER_FILE", str(rules))
    monkeypatch.setenv("AGENT_DISPATCH_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_HUB_URL", "https://hub.example")
    monkeypatch.setenv("AGENT_DISPATCH_SUBSCRIPTION_ID", "fake")
    for _ in range(2):
        assert cli(["trigger", "remember", "rule", "--task", "1" * 32]) == 0
    assert runner.status()["workers"] == ["1" * 32]
    assert not tasks.inserts
