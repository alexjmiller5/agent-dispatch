# Agent Dispatch

Sends a task straight to an AI coding agent. Mark a Soma `tasks` row with
`dispatch = Requested` (Synapse does it for a capture whose `$` context is
exactly `agent`) and, within about a second, an always-on Mac opens a new
[Herdr](https://github.com/ogulcancelik/herdr) tab, starts an agent there and
hands it the task. The row moves to `Started`, or to `Failed` with the reason
appended to its notes.

The hub never connects to the Mac: the job holds an outbound long poll on a hub
subscription (`durable-pull-v1`) over `tasks.dispatch`.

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

## Which agent

1. An alias named in the title wins (whole words, longest first, no quota
   check). Built-in table: `opus` -> Claude `claude-opus-5-5`, `sonnet` ->
   `claude-sonnet-5`, `fable 5.1` -> `claude-fable-5-1`, `codex` -> Codex at
   medium reasoning effort (its configured model).
2. Otherwise the default agent (`opus`) when [quota-axi](https://github.com/kunchenguid/quota-axi)
   shows its provider at or above `minQuotaPercent` (1), else the fallback
   (`codex`) by the same test.
3. Neither: `Failed`, with both providers' numbers in the note.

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
