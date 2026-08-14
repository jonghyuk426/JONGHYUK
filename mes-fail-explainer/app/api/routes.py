"""설명 생성 엔드포인트와 예외 → 에러 코드 매핑 (SPEC.md §9).

엔드포인트는 **하나뿐**이다. 헬스체크 등 부가 엔드포인트는 제공하지 않는다 (요구사항).

예외 처리 원칙
    - 모든 예외를 **한 곳에서** 10개 에러 코드로 매핑한다.
    - 사용자에게 스택 트레이스나 내부 경로를 노출하지 않는다.
      SPEC §9.5 에 정해진 한국어 문구만 내려보낸다.
    - ``except Exception: pass`` 는 절대 쓰지 않는다. 로깅 후 에러 코드로 변환한다.
    - 부분 정보로 응답을 만들어 내지 않는다. Tool 실패는 곧 요청 실패다 (CLAUDE.md R4).
    - 성공/실패/타임아웃 어느 경로로 끝나도 "요청 종료" 가 로그에 남는다 (R9).
"""

from __future__ import annotations

import time
import traceback

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.agent.runner import run_explain
from app.config import settings
from app.errors import AppError, ErrorCode, UnknownError, format_user_message
from app.schemas import ExplainRequest, ExplainResponse
from app.utils.trace_logger import (
    TraceLogger,
    mask_text,
    new_request_id,
    reset_current_trace,
    set_current_trace,
)

router = APIRouter()


def map_exception(exc: BaseException) -> AppError:
    """발생한 예외를 :class:`~app.errors.AppError` 로 매핑한다.

    이미 분류된 도메인 예외는 그대로 쓰고, 그 밖의 예외는 ``E599_UNKNOWN`` 으로 감싼다.
    감싸는 과정에서 스택 트레이스를 내부 상세로 보존하되, **마스킹을 거친다**.
    (Oracle DSN 등 계정 정보가 트레이스에 섞여 있을 수 있다)

    :param exc: 발생한 예외
    :return: 에러 코드가 결정된 :class:`AppError`
    """
    if isinstance(exc, AppError):
        return exc
    detail = mask_text("".join(traceback.format_exception_only(type(exc), exc)).strip())
    return UnknownError("처리 중 예상하지 못한 오류가 발생했습니다", detail=detail)


@router.post(
    settings.explain_endpoint_path,
    response_model=ExplainResponse,
    summary="Tracking Fail 자연어 설명 생성",
)
async def explain(request: ExplainRequest) -> JSONResponse:
    """Fail 정보를 받아 한국어 설명을 생성해 돌려준다 (SPEC §9.1~§9.4).

    :param request: 설명 생성 요청
    :return: 성공 시 ``summary``/``detail``, 실패 시 ``error_code``/``error_message``
    """
    request_id = new_request_id()
    trace = TraceLogger(request_id=request_id)
    token = set_current_trace(trace)
    started = time.perf_counter()

    trace.log_request_start(request)

    try:
        answer = await run_explain(request, trace)
    except BaseException as exc:  # noqa: BLE001 — 여기서 전부 잡아 에러 코드로 변환한다
        app_error = map_exception(exc)
        trace.log_request_end(
            success=False,
            elapsed_sec=time.perf_counter() - started,
            error_code=app_error.code,
            reason=app_error.log_line,
        )
        response = ExplainResponse.failure(
            request_id=request_id,
            error_code=app_error.code,
            error_message=format_user_message(app_error.code, request_id),
        )
        return JSONResponse(
            status_code=app_error.code.http_status,
            content=response.model_dump(mode="json"),
        )
    else:
        trace.log_request_end(success=True, elapsed_sec=time.perf_counter() - started)
        response = ExplainResponse.success(
            request_id=request_id,
            summary=answer.summary,
            detail=answer.detail,
        )
        return JSONResponse(status_code=200, content=response.model_dump(mode="json"))
    finally:
        reset_current_trace(token)
        trace.flush()


async def validation_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """요청 본문 검증 실패를 ``E400_INVALID_REQUEST`` 로 변환한다 (SPEC §9.5).

    FastAPI 기본 422 응답은 내부 필드 구조를 그대로 노출하므로 사용하지 않는다.

    :param request: 들어온 HTTP 요청
    :param exc: FastAPI 가 발생시킨 검증 예외
    :return: 정해진 한국어 문구가 담긴 실패 응답
    """
    request_id = new_request_id()
    trace = TraceLogger(request_id=request_id)
    trace.log_note("요청 검증 실패", f"입력 형식 오류 — {mask_text(str(exc))[:500]}")
    trace.log_request_end(
        success=False,
        elapsed_sec=0.0,
        error_code=ErrorCode.E400_INVALID_REQUEST,
        reason="필수 필드 누락 또는 형식 오류",
    )
    response = ExplainResponse.failure(
        request_id=request_id,
        error_code=ErrorCode.E400_INVALID_REQUEST,
        error_message=format_user_message(ErrorCode.E400_INVALID_REQUEST, request_id),
    )
    return JSONResponse(
        status_code=ErrorCode.E400_INVALID_REQUEST.http_status,
        content=response.model_dump(mode="json"),
    )


__all__ = ["router", "map_exception", "validation_exception_handler"]
