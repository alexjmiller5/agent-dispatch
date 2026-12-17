# Agent Dispatch

Sends a task straight to an AI coding agent. Mark a Soma `tasks` row with
`dispatch = Requested` (Synapse does it for a capture whose `$` context is
exactly `agent`) and, within about a second, an always-on Mac opens a new
[Herdr](https://github.com/ogulcancelik/herdr) tab, starts an agent there and
hands it the task. The row moves to `Started`, or to `Failed` with the reason
appended to its notes.

The hub never connects to the Mac: the job holds an outbound long poll on a hub
subscription (`durable-pull-v1`) over `tasks.dispatch`.

## Experimental Codex delivery for Rex

`agent-dispatch-rex-codex` targets an existing Codex thread on an explicitly
selected local app-server Unix socket. Use a dedicated app-server and attach
the Rex Codex TUI to that same server (`codex --remote unix://<socket> resume
<uuid>`). The thread must already be loaded. Use a private state directory and
a unique request ID for each intended delivery. Supply the prompt on stdin
with `--submit`. Calling without `--submit` only checks the outcome.

```sh
agent-dispatch-rex-codex --socket "$CODEX_SOCKET" --thread "$THREAD_UUID" \
  --request "$REQUEST_ID" --state-dir "$RECEIPT_DIR" --submit < prompt.txt
agent-dispatch-rex-codex --socket "$CODEX_SOCKET" --thread "$THREAD_UUID" \
  --request "$REQUEST_ID" --state-dir "$RECEIPT_DIR"
```

The receipt is flushed before a queue request can leave. Codex queues the prompt
by exact native thread and starts it when its own state permits. The command
reports `queued` while the correlated message is pending and `accepted` only
when the corresponding native user message appears in an identified turn.
`held` means the command refused to send. `uncertain` requires reconciliation.
A rerun with the same request ID and state directory never resubmits input,
even with `--submit`. Keep the same state directory across restarts: clearing
receipts clears this protection. Aged-out or unobservable evidence stays
uncertain. The CLI uses an experimental app-server API verified against Codex
0.167.0 and is separate from the Soma watch command and Herdr runtime selection.

### Rex dispatch runtime

Set `services.agent-dispatch.runtime = "rex"` to route new Codex and Claude
workers into the configured existing Rex session. The service starts a
dedicated Codex app-server on a private Unix socket. The default Herdr
runtime remains available for other deployments. Select a full Rex session ID
through `rex.session`, or an existing label that resolves to exactly one ID.

For manual fixtures use a separate test hub and state directory:

| Setting | Meaning |
| --- | --- |
| `AGENT_DISPATCH_RUNTIME=rex` | Enable the Rex backend for Codex and Claude |
| `AGENT_DISPATCH_REX_SOCKET` | Absolute local Rex socket path |
| `AGENT_DISPATCH_REX_CODEX_SOCKET` | Absolute socket path for a dedicated Codex app-server |
| `AGENT_DISPATCH_REX_SESSION` | Full Rex session ID or unique existing label |
| `AGENT_DISPATCH_REX_CREATE_SESSION` | Create the configured label on the first eligible dispatch if it is missing |

The consumer saves a launch receipt before worker creation. Codex uses its
native input queue. Claude uses its native initial prompt with a fresh exact
session ID and a private task-instructions file. Its normal interactive
permission UI stays in the Rex pane. The consumer marks Started only after
matching native acceptance. Claude stays pending if its native account is
signed out; credentials are app-owned.

Codex shell tools execute in the app-server environment. The initial task
prompt carries the exact Rex block ID for operations that require its pane.
When the optional `rex-tab-title` helper is on the service PATH, Dispatch asks it
to restore the conversation title and includes naming instructions only for
an unnamed tab. Manual names take precedence. Helper failures do not block delivery.

A lost Rex reply can be reconciled against a unique receipt-tagged pane.
A lost session-creation reply is reconciled against the exact unique session label
before launching a worker. Existing workers keep the original session recorded
in their receipt when the configured destination changes.
A missing or ambiguous pane, unknown native thread creation, or a replaced
socket holds the request. Keep receipts and verify exact ownership before
any manual recovery. Historical and uncertain Herdr receipts are never
automatically relaunched in Rex.

## Row contract (`tasks`)

| Column | Writer | Meaning |
|---|---|---|
| `dispatch` | anyone / job | `Requested` = open an agent session; `Started` and `Failed` are written only by this job |
| `notes` | job (append only) | on `Failed`: `Agent Dispatch <time>: <reason>` |
| `title`, `lane`, `status` | read | `lane = Me` and closed tasks are refused (`Failed`) |
| `due_date`, `blocked_by_ids` | read | future tasks and tasks with open or missing blockers remain Requested |

Tasks with explicit PAUSED, DEFERRED, USER-DEFERRED, ON HOLD or Resume only when
markers at the start of a title, note or body line (including Markdown headings)
stay pending, including historical markers.
Clear the hold explicitly before requesting work; the consumer never infers a
resume from ambiguous prose. Invalid dates/dependencies and unknown statuses
also stay pending. Quiet long polls and a 30-second check during event bursts
recheck pending requests, so reaching a due
time or completing a blocker does not require resubmission.

Date-only dues use the host local calendar, or `AGENT_DISPATCH_TIME_ZONE` (IANA)
and `AGENT_DISPATCH_DAY_START_MINUTES` (0 through 1439). Floating times use that
zone; timezone-qualified instants retain their exact time. Match the producer
calendar during rollout. Holds never change task status, deadlines, lanes or notes.

Set `Requested` again to retry a `Failed` task. A task whose agent is still
running in Herdr (agent name `task-<first 16 hex of the id>`) is adopted, never
launched twice.

## Automatic due tasks (opt-in)

Set `AGENT_DISPATCH_DUE_TASKS_ENABLED=true` and
`AGENT_DISPATCH_DUE_TASKS_SINCE=YYYY-MM-DD` to admit an explicit earliest due
date. The module exposes `dueTasks.enable`, `dueTasks.since` and
`dueTasks.locationStream` (default `location`). It defaults off; existing
explicit requests keep their configured task-calendar behavior.

Automatic dispatch selects dated, live `To Do` tasks in lane `AI` whose dispatch
and agent session history are blank. It uses 05:00 in the timezone of the newest
valid live OwnTracks fix in the configured Soma stream. The event timestamp
(`tst`), not arrival order, chooses the fix. Old fixes remain usable indefinitely;
missing location or a failed stream read holds automatic work. Coordinates are
resolved locally with [tzfpy](https://github.com/ringsaturn/tzfpy), without sending
them to a geocoder. Its simplified timezone boundaries can differ near a border.
The host's IANA timezone database handles daylight saving.

A date-only task becomes eligible at 05:00 on that date. A timestamp uses the
later of that local morning and its explicit instant; floating timestamps use
the location zone. Dates are never rewritten. Outages or blockers can delay an
attempt; once eligible again, an overdue task is attempted once. Reconciliation
runs at most about 30 seconds apart while healthy, in addition to scan and agent
startup time. No-quota automatic tasks stay pending for a later pass. Prior
attempts, Failed/Started rows, task history, all existing holds and uncertain
receipts prevent automatic relaunch. Explicit `Requested` remains the retry path.

The same task is handed directly to the existing agent pipeline and moves to
`Started` after delivery. No new task or Synapse classification is created, and
agent delivery does not complete the task. Blank/delivering/delivered receipts
protect automatic deliveries across restarts too. Automatic receipts retain
origin intent and settlement state atomically with the phase; old plain receipts
remain explicit. A stable per-task advisory lock serializes watcher and CLI
mutations. Do not remove lock files while a process may be running.

`agent-dispatch due-preview` prints currently eligible IDs, titles and due dates,
without patching tasks or launching agents. Missing location/access makes preview
fail with a nonzero exit instead of reporting an empty backlog. Diagnostics use
stderr, separate from the JSON result. It enables evaluation only for that
invocation and still requires an explicit `dueTasks.since` or environment cutoff.
Review its exact candidate set before enabling the daemon. A preview is a
snapshot: edits and clock changes are rechecked before actual delivery.

The consumer needs **one additional exact grant**:
`streams:read:<configured-location-stream>`. This permits only the stream's
supported read APIs. Use the app's own enrolled credential, never an operator
credential or another consumer's token. The reader drains indexed changes at
least every 30 seconds while needed and catches up immediately before automatic
delivery. It commits a checkpoint, selected timestamp/zone and future observations
together after a complete successful read. HTTP 413 retries the same page at
smaller limits down to one object. Failed reads retain the last complete state.
The snapshot is shared across candidate evaluations. The first read reconstructs
history once; restart resumes the saved checkpoint. No coordinates or credentials
are cached on disk. A rejected credential backs off for one hour for automatic
work, leaving the explicit request loop available.

Source installation, consumer grant enrollment and initial backlog activation
are separate operations. Keep the scheduler disabled until the package/module
checks, stream access and reviewed candidate floor are verified.

## Which agent

1. An alias named in the title wins (whole words, longest first, no quota
   check). Built-in table: `opus` -> Claude `claude-opus-5-5`, `sonnet` ->
   `claude-sonnet-5`, `fable 5.1` -> `claude-fable-5-1`, `codex` -> Codex at
   medium reasoning effort (its configured model).
2. Otherwise the default agent (`opus`) when [quota-axi](https://github.com/kunchenguid/quota-axi)
   shows its provider at or above `minQuotaPercent` (1), else the fallback
   (`codex`) by the same test. Claude counts as available when any configured
   Claude account is; Codex reads the first Codex account, the one the app
   server runs on.
3. Neither: the request stays `Requested` and starts on the first pass after
   usage returns.

## Accounts

`agent-account` runs Claude or Codex on a signed-in account with usage left.
Accounts are listed in preference order in
`$XDG_CONFIG_HOME/agent-accounts/config.json` (or `$AGENT_ACCOUNTS_CONFIG`):

```json
{"min_percent": 5, "accounts": [
  {"name": "claude-1", "provider": "claude"},
  {"name": "claude-2", "provider": "claude", "home": "~/.claude-2"}]}
```

A `home` is that account's `CLAUDE_CONFIG_DIR` or `CODEX_HOME`; leave it out
for the agent's default login. Without the file there is one default account per
provider.

```bash
agent-account status                        # percent left on every account
agent-account run claude [args...]          # first account with usage left
agent-account run claude --account claude-2 --resume <id>   # a pinned account
```

`run` sets `AGENT_ACCOUNT` to the chosen name and replaces itself with the
agent. When no account has usage left it still starts, on the first account. A
`CLAUDE_CONFIG_DIR` or `CODEX_HOME` set by hand (without `AGENT_ACCOUNT`) is
left alone. Readings are cached for 60 seconds.

The home-manager module `homeModules.agent-accounts` writes the config, installs
`agent-account`, and links the shared parts of `~/.claude` (or `~/.codex`) into
each extra home: conversations, settings and instructions are shared, so any
account can resume any session; logins stay separate. With `routeClaude` it also
installs a `claude` command that runs every Claude start through
`agent-account` (set `claudeCommand` to the real executable). Sign in to each extra account once
with its home set (`CLAUDE_CONFIG_DIR=~/.claude-2 claude`, then `/login`).
Dispatch starts every Claude worker through `agent-account run claude`.

The agent starts bare in the tab, Agent Dispatch waits for it to be idle, then
sends the prompt.

## The prompt

The default prompt keeps the assigned lane while waiting for a user command,
purchase, sending, decision, test, approval or review. Lane records who will do
most of the work. The agent documents pending user actions in notes and leaves
the task open; changing an assigned lane requires explicit user instruction,
including correction of an initial misclassification.

`~/.config/agent-dispatch/prompt.md` (the `promptFile` option) is user state:
absent means the built-in default, which tells the agent to load the `soma`
skill, read the task in full, start it per the soma-map session-task workflow
(status In Progress plus its resume line), do the work, propose first for
design or outward-facing work, and never close its own tab. `{task_id}` and
`{title}` are filled in. To customize:

```bash
agent-dispatch prompt > ~/.config/agent-dispatch/prompt.md   # then edit
```

## Install

The flake exports the package and `darwinModules.default`:

```nix
services.agent-dispatch = {
  enable = true;
  user = "<login user>";
  hubUrl = "https://<hub>";
  subscriptionId = "<subscription id>";
  credentialCommand = [ "/usr/bin/security" "find-generic-password" "-s" "agent-dispatch" "-a" "hub" "-w" ];
  herdrWorkspace = "w1";            # optional
  # timeZone / dayStartMinutes must match the producer calendar.
  # agents / defaultAgent / fallbackAgent / minQuotaPercent / promptFile / cwd: see nix/darwin.nix
};
```

It runs `agent-dispatch watch` as a kept-alive launchd user agent in the login
session (so it can read the Keychain and reach the user's Herdr server); the log
is `~/.local/state/agent-dispatch/agent-dispatch.log`. `herdr` and `quota-axi`
must be on the daemon's `path` (default: the user's and the system's Nix
profiles). Claude quota needs quota-axi's one-time Keychain grant
(`quota-axi --allow-keychain-prompt` from a desktop terminal).

## Persistent triggers

Agent Dispatch can create a requested task when a condition changes or an
event occurs. The existing dispatch consumer opens the agent and records
acceptance. Use Agent Wake for conditions an existing conversation is waiting on.

On macOS, declare rules in the app's nix-darwin module:

```nix
services.agent-dispatch.triggers = {
  disk-cleanup = {
    intervalSeconds = 60;
    taskTemplate = "<soma-task-id>";
    source = {
      type = "disk";
      path = "/System/Volumes/Data";
      below_bytes = 5000000000;
      step_bytes = 1000000000;
      rearm_bytes = 6000000000;
    };
  };
  weekly-review = {
    enable = false; # Configure and preview before enabling.
    taskTemplate = "<soma-task-id>";
    source = {
      type = "schedule";
      time = "09:00";
      timezone = "America/New_York";
      weekdays = [ 0 ]; # Monday is 0.
      catchup_seconds = 900;
    };
  };
};
```

`agent-dispatch trigger preview NAME` reports the current source reading
without writing state or contacting Soma. `trigger status NAME` shows
the last retained reading and task ID. `trigger run NAME` evaluates the
rule and may create a task. Outside Nix, set
`AGENT_DISPATCH_TRIGGER_FILE` to the path of a JSON object keyed by rule
name. Each value has `source` and `task_template`. Invoke `trigger run` with
your scheduler. Only run one installed rule per name on a host.

- A disk or command condition opens one incident. The same rule can fire
  again once the prior task is complete, canceled, removed, or its launch
  failed, and the check is clear. A reading between disk thresholds keeps
  the active incident.
- With optional `step_bytes`, a disk rule fires at or below each new
  positive level (5, 4, 3, 2 and 1 GB above). A single reading crossing
  several levels creates one task. While a task is open the lowest crossing
  waits. The next low reading after completion sends one follow-up. Reaching
  the rearm value resets the levels. State survives process restarts.
  Rex prefers Codex when quota permits and the title names no agent. Each
  alert has its own task and delivery receipt. The rule remembers its last
  32 incident IDs across recovery. It queues one prompt on the newest
  available Codex worker, including tabs moved to another Rex session.
  If none is available, normal dispatch starts one replacement. Claude
  supports initial prompts only. To include an existing cleanup conversation,
  use `agent-dispatch trigger remember RULE --task TASK_UUID` with its
  verified dispatch task ID. This changes only the rule's candidate list.
- A schedule fires once per local occurrence. It considers the most
  recent occurrence within its catch-up window. It skips nonexistent
  spring clock times and uses the first occurrence when the clock falls back.
- A `command` source takes `argv` and optionally `timeout_seconds` (default
  15). Reuse an installed, read-only check. The runner executes its argument
  vector directly. With `format = "exit-status"`, 0 means matched, 1 means
  clear, and other exit codes mean unavailable. With the default JSON
  format, print an object with `state` set to `matched`, `clear`, `hold`,
  `unavailable`, or `event`. An event also needs a stable string `id`.
  For workflow events, use the run and attempt IDs together. An unavailable
  reading never rearms a condition. Configure credentials through the check's
  own supported auth path.
- Task templates are live Soma task rows. Use a completed or canceled source
  row to keep the template out of ordinary dispatch. The runner copies its
  title, notes, body, links, tags, projects, and dependencies when present.
  New tasks use the dispatcher's configured logical date and start as High,
  AI, To Do, and Requested. Edit task instructions in Soma.
- The rule saves a pending creation intent before sending it. Retries use
  the same occurrence and target ID through Soma's policy-bound
  `/v1/rows/create` route. Soma records the source template and never edits an
  existing task during creation. Choose a new rule name when changing its hub
  or source type.
- Use the bundled `src/agent_dispatch/task_creation_policy.json` as the
  `agent-dispatch-tasks-v1` entry in Soma's service-owned
  `ROW_CREATION_POLICIES`. Add the exact `rows:create:agent-dispatch-tasks-v1:<revision>`
  grant alongside the normal dispatch scopes and enroll the consumer with
  that profile. Verify `/v1/session` advertises the current policy under
  `capabilities.rowCreation`. Never grant table-wide write access for triggers.
  A rejected creation is logged and the pending intent is retained for retry.

## Service setup (once per hub)

1. Catalog `tasks.dispatch` (select `Requested` / `Started` / `Failed`).
2. As the hub operator create the subscription:
   `POST /v1/subscriptions {"label": "Agent Dispatch", "sources": [{"table": "tasks", "columns": ["dispatch"]}], "start": "now"}`.
3. Add an enrollment profile with exactly these grants and redeploy the hub:
   `subscriptions:consume:<id>`, `tables:read:tasks` (the hub requires a
   whole-table read to consume a subscription),
   `tables:read:tasks:{id,updated_at,hub_at,dispatch,notes}`,
   `tables:patch:tasks:{dispatch,notes}`.
4. Enroll headlessly and approve the printed link:
   `soma login --profile <profile> --name "Agent Dispatch <machine>" --start <state>`,
   then `soma login --claim <state> --wait` prints the token once.
5. Store it in the Mac's login Keychain from the desktop session (ssh sessions
   cannot write the Keychain), passing it to `security -i` on stdin:
   `add-generic-password -A -U -s agent-dispatch -a hub -w <token>`. Then
   `launchctl kickstart -k gui/$(id -u)/com.alexmiller.agent-dispatch`.

A replacement Mac enrolls a new credential; revoke the old one at
`<hub>/login/devices`.

## Develop

`just test`, `just check`, `just fmt`; `just dev` runs the watcher and
`just run` one reconciliation pass with your `AGENT_DISPATCH_*` environment.
Tests drive the job against an in-process fake hub and a fake Herdr.

Run `REFLEX_REPO=<checkout> just test` to include the real Reflex occurrence-to-dispatch contract regression. It is skipped without the separate producer checkout.

Delivery phases live under the configured state directory. An agent started
without a task prompt is retained as blank when a startup-time edit holds work;
a later eligible request reuses it, including after a daemon restart. The task
and dependencies are checked after the idle wait, with a final row revision
check before delivery. Acknowledged prompts are never replayed. If a prompt's
acknowledgement is lost, delivery remains uncertain and Requested: inspect the
existing Herdr session and reconcile the Soma dispatch outcome using actual
evidence. Never clear the receipt or retry the prompt blindly. This avoids
replaying work whose delivery cannot be proven either way.

Only null/empty string (and list/JSON-array forms for dependencies) normalize as
empty scheduling fields. False, numeric zero, objects and other malformed values
remain held rather than being treated as absent.

Receipt writes synchronize the file, atomically rename it, then synchronize its
parent directory before permitting work delivery. The receipt namespace entry
is synchronized in the configured state directory too. macOS additionally uses
`F_FULLFSYNC` for these barriers; unsupported operations and I/O failures
propagate rather than silently weakening the protocol. No agent is created if
the initial blank receipt cannot pass its barriers. A failure after installing
an uncertain-delivery receipt leaves it pending, never automatically resent.

Ordering/failure-injection and process-restart tests verify software behavior,
not physical power-loss survival. Storage hardware/filesystem guarantees still
apply; Apple describes forced flushes as best effort. See Apple's
[fsync manual](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html)
and [storage guidance](https://developer.apple.com/documentation/xcode/reducing-disk-writes).

## Retry failed dispatches

Run `agent-dispatch retry-failed` on the dispatch host to preview the failed
explicit dispatches that can safely be handed back to the queue. Run
`agent-dispatch retry-failed --apply` to set those rows back to Requested; the
watch service performs the next attempt on the same task IDs.

The command requires a blank handoff receipt and a still-eligible row without
an existing session. An uncertain or delivered receipt, a missing receipt,
an automatic due-task failure, a hold, or a concurrent edit keeps the row out
of that run. The dispatcher still records Started only after the agent accepts
the prompt. A failed row remains in Soma with its failure details.

## Failure notifications

Configure `AGENT_DISPATCH_FAILURE_NOTIFICATION_COMMAND` as a JSON argv array
(Nix: `services.agent-dispatch.failureNotificationCommand`) to alert after a
task transitions to Failed. The command reads a short message with the Soma
task ID from stdin. Capture text, task titles and error details stay in Soma.
A command that reports an error or exceeds 45 seconds is logged. The Failed
task remains available for review and retry.

For grouped incident emails and missed-heartbeat alerts, configure
`AGENT_DISPATCH_HEALTHCHECK_URL_COMMAND` (Nix:
`services.agent-dispatch.healthcheckUrlCommand`). The command returns a
dedicated Healthchecks-compatible HTTPS ping URL. The watch loop reports
health about once a minute after it reconciles the queue. Open failed
dispatches and retries awaiting agent acknowledgement send a failure ping
with a count. A healthy pass sends a success
ping. Alert delivery and grouping are managed by the monitor. Configure its
timeout to allow for the time a surge of requests can spend starting agents.

## Native desktop sessions

Set `AGENT_DISPATCH_RUNTIME=core` (Nix: `services.agent-dispatch.runtime = "core"`)
and `AGENT_DISPATCH_HERDR_WORKSPACE` to an existing native space ID. Inspect
`herdr-app ls` or the core's `doc.get` document `herdr-app` to find that ID.
`AGENT_DISPATCH_CORE` selects the executable (default `herdr-core`). The default
runtime remains `tui` for existing installs.

Native dispatch starts an unparented, named terminal with the task ID label and
`herdr.space`, making it visible in the desktop app. Codex runs with `--no-daemon`.
The job waits for reported idle readiness and sends only if it is still idle.
Captures wait as Requested while native sign-in is missing. The daemon checks
the installed agent's native credential status before opening any tab and
rechecks queued tasks during its normal reconciliation (at most the long-poll
hold plus 30 seconds after sign-in). Sign in once with the installed agent
on this host, for example `codex login --device-auth` or `claude auth login`;
credentials remain agent-managed, never copied into this service.
Startup that is not ready also stays Requested and retains its blank receipt.
Only one unresolved startup per provider may hold the queue. Once a blank
Codex sign-in screen can use an externally restored login, its process restarts
in the same terminal and receives the prompt after reporting idle. Existing
sessions and uncertain prompt deliveries are never restarted or replayed.
Other startup dialogs stay visible for a person to resolve; they are never
force-prompted.
A send without a working acknowledgement retains `delivering` for operator
reconciliation, never automatic resend. A finished or mismatched named terminal
is refused. Existing TUI handoff receipts remain authoritative after switching.

On a phone connected over SSH/Mosh, `herdr-core` opens the native terminal picker;
`herdr-core attach <terminal-id>` attaches directly. Ctrl+\ detaches without
ending the agent. Phone and desktop attach to the same terminal, not copied
conversations. Native credentials/enrollment remain in the installed agents.

### Location checkpoints

Automatic due dispatch requires the hub's indexed stream reader. The owner advances
one metadata-only bootstrap page with `soma stream index <stream>` until `complete`
is true; `--reconcile` repeats inventory without invalidating checkpoints. The
existing records endpoint and exact stream read grant are used. An unready index
holds automatic work immediately. Dispatch retains a private `location.json` in
its configured state directory, containing a checkpoint, selected timestamp/zone
and pending future observations, with no coordinates or credentials. All pages
must complete before the cache is replaced; daemon and previews serialize access.
A server checkpoint reset or damaged cache rebuilds safely. A future phone timestamp
is retained and becomes eligible when the evaluation clock reaches it. Equal event
times use entry ID and array offset as deterministic ties. More than 10,000 distinct
future timestamps or 8 MB of state holds work with a capacity error instead of
silently dropping observations. A backward clock change only requires replay if
it makes the selected location future. Preview never activates automatic dispatch.
