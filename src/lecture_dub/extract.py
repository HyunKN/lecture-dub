from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _failure_reason(stderr: str) -> str:
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    errors = [line for line in lines if line.startswith("ERROR")]
    return (errors or lines or ["yt-dlp가 이유를 알려주지 않았습니다."])[-1]


def extract_english_subtitles(url: str, output_dir: Path, language: str = "en.*") -> list[Path]:
    """Download human or automatic English subtitles without downloading the video.

    Only files created by this call are returned, so subtitles left over from another
    lecture can never be mistaken for a successful extraction.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="extract-", dir=output_dir) as temp_name:
        temp_dir = Path(temp_name)
        command = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--skip-download",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            language,
            "--sub-format",
            "vtt",
            "--output",
            str(temp_dir / "%(title).120B [%(id)s].%(ext)s"),
            url,
        ]
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        created = sorted(temp_dir.glob("*.vtt"))
        if not created and result.returncode != 0:
            raise RuntimeError(f"자막을 가져오지 못했습니다. {_failure_reason(result.stderr)}")

        saved: list[Path] = []
        for path in created:
            target = output_dir / path.name
            os.replace(path, target)
            saved.append(target)
        return saved
