"""
안내 멘트에서 시간 정보 읽기 (개발자 B) — AI 추천(suggestion)의 minutes / target_time.

    "지연 시간은 5분입니다"            → minutes=5
    "3시 46분부터 진행하겠습니다"       → target_time="15:46" (감지 시각 이후 가장 가까운 시각)
    "십오 분간 휴식", "한 시간 반"       → minutes=15, minutes=90
    "오후 세 시 반에 재개합니다"        → target_time="15:30"

정규식만 쓴다 (LLM 호출 없음, 1ms 이하). 못 찾으면 None.
CLOVA 는 보통 숫자로 내보내지만, 한글 숫자로 나오는 경우도 있어서 먼저 숫자로 바꾼다.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))

# ── 한글 숫자 → 숫자 ─────────────────────────────────────────────────
_SINO = {"일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "육": 6, "칠": 7, "팔": 8, "구": 9}
_NATIVE_ONES = {"한": 1, "하나": 1, "두": 2, "둘": 2, "세": 3, "셋": 3, "네": 4, "넷": 4,
                "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9}
_NATIVE_TENS = {"열": 10, "스물": 20, "스무": 20, "서른": 30, "마흔": 40, "쉰": 50}


def _sino_to_int(s: str) -> int | None:
    """'십오' → 15, '사십' → 40, '이십삼' → 23, '백' → 100."""
    if not s or any(ch not in _SINO and ch not in "십백" for ch in s):
        return None
    total, cur = 0, 0
    for ch in s:
        if ch in _SINO:
            cur = _SINO[ch]
        elif ch == "십":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "백":
            total += (cur or 1) * 100
            cur = 0
    return total + cur


def _native_to_int(s: str) -> int | None:
    """'열다섯' → 15, '스무' → 20, '한' → 1."""
    for tens_word, tens in sorted(_NATIVE_TENS.items(), key=lambda kv: -len(kv[0])):
        if s.startswith(tens_word):
            rest = s[len(tens_word):]
            if not rest:
                return tens
            one = _NATIVE_ONES.get(rest)
            return tens + one if one else None
    return _NATIVE_ONES.get(s)


_NATIVE_WORD = "(?:열|스물|스무|서른|마흔|쉰)?(?:하나|다섯|여섯|일곱|여덟|아홉|한|두|세|네|둘|셋|넷)|열|스물|스무|서른|마흔|쉰"
_SINO_WORD = "[일이삼사오육칠팔구십백]+"

# '세 시', '열두 시' (시간 아님) / '한 시간', '두 시간' / '십오 분', '오 분'
_RE_NATIVE_HOUR = re.compile(rf"(?<![가-힣])({_NATIVE_WORD})\s*시(?!간|작|청|설|민|장|각|점|도|키|켜|행|험|즌|스템)")
_RE_NATIVE_HOURS = re.compile(rf"(?<![가-힣])({_NATIVE_WORD})\s*시간")
# '이 분께서', '이분들' 같은 사람 표현은 빼야 한다
_RE_SINO_MIN = re.compile(rf"(?<![가-힣])({_SINO_WORD})\s*분(?!께|들|이신|이세|은\s*누구)")
_RE_SINO_HOUR = re.compile(rf"(?<![가-힣])(십일|십이|열한|열두)\s*시(?!간)")  # '십이 시'


def normalize_numbers(text: str) -> str:
    """시간 표현에 붙은 한글 숫자만 숫자로 바꾼다. 나머지 글자는 건드리지 않는다."""

    def native_hour(m):
        n = _native_to_int(m.group(1))
        return f"{n}시" if n and 1 <= n <= 24 else m.group(0)

    def native_hours(m):
        n = _native_to_int(m.group(1))
        return f"{n}시간" if n else m.group(0)

    def sino_min(m):
        n = _sino_to_int(m.group(1))
        return f"{n}분" if n is not None and 0 < n < 600 else m.group(0)

    def sino_hour(m):
        n = _sino_to_int(m.group(1)) or _native_to_int(m.group(1))
        return f"{n}시" if n else m.group(0)

    text = _RE_NATIVE_HOURS.sub(native_hours, text)
    text = _RE_SINO_HOUR.sub(sino_hour, text)
    text = _RE_NATIVE_HOUR.sub(native_hour, text)
    text = _RE_SINO_MIN.sub(sino_min, text)
    return text


# ── 시간 표현 찾기 ───────────────────────────────────────────────────
_RE_CLOCK = re.compile(
    r"(?P<ampm>오전|오후|아침|낮|저녁|밤|새벽)?\s*"
    r"(?P<h>\d{1,2})\s*시(?!간)\s*"
    r"(?:(?P<m>\d{1,2})\s*분|(?P<half>반))?"
)
_RE_HOURS = re.compile(r"(?P<h>\d{1,2})\s*시간\s*(?:(?P<m>\d{1,2})\s*분|(?P<half>반))?")
_RE_MINUTES = re.compile(r"(?<![\d:])(?P<m>\d{1,3})\s*분")


@dataclass
class TimeInfo:
    minutes: int | None = None
    target_time: str | None = None   # KST 'HH:MM' 24시간제
    time_text: str | None = None     # 근거 문장

    @property
    def found(self) -> bool:
        return self.minutes is not None or self.target_time is not None

    def as_fields(self) -> dict:
        return {
            "minutes": self.minutes,
            "target_time": self.target_time,
            "time_source": "speech" if self.found else "default",
            "time_text": self.time_text if self.found else None,
        }


def _resolve_clock(h: int, m: int, ampm: str | None, now_kst: datetime) -> str | None:
    """오전/오후가 없으면 감지 시각 이후 가장 가까운 시각으로 맞춘다."""
    if not (0 <= h <= 24 and 0 <= m < 60):
        return None
    h %= 24
    if ampm in ("오후", "저녁", "밤") and h < 12:
        h += 12
    elif ampm in ("오전", "아침", "새벽") and h == 12:
        h = 0
    elif ampm is None or ampm == "낮":
        # 1~12 시는 오전/오후 둘 다 가능 → 지금 이후 가장 가까운 쪽
        if 1 <= h <= 12:
            candidates = []
            hours = {h % 12, h % 12 + 12}
            # 공연장 안내라 새벽(0~7시)은 '오전/새벽' 이라고 말했을 때만 쓴다
            hours = {hh for hh in hours if hh >= 8} or hours
            for hh in hours:
                t = now_kst.replace(hour=hh, minute=m, second=0, microsecond=0)
                if t < now_kst - timedelta(minutes=1):
                    t += timedelta(days=1)
                candidates.append(t)
            best = min(candidates)
            return best.strftime("%H:%M")
    return f"{h:02d}:{m:02d}"


def extract_time(text: str, now: datetime | None = None) -> TimeInfo:
    """
    한 덩어리 글(한 문장 또는 여러 문장)에서 분 수와 시각을 찾는다.
    여러 개면 마지막 것을 쓴다 (정정 멘트가 뒤에 오는 경우가 많다).
    """
    info = TimeInfo()
    if not text:
        return info
    now_kst = (now or datetime.now(timezone.utc)).astimezone(KST)
    norm = normalize_numbers(text)

    used: list[tuple[int, int]] = []   # 시각으로 쓴 글자 범위 (그 안의 'N분' 은 분 수가 아님)

    for m in _RE_CLOCK.finditer(norm):
        h = int(m.group("h"))
        mm = 30 if m.group("half") else int(m.group("m") or 0)
        t = _resolve_clock(h, mm, m.group("ampm"), now_kst)
        if t:
            info.target_time = t
            used.append(m.span())

    total = None
    for m in _RE_HOURS.finditer(norm):
        total = int(m.group("h")) * 60 + (30 if m.group("half") else int(m.group("m") or 0))
        used.append(m.span())
    if total is None:
        for m in _RE_MINUTES.finditer(norm):
            if any(a <= m.start() < b for a, b in used):
                continue
            total = int(m.group("m"))
    if total is not None and 0 < total <= 600:
        info.minutes = total

    if info.found:
        info.time_text = " ".join(text.split())
    return info
