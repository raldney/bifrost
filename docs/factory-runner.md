# The runner: `bifrost run`

`bifrost run` starts the clients you configured, one process at a time, over what the queue offers: pending reviews,
phases sent back, its own abandoned phases, then open ones. It never merges or pushes to a base branch; an approved
phase waits for your merge.

## Configure

In the user config (`$XDG_CONFIG_HOME/bifrost/config.toml`, or `BIFROST_USER_CONFIG`), never in a repository. Keep it
`0600`. No table for a repository means the runner is off for it.

```toml
[factory."/home/you/project"]
timeout_s = 3600                  # for each run
max_attempts = 3                  # failed runs of a phase before it is parked
max_runs = 10                     # processes one `bifrost run` may start
log_keep = 50                     # run logs kept
client_error_patterns = ["429", "not logged in"]
client_error_exit_codes = [75]

[factory."/home/you/project".impl]
command = ["your-client", "--print", "Implement phase {phase} in bifrost"]
family = "claude"

[factory."/home/you/project".fix]
command = ["your-client", "--print", "Fix review {review} of phase {phase}"]
family = "claude"

[factory."/home/you/project".rev]
command = ["other-client", "review {review}"]
family = "codex"
```

`command` is a list of arguments, run without a shell. There is no default command and no flag is added: what the client
may do without asking is your choice. `{phase}`, `{review}`, `{worktree}` and `{agent}` are filled in, and also go in
`BIFROST_PHASE`, `BIFROST_REVIEW`, `BIFROST_WORKTREE` and `BIFROST_AGENT`. Every client starts in the repository root;
use `{worktree}` to point it at the phase's worktree. The program is a name found in `PATH` or an absolute path that does
not go through the repository, links included.

The client's registration of `bifrost-server` must pass the environment on: `BIFROST_AGENT`, `BIFROST_FAMILY`,
`BIFROST_ONLY_PHASE`, `BIFROST_ROLE`, `BIFROST_RUN_TOKEN` and `BIFROST_DB`. If it does not, the runner stops: no
session registers the run within the deadline or, when the token arrives and `BIFROST_AGENT` is fixed in the
registration, the run registers as another agent. `BIFROST_ADMIN` is not passed on, and does nothing in a run.

## Run

Only you start it, at a terminal: without one, `run` and `run --reset` are refused (`RUN_NEEDS_OWNER`). `--dry-run`
works anywhere. To leave it running, use a terminal multiplexer such as `tmux`.

```bash
bifrost run --dry-run          # what would start and what is left out; starts and writes nothing
bifrost run                    # until the queue offers nothing, `max_runs`, a stop or a client failure
bifrost run --reset <phase>    # forgets the failed attempts of a parked phase
```

A run worked when an author asked for a new review, or a reviewer gave its verdict. Anything else is a failed attempt:
the phase is parked after `max_attempts`, or after the same failure twice in a row.

The runner stops, without counting against the phase, on a client failure: the program is not found, the exit code or
the log matches what you listed, the run registers as another agent, or no session registers it within 120 seconds or
before the run ends. It then exits with status 1.

A run that ends without having registered is a client failure whatever its exit status: without the token there was no
phase or role limit. What it may have done before ending stays, so check a new configuration with `max_runs = 1`.

Only one runner works on a repository at a time. A process started by a run cannot start another runner.

## Stop

- Ctrl+C, Ctrl+\, `SIGTERM`, `SIGHUP` or `SIGQUIT` to the runner.
- Create the stop file, `factory/stop` in the folder of the state database
  (`~/.local/state/bifrost/<name>-<hash>/` by default). The runner removes it once honoured. If it is there when you
  start, the runner refuses until you delete it.

Either way the client's process group gets `SIGTERM`, then `SIGKILL`, and the review a reviewer had claimed and not
decided goes back to the queue.

## Logs

One file per run under `factory/logs/`, mode `0600`, with the client's stdout and stderr. The oldest beyond `log_keep`
are deleted. A log holds whatever the client printed.

## Limits

- `SIGKILL` to the runner, or a power cut, leaves the client running. Kill it yourself; a review it had claimed comes
  back when the claim expires (2 hours).
- A process that leaves the client's process group (`setsid`) is out of reach, except a `bifrost-server` that registered
  the run.
- A signal that lands in the instant the client is being started can still leave it running.
- Spend is bounded by `max_runs` and `timeout_s`, not measured: bifrost does not see the client's usage.
- The log of one run has no size limit.
