# Personal Report Agent

**기업 실적 PDF를 등록하고, 자연어로 실적을 비교하고, 수치의 출처를 원문에서 확인하는 개인 프로젝트입니다.**

## 1. 프로젝트 소개

분기 실적을 검토할 때는 수치만큼 그 수치가 어느 보고서의 어떤 기간과 집계 기준에서 나왔는지가 중요합니다. 예를 들어 CJ의 2024년 4분기 연결 영업이익은 당시 보고서에 6,301억 원, 이듬해 보고서의 비교 열에는 6,270억 원으로 나옵니다. 이 앱은 질문에서 지정한 기준을 적용하고, 같은 기간의 값이 출처마다 다르면 차이와 원문을 보여 줍니다.

로컬 단일 사용자 MVP로 기획, 데이터 모델링, 백엔드, 화면, 인수 테스트를 직접 구현했습니다. 검증에는 CJ 분기 경영실적 자료를 사용했습니다.

## 2. 주요 기능

| 기능 | 화면에서 할 수 있는 일 |
| --- | --- |
| PDF 등록 | PDF를 올리고 페이지별 텍스트와 표 추출 결과를 확인한 뒤 확정·색인합니다. |
| 보고서 검색 | 키워드와 벡터 검색으로 관련 보고서와 페이지를 찾습니다. |
| 요약·질의응답 | 선택한 보고서를 요약하거나, 자연어로 수치와 변동 요인을 질문합니다. |
| 실적 비교 | 전년 동기·전 분기·최초 발표값 등을 비교합니다. 연결과 별도 중 기준을 확인해야 하면 선택지를 제시합니다. |
| 근거 확인 | 답변의 출처에서 PDF 해당 쪽을 열고 비교에 사용한 수치와 계산 근거를 확인합니다. |

### 질문 예시

- RPT-009와 RPT-010을 선택하고 **“실적 차이 얼마야?”**라고 물으면 두 분기의 연결 매출액과 영업이익을 비교합니다.
- RPT-006과 RPT-010을 선택하고 **“CJ 연결 2024년 4분기 당기순손익이 두 보고서에서 같아?”**라고 물으면 두 자료의 수치와 31억 원 차이를 함께 보여 줍니다.
- RPT-010을 선택하고 **“올리브영 2025년 4분기 영업이익은 얼마야?”**라고 물으면 7쪽의 분기 수치가 미제공이라고 안내합니다.

### 시연 화면

**PDF 등록과 추출 검토**

![PDF 등록 후 당기 재무 셀을 검토하는 화면](docs/images/demo-upload.png)

**보고서 검색 결과와 원문 링크**

![선택한 보고서의 키워드 및 의미 검색 결과와 원문 링크](docs/images/demo-search.png)

**분기 실적 비교와 원문 근거**

![분기 영업이익 비교 결과와 13쪽 원문 근거를 확인하는 대화](docs/images/demo-compare-source.png)

## 3. 시스템 아키텍처와 기술 스택

```mermaid
flowchart LR
    Browser["브라우저 · 바닐라 JS"] <-->|HTTP| API["FastAPI"]
    API --> Ingest["PDF 추출 · 확정 · 색인"]
    Ingest --> Files["로컬 PDF와 버전별 JSON"]
    Ingest --> DB[("PostgreSQL · pgvector")]
    API --> Agent["LangChain 에이전트"]
    Agent --> Luna["GPT Luna"]
    Agent --> Tools["검색 · 비교 · 계산 · 출처 조회"]
    Agent --> RAG["보고서 근거 검색"]
    Tools --> DB
    Tools --> Files
```

GPT Luna는 질문을 구조화하고 근거를 바탕으로 답변을 생성합니다. 재무 비교는 서버가 PostgreSQL에서 기간·집계 기준이 일치하는 셀을 선택해 Python `Decimal`로 계산합니다. 원문의 미제공 기호, 추출 오류, 실제 0을 구분하며, 적자 전환 등의 경우에는 증감률 생략 이유를 표시합니다.

| 영역 | 기술 |
| --- | --- |
| 화면·API | HTML, CSS, 바닐라 JavaScript, Python, FastAPI, Uvicorn |
| PDF·저장 | pypdf, pdfplumber, 로컬 파일·JSON, PostgreSQL, pgvector |
| 검색·에이전트 | RAG, multilingual-e5-small, LangChain, GPT Luna Responses API |
| 검증 | pytest, FastAPI TestClient, Playwright |

## 4. 실행 방법

아래 명령은 Windows PowerShell 기준입니다. Git, Python 3.12 이상, PostgreSQL 서버와 `psql` 클라이언트가 필요합니다. PostgreSQL 서버에 pgvector가 설치되어 있어야 합니다. 채팅과 요약을 사용하려면 GPT Luna의 API 주소, 키, 모델 ID가 필요합니다. 브라우저 화면은 FastAPI에서 함께 제공합니다.

### 4.1 저장소와 Python 환경 준비

```powershell
git clone --branch dev --single-branch https://github.com/jinko0404/pdf-report-agent.git
cd pdf-report-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .env.example .env
```

### 4.2 PostgreSQL 초기화

새 프로젝트 DB를 설정할 때 PostgreSQL 관리자 계정으로 접속합니다. 아래 예시는 로컬 관리자 계정 이름이 `postgres`인 경우입니다.

```powershell
psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -W
```

psql 프롬프트에서 아래를 실행합니다. `\password`에서 앱 계정의 암호를 설정한 뒤 `\q`로 PowerShell에 돌아옵니다.

```text
CREATE ROLE personal_report_agent_app LOGIN;
\password personal_report_agent_app
CREATE DATABASE personal_report_agent;
\q
```

저장소 루트에서 **빈 프로젝트 DB에 한 번** 적용합니다. 기존에 앱 계정이 있으면 해당 계정을 사용하고, 이미 적용한 마이그레이션은 건너뜁니다.

```powershell
psql -h 127.0.0.1 -p 5432 -U postgres -d personal_report_agent -W `
  -v ON_ERROR_STOP=1 --single-transaction `
  -c "CREATE EXTENSION IF NOT EXISTS vector;" `
  -f app/storage/migrations/001_reports_jobs.sql `
  -f app/storage/migrations/002_report_index.sql `
  -f app/storage/migrations/003_chunk_embeddings.sql `
  -c "GRANT USAGE ON SCHEMA report_agent TO personal_report_agent_app;" `
  -c "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA report_agent TO personal_report_agent_app;"
```

세 번째 마이그레이션에서 `personal_report_agent_app`에 권한을 부여하므로 먼저 앱 계정을 만들어야 합니다. `CREATE EXTENSION`에서 `vector`를 찾지 못하면 PostgreSQL 서버의 pgvector 설치 상태를 확인합니다.

### 4.3 환경 변수와 검색 모델 준비

`.env`에 아래 값을 채웁니다. 암호에 `@`, `:`, `/`처럼 URI에서 특별한 의미가 있는 문자가 들어가면 `DATABASE_URL`의 암호 부분을 URL 인코딩합니다.

| 변수 | 설정 |
| --- | --- |
| `DATABASE_URL` | `postgresql://personal_report_agent_app:<앱_암호>@127.0.0.1:5432/personal_report_agent` |
| `LLM_BASE_URL` | GPT Luna 제공자가 안내한 OpenAI 호환 API 기본 주소. 끝에 `/responses` 경로를 추가하지 않습니다. |
| `LLM_API_KEY` | GPT Luna API 키 |
| `LLM_MODEL` | 계정에서 호출 가능한 모델 ID. 검증에는 `gpt-6-luna`를 사용했습니다. |
| `LLM_AUTH_SCHEME` | `bearer` |
| `REPORT_STORAGE_ROOT` | 선택 사항. 기본값은 프로젝트 루트의 `storage/`입니다. |

`.env`는 로컬에 보관합니다. `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD` 관리자 설정은 일부 pytest의 임시 DB 준비에 사용됩니다. 앱 서버는 `DATABASE_URL`로 접속합니다.

벡터 검색을 사용하려면 고정된 임베딩 모델을 최초 한 번 내려받아 로컬 캐시에 준비합니다.

```powershell
.\.venv\Scripts\python.exe -c "from app.documents.embeddings import MODEL_ID, MODEL_REVISION; from sentence_transformers import SentenceTransformer; SentenceTransformer(MODEL_ID, revision=MODEL_REVISION, device='cpu')"
```

모델이 캐시에 없으면 키워드 검색으로 동작합니다. 모델을 내려받기 전에 확정한 문서는 `.\.venv\Scripts\python.exe -m app.documents.backfill_embeddings`로 벡터를 추가할 수 있습니다.

### 4.4 서버 실행과 첫 시연

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- 화면은 [http://127.0.0.1:8000](http://127.0.0.1:8000), API 문서는 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)에서 엽니다.
- 서버 상태는 [`/api/health`](http://127.0.0.1:8000/api/health), PostgreSQL 접속과 초기 테이블은 [`/api/ready`](http://127.0.0.1:8000/api/ready)에서 확인합니다.

1. [CJ그룹 IR 자료실](https://www.cj.net/cj-introduction/ir/archive/)에서 2025년 3분기와 4분기 국문 경영실적 PDF를 준비합니다. 공개 저장소에는 검증용 PDF가 포함되어 있지 않습니다.
2. 화면에서 PDF를 업로드하고 **확정 및 색인**을 누릅니다. 문서 보관함에 **검색 가능**으로 표시되면 분석할 수 있습니다.
3. PDF 한 편을 선택해 **선택 보고서 요약**을 누르거나, 두 편을 선택하고 **“실적 차이 얼마야?”**라고 질문합니다.
4. 답변의 근거를 펼쳐 **계산 근거**와 **원문 PDF 열기**를 확인합니다.

## 5. 검증 결과와 범위

| 인수 테스트 | 최신 결과 |
| --- | ---: |
| 브라우저 시나리오 (BR) | 4/4 |
| 자연어 비교 (NL) | 5/5 |
| 공식 인수 테스트 (AT) | 10/10 |
| 실데이터 경계 (RD) | 2/2 |
| 합계 | **21/21** |

인수 테스트 케이스 v1.1의 결과입니다. 실제 PostgreSQL·GPT Luna 연동과 독립 계산 시험을 포함합니다. 설계 문서의 별도 30문항 평가와 업무 시간 절감 측정은 이 집계 범위 밖입니다. [인수 테스트 케이스](docs/MVP-인수-테스트-케이스.md) · [검증 결과 및 롤백 기록](report/mvp-acceptance-results.md)

기본 테스트 실행

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest -q
```

실연동 시험은 별도로 활성화합니다. 검증용 PDF는 프로젝트 정의서의 파일명 규칙에 맞춰 `data/`에 둡니다. [프로젝트 정의서의 검증 자료](docs/01-프로젝트-정의서.md) · [실연동 시험 명령](report/mvp-acceptance-results.md)

## 6. 프로젝트 구조와 문서

```text
app/
  agent/       질문 구조화, 도구 실행, 재무 비교, 근거 조회
  api/         보고서·검색·대화 API
  documents/   PDF 추출, 확정, 색인, 검색
  static/      HTML, CSS, JavaScript 화면
  storage/     PostgreSQL 연결과 SQL 마이그레이션
docs/          프로젝트 정의, 요구사항, 설계, 테스트 계획
report/        통합 검증과 인수 테스트 결과
tests/         pytest 기반 테스트
```

- [프로젝트 정의서](docs/01-프로젝트-정의서.md)
- [요구사항 정의서](docs/02-요구사항-정의서.md)
- [아키텍처 설계서](docs/03-아키텍처-설계서.md)
- [상세 데이터베이스·API 설계서](docs/05-상세-데이터베이스-API-설계서.md)
- [테스트 계획서](docs/04-테스트-계획서.md)
