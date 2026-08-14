"""``run_select`` Tool — 소스에서 발견한 SQL 을 실제 실행한다 (SPEC.md §10.4).

.. important::
    - ``sql_guard`` 를 **우회하는 실행 경로를 만들지 않는다** (CLAUDE.md R3).
    - 차단은 **요청 실패가 아니다.** 예외를 던지지 않고 반려 메시지를 돌려주어
      Agent 가 다른 시도를 하도록 유도한다 (SPEC §9.5 E450 예외 조항).
    - 차단된 SQL 은 **원문 그대로 로그에 기록**한다. Agent 오작동과 공격 시도 추적에 필요하다.
"""

from __future__ import annotations

import time

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.clients.oracle_client import execute_select
from app.schemas import QueryResult
from app.utils.sql_guard import validate_select
from app.utils.trace_logger import get_current_trace, render_result_table


class RunSelectArgs(BaseModel):
    """``run_select`` 입력 스키마."""

    sql: str = Field(
        ...,
        description="바인드 변수를 실제 값으로 모두 치환한 완성형 SELECT 문",
    )
    purpose: str = Field(
        ...,
        description="이 조회로 무엇을 확인하려는지 한국어로 한 문장. 로그 가독성을 위해 반드시 채운다",
    )


def format_query_result(result: QueryResult) -> str:
    """조회 결과를 Agent 가 읽기 좋은 표 형태 문자열로 만든다.

    :param result: 실행 결과
    :return: 컬럼/행/행수/절단 여부가 담긴 문자열
    """
    if result.row_count == 0:
        return "조회 결과: 0건 (조건에 맞는 데이터가 없습니다)"

    lines = [f"조회 결과: {result.row_count}건"]
    if result.truncated:
        lines.append("주의: 행 수 또는 셀 길이 상한에 걸려 결과 일부가 잘렸습니다.")
    lines.append(render_result_table(result.columns, result.rows))
    return "\n".join(lines)


@tool("run_select", args_schema=RunSelectArgs)
async def run_select(sql: str, purpose: str) -> str:
    """SELECT 문을 실행해 현재 DB 데이터를 확인한다.

    소스코드 안에 하드코딩된 SQL 을 발견하면, 그 SQL 의 바인드 변수
    (``?``, ``:1``, ``:lotId`` 등)를 입력받은 실제 값(Lot ID·설비 ID·CST ID·Glass ID)으로
    직접 치환해 **완성된 SELECT 문**을 넘긴다.
    채울 값이 입력에 없어 완성할 수 없는 쿼리는 실행하지 말고 건너뛴다.

    조회 범위는 현재값만이면 충분하며 이력 조회는 필요 없다.

    purpose 에는 "무엇을 확인하려는 조회인지"를 **반드시 한국어로** 적는다.
    (예: "해당 Lot 의 현재 상태와 Hold 사유 확인")

    **SELECT 와 WITH 로 시작하는 조회만 실행할 수 있다.**
    INSERT/UPDATE/DELETE 등 데이터를 바꾸는 구문, 세미콜론으로 이어붙인 다중 문장은
    차단되며 사유가 담긴 반려 메시지가 돌아온다. 반려되면 조회용 SELECT 로 고쳐 다시 시도한다.

    결과는 최대 행 수와 셀 길이 상한이 적용되며, 잘린 경우 그 사실이 함께 표시된다.
    조회 결과의 코드성 값(STATE, HOLD_CODE 등)을 해석할 때는
    코드 주석으로 추측하지 말고 lookup_table_dictionary 를 먼저 확인한다.
    """
    trace = get_current_trace()
    seq = trace.next_tool_seq()
    started = time.perf_counter()

    guard = validate_select(sql)
    if not guard.allowed:
        # 차단 케이스: 요청 실패가 아니라 Agent 재시도 유도. SQL 원문을 그대로 로그에 남긴다.
        trace.log_sql_call(
            seq=seq,
            purpose=purpose,
            sql=sql,
            result=guard.reason,
            elapsed_sec=time.perf_counter() - started,
        )
        return (
            f"{guard.reason}\n"
            "조회(SELECT) 목적의 구문으로 고쳐서 다시 호출해 주십시오."
        )

    try:
        result = await execute_select(guard.sql)
    except Exception as exc:
        trace.log_sql_call(
            seq=seq,
            purpose=purpose,
            sql=guard.sql,
            result=f"실패 — {getattr(exc, 'log_line', str(exc))}",
            elapsed_sec=time.perf_counter() - started,
        )
        raise

    trace.log_sql_call(
        seq=seq,
        purpose=purpose,
        sql=guard.sql,
        result=f"{result.row_count}건" + (" (일부 절단)" if result.truncated else ""),
        elapsed_sec=time.perf_counter() - started,
        columns=result.columns,
        rows=result.rows,
    )
    return format_query_result(result)


__all__ = ["RunSelectArgs", "run_select", "format_query_result"]
