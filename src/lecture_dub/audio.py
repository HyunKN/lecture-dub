from __future__ import annotations

import json
import shutil
import subprocess
import wave
from pathlib import Path

from .subtitles import Cue

SAMPLE_RATE = 24_000
CHANNELS = 1
SAMPLE_WIDTH = 2


def missing_ffmpeg_tools() -> list[str]:
    """Return missing FFmpeg executables in the current server process PATH."""
    return [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]


def require_ffmpeg() -> None:
    missing = missing_ffmpeg_tools()
    if missing:
        raise RuntimeError(
            "FFmpeg 도구를 찾을 수 없습니다: "
            + ", ".join(missing)
            + ". Windows: winget install --id Gyan.FFmpeg -e. "
            "설치 후 새 터미널에서 Lecture Dub 서버를 다시 실행하세요."
        )


def probe_duration(path: Path) -> float:
    completed = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(completed.stdout)
    return float(payload["format"]["duration"])


def atempo_chain(speed: float) -> str:
    """Build a legal FFmpeg atempo chain for any positive speed."""
    if speed <= 0:
        raise ValueError("speed must be positive")

    factors: list[float] = []
    while speed > 2.0:
        factors.append(2.0)
        speed /= 2.0
    while speed < 0.5:
        factors.append(0.5)
        speed /= 0.5
    factors.append(speed)
    return ",".join(f"atempo={factor:.6f}" for factor in factors)


def format_progress(stage: str, current: int, total: int, width: int = 30) -> str:
    """Return a single-line progress bar suitable for a terminal."""
    if total <= 0:
        raise ValueError("total must be positive")
    if width <= 0:
        raise ValueError("width must be positive")

    safe_current = min(max(current, 0), total)
    ratio = safe_current / total
    filled = int(width * ratio)
    bar = "■" * filled + "-" * (width - filled)
    return f"{stage} [{bar}] {safe_current}/{total} ({ratio * 100:.1f}%)"


def report_progress(stage: str, current: int, total: int) -> None:
    """Update one terminal line, then finish it when the stage reaches 100%."""
    end = "\n" if current >= total else "\r"
    print(f"\r{format_progress(stage, current, total)}", end=end, flush=True)


async def generate_tts(text: str, output: Path, voice: str, rate: str) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(output))


def convert_to_timeline_wav(source: Path, output: Path, max_duration: float) -> float:
    duration = probe_duration(source)
    filters: list[str] = []
    if max_duration > 0 and duration > max_duration:
        filters.append(atempo_chain(duration / max_duration))

    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source)]
    if filters:
        command.extend(["-filter:a", ",".join(filters)])
    command.extend(
        [
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            str(CHANNELS),
            "-c:a",
            "pcm_s16le",
            str(output),
        ]
    )
    subprocess.run(command, check=True)
    return probe_duration(output)


def write_silence(target: wave.Wave_write, seconds: float) -> None:
    frame_count = max(0, round(seconds * SAMPLE_RATE))
    chunk_frames = SAMPLE_RATE
    zero_chunk = b"\x00" * (chunk_frames * SAMPLE_WIDTH * CHANNELS)
    while frame_count:
        count = min(frame_count, chunk_frames)
        target.writeframesraw(zero_chunk[: count * SAMPLE_WIDTH * CHANNELS])
        frame_count -= count


def append_wav(target: wave.Wave_write, source_path: Path) -> float:
    with wave.open(str(source_path), "rb") as source:
        expected = (CHANNELS, SAMPLE_WIDTH, SAMPLE_RATE)
        actual = (source.getnchannels(), source.getsampwidth(), source.getframerate())
        if actual != expected:
            raise ValueError(f"Unexpected WAV format {actual}; expected {expected}")
        frames = source.readframes(source.getnframes())
        target.writeframesraw(frames)
        return source.getnframes() / SAMPLE_RATE


async def synthesize_timeline(
    cues: list[Cue],
    output: Path,
    voice: str,
    rate: str,
    keep_segments: bool = False,
) -> None:
    """Create an Edge TTS dub. Retry and resume live in the provider pipeline."""
    from .tts_providers import ProviderSelection, synthesize_timeline_with_provider

    await synthesize_timeline_with_provider(
        cues,
        output=output,
        selection=ProviderSelection(engine="edge", voice=voice, rate=rate),
        models_root=Path("models"),
        keep_segments=keep_segments,
    )
