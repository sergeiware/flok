---
name: run-flok
description: Run the flok CLI (alias ai) from this checkout in a throwaway home and check its output. Use to run or verify a change to any command.
---

# Run flok

`flok` and `ai` on PATH are the installed copy, so running them does not test your branch. Run the
module from this checkout instead. A private home keeps your real sessions, config and state out.

## Launch

```bash
uv sync
D=$(mktemp -d)
flok_here() {
  HOME=$D XDG_CONFIG_HOME=$D/config XDG_STATE_HOME=$D/state XDG_CACHE_HOME=$D/cache \
    XDG_DATA_HOME=$D/data PYTHONPATH=$PWD/src .venv/bin/python -m ai_cli.main "$@"
}
```

## Check

```bash
flok_here --version
flok_here sessions list
flok_here sessions list --json
flok_here locate-session nobody
```

- `--version` prints the package version.
- In a fresh home, `sessions list` prints `no sessions recorded` and `--json` prints `[]`. Both exit 0.
- `locate-session nobody` prints `no session holds nobody` and exits 1.
- Then run the command you changed, with an input that should work and one that should fail. Check
  the exit status as well as the text. `flok_here COMMAND -h` lists its options.

## Limits

- `ps` reads the real process table even in a private home. List with it, but do not run `ps clean`.
- `c`, `g`, `p` and `cx` start a real agent in tmux and use its quota. Start one only when the change
  is in the launch path, with `-t` for a throwaway session, and end it afterwards.
