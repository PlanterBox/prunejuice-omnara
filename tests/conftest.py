import hashlib
import itertools
import json
import re
import subprocess

import httpx
import pytest

import prunejuice_omnara
from prunejuice.cli import main
from prunejuice.testing.plugins import FakeEP, install
from prunejuice_omnara import commands, sync

# IDs follow the spec patterns: ^(org|proj|mst)_[a-z2-7]{26}$
ORG, PROJ, STORE = "org_" + "a" * 26, "proj_" + "b" * 26, "team-wiki"
TOKEN = "omn_SECRET-TOKEN-do-not-print"
PREFIX = f"/v1/orgs/{ORG}/projects/{PROJ}/memory-stores"
ORG_NAME, PROJ_NAME = "Acme Corp", "Team Wiki"
WHEN = "2026-01-01T00:00:00Z"
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
NAME_RE = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")

# (route, method) -> (required query params, optional query params)
ROUTES = {
    ("orgs", "GET"): (set(), set()),
    ("project", "GET"): (set(), set()),
    ("stores", "GET"): (set(), {"limit", "name", "cursor"}),
    ("stores", "POST"): (set(), set()),
    ("files", "GET"): (set(), {"path", "limit", "cursor"}),
    ("file", "GET"): ({"path"}, set()),
    ("file", "PUT"): ({"path"}, {"expected_digest"}),
    ("file", "DELETE"): ({"path", "expected_digest"}, set()),
}


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def error(status, code, **extra):
    return httpx.Response(status, json={"error": f"{code} happened", "code": code, **extra})


def store_record(store_id, name, access, description=""):
    return {
        "id": store_id,
        "project_id": PROJ,
        "name": name,
        "description": description,
        "agent_access": access,
        "created_at": WHEN,
        "updated_at": WHEN,
    }


def project_record(project_id, name):
    access = {"can_read": True, "can_manage": True, "can_manage_access": False, "can_operate": True}
    return {
        "id": project_id,
        "org_id": ORG,
        "name": name,
        "created_at": WHEN,
        "updated_at": WHEN,
        "access": access,
    }


class FakeStore:
    """In-memory Memory API, strict about the contract. Paginates two entries per page.

    Anything outside the contract (route, method, parameter, store id, body) fails the test.
    """

    def __init__(self):
        self.stores: dict[str, dict] = {}  # by name
        self.data: dict[str, dict[str, bytes]] = {}  # by store id
        self.requests: list[httpx.Request] = []
        self.violations: list[str] = []
        self.faults = []  # callables(request) -> Response | None; may raise
        self._ids = itertools.product("cdefgh", repeat=2)
        self.add_store(STORE)
        self.orgs = [  # GET /orgs: ordered by name, one decoy the token also sees
            {"id": ORG, "name": ORG_NAME, "role": "owner", "created_at": WHEN},
            {"id": "org_" + "z" * 26, "name": "Decoy", "role": "member", "created_at": WHEN},
        ]
        self.projects = {(ORG, PROJ): project_record(PROJ, PROJ_NAME)}

    def add_store(self, name, access="read", description=""):
        store_id = "mst_" + "".join(next(self._ids)).rjust(26, "a")
        self.stores[name] = store_record(store_id, name, access, description)
        self.data[store_id] = {}
        return self.stores[name]

    @property
    def files(self) -> dict[str, bytes]:
        return self.data[self.stores[STORE]["id"]]

    @property
    def writes(self):
        return [(r.method, r.url.params.get("path")) for r in self.requests if r.method != "GET"]

    def check(self, condition, request, why):
        if not condition:
            message = f"{why}: {request.method} {request.url}"
            self.violations.append(message)
            pytest.fail(message)

    def route(self, request) -> tuple[str, str | None]:
        """(route name, store id) for a request that satisfies the contract."""
        url, params = request.url, request.url.params
        self.check((url.scheme, url.host) == ("https", "api.omnara.com"), request, "wrong server")
        self.check(request.headers.get("Authorization") == f"Bearer {TOKEN}", request, "bad auth")
        if url.path == "/v1/orgs":
            store_id, route = None, "orgs"
        elif re.fullmatch(r"/v1/orgs/org_[a-z2-7]{26}/projects/proj_[a-z2-7]{26}", url.path):
            store_id, route = None, "project"
        else:
            match = re.fullmatch(re.escape(PREFIX) + r"(?:/([^/]+)/(files|file))?", url.path)
            self.check(match, request, "unknown route")
            store_id, route = match[1], match[2] or "stores"
        self.check((route, request.method) in ROUTES, request, "method not allowed")
        if store_id is not None:
            self.check(store_id in {s["id"] for s in self.stores.values()}, request, "unknown store id")
        required, optional = ROUTES[route, request.method]
        keys = [k for k, _ in params.multi_items()]
        self.check(len(keys) == len(set(keys)), request, "repeated parameter")
        self.check(required <= set(keys) <= required | optional, request, "wrong parameters")
        if "limit" in params:
            self.check(params["limit"].isdigit() and 1 <= int(params["limit"]) <= 100, request, "bad limit")
        if "path" in params:
            path = params["path"]
            ok = 0 < len(path) <= 1024 and not any(part in ("", ".", "..") for part in path.split("/"))
            self.check(ok, request, "bad path")
        if "expected_digest" in params:
            self.check(DIGEST_RE.fullmatch(params["expected_digest"]), request, "bad digest")
        if request.method == "POST":
            body = json.loads(request.content)
            ok = (
                "name" in body
                and set(body) <= {"name", "description", "agent_access"}
                and len(body["name"]) <= 64
                and NAME_RE.fullmatch(body["name"])
                and body.get("agent_access", "read") in ("read", "read_write")
            )
            self.check(ok, request, "bad store body")
        if request.method == "PUT":
            self.check(request.headers.get("Content-Type") == "application/octet-stream", request, "bad type")
        return route, store_id

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.route(request)
        for fault in list(self.faults):
            if (response := fault(request)) is not None:
                return response
        return self.handle(request)

    def page(self, items, params):
        start = int(params.get("cursor") or 0)
        end = start + min(2, int(params.get("limit", 100)))
        cursor = str(end) if end < len(items) else None
        return httpx.Response(200, json={"data": items[start:end], "next_cursor": cursor})

    def handle(self, request):
        route, store_id = self.route(request)
        params = request.url.params
        if route == "orgs":
            return httpx.Response(200, json={"data": self.orgs})
        if route == "project":
            org, project = request.url.path.split("/")[3::2]  # /v1/orgs/<org>/projects/<project>
            if (org, project) not in self.projects:
                return error(404, "not_found")
            return httpx.Response(200, json=self.projects[org, project])
        if route == "stores":
            if request.method == "POST":
                body = json.loads(request.content)
                if body["name"] in self.stores:
                    return error(409, "conflict")
                access = body.get("agent_access", "read_write")
                created = self.add_store(body["name"], access, body.get("description", ""))
                return httpx.Response(201, json=created)
            name = params.get("name", "")
            decoys = [store_record(f"mst_{c * 26}", f"{name}-{c}", "read") for c in "yz"]
            return self.page(decoys + [s for n, s in self.stores.items() if n == name], params)
        files = self.data[store_id]
        if route == "files":
            directory = params.get("path", "")
            prefix = f"{directory}/" if directory else ""
            children = {}
            for path, content in files.items():
                if path.startswith(prefix):
                    head, sep, _ = path[len(prefix) :].partition("/")
                    entry = {
                        "path": prefix + head,
                        "type": "directory" if sep else "file",
                        "modified_at": WHEN,
                    }
                    if not sep:
                        entry["size_bytes"] = len(content)
                    children[prefix + head] = entry
            if directory and not children:
                return error(404, "path_not_found")
            return self.page([children[p] for p in sorted(children)], params)
        path = params["path"]
        current = files.get(path)
        expected = params.get("expected_digest")
        if request.method == "GET":
            if current is None:
                return error(404, "path_not_found")
            return httpx.Response(200, content=current, headers={"X-Omnara-File-Digest": sha(current)})
        if current is None:
            if request.method == "DELETE":
                return error(404, "path_not_found")
            if expected:
                return error(409, "file_content_conflict")
        elif expected is None:
            return error(409, "expected_digest_required", current_digest=sha(current))
        elif expected != sha(current):
            return error(409, "file_content_conflict", current_digest=sha(current))
        if request.method == "DELETE":
            del files[path]
            return httpx.Response(204)
        files[path] = request.content
        return httpx.Response(200, json={"path": path, "digest": sha(request.content)})


class Env:
    def __init__(self, tmp_path, capsys):
        self.tmp = tmp_path
        self.catalog = tmp_path / "catalog.toml"
        self.has_wiki = True
        self.extra_wikis: dict[str, str] = {}  # name -> path
        self.project_properties: dict | None = None  # properties of project `pa` (None: no project)
        self.capsys = capsys
        self.wiki = tmp_path / "wiki"
        self.fake = FakeStore()
        self.sleeps: list[float] = []
        self.properties = {"omnara.org": ORG, "omnara.project": PROJ, "omnara.store": STORE}
        self.lint_answer = (0, {"ok": True, "errors": 0, "findings": []})
        self.lint_hook = None
        self.tool_calls: list[list[str]] = []
        for path, text in {
            "SCHEMA.md": "schema",
            "index.md": "index",
            "log.md": "log",
            "concepts/a.md": "alpha",
            "entities/deep/nested/b.md": "bravo",
        }.items():
            self.write(path, text)

    def write(self, path, text):
        target = self.wiki / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def run_tool(self, argv):
        """Fake `wiki lint`: the only external tool the plugin runs."""
        self.tool_calls.append(argv)
        assert argv[0] == "wiki"
        assert argv[1:] == ["lint", "--wiki", str(self.wiki), "--json", "--min-severity", "error"]
        if self.lint_hook:
            self.lint_hook()
        code, body = self.lint_answer
        return subprocess.CompletedProcess(
            argv, code, body if isinstance(body, str) else json.dumps(body), ""
        )

    def write_catalog(self):
        def toml(value):
            return json.dumps(value)  # JSON strings and string lists are valid TOML

        props = "".join(f"{k} = {toml(v)}\n" for k, v in self.properties.items())
        wikis = ""
        if self.has_wiki:
            wikis += f'[teams.acme.wikis.main]\npath = "{self.wiki}"\ndefault = true\n'
        for name, path in self.extra_wikis.items():
            wikis += f'[teams.acme.wikis.{name}]\npath = "{path}"\n'
        project = ""
        if self.project_properties is not None:
            pprops = "".join(f"{k} = {toml(v)}\n" for k, v in self.project_properties.items())
            project = (
                f'[projects.pa]\nteam = "acme"\nname = "PA"\nrepo = "{self.tmp}/repo-pa"\n'
                f'kind = "worktree"\nownership = "own"\nwikis = ["main"]\n[projects.pa.properties]\n{pprops}'
            )
        self.catalog.write_text(
            f'schema_version = 1\n[teams.acme]\nname = "Acme"\nhomes = ["{self.tmp}/home-acme"]\n'
            f'plugins = ["omnara"]\n{wikis}[teams.acme.properties]\n{props}{project}'
        )

    def prj(self, *args, scope=("--team", "acme")):
        """`prj omnara <args>` end to end through prunejuice's plugin machinery."""
        self.write_catalog()
        self.capsys.readouterr()
        code = main(["--catalog", str(self.catalog), "omnara", *args[:1], *scope, *args[1:]])
        captured = self.capsys.readouterr()
        return code, captured.out, captured.err

    def run(self, *args, scope=("--team", "acme")):
        code, out, err = self.prj("sync", *args, scope=scope)
        text = out + err
        assert TOKEN not in text
        assert not self.fake.violations, self.fake.violations
        return code, text

    def run_json(self, *args):
        code, out, err = self.prj("sync", *args, "--json")
        assert TOKEN not in out + err
        assert not self.fake.violations, self.fake.violations
        return code, json.loads(out)

    def actions(self, *args):
        code, data = self.run_json(*args)
        return code, {i["path"]: i["action"] for i in data["items"]}

    @property
    def manifest_path(self):
        return self.tmp / "state" / "prunejuice-omnara" / f"{self.fake.stores[STORE]['id']}.json"

    @property
    def manifest(self):
        return json.loads(self.manifest_path.read_text())["files"]


@pytest.fixture
def env(tmp_path, capsys, monkeypatch):
    tmp_path = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("OMNARA_TOKEN", TOKEN)
    monkeypatch.delenv("OMNARA_API", raising=False)
    install(monkeypatch, FakeEP("omnara", prunejuice_omnara))
    instance = Env(tmp_path, capsys)
    monkeypatch.setattr(sync, "run_tool", instance.run_tool)
    monkeypatch.setattr(commands, "TRANSPORT", httpx.MockTransport(instance.fake))
    monkeypatch.setattr(commands, "SLEEP", instance.sleeps.append)
    yield instance
    assert not instance.fake.violations, instance.fake.violations
