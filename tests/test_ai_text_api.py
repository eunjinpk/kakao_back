"""
쉬운 글·번역 API 테스트 (외부 API 없음: mock 모드 + 가짜 OpenAI 클라이언트)

    pytest -q tests/test_ai_text_api.py
"""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.ai import config
from app.ai.textgen import OpenAITextGen, TextGenError


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    from app.main import app

    with TestClient(app) as c:
        yield c


def test_easy_text_mock(client):
    r = client.post("/api/ai/easy-text", json={"text": "관객 여러분, 잠시 10분간 쉬어가겠습니다."})
    assert r.status_code == 200
    assert r.json() == {"text_easy": "관객 여러분, 잠시 10분간 쉬어가겠습니다."}


def test_translate_mock_all_and_targets(client):
    r = client.post("/api/ai/translate", json={"text_easy": "{minutes}분 휴식 · 2부 {end_time} 시작"})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"text_en", "text_zh", "text_ja"}
    assert "{minutes}" in body["text_en"] and "{end_time}" in body["text_ja"]

    r = client.post("/api/ai/translate", json={"text_easy": "휴대폰을 꺼 주세요.", "targets": ["ja"]})
    assert r.json() == {"text_ja": "[JA] 휴대폰을 꺼 주세요."}


@pytest.mark.parametrize("path,body,code", [
    ("/api/ai/easy-text", {"text": "  "}, "text_required"),
    ("/api/ai/easy-text", {"text": "가" * 501}, "text_too_long"),
    ("/api/ai/translate", {"text_easy": ""}, "text_required"),
    ("/api/ai/translate", {"text_easy": "안녕", "targets": ["fr"]}, "bad_target"),
])
def test_validation_errors(client, path, body, code):
    r = client.post(path, json=body)
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == code


def test_openai_without_key_is_503(client, monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    r = client.post("/api/ai/easy-text", json={"text": "안내 문장"})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "ai_unavailable"


# ── GPT 응답 처리 (가짜 클라이언트) ─────────────────────────────────
class _FakeClient:
    def __init__(self, content=None, exc=None):
        self.content, self.exc, self.calls = content, exc, []
        outer = self

        class _Completions:
            async def create(self, **kw):
                outer.calls.append(kw)
                if outer.exc:
                    raise outer.exc

                class M:
                    message = type("X", (), {"content": outer.content})

                return type("R", (), {"choices": [M]})

        self.chat = type("C", (), {"completions": _Completions()})


def test_openai_easy_text_ok():
    gen = OpenAITextGen(client=_FakeClient(json.dumps({"text_easy": "{minutes}분 대기 (무대 점검)"})))
    assert asyncio.run(gen.easy_text("무대 점검으로 {minutes}분 멈춥니다")) == "{minutes}분 대기 (무대 점검)"


def test_openai_placeholder_dropped_is_error():
    gen = OpenAITextGen(client=_FakeClient(json.dumps({"en": "10-min break"})))
    with pytest.raises(TextGenError):
        asyncio.run(gen.translate("{minutes}분 휴식", ["en"]))


def test_openai_failure_and_bad_json_are_errors():
    with pytest.raises(TextGenError):
        asyncio.run(OpenAITextGen(client=_FakeClient(exc=TimeoutError())).easy_text("안내"))
    with pytest.raises(TextGenError):
        asyncio.run(OpenAITextGen(client=_FakeClient("not json")).easy_text("안내"))


def test_openai_translate_only_requested_langs():
    fake = _FakeClient(json.dumps({"en": "Phones off, please.", "zh": "请关机。", "ja": "電源をお切りください。"}))
    out = asyncio.run(OpenAITextGen(client=fake).translate("휴대폰을 꺼 주세요.", ["en", "ja"]))
    assert out == {"en": "Phones off, please.", "ja": "電源をお切りください。"}
    assert "en, ja" in fake.calls[0]["messages"][1]["content"]
