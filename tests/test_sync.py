"""Plan and apply semantics against the in-memory fake store."""

import httpx
import pytest

from conftest import STORE, error, sha

ALL = {"SCHEMA.md", "index.md", "log.md", "concepts/a.md", "entities/deep/nested/b.md"}


def test_dry_run_plans_and_writes_nothing(env):
    code, actions = env.actions()
    assert code == 1
    assert actions == dict.fromkeys(ALL, "create")
    assert env.fake.writes == []
    assert not env.manifest_path.exists()


def test_write_then_in_sync(env):
    code, out = env.run("--write")
    assert code == 0, out
    assert set(env.fake.files) == ALL
    assert env.manifest == {p: sha(env.fake.files[p]) for p in ALL}
    env.fake.requests.clear()
    code, actions = env.actions()  # walks nested directories across pages
    assert code == 0
    assert actions == dict.fromkeys(ALL, "unchanged")
    assert any("cursor" in r.url.params for r in env.fake.requests)
    assert any(r.url.params.get("path") == "entities/deep/nested" for r in env.fake.requests)
    assert env.fake.writes == []


def test_identical_remote_is_never_adopted_or_pruned(env):
    env.fake.files["concepts/a.md"] = b"alpha"
    code, data = env.run_json("--write")
    assert code == 0
    item = next(i for i in data["items"] if i["path"] == "concepts/a.md")
    assert (item["action"], item["note"]) == ("unchanged", "not uploaded by us")
    assert "concepts/a.md" not in env.manifest
    assert ("PUT", "concepts/a.md") not in env.fake.writes
    assert "not uploaded by us" in env.run()[1]

    (env.wiki / "concepts/a.md").unlink()
    code, data = env.run_json("--write", "--prune")
    assert data["unmanaged"] == ["concepts/a.md"]
    assert env.fake.files["concepts/a.md"] == b"alpha"


def test_force_takes_over_and_recovers_a_lost_manifest(env):
    env.run("--write")
    env.manifest_path.unlink()
    env.fake.files["index.md"] = b"differs"
    code, actions = env.actions("--force")
    assert code == 1
    assert actions == dict.fromkeys(ALL, "update")
    assert env.run("--write", "--force")[0] == 0
    assert set(env.manifest) == ALL
    (env.wiki / "concepts/a.md").unlink()
    assert env.run("--write", "--prune")[0] == 0
    assert "concepts/a.md" not in env.fake.files


def test_update_when_remote_is_still_ours(env):
    env.run("--write")
    env.write("concepts/a.md", "alpha 2")
    assert env.actions()[1]["concepts/a.md"] == "update"
    assert env.run("--write")[0] == 0
    assert env.fake.files["concepts/a.md"] == b"alpha 2"
    assert env.manifest["concepts/a.md"] == sha(b"alpha 2")


def test_remote_edit_is_a_conflict_until_forced(env):
    env.run("--write")
    env.fake.files["concepts/a.md"] = b"edited by someone"
    for local in ("alpha", "alpha 2"):
        env.write("concepts/a.md", local)
        code, actions = env.actions("--write")
        assert (code, actions["concepts/a.md"]) == (1, "conflict")
        assert env.fake.files["concepts/a.md"] == b"edited by someone"
    assert env.run("--write", "--force")[0] == 0
    assert env.fake.files["concepts/a.md"] == b"alpha 2"


def test_unknown_remote_file_with_our_path_is_a_conflict(env):
    env.fake.files["index.md"] = b"someone else's index"
    code, actions = env.actions("--write")
    assert code == 1
    assert actions["index.md"] == "conflict"
    assert env.fake.files["index.md"] == b"someone else's index"
    assert "index.md" not in env.manifest


def test_change_between_plan_and_write_is_a_conflict(env):
    env.run("--write")
    env.write("concepts/a.md", "alpha 2")

    def race(request):
        if request.method == "PUT":
            env.fake.files["concepts/a.md"] = b"raced"

    env.fake.faults.append(race)
    code, actions = env.actions("--write")
    assert (code, actions["concepts/a.md"]) == (1, "conflict")
    assert env.fake.files["concepts/a.md"] == b"raced"
    assert env.manifest["concepts/a.md"] == sha(b"alpha")


def test_stale_is_reported_and_deleted_only_with_prune(env):
    env.run("--write")
    env.fake.files["notes/unmanaged.md"] = b"not ours"
    (env.wiki / "concepts/a.md").unlink()
    code, data = env.run_json("--write")
    assert code == 1
    assert {i["path"]: i["action"] for i in data["items"]}["concepts/a.md"] == "stale"
    assert data["unmanaged"] == ["notes/unmanaged.md"]
    assert "concepts/a.md" in env.fake.files

    code, actions = env.actions("--prune")
    assert (code, actions["concepts/a.md"]) == (1, "delete")
    assert "concepts/a.md" in env.fake.files

    assert env.run("--write", "--prune", "--force")[0] == 0
    assert "concepts/a.md" not in env.fake.files
    assert "concepts/a.md" not in env.manifest
    assert env.fake.files["notes/unmanaged.md"] == b"not ours"


def test_prune_never_deletes_a_remotely_changed_file(env):
    env.run("--write")
    (env.wiki / "concepts/a.md").unlink()
    env.fake.files["concepts/a.md"] = b"edited"
    code, actions = env.actions("--write", "--prune", "--force")
    assert (code, actions["concepts/a.md"]) == (1, "conflict")
    assert env.fake.files["concepts/a.md"] == b"edited"


def test_gone_on_both_sides_is_forgotten(env):
    env.run("--write")
    (env.wiki / "concepts/a.md").unlink()
    del env.fake.files["concepts/a.md"]
    code, actions = env.actions("--write")
    assert (code, actions["concepts/a.md"]) == (0, "forget")
    assert "concepts/a.md" not in env.manifest


def test_prune_refused_with_no_local_pages(env):
    env.run("--write")
    (env.wiki / "concepts/a.md").unlink()
    (env.wiki / "entities/deep/nested/b.md").unlink()
    env.fake.requests.clear()
    code, out = env.run("--write", "--prune")
    assert code == 2
    assert "no local pages" in out
    assert env.fake.requests == []


def test_retried_put_finding_our_bytes_is_not_recorded(env):
    env.run("--write")
    env.write("concepts/a.md", "alpha 2")
    calls = []

    def lose_response(request):
        if request.method == "PUT" and not calls:
            calls.append(1)
            env.fake.handle(request)
            raise httpx.ReadTimeout("lost", request=request)

    env.fake.faults.append(lose_response)
    code, data = env.run_json("--write")
    item = next(i for i in data["items"] if i["path"] == "concepts/a.md")
    assert (code, item["action"], item["done"]) == (0, "unchanged", False)
    assert item["note"] == "already has this content; upload not confirmed as ours"
    assert env.manifest["concepts/a.md"] == sha(b"alpha")
    assert env.sleeps == [0.5]


def test_429_then_matching_409_is_not_recorded_and_the_run_continues(env):
    calls = []

    def other_writer(request):
        if request.method == "PUT" and request.url.params["path"] == "concepts/a.md" and not calls:
            calls.append(1)
            env.fake.files["concepts/a.md"] = b"alpha"
            return error(429, "rate_limited")

    env.fake.faults.append(other_writer)
    code, actions = env.actions("--write")
    assert (code, actions["concepts/a.md"]) == (0, "unchanged")
    assert set(env.manifest) == ALL - {"concepts/a.md"}


def assert_not_ours(env, path="concepts/a.md"):
    """The remote holds our bytes, unrecorded: never claimed, overwritten or pruned."""
    code, data = env.run_json("--write")
    item = next(i for i in data["items"] if i["path"] == path)
    assert (code, item["action"], item["note"]) == (0, "unchanged", "not uploaded by us")
    assert path not in env.manifest

    env.write(path, "alpha edited")
    code, actions = env.actions("--write")
    assert (code, actions[path]) == (1, "conflict")
    assert env.fake.files[path] == b"alpha"

    (env.wiki / path).unlink()
    code, data = env.run_json("--write", "--prune")
    assert data["unmanaged"] == [path]
    assert env.fake.files[path] == b"alpha"


def test_rejected_upload_then_identical_bytes_from_another_writer(env):
    def throttle(request):
        if request.method == "PUT" and request.url.params["path"] == "concepts/a.md":
            return error(429, "rate_limited")

    env.fake.faults.append(throttle)
    assert env.run("--write")[0] == 3
    env.fake.faults.clear()
    env.fake.files["concepts/a.md"] = b"alpha"
    assert_not_ours(env)


def lose_every_response(env, path):
    def fault(request):
        if request.method == "PUT" and request.url.params["path"] == path:
            env.fake.handle(request)
            raise httpx.ReadTimeout("lost", request=request)

    env.fake.faults.append(fault)
    assert env.run("--write")[0] == 3
    env.fake.faults.clear()


def test_lost_responses_leave_the_file_unclaimed(env):
    lose_every_response(env, "concepts/a.md")
    assert_not_ours(env)


def test_force_takes_over_after_lost_responses(env):
    lose_every_response(env, "concepts/a.md")
    env.write("concepts/a.md", "alpha edited")
    assert env.run("--write", "--force")[0] == 0
    assert env.manifest["concepts/a.md"] == sha(b"alpha edited")


def test_first_attempt_conflict_with_our_digest_is_not_success(env):
    def same_content_race(request):
        if request.method == "PUT" and request.url.params["path"] == "concepts/a.md":
            return error(409, "expected_digest_required", current_digest=sha(b"alpha"))

    env.fake.faults.append(same_content_race)
    code, actions = env.actions("--write")
    assert (code, actions["concepts/a.md"]) == (1, "conflict")


def test_retried_delete_answering_404_is_success(env):
    env.run("--write")
    (env.wiki / "concepts/a.md").unlink()
    calls = []

    def lose_response(request):
        if request.method == "DELETE" and not calls:
            calls.append(1)
            env.fake.handle(request)
            return error(503, "service_unavailable")

    env.fake.faults.append(lose_response)
    assert env.run("--write", "--prune")[0] == 0
    assert "concepts/a.md" not in env.manifest


def test_retry_honours_retry_after_and_is_bounded(env):
    env.fake.faults.append(
        lambda r: httpx.Response(
            429, headers={"Retry-After": "7"}, json={"code": "rate_limited", "error": "x"}
        )
    )
    code, out = env.run()
    assert code == 3
    assert "rate_limited" in out
    assert len(env.fake.requests) == 4
    assert env.sleeps == [7, 7, 7]


def test_424_and_transport_errors_are_retried_but_403_is_not(env):
    queue = [lambda r: error(424, "upstream_unavailable")]

    def once(request):
        if queue:
            return queue.pop()(request)

    env.fake.faults.append(once)
    assert env.run()[0] == 1
    assert len(env.sleeps) == 1

    env.fake.requests.clear()
    env.fake.faults[:] = [lambda r: error(403, "forbidden")]
    code, out = env.run()
    assert code == 3
    assert len(env.fake.requests) == 1


def test_interrupted_write_resumes(env):
    def fail_on_log(request):
        if request.method == "PUT" and request.url.params["path"] == "entities/deep/nested/b.md":
            return error(400, "invalid_request")

    env.fake.faults.append(fail_on_log)
    code, data = env.run_json("--write")
    assert code == 3
    done = {i["path"] for i in data["items"] if i["done"]}
    assert done and done == set(env.fake.files) == set(env.manifest)

    env.fake.faults.clear()
    env.fake.requests.clear()
    assert env.run("--write")[0] == 0
    assert {p for _, p in env.fake.writes} == ALL - done


def test_keyboard_interrupt_keeps_completed_work(env):
    def interrupt(request):
        if request.method == "PUT" and len(env.fake.files) == 2:
            raise KeyboardInterrupt

    env.fake.faults.append(interrupt)
    assert env.run("--write")[0] == 3
    confirmed = set(env.manifest)
    assert len(confirmed) == 2

    env.fake.faults.clear()
    assert env.run("--write")[0] == 0
    assert set(env.manifest) == ALL
    (env.wiki / "concepts/a.md").unlink()
    assert "concepts/a.md" in confirmed
    assert env.run("--write", "--prune")[0] == 0
    assert "concepts/a.md" not in env.fake.files


def test_missing_store(env):
    del env.fake.stores[STORE]
    code, out = env.run("--write")
    assert code == 2
    assert "--create-store" in out
    assert env.fake.writes == []

    code, out = env.run("--create-store")
    assert code == 1
    assert "would be created" in out
    assert env.fake.writes == []

    code, out = env.run("--create-store", "--write")
    assert code == 0, out
    assert env.fake.stores[STORE]["agent_access"] == "read"
    assert set(env.fake.files) == ALL
    assert "warning" not in out


def test_ambiguous_store_creation_stops_before_any_upload(env):
    del env.fake.stores[STORE]
    calls = []

    def lose_response(request):
        if request.method == "POST" and not calls:
            calls.append(1)
            env.fake.handle(request)
            return error(500, "internal_error")

    env.fake.faults.append(lose_response)
    code, out = env.run("--create-store", "--write")
    assert code == 3
    assert "now exists" in out and "Run again" in out
    assert [method for method, _ in env.fake.writes] == ["POST", "POST"]
    assert env.run("--create-store", "--write")[0] == 0


@pytest.mark.parametrize("flags", [["--write"], ["--create-store", "--write"]])
def test_unwritable_state_directory_stops_before_any_change(env, flags):
    if "--create-store" in flags:
        del env.fake.stores[STORE]
    (env.tmp / "state").write_text("a file where the directory should be")
    code, out = env.run(*flags)
    assert code == 3
    assert "not writable" in out
    assert env.fake.writes == []


def test_read_write_store_warns(env):
    env.fake.stores[STORE]["agent_access"] = "read_write"
    code, out = env.run()
    assert "agents can edit" in out


def test_manifest_from_another_wiki_is_refused(env):
    env.run("--write")
    other = env.manifest_path.read_text().replace(str(env.wiki), "/somewhere/else")
    env.manifest_path.write_text(other)
    env.fake.requests.clear()
    code, out = env.run("--write", "--force")
    assert code == 2
    assert "/somewhere/else" in out
    assert env.fake.writes == []


def test_corrupt_manifest_is_refused(env):
    env.run("--write")
    env.manifest_path.write_text("{")
    assert env.run()[0] == 2


def test_oversize_file_is_skipped(env):
    env.write("concepts/big.md", "x" * (10 * 1024 * 1024 + 1))
    code, actions = env.actions("--write")
    assert (code, actions["concepts/big.md"]) == (1, "too-large")
    assert "concepts/big.md" not in env.fake.files


@pytest.mark.parametrize(
    ("status", "changes"),
    [(202, {}), (200, {"path": "other.md"}), (200, {"digest": "sha256:" + "0" * 64})],
)
def test_only_the_documented_confirmation_records_an_upload(env, status, changes):
    def answer(request):
        if request.method != "PUT":
            return None
        body = {"path": request.url.params["path"], "digest": sha(request.content), **changes}
        return httpx.Response(status, json=body)

    env.fake.faults.append(answer)
    code, out = env.run("--write")
    assert code == 3
    assert "upload not confirmed" in out
    assert not env.manifest_path.exists()
