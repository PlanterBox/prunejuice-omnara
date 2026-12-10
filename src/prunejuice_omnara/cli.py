"""omnara-wiki-sync: mirror a project wiki one way into an Omnara Memory store (dry run by default)."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .api import DEFAULT_BASE, ApiError, Client, check_base, digest

# Mirrors project-wiki's layout. SKIP_DIRS matters for safety: `wiki lint` never reads inside them.
SPECIAL = ("SCHEMA.md", "index.md", "log.md")
PAGE_DIRS = ("entities", "concepts", "comparisons", "queries", "decisions")
SKIP_DIRS = {"node_modules", "venv", "__pycache__", "_archive"}

MAX_BYTES = 10 * 1024 * 1024
MAX_PATH = 1024
TOOL_TIMEOUT = 60
CONFLICT_CODES = ("file_content_conflict", "expected_digest_required", "not_a_file", "conflict")

DESTINATION = {
    # name: (property, pattern, placeholder)
    "org": ("omnara.org", r"org_[a-z0-9]+", "org_..."),
    "project": ("omnara.project", r"proj_[a-z0-9]+", "proj_..."),
    "store": ("omnara.store", r"(?=.{1,64}\Z)[a-z0-9]+(?:-[a-z0-9]+)*", "<store-name>"),
}


class Failure(Exception):
    """Stop with a message. Exit 2 = refused or bad usage, 3 = API, auth or tooling failure."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


@dataclass
class Item:
    path: str
    action: str  # create update unchanged conflict stale delete forget excluded too-large
    note: str = ""
    remote: str | None = None  # remote digest at planning time
    done: bool = False


@dataclass
class Report:
    """Everything printed, filled in as the run progresses so a failure still shows what is known."""

    write: bool
    source: str | None = None
    destination: dict = field(default_factory=dict)
    gate: dict | None = None
    items: list[Item] = field(default_factory=list)
    unmanaged: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    exit: int = 0


# ---------- source wiki ----------


def run_tool(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=TOOL_TIMEOUT)


def prj_which(path: str) -> dict | None:
    """The prj context for a path, or None when no catalog project contains it."""
    try:
        proc = run_tool(["prj", "which", path, "--json"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Failure(f"could not run `prj which`: {type(exc).__name__}", 3) from None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        data = None
    if isinstance(data, dict):
        if proc.returncode == 0 and data.get("ok") is True:
            return data
        if proc.returncode == 1 and str(data.get("error", "")).startswith("no catalog project contains"):
            return None
    raise Failure(f"`prj which` failed (exit {proc.returncode}): {proc.stderr.strip()[:300]}", 3)


def resolve_wiki(args, context: dict | None) -> Path:
    raw = args.wiki
    if raw is None:
        if context is None:
            raise Failure(f"no prj project contains {args.path}; pass --path or --wiki")
        raw = context.get("wiki")
        if not (isinstance(raw, str) and os.path.isabs(raw)):
            raise Failure(f"prj reports no wiki for {args.path}; pass --wiki DIR")
    root = Path(raw).expanduser().resolve()
    if not (root.is_dir() and (root / "SCHEMA.md").is_file()):
        raise Failure(f"not a project wiki (no SCHEMA.md): {root}")
    return root


def scan_wiki(root: Path, include_raw: bool) -> tuple[dict[str, bytes], list[str]]:
    """Return (files to mirror, .md files outside the mirrored folders)."""
    files: dict[str, bytes] = {}
    outside: list[str] = []

    def fail(exc: OSError):
        # A silently unreadable folder would look "gone" and could be pruned.
        raise Failure(f"cannot read the wiki: {exc.filename}: {exc.strerror}", 3)

    for dirpath, dirnames, filenames in os.walk(root, onerror=fail):
        base = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d not in SKIP_DIRS and not (base / d).is_symlink()
        )
        for name in sorted(filenames):
            full = base / name
            if name.startswith(".") or not name.endswith(".md") or full.is_symlink() or not full.is_file():
                continue
            if not full.resolve().is_relative_to(root):
                continue
            rel = full.relative_to(root)
            path, top = rel.as_posix(), rel.parts[0]
            if len(rel.parts) == 1:
                if name not in SPECIAL:
                    outside.append(path)
                    continue
            elif top == "raw":
                if not include_raw:
                    continue
            elif top not in PAGE_DIRS:
                outside.append(path)
                continue
            try:
                files[path] = full.read_bytes()
            except OSError as exc:
                fail(exc)
    return files, outside


def lint_gate(root: Path) -> dict:
    """`wiki lint` errors (secrets, deny list, ...). Only check/path/line are kept, never matched text.

    `exit` is 0 when clean, 2 for findings, 3 when the gate itself did not work.
    """

    def result(code: int, error: str | None = None, findings: list | None = None) -> dict:
        return {"ok": code == 0, "exit": code, "error": error, "findings": findings or []}

    argv = ["wiki", "lint", "--wiki", str(root), "--json", "--min-severity", "error"]
    try:
        proc = run_tool(argv)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return result(3, f"could not run `wiki lint`: {type(exc).__name__}")
    try:
        data = json.loads(proc.stdout)
        findings = [{k: f.get(k) for k in ("check", "path", "line")} for f in data["findings"]]
        errors = data["errors"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return result(3, f"`wiki lint` did not report (exit {proc.returncode})")
    if proc.returncode == 0 and not findings and errors == 0:
        return result(0)
    if proc.returncode in (0, 1) and findings:
        return result(2, f"{len(findings)} error finding(s)", findings)
    return result(3, f"`wiki lint` gave an inconsistent report (exit {proc.returncode})")


# ---------- destination and credentials ----------


def resolve_destination(args, context: dict | None, root: Path) -> dict:
    properties = (context or {}).get("properties") or {}
    if args.wiki is not None and any(getattr(args, name) is None for name in DESTINATION):
        reported = (context or {}).get("wiki")
        if not (isinstance(reported, str) and os.path.isabs(reported) and Path(reported).resolve() == root):
            raise Failure(
                f"--wiki {root} is not the wiki prj reports for --path ({reported or 'none'}), so its "
                "omnara.* properties are not used; pass --org, --project and --store"
            )
    team = (context or {}).get("team") or "<team>"
    found, missing = {}, []
    for name, (key, pattern, placeholder) in DESTINATION.items():
        value = getattr(args, name)
        if value is None:
            value = properties.get(key)
        if not value:
            missing.append(f"  prj prop set {key} {placeholder} --team {team}")
        elif not (isinstance(value, str) and re.fullmatch(pattern, value)):
            raise Failure(f"invalid {name} (--{name} or property {key}): expected {placeholder}")
        else:
            found[name] = value
    if missing:
        raise Failure("no Omnara destination. Set it with:\n" + "\n".join(missing))
    return found


def load_token() -> str:
    token = os.environ.get("OMNARA_TOKEN")
    if not token:
        config = Path.home() / ".config" / "omnara" / "config.json"
        try:
            # Only `token`: the org_id/project_id in this file must never pick a destination.
            token = json.loads(config.read_text(encoding="utf-8"))["token"]
        except (OSError, ValueError, KeyError, TypeError):
            token = None
    token = token.strip() if isinstance(token, str) else ""
    if not token:
        raise Failure("no Omnara token: set OMNARA_TOKEN or add `token` to ~/.config/omnara/config.json", 3)
    if not re.fullmatch(r"[!-~]+", token):  # an illegal header value would be quoted in an exception
        raise Failure("the Omnara token contains characters that are not allowed in a header", 3)
    return token


# ---------- manifest ----------


def state_dir() -> Path:
    state = os.environ.get("XDG_STATE_HOME")
    base = Path(state) if state and os.path.isabs(state) else Path.home() / ".local" / "state"
    return base / "prunejuice-omnara"


def check_state_writable() -> None:
    """Fail before changing anything remote if we could not record it."""
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=state_dir()):
            pass
    except OSError as exc:
        raise Failure(f"state directory is not writable: {state_dir()}: {exc.strerror}", 3) from None


class Manifest:
    """Per store: path -> digest of an upload the API confirmed to us. Saved atomically after each change.

    Nothing else is ever recorded (a matching digest does not prove who wrote a file), because --prune
    deletes from this list.
    """

    def __init__(self, store_id: str, wiki_root: Path):
        self.path = state_dir() / f"{store_id}.json"
        self.store_id, self.wiki_root = store_id, str(wiki_root)
        self.files: dict[str, str] = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            recorded, files = data["wiki_root"], data["files"]
            if data["store_id"] != store_id or not isinstance(files, dict):
                raise ValueError
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            raise Failure(f"unreadable manifest: {self.path}") from None
        if recorded != self.wiki_root:
            raise Failure(
                f"store {store_id} was synced from {recorded}, not {self.wiki_root}; "
                f"refusing (manifest: {self.path})"
            )
        self.files = files

    def set(self, path: str, value: str | None) -> None:
        if self.files.get(path) == value:
            return
        if value is None:
            del self.files[path]
        else:
            self.files[path] = value
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = {"store_id": self.store_id, "wiki_root": self.wiki_root, "files": self.files}
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".manifest-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=1, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)


# ---------- plan and apply ----------


def make_plan(
    local: dict[str, bytes],
    remote_files: set[str],
    manifest: dict[str, str],
    remote_digest,
    *,
    force: bool,
    prune: bool,
    include_raw: bool,
) -> tuple[list[Item], list[str]]:
    items = []
    for path, data in local.items():
        if len(data) > MAX_BYTES or len(path) > MAX_PATH:
            items.append(Item(path, "too-large", "over the 10 MiB file or 1024 character path limit"))
            continue
        remote = remote_digest(path) if path in remote_files else None
        if remote is None:
            items.append(Item(path, "create"))
        elif remote == digest(data):
            if remote == manifest.get(path):
                items.append(Item(path, "unchanged", remote=remote))
            elif force:
                note = "forced takeover of an identical file not uploaded by us"
                items.append(Item(path, "update", note, remote=remote))
            else:
                items.append(Item(path, "unchanged", "not uploaded by us", remote=remote))
        elif remote == manifest.get(path):
            items.append(Item(path, "update", remote=remote))
        elif force:
            items.append(Item(path, "update", "forced over a remote change", remote=remote))
        else:
            note = "changed remotely" if path in manifest else "exists remotely, never uploaded by us"
            items.append(Item(path, "conflict", note, remote=remote))
    for path in manifest.keys() - local.keys():
        if path.startswith("raw/") and not include_raw:
            items.append(Item(path, "excluded", "raw/ needs --include-raw; left as is"))
            continue
        remote = remote_digest(path) if path in remote_files else None
        if remote is None:
            items.append(Item(path, "forget", "gone locally and remotely"))
        elif not prune:
            items.append(Item(path, "stale", "gone locally; --prune deletes it", remote=remote))
        elif remote == manifest[path]:
            items.append(Item(path, "delete", "gone locally", remote=remote))
        else:
            items.append(Item(path, "conflict", "gone locally but changed remotely", remote=remote))
    items.sort(key=lambda item: item.path)
    unmanaged = sorted(remote_files - local.keys() - manifest.keys())
    return items, unmanaged


def apply_plan(client: Client, store_id: str, items: list[Item], local: dict, manifest: Manifest) -> None:
    for item in items:
        try:
            if item.action in ("create", "update"):
                confirmed = client.put(store_id, item.path, local[item.path], item.remote)
                if confirmed is None:
                    item.action = "unchanged"
                    item.note = "already has this content; upload not confirmed as ours"
                    continue
                manifest.set(item.path, confirmed)
            elif item.action == "delete":
                client.delete(store_id, item.path, item.remote)
                manifest.set(item.path, None)
            elif item.action == "forget":
                manifest.set(item.path, None)
            else:
                continue
        except ApiError as exc:
            if exc.status == 409 and exc.code in CONFLICT_CODES:
                item.action, item.note = "conflict", f"remote changed during the run ({exc.code})"
                continue
            item.note = "failed"
            raise
        item.done = True


def exit_code(report: Report) -> int:
    if report.gate and not report.gate["ok"]:
        return report.gate["exit"]
    pending = {"conflict", "stale", "too-large"}
    if not report.write:
        pending |= {"create", "update", "delete"}
    would_create_store = not report.write and report.destination.get("store_status") == "would be created"
    return 1 if would_create_store or any(i.action in pending for i in report.items) else 0


def sync(args, report: Report, *, transport=None, sleep=None) -> None:
    explicit = args.wiki is not None and all(getattr(args, n) is not None for n in DESTINATION)
    context = None if explicit else prj_which(args.path)
    root = resolve_wiki(args, context)
    report.source = str(root)
    destination = resolve_destination(args, context, root)
    try:
        base = check_base(os.environ.get("OMNARA_API") or DEFAULT_BASE)
    except ValueError as exc:
        raise Failure(str(exc)) from None
    report.destination = {"api": base, **destination}

    local, outside = scan_wiki(root, args.include_raw)
    if outside:
        report.warnings.append("not mirrored (outside the content folders): " + ", ".join(outside))
    if args.prune and not any(p.split("/")[0] in PAGE_DIRS for p in local):
        raise Failure("--prune refused: no local pages were found")

    report.gate = lint_gate(root)
    if args.write:
        if not report.gate["ok"]:
            raise Failure(f"write refused by the wiki lint gate: {report.gate['error']}", report.gate["exit"])
        # Upload only bytes the gate saw: anything edited while it ran refuses the run.
        if scan_wiki(root, args.include_raw)[0] != local:
            raise Failure("the wiki changed while it was being checked; run again")
        check_state_writable()

    options = {"transport": transport, **({"sleep": sleep} if sleep else {})}
    client = Client(base, load_token(), destination["org"], destination["project"], **options)
    try:
        store = client.find_store(destination["store"])
        if store is None:
            if not args.create_store:
                raise Failure(f"memory store {destination['store']!r} does not exist; pass --create-store")
            if args.write:
                description = "Read-only mirror of a project wiki (omnara-wiki-sync)."
                store = client.create_store(destination["store"], description)
                report.destination["store_status"] = "created"
            else:
                report.destination["store_status"] = "would be created"
        if store is not None:
            report.destination["store_id"] = store["id"]
            if store.get("agent_access") != "read":
                name, access = destination["store"], store.get("agent_access")
                report.warnings.append(f"store {name!r} is {access}: agents can edit the mirror")
        manifest = Manifest(store["id"], root) if store else None
        remote_files = client.list_files(store["id"]) if store else set()

        report.items, report.unmanaged = make_plan(
            local,
            remote_files,
            manifest.files if manifest else {},
            lambda path: client.get_digest(store["id"], path),
            force=args.force,
            prune=args.prune,
            include_raw=args.include_raw,
        )
        if args.write:
            apply_plan(client, store["id"], report.items, local, manifest)
    finally:
        client.close()


# ---------- output and entry point ----------


def render(report: Report, as_json: bool) -> str:
    counts = Counter(item.action for item in report.items)
    if as_json:
        return json.dumps(
            {
                "ok": report.exit == 0,
                "exit": report.exit,
                "write": report.write,
                "source": report.source,
                "destination": report.destination or None,
                "gate": report.gate,
                "items": [
                    {"path": i.path, "action": i.action, "note": i.note, "done": i.done} for i in report.items
                ],
                "unmanaged": report.unmanaged,
                "summary": {**counts, "unmanaged": len(report.unmanaged)},
                "warnings": report.warnings,
                "error": report.error,
            }
        )
    lines = []
    if report.source:
        lines.append(f"source:      {report.source}")
    if d := report.destination:
        status = d.get("store_id") or d.get("store_status", "")
        if d.get("store_id") and d.get("store_status"):
            status += f", {d['store_status']}"
        lines.append(
            f"destination: org {d['org']}  project {d['project']}  store {d['store']}"
            + (f" ({status})" if status else "")
        )
        lines.append(f"api:         {d['api']}")
    if gate := report.gate:
        lines.append("lint gate:   " + ("ok" if gate["ok"] else f"FAILED, writes refused: {gate['error']}"))
        for f in gate["findings"]:
            where = f"{f['path']}:{f['line']}" if f["line"] else f["path"]
            lines.append(f"  {f['check']}  {where}")
    lines += [f"warning:     {w}" for w in report.warnings]
    for item in report.items:
        if item.action != "unchanged" or item.note:
            mark = " [done]" if item.done else ""
            note = f"  ({item.note})" if item.note else ""
            lines.append(f"  {item.action:9} {item.path}{note}{mark}")
    if report.items or report.unmanaged:
        parts = [f"{n} {action}" for action, n in sorted(counts.items())]
        parts.append(f"{len(report.unmanaged)} unmanaged")
        mode = "applied" if report.write else "dry run"
        lines.append(f"summary ({mode}): " + ", ".join(parts))
    if report.error:
        lines.append(f"error: {report.error}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omnara-wiki-sync",
        description="Mirror a project wiki one way into an Omnara Memory store. Dry run unless --write.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--path", default=".", help="resolve the wiki and destination with prj (default: cwd)"
    )
    parser.add_argument("--wiki", metavar="DIR", help="use this wiki directory")
    parser.add_argument("--org", help="Omnara organization id (property omnara.org)")
    parser.add_argument("--project", help="Omnara project id (property omnara.project)")
    parser.add_argument("--store", help="memory store name (property omnara.store)")
    parser.add_argument(
        "--create-store", action="store_true", help="create a missing store, agent access read"
    )
    parser.add_argument("--include-raw", action="store_true", help="also mirror raw/")
    parser.add_argument("--write", action="store_true", help="apply the plan")
    parser.add_argument(
        "--force",
        action="store_true",
        help="take over: overwrite files that were changed remotely or not uploaded by us (also identical "
        "ones), which makes them ours and so prunable; use this to recover from a lost manifest",
    )
    parser.add_argument("--prune", action="store_true", help="delete files we uploaded that are gone locally")
    parser.add_argument("--json", action="store_true", help="print one JSON object")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None, *, transport=None, sleep=None) -> int:
    args = build_parser().parse_args(argv)
    report = Report(write=args.write)
    try:
        sync(args, report, transport=transport, sleep=sleep)
        report.exit = exit_code(report)
    except Failure as exc:
        report.error, report.exit = str(exc), exc.code
    except ApiError as exc:
        report.error, report.exit = str(exc), 3
    except KeyboardInterrupt:
        report.error, report.exit = "interrupted; completed operations are recorded", 3
    except Exception as exc:  # the type only: a message could carry request details
        report.error, report.exit = f"unexpected {type(exc).__name__}", 3
    print(render(report, args.json))
    return report.exit


if __name__ == "__main__":
    sys.exit(main())
