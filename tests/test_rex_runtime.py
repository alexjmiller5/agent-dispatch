import os
from pathlib import Path
from unittest.mock import Mock

import httpx

from agent_dispatch.config import AgentSpec, Settings
from agent_dispatch.dispatch import Dispatcher, agent_name
from agent_dispatch.hub import Hub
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
        self.drop_add = False

    def rpc(self, method, params):
        if method == "thread/start":
            self.started += 1
            return {"thread": {"id": THREAD}}
        assert params["threadId"] == THREAD
        if method == "thread/read":
            return {"thread": {"id": THREAD, "status": {"type": "idle"}}}
        if method == "thread/queue/add":
            item = {"clientUserMessageId": params["clientUserMessageId"], "id": "q1"}
            self.queue.append(item)
            if self.drop_add:
                raise TimeoutError
            return {"queuedSubmission": item}
        if method == "thread/queue/list":
            return {"data": self.queue}
        assert method == "thread/turns/list"
        return {"data": self.turns}


def setup(tmp_path):
    fake = FakeHub()
    fake.request(TASK, "Codex test")
    settings = Settings(hub_url=URL, subscription_id=SUB, state_dir=tmp_path, cwd=tmp_path)
    hub = Hub(URL, lambda: TOKEN, httpx.Client(transport=httpx.MockTransport(fake)))
    native = Native()
    runtime = RexCodex(tmp_path, Path("/fixture/codex.sock"), Path("/fixture/rex.sock"), SESSION)
    runtime.call_codex = native.rpc
    runtime.identity = lambda: ("codex", "rex")
    runtime.run_rex = Mock(
        side_effect=lambda *args: (
            {"block_ids": [BLOCK]}
            if args[0] == "run"
            else {"foreground": {"name": "codex", "user_id": os.geteuid(), "cwd": str(tmp_path)}}
        )
    )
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
