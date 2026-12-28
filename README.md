# WSL System Guard

> **Archived project (23 Dec 2026).** This work is now part of the **ops-automation** project. Its key notes are in `UNIFIED_STATE.md` (branch `claude/agent-work-import`) in tom-stening/ops-automation, section "Folded projects".
> Start new work there. This repo is kept as it is; nothing was deleted.

WSL System Guard is a host-level daemon that monitors memory and swap pressure
for the whole WSL environment and propagates pressure events to all discovered
git repositories.

## Why this exists

Repo-local crash prevention is helpful but not universal. This daemon runs
outside any single project, so every repo can rely on one neutral monitor.

## Features

- System-wide monitoring from `/proc/meminfo`
- Repository discovery under configured scan roots
- Per-repo state fan-out to `.git/wsl-system-guard-state.json`
- Optional repo hook execution via `.wsl-system-guard-action`
- User-level systemd service support
- Zero runtime dependencies (stdlib only)

## Install

```bash
bash scripts/install.sh
```

This copies the guard to `~/.local/share/wsl-system-guard` (no pip needed) and
starts the service. Run it again after pulling a new version; it keeps your
config and restarts the service.

Then verify:

```bash
systemctl --user status wsl-system-guard.service
journalctl --user -u wsl-system-guard.service -f
```

## Configuration

Default config path:

```text
~/.config/wsl-system-guard/config.json
```

Important keys:

- `scan_roots`: directories to search for git repositories
- `warn_available_mb`: warning threshold for free memory
- `critical_available_mb`: critical threshold for free memory
- `warn_swap_pct`: warning threshold for swap usage
- `critical_swap_pct`: critical threshold for swap usage
- `event_cooldown_s`: shortest gap between hook runs in one repo (a warning that turns critical runs the hook straight away)
- `max_events_mb`: size at which `events.jsonl` moves to `events.jsonl.1`, replacing the older one (0 turns this off)

## Repo contract

If a repository has an executable script at `.wsl-system-guard-action`, the guard
will call it on warning and critical events. The script's `#!` line picks the
interpreter; without one, or if the file isn't executable, it runs with `sh`.
A hook that fails, or that is stopped for running longer than
`repo_action_timeout_s`, is reported in the service's journal.

```bash
.wsl-system-guard-action <level>
```

Environment variables exposed:

- `WSL_GUARD_LEVEL`
- `WSL_GUARD_AVAILABLE_MB`
- `WSL_GUARD_SWAP_PERCENT`
- `WSL_GUARD_EVENT_TIME`

See `examples/repo-hook.sh`.

The guard also writes the current level to `.git/wsl-system-guard-state.json`. When
pressure ends it sets the level back to `normal`, without running the script.

## One-shot mode

```bash
python3 -m wsl_system_guard.daemon --once
```

## CI and release

- CI runs on push and pull requests using Python 3.10 to 3.12.
- Tagged releases in the form vX.Y.Z automatically build and publish release artifacts.
