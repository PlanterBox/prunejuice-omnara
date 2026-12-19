"""`prj omnara status`: what a sync here would use, resolved offline (no network, nothing written)."""

from __future__ import annotations

import os
from pathlib import Path

from . import sync
from .api import DEFAULT_BASE, check_base, config_path, find_token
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


def build(ns, ctx) -> dict:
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
    out["problems"] = problems
    out["ok"] = not problems and out["token"]["found"]
    return out


def render(status: dict) -> str:
    lines = [
        f"scope:       team {status['scope']['team']}"
        + (f", project {status['scope']['project']}" if status["scope"]["project"] else "")
    ]
    lines.append(f"wiki:        {status.get('wiki', '(unresolved)')}")
    if d := status.get("destination"):
        lines.append(f"destination: org {d['org']}  project {d['project']}  store {d['store']}")
    lines.append(f"api:         {status.get('api', '(invalid)')}")
    t = status["token"]
    lines.append("token:       " + (f"found in {t['source']}" if t["found"] else "NOT FOUND"))
    lines.append(f"state dir:   {status['state_dir']}")
    if status["manifests"]:
        for m in status["manifests"]:
            lines.append(f"manifest:    {m['path']} (store {m['store_id']}, {m['files']} file(s))")
    else:
        lines.append("manifest:    none for this wiki (nothing synced yet from this machine)")
    lines += [f"problem:     {p}" for p in status["problems"]]
    if not t["found"]:
        lines.append(f"problem:     {t['problem']}")
    return "\n".join(lines)
