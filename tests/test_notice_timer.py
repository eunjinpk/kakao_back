"""
카운트다운(timer) 공지의 끝나는 시각 (12/7 QA)

  - 문구만 고친 정정(PATCH)은 expires_at 을 그대로 둔다 (남은 시간이 리셋되면 안 됨)
  - POST·PATCH 에서 end_time(KST HH:MM) / expires_at(ISO) 을 직접 받는다

    pytest -q tests/test_notice_timer.py
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.ai import config

KST = timezone(timedelta(hours=9))


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "STT_PROVIDER", "mock")
    monkeypatch.setattr(config, "LLM_PROVIDER", "mock")
    from app.main import app

    with TestClient(app) as c:
        active = c.get("/api/notices/active").json()["notice"]
        if active:
            c.post(f"/api/notices/{active['id']}/end")
        yield c


def _t(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _intermission(client, **extra):
    body = {"intent_type": "INTERMISSION", "template_code": "INTERMISSION",
            "replace_active": True, **extra}
    r = client.post("/api/notices", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def test_text_only_patch_keeps_expires_at(client):
    n = _intermission(client, minutes=15)
    r = client.patch(f"/api/notices/{n['id']}", json={"text_easy": "15분 쉬는 시간\n2부 곧 시작"})
    m = r.json()
    assert m["revision"] == 1 and m["text_easy"] == "15분 쉬는 시간\n2부 곧 시작"
    assert m["expires_at"] == n["expires_at"]          # 리셋되지 않는다


def test_patch_all_texts_keeps_expires_at(client):
    n = _intermission(client, minutes=15)
    texts = {f: n[f] + " (정정)" for f in ("text_ko", "text_easy", "text_en", "text_zh", "text_ja")}
    m = client.patch(f"/api/notices/{n['id']}", json=texts).json()
    assert m["expires_at"] == n["expires_at"]
    assert m["text_en"].endswith("(정정)")


def test_patch_minutes_restarts_from_now(client):
    n = _intermission(client, minutes=15)
    m = client.patch(f"/api/notices/{n['id']}", json={"minutes": 5}).json()
    left = (_t(m["expires_at"]) - _now()).total_seconds()
    assert 4 * 60 < left <= 5 * 60
    assert m["text_easy"].startswith("5분 쉬는 시간")


def test_post_with_end_time(client):
    end_kst = (datetime.now(KST) + timedelta(minutes=20)).replace(second=0, microsecond=0)
    hhmm = end_kst.strftime("%H:%M")
    n = _intermission(client, end_time=hhmm)
    assert _t(n["expires_at"]) == end_kst            # 문구의 '2부 HH:MM 시작' 과 정확히 같은 시각
    assert n["text_easy"].endswith(f"2부 {hhmm} 시작")
    assert n["minutes"] in (19, 20)


def test_post_with_expires_at_seconds(client):
    end = (_now() + timedelta(minutes=12, seconds=7)).replace(microsecond=0)
    n = _intermission(client, minutes=12, expires_at=end.isoformat().replace("+00:00", "Z"))
    assert _t(n["expires_at"]) == end
    assert n["minutes"] == 12


def test_patch_with_end_time(client):
    n = _intermission(client, minutes=15)
    end_kst = (datetime.now(KST) + timedelta(minutes=30)).replace(second=0, microsecond=0)
    m = client.patch(f"/api/notices/{n['id']}", json={"end_time": end_kst.strftime("%H:%M")}).json()
    assert _t(m["expires_at"]) == end_kst


def test_bad_end_time(client):
    past = (_now() - timedelta(minutes=5)).isoformat()
    r = client.post("/api/notices", json={"intent_type": "INTERMISSION", "template_code": "INTERMISSION",
                                          "expires_at": past, "replace_active": True})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "bad_end_time"
    r = client.post("/api/notices", json={"intent_type": "INTERMISSION", "template_code": "INTERMISSION",
                                          "end_time": "9시", "replace_active": True})
    assert r.status_code == 422
