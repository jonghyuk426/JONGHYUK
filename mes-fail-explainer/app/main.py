"""FastAPI 애플리케이션 조립과 lifespan 초기화 (SPEC.md §7, §16.6).

기동 순서 (lifespan)
    1. 로깅 초기화 — 이후 모든 모듈이 로거를 사용하므로 가장 먼저 한다
    2. 필수 환경변수 검증 — 비어 있으면 한국어 안내와 함께 기동을 중단한다
    3. 테이블 사전 로드 — 실패해도 기동을 막지 않는다 (보강 정보)
    4. Oracle 커넥션 풀 생성

종료 시에는 역순으로 자원을 해제한다.

Windows 배포 주의사항
    - ``gunicorn`` 을 쓰지 않는다. Windows 미지원.
    - ``uvicorn`` 단독 + ``--workers 1`` 로 띄운다. 다중 워커는 로그 rotate 시 잠금 충돌을 일으킨다.
    - ``root_path`` 가 Nginx ``location`` 과 불일치하면 404 가 난다.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router, validation_exception_handler
from app.clients.github_client import github_client
from app.clients.oracle_client import close_pool, init_pool
from app.clients.table_dict_client import table_dict_client
from app.config import ConfigError, settings
from app.utils.trace_logger import init_logging, log_system, shutdown_logging

#: 애플리케이션 표시 이름
APP_TITLE: str = "MES Tracking Fail 자연어 설명 시스템"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """기동/종료 시 자원을 초기화하고 해제한다."""
    init_logging()
    log_system(f"{APP_TITLE} 기동을 시작합니다 (root_path={settings.API_ROOT_PATH})")

    try:
        settings.ensure_required()
    except ConfigError as exc:
        log_system(f"기동 중단 — {exc}", level=logging.ERROR)
        shutdown_logging()
        raise

    for key in settings.missing_recommended():
        log_system(
            f"권장 환경변수 {key} 가 비어 있습니다. 해당 기능 없이 축소 동작합니다",
            level=logging.WARNING,
        )

    # 테이블 사전: 실패해도 기동을 막지 않는다 (SPEC §16.5 D1)
    table_dict_client.load()

    await init_pool()
    log_system(
        f"{APP_TITLE} 기동 완료 — 엔드포인트: "
        f"{settings.API_ROOT_PATH}{settings.explain_endpoint_path}"
    )

    try:
        yield
    finally:
        log_system(f"{APP_TITLE} 종료를 시작합니다")
        await close_pool()
        await github_client.aclose()
        log_system(f"{APP_TITLE} 종료 완료")
        shutdown_logging()


def create_app() -> FastAPI:
    """FastAPI 애플리케이션을 생성한다.

    :return: 라우터와 미들웨어가 등록된 앱
    """
    app = FastAPI(
        title=APP_TITLE,
        # Nginx location 과 반드시 일치시킨다. 불일치하면 404 가 난다 (SPEC §16.6 W5).
        root_path=settings.API_ROOT_PATH,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins_list,
        allow_credentials=False,
        allow_methods=["POST"],
        allow_headers=["*"],
    )

    # FastAPI 기본 422 응답은 내부 필드 구조를 노출하므로 정해진 문구로 대체한다.
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.include_router(router)
    return app


#: uvicorn 이 참조하는 애플리케이션 객체 (``uvicorn app.main:app``)
app = create_app()


__all__ = ["app", "create_app", "lifespan", "APP_TITLE"]
