from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from lecture_dub import server_quality, translate_api
from lecture_dub.translate import Translator


@pytest.fixture
def output(tmp_path: Path, monkeypatch) -> Path:
    for language in ("en", "ko"):
        (tmp_path / language).mkdir()
    vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\nThis is one sentence\n"
    (tmp_path / "en" / "a.en.vtt").write_text(vtt, encoding="utf-8")
    monkeypatch.setattr(translate_api, "OUTPUT_DIR", tmp_path)
    return tmp_path


def test_translation_job_creates_korean_vtt(output: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        Translator, "ask", lambda _self, _payload: '{"items": [{"id": 0, "text": "한 문장이에요"}]}'
    )

    async def scenario() -> dict:
        body = translate_api.TranslateRequest(
            source="en/a.en.vtt", provider="openai", model="m", api_key="secret"
        )
        started = json.loads((await translate_api.translate(body)).body)
        await translate_api._JOBS[started["id"]].task
        return await translate_api.status(started["id"])

    job = asyncio.run(scenario())
    assert job["status"] == "complete"
    assert job["file"]["path"] == "ko/a.ko.vtt"
    assert "secret" not in json.dumps(job)

    check = asyncio.run(translate_api.check(
        translate_api.CheckRequest(source="en/a.en.vtt", translated="ko/a.ko.vtt")
    ))
    assert check == {"problems": []}


def test_source_outside_english_folder_is_rejected(output: Path) -> None:
    (output / "secret.vtt").write_text("WEBVTT", encoding="utf-8")
    assert translate_api._subtitle("en", "en/a.en.vtt") is not None
    assert translate_api._subtitle("en", "en/../secret.vtt") is None


def test_routes_are_reachable_and_page_has_controls() -> None:
    assert "/api/translate/providers" in server_quality.app.openapi()["paths"]
    body = asyncio.run(server_quality.index()).body.decode("utf-8")
    assert "/web/translate.js" in body
    assert 'id="btn-translate"' in body
