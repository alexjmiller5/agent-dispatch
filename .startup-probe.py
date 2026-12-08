import json
import os
import uuid

from agent_dispatch.config import AgentSpec
from agent_dispatch.core import Core

core = Core()
task = uuid.uuid4().hex
terminal = core.start(
    "capture-probe-" + task[:10],
    AgentSpec(kind="codex"),
    os.path.expanduser("~"),
    "Dispatch Startup Probe",
    os.environ["AGENT_DISPATCH_HERDR_WORKSPACE"],
    task,
)
try:
    ready = core.rpc("terminal.wait", terminal=terminal, timeout=20)
    print(json.dumps({key: ready.get(key) for key in ("reason", "status", "turn")}))
    if ready.get("status") != "idle" or ready.get("reason") != "status":
        raise SystemExit("The installed dispatcher spawned Codex, but the test did not reach idle")
finally:
    record = core.rpc("terminal.get", terminal=terminal)
    if record.get("labels", {}).get("dispatch.task") != task:
        raise SystemExit("Unexpected terminal ownership")
    if record["state"] == "live":
        core.rpc("terminal.kill", terminal=terminal)
    core.rpc("terminal.rm", terminal=terminal)
    print("Removed the startup test terminal")
