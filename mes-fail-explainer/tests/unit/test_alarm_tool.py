"""``lookup_fail_location`` SQL 조립 테스트 (LB-025).

서버가 바인드 변수로 직접 조립하는 유일한 SQL 이므로, 조건 구성이 의도대로인지 고정한다.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.config import settings
from app.tools.alarm_tool import (
    LookupFailLocationArgs,
    build_alarm_sql,
    lookup_fail_location,
    parse_occur_time,
)


# ======================================================================================
# Glass ID — FAIL_ALARM 에 해당 컬럼이 없음 (2026-08-14 확인)
# ======================================================================================
def test_Glass_ID는_알람_조회_입력에_아예_없다() -> None:
    # 컬럼이 존재하지 않으므로 Tool 인자로도 받지 않는다.
    assert "glass_id" not in LookupFailLocationArgs.model_fields


def test_Glass_ID_컬럼_환경변수를_두지_않는다() -> None:
    assert "ALARM_COL_GLASS_ID" not in type(settings).model_fields


def test_조립된_SQL에_Glass_관련_컬럼이_없다() -> None:
    conditions = {
        "fail_code": settings.ALARM_COL_FAIL_CODE,
        "lot_id": settings.ALARM_COL_LOT_ID,
        "cst_id": settings.ALARM_COL_CST_ID,
        "eqp_id": settings.ALARM_COL_EQP_ID,
    }
    sql = build_alarm_sql(conditions, use_time_window=True)
    assert "GLASS" not in sql.upper()


def test_Tool_설명에_Glass_ID_컬럼이_없다고_안내한다() -> None:
    # Agent 가 Glass ID 로 좁히려다 헛되이 반복하지 않도록 description 에 명시한다.
    assert "Glass ID 컬럼이 없다" in lookup_fail_location.description


# ======================================================================================
# fail_comment — 조합 결과가 저장되어 완전일치 불가 (2026-08-14 확인)
# ======================================================================================
def test_fail_comment는_조회_입력에_없다() -> None:
    # 조건에 넣으면 항상 0건이 나와 재시도로 반복 상한만 소모한다.
    assert "fail_comment" not in LookupFailLocationArgs.model_fields


def test_조립된_SQL의_WHERE에_comment_컬럼이_없다() -> None:
    conditions = {
        "fail_code": settings.ALARM_COL_FAIL_CODE,
        "lot_id": settings.ALARM_COL_LOT_ID,
    }
    sql = build_alarm_sql(conditions, use_time_window=True)
    assert ":fail_comment" not in sql
    assert "COMMENT" not in sql.upper()


def test_Tool_설명에_comment로_조회할_수_없다고_안내한다() -> None:
    assert "Fail comment 로는 조회할 수 없다" in lookup_fail_location.description


# ======================================================================================
# WHERE 절 구성
# ======================================================================================
def test_값이_있는_조건만_WHERE에_들어간다() -> None:
    sql = build_alarm_sql({"lot_id": "LOT_ID"}, use_time_window=False)
    assert "AND LOT_ID = :lot_id" in sql
    assert ":fail_code" not in sql
    assert "BETWEEN" not in sql


def test_시간범위_조건은_옵션이다() -> None:
    without = build_alarm_sql({}, use_time_window=False)
    with_window = build_alarm_sql({}, use_time_window=True)
    assert "BETWEEN :from_ts AND :to_ts" not in without
    assert "BETWEEN :from_ts AND :to_ts" in with_window


def test_값은_바인드_변수로만_전달된다() -> None:
    # 문자열 연결로 값을 끼워 넣는 경로가 없어야 한다 (SQL 인젝션 차단).
    sql = build_alarm_sql({"lot_id": "LOT_ID", "fail_code": "FAIL_CODE"}, use_time_window=True)
    assert "'" not in sql
    for bind in [":lot_id", ":fail_code", ":from_ts", ":to_ts"]:
        assert bind in sql


def test_FUNCTION_컬럼의_큰따옴표가_보존된다() -> None:
    sql = build_alarm_sql({}, use_time_window=False)
    assert '"FUNCTION"' in sql


def test_최신건_정렬이_들어간다() -> None:
    sql = build_alarm_sql({}, use_time_window=False)
    assert f"ORDER BY {settings.ALARM_COL_OCCUR_TIME} DESC" in sql


# ======================================================================================
# 발생 시각 파싱
# ======================================================================================
@pytest.mark.parametrize(
    "value",
    [
        "2026-08-13T09:21:33",
        "2026-08-13 09:21:33",
        "2026-08-13T09:21",
        "2026-08-13",
        "20260813092133",
    ],
)
def test_여러_시각_포맷을_파싱한다(value: str) -> None:
    assert isinstance(parse_occur_time(value), datetime)


@pytest.mark.parametrize("value", [None, "", "   ", "어제", "13/08/2026"])
def test_파싱_실패시_None을_돌려준다(value: str | None) -> None:
    # None 이면 시간 조건 없이 최신건을 조회한다 (요청 실패로 만들지 않는다).
    assert parse_occur_time(value) is None
