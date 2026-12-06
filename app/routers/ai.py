"""
AI 문구 API — 개발자 B 담당.

    POST /api/ai/easy-text   공지 문구 → 한국어 쉬운 글 (OP-11 [쉬운 글 요약 변환])
    POST /api/ai/translate   쉬운 글 → 영어·중국어·일본어 (OP-04 정정, OP-09 템플릿, OP-11)

결과는 입력 칸을 채우는 용도이고 관객에게는 아무것도 보내지 않는다.
오류는 {"detail": {"code", "message"}} 형식 (명세서 공통 규칙).
"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.ai import config
from app.ai.textgen import LANGS, TextGenError, make_textgen

router = APIRouter(prefix="/ai", tags=["AI 문구"])


class EasyTextIn(BaseModel):
    text: str = ""


class TranslateIn(BaseModel):
    text_easy: str = ""
    targets: list[str] | None = None


def _fail(status: int, code: str, message: str):
    raise HTTPException(status_code=status, detail={"code": code, "message": message})


def _check_text(text: str) -> str:
    # 앞뒤 공백만 정리한다. 안쪽 줄바꿈·빈 줄은 그대로 (관람 예절 순환 화면 구분)
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        _fail(400, "text_required", "문장을 입력해 주세요")
    if len(text) > config.AI_TEXT_MAX_CHARS:
        _fail(400, "text_too_long", f"{config.AI_TEXT_MAX_CHARS}자까지 입력할 수 있습니다")
    return text


def _textgen():
    try:
        return make_textgen()
    except TextGenError as e:
        _fail(503, "ai_unavailable", f"AI 를 쓸 수 없습니다: {e}")


@router.post("/easy-text")
async def easy_text(body: EasyTextIn):
    text = _check_text(body.text)
    gen = _textgen()
    try:
        return {"text_easy": await gen.easy_text(text)}
    except TextGenError as e:
        _fail(503, "ai_unavailable", f"쉬운 글을 만들지 못했습니다: {e}")


@router.post("/translate")
async def translate(body: TranslateIn):
    text = _check_text(body.text_easy)
    targets = body.targets or list(LANGS)
    bad = [t for t in targets if t not in LANGS]
    if bad:
        _fail(400, "bad_target", f"지원하지 않는 언어: {bad} (en / zh / ja)")
    targets = list(dict.fromkeys(targets))  # 중복 제거, 순서 유지
    gen = _textgen()
    try:
        out = await gen.translate(text, targets)
    except TextGenError as e:
        _fail(503, "ai_unavailable", f"번역하지 못했습니다: {e}")
    return {f"text_{lang}": out[lang] for lang in targets}
