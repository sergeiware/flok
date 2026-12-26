---
title: Detached Codex sessions without a terminal UI
category: design
tags: [design, codex, session-script, remote-control]
status: ACTIVE
template_version: "design-1.0.0"
---

<!-- doc:region name="overview" kind="replaceable" -->

# Detached Codex sessions without a terminal UI

Codex keeps one shared app-server daemon per user. With remote control on, every client signed in
to the account, on a phone, in the desktop app or on another host, can read and prompt a thread
that runs there. A supervised `ai cx` session ran its thread in a private app-server behind the
terminal UI, so those clients showed it as open elsewhere and could not prompt it.

A session started with `ai cx NAME --detached` now runs with no terminal UI. Its thread lives in
the shared daemon, and a small driver process stands where the terminal UI stood. An attached
launch keeps the terminal UI.

Scope: supervised (tmux) sessions on Linux and macOS. Windows keeps the terminal UI, because the
daemon is reached over a Unix socket.

## Which mode a launch takes

- `--detached` means headless. `-y`/`--tui REASON` with it keeps the terminal UI, and the reason
  goes to the launch log.
- `[codex.headless] enabled = false` turns the default off. It is read at every start.
- A live session keeps the mode its script was started with, and a restart or a boot relaunch the
  mode its launch recipe records (`codex_headless`), so a terminal session is not changed under the
  person who uses it.
- Before each start the session script runs `ai internal codex-headless-check`. When the daemon does
  not answer, or the launch carries an option only the terminal UI takes, it prints the reason
  and the script starts the terminal UI exactly as an attached launch does.

The options a headless session takes are `-m`, `-c`, `--sandbox`, `--ask-for-approval`,
`--dangerously-bypass-approvals-and-sandbox` and one prompt.

## The driver

The code is `src/ai_cli/codex_headless.py`. The launch trampoline reserves the slot record as
before and then execs the driver instead of Codex, so the recorded writer, the heartbeat, the run
generation and the restart path see the same process as with the terminal UI. The driver:

1. Connects to the daemon and resumes the slot's recorded thread by id, or starts a new one. It
   never looks a thread up by name.
2. Passes the directory, model, sandbox, approval policy and configuration, and reads the
   effective values back from the answer. If the thread, the directory, the sandbox or the
   approval policy differs, it stops before any turn.
   The policy gateway of an attached launch is not used here: it guards a private app-server, and
   a headless session has none.
3. Confirms the slot with the exact thread id, through a child process that runs the same
   confirm action as the `SessionStart` hook. The slot is `live-only` until the first turn has
   finished, because Codex saves the rollout then; the driver confirms it a second time with the
   rollout, and from then on a later launch can resume the thread.
4. Records the pane for the thread id, and sets the thread's name.
5. Turns text typed into the pane into prompts and shows the thread's messages and commands. Text
   sent while a turn runs steers that turn.

A pasted block is one prompt: an Enter counts once the input has been quiet for a moment, and
never inside a bracketed paste. The pane takes `/compact`, `/goal TEXT`, `/goal clear`,
`/rename NAME` and `/quit`; Ctrl+C interrupts the running turn.
`/quit` closes the driver as it closes the terminal UI: the session script then starts it again on the
same thread unless Ctrl+C is pressed.

If the daemon goes away the driver connects again, with growing pauses, and resumes the same
thread; prompts typed meanwhile are sent then. Ending the session ends only the driver. The daemon
and its other threads are left alone.

The driver never answers a request for approval or input. It says in the pane that another client
has to.

### Session variables

The daemon serves every session, so a command that a thread runs inherits the daemon's
environment. The driver sets the session's own variables for its thread through
`shell_environment_policy.set`: the `AI_` and `BEADS_` families, the tmux pane, the virtual
environment, `PATH` and a few single names. A thread's configuration is stored and can be shown by
a client, so a variable whose name suggests a secret, a URL that carries a password and the
launcher's own `AI_CLI_` variables are never passed.

Hooks do not get these variables: Codex starts them with the daemon's environment, and they have to
find the session from the `session_id` in their input. For them the driver writes the same variables to
`codex-threads/<thread id>.env` in the state directory, one `NAME=value` per line, and removes the
file when the session ends. `AI_CODEX_DRIVER_PID` in it is the driver's process; when that process
is gone, the file is stale and must not be used.

## The notification publisher's view

The [notification publisher](codex-notification-publisher.md) expects an app-server that belongs to
one session, is the trampoline's child and holds one thread. The shared daemon is none of these.
For a headless session the engine is therefore `src/ai_cli/codex_thread_view.py`, a child process
that listens on the publisher's socket and forwards to the daemon.

It reads the session's thread from the slot record, for this launch only, and then:

- answers `thread/loaded/list` with that thread, or with nothing while it is not loaded;
- forwards a request that names that thread, and the requests that name none and change nothing
  (`initialize`, `account/read`, `account/rateLimits/read`);
- refuses every other request, `thread/start` included;
- passes on only the notifications that name that thread.

The publisher contract does not change.

<!-- /doc:region -->
