"""The rbx command line: one handler and one human renderer per command, plus a JSON envelope."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .audio import AUDIO_SUFFIXES
from .library import DEFAULT_ROOT, Library
from .problem import Problem, redact
from .service import Service
from .snapshot import backup, restore, verify

TOOLS = {"ffmpeg", "ffprobe"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Problem("invalid-arguments", message, action="Run rbx --help or rbx <command> --help.")


def _options(parser):
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="Print versioned JSON on stdout")
    parser.add_argument("--no-input", action="store_true", default=argparse.SUPPRESS,
                        help="Never prompt (rbx never prompts; accepted for scripts)")
    parser.add_argument("--library", type=Path, default=argparse.SUPPRESS,
                        help=f"Library folder (default $RBX_LIBRARY or {DEFAULT_ROOT})")


def parser() -> Parser:
    root = Parser(prog="rbx", description="Follow playlists. Prepare them in Rekordbox. Keep a recoverable backup.")
    root.add_argument("--version", action="version", version=__version__)
    _options(root)
    commands = root.add_subparsers(dest="command", parser_class=Parser)

    def command(name, help, parent=commands):
        p = parent.add_parser(name, help=help, description=help)
        _options(p)
        return p

    p = command("setup", "Create or configure the library")
    p.add_argument("--rekordbox-db", type=Path)
    p.add_argument("--backup-destination", type=Path)
    p.add_argument("--tool", action="append", default=[], metavar="NAME=PATH",
                   help="Use a specific ffmpeg or ffprobe")
    command("doctor", "Check ffmpeg, providers, and Rekordbox access")
    p = command("follow", "Follow an online playlist")
    p.add_argument("url")
    p.add_argument("--name")
    p.add_argument("--rekordbox-playlist-id",
                   help="Connect an existing Rekordbox playlist; a non-empty one needs reconcile")
    p.add_argument("--dry-run", action="store_true")
    p = command("unfollow", "Stop following; keep audio, preparation, and the Rekordbox playlist")
    p.add_argument("playlist")
    p = command("reconcile", "Review or apply matches before rbx manages an existing Rekordbox playlist")
    p.add_argument("playlist")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--offline", action="store_true", help="Use the last fetched online playlist")
    p.add_argument("--accept-suggestions", action="store_true",
                   help="Approve every unique artist, title, and duration match")
    p.add_argument("--match", action="append", default=[], metavar="SOURCE_ID=REKORDBOX_CONTENT_ID",
                   help="Confirm one match; repeat as needed")
    p = command("status", "Show playlist readiness and the last backup")
    p.add_argument("--playlist")
    p = command("sync", "Fetch playlists, acquire audio, and update Rekordbox; rerun to resume")
    p.add_argument("--playlist")
    p.add_argument("--dry-run", action="store_true", help="Show online changes without applying them")
    p.add_argument("--offline", action="store_true", help="Use the last fetched playlists and local audio")
    p = command("import", "Copy audio files into the library, optionally into a local playlist")
    p.add_argument("path", type=Path)
    p.add_argument("--playlist")
    p.add_argument("--dry-run", action="store_true")
    p = command("adopt", "Register existing Rekordbox audio in place, keeping its preparation")
    p.add_argument("--dry-run", action="store_true")
    p = command("prune", "Find managed audio files no track uses; delete them with --apply")
    p.add_argument("--apply", action="store_true")
    command("tracks", "List library tracks and their IDs")
    p = command("rekordbox", "Inspect the Rekordbox collection")
    sub = p.add_subparsers(dest="rekordbox_command", required=True, parser_class=Parser)
    command("playlists", "List Rekordbox playlist IDs and names", sub)
    p = command("issues", "List or resolve entries that could not be made available")
    sub = p.add_subparsers(dest="issue_command", required=True, parser_class=Parser)
    command("list", "Show open issues", sub).add_argument("--all", action="store_true")
    for name in ("ignore", "retry", "resolve"):
        q = command(name, f"{name.capitalize()} one issue", sub)
        q.add_argument("id")
        if name == "resolve":
            group = q.add_mutually_exclusive_group(required=True)
            group.add_argument("--file", type=Path)
            group.add_argument("--url", help="Acquire from this SoundCloud or YouTube recording")
            group.add_argument("--track-id", help="Use this existing library track")
    p = command("backup", "Write and verify a complete snapshot; cloud upload stays unverified")
    p.add_argument("--destination", type=Path)
    command("verify", "Check every file of a snapshot against its manifest").add_argument("snapshot", type=Path)
    p = command("restore", "Restore a snapshot into an empty library folder and a Rekordbox folder")
    p.add_argument("snapshot", type=Path)
    p.add_argument("--to", type=Path, help=f"Library folder (default {DEFAULT_ROOT})")
    p.add_argument("--rekordbox-dir", type=Path, help="Rekordbox folder (default ~/Library/Pioneer/rekordbox)")
    p.add_argument("--replace-existing", action="store_true",
                   help="Move an existing Rekordbox folder aside and restore in its place")
    p.add_argument("--dry-run", action="store_true")
    return root


def _root(args) -> Path:
    return Path(getattr(args, "library", None) or os.environ.get("RBX_LIBRARY") or DEFAULT_ROOT)


@contextlib.contextmanager
def _service(args):
    with Library.open(_root(args)) as library:
        yield Service(library, progress=lambda message: print(message, file=sys.stderr))


def _needs_attention(status) -> bool:
    return any(
        p["unresolved"] or p["missing_audio"] > p["ignored"] or p["membership_pending"] or p["error"]
        for p in status["playlists"]
    )


# Handlers return (data, partial).

def setup(args):
    with Library.open(_root(args), create=True) as library:
        config = library.config
        if args.rekordbox_db:
            if args.rekordbox_db.name != "master.db":
                raise Problem("invalid-path", "The Rekordbox database file is named master.db.")
            config["rekordbox_db"] = str(args.rekordbox_db.expanduser().resolve())
        if args.backup_destination:
            config["backup_destination"] = str(args.backup_destination.expanduser().resolve())
        for item in args.tool:
            name, separator, value = item.partition("=")
            if not separator or name not in TOOLS:
                raise Problem("invalid-tool", "Use --tool ffmpeg=PATH or --tool ffprobe=PATH.")
            config["tools"][name] = os.path.abspath(Path(value).expanduser())
        library.save_config()
        checks = Service(library).doctor()
        return {
            "library": str(library.root),
            "checks": checks,
            "next": "rbx adopt --dry-run to inspect existing Rekordbox tracks, or rbx follow URL.",
        }, not all(c["ok"] for c in checks)


def doctor(args):
    with _service(args) as service:
        checks = service.doctor()
    return {"checks": checks}, not all(c["ok"] for c in checks)


def follow(args):
    with _service(args) as service:
        return service.follow(args.url, args.name, args.rekordbox_playlist_id, args.dry_run), False


def unfollow(args):
    with _service(args) as service:
        return service.unfollow(args.playlist), False


def reconcile(args):
    matches = {}
    for value in args.match:
        source_id, separator, content_id = value.partition("=")
        if not separator or not source_id or not content_id:
            raise Problem("invalid-match", "Use --match SOURCE_ID=REKORDBOX_CONTENT_ID.")
        matches[source_id] = content_id
    with _service(args) as service:
        data = service.reconcile(
            args.playlist,
            apply=args.apply,
            accept_suggestions=args.accept_suggestions,
            matches=matches,
            offline=args.offline,
        )
    applied = data.get("sync")
    return data, bool(data.get("pending_sources")) or bool(applied and applied["errors"])


def status(args):
    with _service(args) as service:
        data = service.status(getattr(args, "playlist", None))
    return data, _needs_attention(data)


def sync(args):
    with _service(args) as service:
        data = service.sync(args.playlist, preview=args.dry_run, offline=args.offline)
    failed = bool(data.get("errors")) or any("error" in c for c in data["changes"])
    return data, failed or (not data.get("preview") and _needs_attention(data["status"]))


def import_(args):
    path = args.path.expanduser().resolve()
    paths = (
        sorted(p for p in path.rglob("*") if p.suffix.lower() in AUDIO_SUFFIXES)
        if path.is_dir()
        else [path]
    )
    if args.dry_run:
        return {"preview": True, "files": [str(p) for p in paths], "playlist": args.playlist}, False
    tracks, errors = [], []
    with _service(args) as service:
        for item in paths:
            try:
                tracks.append(service.import_file(item, args.playlist))
            except Problem as exc:
                errors.append({"file": str(item), **exc.as_dict()})
    return {"tracks": tracks, "errors": errors, "next": "rbx sync --offline"}, bool(errors)


def adopt(args):
    with _service(args) as service:
        data = service.adopt(args.dry_run)
    return data, any(t["status"] == "review" for t in data["tracks"])


def prune(args):
    with _service(args) as service:
        return service.prune(args.apply), False


def tracks(args):
    with _service(args) as service:
        return {"tracks": service.library.rows("SELECT * FROM tracks ORDER BY title")}, False


def rekordbox(args):
    with _service(args) as service:
        playlists = service.rekordbox.read().playlists.values()
    return {
        "playlists": [
            {"id": p.id, "name": p.name, "content_ids": list(p.content_ids)} for p in playlists
        ]
    }, False


def issues(args):
    with _service(args) as service:
        if args.issue_command == "list":
            return {"issues": service.issues(args.all)}, False
        file = getattr(args, "file", None)
        return service.resolve_issue(
            args.id,
            action=args.issue_command,
            file=file.expanduser().resolve() if file else None,
            track_id=getattr(args, "track_id", None),
            url=getattr(args, "url", None),
        ), False


def backup_(args):
    with _service(args) as service:
        return backup(service.library, service.rekordbox, args.destination), False


def verify_(args):
    manifest = verify(args.snapshot.expanduser().resolve())
    return {
        "snapshot": str(args.snapshot),
        "created": manifest["created"],
        "files": len(manifest["files"]),
        "verified": True,
        "source_library": manifest.get("source_library"),
    }, False


def restore_(args):
    return restore(
        args.snapshot,
        library_dir=args.to or _root(args),
        rekordbox_dir=args.rekordbox_dir,
        replace_existing=args.replace_existing,
        preview=args.dry_run,
    ), False


# Human renderers.

def _fields(data):
    for key, value in data.items():
        if isinstance(value, list):
            value = ", ".join(str(item) for item in value) or "none"
        elif isinstance(value, dict):
            value = json.dumps(value, ensure_ascii=False)
        print(f"{key.replace('_', ' ').capitalize()}: {value}")


def _status(data):
    print("Rekordbox Manager")
    for p in data["playlists"]:
        print(f"\n{p['name']} · {p['entries']} entries")
        print(f"  {p['downloaded']} downloaded · {p['imported']} in Rekordbox · "
              f"{p['needs_analysis']} need analysis")
        notes = [f"{p['unresolved']} unresolved", f"{p['ignored']} ignored"]
        if p["reconciliation_required"]:
            notes.append(f'review needed: rbx reconcile "{p["name"]}"')
        elif p["membership_pending"]:
            notes.append("playlist update pending")
        print("  " + " · ".join(notes))
        if p["error"]:
            print(f"  Source problem: {p['error']['message']}")
    if not data["playlists"]:
        print("\nNo followed playlists yet. Start with rbx follow <playlist-url>.")
    last = data["last_backup"]
    print(f"\nBackup: {last['created'] if last else 'none'} · cloud upload unverified")


def _errors(errors):
    for error in errors:
        print(f"\n{error['code']}: {error['message']}")
        if error.get("action"):
            print(f"  {error['action']}")


def _changes(changes):
    for change in changes:
        if "error" in change:
            print(f"{change['name']}: {change['error']['message']}")
        else:
            order = "reordered" if change["reordered"] else "order unchanged"
            print(f"{change['name']} · {len(change['added'])} new · "
                  f"{len(change['removed'])} removed · {order}")


def render_sync(data):
    _changes(data["changes"])
    if data.get("preview"):
        print("\nPreview only. Run rbx sync to apply.")
        return
    _errors(data["errors"])
    print()
    _status(data["status"])


def render_reconcile(data):
    print(f"{data['playlist']} · {data['status'].replace('-', ' ')}\n")
    for key, label in [
        ("exact", "exact matches"),
        ("suggested", "suggested matches"),
        ("ambiguous", "ambiguous online entries"),
        ("online_only", "online-only entries"),
        ("local_only", "local-only Rekordbox entries"),
    ]:
        print(f"  {len(data[key]):3} {label}")
    if data.get("metadata_enriched"):
        print(f"\nLooked up metadata for {data['metadata_enriched']} entries.")
    if data["suggested"]:
        print("\nSuggested matches (approval required)")
        for item in data["suggested"]:
            print(f"  {item['source_id']} → {item['title']} · {item['artist']} [{item['rb_content_id']}]")
    if data["ambiguous"]:
        print("\nAmbiguous entries")
        for item in data["ambiguous"]:
            choices = ", ".join(f"{c['title']} [{c['rb_content_id']}]" for c in item["candidates"])
            print(f"  {item['source_id']} → {choices}")
    if data["online_only"]:
        print("\nOnline entries without a match (will be acquired)")
        for item in data["online_only"]:
            print(f"  {item['source_id']} · {item['title'] or 'title unknown'} · {item['artist']}")
    if data["local_only"]:
        print("\nRekordbox entries that will be kept")
        for item in data["local_only"]:
            print(f"  {item['title'] or 'Untitled'} · {item['artist']} [{item['rb_content_id']}]")
    if data["preview"]:
        flag = " --accept-suggestions" if data["suggested"] else ""
        print(f'\nNothing changed. Next: rbx reconcile "{data["playlist"]}" --apply{flag}')
    elif data["pending_sources"]:
        print(f"\nApplied. {len(data['pending_sources'])} entries still need a decision (rbx issues list).")
    else:
        print("\nApplied. Later syncs keep every Rekordbox entry rbx did not place.")
    if data.get("sync"):
        _errors(data["sync"]["errors"])


def render_adopt(data):
    counts = {}
    for track in data["tracks"]:
        counts[track["status"]] = counts.get(track["status"], 0) + 1
    print(" · ".join(f"{n} {status.replace('-', ' ')}" for status, n in sorted(counts.items())) or "No tracks.")
    for track in data["tracks"]:
        if track["status"] == "review":
            print(f"  review: {track['title'] or track['rb_id']} · {track['reason']}")
    print(f"\n{data['note']}")


def render_tracks(data):
    for track in data["tracks"]:
        place = "in Rekordbox" if track.get("rb_id") else "pending import"
        print(f"{track['title'] or 'Untitled'} · {track['artist']}\n  {track['id']} · {place}")
    for error in data.get("errors", []):
        print(f"{error['file']}: {error['code']}: {error['message']}")
    if data.get("next"):
        print(f"\nNext: {data['next']}")


def render_checks(data):
    print("Dependency checks")
    for check in data["checks"]:
        detail = check.get("version") or check.get("path") or check.get("message", "")
        print(f"  {'OK' if check['ok'] else 'FAIL':4} {check['tool']:12} {detail}")
    if data.get("next"):
        print(f"\nNext: {data['next']}")


def render_issues(data):
    if "issues" not in data:
        return _fields(data)
    if not data["issues"]:
        print("No open issues.")
    for issue in data["issues"]:
        print(f"\n{issue['title'] or issue['source_id']} · {issue['code']} · {issue['status']}")
        print(f"  {issue['message']}\n  Source: {issue['url']}\n  ID: {issue['id']}")
        print(f"  Playlists: {', '.join(issue['playlists']) or 'none followed'}")
    if data["issues"]:
        print("\nNext: rbx issues retry ID · rbx issues ignore ID · rbx issues resolve ID --file PATH")


def render_playlists(data):
    if not data["playlists"]:
        print("No Rekordbox playlists found.")
    for playlist in data["playlists"]:
        print(f"{playlist['name']} · {playlist['id']} · {len(playlist['content_ids'])} tracks")


def render_prune(data):
    size = f" ({data['bytes'] / 1e9:.2f} GB)" if data["bytes"] is not None else ""
    verb = "Deleted" if data["deleted"] else "Unused"
    print(f"{verb}: {len(data['files'])} managed files{size}")
    if data["kept_only_copies"]:
        print(f"Kept {len(data['kept_only_copies'])} files that are the only copy of a track's audio.")
    if data["files"] and not data["deleted"]:
        print("\nNext: rbx prune --apply")


COMMANDS = {
    "setup": (setup, render_checks),
    "doctor": (doctor, render_checks),
    "follow": (follow, _fields),
    "unfollow": (unfollow, _fields),
    "reconcile": (reconcile, render_reconcile),
    "status": (status, _status),
    "sync": (sync, render_sync),
    "import": (import_, render_tracks),
    "adopt": (adopt, render_adopt),
    "prune": (prune, render_prune),
    "tracks": (tracks, render_tracks),
    "rekordbox": (rekordbox, render_playlists),
    "issues": (issues, render_issues),
    "backup": (backup_, _fields),
    "verify": (verify_, _fields),
    "restore": (restore_, _fields),
}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv
    try:
        args = parser().parse_args(argv)
        handler, render = COMMANDS[args.command or "status"]
        data, partial = handler(args)
        code = 2 if partial else 0
        if json_mode:
            envelope = {"schema_version": 1, "status": "partial" if partial else "ok", "data": data}
            print(json.dumps(envelope, ensure_ascii=False))
        else:
            render(data)
        return code
    except KeyboardInterrupt:
        problem, code = Problem("interrupted", "Stopped. Completed work is kept; rerun to resume."), 130
    except Problem as exc:
        problem, code = exc, 1
    except (OSError, ValueError, sqlite3.Error) as exc:
        problem, code = Problem("operation-failed", redact(str(exc))), 1
    if json_mode:
        print(json.dumps({"schema_version": 1, "status": "error", "error": problem.as_dict()}))
    else:
        print(f"{problem.code}: {problem.message}", file=sys.stderr)
        if problem.action:
            print(problem.action, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
