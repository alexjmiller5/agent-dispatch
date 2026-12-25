import pytest
import os
import json
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from agent_dispatch.config import AgentSpec, Settings
from agent_dispatch.dispatch import Dispatcher, agent_name
from agent_dispatch.hub import Hub
from agent_dispatch.errors import BackendError
from agent_dispatch.rex_runtime import RexCodex
from fakes import SUB, TOKEN, URL, FakeHub

TASK = "11111111111111111111111111111111"
SESSION = "session:00000000-0000-4000-8000-000000000011"
THREAD = "00000000-0000-4000-8000-000000000022"
BLOCK = "block:00000000-0000-4000-8000-000000000033"


class Native:
    def __init__(self):
        self.queue = []
        self.turns = []
        self.started = 0
        self.checkpointed = False
        self.drop_add = False

    def rpc(self, method, params):
        if method == "thread/start":
            self.started += 1
            return {"thread": {"id": THREAD}}
        assert params["threadId"] == THREAD
        if method == "thread/inject_items":
            assert len(params["items"]) == 1
            assert params["items"][0]["role"] == "developer"
            self.checkpointed = True
            return {}
        if method == "thread/read":
            return {"thread": {"id": THREAD, "status": {"type": "idle"}}}
        if method == "thread/queue/add":
            item = {
                "clientUserMessageId": params["clientUserMessageId"],
                "id": "q1",
                "input": params["input"],
            }
            self.queue.append(item)
            if self.drop_add:
                raise TimeoutError
            return {"queuedSubmission": item}
        if method == "thread/queue/list":
            return {"data": self.queue}
        assert method == "thread/turns/list"
        return {"data": self.turns}


@pytest.fixture(autouse=True)
def installed_agents(monkeypatch):
    # Hermetic: the agents and the account router need not be installed on the runner.
    monkeypatch.setattr(
        "agent_dispatch.rex_runtime.shutil.which", lambda name: f"/fixture/bin/{name}"
    )


def setup(tmp_path):
    fake = FakeHub()
    fake.request(TASK, "Codex test")
    settings = Settings(hub_url=URL, subscription_id=SUB, state_dir=tmp_path, cwd=tmp_path)
    hub = Hub(URL, lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(fake)))
    native = Native()
    runtime = RexCodex(tmp_path, Path("/fixture/codex.sock"), Path("/fixture/rex.sock"), SESSION)
    runtime.call_codex = native.rpc
    runtime.title_guidance = lambda worker: ""
    runtime.identity = lambda: ("codex", "rex")

    def mock_rex(*args):
        if args[0] == "run":
            if "--remote" in args:
                assert native.checkpointed
            return {"block_ids": [BLOCK]}
        return {"foreground": {"name": "codex", "user_id": os.geteuid(), "cwd": str(tmp_path)}}

    runtime.run_rex = Mock(side_effect=mock_rex)
    dispatcher = Dispatcher(hub, settings, runtime, lambda: {"codex": 100, "claude": 100})
    return fake, native, runtime, dispatcher


def test_native_acceptance_is_required_to_mark_started(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    native.drop_add = True
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert native.started == 1 and len(native.queue) == 1

    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    native.turns.append(
        {
            "id": "t1",
            "items": [
                {"type": "userMessage", "clientId": native.queue.pop()["clientUserMessageId"]}
            ],
        }
    )
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert native.started == 1 and native.queue == []
    assert sum(call.args[0] == "run" for call in runtime.run_rex.call_args_list) == 1
    launch = next(call.args for call in runtime.run_rex.call_args_list if call.args[0] == "run")
    assert "--keep-open" in launch


def test_missing_capture_session_is_created_lazily_after_an_uncertain_reply(tmp_path):
    sessions = []
    creation = Mock()

    def rex(*args):
        if args == ("ls", "--json"):
            return {"sessions": sessions}
        assert args[:3] == ("api", "call", "session.create")
        request = json.loads(args[3])
        assert request["label"] == "Captures" and request["idempotency_key"]
        creation()
        raise TimeoutError

    with patch.object(RexCodex, "run_rex", side_effect=rex):
        runtime = RexCodex(
            tmp_path,
            Path("/fixture/codex.sock"),
            Path("/fixture/rex.sock"),
            "Captures",
            create_session=True,
        )
        runtime.identity = lambda: ("codex", "rex")
        creation.assert_not_called()
        for _ in range(2):
            try:
                runtime.resolve_session()
            except BackendError as error:
                assert error.code == "not_ready"
            else:
                raise AssertionError("ambiguous session creation must stay pending")
        creation.assert_called_once()
        sessions.append({"label": "Captures", "session_id": SESSION})
        assert runtime.resolve_session() == SESSION
        creation.assert_called_once()


def test_duplicate_capture_names_do_not_create_or_launch_anything(tmp_path):
    with patch.object(RexCodex, "run_rex") as rex:
        rex.return_value = {
            "sessions": [
                {"label": "Captures", "session_id": SESSION},
                {"label": "Captures", "session_id": "session:00000000-0000-4000-8000-000000000099"},
            ]
        }
        runtime = RexCodex(
            tmp_path,
            Path("/fixture/codex.sock"),
            Path("/fixture/rex.sock"),
            "Captures",
            create_session=True,
        )
        runtime.identity = lambda: ("codex", "rex")
        try:
            runtime.resolve_session()
        except BackendError as error:
            assert error.code == "not_ready"
        else:
            raise AssertionError("ambiguous label must stay pending")
        rex.assert_called_once_with("ls", "--json")


def test_new_capture_route_keeps_the_existing_worker_session(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handle(fake.rows[TASK])
    runtime.session = "Captures"
    runtime.create_session = True
    assert runtime.get(agent_name(TASK), TASK)["session"] == SESSION


def test_reconciles_acceptance_after_worker_completes_task(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handle(fake.rows[TASK])
    queued = native.queue.pop()
    assert BLOCK in queued["input"][0]["text"]
    native.turns.append(
        {"id": "t1", "items": [{"type": "userMessage", "clientId": queued["clientUserMessageId"]}]}
    )
    fake.rows[TASK]["status"] = "Completed"
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert fake.rows[TASK]["status"] == "Completed"
    assert native.started == 1 and native.queue == []


def test_unknown_worker_creation_remains_held_across_retries(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    runtime.run_rex.side_effect = TimeoutError
    for _ in range(2):
        dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert native.started == 1
    assert sum(call.args[0] == "run" for call in runtime.run_rex.call_args_list) == 1
    assert native.queue == []


def test_unsupported_agent_does_not_create_worker(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.choose = lambda _: (AgentSpec(kind="claude"), "fixture")
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert native.started == 0 and native.queue == []
    runtime.run_rex.assert_not_called()


def test_backend_change_holds_existing_worker(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handle(fake.rows[TASK])
    assert native.started == 1 and len(native.queue) == 1
    client_id = native.queue.pop()["clientUserMessageId"]
    native.turns.append({"id": "t1", "items": [{"type": "userMessage", "clientId": client_id}]})
    runtime.identity = lambda: ("changed", "rex")
    assert runtime.delivery_accepted(agent_name(TASK), TASK) is False
    assert native.started == 1 and native.queue == []


def test_rex_does_not_relaunch_a_blank_receipt_from_another_backend(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handoffs.write(TASK, "blank")
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert native.started == 0
    runtime.run_rex.assert_not_called()


def test_rex_holds_when_the_saved_pane_is_running_a_shell(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    runtime.run_rex.side_effect = lambda *args: (
        {"block_ids": [BLOCK]}
        if args[0] == "run"
        else {"foreground": {"name": "zsh", "user_id": os.geteuid(), "cwd": str(tmp_path)}}
    )
    for _ in range(2):
        dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    assert native.started == 1 and native.queue == []


def test_reconciles_a_created_rex_block_after_losing_creation_reply(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    real_rex = runtime.run_rex.side_effect
    labels = []

    def rex(*args):
        if args[0] == "run":
            labels.append(args[args.index("--label") + 1])
            raise TimeoutError
        if args[:2] == ("block", "ls"):
            return {"blocks": [{"label": labels[0], "block_id": BLOCK}]}
        return real_rex(*args)

    runtime.run_rex.side_effect = rex
    dispatcher.handle(fake.rows[TASK])
    assert native.started == 1 and not native.queue
    dispatcher.handle(fake.rows[TASK])
    assert len(labels) == 1
    assert native.started == 1 and len(native.queue) == 1
    assert fake.rows[TASK]["dispatch"] == "Requested"


def test_claude_dispatch_uses_one_native_bootstrap_and_waits_for_native_receipt(tmp_path):
    from unittest.mock import patch

    fake, native, runtime, dispatcher = setup(tmp_path)
    runtime.claude_home = tmp_path / "claude"
    runtime.claude_enabled = True
    runtime.prompt_file = tmp_path / "prompt.md"
    runtime.prompt_file.write_text("Work {task_id}.")
    dispatcher.choose = lambda _: (AgentSpec(kind="claude"), "fixture")

    with patch.object(runtime, "claude_authenticated", return_value=True):
        dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    worker = runtime.get(agent_name(TASK), TASK)
    launch = next(call.args for call in runtime.run_rex.call_args_list if call.args[0] == "run")
    assert launch[launch.index("--session-id") + 1] == worker["thread"]
    # Claude starts through the account router, which picks a login with usage.
    router = launch.index("--") + 1
    assert launch[router].endswith("agent-account") and launch[router + 1 : router + 3] == (
        "run",
        "claude",
    )
    # The template body stays out of argv; only the title rides along, on its own line.
    assert "Work " not in launch[-1]
    assert TASK in launch[-1] and str(runtime.prompt_file) in launch[-1]
    assert "\n\nCodex test\n\n" in launch[-1]

    folder = runtime.claude_home / "projects" / "fixture"
    folder.mkdir(parents=True)
    path = folder / f"{worker['thread']}.jsonl"
    import json

    path.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": worker["thread"],
                "message": {"content": "different prompt"},
            }
        )
        + "\n"
    )
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Requested"
    path.write_text(
        json.dumps(
            {"type": "user", "sessionId": worker["thread"], "message": {"content": launch[-1]}}
        )
        + "\n"
    )
    runtime.identity = lambda: ("rebuilt", "rex")  # a rebuild must not hide the transcript
    dispatcher.handle(fake.rows[TASK])
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert native.started == 0
    assert len([call for call in runtime.run_rex.call_args_list if call.args[0] == "run"]) == 1
    assert not (tmp_path / "rex-prompts").exists()


def test_disk_followup_reuses_live_thread_or_replaces_closed_one(tmp_path):
    for live in (True, False):
        root = tmp_path / str(live)
        root.mkdir()
        fake, native, runtime, dispatcher = setup(root)
        dispatcher.handle(fake.rows[TASK])
        native.queue.clear()
        fake.edit(TASK, status="Completed", dispatch="Started")
        second = "2" * 32
        fake.request(second, "Free disk space")
        state = root / "triggers"
        state.mkdir()
        (state / "disk.json").write_text(
            json.dumps(
                dict(task=second, previous_task=TASK, level_bytes=30, reading=dict(free_bytes=28))
            )
        )
        original = runtime.run_rex.side_effect
        runtime.run_rex.side_effect = lambda *args: (
            ({"foreground": None} if not live and native.started == 1 else original(*args))
            if args[0] == "api"
            else original(*args)
        )
        dispatcher.handle(fake.rows[second])
        dispatcher.handle(fake.rows[second])
        assert native.started == (1 if live else 2)
        assert len(native.queue) == 1
        assert fake.rows[second]["dispatch"] == "Requested"
        assert "28 bytes" in native.queue[0]["input"][0]["text"]
        assert runtime.get(agent_name(second))["task"] == second
        assert runtime.get(agent_name(TASK))["task"] == TASK
        native.turns.append(
            {
                "id": "t2",
                "items": [
                    {"type": "userMessage", "clientId": native.queue.pop()["clientUserMessageId"]}
                ],
            }
        )
        dispatcher.handle(fake.rows[second])
        assert fake.rows[second]["dispatch"] == "Started" and not native.queue


def test_codex_dispatch_points_at_the_prompt_file_with_the_title_first(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    runtime.prompt_file = tmp_path / "prompt.md"
    runtime.prompt_file.write_text("Work {task_id}.")
    dispatcher.handle(fake.rows[TASK])
    prompt = native.queue[0]["input"][0]["text"]
    # Same short bootstrap Claude gets: title on its own line, row id, template path.
    assert prompt.startswith("Agent Dispatch sent you one task:\n\nCodex test\n\n")
    assert TASK in prompt and str(runtime.prompt_file) in prompt
    assert "Work " not in prompt
    assert BLOCK in prompt


def test_bootstrap_keeps_text_appended_after_the_template(tmp_path):
    _, _, runtime, _ = setup(tmp_path)
    runtime.prompt_file = tmp_path / "prompt.md"
    runtime.prompt_file.write_text("Work {task_id}.")
    text = runtime.bootstrap({"task": TASK}, "Work x.\nDisk low.", "T", "\nDisk low.")
    assert text.endswith("that row.\n\nDisk low.") and "Work x" not in text
    runtime.prompt_file = None
    assert runtime.bootstrap({"task": TASK}, "Work x.\nDisk low.\n", "T", "\nDisk low.") == (
        "Work x.\nDisk low."
    )


def test_remote_codex_requests_title_only_for_unnamed_window(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    del runtime.title_guidance
    with patch("subprocess.check_output", return_value="unnamed\n") as title:
        dispatcher.handle(fake.rows[TASK])
    assert title.call_args.args[0] == [
        "rex-tab-title",
        "--block",
        BLOCK,
        "--report-unnamed",
        "codex",
        THREAD,
    ]
    prompt = native.queue[0]["input"][0]["text"]
    assert f"rex-tab-title --block {BLOCK} task 'Short Title' --resume-id {THREAD}" in prompt
    assert "two Title Case words" in prompt
    assert "24 characters" in prompt


def test_custom_title_or_missing_helper_keeps_dispatch_working(tmp_path):
    for index, result in enumerate(["", FileNotFoundError()]):
        fake, native, runtime, dispatcher = setup(tmp_path / str(index))
        del runtime.title_guidance
        with patch("subprocess.check_output", side_effect=[result]):
            dispatcher.handle(fake.rows[TASK])
        prompt = native.queue[0]["input"][0]["text"]
        assert BLOCK in prompt and "rex-tab-title" not in prompt


def test_disk_reuses_older_moved_worker_after_recovery(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handle(fake.rows[TASK])
    native.queue.clear()
    second = "2" * 32
    fake.request(second, "Free disk space")
    state = tmp_path / "triggers"
    state.mkdir()
    (state / "disk.json").write_text(
        json.dumps(
            dict(task=second, workers=["3" * 32, TASK], level_bytes=30, reading=dict(free_bytes=28))
        )
    )
    original = runtime.run_rex.side_effect

    def rex(*args):
        if args[0] == "api" and args[3] != BLOCK:
            return {"foreground": None}
        return original(*args)

    runtime.run_rex.side_effect = rex
    dispatcher.handle(fake.rows[second])
    assert native.started == 1
    assert runtime.get(agent_name(second))["block"] == BLOCK
    assert "watch" in native.queue[0]["input"][0]["text"]


def test_receipts_are_pruned_only_once_their_task_is_closed(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    dispatcher.handle(fake.rows[TASK])
    worker = runtime.worker_path(agent_name(TASK))
    receipt = dispatcher.handoffs.path(TASK)
    assert worker.exists() and receipt.exists()

    dispatcher.prune_receipts()
    assert worker.exists() and receipt.exists()

    fake.edit(TASK, status="Completed")
    dispatcher.prune_receipts()
    assert not worker.exists() and not receipt.exists()


def test_automatic_delivery_settles_after_the_agent_starts_the_task(tmp_path):
    from datetime import datetime

    from test_due_dispatch import Calendar

    fake, native, runtime, _ = setup(tmp_path)
    fake.rows[TASK].update(dispatch=None, due_date="2026-12-01")
    settings = Settings(
        hub_url=URL,
        subscription_id=SUB,
        state_dir=tmp_path,
        cwd=tmp_path,
        due_tasks_enabled=True,
        due_tasks_since="2026-12-01",
    )
    now = datetime.fromisoformat("2026-12-01T12:00:00+00:00")
    hub = Hub(URL, lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(fake)))
    dispatcher = Dispatcher(
        hub,
        settings,
        runtime,
        lambda: {"codex": 100, "claude": 100},
        clock=lambda: now,
        calendar=Calendar(),
    )
    dispatcher.reconcile()
    assert dispatcher.handoffs.read(TASK) == "delivering"
    queued = native.queue.pop()
    native.turns.append(
        {"id": "t1", "items": [{"type": "userMessage", "clientId": queued["clientUserMessageId"]}]}
    )
    # The agent's first write takes the row out of the due-task scan.
    fake.edit(TASK, status="In Progress", agent_sessions="cd ~ && codex resume x")
    dispatcher.reconcile()
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert dispatcher.handoffs.record(TASK)["settled"] is True
    assert native.started == 1 and native.queue == []


def test_claude_sign_in_lapse_after_receipt_relaunches_once(tmp_path):
    fake, native, runtime, dispatcher = setup(tmp_path)
    runtime.claude_home = tmp_path / "claude"
    runtime.claude_enabled = True
    dispatcher.choose = lambda _: (AgentSpec(kind="claude"), "fixture")

    # Signed in for the pre-check, signed out by the time the prompt runs.
    def lapsed(_):
        return dispatcher.handoffs.read(TASK) != "delivering"

    with patch.object(runtime, "claude_authenticated", side_effect=lapsed):
        dispatcher.handle(fake.rows[TASK])
    assert dispatcher.handoffs.read(TASK) == "delivering"
    assert not any(call.args[0] == "run" for call in runtime.run_rex.call_args_list)
    with patch.object(runtime, "claude_authenticated", return_value=True):
        dispatcher.handle(fake.rows[TASK])
        dispatcher.handle(fake.rows[TASK])
    assert sum(call.args[0] == "run" for call in runtime.run_rex.call_args_list) == 1
    assert runtime.get(agent_name(TASK), TASK)["launched"] is True
