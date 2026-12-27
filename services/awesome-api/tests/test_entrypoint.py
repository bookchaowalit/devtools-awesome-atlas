"""The container start must not touch every lake file each time (health check: 120 s)."""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

ENTRYPOINT = runpy.run_path(str(Path(__file__).parents[1] / "docker-entrypoint.py"))
prepare_runtime = ENTRYPOINT["prepare_runtime"]
APP = 10001


@pytest.fixture
def volume(tmp_path, monkeypatch):
    runtime = tmp_path / "data"
    (runtime / "lake").mkdir(parents=True)
    (runtime / "lake" / "manifest.json").write_text("{}")
    state = SimpleNamespace(runtime=runtime, owners={}, changed=[])

    def owned_by(path, uid, gid):
        return state.owners.get(path.name, 0) == uid == gid

    def chown(path, uid, gid, **_):
        assert (uid, gid) == (APP, APP)
        state.changed.append(Path(path).name)

    monkeypatch.setitem(prepare_runtime.__globals__, "owned_by", owned_by)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("os.chown", chown)
    return state


def test_a_fresh_volume_is_handed_over_with_its_root_last(volume):
    prepare_runtime(volume.runtime, APP, APP)
    assert volume.changed == ["lake", "manifest.json", "data"]


def test_a_volume_the_app_owns_is_not_walked_again(volume):
    volume.owners = {"data": APP, "lake": APP}
    prepare_runtime(volume.runtime, APP, APP)
    assert volume.changed == []


def test_a_database_restored_as_root_is_repaired(volume):
    volume.owners = {"data": APP, "lake": APP}
    (volume.runtime / "catalog.sqlite3").write_text("")
    prepare_runtime(volume.runtime, APP, APP)
    assert "catalog.sqlite3" in volume.changed


def test_deeper_files_are_repaired_on_request(volume):
    volume.owners = {"data": APP, "lake": APP}
    prepare_runtime(volume.runtime, APP, APP, fix_ownership=True)
    assert volume.changed == ["lake", "manifest.json", "data"]
