"""The plugin surface: property grammar, loading through prj, `prj omnara status`, scope handling."""

import json

import httpx
import pytest

import prunejuice_omnara
from conftest import ORG, ORG_NAME, PROJ, PROJ_NAME, STORE, TOKEN
from prunejuice.cli import main
from prunejuice.plugins.api import PluginContext
from prunejuice.plugins.testing import assert_static

SPECS = {s.key: s for s in prunejuice_omnara.property_keys()}


def test_property_keys_are_the_omnara_namespace():
    assert set(SPECS) == {"omnara.org", "omnara.project", "omnara.store"}
    assert all(s.scope == "both" and not s.list for s in SPECS.values())


@pytest.mark.parametrize(
    "key, good, bad",
    [
        (
            "omnara.org",
            [ORG, "org_sdq3okyt3wde3k5xkljz2xv26u", "org_abc123"],
            [
                "",
                "org_",
                "proj_abc",
                "ORG_abc",
                "org_ABC",
                "org_a-b",
                "org_a/../b",
                " org_abc",
                ["org_a"],
                7,
                None,
            ],
        ),
        (
            "omnara.project",
            [PROJ, "proj_agq5wpmdrj4xvll42g3hmypvye", "proj_abc123"],
            ["", "proj_", "org_abc", "proj_ABC", "proj_a_b", "proj_a b", "proj_abc\n", ["proj_a"], 7, None],
        ),
        (
            "omnara.store",
            [STORE, "planterbox-wiki", "a", "a1-b2", "x" * 64],
            [
                "",
                "Team-Wiki",
                "-a",
                "a-",
                "a--b",
                "a_b",
                "a b",
                "a/b",
                "x" * 65,
                "mst_abc/../x",
                ["a"],
                7,
                None,
            ],
        ),
    ],
)
def test_property_grammar(key, good, bad):
    check = SPECS[key].check
    for value in good:
        assert check(value) is None, value
    for value in bad:
        assert check(value), value


def test_the_planterbox_properties_validate():
    values = {
        "omnara.org": "org_sdq3okyt3wde3k5xkljz2xv26u",
        "omnara.project": "proj_agq5wpmdrj4xvll42g3hmypvye",
        "omnara.store": "planterbox-wiki",
    }
    assert all(SPECS[k].check(v) is None for k, v in values.items())


def test_agents_md_section_is_static():
    def ctx(props):
        return PluginContext(
            team="acme", team_name="Acme", kind="team", project=None, root="", team_properties=props
        )

    section = assert_static(prunejuice_omnara, ctx({"omnara.store": STORE}))
    assert section.title == "Omnara" and STORE in section.body
    assert prunejuice_omnara.agents_md_section(ctx({})) is None
    assert prunejuice_omnara.agents_md_section(ctx({"omnara.store": "Bad Name"})) is None


def test_prj_validate_flags_a_bad_property(env):
    env.properties["omnara.org"] = "not-an-org"
    env.write_catalog()
    code = main(["--catalog", str(env.catalog), "validate"])
    out = env.capsys.readouterr()
    assert "omnara.org" in out.out + out.err
    assert code != 0


def test_prj_loads_the_plugin_and_lists_its_actions(env):
    env.write_catalog()
    with pytest.raises(SystemExit) as exc:
        main(["--catalog", str(env.catalog), "omnara", "--help"])
    assert exc.value.code == 0
    out = env.capsys.readouterr().out
    assert "sync" in out and "status" in out


def test_dry_run_sync_end_to_end_through_prj(env):
    code, out, err = env.prj("sync")
    assert code == 1  # changes pending
    assert "dry run" in out and f"store {STORE}" in out
    assert env.fake.writes == []
    assert not env.manifest_path.exists()


def test_old_path_flag_is_gone(env):
    with pytest.raises(SystemExit) as exc:
        env.prj("sync", "--path", ".")
    assert exc.value.code == 2


def test_status_shows_the_org_and_project_names_and_never_prints_the_token(env):
    code, out, err = env.prj("status")
    assert code == 0, out + err
    assert TOKEN not in out + err
    assert f"org {ORG_NAME} ({ORG})  project {PROJ_NAME} ({PROJ})  store {STORE}" in out
    assert "found in OMNARA_TOKEN" in out
    assert "manifest:    none" in out
    assert "warning" not in out
    # two reads, nothing else
    assert [(r.method, r.url.path) for r in env.fake.requests] == [
        ("GET", "/v1/orgs"),
        ("GET", f"/v1/orgs/{ORG}/projects/{PROJ}"),
    ]

    code, out, _ = env.prj("status", "--json")
    data = json.loads(out)
    assert code == 0
    assert data["destination"] == {"org": ORG, "project": PROJ, "store": STORE}
    assert data["names"] == {"org": ORG_NAME, "project": PROJ_NAME}
    assert data["token"] == {"found": True, "source": "OMNARA_TOKEN"}
    assert data["manifests"] == [] and data["problems"] == [] and data["warnings"] == []
    assert env.fake.writes == []


def test_status_offline_makes_no_network_call(env):
    code, out, err = env.prj("status", "--offline")
    assert code == 0, out + err
    assert TOKEN not in out + err
    assert f"org {ORG}  project {PROJ}  store {STORE}" in out
    assert "warning" not in out

    code, out, _ = env.prj("status", "--offline", "--json")
    data = json.loads(out)
    assert code == 0
    assert data["names"] == {"org": None, "project": None} and data["warnings"] == []
    assert env.fake.requests == []


def test_status_without_a_token_or_destination_makes_no_network_call(env, monkeypatch):
    monkeypatch.delenv("OMNARA_TOKEN")
    assert env.prj("status")[0] == 1
    monkeypatch.setenv("OMNARA_TOKEN", TOKEN)
    del env.properties["omnara.store"]
    code, out, _ = env.prj("status", "--json")
    assert code == 1 and "names" not in json.loads(out)
    assert env.fake.requests == []


def _lookup(env, *flags):
    code, out, err = env.prj("status", *flags)
    assert TOKEN not in out + err
    code_json, out_json, _ = env.prj("status", "--json", *flags)
    return code, out, code_json, json.loads(out_json)


def test_a_failed_name_lookup_is_a_warning_and_not_retried(env):
    env.fake.faults.append(lambda r: httpx.Response(503, json={"error": "down", "code": "unavailable"}))
    code, out, code_json, data = _lookup(env)
    assert code == code_json == 0  # the exit code does not depend on the network
    assert f"org {ORG}  project {PROJ}  store {STORE}" in out
    assert "warning:     could not look up the organization name: GET failed: HTTP 503" in out
    assert "warning:     could not look up the project name: GET failed: HTTP 503" in out
    assert data["names"] == {"org": None, "project": None} and len(data["warnings"]) == 2
    assert data["problems"] == [] and data["ok"]
    assert len(env.fake.requests) == 4 and env.sleeps == []  # one attempt per lookup, per run


def test_a_transport_failure_is_a_warning(env):
    def unreachable(request):
        raise httpx.ConnectError("no route to host")

    env.fake.faults.append(unreachable)
    code, out, _, data = _lookup(env)
    assert code == 0
    assert "could not look up the organization name: GET failed: ConnectError" in out
    assert data["names"] == {"org": None, "project": None}


def test_an_unknown_project_and_an_unseen_org_are_warnings(env):
    env.fake.orgs.pop(0)
    env.fake.projects.clear()
    code, out, _, data = _lookup(env)
    assert code == 0
    assert f"organization {ORG} is not visible to this token" in out
    assert "could not look up the project name: GET failed: HTTP 404" in out
    assert data["names"] == {"org": None, "project": None}


def test_only_the_matching_org_name_is_used(env):
    env.fake.orgs.reverse()
    _, out, _, data = _lookup(env)
    assert data["names"]["org"] == ORG_NAME and "Decoy" not in out


@pytest.mark.parametrize(
    "name",
    [
        "",
        " padded",
        "x" * 65,
        "red\x1b[31m",
        "two\nlines",
        "bell\x07",
        "rtl\u202eoverride",
        "ls\u2028",
        7,
        None,
    ],
)
def test_a_malformed_name_is_never_printed(env, name):
    env.fake.orgs[0]["name"] = name
    env.fake.projects[ORG, PROJ]["name"] = name
    code, out, _, data = _lookup(env)
    assert code == 0
    assert "API returned a malformed organization name" in out
    assert "API returned a malformed project name" in out
    assert data["names"] == {"org": None, "project": None}
    if isinstance(name, str) and name:
        assert name not in out


def test_a_name_carrying_the_token_is_never_printed(env):
    env.fake.orgs[0]["name"] = f"Acme {TOKEN}"
    code, out, _, data = _lookup(env)
    assert code == 0 and data["names"]["org"] is None and data["names"]["project"] == PROJ_NAME
    assert "malformed organization name" in out


def test_a_project_answer_for_another_id_is_refused(env):
    env.fake.projects[ORG, PROJ]["id"] = "proj_" + "c" * 26
    _, out, _, data = _lookup(env)
    assert data["names"]["project"] is None and "different project" in out


def test_names_may_hold_spaces_punctuation_and_unicode(env):
    env.fake.orgs[0]["name"] = "Planter Box, Inc."
    env.fake.projects[ORG, PROJ]["name"] = "Prune Jüice ✓"
    _, out, _, data = _lookup(env)
    assert f"org Planter Box, Inc. ({ORG})  project Prune Jüice ✓ ({PROJ})" in out
    assert data["names"] == {"org": "Planter Box, Inc.", "project": "Prune Jüice ✓"}


def test_status_reports_the_manifest_after_a_sync(env):
    assert env.run("--write")[0] == 0
    code, out, _ = env.prj("status", "--json")
    data = json.loads(out)
    assert code == 0
    assert [m["path"] for m in data["manifests"]] == [str(env.manifest_path)]
    assert data["manifests"][0]["files"] == len(env.manifest)
    assert env.manifest_path.exists()


def test_status_token_from_the_config_file(env, monkeypatch):
    monkeypatch.delenv("OMNARA_TOKEN")
    config = env.tmp / "home" / ".config" / "omnara" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"token": TOKEN, "org_id": "org_default"}))
    code, out, err = env.prj("status", "--json")
    data = json.loads(out)
    assert code == 0 and TOKEN not in out + err
    assert data["token"] == {"found": True, "source": str(config)}
    assert "org_default" not in out


def test_status_reports_problems_and_exits_1(env, monkeypatch):
    monkeypatch.delenv("OMNARA_TOKEN")
    del env.properties["omnara.store"]
    code, out, _ = env.prj("status")
    assert code == 1
    assert "NOT FOUND" in out and "prj prop set omnara.store" in out


def test_project_scope_uses_the_project_properties_and_omnara_project_flag(env):
    env.project_properties = {"omnara.store": "pa-store", "omnara.project": "proj_" + "c" * 26}
    code, out, _ = env.prj("status", "--json", scope=("--project", "pa"))
    data = json.loads(out)
    assert code == 0
    assert data["scope"] == {"team": "acme", "project": "pa"}
    assert data["destination"] == {"org": ORG, "project": "proj_" + "c" * 26, "store": "pa-store"}
    # `--project` is prj's scope; the Omnara project id is `--omnara-project`
    code, out, _ = env.prj("status", "--json", "--omnara-project", PROJ, scope=("--project", "pa"))
    assert json.loads(out)["destination"]["project"] == PROJ


@pytest.mark.parametrize(
    "action, flag",
    [("sync", f) for f in ("--writ", "--forc", "--prun", "--include-ra", "--create-sto", "--jso")]
    + [("status", "--jso"), ("status", "--sto"), ("status", "--offlin")],
)
def test_abbreviated_flags_are_rejected_without_any_http_call(env, action, flag):
    with pytest.raises(SystemExit) as exc:
        env.prj(action, flag)
    assert exc.value.code == 2
    assert env.fake.requests == [] and env.fake.writes == []
    assert not env.manifest_path.exists()


def test_abbreviation_is_off_for_every_registered_action():
    import argparse

    class Registry:
        actions = {}

        def action(self, name, *, help, run, configure=None, scope="team"):
            self.actions[name] = configure

    registry = Registry()
    prunejuice_omnara.register_commands(registry)
    assert set(registry.actions) == {"sync", "status"}
    for configure in registry.actions.values():
        sp = argparse.ArgumentParser()
        configure(sp)
        assert sp.allow_abbrev is False


def test_outside_a_registered_scope_prj_core_refuses_with_exit_1(env):
    nowhere = env.tmp / "nowhere"
    nowhere.mkdir()
    env.write_catalog()
    code = main(
        ["--catalog", str(env.catalog), "omnara", "sync", "--cwd", str(nowhere)]
        + ["--wiki", str(env.wiki), "--org", ORG, "--omnara-project", PROJ, "--store", STORE]
    )
    assert code == 1
    assert env.fake.requests == []


@pytest.mark.parametrize(
    "manifest",
    [
        {"store_id": "mst_bad/../id", "wiki_root": "/w", "files": {}},
        {"store_id": "mst_" + "a" * 26, "wiki_root": "/w", "files": ["a.md"]},
        {"store_id": "mst_" + "a" * 26, "wiki_root": "/w", "files": {"a.md": 1}},
        {"store_id": "mst_" + "b" * 26, "wiki_root": "/w", "files": {}},  # not its own file name
    ],
)
def test_status_reports_a_malformed_manifest_as_a_problem(env, manifest):
    state = env.tmp / "state" / "prunejuice-omnara"
    state.mkdir(parents=True)
    (state / ("mst_" + "a" * 26 + ".json")).write_text(json.dumps(manifest))
    code, out, _ = env.prj("status", "--json")
    data = json.loads(out)
    assert code == 1 and not data["ok"]
    assert any("unreadable manifest" in p for p in data["problems"])


def test_status_and_sync_agree_on_a_manifest_that_is_malformed(env):
    assert env.run("--write")[0] == 0
    env.manifest_path.write_text(json.dumps({**json.loads(env.manifest_path.read_text()), "files": ["x"]}))
    assert env.prj("status")[0] == 1
    assert env.run()[0] == 2
