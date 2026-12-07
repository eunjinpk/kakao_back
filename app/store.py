"""
저장소 — DB(SQLite) 를 감싼다.

바깥에서 부르는 아래 함수는 이름도 모양도 그대로 두었다. DB 세션을 받지 않고
안에서 열었다가 바로 닫는다. 그래서 부르는 쪽 코드는 고칠 게 없다.

    load_templates()              main.py 시작할 때
    list_templates()              main.py /api/health
    templates_for_intent(intent)  app/ai/pipeline.py  (개발자 B)
    events_after(last_id)         routers/stream.py
    to_sse_payload(event)         routers/stream.py

라우터에서 쓰는 함수는 Depends(get_db) 로 받은 세션을 첫 인자로 넘긴다.

주의: 공지를 바꾸는 함수는 hub.broadcast() 를 부른다. broadcast 는
asyncio 큐에 넣기 때문에 이벤트 루프 안에서 불려야 한다.
→ 공지를 다루는 라우터는 반드시 async def 로 만든다.
"""
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app import hub
from app.db import SessionLocal
from app.models import (
    DEFAULT_PICTOGRAMS, EVENT_KINDS, HAPTIC_INTENTS, LLM_INTENTS,
    NOTICE_STATUS, PRIORITY, TEMPLATE_INTENTS, WIDGETS,
    AppMeta, Notice, NoticeEvent, NoticeTemplate, Pictogram, now, to_kst_hhmm,
)

__all__ = [
    "LLM_INTENTS", "TEMPLATE_INTENTS", "PRIORITY", "HAPTIC_INTENTS", "WIDGETS",
    "DEFAULT_PICTOGRAMS",
    "load_templates", "list_templates", "templates_for_intent",
    "events_after", "to_sse_payload",
]

# 공지·템플릿이 들고 다니는 문구 다섯 개.
#   text_ko   안내 원문        text_easy 한국어 쉬운 글
#   text_en / text_zh / text_ja  쉬운 글의 번역
TEXT_FIELDS = ("text_ko", "text_easy", "text_en", "text_zh", "text_ja")

SEED_FILE = Path(__file__).resolve().parents[1] / "data" / "templates.json"

# 기본 픽토그램 = 디자인 아이콘 이름 (12/6 QA 9번). info 는 일반 안내용 예비 이름.
SEED_PICTOGRAMS = [
    ("fire", "화재", 10),
    ("powerout", "정전", 20),
    ("pause", "일시 중단", 30),
    ("delay", "지연", 40),
    ("timer", "타이머", 50),
    ("etiquette", "관람 예절", 60),
    ("no_reentry", "재입장 불가", 70),
    ("no_phone", "휴대폰 금지", 80),
    ("no_food", "취식 금지", 90),
    ("no_talk", "대화 금지", 100),
    ("camera", "촬영", 110),
    ("no_camera", "촬영 금지", 120),
    ("record", "녹음", 130),
    ("no_record", "녹음 금지", 140),
    ("phone", "휴대폰", 150),
    ("food", "음식", 160),
    ("info", "일반 안내", 170),
]

# 예전 픽토그램 이름 → 디자인 아이콘 이름 (이미 만들어진 DB 를 고칠 때)
OLD_PICTOGRAM_NAMES = {
    "fire_exit": "fire", "evacuate": "fire", "wait": "powerout",
    "clock": "delay", "no_photo": "no_camera",
}

# 데이터 버전. 템플릿 기본 문구를 바꾸면 올리고 _migrate_data 에 단계를 추가한다.
DATA_VERSION = 1


class StoreError(Exception):
    """라우터가 HTTP 응답으로 바꿔 주는 오류. code 로 구분한다."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


# ── ORM → dict ─────────────────────────────────────────────────────────
def _tpl_dict(t: NoticeTemplate) -> dict:
    return {
        "code": t.code,
        "intent_type": t.intent_type,
        "title": t.title,
        "text_ko": t.text_ko,
        "text_easy": t.text_easy,
        "text_en": t.text_en,
        "text_zh": t.text_zh,
        "text_ja": t.text_ja,
        "pictogram": t.pictogram,
        "widget": t.widget,
        "default_minutes": t.default_minutes,
        "trigger_haptic": t.trigger_haptic,
        "is_default": t.is_default,
        "is_active": t.is_active,
        "sort_order": t.sort_order,
    }


def _notice_dict(n: Notice) -> dict:
    return {
        "id": n.id,
        "template_code": n.template_code,
        "intent_type": n.intent_type,
        "title": None,
        "text_ko": n.text_ko,
        "text_easy": n.text_easy,
        "text_en": n.text_en,
        "text_zh": n.text_zh,
        "text_ja": n.text_ja,
        "pictogram": n.pictogram,
        "widget": n.widget,
        "minutes": n.minutes,
        "expires_at": n.expires_at.isoformat() + "Z" if n.expires_at else None,
        "direction": n.direction,
        "trigger_haptic": n.trigger_haptic,
        "operator_name": n.operator_name,
        "status": n.status,
        "revision": n.revision,
        "created_at": n.created_at.isoformat() + "Z",
        "ended_at": n.ended_at.isoformat() + "Z" if n.ended_at else None,
    }


def needs_minutes(*texts) -> bool:
    """
    분 수를 입력받아야 하는 템플릿인가.

    따로 플래그를 두지 않는다. 본문에 자리표시자가 있으면 그게 곧 '필요하다' 는 뜻이다.
    (타이머 위젯과는 별개다 — 지연·중단은 카운트다운 없이 본문에만 분 수가 들어간다.)
    """
    return any("{minutes}" in (t or "") or "{end_time}" in (t or "") for t in texts)


def _fill(text: str, minutes, end_time: str) -> str:
    """
    '{minutes}분 지연, {end_time} 시작' → '10분 지연, 20:05 시작'.
    언어마다 숫자 위치가 달라서 자리표시자를 쓴다.
    """
    if not text:
        return ""
    if minutes is not None:
        text = text.replace("{minutes}", str(minutes))
    if end_time:
        text = text.replace("{end_time}", end_time)
    return text


# ── 시딩 ────────────────────────────────────────────────────────────────
def _seed_pictograms(db: Session) -> None:
    for name, label, order in SEED_PICTOGRAMS:
        db.add(Pictogram(name=name, label_ko=label,
                         file_name=f"{name}.svg", sort_order=order))
    db.commit()


def _seed_items() -> list[dict]:
    if not SEED_FILE.is_file():
        print(f"  [경고] {SEED_FILE} 가 없어 템플릿을 넣지 못했습니다")
        return []
    return json.loads(SEED_FILE.read_text(encoding="utf-8")).get("templates", [])


def _template_from_seed(item: dict) -> NoticeTemplate:
    intent = item["intent_type"]
    text_ko = item.get("text_ko", "")
    return NoticeTemplate(
        code=item["code"],
        intent_type=intent,
        title=item.get("title"),
        text_ko=text_ko,
        # 쉬운 글이 아직 없으면 원문으로 채운다. 비워 두면 관객 화면의 큰 글씨가 빈칸이 된다.
        text_easy=item.get("text_easy") or text_ko,
        text_en=item.get("text_en", ""),
        text_zh=item.get("text_zh", ""),
        text_ja=item.get("text_ja", ""),
        pictogram=item.get("pictogram") or DEFAULT_PICTOGRAMS.get(intent),
        widget=item.get("widget", "none"),
        default_minutes=item.get("default_minutes"),
        trigger_haptic=bool(item.get("trigger_haptic", False)),
        is_default=bool(item.get("is_default", False)),
        sort_order=int(item.get("sort_order", 100)),
    )


def _get_meta(db: Session, key: str, default: str = "0") -> str:
    row = db.get(AppMeta, key)
    return row.value if row else default


def _set_meta(db: Session, key: str, value: str) -> None:
    row = db.get(AppMeta, key)
    if row:
        row.value = value
    else:
        db.add(AppMeta(key=key, value=value))
    db.commit()


def _seed(db: Session) -> None:
    """비어 있을 때만 넣는다. 화면에서 고친 내용을 덮어쓰지 않기 위해서다."""
    if db.query(Pictogram).count() == 0:
        _seed_pictograms(db)

    if db.query(NoticeTemplate).count() > 0:
        _migrate_data(db)   # 이미 쓰던 DB → 바뀐 기본 문구만 한 번 반영
        return
    for item in _seed_items():
        db.add(_template_from_seed(item))
    db.commit()
    _set_meta(db, "data_version", str(DATA_VERSION))


# 12/6 QA 로 바뀐 칸. 이 칸만 templates.json 값으로 덮어쓴다.
_V1_FIELDS = {
    "FIRE_EVACUATE": ("text_easy", "text_en", "text_zh", "text_ja", "pictogram"),
    "POWER_OUT_WAIT": ("text_easy", "text_en", "text_zh", "text_ja", "pictogram", "trigger_haptic"),
    "SHOW_PAUSE": ("text_ko", "text_easy", "text_en", "text_zh", "text_ja", "pictogram", "default_minutes"),
    "SHOW_DELAY": ("text_easy", "text_en", "text_zh", "text_ja", "pictogram"),
    "INTERMISSION": ("text_easy", "text_en", "text_zh", "text_ja", "pictogram"),
    "ETIQUETTE_PHOTO": ("pictogram",),
}


def _migrate_data(db: Session) -> None:
    """
    이미 만들어진 DB(배포 서버 등)의 기본 템플릿을 한 번만 고친다.
    data_version 으로 기록해서 서버를 다시 켜도 또 덮어쓰지 않는다
    (그 뒤에 화면에서 고친 문구는 그대로 남는다).
    """
    version = int(_get_meta(db, "data_version", "0"))
    if version >= DATA_VERSION:
        return
    seed = {item["code"]: item for item in _seed_items()}

    if version < 1:
        # 1) 12/6 QA 1·2·9번: 프로토타입 문구, 정전 진동, 디자인 아이콘 이름
        for code, fields in _V1_FIELDS.items():
            t = get_template(db, code)
            if t and code in seed:
                for f in fields:
                    setattr(t, f, seed[code].get(f))
        for t in db.query(NoticeTemplate).all():
            if t.pictogram in OLD_PICTOGRAM_NAMES:
                t.pictogram = OLD_PICTOGRAM_NAMES[t.pictogram]
        if not get_template(db, "SHOW_PAUSE_RESUME") and "SHOW_PAUSE_RESUME" in seed:
            db.add(_template_from_seed(seed["SHOW_PAUSE_RESUME"]))
        db.query(Pictogram).delete()
        db.commit()
        _seed_pictograms(db)
        print("  [DB] 템플릿 데이터 v1 반영 (12/6 QA)")

    _set_meta(db, "data_version", str(DATA_VERSION))


def _migrate(engine) -> None:
    """
    이미 만들어진 DB 에 빠진 칸을 채워 넣는다.

    11/25 확정본에서 text_easy 가 생겼는데, 기존 safeq.db 에는 그 칸이 없다.
    그대로 두면 서버가 켜지자마자 'no such column' 으로 죽는다.
    """
    from sqlalchemy import inspect, text as sql_text

    insp = inspect(engine)
    for table, column, ddl in (
        ("notice_templates", "text_easy", "TEXT NOT NULL DEFAULT ''"),
        ("notices", "text_easy", "TEXT NOT NULL DEFAULT ''"),
    ):
        if table not in insp.get_table_names():
            continue
        if column in {c["name"] for c in insp.get_columns(table)}:
            continue
        with engine.begin() as conn:
            conn.execute(sql_text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
            # 쉬운 글이 비면 원문으로 채운다
            conn.execute(sql_text(f"UPDATE {table} SET {column} = text_ko WHERE {column} = ''"))
        print(f"  [DB] {table}.{column} 추가됨")


def load_templates() -> None:
    """main.py 시작할 때. 테이블을 만들고, 비어 있으면 초기 데이터를 넣는다."""
    from app.db import Base, engine
    Base.metadata.create_all(bind=engine)
    _migrate(engine)
    with SessionLocal() as db:
        _seed(db)


# ── 템플릿 조회 (세션 없이 부르는 쪽) ───────────────────────────────────
def list_templates(include_inactive: bool = False) -> list[dict]:
    with SessionLocal() as db:
        return list_templates_db(db, include_inactive)


def templates_for_intent(intent: str) -> list[dict]:
    """
    개발자 B 의 추천 파이프라인이 부른다. 동기 함수, 템플릿 dict 목록.
    sort_order 순으로 돌려주므로 앞에서부터 잘라 쓰면 된다.
    """
    with SessionLocal() as db:
        rows = (
            db.query(NoticeTemplate)
            .filter(NoticeTemplate.intent_type == intent,
                    NoticeTemplate.is_active.is_(True))
            .order_by(NoticeTemplate.sort_order, NoticeTemplate.id)
            .all()
        )
        return [_tpl_dict(t) for t in rows]


# ── 템플릿 조회·수정 (라우터용) ─────────────────────────────────────────
def list_templates_db(db: Session, include_inactive: bool = False) -> list[dict]:
    q = db.query(NoticeTemplate)
    if not include_inactive:
        q = q.filter(NoticeTemplate.is_active.is_(True))
    rows = q.order_by(NoticeTemplate.sort_order, NoticeTemplate.id).all()
    return [_tpl_dict(t) for t in rows]


def get_template(db: Session, code: str) -> NoticeTemplate | None:
    return db.query(NoticeTemplate).filter(NoticeTemplate.code == code).first()


def _generate_code(db: Session, intent: str) -> str:
    """화면(OP-09)에는 code 입력칸이 없다. 서버가 'ETIQUETTE_1' 처럼 붙여 준다."""
    n = 1
    while get_template(db, f"{intent}_{n}"):
        n += 1
    return f"{intent}_{n}"


def create_template(db: Session, data: dict) -> dict:
    intent = data.get("intent_type")
    if intent not in TEMPLATE_INTENTS:
        raise StoreError("bad_intent", f"상황은 {TEMPLATE_INTENTS} 중 하나여야 합니다")
    if data.get("widget", "none") not in WIDGETS:
        raise StoreError("bad_widget", f"위젯은 {WIDGETS} 중 하나여야 합니다")

    code = (data.get("code") or "").strip() or _generate_code(db, intent)
    if get_template(db, code):
        raise StoreError("duplicate_code", f"이미 있는 코드입니다: {code}")

    # 화면에는 쉬운 글만 입력하는 칸이 있다 (OP-09-A).
    # 원문을 안 보내면 쉬운 글을 원문으로도 쓴다. 반대도 마찬가지.
    text_easy = data.get("text_easy") or ""
    text_ko = data.get("text_ko") or text_easy
    if not text_easy:
        text_easy = text_ko

    t = NoticeTemplate(
        code=code,
        intent_type=intent,
        title=data.get("title"),
        text_ko=text_ko,
        text_easy=text_easy,
        text_en=data.get("text_en", ""),
        text_zh=data.get("text_zh", ""),
        text_ja=data.get("text_ja", ""),
        pictogram=data.get("pictogram") or DEFAULT_PICTOGRAMS.get(intent),
        widget=data.get("widget", "none"),
        default_minutes=data.get("default_minutes"),
        trigger_haptic=bool(data.get("trigger_haptic", False)),
        # 화면에서 만든 템플릿은 기본 템플릿이 될 수 없다. 지울 수 있어야 하므로.
        is_default=False,
        sort_order=int(data.get("sort_order", 100)),
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return _tpl_dict(t)


_EDITABLE = (
    "intent_type", "title", "text_ko", "text_easy", "text_en", "text_zh",
    "text_ja", "pictogram", "widget", "default_minutes",
    "trigger_haptic", "sort_order", "is_active",
)


def update_template(db: Session, code: str, data: dict) -> dict:
    t = get_template(db, code)
    if not t:
        raise StoreError("not_found", f"없는 템플릿입니다: {code}")
    if "intent_type" in data and data["intent_type"] not in TEMPLATE_INTENTS:
        raise StoreError("bad_intent", f"상황은 {TEMPLATE_INTENTS} 중 하나여야 합니다")
    if "widget" in data and data["widget"] not in WIDGETS:
        raise StoreError("bad_widget", f"위젯은 {WIDGETS} 중 하나여야 합니다")
    # 기본 템플릿은 숨길 수 없다. 불이 났는데 화재 템플릿이 목록에 없으면 안 된다.
    if t.is_default and data.get("is_active") is False:
        raise StoreError("default_protected", f"{t.title} 은(는) 숨길 수 없습니다")

    for key in _EDITABLE:
        if key in data:
            setattr(t, key, data[key])
    db.commit()
    db.refresh(t)
    return _tpl_dict(t)


def delete_template(db: Session, code: str) -> None:
    t = get_template(db, code)
    if not t:
        raise StoreError("not_found", f"없는 템플릿입니다: {code}")
    if t.is_default:
        raise StoreError("default_protected", f"{t.title} 은(는) 지울 수 없습니다")
    # 지난 공지가 template_id 로 이 줄을 가리키고 있다. 실제로 지우면 기록이 깨진다.
    t.is_active = False
    db.commit()


def list_pictograms(db: Session) -> list[dict]:
    rows = db.query(Pictogram).order_by(Pictogram.sort_order, Pictogram.id).all()
    return [{"name": p.name, "label_ko": p.label_ko, "file_name": p.file_name}
            for p in rows]


# ── 이벤트 ──────────────────────────────────────────────────────────────
def _append_event(db: Session, notice: Notice, kind: str) -> NoticeEvent:
    assert kind in EVENT_KINDS
    ev = NoticeEvent(notice_id=notice.id, kind=kind, snapshot=_notice_dict(notice))
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def _publish(ev: NoticeEvent) -> None:
    hub.broadcast(ev.id, {
        "event_id": ev.id,
        "kind": ev.kind,
        "notice": ev.snapshot,
    })


def events_after(last_id: int) -> list[dict]:
    """끊겼다 붙은 관객에게 놓친 것부터 보낸다. stream.py 가 부른다."""
    with SessionLocal() as db:
        rows = (
            db.query(NoticeEvent)
            .filter(NoticeEvent.id > int(last_id or 0))
            .order_by(NoticeEvent.id)
            .all()
        )
        return [{"event_id": e.id, "kind": e.kind, "snapshot": e.snapshot}
                for e in rows]


def to_sse_payload(event: dict) -> dict:
    """events_after() 가 준 것을 실시간 전송과 같은 모양으로 맞춘다."""
    return {
        "event_id": event["event_id"],
        "kind": event["kind"],
        "notice": event["snapshot"],
    }


# ── 공지 ────────────────────────────────────────────────────────────────
def get_active_notice(db: Session) -> Notice | None:
    return (
        db.query(Notice)
        .filter(Notice.status == "ACTIVE")
        .order_by(Notice.id.desc())
        .first()
    )


def _end(db: Session, notice: Notice) -> NoticeEvent:
    notice.status = "ENDED"
    notice.ended_at = now()
    db.commit()
    db.refresh(notice)
    return _append_event(db, notice, "ENDED")


_KST = timezone(timedelta(hours=9))


def _explicit_end(data: dict):
    """
    프론트가 끝나는 시각을 직접 보냈으면 그 시각 (UTC, tz 없음). 없으면 None.
      expires_at : ISO 시각 ('2026-12-07T12:55:00Z'). 초 단위까지 정확하다.
      end_time   : 한국 시간 'HH:MM'. 지금 이후 가장 가까운 그 시각 (지났으면 다음 날).
    분 단위로만 받으면 최대 30초 정도 어긋나서 추가했다 (12/7 QA).
    """
    v = data.get("expires_at")
    if v:
        if isinstance(v, str):
            try:
                v = datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                raise StoreError("bad_end_time", "expires_at 형식이 올바르지 않습니다 (ISO 시각)")
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        end = v.astimezone(timezone.utc).replace(tzinfo=None)
    elif data.get("end_time"):
        try:
            hh, mm = (int(x) for x in str(data["end_time"]).split(":"))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError
        except ValueError:
            raise StoreError("bad_end_time", "end_time 은 한국 시간 'HH:MM' 이어야 합니다")
        now_kst = datetime.now(_KST)
        t = now_kst.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if t < now_kst - timedelta(minutes=1):
            t += timedelta(days=1)
        end = t.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        return None
    if end <= now():
        raise StoreError("bad_end_time", "끝나는 시각이 이미 지났습니다")
    return end


def _minutes_until(end) -> int:
    """지금부터 end 까지 남은 분 (올림, 최소 1). {minutes} 문구용."""
    return max(1, math.ceil((end - now()).total_seconds() / 60))


def create_notice(db: Session, data: dict) -> dict:
    """
    공지를 만들어 송출한다. 송출 중인 공지가 있으면 먼저 종료한다.
    '덮어써도 되는가' 는 라우터에서 판단한 뒤 여기로 온다.
    """
    intent = data.get("intent_type")
    if intent not in TEMPLATE_INTENTS:
        raise StoreError("bad_intent", f"상황은 {TEMPLATE_INTENTS} 중 하나여야 합니다")

    code = data.get("template_code")
    tpl = get_template(db, code) if code else None
    if code and not tpl:
        raise StoreError("not_found", f"없는 템플릿입니다: {code}")

    # 템플릿을 골랐어도 오퍼레이터가 문구를 고쳤으면 고친 것이 나간다 (OP-03).
    # 안 고친 칸만 템플릿 문구를 쓴다.
    if tpl:
        raw = {f: (data.get(f) or getattr(tpl, f)) for f in TEXT_FIELDS}
        pictogram = data.get("pictogram") or tpl.pictogram or DEFAULT_PICTOGRAMS.get(intent)
        widget = data.get("widget") or tpl.widget
        haptic = data.get("trigger_haptic")
        if haptic is None:
            haptic = tpl.trigger_haptic
    else:
        raw = {f: (data.get(f) or "") for f in TEXT_FIELDS}
        pictogram = data.get("pictogram") or DEFAULT_PICTOGRAMS.get(intent)
        widget = data.get("widget") or "none"
        # 직접 작성한 공지는 오퍼레이터가 일반/비상을 고른다 (11/15 회의).
        haptic = bool(data.get("trigger_haptic", False))

    explicit_end = _explicit_end(data)
    minutes = data.get("minutes")
    if minutes is None and explicit_end:
        minutes = _minutes_until(explicit_end)
    if minutes is None and tpl:
        minutes = tpl.default_minutes
    if minutes is not None:
        minutes = int(minutes)
        if minutes <= 0:
            raise StoreError("bad_minutes", "분 수는 1 이상이어야 합니다")
    elif needs_minutes(*raw.values()):
        # 치환하지 못하면 관객 화면에 '{minutes}분 지연' 이 그대로 뜬다. 막는다.
        raise StoreError("minutes_required", "이 공지는 분 수를 입력해야 합니다")

    # {end_time} 은 카운트다운이 없는 공지(지연·중단)에서도 쓴다.
    # 그래서 widget 과 상관없이 계산하고, expires_at 만 timer 일 때 저장한다.
    # 끝나는 시각을 직접 받았으면 그 시각이 우선 (문구의 '2부 21:55 시작' 과 카운트다운을 맞춘다).
    if explicit_end:
        end_at = explicit_end
    else:
        end_at = now() + timedelta(minutes=minutes) if minutes else None
    texts = {f: _fill(raw[f], minutes, to_kst_hhmm(end_at) if end_at else "")
             for f in TEXT_FIELDS}

    # 쉬운 글이 비면 원문으로, 원문이 비면 쉬운 글로 채운다.
    # 관객 화면 큰 글씨와 추천 카드 원문 중 어느 쪽도 빈칸이면 안 된다.
    if not texts["text_easy"].strip():
        texts["text_easy"] = texts["text_ko"]
    if not texts["text_ko"].strip():
        texts["text_ko"] = texts["text_easy"]

    if not texts["text_ko"].strip():
        raise StoreError("empty_text", "공지 문구가 비어 있습니다")
    if widget not in WIDGETS:
        raise StoreError("bad_widget", f"위젯은 {WIDGETS} 중 하나여야 합니다")

    expires_at = end_at if widget == "timer" else None

    # 송출 중인 공지가 있으면 먼저 내린다. 한 번에 한 건만 보인다 (OP-03-9).
    active = get_active_notice(db)
    if active:
        ev_end = _end(db, active)
        _publish(ev_end)

    n = Notice(
        template_id=tpl.id if tpl else None,
        template_code=tpl.code if tpl else None,
        intent_type=intent,
        **texts,
        pictogram=pictogram,
        widget=widget,
        minutes=minutes,
        expires_at=expires_at,
        direction=data.get("direction"),   # 선택값 (11/17: 화재는 약도로 간다)
        trigger_haptic=bool(haptic),
        operator_name=data.get("operator_name"),
        status="ACTIVE",
        revision=0,
    )
    db.add(n)
    db.commit()
    db.refresh(n)

    ev = _append_event(db, n, "CREATED")
    _publish(ev)
    return _notice_dict(n)


def correct_notice(db: Session, notice_id: int, data: dict) -> dict:
    """
    정정 (OP-04). 템플릿과 상황까지 바꿀 수 있다.
    새 공지를 만들지 않고 같은 공지의 revision 을 올린다 — 관객 화면이 그대로 바뀐다.
    """
    n = db.query(Notice).filter(Notice.id == notice_id).first()
    if not n:
        raise StoreError("not_found", f"없는 공지입니다: {notice_id}")
    if n.status != "ACTIVE":
        raise StoreError("not_active", "이미 끝난 공지는 고칠 수 없습니다")

    if "intent_type" in data:
        if data["intent_type"] not in TEMPLATE_INTENTS:
            raise StoreError("bad_intent", f"상황은 {TEMPLATE_INTENTS} 중 하나여야 합니다")
        n.intent_type = data["intent_type"]

    # 어느 문구를 바탕으로 다시 만들지 고른다.
    #   템플릿을 갈아끼웠으면      → 새 템플릿
    #   분 수만 고쳤으면           → 원래 템플릿 (지금 공지에는 '20분' 이 이미 박혀 있어서
    #                               '10분' 으로 못 바꾼다. 자리표시자가 남은 원본이 필요하다)
    #   그 외                      → 지금 공지 그대로
    tpl = None
    if data.get("template_code"):
        tpl = get_template(db, data["template_code"])
        if not tpl:
            raise StoreError("not_found", f"없는 템플릿입니다: {data['template_code']}")
    elif "minutes" in data and n.template_code:
        tpl = get_template(db, n.template_code)

    raw = {f: getattr(tpl if tpl else n, f) for f in TEXT_FIELDS}
    for f in TEXT_FIELDS:            # 오퍼레이터가 직접 고친 칸이 우선
        if data.get(f):
            raw[f] = data[f]

    if "template_code" in data:
        if tpl:
            n.template_id, n.template_code = tpl.id, tpl.code
            if "intent_type" not in data:
                n.intent_type = tpl.intent_type
            n.widget = data.get("widget") or tpl.widget
            n.pictogram = data.get("pictogram") or tpl.pictogram
            if "trigger_haptic" not in data:
                n.trigger_haptic = tpl.trigger_haptic
        else:
            n.template_id = n.template_code = None

    explicit_end = _explicit_end(data)
    if explicit_end and data.get("minutes") is None:
        minutes = _minutes_until(explicit_end)
    else:
        minutes = data["minutes"] if "minutes" in data else n.minutes
    if minutes is None and tpl:
        minutes = tpl.default_minutes
    if minutes is not None:
        minutes = int(minutes)
        if minutes <= 0:
            raise StoreError("bad_minutes", "분 수는 1 이상이어야 합니다")
    elif needs_minutes(*raw.values()):
        raise StoreError("minutes_required", "이 공지는 분 수를 입력해야 합니다")
    n.minutes = minutes

    for key in ("pictogram", "direction", "operator_name"):
        if key in data:
            setattr(n, key, data[key])
    if "widget" in data:
        if data["widget"] not in WIDGETS:
            raise StoreError("bad_widget", f"위젯은 {WIDGETS} 중 하나여야 합니다")
        n.widget = data["widget"]
    if "trigger_haptic" in data:
        n.trigger_haptic = bool(data["trigger_haptic"])

    # 끝나는 시각:
    #   expires_at / end_time 을 보냈으면  → 그 시각
    #   minutes 를 보냈으면                → 지금부터 다시 센다 ("10분으로 정정되었습니다")
    #   둘 다 없으면 (문구만 고친 정정)    → 원래 끝나는 시각 그대로 (12/7 QA: 남은 시간이 리셋되면 안 됨)
    if explicit_end:
        end_at = explicit_end
    elif "minutes" in data and data["minutes"] is not None:
        end_at = now() + timedelta(minutes=minutes)
    elif n.expires_at:
        end_at = n.expires_at
    else:
        end_at = now() + timedelta(minutes=minutes) if minutes else None
    end_time = to_kst_hhmm(end_at) if end_at else ""
    for f in TEXT_FIELDS:
        setattr(n, f, _fill(raw[f], minutes, end_time))
    if not (n.text_easy or "").strip():
        n.text_easy = n.text_ko
    if not (n.text_ko or "").strip():
        n.text_ko = n.text_easy

    if not (n.text_ko or "").strip():
        raise StoreError("empty_text", "공지 문구가 비어 있습니다")

    n.expires_at = end_at if n.widget == "timer" else None
    n.revision += 1
    db.commit()
    db.refresh(n)

    ev = _append_event(db, n, "UPDATED")
    _publish(ev)
    return _notice_dict(n)


def end_notice(db: Session, notice_id: int) -> dict:
    n = db.query(Notice).filter(Notice.id == notice_id).first()
    if not n:
        raise StoreError("not_found", f"없는 공지입니다: {notice_id}")
    if n.status != "ACTIVE":
        return _notice_dict(n)   # 이미 끝났으면 조용히 통과시킨다
    ev = _end(db, n)
    _publish(ev)
    return _notice_dict(n)


def list_past_notices(db: Session, limit: int = 20, offset: int = 0) -> list[dict]:
    """지난 공지 (AU-06). 끝난 것만, 최근에 끝난 순."""
    rows = (
        db.query(Notice)
        .filter(Notice.status == "ENDED")
        .order_by(Notice.ended_at.desc(), Notice.id.desc())
        .limit(min(int(limit), 100))
        .offset(int(offset))
        .all()
    )
    return [_notice_dict(n) for n in rows]
