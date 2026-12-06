"""The library workflows: follow, sync, reconcile, adopt, import, and issue resolution."""

from __future__ import annotations

import importlib.metadata
import json
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from . import matching
from .audio import AUDIO_SUFFIXES, inspect, tool
from .library import Library, digest, now
from .problem import Problem
from .providers import OnlinePlaylist, Providers, provider_for
from .rekordbox import Content, Mirror, Rekordbox, TrackFile

TRANSIENT = {"timeout", "network-failed"}
MAX_ATTEMPTS = 3


class Service:
    def __init__(self, library: Library, *, providers=None, rekordbox=None, progress=None):
        self.library = library
        self.providers = providers or Providers(library.config)
        self.rekordbox = rekordbox or Rekordbox(library.rekordbox_db, library.root / "recovery")
        self.progress = progress or (lambda message: None)

    # Following

    def follow(self, url, name=None, rb_id=None, preview=False) -> dict:
        lib = self.library
        online = self.providers.playlist(url)
        existing = None
        if rb_id:
            existing = self.rekordbox.read().playlists.get(rb_id)
            if existing is None:
                raise Problem("not-found", f"Rekordbox has no playlist with ID {rb_id}.")
            if lib.one("SELECT id FROM playlists WHERE rb_id=? AND id!=?", (rb_id, online.id)):
                raise Problem("mapping-conflict", "That Rekordbox playlist already follows another source.")
        review = bool(existing and existing.content_ids)
        if not preview:
            self._save(online, name=name, rb_id=rb_id)
            saved = lib.playlists(online.id)[0]
            name, review = saved["name"], review and saved["managed"] is None
        name = name or online.name
        return {
            "playlist": name,
            "id": online.id,
            "entries": len(online.entries),
            "preview": preview,
            "rekordbox_playlist": (
                {"id": rb_id, "existing_entries": len(existing.content_ids)} if existing else None
            ),
            "status": "reconciliation-required" if review else "followed",
            "ownership": "Confirmed online entries follow the online playlist; "
            "every other Rekordbox entry in it is kept.",
            "next": f'rbx reconcile "{name}"' if review else "rbx sync",
            "duplicate_occurrences_collapsed": online.duplicates,
        }

    def unfollow(self, selector) -> dict:
        playlist = self.library.playlists(selector)[0]
        with self.library.db:
            self.library.db.execute("DELETE FROM memberships WHERE playlist_id=?", (playlist["id"],))
            self.library.db.execute("DELETE FROM playlists WHERE id=?", (playlist["id"],))
        return {
            "id": playlist["id"],
            "status": "unfollowed",
            "retained": "audio, preparation, the Rekordbox playlist, and confirmed matches",
        }

    def _save(self, online: OnlinePlaylist, *, name=None, rb_id=None) -> None:
        lib = self.library
        existing = lib.one("SELECT name FROM playlists WHERE id=?", (online.id,))
        name = name or (existing["name"] if existing else online.name)
        if lib.one("SELECT id FROM playlists WHERE name=? AND id!=?", (name, online.id)):
            raise Problem(
                "name-conflict",
                f"A different followed playlist is already called {name}.",
                action="Choose another --name.",
            )
        with lib.db:
            lib.db.execute(
                """INSERT INTO playlists (id,provider,provider_id,url,name,rb_id,managed,last_scan)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                last_scan=excluded.last_scan, error=NULL,
                managed=CASE WHEN excluded.rb_id IS NOT NULL AND excluded.rb_id IS NOT playlists.rb_id
                    THEN NULL ELSE playlists.managed END,
                rb_id=COALESCE(excluded.rb_id, playlists.rb_id)""",
                (
                    online.id,
                    online.provider,
                    online.provider_id,
                    online.url,
                    name,
                    rb_id,
                    None if rb_id else "[]",
                    now(),
                ),
            )
            # A listing without a title is metadata-poor: keep what an earlier lookup found.
            lib.db.executemany(
                """INSERT INTO sources (id,provider,provider_id,url,title,artist,duration)
                VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                title=CASE WHEN excluded.title='' THEN sources.title ELSE excluded.title END,
                artist=CASE WHEN excluded.title='' THEN sources.artist ELSE excluded.artist END,
                url=CASE WHEN excluded.title='' THEN sources.url ELSE excluded.url END,
                duration=COALESCE(excluded.duration, sources.duration)""",
                [
                    (e.id, e.provider, e.provider_id, e.url, e.title, e.artist, e.duration)
                    for e in online.entries
                ],
            )
            lib.db.execute("DELETE FROM memberships WHERE playlist_id=?", (online.id,))
            lib.db.executemany(
                "INSERT INTO memberships VALUES (?,?,?)",
                [(online.id, e.id, n) for n, e in enumerate(online.entries, 1)],
            )

    def _refresh(self, playlist, *, save=True) -> dict:
        online = self.providers.playlist(playlist["url"])
        if online.id != playlist["id"]:
            raise Problem("source-changed", "The playlist URL now resolves to a different playlist.")
        before = [r["source_id"] for r in self.library.rows(
            "SELECT source_id FROM memberships WHERE playlist_id=? ORDER BY position",
            (playlist["id"],),
        )]
        after = [e.id for e in online.entries]
        if save:
            self._save(online)
        return {
            "id": playlist["id"],
            "name": playlist["name"],
            "added": [s for s in after if s not in before],
            "removed": [s for s in before if s not in after],
            "reordered": [s for s in before if s in after] != [s for s in after if s in before],
            "entries": len(after),
        }

    def _refresh_all(self, playlists, *, save) -> list[dict]:
        changes = []
        for playlist in playlists:
            if playlist["provider"] == "local":
                continue
            self.progress(f"Checking {playlist['name']}…")
            try:
                changes.append(self._refresh(playlist, save=save))
            except Problem as exc:
                changes.append({"id": playlist["id"], "name": playlist["name"], "error": exc.as_dict()})
                if save:
                    with self.library.db:
                        self.library.db.execute(
                            "UPDATE playlists SET error=? WHERE id=?",
                            (json.dumps(exc.as_dict()), playlist["id"]),
                        )
        return changes

    # Syncing

    def sync(self, selector=None, *, preview=False, offline=False, refresh=True) -> dict:
        lib = self.library
        changes = (
            self._refresh_all(lib.playlists(selector), save=not preview)
            if refresh and not offline
            else []
        )
        if preview:
            return {"preview": True, "changes": changes, "status": self.status(selector)}
        errors, tracks, mirrors, collection = [], {}, [], None
        for playlist in lib.playlists(selector):
            if playlist["error"]:
                continue
            managed = playlist["managed"]
            if managed is None and playlist["rb_id"]:
                collection = collection or self.rekordbox.read()
                existing = collection.playlists.get(playlist["rb_id"])
                if existing and existing.content_ids:
                    errors.append(
                        {
                            "code": "reconciliation-required",
                            "message": f'Review "{playlist["name"]}" before rbx changes its '
                            "existing Rekordbox playlist.",
                            "action": f'rbx reconcile "{playlist["name"]}"',
                        }
                    )
                    continue
            wanted = []
            for source in lib.members(playlist["id"]):
                if source["issue_status"] == "ignored" or (
                    source["issue_code"] == "match-required" and source["issue_status"] == "open"
                ):
                    continue
                track = lib.track(source["track_id"]) if source["track_id"] else None
                if not lib.has_audio(track) and not offline and self._should_attempt(source):
                    self.progress(f"Preparing {source['title'] or source['id']}…")
                    try:
                        track = self._acquire(source)
                    except Problem as exc:
                        errors.append({"source_id": source["id"], **exc.as_dict()})
                # Membership follows identity: a track Rekordbox already knows stays in the
                # playlist even while its file is unavailable here.
                if track and (track["rb_id"] or lib.has_audio(track)):
                    tracks[track["id"]] = track
                    if track["id"] not in wanted:
                        wanted.append(track["id"])
            mirrors.append(Mirror(playlist["id"], playlist["name"], playlist["rb_id"], managed or [], wanted))
        for track in lib.rows("SELECT * FROM tracks WHERE rb_id IS NULL"):
            if lib.has_audio(track):
                tracks.setdefault(track["id"], track)
        written = None
        if mirrors or tracks:
            try:
                written = self.rekordbox.write([self._track_file(t) for t in tracks.values()], mirrors)
            except Problem as exc:
                errors.append(exc.as_dict())
            else:
                for name in written.unverified:
                    errors.append({
                        "code": "rekordbox-unverified",
                        "message": f'Playlist "{name}" does not read back as written.',
                        "action": "Check it in Rekordbox; the pre-change master.db is in recovery/.",
                    })
                with lib.db:
                    for track_id, (rb_id, analysis) in written.tracks.items():
                        lib.db.execute(
                            "UPDATE tracks SET rb_id=?, analysis=? WHERE id=?",
                            (rb_id, analysis, track_id),
                        )
                    for playlist_id, (rb_id, managed) in written.playlists.items():
                        lib.db.execute(
                            "UPDATE playlists SET rb_id=?, managed=? WHERE id=?",
                            (rb_id, json.dumps(managed), playlist_id),
                        )
        return {
            "changes": changes,
            "errors": errors,
            "rekordbox_updated": bool(written and written.changed),
            "status": self.status(selector),
        }

    def _track_file(self, track) -> TrackFile:
        return TrackFile(
            track["id"],
            str(self.library.track_file(track)),
            track["title"],
            track["artist"],
            track["duration"],
            track["rb_id"],
        )

    @staticmethod
    def _should_attempt(source) -> bool:
        status = source["issue_status"]
        if status in (None, "retry", "resolved"):
            return True
        if status == "ignored" or source["issue_code"] not in TRANSIENT:
            return False
        if source["attempts"] >= MAX_ATTEMPTS:
            return False
        waited = datetime.now(timezone.utc) - datetime.fromisoformat(source["issue_updated"])
        return waited.total_seconds() >= 60 * source["attempts"]

    def _acquire(self, source) -> dict:
        """The source's library track, downloading its audio only when no copy exists."""
        lib = self.library
        linked = lib.track(source["track_id"]) if source["track_id"] else None
        if lib.has_audio(linked):
            return linked
        try:
            acquisition = self.providers.resolve(source)
            with lib.db:
                lib.db.execute(
                    """UPDATE sources SET acquisition_id=?, acquisition_url=?, downloader=?, settings=?,
                    title=CASE WHEN title='' THEN ? ELSE title END,
                    artist=CASE WHEN title='' THEN ? ELSE artist END WHERE id=?""",
                    (
                        acquisition.id,
                        acquisition.url,
                        acquisition.downloader,
                        json.dumps(acquisition.settings),
                        acquisition.title,
                        acquisition.artist,
                        source["id"],
                    ),
                )
            track = lib.one(
                """SELECT t.* FROM tracks t JOIN sources s ON s.track_id=t.id
                WHERE s.acquisition_id=? LIMIT 1""",
                (acquisition.id,),
            )
            if not lib.has_audio(track):
                with tempfile.TemporaryDirectory(prefix="rbx-download-") as temporary:
                    path = self.providers.download(acquisition, Path(temporary))
                    audio = inspect(lib.config, path, source["duration"] or acquisition.duration)
                    if linked and audio.sha256 != linked["sha256"]:
                        raise Problem(
                            "source-changed",
                            "Reacquired audio differs from the prepared file.",
                            action="Restore the original audio from a backup.",
                        )
                    track = lib.store(
                        path,
                        sha256=audio.sha256,
                        title=acquisition.title or source["title"] or audio.title,
                        artist=acquisition.artist or source["artist"] or audio.artist,
                        duration=audio.duration,
                    )
            with lib.db:
                lib.db.execute("UPDATE sources SET track_id=? WHERE id=?", (track["id"], source["id"]))
                lib.close_issue(source["id"])
            return track
        except Problem as exc:
            lib.record_issue(source["id"], exc)
            raise

    # Connecting existing Rekordbox playlists

    def reconcile(
        self, selector, *, apply=False, accept_suggestions=False, matches=None, offline=False
    ) -> dict:
        lib = self.library
        playlist = lib.playlists(selector)[0]
        if not playlist["rb_id"]:
            raise Problem(
                "reconciliation-not-needed",
                "This playlist is not connected to an existing Rekordbox playlist.",
                action="Run rbx sync to create its Rekordbox playlist.",
            )
        if not offline and playlist["provider"] != "local":
            self._refresh(playlist)
        collection = self.rekordbox.read()
        existing = collection.playlists.get(playlist["rb_id"])
        if existing is None:
            raise Problem("not-found", "The connected Rekordbox playlist no longer exists.")
        enriched = 0 if offline else self._enrich(playlist["id"])
        sources = lib.members(playlist["id"])
        plan = matching.plan(
            sources,
            list(existing.content_ids),
            collection.contents,
            self._hashes(sources, existing.content_ids, collection.contents),
        )
        review = {
            "playlist": playlist["name"],
            "playlist_id": playlist["id"],
            "rekordbox_playlist_id": playlist["rb_id"],
            "status": "reconciliation-required",
            **asdict(plan),
            "metadata_enriched": enriched,
            "preview": not apply,
        }
        if not apply:
            return review
        accepted = {m["source_id"]: m for m in plan.exact}
        if accept_suggestions:
            accepted.update({m["source_id"]: m for m in plan.suggested})
        by_id = {source["id"]: source for source in sources}
        for source_id, content_id in (matches or {}).items():
            if source_id not in by_id or content_id not in existing.content_ids:
                raise Problem(
                    "invalid-match",
                    f"{source_id} is not in this playlist, or {content_id} is not in its "
                    "Rekordbox playlist.",
                )
            accepted[source_id] = matching.match(
                by_id[source_id], collection.contents[content_id], "explicit"
            )
        for source_id, chosen in accepted.items():
            track = self._adopt(collection.contents[chosen["rb_content_id"]])
            with lib.db:
                lib.db.execute("UPDATE sources SET track_id=? WHERE id=?", (track["id"], source_id))
                lib.close_issue(source_id)
        undecided = [
            item["source_id"]
            for item in plan.suggested + plan.ambiguous
            if item["source_id"] not in accepted
        ]
        for source_id in undecided:
            lib.require_match(source_id)
        managed = (playlist["managed"] or []) + [m["rb_content_id"] for m in accepted.values()]
        with lib.db:
            lib.db.execute(
                "UPDATE playlists SET managed=? WHERE id=?",
                (json.dumps(list(dict.fromkeys(managed))), playlist["id"]),
            )
        outcome = self.sync(playlist["id"], refresh=False)
        return {
            **review,
            "status": "reconciled",
            "preview": False,
            "accepted": list(accepted.values()),
            "pending_sources": undecided,
            "sync": outcome,
        }

    def _enrich(self, playlist_id) -> int:
        """Look up entries whose playlist listing had no title, so they can be matched by name."""
        lib, enriched = self.library, 0
        for source in lib.members(playlist_id):
            if source["title"]:
                continue
            try:
                found = self.providers.metadata(source)
            except Problem:
                continue
            if not found["title"]:
                continue
            with lib.db:
                lib.db.execute(
                    "UPDATE sources SET title=?, artist=?, duration=COALESCE(?, duration), url=? "
                    "WHERE id=?",
                    (found["title"], found["artist"], found["duration"], found["url"], source["id"]),
                )
                lib.db.execute(
                    "UPDATE tracks SET title=?, artist=? WHERE id=? AND title=''",
                    (found["title"], found["artist"], source["track_id"]),
                )
            enriched += 1
        return enriched

    @staticmethod
    def _hashes(sources, content_ids, contents) -> dict[str, str]:
        """File hashes of the Rekordbox playlist, computed only if some entry can use them."""
        if not any(s["sha256"] and s["rb_id"] not in content_ids for s in sources):
            return {}
        return {
            content_id: digest(Path(contents[content_id].path))
            for content_id in content_ids
            if content_id in contents
            and contents[content_id].local
            and Path(contents[content_id].path).is_file()
        }

    def _adopt(self, content: Content) -> dict:
        """The library track for a Rekordbox entry, registering its audio in place."""
        lib = self.library
        track = lib.one("SELECT * FROM tracks WHERE rb_id=?", (content.id,))
        if track:
            return track
        path = Path(content.path)
        if not content.local or not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
            raise Problem(
                "missing-local-audio",
                f'Rekordbox entry "{content.title or content.id}" has no usable local audio.',
            )
        return lib.register(
            path,
            sha256=digest(path),
            title=content.title,
            artist=content.artist,
            duration=content.duration,
            rb_id=content.id,
        )

    def adopt(self, preview=False) -> dict:
        """Register every local Rekordbox track in place, keeping its preparation untouched."""
        lib = self.library
        collection = self.rekordbox.read()
        known = {t["rb_id"]: t for t in lib.rows("SELECT * FROM tracks WHERE rb_id IS NOT NULL")}
        reports, seen = [], {}
        for content in collection.contents.values():
            path = Path(content.path)
            report = {"rb_id": content.id, "title": content.title, "artist": content.artist}
            if not content.local or not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
                reports.append({**report, "status": "skipped", "reason": "not-local-audio"})
                continue
            track = known.get(content.id)
            if track and lib.track_file(track) == path:
                reports.append({**report, "status": "in-library"})
                continue
            sha = digest(path)
            same = lib.one("SELECT id, rb_id FROM tracks WHERE sha256=?", (sha,))
            if sha in seen:
                reason = {"reason": "duplicate-existing-content", "other_rb_id": seen[sha]}
            elif track and (not same or same["id"] != track["id"]):
                reason = {"reason": "audio-changed"}
            elif same and same["rb_id"] and same["rb_id"] != content.id:
                reason = {"reason": "conflicting-existing-content", "other_rb_id": same["rb_id"]}
            else:
                reason = None
            seen.setdefault(sha, content.id)
            if reason:
                reports.append({**report, "status": "review", **reason})
                continue
            if not preview:
                lib.register(
                    path,
                    sha256=sha,
                    title=content.title,
                    artist=content.artist,
                    duration=content.duration,
                    rb_id=content.id,
                )
            status = "relocated" if track else "adopted"
            reports.append({**report, "status": "would-" + status if preview else status})
        return {
            "tracks": reports,
            "preview": preview,
            "note": "Audio stays where Rekordbox has it; cues and analysis are untouched.",
        }

    # Local files and issues

    def import_file(self, path: Path, playlist=None) -> dict:
        lib = self.library
        target = lib.one("SELECT * FROM playlists WHERE name=?", (playlist,)) if playlist else None
        if target and target["provider"] != "local":
            raise Problem(
                "online-owned",
                "That playlist follows an online source; use rbx issues resolve --file instead.",
            )
        audio = inspect(lib.config, path)
        track = lib.store(
            path,
            sha256=audio.sha256,
            title=audio.title or path.stem,
            artist=audio.artist,
            duration=audio.duration,
        )
        source_id = "local:" + track["sha256"]
        with lib.db:
            lib.db.execute(
                "INSERT OR IGNORE INTO sources (id,provider,provider_id,url,title,artist,duration,"
                "track_id) VALUES (?,?,?,?,?,?,?,?)",
                (
                    source_id,
                    "local",
                    track["sha256"],
                    path.as_uri(),
                    track["title"],
                    track["artist"],
                    track["duration"],
                    track["id"],
                ),
            )
            if playlist:
                playlist_id = target["id"] if target else f"local:{uuid.uuid4()}"
                if not target:
                    lib.db.execute(
                        "INSERT INTO playlists (id,provider,provider_id,url,name,managed) "
                        "VALUES (?,'local',?,'',?,'[]')",
                        (playlist_id, playlist_id, playlist),
                    )
                lib.db.execute(
                    "INSERT OR IGNORE INTO memberships VALUES (?,?,"
                    "(SELECT COALESCE(MAX(position),0)+1 FROM memberships WHERE playlist_id=?))",
                    (playlist_id, source_id, playlist_id),
                )
        return track

    def issues(self, include_closed=False) -> list[dict]:
        issues = self.library.rows(
            "SELECT i.*, s.title, s.url, s.provider_id FROM issues i JOIN sources s ON s.id=i.source_id "
            + ("" if include_closed else "WHERE i.status='open' ")
            + "ORDER BY i.updated"
        )
        for issue in issues:
            issue["playlists"] = [
                row["name"]
                for row in self.library.rows(
                    "SELECT p.name FROM playlists p JOIN memberships m ON m.playlist_id=p.id "
                    "WHERE m.source_id=? ORDER BY p.name",
                    (issue["source_id"],),
                )
            ]
        return issues

    def resolve_issue(self, issue_id, *, action, file=None, track_id=None, url=None) -> dict:
        lib = self.library
        issue = lib.one("SELECT * FROM issues WHERE id=?", (issue_id,))
        if not issue:
            raise Problem("not-found", "No issue with that ID.")
        status = {"resolve": "resolved", "retry": "retry", "ignore": "ignored"}[action]
        if action == "resolve":
            source = lib.one("SELECT * FROM sources WHERE id=?", (issue["source_id"],))
            if source["track_id"]:
                raise Problem(
                    "prepared-track",
                    "This entry already has a library track; restore its audio from a backup.",
                )
            if url:
                if provider_for(url) == "spotify":
                    raise Problem("invalid-source", "Choose a SoundCloud or YouTube recording.")
                lib.db.execute(
                    "UPDATE sources SET acquisition_id=NULL, acquisition_url=? WHERE id=?",
                    (url, source["id"]),
                )
                status = "retry"
            else:
                if file:
                    audio = inspect(lib.config, file)
                    track = lib.store(
                        file,
                        sha256=audio.sha256,
                        title=source["title"] or audio.title or file.stem,
                        artist=source["artist"] or audio.artist,
                        duration=audio.duration,
                    )
                else:
                    track = lib.track(track_id)
                if not track:
                    raise Problem("not-found", "No library track with that ID.")
                lib.db.execute("UPDATE sources SET track_id=? WHERE id=?", (track["id"], source["id"]))
        with lib.db:
            lib.db.execute(
                "UPDATE issues SET status=?, updated=? WHERE id=?", (status, now(), issue_id)
            )
        return {"id": issue_id, "status": status, "next": "Run rbx sync to apply."}

    # Reporting and maintenance

    def status(self, selector=None) -> dict:
        lib = self.library
        playlists = []
        for playlist in lib.playlists(selector):
            rows = lib.members(playlist["id"])
            present = [r for r in rows if r["path"] and (lib.root / r["path"]).is_file()]
            wanted = list(dict.fromkeys(r["rb_id"] for r in rows if r["rb_id"] or r in present))
            playlists.append(
                {
                    "id": playlist["id"],
                    "name": playlist["name"],
                    "entries": len(rows),
                    "downloaded": len(present),
                    "imported": sum(bool(r["rb_id"]) for r in rows),
                    "reconciliation_required": playlist["managed"] is None,
                    "membership_pending": playlist["rb_id"] is None or wanted != playlist["managed"],
                    "needs_analysis": sum(r["analysis"] == "needs-analysis" for r in rows),
                    "unresolved": sum(r["issue_status"] == "open" for r in rows),
                    "ignored": sum(r["issue_status"] == "ignored" for r in rows),
                    "missing_audio": len(rows) - len(present),
                    "last_scan": playlist["last_scan"],
                    "error": json.loads(playlist["error"]) if playlist["error"] else None,
                }
            )
        return {
            "playlists": playlists,
            "tracks": lib.one("SELECT COUNT(*) AS n FROM tracks")["n"],
            "last_backup": lib.setting("last_backup"),
            "readiness_note": "Import and analysis are as last seen; open Rekordbox to analyze new tracks.",
        }

    def prune(self, apply=False) -> dict:
        """Managed audio files neither a track nor Rekordbox uses, such as copies made before
        adoption worked in place."""
        lib = self.library
        tracks = {t["sha256"]: t for t in lib.rows("SELECT * FROM tracks")}
        used = {lib.track_file(t).resolve() for t in tracks.values()} | {
            Path(c.path).resolve() for c in self.rekordbox.read().contents.values() if c.local
        }
        unused, kept = [], []
        for path in sorted((lib.root / "audio").rglob("*")):
            if not path.is_file() or path.resolve() in used:
                continue
            owner = tracks.get(path.stem)
            (kept if owner and not lib.has_audio(owner) else unused).append(path)
        if apply:
            for path in unused:
                path.unlink()
        return {
            "files": [str(p) for p in unused],
            "bytes": sum(p.stat().st_size for p in unused) if not apply else None,
            "kept_only_copies": [str(p) for p in kept],
            "deleted": apply,
        }

    def doctor(self) -> list[dict]:
        checks = []
        for name in ("ffmpeg", "ffprobe"):
            try:
                checks.append({"tool": name, "ok": True, "path": tool(self.library.config, name)})
            except Problem as exc:
                checks.append({"tool": name, "ok": False, **exc.as_dict()})
        for package in ("yt-dlp", "spotdl", "pyrekordbox"):
            checks.append(
                {"tool": package, "ok": True, "version": importlib.metadata.version(package)}
            )
        try:
            checks.append({"tool": "rekordbox", "ok": True, **self.rekordbox.check()})
        except Problem as exc:
            checks.append({"tool": "rekordbox", "ok": False, **exc.as_dict()})
        return checks
