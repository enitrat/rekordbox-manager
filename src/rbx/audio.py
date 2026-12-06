"""Audio inspection with ffprobe and ffmpeg."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .library import digest
from .problem import Problem, redact

AUDIO_SUFFIXES = {".mp3", ".wav", ".aiff", ".aif", ".flac", ".m4a"}


@dataclass(frozen=True)
class Audio:
    sha256: str
    duration: float
    title: str
    artist: str


def tool(config: dict, name: str) -> str:
    found = config.get("tools", {}).get(name) or shutil.which(name)
    if not found:
        raise Problem("dependency-missing", f"{name} is not installed.", action="brew install ffmpeg")
    return found


def _run(argv, timeout) -> str:
    try:
        result = subprocess.run(
            [str(a) for a in argv], text=True, capture_output=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        raise Problem("timeout", f"{Path(argv[0]).name} exceeded {timeout} seconds.") from None
    if result.returncode:
        raise Problem("unsuitable-audio", redact(result.stderr.strip()[-1000:]) or "Unreadable audio.")
    return result.stdout


def inspect(config: dict, path: Path, expected_duration=None) -> Audio:
    """Prove the file decodes completely before it enters the library."""
    if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
        raise Problem("unsuitable-audio", f"Not a supported audio file: {path.name}")
    probe = json.loads(
        _run(
            [tool(config, "ffprobe"), "-v", "error", "-show_format", "-show_streams", "-of", "json", path],
            timeout=60,
        )
    )
    duration = float(probe.get("format", {}).get("duration", 0))
    if not any(s.get("codec_type") == "audio" for s in probe.get("streams", [])) or duration <= 0:
        raise Problem("unsuitable-audio", f"{path.name} has no readable audio.")
    if expected_duration and duration < float(expected_duration) * 0.8:
        raise Problem("preview-only", "Audio is substantially shorter than the expected recording.")
    _run(
        [tool(config, "ffmpeg"), "-v", "error", "-xerror", "-i", path, "-map", "0:a:0", "-f", "null", "-"],
        timeout=600,
    )
    tags = {k.lower(): v for k, v in probe.get("format", {}).get("tags", {}).items()}
    return Audio(digest(path), duration, tags.get("title") or "", tags.get("artist") or "")
