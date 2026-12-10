# prunejuice-omnara

`omnara-wiki-sync` mirrors a PruneJuice-registered project wiki (a folder of markdown) **one way** into an
[Omnara](https://omnara.com) Memory store. It is a dry run unless you pass `--write`. The wiki stays the
source of truth; nothing is ever copied back.

## Setup

Needs `prj` and `wiki` on PATH, and an Omnara token in `$OMNARA_TOKEN` or the `token` key of
`~/.config/omnara/config.json`.

Set the destination once per team (or per project with `--project <slug>`):

```bash
prj prop set omnara.org org_...          --team <team>
prj prop set omnara.project proj_...     --team <team>
prj prop set omnara.store <store-name>   --team <team>
```

The `org_id`/`project_id` in the Omnara config file are deliberately never used.

## Use

```bash
uv run omnara-wiki-sync --path ~/PlanterBox                          # dry run: show the plan
uv run omnara-wiki-sync --path ~/PlanterBox --create-store --write   # first sync
uv run omnara-wiki-sync --path ~/PlanterBox --write                  # later syncs
uv run omnara-wiki-sync --path ~/PlanterBox --write --prune          # also remove deleted pages
```

Before writing, `wiki lint` must report no errors (these include secret-shaped and deny-list content).
There is no bypass.

| Flag | Meaning |
|---|---|
| `--path PATH` | Resolve the wiki and destination with `prj which` (default: current directory) |
| `--wiki DIR` | Use this wiki directory instead. If it is not the wiki `prj` reports for `--path`, `--org`, `--project` and `--store` are all required |
| `--org`, `--project`, `--store` | Override `omnara.org`, `omnara.project`, `omnara.store` |
| `--create-store` | Create a missing store, with agent access `read` |
| `--include-raw` | Also mirror `raw/` (verbatim source documents) |
| `--write` | Apply the plan |
| `--force` | Take over: overwrite files changed remotely or not uploaded by us, which makes them ours |
| `--prune` | Delete files we uploaded that are gone from the wiki |
| `--json` | Print one JSON object |

| Exit | Meaning |
|---|---|
| 0 | In sync, or fully applied |
| 1 | Changes pending (dry run), or conflicts, stale or oversize files remain |
| 2 | Refused (lint findings, also in a dry run; missing destination or store) or bad usage |
| 3 | API, auth or tooling failure, including `wiki lint` not working and an unwritable state directory. Confirmed uploads are recorded; run again to resume |

`$OMNARA_API` overrides `https://api.omnara.com/v1` (https required, except loopback).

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

## Development

```bash
mise run test
mise run lint
```
