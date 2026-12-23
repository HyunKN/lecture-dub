from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lecture_dub import extract


def _fake_run(names: list[str], returncode: int = 0, stderr: str = ""):
    def run(command, **_kwargs):
        folder = Path(command[command.index("--output") + 1]).parent
        for name in names:
            (folder / name).write_text("WEBVTT\n\nnew", encoding="utf-8")
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    return run


def test_failure_is_reported_even_when_old_subtitles_exist(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "Old [aaaaaaaaaaa].en.vtt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        extract.subprocess, "run", _fake_run([], 1, "WARNING: x\nERROR: Video unavailable\n")
    )

    with pytest.raises(RuntimeError, match="Video unavailable"):
        extract.extract_english_subtitles("https://youtu.be/bbbbbbbbbbb", tmp_path)


def test_no_subtitles_returns_empty_even_when_old_subtitles_exist(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "Old [aaaaaaaaaaa].en.vtt").write_text("old", encoding="utf-8")
    monkeypatch.setattr(extract.subprocess, "run", _fake_run([]))

    assert extract.extract_english_subtitles("https://youtu.be/bbbbbbbbbbb", tmp_path) == []


def test_returns_only_new_files_and_refreshes_same_video(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "Old [aaaaaaaaaaa].en.vtt").write_text("old", encoding="utf-8")
    same = tmp_path / "New [bbbbbbbbbbb].en.vtt"
    same.write_text("old", encoding="utf-8")
    # One language can fail (for example HTTP 429) while another one was saved.
    monkeypatch.setattr(extract.subprocess, "run", _fake_run([same.name], 1, "ERROR: 429"))

    assert extract.extract_english_subtitles("https://youtu.be/bbbbbbbbbbb", tmp_path) == [same]
    assert "new" in same.read_text(encoding="utf-8")
    assert not [path for path in tmp_path.iterdir() if path.is_dir()]
