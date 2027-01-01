# Changelog

All notable changes to `flok` are documented in this file.

## [Unreleased]

### Added

- `ai retire-identity --stopped-only` refuses instead of stopping anything when a session still runs under the name.

## [0.12.0] - 2026-12-31

### Added

- `ai --restart-headless -X NAME` can resume an idle Codex thread in the shared service while preserving the session's relaunch policy.
- New Codex terminal sessions open a Beads board in a lower tmux pane when the launcher is available. Disable it with `[codex_companion] enabled = false`, or set a host override under `[codex_companion.hosts.<host>]`.

### Fixed

- A session whose boot relaunch failed, or was cut off by a second reboot, is tried again at the next boot instead of being kept down.
- The boot relaunch no longer refuses a recorded session whose name holds a repo alias word, such as a firstmate session whose role segment is also a registered alias.
- The remote launcher of `-R` keeps colour on its own lines when your terminal shows colour.

## [0.11.0] - 2026-12-30

### Added

- `ai sessions list` can show the machine host group from your own `[session_peers] command`, `[session_relaunch.publish] enabled = false` stops a host publishing to Git, and the new `ai sessions reconcile` corrects local session records. The background timer now runs it and is installed on every macOS and Linux host.

### Changed

- The default session-name pool includes more English first names and excludes common CLI terms.

### Fixed

- On Linux, `ai cdp start` no longer picks an X11 socket file that no server listens on when `DISPLAY` is unset.
- `ai locate-session` no longer reports another session's heartbeat as the asked session's state, no longer prints a fleet tool's raw error output, and its `--json` answer adds `freshness` and `liveness_reading`.

## [0.10.0] - 2026-12-30

- Initial clean public release of `flok` (`ai-cli-utils`).

### Added

- Support managed Codex restarts with pinned threads, publisher and idle proof, and replacement verification. Restarts refuse when required host evidence is unavailable.
- `ai locate-session`, the session lists and the reconcile step find sessions that live in T3 Code, and each such row carries a link that opens the session.
