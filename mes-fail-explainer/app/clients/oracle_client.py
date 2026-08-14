"""Oracle 커넥션 풀과 안전한 SELECT 실행 (SPEC.md §16.2).

지켜야 할 것 (CLAUDE.md §4.2)
    - ``python-oracledb`` 는 **동기 라이브러리**다. FastAPI 이벤트 루프를 블로킹하므로
      모든 DB 호출을 ``asyncio.to_thread`` 로 감싼다. **예외 없음.**
    - 커넥션 풀은 ``main.py`` 의 lifespan 에서 생성/해제한다. 요청마다 새로 연결하지 않는다.
    - 결과는 문자열로 정규화한다. ``DATE``/``TIMESTAMP``/``CLOB``/``Decimal`` 을 그대로 두면
      직렬화 오류가 난다.
    - 행 수와 셀 길이를 제한하고, 잘렸으면 ``truncated`` 를 함께 돌려준다.
    - 연결 실패 예외를 그대로 로그에 던지지 않는다. DSN 에 계정 정보가 포함될 수 있다.

``oracledb`` 는 **지연 import** 한다. 미설치 환경(예: 아직 wheel 이 없는 Python 버전)에서도
단위 테스트와 모듈 import 가 깨지지 않게 하기 위함이다.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import logging
import threading
from typing import Any, Sequence

from app.config import settings
from app.errors import DbError
from app.schemas import QueryResult
from app.utils.trace_logger import log_system, mask_dsn, mask_text

#: thin mode 를 강제한다. Oracle Instant Client 설치가 필요 없다.
THIN_MODE: bool = True

_pool: Any = None
_pool_lock = threading.Lock()


def _import_oracledb() -> Any:
    """``oracledb`` 모듈을 지연 import 한다.

    :raises DbError: 패키지가 설치되어 있지 않은 경우 (한국어 안내 포함)
    """
    try:
        import oracledb  # noqa: PLC0415 — 의도적인 지연 import
    except ImportError as exc:
        raise DbError(
            "python-oracledb 패키지가 설치되어 있지 않습니다",
            detail="pip install -r requirements.txt 로 설치하십시오 (Python 3.11~3.13 지원)",
        ) from exc
    return oracledb


# ======================================================================================
# 커넥션 풀 수명 주기
# ======================================================================================
def _create_pool_sync() -> Any:
    """커넥션 풀을 동기적으로 생성한다. (스레드풀에서 호출된다)"""
    oracledb = _import_oracledb()
    try:
        return oracledb.create_pool(
            user=settings.ORACLE_USER,
            password=settings.ORACLE_PASSWORD,
            dsn=settings.ORACLE_DSN,
            min=settings.ORACLE_POOL_MIN,
            max=settings.ORACLE_POOL_MAX,
            increment=1,
            # thin mode: Instant Client 불필요
            getmode=oracledb.POOL_GETMODE_WAIT,
        )
    except Exception as exc:  # oracledb 예외 계층이 넓어 광범위하게 잡되, 삼키지 않는다
        raise DbError(
            "Oracle 커넥션 풀 생성에 실패했습니다. ORACLE_USER / ORACLE_PASSWORD / ORACLE_DSN 확인 필요",
            # DSN 에 계정 정보가 섞여 있을 수 있으므로 반드시 마스킹한다.
            detail=f"dsn={mask_dsn(settings.ORACLE_DSN)}, 원인={mask_text(str(exc))}",
        ) from exc


async def init_pool() -> None:
    """커넥션 풀을 생성한다. 애플리케이션 기동 시 1회 호출한다.

    이미 생성되어 있으면 아무 일도 하지 않는다.
    """
    global _pool
    if _pool is not None:
        return
    pool = await asyncio.to_thread(_create_pool_sync)
    with _pool_lock:
        if _pool is None:
            _pool = pool
        else:  # 경쟁 상황에서 중복 생성된 풀은 즉시 닫는다.
            await asyncio.to_thread(pool.close)
    log_system(
        f"Oracle 커넥션 풀 생성 완료 (dsn={mask_dsn(settings.ORACLE_DSN)}, "
        f"min={settings.ORACLE_POOL_MIN}, max={settings.ORACLE_POOL_MAX})"
    )


async def close_pool() -> None:
    """커넥션 풀을 해제한다. 애플리케이션 종료 시 호출한다."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is None:
        return
    try:
        await asyncio.to_thread(pool.close, force=True)
        log_system("Oracle 커넥션 풀 해제 완료")
    except Exception as exc:
        log_system(f"Oracle 커넥션 풀 해제 실패: {mask_text(str(exc))}", level=logging.WARNING)


def _acquire_pool() -> Any:
    """생성된 풀을 돌려준다.

    :raises DbError: 풀이 아직 생성되지 않은 경우
    """
    if _pool is None:
        raise DbError(
            "Oracle 커넥션 풀이 초기화되지 않았습니다",
            detail="애플리케이션 lifespan 에서 init_pool() 이 호출되었는지 확인하십시오",
        )
    return _pool


# ======================================================================================
# 결과 정규화
# ======================================================================================
def normalize_cell(value: Any, max_chars: int | None = None) -> tuple[str, bool]:
    """셀 값 하나를 문자열로 정규화하고 길이를 제한한다.

    ``DATE``/``TIMESTAMP`` 는 ISO 유사 포맷으로, ``CLOB`` 은 문자열로,
    ``Decimal`` 은 지수 표기 없이 변환한다. ``None`` 은 ``(NULL)`` 로 표기해
    "값이 없음"과 "빈 문자열"을 Agent 가 구분할 수 있게 한다.

    :param value: 원본 셀 값
    :param max_chars: 길이 상한. 생략하면 ``settings.ORACLE_MAX_CELL_CHARS``
    :return: ``(정규화된 문자열, 절단 여부)``
    """
    cap = settings.ORACLE_MAX_CELL_CHARS if max_chars is None else max_chars

    if value is None:
        return "(NULL)", False

    if isinstance(value, (dt.datetime, dt.date)):
        text = value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat()
    elif isinstance(value, decimal.Decimal):
        text = format(value.normalize(), "f")
    elif isinstance(value, (bytes, bytearray)):
        text = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text = value
    elif hasattr(value, "read"):  # LOB 객체
        try:
            text = str(value.read())
        except Exception:  # LOB 읽기 실패를 조용히 넘기지 않고 표시한다
            text = "(LOB 읽기 실패)"
    else:
        text = str(value)

    if cap > 0 and len(text) > cap:
        return f"{text[:cap]}…(절단)", True
    return text, False


def _normalize_rows(
    columns: Sequence[str],
    raw_rows: Sequence[Sequence[Any]],
) -> tuple[list[list[str]], bool]:
    """행 전체를 문자열로 정규화한다.

    :return: ``(정규화된 행 목록, 셀 절단 발생 여부)``
    """
    normalized: list[list[str]] = []
    truncated = False
    for raw in raw_rows:
        row: list[str] = []
        for cell in raw[: len(columns)]:
            text, cell_truncated = normalize_cell(cell)
            truncated = truncated or cell_truncated
            row.append(text)
        normalized.append(row)
    return normalized, truncated


# ======================================================================================
# 실행
# ======================================================================================
def _execute_sync(sql: str, binds: dict[str, Any] | None) -> tuple[list[str], list[list[Any]]]:
    """SELECT 를 동기적으로 실행한다. (반드시 스레드풀에서 호출된다)

    :param sql: 실행할 SQL (이미 ``sql_guard`` 를 통과했거나 서버가 조립한 문장)
    :param binds: 바인드 변수 딕셔너리
    :return: ``(컬럼명 목록, 원본 행 목록)``
    """
    pool = _acquire_pool()
    connection = pool.acquire()
    try:
        # 단일 쿼리 타임아웃 (밀리초 단위)
        connection.call_timeout = max(0, settings.ORACLE_CALL_TIMEOUT_SEC) * 1000
        cursor = connection.cursor()
        try:
            cursor.arraysize = max(1, settings.ORACLE_MAX_ROWS)
            cursor.execute(sql, binds or {})
            columns = [description[0] for description in (cursor.description or [])]
            rows = cursor.fetchmany(settings.ORACLE_MAX_ROWS + 1)
            return columns, [list(row) for row in rows]
        finally:
            cursor.close()
    finally:
        pool.release(connection)


async def execute_select(sql: str, binds: dict[str, Any] | None = None) -> QueryResult:
    """SELECT 를 실행하고 결과를 정규화해 돌려준다.

    ``python-oracledb`` 는 동기 라이브러리이므로 반드시 스레드풀에서 실행한다.
    행 수 상한을 넘으면 잘라내고 ``truncated=True`` 를 표시해 Agent 가 인지하게 한다.

    :param sql: 실행할 SELECT 문
    :param binds: 바인드 변수 딕셔너리
    :return: :class:`~app.schemas.QueryResult`
    :raises DbError: 실행 실패 시 (예외 메시지는 마스킹된다)
    """
    try:
        columns, raw_rows = await asyncio.to_thread(_execute_sync, sql, binds)
    except DbError:
        raise
    except Exception as exc:
        raise DbError(
            "Oracle 쿼리 실행에 실패했습니다",
            detail=f"dsn={mask_dsn(settings.ORACLE_DSN)}, 원인={mask_text(str(exc))}",
        ) from exc

    row_truncated = len(raw_rows) > settings.ORACLE_MAX_ROWS
    kept = raw_rows[: settings.ORACLE_MAX_ROWS]
    rows, cell_truncated = _normalize_rows(columns, kept)

    return QueryResult(
        columns=list(columns),
        rows=rows,
        row_count=len(rows),
        truncated=row_truncated or cell_truncated,
    )


async def check_connection(probe_sql: str | None = None) -> str:
    """연결 진단 스크립트가 사용하는 확인 루틴.

    :param probe_sql: 확인용 SELECT. 생략하면 ``SELECT 1 FROM DUAL``
    :return: 한국어 확인 결과 문구
    :raises DbError: 연결 또는 실행 실패 시
    """
    sql = probe_sql or "SELECT 1 FROM DUAL"
    result = await execute_select(sql)
    return f"조회 성공 ({result.row_count}건)"


__all__ = [
    "THIN_MODE",
    "init_pool",
    "close_pool",
    "normalize_cell",
    "execute_select",
    "check_connection",
]
