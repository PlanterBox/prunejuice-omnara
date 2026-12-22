"""`prj omnara status`: what a sync here would use. Nothing is written. The only network use is two
read-only lookups of the org and project display names, skipped with `--offline`; a failed lookup is a
warning, never a problem, so the exit code means the same with or without the network."""

from __future__ import annotations

import os
from pathlib import Path

from . import sync
from .api import DEFAULT_BASE, ApiError, Client, check_base, config_path, find_token
from .errors import Failure


def token_source() -> dict:
    """Where the token would come from. Never the token itself."""
    try:
        _token, source = find_token()
    except Failure as exc:
        return {"found": False, "source": None, "problem": str(exc)}
    return {"found": True, "source": source}


def manifests_for(root: Path | None) -> tuple[list[dict], list[str]]:
    """(manifests recording a sync of this wiki, problems). Store ids are only known remotely, so the state
    directory is searched. Validation is sync's own: a manifest sync would refuse is a problem here."""
    found, problems = [], []
    for path in sorted(sync.state_dir().glob("*.json")):
        try:
            loaded = sync.read_manifest(path, path.stem)
        except Failure as exc:
            problems.append(str(exc))
            continue
        if loaded and root is not None and loaded[0] == str(root):
            found.append({"path": str(path), "store_id": path.stem, "files": len(loaded[1])})
    return found, problems


LOOKUP_TIMEOUT = 10.0


def lookup_names(base: str, token: str, destination: dict, transport=None) -> tuple[dict, list[str]]:
    """({"org": name | None, "project": name | None}, warnings). One attempt each, no retries: status
    should answer quickly, and a name it cannot get is only a warning."""
    names: dict = {"org": None, "project": None}
    warnings: list[str] = []
    client = Client(
        base,
        token,
        destination["org"],
        destination["project"],
        transport=transport,
        attempts=1,
        timeout=LOOKUP_TIMEOUT,
    )

    def attempt(label: str, fetch) -> str | None:
        try:
            return fetch()
        except ApiError as exc:
            warnings.append(f"could not look up the {label} name: {exc}")
        except Exception as exc:  # the type only: a message could carry request details
            warnings.append(f"could not look up the {label} name: unexpected {type(exc).__name__}")
        return None

    try:
        names["org"] = attempt("organization", client.org_name)
        if names["org"] is None and not warnings:
            warnings.append(f"organization {destination['org']} is not visible to this token")
        names["project"] = attempt("project", client.project_name)
    finally:
        client.close()
    return names, warnings


def build(ns, ctx, *, transport=None) -> dict:
    out: dict = {"scope": {"team": ctx.team, "project": ctx.project}}
    problems: list[str] = []
    root = None
    try:
        root = sync.resolve_wiki(ns, ctx)
        out["wiki"] = str(root)
        out["destination"] = sync.resolve_destination(ns, ctx, root)
    except Failure as exc:
        problems.append(str(exc))
    try:
        out["api"] = check_base(os.environ.get("OMNARA_API") or DEFAULT_BASE)
    except ValueError as exc:
        problems.append(str(exc))
    out["token"] = token_source()
    out["config_file"] = {"path": str(config_path()), "exists": config_path().is_file()}
    out["state_dir"] = str(sync.state_dir())
    out["manifests"], manifest_problems = manifests_for(root)
    problems += manifest_problems
    out["warnings"] = []
    if "destination" in out:
        out["names"] = {"org": None, "project": None}
        if not ns.offline and "api" in out and out["token"]["found"]:
            out["names"], out["warnings"] = lookup_names(
                out["api"], find_token()[0], out["destination"], transport
            )
    out["problems"] = problems
    out["ok"] = not problems and out["token"]["found"]
    return out


def _named(name: str | None, ident: str) -> str:
    return f"{name} ({ident})" if name else ident


def render(status: dict) -> str:
    lines = [
        f"scope:       team {status['scope']['team']}"
        + (f", project {status['scope']['project']}" if status["scope"]["project"] else "")
    ]
    lines.append(f"wiki:        {status.get('wiki', '(unresolved)')}")
    if d := status.get("destination"):
        names = status.get("names") or {}
        lines.append(
            f"destination: org {_named(names.get('org'), d['org'])}"
            f"  project {_named(names.get('project'), d['project'])}  store {d['store']}"
        )
    lines.append(f"api:         {status.get('api', '(invalid)')}")
    t = status["token"]
    lines.append("token:       " + (f"found in {t['source']}" if t["found"] else "NOT FOUND"))
    lines.append(f"state dir:   {status['state_dir']}")
    if status["manifests"]:
        for m in status["manifests"]:
            lines.append(f"manifest:    {m['path']} (store {m['store_id']}, {m['files']} file(s))")
    else:
        lines.append("manifest:    none for this wiki (nothing synced yet from this machine)")
    lines += [f"warning:     {w}" for w in status["warnings"]]
    lines += [f"problem:     {p}" for p in status["problems"]]
    if not t["found"]:
        lines.append(f"problem:     {t['problem']}")
    return "\n".join(lines)
