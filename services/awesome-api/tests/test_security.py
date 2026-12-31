"""What the public read-only API must refuse: writes, paths that leave the lake, hostile
input in queries, and links from an upstream README that do not lead to GitHub."""

import json

import pytest
from fastapi.testclient import TestClient

from awesome_api.app import create_app
from awesome_api.config import Config
from awesome_api.lake import Lake, checksum
from awesome_api.store import Store
from awesome_api.sync import Coordinator

ROOT = "sindresorhus/awesome"
CATALOG = (
    b"# Awesome\n## Tools\n- [Tools](https://github.com/org/awesome-tools) - Tools.\n"
)
HOSTILE = b"""# Tools
- [Good](https://github.com/a/good) - Fine.
- [Script](javascript:alert(1)) - no
- [Data](data:text/html,<script>alert(1)</script>) - no
- [Lookalike](https://github.com.evil.test/a/lookalike) - no
- [Userinfo](https://github.com@evil.test/a/userinfo) - no
- [Password](https://user:word@github.com/a/password) - no
- [Port](https://github.com:8443/a/port) - no
- [Deep](https://github.com/a/deep/blob/main/x) - no
- [Dots](https://github.com/a/..) - no
- [Internal](http://169.254.169.254/latest/meta-data) - no
- [File](file:///etc/passwd) - no
- [Referenced][bad]

[bad]: https://evil.test/a/referenced
"""


@pytest.fixture
def catalog(tmp_path):
    config = Config(runtime_dir=tmp_path, sync_enabled=False, max_sources=16)
    payloads = {ROOT: CATALOG, "org/awesome-tools": HOSTILE}
    asked = []

    def fetch(source_id):
        asked.append(source_id)
        return payloads[source_id]

    store = Store(tmp_path / "catalog.sqlite3")
    lake = Lake(tmp_path / "lake")
    worker = Coordinator(
        config, store, lake, fetch=fetch, daily_fetch=lambda source, day: None
    )
    worker.sync()
    app = create_app(config, store=store, lake=lake, coordinator=worker)
    with TestClient(app) as client:
        yield client, lake, asked


def test_only_github_repository_links_reach_the_reader_or_the_fetcher(catalog):
    client, _, asked = catalog
    items = client.get("/api/v1/projects", params={"kind": "all"}).json()["items"]
    assert sorted(item["id"] for item in items) == ["a/good", "org/awesome-tools"]
    assert all(item["url"] == f"https://github.com/{item['id']}" for item in items)
    assert sorted(asked) == ["org/awesome-tools", ROOT]


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/api/v1/projects",
        "/api/v1/categories",
        "/api/v1/sources",
        "/api/v1/compare",
        "/api/v1/daily/sources",
        "/api/v1/daily",
        "/api/v1/status",
    ],
)
def test_no_route_accepts_a_write(catalog, path):
    client, _, asked = catalog
    before = len(asked)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert client.request(method, path).status_code == 405, method
    assert len(asked) == before


@pytest.mark.parametrize(
    "hostile",
    [
        "../../etc/passwd",
        "a/..",
        "a/b/c",
        "a/b?x=1",
        "a/b#x",
        "https://evil.test/a/b",
        "a@evil.test/b",
        "a'/b",
    ],
)
def test_a_source_or_id_that_is_not_owner_slash_repo_is_refused(catalog, hostile):
    client, _, asked = catalog
    before = len(asked)
    for path, params in (
        ("/api/v1/compare", {"left": hostile, "right": "org/awesome-tools"}),
        ("/api/v1/compare", {"left": "org/awesome-tools", "right": hostile}),
        ("/api/v1/daily", {"source": hostile}),
        ("/api/v1/projects", {"ids": hostile}),
    ):
        assert client.get(path, params=params).status_code == 400, (path, params)
    assert len(asked) == before


@pytest.mark.parametrize("name", ["q", "category", "source", "section"])
def test_sql_in_a_filter_is_only_text_to_search_for(catalog, name):
    client, _, _ = catalog
    for hostile in ("' OR 1=1 --", "x'; DROP TABLE projects; --", '") OR ("1"="1'):
        response = client.get("/api/v1/projects", params={name: hostile})
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 0
    assert client.get("/api/v1/projects", params={"kind": "all"}).json()["total"] == 2


@pytest.mark.parametrize("layer", ["raw", "bronze"])
@pytest.mark.parametrize("escape", ["relative", "absolute"])
def test_a_manifest_cannot_name_a_file_outside_its_layer(
    catalog, tmp_path, layer, escape
):
    _, lake, _ = catalog
    path = next((lake.root / "manifests").glob("*.json"))
    manifest = json.loads(path.read_bytes())
    # The very bytes the manifest promises, so that only the place is wrong.
    outside = tmp_path / "outside.bin"
    outside.write_bytes((lake.root / manifest[layer]["path"]).read_bytes())
    assert checksum(outside.read_bytes()) == manifest[layer]["sha256"]
    folder = "landing" if layer == "raw" else "bronze"
    manifest[layer]["path"] = (
        str(outside) if escape == "absolute" else f"{folder}/../../outside.bin"
    )
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="lake layer"):
        lake.read(path)


def test_a_manifest_from_outside_the_lake_is_not_read(catalog, tmp_path):
    _, lake, _ = catalog
    stray = tmp_path / "stray.json"
    stray.write_bytes(next((lake.root / "manifests").glob("*.json")).read_bytes())
    for path in (stray, lake.root / "manifests" / ".." / ".." / "stray.json"):
        with pytest.raises(ValueError, match="lake"):
            lake.read(path)


@pytest.mark.parametrize("source_id", ["../../outside", "a/../../../outside"])
def test_a_capture_cannot_be_filed_under_a_path(tmp_path, source_id):
    lake = Lake(tmp_path / "lake")
    with pytest.raises(ValueError):
        lake.commit(
            source={"id": source_id, "url": f"https://github.com/{source_id}"},
            raw=b"x",
            records=[],
            role="list",
        )
    assert not list(tmp_path.rglob("*"))
