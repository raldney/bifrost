# Terminal UI

*Watch the realms from one window.*

`bifrost tui` opens a full-screen app over every bifrost project on this machine: the phase queue, the reviews
waiting and their verdicts, the agents connected, the durable memory, the event log, the repository docs,
the Second Brain vault, and the Dashboard. The owner can act from
it: claim a review, grant returns, acknowledge a verdict, sync the plan, and merge or abandon a phase. Reads
never create a file or a directory; writes go through the same core functions as the CLI, and only for a project
that already has a database.

## Install and start

```bash
uv sync --extra tui                          # Textual 8.2.8, only for the TUI
bifrost tui                                  # every project in the state root
bifrost tui --project sindipay --theme neutral
```

Without the extra, `bifrost tui` prints the install command and exits with status 1. Stdin and stdout must be
a terminal; otherwise it exits with status 1 and a message. `--project` takes the project's name or id, and an
unknown one exits with status 1 before anything opens.

## Layout

Wide (100 columns and more): the projects on the left, the tabs on the right, the event strip at the bottom.
From 80 to 99 columns the project list is a picker (`p`). Below 100 columns the strip is hidden, and the Events
tab shows the same events. Below **60×16** the app shows `terminal too small (needs 60x16)` and nothing else;
it restores its state when the window grows again.

Each tab shows its own states: loading, empty (with the command that fills it, such as `bifrost plan sync`),
an error with the core's message, and "not initialized" for a project without a database. A database that
cannot be read shows `disconnected` and the app keeps retrying.

## Keys

| Key | Tab | What it does |
|---|---|---|
| `enter` | queue, reviews | open the phase: its card, blockers, touches and last review (`esc` returns) |
| `/` | queue, docs, brain | filter the queue by id, title or lane; the docs tree by title or path; FTS5 search in brain (`esc` clears) |
| `h` | queue | show or hide the history: merged, dropped and abandoned phases (hidden by default) |
| `d` | any | jump to the Dashboard tab |
| `v` | brain, dash | toggle scope between the current project and all projects |
| `n` | brain | open the modal to create a new vault note |
| `i` | brain | cycle note kind filter (`all`, `decision`, `pitfall`, `meeting`, `note`) |
| `enter` | docs | show the selected document; after a filter, `enter` hands the keys back to the tree |
| `enter` | dash | jump directly to the selected review, queue phase, or project |
| `r` | docs, brain, dash, agents | reload docs, reindex the brain vault, reload dash stats and multi-project pulse, or ask the MCP clients again |
| `f` | docs | jump to the unit's phase in the queue (a unit with a phase id only) |
| `o` | phase | open the phase's document in the Docs tab (`esc` closes the phase first) |
| `c` | reviews | claim the review as the reviewing agent (`BIFROST_AGENT`, editable); `enter` confirms |
| `k` | reviews | acknowledge the verdict on a review, as its author; `enter` confirms |
| `g` | queue | grant returns on the phase (`--n`, default 1); `enter` confirms |
| `m` | queue | merge an `APPROVED` phase: the same checks as `bifrost merge`, then the owner's modal; only `y` merges. A critical phase first asks for its id, typed exactly |
| `a` | queue | abandon the phase with a reason; only `y` abandons |
| `o` | agents | connect the MCP client under the cursor to this project's repository (agent id editable); `enter` confirms |
| `x` | agents | disconnect the MCP client under the cursor; `enter` confirms |
| `N` | any | new project from a task: the directory, a title and the task; `ctrl+s` creates ([below](#a-new-project-from-a-task)) |
| `s` | any | sync the queue with the plan (units folder and integration branch); `enter` confirms |
| `p` | any, under 80 columns | show or hide the project picker |
| `t` | any | switch the theme between `nordic` and `neutral` |
| `?` | any | the keys above, read from the app's own bindings |
| `q` | any | quit |

Every write shows the exact effect and the equivalent CLI line before it runs. A key that cannot run says why
(for example, `m` on a phase that is not `APPROVED`). A refused write changes nothing. The owner's modal answers
only to `y`; `n` or `esc` cancels, and quitting while it is open cancels too.

A critical phase (its own `critical` flag, or a critical path in its approved review) gets a stronger modal for
`m`: the owner types the phase id exactly, presses `enter` to end the field, then `y`. An empty or different id
keeps the modal open and says what to type. The CLI line of a critical merge has `--user-ok`.

## A new project from a task

`N` (capital) opens a form that creates a project without leaving the TUI. It works with no project on the
machine yet, where the projects list says so.

| Field | What goes there |
|---|---|
| Directory | the git repository to work in; it starts as the directory the TUI was opened in |
| Title | a short title of the task |
| Task | what must be done, in as many lines as it takes: it becomes the text of the unit |
| Integration branch | empty means the branch the repository is on |
| Files the task may change | patterns such as `src/**, tests/**`; empty means the whole repository |

`ctrl+s` then does, in that repository, what `bifrost init`, writing a unit and `bifrost plan sync` do by hand:

1. creates `.bifrost/config.toml` and the `.gitignore` line, when the repository has none;
2. writes the task as a unit (`docs/plans/units/ut-<n>.md`, or the folder that already holds your units), and
   the common rules file `_common.md` when there is none;
3. commits exactly those files, with nothing else of yours, and does **not** push;
4. puts the unit in the queue and selects the project.

The form shows the terminal command that does the same (`bifrost new`). On a directory that already is a
project, the task is added to its queue as one more unit. A directory that is not a git repository, or a missing
title or task, is said in the form and nothing is written. A repository with no `origin`, or an integration
branch that is not published yet, is created all the same and warned about: agents need both before they start.
After this, connect the agents on the Agents tab (`o`).

## Agents tab: sessions and MCP clients

The tab has two lists. On top, the agent sessions connected to the project right now. Under **MCP clients**,
every client bifrost can register itself in: Claude Code (`claude`), Gemini CLI (`gemini`), Codex (`codex`,
OpenAI's GPT models), `agy` and `opencode`. Each row says whether bifrost is `connected` in that client for the
selected project's repository, `not connected`, or the client is `not installed` on this machine.

- The clients are asked when the tab is first shown for a project (each client's own command line runs, as in
  `bifrost doctor`), again after a connect or disconnect, and with `r`. Nothing is asked on the other tabs.
- `o` connects the client under the cursor: the same registration as `bifrost connect --client C --agent ID`.
  The dialog proposes the agent id the client already has, or its default (`claude-1`, `gemini-1`, `codex-1`).
  `x` removes the registration, like `bifrost disconnect --client C`.
- Claude Code keeps one registration per repository. Gemini CLI, Codex, `agy` and `opencode` keep **one for
  the whole machine**: connecting a repository there replaces the one connected before, and the dialog says so.
- Claude Code and Codex print what they saved, so a registration that points to another repository shows as
  `not connected` with `registered for another repository`. Gemini CLI and `agy` only list their servers: the
  row says `connected` and that the repository cannot be told.
- Connecting needs the project's repository, not its state database: a project that is only in
  `projects.toml` can be connected too.
- A session of the client that is already open does not see the change: start a new one.

## The queue: groups of next action

The queue lists the phases in groups, in the order of what needs doing next. Each group has a header row with
its count (`review · 3`); a header row is not a phase, so `m`, `a`, `g` and `enter` on it say so and do nothing.

1. **approved**: waiting for the owner's merge; the oldest approval first.
2. **review**: in review or with changes requested; the oldest request first.
3. **working**: a phase an agent started; the oldest start first.
4. **ready**: no pending blocker; by priority, then by how many live phases it unblocks (directly or through
   others), then by id.
5. **blocked**: waits for a pending blocker, or its last verdict is `blocked`; the fewest pending blockers
   first, then by priority, then by id.
6. **merged**, then **dropped/abandoned**: hidden. The header says `(h to show)`; `h` shows them, and then
   `(h to hide)`. Within them, the merged phases are the most recent first.

A filter (`/`) keeps the groups: a group with no match is left out, and the order of the rest does not change.
The cursor stays on its phase across a reload and across `h`. Pending blockers and unblocked counts come from
the whole queue, so a filter cannot change them. A phase whose status is not one of the core's is shown in a
last group, `other`, and never hides the rest of the queue.

## Docs tab

The Docs tab browses the repository's plans, units, specs, decisions and runbooks, and reads them. It is the
only tab that reads files, not the database, and it writes nothing: no file, no database, no cache in the repository.

- **What is listed.** The `[docs]` globs of `.bifrost/config.toml` (repository-relative; the defaults are in section 10).
  Grouped as Plans, Units, Specs, Decisions and Runbooks, each with its count. A file that resolves outside the
  repository (a symlink) is not listed.
- **Titles.** The front matter `title`, else the first `# ` heading outside a code block, else the file name.
  A broken front matter does not hide the document.
- **Header.** The path, then `status`, `owner` and `updated_at` when the front matter gives them.
- **Reading.** The body without the front matter, rendered as Markdown. A file over 1 MB is not shown; a path
  outside the repository (`..` or a symlink) is refused; bytes that are not UTF-8 are refused.
- **Units and phases.** A unit shows its phase id. From the phase screen, `o` opens the unit that defines the
  phase; from a unit, `f` goes to the phase in the queue. A phase that is not in the queue says so.
- **Unknown repository.** The tab says so and lists nothing; the project's registry entry (above) names the path.
- **Narrow terminals.** Below 80 columns the tree is a short strip above the text; every row stays reachable.
- **Theme.** `nordic` labels it `Eddas · docs` with the rune ᚨ (ansuz, the spoken and written word: the Eddas are
  lore set down in writing); `neutral` labels it `Docs` with no rune.

## Brain tab

The Brain tab browses your private [Second Brain](second-brain.md) vault without leaving the TUI:
FTS5 search (`/`), kind cycling (`i`), project vs. all-projects scope (`v`), full reindex (`r`), and a modal
to create new notes (`n`). `nordic` labels it `Mimir · brain` with the rune `ᛗ`; `neutral` labels it `Brain`.

## Dashboard tab

The Dashboard tab answers *"what needs my attention right now?"* in one screen (`d` jumps to it from any tab):

- **KPI strip**: progress bar (`merged/alive`), pending reviews, approved merges, blocked phases, online
  agents, durable memory count, and 7-day Second Brain note count.
- **Needs Attention**: actionable items sorted by urgency (`REVIEW` critical → `REVIEW` → `MERGE` → `CHANGES`
  → `BLOCKED` / `ABANDONED`). `enter` jumps straight to the corresponding review or queue phase.
- **Agents & Stats**: live sessions combined with read-only `core.stats` (`MRG`, `RET/P`, `BLK`).
- **Multi-project pulse (`v`)**: switches between the selected project and all initialized projects on the
  machine; `enter` selects that project and opens its queue.
- **Layout & theme**: 2 columns from 100 columns wide, stacked below 100, and compact on the `60×16` floor.
  `nordic` labels it `Yggdrasil · dash` with the rune `ᛇ`; `neutral` labels it `Dash`.

## Themes

- `nordic` (default) uses the saga names next to the technical ones (`Norns · queue`), and the Norse effects below.
- `neutral` uses the technical names only, with a low-chroma palette and none of the effects.

The theme comes from, in order: `NO_COLOR` or `TERM=dumb` (forces `neutral` with ASCII glyphs, and `t` does
nothing), then `--theme`, then `tui.toml`, then `nordic`.

```toml
# ~/.config/bifrost/tui.toml (every key optional)
[tui]
theme = "neutral"        # nordic | neutral
poll_interval = 1.0      # seconds between two reads of the event log (positive number)
```

### Your own colors

The same file takes your colors. It is yours alone: it lives in your home, outside every repository, so
nothing is shared with the other users of a project and there is nothing to ignore in git. Without the keys
below (or without the file) both themes look exactly as they ship.

```toml
[tui]
palette = "dracula"      # a ready-made palette; the only one so far

[tui.colors]             # your own, key by key; each one goes over the palette
primary = "#BD93F9"
background = "#282A36"
```

- `palette` sets all the colors at once. `[tui.colors]` changes only the keys it names, over the palette when
  there is one and over the theme's own colors when there is not.
- The keys are `primary`, `secondary`, `accent`, `warning`, `error`, `success`, `foreground`, `background`,
  `surface`, `panel`, and the Bifröst bar's `bridge-red`, `bridge-green`, `bridge-blue`, `bridge-unlit` and
  `bridge-sweep`. A color is written `"#RRGGBB"`.
- The colors apply to both themes: `t` still switches the names and the Norse effects, not your colors. A light
  `background` makes the theme a light one, so the text shades follow.
- `NO_COLOR` and `TERM=dumb` still win: they drop the colors.
- An unknown palette, an unknown key or a value that is not `"#RRGGBB"` is an error (`TUI_CONFIG_INVALID`) that
  names the file and the key; nothing is ignored silently.

## Norse effects (nordic only)

`nordic` adds these to the saga names. Every one is drawn only in `nordic`: `neutral`, `NO_COLOR`, `TERM=dumb`
and ASCII-only output draw none of them. Each effect repeats a word that is already on screen, so nothing is
lost when it is off.

- **Bifröst bar**: one line under the header, in the banner's three bands (red, green, blue). Its filled part is
  the share of merged phases of the selected project, with the count at the end (`7/12 crossed`); the rest is
  dotted. A project with no phases shows an unlit bar and no count. Hidden in `neutral`.
- **Header**: from 80 columns, a rune band flanks the title: `ᚠᚢᚦᚨᚱᚲ ᛒ bifrost ᚲᚱᚨᚦᚢᚠ`. Below 80, `ᛒ bifrost`.
- **Panels**: a double border around the projects list and around each tab's content, with a rune before each
  border title: projects ᚱ (raidho, the road), queue ᚾ (naudiz, need), reviews ᛏ (tiwaz, judgement), agents
  ᛉ (algiz, the watch), memory ᛟ (othala, what is kept), events ᚷ (gebo, the exchange), docs ᚨ (ansuz, the word),
  brain ᛗ (mannaz, memory/mind), dash ᛇ (eihwaz, Yggdrasil). The frames need 80×20;
  below that the panels keep their thin borders.
- **Heimdall's watch**: the header counts the connected agents: `ᛉ 3 watching`. `neutral` says `3 agents`.
- **Gjallarhorn**: when a poll brings a review that was not waiting, or a phase that just merged, the bar
  shimmers once, for about 600 ms. No timer runs otherwise, and the owner's own reloads after a write do not
  shimmer.
- **The arc**: above the queue's empty text, a three-band arc of three lines, from 80×24. The text itself does
  not change.

They turn off in four ways. `t` switches to `neutral` at runtime. `--theme neutral` and `theme = "neutral"` in
`tui.toml` choose it at start. `NO_COLOR` (set at all) or `TERM=dumb` force it, with ASCII glyphs. And
`BIFROST_REDUCED_MOTION` (set at all) removes the motion only: the shimmer. The bar, the frames, the arc and the
runes stay, since none of them moves.

Status glyphs always come with a word in the table and the detail view, so the meaning does not depend on
color. Without Unicode, `NO_COLOR` and `TERM=dumb` give the ASCII set: `o` ready, `*` working, `~` in review,
`<` changes requested, `^` approved, `x` blocked, `!` abandoned, `+` merged, `.` dropped.

The phase detail also shows the gate evidence of the last review (each check's command, exit code and
duration, and removed tests) and a note when a phase in progress is stalled.

## Projects

A project is a folder under the state root (`$XDG_STATE_HOME/bifrost/`, else `~/.local/state/bifrost/`) that
holds a `state.db`. Its repository is recovered from
the database; a project whose repository cannot be found is still listed, and its git actions are disabled.
To name a repository explicitly, or to list a project that has no database yet, use the registry
`~/.config/bifrost/projects.toml`:

```toml
[projects.sindipay-1a2b3c4d]        # the folder name: sets or overrides the repository path
path = "/home/me/code/sindipay"

[projects.extrator]                 # no folder yet: shown as "not initialized", nothing is created
path = "/home/me/code/extrator"
```

`path` is required and must be a string. A path that does not exist is ignored. An invalid file shows an error
notice with `REGISTRY_INVALID`, and the app starts with no projects listed.

## Terminal requirements

- A terminal on stdin and stdout (a TTY), not a pipe or a script.
- UTF-8, for the glyphs and the rune. Without it, use `NO_COLOR=1`, which switches to the ASCII set.
- At least 60 columns and 16 rows.

Checked in a pseudo-terminal (the smoke run). Other terminal emulators, tmux and SSH are not verified. Wide
characters are cut by display width in the unit tests; they are not checked in a rendered screen.
