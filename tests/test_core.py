import pytest

from agent_dispatch.core import Core
from agent_dispatch.config import AgentSpec
from agent_dispatch.herdr import HerdrError
from fakes import FakeHub
from test_dispatch import TASK, hub_for, settings
from agent_dispatch.dispatch import Dispatcher, agent_name


class FakeCore(Core):
    def __init__(self):
        self.calls = []
        self.terminals = {}
        self.ready_status = "idle"
        self.started = True
        self.send_error = False

    def rpc(self, method, **params):
        self.calls.append((method, params))
        name = params.get("terminal", params.get("name"))
        if method == "doc.get":
            return {"value": {"spaces": [{"id": "space-id"}]}}
        if method == "terminal.get":
            if name not in self.terminals:
                raise HerdrError("not_found", name)
            return self.terminals[name]
        if method == "terminal.run":
            record = {"address": "t9", "state": "live", "labels": params["labels"]}
            self.terminals[name] = record
            return record
        if method == "terminal.wait":
            return {"status": self.ready_status, "reason": "status"}
        if method == "terminal.send":
            if self.send_error:
                raise HerdrError("unavailable", "ack lost")
            return {"started": self.started, "turn": 0}
        return {}


def setup(tmp_path):
    fake = FakeHub()
    fake.request(TASK, title="codex check dispatch")
    core = FakeCore()
    d = Dispatcher(hub_for(fake), settings(tmp_path, herdr_workspace="space-id"), core, lambda: {})
    return fake, core, d


def test_native_dispatch_starts_once_and_preserves_prompt_receipt(tmp_path):
    fake, core, d = setup(tmp_path)
    d.reconcile()
    run = next(p for m, p in core.calls if m == "terminal.run")
    assert run["argv"] == ["codex", "--no-daemon", "-c", "model_reasoning_effort=medium"]
    assert run["name"] == agent_name(TASK)
    assert run["cwd"] == str(tmp_path)
    assert run["no_parent"] and run["no_notify"]
    assert run["labels"]["herdr.space"] == "space-id"
    assert run["labels"]["dispatch.task"] == TASK
    send = next(p for m, p in core.calls if m == "terminal.send")
    assert TASK in send["text"] and send["if"] == "idle"
    assert fake.rows[TASK]["dispatch"] == "Started"
    fake.edit(TASK, dispatch="Requested")
    Dispatcher(d.hub, d.settings, core, lambda: {}).reconcile()
    assert sum(m == "terminal.run" for m, _ in core.calls) == 1
    assert sum(m == "terminal.send" for m, _ in core.calls) == 1


@pytest.mark.parametrize("status", [None, "blocked", "error", "working", "done"])
def test_native_never_sends_without_idle_readiness(tmp_path, status):
    fake, core, d = setup(tmp_path)
    core.ready_status = status
    d.reconcile()
    assert not any(m == "terminal.send" for m, _ in core.calls)
    assert fake.rows[TASK]["dispatch"] == "Failed"
    # Keep the terminal visible so a person can resolve auth/trust dialogs.
    assert not any(m == "terminal.kill" for m, _ in core.calls)


@pytest.mark.parametrize("outcome", ["lost_ack", "not_started"])
def test_native_uncertain_send_is_never_replayed(tmp_path, outcome):
    fake, core, d = setup(tmp_path)
    core.send_error = outcome == "lost_ack"
    core.started = False
    d.reconcile()
    assert d.handoffs.read(TASK) == "delivering"
    assert fake.rows[TASK]["dispatch"] == "Requested"
    Dispatcher(d.hub, d.settings, core, lambda: {}).reconcile()
    assert sum(m == "terminal.send" for m, _ in core.calls) == 1


@pytest.mark.parametrize(
    "record",
    [
        {"address": "t9", "state": "finished", "labels": {"dispatch.task": TASK}},
        {"address": "t9", "state": "live", "labels": {"dispatch.task": "different-task"}},
    ],
)
def test_native_refuses_unsafe_adoption(tmp_path, record):
    fake, core, d = setup(tmp_path)
    core.terminals[agent_name(TASK)] = record
    d.reconcile()
    assert fake.rows[TASK]["dispatch"] == "Failed"
    assert not any(m in ("terminal.send", "terminal.run") for m, _ in core.calls)


def test_native_launch_requires_explicit_space():
    with pytest.raises(HerdrError, match="space"):
        FakeCore().start("task-example", AgentSpec(kind="claude"), "/tmp", "Test Task", None, TASK)


def test_native_blank_terminal_is_adopted_after_restart(tmp_path):
    fake, core, d = setup(tmp_path)
    core.terminals[agent_name(TASK)] = {
        "address": "t9",
        "state": "live",
        "labels": {"dispatch.task": TASK},
    }
    d.handoffs.write(TASK, "blank")
    d.reconcile()
    assert fake.rows[TASK]["dispatch"] == "Started"
    assert not any(m == "terminal.run" for m, _ in core.calls)
    assert sum(m == "terminal.send" for m, _ in core.calls) == 1


@pytest.mark.parametrize(
    "reply,code",
    [
        ({"error": {"message": "missing", "data": {"kind": "not_found"}}}, "not_found"),
        ({"error": {"message": "blocked", "data": {"kind": "blocked"}}}, "blocked"),
        ({}, "unavailable"),
    ],
)
def test_core_rpc_preserves_error_kinds(monkeypatch, reply, code):
    import json
    from types import SimpleNamespace

    monkeypatch.setattr(
        "agent_dispatch.core.subprocess.run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=json.dumps(reply)),
    )
    with pytest.raises(HerdrError) as caught:
        Core().rpc("terminal.get", terminal="task-example")
    assert caught.value.code == code


def test_core_rpc_uses_structured_argv_and_input(monkeypatch):
    import json
    from types import SimpleNamespace

    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"result":{"ok":true}}')

    monkeypatch.setattr("agent_dispatch.core.subprocess.run", run)
    assert Core("native-core").rpc("terminal.send", text="literal $() `x`\nnext") == {"ok": True}
    argv, kwargs = calls[0]
    assert argv == ["native-core", "connect"]
    assert json.loads(kwargs["input"])["params"]["text"] == "literal $() `x`\nnext"
    assert kwargs["timeout"] == 75


def test_native_missing_space_fails_before_launch():
    core = FakeCore()
    with pytest.raises(HerdrError, match="space"):
        core.start("task-example", AgentSpec(kind="claude"), "/tmp", "Test Task", "missing", TASK)
    assert not any(m == "terminal.run" for m, _ in core.calls)
