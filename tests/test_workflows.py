from pathlib import Path

import pytest
from conftest import entry, fail, online

from rbx.problem import Problem


def flipped(audio, tmp_path, name="different.wav"):
    data = bytearray(audio.read_bytes())
    data[-8] ^= 1
    (tmp_path / name).write_bytes(data)
    return tmp_path / name


def test_shared_track_is_acquired_once_and_removal_keeps_preparation(world):
    service, provider, rb = world
    for name in ("A", "B"):
        provider.playlists[name] = online(name, ["one"])
        service.follow(name)
    service.sync()
    assert provider.downloads == 1
    assert len(rb.tracks) == 1
    assert rb.playlists["soundcloud:A"] == rb.playlists["soundcloud:B"]
    track = next(iter(rb.tracks.values()))
    service.sync()
    assert provider.downloads == 1
    provider.playlists["A"] = online("A", [])
    service.sync()
    assert rb.playlists["soundcloud:A"] == []
    assert len(rb.playlists["soundcloud:B"]) == 1
    assert track["cues"] == [1234, 2345]
    assert Path(track["path"]).exists()


def test_failed_enumeration_preserves_memberships(world, library):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    service.sync()
    before = dict(rb.playlists)
    provider.playlists["A"] = fail("incomplete-playlist")
    result = service.sync()
    assert result["changes"][0]["error"]["code"] == "incomplete-playlist"
    assert rb.playlists == before
    assert library.one("SELECT COUNT(*) AS n FROM memberships")["n"] == 1


def test_preview_changes_no_persisted_state(world, library):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    provider.playlists["A"] = online("A", ["two"])
    result = service.sync(preview=True)
    assert result["changes"][0]["removed"] == ["soundcloud:one"]
    assert library.one("SELECT source_id FROM memberships")["source_id"] == "soundcloud:one"
    assert provider.downloads == 0
    assert not rb.tracks


def test_open_rekordbox_resumes_without_downloading(world):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    rb.failure = fail("rekordbox-running")
    result = service.sync()
    assert result["errors"][0]["code"] == "rekordbox-running"
    assert result["status"]["playlists"][0]["membership_pending"]
    rb.failure = None
    result = service.sync(offline=True)
    assert provider.downloads == 1
    assert not result["status"]["playlists"][0]["membership_pending"]


def test_failure_persists_without_repeated_retry_and_local_resolution(world, audio):
    service, provider, rb = world
    provider.playlists["A"] = online("A", [entry("one", title="", artist="")])
    service.follow("A")
    provider.failure = fail("drm-protected")
    service.sync()
    service.sync()
    assert provider.resolutions == 1
    issue = service.issues()[0]
    assert issue["title"] == ""
    assert issue["url"] == "https://soundcloud.com/artist/one"
    assert issue["attempts"] == 1
    service.resolve_issue(issue["id"], action="resolve", file=audio)
    service.sync()
    assert provider.resolutions == 1
    assert len(rb.tracks) == 1
    assert not service.issues()


def test_import_deduplicates_identical_files_without_title_matching(world, audio, tmp_path):
    service, provider, rb = world
    first = service.import_file(audio, "Set")
    second = service.import_file(audio, "Other set")
    assert first["id"] == second["id"]
    service.sync(offline=True)
    assert len(rb.tracks) == 1
    assert len(rb.playlists) == 2
    third = service.import_file(flipped(audio, tmp_path), "Set")
    assert third["id"] != first["id"]


def test_entries_resolving_to_one_recording_share_one_track(world):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one", "two"])
    service.follow("A")
    service.sync()
    assert provider.downloads == 1
    assert len(rb.playlists["soundcloud:A"]) == 1


def test_local_import_cannot_edit_online_membership(world, audio):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    with pytest.raises(Problem, match="online source"):
        service.import_file(audio, "A")


def test_reorder_preserves_track_identity(world, library, audio, tmp_path):
    service, provider, rb = world
    first = service.import_file(audio, "Set")
    second = service.import_file(flipped(audio, tmp_path), "Set")
    service.sync(offline=True)
    playlist = library.playlists()[0]
    with library.db:
        library.db.execute(
            "UPDATE memberships SET position=3-position WHERE playlist_id=?", (playlist["id"],)
        )
    service.sync(offline=True)
    assert rb.playlists[playlist["id"]] == [
        library.track(second["id"])["rb_id"],
        library.track(first["id"])["rb_id"],
    ]
    assert len(rb.tracks) == 2


def test_acquisition_metadata_fills_missing_listing_metadata(world, library):
    service, provider, rb = world
    provider.playlists["A"] = online("A", [entry("2083418979", title="", artist="")])
    provider.found["2083418979"] = ("Stay High (Club Mix)", "Ueberrest")
    service.follow("A")
    service.sync()
    assert library.one("SELECT title,artist FROM tracks") == {
        "title": "Stay High (Club Mix)",
        "artist": "Ueberrest",
    }
    assert next(iter(rb.tracks.values()))["title"] == "Stay High (Club Mix)"


def test_follow_nonempty_playlist_requires_reconciliation_before_sync(world):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    rb.playlists["rb-existing"] = ["prepared-old-track"]
    result = service.follow("A", rb_id="rb-existing")
    assert result["status"] == "reconciliation-required"
    assert result["rekordbox_playlist"]["existing_entries"] == 1
    assert result["next"] == 'rbx reconcile "A"'
    sync = service.sync(offline=True)
    assert sync["errors"][0]["code"] == "reconciliation-required"
    assert rb.playlists["rb-existing"] == ["prepared-old-track"]
    assert provider.downloads == 0


def test_empty_existing_playlist_is_connected_without_review(world):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    rb.playlists["rb-empty"] = []
    assert service.follow("A", rb_id="rb-empty")["status"] == "followed"
    service.sync()
    assert len(rb.playlists["rb-empty"]) == 1


def prepared(rb, audio, *tracks):
    for content_id, title, artist, duration, cues in tracks:
        rb.add(content_id, audio, title, artist, duration, cues)


def test_reconcile_approves_unique_match_and_preserves_local_membership(world, library, audio):
    service, provider, rb = world
    provider.playlists["A"] = online(
        "A", [entry("stay-high", title="Stay High (Club Mix)", artist="Ueberrest", duration=120)]
    )
    prepared(rb, audio, ("rb-match", "Stay High (Club Mix)", "Ueberrest", 120, [1234, 2345]),
             ("rb-local", "Private edit", "DJ", 180, [999]))
    rb.playlists["rb-existing"] = ["rb-match", "rb-local"]
    service.follow("A", rb_id="rb-existing")

    plan = service.reconcile("A")
    assert [item["source_id"] for item in plan["suggested"]] == ["soundcloud:stay-high"]
    assert plan["suggested"][0]["rb_content_id"] == "rb-match"
    assert [item["rb_content_id"] for item in plan["local_only"]] == ["rb-local"]

    result = service.reconcile("A", apply=True, accept_suggestions=True)
    assert result["status"] == "reconciled"
    assert provider.downloads == 0
    assert rb.playlists["rb-existing"] == ["rb-match", "rb-local"]
    assert rb.tracks["rb-match"]["cues"] == [1234, 2345]
    linked = library.one("SELECT track_id FROM sources WHERE id='soundcloud:stay-high'")
    track = library.track(linked["track_id"])
    assert track["rb_id"] == "rb-match"
    assert track["path"] == str(audio)


def test_sync_removes_managed_membership_but_keeps_new_local_extras(world, library, audio):
    service, provider, rb = world
    provider.playlists["A"] = online(
        "A", [entry("stay-high", title="Stay High", artist="Ueberrest", duration=120)]
    )
    prepared(rb, audio, ("rb-match", "Stay High", "Ueberrest", 120, [1234]),
             ("rb-local", "Local old", "DJ", 180, [999]),
             ("rb-later", "Local later", "DJ", 181, [888]))
    rb.playlists["rb-existing"] = ["rb-match", "rb-local"]
    service.follow("A", rb_id="rb-existing")
    reconciliation = service.reconcile("A", apply=True, accept_suggestions=True)
    assert reconciliation["accepted"][0]["rb_content_id"] == "rb-match"
    rb.playlists["rb-existing"].append("rb-later")
    provider.playlists["A"] = online("A", [])

    service.sync()

    assert rb.playlists["rb-existing"] == ["rb-local", "rb-later"]
    assert rb.tracks["rb-match"]["cues"] == [1234]


def test_ambiguous_matches_wait_for_explicit_choice(world, library, audio):
    service, provider, rb = world
    provider.playlists["A"] = online(
        "A", [entry("same", title="Same Recording", artist="Artist", duration=120)]
    )
    prepared(rb, audio, ("rb-one", "Same Recording", "Artist", 120, [1]),
             ("rb-two", "Same Recording", "Artist", 120, [2]))
    rb.playlists["rb-existing"] = ["rb-one", "rb-two"]
    service.follow("A", rb_id="rb-existing")

    assert len(service.reconcile("A")["ambiguous"]) == 1
    pending = service.reconcile("A", apply=True)
    assert pending["pending_sources"] == ["soundcloud:same"]
    assert service.issues()[0]["code"] == "match-required"
    assert provider.downloads == 0
    assert rb.playlists["rb-existing"] == ["rb-one", "rb-two"]
    service.sync()
    assert provider.downloads == 0

    applied = service.reconcile("A", apply=True, matches={"soundcloud:same": "rb-one"})
    assert applied["pending_sources"] == []
    assert service.issues() == []
    assert provider.downloads == 0
    assert rb.playlists["rb-existing"] == ["rb-one", "rb-two"]
    provider.playlists["A"] = online("A", [])
    service.sync()
    assert rb.playlists["rb-existing"] == ["rb-two"]


def test_identical_audio_in_two_rekordbox_entries_needs_an_explicit_choice(world, library, audio):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["numeric-id"])
    service.follow("A")
    service.sync()
    source = library.one("SELECT * FROM sources WHERE id='soundcloud:numeric-id'")
    downloaded = library.track(source["track_id"])
    placed = downloaded["rb_id"]
    prepared(rb, audio, ("rb-prepared", "Human title", "Actual artist", 2, [111, 222]))
    rb.playlists["rb-existing"] = ["rb-prepared"]
    service.follow("A", rb_id="rb-existing")

    plan = service.reconcile("A")
    assert plan["exact"] == []
    assert plan["ambiguous"][0]["candidates"][0]["evidence"] == "file-hash"
    service.reconcile("A", apply=True)
    assert library.track(downloaded["id"])["rb_id"] == placed
    assert service.prune()["files"] == []

    service.reconcile("A", apply=True, matches={"soundcloud:numeric-id": "rb-prepared"})
    assert provider.downloads == 1
    assert library.track(downloaded["id"])["rb_id"] == "rb-prepared"
    assert library.track(downloaded["id"])["path"] == str(audio)
    assert rb.tracks["rb-prepared"]["cues"] == [111, 222]
    assert service.prune()["files"] == [], "Rekordbox still plays the managed copy"


def test_undecided_entry_with_audio_is_not_placed(world, library, audio):
    service, provider, rb = world
    provider.playlists["A"] = online("A", [entry("x", title="Song", artist="DJ", duration=2)])
    service.follow("A")
    service.sync()
    prepared(rb, audio, ("rb-one", "Song", "DJ", 2, [1]), ("rb-two", "Song", "DJ", 2, [2]))
    rb.playlists["rb-existing"] = ["rb-one", "rb-two"]
    service.follow("A", rb_id="rb-existing")
    service.reconcile("A", apply=True)
    assert rb.playlists["rb-existing"] == ["rb-one", "rb-two"]


def test_reconcile_applies_the_same_online_snapshot_it_reviews(world, audio):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    prepared(rb, audio, ("rb-local", "Local track", "DJ", 2, [123]))
    rb.playlists["rb-existing"] = ["rb-local"]
    service.follow("A", rb_id="rb-existing")
    provider.playlists["A"] = online("A", [])

    result = service.reconcile("A", apply=True)

    assert result["online_only"] == []
    assert [item["rb_content_id"] for item in result["local_only"]] == ["rb-local"]
    assert rb.playlists["rb-existing"] == ["rb-local"]


def test_reconcile_looks_up_missing_metadata_before_matching(world, library, audio, tmp_path):
    service, provider, rb = world
    provider.playlists["A"] = online("A", [entry("1922615624", title="", artist="")])
    service.follow("A")
    service.sync()
    prepared_file = flipped(audio, tmp_path, "prepared.wav")
    rb.add("rb-prepared", prepared_file, "House On Fire", "L.zwo", 2, [1234])
    rb.playlists["rb-existing"] = ["rb-prepared"]
    service.follow("A", rb_id="rb-existing")
    provider.found["1922615624"] = ("L.zwo - House On Fire", "L.zwo")

    plan = service.reconcile("A")

    assert plan["metadata_enriched"] == 1
    assert plan["suggested"][0]["source_id"] == "soundcloud:1922615624"
    assert plan["suggested"][0]["rb_content_id"] == "rb-prepared"
    assert rb.playlists["rb-existing"] == ["rb-prepared"]
    provider.found.clear()
    provider.playlists["A"] = online("A", [entry("1922615624", title="", artist="", duration=None)])
    again = service.reconcile("A")
    assert again["suggested"][0]["rb_content_id"] == "rb-prepared", "lookup survives a refresh"


def test_adopt_registers_in_place_and_skips_streaming(world, library, audio, tmp_path):
    service, provider, rb = world
    rb.add("rb-a", audio, "A", "DJ", 2, [1])
    rb.add("rb-dup", tmp_path / "copy.wav", "A copy", "DJ", 2)
    (tmp_path / "copy.wav").write_bytes(audio.read_bytes())
    rb.add("rb-stream", "soundcloud:tracks:1", "Stream")

    result = service.adopt()

    statuses = {t["rb_id"]: t["status"] for t in result["tracks"]}
    assert statuses == {"rb-a": "adopted", "rb-dup": "review", "rb-stream": "skipped"}
    track = library.one("SELECT * FROM tracks WHERE rb_id='rb-a'")
    assert track["path"] == str(audio)
    assert not (library.root / "audio").exists()
    assert {t["status"] for t in service.adopt()["tracks"]} >= {"in-library"}
    moved = tmp_path / "moved.wav"
    audio.rename(moved)
    rb.tracks["rb-a"]["path"] = str(moved)
    assert {t["rb_id"]: t["status"] for t in service.adopt()["tracks"]}["rb-a"] == "relocated"
    assert library.track(track["id"])["path"] == str(moved)


def test_unfollow_keeps_tracks_and_matches(world):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    service.sync()
    service.unfollow("A")
    assert service.status()["playlists"] == []
    assert len(rb.playlists["soundcloud:A"]) == 1
    provider.playlists["B"] = online("B", ["one"])
    service.follow("B")
    service.sync()
    assert provider.downloads == 1


def test_missing_local_audio_never_removes_a_playlist_entry(world, library):
    service, provider, rb = world
    provider.playlists["A"] = online("A", ["one"])
    service.follow("A")
    service.sync()
    before = list(rb.playlists["soundcloud:A"])
    track = library.one("SELECT * FROM tracks")
    library.track_file(track).unlink()
    provider.failure = fail("network-failed")
    service.sync(offline=True)
    service.sync()
    assert rb.playlists["soundcloud:A"] == before
