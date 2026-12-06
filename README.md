# Rekordbox Manager

`rbx` is a command-line tool for a hobby DJ who curates in Spotify and SoundCloud and prepares in Rekordbox. It follows online playlists, acquires each track once, mirrors the playlists into Rekordbox without touching cues or analysis, and writes verified backups you can restore on another Mac.

## Install

```sh
uv tool install .
brew install ffmpeg
rbx setup --backup-destination "$HOME/Library/Mobile Documents/com~apple~CloudDocs/Music/RekordboxManager-backups"
rbx doctor
```

The library lives in `~/Music/RekordboxManager` (set `RBX_LIBRARY` or pass `--library` to change it). Music, credentials, and backups never belong in this repository.

## Everyday use

```sh
rbx adopt --dry-run              # what rbx would learn from your Rekordbox collection
rbx adopt                        # register it in place; nothing is copied or rewritten
rbx follow https://soundcloud.com/you/sets/weekend
rbx sync                         # fetch, acquire, update Rekordbox; rerun to resume
rbx status
rbx issues list
rbx backup
```

`sync` changes Rekordbox only when something differs. If Rekordbox is open at that moment, downloads are kept and the next `sync` finishes the job. `sync --dry-run` shows online changes without applying them. `sync --offline` uses the last fetched playlists and local audio.

## Connecting a playlist you already prepared

```sh
rbx rekordbox playlists
rbx follow <playlist-url> --rekordbox-playlist-id <id>
rbx reconcile "Weekend"                                   # read-only review
rbx reconcile "Weekend" --apply --accept-suggestions
rbx reconcile "Weekend" --apply --match 'soundcloud:123=456'
```

Known relationships and identical audio match automatically. A unique artist, title, and duration match is a suggestion that needs `--accept-suggestions`. Ambiguous entries become `match-required` issues: choose with `--match`, or `rbx issues retry ID` to acquire the online version instead.

After that, the online playlist owns the entries rbx placed. Removing a track online removes only that playlist entry. Every Rekordbox entry rbx did not place stays, after the online entries, in its existing order.

## Backup and restore

`rbx backup` writes a snapshot with the library database, every audio file Rekordbox or the library uses, and the whole Rekordbox folder. It re-reads every copied file before it publishes the snapshot, and it deletes the partial copy if anything fails. It cannot know when iCloud or Google Drive finishes uploading.

On a replacement Mac:

```sh
rbx verify  /path/to/snapshot
rbx restore /path/to/snapshot --replace-existing
```

Neither command needs an existing library. `verify` reports `snapshot-incomplete` while a cloud folder is still downloading and `snapshot-corrupt` when a file is damaged. `restore` fills `~/Music/RekordboxManager` and `~/Library/Pioneer/rekordbox` by default (`--to`, `--rekordbox-dir` to change), relocates every audio path in Rekordbox and its analysis files, and checks that each local track has audio. `--replace-existing` keeps the Rekordbox folder it replaces beside the restored one. Snapshots from every rbx version restore.

## Agents

Every command takes `--json` and prints `{"schema_version": 1, "status": "ok" | "partial" | "error", ...}` on stdout. Progress goes to stderr. Exit codes: 0 done, 2 done with work left (issues, pending review, Rekordbox open), 1 failed, 130 interrupted. rbx never prompts.

## Development

```sh
uv run pytest -q
uv run ruff check src tests
```

`tests/fixtures/v1-snapshot` was written by the first release; `test_snapshot.py` restores it so old backups keep working.

- [Product requirements](PRD.md)
- [Domain language](CONTEXT.md)
- [Decisions](docs/adr/)
- [Reconciliation](docs/reconciliation-ux.md)
