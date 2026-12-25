import json

import httpx
import pytest
from pydantic import ValidationError

from agent_dispatch.config import CredentialError, Settings, resolve_token
from agent_dispatch.dispatch import (
    DEFAULT_PROMPT,
    Dispatcher,
    agent_name,
    parse_quota,
    short_label,
)
from agent_dispatch.errors import BackendError
from agent_dispatch.hub import Hub
from agent_dispatch.main import watch
from fakes import SUB, TOKEN, URL, FakeBackend, FakeHub

TASK = "3f403953a8af81518075e507c97ee7e4"
OTHER = "0aa0aa0aa0aa0aa0aa0aa0aa0aa0aa01"


def settings(tmp_path, **overrides) -> Settings:
    values = {
        "hub_url": URL,
        "subscription_id": SUB,
        "token": TOKEN,
        "state_dir": tmp_path / "state",
        "prompt_file": tmp_path / "prompt.md",
        "cwd": tmp_path,
    }
    return Settings(**{**values, **overrides})


def hub_for(fake) -> Hub:
    return Hub(URL, lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(fake)))


class Quota:
    def __init__(self, claude=60.0, codex=100.0):
        self.left = {"claude": claude, "codex": codex}
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return dict(self.left)


def dispatcher(tmp_path, fake, backend=None, quota=None, **overrides):
    backend = backend or FakeBackend()
    quota = quota or Quota()
    d = Dispatcher(hub_for(fake), settings(tmp_path, **overrides), backend, quota)
    return d, backend, quota


def run_watch(d, fake, iterations=1):
    sleeps = []
    watch(d.hub, d.settings, d, sleep=sleeps.append, iterations=iterations)
    return sleeps


# --- the happy path ----------------------------------------------------------


def test_requested_task_gets_a_claude_agent_tab_and_is_marked_started(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="Compare standing desks for the office")
    d, backend, _ = dispatcher(tmp_path, fake)
    run_watch(d, fake, iterations=2)  # 1: reconcile + poll; 2: idle poll

    assert backend.verbs() == [
        "agent get",
        "tab create",
        "agent start",
        "agent wait",
        "agent prompt",
    ]
    create = backend.call("tab create")
    assert create[create.index("--label") + 1] == "Compare Standing Desks"
    assert create[create.index("--cwd") + 1] == str(tmp_path) and "--no-focus" in create
    start = backend.call("agent start")
    name = agent_name(TASK)
    assert start[2] == name and start[start.index("--kind") + 1] == "claude"
    assert start[start.index("--pane") + 1] == "w1:p1"
    assert start[start.index("--") + 1 :] == ("--model", "claude-opus-5-5")
    prompt = backend.call("agent prompt")
    assert TASK in prompt[3] and "Compare standing desks for the office" in prompt[3]
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert fake.acks == ["d1"]


def test_replica_sync_runs_before_the_prompt(tmp_path):
    marker = tmp_path / "synced"
    fake = FakeHub()
    fake.request(TASK, title="Compare standing desks for the office")
    backend = FakeBackend()
    seen = []
    real_prompt = backend.prompt
    backend.prompt = lambda name, text, title="", extra="": (
        seen.append(marker.exists()),
        real_prompt(name, text),
    )
    d, _, _ = dispatcher(
        tmp_path, fake, backend=backend, replica_sync_command=["/usr/bin/touch", str(marker)]
    )
    run_watch(d, fake, iterations=2)
    assert seen == [True]
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_a_failing_replica_sync_still_delivers(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="Compare standing desks for the office")
    d, backend, _ = dispatcher(tmp_path, fake, replica_sync_command=["/usr/bin/false"])
    run_watch(d, fake, iterations=2)
    assert "agent prompt" in backend.verbs()
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_default_prompt_names_the_task_and_the_rules():
    for needle in ("{task_id}", "{title}", "soma", "agent_sessions", "Never close your own tab"):
        assert needle in DEFAULT_PROMPT


def test_default_prompt_preserves_lane_while_waiting_for_user():
    assert "set lane Me" not in DEFAULT_PROMPT
    assert "majority of the work" in DEFAULT_PROMPT
    assert "explicitly instructs" in DEFAULT_PROMPT
    assert "misclassification" in DEFAULT_PROMPT
    assert "keep its lane" in DEFAULT_PROMPT


def test_prompt_file_overrides_the_default(tmp_path):
    (tmp_path / "prompt.md").write_text("Work task {task_id}: {title}. Keep {braces}.")
    fake = FakeHub()
    fake.request(TASK, title="Sort photos")
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    assert backend.call("agent prompt")[3] == f"Work task {TASK}: Sort photos. Keep {{braces}}."


# --- agent choice ------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "kind", "args"),
    [
        ("Use sonnet to tidy the notes", "claude", ("--model", "claude-sonnet-5")),
        ("research fridges with Fable 5.1", "claude", ("--model", "claude-fable-5-1")),
        ("opus: rewrite the README", "claude", ("--model", "claude-opus-5-5")),
        ("codex fix the flaky test", "codex", ("-c", "model_reasoning_effort=medium")),
    ],
)
def test_a_model_named_in_the_title_wins_without_a_quota_check(tmp_path, title, kind, args):
    fake = FakeHub()
    fake.request(TASK, title=title)
    d, backend, quota = dispatcher(tmp_path, fake, quota=Quota(claude=0, codex=0))
    d.reconcile()
    start = backend.call("agent start")
    assert start[start.index("--kind") + 1] == kind
    assert start[start.index("--") + 1 :] == args
    assert quota.calls == 0 and fake.rows[TASK]["dispatch"] == "Started"


def test_alias_inside_a_word_is_not_a_model_choice(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="Read the magnum opusculum")
    d, backend, quota = dispatcher(tmp_path, fake)
    d.reconcile()
    assert quota.calls == 1


def test_alias_table_is_configurable(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="quick: rename files")
    agents = {"quick": {"kind": "claude", "model": "claude-haiku-5", "effort": "low"}}
    d, backend, _ = dispatcher(
        tmp_path, fake, agents=agents, default_agent="quick", fallback_agent="quick"
    )
    d.reconcile()
    start = backend.call("agent start")
    assert start[start.index("--") + 1 :] == ("--model", "claude-haiku-5", "--effort", "low")


def test_the_longest_matching_alias_wins(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="Use fable 5.1 here")
    agents = {
        "fable": {"kind": "claude", "model": "claude-fable-5"},
        "fable 5.1": {"kind": "claude", "model": "claude-fable-5-1"},
    }
    d, backend, _ = dispatcher(
        tmp_path, fake, agents=agents, default_agent="fable", fallback_agent="fable"
    )
    d.reconcile()
    start = backend.call("agent start")
    assert start[start.index("--") + 1 :] == ("--model", "claude-fable-5-1")


def test_codex_at_medium_effort_when_claude_quota_is_gone(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    d, backend, _ = dispatcher(tmp_path, fake, quota=Quota(claude=0, codex=40))
    d.reconcile()
    start = backend.call("agent start")
    assert start[start.index("--kind") + 1] == "codex"
    assert start[start.index("--") + 1 :] == ("-c", "model_reasoning_effort=medium")


def test_unmeasured_claude_quota_counts_as_unavailable(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    d, backend, _ = dispatcher(tmp_path, fake, quota=Quota(claude=None, codex=40))
    d.reconcile()
    start = backend.call("agent start")
    assert start[start.index("--kind") + 1] == "codex"


def test_no_quota_anywhere_queues_the_request_until_usage_returns(tmp_path):
    fake = FakeHub([{"id": TASK, "notes": "Earlier context."}])
    fake.request(TASK)
    quota = Quota(claude=0.5, codex=None)
    d, backend, _ = dispatcher(tmp_path, fake, quota=quota)
    run_watch(d, fake)
    row = fake.rows[TASK]
    assert set(backend.verbs()) == {"agent get"} and row["dispatch"] == "Requested"
    assert row["notes"] == "Earlier context."
    assert fake.acks == ["d1"]
    quota.left["claude"] = 40
    d.reconcile()
    assert backend.call("agent start") and fake.rows[TASK]["dispatch"] == "Started"


def test_parse_quota_reads_effective_all_models_percent():
    report = {
        "providers": [
            {
                "provider": "claude",
                "quotaSemantics": {
                    "effectiveAvailability": [
                        {"scope": "model:fable", "status": "known", "effectivePercentRemaining": 9},
                        {"scope": "all_models", "status": "known", "effectivePercentRemaining": 61},
                    ]
                },
            },
            {"provider": "codex", "quotaSemantics": {"status": "unknown"}},
        ]
    }
    assert parse_quota(json.dumps(report)) == {"claude": 61, "codex": None}
    assert parse_quota("not json") == {}


# --- refusals and failures ----------------------------------------------------


@pytest.mark.parametrize(
    ("values", "reason"),
    [({"lane": "Me"}, "lane is Me"), ({"status": "Completed"}, "task is Completed")],
)
def test_me_and_closed_tasks_are_refused(tmp_path, values, reason):
    fake = FakeHub([{"id": TASK, **values}])
    fake.request(TASK)
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    assert backend.calls == [] and fake.rows[TASK]["dispatch"] == "Failed"
    assert reason in fake.rows[TASK]["notes"]


def test_backend_failure_closes_the_tab_and_fails_the_task(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    backend = FakeBackend(fail={"agent wait": BackendError("timeout", "agent never became idle")})
    d, backend, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert backend.verbs()[-1] == "tab close" and backend.calls[-1][2] == "w1:t1"
    assert fake.rows[TASK]["dispatch"] == "Failed"
    assert "timeout: agent never became idle" in fake.rows[TASK]["notes"]


def test_dispatch_failure_notifies_once_after_recording_it(tmp_path, monkeypatch):
    fake = FakeHub()
    fake.request(TASK, title="codex private capture text")
    backend = FakeBackend(fail={"agent wait": BackendError("timeout", "private launch detail")})
    calls = []

    def notify(argv, **options):
        assert fake.rows[TASK]["dispatch"] == "Failed"
        calls.append((argv, options["input"]))
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr("agent_dispatch.dispatch.subprocess.run", notify)
    d = Dispatcher(
        hub_for(fake),
        settings(tmp_path, failure_notification_command=["notify", "--strict"]),
        backend,
        Quota(),
    )
    d.reconcile()
    d.reconcile()

    assert calls == [
        (
            ["notify", "--strict"],
            f"A capture could not start a session. Check Soma task {TASK} for the failure and retry options.\n",
        )
    ]


def test_healthcheck_reports_one_failure_incident_without_capture_details(tmp_path, monkeypatch):
    fake = FakeHub()
    fake.request(TASK, title="private capture text")
    fake.edit(TASK, dispatch="Failed", notes="private failure details")
    fake.request(OTHER)
    fake.edit(OTHER, dispatch="Failed", status="Completed")
    requests = []

    def credential(argv, **kwargs):
        assert argv == ["read-healthcheck-url"]
        return "https://monitor.example/check-capability\n"

    def post(url, **kwargs):
        requests.append((url, kwargs["content"]))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr("agent_dispatch.dispatch.subprocess.check_output", credential)
    monkeypatch.setattr(httpx, "post", post)
    d = Dispatcher(
        hub_for(fake),
        settings(tmp_path, healthcheck_url_command=["read-healthcheck-url"]),
        FakeBackend(),
        Quota(),
    )
    d.report_health()
    fake.edit(
        TASK, dispatch="Requested", notes="Agent Dispatch 2026-12-08 03:00 UTC: startup failed"
    )
    d.report_health()
    fake.edit(TASK, dispatch="Started")
    d.report_health()

    assert requests == [
        ("https://monitor.example/check-capability/fail", "Open dispatch failures: 1."),
        ("https://monitor.example/check-capability/fail", "Open dispatch failures: 1."),
        ("https://monitor.example/check-capability", "No open dispatch failures."),
    ]


def test_retry_failed_requeues_confirmed_unsent_only(tmp_path):
    fake = FakeHub()
    excluded = {
        "uncertain": ("delivering", {}),
        "delivered": ("delivered", {}),
        "unknown": (None, {}),
        "session": ("blank", {"agent_sessions": "existing session"}),
        "canceled": ("blank", {"status": "Canceled"}),
        "held": ("blank", {"notes": "On hold"}),
        "human": ("blank", {"lane": "Me"}),
    }
    fake.request(TASK)
    fake.edit(TASK, dispatch="Failed")
    d, backend, _ = dispatcher(tmp_path, fake)
    d.handoffs.write(TASK, "blank")
    for row_id, (phase, fields) in excluded.items():
        fake.request(row_id, **fields)
        fake.edit(row_id, dispatch="Failed")
        if phase:
            d.handoffs.write(row_id, phase)

    assert d.retry_failed(apply=False) == [{"id": TASK, "title": "a task"}]
    assert fake.rows[TASK]["dispatch"] == "Failed"
    assert d.retry_failed(apply=True) == [{"id": TASK, "title": "a task"}]
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert all(fake.rows[row_id]["dispatch"] == "Failed" for row_id in excluded)
    assert d.retry_failed(apply=True) == []
    assert not backend.calls


def test_retry_failed_leaves_concurrent_changes_alone(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    fake.edit(TASK, dispatch="Failed")
    fake.conflicts = 1
    d, backend, _ = dispatcher(tmp_path, fake)
    d.handoffs.write(TASK, "blank")

    assert d.retry_failed(apply=True) == []
    assert fake.rows[TASK]["dispatch"] == "Failed"
    assert not backend.calls


def test_stalled_prompt_gets_an_enter_never_a_resend(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    backend = FakeBackend(fail={"agent prompt": BackendError("agent_prompt_stalled", "unsent")})
    d, backend, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert backend.verbs()[-2:] == ["agent prompt", "agent send-keys"]
    assert backend.calls[-1][2:] == (agent_name(TASK), "enter")
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_an_existing_agent_for_the_task_is_adopted_not_launched_twice(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    d, backend, _ = dispatcher(
        tmp_path, fake, backend=FakeBackend(agents={agent_name(TASK): "w1:p7"})
    )
    d.reconcile()
    assert backend.verbs() == ["agent get"] and fake.rows[TASK]["dispatch"] == "Started"


def test_a_row_changed_during_launch_keeps_the_other_writers_value(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    backend = FakeBackend(hooks={"agent prompt": lambda: fake.edit(TASK, dispatch=None)})
    d, backend, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert fake.rows[TASK]["dispatch"] is None and fake.patches == []


def test_patch_conflict_rereads_and_retries(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    fake.conflicts = 1
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    assert fake.rows[TASK]["dispatch"] == "Started" and backend.verbs().count("tab create") == 1


def test_hub_outage_after_launch_redelivers_and_adopts(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    backend = FakeBackend()
    d, backend, _ = dispatcher(tmp_path, fake, backend=backend)
    real_patch = fake.patch
    fake.patch = lambda body: httpx.Response(503, json={"error": "down"})
    sleeps = run_watch(d, fake)
    assert fake.acks == [] and sleeps  # not acknowledged, backed off
    fake.patch = real_patch
    run_watch(d, fake)
    assert backend.verbs().count("tab create") == 1  # adopted on redelivery
    assert fake.rows[TASK]["dispatch"] == "Started" and fake.acks == ["d1"]


# --- events and reconciliation ------------------------------------------------


def test_a_failed_pass_is_not_acknowledged(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile = lambda: None  # the event arrives after startup
    fake.patch = lambda body: httpx.Response(503, json={"error": "down"})
    run_watch(d, fake)  # the event's pass fails at the hub write
    assert backend.verbs().count("tab create") == 1
    assert fake.batches and fake.acks == []


def test_events_for_rows_not_requested_are_acked_and_ignored(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    fake.edit(TASK, dispatch="Started")  # already handled elsewhere
    d, backend, _ = dispatcher(tmp_path, fake)
    run_watch(d, fake)
    assert backend.calls == [] and fake.acks == ["d1"]


def test_deleted_task_is_ignored(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    fake.edit(TASK, deleted_at="2026-10-12T00:00:00.000Z")
    d, backend, _ = dispatcher(tmp_path, fake)
    run_watch(d, fake)
    assert backend.calls == [] and fake.acks == ["d1"]


def test_startup_reconciles_requested_tasks_without_events(tmp_path):
    fake = FakeHub([{"id": TASK, "dispatch": "Requested"}, {"id": OTHER, "dispatch": "Started"}])
    d, backend, _ = dispatcher(tmp_path, fake)
    run_watch(d, fake)
    assert backend.verbs().count("tab create") == 1
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_one_batch_with_two_events_for_one_task_launches_once(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    fake.batches[0]["events"] *= 2
    d, backend, _ = dispatcher(tmp_path, fake)
    run_watch(d, fake)
    assert backend.verbs().count("tab create") == 1


# --- the daemon never spins ----------------------------------------------------


def test_rejected_credential_waits_an_hour(tmp_path):
    fake = FakeHub()
    fake.status = 401
    d, _, _ = dispatcher(tmp_path, fake)
    assert run_watch(d, fake) == [3600]


def test_missing_credential_waits_an_hour(tmp_path):
    d = Dispatcher(
        Hub(URL, lambda: resolve_token(settings(tmp_path, token=None))),
        settings(tmp_path, token=None),
        FakeBackend(),
        Quota(),
    )
    assert run_watch(d, None) == [3600]


def test_unavailable_hub_backs_off(tmp_path):
    fake = FakeHub()
    fake.status = 503
    d, _, _ = dispatcher(tmp_path, fake)
    assert run_watch(d, fake, iterations=3) == [1.0, 2.0, 4.0]


# --- settings ----------------------------------------------------------------


def test_token_command_output_is_the_credential(tmp_path):
    s = settings(tmp_path, token=None, token_command=["printf", "%s", "abc def"])
    assert resolve_token(s) == "abc def"


@pytest.mark.parametrize("command", [["false"], ["true"], ["/nonexistent/command"]])
def test_failed_token_command_is_a_credential_error(tmp_path, command):
    with pytest.raises(CredentialError):
        resolve_token(settings(tmp_path, token=None, token_command=command))


@pytest.mark.parametrize("url", ["http://hub.example", "https://u:p@hub.example", "https://h/x"])
def test_hub_url_must_be_an_https_origin(tmp_path, url):
    with pytest.raises(ValidationError):
        settings(tmp_path, hub_url=url)


def test_default_and_fallback_must_name_configured_agents(tmp_path):
    with pytest.raises(ValidationError):
        settings(tmp_path, default_agent="missing")


@pytest.mark.parametrize(
    ("title", "label"),
    [
        ("Compare standing desks for the office", "Compare Standing Desks"),
        ("fix the url bug in synapse", "Fix Url Bug"),
        ("a", "A"),
        ("", "Task"),
    ],
)
def test_short_label(title, label):
    assert short_label(title) == label


def test_agent_name_is_a_valid_agent_name():
    name = agent_name(TASK)
    assert name == "task-3f403953a8af8151" and len(name) <= 32


@pytest.mark.parametrize(
    "values",
    [
        {"due_date": "2999-01-01"},
        {"due_date": "2999-01-01T12:00"},
        {"due_date": "invalid"},
        {"blocked_by_ids": [OTHER]},
        {"blocked_by_ids": '["missing"]'},
        {"blocked_by_ids": "invalid"},
        {"notes": "PAUSED at the user's request. Resume only when asked."},
        {"body": "## PAUSED - wait for explicit resume."},
        {"title": "PAUSED: revisit only when asked"},
        {"status": "Deferred"},
    ],
)
def test_held_requested_task_is_not_launched_or_mutated(tmp_path, values):
    fake = FakeHub([{"id": OTHER, "status": "To Do"}])
    fake.request(TASK, **values)
    before = json.loads(json.dumps(fake.rows[TASK]))
    d, backend, quota = dispatcher(tmp_path, fake)
    run_watch(d, fake)
    assert backend.calls == [] and quota.calls == 0
    assert fake.rows[TASK] == before and fake.patches == []
    assert fake.acks == ["d1"]


def test_dependency_completion_rechecks_retained_request_after_quiet_poll(tmp_path):
    fake = FakeHub([{"id": OTHER, "status": "To Do"}])
    fake.request(TASK, blocked_by_ids=[OTHER])
    d, backend, _ = dispatcher(tmp_path, fake)
    original = d.hub.poll

    def poll(*args):
        result = original(*args)
        if not result["events"]:
            fake.edit(OTHER, status="Completed")
        return result

    d.hub.poll = poll
    run_watch(d, fake, iterations=3)
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert backend.verbs().count("tab create") == 1


@pytest.mark.parametrize("status", ["Completed", "Canceled"])
def test_only_closed_blockers_allow_a_request(tmp_path, status):
    fake = FakeHub([{"id": OTHER, "status": status}])
    fake.request(TASK, blocked_by_ids=json.dumps([OTHER]))
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    d.reconcile()
    assert backend.verbs().count("tab create") == 1


def test_change_during_quota_selection_prevents_launch(tmp_path):
    fake = FakeHub()
    fake.request(TASK)

    def quota():
        fake.edit(TASK, due_date="2999-01-01", notes="PAUSED by user")
        return {"claude": 60}

    d, backend, _ = dispatcher(tmp_path, fake, quota=quota)
    d.reconcile()
    assert "tab create" not in backend.verbs()
    assert fake.rows[TASK]["dispatch"] == "Requested" and not fake.patches


@pytest.mark.parametrize(
    "due,before,after",
    [
        ("2030-01-02", "2030-01-02T07:59:00+00:00", "2030-01-02T08:00:00+00:00"),
        ("2030-01-02T12:30", "2030-01-02T17:29:00+00:00", "2030-01-02T17:30:00+00:00"),
        ("2030-01-02T12:30:00Z", "2030-01-02T12:29:00+00:00", "2030-01-02T12:30:00+00:00"),
    ],
)
def test_due_respects_configured_calendar_and_clock(tmp_path, monkeypatch, due, before, after):
    from datetime import datetime
    from agent_dispatch import dispatch as module

    clock = [datetime.fromisoformat(before)]

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(module, "datetime", Frozen)
    fake = FakeHub()
    fake.request(TASK, due_date=due)
    d, backend, _ = dispatcher(tmp_path, fake, time_zone="America/New_York", day_start_minutes=180)
    d.reconcile()
    assert backend.calls == [] and fake.rows[TASK]["dispatch"] == "Requested"
    clock[0] = datetime.fromisoformat(after)
    d.reconcile()
    assert backend.verbs().count("tab create") == 1


def test_busy_subscription_cannot_starve_a_newly_unblocked_request(tmp_path, monkeypatch):
    from agent_dispatch import main

    clock = [0.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    fake = FakeHub([{"id": OTHER, "status": "To Do"}])
    fake.request(TASK, blocked_by_ids=[OTHER])
    d, backend, _ = dispatcher(tmp_path, fake)
    original = d.hub.ack

    def ack(*args):
        original(*args)
        fake.edit(OTHER, status="Completed")
        fake.request("unrelated")
        fake.edit("unrelated", dispatch="Started")
        clock[0] += 31

    d.hub.ack = ack
    run_watch(d, fake, iterations=2)
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert backend.verbs().count("tab create") == 1


@pytest.mark.parametrize(
    "edit",
    [
        {"notes": "PAUSED until explicitly resumed"},
        {"due_date": "2999-01-01"},
        {"blocked_by_ids": [OTHER]},
        {"dispatch": None},
        {"dispatch": "Started"},
        {"dispatch": "Failed"},
        {"deleted_at": "2030-01-01T00:00:00.000Z"},
        {"body": "## PAUSED until asked"},
        {"status": "Completed"},
        {"lane": "Me"},
    ],
)
def test_startup_hold_keeps_blank_agent_and_resumes_once_after_restart(tmp_path, edit):
    fake = FakeHub([{"id": OTHER, "status": "To Do"}])
    fake.request(TASK)
    backend = FakeBackend(hooks={"agent wait": lambda: fake.edit(TASK, **edit)})
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert "agent prompt" not in backend.verbs()
    assert not fake.patches
    assert fake.rows[TASK]["dispatch"] == edit.get("dispatch", "Requested")
    assert backend.verbs().count("tab create") == 1
    backend.hooks.clear()
    fake.edit(
        TASK,
        notes=None,
        body=None,
        deleted_at=None,
        due_date=None,
        blocked_by_ids=[],
        dispatch="Requested",
        status="To Do",
        lane="AI",
    )
    resumed, _, _ = dispatcher(tmp_path, fake, backend=backend)
    resumed.reconcile()
    resumed.reconcile()
    assert backend.verbs().count("tab create") == 1
    assert backend.verbs().count("agent start") == 1
    assert backend.verbs().count("agent prompt") == 1
    assert fake.rows[TASK]["dispatch"] == "Started"


@pytest.mark.parametrize(
    "values",
    [
        {"blocked_by_ids": {}},
        {"blocked_by_ids": 0},
        {"blocked_by_ids": False},
        {"due_date": 0},
        {"due_date": False},
        {"due_date": []},
        {"due_date": {}},
    ],
)
def test_falsey_malformed_scheduling_fields_fail_closed(tmp_path, values):
    fake = FakeHub()
    fake.request(TASK, **values)
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    assert backend.calls == [] and fake.patches == []
    assert fake.rows[TASK]["dispatch"] == "Requested"


def test_startup_title_edit_is_used_in_the_delivered_prompt(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="Original task")
    backend = FakeBackend(hooks={"agent wait": lambda: fake.edit(TASK, title="Updated task")})
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert "Updated task" in backend.call("agent prompt")[3]
    assert "Original task" not in backend.call("agent prompt")[3]


def test_uncertain_prompt_is_never_replayed_after_restart(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    backend = FakeBackend(fail={"agent prompt": BackendError("unavailable", "ack lost")})
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert "tab close" not in backend.verbs()
    backend.fail.clear()
    resumed, _, _ = dispatcher(tmp_path, fake, backend=backend)
    resumed.reconcile()
    resumed.reconcile()
    assert backend.verbs().count("agent prompt") == 1
    assert fake.rows[TASK]["dispatch"] == "Requested"


def test_crash_after_start_reuses_blank_agent_without_false_adoption(tmp_path):
    fake = FakeHub()
    fake.request(TASK)

    class InterruptedBackend(FakeBackend):
        interrupt = True

        def __call__(self, *args):
            result = super().__call__(*args)
            if args[:2] == ("agent", "start") and self.interrupt:
                self.interrupt = False
                raise OSError("dispatcher interrupted after agent start")
            return result

    backend = InterruptedBackend()
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    with pytest.raises(OSError):
        d.reconcile()
    resumed, _, _ = dispatcher(tmp_path, fake, backend=backend)
    resumed.reconcile()
    resumed.reconcile()
    assert backend.verbs().count("agent prompt") == 1
    assert backend.verbs().count("tab create") == 1
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_reopened_dependency_during_startup_is_held_and_resumed_once(tmp_path):
    fake = FakeHub([{"id": OTHER, "status": "Completed"}])
    fake.request(TASK, blocked_by_ids=[OTHER])
    backend = FakeBackend(hooks={"agent wait": lambda: fake.edit(OTHER, status="To Do")})
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    d.reconcile()
    assert "agent prompt" not in backend.verbs() and not fake.patches
    backend.hooks.clear()
    fake.edit(OTHER, status="Completed")
    resumed, _, _ = dispatcher(tmp_path, fake, backend=backend)
    resumed.reconcile()
    resumed.reconcile()
    assert backend.verbs().count("agent prompt") == 1
    assert backend.verbs().count("tab create") == 1


@pytest.mark.parametrize(
    "values",
    [
        {"blocked_by_ids": None, "due_date": None},
        {"blocked_by_ids": "", "due_date": ""},
        {"blocked_by_ids": [], "due_date": None},
        {"blocked_by_ids": "[]", "due_date": ""},
    ],
)
def test_documented_empty_scheduling_fields_still_dispatch(tmp_path, values):
    fake = FakeHub()
    fake.request(TASK, **values)
    d, backend, _ = dispatcher(tmp_path, fake)
    d.reconcile()
    assert backend.verbs().count("agent prompt") == 1
    assert fake.rows[TASK]["dispatch"] == "Started"


def test_corrupt_retained_phase_cannot_trigger_work(tmp_path):
    fake = FakeHub()
    fake.request(TASK)
    d, backend, _ = dispatcher(tmp_path, fake)
    path = d.handoffs.path(TASK)
    path.parent.mkdir(parents=True)
    path.write_text("unrecognized")
    with pytest.raises(ValueError, match="retained handoff"):
        d.reconcile()
    assert backend.calls == [] and fake.patches == []


def test_edit_while_checking_dependencies_after_startup_prevents_delivery(tmp_path):
    fake = FakeHub([{"id": OTHER, "status": "Completed"}])
    fake.request(TASK, blocked_by_ids=[OTHER])
    waiting_finished = [False]
    backend = FakeBackend(hooks={"agent wait": lambda: waiting_finished.__setitem__(0, True)})
    d, _, _ = dispatcher(tmp_path, fake, backend=backend)
    original = d.hub.rows

    def rows(table, columns, where):
        result = original(table, columns, where)
        if waiting_finished[0] and where == {"id": OTHER}:
            fake.edit(TASK, notes="PAUSED during dependency read")
        return result

    d.hub.rows = rows
    d.reconcile()
    assert "agent prompt" not in backend.verbs()
    assert fake.rows[TASK]["dispatch"] == "Requested"
    backend.hooks.clear()
    fake.edit(TASK, notes=None)
    resumed, _, _ = dispatcher(tmp_path, fake, backend=backend)
    resumed.reconcile()
    resumed.reconcile()
    assert backend.verbs().count("tab create") == 1
    assert backend.verbs().count("agent prompt") == 1


def test_uncertain_delivery_on_a_closed_task_stays_quiet(tmp_path):
    from structlog.testing import capture_logs

    fake = FakeHub()
    fake.request(TASK, status="Completed")
    d, backend, _ = dispatcher(tmp_path, fake)
    d.handoffs.write(TASK, "delivering")
    with capture_logs() as logs:
        d.handle(fake.rows[TASK])
    assert not [e for e in logs if "reconciliation" in e["event"]]
    assert backend.calls == []


def test_healthcheck_fails_while_a_request_waits_too_long_for_quota(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    fake = FakeHub()
    fake.request(TASK)
    requests = []
    monkeypatch.setattr(
        "agent_dispatch.dispatch.subprocess.check_output",
        lambda argv, **kwargs: "https://monitor.example/check\n",
    )
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **kwargs: (
            requests.append((url, kwargs["content"]))
            or httpx.Response(200, request=httpx.Request("POST", url))
        ),
    )
    now = [datetime(2026, 12, 19, 1, 0, tzinfo=UTC)]
    quota = Quota(claude=None, codex=0.0)
    d = Dispatcher(
        hub_for(fake),
        settings(tmp_path, healthcheck_url_command=["read-url"]),
        FakeBackend(),
        quota,
        clock=lambda: now[0],
    )
    d.reconcile()
    d.report_health()
    now[0] += timedelta(minutes=31)
    d.reconcile()
    d.report_health()
    quota.left = {"claude": 80.0, "codex": 0.0}
    d.reconcile()
    d.report_health()

    assert requests == [
        ("https://monitor.example/check", "No open dispatch failures."),
        (
            "https://monitor.example/check/fail",
            "Open dispatch failures: 0. Waiting over 30 minutes for agent quota: 1"
            " (no agent quota left (claude not measured, codex 0%; minimum 1%)).",
        ),
        ("https://monitor.example/check", "No open dispatch failures."),
    ]
