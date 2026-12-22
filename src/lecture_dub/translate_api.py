from __future__ import annotations

import asyncio
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .subtitles import load_vtt
from .translate import (
    FINDING_KINDS,
    PROVIDERS,
    Notes,
    TranslationError,
    Translator,
    check_translation,
    parse_notes,
    review_subtitles,
    translate_vtt,
)

OUTPUT_DIR = Path(__file__).resolve().parent.parent.parent / "output"

router = APIRouter()


class ModelsRequest(BaseModel):
    provider: str
    api_key: str = ""


class TranslateRequest(ModelsRequest):
    source: str
    model: str = ""
    glossary: str = ""
    notes: str = ""

    def decisions(self) -> Notes:
        # Notes for this lecture come last, so they override the shared glossary.
        return parse_notes(f"{self.glossary}\n{self.notes}")


class CheckRequest(BaseModel):
    source: str
    translated: str


@dataclass(slots=True)
class TranslationJob:
    id: str
    status: str = "running"
    message: str = "번역 준비 중..."
    percent: int = 0
    file: dict[str, str] | None = None
    speech_file: dict[str, str] | None = None
    warnings: list[str] = field(default_factory=list)
    task: asyncio.Task[None] | None = None


_JOBS: dict[str, TranslationJob] = {}


def _payload(job: TranslationJob) -> dict:
    return {
        "id": job.id,
        "status": job.status,
        "message": job.message,
        "percent": job.percent,
        "file": job.file,
        "speech_file": job.speech_file,
        "warnings": job.warnings,
    }


def _subtitle(language: str, path: str) -> Path | None:
    folder = (OUTPUT_DIR / language).resolve()
    target = (OUTPUT_DIR / path).resolve()
    return target if target.parent == folder and target.suffix == ".vtt" and target.is_file() else None


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@router.get("/api/translate/providers")
async def providers():
    return {
        "providers": [
            {
                "id": key,
                "name": item.name,
                "needs_key": item.needs_key,
                "key_env": item.key_env,
                "key_ready": bool(item.key_env and os.environ.get(item.key_env, "").strip()),
                "default_model": item.default_model,
            }
            for key, item in PROVIDERS.items()
        ]
    }


@router.post("/api/translate/models")
async def models(body: ModelsRequest):
    try:
        translator = Translator(body.provider, api_key=body.api_key)
        return {"models": await asyncio.to_thread(translator.list_models)}
    except TranslationError as exc:
        return _error(str(exc))


@router.post("/api/translate/review")
async def review(body: TranslateRequest):
    """Read the lecture before translating. Nothing is saved here."""
    source = _subtitle("en", body.source)
    if source is None:
        return _error("점검할 영어 VTT를 찾을 수 없습니다.")
    try:
        translator = Translator(body.provider, body.model, body.api_key)
        findings = await asyncio.to_thread(review_subtitles, source, translator, body.decisions())
    except (TranslationError, ValueError) as exc:
        return _error(f"자막을 점검하지 못했습니다: {exc}")
    return {
        "findings": [
            {**asdict(item), "kind_name": FINDING_KINDS[item.kind],
             # Certain terms and formulas are reused in later lectures; the rest fits only this one.
             "shared": item.sure and item.kind in ("term", "formula")}
            for item in findings
        ]
    }


@router.post("/api/translate")
async def translate(body: TranslateRequest):
    source = _subtitle("en", body.source)
    if source is None:
        return _error("번역할 영어 VTT를 찾을 수 없습니다.")
    try:
        translator = Translator(body.provider, body.model, body.api_key)
    except TranslationError as exc:
        return _error(str(exc))

    job = TranslationJob(id=uuid4().hex)
    _JOBS[job.id] = job

    def progress(stage: str, current: int, total: int) -> None:
        job.percent = int(current / total * 100) if total else 0
        job.message = f"{stage} ({current}/{total})"

    async def run() -> None:
        try:
            report = await asyncio.to_thread(
                translate_vtt, source, OUTPUT_DIR / "ko", translator,
                body.decisions(), progress,
            )
            job.file, job.speech_file = (
                {"name": path.name, "path": f"ko/{path.name}"}
                for path in (report.path, report.speech_path)
            )
            job.warnings = report.warnings
            job.percent = 100
            job.message = f"{report.cue_count}개 구간을 번역했습니다."
            job.status = "complete"
        except Exception as exc:
            job.message = f"번역 실패: {exc}"
            job.status = "error"

    job.task = asyncio.create_task(run())
    return JSONResponse(_payload(job), status_code=202)


@router.post("/api/translate/check")
async def check(body: CheckRequest):
    source, translated = _subtitle("en", body.source), _subtitle("ko", body.translated)
    if source is None or translated is None:
        return _error("검사할 영어 VTT와 한국어 VTT를 선택해 주세요.")
    try:
        return {"problems": check_translation(load_vtt(source), load_vtt(translated))}
    except ValueError as exc:
        return _error(f"자막을 읽을 수 없습니다: {exc}")


@router.get("/api/translate/{job_id}")
async def status(job_id: str):
    job = _JOBS.get(job_id)
    if job is None:
        return _error("번역 작업을 찾을 수 없습니다. 서버가 재시작됐을 수 있습니다.", 404)
    return _payload(job)
