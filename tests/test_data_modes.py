"""The data folder and the database are readable by the app's own user only."""

from __future__ import annotations

import os
import sqlite3
import stat

import pytest

from oncofiles import config, data_modes, server

# the session fixture of conftest replaces the attribute, never this name
from oncofiles.data_modes import tighten


def _mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def data(tmp_path, monkeypatch):
    before = os.umask(0o022)
    folder = tmp_path / "data"
    folder.mkdir(mode=0o755)
    monkeypatch.setattr(config, "DATA_DIR", folder)
    monkeypatch.setattr(config, "DATABASE_PATH", folder / "synthetic.db")
    yield folder
    os.umask(before)


def test_existing_files_and_every_later_one_are_owner_only(data):
    db = sqlite3.connect(data / "synthetic.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE t (x)")
    db.commit()
    names = ["synthetic.db", "synthetic.db-wal", "synthetic.db-shm"]
    assert all(_mode(data / n) == 0o644 for n in names)

    assert tighten() == 4
    assert _mode(data) == 0o700
    assert all(_mode(data / n) == 0o600 for n in names)
    db.execute("INSERT INTO t VALUES (1)")  # the open database still works
    db.commit()
    db.close()

    (data / "later.txt").write_text("synthetic")
    (data / "sub").mkdir()
    assert _mode(data / "later.txt") == 0o600 and _mode(data / "sub") == 0o700
    again = sqlite3.connect(data / "synthetic.db")
    again.execute("INSERT INTO t VALUES (2)")
    assert all(_mode(data / n) == 0o600 for n in names)
    again.close()
    assert tighten() == 0


def test_a_new_database_is_owner_only_from_the_start(data):
    tighten()
    sqlite3.connect(data / "synthetic.db").execute("CREATE TABLE t (x)").connection.close()
    assert _mode(data / "synthetic.db") == 0o600


def test_only_the_data_folder_itself_is_changed(data, tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    target = shared / "elsewhere.txt"
    target.write_text("synthetic")
    (shared / "synthetic.db").symlink_to(target)
    monkeypatch.setattr(config, "DATABASE_PATH", shared / "synthetic.db")
    tighten()
    assert _mode(shared) == 0o755 and _mode(target) == 0o644


def test_a_refused_change_never_stops_the_start(data, monkeypatch, caplog):
    def refuse(*_a, **_k):
        raise PermissionError("synthetic")

    monkeypatch.setattr("pathlib.Path.chmod", refuse)
    with caplog.at_level("WARNING"):
        assert tighten() == 0
    assert "PermissionError" in caplog.text and str(data) not in caplog.text


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
def test_the_server_sets_the_modes_before_it_runs(monkeypatch, transport):
    order = []
    monkeypatch.delenv("ONCOFILES_CELL", raising=False)
    monkeypatch.setattr(server, "MCP_TRANSPORT", transport)
    monkeypatch.setattr(data_modes, "tighten", lambda: order.append("modes"))
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: order.append("run"))
    server.main()
    assert order == ["modes", "run"]
