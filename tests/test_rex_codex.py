from unittest.mock import Mock

import pytest

from agent_dispatch.handoffs import Handoffs
from agent_dispatch.rex_codex import submit

THREAD = "00000000-0000-4000-8000-000000000011"
OTHER = "00000000-0000-4000-8000-000000000022"


class Codex:
    def __init__(self):
        self.read_id = THREAD
        self.active = "idle"
        self.queued = []
        self.turns = []
        self.lose_reply = False
        self.rpc = Mock(side_effect=self.respond)

    def respond(self, method, params):
        assert params["threadId"] == THREAD
        if method == "thread/read":
            return {"thread": {"id": self.read_id, "status": {"type": self.active}}}
        if method == "thread/queue/list":
            return {"data": self.queued}
        if method == "thread/turns/list":
            return {"data": self.turns}
        assert method == "thread/queue/add"
        entry = {"clientUserMessageId": params["clientUserMessageId"], "id": "queued"}
        self.queued.append(entry)
        if self.lose_reply:
            raise TimeoutError
        return {"queuedSubmission": entry}

    def started(self, client_id):
        self.queued.clear()
        self.turns.append(
            {"id": "turn-1", "items": [{"type": "userMessage", "clientId": client_id}]}
        )

    def submissions(self):
        return [call for call in self.rpc.call_args_list if call.args[0] == "thread/queue/add"]


@pytest.mark.parametrize("state", ["idle", "active"])
def test_only_matching_agent_turn_acknowledges(tmp_path, state):
    receipts = Handoffs(tmp_path)
    codex = Codex()
    codex.active = state
    assert submit(codex.rpc, receipts, "request", THREAD, "prompt")["status"] == "queued"
    client_id = codex.queued[0]["clientUserMessageId"]
    codex.started("different")
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD)["status"] == "uncertain"
    codex.started(client_id)
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD) == {
        "status": "accepted",
        "turn_id": "turn-1",
    }
    assert len(codex.submissions()) == 1


def test_lost_queue_reply_is_reconciled_without_resend(tmp_path):
    codex = Codex()
    codex.lose_reply = True
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD, "prompt") == {
        "status": "uncertain"
    }
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD, "prompt") == {
        "status": "queued"
    }
    assert len(codex.submissions()) == 1


def test_rejects_mismatched_or_unloaded_thread(tmp_path):
    codex = Codex()
    codex.read_id = OTHER
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD, "prompt")["status"] == "held"
    codex.read_id = THREAD
    codex.active = "notLoaded"
    assert submit(codex.rpc, Handoffs(tmp_path), "request", THREAD, "prompt")["status"] == "held"
    assert codex.submissions() == []


def test_no_submit_without_prompt_or_while_locked(tmp_path):
    codex = Codex()
    receipts = Handoffs(tmp_path)
    assert submit(codex.rpc, receipts, "request", THREAD)["status"] == "held"
    with receipts.lock("rex-codex:request"):
        assert submit(codex.rpc, receipts, "request", THREAD, "prompt")["status"] == "held"
    assert codex.submissions() == []


def test_receipt_write_failure_precedes_any_enqueue(tmp_path):
    codex = Codex()
    receipts = Handoffs(tmp_path)
    receipts.write = Mock(side_effect=OSError("disk write failed"))
    with pytest.raises(OSError):
        submit(codex.rpc, receipts, "request", THREAD, "prompt")
    assert codex.submissions() == []
