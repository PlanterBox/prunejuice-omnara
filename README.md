# prunejuice-omnara

A [PruneJuice](https://github.com/PlanterBox/prunejuice) plugin named `omnara`. `prj omnara sync` mirrors a
PruneJuice-registered project wiki (a folder of markdown) **one way** into an [Omnara](https://omnara.com)
Memory store. It is a dry run unless you pass `--write`. The wiki stays the source of truth; nothing is ever
copied back.

## Install

Plugins install alongside `prj` (this replaces the old `omnara-wiki-sync` command, which is gone):

```bash
uv tool install --editable <prunejuice repo> --with-editable <this repo>
```

Then enable it for a team by adding `"omnara"` to `teams.<team>.plugins` in the catalog (`prj plugins` shows
whether it loaded). Needs `wiki` on PATH, and an Omnara token in `$OMNARA_TOKEN` or the `token` key of
`~/.config/omnara/config.json`.

Set the destination once per team (or per project with `--project <slug>`):

```bash
prj prop set omnara.org org_...          --team <team>
prj prop set omnara.project proj_...     --team <team>
prj prop set omnara.store <store-name>   --team <team>
```

The `org_id`/`project_id` in the Omnara config file are deliberately never used.

## Use

The scope is prj's own: the current directory, or `--team T`, `--project P`, `--cwd PATH`. This is a prj
plugin, so it always needs a registered team or project (with `omnara` in its `plugins`); outside one, prj
core refuses with exit 1 before the plugin runs, even if `--wiki`, `--org`, `--omnara-project` and `--store`
are all given (the old standalone tool returned 2 there). Flags must be spelled out in full: abbreviations
such as `--writ` are rejected with exit 2.

```bash
prj omnara status                              # destination (with org/project names), token, manifests
prj omnara status --offline                    # the same without any network call
prj omnara sync                                # dry run: show the plan
prj omnara sync --create-store --write         # first sync
prj omnara sync --write                        # later syncs
prj omnara sync --write --prune                # also remove deleted pages
prj omnara sync --team planterbox --json
```

Before writing, `wiki lint` must report no errors (these include secret-shaped and deny-list content).
There is no bypass.

`prj omnara status` writes nothing. It shows the resolved wiki and destination, the API base, *where* the
token comes from (`OMNARA_TOKEN` or the config file; never its value), and the manifests recorded for the
wiki (path, store id, file count) or that there are none. Exit 0 when a sync could start, 1 when something is
missing (`--json` for a machine-readable form, with the names under `names`).

The destination line shows the org and project display names next to their ids:

```
destination: org PlanterBox (org_sdq3...)  project prunejuice (proj_agq5...)  store planterbox-wiki
```

Getting them takes two read-only requests (`GET /orgs` and `GET /orgs/<org>/projects/<project>`), one
attempt each, made only when the token and destination are known. `--offline` skips them and shows the ids
alone. A lookup that fails (network, auth, an unknown project, an org the token cannot see, a name that is
not safe to print) is a `warning:` line and leaves the name out. It never changes the exit code.

### `sync` flags

| Flag | Meaning |
|---|---|
| `--wiki DIR` | Mirror this directory instead of the wiki of the prj scope. Unless it is the wiki prj reports, `--org`, `--omnara-project` and `--store` are all required |
| `--org`, `--omnara-project`, `--store` | Override `omnara.org`, `omnara.project`, `omnara.store` |
| `--create-store` | Create a missing store, with agent access `read` |
| `--include-raw` | Also mirror `raw/` (verbatim source documents) |
| `--write` | Apply the plan |
| `--force` | Take over: overwrite files changed remotely or not uploaded by us, which makes them ours |
| `--prune` | Delete files we uploaded that are gone from the wiki |
| `--json` | Print one JSON object |

Differences from the old `omnara-wiki-sync`: `--path` is gone (prj's `--team`/`--project`/`--cwd` select the
scope, and the wiki and properties come from prj in-process, not from `prj which`); the Omnara project flag
is `--omnara-project` because `--project` now selects a prj project. A scope that sees more than one wiki is
refused (pick a project that has one, or pass `--wiki` with the three destination flags) rather than
guessing.

### Exit codes

The old tool's codes are kept; they do not collide with prj core's (0 ok, 1 failure, 2 usage).

| Exit | Meaning |
|---|---|
| 0 | In sync, or fully applied |
| 1 | Changes pending (dry run), or conflicts, stale or oversize files remain |
| 2 | Refused (lint findings, also in a dry run; missing destination or store; no or several wikis) or bad usage |
| 3 | API, auth or tooling failure, including `wiki lint` not working and an unwritable state directory. Confirmed uploads are recorded; run again to resume |

`$OMNARA_API` overrides `https://api.omnara.com/v1` (https required, except loopback). Text-mode error
messages go to stderr; `--json` carries them in the object.

## What is synced

`SCHEMA.md`, `index.md`, `log.md` and the `.md` files under `entities/`, `concepts/`, `comparisons/`,
`queries/` and `decisions/`, at the same relative paths.

Never synced: `_archive/`, hidden files and folders, non-`.md` files, symlinks, `node_modules/`, `venv/`,
`__pycache__/`, and `raw/` without `--include-raw`. Other `.md` files are listed in a warning.

## Conflicts, stale and unmanaged files

A manifest in `${XDG_STATE_HOME:-~/.local/state}/prunejuice-omnara/<store-id>.json` records what this
tool uploaded, and only uploads the API confirmed. It ties the store to one wiki directory; syncing
another directory into it is refused.

**Resuming.** Run the same command again. Confirmed uploads stay ours. An upload whose answer was lost is
not claimed, even if it arrived, because matching content does not prove who wrote it: the file then shows
as `unchanged (not uploaded by us)`, or as a conflict if you edited the page since. Use `--force` to take
it over.

**`--prune` only ever deletes files this tool uploaded.**

- **unchanged, "not uploaded by us"**: the remote file is identical to the wiki but we have no confirmed
  upload of it. Nothing is done, and it is never pruned. A retried upload that finds the content already
  there is reported the same way.
- **conflict**: the remote file differs from the wiki and is not what we last uploaded. Skipped.
- **stale**: we uploaded it and it is gone from the wiki. Deleted only with `--prune`, and only if nobody
  changed it remotely. `--force` does not override that.
- **unmanaged**: other remote files we never uploaded. Counted and left alone, always.
- Manifest entries under `raw/` are left alone, and never pruned, without `--include-raw`.

`--force` is the explicit takeover. It uploads over every conflicting or "not uploaded by us" file that
the wiki also has (identical ones too), which makes them ours and therefore prunable later. It is how you
recover from a lost manifest (deleted state, another machine). Check the dry run with `--force` first.
Files that are no longer in the wiki cannot be recovered this way; they stay unmanaged.

If creating the store gets an ambiguous answer, the run stops before uploading; run it again and review
the plan.

## Layout and adding an action

| Module | Role |
|---|---|
| `__init__.py` | The plugin hooks: `property_keys`, `register_commands`, `agents_md_section` |
| `commands.py` | Thin `configure_<x>` / `run_<x>` pairs: flags, printing, exit codes |
| `api.py` | The shared Omnara client (stores, files, retries) and credential lookup |
| `sync.py` | The sync engine: wiki scan, lint gate, plan, apply, manifest |
| `status.py` | The offline status report |
| `grammar.py` | `omnara.*` value grammar |

To add an action (say `agents` or `skills`): write its module (using `api.Client` or extending it), add a
`configure_<x>(sp)` / `run_<x>(ns, ctx)` pair to `commands.py`, and register it in `register_commands` with
the helper, **not** `registry.action` directly:

```python
_action(registry, "<x>", "one-line help")
```

`_action` finds `commands.configure_<x>` and `commands.run_<x>` and gives every action two guarantees for
free: abbreviated flags (`--writ`) are rejected, and the text an action writes through Python's
`sys.stdout` and `sys.stderr`, in text or `--json` mode, plus any `PrjError` it raises (message, details,
hint), passes `output.guarded`, which replaces the Omnara token with `[token]`. The token is read once per
invocation and that same value is used for the client's auth and for redaction. An unexpected exception is
reduced to its type name. **Not covered:** direct file-descriptor writes, and messages printed outside the
action by argparse or prj core (for example an argument value the user typed). Those belong to prunejuice, so
a new action must print through Python's streams. A token shorter than 20 characters is refused as malformed
(exit 3), since redacting a short string would corrupt the output. Server-controlled values
(store ids, file names, access modes) are still validated before they are saved. `run(ns, ctx)` gets prj's
plugin context (team, project, wikis, effective properties). Never use `--project`, `--team` or `--cwd` as
flag names of your own. Add tests that go through `prj` (see `tests/conftest.py`).

## Development

```bash
mise run test
mise run lint
```
