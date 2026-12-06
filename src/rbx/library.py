"""The managed library: configuration, the state database, and content-addressed audio."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .problem import Problem

DEFAULT_ROOT = Path("~/Music/RekordboxManager")
DEFAULT_REKORDBOX_DB = Path("~/Library/Pioneer/rekordbox/master.db")

# The version 1 layout. Every database, new or old, reaches the current layout through
# MIGRATIONS, so there is exactly one definition of the current schema.
BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tracks (
 id TEXT PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
 title TEXT NOT NULL, artist TEXT NOT NULL DEFAULT '', duration REAL,
 rb_id TEXT, analysis TEXT NOT NULL DEFAULT 'unknown', created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
 id TEXT PRIMARY KEY, provider TEXT NOT NULL, provider_id TEXT NOT NULL,
 url TEXT NOT NULL, title TEXT NOT NULL, artist TEXT NOT NULL DEFAULT '', duration REAL,
 track_id TEXT REFERENCES tracks(id), acquisition_id TEXT, acquisition_url TEXT,
 downloader TEXT, settings TEXT, UNIQUE(provider, provider_id)
);
CREATE TABLE IF NOT EXISTS playlists (
 id TEXT PRIMARY KEY, provider TEXT NOT NULL, provider_id TEXT NOT NULL,
 url TEXT NOT NULL, name TEXT NOT NULL UNIQUE, rb_id TEXT,
 active INTEGER NOT NULL DEFAULT 1, last_scan TEXT, error TEXT,
 UNIQUE(provider, provider_id)
);
CREATE TABLE IF NOT EXISTS memberships (
 playlist_id TEXT NOT NULL REFERENCES playlists(id), source_id TEXT NOT NULL REFERENCES sources(id),
 position INTEGER NOT NULL, PRIMARY KEY(playlist_id, source_id)
);
CREATE TABLE IF NOT EXISTS issues (
 id TEXT PRIMARY KEY, source_id TEXT NOT NULL UNIQUE REFERENCES sources(id),
 code TEXT NOT NULL, message TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
 updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
 id INTEGER PRIMARY KEY, source_id TEXT NOT NULL, started TEXT NOT NULL,
 status TEXT NOT NULL, code TEXT, acquisition_url TEXT
);
"""

MATCH_REQUIRED = "Choose its Rekordbox match with rbx reconcile --match, or retry to acquire it."


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_file(source: Path, destination: Path) -> str:
    """Copy through a temporary name in one pass and return the SHA-256 of what was written."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name("." + destination.name + ".partial")
    sha = hashlib.sha256()
    with source.open("rb") as reader, temporary.open("wb") as writer:
        while chunk := reader.read(1 << 20):
            sha.update(chunk)
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    os.replace(temporary, destination)
    with contextlib.suppress(OSError):
        os.utime(destination, (source.stat().st_atime, source.stat().st_mtime))
    return sha.hexdigest()


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".rbx-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def stored_path(root: Path, path: Path) -> str:
    """Managed files are stored relative to the library; files registered in place stay absolute."""
    path = Path(os.path.abspath(path))
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def _to_v2(db: sqlite3.Connection, root: Path) -> None:
    settings = {key: json.loads(value) for key, value in db.execute("SELECT key,value FROM settings")}
    for key, original in settings.items():
        if key.startswith("adopt_path:"):
            db.execute(
                "UPDATE tracks SET path=? WHERE id=?",
                (stored_path(root, Path(original)), key.removeprefix("adopt_path:")),
            )
    db.execute(
        "UPDATE sources SET title='' WHERE title=provider_id OR title=provider||':'||provider_id"
    )
    db.execute(
        """UPDATE tracks SET title='' WHERE EXISTS (SELECT 1 FROM sources s WHERE s.track_id=tracks.id
        AND (tracks.title=s.provider_id OR tracks.title=s.provider||':'||s.provider_id))"""
    )
    db.execute(
        "DELETE FROM memberships WHERE playlist_id IN (SELECT id FROM playlists WHERE active=0)"
    )
    db.execute("DELETE FROM playlists WHERE active=0")
    db.execute("ALTER TABLE playlists DROP COLUMN active")
    db.execute("ALTER TABLE playlists ADD COLUMN managed TEXT")
    db.execute("ALTER TABLE issues ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    db.execute(
        """UPDATE issues SET attempts=(SELECT COUNT(*) FROM attempts a
        WHERE a.source_id=issues.source_id AND a.status='failed')"""
    )
    for playlist_id, rb_id, provider in db.execute("SELECT id,rb_id,provider FROM playlists").fetchall():
        reconciliation = settings.get("reconciliation:" + playlist_id) or {}
        managed = settings.get("managed:" + playlist_id)
        if provider == "local" and managed is None:
            managed = []
        elif reconciliation.get("state") == "required" or (managed is None and rb_id):
            managed = None
        elif managed is None:
            managed = []
        db.execute(
            "UPDATE playlists SET managed=? WHERE id=?",
            (None if managed is None else json.dumps(managed), playlist_id),
        )
        for source_id in reconciliation.get("pending_sources", []):
            _upsert_issue(db, source_id, "match-required", MATCH_REQUIRED)
    db.execute("DROP TABLE attempts")
    db.execute("DELETE FROM settings WHERE key!='last_backup'")


MIGRATIONS = {1: _to_v2}
SCHEMA_VERSION = max(MIGRATIONS) + 1


def _upsert_issue(db, source_id, code, message, *, attempts=0):
    db.execute(
        """INSERT INTO issues (id,source_id,code,message,status,updated,attempts)
        VALUES (?,?,?,?,'open',?,?) ON CONFLICT(source_id) DO UPDATE SET code=excluded.code,
        message=excluded.message,status='open',updated=excluded.updated,
        attempts=issues.attempts+excluded.attempts""",
        (source_id, source_id, code, message, now(), attempts),
    )


class Library:
    def __init__(self, root: Path, db: sqlite3.Connection, config: dict):
        self.root, self.db, self.config = root, db, config

    @classmethod
    @contextlib.contextmanager
    def open(cls, root: Path, *, create: bool = False):
        root = Path(root).expanduser().resolve()
        config_path = root / "config.json"
        if not config_path.exists() and not create:
            raise Problem(
                "not-configured", f"No library configured at {root}.", action="Run rbx setup."
            )
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("busy", "Another rbx operation is using this library.") from None
            config = (
                json.loads(config_path.read_text())
                if config_path.exists()
                else {
                    "version": 1,
                    "rekordbox_db": str(DEFAULT_REKORDBOX_DB.expanduser()),
                    "backup_destination": None,
                    "tools": {},
                }
            )
            if config.get("version") != 1:
                raise Problem("unsupported-version", "Unsupported library configuration version.")
            library = cls(root, cls._connect(root), config)
            if not config_path.exists():
                library.save_config()
            try:
                yield library
            finally:
                library.db.close()

    @staticmethod
    def _connect(root: Path) -> sqlite3.Connection:
        db = sqlite3.connect(root / "library.sqlite")
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise Problem(
                "unsupported-version", "This library was written by a newer rbx; upgrade rbx."
            )
        with db:
            if version == 0:
                db.executescript(BASE_SCHEMA)
                version = 1
            while version < SCHEMA_VERSION:
                MIGRATIONS[version](db, root)
                version += 1
                db.execute(f"PRAGMA user_version={version}")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @property
    def rekordbox_db(self) -> Path:
        return Path(self.config["rekordbox_db"]).expanduser().resolve()

    def save_config(self) -> None:
        atomic_json(self.root / "config.json", self.config)

    def rows(self, sql, args=()) -> list[dict]:
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql, args=()) -> dict | None:
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def setting(self, key, default=None):
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set_setting(self, key, value) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def track(self, track_id) -> dict | None:
        return self.one("SELECT * FROM tracks WHERE id=?", (track_id,))

    def track_file(self, track: dict) -> Path:
        return self.root / track["path"]

    def has_audio(self, track: dict | None) -> bool:
        return bool(track) and self.track_file(track).is_file()

    def store(self, path: Path, *, sha256, title, artist, duration) -> dict:
        """Copy audio into content-addressed managed storage, once per distinct file."""
        existing = self.one("SELECT * FROM tracks WHERE sha256=?", (sha256,))
        if self.has_audio(existing):
            return existing
        relative = Path("audio") / sha256[:2] / (sha256 + Path(path).suffix.lower())
        if copy_file(Path(path), self.root / relative) != sha256:
            (self.root / relative).unlink()
            raise Problem("file-changed", f"{Path(path).name} changed while importing; retry.")
        return self._save_track(existing, relative, sha256, title, artist, duration, None)

    def register(self, path: Path, *, sha256, title, artist, duration, rb_id) -> dict:
        """Record audio Rekordbox already plays, where it is, without copying it."""
        existing = self.one("SELECT * FROM tracks WHERE sha256=?", (sha256,))
        return self._save_track(existing, path, sha256, title, artist, duration, rb_id)

    def _save_track(self, existing, path, sha256, title, artist, duration, rb_id) -> dict:
        location = stored_path(self.root, self.root / path)
        with self.db:
            if existing:
                self.db.execute(
                    "UPDATE tracks SET path=?, rb_id=COALESCE(?, rb_id) WHERE id=?",
                    (location, rb_id, existing["id"]),
                )
                return self.track(existing["id"])
            track_id = str(uuid.uuid4())
            self.db.execute(
                "INSERT INTO tracks (id,sha256,path,title,artist,duration,rb_id,created) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (track_id, sha256, location, title, artist, duration, rb_id, now()),
            )
        return self.track(track_id)

    def playlists(self, selector=None) -> list[dict]:
        rows = self.rows("SELECT * FROM playlists ORDER BY name")
        for row in rows:
            row["managed"] = None if row["managed"] is None else json.loads(row["managed"])
        if selector:
            rows = [p for p in rows if selector in (p["id"], p["name"])]
            if not rows:
                raise Problem("not-found", f"No followed playlist named {selector}.")
        return rows

    def members(self, playlist_id) -> list[dict]:
        """Source entries of a playlist in order, with their linked track and issue."""
        return self.rows(
            """SELECT s.*, t.sha256, t.path, t.rb_id, t.analysis,
            i.code AS issue_code, i.status AS issue_status, i.attempts, i.updated AS issue_updated
            FROM memberships m JOIN sources s ON s.id=m.source_id
            LEFT JOIN tracks t ON t.id=s.track_id LEFT JOIN issues i ON i.source_id=s.id
            WHERE m.playlist_id=? ORDER BY m.position""",
            (playlist_id,),
        )

    def record_issue(self, source_id, problem: Problem) -> None:
        with self.db:
            _upsert_issue(self.db, source_id, problem.code, problem.message, attempts=1)

    def require_match(self, source_id) -> None:
        with self.db:
            _upsert_issue(self.db, source_id, "match-required", MATCH_REQUIRED)

    def close_issue(self, source_id, status="resolved") -> None:
        self.db.execute(
            "UPDATE issues SET status=?, updated=?, attempts=0 WHERE source_id=?",
            (status, now(), source_id),
        )
