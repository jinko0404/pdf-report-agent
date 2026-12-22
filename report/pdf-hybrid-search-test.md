# RPT-009 임베딩 및 하이브리드 검색 검증

## 적용 내용

`003_chunk_embeddings.sql`을 실제 PostgreSQL `personal_report_agent` DB에 반영했다. `report_agent.chunks`에 384차원 벡터와 임베딩 버전 열, 두 값의 동시 설정 제약을 추가했으며 앱 역할에는 두 열의 갱신 권한을 부여했다. DB에는 pgvector 0.8.7이 설치되어 있다.

코드는 로컬 캐시된 `intfloat/multilingual-e5-small` 리비전 `614241f622f53c4eeff9890bdc4f31cfecc418b3`을 사용했다. 모델 가중치 다운로드 없이 CPU에서 실행했다.

## 실제 PostgreSQL API 시험

RPT-009 PDF를 임시 저장소에 올리고 등록, 초안 확인, 확정·색인, 작업 조회 및 검색 API를 실행했다. 시험 행과 파일은 정리했다.

| 항목 | 결과 |
| --- | --- |
| 등록 작업 / 색인 작업 | 모두 `completed` |
| 활성 버전 | revision 1, `ready` |
| 본문·표 청크 | 126개 |
| pgvector 임베딩 | 126개, 모두 384차원 및 현재 모델 버전 |
| 검색 요청 | `2025년 3분기 영업이익`, RPT-009 범위 지정, HTTP 200 |
| 검색 모드 | `hybrid`, `degraded=false` |
| 반환 페이지 | 13, 15, 8, 7, 11 |
| 트랜잭션 롤백 후 보고서 행 | 0개 |

검색 결과는 키워드 순위와 pgvector 코사인 거리 순위를 Reciprocal Rank Fusion으로 합쳤다. 테스트에 사용한 임시 보고서와 저장 파일은 남기지 않았다. 마이그레이션과 앱 역할 권한은 유지했다.

## 코드 확인

- `python -m compileall -q app` 통과
- `python -m pytest -q` 실행 결과 5개 테스트가 skip됨. 현재 저장소에 실행 가능한 자동 테스트가 없어 회귀 커버리지는 확보되지 않았다.

이번 확인은 RPT-009 단일 문서와 한 검색어에 대한 통합 시험이다. 검색 품질 목표 전체나 다중 문서 순위 성능을 검증한 결과로 해석하면 안 된다.
