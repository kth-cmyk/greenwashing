# 🌿 친환경 광고 주장 근거 대조 · 그린워싱 위험 신호 검증 시스템

> 서울과학기술대학교 건축프로그래밍 2반 2조@2026 — **Python(데이터 파이프라인·검증 엔진) + Java(Spring Boot 웹앱)** 이중 언어 시스템

카탈로그의 "친환경", "VOCs 저감", "라돈 차단" 같은 광고 주장을 **공식 인증 DB(환경표지, GR, 환경성적표지, 저탄소제품, HB마크, 에너지효율 보조)**와 대조하여
근거가 없는 주장을 자동으로 찾아내는 시스템입니다. **한국어 카탈로그와 영어 데이터시트(TXT·CSV·MD·PDF·HTML·DOCX·XLSX·이미지) 모두** 검증합니다.

판정은 `확인 · 주의 · 경고 · 판정 불가` 4단계이며, 인증 32종과 주장 22종을 범위·속성으로 분류해 **검색 가능한 인증 목록과 DB 현황 내 지원 인증**을 함께 제공합니다. 데이터 종류 28종의 구현 현황은 [`docs/데이터_종류_총정리.md`](docs/데이터_종류_총정리.md), 정확도 근거는 [`docs/정확도_평가.md`](docs/정확도_평가.md)에 정리했습니다.

---

## 0. 저장소 안내

이 저장소에는 **실행 코드·테스트·문서**만 올립니다.

- **포함**: Python 파이프라인·검증 엔진, Java Spring 웹앱, 테스트, `docs/`, `eval/`
- **제외**: `greenwashing.db`(약 811MiB / 850MB), 수집 원본(`data/`, `inbox/`), PDF·XLSX·CSV·PPTX, 동봉 런타임(`python/`, `jre21/`, `tesseract/`), `tessdata/`(한국어 OCR용, 4장 참고), `deploy/`, `versions/`, 샘플·테스트 PDF, 발표·배포 도구
- **API 키**: `config.local.example.json`을 복사해 `config.local.json`에 넣거나 `ODCLOUD_SERVICE_KEY` 환경변수를 사용합니다. `config.local.json`은 커밋하지 않습니다.
- **참고**: `docs/` 일부 문서는 로컬 전체 작업공간 기준이라 저장소에 없는 `versions/`, `deploy/`, `test_matrix.py` 등을 언급할 수 있습니다.

DB와 원본 자료가 없으면 아래 4장의 "준비" 절차로 다시 만들 수 있습니다.

---

## 1. 시스템 구성

```
[건축자재 카탈로그·데이터시트 .txt/.csv/.pdf — 한/영]
        │  업로드 / 직접 입력
        ▼
┌──────────────────────────────────────────┐
│ Java Spring Boot 웹앱 (8080)              │  ← 화면 (Ink & Paper)
│  탭: 검증 · DB현황 · 제품검색              │
│  resources/static/css/ink/ (자체 토큰)     │
└──────────────┬───────────────────────────┘
               │ REST API (JSON, multipart)
               ▼
┌──────────────────────────────────────────┐
│ Python Flask API (5000)                   │  ← 검증 엔진
│  engine.py — 한·영 주장 사전, PDF 추출    │
│  taxonomy.py — 인증 32종·주장 22종 분류   │
│  coverage.py — 커버리지·정확도 리포트     │
└──────────────┬───────────────────────────┘
               │ SQL 조회
               ▼
┌──────────────────────────────────────────┐
│ SQLite : greenwashing.db (단일 파일)      │
│  products / certifications / prices       │
│  carbon / pdf_text / pdf_cert_hits        │
└──────────────────────────────────────────┘
```

## 2. 데이터 처리 결과 (원본 파일 + 공공 API + HB마크 크롤링 → 1개 DB)

| 원본 | 규모 | 적재 |
|---|---|---|
| 한국환경산업기술원_친환경건설자재정보_20260610.csv | 31,439행 | ✅ (중복) |
| 2026 친환경건설자재정보 DB.csv | 31,439행 | ✅ (위와 완전 중복 → 병합) |
| 2026greeninfo_excel.xlsx (환경표지·GR / 환경성적표지) | 54,614 + 3,261행 | ✅ |
| 붙임. 환경표지 인증제품 현황(20260930).xlsx (세부내역) | 246,354행 | ✅ (초기) |
| 붙임. 환경성적표지 유효인증 제품목록(2026.9.30.).xlsx (4시트) | 3,676행 | ✅ (초기) |
| 붙임. 환경표지 인증제품 현황(20261030).xlsx (세부내역) | 247,259행 | ✅ 2026-11-26 증분 |
| 붙임. 환경성적표지 유효인증 제품목록(2026.10.31.).xlsx (4시트) | 3,741행 | ✅ 2026-11-26 증분 |
| PDF 4종 + 데모 2종 (다인증/가격정보/조달등록/총괄본) | 1,699페이지 (원본 1,696 + 데모 3) | ✅ 전문 텍스트 + 인증번호 연결 |
| 한국공기청정협회 HB마크 인증현황 | 786행 | ✅ 2026-12-04 저속 크롤링 |
| 한국에너지공단 에너지소비효율 API (4채널) | 42,090행 | ✅ 2026-12-03 보조 수집 (창세트·변압기·삼상유도전동기·멀티히트펌프, 판정 미사용) |
| 공공데이터포털 환경표지·환경성적표지 누락 보강 | 789 인증 (만료 583 포함) | ✅ 2026-12-07 과거 인증 보강 |
| 에코스퀘어 월별 인증현황·취소 공고 | 235 게시글 / 첨부 1.25GiB | ✅ 2026-12-07 `ecs_*` 적재 |

**병합 결과**

| 테이블 | 행 수 | 내용 |
|---|---|---|
| products | **174,796** | 제품(이름·업체·규격·분류, 다중 출처 병합) |
| certifications | **62,112 고유 / 175,875 연결** | 인증(스킴·번호·유효기간·사유). 이전 버전·비활성 872행 별도 보존 |
| prices | **42,486** | 가격(중복 제거, 최신 출처 우선) |
| carbon | **3,674** | 환경성적표지 탄소값 |
| pdf_text | **1,699** | PDF 페이지별 전문 (원본 1,696 + 데모 3) |
| pdf_cert_hits | **285** | PDF 속 인증번호 ↔ 제품 연결 |
| merge_report | **139,065** | 충돌·통합 기록 (`merge_report.csv`) |
| sources | **13 채널** | 파일·API·크롤링 수집 채널 (`source_registry`) |
| ecs_label_products | **943,947** | 환경표지 월별 엑셀 통합 (중복 제거, 26,764 인증) |
| ecs_epd_products | **43,789** | 환경성적표지 월별 엑셀 통합 (5,605 인증) |
| ecs_cancellations | **365** | 취소 공고 (환경표지 353 + 환경성적표지 12, 사유 포함) |

위 표는 2026-12-07 과거 인증 보강·에코스퀘어 적재 후 수치입니다. 채널별 기준일·수집일시·반영일시는 사이트의 DB 현황 화면 또는 `GET /api/sources`에서 확인합니다.

공개 API에만 남아 있던 누락 인증 789건(환경표지 627, 환경성적표지 162)을 추가했습니다. 이 중 583건은 이미 만료된 인증입니다. 기존 인증·제품은 수정하거나 비활성화하지 않았고, 같은 인증번호가 이미 있으면 건너뜁니다.

에코스퀘어 취소 공고 365행을 반영해 **309개 인증(309개 제품)** 을 `status='cancelled'`로 표시했습니다. 이 중 14건은 기존 인증 행을 갱신했고, 295건은 DB에 없던 인증·제품을 새로 만들었습니다. 취소 사유와 취소일은 `certifications.cancel_reason`, `certifications.cancel_date`에 남습니다.

**병합 규칙**
1. **중복 제거**: 동일 CSV 2개는 완전 중복 → 1건으로 병합
2. **겹치지 않는 필드는 전부 보존**: 가격은 CSV에, 인증기간은 엑셀에, 탄소정보는 환경성적표지에 → `products.extra` JSON에 모두 적재
3. **충돌 시 최신 우선**: 인증종료일이 늦은 값, 최근 파일의 값 채택 + 충돌 이력 기록
4. **제품 연결**: 제품은 이름+업체로 식별하고, 인증번호 하나가 여러 제품에 연결될 수 있음. 인증 건수는 고유 인증번호 기준으로 표시

## 3. 폴더 구조

저장소에는 실행에 필요한 코드·테스트·문서만 있습니다.

```
건검프2조/
├─ README.md
├─ requirements.txt
├─ .github/workflows/ci.yml       GitHub Actions (Python 테스트 + Java 빌드)
├─ 실행.bat                       설치된 Python/JDK로 실행
├─ 전체빌드.bat                   DB 구축 + 수집 + Java 빌드 (1회)
├─ run_collect.bat                월간 증분 수집 순서
├─ register_task.ps1              매월 1일 03:00 작업 등록
├─ api.py                         Flask REST API (5000)
├─ engine.py                      카탈로그 → 주장 추출 → DB 대조 → 4단계 판정
├─ input_readers.py               TXT·PDF·HTML·DOCX·XLSX·이미지 → 텍스트
├─ web_fetch.py                   지정한 URL 1개만 읽기
├─ taxonomy.py                    인증 32종·주장 22종 분류
├─ coverage.py                    커버리지·정확도 리포트
├─ data_catalog.py                데이터 28종 구현 현황
├─ product_categories.py          제품 분류 정규화·검색 필터
├─ ingest_config.py               수집 채널·우선순위·키 로드
├─ job_control.py                 작업 취소 상태
├─ ocr_runner.py                  Tesseract subprocess 실행·취소
├─ build_db.py                    엑셀/CSV → DB
├─ build_hb_db.py                 HB마크 → DB
├─ build_pdf_db.py                PDF → 텍스트·인증번호 DB
├─ categorize_products.py         제품 분류 백필
├─ migrate.py                     수집 스키마·이력 테이블
├─ repair_pdf_text.py             PDF 텍스트 복원 도구
├─ collect.py                     월간 증분 수집·검증·반영
├─ backfill_history.py            공개 API에만 남은 과거 인증 중 누락분 추가
├─ ecosq_api.py                   에코스퀘어 게시판·첨부파일 클라이언트
├─ ecosq_collect.py               인증현황·취소 공고 게시글과 첨부 수집
├─ ecosq_parse.py                 월별 엑셀·취소 PDF/HWP 파싱
├─ ecosq_ingest.py                ecs_* 테이블 적재 (중복 제거)
├─ ecosq_apply.py                 취소 공고를 products/certifications에 반영
├─ ecosq_report.py                적재 결과 요약
├─ hwp5_content.py                HWP → content.xml (pyhwp, 검증 끔)
├─ crawl_hb.py                    HB마크 저속 크롤러
├─ evaluate.py                    골든셋 평가
├─ verify_db.py                   DB 검증
├─ verify_energy.py               에너지 데이터 반영 확인
├─ test_collect.py                정규화·날짜·우선순위 테스트
├─ test_inputs.py                 입력 추출·URL 보안 테스트
├─ test_jobs.py                   작업 취소 테스트
├─ test_search.py                 검색 필터·정렬·페이지 테스트
├─ test_ecosq.py                  에코스퀘어 파싱·취소 판정 테스트
├─ eval/
│   ├─ build_golden.py
│   ├─ golden_set.jsonl
│   ├─ golden_meta.json
│   └─ accuracy.json
├─ docs/
│   ├─ UI_디자인.md
│   ├─ 데이터_종류_총정리.md
│   └─ 정확도_평가.md
└─ java-web/                      Spring Boot 웹앱 (8080)
    ├─ build.gradle
    ├─ settings.gradle
    ├─ gradlew / gradlew.bat
    └─ src/
        ├─ main/java/com/greenwash/
        │   ├─ GreenwashingApplication.java
        │   ├─ PythonApiService.java
        │   └─ VerifyController.java
        ├─ main/resources/
        │   ├─ application.properties
        │   ├─ static/css/ink/
        │   ├─ static/js/ink.js
        │   ├─ static/fonts/
        │   └─ templates/
        └─ test/java/com/greenwash/
```

**저장소에 없는 것**: `greenwashing.db`, 수집 원본(`data/`, `inbox/`), `tessdata/`, `deploy/`, `versions/`, 동봉 런타임(`python/`, `jre21/`, `tesseract/`), 샘플·테스트 PDF, 발표·배포 도구.

## 4. 실행 방법

### 준비 (한 번만)
```bash
pip install -r requirements.txt
```
스캔 이미지 PDF 검증(OCR)을 쓰려면 **Tesseract 5 이상**이 필요합니다.
- Windows: `winget install -e --id UB-Mannheim.TesseractOCR`
- Linux: `apt install tesseract-ocr`
- 한국어 OCR을 쓰려면 프로젝트에 `tessdata/` 폴더를 만들고 `kor.traineddata`와 `eng.traineddata`를 넣습니다. 두 파일은 https://github.com/tesseract-ocr/tessdata 에서 받습니다.
- `tessdata/`가 없으면 OCR은 영어(`eng`)로만 동작합니다. 따라서 한국어 스캔 PDF는 글자가 제대로 인식되지 않습니다.
- Tesseract가 없어도 앱은 실행됩니다. 이때 스캔 PDF를 올리면 "OCR 엔진 미설치" 안내가 뜹니다.

Java: **JDK 21 이상** (권장: https://adoptium.net/ Temurin).

PDF 쪽수 사전 확인: **PDF.js 3.11.174**(Apache 2.0)를 `java-web/src/main/resources/static/js/`에 포함해 사용합니다. CDN 없이 동작합니다.

### 바로 실행
`실행.bat` 더블클릭 → Python API + Java 웹앱이 함께 뜹니다 → http://localhost:8080

### 처음부터 구축
`전체빌드.bat` 실행 (패키지 설치 → DB 구축 → HB → PDF → 수집 스키마 → 에너지 API → 반영 확인 → Java 빌드)

### 수동 실행
```bash
# 1) DB 구축 (이미 되어 있으면 생략)
python build_db.py
python build_hb_db.py
python build_pdf_db.py
python migrate.py
python categorize_products.py --apply
python collect.py --source energy --apply
python verify_energy.py

# 2) Python API (5000)
python api.py

# 3) Java 웹앱 (8080) — 다른 창에서
cd java-web
gradlew.bat build -x test
java -jar build/libs/greenwashing-0.0.1-SNAPSHOT.jar
```

DB와 원본 자료는 저장소에 없으므로, 처음 구축하려면 별도로 보관한 원본 파일이 필요합니다.

## 5. API 명세 (Python, 포트 5000)

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/api/health` | 서버 상태 + 제품 수 |
| POST | `/api/verify` | 검증 (multipart `file` 또는 JSON `text`). 쿼리 `?ocr=0`으로 OCR 끄기 |
| POST | `/api/fetch-url` | 지정한 URL 1개에서 검증 텍스트 추출. 링크 탐색·크롤링 없음 |
| GET | `/api/products/search` | 제품 검색. `q`, `category`, `scope`, `scheme`, `status`, `cert_no`, `sort`, `order`, `page`, `limit` |
| GET | `/api/product-categories` | 정규화 제품 분류와 분류별 건수 |
| GET | `/api/products/<id>` | 제품 상세 (인증/가격/탄소, 인증 scope·attributes 포함) |
| GET | `/api/stats` | DB 통계 + 출처 카드용 채널 상태 |
| GET | `/api/sources` | 수집 채널별 기준일·수집일시·반영일시·건수·상태 |
| GET | `/api/certifications` | 인증 32종 검색. `q`, `scope`, `attribute`, `support` |
| GET | `/api/cancellations` | 에코스퀘어 취소 공고 목록. `q`, `scheme`, `page`, `limit` |
| GET | `/api/coverage` | 핵심 5종·범위별·국내·전체 커버리지 |
| GET | `/api/accuracy` | 골든셋 정확도 리포트 (`eval/accuracy.json`) |

예시 (TXT·CSV·MD·PDF·HTML·DOCX·XLSX·이미지 모두 가능):
```bash
curl -F "file=@카탈로그.txt" http://localhost:5000/api/verify
curl -F "file=@catalog.pdf" http://localhost:5000/api/verify   # PDF 데이터시트
curl -F "file=@scan.pdf" http://localhost:5000/api/verify      # 스캔 PDF → OCR 자동
curl -F "file=@카탈로그.html" http://localhost:5000/api/verify
curl -X POST -H "Content-Type: application/json" \
  -d '{"url":"http://www.geosanwood.com/interior.asp?location=002"}' \
  http://localhost:5000/api/fetch-url
curl "http://localhost:5000/api/certifications?q=HB"
curl "http://localhost:5000/api/coverage"
curl "http://localhost:5000/api/products/search?scheme=GR&status=valid"
curl "http://localhost:5000/api/cancellations?q=PF보드"
```

검증 응답에는 `as_of`가 포함됩니다. 이 값은 인증 유효기간을 판정한 한국 시간(KST) 기준 날짜입니다.

**오류 응답** — HTTP 400/500 + `{"code", "error"}` (Java는 상태코드와 error 키를 모두 검사해 배너로 안내):

| code | 상황 |
|---|---|
| `no_text` | 빈/공백 파일, 내용 없음 |
| `unsupported_type` | 지원하지 않는 형식 (HWP·ZIP 등) |
| `html_error` | HTML 해석 실패 |
| `docx_error` | DOCX 해석 실패 |
| `xlsx_error` | XLSX 해석 실패 |
| `image_ocr_error` | 이미지 OCR 실패 |
| `pdf_error` | 손상 PDF 등 해석 실패 |
| `pdf_no_text` | 텍스트 추출 불가(스캔본) |
| `ocr_unavailable` | 스캔 PDF/이미지인데 Tesseract 미설치 |
| `url_invalid` | URL 형식·스킴 오류, 주소 없음 |
| `url_blocked` | robots.txt 거부, 사설 IP, 서버 거부 |
| `url_timeout` | URL 응답 20초 초과 |
| `url_too_large` | HTML 10MB 또는 파일 20MB 초과 |
| `url_no_text` | URL에서 텍스트를 찾지 못함 |
| `url_js_required` | JavaScript 렌더링이 필요한 페이지 |
| `engine_error` | 엔진 내부 오류 |

### URL 입력 (정확한 1개 주소)

- 사용자가 준 URL 하나만 요청합니다. 페이지 안 링크·PDF 링크는 따라가지 않습니다.
- URL이 PDF·DOCX·XLSX·이미지를 직접 가리키면 그 파일만 읽습니다.
- HTML은 본문과 표를 텍스트로 추출하고, 메뉴·스크립트·푸터는 제거합니다.
- JavaScript로만 렌더링되는 페이지는 `url_js_required`로 안내합니다.
- `http`/`https`만 허용하고, localhost·사설 IP·클라우드 메타데이터 주소는 차단합니다.
- `robots.txt`를 확인하고, 막으면 읽지 않습니다.
- 제한: 타임아웃 20초, HTML 10MB, 파일 20MB, 텍스트 20만 자.
- 화면 흐름: `URL 불러오기` → 추출 텍스트 미리보기 → `이 텍스트로 검증`.

### 제품 검색 필터

- `category`: 정규화된 제품 분류. 원본 `category`가 아니라 `category_group`으로 묶습니다.
  - 예: `EL241.페인트`, `페인트 > 아크릴수지` → `도료·페인트`
  - 분류는 분류명과 제품명만 보고 정합니다. 업체명은 쓰지 않습니다.
- `scope`: `all`(기본), `name`, `company`, `model`
- `sort`: `name`, `company`, `category`, `cert_end`, `sources`
- `order`: `asc`, `desc`
- `page`, `limit`(10~200): 전체 건수와 페이지를 함께 반환
- 검색어 없이 `category`·`scheme`·`status`·`cert_no`만으로 조회할 수 있습니다.
- 화면에서는 분류·범위·정렬·순서·페이지 크기를 고를 수 있고, 결과 상단에 전체 건수와 현재 페이지가 표시됩니다.

## 6. 검증 판정 로직 (engine.py)

1. **입력 처리**: TXT·CSV·MD·HTML·DOCX·XLSX·이미지·PDF를 텍스트로 추출합니다. PDF는 **이중문자 아티팩트 복원**(`SSUUPPRROO` → `SUPRO`) 후, 텍스트 레이어가 없으면 **스캔 이미지 PDF로 판정 → OCR 자동 전환**(PyMuPDF 400dpi 렌더 + Tesseract kor+eng, 최대 6쪽). HTML은 본문·표만 남기고 메뉴·스크립트를 제거합니다. 업로드 최대 **120MB**(PDF는 텍스트 50MB·스캔 30MB), 텍스트 PDF는 최대 60쪽, 스캔 PDF OCR은 최대 30쪽, URL은 **정확한 주소 1개만** 읽습니다. PDF는 **브라우저에서 쪽수·용량·텍스트/스캔 유형을 먼저 확인**해 한도 초과 시 서버 전송 전에 업로드 차단 경고창으로 막습니다. 서버에도 같은 사전 확인이 있어 우회 업로드를 차단합니다. 업로드 검증은 **작업 대기열**로 처리됩니다. 동시 처리 1건, 대기 3건이며, 대기 4번째부터는 안내 페이지로 이동합니다. 대기 페이지에서 순번을 확인하고 취소할 수 있습니다. 처리 중에는 화면의 **취소 버튼**으로 언제든 중단할 수 있습니다. 원본 파일은 검증 후 즉시 삭제되고, 처리되지 않은 파일·분석 자료·결과는 최대 12시간 후 자동 삭제됩니다. 스캔 OCR은 페이지 단위로 **2개까지 병렬 실행**합니다(환경변수 `GREENWASH_OCR_WORKERS`, 기본 2, NAS 가용 RAM 약 4.4GB 기준). 이 한도는 NAS J1900/8GB에서 2분 예산으로 실측한 값입니다(텍스트 40쪽 77.9초, 스캔 OCR 6쪽 97.1초 / 7쪽 126.6초).
2. **언어 판별**: 한글/라틴 문자 비율로 한국어·English·혼합 자동 판별 (결과 화면에 표시)
3. **제품 식별**: 구두점 제거, 업체명·모델명·규격 일치 가점, 긴 제품명 우선, 2~3단어 묶음 검색, 업체명 후보 검색, 인증번호 `호` 제거를 반영합니다. 동일 제품명을 가진 업체가 여러 곳이면 업체명이 있을 때 해당 업체를 우선하고, 없으면 `판정 불가`로 처리합니다. 50% 미만은 '부분 일치 후보'로만 안내합니다.
4. **주장 추출**: 한·영 정규식 사전으로 22종 주장을 추출하고, 각 주장을 `환경성/기능성/건강성/실내공기질/자원순환/탄소/에너지/물/유해물질` 속성으로 분류합니다. 띄어쓰기 무시.
5. **판정**:
   - **확인** — 해당 공식 인증이 DB에 있고 유효기간 내이며, 인증유형·인증사유가 주장과 일치
   - **주의** — 관련 인증은 있으나 만료 / 유효기간 미상 / 인증유형·인증사유 불일치
   - **경고** — 공식 DB에 관련 근거가 없음
   - **판정 불가** — 제품 미식별, 기능성 시험성적서 범위, 건축물·국제 인증 등 DB 범위 밖. 에너지소비효율은 보조 데이터로 검색·현황에만 표시하고 판정에는 사용하지 않습니다.
6. **종합 등급** = 경고 > 주의 > 판정 불가 > 정상 우선. `판정 불가`는 근거 없음이 아니라 **현재 DB·분류 범위로 판정할 수 없음**을 뜻합니다.
7. **거짓 긍정 방지**: 환경표지 인증만으로 라돈/VOC를 `확인`하지 않도록 인증사유 키워드와 인증유형까지 대조합니다.
8. **보고서 분리**: 검증 직후에는 **자동 분석 보고서**를 보여 주고, 검토자가 주장별 판정과 의견을 저장하면 **최종 검증 보고서**가 생성됩니다. 최종 보고서는 검토자·검토 시각·수정 이력을 포함하고, 브라우저 인쇄/PDF 저장을 지원합니다. 보고서와 분석 자료는 12시간 후 만료됩니다.

### 설계 결정 — 왜 규칙(rule) 기반인가 (ML 미도입)

| 이유 | 설명 |
|---|---|
| 과업 성격 | 탐지 대상은 정의된 22개 주장 카테고리 — 패턴 매칭으로 높은 커버리지 확보 |
| **설명가능성** | 그린워싱 검증은 "왜 이 판정인가"(매칭 패턴 + 대조 인증)를 제시해야 함. ML은 블랙박스 |
| 학습 데이터 부재 | 라벨링된 주장 코퍼스 없음. 소량 라벨링은 과적합·검증 불가 |
| 견고성·유지보수 | 정규화(공백·대소문자·이중문자) + 동의어 사전으로 한·영·PDF 아티팩트 대응. 새 주장은 패턴 1줄 추가 |
| NAS 부담 | J1900에서 ML 추론 부담 없음 |

향후 선택지: 문장 임베딩으로 **놓친 주장 후보만 '검토 필요'로 보강**(규칙 대체 아님, 하이브리드).

## 7. UI — Ink & Paper

건축자재 심사 도구의 성격에 맞춰 **감사 보고서(audit report)** 은유의 자체 디자인 시스템을 적용했습니다.
`static/css/ink/`에 토큰과 컴포넌트를 분리하고, 외부 UI 프레임워크·CDN·Node 빌드 없이 순수 CSS로 구현했습니다(NAS·포터블 오프라인 대응).

| 구분 | 구현 |
|---|---|
| Tabs | 검증 · DB현황 · 제품검색 (01~03) |
| Color | Paper `#F7F5EF` · Ink `#0D1411` · Forest `#07301F`/`#0B5D3B` + 판정색(확인·주의·경고·판정 불가) |
| Typography | **Spoqa Han Sans Neo** 400/500/700 로컬 번들, display `clamp(36px~68px)` + 모노 라벨 |
| Layout | 딥그린 히어로 + KPI 스트립 + 번호형 섹션(01~04) + 헤어라인 규칙 |
| Verdict | 회전 도장(stamp) · 4색 판정 바 · 확인/주의/경고/판정 불가 카운트 |
| Supported | DB 현황에서 현재 지원·부분 지원 인증 6종과 DB 건수 표시 |
| Components | Tabs · Card · Dropzone · Button · Field · Badge · Tag · Table · Banner · Progress · Claim card |
| Responsive | 375 / 768 / 1024 / 1440 검증, 모바일에서 표를 라벨-값 행으로 전환 |
| 접근성 | WCAG AA 대비, focus-visible, 시맨틱 표, reduced-motion, skip link |
| Print | 보고서 출력용 인쇄 스타일 |

판정 색은 확인 `--forest-700`, 주의 `--amber-600`, 경고 `--seal-600`, 판정 불가 `--ink-400`이며, 색만으로 구분하지 않도록 도장·배지에 텍스트를 병기합니다.
상세 규격은 `docs/UI_디자인.md`, 정확도·커버리지 근거는 `docs/정확도_평가.md` 참조.

## 8. 시연 시나리오 (추천)

| 단계 | 내용 |
|---|---|
| 1 | 웹앱 접속 → **DB 현황 탭**(제품 174,796 / 고유 인증 62,112 / 단일 SQLite)과 현재 지원되는 인증 6종 소개 |
| 2 | 팀 보유 카탈로그 업로드 → 제품 자동 식별((주)케이씨씨, 환경표지 32245, HB마크 확인, 일치도 1.00, 종합 주의) |
| 3 | "HB마크" 주장 → HB마크 인증 제품은 **확인**, 공식 DB에 없는 제품은 **경고** 배지와 사유 표시 |
| 4 | **영문 데이터시트 PDF** 업로드 → 언어 English 자동 판별, formaldehyde·mold 주장 탐지 → DB 미등재로 경고 |
| 5 | **스캔 PDF** 업로드 → OCR 자동 추출(느림 안내) → OCR 칩 표시, 같은 인증번호 재확인 |
| 6 | **DB 현황 탭** → 현재 지원되는 인증 6종(환경표지·GR·EPD·저탄소·HB마크·MRA)과 DB 건수 제시 |
| 7 | 오류 내성 시연: 빈 파일·xlsx·120MB 초과 → 화이트라벨 500 없이 친화적 배너 안내 |
| 8 | 데이터 병합 이야기: CSV 2개 완전중복 병합, PDF 1,699페이지 DB화 (원본 1,696 + 데모 3), PDF 이중문자 복원 |

## 8-1. 오류 처리 정책 (Java ↔ Python 경계)

과거 이슈: Python이 400을 돌려줘도 Java가 상태코드를 무시하고 에러 JSON을 결과로 렌더링 → 없는 키 dot 접근 → 화이트라벨 500.

| 계층 | 정책 |
|---|---|
| Python API | 모든 실패를 `{"code", "error"}` 400/500으로 응답 |
| PythonApiService | 상태코드 + `error` 키 검사 → **예외로 승격**. stats는 실패 시 0으로 채운 안전 값 |
| VerifyController | 예외를 잡아 오류 배너로 렌더, 용량 초과는 flash redirect 배너 |
| 템플릿 | 없을 수 있는 키는 브래킷/세이프내비 접근(`result['extract']?.method`) |
| 최후 방어 | `error.html` 전용 화면 (화이트라벨 대체) |

검증 도구: `python -m unittest test_collect test_inputs test_jobs test_search test_ecosq` (단위 테스트 60개)

## 8-2. 커버리지·정확도·버전 보존

| 항목 | 결과·정책 |
|---|---|
| 핵심 제품/자재 인증 5종 | 환경표지·GR·환경성적표지·저탄소제품·HB마크 모두 지원 → 완전 지원률 100.0% |
| 국내 친환경 관련 인증 17종 | 완전 지원 5 / 부분 1 / 미지원 0 / 범위 밖 11 → 완전 지원률 29.4%, 데이터 반영률 35.3% |
| 분류한 인증 전체 32종 | 완전 지원 5 / 부분 1 / 미지원 0 / 범위 밖 26 → 완전 지원률 15.6%, 데이터 반영률 18.8% |
| 판정 정확도 | 123건 골든셋(기대 주장 131건) 기준 100.0%, baseline 47.3% |
| 제품 식별 정확도 | 100.0%, baseline 39.8% |
| 거짓 긍정률 | 0.0%, baseline 33.3% |
| 버전 보존 | 수정 전 파일을 `versions/<버전>/`에 복사하고 `manifest.json`에 SHA-256 기록 (로컬 전용, 저장소 미포함). v0.1 = 개선 전 baseline, v0.2 = 분류·커버리지, v0.4 = HB마크 편입·데이터 종류 총정리, v0.5 = 수집 전, v0.6 = 월간 증분 수집 반영, v0.7 = 입력 확장·URL 읽기, v0.8 = 제품 분류 검색 필터·업로드 120MB |

정확도 100%는 **공식 DB 레코드로 만든 123건 큐레이션 골든셋 기준**이며, 실제 임의 문서 전체 성능으로 일반화하지 않습니다. 표본 구성·혼동 행렬·한계는 [`docs/정확도_평가.md`](docs/정확도_평가.md)에 공개했습니다. 평가 기준일은 `eval/golden_meta.json`의 `as_of`(2026-11-06)로 고정해 날짜가 지나도 같은 조건으로 재현됩니다.

## 9. 향후 과제

- 건축물 인증 3종, 기술·공정 인증 4종, 국제 인증 15종의 단계적 편입
- 기능성 주장(방수·단열·흡음·난연)의 시험성적서 데이터 연계
- PDF 표 구조 정밀 파싱 (현재는 전문 텍스트 + 인증번호 연결 수준)
- 제품 식별 퍼지 매칭 (오타·표기 변형 대응)
- 별도 홀드아웃셋·실제 카탈로그 표본으로 정확도 일반화 검증
- NAS 재배포 및 운영 점검 (운영 문서는 저장소에 포함하지 않음)

## 10. 월간 증분 수집

매월 1일 03:00에 `run_collect.bat`이 실행됩니다. 작업 스케줄러 이름은
`GreenwashingMonthlyCollect`이고, 등록은 `register_task.ps1`로 다시 할 수 있습니다.

| 순서 | 명령 | 대상 |
|---|---|---|
| 1 | `collect.py --inbox --apply` | `inbox/`에 넣은 에코스퀘어 XLSX |
| 2 | `collect.py --source mat --api --apply` | 공공데이터포털 15067983 |
| 3 | `collect.py --source energy --apply` | 에너지소비효율 4개 채널 |
| 4 | `crawl_hb.py --force` | KACA HB마크 저속 크롤링 |
| 5 | `collect.py --source kaca --apply` | 위 크롤링 결과 반영 |
| 6 | `backfill_history.py --source all --apply` | 공개 API에만 남은 누락 인증 보강 |

**규칙**

- DB를 다시 만들지 않습니다. 인증번호 기준으로 추가·수정만 합니다.
- 기준일이 최신인 자료가 이깁니다. 같은 날짜면 파일 > 크롤링 > API 순입니다.
- 현재 기준일보다 오래된 파일은 `--force-older` 없이는 거부합니다.
- 사라진 인증은 지우지 않고 `is_current=0`, `is_active=0`, `status='absent_in_latest'`로 남깁니다.
- 수정 전 제품 값은 `product_history`, 인증별 원본 요약은 `source_records`, EPD 영향값은 `epd_impacts`에 기준일별로 남깁니다.
- 에코스퀘어 파일은 자동 다운로드하지 않습니다. 최신 XLSX를 `inbox/`에 넣으면 파일명 날짜(없으면 수정일)를 기준일로 씁니다.
- KACA는 `kth@g.seoultech.ac.kr` UA와 6~10초 간격을 지키고, 차단 우회를 하지 않습니다. 수집이 실패하면 기존 `hb_items.jsonl`을 유지합니다.
- API 키는 `config.local.json`의 `odcloud_service_key` 또는 `ODCLOUD_SERVICE_KEY` 환경변수에서 읽습니다. 코드에 넣지 않습니다. 형식은 `config.local.example.json`을 복사해 채웁니다. 이 파일은 공유·배포 대상에서 빼야 합니다.
- `backfill_history.py`는 기존 자료를 대체하지 않고, 인증번호가 DB에 아예 없는 건만 추가합니다. 실수로 다시 실행해도 같은 인증은 중복되지 않습니다.

**공개 API가 주는 과거 범위**

| API | 전체 행 | 고유 인증 | 만료 인증 | 인증 시작일 범위 | DB에 없던 인증 |
|---|---:|---:|---:|---|---:|
| 환경표지 15043624 | 240,695 | 8,829 | 1,403 | 2023-02-01 ~ 2026-01-30 | 627 |
| 건설자재 15067983 | 31,439 | 4,464 | 1,016 | 2022-03-18 ~ 2026-06-10 | 0 |
| 환경성적표지 15089157 | 3,471 | 3,343 | 211 | 2023-07-18 ~ 2026-06-30 | 162 |

공개 API는 전체 인증 이력을 주지 않습니다. 위 시작일보다 오래된 인증 주기는 돌려주지 않습니다. 환경표지의 `최초인증일`은 2000년까지 있지만, 그건 현재 인증에 붙은 최초 인증 날짜 한 개이고 과거 인증 행 전체가 아닙니다. 그래서 2022년 이전의 만료 인증은 현재 API만으로 복원할 수 없습니다.

**확인 위치**

- 실행 로그: `logs/run_collect.log`, `logs/collect_YYYYMMDD.log`
- 원본 보관: `data/raw/<그룹>/`
- 수집 이력: `source_registry`(채널별 기준일·수집일시·반영일시·상태), `ingest_runs`(실행별 신규·변경·비활성 건수)
- 사이트 DB 현황의 데이터 출처 카드에 채널별 기준일·수집일시·반영일시·건수·상태가 표시됩니다.

에너지 API 전체 수집은 약 1~2시간, KACA 상세 크롤링은 약 1.5~2시간 걸립니다. 작업은 로그온 상태에서 실행되므로 3시에 PC가 꺼져 있으면 다음 로그온 후 `StartWhenAvailable` 설정에 따라 실행됩니다.

## 11. 에코스퀘어 인증취소·과거 인증현황

공개 API가 2022~2023년 이후만 돌려주기 때문에, 그 이전에 발급·취소된 인증은 에코스퀘어 게시판의 월별 엑셀과 취소 공고로 보강합니다.

| 게시판 | 게시글 | 기간 | 첨부 |
|---|---:|---|---|
| 환경표지 인증제품현황 (BBS0144) | 178 | 2012-04-30 ~ 2026-11-30 | 월별 XLSX/XLS |
| 환경표지 인증취소현황 (BBS0146) | 38 | 2020-12 ~ 2023-11 | 취소 공고 PDF/HWP |
| 환경성적표지 인증제품현황 (BBS0077) | 19 | 2023-11-29 ~ 2026-11-30 | 월별 XLSX + 취소 공고 PDF |

2026-12-07 현재 BBS0144 목록 API는 178건을 돌려줍니다. 화면에서 본 187건은 작성 시점이나 캐시에 따른 차이일 수 있어, 현재 목록 178건을 모두 받았습니다. 취소 게시판 38건과 환경성적표지 19건을 더해 총 235개 게시글을 확인했습니다.

**수집·적재**

```bat
python ecosq_collect.py --all
python ecosq_ingest.py --apply
python ecosq_apply.py --apply
python ecosq_report.py --csv-dir data/ecosq/merged
```

`--csv-dir`를 주면 `ecs_label_products.csv`, `ecs_epd_products.csv`, `ecs_cancellations.csv`를 만들어 엑셀에서 바로 열 수 있습니다.

- `ecosq_collect.py`는 게시글 목록·상세와 첨부파일을 `data/ecosq/`에 받습니다. 이미 받은 파일은 크기와 SHA-256이 맞으면 건너뜁니다.
- `ecosq_ingest.py`는 월별 엑셀을 제품·인증 단위로 합칩니다. 같은 제품이 여러 달에 나오면 `first_seen`·`last_seen`·`seen_count`만 늘어나고 행이 중복되지 않습니다.
- `ecosq_apply.py`는 취소 공고를 `certifications`에 반영합니다. 인증번호가 같은 기존 인증은 `status='cancelled'`, `is_active=0`으로 바꾸고 `cancel_date`·`cancel_reason`·`cancel_source`를 채웁니다. DB에 없던 인증은 제품과 인증 행을 새로 만들고 취소 상태로 둡니다.

**추가 테이블**

| 테이블 | 내용 |
|---|---|
| `ecs_posts` | 게시글 제목·등록일·본문·원문 URL |
| `ecs_attachments` | 첨부파일 이름·크기·SHA-256·로컬 경로 |
| `ecs_snapshots` | 월별 파일별 파싱 행 수·고유 행 수·오류 |
| `ecs_label_products` | 환경표지 월별 엑셀을 합친 제품·인증 (중복 제거) |
| `ecs_epd_products` | 환경성적표지 월별 엑셀을 합친 제품·인증 (중복 제거) |
| `ecs_cancellations` | 취소 공고 1행 단위 (기업·제품·인증번호·사유·취소일) |

**적재 결과 (2026-12-07)**

| 항목 | 건수 |
|---|---:|
| 게시글 / 첨부 / 스냅샷 | 235 / 235 / 235 |
| 환경표지 통합 제품 | 943,947 (26,764 인증) |
| 환경성적표지 통합 제품 | 43,789 (5,605 인증) |
| 취소 공고 행 | 365 (환경표지 353 / 환경성적표지 12) |
| 취소 반영 인증·제품 | 309 / 309 |

**검증 화면**

- 검색 상태 필터에 `인증 취소`가 추가됩니다.
- 취소된 인증이 있는 제품은 검색 결과에 `취소 N` 배지가 붙습니다.
- `verify_text()`는 취소된 인증을 `경고`로 판정하고 `인증이 취소됨 (취소일): 사유`를 표시합니다.
- 기존 유효 인증이 함께 있으면 그 인증을 먼저 사용합니다. 취소는 유효 인증이 없을 때 경고로 올라옵니다.

**HWP 변환**

환경표지 취소 공고 중 21건은 HWP입니다. `pyhwp`가 설치된 Python과 `hwp5_content.py`가 필요합니다. `hwp5_content.py`는 pyhwp의 ODT 검증을 끄고 `content.xml`만 뽑아 표를 읽습니다.

```bat
set PYHWP_PYTHON=C:\Python314\python.exe
set PYHWP_PATH=C:\path\to\pyhwp\site-packages
python ecosq_ingest.py --apply
```

설치하지 않았으면 해당 게시글만 실패로 남고 나머지는 적재합니다. 나중에 `python ecosq_ingest.py --apply`를 다시 실행하면 실패한 게시글만 다시 처리합니다.

**주의**

- 2022년 이전 인증은 공개 API에 없지만, 월별 엑셀 스냅샷에는 남아 있습니다. 다만 2012~2014년 초기 파일 일부는 인증번호 열이 없어 제품명·업체명·기간으로만 남습니다.
- 취소 공고에 인증번호가 없으면 제품명·업체명으로 인증 행을 만들고 `cert_no`를 비워 둡니다. 2023-570호·2022-550호·2022-483호 PDF의 7행은 원문에 인증번호와 기업명이 없어 제품명과 `사유 미상`만 저장했습니다.
- 원본 첨부파일은 `data/ecosq/`에 두며 공개 저장소에는 올리지 않습니다.
