"""``lookup_fail_location`` Tool — FAIL_ALARM 에서 Fail 발생 위치를 조회한다 (SPEC.md §10.1).

.. important::
    이 Tool 의 SQL 만은 **서버가 바인드 변수로 직접 조립**한다. 절대 LLM 에게 맡기지 않는다.
    컬럼명은 전부 환경변수(``ALARM_COL_*``)에서 가져오므로, 실제 스키마 확인 후
    ``.env`` 만 고치면 코드 수정 없이 대응된다 (SPEC §17 T2).

    ``ALARM_COL_FUNCTION`` 기본값은 큰따옴표를 포함한 ``"FUNCTION"`` 이다.
    Oracle 예약어와 충돌하기 때문이며, 코드에서 이 따옴표를 임의로 벗기지 않는다.

.. note::
    **FAIL_ALARM 에는 Glass ID 컬럼이 없다** (스키마 확인 완료).
    따라서 요청의 ``glass_id`` 는 이 Tool 의 조회 조건에 사용하지 않으며,
    ``ALARM_COL_GLASS_ID`` 같은 환경변수도 두지 않는다.
    ``glass_id`` 는 프롬프트 렌더링과 ``run_select`` 의 바인드 값으로만 쓰인다.

.. note::
    **fail_comment 는 조회 조건으로 쓰지 않는다** (스키마 확인 완료).
    이 컬럼에는 변수 값이 포함된 **조합 결과**가 저장되어 완전일치가 불가능하다.
    조건에 넣으면 항상 0건이 나와 Agent 가 재시도로 반복 상한만 소모한다.
    ``ALARM_COL_FAIL_COMMENT`` 환경변수는 남겨 둔다 — 진단 스크립트가
    테이블 접근을 확인할 때 사용하고, 향후 부분일치(LIKE) 정책이 필요해질 때를 대비한다.
    Fail comment 자체는 ``find_source_file`` 의 keyword 검색에서 활용된다.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.clients.oracle_client import execute_select
from app.config import settings
from app.errors import AlarmNotFoundError
from app.schemas import AlarmLocation
from app.utils.trace_logger import get_current_trace

#: SELECT 절의 컬럼 순서. 결과는 이 순서대로 위치 기반으로 읽는다.
#: (컬럼명에 큰따옴표가 붙어 있어 이름 기반 접근이 불안정하기 때문)
_SELECT_ORDER: tuple[str, ...] = ("owner", "class", "function", "occur_time")

#: occur_time 파싱에 시도할 포맷들
_TIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y%m%d%H%M%S",
)


class LookupFailLocationArgs(BaseModel):
    """``lookup_fail_location`` 입력 스키마."""

    fail_code: str | None = Field(default=None, description="Fail 코드")
    lot_id: str | None = Field(default=None, description="Lot ID")
    cst_id: str | None = Field(default=None, description="CST ID")
    eqp_id: str | None = Field(default=None, description="설비 ID")
    occur_time: str | None = Field(
        default=None,
        description="발생 시각(ISO8601). 지정하면 ±설정 시간 범위로 후보를 좁힌다",
    )


def parse_occur_time(value: str | None) -> datetime | None:
    """입력 문자열을 :class:`~datetime.datetime` 으로 파싱한다.

    화면에서 넘어오는 형식이 통일되어 있지 않을 수 있으므로 여러 포맷을 순서대로 시도한다.
    모두 실패하면 ``None`` 을 돌려주고, 호출부는 시간 조건 없이 최신건을 조회한다.

    :param value: ISO8601 등 시각 문자열
    :return: 파싱된 datetime 또는 ``None``
    """
    if not value:
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def build_alarm_sql(conditions: dict[str, str], use_time_window: bool) -> str:
    """FAIL_ALARM 조회 SQL 을 조립한다.

    값이 있는 조건만 WHERE 에 포함하며, 값 자체는 **바인드 변수**로만 전달한다.
    (문자열 연결로 값을 끼워 넣지 않는다)

    :param conditions: 사용할 바인드 이름 → 컬럼명 매핑
    :param use_time_window: 발생 시각 범위 조건을 넣을지 여부
    :return: 실행할 SELECT 문
    """
    where_lines = ["     WHERE 1 = 1"]
    for bind_name, column in conditions.items():
        where_lines.append(f"       AND {column} = :{bind_name}")
    if use_time_window:
        where_lines.append(
            f"       AND {settings.ALARM_COL_OCCUR_TIME} BETWEEN :from_ts AND :to_ts"
        )

    return "\n".join(
        [
            "    SELECT " + ", ".join(
                [
                    settings.ALARM_COL_OWNER,
                    settings.ALARM_COL_CLASS,
                    settings.ALARM_COL_FUNCTION,  # 큰따옴표 포함 값을 그대로 사용한다
                    settings.ALARM_COL_OCCUR_TIME,
                ]
            ),
            f"      FROM {settings.ALARM_TABLE}",
            *where_lines,
            f"     ORDER BY {settings.ALARM_COL_OCCUR_TIME} DESC",
        ]
    )


async def lookup_fail_location_impl(args: LookupFailLocationArgs) -> AlarmLocation:
    """FAIL_ALARM 을 조회해 소스 위치 정보를 돌려준다.

    :param args: 조회 조건
    :return: :class:`~app.schemas.AlarmLocation`
    :raises AlarmNotFoundError: 조회 결과가 0건인 경우 (``E410_ALARM_NOT_FOUND``)
    """
    conditions: dict[str, str] = {}
    binds: dict[str, Any] = {}

    # 값이 있는 것만 조건에 넣는다.
    # fail_comment 는 의도적으로 제외한다 — 변수 값이 포함된 조합 결과가 저장되어
    # 완전일치가 불가능하다(모듈 docstring 참조).
    candidates: list[tuple[str, str | None, str]] = [
        ("fail_code", args.fail_code, settings.ALARM_COL_FAIL_CODE),
        ("lot_id", args.lot_id, settings.ALARM_COL_LOT_ID),
        ("cst_id", args.cst_id, settings.ALARM_COL_CST_ID),
        ("eqp_id", args.eqp_id, settings.ALARM_COL_EQP_ID),
    ]
    for bind_name, value, column in candidates:
        if value and str(value).strip() and column:
            conditions[bind_name] = column
            binds[bind_name] = str(value).strip()

    occurred = parse_occur_time(args.occur_time)
    use_window = occurred is not None and bool(settings.ALARM_COL_OCCUR_TIME)
    if use_window:
        window = timedelta(minutes=settings.ALARM_LOOKUP_WINDOW_MIN)
        binds["from_ts"] = occurred - window
        binds["to_ts"] = occurred + window

    sql = build_alarm_sql(conditions, use_window)
    result = await execute_select(sql, binds)

    if result.row_count == 0:
        raise AlarmNotFoundError(
            "FAIL_ALARM 조회 결과가 0건입니다",
            detail=f"조건={list(conditions.keys())}, 시간범위={'적용' if use_window else '미적용'}",
        )

    row = result.rows[0]
    values = dict(zip(_SELECT_ORDER, row))
    owner = (values.get("owner") or "").strip()

    return AlarmLocation(
        owner=owner or None,
        repo=settings.build_repo_name(owner) if owner else None,
        class_name=(values.get("class") or "").strip() or None,
        function_name=(values.get("function") or "").strip() or None,
        occur_time=(values.get("occur_time") or "").strip() or None,
        matched_row_count=result.row_count,
    )


@tool("lookup_fail_location", args_schema=LookupFailLocationArgs)
async def lookup_fail_location(
    fail_code: str | None = None,
    lot_id: str | None = None,
    cst_id: str | None = None,
    eqp_id: str | None = None,
    occur_time: str | None = None,
) -> str:
    """Fail 이 발생한 소스 위치(저장소/클래스/함수)를 알람 이력 테이블에서 조회한다.

    분석의 **첫 단계**로 사용한다. 여기서 얻은 repo/class/function 으로
    find_source_file 과 read_source 를 이어서 호출하면 된다.

    인자는 모두 선택이며, **값이 있는 것만 조회 조건에 포함**된다.
    occur_time 을 주면 그 시각 앞뒤 일정 범위로 후보를 좁히고, 주지 않으면 최신 1건을 가져온다.

    이 테이블로 좁힐 수 **없는** 두 가지가 있다.

    - **Glass ID 컬럼이 없다.** Lot ID·설비 ID·CST ID 로 좁히고,
      Glass ID 는 run_select 의 바인드 값으로만 쓴다.
    - **Fail comment 로는 조회할 수 없다.** 저장된 comment 는 변수 값이 포함된
      조합 결과라 완전일치가 불가능하기 때문이며, 그래서 인자로도 받지 않는다.
      Fail comment 는 대신 find_source_file 의 keyword 검색에 사용한다.

    반환값에는 owner(모듈), repo(저장소명), class_name, function_name,
    occur_time, matched_row_count(조건에 맞은 행 수)가 담긴다.
    class_name 이나 function_name 이 비어 있으면 fail_comment 의 고정 문자열로
    find_source_file 을 호출해 위치를 찾아야 한다.
    """
    trace = get_current_trace()
    seq = trace.next_tool_seq()
    started = time.perf_counter()
    args = LookupFailLocationArgs(
        fail_code=fail_code,
        lot_id=lot_id,
        cst_id=cst_id,
        eqp_id=eqp_id,
        occur_time=occur_time,
    )

    try:
        location = await lookup_fail_location_impl(args)
    except Exception as exc:
        trace.log_tool_call(
            seq=seq,
            tool_name="lookup_fail_location",
            korean_desc="Fail 발생 위치 조회",
            args=args.model_dump(exclude_none=True),
            result=f"실패 — {getattr(exc, 'log_line', str(exc))}",
            elapsed_sec=time.perf_counter() - started,
        )
        raise

    summary = (
        f"owner={location.owner} / repo={location.repo} / "
        f"class={location.class_name} / function={location.function_name} "
        f"(매칭 {location.matched_row_count}건)"
    )
    trace.log_tool_call(
        seq=seq,
        tool_name="lookup_fail_location",
        korean_desc="Fail 발생 위치 조회",
        args=args.model_dump(exclude_none=True),
        result=summary,
        elapsed_sec=time.perf_counter() - started,
    )

    return (
        f"owner: {location.owner or '(없음)'}\n"
        f"repo: {location.repo or '(없음)'}\n"
        f"class_name: {location.class_name or '(없음)'}\n"
        f"function_name: {location.function_name or '(없음)'}\n"
        f"occur_time: {location.occur_time or '(없음)'}\n"
        f"matched_row_count: {location.matched_row_count}"
    )


__all__ = [
    "LookupFailLocationArgs",
    "lookup_fail_location",
    "lookup_fail_location_impl",
    "build_alarm_sql",
    "parse_occur_time",
]
