"""
AI 파이프라인 설정. 전부 .env 로 바꿀 수 있다 (.env.example 참고).
"""
import os

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv 가 없어도 동작
    pass


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


# ── STT ──────────────────────────────────────────────────────────────
# clova: CLOVA Speech 실시간 스트리밍 (gRPC)
# mock : 키 없이 개발할 때. 오디오가 일정량 들어오면 샘플 문장을 transcript 로 낸다
STT_PROVIDER = os.getenv("STT_PROVIDER", "mock").strip().lower()

CLOVA_SECRET_KEY = os.getenv("CLOVA_SECRET_KEY", "")
CLOVA_HOST = os.getenv("CLOVA_HOST", "clovaspeech-gw.ncloud.com:50051")
CLOVA_LANGUAGE = os.getenv("CLOVA_LANGUAGE", "ko")
# 문장 끊기 기준 (ms). 짧을수록 transcript 가 자주, 빨리 온다
CLOVA_GAP_THRESHOLD_MS = _int("CLOVA_GAP_THRESHOLD_MS", 600)
CLOVA_DURATION_THRESHOLD_MS = _int("CLOVA_DURATION_THRESHOLD_MS", 6000)

# 오디오가 이 시간(초) 동안 안 들어오면 CLOVA 연결을 닫는다 (권장사항: 유휴 커넥션 정리)
STT_IDLE_TIMEOUT_SEC = _int("STT_IDLE_TIMEOUT_SEC", 30)

# mock STT: 몇 초 분량의 오디오마다 문장 하나를 낼지
MOCK_STT_EVERY_SEC = float(os.getenv("MOCK_STT_EVERY_SEC", "3"))

# ── 오디오 형식 (피드백 #2: 16kHz mono PCM16) ──────────────────────────
SAMPLE_RATE = 16000
CHANNELS = 1
BYTES_PER_SAMPLE = 2
BYTES_PER_SEC = SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE  # 32,000

# 공연 녹음 금지 원칙: 기본값 False. 로컬 디버깅 때만 켠다 (tmp/recordings/*.wav)
DEBUG_SAVE_AUDIO = _bool("DEBUG_SAVE_AUDIO", False)

# ── LLM ──────────────────────────────────────────────────────────────
# openai: GPT-4o-mini
# mock  : 키 없이 개발할 때. 키워드 규칙으로 분류
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "mock").strip().lower()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "") or os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
LLM_TIMEOUT_SEC = float(os.getenv("LLM_TIMEOUT_SEC", "5"))
# GPT-5 계열(추론 모델)만: none | minimal | low | medium. 비우면 모델 기본값
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "").strip().lower()


def llm_params(max_tokens: int, model: str | None = None) -> dict:
    """
    chat.completions 옵션을 모델에 맞춰 만든다.
    GPT-5·6 계열(o 시리즈 포함)은 temperature=0 과 max_tokens 를 받지 않고,
    출력 한도에 추론 토큰까지 포함되므로 한도를 넉넉히 준다.
    """
    name = (model or LLM_MODEL).lower().split("/")[-1]
    if name.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
        params = {"max_completion_tokens": max(max_tokens * 20, 2000)}
        if LLM_REASONING_EFFORT:
            params["reasoning_effort"] = LLM_REASONING_EFFORT
        return params
    return {"temperature": 0, "max_tokens": max_tokens}

# ── 버퍼 / 추천 ──────────────────────────────────────────────────────
BUFFER_WINDOW_SEC = _int("BUFFER_WINDOW_SEC", 10)
# 같은 intent 추천을 이 시간(초) 동안 다시 보내지 않는다 (팝업 도배 방지)
SUGGEST_COOLDOWN_SEC = _int("SUGGEST_COOLDOWN_SEC", 30)

# ── 11/25 확정본 (v1.0) ──────────────────────────────────────────────
# 추천 카드가 화면에 남아 있는 시간(초). 지나면 프론트가 카드를 지운다 (OP-02 "N분 후 사라짐")
SUGGESTION_TTL_SEC = _int("SUGGESTION_TTL_SEC", 600)   # 12/6 QA: 10분
# 추천 뒤 이 시간(초) 안에 같은 상황의 시간 멘트가 나오면 같은 suggestion_id 로 시간만 갱신한다
SUGGESTION_UPDATE_WINDOW_SEC = _int("SUGGESTION_UPDATE_WINDOW_SEC", 90)
# AI_FAILED 를 이 시간(초) 안에 다시 보내지 않는다 (네트워크 장애 때 에러 도배 방지)
AI_FAILED_COOLDOWN_SEC = _int("AI_FAILED_COOLDOWN_SEC", 30)
# 수신 기기 수(audience_count)를 확인하는 주기(초). 바뀌었을 때만 보낸다
AUDIENCE_COUNT_INTERVAL_SEC = float(os.getenv("AUDIENCE_COUNT_INTERVAL_SEC", "2"))
# CLOVA 응답에 confidence 가 있고 이 값보다 낮으면 [음성 불분명] 으로 표시
CLOVA_UNCLEAR_CONFIDENCE = float(os.getenv("CLOVA_UNCLEAR_CONFIDENCE", "0.5"))
# 쉬운 글·번역 API 입력 최대 길이
AI_TEXT_MAX_CHARS = _int("AI_TEXT_MAX_CHARS", 500)
