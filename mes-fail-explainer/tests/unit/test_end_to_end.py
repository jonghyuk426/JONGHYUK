"""전 구간 통합 확인 (LB-032, LB-033, LB-034, LB-042).

사내 LLM·GHES·Oracle 을 모두 대체(stub)해 **외부 접속 없이** 요청 1건의 전 과정을 돌린다.
확인하는 것

    - Agent 가 Tool 5종을 순서대로 호출하고 최종 JSON 응답을 만드는지
    - 로그가 SPEC §14.2 포맷(한국어 라벨)대로 남는지
    - "요청 시작"과 "요청 종료"가 모두 기록되는지
    - 차단된 SQL 이 원문 그대로 로그에 남고, 요청은 실패하지 않는지
    - JSON 이 아닌 산문 응답이 와도 1회 재요청으로 복구되는지
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.api import routes
from app.clients.github_client import TreeEntry
from app.config import settings
from app.llm.inhouse_chat import InhouseChatModel
from app.schemas import QueryResult
from app.utils import trace_logger as tl

_SAMPLE_JAVA = (Path(__file__).parent / "fixtures" / "SampleChecker.java").read_text(encoding="utf-8")
_SAMPLE_PATH = "src/main/java/com/example/mes/tracking/SampleChecker.java"

_REQUEST_BODY = {
    "fail_code": "TRK-1023",
    "fail_comment": "Lot is on HOLD state. cannot move to next step.",
    "occur_time": "2026-08-13T09:21:33",
    "lot_id": "LOT2026081300123",
    "eqp_id": "EQP-CVD-01",
}


def _tool_message(name: str, args: dict) -> ChatResult:
    """Tool 을 1건 호출하는 LLM 응답을 만든다."""
    message = AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"call-{name}", "type": "tool_call"}],
    )
    return ChatResult(generations=[ChatGeneration(message=message)])


def _text_message(text: str) -> ChatResult:
    """텍스트만 돌려주는 LLM 응답을 만든다."""
    return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])


#: 각 테스트가 시작될 때의 로그 파일 크기(바이트).
#: :func:`_read_log` 는 이 위치 이후만 읽어 **그 테스트가 새로 남긴 내용만** 검증한다.
_log_offset = 0


@pytest.fixture(autouse=True)
def _clean_logging() -> Iterator[None]:
    """로그 파일은 **지우지 않고**, 이 테스트가 새로 기록할 시작 위치만 기억한다.

    로그는 운영과 동일하게 한 파일에 계속 누적되며 자정마다 회전한다.
    """
    global _log_offset

    tl.shutdown_logging()
    log_path = settings.log_dir_path / settings.LOG_FILE_NAME
    _log_offset = log_path.stat().st_size if log_path.exists() else 0
    tl.init_logging()
    yield
    tl.shutdown_logging()


def _read_log() -> str:
    """이 테스트가 새로 기록한 로그만 읽는다 (offset 이후)."""
    path = settings.log_dir_path / settings.LOG_FILE_NAME
    if not path.exists():
        return ""
    with path.open("rb") as handle:
        handle.seek(_log_offset)
        return handle.read().decode(settings.LOG_ENCODING)


@pytest.fixture()
def stub_externals(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """GHES / Oracle / 테이블 사전을 모두 대체한다."""

    # --- Oracle -----------------------------------------------------------------
    async def fake_alarm_select(sql: str, binds: dict | None = None) -> QueryResult:
        return QueryResult(
            columns=["OWNER", "CLASS", "FUNCTION", "OCCUR_TIME"],
            rows=[["TRACK", "SampleChecker", "checkMovable", "2026-08-13 09:21:33"]],
            row_count=1,
            truncated=False,
        )

    async def fake_query_select(sql: str, binds: dict | None = None) -> QueryResult:
        return QueryResult(
            columns=["LOT_ID", "STATE", "HOLD_CODE"],
            rows=[["LOT2026081300123", "H", "QA-HOLD"]],
            row_count=1,
            truncated=False,
        )

    monkeypatch.setattr("app.tools.alarm_tool.execute_select", fake_alarm_select)
    monkeypatch.setattr("app.tools.query_tool.execute_select", fake_query_select)

    # --- GHES -------------------------------------------------------------------
    entry = TreeEntry(path=_SAMPLE_PATH, sha="deadbeef", size=len(_SAMPLE_JAVA))

    async def fake_list(repo: str, use_cache: bool = True) -> list[TreeEntry]:
        return [entry]

    async def fake_find(repo: str, class_name: str) -> list[TreeEntry]:
        return [entry] if class_name == "SampleChecker" else []

    async def fake_content(repo: str, path: str, sha: str | None = None) -> str:
        return _SAMPLE_JAVA

    monkeypatch.setattr("app.clients.github_client.github_client.list_java_files", fake_list)
    monkeypatch.setattr("app.clients.github_client.github_client.find_by_class_name", fake_find)
    monkeypatch.setattr("app.clients.github_client.github_client.get_file_content", fake_content)

    # --- 테이블 사전 --------------------------------------------------------------
    dict_path = tmp_path / "table_dict.json"
    dict_path.write_text(
        json.dumps(
            {
                "SF_LOT": {
                    "description": "Lot 마스터 테이블",
                    "columns": {
                        "STATE": {"description": "Lot 상태", "values": {"H": "Hold", "N": "Normal"}}
                    },
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", str(dict_path))
    from app.clients.table_dict_client import table_dict_client

    table_dict_client.load(force=True)


@pytest.fixture()
def client() -> Iterator[TestClient]:
    """lifespan 없이 라우터만 등록한 테스트 클라이언트."""
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _install_script(monkeypatch: pytest.MonkeyPatch, script: list[ChatResult]) -> list[int]:
    """LLM 응답 시나리오를 순서대로 돌려주도록 모델을 대체한다."""
    counter = [0]

    async def fake_agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        index = min(counter[0], len(script) - 1)
        counter[0] += 1
        return script[index]

    monkeypatch.setattr(InhouseChatModel, "_agenerate", fake_agenerate)
    monkeypatch.setattr(
        InhouseChatModel,
        "_generate",
        lambda self, messages, stop=None, run_manager=None, **kwargs: script[-1],
    )
    return counter


# ======================================================================================
# 정상 시나리오
# ======================================================================================
def test_전_구간이_정상_동작하고_로그가_남는다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    _install_script(
        monkeypatch,
        [
            _tool_message("lookup_fail_location", {"fail_code": "TRK-1023", "lot_id": "LOT2026081300123"}),
            _tool_message("find_source_file", {"repo": "dummy-TRACK", "class_name": "SampleChecker"}),
            _tool_message(
                "read_source",
                {"repo": "dummy-TRACK", "path": _SAMPLE_PATH, "function_name": "checkMovable"},
            ),
            _tool_message(
                "run_select",
                {
                    "sql": "SELECT LOT_ID, STATE, HOLD_CODE FROM SF_LOT WHERE LOT_ID = 'LOT2026081300123'",
                    "purpose": "해당 Lot 의 현재 상태와 Hold 사유 확인",
                },
            ),
            _tool_message("lookup_table_dictionary", {"table_name": "SF_LOT", "column_names": ["STATE"]}),
            _text_message(
                json.dumps(
                    {
                        "summary": "해당 Lot 이 HOLD 상태이기 때문에 다음 공정으로 진행할 수 없어 처리가 거부되었습니다.",
                        "detail": "확인 결과 LOT2026081300123 은 현재 STATE='H'(Hold) 상태입니다.",
                    },
                    ensure_ascii=False,
                )
            ),
        ],
    )

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert "HOLD" in body["summary"]

    log = _read_log()
    # SPEC §14.2 포맷 — 한국어 라벨
    assert "요청 시작 | 요청번호:" in log
    assert "[입력 정보]" in log
    assert "Fail 코드    : TRK-1023" in log
    assert "[LLM 최종 응답]" in log
    assert "요청 종료 | 요청번호:" in log
    assert "결과: 성공" in log
    # Tool 이름은 영문 원문 + 한국어 설명 병기
    for tool_name in [
        "lookup_fail_location — Fail 발생 위치 조회",
        "find_source_file — 소스 파일 탐색",
        "read_source — 소스 본문 조회",
        "run_select — DB 조회",
        "lookup_table_dictionary — 테이블 사전 조회",
    ]:
        assert tool_name in log, tool_name
    # 소스 본문과 조회 데이터가 전문으로 남는다
    assert "---- 소스 시작 ----" in log
    assert "조회 목적 : 해당 Lot 의 현재 상태와 Hold 사유 확인" in log
    assert "QA-HOLD" in log
    # 도구 호출 횟수가 종료 줄에 집계된다
    assert "도구 호출: 5회" in log


# ======================================================================================
# SQL 차단 — 요청 실패가 아니다
# ======================================================================================
def test_SQL이_차단되어도_요청은_계속된다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    blocked_sql = "UPDATE SF_LOT SET STATE='N' WHERE LOT_ID='LOT2026081300123'"
    _install_script(
        monkeypatch,
        [
            _tool_message("run_select", {"sql": blocked_sql, "purpose": "Lot 상태 갱신"}),
            _text_message(
                json.dumps({"summary": "요약입니다.", "detail": "상세입니다."}, ensure_ascii=False)
            ),
        ],
    )

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 200
    assert response.json()["status"] == "success"

    log = _read_log()
    assert blocked_sql in log  # 차단된 SQL 은 원문 그대로 기록된다
    # 검증 순서상 4단계(첫 키워드)에서 먼저 걸린다 (SPEC §11.2)
    assert "차단됨 — 첫 키워드가 UPDATE 입니다" in log
    assert "결과: 성공" in log


# ======================================================================================
# 응답 포맷 교정 재요청
# ======================================================================================
def test_산문_응답은_1회_재요청으로_복구된다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    _install_script(
        monkeypatch,
        [
            _text_message("죄송합니다. JSON 형식을 잊었습니다. 그냥 설명드리자면 Lot 이 Hold 상태입니다."),
            _text_message(
                '```json\n{"summary": "교정된 요약", "detail": "교정된 상세"}\n```'
            ),
        ],
    )

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 200
    body = response.json()
    assert body["summary"] == "교정된 요약"

    log = _read_log()
    assert "[재요청]" in log
    assert "JSON 파싱 실패 — 원문" in log


def test_재요청_후에도_실패하면_E460이_된다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    _install_script(monkeypatch, [_text_message("계속 산문으로만 답합니다.")])

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 502
    body = response.json()
    assert body["error_code"] == "E460_LLM_ERROR"
    assert body["summary"] is None  # 부분 정보로 응답을 만들지 않는다

    log = _read_log()
    assert "결과: 실패" in log
    assert "오류코드: E460_LLM_ERROR" in log


# ======================================================================================
# 소스 미발견 → E420
# ======================================================================================
def test_소스를_찾지_못하면_E420이_된다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    _install_script(monkeypatch, [_text_message("SOURCE_NOT_FOUND")])

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 404
    body = response.json()
    assert body["error_code"] == "E420_SOURCE_NOT_FOUND"
    assert body["error_message"].startswith("관련 소스를 찾지 못했습니다")
    assert "요청 종료" in _read_log()


# ======================================================================================
# 도구 실패 → 요청 실패 (전부 아니면 실패)
# ======================================================================================
def test_도구가_실패하면_요청도_실패한다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    from app.errors import GithubError

    async def fail_find(repo: str, class_name: str) -> list[TreeEntry]:
        raise GithubError("GHES 인증에 실패했습니다. GITHUB_TOKEN 확인 필요", detail="HTTP 401")

    monkeypatch.setattr("app.clients.github_client.github_client.find_by_class_name", fail_find)
    _install_script(
        monkeypatch,
        [
            _tool_message("find_source_file", {"repo": "dummy-TRACK", "class_name": "SampleChecker"}),
            _text_message('{"summary": "a", "detail": "b"}'),
        ],
    )

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 502
    assert response.json()["error_code"] == "E430_GITHUB_ERROR"

    log = _read_log()
    assert "결과   : 실패 — GHES 인증에 실패했습니다" in log
    assert "오류코드: E430_GITHUB_ERROR" in log
    assert "실패 사유 : GHES 인증에 실패했습니다" in log


# ======================================================================================
# 타임아웃 → E501
# ======================================================================================
def test_타임아웃이_나도_로그가_남고_E501이_된다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, stub_externals: None
) -> None:
    import asyncio

    async def slow_agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        await asyncio.sleep(5)
        return _text_message('{"summary": "a", "detail": "b"}')

    monkeypatch.setattr(InhouseChatModel, "_agenerate", slow_agenerate)
    monkeypatch.setattr(settings, "AGENT_TIMEOUT_SEC", 1)

    response = client.post("/explain", json=_REQUEST_BODY)
    assert response.status_code == 504
    assert response.json()["error_code"] == "E501_TIMEOUT"

    log = _read_log()
    assert "요청 시작" in log
    assert "요청 종료" in log  # 타임아웃으로 끊겨도 종료 줄은 반드시 남는다
    assert "오류코드: E501_TIMEOUT" in log
