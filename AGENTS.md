# Agent Dispatch - agent instructions

A launchd job on an always-on Mac that turns Soma tasks marked
`dispatch = Requested` into agent sessions in new Herdr tabs. Built from the
mini-job template: one long-lived user agent (`agent-dispatch watch`) holding an
outbound long poll on a Soma hub subscription. README.md has the row contract,
agent choice, install and service setup.

## Layout

- `src/agent_dispatch/config.py` - `Settings` (`AGENT_DISPATCH_*` env, built in
  `cli()`, never at import), the agent alias table, the credential seam
  (`TOKEN` literal or `TOKEN_COMMAND` JSON argv).
- `src/agent_dispatch/hub.py` - durable-pull-v1 poll/ack, projected pulls,
  revision-checked patches. Never a hot loop: 401/403 and a missing credential
  wait an hour, 429/5xx honor Retry-After or back off 1 to 60 s.
- `src/agent_dispatch/herdr.py` - legacy TUI lifecycle adapter; errors carry Herdr's error code.
- `src/agent_dispatch/core.py` - native desktop lifecycle via core JSON-RPC, explicit space labels, idle-only sends and exact task ownership.
- `src/agent_dispatch/rex_codex.py` - opt-in Codex queue CLI for a Rex TUI attached
  to a dedicated app-server, correlated native acceptance and fail-closed retry
  receipts. Independent of production Soma routing and terminal input.
- `src/agent_dispatch/rex_runtime.py` - Codex and Claude worker provisioning in
  Rex with native input and acceptance. Retains launch receipts and
  reconciles a lost Rex reply by a unique receipt-tagged block. Remote Codex
  checks rex-tab-title with the recorded block and thread before prompting. Claude uses
  a native initial prompt and retains the TUI's approval interactions.
- `src/agent_dispatch/dispatch.py` - one task: guards, adopt-by-agent-name,
  agent choice (title alias, then quota-axi), selected backend start bare ->
  wait idle -> prompt (a stalled prompt gets Enter, never a resend), then the
  `Started` / `Failed` patch. No usage on any account leaves the request queued.
- `src/agent_dispatch/accounts.py` - `agent-account`: the account list, per-account
  quota-axi reads and `run`, which starts Claude or Codex on the first account
  with usage left. `nix/home.nix` installs it and links shared account-home
  entries.
- `src/agent_dispatch/schedule.py` - incremental indexed stream reads, newest-event
  selection and offline IANA zone lookup. A serialized atomic cache binds its
  checkpoint, selection and future observations to hub/stream. Share snapshots
  for 30 seconds; catch up before delivery. Incomplete reads never advance state.
  Generation changes, damaged cache and a selected fix made future by clock
  rollback rebuild from the archive. At most 10,000 distinct future timestamps
  and 8 MB of cache are retained; exceeding capacity holds automatic work.
- `src/agent_dispatch/triggers.py` - recurring rule sources, local restart-safe
  incident state and create-only task requests. Each rule uses normal dispatch
  eligibility and launch receipts through the Soma consumer. Disk rules with
  `step_bytes` retain the lowest pending level and serialize cleanup tasks.
  Reuse the newest live Codex worker from the same disk rule across recovery and Rex moves. Verify its exact block and thread before queueing.
  Only local trigger state links the previous task to the current one.
- `src/agent_dispatch/main.py` - the watch loop and CLI, including trigger commands.
- `nix/darwin.nix` - `services.agent-dispatch` (generic options only).

## Rules

- **Rows are the truth; events are wake-ups.** Every decision re-reads the row;
  startup and any failed pass reconcile all `Requested` rows; a batch is ACKed
  only after its pass succeeded. Writes are revision-checked patches from a
  fresh read; a row no longer `Requested` keeps the other writer's value.
- Pending requests respect due dates, open dependencies and explicit pause/defer
  markers in the title, notes or body. Missing/malformed dependencies or dates fail closed without
  changing the task. Historical pause markers require explicit clearance. Quiet
  long polls and a bounded 30-second reconciliation recheck held requests. `time_zone` and `day_start_minutes` select the
  task calendar; absent timezone uses the host local zone.
- `handoffs.py` atomically retains blank/delivering/delivered phases in the
  configured state directory. Automatic receipts retain origin intent and
  settlement in the same atomic write; legacy plain phases are explicit.
  A stable per-task flock serializes watch/once delivery; never unlink lock files
  while a process can hold them. After startup, recheck eligibility and the row
  revision immediately before prompting. Held blank agents are reused across
  restarts; acknowledged prompts never repeat. Receipt writes flush the file,
  rename, then flush the parent directory; namespace entries are flushed too.
  Darwin uses F_FULLFSYNC without an unsupported-operation downgrade. Sync
  failures propagate and prevent new delivery. Restart tests are not power-loss
  proof. An uncertain prompt stays pending
  for operator reconciliation through Herdr and Soma, never an automatic resend.
- Automatic due dispatch is opt-in (`due_tasks_enabled`) and requires an explicit
  earliest date (`due_tasks_since`). Only blank-dispatch, dated AI To Do tasks
  without session history qualify. Use 05:00 in the newest valid live fix
  timezone regardless of fix age, preserving explicit instants and stored dates.
  Failed reads/missing location hold automatic work; credential failures back off
  an hour. Explicit requests retain their existing calendar. `due-preview` never
  patches tasks or launches agents. All existing holds and receipts apply.
- **Never launch twice.** The Herdr agent name is derived from the task id; an
  existing agent is adopted. `Failed` is terminal until someone sets `Requested`.
  `retry-failed --apply` does that in bulk only for eligible failed explicit
  dispatches with a blank receipt and no existing session.
- **Outcomes live on the row** (`dispatch`, a `notes` line), not only the log.
  Configured failure notifications run after a successful Failed patch and
  contain the task ID only. Notification errors leave the task state intact.
  The optional healthcheck reports only the count of open Failed dispatches.
  Configure a separate check with a credential scoped to just that check.
- The app names no secret store and no machine path; the consumer's config
  supplies hub URL, subscription id, credential command, Herdr workspace.
- The default prompt preserves assigned task lanes while waiting for user action;
  lane means who will do most of the work. Only an explicit user instruction
  changes an assigned lane, including correction of an initial misclassification.
- The default prompt is product text; a user's prompt is state in
  `promptFile`, never a repo change.

## Service contract (Soma)

Consumer of the Soma hub through its supported API with its own enrolled
profile credential (`agent-dispatch-v1`): `subscriptions:consume:<id>`,
`tables:read:tasks` (the hub requires a whole-table read for a subscription
consumer), column reads `id,updated_at,hub_at,dispatch,notes` and patches of
`dispatch,notes` only. Automatic due dispatch additionally requires the consumer's
exact `streams:read:<location-stream>` grant. No files or other tables. Opt-in trigger rules additionally need task
creation through the app's exact revision-bound Soma policy. The token lives
in the Mac's login Keychain; rotating or revoking it touches only this job.
Herdr, quota-axi and the agents are the user's own installs on the same Mac.

## Development

uv + pytest + Ruff, venv and bytecode outside the iCloud checkout (justfile).
`just test` (fake hub via `httpx.MockTransport`, fake Herdr in `tests/fakes.py`),
`just check` (Ruff + `nix flake check`), `nix build`. TDD; mutation-test new
branches. Deploy = push, then bump the flake input in the consumer's nix-config
and rebuild that Mac; verify `launchctl list com.alexmiller.agent-dispatch` and
the log (`just logs`).

Native core selection is opt-in through `runtime = "core"`, with an explicit
native space ID in `herdrWorkspace`. Uncertain prompt delivery never repeats.
Native startup waits stay Requested with a blank receipt. Hard launch errors
mark the task Failed. Native credential status is checked before creating a terminal. The
terminal uses the dispatch service's PATH for the same agent binaries. One
unresolved startup per provider holds later launches across restarts. A blank
Codex sign-in screen can be restarted in its existing terminal after external
sign-in succeeds; session-bearing, active and uncertain-delivery processes are
never restarted. Authentication stays in the agent's native store.
