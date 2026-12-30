# 보고서 분석 화면 실연동 검증

dev에서 FastAPI 정적 페이지와 바닐라 JS로 PDF 등록·검토·확정, 문서 검색, 채팅 요약·비교, 원문 근거 조회를 연결했다. 브라우저가 API를 직접 호출했으며 Playwright로 설치된 Microsoft Edge를 제어했다. 프로젝트 설정의 PostgreSQL·pgvector와 GPT Luna를 사용했다.

| 화면 동작 | 확인한 결과 |
|---|---|
| RPT-009·010 등록 및 초안 검토 | 두 PDF의 추출 초안에 각각 16쪽이 표시됐다. |
| 확정 및 색인 | 작업 완료 후 두 보고서가 v1 및 검색 가능 상태로 표시됐다. |
| 선택 보고서 검색 | 연결 영업이익 검색에서 키워드와 의미 검색을 결합한 페이지 결과가 표시됐다. |
| RPT-010 요약 | 선택한 한 편에서 16/16쪽 처리와 연결 영업이익 7,123억 원이 표시됐다. |
| 같은 대화에서 원문 확인 | 출처를 선택해 원문 상세를 받았다. RPT-010 v1, PDF 13쪽, 25.4Q 열과 7,123이 일치했다. 브라우저에서 원문 PDF 링크를 눌러 HTTP 200 및 PDF 미디어 유형을 확인했다. |
| RPT-009·010 비교 | 화면에서 두 보고서를 선택했다. 연결 영업이익 +466억 원과 7.00%, 연결 매출액의 계산식이 표시됐다. |
| 새로고침·화면 폭 | 새로고침 후 문서 목록이 PostgreSQL에서 다시 로드됐다. 390px 화면에서 전체 가로 스크롤과 JavaScript 오류가 없었다. |
| 목록 API | Q4와 검색 가능 상태 필터 및 발표일 정렬 요청이 지정한 계약으로 반환됐다. |

최종 브라우저 통합 시험은 **1건 통과(33.33초)**였다. 한 흐름에서 위 항목 전체를 확인했다.

## 범위와 데이터 정리

검색 범위는 체크박스로 정한다. 모두 해제하면 확정 문서 전체를 검색한다. 자동 비교 버튼은 두 분기의 발행사가 같을 때 최초 발표 매출액과 영업이익을 비교하고, 발행사가 다르면 질문 입력으로 연결한다. 화면의 초안 검토는 메타데이터와 당기 셀 표본을 확인한 뒤 확정하는 흐름이다. 셀 편집 기능에 대한 검증은 이 시험에 포함되지 않는다.

RPT-009·010 시험 사본에 고유한 PDF 주석을 붙여 기존 등록 문서와 구분했다. FastAPI 시험 서버의 DB 쓰기를 외부 트랜잭션에 묶어 종료 시 롤백했다. 별도 연결에서 두 시험 보고서와 버전·작업·재무 셀·청크 252개·기간 태그가 남지 않았고 임시 저장소도 삭제된 것을 확인했다.

## 재현

Playwright는 시험용 Python 경로에 설치했다. 아래 PowerShell 명령에서 Edge 경로는 설치 위치에 맞게 설정한다. 경로 변수를 생략하면 Playwright의 기본 Chromium을 사용한다.

~~~powershell
$uiTestLib = Join-Path ([System.IO.Path]::GetTempPath()) 'report-agent-browser-libs'
python -m pip install --target $uiTestLib playwright==1.66.1
$env:PYTHONPATH = $uiTestLib
$env:RUN_REPORT_BROWSER_TEST = '1'
$env:REPORT_BROWSER_PATH = 'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
python -X utf8 -B -m pytest -s -q --tb=short -p no:cacheprovider tests/test_workspace_browser.py
~~~
