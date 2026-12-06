"""
쉬운 글 요약 · 번역 (개발자 B) — POST /api/ai/easy-text, /api/ai/translate 의 실제 처리.

결과는 오퍼레이터 화면의 입력 칸을 채우는 용도다. 오퍼레이터가 확인·수정한 뒤 송출하므로
여기서는 관객에게 아무것도 보내지 않는다.

  LLM_PROVIDER=openai → GPT-4o-mini
  LLM_PROVIDER=mock   → 키 없이 프론트 개발용 (easy-text 는 원문 그대로, 번역은 "[EN] 원문")

자리표시자 {minutes} / {end_time} 은 송출할 때 값으로 바뀌므로 결과에 그대로 남아야 한다.
빠지면 실패(TextGenError)로 처리한다.
"""
import json
import logging
import re

from app.ai import config

log = logging.getLogger("safeq.ai.textgen")

LANGS = ("en", "zh", "ja")
PLACEHOLDER_RE = re.compile(r"\{(minutes|end_time)\}")

EASY_PROMPT = """너는 공연장 안내 문구를 '쉬운 한국어'로 바꾸는 도우미다.
청각장애인·외국인·어린이도 한눈에 이해하도록, 관객 화면에 큰 글씨로 띄울 짧은 문구를 만든다.

규칙
- 한 문장 안팎, 30자 이내를 목표로. 관객이 해야 할 행동을 중심으로.
- 존댓말 해요체. 어려운 한자어·수식어·인사말은 뺀다.
- 원문에 없는 사실(시간, 장소, 이유 등)을 만들지 않는다.
- {minutes}, {end_time} 같은 자리표시자는 글자 그대로 남긴다.
- 입력에 줄바꿈이 있으면 같은 줄 구성을 유지한다 (줄마다 바꾸고, 빈 줄로 나뉜 화면 수도 그대로).
- JSON 으로만 답한다: {"text_easy": "..."}"""

TRANSLATE_PROMPT = """너는 공연장 안내 문구 번역가다. 입력은 관객 화면에 띄울 짧은 한국어 문구다.

규칙
- 요청한 언어로만 번역한다. en=영어, zh=중국어 간체, ja=일본어.
- 뜻을 바꾸거나 내용을 더하지 않는다. 짧고 쉬운 표현으로.
- {minutes}, {end_time} 같은 자리표시자는 글자 그대로 남긴다.
- 줄바꿈(\\n)과 빈 줄(\\n\\n)은 입력과 같은 위치에 그대로 둔다. 줄 수를 늘리거나 합치지 않는다.
  (빈 줄로 나뉜 덩어리는 관객 화면에서 5초마다 넘어가는 서로 다른 화면이다)
- JSON 으로만 답한다. 키는 요청한 언어 코드: 예) {"en": "...", "zh": "...", "ja": "..."}"""


class TextGenError(Exception):
    """AI 호출 실패·시간 초과·키 없음·형식 오류 → 라우터가 503 ai_unavailable 로 바꾼다."""


def placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER_RE.findall(text or ""))


def _line_shape(text: str) -> list[int]:
    """빈 줄로 나뉜 화면마다 줄 수. '가↵나↵↵다' → [2, 1]"""
    return [len(block.split("\n")) for block in (text or "").strip().split("\n\n")]


def _keep_lines(src: str, out: str) -> str:
    """
    번역 결과의 줄 구성을 입력에 맞춘다.
    화면 수(빈 줄로 나뉜 덩어리)가 다르면 실패로 본다 — 관람 예절 순환 화면이 깨지기 때문.
    줄 끝 공백, Windows 줄바꿈(\r\n) 정도는 정리한다.
    """
    out = out.replace("\r\n", "\n").replace("\\n", "\n")
    out = "\n".join(line.rstrip() for line in out.split("\n")).strip()
    if "\n" in src and len(_line_shape(src)) != len(_line_shape(out)):
        raise TextGenError("줄 구성이 입력과 다릅니다 (빈 줄로 나뉜 화면 수 불일치)")
    return out


def _check_placeholders(src: str, out: str) -> None:
    missing = placeholders(src) - placeholders(out)
    if missing:
        raise TextGenError(f"자리표시자 누락: {sorted(missing)}")


# ── 구현 ─────────────────────────────────────────────────────────────
class MockTextGen:
    provider = "mock"

    async def easy_text(self, text: str) -> str:
        return text

    async def translate(self, text: str, targets: list[str]) -> dict[str, str]:
        return {lang: f"[{lang.upper()}] {text}" for lang in targets}


class OpenAITextGen:
    provider = "openai"

    def __init__(self, api_key: str | None = None, model: str | None = None,
                 timeout: float | None = None, client=None):
        if client is None:
            key = api_key or config.OPENAI_API_KEY
            if not key:
                raise TextGenError("OPENAI_API_KEY 가 비어 있습니다 (.env 확인)")
            from openai import AsyncOpenAI

            client = AsyncOpenAI(api_key=key)
        self.client = client
        self.model = model or config.LLM_MODEL
        # 번역 3개 언어는 분류보다 길게 걸릴 수 있어 여유를 둔다
        self.timeout = timeout or max(config.LLM_TIMEOUT_SEC, 10)

    async def _ask(self, system: str, user: str) -> dict:
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                **config.llm_params(300, self.model),
                response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                timeout=self.timeout,
            )
            data = json.loads(resp.choices[0].message.content or "")
        except Exception as e:
            log.warning("LLM 호출 실패: %s", e)
            raise TextGenError(str(e)) from e
        if not isinstance(data, dict):
            raise TextGenError("JSON 객체가 아닙니다")
        return data

    async def easy_text(self, text: str) -> str:
        data = await self._ask(EASY_PROMPT, text)
        out = str(data.get("text_easy") or "").strip()
        if not out:
            raise TextGenError("text_easy 가 비어 있습니다")
        out = _keep_lines(text, out)
        _check_placeholders(text, out)
        return out

    async def translate(self, text: str, targets: list[str]) -> dict[str, str]:
        data = await self._ask(TRANSLATE_PROMPT, f"요청 언어: {', '.join(targets)}\n문구: {text}")
        result = {}
        for lang in targets:
            out = str(data.get(lang) or "").strip()
            if not out:
                raise TextGenError(f"{lang} 번역이 비어 있습니다")
            out = _keep_lines(text, out)
            _check_placeholders(text, out)
            result[lang] = out
        return result


def make_textgen(provider: str | None = None):
    provider = (provider or config.LLM_PROVIDER).strip().lower()
    if provider == "openai":
        return OpenAITextGen()
    if provider == "mock":
        return MockTextGen()
    raise TextGenError(f"알 수 없는 LLM_PROVIDER: {provider}")
