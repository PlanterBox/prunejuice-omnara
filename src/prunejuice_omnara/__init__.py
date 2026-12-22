"""prunejuice-omnara: the `omnara` PruneJuice plugin (`prj omnara <action>`).

Today: `sync` (one-way mirror of a project wiki into an Omnara Memory store) and `status`. The destination
is only ever read from the `omnara.org`, `omnara.project` and `omnara.store` properties (or flags), never
from the Omnara config file. To add an action, see "Adding an action" in the README.
"""

from __future__ import annotations

import importlib

from prunejuice.plugins import PropSpec, Section, hookimpl

from . import grammar

__version__ = "0.1.0"
PRUNEJUICE_API = 1


@hookimpl
def property_keys():
    return [
        PropSpec("omnara.org", "Omnara organization id (org_...)", scope="both", check=grammar.org_problem),
        PropSpec(
            "omnara.project", "Omnara project id (proj_...)", scope="both", check=grammar.project_problem
        ),
        PropSpec(
            "omnara.store",
            "Omnara Memory store name the wiki is mirrored into (lowercase words joined by '-')",
            scope="both",
            check=grammar.store_problem,
        ),
    ]


def _configure(target: str):
    """Wrap an action's `configure` so every omnara action refuses abbreviated flags (`--writ` must not
    mean `--write`). prj builds the subparsers; this is the one place that sets it, for all actions."""

    def configure(sp):
        sp.allow_abbrev = False
        module, _, name = target.partition(":")
        getattr(importlib.import_module(module), name)(sp)

    return configure


def _run(target: str):
    """Wrap an action's `run` in the output sink (the token never reaches stdout or stderr)."""

    def run(*args, **kwargs):
        from .output import guarded

        module, _, name = target.partition(":")
        return guarded(getattr(importlib.import_module(module), name))(*args, **kwargs)

    return run


def _action(registry, name: str, help: str) -> None:
    """Register `commands.configure_<name>` / `commands.run_<name>` (imported lazily). Every action goes
    through here: no abbreviated flags, and all output passes the token-redacting sink."""
    registry.action(
        name,
        help=help,
        configure=_configure(f"prunejuice_omnara.commands:configure_{name}"),
        run=_run(f"prunejuice_omnara.commands:run_{name}"),
    )


@hookimpl
def register_commands(registry):
    _action(registry, "sync", "mirror the wiki into an Omnara Memory store (dry run unless --write)")
    _action(
        registry,
        "status",
        "status: resolved destination (with org and project names), token source, manifests",
    )


@hookimpl
def agents_md_section(ctx):
    props = ctx.team_properties
    store = props.get("omnara.store")
    if not isinstance(store, str) or grammar.store_problem(store):
        return None
    return Section(
        "Omnara",
        f"This team's wiki is mirrored one way into the Omnara Memory store `{store}`. "
        f"Preview with `prj omnara sync --team {ctx.team}`; the wiki stays the source of truth.",
    )
