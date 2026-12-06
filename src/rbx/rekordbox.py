"""Rekordbox's collection, read and written through pyrekordbox. Only this module knows its schema."""

from __future__ import annotations

import contextlib
import shutil
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .problem import Problem, redact

RECOVERY_COPIES = 10


@dataclass(frozen=True)
class Content:
    id: str
    path: str
    title: str = ""
    artist: str = ""
    duration: float | None = None

    @property
    def local(self) -> bool:
        """False for streaming entries, whose path is a provider URI rather than a file."""
        return bool(self.path) and not urlparse(self.path).scheme


@dataclass(frozen=True)
class RbPlaylist:
    id: str
    name: str
    content_ids: tuple[str, ...]


@dataclass(frozen=True)
class Collection:
    contents: dict[str, Content]
    playlists: dict[str, RbPlaylist]


@dataclass(frozen=True)
class TrackFile:
    """A library track as Rekordbox should know it."""

    id: str
    path: str
    title: str
    artist: str
    duration: float | None
    rb_id: str | None


@dataclass(frozen=True)
class Mirror:
    """The desired state of one followed playlist's Rekordbox counterpart.

    `managed` lists the Rekordbox entries rbx placed on the previous write. Every other entry in
    the Rekordbox playlist belongs to the user and is kept.
    """

    id: str
    name: str
    rb_id: str | None
    managed: list[str]
    track_ids: list[str]


@dataclass(frozen=True)
class Written:
    tracks: dict[str, tuple[str, str]]
    playlists: dict[str, tuple[str, list[str]]]
    changed: bool
    unverified: list[str] = field(default_factory=list)


def mirror_order(current: list[str], managed_before: list[str], managed_now: list[str]) -> list[str]:
    """Managed entries in online order, then the user's own entries in their existing order."""
    owned = set(managed_before) | set(managed_now)
    return list(managed_now) + [content_id for content_id in current if content_id not in owned]


def _placeholder(title) -> bool:
    return str(title or "").strip().isdigit()


def _content(content) -> Content:
    return Content(
        id=str(content.ID),
        path=content.FolderPath or "",
        title=content.Title or "",
        artist=content.Artist.Name if content.Artist else "",
        duration=content.Length,
    )


def _songs(db, playlist_id) -> list:
    return sorted(db.get_playlist_songs(PlaylistID=playlist_id).all(), key=lambda s: s.TrackNo)


class Rekordbox:
    def __init__(self, db_path: Path, recovery: Path | None = None):
        self.db_path = Path(db_path).expanduser().resolve()
        self.recovery = recovery

    @property
    def directory(self) -> Path:
        return self.db_path.parent

    def running(self) -> bool:
        from pyrekordbox.utils import get_rekordbox_pid

        return bool(get_rekordbox_pid())

    def require_closed(self) -> None:
        if self.running():
            raise Problem(
                "rekordbox-running",
                "Close Rekordbox and rerun; downloaded audio is kept.",
                action="Quit Rekordbox, then rerun the same command.",
            )

    @contextlib.contextmanager
    def _session(self):
        if not self.db_path.is_file():
            raise Problem(
                "rekordbox-missing",
                f"No Rekordbox database at {self.db_path}.",
                action="Run rbx setup --rekordbox-db /path/to/master.db.",
            )
        from pyrekordbox import Rekordbox6Database

        try:
            with contextlib.redirect_stdout(sys.stderr):
                with Rekordbox6Database(path=self.db_path, db_dir=self.directory, unlock=True) as db:
                    yield db
        except Problem:
            raise
        except Exception as exc:
            raise Problem(
                "rekordbox-failed",
                redact(f"{type(exc).__name__}: {exc}"),
                action="Run rbx doctor. Pre-change copies of master.db are kept in recovery/.",
            ) from None

    def read(self) -> Collection:
        with self._session() as db:
            contents = {str(c.ID): _content(c) for c in db.get_content()}
            playlists = {
                str(p.ID): RbPlaylist(
                    str(p.ID), p.Name, tuple(str(s.ContentID) for s in _songs(db, p.ID))
                )
                for p in db.get_playlist()
            }
        return Collection(contents, playlists)

    def write(self, tracks: list[TrackFile], mirrors: list[Mirror]) -> Written:
        """Make Rekordbox match the library. Touches nothing, and needs Rekordbox closed, only if
        something differs."""
        with self._session() as db:
            found = {track.id: self._find(db, track) for track in tracks}
            # A track Rekordbox does not know can only be added if its file is here.
            absent = {t.id for t in tracks if found[t.id] is None and not Path(t.path).is_file()}
            tracks = [t for t in tracks if t.id not in absent]
            mirrors = [
                replace(m, track_ids=[i for i in m.track_ids if i not in absent]) for m in mirrors
            ]
            missing = [t for t in tracks if found[t.id] is None]
            renames = [
                t
                for t in tracks
                if found[t.id] is not None
                and _placeholder(found[t.id].Title)
                and t.title
                and not _placeholder(t.title)
            ]
            targets = {}
            for mirror in mirrors:
                playlist = db.get_playlist(ID=mirror.rb_id) if mirror.rb_id else None
                if playlist is None and db.get_playlist(Name=mirror.name).all():
                    raise Problem(
                        "name-conflict",
                        f'Rekordbox already has a playlist named "{mirror.name}".',
                        action="Connect it with rbx follow URL --rekordbox-playlist-id ID.",
                    )
                targets[mirror.id] = playlist
            changed = bool(missing or renames or None in targets.values()) or any(
                self._needs_order(db, targets[m.id], self._desired(db, m, targets[m.id], found))
                for m in mirrors
            )
            planned = {
                m.id: self._desired(db, m, targets[m.id], found) for m in mirrors if not changed
            }
            if changed:
                self.require_closed()
                self._keep_recovery_copy()
                for track in missing:
                    found[track.id] = self._add(db, track)
                for track in renames:
                    self._retitle(db, found[track.id], track)
                for mirror in mirrors:
                    if targets[mirror.id] is None:
                        targets[mirror.id] = db.create_playlist(mirror.name)
                    playlist = targets[mirror.id]
                    desired = planned[mirror.id] = self._desired(db, mirror, playlist, found)
                    if self._needs_order(db, playlist, desired):
                        for song in _songs(db, playlist.ID):
                            db.delete(song)
                        db.flush()
                        for number, content_id in enumerate(desired, 1):
                            db.add_to_playlist(playlist, db.get_content(ID=content_id), track_no=number)
                db.commit()
            written, unverified = {}, []
            for mirror in mirrors:
                playlist = targets[mirror.id]
                if [str(s.ContentID) for s in _songs(db, playlist.ID)] != planned[mirror.id]:
                    unverified.append(mirror.name)
                managed = list(dict.fromkeys(str(found[t].ID) for t in mirror.track_ids))
                written[mirror.id] = (str(playlist.ID), managed)
            return Written(
                tracks={
                    t.id: (str(found[t.id].ID), self._analysis(db, found[t.id])) for t in tracks
                },
                playlists=written,
                changed=changed,
                unverified=unverified,
            )

    def relocate(self, paths: dict[str, str]) -> int:
        """Point Rekordbox entries and their analysis files at restored audio locations."""
        from pyrekordbox.anlz import AnlzFile

        self.require_closed()
        changed = 0
        with self._session() as db:
            for content in db.get_content():
                new_path = paths.get(content.FolderPath)
                if not new_path:
                    continue
                if content.AnalysisDataPath and db.get_anlz_dir(content).is_dir():
                    for analysis in db.get_anlz_paths(content).values():
                        if analysis:
                            file = AnlzFile.parse_file(analysis)
                            if "PPTH" in file:
                                file.set_path(new_path)
                                file.save()
                content.FolderPath = new_path
                content.FileNameL = Path(new_path).name
                changed += 1
            db.commit()
        return changed

    def check(self) -> dict:
        import importlib.metadata

        import sqlcipher3

        del sqlcipher3
        collection = self.read()
        return {
            "version": importlib.metadata.version("pyrekordbox"),
            "running": self.running(),
            "tracks": len(collection.contents),
            "playlists": len(collection.playlists),
        }

    @staticmethod
    def _find(db, track: TrackFile):
        """The entry recorded for the track; its ID carries the preparation even if the file
        moved. Otherwise the one entry already playing the track's file."""
        content = db.get_content(ID=track.rb_id) if track.rb_id else None
        if content is None:
            matches = db.get_content(FolderPath=track.path).all()
            if len(matches) > 1:
                raise Problem(
                    "identity-conflict",
                    f"Several Rekordbox entries play {Path(track.path).name}.",
                    action="Remove the duplicate entries in Rekordbox, then rerun.",
                )
            content = matches[0] if matches else None
        return content

    @staticmethod
    def _artist_id(db, name):
        if not name:
            return None
        return (db.get_artist(Name=name).first() or db.add_artist(name)).ID

    def _add(self, db, track: TrackFile):
        return db.add_content(
            track.path,
            Title=track.title,
            SrcTitle=track.title,
            SrcArtistName=track.artist,
            ArtistID=self._artist_id(db, track.artist),
            Length=round(track.duration or 0),
        )

    def _retitle(self, db, content, track: TrackFile):
        content.Title = content.SrcTitle = track.title
        content.SrcArtistName = track.artist
        content.ArtistID = self._artist_id(db, track.artist) or content.ArtistID

    @staticmethod
    def _desired(db, mirror: Mirror, playlist, found) -> list[str]:
        current = [str(s.ContentID) for s in _songs(db, playlist.ID)] if playlist else []
        managed_now = list(dict.fromkeys(str(found[t].ID) for t in mirror.track_ids))
        return mirror_order(current, mirror.managed, managed_now)

    @staticmethod
    def _needs_order(db, playlist, desired) -> bool:
        if playlist is None:
            return True
        songs = _songs(db, playlist.ID)
        return [str(s.ContentID) for s in songs] != desired or [s.TrackNo for s in songs] != list(
            range(1, len(songs) + 1)
        )

    @staticmethod
    def _analysis(db, content) -> str:
        if content.AnalysisDataPath and db.get_anlz_dir(content).exists():
            return "present"
        return "needs-analysis"

    def _keep_recovery_copy(self) -> None:
        if self.recovery is None:
            return
        target = self.recovery / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target.mkdir(parents=True)
        for name in ("master.db", "master.db-wal", "master.db-shm", "masterPlaylists6.xml"):
            if (self.directory / name).is_file():
                shutil.copy2(self.directory / name, target / name)
        copies = sorted(self.recovery.iterdir(), key=lambda p: p.stat().st_mtime)
        for old in copies[:-RECOVERY_COPIES]:
            shutil.rmtree(old, ignore_errors=True)
