import json

import pytest
from fastapi.testclient import TestClient

from awesome_api.app import create_app
from awesome_api.config import Config
from awesome_api.lake import Lake
from awesome_api.store import Store
from awesome_api.sync import Coordinator

ROOT = "sindresorhus/awesome"
CATALOG = b"""# Awesome
## Developer Tools
- [Tools](https://github.com/org/awesome-tools) - Tools to explore.
## Databases
- [Databases](https://github.com/org/awesome-databases)
"""
TOOLS = b"""# Tools
- [Alpha](https://github.com/a/alpha) - Alpha useful project.
- [Beta](https://github.com/b/beta) - Beta useful project.
"""
DATABASES = b"""# Databases
- [Alpha DB](https://github.com/A/ALPHA#setup) - Alpha in another category.
- [Gamma](https://github.com/c/gamma) - A database.
"""


def daily_payload(day, *repos):
    return json.dumps({"date": day, "language": None, "list": list(repos)}).encode()


@pytest.fixture
def runtime(tmp_path):
    config = Config(runtime_dir=tmp_path, sync_enabled=False, max_sources=16)
    payloads = {
        ROOT: CATALOG,
        "org/awesome-tools": TOOLS,
        "org/awesome-databases": DATABASES,
    }
    store = Store(tmp_path / "catalog.sqlite3")
    lake = Lake(tmp_path / "lake")
    worker = Coordinator(
        config,
        store,
        lake,
        fetch=lambda source: payloads[source],
        daily_fetch=lambda source, day: None,
    )
    return config, store, lake, worker, payloads


def test_sync_archives_before_projection_and_deduplicates_memberships(runtime):
    _, store, lake, worker, _ = runtime
    assert worker.sync() is True
    assert len(list((lake.root / "manifests").glob("*.json"))) == 3
    assert store.projects()["total"] == 3
    alpha = store.projects(ids=["a/alpha"])["items"][0]
    assert alpha["categories"] == ["databases", "developer-tools"]
    assert alpha["source_ids"] == ["org/awesome-databases", "org/awesome-tools"]
    assert alpha["stars"] is None and alpha["language"] is None
    assert store.projects(kind="list")["total"] == 2
    assert worker.status()["sources_synced"] == 2


def test_unchanged_sources_add_no_files_and_changes_still_do(runtime):
    _, store, lake, worker, payloads = runtime
    tools = "org/awesome-tools"

    def files():
        return sorted(path for path in lake.root.rglob("*") if path.is_file())

    worker.sync()

    def rows():
        items = store.projects(kind="all", sort="name")["items"]
        return [{**item, "updated_at": None} for item in items]

    first, before = files(), rows()
    synced = store.source_detail(tools)["last_synced_at"]
    store.failed(tools, "earlier error")
    assert worker.sync() is True
    assert files() == first and rows() == before
    assert store.source_detail(tools)["last_synced_at"] > synced
    assert store.source_detail(tools)["error"] is None

    # A -> B -> A: the way back is a change too, so a rebuild ends on the newest content.
    for payload, manifests in (
        (TOOLS + b"\n- [New](https://github.com/n/new)", 4),
        (TOOLS, 5),
    ):
        payloads[tools] = payload
        assert worker.sync() is True
        assert len(list((lake.root / "manifests").glob("*.json"))) == manifests
    assert store.rebuild(lake) == 5
    assert store.projects(source=tools)["total"] == 2
    # A rebuild forgets the digests: each source is captured once more, then no longer.
    worker.sync()
    worker.sync()
    assert len(list((lake.root / "manifests").glob("*.json"))) == 8


def test_unchanged_source_restores_shared_details_another_list_dropped(runtime):
    _, store, lake, worker, payloads = runtime
    worker.sync()
    payloads["org/awesome-tools"] = (
        b"- [Renamed](https://github.com/a/alpha) - Tools text."
    )
    worker._capture("org/awesome-tools")
    payloads["org/awesome-tools"] = b"- [Beta](https://github.com/b/beta) - Beta."
    worker._capture("org/awesome-tools")
    manifests = len(list((lake.root / "manifests").glob("*.json")))
    assert worker._capture("org/awesome-databases") is True
    for _ in range(2):  # live, then rebuilt
        alpha = store.projects(ids=["a/alpha"])["items"][0]
        assert alpha["description"] == "Alpha in another category."
        assert len(list((lake.root / "manifests").glob("*.json"))) == manifests
        store.rebuild(lake)


def test_digest_and_projection_are_written_together(runtime, monkeypatch):
    _, store, lake, worker, payloads = runtime
    tools = "org/awesome-tools"
    worker.sync()
    payloads[tools] = b"- [Changed](https://github.com/new/changed)"

    def fail(*args):
        raise OSError("metadata unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_metadata", fail)
        assert worker._capture(tools) is False
    assert store.projects(source=tools)["total"] == 2
    # The failed capture is the newest in the lake, so the old content must be archived after it.
    changed, payloads[tools] = payloads[tools], TOOLS
    assert worker._capture(tools) is True
    store.rebuild(lake)
    assert store.projects(source=tools)["total"] == 2
    payloads[tools] = changed
    assert worker._capture(tools) is True
    assert store.projects(source=tools)["items"][0]["id"] == "new/changed"


def test_rebuild_serves_the_shared_details_of_the_last_synced_list(runtime):
    _, store, lake, worker, _ = runtime
    worker.sync()
    for source_id, text in (
        ("org/awesome-databases", "Alpha in another category."),
        ("org/awesome-tools", "Alpha useful project."),
    ):
        assert worker._capture(source_id) is True
        for _ in range(2):  # live, then rebuilt
            alpha = store.projects(ids=["a/alpha"])["items"][0]
            assert alpha["description"] == text
            store.rebuild(lake)


def test_repeated_rebuilds_keep_the_order_and_times_of_the_last_syncs(runtime):
    _, store, lake, worker, _ = runtime
    tools = "org/awesome-tools"
    worker.sync()
    assert worker._capture("org/awesome-databases") is True
    assert worker._capture(tools) is True
    expected = store.projects(source=tools)
    synced = store.source_detail(tools)["last_synced_at"]
    for _ in range(3):
        store.rebuild(lake)
        assert store.projects(source=tools) == expected
        assert store.source_detail(tools)["last_synced_at"] == synced


def test_rebuild_ends_on_a_newer_capture_that_was_never_projected(runtime, monkeypatch):
    _, store, lake, worker, payloads = runtime
    worker.sync()
    worker.sync()  # Every source now has a sync time later than its capture.
    payloads[ROOT] = CATALOG.replace(b"Developer Tools", b"Music")

    def fail(*args):
        raise OSError("projection unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "replace_capture", fail)
        assert worker._capture(ROOT) is False
    for _ in range(2):
        store.rebuild(lake)
        assert store.source_detail("org/awesome-tools")["category"] == "music"


def test_rebuild_does_not_replay_a_refresh_that_never_happened(runtime):
    _, store, lake, worker, payloads = runtime
    tools = "org/awesome-tools"
    worker.sync()
    # Tools replaces the shared text, then drops the project; Databases is not synced again.
    for payload in (TOOLS + b"\n", b"- [Beta](https://github.com/b/beta) - Beta."):
        payloads[tools] = payload
        assert worker._capture(tools) is True
    for _ in range(3):  # live, then rebuilt
        alpha = store.projects(ids=["a/alpha"])["items"][0]
        assert alpha["description"] == "Alpha useful project."
        store.rebuild(lake)


def test_rebuild_replays_a_refresh_from_before_the_source_dropped_the_project(runtime):
    _, store, lake, worker, payloads = runtime
    databases = "org/awesome-databases"
    worker.sync()
    assert worker._capture("org/awesome-tools") is True
    assert worker._capture(databases) is True
    payloads[databases] = b"- [Gamma](https://github.com/c/gamma) - A database."
    assert worker._capture(databases) is True
    expected = store.projects(kind="all")
    alpha = store.projects(ids=["a/alpha"])["items"][0]
    assert alpha["name"] == "Alpha DB"
    for _ in range(2):
        store.rebuild(lake)
        assert store.projects(kind="all") == expected


def test_rebuild_keeps_the_time_of_an_unchanged_daily_sync(runtime):
    _, store, lake, worker, _ = runtime
    day = worker.today().isoformat()
    worker.daily_fetch = lambda source, requested: daily_payload(day, "a/alpha")
    assert worker._capture_daily(day) is True
    assert worker._capture_daily(day) is True
    expected = store.daily(date=day)
    assert expected["source"]["last_synced_at"] > expected["captured_at"]
    for _ in range(2):
        store.rebuild(lake)
        assert store.daily(date=day) == expected


def test_unchanged_source_is_archived_again_when_its_manifest_was_altered(runtime):
    _, store, lake, worker, _ = runtime
    worker.sync()
    worker.sync()  # The altered capture also has a refresh to replay.
    event_id = store.metadata(f"capture:{ROOT}")["event_id"]
    path = lake.root / "manifests" / f"{event_id}.json"
    manifest = json.loads(path.read_bytes())
    manifest["category_names"]["databases"] = "Corrupted"
    path.write_text(json.dumps(manifest))
    assert worker._capture(ROOT) is True
    assert store.metadata(f"capture:{ROOT}")["event_id"] != event_id
    for _ in range(3):  # live, then rebuilt: the replacement is newer than that refresh
        names = {item["id"]: item["name"] for item in store.categories()}
        assert names["databases"] == "Databases"
        store.rebuild(lake)


@pytest.mark.parametrize("content", ["[]", "null", '"text"'])
def test_unchanged_source_is_archived_again_when_its_manifest_is_not_an_object(
    runtime, content
):
    _, store, lake, worker, _ = runtime
    tools = "org/awesome-tools"
    worker.sync()
    event_id = store.metadata(f"capture:{tools}")["event_id"]
    (lake.root / "manifests" / f"{event_id}.json").write_text(content)
    assert worker._capture(tools) is True
    assert store.metadata(f"capture:{tools}")["event_id"] != event_id


@pytest.mark.parametrize("field", ["bronze", "event_id"])
def test_unchanged_source_is_archived_again_when_its_manifest_is_malformed(
    runtime, field
):
    _, store, lake, worker, _ = runtime
    tools = "org/awesome-tools"
    worker.sync()
    event_id = store.metadata(f"capture:{tools}")["event_id"]
    path = lake.root / "manifests" / f"{event_id}.json"
    manifest = json.loads(path.read_bytes())
    del manifest[field]
    path.write_text(json.dumps(manifest))
    assert worker._capture(tools) is True
    assert store.metadata(f"capture:{tools}")["event_id"] != event_id


def test_unchanged_source_is_archived_again_when_its_capture_is_lost(runtime):
    _, store, lake, worker, _ = runtime
    tools = "org/awesome-tools"
    worker.sync()
    event_id = store.metadata(f"capture:{tools}")["event_id"]
    (lake.root / "manifests" / f"{event_id}.json").unlink()
    assert worker._capture(tools) is True
    assert store.metadata(f"capture:{tools}")["event_id"] != event_id
    store.rebuild(lake)
    assert store.projects(source=tools)["total"] == 2


def test_content_projected_by_an_older_version_is_not_mistaken_for_the_last_capture(
    runtime,
):
    _, store, lake, worker, payloads = runtime
    tools, day = "org/awesome-tools", worker.today().isoformat()
    first, second = daily_payload(day, "a/alpha"), daily_payload(day, "b/beta")
    worker.daily_fetch = lambda source, requested: first
    worker.sync()
    worker._capture_daily(day)

    # An older version (after a rollback) stores newer content and knows nothing of digests.
    remembered = {
        key: store.metadata(key) for key in (f"capture:{tools}", f"capture:daily:{day}")
    }
    payloads[tools] = b"- [Other](https://github.com/o/other)"
    worker.daily_fetch = lambda source, requested: second
    worker._capture(tools)
    worker._capture_daily(day)
    for key, value in remembered.items():
        store.metadata(key, value, write=True)

    payloads[tools] = TOOLS
    worker.daily_fetch = lambda source, requested: first
    assert worker._capture(tools) is True and worker._capture_daily(day) is True
    for _ in range(2):
        assert store.projects(source=tools)["total"] == 2
        assert store.daily(date=day)["items"][0]["project"]["id"] == "a/alpha"
        store.rebuild(lake)


def test_unchanged_daily_snapshot_adds_no_files(runtime):
    _, store, lake, worker, _ = runtime
    day = worker.today().isoformat()
    raw = {"value": daily_payload(day, "a/alpha")}
    worker.daily_fetch = lambda source, requested: raw["value"]
    assert worker._capture_daily(day) is True
    synced = store.daily_sources()[0]["last_synced_at"]
    assert worker._capture_daily(day) is True
    assert len(list((lake.root / "manifests").glob("*.json"))) == 1
    assert store.daily_sources()[0]["last_synced_at"] > synced
    raw["value"] = daily_payload(day, "b/beta", "a/alpha")
    assert worker._capture_daily(day) is True
    assert len(list((lake.root / "manifests").glob("*.json"))) == 2


def test_api_filter_pagination_sort_ids_and_read_only(runtime):
    config, store, lake, worker, _ = runtime
    worker.sync()
    with TestClient(
        create_app(config, store=store, lake=lake, coordinator=worker)
    ) as client:
        assert client.get("/health").status_code == 200
        assert (
            client.get("/api/v1/projects", params={"q": "database"}).json()["total"]
            == 1
        )
        assert (
            client.get("/api/v1/projects", params={"category": "databases"}).json()[
                "total"
            ]
            == 2
        )
        assert (
            client.get(
                "/api/v1/projects", params={"source": "org/awesome-tools"}
            ).json()["total"]
            == 2
        )
        page = client.get(
            "/api/v1/projects", params={"sort": "name", "limit": 1, "offset": 1}
        ).json()
        assert page["total"] == 3 and page["items"][0]["id"] == "b/beta"
        assert page["limit"] == 1 and page["offset"] == 1
        assert (
            client.get("/api/v1/projects", params={"ids": "A/ALPHA,c/gamma"}).json()[
                "total"
            ]
            == 2
        )
        assert (
            client.get("/api/v1/projects", params={"kind": "all"}).json()["total"] == 5
        )
        categories = client.get("/api/v1/categories").json()["items"]
        assert {c["id"]: c["count"] for c in categories} == {
            "databases": 2,
            "developer-tools": 2,
        }
        assert len(client.get("/api/v1/sources").json()["items"]) == 2
        assert client.get("/api/v1/status").json()["state"] == "idle"
        for params in [
            {"limit": 101},
            {"offset": -1},
            {"kind": "bad"},
            {"sort": "bad"},
        ]:
            assert client.get("/api/v1/projects", params=params).status_code == 422
        assert (
            client.get(
                "/api/v1/projects",
                params={"ids": ",".join(f"a/r{i}" for i in range(201))},
            ).status_code
            == 400
        )
        assert client.post("/api/v1/projects").status_code == 405


def test_search_wildcards_are_literal(runtime):
    _, store, _, worker, _ = runtime
    worker.sync()
    assert store.projects(q="%")["total"] == 0
    assert store.projects(q="'")["total"] == 0
    assert store.projects(category="databases' OR 1=1 --")["total"] == 0


def test_lake_failure_is_closed_before_sqlite(runtime, monkeypatch):
    _, store, lake, worker, payloads = runtime
    worker.sync()
    before = store.projects(kind="all")
    payloads.update({source: raw + b"\n" for source, raw in payloads.items()})
    payloads["org/awesome-tools"] = b"- [Changed](https://github.com/new/changed)"
    monkeypatch.setattr(
        lake,
        "commit",
        lambda **kwargs: (_ for _ in ()).throw(OSError("lake unavailable")),
    )
    assert worker.sync() is False
    assert store.projects(kind="all") == before
    assert worker.status()["state"] == "degraded"
    assert "lake unavailable" in worker.status()["last_error"]


def test_manifest_write_failure_preserves_previous_projection(runtime, monkeypatch):
    _, store, lake, worker, payloads = runtime
    worker.sync()
    before = store.projects(kind="all")
    payloads.update({source: raw + b"\n" for source, raw in payloads.items()})
    payloads["org/awesome-tools"] = b"- [Changed](https://github.com/new/changed)"
    original = lake._write

    def fail_manifest(path, data):
        if path.parent.name == "manifests":
            raise OSError("manifest unavailable")
        return original(path, data)

    monkeypatch.setattr(lake, "_write", fail_manifest)
    assert worker.sync() is False
    assert store.projects(kind="all") == before


def test_partial_failure_retains_projects_and_success_removes_only_own_membership(
    runtime,
):
    _, store, _, worker, payloads = runtime
    worker.sync()
    payloads["org/awesome-tools"] = b"- [Beta](https://github.com/b/beta) - Updated."

    def fetch(source):
        if source == "org/awesome-databases":
            raise TimeoutError("source timeout")
        return payloads[source]

    worker.fetch = fetch
    assert worker.sync() is False
    alpha = store.projects(ids=["a/alpha"])["items"][0]
    assert alpha["source_ids"] == ["org/awesome-databases"]
    assert store.projects()["total"] == 3
    assert worker.status()["state"] == "degraded"
    assert (
        next(s for s in store.sources() if s["id"] == "org/awesome-databases")["error"]
        == "source timeout"
    )


def test_root_failure_does_not_prune_known_sources(runtime):
    _, store, _, worker, payloads = runtime
    worker.sync()
    worker.fetch = lambda source: (
        (_ for _ in ()).throw(TimeoutError("root unavailable"))
        if source == ROOT
        else payloads[source]
    )
    assert worker.sync() is False
    assert len(store.sources()) == 2 and store.projects()["total"] == 3


def test_rotation_is_fair_even_for_failing_sources(tmp_path):
    config = Config(runtime_dir=tmp_path, sync_enabled=False, max_sources=1)
    store, lake = Store(tmp_path / "catalog.sqlite3"), Lake(tmp_path / "lake")
    fetched = []

    def fetch(source):
        if source == ROOT:
            return CATALOG
        fetched.append(source)
        if source == "org/awesome-tools":
            raise TimeoutError("unavailable")
        return DATABASES

    worker = Coordinator(
        config, store, lake, fetch=fetch, daily_fetch=lambda source, day: None
    )
    worker.sync()
    worker.sync()
    worker.sync()
    assert len(set(fetched[:2])) == 2
    assert fetched[0] == fetched[2]


def test_empty_or_malformed_capture_does_not_prune_previous_data(runtime):
    _, store, _, worker, payloads = runtime
    worker.sync()
    before = store.projects()["total"]
    payloads[ROOT] = b"<!doctype html><html>upstream error</html>"
    payloads["org/awesome-tools"] = b""
    assert worker.sync() is False
    assert store.projects()["total"] == before


@pytest.mark.parametrize(
    "raw",
    [
        b"Temporarily unavailable. Please try again later.",
        b'<section><a href="https://github.com/new/project">Project</a></section>',
        b"# Tools\n- [External website](https://example.test/tool)",
    ],
)
def test_nonempty_unparsed_source_preserves_snapshot_and_reports_failure(runtime, raw):
    _, store, lake, worker, payloads = runtime
    worker.sync()
    source_id = "org/awesome-tools"
    before = store.projects(source=source_id, kind="all")
    last_synced_at = store.source_detail(source_id)["last_synced_at"]
    manifests = list((lake.root / "manifests").glob("*.json"))
    payloads[source_id] = raw

    assert worker._capture(source_id) is False
    assert store.projects(source=source_id, kind="all") == before
    assert store.source_detail(source_id)["last_synced_at"] == last_synced_at
    assert list((lake.root / "manifests").glob("*.json")) == manifests
    assert worker.status()["state"] == "degraded"
    assert "ไม่พบ GitHub repository" in store.source_detail(source_id)["error"]


def test_no_overlapping_sync(runtime):
    _, _, _, worker, _ = runtime
    worker.lock.acquire()
    try:
        assert worker.sync() is False
        assert worker.status()["state"] == "syncing"
    finally:
        worker.lock.release()


def test_rebuild_validates_committed_lake_and_replays_without_network(runtime):
    _, store, lake, worker, _ = runtime
    worker.sync()
    expected = store.projects(kind="all")
    rebuilt = Store(store.path.parent / "rebuilt.sqlite3")
    assert rebuilt.rebuild(lake) == 3
    assert rebuilt.projects(kind="all") == expected
    assert not list(rebuilt.path.parent.glob("*.md"))


def test_corrupt_bronze_rebuild_fails_before_any_projection_write(runtime):
    _, store, lake, worker, _ = runtime
    worker.sync()
    expected = store.projects(kind="all")
    next((lake.root / "bronze").rglob("*.parquet")).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="checksum"):
        store.rebuild(lake)
    assert store.projects(kind="all") == expected


def test_root_success_prunes_removed_sources_only_after_committed_capture(runtime):
    _, store, _, worker, payloads = runtime
    worker.sync()
    payloads[ROOT] = (
        b"## Developer Tools\n- [Tools](https://github.com/org/awesome-tools)"
    )
    assert worker.sync() is True
    assert len(store.sources()) == 1
    assert store.projects()["total"] == 2
    assert store.projects(ids=["a/alpha"])["items"][0]["categories"] == [
        "developer-tools"
    ]


def test_replaying_same_committed_manifest_is_idempotent(runtime):
    _, store, lake, worker, _ = runtime
    worker.sync()
    before = store.projects(kind="all")
    for manifest in (lake.root / "manifests").glob("*.json"):
        store.replace_capture(lake, manifest)
    assert store.projects(kind="all") == before


def test_lake_objects_are_immutable_and_manifest_publication_is_atomic(
    tmp_path, monkeypatch
):
    import os

    lake = Lake(tmp_path)
    path = tmp_path / "manifests" / "one.json"
    lake._write(path, b"complete")
    with pytest.raises(FileExistsError):
        lake._write(path, b"replacement")
    assert path.read_bytes() == b"complete"
    monkeypatch.setattr(
        os, "link", lambda *args: (_ for _ in ()).throw(OSError("publish failed"))
    )
    with pytest.raises(OSError):
        lake._write(tmp_path / "manifests" / "two.json", b"incomplete")
    assert not (tmp_path / "manifests" / "two.json").exists()
    assert not list(tmp_path.rglob(".pending-*"))
