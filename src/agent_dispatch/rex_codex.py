"""Opt-in Codex dispatch for a Rex pane attached to a dedicated app-server."""

import argparse
from contextlib import contextmanager
import json
import os
import stat
import sys
import time
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

from .handoffs import Handoffs


class ProtocolError(Exception):
    """The native app-server could not confirm the operation."""


def submit(rpc, receipts: Handoffs, request: str, thread: str, prompt: str | None = None) -> dict:
    receipt_key = f"rex-codex:{request}"
    client_id = str(uuid5(NAMESPACE_URL, f"agent-dispatch:rex-codex:{thread}:{request}"))
    with receipts.lock(receipt_key) as acquired:
        if not acquired:
            return {"status": "held"}
        phase = receipts.read(receipt_key)
        target = rpc("thread/read", {"threadId": thread})["thread"]
        if target["id"] != thread or target["status"]["type"] not in ("idle", "active"):
            return {"status": "uncertain" if phase else "held"}
        if phase:
            return reconcile(rpc, receipts, receipt_key, thread, client_id)
        if not prompt or not prompt.strip():
            return {"status": "held"}
        receipts.write(receipt_key, "delivering")
        try:
            result = rpc(
                "thread/queue/add",
                {
                    "threadId": thread,
                    "clientUserMessageId": client_id,
                    "input": [{"type": "text", "text": prompt}],
                },
            )
            if result["queuedSubmission"]["clientUserMessageId"] == client_id:
                return {"status": "queued"}
        except (ProtocolError, TimeoutError, OSError, KeyError, TypeError):
            pass
        return {"status": "uncertain"}


def reconcile(rpc, receipts: Handoffs, receipt_key: str, thread: str, client_id: str) -> dict:
    # Read queue first. A message that leaves it while we reconcile may already
    # be visible in the turn list. An absent ID is never proof of non-delivery.
    pending = rpc("thread/queue/list", {"threadId": thread, "limit": 100})
    history = rpc("thread/turns/list", {"threadId": thread, "limit": 25, "itemsView": "full"})
    for turn in history["data"]:
        if any(
            item["type"] == "userMessage" and item.get("clientId") == client_id
            for item in turn["items"]
        ):
            if receipts.read(receipt_key) != "delivered":
                receipts.write(receipt_key, "delivered")
            return {"status": "accepted", "turn_id": turn["id"]}
    if any(item["clientUserMessageId"] == client_id for item in pending["data"]):
        return {"status": "queued"}
    return {"status": "uncertain"}


def app_server_rpc(connection):
    def rpc(method, params):
        request_id = str(uuid4())
        deadline = time.monotonic() + 10
        connection.send(json.dumps({"method": method, "id": request_id, "params": params}))
        while time.monotonic() < deadline:
            reply = json.loads(connection.recv(timeout=max(0, deadline - time.monotonic())))
            if "method" not in reply and reply.get("id") == request_id:
                if "error" in reply or "result" not in reply:
                    raise ProtocolError()
                return reply["result"]
        raise TimeoutError()

    return rpc


def socket_identity(path: Path) -> str:
    endpoint = path.stat()
    if not path.is_absolute() or not stat.S_ISSOCK(endpoint.st_mode):
        raise ValueError("expected an absolute Unix socket")
    if endpoint.st_uid != os.geteuid():
        raise ValueError("socket must belong to the current user")
    return f"{endpoint.st_dev}:{endpoint.st_ino}"


@contextmanager
def codex_rpc(socket: Path):
    socket_identity(socket)
    with unix_connect(str(socket), uri="ws://localhost/", open_timeout=10) as connection:
        rpc = app_server_rpc(connection)
        rpc(
            "initialize",
            {
                "clientInfo": {"name": "agent-dispatch", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        connection.send('{"method":"initialized"}')
        yield rpc


def cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--socket", type=Path, required=True, help="dedicated Codex app-server socket"
    )
    parser.add_argument("--thread", required=True, help="exact native Codex UUID")
    parser.add_argument("--request", required=True, help="stable unique delivery identifier")
    parser.add_argument("--state-dir", type=Path, required=True, help="retain receipts here")
    parser.add_argument("--submit", action="store_true", help="read a new prompt from stdin")
    args = parser.parse_args(argv)
    try:
        thread = str(UUID(args.thread))
        socket_identity(args.socket)
    except (OSError, ValueError):
        parser.error("invalid thread UUID or unavailable app-server socket")
    prompt = sys.stdin.read() if args.submit else None
    try:
        with codex_rpc(args.socket) as rpc:
            result = submit(rpc, Handoffs(args.state_dir), args.request, thread, prompt)
    except (
        WebSocketException,
        ProtocolError,
        TimeoutError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ):
        result = {"status": "uncertain"}
    print(json.dumps(result))
    return {"queued": 0, "accepted": 0, "held": 3, "uncertain": 4}[result["status"]]
