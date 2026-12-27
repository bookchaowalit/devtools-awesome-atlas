"""The container start must not touch every lake file each time (health check: 120 s)."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location(
    "docker_entrypoint", Path(__file__).parents[1] / "docker-entrypoint.py"
)
entrypoint = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entrypoint)
APP = 10001


@pytest.fixture
def volume(tmp_path, monkeypatch):
    runtime = tmp_path / "data"
    (runtime / "lake").mkdir(parents=True)
    (runtime / "lake" / "manifest.json").write_text("{}")
    state = SimpleNamespace(runtime=runtime, owner=0, changed=[])
    real_stat = Path.stat

    def stat(path, **kwargs):
        if path == runtime:
            return SimpleNamespace(
                st_uid=state.owner, st_gid=state.owner, st_mode=0o40755
            )
        return real_stat(path, **kwargs)

    def chown(path, uid, gid, **_):
        assert (uid, gid) == (APP, APP)
        state.changed.append(Path(path).name)

    monkeypatch.setattr(entrypoint.os, "geteuid", lambda: 0)
    monkeypatch.setattr(entrypoint.os, "chown", chown)
    monkeypatch.setattr(Path, "stat", stat)
    return state


def test_a_fresh_volume_is_handed_over_with_its_root_last(volume):
    entrypoint.prepare_runtime(volume.runtime, APP, APP)
    assert volume.changed == ["lake", "manifest.json", "data"]


def test_a_volume_the_app_owns_is_not_walked_again(volume):
    volume.owner = APP
    entrypoint.prepare_runtime(volume.runtime, APP, APP)
    assert volume.changed == []


def test_ownership_can_be_repaired_after_a_restore(volume):
    volume.owner = APP
    entrypoint.prepare_runtime(volume.runtime, APP, APP, fix_ownership=True)
    assert volume.changed == ["lake", "manifest.json", "data"]
