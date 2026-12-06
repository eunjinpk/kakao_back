"""
12/6 프론트 QA 요청 반영 테스트 (외부 API 없음)

    pytest -q tests/test_qa_1206.py
"""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import store
from app.ai import config
from app.ai.pipeline import OperatorPipeline
from app.ai.textgen import OpenAITextGen, TextGenError
from app.ai.timeparse import extract_time, normalize_numbers

KST = timezone(timedelta(hours=9))


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "STT_PROVIDER", "mock")
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    from app.main import app

    with TestClient(app) as c:
        # 앞 테스트가 남긴 송출 중 공지(특히 화재)를 내린다
        active = c.get("/api/notices/active").json()["notice"]
        if active:
            c.post(f"/api/notices/{active['id']}/end")
        yield c



# ── 1·2·9. 템플릿 문구 · 정전 비상 · 픽토그램 ─────────────────────────
def test_templates_prototype_text():
    store.load_templates()
    t = {x["code"]: x for x in store.list_templates()}
    assert t["FIRE_EVACUATE"]["text_easy"] == "화재 발생\n비상구로 침착 대피"
    assert t["POWER_OUT_WAIT"]["text_easy"] == "정전 발생\n자리에서 대기해 주세요"
    assert t["SHOW_PAUSE"]["text_easy"] == "공연 일시 중단\n재개 시간 미정"
    assert t["SHOW_PAUSE"]["default_minutes"] is None
    assert t["SHOW_PAUSE"]["text_en"].endswith("Resume time TBD")
    assert t["SHOW_PAUSE"]["text_zh"].endswith("恢复时间待定")
    assert t["SHOW_PAUSE"]["text_ja"].endswith("再開時間未定")
    assert t["SHOW_DELAY"]["text_easy"] == "공연 {minutes}분 지연\n{end_time} 시작"
    assert t["INTERMISSION"]["text_easy"] == "{minutes}분 쉬는 시간\n2부 {end_time} 시작"
    assert "{end_time}" in t["SHOW_PAUSE_RESUME"]["text_easy"]
    # 4개 언어 모두 같은 줄 구성 + 같은 자리표시자
    for code in ("FIRE_EVACUATE", "POWER_OUT_WAIT", "SHOW_PAUSE", "SHOW_PAUSE_RESUME", "SHOW_DELAY", "INTERMISSION"):
        x = t[code]
        for f in ("text_en", "text_zh", "text_ja"):
            assert x[f].count("\n") == x["text_easy"].count("\n") == 1, (code, f)
            for ph in ("{minutes}", "{end_time}"):
                assert (ph in x[f]) == (ph in x["text_easy"]), (code, f, ph)
    assert t["POWER_OUT_WAIT"]["trigger_haptic"] is True
    assert t["FIRE_EVACUATE"]["pictogram"] == "fire"
    assert t["SHOW_DELAY"]["pictogram"] == "delay"
    assert t["INTERMISSION"]["pictogram"] == "timer"


def test_intents_haptic_and_pictograms(client):
    r = client.get("/api/intents").json()
    assert set(r["haptic_intents"]) == {"FIRE", "POWER_OUT"}
    assert r["default_pictograms"]["ETIQUETTE"] == "etiquette"
    assert r["default_pictograms"]["DELAY"] == "delay"


# ── 4. POST /notices 의 text_* 가 템플릿보다 우선 ──────────────────────
def test_post_notice_text_wins_over_template(client):
    body = {
        "intent_type": "DELAY", "template_code": "SHOW_DELAY", "minutes": 10,
        "text_ko": "무대 점검으로 공연 시작이 10분 지연됩니다. 19:40에 시작합니다.",
        "text_easy": "공연 10분 지연\n19:40 시작",
        "text_en": "Show delayed 10 min\nStarts at 19:40",
        "text_zh": "演出推迟10分钟\n19:40 开始",
        "text_ja": "開演10分遅延\n19:40 開始",
        "replace_active": True,
    }
    n = client.post("/api/notices", json=body).json()
    for f in ("text_ko", "text_easy", "text_en", "text_zh", "text_ja"):
        assert n[f] == body[f]          # 서버가 '지금 + 10분' 으로 덮어쓰지 않는다


def test_pause_without_minutes_ok(client):
    r = client.post("/api/notices", json={"intent_type": "PAUSE", "template_code": "SHOW_PAUSE",
                                          "replace_active": True})
    assert r.status_code == 201, r.text
    assert r.json()["text_easy"] == "공연 일시 중단\n재개 시간 미정"


def test_power_out_notice_is_haptic(client):
    n = client.post("/api/notices", json={"intent_type": "POWER_OUT", "template_code": "POWER_OUT_WAIT",
                                          "replace_active": True}).json()
    assert n["trigger_haptic"] is True


# ── 6. 관람 예절 순환: 빈 줄·줄바꿈 그대로 저장·전달 ──────────────────
ETIQUETTE_5 = "함께 만드는 공연 문화\n\n재입장 불가\n\n전자기기 전원 OFF\n\n음식 반입 금지\n\n대화 자제"


def test_etiquette_cycle_text_kept(client):
    n = client.post("/api/notices", json={
        "intent_type": "ETIQUETTE", "template_code": "ETIQUETTE_PHOTO",
        "text_easy": ETIQUETTE_5, "text_ko": ETIQUETTE_5, "replace_active": True,
    }).json()
    assert n["text_easy"] == ETIQUETTE_5
    assert client.get("/api/notices/active").json()["notice"]["text_easy"] == ETIQUETTE_5


def test_translate_keeps_line_structure():
    src = "공연 일시 중단\n재개 시간 미정"
    fake = _FakeClient(json.dumps({"en": "Show paused\r\nResume time TBD  "}))
    assert asyncio.run(OpenAITextGen(client=fake).translate(src, ["en"])) == {"en": "Show paused\nResume time TBD"}
    # 빈 줄로 나뉜 화면 수가 다르면 실패 (순환 화면이 깨짐)
    bad = _FakeClient(json.dumps({"en": "Screen one Screen two"}))
    with pytest.raises(TextGenError):
        asyncio.run(OpenAITextGen(client=bad).translate("화면1\n\n화면2", ["en"]))


def test_translate_api_mock_keeps_newlines(client):
    r = client.post("/api/ai/translate", json={"text_easy": ETIQUETTE_5, "targets": ["en"]}).json()
    assert r["text_en"].count("\n\n") == 4


# ── 5. 지난 공지는 끝난 것만 ──────────────────────────────────────────
def test_past_only_ended(client):
    client.post("/api/notices", json={"intent_type": "PAUSE", "template_code": "SHOW_PAUSE",
                                      "replace_active": True})
    active = client.get("/api/notices/active").json()["notice"]
    past = client.get("/api/notices/past?limit=100").json()["notices"]
    assert all(n["status"] == "ENDED" for n in past)
    assert active["id"] not in [n["id"] for n in past]


# ── 7. 시각에는 항상 Z ────────────────────────────────────────────────
def test_notice_times_have_z(client):
    n = client.post("/api/notices", json={"intent_type": "INTERMISSION", "template_code": "INTERMISSION",
                                          "minutes": 15, "replace_active": True}).json()
    assert n["created_at"].endswith("Z") and n["expires_at"].endswith("Z")
    ended = client.post(f"/api/notices/{n['id']}/end").json()
    assert ended["ended_at"].endswith("Z")


# ── 음성 속 시간 읽기 ─────────────────────────────────────────────────
NOW = datetime(2026, 12, 6, 15, 20, tzinfo=KST)


@pytest.mark.parametrize("text,minutes,target", [
    ("지연 시간은 5분입니다", 5, None),
    ("3시 46분부터 진행하겠습니다", None, "15:46"),          # 오전/오후 없음 → 지금 이후 가장 가까운 시각
    ("지연 시간은 5분 3시 46분부터 진행하겠습니다", 5, "15:46"),
    ("잠시 후 15분간 인터미션이 있겠습니다", 15, None),
    ("십오 분간 휴식이 있겠습니다", 15, None),                # 한글 숫자
    ("한 시간 반 뒤에 재개합니다", 90, None),
    ("1시간 30분 휴식", 90, None),
    ("오후 세 시 반에 재개합니다", None, "15:30"),
    ("2부는 8시 5분에 시작합니다", None, "20:05"),
    ("네 시 십 분 시작", None, "16:10"),
    ("이 분께서 안내해 주실 겁니다", None, None),            # 사람 표현은 숫자가 아님
    ("공연 시작 시간이 늦어집니다", None, None),
    ("무대 점검으로 공연을 잠시 멈춥니다", None, None),
])
def test_extract_time(text, minutes, target):
    info = extract_time(text, now=NOW)
    assert (info.minutes, info.target_time) == (minutes, target)
    assert info.as_fields()["time_source"] == ("speech" if (minutes or target) else "default")


def test_normalize_numbers_only_touches_time_words():
    assert normalize_numbers("세 시 반에 다섯 분이 오십니다") == "3시 반에 다섯 분이 오십니다"


class _Clf:
    provider = "test"
    failed = False

    def __init__(self, mapping):
        self.mapping = mapping

    async def classify(self, text):
        for k, v in self.mapping.items():
            if k in text:
                return v
        return "NONE"


def _pipeline(now):
    sent = []

    async def send(msg):
        sent.append(msg)

    tpls = {
        "DELAY": [{"code": "SHOW_DELAY", "text_easy": "공연 {minutes}분 지연\n{end_time} 시작"}],
        "PAUSE": [{"code": "SHOW_PAUSE", "text_easy": "공연 일시 중단\n재개 시간 미정"},
                  {"code": "SHOW_PAUSE_RESUME", "text_easy": "공연 일시 중단\n{end_time} 재개 예정"}],
        "FIRE": [{"code": "FIRE_EVACUATE", "text_easy": "화재 발생"}],
    }
    p = OperatorPipeline(send=send, session_id="t", stt=None,
                         classifier=_Clf({"지연": "DELAY", "멈춥": "PAUSE", "화재": "FIRE"}),
                         template_lookup=lambda i: tpls.get(i, []),
                         clock=lambda: now[0], wall=lambda: NOW)
    return p, sent


def _say(p, text):
    async def go():
        await p._on_transcript(text, True)
        await p.drain()
    asyncio.run(go())


def test_suggestion_has_time_fields_and_z():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "공연 시작이 10분 지연됩니다")
    s = [m for m in sent if m["type"] == "suggestion"][0]
    assert s["minutes"] == 10 and s["target_time"] is None and s["time_source"] == "speech"
    assert s["ts"].endswith("Z") and s["expires_at"].endswith("Z")
    ts = datetime.fromisoformat(s["ts"].replace("Z", "+00:00"))
    exp = datetime.fromisoformat(s["expires_at"].replace("Z", "+00:00"))
    assert (exp - ts).total_seconds() == 600 == config.SUGGESTION_TTL_SEC
    assert all(m["ts"].endswith("Z") for m in sent if m["type"] == "transcript")


def test_no_time_is_default():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "공연이 지연되고 있습니다")
    s = [m for m in sent if m["type"] == "suggestion"][0]
    assert s["minutes"] is None and s["target_time"] is None
    assert s["time_source"] == "default" and s["time_text"] is None


def test_later_time_sentence_updates_same_card():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "공연이 지연되었습니다")
    now[0] = 3
    _say(p, "지연 시간은 5분입니다")
    now[0] = 40                       # 쿨다운(30초)이 지나도 같은 상황이면 새 카드가 아니라 갱신
    _say(p, "3시 46분부터 진행하겠습니다 지연 양해 바랍니다")
    sug = [m for m in sent if m["type"] == "suggestion"]
    assert {m["suggestion_id"] for m in sug} == {"s-1"}
    assert [m["revision"] for m in sug] == [0, 1, 2]
    last = sug[-1]
    assert (last["minutes"], last["target_time"], last["time_source"]) == (5, "15:46", "speech")
    assert "5분" in last["time_text"] and "3시 46분" in last["time_text"]
    assert last["expires_at"] == sug[0]["expires_at"]   # 카드 유지 시간은 처음 그대로


def test_update_window_closes_after_90s():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "공연이 지연되었습니다")
    now[0] = 120
    _say(p, "지연 시간은 5분입니다")
    sug = [m for m in sent if m["type"] == "suggestion"]
    assert [m["suggestion_id"] for m in sug] == ["s-1", "s-2"]   # 90초 지나면 새 추천


def test_pause_with_time_uses_resume_template():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "무대 점검으로 공연을 잠시 멈춥니다")
    s0 = [m for m in sent if m["type"] == "suggestion"][0]
    assert s0["template"]["code"] == "SHOW_PAUSE"
    now[0] = 5
    _say(p, "8시 45분에 재개합니다")
    s1 = [m for m in sent if m["type"] == "suggestion"][-1]
    assert s1["template"]["code"] == "SHOW_PAUSE_RESUME" and s1["target_time"] == "20:45"


def test_other_intent_closes_time_window():
    now = [0.0]
    p, sent = _pipeline(now)
    _say(p, "공연이 지연되었습니다")
    now[0] = 2
    _say(p, "화재가 발생했습니다")
    now[0] = 4
    _say(p, "5분 뒤 다시 안내드리겠습니다")
    sug = [m for m in sent if m["type"] == "suggestion"]
    assert [m["intent_type"] for m in sug] == ["DELAY", "FIRE"]   # 화재 뒤 시간은 지연 카드에 안 붙음


# ── 가짜 OpenAI 클라이언트 ───────────────────────────────────────────
class _FakeClient:
    def __init__(self, content=None):
        self.content = content
        outer = self

        class _Completions:
            async def create(self, **kw):
                class M:
                    message = type("X", (), {"content": outer.content})

                return type("R", (), {"choices": [M]})

        self.chat = type("C", (), {"completions": _Completions()})
