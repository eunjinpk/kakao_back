"""
오퍼레이터 세션 하나의 AI 파이프라인.

  PCM 오디오 ─▶ STT ─▶ transcript 이벤트 (오퍼레이터 화면 실시간 자막, id 부여)
                   └▶ (확정 문장) 텍스트 버퍼(최근 N초) ─▶ LLM 분류
                        └▶ intent 가 추천 대상이면 suggestion 이벤트
                           (추천 1건 = 카드 1장, 그 상황의 첫 템플릿 1개, 10분 뒤 소멸)
                           지연·인터미션·중단은 멘트 속 시간(minutes, target_time)도 같이 보낸다
                   └▶ 추천 뒤 90초 안에 같은 상황의 시간 멘트가 이어지면
                      같은 suggestion_id 로 시간만 고쳐서 다시 보낸다 (revision +1)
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
from app.ai.timeparse import TimeInfo, extract_time

log = logging.getLogger("safeq.ai.pipeline")

# 인식이 불확실한 부분 표시. 자막에는 그대로 보여주고, 분류할 때는 뺀다.
UNCLEAR_MARK = "[음성 불분명]"

# 멘트 속 시간을 읽는 상황 (공연 지연 · 인터미션 · 일시 중단)
TIME_INTENTS = ("DELAY", "INTERMISSION", "PAUSE")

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
        wall: Callable[[], datetime] | None = None,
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
        self._wall = wall or (lambda: datetime.now(timezone.utc))   # 실제 시각 (오전/오후 판단)
        self._last_suggested: dict[str, float] = {}
        self._classify_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._wav: wave.Wave_write | None = None
        self.mic_on = True                    # 상단 바 수음 토글 (OP-06-B)
        self._transcript_seq = 0              # transcript.id (연결마다 1부터)
        self._suggestion_seq = 0              # suggestion_id
        self._buffer_ids: list[int] = []      # 버퍼에 들어 있는 확정 문장들의 transcript id
        self._last_ai_failed: float | None = None
        # 시간 갱신을 기다리는 최근 추천 (지연·인터미션·중단만)
        self._time_open: dict[str, Any] | None = None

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
        await self._maybe_update_time(clean)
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
            if self._open_time_for(intent) is not None:
                # 방금 보낸 카드의 이어지는 멘트다. 새 카드 대신 시간만 갱신한다 (_maybe_update_time)
                return None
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

            # 분류하는 동안 들어온 문장까지 포함해서 시간을 읽는다
            # (예: "공연이 지연되었습니다" → 분류 중에 "지연 시간은 5분입니다")
            info = TimeInfo()
            if intent in TIME_INTENTS:
                info = extract_time(self.buffer.text() or window, now=self._wall())

            payload: dict[str, Any] = {
                "type": "suggestion",
                "suggestion_id": f"s-{self._suggestion_seq}",
                "intent_type": intent,
                "stt_text": window,                 # 카드의 "인식 근거"
                "source_transcript_id": source_id,  # 로그에서 노란색으로 강조할 줄
                "template": _pick_template(templates, info),
                "ts": iso_z(sent_at),
                "expires_at": iso_z(sent_at + timedelta(seconds=config.SUGGESTION_TTL_SEC)),
                **info.as_fields(),                 # minutes, target_time, time_source, time_text
                "revision": 0,
            }
            self.buffer.clear()  # 같은 문장으로 다시 추천하지 않도록
            self._buffer_ids = []
            if intent in TIME_INTENTS:
                self._time_open = {"at": now, "intent": intent, "payload": payload,
                                   "templates": templates, "info": info}
            else:
                self._time_open = None   # 다른 상황이 끼어들면 앞 카드의 시간 갱신은 끝
            await self.send(payload)
            return payload

    # ── 이어지는 시간 멘트 ───────────────────────────────────────────
    def _open_time_for(self, intent: str | None = None) -> dict | None:
        """시간 갱신을 기다리는 추천. 90초(SUGGESTION_UPDATE_WINDOW_SEC)가 지나면 닫는다."""
        o = self._time_open
        if o is None:
            return None
        if self._clock() - o["at"] > config.SUGGESTION_UPDATE_WINDOW_SEC:
            self._time_open = None
            return None
        if intent is not None and o["intent"] != intent:
            return None
        return o

    async def _maybe_update_time(self, sentence: str) -> dict | None:
        """
        "공연이 지연되었습니다" → (3초 뒤) "지연 시간은 5분입니다" 처럼
        추천 뒤에 시간 멘트가 따로 나오면 같은 suggestion_id 로 다시 보낸다.
        프론트는 같은 id 면 카드 내용을 덮어쓴다. ts·expires_at 은 처음 값 그대로.
        """
        o = self._open_time_for()
        if o is None:
            return None
        new = extract_time(sentence, now=self._wall())
        if not new.found:
            return None
        old: TimeInfo = o["info"]
        merged = TimeInfo(
            minutes=new.minutes if new.minutes is not None else old.minutes,
            target_time=new.target_time if new.target_time is not None else old.target_time,
            time_text=" … ".join(t for t in (old.time_text, new.time_text) if t),
        )
        if (merged.minutes, merged.target_time) == (old.minutes, old.target_time):
            return None   # 같은 내용을 또 말한 것
        o["info"] = merged
        payload = dict(o["payload"])
        payload.update(merged.as_fields())
        payload["template"] = _pick_template(o["templates"], merged)
        payload["revision"] = payload.get("revision", 0) + 1
        o["payload"] = payload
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


def iso_z(dt: datetime) -> str:
    """UTC 시각을 '2026-12-06T08:30:00.123456Z' 형식으로 (공지 API 의 created_at 과 같은 모양)."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def _now_iso() -> str:
    return iso_z(datetime.now(timezone.utc))


def _pick_template(templates: list[dict], info: TimeInfo) -> dict:
    """
    카드에 올릴 템플릿. 기본은 sort_order 첫 번째.
    일시 중단처럼 '재개 시각' 문구가 따로 있는 상황은, 멘트에서 시각·분 수를 읽었으면
    {end_time} 이 들어 있는 템플릿(SHOW_PAUSE_RESUME)을 올린다.
    """
    first = templates[0]
    if info.found and "{end_time}" not in (first.get("text_easy") or ""):
        for t in templates[1:]:
            if "{end_time}" in (t.get("text_easy") or ""):
                return t
    return first
