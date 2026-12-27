"""The container start repairs ownership, and leaves alone what is already right."""

import os
import runpy
from pathlib import Path

ENTRYPOINT = runpy.run_path(str(Path(__file__).parents[1] / "docker-entrypoint.py"))


def start(runtime, monkeypatch, uid, gid):
    changed = []
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr(
        "os.chown", lambda path, *_, **__: changed.append(Path(path).name)
    )
    ENTRYPOINT["prepare_runtime"](runtime, uid, gid)
    return changed


def volume(tmp_path):
    runtime = tmp_path / "data"
    (runtime / "lake").mkdir(parents=True)
    (runtime / "lake" / "manifest.json").write_text("{}")
    return runtime


def test_files_with_another_owner_are_handed_over(tmp_path, monkeypatch):
    changed = start(volume(tmp_path), monkeypatch, os.getuid() + 1, os.getgid())
    assert changed == ["data", "lake", "manifest.json"]


def test_files_the_app_owns_are_not_written_to(tmp_path, monkeypatch):
    changed = start(volume(tmp_path), monkeypatch, os.getuid(), os.getgid())
    assert changed == ["data"]
