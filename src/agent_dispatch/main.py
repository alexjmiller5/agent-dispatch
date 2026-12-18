"""agent-dispatch: an outbound long-polling consumer, run by launchd.

agent-dispatch watch    reconcile, then long-poll the subscription forever
agent-dispatch once     one reconciliation pass over Requested tasks, no polling
agent-dispatch due-preview  list eligible automatic tasks without launching or patching
agent-dispatch retry-failed [--apply]  preview or requeue failed handoffs that never sent a prompt
agent-dispatch prompt   print the prompt template in effect (copy it to edit)
agent-dispatch trigger {preview,status,run} NAME   inspect or evaluate a persistent rule
"""

import json
import sys
import time

import structlog

from .config import CredentialError, Settings, resolve_token
from .triggers import trigger_cli
from .dispatch import DEFAULT_PROMPT, Dispatcher, quota_axi
from .hub import Hub, HubError
from .rex_runtime import RexCodex

log = structlog.get_logger()


def watch(
    hub: Hub, settings: Settings, dispatcher: Dispatcher, *, sleep=time.sleep, iterations=None
):
    dirty, backoff, next_reconcile = True, 1.0, 0.0
    next_healthcheck = next_prune = 0.0
    while iterations is None or iterations > 0:
        iterations = None if iterations is None else iterations - 1
        try:
            if dirty or time.monotonic() >= next_reconcile:
                dispatcher.reconcile()
                next_reconcile = time.monotonic() + 30
                dirty = False
                if time.monotonic() >= next_healthcheck:
                    dispatcher.report_health()
                    next_healthcheck = time.monotonic() + 60
                if time.monotonic() >= next_prune:
                    dispatcher.prune_receipts()
                    next_prune = time.monotonic() + 3600
            batch = hub.poll(settings.subscription_id, settings.hold_seconds)
            if batch["events"]:
                # Events are wake-ups; the rows decide. ACK only after the pass.
                dispatcher.handle_ids(
                    e["source"]["row_id"] for e in batch["events"] if e["source"].get("row_id")
                )
                hub.ack(settings.subscription_id, batch["delivery_id"])
            # A quiet long poll is also the clock/dependency wake for held requests.
            if not batch["events"]:
                dirty = True
            backoff = 1.0
        except (HubError, CredentialError) as error:
            dirty = True
            credential = isinstance(error, CredentialError) or error.credential
            delay = min(3600, 3600 if credential else error.retry_after or backoff)
            backoff = min(60.0, backoff * 2)
            log.warning("hub", error=str(error), retry_in=delay)
            sleep(delay)
        except Exception as error:  # noqa: BLE001 - the daemon outlives one bad pass
            dirty = True
            log.error("pass failed", error=f"{type(error).__name__}: {error}")
            sleep(30)


def cli(argv: list[str] | None = None) -> int:
    previous = structlog.get_config()
    try:
        return _cli(argv)
    finally:
        structlog.configure(**previous)


def _cli(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    command = args[0] if args else "--help"
    if command == "trigger":
        return trigger_cli(args[1:])
    if command not in ("watch", "once", "prompt", "due-preview", "retry-failed"):
        print(__doc__.strip(), file=sys.stderr)
        return 0 if command in ("-h", "--help") else 2
    if command == "retry-failed" and args[1:] not in ([], ["--apply"]):
        print("Usage: agent-dispatch retry-failed [--apply]", file=sys.stderr)
        return 0 if args[1:] in (["-h"], ["--help"]) else 2
    structlog.configure(
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            structlog.processors.JSONRenderer(),
        ],
    )
    settings = Settings(due_tasks_enabled=True) if command == "due-preview" else Settings()
    if command == "prompt":
        path = settings.prompt_file
        print(path.read_text() if path.exists() else DEFAULT_PROMPT, end="")
        return 0
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    hub = Hub(settings.hub_url, lambda: resolve_token(settings))
    backend = None  # previews and requeues never launch an agent
    if command in ("watch", "once"):
        if not all((settings.rex_socket, settings.rex_codex_socket, settings.rex_session)):
            print(
                "Rex requires REX_SOCKET, REX_CODEX_SOCKET and REX_SESSION settings",
                file=sys.stderr,
            )
            return 2
        backend = RexCodex(
            settings.state_dir,
            settings.rex_codex_socket,
            settings.rex_socket,
            settings.rex_session,
            claude_enabled=settings.runtime == "rex",
            create_session=settings.rex_create_session,
            prompt_file=settings.prompt_file,
        )
    dispatcher = Dispatcher(hub, settings, backend, quota_axi(settings))
    if command == "due-preview":
        try:
            candidates = dispatcher.due_candidates()
        except HubError as error:
            print(f"due preview unavailable: {error}", file=sys.stderr)
            return 1
        print(json.dumps([{k: row[k] for k in ("id", "title", "due_date")} for row in candidates]))
    elif command == "retry-failed":
        apply = args[1:] == ["--apply"]
        try:
            tasks = dispatcher.retry_failed(apply=apply)
        except (HubError, CredentialError) as error:
            print(f"retry failed: {error}", file=sys.stderr)
            return 1
        print(json.dumps({"mode": "requeued" if apply else "preview", "tasks": tasks}))
    elif command == "once":
        dispatcher.reconcile()
    else:
        log.info("watching", hub=settings.hub_url, subscription=settings.subscription_id)
        watch(hub, settings, dispatcher)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
