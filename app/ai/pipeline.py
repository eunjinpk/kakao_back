"""
오퍼레이터 세션 하나의 AI 파이프라인.

  PCM 오디오 ─▶ STT ─▶ transcript 이벤트 (오퍼레이터 화면 실시간 자막, id 부여)
                   └▶ (확정 문장) 텍스트 버퍼(최근 N초) ─▶ LLM 분류
                        └▶ intent 가 추천 대상이면 suggestion 이벤트
                           (추천 1건 = 카드 1장, 그 상황의 첫 템플릿 1개, 5분 뒤 소멸)
                        └▶ LLM 호출 실패면 error AI_FAILED (30초에 한 번)

관객에게는 아무것도 보내지 않는다. 송출은 오퍼레이터가 템플릿을 골라
POST /api/notices 를 호출할 때만 일어난다 (개발자 A 영역).
"""
import asyncio
import logging
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from app.ai import config
from app.ai.buffer import TextBuffer
from app.ai.classifier import Classifier, DisabledClassifier, make_classifier
from app.ai.intents import SUGGESTABLE
from app.ai.stt import STTSession, make_stt_session

log = logging.getLogger("safeq.ai.pipeline")

# 인식이 불확실한 부분 표시. 자막에는 그대로 보여주고, 분류할 때는 뺀다.
UNCLEAR_MARK = "[음성 불분명]"

Send = Callable[[dict], Awaitable[None]]
TemplateLookup = Callable[[str], list[dict]]


def _default_template_lookup(intent: str) -> list[dict]:
    from app import store  # 개발자 A 의 저장소 (DB 로 바뀌어도 함수 이름은 유지 합의)

    return store.templates_for_intent(intent)


class OperatorPipeline:
    def __init__(
        self,
        send: Send,
        session_id: str,
        stt: STTSession | None = None,
        classifier: Classifier | None = None,
        template_lookup: TemplateLookup | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.send = send
        self.session_id = session_id
        self.stt = stt
        if stt is not None:
            stt.on_transcript = self._on_transcript  # 주입된 STT 도 콜백 연결
        self.classifier = classifier
        self.stt_enabled = False
        self.problems: list[dict] = []  # 시작 중 생긴 문제 → operator.py 가 error 이벤트로 보냄
        self.template_lookup = template_lookup or _default_template_lookup
        self.buffer = TextBuffer(config.BUFFER_WINDOW_SEC, clock=clock)
        self._clock = clock
        self._last_suggested: dict[str, float] = {}
        self._classify_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._wav: wave.Wave_write | None = None
        self.mic_on = True                    # 상단 바 수음 토글 (OP-06-B)
        self._transcript_seq = 0              # transcript.id (연결마다 1부터)
        self._suggestion_seq = 0              # suggestion_id
        self._buffer_ids: list[int] = []      # 버퍼에 들어 있는 확정 문장들의 transcript id
        self._last_ai_failed: float | None = None

    # ── 생명주기 ────────────────────────────────────────────────────
    async def start(self) -> None:
        """실패해도 예외를 던지지 않는다. 안 되는 부분만 끄고 self.problems 에 남긴다."""
        if self.classifier is None:
            try:
                self.classifier = make_classifier()
            except Exception as e:
                self.classifier = DisabledClassifier()
                self.problems.append({"code": "LLM_UNAVAILABLE", "message": str(e)})
        try:
            if self.stt is None:
                self.stt = make_stt_session(self._on_transcript)
            await self.stt.start()
            self.stt_enabled = True
        except Exception as e:
            self.stt_enabled = False
            self.problems.append({"code": "STT_UNAVAILABLE", "message": str(e)})
        if config.DEBUG_SAVE_AUDIO:
            path = Path("tmp/recordings") / f"{self.session_id}.wav"
            path.parent.mkdir(parents=True, exist_ok=True)
            self._wav = wave.open(str(path), "wb")
            self._wav.setnchannels(config.CHANNELS)
            self._wav.setsampwidth(config.BYTES_PER_SAMPLE)
            self._wav.setframerate(config.SAMPLE_RATE)
            log.warning("DEBUG_SAVE_AUDIO=on → %s 에 저장 중 (공연 중에는 끄세요)", path)

    async def feed_audio(self, pcm: bytes) -> None:
        """오디오는 메모리에서 STT 로 넘기고 버린다 (DEBUG_SAVE_AUDIO 일 때만 파일에 씀)."""
        if not self.mic_on:  # 수음 OFF 중에 늦게 도착한 프레임은 버린다
            return
        if self._wav:
            self._wav.writeframes(pcm)
        if self.stt_enabled:  # STT 를 못 쓰면 조용히 버린다 (에러는 연결 때 한 번만 알림)
            await self.stt.feed(pcm)

    async def set_mic(self, on: bool) -> None:
        """수음 토글. OFF 면 STT 연결을 바로 닫는다 (CLOVA 는 15초 단위 과금).
        ON 뒤 오디오가 오면 STT 가 알아서 다시 연다."""
        if on == self.mic_on:
            return
        self.mic_on = on
        if not on and self.stt is not None and self.stt_enabled:
            await self.stt.close()

    async def close(self) -> None:
        try:
            if self.stt is not None and self.stt_enabled:
                await self.stt.close()
        finally:
            for t in list(self._tasks):
                t.cancel()
            if self._wav:
                self._wav.close()
                self._wav = None

    # ── STT 결과 처리 ───────────────────────────────────────────────
    async def _on_transcript(self, text: str, is_final: bool) -> None:
        self._transcript_seq += 1
        tid = self._transcript_seq
        await self.send({
            "type": "transcript",
            "id": tid,
            "text": text,
            "unclear": UNCLEAR_MARK in text,
            "is_final": is_final,
            "ts": _now_iso(),
        })
        if not is_final:
            return
        clean = " ".join(text.replace(UNCLEAR_MARK, " ").split())
        if not clean:
            return
        if len(self.buffer) == 0:
            self._buffer_ids = []
        self.buffer.add(clean)
        self._buffer_ids.append(tid)
        # 분류는 오래 걸릴 수 있으니 STT 수신을 막지 않도록 태스크로 돌린다
        task = asyncio.create_task(self._classify_and_suggest())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _classify_and_suggest(self) -> dict | None:
        async with self._classify_lock:  # 순서 보장: 앞 문장 분류가 끝난 뒤 다음 분류
            window = self.buffer.text()
            if not window:
                return None
            source_id = self._buffer_ids[-1] if self._buffer_ids else None
            intent = await self.classifier.classify(window)
            log.info("분류: %s ← %r", intent, window)
            if getattr(self.classifier, "failed", False):
                await self._report_ai_failed()
                return None
            if intent not in SUGGESTABLE:
                return None
            now = self._clock()
            last = self._last_suggested.get(intent)
            if last is not None and now - last < config.SUGGEST_COOLDOWN_SEC:
                return None  # 같은 상황 추천 반복 방지
            templates = self.template_lookup(intent)
            if not templates:
                log.warning("intent %s 에 템플릿이 없습니다 (templates.json 확인)", intent)
                return None
            self._last_suggested[intent] = now
            self._suggestion_seq += 1
            sent_at = datetime.now(timezone.utc)
            payload: dict[str, Any] = {
                "type": "suggestion",
                "suggestion_id": f"s-{self._suggestion_seq}",
                "intent_type": intent,
                "stt_text": window,                 # 카드의 "인식 근거"
                "source_transcript_id": source_id,  # 로그에서 노란색으로 강조할 줄
                "template": templates[0],           # sort_order 첫 번째 = 카드에 올릴 템플릿
                "ts": sent_at.isoformat(),
                "expires_at": (sent_at + timedelta(seconds=config.SUGGESTION_TTL_SEC)).isoformat(),
            }
            self.buffer.clear()  # 같은 문장으로 다시 추천하지 않도록
            self._buffer_ids = []
            await self.send(payload)
            return payload

    async def _report_ai_failed(self) -> None:
        now = self._clock()
        if self._last_ai_failed is not None and now - self._last_ai_failed < config.AI_FAILED_COOLDOWN_SEC:
            return
        self._last_ai_failed = now
        await self.send({
            "type": "error",
            "code": "AI_FAILED",
            "message": "AI 추천을 불러오지 못했습니다. 수동 송출을 이용해 주세요.",
        })

    async def drain(self) -> None:
        """테스트용: 진행 중인 분류가 모두 끝날 때까지 기다린다."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
