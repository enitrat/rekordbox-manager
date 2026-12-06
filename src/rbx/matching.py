"""Which online entries are which existing Rekordbox entries. Pure: no I/O."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .rekordbox import Content

DURATION_TOLERANCE = 3


@dataclass
class Plan:
    exact: list[dict] = field(default_factory=list)
    suggested: list[dict] = field(default_factory=list)
    ambiguous: list[dict] = field(default_factory=list)
    online_only: list[dict] = field(default_factory=list)
    local_only: list[dict] = field(default_factory=list)


def normalized(value) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (value or "").casefold()))


def _title(title, artist) -> str:
    title, prefix = normalized(title), normalized(artist)
    return title[len(prefix) + 1 :] if prefix and title.startswith(prefix + " ") else title


def suggests(source: dict, content: Content) -> bool:
    """Same artist, same title once an "Artist - " prefix is ignored, and a close duration."""
    if not source["title"] or not source["artist"]:
        return False
    return (
        _title(source["title"], source["artist"]) == _title(content.title, content.artist)
        and normalized(source["artist"]) == normalized(content.artist)
        and source.get("duration") is not None
        and content.duration is not None
        and abs(float(source["duration"]) - float(content.duration)) <= DURATION_TOLERANCE
    )


def match(source: dict, content: Content, evidence: str) -> dict:
    return {
        "source_id": source["id"],
        "rb_content_id": content.id,
        "title": content.title,
        "artist": content.artist,
        "duration": content.duration,
        "evidence": evidence,
    }


def _entry(source: dict, **extra) -> dict:
    return {"source_id": source["id"], "title": source["title"], "artist": source["artist"], **extra}


def plan(
    sources: list[dict],
    playlist: list[str],
    contents: dict[str, Content],
    hashes: dict[str, str],
) -> Plan:
    """Pair online entries (in online order) with the entries of one Rekordbox playlist.

    `sources` rows carry their linked track's `rb_id` and `sha256`; `hashes` maps Rekordbox
    content IDs in the playlist to the SHA-256 of their audio files.
    """
    result, claimed = Plan(), set()

    def unclaimed(predicate):
        return [contents[c] for c in playlist if c not in claimed and c in contents and predicate(c)]

    for source in sources:
        if source["rb_id"] in playlist:
            result.exact.append(match(source, contents[source["rb_id"]], "confirmed"))
            claimed.add(source["rb_id"])
            continue
        for evidence, candidates in (
            ("file-hash", unclaimed(lambda c: source["sha256"] and hashes.get(c) == source["sha256"])),
            ("metadata", unclaimed(lambda c: suggests(source, contents[c]))),
        ):
            # Identical audio is exact only if the track has no other Rekordbox entry; otherwise
            # choosing this one would take the other entry, and its cues, out of every playlist.
            duplicate = source["rb_id"] in contents
            if len(candidates) == 1 and not (evidence == "file-hash" and duplicate):
                bucket = result.exact if evidence == "file-hash" else result.suggested
                bucket.append(match(source, candidates[0], evidence))
            elif candidates:
                result.ambiguous.append(
                    _entry(source, candidates=[match(source, c, evidence) for c in candidates])
                )
            if candidates:
                claimed.update(c.id for c in candidates)
                break
        else:
            result.online_only.append(_entry(source))
    result.local_only = [
        {
            "rb_content_id": content_id,
            "title": contents[content_id].title if content_id in contents else "",
            "artist": contents[content_id].artist if content_id in contents else "",
        }
        for content_id in playlist
        if content_id not in claimed
    ]
    return result
