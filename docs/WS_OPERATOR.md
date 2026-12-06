# 오퍼레이터 WebSocket 명세 (v1.0 · 11/25 확정본)

담당: 개발자 B · 기준 문서: 세이프큐 API 명세서 v1.0

```
ws://localhost:8000/api/ws/operator      # 로컬
wss://<AWS 서버>/api/ws/operator          # 배포 (HTTPS 페이지에서는 wss)
```

- **인증 없음** (11/10 회의: 로그인 제외). 연결하면 바로 `connected` 가 온다.
- 오퍼레이터 화면 1개 = 연결 1개 = CLOVA 스트림 1개.
- 서버는 오디오를 **저장하지 않는다** (공연 녹음 금지). 메모리에서 CLOVA 로 넘기고 버린다.
- AI 추천은 오퍼레이터에게만 간다. 관객에게는 오퍼레이터가 [송출] 을 눌러야 나간다.

---

## 1. 클라이언트 → 서버

| type | 형식 | 설명 |
|---|---|---|
| (오디오) | **binary** | 16kHz · mono · PCM16 little-endian · 헤더 없음. **100ms(3,200바이트) 단위 권장** |
| `ping` | `{"type": "ping"}` | 연결 유지. 20~30초마다 |
| `mic` | `{"type": "mic", "on": false}` | 상단 바 수음 토글(OP-06-B). OFF 면 CLOVA 연결을 바로 닫고, OFF 중에 온 오디오는 버린다. ON 뒤 오디오가 오면 다시 연다 |

`mic` 을 못 보내도 동작은 한다 (30초 동안 오디오가 없으면 서버가 CLOVA 연결을 정리). 다만 CLOVA 는 15초 단위로 과금되므로 토글할 때 보내는 걸 권장한다.

오디오 만들기: `static/pcm-worklet.js` (AudioWorklet). React(Vite) 에서는 이 파일을 `public/` 에 복사하고 `addModule('/pcm-worklet.js')` 로 불러온다. 마이크는 HTTPS(또는 localhost)에서만 켜진다.

```js
const ctx = new AudioContext();
await ctx.audioWorklet.addModule('/pcm-worklet.js');
const src = ctx.createMediaStreamSource(await navigator.mediaDevices.getUserMedia({ audio: true }));
const node = new AudioWorkletNode(ctx, 'pcm-worklet');
node.port.onmessage = (e) => ws.readyState === 1 && ws.send(e.data);  // ArrayBuffer
src.connect(node);
```

## 2. 서버 → 클라이언트

모든 메시지는 JSON 이고 `type` 으로 구분한다.

### `connected` — 연결 성공
```json
{
  "type": "connected",
  "session_id": "3f9a1c2b7d10",
  "stt_provider": "clova",
  "llm_provider": "openai",
  "audio": {"format": "pcm_s16le", "sample_rate": 16000, "channels": 1}
}
```
| 필드 | 값 | 의미 |
|---|---|---|
| `stt_provider` | `clova` / `mock` / `disabled` | 실제 인식 / 샘플 문장(개발용) / 키가 없어 꺼짐 |
| `llm_provider` | `openai` / `mock` / `disabled` | GPT-4o-mini / 키워드 규칙(개발용) / 키가 없어 꺼짐(추천 없음) |

### `audience_count` — 수신 기기 수 (OP-05 "수신 기기 132대")
```json
{"type": "audience_count", "count": 132}
```
연결 직후 1번, 이후 관객 SSE 접속 수가 바뀔 때만 (최대 2초에 1번, `AUDIENCE_COUNT_INTERVAL_SEC`).

### `transcript` — 실시간 자막 (OP-07)
```json
{"type": "transcript", "id": 42, "text": "다음 장면 [음성 불분명]", "unclear": true, "is_final": true, "ts": "2026-11-28T10:47:52.103512Z"}
```
| 필드 | 설명 |
|---|---|
| `id` | 연결마다 1부터 증가. 추천의 `source_transcript_id` 와 맞춰 로그 줄을 강조한다 |
| `unclear` | 인식이 불확실하면 `true`. 문장에 `[음성 불분명]` 이 붙어 있다 (분류 입력에서는 빠짐) |
| `is_final` | `false` 는 직전 중간 결과를 덮어쓰기, `true` 는 확정 문장 추가. CLOVA 는 현재 `true` 만 준다 |

> `[음성 불분명]` 은 CLOVA 응답에 `confidence` 가 있고 0.5 미만일 때 붙인다 (`CLOVA_UNCLEAR_CONFIDENCE`). 실제 응답에 이 필드가 있는지는 CLOVA 연결 뒤 확인한다.

### `suggestion` — AI 추천 카드 (OP-02)
```json
{
  "type": "suggestion",
  "suggestion_id": "s-7",
  "intent_type": "FIRE",
  "stt_text": "불이 났습니다 관객 여러분 비상구로 이동해 주세요",
  "source_transcript_id": 45,
  "template": {"code": "FIRE_EVACUATE", "text_ko": "화재가 발생했습니다. …", "text_easy": "불이 났어요. 가까운 비상구로 대피하세요.", "...": "(GET /api/templates 의 템플릿 객체)"},
  "ts": "2026-11-28T10:48:05.949497Z",
  "expires_at": "2026-11-28T10:58:05.949497Z",
  "minutes": null,
  "target_time": null,
  "time_source": "default",
  "time_text": null,
  "revision": 0
}
```
- **추천 1건 = 카드 1장.** `template` 은 그 상황의 첫 템플릿(`sort_order` 순). 다른 템플릿은 수동 목록이나 정정에서 바꾼다.
- 카드 표시: 유형(`intent_type`), 감지 시각(`ts`), 안내 원문(`template.text_ko`), 인식 근거(`stt_text`), 남은 시간(`expires_at`).
- 화면에는 최근 3장, 새 카드는 맨 앞, `expires_at`(10분, `SUGGESTION_TTL_SEC`)이 지나면 프론트가 지운다.
- 모든 시각(`ts`, `expires_at`)은 UTC 이고 끝에 `Z` 가 붙는다 (공지 API 의 `created_at` 과 같은 모양).
- 카드를 고르면 송출 미리보기에 `template` 을 채우고, 송출은 `POST /api/notices` (`template_code` = `template.code`).
- 화재 추천이면 "비상 상황 감지" 표시.
- 같은 상황은 **30초 안에 다시 추천하지 않는다** (`SUGGEST_COOLDOWN_SEC`). AI 가 확실하지 않으면(`NONE`) 아무것도 보내지 않는다. 일반 안내(`INFO`)는 AI 가 분류하지 않는다.

#### 멘트 속 시간 (12/6 추가 · 공연 지연 `DELAY` · 인터미션 `INTERMISSION` · 일시 중단 `PAUSE`)

예: "공연이 지연되었습니다. 지연 시간은 5분, 3시 46분부터 진행하겠습니다"
```json
{"type": "suggestion", "suggestion_id": "s-3", "...": "기존 필드",
 "minutes": 5, "target_time": "15:46", "time_source": "speech",
 "time_text": "공연이 지연되었습니다 … 지연 시간은 5분 … 3시 46분부터 진행하겠습니다", "revision": 2}
```
| 필드 | 설명 |
|---|---|
| `minutes` | 멘트 속 지연·휴식·중단 시간(분). "한 시간 반" → 90. 없으면 `null` |
| `target_time` | 멘트 속 시작·재개 시각. 한국 시간 `HH:MM` 24시간제. "3시 46분"처럼 오전/오후가 없으면 감지 시각 이후 가장 가까운 시각(새벽 0~7시는 "오전/새벽"이라고 말했을 때만). 없으면 `null` |
| `time_source` | `speech`(멘트에서 읽음) / `default`(못 읽음 → 템플릿 `default_minutes` 사용) |
| `time_text` | 근거 문장. 이어지는 멘트는 ` … ` 로 이어 붙인다 |
| `revision` | 처음 0. 같은 카드의 시간이 갱신될 때마다 +1 |

- 한글 숫자도 읽는다: "십오 분", "세 시 반", "한 시간", "열두 시". 다른 상황(화재·정전·관람 예절)은 항상 `null` / `default`.
- **이어지는 멘트 반영**: 추천 뒤 **90초 안에**(`SUGGESTION_UPDATE_WINDOW_SEC`) 시간 멘트가 따로 나오면 **같은 `suggestion_id` 로 `suggestion` 을 다시 보낸다.** 시간 필드·`time_text`·`revision` 만 바뀌고 `ts`·`expires_at` 은 처음 값 그대로. 프론트는 같은 id 면 덮어쓴다.
  - 90초 안에 같은 상황으로 다시 분류돼도 새 카드를 만들지 않고 이 갱신으로 처리한다.
  - 그 사이에 다른 상황(예: 화재) 추천이 나가면 앞 카드의 갱신은 끝난다.
- **일시 중단**: 시간을 못 읽으면 `SHOW_PAUSE`("공연 일시 중단 / 재개 시간 미정"), 읽으면 `SHOW_PAUSE_RESUME`("공연 일시 중단 / {end_time} 재개 예정") 템플릿이 카드에 올라간다. 갱신 때 바뀔 수 있다.
- 송출 때는 프론트가 `minutes`/`target_time` 으로 문구를 채워 `text_*` 로 보내면 그대로 나간다 (POST /notices 는 보낸 `text_*` 가 템플릿보다 우선).

### `error`
```json
{"type": "error", "code": "AI_FAILED", "message": "AI 추천을 불러오지 못했습니다. 수동 송출을 이용해 주세요."}
```
| code | 의미 | 연결 |
|---|---|---|
| `STT_UNAVAILABLE` | STT 를 켤 수 없음 (키 없음 등). 연결 직후 한 번만 | 유지 (자막·추천 안 됨) |
| `LLM_UNAVAILABLE` | LLM 을 켤 수 없음 (키 없음 등). 연결 직후 한 번만 | 유지 (자막은 됨, 추천 안 됨) |
| `AI_FAILED` | 분류 호출 실패·시간 초과. 30초에 한 번까지 (`AI_FAILED_COOLDOWN_SEC`). 화면: "AI 추천을 불러오지 못했습니다" + [수동 송출] | 유지 |
| `STT_ERROR` | STT 처리 중 오류 | 유지. 다음 오디오에서 자동 재연결 |
| `BAD_AUDIO` | PCM16 형식 아님 (홀수 바이트) | 유지 |
| `BAD_JSON` / `UNKNOWN_TYPE` | 텍스트 메시지 형식 오류 (`mic` 의 `on` 이 true/false 가 아닐 때 포함) | 유지 |

### `pong`
```json
{"type": "pong"}
```

## 3. 모드 전환 (서버 `.env`)

**자동 전환은 없다.** 키가 없다고 몰래 mock 으로 바뀌면 공연 중에 가짜 자막·추천이 뜰 수 있어서다.

| 설정 | 값 | 설명 |
|---|---|---|
| `STT_PROVIDER` | `mock` (기본) / `clova` | `clova` 는 `CLOVA_SECRET_KEY` 필요 |
| `LLM_PROVIDER` | `mock` (기본) / `openai` | `openai` 는 `OPENAI_API_KEY` 필요. 쉬운 글·번역 API 도 이 값을 따른다 |

- 실제 모드인데 키가 비어 있으면: 연결은 유지, `connected` 에 `disabled`, `error` 를 한 번 보낸다.
- 바꾼 뒤에는 서버를 다시 켜야 적용된다.

## 4. 순서 예시

```
클라  ── connect ───────────────────────▶ 서버
클라  ◀──────── connected, audience_count  서버
클라  ── PCM 100ms ×N ─────────────────▶ 서버 ──▶ CLOVA
클라  ◀──────────── transcript (id) ──── 서버 ◀── CLOVA
클라  ◀──────────── suggestion ───────── 서버 (GPT-4o-mini 분류 → 첫 템플릿)
클라  ── {"type":"mic","on":false} ────▶ 서버 ──▶ CLOVA 연결 종료
클라  ── POST /api/notices (REST) ─────▶ 서버 ──▶ 관객 SSE
```

## 5. 직접 테스트

1. `uvicorn app.main:app --reload --port 8000`
2. 브라우저에서 `http://localhost:8000/static/mic_test.html`
3. 연결 → 마이크 시작

`.env` 에서 `STT_PROVIDER=mock` 이면 키 없이도 3초마다 샘플 문장이 자막으로 오고 추천이 뜬다.
