"""
오퍼레이터 WebSocket — 개발자 B 담당.

    ws(s)://<host>/api/ws/operator

인증 없음 (11/10 회의: 로그인 제외).

클라이언트 → 서버
  - (binary)            16kHz mono PCM16 오디오 (헤더 없음, little-endian)
  - {"type": "ping"}
  - {"type": "mic", "on": false}     상단 바 수음 토글 (OFF 면 CLOVA 연결을 바로 닫음)

서버 → 클라이언트
  - {"type": "connected", "session_id", "stt_provider", "llm_provider", "audio": {...}}
  - {"type": "transcript", "id", "text", "unclear", "is_final", "ts"}
  - {"type": "suggestion", "suggestion_id", "intent_type", "stt_text",
     "source_transcript_id", "template": {...}, "ts", "expires_at",
     "minutes", "target_time", "time_source", "time_text", "revision"}
     (같은 suggestion_id 로 다시 오면 시간 갱신 → 덮어쓰기)
  - {"type": "audience_count", "count"}   연결 직후 1번 + 바뀔 때마다
  - {"type": "error", "code", "message"}
  - {"type": "pong"}

자세한 명세: docs/WS_OPERATOR.md
"""
import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app import hub
from app.ai import config
from app.ai.pipeline import OperatorPipeline

log = logging.getLogger("safeq.operator_ws")
router = APIRouter()


@router.websocket("/ws/operator")
async def operator_socket(ws: WebSocket):
    await ws.accept()

    session_id = uuid.uuid4().hex[:12]
    send_lock = asyncio.Lock()

    async def send(msg: dict) -> None:
        async with send_lock:  # 여러 태스크(STT, 분류)가 동시에 보내도 메시지가 섞이지 않게
            await ws.send_json(msg)

    pipeline = OperatorPipeline(send=send, session_id=session_id)
    counter: asyncio.Task | None = None
    hub.add_operator(ws)
    try:
        await pipeline.start()
        await send({
            "type": "connected",
            "session_id": session_id,
            # 실제로 동작 중인 모드. 키가 없어 꺼졌으면 "disabled"
            "stt_provider": pipeline.stt.provider if pipeline.stt_enabled else "disabled",
            "llm_provider": getattr(pipeline.classifier, "provider", "unknown"),
            "audio": {"format": "pcm_s16le", "sample_rate": config.SAMPLE_RATE, "channels": config.CHANNELS},
        })
        for problem in pipeline.problems:  # 키 없음 등 → 연결은 유지, 해당 기능만 꺼짐
            await send({"type": "error", **problem})
        counter = asyncio.create_task(_watch_audience(send))

        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            data = msg.get("bytes")
            if data is not None:
                if len(data) % 2:  # PCM16 은 2바이트 단위
                    await send({"type": "error", "code": "BAD_AUDIO", "message": "PCM16 프레임 길이가 홀수입니다"})
                    continue
                try:
                    await pipeline.feed_audio(data)
                except Exception as e:
                    log.warning("STT 처리 오류: %s", e)
                    await send({"type": "error", "code": "STT_ERROR", "message": str(e)})
                continue
            await _handle_text(msg.get("text"), send, pipeline)
    except WebSocketDisconnect:
        pass
    finally:
        if counter is not None:
            counter.cancel()
        hub.remove_operator(ws)
        await pipeline.close()


async def _watch_audience(send) -> None:
    """수신 기기 수(OP-05 "수신 기기 132대"). 연결 직후 1번, 이후 바뀔 때만 보낸다."""
    last = None
    try:
        while True:
            count = hub.audience_count()
            if count != last:
                last = count
                await send({"type": "audience_count", "count": count})
            await asyncio.sleep(config.AUDIENCE_COUNT_INTERVAL_SEC)
    except asyncio.CancelledError:
        pass
    except Exception as e:  # 연결이 끊긴 뒤 보내려다 난 오류 등
        log.debug("audience_count 중단: %s", e)


async def _handle_text(text: str | None, send, pipeline: OperatorPipeline) -> None:
    try:
        body = json.loads(text or "")
    except json.JSONDecodeError:
        await send({"type": "error", "code": "BAD_JSON", "message": "JSON 텍스트만 받습니다"})
        return
    kind = body.get("type") if isinstance(body, dict) else None
    if kind == "ping":
        await send({"type": "pong"})
    elif kind == "mic":
        on = body.get("on")
        if not isinstance(on, bool):
            await send({"type": "error", "code": "BAD_JSON", "message": "mic 의 on 은 true/false 여야 합니다"})
            return
        await pipeline.set_mic(on)
    else:
        await send({"type": "error", "code": "UNKNOWN_TYPE", "message": f"알 수 없는 type: {kind}"})
