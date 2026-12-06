# AI 파이프라인 (개발자 B) — v1.0 (11/25 확정본)

현장 음성 → **CLOVA Speech 실시간 스트리밍** → 텍스트 버퍼(최근 10초) → **GPT-4o-mini** 의도 분류 → 오퍼레이터 추천 카드

+ 쉬운 글·번역 API (`POST /api/ai/easy-text`, `/api/ai/translate`)

## 파일

```
app/
├── routers/operator.py      오퍼레이터 WebSocket (/api/ws/operator, 인증 없음)
├── routers/ai.py            쉬운 글·번역 API (/api/ai/easy-text, /api/ai/translate)
└── ai/
    ├── config.py            .env 설정
    ├── intents.py           intent 목록·우선순위·설명(프롬프트용)
    ├── buffer.py            최근 N초 텍스트 버퍼
    ├── classifier.py        GPT-4o-mini 분류기 + 프롬프트 v1 (+ 개발용 키워드 분류기)
    ├── pipeline.py          세션 하나의 흐름: 오디오 → STT → 버퍼 → 분류 → 추천 카드
    ├── textgen.py           쉬운 글 요약·번역 (GPT-4o-mini / mock)
    └── stt/
        ├── __init__.py      STT 세션 인터페이스 (업체 교체 가능)
        ├── clova.py         CLOVA gRPC 스트리밍
        ├── mock.py          개발용 가짜 STT
        └── proto/           nest.proto + 생성 코드
static/
├── mic_test.html            마이크 테스트 페이지 (개발용)
└── pcm-worklet.js           16kHz PCM16 변환 AudioWorklet (프론트 재사용 가능)
scripts/
├── eval_intent.py           분류 평가 (정확도·혼동행렬·오경보)
├── clova_file_test.py       CLOVA 단독 테스트 (WAV 파일 → 인식 결과)
└── gen_proto.sh             nest.proto → Python 코드 생성
tests/
├── test_ai_pipeline.py      버퍼·분류기·파이프라인
├── test_clova_grpc.py       CLOVA 클라이언트 (로컬 가짜 gRPC 서버)
├── test_operator_ws.py      WebSocket 통합
├── test_ai_text_api.py      쉬운 글·번역 API
└── data/intent_testset.csv  분류 테스트셋 61문장
```

## 실행 순서

```bash
pip install -r requirements.txt
cp .env.example .env          # 처음 한 번
pytest -q                     # 키 없이 전부 통과해야 함
uvicorn app.main:app --reload --port 8000
# http://localhost:8000/static/mic_test.html
```

### 1) 키 없이 (mock)
`.env`: `STT_PROVIDER=mock`, `LLM_PROVIDER=mock` → 마이크를 켜면 3초마다 샘플 문장 + 추천.
프론트가 오퍼레이터 화면을 붙일 때 이 모드를 쓰면 된다.

### 2) GPT-4o-mini 평가
`.env`: `OPENAI_API_KEY=sk-...`
```bash
python -m scripts.eval_intent --provider mock     # 기준선 (키워드 규칙)
python -m scripts.eval_intent --provider openai   # GPT-4o-mini
```
- 볼 것: **오경보(NONE → 추천)**, **비상 놓침**, 혼동행렬에서 자주 섞이는 쌍
- 문장별 결과는 `tmp/eval_*.csv` (엑셀로 열림)
- 프롬프트는 `app/ai/classifier.py` 의 `build_system_prompt()`, 설명은 `app/ai/intents.py` 의 `DEFINITIONS`

### 3) CLOVA 연결
1. 네이버 클라우드 콘솔 → CLOVA Speech → **스트리밍 인식** Domain 생성 → Secret Key (Free 플랜은 스트리밍 불가)
2. **`app/ai/stt/proto/nest.proto` 를 공식 문서 파일과 대조** → 다르면 덮어쓰고 `bash scripts/gen_proto.sh`
3. `.env`: `CLOVA_SECRET_KEY=...`
4. 파일로 먼저 확인
   ```bash
   ffmpeg -i 녹음.m4a -ar 16000 -ac 1 -sample_fmt s16 test.wav
   python -m scripts.clova_file_test test.wav
   ```
5. 되면 `.env`: `STT_PROVIDER=clova` → 마이크 테스트 페이지로 실시간 확인

## 설계 메모

- **CLOVA 요금**: 요청 단위 15초 올림 과금 → 청크마다 요청하지 않고 **연결 하나로 스트리밍**.
  오디오가 30초(`STT_IDLE_TIMEOUT_SEC`) 안 오면 연결을 닫고, 다시 오면 새로 연다.
- **확실하지 않으면 NONE**: 프롬프트 규칙 + 코드에서 이상한 응답·타임아웃·오류는 전부 `NONE` → 추천 없음.
- **우선순위**: `FIRE > POWER_OUT > PAUSE > DELAY > INTERMISSION > ETIQUETTE` (프롬프트에 명시)
- **추천 대상** = `LLM_INTENTS ∩ TEMPLATE_INTENTS` (6개). `NONE` 은 템플릿 없음, `INFO` 는 LLM 이 안 뱉음.
- **템플릿 조회**: B 코드는 `store.templates_for_intent(intent)` 하나만 쓴다 (`app/ai/pipeline.py`). `templates.json` 을 직접 읽지 않는다.
  DB 로 바꿀 때 지켜줄 것: 함수 이름, **동기 함수**(async 아님), 반환 = 템플릿 dict 목록(`GET /api/templates` 항목과 같은 키).
- **모드 전환**: `.env` 의 `STT_PROVIDER`, `LLM_PROVIDER`. 자동 전환 없음. 실제 모드인데 키가 없으면 해당 기능만 꺼지고 `error` 를 한 번 보낸다.
- **인증 없음**: 11/10 회의에서 로그인 제외.
- **픽토그램 키**: 디자인팀 확정 전. 확정되면 `data/templates.json` 의 `pictogram` 만 고친다 (코드 변경 없음).
- **문구 다섯 개**: `text_ko` 안내 원문 · `text_easy` 쉬운 글(관객 화면 큰 글씨) · `text_en/zh/ja` 쉬운 글의 번역.
- **추천 카드**: 추천 1건 = 카드 1장 = 그 상황의 첫 템플릿. 10분(`SUGGESTION_TTL_SEC`) 뒤 소멸. 지연·인터미션·중단은 멘트 속 시간(`minutes`, `target_time`)을 같이 보내고 90초 안의 이어지는 시간 멘트로 갱신(`app/ai/timeparse.py`). 형식은 `docs/WS_OPERATOR.md`.
- **AI_FAILED**: 분류 호출이 실패하면 결과는 `NONE`(추천 없음)이고, 오퍼레이터에게 `AI_FAILED` 를 30초에 한 번 알린다.
- **쉬운 글·번역**: 입력 칸을 채우는 용도. `{minutes}` · `{end_time}` 이 결과에서 빠지면 실패(503 `ai_unavailable`)로 처리.
  easy-text 는 쉬운 글만 돌려주고, 번역은 프론트가 이어서 `/api/ai/translate` 를 부른다 (OP-11 에서 쉬운 글을 고친 뒤 번역하므로).
  `targets` 로 언어별 호출이 가능하다 (OP-04 정정 화면의 "EN 완료 · ZH 생성 중").
- **템플릿 문구를 바꿨는데 화면에 그대로면**: DB 는 비어 있을 때만 `templates.json` 을 넣는다. 로컬에서는 `safeq.db` 를 지우고 서버를 다시 켠다.
- **공연 녹음 금지**: 오디오는 저장하지 않는다. `DEBUG_SAVE_AUDIO=true` 일 때만 `tmp/recordings/` 에 저장 (gitignore 됨).
