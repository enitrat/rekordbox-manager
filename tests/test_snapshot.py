import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from conftest import SqliteRekordbox, tone

from rbx.cli import main
from rbx.library import Library, atomic_json, digest
from rbx.problem import Problem
from rbx.service import Service
from rbx.snapshot import backup, restore, verify

V1_SNAPSHOT = Path(__file__).parent / "fixtures" / "v1-snapshot"


def restore_into(snapshot, tmp_path, **options):
    return restore(
        snapshot,
        library_dir=tmp_path / "restored-library",
        rekordbox_dir=tmp_path / "restored-rekordbox",
        rekordbox=SqliteRekordbox,
        **options,
    )


def test_snapshot_made_by_the_first_release_restores(tmp_path):
    """The fixture was written by the v1 code (commit c60ecb1) from a library with an adopted
    track, a reconciled playlist with a local-only entry, a download, a DRM issue, a
    Rekordbox-only file, and a streaming entry."""
    snapshot = tmp_path / "snapshot"
    shutil.copytree(V1_SNAPSHOT, snapshot)

    result = restore_into(snapshot, tmp_path)

    rb = SqliteRekordbox(tmp_path / "restored-rekordbox/master.db")
    contents = rb.read().contents
    assert all(Path(c.path).is_file() for c in contents.values() if c.local)
    assert contents["rb-stream"].path == "soundcloud:tracks:42"
    assert rb.cues("rb-adopted") == "[1000,2000]"
    assert rb.read().playlists["rb-prepared"].content_ids == ("rb-adopted", "rb-dbbc7c09", "rb-external")
    assert result["relocated"] == 5
    with Library.open(tmp_path / "restored-library") as library:
        adopted = library.one("SELECT * FROM tracks WHERE rb_id='rb-adopted'")
        assert library.track_file(adopted) == Path(contents["rb-adopted"].path)
        assert digest(library.track_file(adopted)) == adopted["sha256"]
        assert library.rekordbox_db == tmp_path / "restored-rekordbox/master.db"
        service = Service(library, providers=object(), rekordbox=rb)
        status = service.status()
        assert [(i["code"], i["title"]) for i in service.issues()] == [("drm-protected", "Protected Song")]
    assert {p["name"]: p["membership_pending"] for p in status["playlists"]} == {
        "Local set": False,
        "Weekend": False,
    }
    assert not any(p["reconciliation_required"] for p in status["playlists"])


@pytest.fixture
def rekordbox(tmp_path, library, audio):
    """A Rekordbox folder with one prepared track that lives outside the library."""
    folder = tmp_path / "Pioneer/rekordbox"
    (folder / "share").mkdir(parents=True)
    (folder / "share/ANLZ0000.DAT").write_bytes(b"analysis")
    with sqlite3.connect(folder / "master.db") as db:
        db.executescript(
            """CREATE TABLE content(id, path, title, artist, duration, cues);
            CREATE TABLE playlist(id, name); CREATE TABLE song(playlist_id, content_id, track_no);"""
        )
        db.execute("INSERT INTO content VALUES ('rb-1', ?, 'Prepared', 'DJ', 2, '[1,2]')", (str(audio),))
        db.execute("INSERT INTO content VALUES ('rb-2', 'spotify:track:x', 'Stream', 'DJ', 2, '[]')")
    library.config["rekordbox_db"] = str(folder / "master.db")
    library.save_config()
    return SqliteRekordbox(folder / "master.db")


def test_backup_and_restore_relocate_every_audio_file(library, rekordbox, audio, tmp_path):
    service = Service(library, providers=object(), rekordbox=rekordbox)
    service.adopt()
    service.import_file(tone(tmp_path / "local.wav", 660), "Set")
    snapshot = Path(backup(library, rekordbox, tmp_path / "cloud")["snapshot"])
    manifest = verify(snapshot)
    assert manifest["streaming_only_ids"] == ["rb-2"]
    assert sum(k.startswith("external/") for k in manifest["files"]) == 1

    restore_into(snapshot, tmp_path)

    restored = SqliteRekordbox(tmp_path / "restored-rekordbox/master.db")
    path = restored.read().contents["rb-1"].path
    assert path.startswith(str(tmp_path / "restored-library/external/"))
    assert digest(Path(path)) == digest(audio)
    assert restored.cues("rb-1") == "[1,2]"
    assert (tmp_path / "restored-rekordbox/share/ANLZ0000.DAT").read_bytes() == b"analysis"
    with Library.open(tmp_path / "restored-library") as copy:
        track = copy.one("SELECT * FROM tracks WHERE rb_id='rb-1'")
        assert copy.track_file(track) == Path(path)


def test_failed_backup_leaves_nothing_behind(library, rekordbox, audio, tmp_path):
    Service(library, providers=object(), rekordbox=rekordbox).adopt()
    audio.write_bytes(b"replaced")
    with pytest.raises(Problem, match="changed since rbx recorded it"):
        backup(library, rekordbox, tmp_path / "cloud")
    assert list((tmp_path / "cloud").iterdir()) == []


def test_verify_tells_missing_files_from_corrupt_ones(library, rekordbox, tmp_path):
    snapshot = Path(backup(library, rekordbox, tmp_path / "cloud")["snapshot"])
    (snapshot / "rekordbox/share/ANLZ0000.DAT").unlink()
    with pytest.raises(Problem) as missing:
        verify(snapshot)
    assert missing.value.code == "snapshot-incomplete"
    assert missing.value.details["missing"] == ["rekordbox/share/ANLZ0000.DAT"]
    (snapshot / "rekordbox/master.db").write_bytes(b"broken")
    with pytest.raises(Problem) as corrupt:
        verify(snapshot)
    assert corrupt.value.code == "snapshot-corrupt"


def test_corrupt_snapshot_is_never_restored(library, rekordbox, tmp_path):
    snapshot = Path(backup(library, rekordbox, tmp_path / "cloud")["snapshot"])
    (snapshot / "rekordbox/master.db").write_bytes(b"broken")
    with pytest.raises(Problem, match="do not match"):
        restore_into(snapshot, tmp_path)
    assert not (tmp_path / "restored-library").exists()


def test_existing_rekordbox_folder_is_kept_aside_only_when_asked(library, rekordbox, tmp_path):
    snapshot = Path(backup(library, rekordbox, tmp_path / "cloud")["snapshot"])
    existing = tmp_path / "restored-rekordbox"
    existing.mkdir()
    (existing / "master.db").write_bytes(b"fresh install")
    with pytest.raises(Problem, match="already holds"):
        restore_into(snapshot, tmp_path)
    result = restore_into(snapshot, tmp_path, replace_existing=True)
    assert (Path(result["retained_previous_rekordbox"]) / "master.db").read_bytes() == b"fresh install"


def test_manifest_path_traversal_rejected(library, rekordbox, tmp_path):
    snapshot = Path(backup(library, rekordbox, tmp_path / "cloud")["snapshot"])
    manifest = json.loads((snapshot / "manifest.json").read_text())
    manifest["files"]["../../outside"] = "x"
    atomic_json(snapshot / "manifest.json", manifest)
    with pytest.raises(Problem, match="escapes"):
        verify(snapshot)


def test_verify_needs_no_library(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("RBX_LIBRARY", str(tmp_path / "absent"))
    assert main(["verify", str(V1_SNAPSHOT), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["files"] == 9
