import json
import sqlite3

import pytest

from rbx.cli import main
from rbx.library import BASE_SCHEMA, Library
from rbx.problem import Problem
from rbx.service import Service


def test_json_error_and_flags_after_command(tmp_path, capsys):
    code = main(["status", "--json", "--no-input", "--library", str(tmp_path / "absent")])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert output["schema_version"] == 1
    assert output["error"]["code"] == "not-configured"


def test_invalid_arguments_are_json(capsys):
    assert main(["issues", "resolve", "abc", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid-arguments"


def test_one_operation_per_library(tmp_path):
    with Library.open(tmp_path, create=True):
        with pytest.raises(Problem) as busy:
            with Library.open(tmp_path):
                pass
    assert busy.value.code == "busy"


def test_first_release_library_states_carry_over(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"version": 1, "rekordbox_db": "x", "tools": {}}))
    with sqlite3.connect(root / "library.sqlite") as db:
        db.executescript(BASE_SCHEMA)
        db.execute("PRAGMA user_version=1")
        rows = [
            ("sc:review", "rb-1", 1), ("sc:legacy", "rb-2", 1),
            ("local:new", None, 1), ("local:synced", "rb-4", 1), ("sc:gone", "rb-3", 0),
        ]
        for pid, rb_id, active in rows:
            db.execute("INSERT INTO playlists (id,provider,provider_id,url,name,rb_id,active) "
                       "VALUES (?,?,?,'',?,?,?)", (pid, pid.split(":")[0], pid, pid, rb_id, active))
        db.execute("INSERT INTO sources (id,provider,provider_id,url,title) "
                   "VALUES ('soundcloud:9','soundcloud','9','u','9')")
        db.execute("INSERT INTO memberships VALUES ('sc:gone','soundcloud:9',1)")
        db.execute("INSERT INTO settings VALUES ('reconciliation:sc:review', ?)",
                   (json.dumps({"state": "active", "pending_sources": ["soundcloud:9"]}),))
        db.execute("INSERT INTO settings VALUES ('last_backup', '{\"created\": \"then\"}')")

    with Library.open(root) as library:
        service = Service(library, providers=object(), rekordbox=object())
        status = service.status()
        review = {p["id"]: p["reconciliation_required"] for p in status["playlists"]}
        assert review == {
            "sc:review": True, "sc:legacy": True, "local:new": False, "local:synced": False
        }
        assert status["last_backup"] == {"created": "then"}
        (issue,) = service.issues()
        assert (issue["code"], issue["title"]) == ("match-required", "")
