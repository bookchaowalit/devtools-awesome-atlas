"""The API must start before every lake file has been looked at (health check: 120 s)."""

import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

ENTRYPOINT = runpy.run_path(str(Path(__file__).parents[1] / "docker-entrypoint.py"))
prepare_runtime = ENTRYPOINT["prepare_runtime"]
APP = 10001


class ChildExit(Exception):
    pass


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """data/lake/manifests/2026/manifest.json, root-owned unless named in `owned`."""
    runtime = tmp_path / "data"
    (runtime / "lake" / "manifests" / "2026").mkdir(parents=True)
    (runtime / "lake" / "manifests" / "2026" / "manifest.json").write_text("{}")
    state = SimpleNamespace(runtime=runtime, owned=set(), seen=[], changed=[], fork=1)

    def owned_by(path, uid, gid):
        assert (uid, gid) == (APP, APP)
        state.seen.append(path.name)
        return path.name in state.owned

    def chown(path, uid, gid, **_):
        state.owned.add(Path(path).name)
        state.changed.append(Path(path).name)

    def leave(status):
        raise ChildExit(status)

    monkeypatch.setitem(prepare_runtime.__globals__, "owned_by", owned_by)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("os.chown", chown)
    monkeypatch.setattr("os.fork", lambda: state.fork)
    monkeypatch.setattr("os._exit", leave)
    return state


def test_a_fresh_volume_is_the_apps_before_the_api_starts(volume):
    prepare_runtime(volume.runtime, APP, APP)
    assert volume.changed == ["data", "manifest.json", "2026", "manifests", "lake"]


def test_the_api_does_not_wait_for_files_deep_in_the_lake(volume):
    volume.owned = {"data", "lake", "manifests"}
    prepare_runtime(volume.runtime, APP, APP)
    assert volume.seen == ["lake", "manifests"]


def test_a_database_restored_as_root_is_repaired_before_the_start(volume):
    volume.owned = {"data", "lake", "manifests"}
    (volume.runtime / "catalog.sqlite3").write_text("")
    prepare_runtime(volume.runtime, APP, APP)
    assert "catalog.sqlite3" in volume.changed


def test_the_child_process_repairs_the_rest(volume):
    volume.owned = {"data", "lake", "manifests"}
    volume.fork = 0
    with pytest.raises(ChildExit) as leaving:
        prepare_runtime(volume.runtime, APP, APP)
    assert leaving.value.args == (0,)
    assert volume.changed == ["data", "manifest.json", "2026"]
