"""``lookup_table_dictionary`` Tool — 테이블/컬럼/값의 의미를 조회한다 (SPEC.md §10.5, §6.4).

.. important::
    조회 실패를 **요청 실패로 취급하지 않는다.** 이 정보는 보강용이며,
    사전에 없어도 코드와 데이터만으로 분석은 계속되어야 한다
    (SPEC §4 "전부 아니면 실패" 원칙의 명시적 예외).
"""

from __future__ import annotations

import time

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.clients.table_dict_client import table_dict_client
from app.schemas import TableMeaning
from app.utils.trace_logger import get_current_trace

#: 사전에 정보가 없을 때 Agent 에게 돌려주는 문구
NO_DESCRIPTION: str = "설명 없음"


class LookupTableDictionaryArgs(BaseModel):
    """``lookup_table_dictionary`` 입력 스키마."""

    table_name: str = Field(..., description="의미를 확인할 테이블명. 스키마 접두는 있어도 없어도 된다")
    column_names: list[str] | None = Field(
        default=None,
        description="특정 컬럼만 좁혀서 볼 때 지정한다. 비우면 테이블의 모든 컬럼 설명을 돌려준다",
    )


def format_table_meaning(meaning: TableMeaning) -> str:
    """사전 조회 결과를 Agent 가 읽기 좋은 문자열로 만든다."""
    if not meaning.found:
        return (
            f"table_name: {meaning.table_name}\n"
            f"{NO_DESCRIPTION} — 사전에 이 테이블 정보가 없습니다.\n"
            "이 정보 없이도 분석은 계속 진행하십시오. 다만 코드성 값의 의미를 단정하지는 마십시오."
        )

    lines = [
        f"table_name: {meaning.table_name}",
        f"table_description: {meaning.table_description or NO_DESCRIPTION}",
    ]
    if not meaning.columns:
        lines.append("columns: (등록된 컬럼 설명 없음)")
        return "\n".join(lines)

    lines.append("columns:")
    for column in meaning.columns:
        lines.append(f"  - {column.name}: {column.description or NO_DESCRIPTION}")
        if column.value_meanings:
            for code, sense in column.value_meanings.items():
                lines.append(f"      {code} = {sense}")
    return "\n".join(lines)


@tool("lookup_table_dictionary", args_schema=LookupTableDictionaryArgs)
async def lookup_table_dictionary(table_name: str, column_names: list[str] | None = None) -> str:
    """테이블·컬럼·코드성 값의 의미를 사내 사전에서 조회한다.

    run_select 로 가져온 결과를 해석할 때 사용한다.
    특히 STATE, HOLD_CODE 처럼 **한 글자 코드나 약어로 된 값**을 만나면,
    소스 주석으로 추측하지 말고 이 도구로 값의 정확한 의미를 먼저 확인한다.
    사전에 값별 의미가 등록되어 있으면 그것을 **코드 주석보다 우선하는 근거**로 사용한다.

    column_names 를 주면 그 컬럼들만, 주지 않으면 테이블의 모든 컬럼 설명을 돌려준다.

    사전에 해당 테이블이 없으면 "설명 없음"이 돌아온다.
    이 경우에도 **실패로 취급하지 말고** 코드와 실제 데이터만으로 분석을 계속한다.
    다만 값의 의미를 확인하지 못했다면 단정적으로 해석하지 않는다.
    """
    trace = get_current_trace()
    seq = trace.next_tool_seq()
    started = time.perf_counter()

    meaning = table_dict_client.lookup(table_name, column_names)
    result_text = (
        f"{len(meaning.columns)}개 컬럼 설명 확인" if meaning.found else f"{NO_DESCRIPTION} (사전 미등록)"
    )
    trace.log_tool_call(
        seq=seq,
        tool_name="lookup_table_dictionary",
        korean_desc="테이블 사전 조회",
        args={"table_name": table_name, "column_names": ", ".join(column_names or []) or None},
        result=result_text,
        elapsed_sec=time.perf_counter() - started,
    )
    return format_table_meaning(meaning)


__all__ = ["LookupTableDictionaryArgs", "lookup_table_dictionary", "format_table_meaning", "NO_DESCRIPTION"]
