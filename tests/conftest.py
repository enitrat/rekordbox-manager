import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from rbx.library import Library
from rbx.problem import Problem
from rbx.providers import Acquisition, Entry, playlist_of
from rbx.rekordbox import Collection, Content, RbPlaylist, Written, mirror_order
from rbx.service import Service


@pytest.fixture
def library(tmp_path):
    tools = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe")}
    if not all(tools.values()):
        pytest.skip("Tests require ffmpeg and ffprobe")
    with Library.open(tmp_path / "library", create=True) as lib:
        lib.config["tools"] = tools
        lib.save_config()
        yield lib


def tone(path: Path, frequency=440, duration=2) -> Path:
    subprocess.run(
        [shutil.which("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency={frequency}:duration={duration}", str(path)],
        check=True,
        capture_output=True,
    )
    return path


@pytest.fixture
def audio(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("Audio fixture requires ffmpeg")
    return tone(tmp_path / "track.wav")


def entry(provider_id, *, title="Same title", artist="Artist", duration=2):
    return Entry("soundcloud", provider_id, "https://soundcloud.com/artist/" + provider_id,
                 title, artist, duration)


def online(name, entries):
    entries = [e if isinstance(e, Entry) else entry(e) for e in entries]
    return playlist_of("soundcloud", name, name, name, entries)


class FakeProviders:
    def __init__(self, audio):
        self.audio = audio
        self.playlists = {}
        self.downloads = 0
        self.resolutions = 0
        self.failure = None
        self.found = {}

    def playlist(self, url):
        value = self.playlists[url]
        if isinstance(value, Exception):
            raise value
        return value

    def resolve(self, source):
        self.resolutions += 1
        if self.failure:
            raise self.failure
        title, artist = self.found.get(source["provider_id"], ("", ""))
        return Acquisition("youtube:recording", "https://youtube.com/watch?v=recording",
                           title, artist, 2, "fake")

    def metadata(self, source):
        title, artist = self.found.get(source["provider_id"], ("", ""))
        return {"title": title, "artist": artist, "duration": 2, "url": source["url"]}

    def download(self, acquisition, destination):
        self.downloads += 1
        result = Path(destination) / "audio.wav"
        shutil.copy2(self.audio, result)
        return result


class FakeRekordbox:
    """Rekordbox in memory. `cues` stands in for preparation that must never be lost."""

    def __init__(self):
        self.tracks = {}
        self.playlists = {}
        self.failure = None

    def add(self, content_id, path, title="", artist="", duration=None, cues=()):
        self.tracks[content_id] = {"id": content_id, "path": str(path), "title": title,
                                   "artist": artist, "duration": duration, "cues": list(cues)}

    def read(self):
        return Collection(
            {i: Content(i, t["path"], t["title"], t["artist"], t["duration"]) for i, t in self.tracks.items()},
            {i: RbPlaylist(i, i, tuple(ids)) for i, ids in self.playlists.items()},
        )

    def require_closed(self):
        if self.failure:
            raise self.failure

    def write(self, tracks, mirrors):
        by_path = {t["path"]: i for i, t in self.tracks.items()}
        found = {t.id: t.rb_id if t.rb_id in self.tracks else by_path.get(t.path) for t in tracks}
        assert all(found[t.id] or Path(t.path).is_file() for t in tracks), "adding a missing file"
        desired = {}
        for mirror in mirrors:
            current = self.playlists.get(mirror.rb_id, []) if mirror.rb_id else []
            managed = list(dict.fromkeys(found[t] or "rb-" + t for t in mirror.track_ids))
            desired[mirror.id] = (mirror.rb_id or mirror.id, mirror_order(current, mirror.managed, managed), managed)
        self.require_closed()
        for track in tracks:
            if found[track.id] is None:
                found[track.id] = "rb-" + track.id
                self.add(found[track.id], track.path, track.title, track.artist, track.duration, [1234, 2345])
        for rb_id, order, _ in desired.values():
            self.playlists[rb_id] = order
        return Written(
            {t.id: (found[t.id], "needs-analysis") for t in tracks},
            {pid: (rb_id, managed) for pid, (rb_id, _, managed) in desired.items()},
            True,
        )


class SqliteRekordbox:
    """The sqlite stand-in for master.db used by the golden snapshot fixture."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.directory = self.db_path.parent

    def require_closed(self):
        pass

    def read(self):
        with sqlite3.connect(self.db_path) as db:
            contents = {
                r[0]: Content(r[0], r[1], r[2], r[3], r[4])
                for r in db.execute("SELECT id,path,title,artist,duration FROM content")
            }
            playlists = {
                pid: RbPlaylist(pid, name, tuple(
                    r[0] for r in db.execute(
                        "SELECT content_id FROM song WHERE playlist_id=? ORDER BY track_no", (pid,))
                ))
                for pid, name in db.execute("SELECT id,name FROM playlist").fetchall()
            }
        return Collection(contents, playlists)

    def relocate(self, paths):
        with sqlite3.connect(self.db_path) as db:
            for old, new in paths.items():
                db.execute("UPDATE content SET path=? WHERE path=?", (new, old))
        return len(paths)

    def cues(self, content_id):
        with sqlite3.connect(self.db_path) as db:
            return db.execute("SELECT cues FROM content WHERE id=?", (content_id,)).fetchone()[0]


@pytest.fixture
def world(library, audio):
    providers, rb = FakeProviders(audio), FakeRekordbox()
    return Service(library, providers=providers, rekordbox=rb), providers, rb


def fail(code):
    return Problem(code, code)
