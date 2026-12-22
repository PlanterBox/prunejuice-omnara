"""Source selection, the lint gate, destination and credential handling."""

import json
import os
import subprocess

import httpx
import pytest

from conftest import ORG, PROJ, STORE, TOKEN, error
from prunejuice.cli import main
from prunejuice_omnara import commands, sync
from prunejuice_omnara.api import Client, check_base


def omnara_config(env, **values):
    config = env.tmp / "home" / ".config" / "omnara" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps(values))


def test_selection_excludes_everything_unsafe(env):
    secret_dir = env.tmp / "outside"
    secret_dir.mkdir()
    (secret_dir / "s.md").write_text("outside")
    for path in (
        "_archive/old.md",
        ".obsidian/x.md",
        ".git/y.md",
        "concepts/.hidden.md",
        "concepts/image.png",
        "concepts/UPPER.MD",
        "concepts/node_modules/n.md",
        "entities/venv/v.md",
        "raw/articles/source.md",
        "stray.md",
        "other/folder.md",
    ):
        env.write(path, "no")
    os.symlink(secret_dir / "s.md", env.wiki / "concepts/escape.md")
    os.symlink(secret_dir, env.wiki / "concepts/escape-dir")
    os.symlink(env.wiki / "concepts/a.md", env.wiki / "concepts/inside-link.md")

    code, data = env.run_json("--write")
    assert code == 0
    assert set(env.fake.files) == {
        "SCHEMA.md",
        "index.md",
        "log.md",
        "concepts/a.md",
        "entities/deep/nested/b.md",
    }
    assert any("stray.md" in w and "other/folder.md" in w for w in data["warnings"])


@pytest.mark.parametrize("gone", [False, True])
def test_include_raw_and_later_exclusion_leaves_it_alone(env, gone):
    env.write("raw/articles/source.md", "verbatim")
    assert env.run("--write", "--include-raw")[0] == 0
    assert env.fake.files["raw/articles/source.md"] == b"verbatim"
    if gone:  # even a raw page deleted from the wiki is not pruned without --include-raw
        (env.wiki / "raw/articles/source.md").unlink()
    code, actions = env.actions("--write", "--prune")
    assert (code, actions["raw/articles/source.md"]) == (0, "excluded")
    assert "raw/articles/source.md" in env.fake.files
    assert "raw/articles/source.md" in env.manifest


def test_gate_findings_refuse_the_write_and_never_echo_text(env):
    finding = {
        "severity": "error",
        "check": "secret",
        "path": "concepts/a.md",
        "line": 3,
        "message": "sk-LEAKED",
    }
    env.lint_answer = (1, {"ok": False, "errors": 1, "findings": [finding]})
    code, out = env.run("--write", "--force")
    assert code == 2
    assert "concepts/a.md:3" in out and "LEAKED" not in out
    assert env.fake.requests == []

    code, out = env.run()  # a dry run reports the gate and still plans
    assert code == 2
    assert "FAILED" in out and "create" in out and "LEAKED" not in out


@pytest.mark.parametrize(
    "answer",
    [
        (3, {"ok": False, "error": "no wiki"}),
        (2, "Traceback"),
        (2, {"findings": []}),
        (0, ""),
        (0, {"findings": []}),
    ],
)
def test_gate_that_cannot_run_is_a_tooling_failure(env, answer):
    env.lint_answer = answer
    assert env.run("--write")[0] == 3
    assert env.fake.requests == []
    assert env.run()[0] == 3


@pytest.mark.parametrize("failure", [FileNotFoundError("wiki"), subprocess.TimeoutExpired("wiki", 60)])
def test_missing_or_hung_gate_is_a_tooling_failure(env, monkeypatch, failure):
    def run_tool(argv):
        if argv[0] == "wiki":
            raise failure
        return env.run_tool(argv)

    monkeypatch.setattr(sync, "run_tool", run_tool)
    assert env.run("--write")[0] == 3
    assert env.fake.requests == []


def test_edit_during_the_gate_refuses(env):
    env.lint_hook = lambda: env.write("concepts/a.md", "edited while linting")
    code, out = env.run("--write")
    assert code == 2
    assert "changed while" in out
    assert env.fake.requests == []


def test_missing_destination_prints_commands_and_never_uses_the_default_org(env):
    omnara_config(env, token=TOKEN, org_id="org_default", project_id="proj_default")
    env.properties = {"worktrees.path": "/x"}
    code, out = env.run("--write")
    assert code == 2
    assert "prj prop set omnara.org org_... --team acme" in out
    assert "prj prop set omnara.project proj_... --team acme" in out
    assert "prj prop set omnara.store <store-name> --team acme" in out
    assert "default" not in out
    assert env.fake.requests == []


def test_partial_destination_names_only_what_is_missing(env):
    del env.properties["omnara.project"]
    code, out = env.run()
    assert code == 2
    assert "omnara.project" in out and "prop set omnara.org" not in out


def test_flags_override_properties(env):
    env.properties = {"omnara.org": "org_wrong", "omnara.project": "proj_wrong", "omnara.store": "wrong"}
    code, out = env.run("--org", ORG, "--omnara-project", PROJ, "--store", STORE)
    assert code == 1
    assert ORG in out and PROJ in out and STORE in out and str(env.wiki) in out


@pytest.mark.parametrize("value", [["org_a", "org_b"], "org_x/../y", "proj_x"])
def test_invalid_destination_is_refused(env, value):
    env.properties["omnara.org"] = value
    assert env.run()[0] == 2
    assert env.fake.requests == []


def test_team_without_a_wiki_is_refused(env):
    env.has_wiki = False
    code, out = env.run("--write")
    assert code == 2
    assert "no wiki" in out
    assert env.fake.requests == []


def test_several_wikis_are_ambiguous_not_guessed(env):
    other = env.tmp / "other-wiki"
    other.mkdir()
    (other / "SCHEMA.md").write_text("other")
    env.extra_wikis["second"] = str(other)
    code, out = env.run("--write")
    assert code == 2
    assert "several wikis" in out and "main" in out and "second" in out
    assert env.fake.requests == []


def test_explicit_wiki_and_destination_ignore_properties(env):
    code, _ = env.run("--wiki", str(env.wiki), "--org", ORG, "--omnara-project", PROJ, "--store", STORE)
    assert code == 1
    assert [argv[0] for argv in env.tool_calls] == ["wiki"]


def test_other_wiki_never_inherits_the_destination(env):
    other = env.tmp / "other-wiki"
    other.mkdir()
    (other / "SCHEMA.md").write_text("other")
    for flags in ([], ["--org", ORG, "--omnara-project", PROJ]):
        code, out = env.run("--wiki", str(other), "--write", *flags)
        assert code == 2
        assert "properties are not used" in out
    assert env.fake.requests == []


def test_other_wiki_without_a_prj_wiki_needs_all_flags(env):
    env.has_wiki = False
    code, out = env.run("--wiki", str(env.wiki), "--write")
    assert code == 2
    assert "pass --org, --omnara-project and --store" in out
    assert env.fake.requests == []


def test_same_wiki_by_another_spelling_uses_the_properties(env):
    link = env.tmp / "link"
    link.symlink_to(env.wiki)
    assert env.run("--wiki", str(link))[0] == 1


def test_wiki_override_must_be_a_wiki(env):
    code, out = env.run("--wiki", str(env.tmp))
    assert code == 2
    assert "not a project wiki" in out


def test_token_from_config_file_only_uses_the_token(env, monkeypatch):
    monkeypatch.delenv("OMNARA_TOKEN")
    omnara_config(env, token=TOKEN, org_id="org_default", project_id="proj_default")
    assert env.run()[0] == 1
    request = env.fake.requests[0]
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["User-Agent"] == "prunejuice-omnara/0.1.0"
    assert "org_default" not in str(request.url)


def test_missing_or_malformed_token(env, monkeypatch):
    monkeypatch.delenv("OMNARA_TOKEN")
    assert env.run()[0] == 3
    monkeypatch.setenv("OMNARA_TOKEN", f"{TOKEN}\nInjected: 1")
    assert env.run()[0] == 3  # env.run asserts the token is not printed
    assert env.fake.requests == []


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_token_never_in_output_even_if_echoed_by_the_server(env, as_json):
    env.fake.faults.append(
        lambda r: httpx.Response(401, json={"error": f"bad token {TOKEN}", "code": "unauthorized"})
    )
    assert env.run(*as_json)[0] == 3

    def explode(request):
        raise RuntimeError(f"headers: {request.headers['Authorization']}")

    env.fake.faults[:] = [explode]
    code, out = env.run(*as_json)
    assert code == 3
    assert "RuntimeError" in out


def test_redirects_are_not_followed(env):
    env.fake.faults.append(lambda r: httpx.Response(302, headers={"Location": "https://evil.example/"}))
    code, out = env.run()
    assert code == 3
    assert "redirect" in out
    assert len(env.fake.requests) == 1


@pytest.mark.parametrize(
    "base", ["https://api.omnara.com/v1", "http://127.0.0.1:8/v1", "http://localhost/v1", "http://[::1]/v1"]
)
def test_allowed_bases(base):
    assert check_base(base) == base


@pytest.mark.parametrize(
    "base", ["http://api.omnara.com/v1", "ftp://x/v1", "https://u:p@host/v1", "api.omnara.com"]
)
def test_refused_bases(env, monkeypatch, base):
    monkeypatch.setenv("OMNARA_API", base)
    assert env.run()[0] == 2
    assert env.fake.requests == []


def test_create_store_always_asks_for_read_access():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return error(403, "forbidden")

    client = Client("https://api.omnara.com/v1", "t", ORG, PROJ, transport=httpx.MockTransport(handler))
    with pytest.raises(Exception, match="forbidden"):
        client.create_store("x", "d")
    assert bodies[0]["agent_access"] == "read"


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_token_in_the_error_code_is_redacted_too(env, as_json):
    env.fake.faults.append(
        lambda r: httpx.Response(401, json={"error": f"bad {TOKEN}", "code": f"unauthorized_{TOKEN}"})
    )
    code, out = env.run(*as_json)  # env.run asserts the token is not in the output
    assert code == 3
    assert "[token]" in out


def _store_echo(env, field, value):
    env.fake.stores[STORE][field] = value


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_token_echoed_in_agent_access_never_reaches_output_or_disk(env, as_json):
    _store_echo(env, "agent_access", TOKEN)
    for args in (as_json, ["--write", *as_json]):
        code, out, err = env.prj("sync", *args)
        assert code in (0, 1), out + err
        assert TOKEN not in out + err and "[token]" in out + err
    assert TOKEN not in env.manifest_path.read_text()
    code, out, err = env.prj("status", *as_json)
    assert TOKEN not in out + err


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_token_in_an_unmanaged_filename_never_reaches_output_or_disk(env, as_json):
    env.fake.files[f"concepts/{TOKEN}.md"] = b"x"
    for args in (as_json, ["--write", *as_json]):
        code, out, err = env.prj("sync", *args)
        assert TOKEN not in out + err
        assert as_json == [] or "[token]" in out  # text mode only counts unmanaged files
    assert TOKEN not in env.manifest_path.read_text()
    assert TOKEN not in "".join(env.prj("status", *as_json)[1:])


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_store_id_carrying_the_token_is_refused_before_anything_is_written(env, as_json):
    env.fake.stores[STORE]["id"] = "mst_" + TOKEN
    env.fake.data["mst_" + TOKEN] = {}
    code, out, err = env.prj("sync", "--write", *as_json)
    assert code == 3
    assert TOKEN not in out + err
    assert env.fake.writes == []
    assert not (env.tmp / "state").exists() or not list((env.tmp / "state").rglob("*.json"))


@pytest.mark.parametrize("bad", ["mst_", "mst_a/b", "x" * 5, "mst_a b", None])
def test_malformed_store_id_is_an_api_failure(env, bad):
    env.fake.stores[STORE]["id"] = bad
    code, out, err = env.prj("sync", "--write")
    assert code == 3
    assert env.fake.writes == []


def test_status_never_prints_a_saved_store_id_that_carries_the_token(env):
    state = env.tmp / "state" / "prunejuice-omnara"
    state.mkdir(parents=True)
    store_id = "mst_" + TOKEN
    (state / f"{store_id}.json").write_text(
        json.dumps({"store_id": store_id, "wiki_root": str(env.wiki.resolve()), "files": {}})
    )
    for flags in ([], ["--json"]):
        code, out, err = env.prj("status", *flags)
        assert TOKEN not in out + err and "[token]" in out


@pytest.mark.parametrize("as_json", [[], ["--json"]])
def test_server_error_fields_and_hints_never_leak(env, as_json):
    env.fake.faults.append(
        lambda r: httpx.Response(
            500, json={"error": TOKEN, "code": TOKEN, "hint": TOKEN, "current_digest": TOKEN}
        )
    )
    code, out, err = env.prj("sync", *as_json)
    assert code == 3 and TOKEN not in out + err


def test_prj_errors_raised_by_omnara_code_are_scrubbed(env, monkeypatch):
    from prunejuice.errors import PrjError

    def boom(ns, ctx):
        print(f"stdout {TOKEN}")
        print(f"stderr {TOKEN}", file=__import__("sys").stderr)
        raise PrjError(f"c-{TOKEN}", f"msg {TOKEN}", hint=f"hint {TOKEN}", details=[f"d {TOKEN}"], exit=2)

    monkeypatch.setattr(commands, "run_status", boom)
    env.write_catalog()
    code = main(["--catalog", str(env.catalog), "omnara", "status", "--team", "acme"])
    captured = env.capsys.readouterr()
    assert code == 2
    text = captured.out + captured.err
    assert TOKEN not in text
    assert text.count("[token]") >= 5


def test_unexpected_crash_message_is_not_echoed(env, monkeypatch):
    def boom(ns, ctx):
        raise RuntimeError(f"secret {TOKEN}")

    monkeypatch.setattr(commands, "run_status", boom)
    code, out, err = env.prj("status")
    assert code == 1 and TOKEN not in out + err and "RuntimeError" in out + err


def test_manifest_values_must_be_digests(env):
    assert env.run("--write")[0] == 0
    data = json.loads(env.manifest_path.read_text())
    data["files"]["concepts/a.md"] = "not-a-digest"
    env.manifest_path.write_text(json.dumps(data))
    assert env.prj("status")[0] == 1
    assert env.run()[0] == 2


def test_token_is_pinned_for_the_whole_run(env, monkeypatch):
    """The config token changes after the client is built; the original must still be redacted."""
    monkeypatch.delenv("OMNARA_TOKEN")
    omnara_config(env, token=TOKEN)
    env.fake.stores[STORE]["agent_access"] = TOKEN  # echoed in the warning

    def rotate(request):
        config = env.tmp / "home" / ".config" / "omnara" / "config.json"
        config.write_text(json.dumps({"token": "omn_" + "rotated-token-" * 3}))

    env.fake.faults.append(lambda r: rotate(r))  # returns None: the request proceeds
    for flags in ([], ["--json"]):
        omnara_config_path = env.tmp / "home" / ".config" / "omnara" / "config.json"
        omnara_config_path.write_text(json.dumps({"token": TOKEN}))
        code, out, err = env.prj("sync", *flags)
        assert code == 1, out + err
        assert TOKEN not in out + err and "[token]" in out
        assert env.fake.requests


@pytest.mark.parametrize("short", ["true", "x", "a" * 19])
def test_a_short_token_is_refused_as_malformed(env, monkeypatch, short):
    monkeypatch.setenv("OMNARA_TOKEN", short)
    code, out, err = env.prj("sync", "--json")
    data = json.loads(out)  # still valid JSON: nothing was redacted into it
    assert code == 3 and data["exit"] == 3
    assert "malformed" in data["error"] and f"'{short}'" not in out + err
    assert env.fake.requests == []
    assert env.prj("status")[0] == 1


def test_a_token_of_20_characters_is_accepted(env, monkeypatch):
    monkeypatch.setenv("OMNARA_TOKEN", "a" * 20)
    env.fake.requests.clear()
    code, out, err = env.prj("status", "--offline")  # the fake only accepts TOKEN
    assert code == 0
