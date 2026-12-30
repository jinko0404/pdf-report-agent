# PDF 보고서 분석 AI 에이전트 상세 데이터베이스·API 설계서

**초안 v0.5** · 기준 [프로젝트 정의서 v0.4](./01-프로젝트-정의서.md) · [요구사항 정의서 v0.4](./02-요구사항-정의서.md) · [아키텍처 설계서 v0.5](./03-아키텍처-설계서.md) · [테스트 계획서 v0.4](./04-테스트-계획서.md)

## 1. 저장 경계

MVP는 로컬 단일 사용자·FastAPI 단일 작업자 환경을 기준으로 한다. 저장 경계는 아래와 같다. 앱 재시작 시 채팅 세션은 새로 시작하며, PostgreSQL과 파일에 커밋한 문서 상태는 유지한다.

| 저장 위치 | 내용 |
| --- | --- |
| `storage/reports/{report_id}/original.pdf` | 등록한 원본 바이트 |
| `initial.json` | 최초 자동 추출 결과. 수동 수정 전 평가에 사용한다. |
| `draft.json` | 편집 내용과 `draft_revision`, 출발점인 `base_revision` |
| `v{revision}.json` | 확정된 문서 정보, 페이지·문단·표, 저장 요약, 변경 이력. 확정 후 파일 내용을 변경하지 않는다. |
| PostgreSQL 데이터베이스 | 문서 및 버전, 비교 셀, 검색·작업 상태와 요약 후보. 검색 벡터는 pgvector에 보관한다. |
| 서버 메모리 | 채팅 메시지, 세션별 선택 문서·범위·보류 중인 질문, 동기 요약 실행 중 상태. 재시작 시 삭제한다. |

JSON 스키마 버전과 문서 버전을 별도로 기록한다. 발표 시점은 `YYYY-MM-DD` 또는 `YYYY-MM`와 정밀도 필드로 보존한다. 실적 보고서 분기는 `YYYY-Qn`으로 관리한다. 표의 수치 기간은 `YYYY-Qn` 또는 `YYYY`로 보존하고 `period_type`으로 단일 분기·연간·누계를 구분한다. 동일 분기가 단일 분기와 누계에 모두 나타나도 병합하지 않는다. API와 색인에서 `period_type`의 값은 각각 `quarter`, `annual`, `ytd`로 통일한다.

## 2. PostgreSQL 스키마

### 2.1 연결과 초기화

로컬 PostgreSQL 한 인스턴스를 사용한다. 앱은 Psycopg 3로 연결하며, pgvector의 Python 어댑터를 연결마다 등록한다. 비밀값은 로컬 `.env`의 `DATABASE_URL`에서 읽고 Git·로그·응답에 남기지 않는다. 런타임과 테스트는 서로 다른 DB 및 로컬 파일 경로를 사용한다.

DB를 준비하는 역할이 스키마 마이그레이션에서 확장을 활성화한 뒤 테이블과 제약을 만든다. 문서·작업 테이블부터 적용하고, 벡터 마이그레이션은 임베딩 차원을 확정한 뒤 검색 기능을 켜기 전에 적용할 수 있다. 앱 런타임 역할에는 앱 스키마의 연결과 필요한 읽기·쓰기 권한을 부여한다. 서버와 확장 버전은 호환성을 확인한 뒤 고정하고, 마이그레이션 및 기술 검증 기록에 남긴다.

```sql
CREATE EXTENSION IF NOT EXISTS vector;
```

기동 시 연결과 적용된 마이그레이션을 확인한다. 의미 검색을 켜기 전에는 확장과 임베딩 차원도 확인한다. 연결 또는 필수 스키마가 없으면 구성 오류를 표시한다. [pgvector 초기화와 조회](https://github.com/pgvector/pgvector) · [Psycopg 어댑터 등록](https://github.com/pgvector/pgvector-python#psycopg-3)

### 2.2 테이블과 제약

문서 ID는 서버에서 발급한 문자열, 시각은 `timestamptz`로 저장하고 API에서 UTC ISO 8601로 직렬화한다. 버전·쪽수는 `integer`, 검토 여부는 `boolean`으로 저장한다. 원문 값과 코드·기간 라벨은 `text`, 구조화 값은 `jsonb`를 사용한다.

| 테이블 | 키와 주요 필드 | 제약 및 사용 |
| --- | --- | --- |
| `reports` | PK `report_id text`. `sha256 text`, `title text`, `keywords jsonb`, `issuer text`, `report_period text`, `published_at text`, `published_precision text`, `active_revision integer`, `draft_revision integer`, `state text`, `reviewed boolean`, 생성·수정 시각 | 해시 유일. `keywords`는 확정 버전의 문자열 배열이다. 데이터 정밀도를 보존하도록 발표일은 텍스트로 둔다. 최초 확정 전 `active_revision`은 NULL. 목록용 `(report_period, state)` 및 발표 시점 B-tree 인덱스. |
| `report_versions` | PK `(report_id, revision)`. `json_path text`, `json_sha256 text`, `page_count integer`, `created_at timestamptz` | 문서 FK. `reports.active_revision`은 NULL 또는 같은 문서의 확정 버전을 가리킨다. |
| `metric_cells` | PK `(report_id, revision, page, table_id, cell_id)`. 헤더 행과 행 제목 열을 제외한 데이터 셀 단위로 회사·부문·집계·지표·기간·열 역할·행과 열 제목·단위·원문 값·상태를 저장한다. `excluded_entities jsonb`, `normalized_value numeric` | 버전 FK. `(company, segment, metric_key, data_period, scope, period_type)` B-tree. 미확인 값은 SQL NULL이며 비교 후보에만 포함한다. |
| `chunks` | PK `chunk_id`. `report_id`, `revision`, `page`, `kind`, `text`, `source_refs jsonb`, `index_version text`, `embedding vector(D)` | 버전 FK. `(report_id, revision, page)` B-tree. `kind`는 `paragraph` 또는 `table_row`. `D`는 선정한 모델의 차원으로 초기 마이그레이션에 명시한다. 임베딩을 생성하지 못한 행은 NULL로 표시한다. |
| `chunk_periods` | PK `(chunk_id, data_period, period_type)` | 검색 단위 FK. 표 셀 또는 근거가 명확한 본문 청크의 기간·유형 조합을 펼친다. 본문 기간을 특정하지 못하면 행을 만들지 않는다. `(data_period, period_type, chunk_id)` B-tree. |
| `jobs` | PK `job_id`. 최초 `request_id`, `kind`, `report_id`, `target_revision`, `state`, `stage`, `progress jsonb`, `result jsonb`, `error jsonb`, 생성·시작·완료 시각, 이전 작업 ID | MVP에는 등록·색인과 그 재시도만 저장한다. 삭제에 연동하지 않으며 결과에는 작업 상태·문서 식별자만 담는다. |

버전·셀·검색 단위·검색 기간은 상위 레코드 삭제에 연동한다. `jobs`는 등록·색인의 진단에 사용하므로 문서 삭제에 연동하지 않는다. `job_report_refs`와 비동기 요약의 세션·참조 버전은 Phase 5에서 추가한다. 요약 후보는 동기 응답으로 반환하고, 채택한 요약만 버전별 JSON에 저장한다.

`index_version`과 실행 설정에 임베딩 모델 ID·버전·차원과 분할 설정을 기록한다. 영벡터와 차원이 불일치한 벡터는 의미 검색에 사용하지 않는다. 검색 구성 변경 시 검색을 일시 중지하고 전체 검색 단위를 재생성한다. 차원 변경 시 벡터 열 마이그레이션을 적용한다. 한 실행에서 여러 모델의 벡터가 섞이지 않도록 쿼리에 현재 `index_version`을 적용한다.
`metric_cells.normalized_value`는 PostgreSQL `numeric`이다. Psycopg에서 Python `Decimal`로 읽고 JSON 및 API에서는 정밀도를 보존한 십진 문자열로 직렬화한다. 실제 0은 `0`으로 저장한다. `not_provided`와 `needs_review`는 SQL NULL이고 `status=valid` 셀만 자동 계산에 사용한다. `status=valid`는 회사, 지표, 연결·별도 범위, 단위, 명시적으로 확인한 제외 법인 목록, 기간, 비교 열 역할과 숫자 표시값이 확인된 경우에만 허용한다. `excluded_entities`는 표준명 중복 제거·정렬 후 `jsonb` 배열로 저장하며, 확인되지 않은 값은 SQL NULL로 둔다. 제외 조건이 질문에 없으면 여러 집계 기준을 후보에 포함하고, 계산 전 제외 목록을 맞춘다. 회사 전체의 `segment`는 SQL NULL이며 `segment IS NOT DISTINCT FROM %(segment)s`로 조회한다. `column_role`과 `metric_key`는 아키텍처 설계서 4.3절을 따른다.

기간 열은 `24.3Q`를 `2024-Q3`로 정규화한다. 단독 연도 열은 보고서 분기가 1~3분기이고 같은 연도면 `ytd`, 4분기 보고서의 같은 연도면 `annual`이다. 전년도의 단독 연도는 `annual`이다. 열 역할은 당기·전년 동기·전 분기·YoY·QoQ를 판정하고 나머지는 `other` 또는 `unknown`으로 둔다.

RPT-005·009·010을 실제 PostgreSQL에 등록하고 색인해 저장 필드별 채움 건수를 확인했다. 이 점검에서 기간·열 역할과 일부 지표·부문·범위·단위는 만들어졌지만 회사·제외 법인 목록은 확인되지 않아 정규화 값과 유효 셀은 모두 0건이었다. RPT-005는 표 행 레이블 추출이 부족해 `metric_key`가 0건이었다. 비교 API는 미확인 값을 임의로 보충하지 않고, 수동 검토로 JSON이 보완된 뒤 색인하도록 한다. 실행 집계와 롤백 검증은 [metric_cells 점검 기록](../report/metric-cells-inspection.md)을 따른다.

페이지 번호는 표지부터 1이다. 문단과 셀의 원문 위치는 문서 ID, 버전, PDF 쪽, 문단 ID 또는 표·셀 ID로 찾는다. 실제 원문 문자열과 사용자 교정값은 JSON에서 별도 필드로 관리한다. 앱이 선택한 표시값을 근거로 쓸 때 교정 여부를 응답에 포함한다.

## 3. 트랜잭션과 작업 상태

1. **등록** — PDF 해시와 유효성을 확인하고 서버가 정한 경로에 보관한다. 해시가 같은 기존 문서가 있으면 기존 ID와 상태를 반환한다. 검토 모드는 `review`, 바로 등록 모드는 추출 후 `indexing`으로 들어간다. 추출 실패는 문서별로 기록한다.
2. **확정** — 대상 초안과 기준 버전을 스냅샷으로 읽고 새 JSON·색인 후보를 임시 경로에 준비한다. 단일 작업자의 문서별 쓰기 잠금을 확보한 뒤 삭제 상태와 `draft_revision`·`base_revision`을 재검사한다. 일치하면 다음 버전을 할당하고, 기존 파일을 덮어쓰지 않는 원자적 이동으로 JSON을 최종 경로에 저장한다. PostgreSQL 트랜잭션에서 버전·셀·검색 인덱스와 현재 메타데이터를 저장한 뒤 `active_revision`을 전환한다. 이전 버전의 검색 인덱스는 같은 트랜잭션에서 정리한다. 검증 실패 시 409를 반환하거나 이미 접수된 작업을 버전 충돌로 종료한다. 커밋 전 오류에는 직전 활성 버전이 유지된다.

   재시작 후에는 PostgreSQL의 현재 확정 버전에 등록된 파일만 공개한다. 실패한 작업이 만든 미참조 파일을 확정본으로 공개하지 않는다. 다음 버전 파일 경로가 이미 차 있으면 덮어쓰지 않으며 등록된 버전과 대조해 충돌을 기록한다. 자동 복구와 초안 충돌 병합은 Phase 5로 둔다.
3. **삭제** — `deleting`을 먼저 커밋해 목록·검색·원문·새 답변에서 제외한다. 동기 요청으로 앱 파일과 색인·문서 레코드를 정리하고 완료 시 204를 반환한다. 오류가 나면 `deleting`을 유지하고 후속 삭제 요청이 정리를 재시도한다.
4. **작업** — 등록·색인만 `queued → running → completed / failed`를 사용한다. 재시도는 같은 문서에 새 작업 ID를 만들고 이전 작업 ID를 남긴다. 앱 재시작 시 진행 중이던 작업을 `JOB_INTERRUPTED`로 표시한다. 직전 확정본과 문서의 열람 여부는 별도 상태로 관리한다.

새 대화의 `session_id`와 범위·메시지는 메모리에만 둔다. 재시작 이후 이전 세션 ID는 404다. 동기 요약은 요청 내에서 대상 문서 버전을 재검증하고 유효한 답변을 최초 `request_id`의 질문에 연결한다. 모델 호출 중 문서별 쓰기 잠금을 유지하지 않는다.

## 4. API 공통 계약

경로는 `/api` 기준이다. 요청·응답은 JSON이며 업로드만 multipart, 원문 반환만 PDF다. 서버가 발급한 `request_id`로 실행 기록을 찾는다. 오류의 공통 형태는 아래와 같다.

```json
{
  "request_id": "req_01",
  "error": {
    "code": "REVISION_CONFLICT",
    "stage": "summary_validation",
    "message": "대상 보고서의 버전이 바뀌어 요약을 다시 생성해야 합니다.",
    "retryable": false
  }
}
```

작업 실패의 `error`도 `code`, `stage`, `message`, `retryable`과 선택 `details`로 구성한다. 상태와 오류 코드는 아래 표를 기준으로 한다.

| 상황 | HTTP와 응답 |
| --- | --- |
| 요청 검증·PDF 검사 실패 | 422 `INVALID_REQUEST`, `INVALID_PDF`, `NO_EXTRACTABLE_TEXT` |
| 문서·세션·작업·현재 저장 요약 없음 | 404 `REPORT_NOT_FOUND`, `SESSION_NOT_FOUND`, `JOB_NOT_FOUND`, `SUMMARY_NOT_FOUND`. 원본 조회에서 삭제 중인 문서도 404다. |
| 초안·문서 버전 충돌 | 409 `REVISION_CONFLICT`. 접수 후 색인 중 발생하면 작업 실패로 기록한다. |
| 모델 호출·요약 처리 실패 | 502 `SUMMARY_FAILED` 또는 대화 요청의 `MODEL_FAILED` |
| 동기 모델 호출 시간 초과 | 504 `MODEL_TIMEOUT` |
| DB·저장소 조회 불가 또는 동기 삭제 실패 | 503 `STORAGE_UNAVAILABLE` |
| 접수 후 등록·색인 실패 | 작업 조회 200, `state=failed`, `result=null`과 오류 코드. 원인에 맞춰 `REGISTRATION_FAILED`, `INDEXING_FAILED`, `JOB_INTERRUPTED` 또는 위의 PDF·버전 오류 코드 사용 |
| 완료 요약 무효화 · Phase 5 | 작업 조회 200, 응답의 `state=failed`, `result=null`, `error.code=STALE_SUMMARY` |

계산 보류와 근거 부족은 성공한 대화 HTTP 응답의 상태로 구분한다.

### 4.1 관리와 조회

| 메서드와 경로 | 입력 | 성공 응답 |
| --- | --- | --- |
| `POST /reports` | `file`, `registration_mode=review` 또는 `direct` | 신규 202 `report_id, job_id, request_id`. 중복 200 `report_id, state, duplicate` |
| `GET /reports` | 선택적 `report_periods`, `state`, `sort=report_period_desc` 또는 `published_at_desc` | 200 `items[]`. 문서 ID, 제목, 발행사, 보고서 기간, 발표 시점·정밀도, 상태, 현재 버전 |
| `GET /reports/{id}` | 경로 ID, `view=active` 또는 `view=draft`. 기본은 `active` | 200 목록 필드, `document`, `base_revision`, `draft_revision`, 최근 작업 ID |
| `PATCH /reports/{id}` | `base_revision`, `draft_revision`, 수정 목록 `changes[]` | 200 갱신된 초안 토큰과 변경 항목 |
| `POST /reports/{id}/confirm` | `base_revision`, `draft_revision` | 202 색인 `job_id`와 최초 `request_id` |
| `POST /reports/{id}/retry` | `job_id` | 202 새 `job_id`와 최초 `request_id` |
| `DELETE /reports/{id}` | UI에서 삭제 확인 후 문서 ID 전달 | 동기 204. 정리 실패 시 오류 응답 |
| `GET /reports/{id}/pdf` | 경로 ID | 200 `application/pdf`. 근거 링크의 쪽 이동은 클라이언트 `#page=N`으로 처리. 삭제 중인 문서는 404 |
| `POST /reports/{id}/summary` | `target_kind=active` 또는 `draft`, `revision`, `mode=generate` 또는 `regenerate` | 동기 200 `request_id`·대상 버전·요약 후보·출처·처리 범위 |
| `GET /reports/{id}/summary` | 경로 ID | 200 현재 확정 버전의 저장 요약과 출처. 유효한 저장 요약이 없으면 404 |

`view=active`는 현재 확정 버전을 조회한다. `view=draft`는 검토 화면에서만 사용하며 최초 등록과 수정 중의 초안을 읽는다. 문서는 존재하지만 요청한 버전이 없으면 404 `REPORT_VIEW_NOT_FOUND`를 반환한다. 목록과 작업 조회에서 처리 상태를 확인할 수 있다. 대상 문서가 삭제 중이면 두 뷰 모두 원문·추출값을 반환하지 않는다.

`document`는 `view`, `revision`, `metadata`, `page_count`, `cells[]`, `summary`를 담는다. `metadata`는 제목, 발행사, 보고서 기간, 발표 시점과 정밀도, 분류와 키워드를 포함한다. `cells[]`는 `page`, `table_id`, `cell_id`, 행·열 제목, `raw_value`, `display_value`, `status`, `source`를 담는다. `source`는 PDF 쪽, 해당 표·행·열 식별자와 확인된 경우 원문 영역 좌표를 담는다. `summary`는 현재 뷰의 요약과 출처이며 요약이 없으면 NULL이다. `base_revision`은 편집의 출발점인 확정 버전이고 최초 등록은 NULL이다. `draft_revision`은 반환하는 초안의 편집 토큰이며 확정 뷰에는 NULL이다.

`changes[]`는 `target`과 `value`를 가진다. `target`은 문서 정보 필드, 또는 `page`·`table_id`·`cell_id`로 지정한 셀의 값·상태, 또는 저장 요약이다. 확정 버전에서 편집을 처음 시작할 때는 해당 `base_revision`과 `draft_revision=null`을 전송한다. 이미 초안이 있으면 `view=draft`에서 읽은 토큰을 보내야 한다. 최초 등록 검토는 초안에서 읽은 NULL 기준 버전과 초안 토큰을 전송한다. 토큰이 달라졌으면 409 `REVISION_CONFLICT`와 현재 토큰을 오류의 `details`에 반환한다. PDF 원본과 최초 추출 JSON은 그대로 보존한다.

### 4.2 작업 조회와 요약

`GET /jobs/{job_id}`는 등록·색인의 `job_id, request_id, kind, state, stage, progress, result, error`를 조회한다. `request_id`는 작업을 접수한 최초 값이다. 존재하는 작업은 항상 HTTP 200이다. 진행 중에는 `result=null`·`error=null`, 완료에는 `result`와 `error=null`, 실패에는 `result=null`과 `error`를 반환한다. 조회는 상태를 바꾸지 않는다.

관리 요약과 채팅 요약은 동기다. 일부 페이지를 처리하지 못하면 MVP에서는 누락 사유를 담은 오류를 반환하고, 후보나 대화 답변을 저장하지 않는다. 저장된 요약 및 반환 직전의 근거는 현재 확정 또는 지정 초안 버전과 대조한다. 생성 중 버전이 바뀌면 `REVISION_CONFLICT`이고, 저장 요약에 유효한 근거 버전이 없으면 `SUMMARY_NOT_FOUND`다. 이전 대화의 오래된 근거도 재사용하지 않는다.

요약 후보는 `claims[]`와 버전이 포함된 `sources[]`를 반환하며, 생성 작업만으로 확정본이나 작업 테이블을 수정하지 않는다. 채팅에서 원문을 요청하면 서버가 직전 응답의 출처와 활성 버전을 다시 대조한다. 표 출처에는 `table_cells[]`로 행·열·단위·원시값·표시값과 좌표를 담는다. 요약 및 원문 조회의 PDF 링크는 `revision`과 `target_kind`를 전달한다. 버전이 바뀐 링크는 409를 반환한다.

Phase 5는 비동기 요약, `partial`, `job_report_refs`를 추가한다. 완료 조회 시 참조 문서가 삭제되거나 버전이 교체되면 응답에서 `state=failed`, `result=null`과 `STALE_SUMMARY`를 반환한다. 저장된 완료 상태는 조회로 변하지 않으며 발췌문과 근거는 제외한다.

### 4.3 검색

`POST /search`의 몸체는 아래 형태다. 선택 필드를 생략하면 해당 필드를 제한하지 않는다. 명시적으로 빈 `report_ids`는 빈 결과를 반환한다.

```json
{
  "query": "CJ의 2024년 4분기 영업이익이 두 보고서에서 동일한가?",
  "report_periods": ["2024-Q4", "2025-Q4"],
  "data_periods": ["2024-Q4"],
  "period_types": ["quarter"],
  "limit": 3
}
```

추가 선택 필드는 `report_ids[]`, `issuer`, `keyword_exact`다. `keyword_exact`는 활성 버전의 문서 메타데이터 키워드 배열에서 문자열이 같은 항목을 찾는다. 예를 들어 `TEST_KEYWORD_002`는 같은 이름의 키워드가 있는 문서에만 일치한다. 본문, 요약, 제목, 초안의 동일 문구는 키워드 일치에 사용하지 않는다. 확정 시 새 버전의 키워드를 목록 메타데이터와 같은 트랜잭션에서 갱신한다.

표 후보에는 `data_periods`와 `period_types`를 함께 적용한다. 두 조건이 있으면 같은 셀의 `(data_period, period_type)`이 둘 다 일치해야 한다. 한 행에서 기간이나 유형이 섞여 있으면 일치한 셀 참조와 실제 두 필드를 따로 돌려준다. `data_periods=["2025"]`는 `2025-Q4`와 일치하지 않으며, 같은 `2025-Q3`이라도 `quarter`를 지정하면 `ytd` 셀은 제외한다. 본문은 원문으로 확인된 기간·유형만 태깅한다. 태그가 없는 본문은 후보로 남기되 수치 질의에서 RRF 결합 직후 낮은 가중치를 적용한다. 본문 수치를 인용하기 전에 실제 수치 기간과 유형을 확인한다.

응답은 `request_id, applied_filters, reports[], pages[]`를 담는다. 두 목록의 순위는 별도로 기록한다. `pages[]`는 문서 ID와 버전, 쪽, 점수·발췌·근거 ID를 담는다. 아키텍처 5.1절의 키워드·벡터 순위 결합을 사용하고, 문서·쪽별로 중복을 제거한 뒤 결과 수를 제한한다. 평가에는 답변용 근거 보강 이전 순위를 사용한다.

**의미 검색 쿼리** — Python 키워드 검색과 pgvector가 동일한 활성 문서·기간 범위를 사용한다. 아래는 `scoped` 후보를 만드는 공통 쿼리를 포함한 예시다. `report_ids`는 회사·보고서 기간·명시적으로 선택한 문서·키워드 메타데이터 조건에 맞는 문서 ID 배열이다. 제한 없는 요청도 서버에서 허용 문서 배열을 확정한다. `data_periods`와 `period_types`를 생략하면 각각 SQL NULL을 바인딩한다. 태그 없는 본문과 기간·유형이 같은 셀에 매칭되는 표 행과 기간 태그가 일치하는 본문을 보존한다.

```sql
WITH scoped AS (
    SELECT c.chunk_id, c.report_id, c.revision, c.page, c.embedding
    FROM chunks c
    JOIN reports r ON r.report_id = c.report_id AND r.active_revision = c.revision
    WHERE r.state <> 'deleting'
      AND c.report_id = ANY(%(report_ids)s::text[])
      AND c.index_version = %(index_version)s
      AND (
          (c.kind = 'paragraph' AND NOT EXISTS (SELECT 1 FROM chunk_periods cp WHERE cp.chunk_id = c.chunk_id))
          OR (%(data_periods)s::text[] IS NULL AND %(period_types)s::text[] IS NULL)
          OR EXISTS (
              SELECT 1
              FROM chunk_periods cp
              WHERE cp.chunk_id = c.chunk_id
                AND (%(data_periods)s::text[] IS NULL OR cp.data_period = ANY(%(data_periods)s::text[]))
                AND (%(period_types)s::text[] IS NULL OR cp.period_type = ANY(%(period_types)s::text[]))
          )
      )
)
SELECT chunk_id, report_id, revision, page,
       embedding <=> %(embedding)s AS distance
FROM scoped
WHERE embedding IS NOT NULL
ORDER BY distance, chunk_id
LIMIT %(candidate_limit)s;
```

Psycopg 어댑터가 질의 벡터를 바인딩한다. MVP는 HNSW·IVFFlat 인덱스를 만들지 않고 `<=>`로 정확 검색한다. 키워드 경로는 동일한 후보 범위의 텍스트에 아키텍처의 Python 점수 규칙을 적용한다. 같은 요청에서 두 순위를 같은 DB 스냅샷에 맞춘다. RRF로 결합한 뒤 문서·페이지 단위로 중복을 제거한다. 벡터 경로 실패 시 키워드 결과에 검색 저하 상태를 표시한다. DB 장애는 정상 빈 결과와 구분한다.

### 4.4 대화와 계산 결과

| 메서드와 경로 | 입력 | 성공 응답 |
| --- | --- | --- |
| `POST /sessions` | 빈 요청 | 201 `session_id`, 기본 범위 `scope_mode=all` |
| `POST /sessions/{id}/messages` | `question`, 선택적 `scope_mode`와 `report_ids[]` | 동기 200 `request_id`와 요약 또는 대화 응답 |

범위 생략은 현재 범위를 유지한다. `selected`에서 허용 문서가 없으면 빈 범위를 알리고, 전체 문서로 전환하지 않는다. 요청과 모델이 제안한 도구 인자는 서버가 검사한다. 문서 쓰기와 작업 변경은 관리 API에서만 처리한다.

| 대화 응답 필드 | 내용 |
| --- | --- |
| `request_id`, `status` | 상태는 `answered`, `partial`, `needs_clarification`, `insufficient_evidence` |
| `scope` | 선택 모드, 적용한 문서와 버전, 회사·부문·기간·지표 |
| `answer`, `claims[]` | 답변 텍스트와 주요 주장. 각 주장의 `source_ids[]`는 `sources[]`의 ID를 참조 |
| `sources[]` | 문서 ID, 버전, PDF 쪽, 발췌 또는 표 행·열·단위, 원문 링크, 교정 여부 |
| `calculations[]` | 검증된 입력 셀과 출처 ID, 비교 기간과 기준 정책, 실제 수행한 계산식, 계산 결과와 원문 공시율, 전환 상태, 보류·생략 사유 |
| `summary_coverage` | 전체 요약의 처리한 쪽과 대상 문서 버전. MVP에서 묶음 일부가 실패하면 성공 응답 대신 오류를 반환한다. |

채팅 요청의 자연어는 내부 Pydantic 스키마로 검증한다. 질문 해석 결과는 실행 내부 기록에 두며 공개 응답 필드는 위 표와 같다. 세션의 문서 범위와 질문에서 확인한 기간·발행사 조건의 교집합을 조회한다. 기준 기간이 불명확하거나 충돌하면 `needs_clarification`을 반환한다. 의도는 확인되었으나 연결된 도구가 없는 경우 `insufficient_evidence`와 기능 안내를 반환한다.

모델이 전달한 숫자를 계산 입력으로 사용하지 않는다. `compare_reports`가 정렬한 셀 쌍을 `calculate_metrics`가 현재 버전과 비교 가능성을 검증한 뒤 계산한다. 전년 동기와 전 분기를 구분하고, 비교 의도 및 기준값 선택 조합은 아키텍처 6.3절을 따른다.

계산 항목의 형식은 다음과 같다. 수치는 십진 문자열로 직렬화하고 수치와 단위를 분리한다. `formulae[]`에는 실제 수행한 연산만 `operation`과 `expression`으로 기록한다. 원문 공시율은 `disclosed_rate`에 원문 표시 문자열과 출처 ID로 저장한다. 재계산 비율은 `computed.rate`에 표시 정밀도까지 담는다. 0 기준이나 적자 전환으로 비율을 생략한 경우 `computed.rate=null`과 `omission_reason`을 반환한다. 비교 불가능으로 보류되면 `status=deferred`, `formulae=[]`, `computed=null`, `deferred_reason`을 반환한다.

```json
{
  "status": "calculated",
  "comparison_period": "yoy",
  "baseline_policy": "report",
  "baseline": {"value": "6270", "unit": "억원", "data_period": "2024-Q4", "source_id": "s1"},
  "comparison": {"value": "7123", "unit": "억원", "data_period": "2025-Q4", "source_id": "s2"},
  "formulae": [
    {"operation": "delta", "expression": "7123 - 6270"},
    {"operation": "rate", "expression": "(7123 - 6270) / 6270 * 100"}
  ],
  "computed": {"delta": "853", "delta_unit": "억원", "rate": "13.60", "rate_unit": "%", "percentage_point_delta": null},
  "disclosed_rate": {"display_value": "13.6%", "source_id": "s3"},
  "transition": null,
  "omission_reason": null,
  "deferred_reason": null
}
```

비교 계산이 완료되면 각 입력의 출처 ID를 응답의 `sources[]`에 연결한다. 근거 부족이나 집계 충돌로 계산을 보류할 경우 해당 지표와 `deferred_reason`을 반환한다. 일부 지표만 계산되면 `partial`이다. 지정 보고서 방식에서 같은 표의 공시율을 확인할 수 있으면 `disclosed_rate`로 별도 반환한다.

## 5. 구현 전 검증 항목

| 대표 상황 | 확인할 증거 |
| --- | --- |
| 초기 등록과 버전 전환 | 같은 PDF가 중복 등록되지 않고 재시작 후 활성 버전·PDF·쪽 번호가 일치한다. 색인 실패 후 직전 버전이 조회된다. |
| 보고서 기간과 수치 기간 | Q15는 연간 값, Q21은 서로 다른 보고서의 같은 수치 기간을 찾는다. 표 필터 적용 후에도 본문 설명을 검색할 수 있다. |
| 분기·누계 분리 | 같은 `2025-Q3`을 단일 분기·누계로 가진 표에서 `period_types=["quarter"]`에 일치하는 셀만 근거 후보가 된다. |
| 초안과 키워드 | FT-04에서 초안으로 셀 값과 출처를 확인한다. 키워드 변경 미확정 상태에서는 이전 키워드가 조회되며 확정 후에는 신규 키워드만 일치한다. 같은 단어가 본문에만 있으면 완전 일치 검색에는 포함되지 않는다. |
| 동기 요약과 작업 계약 | 요약 200·시간 초과 504·처리 실패 502를 확인한다. 등록·색인만 202로 접수하며 조회는 최초 `request_id`와 `job_id`를 반환한다. |
| 계산·출처 | AT-01~03의 셀과 기간이 다르게 선택되고 AT-08~10에서 0·적자·흑자 전환을 올바르게 표시한다. |
| 장애 기록 | 요청 ID로 API 결과, 폴링 결과, 실제 검색 필터, 도구 결과와 오류를 테스트 계획서 JSONL에 연결한다. |
| PostgreSQL과 pgvector | 스키마 마이그레이션, 확장, 고정 벡터의 코사인 순위, 정상 필터 및 확정 실패 롤백을 확인한다. |

SQL 마이그레이션과 API 모델을 작성할 때 위 키와 상태를 계약 시험으로 고정한다. PostgreSQL·pgvector 버전, 임베딩 모델과 차원, PDF 파서 설정은 해당 기술 검증 결과로 확정한다.
