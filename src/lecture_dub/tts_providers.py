from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Collection

from . import audio as audio_mod
from .model_registry import LocalModel, scan_models
from .subtitles import Cue

ProgressCallback = Callable[[str, int, int], None]


@dataclass(slots=True)
class ProviderSelection:
    engine: str = "edge"
    model_id: str = ""
    voice: str = ""
    rate: str = "+5%"


_QWEN_CACHE: dict[str, Any] = {}
_SUPERTONIC_CACHE: dict[str, Any] = {}
_FISH_SERVERS: dict[str, tuple[subprocess.Popen, str]] = {}
LOGGER = logging.getLogger(__name__)


def _rate_multiplier(rate: str) -> float:
    text = str(rate or "+0%").strip().replace("%", "")
    try:
        percent = float(text)
    except ValueError:
        return 1.0
    return max(0.5, min(2.0, 1.0 + percent / 100.0))


def resolve_model(models_root: Path, model_id: str) -> LocalModel:
    for model in scan_models(models_root):
        if model.id == model_id:
            if not model.ready:
                raise RuntimeError(model.reason or "선택한 로컬 모델을 사용할 수 없습니다.")
            return model
    raise RuntimeError("선택한 로컬 TTS 모델을 찾을 수 없습니다. 모델 폴더를 다시 스캔해 주세요.")


EDGE_ATTEMPTS = 3
EDGE_RETRY_SECONDS = 1.0
# Stop early when nothing gets through, for example when the internet is disconnected.
MAX_CONSECUTIVE_FAILURES = 3


async def _edge_generate(text: str, output: Path, voice: str, rate: str) -> None:
    await audio_mod.generate_tts(
        text,
        output,
        voice=voice or "ko-KR-SunHiNeural",
        rate=rate,
    )


def _load_qwen(model: LocalModel):
    cached = _QWEN_CACHE.get(model.path)
    if cached is not None:
        return cached

    try:
        import torch
        from qwen_tts import Qwen3TTSModel
    except ImportError as exc:
        raise RuntimeError("Qwen3-TTS를 사용하려면 `pip install -e \".[local-qwen]\"`가 필요합니다.") from exc

    use_cuda = torch.cuda.is_available()
    kwargs: dict[str, Any] = {
        "device_map": "cuda:0" if use_cuda else "cpu",
        "dtype": torch.bfloat16 if use_cuda else torch.float32,
    }
    qwen = Qwen3TTSModel.from_pretrained(model.path, **kwargs)
    _QWEN_CACHE[model.path] = qwen
    return qwen


def _qwen_generate_sync(model: LocalModel, text: str, output: Path, voice: str) -> None:
    try:
        import soundfile as sf
    except ImportError as exc:
        raise RuntimeError("Qwen3-TTS 음성 저장을 위해 soundfile이 필요합니다.") from exc

    qwen = _load_qwen(model)
    if model.variant == "custom_voice":
        wavs, sample_rate = qwen.generate_custom_voice(
            text=text,
            language="Korean",
            speaker=voice or "Sohee",
            instruct="차분하고 명확한 한국어 강의 톤으로 읽어 주세요.",
        )
    elif model.variant == "voice_design":
        wavs, sample_rate = qwen.generate_voice_design(
            text=text,
            language="Korean",
            instruct="차분하고 명확하며 오래 들어도 피곤하지 않은 한국어 강의자의 목소리",
        )
    else:
        raise RuntimeError("현재 Lecture Dub은 Qwen3-TTS CustomVoice/VoiceDesign 로컬 모델을 지원합니다.")
    sf.write(str(output), wavs[0], sample_rate)


async def _qwen_generate(model: LocalModel, text: str, output: Path, voice: str) -> None:
    await asyncio.to_thread(_qwen_generate_sync, model, text, output, voice)


def _supertonic_onnx_providers(available_providers: Collection[str]) -> tuple[str, ...]:
    if "CUDAExecutionProvider" in available_providers:
        return ("CUDAExecutionProvider", "CPUExecutionProvider")
    if "DmlExecutionProvider" in available_providers:
        return ("DmlExecutionProvider", "CPUExecutionProvider")
    return ("CPUExecutionProvider",)


def _configure_supertonic_onnx_providers(
    onnxruntime_module: Any | None = None,
    loader_module: Any | None = None,
) -> str:
    if onnxruntime_module is None:
        import onnxruntime as onnxruntime_module
    if loader_module is None:
        import supertonic.loader as loader_module

    providers = _supertonic_onnx_providers(onnxruntime_module.get_available_providers())
    preload_dlls = getattr(onnxruntime_module, "preload_dlls", None)
    if providers[0] == "CUDAExecutionProvider" and callable(preload_dlls):
        try:
            preload_dlls(directory="")
        except Exception as exc:
            LOGGER.warning("Supertonic 3 CUDA DLL preload failed: %s", exc)
    loader_module.DEFAULT_ONNX_PROVIDERS = list(providers)
    if providers[0] == "CUDAExecutionProvider":
        LOGGER.info("Supertonic 3 ONNX Runtime: CUDAExecutionProvider를 우선 사용합니다.")
    elif providers[0] == "DmlExecutionProvider":
        LOGGER.info("Supertonic 3 ONNX Runtime: DmlExecutionProvider를 사용합니다.")
    else:
        LOGGER.warning(
            "Supertonic 3 ONNX Runtime: 사용 가능한 GPU provider를 찾지 못해 CPUExecutionProvider로 fallback합니다. "
            "Windows에서는 onnxruntime-directml을 설치해 GPU를 사용할 수 있습니다."
        )
    return providers[0]


def _supertonic_active_providers(tts: Any) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(session.get_providers())
        for session in (
            tts.model.dp_ort,
            tts.model.text_enc_ort,
            tts.model.vector_est_ort,
            tts.model.vocoder_ort,
        )
    )


def _load_supertonic(model: LocalModel):
    cached = _SUPERTONIC_CACHE.get(model.path)
    if cached is not None:
        return cached

    try:
        from supertonic import TTS
    except ImportError as exc:
        raise RuntimeError("Supertonic 3를 사용하려면 `pip install -e \".[local-supertonic]\"`가 필요합니다.") from exc

    requested_provider = _configure_supertonic_onnx_providers()
    previous = os.environ.get("SUPERTONIC_CACHE_DIR")
    os.environ["SUPERTONIC_CACHE_DIR"] = model.path
    try:
        tts = TTS(auto_download=False)
    finally:
        if previous is None:
            os.environ.pop("SUPERTONIC_CACHE_DIR", None)
        else:
            os.environ["SUPERTONIC_CACHE_DIR"] = previous
    active_providers = _supertonic_active_providers(tts)
    if requested_provider != "CPUExecutionProvider" and all(
        providers and providers[0] == requested_provider for providers in active_providers
    ):
        LOGGER.info("Supertonic 3 GPU active (%s): %s", requested_provider, active_providers)
    elif requested_provider != "CPUExecutionProvider":
        LOGGER.warning("Supertonic 3 GPU 요청이 CPU fallback으로 전환됐습니다: %s", active_providers)
    _SUPERTONIC_CACHE[model.path] = tts
    return tts


def _supertonic_generate_sync(
    model: LocalModel,
    text: str,
    output: Path,
    voice: str,
    speed: float,
) -> None:
    tts = _load_supertonic(model)
    style = tts.get_voice_style(voice_name=voice or "F1")
    wav, _duration = tts.synthesize(
        text,
        voice_style=style,
        lang="ko",
        speed=speed,
        total_steps=8,
        verbose=False,
    )
    tts.save_audio(wav, str(output))


async def _supertonic_generate(
    model: LocalModel,
    text: str,
    output: Path,
    voice: str,
    rate: str,
) -> None:
    await asyncio.to_thread(
        _supertonic_generate_sync,
        model,
        text,
        output,
        voice,
        _rate_multiplier(rate),
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_fish(url: str, process: subprocess.Popen, timeout: float = 300.0) -> None:
    deadline = time.time() + timeout
    health = f"{url}/v1/health"
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Fish Speech 로컬 서버가 모델 로딩 중 종료되었습니다.")
        try:
            with urllib.request.urlopen(health, timeout=2) as response:
                if 200 <= response.status < 300:
                    return
        except (urllib.error.URLError, OSError):
            time.sleep(1)
    raise RuntimeError("Fish Speech 로컬 서버 시작 시간이 초과되었습니다.")


def _fish_server(model: LocalModel) -> str:
    configured_url = os.environ.get("FISH_SPEECH_URL", "").strip().rstrip("/")
    if configured_url:
        return configured_url

    cached = _FISH_SERVERS.get(model.path)
    if cached is not None and cached[0].poll() is None:
        return cached[1]

    runtime_root = Path(model.runtime)
    script = runtime_root / "tools" / "api_server.py"
    if not script.is_file():
        raise RuntimeError(
            "Fish Speech 런타임의 tools/api_server.py를 찾지 못했습니다. "
            "fish-speech를 editable 설치하거나 FISH_SPEECH_ROOT/FISH_SPEECH_URL을 설정해 주세요."
        )

    port = _find_free_port()
    url = f"http://127.0.0.1:{port}"
    command = [
        sys.executable,
        str(script),
        "--llama-checkpoint-path",
        model.path,
        "--decoder-checkpoint-path",
        str(Path(model.path) / "codec.pth"),
        "--listen",
        f"127.0.0.1:{port}",
    ]
    process = subprocess.Popen(
        command,
        cwd=str(runtime_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _FISH_SERVERS[model.path] = (process, url)
    _wait_for_fish(url, process)
    return url


def _fish_generate_sync(model: LocalModel, text: str, output: Path) -> None:
    url = _fish_server(model)
    payload = json.dumps(
        {
            "text": text,
            "chunk_length": 200,
            "format": "wav",
            "references": [],
            "reference_id": None,
            "seed": 42,
            "use_memory_cache": "on",
            "normalize": True,
            "streaming": False,
            "max_new_tokens": 1024,
            "top_p": 0.7,
            "repetition_penalty": 1.2,
            "temperature": 0.7,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{url}/v1/tts",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "audio/wav"},
    )
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Fish Speech 합성 요청 실패 ({exc.code}): {detail[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Fish Speech 서버에 연결할 수 없습니다: {exc.reason}") from exc
    if not data:
        raise RuntimeError("Fish Speech가 빈 오디오를 반환했습니다.")
    output.write_bytes(data)


async def _fish_generate(model: LocalModel, text: str, output: Path) -> None:
    await asyncio.to_thread(_fish_generate_sync, model, text, output)


def _convert_local_wav(source: Path, output: Path, max_duration: float, base_speed: float) -> float:
    duration = audio_mod.probe_duration(source)
    speed = max(0.01, base_speed)
    if max_duration > 0 and duration / speed > max_duration:
        speed = max(speed, duration / max_duration)

    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source)]
    if abs(speed - 1.0) > 0.001:
        command.extend(["-filter:a", audio_mod.atempo_chain(speed)])
    command.extend(
        [
            "-ar", str(audio_mod.SAMPLE_RATE),
            "-ac", str(audio_mod.CHANNELS),
            "-c:a", "pcm_s16le",
            str(output),
        ]
    )
    subprocess.run(command, check=True)
    return audio_mod.probe_duration(output)


def _segment_cache_dir(output: Path) -> Path:
    digest = hashlib.sha256(output.name.encode("utf-8")).hexdigest()[:16]
    return output.parent / ".tts-cache" / digest


def _segment_key(selection: ProviderSelection, text: str) -> str:
    """Identify one spoken line, so an edited line is regenerated and the rest are reused."""
    parts = [selection.engine, selection.model_id, selection.voice, selection.rate, text]
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _has_speech(text: str) -> bool:
    return any(character.isalnum() for character in text)


def _clock(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


async def _generate_segment(
    selection: ProviderSelection, model: LocalModel | None, text: str, output: Path
) -> None:
    if selection.engine == "edge":
        for attempt in range(1, EDGE_ATTEMPTS + 1):
            try:
                await _edge_generate(text, output, selection.voice, selection.rate)
                return
            except Exception as exc:
                if attempt == EDGE_ATTEMPTS:
                    raise
                LOGGER.warning("Edge TTS 재시도 %d/%d: %s", attempt, EDGE_ATTEMPTS - 1, exc)
                await asyncio.sleep(EDGE_RETRY_SECONDS * 2 ** (attempt - 1))

    assert model is not None
    if selection.engine == "qwen3-tts":
        await _qwen_generate(model, text, output, selection.voice)
    elif selection.engine == "supertonic-3":
        await _supertonic_generate(model, text, output, selection.voice, selection.rate)
    elif selection.engine == "fish-s2-pro":
        await _fish_generate(model, text, output)
    else:
        raise RuntimeError(f"지원하지 않는 TTS 엔진입니다: {selection.engine}")


def _convert_segment(selection: ProviderSelection, raw: Path, output: Path, slot: float) -> None:
    if selection.engine == "edge":
        audio_mod.convert_to_timeline_wav(raw, output, max_duration=slot)
        return
    # Supertonic already applies the requested rate while generating.
    speed = 1.0 if selection.engine == "supertonic-3" else _rate_multiplier(selection.rate)
    _convert_local_wav(raw, output, slot, speed)


async def synthesize_timeline_with_provider(
    cues: list[Cue],
    output: Path,
    selection: ProviderSelection,
    models_root: Path,
    keep_segments: bool = False,
    progress: ProgressCallback | None = None,
) -> None:
    """Create the dub. Finished lines survive a failure, so running it again resumes."""
    audio_mod.require_ffmpeg()
    if not cues:
        raise ValueError("At least one subtitle cue is required")
    report = progress or audio_mod.report_progress

    model = None
    if selection.engine != "edge":
        model = resolve_model(models_root, selection.model_id)
        if model.provider != selection.engine:
            raise RuntimeError("선택한 TTS 엔진과 모델 정보가 일치하지 않습니다.")

    output.parent.mkdir(parents=True, exist_ok=True)
    cache_dir = _segment_cache_dir(output)
    cache_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".mp3" if selection.engine == "edge" else ".wav"
    total = len(cues)
    speech: list[tuple[Cue, Path, float]] = []
    failures: list[tuple[Cue, Exception]] = []
    consecutive_failures = 0

    report("TTS 생성", 0, total)
    for index, cue in enumerate(cues):
        next_start = cues[index + 1].start if index + 1 < total else cue.end
        slot = max(0.15, next_start - cue.start)
        if _has_speech(cue.text):
            segment = cache_dir / f"{_segment_key(selection, cue.text)}{suffix}"
            if not segment.is_file():
                partial = segment.with_name(f"partial-{segment.name}")
                try:
                    await _generate_segment(selection, model, cue.text, partial)
                    os.replace(partial, segment)
                    consecutive_failures = 0
                except Exception as exc:
                    partial.unlink(missing_ok=True)
                    failures.append((cue, exc))
                    consecutive_failures += 1
                    if model is not None or consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                        break
                    continue
            speech.append((cue, segment, slot))
        report("TTS 생성", index + 1, total)

    if failures:
        cue, error = failures[0]
        raise RuntimeError(
            f"음성을 만들지 못한 구간이 있습니다 ({len(failures)}개, 처음 구간 {_clock(cue.start)} "
            f"'{cue.text[:30]}'): {error}. 완성된 {len(speech)}개 구간은 저장했습니다. "
            "같은 설정으로 다시 실행하면 이어서 만듭니다."
        ) from error

    with tempfile.TemporaryDirectory(prefix="lecture-dub-") as temp_name:
        temp_dir = Path(temp_name)
        with wave.open(str(output), "wb") as target:
            target.setnchannels(audio_mod.CHANNELS)
            target.setsampwidth(audio_mod.SAMPLE_WIDTH)
            target.setframerate(audio_mod.SAMPLE_RATE)
            cursor = 0.0
            report("WAV 조립", 0, max(1, len(speech)))
            for index, (cue, segment, slot) in enumerate(speech):
                wav_path = temp_dir / f"{index:05d}.wav"
                await asyncio.to_thread(_convert_segment, selection, segment, wav_path, slot)
                if cue.start > cursor:
                    audio_mod.write_silence(target, cue.start - cursor)
                    cursor = cue.start
                cursor += audio_mod.append_wav(target, wav_path)
                if not keep_segments:
                    wav_path.unlink()
                report("WAV 조립", index + 1, len(speech))
            target.writeframes(b"")

        if keep_segments:
            segment_dir = output.with_suffix("").with_name(output.stem + "-segments")
            if segment_dir.exists():
                shutil.rmtree(segment_dir)
            shutil.copytree(temp_dir, segment_dir)

    shutil.rmtree(cache_dir, ignore_errors=True)


async def preview_with_provider(
    text: str,
    output: Path,
    selection: ProviderSelection,
    models_root: Path,
) -> None:
    model = None
    if selection.engine != "edge":
        model = resolve_model(models_root, selection.model_id)

    if selection.engine == "edge":
        await _edge_generate(text, output, selection.voice, selection.rate)
    elif selection.engine == "qwen3-tts":
        assert model is not None
        await _qwen_generate(model, text, output, selection.voice)
    elif selection.engine == "supertonic-3":
        assert model is not None
        await _supertonic_generate(model, text, output, selection.voice, selection.rate)
    elif selection.engine == "fish-s2-pro":
        assert model is not None
        await _fish_generate(model, text, output)
    else:
        raise RuntimeError(f"지원하지 않는 TTS 엔진입니다: {selection.engine}")
