# Due Dispatch Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement task by task, tests first.

**Goal:** Automatically attempt untouched AI tasks at 05:00 in the timezone of the newest known live location, preserving task identity and delivery safety.

**Architecture:** Extend the existing dispatcher, disabled by default. Read the configured Soma location stream through its supported paginated records API, selecting by event time and resolving IANA zones offline. Use a complete scan, shared for at most 30 seconds, and a forced complete refresh before delivery. Opaque cursors never survive a scan because later entries can sort behind previous pages. Restart reconstructs the selection. Never replace the selected location after a partial failure. Reduce page limits on HTTP 413.

**Tech Stack:** Existing Python, httpx, pydantic, zoneinfo, pytest; tzfpy for offline coordinate-to-zone lookup.

**Spec:** Approved due-task design, with stale location policy changed to use the newest known valid fix regardless of age. All source implementation is authorized; installation, exact stream access and initial candidate activation remain gated.

## Global Constraints

- AI only, dated To Do tasks, no prior agent sessions, blank dispatch only; explicit requests retain existing behavior.
- Date-only tasks at 05:00 local; timestamps at the later of local 05:00 and the timestamp. Preserve stored dates.
- Holds, dependencies, uncertain delivery and durable receipts apply before delivery.
- No new native test sessions, credentials or runtime installation in source verification.
- Generic configuration only; no personal data, identifiers or policies hardcoded in source.
- Feature defaults off; enabling requires an explicit earliest due date to prevent accidental historical backlog activation.

## Review Focus

- Interrupted pagination must never advance the stream checkpoint.
- Old arrivals must not move the selected location backward, including across restart.
- Travel, DST and explicit-offset timestamps must never dispatch early or twice.
- Edits during agent startup must cancel unsafe delivery.
- Completed/in-progress tasks after prompt delivery must still get the delivery receipt settled.

### Task 1: Location calendar

**Files:** Create `src/agent_dispatch/schedule.py`, `tests/test_schedule.py`; modify `hub.py`, `pyproject.toml`, `uv.lock`.

**Interfaces:** `LocationCalendar(hub, stream).zone(now: datetime, *, fresh=False) -> ZoneInfo | None`; `Hub.stream_page(stream, cursor) -> dict` returns supported records page.

- [x] Write failing tests for event ordering, stale fix reuse, invalid/future/imported fixes, fresh scan ordering, API errors and incomplete scans.
- [x] Run tests and confirm failures arise from absent behavior.
- [x] Add narrow read client and offline calendar resolver. Stream names must validate; do not log coordinates.
- [x] Run tests, including real coordinate conversion and restart reconstruction.

### Task 2: Automatic due dispatch

**Files:** Modify `config.py`, `dispatch.py`, `main.py`; create `tests/test_due_dispatch.py`.

**Interfaces:** optional `Dispatcher.calendar` and clock injection for deterministic integration tests; `due_candidates()` for read-only preview; existing handle/deliver/mark lifecycle for both explicit and automatic intent.

- [x] Write failing fake-hub-to-fake-backend tests for 04:59/05:00, timestamps, overdue recovery, activation cutoff, AI-only eligibility, histories and all holds.
- [x] Run tests and observe missing automatic dispatch.
- [x] Implement disabled-by-default settings and automatic eligibility, preserving explicit requests and receipt recovery after status edits.
- [x] Add due-preview CLI without task writes or agent launches.
- [x] Verify startup edits, timezone travel, DST, restart and uncertain delivery.

### Task 3: Package and review

**Files:** Modify `nix/darwin.nix`, `README.md`, `AGENTS.md`.

- [x] Expose generic scheduler enable, earliest date and stream options in the shipped module, keeping defaults off.
- [x] Run complete pytest suite, Ruff, mutation probes and Nix evaluation. The isolated package build and CLI flake check also pass; full host proof-build remains an installation prerequisite.
- [x] Obtain one independent source review and address important findings with failing regressions first.
- [x] Commit all safe changes and push source; verify remote head. Preserve activation/access holds and publish exact next steps.

## Verification ledger

- Calendar and due-dispatch regressions failed before implementation, then passed.
- Independent review identified pagination ordering/413, origin settlement, concurrent writers, unavailable preview and staged-Enter races. All concrete findings received failing regression tests and fixes.
- Full suite: 208 passed, including the actual recurring-task producer contract. Ruff lint/format clean; module parses; Nix package build and flake CLI check pass on aarch64-darwin. The packaged CLI and binary offline timezone lookup both run. Other platforms were not built.
- Nine deliberate mutations caught: early hour, old location, early timestamp, missing writer lock, lost origin, withdrawal overwrite, stale final zone, missing page shrink, missing auth backoff.
- Ruling: use complete scans instead of cross-scan cursor reuse because the stream API permits new objects to sort behind a previously returned page. Shared snapshots last at most 30 seconds; delivery forces refresh. Cost: large streams may delay readiness and must be measured before activation.
- Ruling: do not repeat approval for source implementation already explicitly approved. Work stays in the assigned session; only the independent review is delegated.
- Consumer stream grant, full host proof-build, installation, scan-time measurement and initial candidate activation remain unverified. No native agent test session, live task mutation from the dispatcher, enrollment or deployment was performed.
