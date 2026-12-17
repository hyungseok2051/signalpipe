# SignalPipe

공식 공개 API만으로 만든 **B2B 구매의도(Buying Intent) 신호 SaaS**의 MVP입니다.
미국·한국 법적 리스크 0%를 목표로, 스크래핑 없이 SEC EDGAR · USAspending.gov · GitHub · GDELT · Federal Register의 **문서화된 공개 API만** 호출합니다.

- 가격: Launch $59 / Growth $149 / Scale $399 (월, Polar.sh 체크아웃 연동 자리)
- 출시 목표: 2027-01-08 (스프린트 데드라인)
- 구축 비용: 0원 (모든 소스가 무료·무키)

---

## 1. 지금 실제로 동작하는 것

| 영역 | 내용 | 상태 |
|---|---|---|
| 수집 | SEC EDGAR 풀텍스트(8-K/S-1/10-K), USAspending 신규 수주, GitHub 공개 org 이벤트, GDELT 뉴스, Federal Register 규칙 | 4/5 라이브 검증, GDELT는 IP 레이트리밋으로 이 환경에서 차단 |
| 정규화 | 회사 엔티티 해석(CIK·티커·정규화 이름·별칭·퍼지·SEC ticker 인덱스), 교차 소스 중복 제거 | 동작 |
| 스코어링 | 0~100점 5요인(신호 강도 32% · 최신성 22% · ICP 적합 20% · 교차검증 14% · 금액 12%) | 동작 |
| 브리프 | 규칙 기반 "Why Now" (무슨 일 · 왜 지금 · 제안 앵글 · 오프닝 한 줄) + BYO-LLM 프롬프트 | 동작 |
| 전달 | Slack Incoming Webhook 다이제스트, HMAC-SHA256 서명 제너릭 웹훅, JSON/CSV 내보내기 | 동작(모의 서버로 테스트) |
| 자동화 | `run_signals.py ingest` 1회 실행 / `loop` 상시 워커 / Render cron / **웹 프로세스 내부 수집기(collector)** | 동작 |
| 웹 | 랜딩 · 가격 · 소스 출처 · 대시보드(필터·정렬·페이지) · 신호 상세 · ICP 워치리스트 · 다크/라이트 | 동작 |
| 무료 SEO 도구 | `/free/sec-8k-tracker` (실시간 EDGAR 검색), `/free/federal-award-alerts` (실시간 수주 피드) | 라이브 확인 |
| 테스트 | 오프라인 219 통과 / 7 스킵, 라이브 6 통과 / 1 스킵 | `pytest` |

실측 데이터 예시(2026-12-08 로컬 DB): 신호 72건 · 회사 47곳 · 평균 62.6점 · A 11 / B 49 / C 12.
샘플은 `samples/` (JSON, CSV, 브리프 1건)에 있습니다.

---

## 2. 구조

```
work/signalpipe/
├── app/
│   ├── config.py            # 환경변수 기반 설정, 기본 ICP
│   ├── db.py                # SQLAlchemy 엔진/세션, SQLite WAL
│   ├── models.py            # Company, Signal, Watchlist, DeliveryChannel/Log, RunLog
│   ├── entity.py            # 이름 정규화·별칭·퍼지·CIK/티커 해석, SIC→산업
│   ├── scoring.py           # 신호 분류, 0~100 스코어, Why-Now 브리프, LLM 프롬프트
│   ├── pipeline.py          # 수집→해석→중복제거→스코어→저장→(전달)
│   ├── delivery.py          # Slack 블록, HMAC 웹훅, 전달 로그
│   ├── export.py            # JSON/CSV
│   ├── company_index.py     # SEC company_tickers.json 30일 캐시
│   ├── seed.py              # 데모 워치리스트 8곳
│   ├── connectors/
│   │   ├── base.py          # HttpClient(10s 타임아웃·재시도·백오프·스로틀), RawSignal
│   │   ├── sec_edgar.py     # efts.sec.gov 풀텍스트 + 8-K item 코드 매핑
│   │   ├── usaspending.py   # new_awards_only 수주 검색
│   │   ├── github_events.py # org 이벤트 집계(릴리스/모멘텀)
│   │   ├── gdelt.py         # DOC 2.0, 6초 스로틀, 429 명시 처리
│   │   └── federal_register.py
│   ├── api/                 # routes_api.py(JSON API), routes_web.py(SSR 화면·무료도구)
│   ├── templates/           # Jinja2 (base, index, pricing, dashboard, detail, watchlist, free_*, sources, 404)
│   └── static/              # style.css, app.js (외부 CDN 0개)
├── tests/                   # 226 케이스 (오프라인 219 + 라이브 7)
├── run_signals.py           # CLI: ingest/loop/check/export/rescore/seed/stats/serve
├── Dockerfile · render.yaml · .env.example · .gitignore
├── DEPLOY_SIGNALPIPE_KO.md  # 배포 절차(한국어)
├── LIVE_SMOKE_RESULTS.md    # 라이브 검증 결과
└── samples/                 # 실데이터 샘플
```

---

## 3. 빠른 시작

```bash
cd work/signalpipe
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # SEC User-Agent에 실제 연락 이메일을 넣으세요

python run_signals.py seed            # 데모 워치리스트 8곳
python run_signals.py check           # 소스별 라이브 헬스체크
python run_signals.py ingest --days 7 # 1회 수집·스코어링
python run_signals.py serve           # http://localhost:8000
```

`ingest`는 GDELT 429 상황에서 약 40초 걸립니다(재시도 포함). 나머지 소스만 돌리려면:

```bash
python run_signals.py ingest --sources sec_edgar,usaspending,github,federal_register
```

---

## 4. CLI

| 명령 | 설명 |
|---|---|
| `ingest [--days N] [--deliver] [--sources ...] [--json]` | 1회 수집. `--deliver`면 임계점 이상 신호를 Slack/웹훅으로 전송 |
| `loop [--interval 900] [--deliver]` | 상시 워커(SIGTERM/SIGINT 정상 종료). cron 없는 호스팅용 |
| `check` | 소스별 1회 호출 · 지연 · 결과 수 출력(장애 판별) |
| `export --format json\|csv [--out PATH]` | 파일 내보내기 |
| `rescore` | ICP를 바꾼 뒤 전체 재점수화 |
| `seed` | 데모 워치리스트 생성(멱등) |
| `stats` | DB 요약 |
| `serve [--port 8000]` | 웹 실행 |

### 내부 수집기 (collector)

Render Free에는 cron이 없고 디스크도 휘발성이므로, 웹 프로세스가 직접 수집 주기를 돌립니다(`app/collector.py`).

- 기동 시 신호가 0건이거나 마지막 성공 실행이 `SIGNALPIPE_COLLECTOR_INTERVAL_MINUTES`(기본 60분)보다 오래됐으면 바로 1회 수집
- 이후 같은 간격으로 계속 수집(인스턴스가 잠들면 깨어날 때 다시 1회)
- 성공·부분·실패 **모든 실행이 `run_log` 행으로 남습니다**. 실패는 별도 트랜잭션으로 기록되므로 롤백과 함께 사라지지 않습니다.
- 상태 확인: `GET /api/health`의 `collector` 블록(`last_status`, `last_new_signals`, `last_errors`, `next_run_at`)과 `last_run_errors`
- 끄려면 `SIGNALPIPE_COLLECTOR=0`

---

## 5. 스코어 산식

```
score = 100 × (0.32·신호강도 + 0.22·최신성 + 0.20·ICP적합 + 0.14·교차검증 + 0.12·금액)

신호강도  M&A 1.0 · IPO 0.95 · 투자유치 0.92 · 연방수주 0.85 · 중요계약 0.78 · 임원변경 0.72 …
최신성    2^(-경과일/7)  (7일 반감기)
ICP적합   0.5·산업 + 0.25·지역 + 0.25·규모  (모르면 중립값)
교차검증  min(1, 0.3 + 0.25·(소스수-1) + 0.15·(신호종류-1))
금액      min(1, log10(1+금액)/10)  (없으면 0.35)
```

등급: A+ ≥85 · A ≥70 · B ≥55 · C ≥40 · D <40.
모든 점수는 `score_breakdown` JSON으로 함께 저장되어 근거를 화면에서 볼 수 있습니다.

ICP는 `.env`의 `SIGNALPIPE_ICP` JSON으로 교체합니다(산업·규모·지역·신호가중치·감시 키워드).

---

## 6. 합법성·데이터 출처

- SEC EDGAR 풀텍스트 검색 API(`efts.sec.gov`) — SEC가 요구하는 연락처 포함 User-Agent 전송, 초당 5회 이하
- USAspending.gov 수주 검색 API — 무키, 신규 수주만
- GitHub REST 공개 이벤트 — 공개 데이터, 토큰은 선택(한도 상향)
- GDELT DOC 2.0 — 6초 간격 스로틀, 429 시 명시적 백오프
- Federal Register API — 공개 규칙/공고

스크래핑·로그인 우회·개인정보 처리는 없습니다. 모든 신호는 원문 링크를 보존합니다.
`/sources` 페이지와 `/api/sources`에서 코드에 박힌 출처를 그대로 확인할 수 있습니다.

---

## 7. 테스트

```bash
pytest                                   # 오프라인 219 통과, 라이브 7 스킵
pytest -m live --run-live -s             # 실제 공개 API 호출(6 통과, 1 스킵=GDELT 레이트리밋)
```

- 엔티티·스코어링·커넥터 파싱(픽스처)·중복제거·파이프라인·전달(HMAC)·API·웹·CLI·보안 가드
- 보안 가드: 스크래핑 라이브러리 미사용, 하드코딩 시크릿 없음, 커넥터 도메인 화이트리스트, `.env` 미커밋

---

## 8. 알려진 제약 (출시 전 정리)

1. **GDELT**: 이 작업 환경의 공유 IP가 계속 429를 받아 라이브 검증 불가. 코드·단위테스트는 완료. 배포 서버에서 `python run_signals.py check`로 재확인 필요.
2. **Polar.sh**: 체크아웃 URL 3개가 플레이스홀더입니다. 실제 상품 링크로 교체해야 결제가 됩니다.
3. **인증 없음**: MVP라 대시보드가 공개입니다. 유료 전환 시 `SIGNALPIPE_DASHBOARD_TOKEN` 게이트 또는 Polar 고객 포털 연동이 필요합니다.
4. **SQLite 기본값**: 단일 인스턴스·cron 1개면 충분. Render 배포 시 `SIGNALPIPE_DATABASE_URL`을 Postgres로 지정하세요.
5. **무료 티어 데이터 수명**: 디스크가 휘발성이라 재시작하면 DB가 비워집니다. 내부 수집기가 재시작 직후 다시 채우며, `/api/health`의 `signals_total`로 확인합니다.
6. **미국 데이터 중심**: ICP·키워드만 바꾸면 한국 공공데이터 API로도 확장 가능하지만, 이번 MVP 범위에는 없습니다.

배포는 [DEPLOY_SIGNALPIPE_KO.md](DEPLOY_SIGNALPIPE_KO.md), 검증 기록은 [LIVE_SMOKE_RESULTS.md](LIVE_SMOKE_RESULTS.md)를 보세요.
