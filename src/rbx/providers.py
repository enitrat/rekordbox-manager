"""Online services: playlist enumeration and audio acquisition through yt-dlp and spotDL."""

from __future__ import annotations

import contextlib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .audio import tool
from .problem import Problem, redact

SOUNDCLOUD_HOSTS = {"soundcloud.com", "www.soundcloud.com", "on.soundcloud.com", "m.soundcloud.com"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "music.youtube.com", "youtu.be"}
DOWNLOAD_SETTINGS = {"format": "bestaudio/best", "audio_format": "mp3", "audio_quality": "0"}


@dataclass(frozen=True)
class Entry:
    """A provider's track listing. Empty title or artist means the listing did not include it."""

    provider: str
    provider_id: str
    url: str
    title: str = ""
    artist: str = ""
    duration: float | None = None

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.provider_id}"


@dataclass(frozen=True)
class OnlinePlaylist:
    provider: str
    provider_id: str
    url: str
    name: str
    entries: tuple[Entry, ...]
    duplicates: int = 0

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.provider_id}"


@dataclass(frozen=True)
class Acquisition:
    id: str
    url: str
    title: str
    artist: str
    duration: float | None
    downloader: str
    settings: dict = field(default_factory=dict)


def provider_for(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise Problem("invalid-url", "Use an HTTPS Spotify, SoundCloud, or YouTube URL.")
    host = (parsed.hostname or "").lower()
    if host == "open.spotify.com":
        return "spotify"
    if host in SOUNDCLOUD_HOSTS:
        return "soundcloud"
    if host in YOUTUBE_HOSTS:
        return "youtube"
    raise Problem("unsupported-provider", f"No provider adapter for {host}.")


def playlist_of(provider, provider_id, url, name, entries) -> OnlinePlaylist:
    unique: dict[str, Entry] = {}
    for entry in entries:
        unique.setdefault(entry.id, entry)
    return OnlinePlaylist(
        provider, provider_id, url, name, tuple(unique.values()), len(entries) - len(unique)
    )


def classify(message: str) -> str:
    lowered = message.lower()
    for token, code in [
        ("drm", "drm-protected"),
        ("preview", "preview-only"),
        ("sign in", "authentication"),
        ("401", "authentication"),
        ("403", "authentication"),
        ("unavailable", "unavailable"),
        ("ffmpeg", "conversion-failed"),
        ("timed out", "timeout"),
        ("connection", "network-failed"),
    ]:
        if token in lowered:
            return code
    return "provider-failed"


class _Silent:
    def debug(self, message):
        pass

    info = warning = error = debug


def _ytdl(url: str, *, download=False, **options) -> dict:
    import yt_dlp
    from yt_dlp.utils import YoutubeDLError

    params = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "logger": _Silent(),
        **options,
    }
    try:
        with contextlib.redirect_stdout(sys.stderr), yt_dlp.YoutubeDL(params) as ydl:
            return ydl.sanitize_info(ydl.extract_info(url, download=download))
    except (YoutubeDLError, OSError) as exc:
        message = redact(str(exc).removeprefix("ERROR: "))
        raise Problem(classify(message), message, action="Retry later or resolve with a local file.") from None


@contextlib.contextmanager
def _spotdl():
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    except Problem:
        raise
    except Exception as exc:
        message = redact(f"{type(exc).__name__}: {exc}")
        raise Problem(classify(message), message, action="Check Spotify access and retry.") from None


class Providers:
    def __init__(self, config: dict):
        self.config = config
        self._spotify = None
        self._spotify_search = None

    def playlist(self, url: str) -> OnlinePlaylist:
        provider = provider_for(url)
        if provider == "spotify":
            return self._spotify_playlist(url)
        data = _ytdl(url, extract_flat="in_playlist")
        if data.get("_type") != "playlist" or not isinstance(data.get("entries"), list):
            raise Problem("invalid-playlist", "Follow expects a playlist, not an individual track.")
        expected = data.get("playlist_count") or data.get("n_entries")
        if expected is not None and expected != len(data["entries"]):
            raise Problem(
                "incomplete-playlist", "Provider returned an incomplete playlist; membership kept."
            )
        entries = []
        for item in data["entries"]:
            if not item or not item.get("id") or item.get("_type") == "playlist":
                raise Problem(
                    "incomplete-playlist", "An entry lacks a stable identity; membership kept."
                )
            entry_url = item.get("webpage_url") or item.get("url")
            if provider == "youtube":
                entry_url = "https://www.youtube.com/watch?v=" + item["id"]
            if not entry_url or not entry_url.startswith("https://"):
                raise Problem("incomplete-playlist", "An entry has no usable URL; membership kept.")
            title = item.get("title") or ""
            entries.append(
                Entry(
                    provider,
                    str(item["id"]),
                    entry_url,
                    "" if title == str(item["id"]) else title,
                    item.get("uploader") or "",
                    item.get("duration"),
                )
            )
        return playlist_of(
            provider,
            str(data["id"]),
            data.get("webpage_url") or url,
            data.get("title") or str(data["id"]),
            entries,
        )

    def metadata(self, source: dict) -> dict:
        """Full listing metadata for an entry whose playlist listing omitted it."""
        url = source.get("acquisition_url") or source["url"]
        data = _ytdl(url, noplaylist=True, ignore_no_formats_error=True)
        if str(data.get("id")) != str(source["provider_id"]):
            raise Problem("source-changed", "Metadata URL resolves to a different identity.")
        return {
            "title": data.get("track") or data.get("title") or "",
            "artist": data.get("artist") or data.get("uploader") or data.get("creator") or "",
            "duration": data.get("duration"),
            "url": data.get("webpage_url") or url,
        }

    def resolve(self, source: dict) -> Acquisition:
        """Identify the recording that will actually be downloaded for a source entry."""
        url = source.get("acquisition_url")
        if not url:
            url = source["url"]
            if source["provider"] == "spotify":
                url = self._spotify_audio_url(url)
        data = _ytdl(url, noplaylist=True)
        if data.get("is_live") or data.get("live_status") == "is_live":
            raise Problem("unsuitable-audio", "Live streams cannot be imported as DJ tracks.")
        if data.get("has_drm"):
            raise Problem("drm-protected", "The source reports protected audio.")
        if data.get("duration") and source.get("duration"):
            if data["duration"] < source["duration"] * 0.8:
                raise Problem(
                    "preview-only", "Available audio is substantially shorter than the track."
                )
        extractor = str(data.get("extractor_key") or data.get("extractor") or "").lower()
        provider = next((p for p in ("youtube", "soundcloud") if p in extractor), extractor)
        if not provider or not data.get("id"):
            raise Problem("missing-provenance", "Downloader did not identify the recording.")
        acquired_id = f"{provider}:{data['id']}"
        if source.get("acquisition_id") and source["acquisition_id"] != acquired_id:
            raise Problem(
                "source-changed", "The recorded acquisition URL now resolves to another recording."
            )
        return Acquisition(
            id=acquired_id,
            url=data.get("webpage_url") or url,
            title=data.get("track") or data.get("title") or "",
            artist=data.get("artist") or data.get("uploader") or data.get("creator") or "",
            duration=data.get("duration"),
            downloader="spotdl+yt-dlp" if source["provider"] == "spotify" else "yt-dlp",
            settings=DOWNLOAD_SETTINGS,
        )

    def download(self, acquisition: Acquisition, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        _ytdl(
            acquisition.url,
            download=True,
            noplaylist=True,
            retries=2,
            fragment_retries=2,
            skip_unavailable_fragments=False,
            format=DOWNLOAD_SETTINGS["format"],
            outtmpl=str(directory / "audio.%(ext)s"),
            ffmpeg_location=tool(self.config, "ffmpeg"),
            postprocessors=[
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": DOWNLOAD_SETTINGS["audio_format"],
                    "preferredquality": DOWNLOAD_SETTINGS["audio_quality"],
                }
            ],
        )
        files = [p for p in directory.iterdir() if p.is_file()]
        if len(files) != 1:
            raise Problem("download-failed", "Downloader did not produce exactly one audio file.")
        return files[0]

    def _spotify_client(self):
        if self._spotify is None:
            from spotdl.utils.spotify import SpotifyClient

            with _spotdl():
                SpotifyClient.init(
                    client_id=os.environ.get("SPOTIPY_CLIENT_ID", ""),
                    client_secret=os.environ.get("SPOTIPY_CLIENT_SECRET", ""),
                    no_cache=True,
                    headless=True,
                    use_official_api=bool(os.environ.get("SPOTIPY_CLIENT_ID")),
                )
            self._spotify = SpotifyClient()
        return self._spotify

    def _spotify_playlist(self, url: str) -> OnlinePlaylist:
        match = re.search(r"/playlist/([A-Za-z0-9]+)", urlparse(url).path)
        if not match:
            raise Problem("invalid-url", "Follow expects a Spotify playlist URL.")
        url = f"https://open.spotify.com/playlist/{match[1]}"
        client = self._spotify_client()
        incomplete = "Spotify returned an incomplete playlist; membership kept."
        with _spotdl():
            metadata = client.playlist(url)
            if not metadata:
                raise Problem("incomplete-playlist", "Spotify returned no playlist metadata.")
            page, items, seen = client.playlist_items(url), [], set()
            expected = page.get("total") if isinstance(page, dict) else None
            while True:
                if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                    raise Problem("incomplete-playlist", incomplete)
                items.extend(page["items"])
                if not page.get("next"):
                    break
                if page["next"] in seen:
                    raise Problem("incomplete-playlist", incomplete)
                seen.add(page["next"])
                page = client.next(page)
            if expected is not None and len(items) != expected:
                raise Problem("incomplete-playlist", incomplete)
            if client.playlist(url).get("snapshot_id") != metadata.get("snapshot_id"):
                raise Problem("incomplete-playlist", "Playlist changed while reading; retry.")
        entries = []
        for item in items:
            track = (item.get("track") or item.get("item")) if isinstance(item, dict) else None
            if not track or not track.get("id") or track.get("is_local") or track.get("type") != "track":
                raise Problem(
                    "incomplete-playlist",
                    "Playlist contains a local or unavailable entry without a stable ID; membership kept.",
                )
            entries.append(
                Entry(
                    "spotify",
                    track["id"],
                    f"https://open.spotify.com/track/{track['id']}",
                    track.get("name") or "",
                    ", ".join(a["name"] for a in track.get("artists", [])),
                    (track.get("duration_ms") or 0) / 1000 or None,
                )
            )
        return playlist_of("spotify", metadata["id"], url, metadata["name"], entries)

    def _spotify_audio_url(self, url: str) -> str:
        self._spotify_client()
        from spotdl.download.downloader import Downloader
        from spotdl.types.song import Song

        with _spotdl():
            if self._spotify_search is None:
                self._spotify_search = Downloader(
                    settings={
                        "simple_tui": True,
                        "threads": 1,
                        "ffmpeg": tool(self.config, "ffmpeg"),
                        "lyrics_providers": [],
                    }
                )
            found = self._spotify_search.search(Song.from_url(url))
        if not found:
            raise Problem("unavailable", "spotDL found no audio for this Spotify track.")
        return found
