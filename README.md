# MES Tracking Fail 자연어 설명 시스템

제조 MES **Tracking 모듈**에서 발생하는 다수의 Fail 에 대해,
**GitHub Enterprise Server 소스코드 + Oracle DB 실제 데이터**를 근거로
**한국어 자연어 설명**을 생성하는 **FastAPI + LangChain Agent** 기반 REST API 서버입니다.

> 요구사항·설계(`SPEC.md`)와 작업 규칙(`CLAUDE.md`)은 사내 문서라 이 저장소에 포함하지 않습니다.
> 본문에서 `SPEC §N` 으로 인용되는 항목은 해당 문서의 절 번호입니다.

---

## 1. 요구 환경

| 항목 | 값 |
|---|---|
| Python | **3.11 이상** (3.13.15 에서 설치·테스트 검증 완료) |
| OS | Windows Server (개발은 Windows/Linux 무관) |
| 외부 시스템 | GHES(`/api/v3`), Oracle 19c, 사내 LLM |

> **Oracle 드라이버 패키지명 주의**
> 드라이버의 공식 이름은 *python-oracledb* 지만, **PyPI 배포명과 import 이름은 모두 `oracledb`** 입니다.
> `requirements.txt` 에 `python-oracledb` 로 적으면 그런 패키지가 없어 설치가 실패합니다.
> (단위 테스트는 `oracledb` 를 지연 import 하므로 미설치 상태에서도 전부 실행됩니다)

---

## 2. 설치 및 기동

```bash
# 1) 의존성 설치
pip install -r requirements.txt

# 2) 환경설정
copy .env.example .env          # Windows
#   → .env 에서 "★ 필수 입력" 표시 항목을 실제 값으로 교체

# 3) 연결 진단 (기동 전 확인 권장)
python scripts\check_oracle.py
python scripts\check_github.py TRACK     # 인자는 FAIL_ALARM 의 OWNER 값 예시
python scripts\check_llm.py

# 4) 기동  ※ 반드시 단일 워커
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1

# 개발 중 자동 리로드
uvicorn app.main:app --reload --port 8000

# 5) 호출 테스트
curl -X POST http://localhost:8000/mes-fail/explain ^
  -H "Content-Type: application/json" ^
  -d "{\"fail_code\":\"TRK-1023\",\"fail_comment\":\"Lot is on HOLD state.\",\"lot_id\":\"LOT2026081300123\"}"

# 6) 로그 확인
type logs\mes-fail-explainer.log
```

> `gunicorn` 은 Windows 를 지원하지 않으므로 사용하지 않습니다.
> 다중 워커로 띄우면 로그 rotate 시 파일 잠금 충돌이 발생하므로 `--workers 1` 을 유지하십시오.

### 서비스 등록 (Windows)

부팅 시 자동 기동이 필요하면 **NSSM** 또는 **작업 스케줄러**로 위 `uvicorn` 명령을 등록합니다.

---

## 3. `.env` 작성 가이드

`.env.example` 의 주석 표시를 따르십시오.

| 표시 | 의미 |
|---|---|
| `★ 필수 입력` | 비어 있으면 **서버가 기동을 거부**합니다 |
| `☆ 확인 권장` | 기본값으로도 동작하지만 사내 환경에 맞는지 확인이 필요합니다 |
| `⚠ 규격 미확인` | SPEC §17 미확정 항목. 실제 규격 확인 후 조정합니다 |

### 반드시 채워야 하는 15개 키

| 그룹 | 키 |
|---|---|
| 사내 LLM | `LLM_URL`, `LLM_API_KEY` |
| GHES | `GITHUB_API_BASE`, `GITHUB_TOKEN`, `GITHUB_ORG`, `GITHUB_REPO_PREFIX` |
| Oracle | `ORACLE_USER`, `ORACLE_PASSWORD`, `ORACLE_DSN` |
| FAIL_ALARM | `ALARM_COL_FAIL_CODE`, `ALARM_COL_FAIL_COMMENT`, `ALARM_COL_LOT_ID`, `ALARM_COL_CST_ID`, `ALARM_COL_EQP_ID`, `ALARM_COL_OCCUR_TIME` |

`TABLE_DICT_PATH` 는 비어 있어도 기동됩니다(경고 로그만 남고 빈 사전으로 시작).

### 값 작성 시 주의점

1. **`ALARM_COL_FUNCTION` 은 작은따옴표로 한 번 더 감쌉니다.**
   ```
   ALARM_COL_FUNCTION='"FUNCTION"'
   ```
   `FUNCTION` 은 Oracle 예약어라 큰따옴표가 필요한데, `.env` 파서가 바깥 따옴표를 벗겨내기
   때문입니다. 코드는 이 값을 그대로 SQL 에 넣으므로 따옴표를 임의로 제거하지 마십시오.

2. **`LLM_AUTH_PREFIX` 의 끝 공백도 작은따옴표로 보존합니다.**
   ```
   LLM_AUTH_PREFIX='Bearer '
   ```
   (공백 없이 `Bearer` 로만 적어도 코드가 공백 하나를 보충합니다)

3. **`API_ROOT_PATH` 는 Nginx `location` 과 반드시 일치**시켜야 합니다. 불일치하면 404 가 납니다.

4. `.env` 는 **절대 커밋하지 않습니다.** `.gitignore` 에 포함되어 있습니다.

---

## 4. API

### 엔드포인트

```
POST {API_ROOT_PATH}{API_EXPLAIN_PATH}      기본값: POST /mes-fail/explain
Content-Type: application/json
```

헬스체크 등 부가 엔드포인트는 제공하지 않습니다(요구사항).

### 요청

```json
{
  "fail_code":    "TRK-1023",
  "fail_comment": "Lot is on HOLD state. cannot move to next step.",
  "occur_time":   "2026-08-13T09:21:33",
  "lot_id":       "LOT2026081300123",
  "eqp_id":       "EQP-CVD-01",
  "cst_id":       "CST-00871",
  "glass_id":     "GLS-0099213"
}
```

`fail_code` 와 `fail_comment` 만 필수입니다. 나머지는 **값이 있는 것만** 조회 조건과
SQL 바인드 값으로 사용됩니다.

### 응답 (성공 / 실패)

```json
{ "request_id": "a3f9c1", "status": "success",
  "summary": "...", "detail": "...", "error_code": null, "error_message": null }
```

```json
{ "request_id": "b7d2e0", "status": "fail",
  "summary": null, "detail": null,
  "error_code": "E501_TIMEOUT",
  "error_message": "분석 시간이 초과되었습니다. 담당 엔지니어에게 문의해 주세요. (요청번호: b7d2e0)" }
```

### 에러 코드

| 코드 | HTTP | 조건 |
|---|---|---|
| `E400_INVALID_REQUEST` | 400 | 필수 필드 누락/형식 오류 |
| `E410_ALARM_NOT_FOUND` | 404 | FAIL_ALARM 조회 결과 없음 |
| `E420_SOURCE_NOT_FOUND` | 404 | 클래스/키워드 모두 매칭 실패 |
| `E430_GITHUB_ERROR` | 502 | GHES API 통신/인증 오류 |
| `E440_DB_ERROR` | 502 | Oracle 연결/실행 오류 |
| `E450_SQL_BLOCKED` | 400 | SELECT 외 구문 차단 (내부 처리 — Agent 에 반려 메시지 반환) |
| `E460_LLM_ERROR` | 502 | LLM 호출 실패 / 응답 파싱 실패 |
| `E501_TIMEOUT` | 504 | 전체 60초 초과 |
| `E502_MAX_ITERATION` | 500 | Tool 호출 10회 초과 |
| `E599_UNKNOWN` | 500 | 그 외 |

> **부분 정보로 추측성 응답을 만들지 않습니다.** Tool 실패는 곧 요청 실패입니다.
> 단 `E450_SQL_BLOCKED` 는 Agent 에게 반려 메시지를 돌려 다른 시도를 유도하는 예외이며,
> `lookup_table_dictionary` 조회 실패도 요청 실패로 취급하지 않습니다(보강 정보).

---

## 5. 로그 확인

```bash
type logs\mes-fail-explainer.log
```

| 항목 | 값 |
|---|---|
| 위치 | `LOG_DIR` (기본 `./logs`, 없으면 자동 생성) |
| 회전 | 일별(`midnight`), 파일명에 날짜 suffix |
| 보관 | `LOG_RETENTION_DAYS` 일 (기본 7일), 초과분 자동 삭제 |
| 인코딩 | **UTF-8 고정** — Windows 기본 cp949 로 열리면 한글이 깨집니다 |
| 상관관계 | 요청마다 6자리 `request_id` 발급, 요청 단위로 버퍼링 후 일괄 기록 |

로그 1건에는 **입력 → 도구 호출·인자·결과 → 실행 SQL·조회 데이터 → LLM 최종 응답 전문 →
종료 결과**가 모두 담깁니다. 응답이 이상할 때 로그만 보고 판단 과정을 재구성할 수 있습니다.

```
================================================================================
요청 시작 | 요청번호: a3f9c1 | 2026-08-13 09:21:33.412
================================================================================
[입력 정보]
  Fail 코드    : TRK-1023
  ...
[도구 호출 #1] lookup_fail_location — Fail 발생 위치 조회
  인자   : fail_code=TRK-1023, lot_id=LOT2026081300123
  결과   : owner=TRACK / repo=mes-TRACK / class=... / function=...
  소요   : 0.31초
...
[LLM 최종 응답]
  요약 : ...
  상세 :
    ...
--------------------------------------------------------------------------------
요청 종료 | 요청번호: a3f9c1 | 결과: 성공 | 총 소요: 15.2초 | 도구 호출: 4회
================================================================================
```

### 문의 대응 방법

사용자가 전달한 `request_id` 로 로그를 검색하면 해당 요청의 전 과정을 즉시 찾을 수 있습니다.

```powershell
Select-String -Path logs\mes-fail-explainer.log* -Pattern "a3f9c1" -Context 0,80
```

### 운영 유의사항

- 요청 1건당 로그 크기는 **30~50KB** 수준입니다(소스 본문 + DB 결과 + LLM 응답 전문).
  일 수백 건 기준 일 15MB 내외, 7일 보관 시 100MB 수준입니다.
- 조회된 Lot/Glass/설비 **실 데이터가 로그에 남으므로**, 로그 디렉터리 접근 권한을
  서버 관리자 선에서 통제하십시오.
- 안정화 후 상세 로그가 불필요해지면 `LOG_TRACE_ENABLED=false` 로 전환하십시오(요약만 기록).
- 토큰·비밀번호·DSN 은 마스킹 필터가 `***` 로 치환합니다. 단위 테스트로 검증됩니다.

---

## 6. 프롬프트 운영

파일럿 기간 중 담당 엔지니어는 **로그를 보고 응답을 검수**하고, 추론에 도움이 되는 도메인 지식을
`app/agent/prompts.py` 의 `DOMAIN_RULES` 리스트에 **한 줄씩 추가**합니다.

```python
DOMAIN_RULES: list[str] = [
    ...,
    "STATE 컬럼의 'H'는 Hold를 의미한다",   # ← 이렇게 한 줄 추가
]
```

프롬프트만 수정하고 **재기동**하면 반영됩니다. 코드 로직 수정은 필요하지 않습니다.

---

## 7. 테스트

```bash
# 단위 테스트 — 외부 연결 없이 항상 실행 가능
pytest tests\unit -v
```

| 파일 | 검증 대상 |
|---|---|
| `test_sql_guard.py` | SELECT 전용 검증기 (세미콜론 인젝션·주석 우회·DML 차단) — **가장 중요** |
| `test_java_extract.py` | 메서드/클래스 추출, 절단 처리, 절단 마커 |
| `test_log_mask.py` | 시크릿 마스킹, 필드 절단, 한글 인코딩, 요청 시작/종료 기록 |
| `test_config.py` | 필수 환경변수 누락 시 한국어 에러, 기본값 일치 |
| `test_prompts.py` | 프롬프트 필수 지침 포함, 값 없는 필드 표기 |
| `test_agent_runner.py` | 응답 JSON 파싱, 코드펜스 제거, 반복 상한 환산 |
| `test_table_dict.py` | 사전 JSON 3가지 형태 파싱, 파일 없음/깨짐 내성 |
| `test_routes.py` | 예외 → 에러 코드 매핑, 요청번호 부착, 내부 정보 비노출 |
| `test_alarm_tool.py` | 알람 SQL 조립, 바인드 변수 전용 전달, Glass ID·comment 제외 확인 |
| `test_end_to_end.py` | 전 구간 통합 (외부 시스템 stub), 로그 포맷 검증 |

통합 테스트는 실제 GHES/Oracle/LLM 연결이 필요하므로 자동화하지 않습니다.
대신 `scripts/check_*.py` 로 각 연동을 단독 진단합니다.

### 테스트 로그 확인

테스트도 운영과 **같은 `logs/`** 에 기록합니다. 전 구간이 도는 로그를 보려면 정상 경로
테스트를 단독 실행하십시오. 전체를 돌리면 마지막 테스트 로그만 남습니다.

```powershell
pytest "tests\unit\test_end_to_end.py::test_전_구간이_정상_동작하고_로그가_남는다" -q
Get-Content logs\mes-fail-explainer.log -Encoding utf8
```

도구 5종 호출 → 소스 본문 → 실행 SQL → 조회 결과 표 → LLM 최종 응답까지
SPEC §14.2 포맷 전체가 담깁니다.

> ⚠️ 로그 검증 테스트는 시작 시 **로그 파일을 삭제**합니다. 직전에 서버를 띄워 남긴 기록이
> 있다면 함께 지워지니, 보존이 필요하면 복사해 두거나 `LOG_DIR` 을 따로 지정해 실행하십시오.
>
> ```powershell
> $env:LOG_DIR = "$PWD\logs-test"; pytest tests\unit -q; Remove-Item Env:LOG_DIR
> ```

---

## 8. 미확정 항목 — 실값 확인 후 고쳐야 할 곳 (SPEC §17)

**T1 을 제외한 모든 항목은 환경변수로 외부화되어 코드 수정 없이 대응 가능합니다.**

| # | 항목 | 영향 | **고쳐야 할 곳** |
|---|---|---|---|
| **T1** | 사내 LLM 의 **Tool Calling 요청/응답 JSON 형태** | 래퍼 구현 직결. 틀리면 Agent 가 동작하지 않음 | ① `.env` → `LLM_TOOLS_KEY`, `LLM_TOOL_CALLS_KEY`<br>② 구조 자체가 다르면 `app/llm/inhouse_chat.py` 의 `format_tools_for_inhouse()` / `parse_tool_calls()`<br>③ `python scripts\check_llm.py` 로 응답 원문 확인 |
| T2 | `FAIL_ALARM` 의 fail_code / comment / lot_id / cst_id / eqp_id / occur_time **실제 컬럼명** | Alarm Tool 쿼리 | `.env` → `ALARM_COL_*` 6개 (`ALARM_TABLE` 에 스키마 접두가 필요할 수도 있음)<br>※ **Glass ID 컬럼은 존재하지 않음이 확인되었습니다** — `glass_id` 는 알람 조회 조건에 쓰지 않고 `run_select` 바인드 값으로만 사용합니다 |
| T3 | `GITHUB_REPO_PREFIX` 실제 값 및 조합 규칙 | repo 식별 | `.env` → `GITHUB_REPO_PREFIX`<br>조합 규칙 자체가 다르면 `app/config.py` 의 `Settings.build_repo_name()` |
| T4 | GHES 버전 | Code Search 최적화 가능 여부 | 현 설계(Trees+Contents)는 버전 무관하게 동작. 조치 불필요 |
| T5 | 대상 저장소 규모(파일 수) | grep 성능 | `.env` → `GITHUB_MAX_GREP_FILES`, `GITHUB_TREE_CACHE_TTL_SEC`<br>Trees 응답이 `truncated` 면 `E430` 으로 실패하므로 로그로 확인 |
| T6 | Oracle 접속 정보 및 **SELECT 전용 계정** 발급 | DB Tool | `.env` → `ORACLE_USER`, `ORACLE_PASSWORD`, `ORACLE_DSN` (DBA 협의 필요) |
| T7 | 로그 디렉터리 위치 및 디스크 여유 | 로그 적재 | `.env` → `LOG_DIR`, `LOG_RETENTION_DAYS`, `LOG_MAX_FIELD_CHARS` |
| **T8** | 테이블 사전 JSON 의 **실제 키/필드 구조** | `table_dict_client.py` 파싱 로직 | `app/clients/table_dict_client.py` 상단의 `*_ALIASES` 목록<br>(현재 3가지 형태를 추정 지원. 구조가 크게 다르면 `_parse_document()` 수정) |

### T1 확인 절차 (가장 먼저 할 일)

1. **사내에 이미 LangChain 에이전트 운영 사례가 있다면 그 래퍼 코드를 우선 재사용하십시오.**
   가장 안전하고 빠릅니다.
2. 없다면 `python scripts\check_llm.py` 를 실행합니다.
   - 기본 호출이 성공하면 `LLM_URL` / `LLM_API_KEY` / `LLM_RESULT_KEY` 는 맞는 것입니다.
   - Tool Calling 단계에서 실패하거나 tool 호출을 못 찾으면 **응답 원문이 출력**됩니다.
     원문에서 tool 호출이 실제로 담긴 필드명을 찾아 `LLM_TOOL_CALLS_KEY` 에 넣으십시오.

### T8 현재 지원 중인 추정 구조

```jsonc
// 형태 1 — 테이블명이 최상위 키
{ "SF_LOT": { "description": "...", "columns": { "STATE": { "description": "...", "values": { "H": "Hold" } } } } }

// 형태 2 — 배열을 감싼 형태
{ "tables": [ { "name": "SF_LOT", "description": "...", "columns": [ { "name": "STATE", "values": [ { "code": "H", "description": "Hold" } ] } ] } ] }

// 형태 3 — 최상위가 배열
[ { "table_name": "SF_LOT", "comment": "...", "cols": [ { "column_name": "STATE", "codes": { "H": "Hold" } } ] } ]
```

키 이름은 `description`/`desc`/`comment`/`설명`, `columns`/`cols`/`컬럼`,
`values`/`codes`/`코드값` 등 여러 별칭을 받아들입니다.

---

## 9. 구조

```
mes-fail-explainer/
├── .env.example              # 전체 환경변수 템플릿
├── .gitignore                # .env, logs/ 포함
├── requirements.txt
├── README.md
├── logs/                     # 로그 출력 (git 제외, 자동 생성)
├── scripts/                  # 연결 진단 3종
│   ├── _common.py
│   ├── check_github.py
│   ├── check_oracle.py
│   └── check_llm.py
├── tests/unit/               # 외부 연결 없이 실행되는 단위 테스트
└── app/
    ├── main.py               # FastAPI 앱 + lifespan (풀·로거·사전 초기화)
    ├── config.py             # ★ 유일한 os.getenv 허용 지점
    ├── schemas.py            # 요청/응답 Pydantic 모델
    ├── errors.py             # 에러코드 Enum + 예외 계층
    ├── api/routes.py         # POST 엔드포인트 1개 + 예외 매핑
    ├── llm/inhouse_chat.py   # 사내 LLM ChatModel 래퍼 (bind_tools 포함)
    ├── agent/
    │   ├── prompts.py        # ★ 모든 프롬프트 + DOMAIN_RULES
    │   └── runner.py         # Agent 생성/타임아웃/응답 파싱
    ├── tools/                # Tool 5종
    ├── clients/              # GHES / Oracle / 테이블 사전
    └── utils/                # java_extract / sql_guard / trace_logger
```

**레이어 규칙**: `routes → runner → tools → clients → 외부 시스템`, 그리고 모든 계층이 `utils` 사용.
역방향 호출은 금지합니다.

---

## 10. 보안 요약

| 대상 | 방식 |
|---|---|
| GHES | PAT 1개(서비스 계정), **repo read 권한만** |
| Oracle | 서비스 계정 1개, **SELECT 전용 권한** (DML/DDL 미부여) |
| 사내 LLM | 사내 규격 인증 헤더 |

**SELECT 전용 강제는 2중 방어**입니다.

1. **코드 레벨** — `app/utils/sql_guard.py`
   주석 제거 → 후행 세미콜론 1개만 허용 → 다중 문장 차단 → 첫 키워드가 `SELECT`/`WITH` 인지 확인
   → 금지 키워드 검사 → `ROWNUM` 상한 래핑. **이 순서를 바꾸면 우회가 가능해집니다.**
2. **계정 레벨** — DB 계정에 SELECT 외 권한을 부여하지 않습니다.

**문자열 리터럴 정책**: 모든 검사는 작은따옴표 리터럴 **바깥**만 대상으로 합니다.
MES 데이터에는 `DELETE`/`UPDATE`/`CREATE` 를 값으로 갖는 코드성 컬럼이 실제로 존재해,
`WHERE ACTION_CODE = 'DELETE'` 같은 정상 조회를 막지 않기 위함입니다.
리터럴 안의 내용은 Oracle 이 값으로만 취급하므로 실행되지 않으며, 리터럴 밖의 세미콜론과
금지 키워드는 그대로 차단됩니다. 열린 따옴표로 뒷부분을 리터럴처럼 위장하는 우회를 막기 위해
**따옴표가 닫히지 않은 SQL 은 거부**합니다.

차단된 SQL 은 **원문 그대로 로그에 기록**됩니다(공격 시도 및 Agent 오작동 추적용).
