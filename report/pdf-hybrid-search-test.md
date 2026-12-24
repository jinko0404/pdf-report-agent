# RPT-009 하이브리드 검색 회귀 테스트

## 기존 테스트 skip 원인과 수정

기존 `client` fixture는 `REPORT_TEST_DATABASE_URL`이 없으면 skip하도록 되어 있었다. 따라서 환경 변수를 지정하지 않은 이전 pytest 실행에서 기존 테스트 5건이 모두 건너뛰어졌다.

`tests/conftest.py`에 격리 DB fixture를 추가했다. `REPORT_TEST_DATABASE_URL`이 지정되지 않으면 `.env`의 PostgreSQL 설정으로 이름이 `report_agent_test_`로 시작하는 임시 DB를 만들고, 저장소 마이그레이션을 적용해 테스트한 뒤 삭제한다. 별도 테스트 DSN을 지정하면 이름이 허용된 접두사인지 확인한다. 실패 로그에 DB 비밀번호가 표시되지 않도록 fixture DSN 표현도 가렸다.

## 추가한 자동 회귀 테스트

`test_hybrid_search_ranks_sources_respects_empty_scope_and_falls_back`에서 아래 동작을 검사한다.

- 보고서 확정 후 본문·표 청크 모두 임베딩 저장
- `/api/search`의 키워드·pgvector 결합과 출처·PDF 페이지 링크 반환
- 빈 `report_ids` 범위에서 결과가 없는지 확인
- 임베딩 오류 때 키워드 검색으로 전환하고 `degraded=true`를 반환하는지 확인

## 실행 결과

| 검증 | 결과 |
| --- | --- |
| 기본 pytest 실행 | 6 passed, 15.89초 |
| 기존 업로드·중복·손상 PDF·확정 테스트 | 5 passed |
| 하이브리드 검색 회귀 테스트 | 1 passed |
| 실제 프로젝트 PostgreSQL RPT-009 통합 시험 | 통과, 청크 126개 중 임베딩 126개 저장 |
| 검색 결과 | HTTP 200, `hybrid`, `degraded=false`, 페이지 7·15·13·11·8 |
| 프로젝트 DB 보고서 행 수 | 롤백 전 0개, 롤백 후 0개 |
| pytest 임시 DB | fixture 종료 시 삭제 |

실제 프로젝트 DB 통합 시험은 RPT-009 등록·확정·검색을 바깥 트랜잭션 안에서 실행한 뒤 롤백했다. 테스트 보고서·작업·색인 행과 임시 PDF는 남지 않았다.

첫 자동 실행에서는 검색 테스트가 기존 테스트와 같은 PDF 해시를 사용해 중복 등록으로 실패했다. 후행 줄바꿈을 늘려 입력을 분리했고, 재실행에서 전체 6건이 통과했다.
