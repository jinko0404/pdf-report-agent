# PDF 보고서 분석 AI 에이전트 상세 데이터베이스·API 설계서

**초안 v0.2** · 기준 [프로젝트 정의서 v0.3](./01-프로젝트-정의서.md) · [요구사항 정의서 v0.3](./02-요구사항-정의서.md) · [아키텍처 설계서 v0.3](./03-아키텍처-설계서.md) · [테스트 계획서 v0.3](./04-테스트-계획서.md)

## 1. 저장 경계

로컬 단일 사용자와 FastAPI 단일 작업자를 기준으로 설계한다. 원본 PDF와 확정 JSON을 파일로 보존하고, 목록·검색·비교의 현재 버전과 작업 상태를 SQLite에서 조회한다. 사용자 대화와 선택 범위는 서버 메모리에만 유지한다. 경로는 서버가 문서 ID로 생성한다. `data/`의 검증 원본은 앱 저장 경로 밖에 둔다.

| 파일 | 내용 |
| --- | --- |
| `storage/reports/{report_id}/original.pdf` | 등록한 원본 바이트 |
| `initial.json` | 최초 자동 추출 결과. 수동 수정 전 평가에 사용한다. |
| `draft.json` | 편집 내용과 `draft_revision`, 출발점인 `base_revision` |
| `v{revision}.json` | 확정된 문서 정보, 페이지·문단·표, 저장 요약, 변경 이력. 확정 후 파일 내용을 변경하지 않는다. |
| `storage/app.sqlite3` | 문서 및 버전 목록, 비교 셀과 검색 색인, 작업 상태와 요약 후보 |

JSON 스키마 버전과 문서 버전을 별도로 기록한다. 발표 시점은 `YYYY-MM-DD` 또는 `YYYY-MM`와 정밀도 필드로 보존한다. 실적 보고서 분기는 `YYYY-Qn`으로 관리한다. 표의 수치 기간은 `YYYY-Qn` 또는 `YYYY`로 보존하고 `period_type`으로 단일 분기·연간·누계를 구분한다. 동일 분기가 단일 분기와 누계에 모두 나타나도 병합하지 않는다. API와 색인에서 `period_type`의 값은 각각 `quarter`, `annual`, `ytd`로 통일한다.

## 2. SQLite 스키마

ID는 서버에서 발급한 문자열, 시각은 UTC ISO 8601, 버전·쪽수·처리량은 정수로 저장한다. 아래의 타입은 SQLite 저장 타입 기준이다. `TEXT JSON`은 약속된 형식의 JSON 문자열을 뜻한다.

| 테이블 | 키와 주요 필드 | 제약 및 사용 |
| --- | --- | --- |
| `reports` | PK `report_id`. `sha256 TEXT`, `title TEXT`, `keywords TEXT JSON`, `issuer TEXT`, `report_period TEXT`, `published_at TEXT`, `published_precision TEXT`, `active_revision INTEGER`, `draft_revision INTEGER`, `state TEXT`, `reviewed INTEGER`, 생성·수정 시각 | 해시 유일. `keywords`는 현재 확정 버전에서 복사한 문자열 배열이다. 최초 확정 전 `active_revision`은 NULL. 목록 필터용 `(report_period, state)`와 발표 시점 인덱스. |
| `report_versions` | PK `(report_id, revision)`. `json_path TEXT`, `json_sha256 TEXT`, `page_count INTEGER`, `created_at TEXT` | 문서 및 버전당 한 행. 현재 버전은 `reports.active_revision`으로 결정한다. |
| `metric_cells` | PK `(report_id, revision, page, table_id, cell_id)`. `company`, `segment`, `scope`, `excluded_entities`, `metric_key`, `report_period`, `data_period`, `period_type`, `column_role`, `row_label`, `column_label`, `unit`, `raw_value`, `normalized_value`, `status`는 TEXT | 버전 FK. 복합 인덱스 `(company, segment, metric_key, data_period, scope, period_type, excluded_entities)`. 후보마다 출처 키를 유지한다. |
| `chunks` | PK `chunk_id`. `report_id`, `revision`, `page`, `kind`, `text`, `source_refs TEXT JSON`, `index_version TEXT`, `embedding BLOB`, `embedding_dim INTEGER` | 버전 FK. `(report_id, revision, page)` 인덱스. `kind`는 `paragraph` 또는 `table_row`. 벡터는 같은 모델·차원의 값끼리만 비교한다. |
| `chunk_periods` | PK `(chunk_id, data_period, period_type)` | 표 행에 속한 셀의 기간을 펼친 보조 인덱스. `(data_period, period_type, chunk_id)` 인덱스. |
| `jobs` | PK `job_id`. `request_id`, `kind`, `report_id`, `session_id`, `target_revision`, `target_kind`, `state`, `stage`, `progress TEXT JSON`, `result TEXT JSON`, `error TEXT JSON`, 생성·시작·완료 시각 | `(state, created_at)`, `(report_id, created_at)` 인덱스. 삭제 후 요약 작업 식별은 가능하도록 결과 본문을 제거해도 작업과 참조 문서 식별자는 남긴다. |
| `job_report_refs` | PK `(job_id, report_id, revision_kind, revision)` | 작업이 사용한 문서와 확정 또는 초안 버전의 스냅샷. 문서 삭제 후에도 무효화 판정을 위해 키는 유지한다. |

`metric_cells.normalized_value`는 십진 문자열이다. `status=valid`인 셀만 자동 계산에 사용한다. 실제 0은 `"0"`, `not_provided`와 `needs_review`는 NULL이다. 계산은 Python Decimal에서 수행한다. `excluded_entities`는 표준명 중복 제거 후 정렬한 배열을 저장하며, 제외 여부가 불분명하면 NULL로 둔다. 회사 전체의 `segment`는 NULL이며 `segment IS :segment`로 조회한다. `column_role`과 `metric_key`는 아키텍처 설계서 4.3절의 열거형과 매핑을 사용한다.

페이지 번호는 표지부터 1이다. 문단과 셀의 원문 위치는 문서 ID, 버전, PDF 쪽, 문단 ID 또는 표·셀 ID로 찾는다. 실제 원문 문자열과 사용자 교정값은 JSON에서 별도 필드로 관리한다. 앱이 선택한 표시값을 근거로 쓸 때 교정 여부를 응답에 포함한다.

## 3. 트랜잭션과 작업 상태

1. **등록** — PDF 해시와 유효성을 확인하고 서버가 정한 경로에 보관한다. 해시가 같은 기존 문서가 있으면 기존 ID와 상태를 반환한다. 검토 모드는 `review`, 바로 등록 모드는 추출 후 `indexing`으로 들어간다. 추출 실패는 문서별로 기록한다.
2. **확정** — 대상 초안과 기준 버전을 스냅샷으로 읽고 새 JSON·색인 후보를 임시 경로에 준비한다. 문서별 확정 구간에 들어가면 삭제 상태와 `draft_revision`·`base_revision`을 재검사한다. 일치하면 다음 버전을 할당하고, 기존 파일을 덮어쓰지 않는 원자적 이동으로 JSON을 최종 경로에 저장한다. 같은 확정 구간에서 SQLite 트랜잭션으로 버전·셀·검색 인덱스와 현재 메타데이터를 저장한 뒤 `active_revision`을 전환한다. 이전 버전의 검색 인덱스는 같은 트랜잭션에서 정리한다. 검증 실패 시 409를 반환하거나 이미 접수된 작업을 버전 충돌로 종료한다. 커밋 전 오류에는 직전 활성 버전이 유지된다.

   재시작 시 `report_versions` 전체를 기준으로 파일을 대조한다. 여기에 등록된 과거 확정 JSON도 보존하며, 등록되지 않은 확정 후보와 남은 임시 파일은 미완료 작업과 대조한 뒤 정리한다. 이전 실패로 최종 경로에 파일이 남아 있으면 해당 파일을 먼저 확인하고 정리한 후 재시도한다.
3. **삭제** — `deleting` 상태를 먼저 커밋해 목록, 검색, 원문, 새 답변에서 제외한다. 색인과 앱 관리 파일을 제거하고, 성공 후 문서 레코드를 제거한다. 삭제된 문서에 연결된 요약 작업의 결과 본문을 비우되 작업 참조 키는 남긴다. 구체적 정리 실패는 작업 ID로 재시도한다.
4. **작업** — `queued → running → completed / partial / failed`를 사용한다. `partial`은 일부 근거가 있는 요약에만 사용한다. 재시도는 같은 문서에 새 작업 ID를 만들고 이전 작업 ID를 기록한다. 서버 재시작 시 중단된 작업은 재시도 가능한 실패로 기록하고, 이미 삭제 접수된 문서는 정리를 이어간다. 메모리 세션을 잃은 미완료 채팅 작업에는 새 대화에서 재시도하라는 사유를 제공한다.

채팅의 `session_id`별 메모리 상태는 선택 모드, 문서 목록, 회사·부문·기간·지표, 범위 변경 순번과 메시지 목록을 갖는다. 메시지는 `request_id`를 기준으로 질문과 답변을 연결한다. 요약 작업은 접수 시 범위 변경 순번과 문서 버전을 저장한다. 작업 완료 시 문서·세션 변경과 직렬화하여 범위와 버전을 재검사하고, 유효한 답변을 한 번만 기록한 다음 완료 상태를 공개한다. 조회는 이 작업을 실행하지 않는다.

## 4. API 공통 계약

경로는 `/api` 기준이다. 요청·응답은 JSON이며 업로드만 multipart, 원문 반환만 PDF다. 서버가 발급한 `request_id`로 실행 기록을 찾는다. 오류의 공통 형태는 아래와 같다.

```json
{
  "request_id": "req_01",
  "error": {
    "code": "STALE_SUMMARY",
    "stage": "job_result",
    "message": "대상 보고서의 버전이 바뀌어 요약을 다시 생성해야 합니다.",
    "retryable": false
  }
}
```

422는 요청 검증, 읽을 수 없는 PDF, 텍스트 없는 PDF에 각각 다른 오류 코드를 사용한다. 파일 검사 이후 접수된 작업이 실패하면 작업 조회에서 오류를 반환한다. 404는 없는 문서·세션·작업 또는 저장된 요약 부재, 409는 버전 충돌 및 무효화된 요약, 504는 동기 모델 호출 시간 초과에 사용한다. 계산 보류와 근거 부족은 정상 대화 응답의 상태와 사유로 구분한다. 작업의 `error`는 공통 오류 응답 내부의 `error`와 같은 필드로 구성한다. 접수 후 작업 실패는 조회 HTTP 200과 `state=failed`로 표현한다. 완료된 요약이 무효화된 경우는 HTTP 409와 공통 오류 응답만 반환한다.

### 4.1 관리와 조회

| 메서드와 경로 | 입력 | 성공 응답 |
| --- | --- | --- |
| `POST /reports` | `file`, `registration_mode=review` 또는 `direct` | 신규 202 `report_id, job_id, request_id`. 중복 200 `report_id, state, duplicate` |
| `GET /reports` | 선택적 `report_periods`, `state`, `sort=report_period_desc` 또는 `published_at_desc` | 200 `items[]`. 문서 ID, 제목, 발행사, 보고서 기간, 발표 시점·정밀도, 상태, 현재 버전 |
| `GET /reports/{id}` | 경로 ID, `view=active` 또는 `view=draft`. 기본은 `active` | 200 목록 필드, `document`, `base_revision`, `draft_revision`, 최근 작업 ID |
| `PATCH /reports/{id}` | `base_revision`, `draft_revision`, 수정 목록 `changes[]` | 200 갱신된 초안 토큰과 변경 항목 |
| `POST /reports/{id}/confirm` | `base_revision`, `draft_revision` | 202 확정 작업 ID |
| `POST /reports/{id}/retry` | `job_id` | 202 새 작업 ID |
| `DELETE /reports/{id}` | UI에서 삭제 확인 후 문서 ID 전달 | 정리 완료 204, 진행 중 202 작업 ID |
| `GET /reports/{id}/pdf` | 경로 ID | 200 `application/pdf`. 근거 링크의 쪽 이동은 클라이언트 `#page=N`으로 처리 |
| `POST /reports/{id}/summary` | `target_kind=active` 또는 `draft`, `revision`, `mode=generate` 또는 `regenerate` | 202 요약 후보 작업 ID |
| `GET /reports/{id}/summary` | 경로 ID | 200 현재 확정 버전의 저장 요약과 출처 |

`view=active`는 현재 확정 버전을 조회한다. `view=draft`는 검토 화면에서만 사용하며 최초 등록과 수정 중의 초안을 읽는다. 문서는 존재하지만 요청한 버전이 없으면 404 `REPORT_VIEW_NOT_FOUND`를 반환한다. 목록과 작업 조회에서 처리 상태를 확인할 수 있다. 대상 문서가 삭제 중이면 두 뷰 모두 원문·추출값을 반환하지 않는다.

`document`는 `view`, `revision`, `metadata`, `page_count`, `cells[]`, `summary`를 담는다. `metadata`는 제목, 발행사, 보고서 기간, 발표 시점과 정밀도, 분류와 키워드를 포함한다. `cells[]`는 `page`, `table_id`, `cell_id`, 행·열 제목, `raw_value`, `display_value`, `status`, `source`를 담는다. `source`는 PDF 쪽, 해당 표·행·열 식별자와 확인된 경우 원문 영역 좌표를 담는다. `summary`는 현재 뷰의 요약과 출처이며 요약이 없으면 NULL이다. `base_revision`은 편집의 출발점인 확정 버전이고 최초 등록은 NULL이다. `draft_revision`은 반환하는 초안의 편집 토큰이며 확정 뷰에는 NULL이다.

`changes[]`는 `target`과 `value`를 가진다. `target`은 문서 정보 필드, 또는 `page`·`table_id`·`cell_id`로 지정한 셀의 값·상태, 또는 저장 요약이다. 확정 버전에서 편집을 처음 시작할 때는 해당 `base_revision`과 `draft_revision=null`을 전송한다. 이미 초안이 있으면 `view=draft`에서 읽은 토큰을 보내야 한다. 최초 등록 검토는 초안에서 읽은 NULL 기준 버전과 초안 토큰을 전송한다. 토큰이 달라졌으면 409 `REVISION_CONFLICT`와 현재 토큰을 오류의 `details`에 반환한다. PDF 원본과 최초 추출 JSON은 그대로 보존한다.

### 4.2 작업 조회와 요약

`GET /jobs/{job_id}`는 `job_id, request_id, kind, state, stage, progress, result, error`를 반환한다. 진행 중에는 `result`가 NULL이다. 작업 자체의 실패는 HTTP 200과 `state=failed`, `error`로 읽는다. 관리 요약의 결과는 저장 전 후보와 페이지 처리 내역이다. 채팅 요약의 결과는 4.4절의 대화 응답이며 `summary_coverage`에 처리한 쪽과 누락한 쪽·사유를 기록한다.

완료·부분 완료 요약 요청은 응답을 반환하기 직전에 `job_report_refs`를 현재 문서 상태와 대조한다. 확정 버전이 바뀌거나 초안이 교체되거나 문서가 제거되면 409 `STALE_SUMMARY`와 오류만 반환한다. 초안에서 생성한 후보는 해당 초안이 더 이상 유효하지 않으면 재생성한다. 조회는 작업 상태나 대화를 수정하지 않는다. 이전 대화의 응답을 다시 검색·계산 근거로 사용할 때도 현재 문서 버전을 검사한다.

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

표 후보에는 `data_periods`와 `period_types`를 함께 적용한다. 두 조건이 있으면 같은 셀의 `(data_period, period_type)`이 둘 다 일치해야 한다. 한 행에서 기간이나 유형이 섞여 있으면 일치한 셀 참조와 실제 두 필드를 따로 돌려준다. `data_periods=["2025"]`는 `2025-Q4`와 일치하지 않으며, 같은 `2025-Q3`이라도 `quarter`를 지정하면 `ytd` 셀은 제외한다. 기간 태그가 없는 본문은 후보로 유지하며 본문 수치 인용 전에는 실제 수치 기간과 유형을 확인한다.

응답은 `request_id, applied_filters, reports[], pages[]`를 담는다. 두 목록의 순위는 별도로 기록한다. `pages[]`는 문서 ID와 버전, 쪽, 점수·발췌·근거 ID를 담는다. 아키텍처 5.1절의 키워드·벡터 순위 결합을 사용하고, 문서·쪽별로 중복을 제거한 뒤 결과 수를 제한한다. 평가에는 답변용 근거 보강 이전 순위를 사용한다.

### 4.4 대화와 계산 결과

| 메서드와 경로 | 입력 | 성공 응답 |
| --- | --- | --- |
| `POST /sessions` | 빈 요청 | 201 `session_id`, 기본 범위 `scope_mode=all` |
| `POST /sessions/{id}/messages` | `question`, 선택적 `scope_mode`와 `report_ids[]` | 일반 응답 200, 새 전체 요약 202 `request_id, job_id` |

범위 생략은 현재 범위를 유지한다. `selected`에서 허용 문서가 없으면 빈 범위를 알리고, 전체 문서로 전환하지 않는다. 요청과 모델이 제안한 도구 인자는 서버가 검사한다. 문서 쓰기와 작업 변경은 관리 API에서만 처리한다.

| 대화 응답 필드 | 내용 |
| --- | --- |
| `request_id`, `status` | 상태는 `answered`, `partial`, `needs_clarification`, `insufficient_evidence` |
| `scope` | 선택 모드, 적용한 문서와 버전, 회사·부문·기간·지표 |
| `answer`, `claims[]` | 답변 텍스트와 주요 주장. 각 주장의 `source_ids[]`는 `sources[]`의 ID를 참조 |
| `sources[]` | 문서 ID, 버전, PDF 쪽, 발췌 또는 표 행·열·단위, 원문 링크, 교정 여부 |
| `calculations[]` | 검증된 입력 셀과 출처 ID, 비교 기간과 기준 정책, 실제 수행한 계산식, 계산 결과와 원문 공시율, 전환 상태, 보류·생략 사유 |
| `summary_coverage` | 전체 요약에 한해 처리한 쪽과 누락한 쪽·사유 |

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

## 5. 구현 전 검증 항목

| 대표 상황 | 확인할 증거 |
| --- | --- |
| 초기 등록과 버전 전환 | 같은 PDF가 중복 등록되지 않고 재시작 후 활성 버전·PDF·쪽 번호가 일치한다. 색인 실패 후 직전 버전이 조회된다. |
| 보고서 기간과 수치 기간 | Q15는 연간 값, Q21은 서로 다른 보고서의 같은 수치 기간을 찾는다. 표 필터 적용 후에도 본문 설명을 검색할 수 있다. |
| 분기·누계 분리 | 같은 `2025-Q3`을 단일 분기·누계로 가진 표에서 `period_types=["quarter"]`에 일치하는 셀만 근거 후보가 된다. |
| 초안과 키워드 | FT-04에서 초안으로 셀 값과 출처를 확인한다. 키워드 변경 미확정 상태에서는 이전 키워드가 조회되며 확정 후에는 신규 키워드만 일치한다. 같은 단어가 본문에만 있으면 완전 일치 검색에는 포함되지 않는다. |
| 비동기 요약 | 완료 시 내부 세션에 답변을 한 번만 연결한다. 공개 API에서 반복 조회 시 같은 요청과 결과를 받는다. 작업 중 변경은 실패, 완료 후 삭제·버전 전환은 409와 본문·근거 미반환을 확인한다. |
| 계산·출처 | AT-01~03의 셀과 기간이 다르게 선택되고 AT-08~10에서 0·적자·흑자 전환을 올바르게 표시한다. |
| 장애 기록 | 요청 ID로 API 결과, 폴링 결과, 실제 검색 필터, 도구 결과와 오류를 테스트 계획서 JSONL에 연결한다. |

SQL 마이그레이션과 API 모델을 작성할 때 위 키와 상태를 계약 시험으로 고정한다. 임베딩 모델·차원, 로컬 SQLite FTS5 지원, PDF 파서와 GPT Luna 호환성은 기술 검증 결과로 확정한다.
