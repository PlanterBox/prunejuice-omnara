"""The `prj omnara <action>` entry points: argument parsing, output and exit codes.

Each action is a thin `configure_<x>` / `run_<x>` pair; the work lives in its own module (api.py is the
shared Omnara client). JSON goes to stdout, diagnostics to stderr.

Exit codes (the old standalone tool's 0/1/2/3 are kept; prj core uses 0 ok, 1 failure, 2 usage):
0 in sync, or fully applied · 1 changes pending (dry run) or conflicts/stale/oversize remain ·
2 refused (lint findings, missing destination or store, bad flags) · 3 API, auth or tooling failure.
"""

from __future__ import annotations

import json
import sys

from . import status, sync
from .api import ApiError
from .errors import Failure

# Test seams: an httpx transport and a sleep function for the Omnara client. None in production.
TRANSPORT = None
SLEEP = None


def _destination_args(sp) -> None:
    sp.add_argument(
        "--wiki", metavar="DIR", help="mirror this wiki directory (default: the wiki of the prj scope)"
    )
    sp.add_argument("--org", help="Omnara organization id (property omnara.org)")
    # not --project: prj core uses that name to select a catalog project
    sp.add_argument("--omnara-project", help="Omnara project id (property omnara.project)")
    sp.add_argument("--store", help="memory store name (property omnara.store)")
    sp.add_argument("--json", action="store_true", help="print one JSON object")


# --- sync ---------------------------------------------------------------------


def configure_sync(sp) -> None:
    _destination_args(sp)
    sp.add_argument("--create-store", action="store_true", help="create a missing store, agent access read")
    sp.add_argument("--include-raw", action="store_true", help="also mirror raw/")
    sp.add_argument("--write", action="store_true", help="apply the plan (default: dry run)")
    sp.add_argument(
        "--force",
        action="store_true",
        help="take over: overwrite files that were changed remotely or not uploaded by us (also identical "
        "ones), which makes them ours and so prunable; use this to recover from a lost manifest",
    )
    sp.add_argument("--prune", action="store_true", help="delete files we uploaded that are gone locally")


def run_sync(ns, ctx) -> int:
    report = sync.Report(write=ns.write)
    try:
        sync.execute(ns, ctx, report, transport=TRANSPORT, sleep=SLEEP)
        report.exit = sync.exit_code(report)
    except Failure as exc:
        report.error, report.exit = str(exc), exc.code
    except ApiError as exc:
        report.error, report.exit = str(exc), 3
    except KeyboardInterrupt:
        report.error, report.exit = "interrupted; completed operations are recorded", 3
    except Exception as exc:  # the type only: a message could carry request details
        report.error, report.exit = f"unexpected {type(exc).__name__}", 3
    print(sync.render(report, ns.json))
    if report.error and not ns.json:
        print(f"prj: omnara: {report.error}", file=sys.stderr)
    return report.exit


# --- status -------------------------------------------------------------------


def configure_status(sp) -> None:
    _destination_args(sp)
    sp.add_argument(
        "--offline", action="store_true", help="make no network call: skip the org and project name lookup"
    )


def run_status(ns, ctx) -> int:
    result = status.build(ns, ctx, transport=TRANSPORT)
    if ns.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(status.render(result))
    return 0 if result["ok"] else 1
