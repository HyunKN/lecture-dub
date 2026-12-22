from __future__ import annotations

import asyncio
import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from lecture_dub import audio, tts_providers
from lecture_dub.subtitles import Cue
from lecture_dub.tts_providers import ProviderSelection

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="FFmpeg가 필요합니다."
)
CUES = [Cue(float(i), float(i + 1), f"문장 {i}") for i in range(5)]


@pytest.fixture
def edge(monkeypatch):
    """Replace Edge TTS with short tones and choose which lines fail."""
    calls: list[str] = []
    failing: dict[str, int] = {}

    async def generate(text, output, voice, rate):
        calls.append(text)
        if failing.get(text, 0) > 0:
            failing[text] -= 1
            output.write_bytes(b"broken")
            raise RuntimeError("No audio was received")
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
             "sine=duration=0.4", str(output)],
            check=True,
        )

    monkeypatch.setattr(audio, "generate_tts", generate)
    monkeypatch.setattr(tts_providers, "EDGE_RETRY_SECONDS", 0)
    return calls, failing


def run(output: Path, cues=CUES, voice="v") -> None:
    asyncio.run(tts_providers.synthesize_timeline_with_provider(
        cues, output, ProviderSelection(voice=voice), Path("models"), progress=lambda *_: None,
    ))


def duration(path: Path) -> float:
    with wave.open(str(path)) as source:
        return source.getnframes() / source.getframerate()


def test_temporary_failure_is_retried(tmp_path, edge) -> None:
    calls, failing = edge
    failing["문장 2"] = 2
    run(tmp_path / "a.wav")
    assert calls.count("문장 2") == 3
    assert duration(tmp_path / "a.wav") == pytest.approx(4.4, abs=0.1)
    assert not list((tmp_path / ".tts-cache").iterdir())


def test_second_run_only_generates_failed_line(tmp_path, edge) -> None:
    calls, failing = edge
    failing["문장 2"] = 3
    with pytest.raises(RuntimeError, match="00:00:02.*완성된 4개"):
        run(tmp_path / "a.wav")
    assert not (tmp_path / "a.wav").exists()

    calls.clear()
    run(tmp_path / "a.wav")
    assert calls == ["문장 2"]
    assert duration(tmp_path / "a.wav") == pytest.approx(4.4, abs=0.1)


def test_changed_voice_does_not_reuse_saved_lines(tmp_path, edge) -> None:
    calls, failing = edge
    failing["문장 2"] = 3
    with pytest.raises(RuntimeError):
        run(tmp_path / "a.wav")
    calls.clear()
    run(tmp_path / "a.wav", voice="other")
    assert len(calls) == 5


def test_stops_early_when_every_line_fails(tmp_path, edge) -> None:
    calls, failing = edge
    failing.update({cue.text: 99 for cue in CUES})
    with pytest.raises(RuntimeError, match="3개"):
        run(tmp_path / "a.wav")
    assert set(calls) == {"문장 0", "문장 1", "문장 2"}


def test_symbol_only_line_is_silent(tmp_path, edge) -> None:
    calls, _failing = edge
    run(tmp_path / "a.wav", [CUES[0], Cue(1, 2, "♪ ..."), CUES[2]])
    assert calls == ["문장 0", "문장 2"]
