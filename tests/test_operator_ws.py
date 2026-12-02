"""
오퍼레이터 WebSocket 통합 테스트 (mock STT + 키워드 분류기, 외부 API 없음)

    pytest -q tests/test_operator_ws.py
"""
import pytest
from fastapi.testclient import TestClient

from app.ai import config


def recv(ws):
    """audience_count(수신 기기 수)는 연결 직후·변경 때 끼어들므로 건너뛰고 받는다."""
    while True:
        msg = ws.receive_json()
        if msg.get("type") != "audience_count":
            return msg


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "STT_PROVIDER", "mock")
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(config, "MOCK_STT_EVERY_SEC", 1)
    monkeypatch.setattr(config, "DEBUG_SAVE_AUDIO", False)
    from app.main import app

    with TestClient(app) as c:
        yield c


def test_connects_without_auth(client):
    """11/10 회의: 로그인 제외 → 토큰 없이 바로 연결"""
    with client.websocket_connect("/api/ws/operator") as ws:
        assert recv(ws)["type"] == "connected"


def test_connected_ping_pong_and_errors(client):
    with client.websocket_connect("/api/ws/operator") as ws:
        hello = recv(ws)
        assert hello["type"] == "connected"
        assert hello["audio"] == {"format": "pcm_s16le", "sample_rate": 16000, "channels": 1}
        assert hello["stt_provider"] == "mock"

        ws.send_json({"type": "ping"})
        assert recv(ws) == {"type": "pong"}

        ws.send_json({"type": "hello"})
        assert recv(ws)["code"] == "UNKNOWN_TYPE"

        ws.send_bytes(b"\x00\x00\x00")  # 홀수 길이
        assert recv(ws)["code"] == "BAD_AUDIO"


def test_audio_to_transcript_and_suggestion(client):
    """mock STT 문장 순서: 안내 → 촬영 금지(추천) → 인터미션(추천) → 공연 대사(NONE) → 화재(추천)"""
    with client.websocket_connect("/api/ws/operator") as ws:
        assert recv(ws)["type"] == "connected"
        one_sec = b"\x00" * config.BYTES_PER_SEC
        got = []
        for _ in range(5):
            # 100ms 프레임 10개 = 1초 → 문장 1개
            for _ in range(10):
                ws.send_bytes(one_sec[: config.BYTES_PER_SEC // 10])
            got.append(recv(ws))  # transcript
            if got[-1]["text"] != "공연 시작 전 안내 말씀드립니다" and "불이야" not in got[-1]["text"]:
                got.append(recv(ws))  # suggestion

        types = [m["type"] for m in got]
        assert types.count("transcript") == 5
        sugg = [m for m in got if m["type"] == "suggestion"]
        assert [m["intent_type"] for m in sugg] == ["ETIQUETTE", "INTERMISSION", "FIRE"]
        # 추천 카드 = 그 상황의 첫 템플릿 (sort_order 순)
        assert sugg[-1]["template"]["code"] == "FIRE_EVACUATE"
        assert sugg[0]["template"]["code"] == "ETIQUETTE_PHOTO"
        assert sugg[0]["template"]["text_easy"]  # 쉬운 글이 채워져 있음
        ids = [m["id"] for m in got if m["type"] == "transcript"]
        assert ids == [1, 2, 3, 4, 5]
        assert sugg[-1]["source_transcript_id"] == 5


def test_sse_still_works_after_split(client):
    """A 의 관객 SSE 경로가 그대로 등록돼 있는지 (WebSocket 분리 영향 없음)"""
    schema = client.get("/openapi.json").json()
    assert "/api/stream/notices" in schema["paths"]
    with client.websocket_connect("/api/ws/operator") as ws:
        assert recv(ws)["type"] == "connected"


def test_missing_keys_keep_connection_and_report_once(client, monkeypatch):
    """키가 비어 있으면 자동으로 mock 으로 바꾸지 않는다. 해당 기능만 끄고 error 로 한 번 알린다."""
    monkeypatch.setattr(config, "STT_PROVIDER", "clova")
    monkeypatch.setattr(config, "CLOVA_SECRET_KEY", "")
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    with client.websocket_connect("/api/ws/operator") as ws:
        hello = recv(ws)
        assert hello["type"] == "connected"
        assert hello["stt_provider"] == "disabled" and hello["llm_provider"] == "disabled"
        codes = {recv(ws)["code"], recv(ws)["code"]}
        assert codes == {"STT_UNAVAILABLE", "LLM_UNAVAILABLE"}
        # 오디오를 보내도 프레임마다 에러가 쏟아지지 않는다
        for _ in range(5):
            ws.send_bytes(b"\x00\x00" * 1600)
        ws.send_json({"type": "ping"})
        assert recv(ws) == {"type": "pong"}


def test_connected_reports_providers(client):
    with client.websocket_connect("/api/ws/operator") as ws:
        hello = recv(ws)
        assert hello["stt_provider"] == "mock" and hello["llm_provider"] == "mock"


def test_audio_is_not_written_to_disk(client, tmp_path, monkeypatch):
    """공연 녹음 금지: 기본 설정에서는 어떤 파일도 만들지 않는다."""
    monkeypatch.chdir(tmp_path)
    with client.websocket_connect("/api/ws/operator") as ws:
        recv(ws)
        for _ in range(10):
            ws.send_bytes(b"\x00\x00" * 1600)
        ws.send_json({"type": "ping"})
        while recv(ws)["type"] != "pong":
            pass
    assert list(tmp_path.rglob("*")) == []


def test_audience_count_sent_on_connect(client):
    with client.websocket_connect("/api/ws/operator") as ws:
        assert ws.receive_json()["type"] == "connected"
        msg = ws.receive_json()
        assert msg["type"] == "audience_count" and isinstance(msg["count"], int)


def test_mic_toggle(client):
    with client.websocket_connect("/api/ws/operator") as ws:
        recv(ws)
        ws.send_json({"type": "mic", "on": False})
        ws.send_bytes(b"\x00" * config.BYTES_PER_SEC)  # 수음 OFF → 자막 안 나옴
        ws.send_json({"type": "ping"})
        assert recv(ws) == {"type": "pong"}
        ws.send_json({"type": "mic", "on": "off"})
        assert recv(ws)["code"] == "BAD_JSON"
        ws.send_json({"type": "mic", "on": True})
        ws.send_bytes(b"\x00" * config.BYTES_PER_SEC)
        assert recv(ws)["type"] == "transcript"
