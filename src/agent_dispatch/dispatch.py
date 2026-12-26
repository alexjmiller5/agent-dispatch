"""One task in, one agent session out.

A tasks row with dispatch = Requested gets a new Rex tab, an agent started
bare, then the filled prompt; the row moves to Started. Anything that stops
that moves it to Failed with the reason appended to notes. Rows are the truth:
every decision re-reads the row, so redelivered events and restarts are safe.
"""

import json
import re
import subprocess
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import structlog

from . import accounts
from .accounts import parse_quota  # noqa: F401 - re-exported for callers
from .config import AgentSpec, Settings
from .errors import BackendError
from .handoffs import Handoffs
from .hub import Hub, HubError, RevisionConflict
from .rex_runtime import RexCodex
from .schedule import LocationCalendar

log = structlog.get_logger()

TABLE = "tasks"
COLUMNS = [
    "id",
    "title",
    "lane",
    "status",
    "dispatch",
    "due_date",
    "blocked_by_ids",
    "agent_sessions",
    "notes",
    "body",
    "deleted_at",
    "updated_at",
    "hub_at",
]
KINDS = ("claude", "codex")

DEFAULT_PROMPT = """\
Agent Dispatch sent you one task to work: soma `tasks` row {task_id} - "{title}".

1. Load the `soma` skill and read the task row in full first (title, notes, links, body, agent_sessions, project_ids, blocked_by_ids). Its notes are the user's instructions.
2. This row is your session's task: follow soma-map's agent session-task workflow. Start it with one write - status In Progress and APPEND your resume line to agent_sessions. Close it when the work is done and verified: status Completed, ai_completed 1 (Reflex stamps the close date; never write it).
3. Do the work. Propose first and wait for the user's OK in this pane when the task is a design decision or outward-facing (posting, messaging people, submitting forms, spending money, deleting or revoking).
4. Lane records who will do the majority of the work. If the user must buy, send, decide, pick, run a command, test, approve or review, record the next action in notes, keep its lane and leave the task open until the outcome is complete. Change an assigned lane only when the user explicitly instructs you to, including correcting an initial misclassification; the user may also change it in the UI. A pending user action does not transfer ownership.
5. Never close your own tab: leave it open for review when you finish. End with what you did and what needs the user.
"""

STOPWORDS = {"a", "an", "the", "to", "for", "of", "in", "on", "at", "and", "or", "with", "my"}
STOPWORDS |= {"from", "by", "into", "about", "is", "it", "be"}


def agent_name(task_id: str) -> str:
    """Agent names are unique per machine: one per task, so a relaunch adopts."""
    return f"task-{task_id[:16]}"


def short_label(title: str) -> str:
    """A 2-3 word tab label from the title (ponytail: stopword heuristic)."""
    words = [w.strip(".,:;!?()[]\"'") for w in (title or "").split()]
    words = [w for w in words if w]
    kept = [w for w in words if w.lower() not in STOPWORDS] or words
    return " ".join(w[:1].upper() + w[1:] for w in kept[:3]) or "Task"


def quota_axi(settings: Settings) -> Callable[[], dict[str, float | None]]:
    """{provider: percent} for the account a launch would use. Claude launches
    route through agent-account, so any Claude account counts; Codex launches go
    to the one app-server, which runs on the first Codex account."""

    def read():
        config = accounts.load()
        out = {}
        for kind in KINDS:
            mine = config.of(kind)
            if kind == "codex":
                mine = mine[:1]
            chosen, seen = accounts.pick(
                mine, settings.min_quota_percent, lambda a: accounts.percent(a, settings.quota_axi)
            )
            values = [v for v in seen.values() if v is not None]
            out[kind] = seen[chosen.name] if chosen else (max(values) if values else None)
        return out

    return read


def _alias_pattern(alias: str) -> re.Pattern:
    words = r"\s+".join(re.escape(w) for w in alias.split())
    return re.compile(rf"(?<![\w.]){words}(?![\w.])", re.IGNORECASE)


QUOTA_WAIT_ALERT = timedelta(minutes=30)


class Dispatcher:
    def __init__(self, hub: Hub, settings: Settings, backend, quota, *, clock=None, calendar=None):
        self.hub, self.settings, self.backend, self.quota = hub, settings, backend, quota
        self.handoffs = Handoffs(settings.state_dir)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.calendar = calendar or LocationCalendar(
            hub, settings.location_stream, settings.state_dir / "location.json"
        )
        self.location_retry_at = None
        # shortcut: in memory, so a daemon restart restarts the wait clock.
        self.quota_held: dict[str, tuple[datetime, str]] = {}

    # --- entry points ---------------------------------------------------------

    def reconcile(self) -> None:
        """Every task still Requested, whether or not its event was seen."""
        for row in self.hub.rows(TABLE, COLUMNS, {"dispatch": "Requested"}):
            self.handle(row)
        if self.settings.due_tasks_enabled:
            self.handle_ids(self.handoffs.pending_automatic())
            for row in self.hub.rows(TABLE, COLUMNS, {"lane": "AI"}):
                if (
                    self.automatic(row)
                    and row.get("status") == "To Do"
                    and not row.get("deleted_at")
                    and row.get("due_date")
                    and row.get("agent_sessions") in (None, "")
                ):
                    self.handle(row)

    def prune_receipts(self) -> None:
        """Receipts only guard open work against a second launch; drop them once closed."""
        workers = getattr(self.backend, "workers", None)
        if workers is None or not workers.is_dir():
            return
        for path in workers.iterdir():
            try:
                task = json.loads(path.read_text())["task"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            row = self.read(task)
            if not row or row["status"] not in ("Completed", "Canceled"):
                continue
            with self.handoffs.lock(task) as acquired:
                if acquired:
                    self.handoffs.path(task).unlink(missing_ok=True)
                    path.unlink(missing_ok=True)

    def report_health(self) -> None:
        command = self.settings.healthcheck_url_command
        if not command:
            return
        columns = ["id", "status", "lane", "deleted_at", "notes"]
        rows = self.hub.rows(TABLE, columns, {"dispatch": "Failed"})
        rows.extend(
            row
            for row in self.hub.rows(TABLE, columns, {"dispatch": "Requested"})
            if re.search(
                r"^Agent Dispatch \d{4}-\d{2}-\d{2} .* UTC:", row["notes"] or "", re.MULTILINE
            )
        )
        failures = sum(
            not row["deleted_at"]
            and row["status"] in ("To Do", "In Progress")
            and row["lane"] != "Me"
            for row in rows
        )
        requested = {row["id"] for row in self.hub.rows(TABLE, ["id"], {"dispatch": "Requested"})}
        self.quota_held = {t: v for t, v in self.quota_held.items() if t in requested}
        cutoff = self.clock() - QUOTA_WAIT_ALERT
        waiting = [why for since, why in self.quota_held.values() if since <= cutoff]
        try:
            url = (
                subprocess.check_output(command, text=True, timeout=8, stderr=subprocess.DEVNULL)
                .strip()
                .rstrip("/")
            )
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
                raise ValueError("Healthcheck requires a base HTTPS ping URL")
            if failures or waiting:
                url += "/fail"
            message = (
                f"Open dispatch failures: {failures}." if failures else "No open dispatch failures."
            )
            if waiting:
                message = (
                    f"Open dispatch failures: {failures}. Waiting over"
                    f" {QUOTA_WAIT_ALERT.seconds // 60} minutes for agent quota:"
                    f" {len(waiting)} ({waiting[-1]})."
                )
            httpx.post(url, content=message, timeout=8).raise_for_status()
        except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError) as error:
            # The exception text can contain the credential-bearing URL.
            log.error("dispatch healthcheck unavailable", error=type(error).__name__)

    def retry_failed(self, *, apply: bool) -> list[dict]:
        """Opt in to retrying failed explicit dispatches whose prompts were never sent."""
        results = []
        for failed in self.hub.rows(TABLE, COLUMNS, {"dispatch": "Failed"}):
            task = failed["id"]
            with self.handoffs.lock(task) as acquired:
                if not acquired:
                    continue
                row = self.read(task)
                if not row or row["dispatch"] != "Failed" or row["agent_sessions"]:
                    continue
                receipt = self.handoffs.record(task)
                if not receipt or receipt["phase"] != "blank" or receipt["automatic"]:
                    continue
                if not self.eligible({**row, "dispatch": "Requested"}):
                    continue
                if apply:
                    try:
                        self.hub.patch(
                            TABLE,
                            task,
                            {"dispatch": "Requested"},
                            {"updated_at": row["updated_at"], "hub_at": row["hub_at"]},
                        )
                    except RevisionConflict:
                        continue
                results.append({"id": task, "title": row["title"]})
        return results

    def due_candidates(self) -> list[dict]:
        if not self.settings.due_tasks_enabled:
            return []
        now = self.clock()
        zone = self.calendar.zone(now, fresh=True)
        if zone is None:
            raise HubError("location unavailable for due preview")
        return [
            row
            for row in self.hub.rows(TABLE, COLUMNS, {"lane": "AI"})
            if self.automatic(row)
            and self.eligible(row, now=now, zone=zone)
            and self.handoffs.read(row["id"]) not in ("delivering", "delivered")
        ]

    def automatic(self, row: dict) -> bool:
        return self.settings.due_tasks_enabled and row.get("dispatch") in (None, "")

    def intent(self, row: dict) -> bool:
        return row.get("dispatch") == "Requested" or self.automatic(row)

    def handle_ids(self, row_ids) -> None:
        for row_id in row_ids:
            row = self.read(row_id)
            if row:
                self.handle(row)

    # --- one task -------------------------------------------------------------

    def read(self, row_id: str) -> dict | None:
        rows = self.hub.rows(TABLE, COLUMNS, {"id": row_id})
        return rows[0] if rows else None

    def handle(self, row: dict) -> None:
        with self.handoffs.lock(row["id"]) as acquired:
            if acquired:
                self._handle(row)

    def _handle(self, row: dict) -> None:
        row = self.read(row["id"])
        if not row:
            return
        if row["deleted_at"] or not self.intent(row):
            return
        task = row["id"]
        automatic = self.automatic(row)
        receipt = self.handoffs.record(task)
        if receipt and receipt["phase"] == "delivered":
            if automatic and receipt["settled"]:
                return
            if not automatic or receipt["automatic"]:
                return self.mark(task, {"dispatch": "Started"}, automatic=automatic)
            return
        phase = receipt["phase"] if receipt else None
        if phase == "delivering":
            if isinstance(self.backend, RexCodex) and self.backend.delivery_accepted(
                agent_name(task), task
            ):
                self.handoffs.write(task, "delivered")
                log.info("dispatched", task=task, agent=agent_name(task), why="delivery accepted")
                return self.mark(task, {"dispatch": "Started"}, automatic=automatic)
            if isinstance(self.backend, RexCodex) and self.backend.never_sent(
                agent_name(task), task
            ):
                self.handoffs.write(task, "blank")
                phase = "blank"
            else:
                if row["status"] not in ("Completed", "Canceled"):  # closed: nothing to reconcile
                    log.warning(
                        "uncertain prompt delivery; operator reconciliation required", task=task
                    )
                return
        if automatic:
            if row.get("lane") != "AI" or row.get("status") != "To Do":
                return
        if row["lane"] == "Me":
            return self.fail(task, "lane is Me: only the user takes this task", automatic=automatic)
        if row["status"] in ("Completed", "Canceled"):
            return self.fail(task, f"task is {row['status']}", automatic=automatic)
        if not self.eligible(row):
            return
        name = agent_name(task)
        try:
            self.backend.get(name, task)
            if phase is None and isinstance(self.backend, RexCodex):
                return
            if phase == "blank" and not self.deliver(name, row):
                return
            log.info("adopting existing agent", task=task, agent=name)
            return self.mark(task, {"dispatch": "Started"}, automatic=automatic)
        except BackendError as error:
            if self.handoffs.read(task) == "delivering":
                return
            if error.code in ("auth_pending", "not_ready"):
                return
            if error.code == "agent_not_found" and phase and isinstance(self.backend, RexCodex):
                return
            if error.code != "agent_not_found":
                return self.fail(
                    task, f"The agent runtime is unavailable: {error}", automatic=automatic
                )
        disk = self.disk_context(task)
        title = row["title"] or ""
        spec, why = self.choose(title, prefer_codex=True) if disk else self.choose(title)
        if spec is None:
            # No account has usage: the request waits for the next pass.
            log.info("capture queued", task=task, reason=why)
            self.quota_held.setdefault(task, (self.clock(), why))
            return
        # Quota selection can take time; honor edits made while it ran.
        row = self.read(task)
        if not row or not self.eligible(row):
            return
        try:
            if not self.launch(
                name, spec, row, previous=disk.get("workers") or [disk.get("previous_task")]
            ):
                return
        except BackendError as error:
            if error.code in ("auth_pending", "not_ready"):
                log.info("capture queued", task=task, reason=str(error))
                return
            return self.fail(
                task, f"Could not start an agent ({spec.kind}): {error}", automatic=automatic
            )
        log.info("dispatched", task=task, agent=name, kind=spec.kind, model=spec.model, why=why)
        self.mark(task, {"dispatch": "Started"}, automatic=automatic)

    def eligible(self, row: dict, *, now=None, zone=None) -> bool:
        """Requested means pending intent, never permission to bypass a hold."""
        if row.get("deleted_at") or not self.intent(row):
            return False
        if row.get("lane") == "Me":
            return False
        if row.get("status") not in ("To Do", "In Progress"):
            return False
        # Historical/ambiguous pause prose stays held until explicitly cleared.
        if re.search(
            r"^\s*(?:#{1,6}\s*)?(?:\d{4}-\d{2}-\d{2}[: ]+)?(?:PAUSED\b|USER-DEFERRED\b|DEFERRED\b|ON HOLD\b|Resume only when\b)",
            "\n".join(row.get(k) or "" for k in ("title", "notes", "body")),
            re.IGNORECASE | re.MULTILINE,
        ):
            return False
        now = now or self.clock()
        if self.automatic(row) and not self.due_ready(row, now, zone=zone):
            return False
        local = (
            now.astimezone(ZoneInfo(self.settings.time_zone))
            if self.settings.time_zone
            else now.astimezone()
        )
        due = row.get("due_date")
        try:
            if not self.automatic(row) and due is not None and due != "":
                if not isinstance(due, str):
                    return False
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                    if (
                        date.fromisoformat(due)
                        > (local - timedelta(minutes=self.settings.day_start_minutes)).date()
                    ):
                        return False
                else:
                    if "T" not in due:
                        return False
                    deadline = datetime.fromisoformat(due.replace("Z", "+00:00"))
                    if deadline > (now if deadline.tzinfo else local.replace(tzinfo=None)):
                        return False
            blockers = row.get("blocked_by_ids")
            if blockers is None or blockers == "":
                blockers = []
            if isinstance(blockers, str):
                blockers = json.loads(blockers)
            if not isinstance(blockers, list) or any(
                not isinstance(b, str) or not b for b in blockers
            ):
                return False
        except (ValueError, TypeError):
            return False
        for blocker in set(blockers):
            target = self.read(blocker)
            if not target or target.get("status") not in ("Completed", "Canceled"):
                return False
        return True

    def due_ready(self, row: dict, now: datetime, *, zone=None) -> bool:
        if (
            row.get("lane") != "AI"
            or row.get("status") != "To Do"
            or row.get("agent_sessions") not in (None, "")
        ):
            return False
        receipt = self.handoffs.record(row["id"])
        if receipt and not receipt["automatic"]:
            return False
        due = row.get("due_date")
        if not isinstance(due, str) or not due:
            return False
        if zone is None and self.location_retry_at is not None and now < self.location_retry_at:
            return False
        try:
            zone = zone or self.calendar.zone(now)
            if zone is None:
                return False
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
                due_day, deadline = date.fromisoformat(due), None
            else:
                if "T" not in due:
                    return False
                deadline = datetime.fromisoformat(due.replace("Z", "+00:00"))
                deadline = deadline.replace(tzinfo=zone) if deadline.tzinfo is None else deadline
                due_day = deadline.astimezone(zone).date()
            if due_day < self.settings.due_tasks_since:
                return False
            morning = datetime.combine(due_day, time(5), zone)
            return now >= morning and (deadline is None or now >= deadline)
        except HubError as error:
            delay = 3600 if error.credential else max(30, error.retry_after or 30)
            self.location_retry_at = now + timedelta(seconds=delay)
            log.warning("location unavailable", reason=type(error).__name__, retry_in=delay)
            return False
        except (ValueError, TypeError, OverflowError) as error:
            log.warning("automatic task held", task=row["id"], reason=type(error).__name__)
            return False

    def disk_context(self, task: str) -> dict:
        if isinstance(self.backend, RexCodex):
            for path in (self.settings.state_dir / "triggers").glob("*.json"):
                try:
                    state = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if state.get("task") == task and state.get("level_bytes"):
                    return state
        return {}

    def choose(self, title: str, *, prefer_codex=False) -> tuple[AgentSpec | None, str]:
        agents = self.settings.agents
        for alias in sorted(agents, key=len, reverse=True):
            if _alias_pattern(alias).search(title):
                return agents[alias], f"named in the title ({alias})"
        left = self.quota()
        floor = self.settings.min_quota_percent
        if (
            prefer_codex
            and left.get("codex") is not None
            and left["codex"] >= floor
            and "codex" in agents
        ):
            return agents["codex"], "repeat disk prompts use the native Codex queue"
        for alias in (self.settings.default_agent, self.settings.fallback_agent):
            spec = agents[alias] if alias is not None else AgentSpec(kind="claude")
            percent = left.get(spec.kind)
            if percent is not None and percent >= floor:
                return spec, f"{spec.kind} quota {percent:g}% left"
        seen = ", ".join(
            f"{kind} {left[kind]:g}%" if left.get(kind) is not None else f"{kind} not measured"
            for kind in KINDS
        )
        return None, f"no agent quota left ({seen}; minimum {floor:g}%)"

    def launch(self, name: str, spec: AgentSpec, row: dict, *, previous=None) -> bool:
        # Session admission can fail safely before there is a worker to reconcile.
        destination = (
            {"session": self.backend.resolve_session()}
            if isinstance(self.backend, RexCodex)
            else {}
        )
        self.handoffs.write(row["id"], "blank", automatic=self.automatic(row))
        reused = spec.kind == "codex" and any(
            self.backend.reuse(name, row["id"], agent_name(prior), prior, destination["session"])
            for prior in previous or ()
            if prior and prior != row["id"]
        )
        if not reused:
            tab = self.backend.start(
                name,
                spec,
                self.settings.cwd,
                short_label(row["title"]),
                None,
                row["id"],
                **destination,
            )
        try:
            return self.deliver(name, row)
        except BackendError:
            if self.handoffs.read(row["id"]) == "delivering":
                # The prompt may have reached the agent. Never close it or resend.
                return False
            if not reused:
                self.backend.close(tab)
            raise

    def deliver(self, name: str, row: dict) -> bool:
        self.backend.ready(name)
        if self.automatic(row):
            try:
                if self.calendar.zone(self.clock(), fresh=True) is None:
                    return False
            except HubError:
                return False
        current = self.read(row["id"])
        if not current or not self.eligible(current):
            return False
        text = (
            self.prompt()
            .replace("{task_id}", current["id"])
            .replace("{title}", current["title"] or "")
        )
        extra = ""
        if disk := self.disk_context(row["id"]):
            extra = (
                f"\nDisk threshold {disk['level_bytes']} bytes reached. "
                f"Latest reading: {disk['reading']['free_bytes']} bytes free. "
                "Recheck free space now. Continue safe cleanup toward recovery. Follow the task notes for the background watch and reuse this thread."
            )
        text += extra
        self.sync_replica(row["id"])
        latest = self.read(row["id"])
        if not latest or any(latest[k] != current[k] for k in ("updated_at", "hub_at")):
            return False
        self.handoffs.write(row["id"], "delivering")
        try:
            self.backend.prompt(name, text, title=current["title"] or "", extra=extra)
        except BackendError as error:
            if error.code != "agent_prompt_stalled":
                raise
            current = self.read(row["id"])
            if (
                not current
                or any(current[k] != latest[k] for k in ("updated_at", "hub_at"))
                or not self.eligible(current)
            ):
                return False
            checked = self.read(row["id"])
            if not checked or any(checked[k] != current[k] for k in ("updated_at", "hub_at")):
                return False
            self.backend.enter(name)  # never resend the text
        self.handoffs.write(row["id"], "delivered")
        return True

    def sync_replica(self, task: str) -> None:
        # Best effort: a stale replica only delays the agent, never the dispatch.
        command = self.settings.replica_sync_command
        if not command:
            return
        try:
            subprocess.run(
                command, check=True, timeout=60, capture_output=True, stdin=subprocess.DEVNULL
            )
        except (OSError, subprocess.SubprocessError) as error:
            log.warning("replica sync failed", task=task, error=str(error))

    def prompt(self) -> str:
        try:
            return self.settings.prompt_file.read_text()
        except FileNotFoundError:
            return DEFAULT_PROMPT

    # --- writes ---------------------------------------------------------------

    def fail(self, task: str, reason: str, *, automatic=False) -> None:
        log.warning("dispatch failed", task=task, reason=reason)
        stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        self.mark(
            task,
            {"dispatch": "Failed"},
            note=f"Agent Dispatch {stamp}: {reason}",
            automatic=automatic,
        )

    def notify_failure(self, task: str) -> None:
        command = self.settings.failure_notification_command
        if not command:
            return
        message = (
            f"A capture could not start a session. Check Soma task {task} "
            "for the failure and retry options.\n"
        )
        try:
            result = subprocess.run(
                command, input=message, text=True, capture_output=True, timeout=45, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            log.error("failure notification unavailable", task=task, error=type(error).__name__)
            return
        if result.returncode:
            log.error("failure notification refused", task=task, exit_code=result.returncode)

    def mark(self, task: str, values: dict, note: str | None = None, *, automatic=False) -> None:
        """Revision-checked patch from a fresh read; a concurrent edit is re-read,
        and a row no longer Requested is left as the other writer set it."""
        for _ in range(3):
            row = self.read(task)
            if not row or row["deleted_at"]:
                return
            if automatic:
                if row.get("dispatch") not in (None, ""):
                    return
                if values.get("dispatch") == "Failed" and not self.eligible(row):
                    return
            elif row.get("dispatch") != "Requested":
                return
            patch = dict(values)
            if note:
                patch["notes"] = f"{row['notes']}\n\n{note}" if row["notes"] else note
            try:
                self.hub.patch(
                    TABLE, task, patch, {"updated_at": row["updated_at"], "hub_at": row["hub_at"]}
                )
                if values.get("dispatch") == "Failed":
                    self.notify_failure(task)
                if automatic and values.get("dispatch") == "Started":
                    self.handoffs.write(task, "delivered", automatic=True, settled=True)
                return
            except RevisionConflict:
                continue
        raise RevisionConflict(task)
