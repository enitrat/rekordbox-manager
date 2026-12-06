"""Library snapshots: a verified copy of the library, every audio file, and the Rekordbox folder.

Layout (manifest version 1, unchanged since the first release):

    manifest.json           files {relative path: sha256}, audio_paths {original path: relative}
    library.sqlite          the library database, migrated on restore
    config.json
    library/...             managed audio, at its path inside the library
    external/<sha256>.ext   audio outside the library: registered in place or Rekordbox-only
    rekordbox/...           the whole Rekordbox database folder
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from pathlib import Path

from .library import (
    DEFAULT_REKORDBOX_DB,
    DEFAULT_ROOT,
    Library,
    atomic_json,
    copy_file,
    digest,
    now,
    stored_path,
)
from .problem import Problem
from .rekordbox import Rekordbox

MANIFEST_VERSION = 1
REQUIRED = {"library.sqlite", "config.json", "rekordbox/master.db"}


def _inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if Path(relative).is_absolute() or not path.is_relative_to(root.resolve()):
        raise Problem("invalid-path", "A stored path escapes its library or snapshot.")
    return path


def verify(snapshot: Path) -> dict:
    manifest_path = snapshot / "manifest.json"
    if not manifest_path.is_file():
        raise Problem("incomplete-snapshot", f"{snapshot.name} has no manifest; it never completed.")
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("version") != MANIFEST_VERSION or not isinstance(manifest.get("files"), dict):
        raise Problem("unsupported-version", "Unsupported snapshot format.")
    missing, changed = [], []
    for relative, expected in manifest["files"].items():
        path = _inside(snapshot, relative)
        if not path.is_file():
            missing.append(relative)
        elif digest(path) != expected:
            changed.append(relative)
    if changed:
        raise Problem(
            "snapshot-corrupt",
            f"{len(changed)} snapshot files do not match their recorded hashes.",
            details={"changed": changed, "missing": missing},
        )
    if missing:
        raise Problem(
            "snapshot-incomplete",
            f"{len(missing)} of {len(manifest['files'])} snapshot files are not here yet.",
            action="If the snapshot is in iCloud Drive or Google Drive, wait for it to finish "
            "syncing, then rerun.",
            details={"missing": missing},
        )
    if not REQUIRED.issubset(manifest["files"]):
        raise Problem("incomplete-snapshot", "Snapshot lacks required library files.")
    return manifest


def backup(library: Library, rekordbox: Rekordbox, destination=None) -> dict:
    destination = destination or library.config.get("backup_destination")
    if not destination:
        raise Problem(
            "destination-required",
            "No backup destination configured.",
            action="Run rbx backup --destination /path/to/cloud-folder.",
        )
    destination = Path(destination).expanduser().resolve()
    if destination.is_relative_to(library.root) or destination.is_relative_to(rekordbox.directory):
        raise Problem(
            "invalid-path", "Back up outside the library and the Rekordbox folder."
        )
    rekordbox.require_closed()
    collection = rekordbox.read()
    snapshot_id = now().replace(":", "-") + "-" + uuid.uuid4().hex[:8]
    staging = destination / (".pending-" + snapshot_id)
    staging.mkdir(parents=True)
    try:
        files, audio_paths, streaming = {}, {}, []

        def add(source: Path, relative: str, expected=None):
            if relative not in files:
                sha = copy_file(source, _inside(staging, relative))
                if expected and sha != expected:
                    raise Problem(
                        "audio-changed",
                        f"{source} changed since rbx recorded it.",
                        action="Run rbx adopt to review it, then back up again.",
                    )
                files[relative] = sha

        output = sqlite3.connect(staging / "library.sqlite")
        library.db.commit()
        library.db.backup(output)
        output.close()
        files["library.sqlite"] = digest(staging / "library.sqlite")
        atomic_json(staging / "config.json", {**library.config, "tools": {}})
        files["config.json"] = digest(staging / "config.json")
        for track in library.rows("SELECT * FROM tracks"):
            source = library.track_file(track)
            if not source.is_file():
                raise Problem(
                    "missing-audio",
                    f'Audio for "{track["title"]}" is missing at {source}.',
                    action="Put the file back or relocate it in Rekordbox, then back up again.",
                )
            relative = (
                "external/" + track["sha256"] + source.suffix.lower()
                if Path(track["path"]).is_absolute()
                else "library/" + track["path"]
            )
            add(source, relative, track["sha256"])
            audio_paths[str(source)] = relative
        for content in collection.contents.values():
            if not content.local:
                streaming.append(content.id)
                continue
            if content.path in audio_paths:
                continue
            source = Path(content.path)
            if not source.is_file():
                raise Problem(
                    "missing-audio",
                    f'Rekordbox track "{content.title or content.id}" is missing at {source}.',
                    action="Relocate it in Rekordbox, then back up again.",
                )
            sha = digest(source)
            relative = "external/" + sha + source.suffix.lower()
            add(source, relative, sha)
            audio_paths[content.path] = relative
        bundle = {}
        for source in sorted(rekordbox.directory.rglob("*")):
            if source.is_symlink():
                raise Problem("unsupported-symlink", f"The Rekordbox folder contains a link: {source}")
            if source.is_file():
                relative = "rekordbox/" + str(source.relative_to(rekordbox.directory))
                add(source, relative)
                bundle[source] = files[relative]
        rekordbox.require_closed()
        if any(not p.is_file() or digest(p) != sha for p, sha in bundle.items()):
            raise Problem(
                "rekordbox-changed", "Rekordbox files changed during backup; retry with it closed."
            )
        manifest = {
            "version": MANIFEST_VERSION,
            "id": snapshot_id,
            "created": now(),
            "files": files,
            "audio_paths": audio_paths,
            "streaming_only_ids": streaming,
            "source_library": str(library.root),
            "source_rekordbox": str(rekordbox.directory),
            "cloud_upload": "unverified",
        }
        atomic_json(staging / "manifest.json", manifest)
        verify(staging)
        snapshot = destination / snapshot_id
        staging.rename(snapshot)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    result = {
        "snapshot": str(snapshot),
        "created": manifest["created"],
        "files": len(files),
        "verified": True,
        "cloud_upload": "unverified",
        "streaming_only_ids": streaming,
    }
    library.config["backup_destination"] = str(destination)
    library.save_config()
    library.set_setting("last_backup", result)
    return result


def restore(
    snapshot: Path,
    *,
    library_dir: Path | None = None,
    rekordbox_dir: Path | None = None,
    replace_existing=False,
    preview=False,
    rekordbox=Rekordbox,
) -> dict:
    """Restore into an empty library folder and a Rekordbox folder, relocating every audio path."""
    snapshot = Path(snapshot).expanduser().resolve()
    target = Path(library_dir or DEFAULT_ROOT).expanduser().resolve()
    rb_target = Path(rekordbox_dir or DEFAULT_REKORDBOX_DB.parent).expanduser().resolve()
    manifest = verify(snapshot)
    for directory in (target, rb_target):
        if directory in (Path(directory.anchor), Path.home()):
            raise Problem("invalid-path", "Restore into a dedicated folder, not your home folder.")
        if snapshot.is_relative_to(directory) or directory.is_relative_to(snapshot):
            raise Problem("invalid-path", "Restore targets must be outside the snapshot.")
    if target == rb_target or target.is_relative_to(rb_target) or rb_target.is_relative_to(target):
        raise Problem("invalid-path", "The library and Rekordbox folders must be separate.")
    if target.exists() and any(target.iterdir()):
        raise Problem(
            "destination-diverged",
            f"{target} is not empty.",
            action="Restore with --to pointing at a new folder; rbx never overwrites a library.",
        )
    rb_exists = rb_target.exists() and any(rb_target.iterdir())
    if rb_exists and not (rb_target / "master.db").is_file():
        raise Problem(
            "invalid-path", f"{rb_target} is not a Rekordbox folder; rbx will not replace it."
        )
    if rb_exists and not replace_existing:
        raise Problem(
            "destination-diverged",
            f"{rb_target} already holds a Rekordbox library.",
            action="Add --replace-existing to keep it beside the restored one, or choose another "
            "--rekordbox-dir.",
        )
    if preview:
        return {
            "preview": True,
            "snapshot": str(snapshot),
            "library": str(target),
            "rekordbox": str(rb_target),
            "files": len(manifest["files"]),
            "will_retain_existing_rekordbox": rb_exists,
        }
    staging = rb_target.parent / (".rbx-restore-" + uuid.uuid4().hex)
    staged = rekordbox(staging / "master.db")
    staged.require_closed()
    created_target = not target.exists()
    try:
        for relative in manifest["files"]:
            if relative.startswith("rekordbox/"):
                destination = _inside(staging, relative.removeprefix("rekordbox/"))
            else:
                destination = _inside(target, relative.removeprefix("library/"))
            copy_file(_inside(snapshot, relative), destination)
        paths = {
            old: str(_inside(target, relative.removeprefix("library/")))
            for old, relative in manifest["audio_paths"].items()
        }
        with Library.open(target) as library:
            library.config["rekordbox_db"] = str(rb_target / "master.db")
            library.save_config()
            with library.db:
                for track in library.rows("SELECT id, path FROM tracks"):
                    if track["path"] in paths:
                        library.db.execute(
                            "UPDATE tracks SET path=? WHERE id=?",
                            (stored_path(library.root, Path(paths[track["path"]])), track["id"]),
                        )
        relocated = staged.relocate(paths)
        missing = [c.id for c in staged.read().contents.values() if c.local and not Path(c.path).is_file()]
        if missing:
            raise Problem(
                "restore-verification-failed",
                f"{len(missing)} restored Rekordbox tracks have no audio.",
                details={"rb_ids": missing},
            )
        staged.require_closed()
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if created_target:
            shutil.rmtree(target, ignore_errors=True)
        else:
            for child in target.iterdir():
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        raise
    retained = None
    if rb_exists:
        retained = rb_target.with_name(rb_target.name + ".before-rbx-" + uuid.uuid4().hex[:8])
        rb_target.rename(retained)
    elif rb_target.exists():
        rb_target.rmdir()
    staging.rename(rb_target)
    return {
        "library": str(target),
        "rekordbox": str(rb_target),
        "retained_previous_rekordbox": str(retained) if retained else None,
        "relocated": relocated,
        "verified": True,
        "next": f"Open Rekordbox. Use rbx --library {target} if that is not the default location.",
    }
