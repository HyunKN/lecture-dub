from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from lecture_dub import translate
from lecture_dub.subtitles import Cue, load_vtt
from lecture_dub.translate import BadReply, TranslationError, Translator


class FakeTranslator:
    provider_id = "fake"
    model = "fake"

    def __init__(self, answer) -> None:
        self.answer = answer
        self.requests: list[dict] = []

    def ask(self, payload: dict, *_args) -> str:
        self.requests.append(payload)
        items = [{"id": i["id"], "text": self.answer(i)} for i in payload["items"]]
        return json.dumps({"items": [i for i in items if i["text"] is not None]}, ensure_ascii=False)


def make_vtt(folder: Path, count: int, name: str = "강의 [aaaaaaaaaaa].en-orig.vtt") -> Path:
    path = folder / name
    translate.write_vtt(
        [Cue(i * 3.0, i * 3.0 + 3, f"This is sentence number {i}") for i in range(count)], path
    )
    return path


def test_translation_keeps_count_and_timecodes(tmp_path: Path) -> None:
    source = make_vtt(tmp_path, 65)
    fake = FakeTranslator(lambda item: f"{item['id']}번 <문장> & 끝이에요")
    report = translate.translate_vtt(source, tmp_path / "ko", fake, translate.parse_notes("attention = 어텐션"))

    assert report.path.name == "강의 [aaaaaaaaaaa].ko.vtt"
    assert report.warnings == []
    assert len(fake.requests) == 3
    assert fake.requests[0]["glossary"] == {"attention": "어텐션"}
    assert fake.requests[1]["context"][-1]["translation"].startswith("29번")
    english, korean = load_vtt(source), load_vtt(report.path)
    assert [(c.start, c.end) for c in korean] == [(c.start, c.end) for c in english]
    assert "& 끝이에요" in korean[0].text


def test_existing_translation_is_not_overwritten(tmp_path: Path) -> None:
    source = make_vtt(tmp_path, 1)
    fake = FakeTranslator(lambda _item: "문장이에요")
    first = translate.translate_vtt(source, tmp_path, fake).path
    first.write_text("손으로 고침", encoding="utf-8")
    second = translate.translate_vtt(source, tmp_path, fake).path
    assert first != second
    assert first.read_text(encoding="utf-8") == "손으로 고침"


def test_only_problem_lines_are_sent_again(tmp_path: Path) -> None:
    def answer(item):
        if "problem" in item:
            return "고친 문장이에요"
        return {1: "아주 " * 40, 2: None, 3: "This is still English text"}.get(item["id"], "문장이에요")

    fake = FakeTranslator(answer)
    report = translate.translate_vtt(make_vtt(tmp_path, 5), tmp_path, fake)
    assert [item["id"] for item in fake.requests[1]["items"]] == [1, 2, 3]
    assert "너무 김" in fake.requests[1]["items"][0]["problem"]
    assert report.warnings == []


def test_line_that_stays_long_is_reported(tmp_path: Path) -> None:
    fake = FakeTranslator(lambda _item: "가" * 60)
    report = translate.translate_vtt(make_vtt(tmp_path, 1), tmp_path, fake)
    assert len(fake.requests) == 1 + translate.FIX_ROUNDS
    assert "너무 김" in report.warnings[0]


def test_failure_keeps_finished_batches_and_resumes(tmp_path: Path) -> None:
    source = make_vtt(tmp_path, 40)
    fake = FakeTranslator(lambda _item: "문장이에요")
    original = fake.ask

    def broken(payload):
        if payload["items"][0]["id"] >= 30:
            raise TranslationError("연결 끊김")
        return original(payload)

    fake.ask = broken
    with pytest.raises(TranslationError, match="30/40"):
        translate.translate_vtt(source, tmp_path, fake)
    fake.ask = original
    fake.requests.clear()
    assert translate.translate_vtt(source, tmp_path, fake).cue_count == 40
    assert [request["items"][0]["id"] for request in fake.requests] == [30]


def test_line_never_translated_is_an_error(tmp_path: Path) -> None:
    fake = FakeTranslator(lambda item: None if item["id"] == 1 else "문장이에요")
    with pytest.raises(TranslationError, match="1개.*00:00:03"):
        translate.translate_vtt(make_vtt(tmp_path, 3), tmp_path, fake)
    assert not list(tmp_path.glob("*.ko.vtt"))


def test_rolling_captions_are_cleaned_and_normal_captions_kept() -> None:
    rolling = [
        Cue(0, 2, "welcome to the class today"),
        Cue(2, 2.01, "welcome to the class today"),
        Cue(2.01, 4, "welcome to the class today we will study attention"),
        Cue(4, 4.01, "we will study attention"),
        Cue(4.01, 6, "we will study attention and transformers"),
    ]
    assert [c.text for c in translate.remove_rolling_duplicates(rolling)] == [
        "welcome to the class today", "we will study attention", "and transformers",
    ]
    normal = [Cue(0, 1, "I think that is"), Cue(1, 2, "I think that is fine"), Cue(2, 3, "Next"),
              Cue(3, 4, "one two"), Cue(4, 5, "three four"), Cue(5, 6, "five six")]
    assert translate.remove_rolling_duplicates(normal) == normal


def test_check_reports_missing_and_shifted_lines() -> None:
    english = [Cue(i * 3.0, i * 3.0 + 3, f"This is sentence number {i}") for i in range(3)]
    korean = [Cue(0, 3, "문장이에요"), Cue(3.5, 6, "문장이에요")]
    text = "\n".join(translate.check_translation(english, korean))
    assert "영어 3개, 한국어 2개" in text
    assert "없는 시작 시각: 1개" in text
    assert "빠진 구간: 2개" in text


def test_parse_reply_and_glossary() -> None:
    assert translate.parse_reply('```json\n{"items":[{"id":"1","text":"가\\n나"}]}\n```') == {1: "가 나"}
    with pytest.raises(BadReply):
        translate.parse_reply("죄송합니다")
    assert translate.parse_notes("a = 가\n잘못된 줄\nb=나").terms == {
        "a": translate.Term("가", "가"), "b": translate.Term("나", "나"),
    }


@pytest.fixture
def api():
    """A local HTTP server standing in for the translation services."""
    seen: list[tuple[str, dict, dict]] = []
    replies: list[tuple[int, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, body: dict) -> None:
            seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            status, payload = replies.pop(0)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._reply({})

        def do_POST(self):
            self._reply(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen, replies
    server.shutdown()


def test_compatible_provider_retries_then_answers(api, monkeypatch) -> None:
    url, seen, replies = api
    monkeypatch.setitem(translate.PROVIDERS, "openai", translate.Provider("OpenAI", url, "OPENAI_API_KEY"))
    monkeypatch.setattr(translate.time, "sleep", lambda _seconds: None)
    replies += [(429, {}), (200, {"choices": [{"message": {"content": "답"}, "finish_reason": "stop"}]})]
    assert Translator("openai", "m", "secret").ask({"items": []}) == "답"
    assert seen[-1][0] == "/chat/completions"
    assert seen[-1][1]["authorization"] == "Bearer secret"

    replies.append((401, {"error": "bad key"}))
    with pytest.raises(TranslationError, match="API 키"):
        Translator("openai", "m", "secret").ask({"items": []})

    replies.append((200, {"data": [{"id": "models/b"}, {"id": "a"}]}))
    assert Translator("openai", api_key="secret").list_models() == ["a", "b"]


def _claude_message(stop_reason: str) -> dict:
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
        "content": [{"type": "text", "text": "답"}], "stop_reason": stop_reason,
        "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def test_claude_provider_request_and_refusal(api, monkeypatch) -> None:
    url, seen, replies = api
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    replies += [(200, _claude_message("end_turn")), (200, _claude_message("refusal"))]
    translator = Translator("claude", api_key="secret")
    assert translator.ask({"items": []}) == "답"
    path, headers, body = seen[-1]
    assert path.startswith("/v1/messages")
    assert "secret" in (headers.get("x-api-key") or headers["authorization"])
    assert body["model"] == "claude-opus-5-6"
    assert body["fallbacks"] == "default"
    assert body["output_config"]["format"]["type"] == "json_schema"
    with pytest.raises(BadReply, match="refusal"):
        translator.ask({"items": []})

    replies.append((401, {"type": "error", "error": {"type": "authentication_error", "message": "bad"}}))
    with pytest.raises(TranslationError, match="API 키"):
        translator.ask({"items": []})


def test_missing_key_is_explained(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(TranslationError, match="OPENAI_API_KEY"):
        Translator("openai", "m")


GLOSSARY = translate.parse_notes(
    "LLM = LLM | 엘엘엠\nTransformer = Transformer | 트랜스포머\nIT = IT | 아이티\noverfitting = 과적합"
)


def test_readings_replace_only_whole_terms() -> None:
    assert translate.to_speech("LLM은 transformer예요. vLLM, LLMs, it, IT", GLOSSARY) == (
        "엘엘엠은 트랜스포머예요. vLLM, LLMs, it, 아이티"
    )


def test_caption_and_reading_files_are_separate(tmp_path: Path) -> None:
    fake = FakeTranslator(lambda _item: "LLM을 배워요")
    report = translate.translate_vtt(make_vtt(tmp_path, 1), tmp_path, fake, GLOSSARY)
    assert fake.requests[0]["glossary"]["LLM"] == "LLM"
    assert load_vtt(report.path)[0].text == "LLM을 배워요"
    assert load_vtt(report.speech_path)[0].text == "엘엘엠을 배워요"
    assert report.speech_path.name == "강의 [aaaaaaaaaaa].tts.ko.vtt"


def test_corrections_fix_the_source_before_translation(tmp_path: Path) -> None:
    source = tmp_path / "a.en.vtt"
    translate.write_vtt([Cue(0, 3, "Apply the Soft marks function"), Cue(3, 6, "soft marksman here")], source)
    fake = FakeTranslator(lambda _item: "문장이에요")
    notes = translate.parse_notes("soft marks → softmax\nbias = 편향\nbias = 바이어스")
    translate.translate_vtt(source, tmp_path, fake, notes)
    request = fake.requests[0]
    assert [item["text"] for item in request["items"]] == ["Apply the softmax function", "soft marksman here"]
    assert request["corrections"] == {"soft marks": "softmax"}
    assert request["glossary"] == {"bias": "바이어스"}


def test_review_keeps_valid_new_findings_with_time(tmp_path: Path) -> None:
    def finding(kind, source, corrected="", caption="", speech="", sure=True):
        return dict(kind=kind, source=source, corrected=corrected, caption=caption,
                    speech=speech, reason="이유", sure=sure)

    replies = [
        "읽을 수 없는 답",
        json.dumps({"findings": [
            finding("misheard", "soft marks", corrected="softmax"),
            finding("term", "LLM", caption="LLM", speech="엘엘엠"),
            finding("ambiguous", "bias", caption="편향", speech="바이어스", sure=False),
            finding("misheard", "layer", corrected="player", sure=False),
            finding("idiom", "and the", caption="그리고", speech="그리고", sure=False),
            finding("term", "overfitting", caption="다른 번역", speech="다른 번역"),
            finding("term", "diffusion", caption="디퓨전", speech="디퓨전"),
            finding("idiom", "the", caption="a|b"),
            finding("unknown", "the", caption="그"),
        ]}),
    ]

    class Reviewer(FakeTranslator):
        def ask(self, payload, *_args):
            self.requests.append(payload)
            return replies.pop(0)

    source = tmp_path / "a.en.vtt"
    translate.write_vtt(
        [Cue(0, 3, "An LLM is overfitting the"), Cue(3, 6, "bias and the soft"), Cue(6, 9, "marks layer")], source
    )
    fake = Reviewer(None)
    found = translate.review_subtitles(source, fake, translate.parse_notes("Overfitting = 과적합"))
    assert [(item.line, item.time, item.sure) for item in found] == [
        ("soft marks -> softmax", "00:00:03", True),
        ("LLM = LLM | 엘엘엠", "00:00:00", True),
        ("bias = bias | 바이어스", "00:00:03", False),
    ]
    assert fake.requests[0]["known"] == ["Overfitting"]
