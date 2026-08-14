"""엔드포인트 응답 계약과 예외 → 에러 코드 매핑 테스트 (LB-035, LB-036).

Agent 실행은 대체(monkeypatch)하므로 외부 접속 없이 실행된다.
lifespan 을 태우지 않기 위해 라우터만 붙인 최소 앱을 만든다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app.api import routes
from app.errors import (
    AlarmNotFoundError,
    DbError,
    GithubError,
    LlmError,
    MaxIterationError,
    SourceNotFoundError,
    AgentTimeoutError,
)
from app.schemas import AgentAnswer

_VALID_BODY = {
    "fail_code": "TRK-1023",
    "fail_comment": "Lot is on HOLD state. cannot move to next step.",
    "lot_id": "LOT-TEST-0001",
}


@pytest.fixture()
def client() -> Iterator[TestClient]:
    """lifespan 없이 라우터만 등록한 테스트 클라이언트."""
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, routes.validation_exception_handler)
    app.include_router(routes.router)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def _stub_answer(*_args: object, **_kwargs: object):
    """성공 응답을 돌려주는 run_explain 대체 함수."""

    async def _inner() -> AgentAnswer:
        return AgentAnswer(summary="요약입니다.", detail="상세 설명입니다.")

    return _inner()


# ======================================================================================
# 성공 경로
# ======================================================================================
def test_성공하면_요약과_상세가_돌아온다(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "run_explain", _stub_answer)
    response = client.post("/explain", json=_VALID_BODY)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["summary"] == "요약입니다."
    assert body["detail"] == "상세 설명입니다."
    assert body["error_code"] is None
    assert body["error_message"] is None
    assert len(body["request_id"]) == 6


# ======================================================================================
# 예외 → 에러 코드 매핑
# ======================================================================================
@pytest.mark.parametrize(
    ("exception", "expected_code", "expected_status"),
    [
        (AlarmNotFoundError("0건"), "E410_ALARM_NOT_FOUND", 404),
        (SourceNotFoundError("못 찾음"), "E420_SOURCE_NOT_FOUND", 404),
        (GithubError("GHES 오류"), "E430_GITHUB_ERROR", 502),
        (DbError("DB 오류"), "E440_DB_ERROR", 502),
        (LlmError("LLM 오류"), "E460_LLM_ERROR", 502),
        (AgentTimeoutError("시간 초과"), "E501_TIMEOUT", 504),
        (MaxIterationError("반복 초과"), "E502_MAX_ITERATION", 500),
        (ValueError("분류되지 않은 오류"), "E599_UNKNOWN", 500),
    ],
)
def test_예외가_정해진_에러코드로_매핑된다(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    exception: Exception,
    expected_code: str,
    expected_status: int,
) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> AgentAnswer:
        raise exception

    monkeypatch.setattr(routes, "run_explain", _raise)
    response = client.post("/explain", json=_VALID_BODY)
    assert response.status_code == expected_status
    body = response.json()
    assert body["status"] == "fail"
    assert body["error_code"] == expected_code
    assert body["summary"] is None
    assert body["detail"] is None


def test_실패_문구_끝에_요청번호가_붙는다(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> AgentAnswer:
        raise AgentTimeoutError("시간 초과")

    monkeypatch.setattr(routes, "run_explain", _raise)
    body = client.post("/explain", json=_VALID_BODY).json()
    assert body["error_message"].endswith(f"(요청번호: {body['request_id']})")
    assert "분석 시간이 초과되었습니다" in body["error_message"]


def test_내부_정보가_사용자에게_노출되지_않는다(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> AgentAnswer:
        raise RuntimeError("C:/internal/path/secret.py 에서 터짐")

    monkeypatch.setattr(routes, "run_explain", _raise)
    body = client.post("/explain", json=_VALID_BODY).json()
    assert "internal" not in body["error_message"]
    assert "Traceback" not in body["error_message"]
    assert body["error_message"].startswith("알 수 없는 오류가 발생했습니다")


def test_타임아웃도_에러코드로_매핑된다(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _raise(*_args: object, **_kwargs: object) -> AgentAnswer:
        raise asyncio.TimeoutError()

    monkeypatch.setattr(routes, "run_explain", _raise)
    body = client.post("/explain", json=_VALID_BODY).json()
    # runner 밖에서 올라온 순수 TimeoutError 는 분류되지 않은 오류로 처리한다.
    assert body["error_code"] == "E599_UNKNOWN"


# ======================================================================================
# 입력 검증
# ======================================================================================
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"fail_code": "TRK-1"},
        {"fail_comment": "only comment"},
        {"fail_code": "", "fail_comment": "x"},
        {"fail_code": "TRK-1", "fail_comment": "   "},
    ],
)
def test_필수_필드가_없으면_E400이_돌아온다(client: TestClient, body: dict) -> None:
    response = client.post("/explain", json=body)
    assert response.status_code == 400
    payload = response.json()
    assert payload["error_code"] == "E400_INVALID_REQUEST"
    assert payload["error_message"].startswith("요청 정보가 올바르지 않습니다")


def test_선택_필드는_없어도_된다(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "run_explain", _stub_answer)
    response = client.post(
        "/explain",
        json={"fail_code": "TRK-1", "fail_comment": "some comment"},
    )
    assert response.status_code == 200
