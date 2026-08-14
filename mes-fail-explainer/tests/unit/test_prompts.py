"""프롬프트 렌더링 단위 테스트 (LB-030, LB-031).

프롬프트에 필수 지침이 빠지지 않았는지, 값이 없는 입력 필드가 어떻게 표기되는지 확인한다.
"""

from __future__ import annotations

from app.agent import prompts
from app.schemas import EMPTY_DISPLAY, ExplainRequest


# ======================================================================================
# 시스템 프롬프트
# ======================================================================================
def test_프롬프트에_TODO_플레이스홀더가_없다() -> None:
    assert "TODO" not in prompts.SYSTEM_PROMPT
    assert "TODO" not in prompts.OUTPUT_FORMAT
    assert "TODO" not in prompts.FORMAT_RETRY


def test_필수_지침이_모두_포함되어_있다() -> None:
    prompt = prompts.SYSTEM_PROMPT
    # 근거 없는 추측 금지
    assert "확인하지 않은 사실을 지어내지 않는다" in prompt
    # MES 용어 원형 유지
    assert "번역하지 말고 원형 그대로" in prompt
    # 조치 판단 불가 시 명시
    assert "조치 방법은 코드와 데이터만으로 판단하기 어렵습니다" in prompt
    # 키워드 추출 시 가변값 제외
    assert "가변 부분은 키워드에서 반드시 제외" in prompt
    # run_select 의 purpose 는 한국어로
    assert "purpose 인자에는" in prompt and "한국어로 적는다" in prompt
    # 코드성 값은 사전 우선
    assert "우선 근거로" in prompt
    # JSON 만 출력
    assert "JSON 객체 하나만" in prompt


def test_다섯_단계_분석_절차가_모두_들어있다() -> None:
    prompt = prompts.SYSTEM_PROMPT
    for tool_name in [
        "lookup_fail_location",
        "find_source_file",
        "read_source",
        "run_select",
        "lookup_table_dictionary",
    ]:
        assert tool_name in prompt


def test_소스_미발견_표식이_프롬프트에_명시된다() -> None:
    assert prompts.SOURCE_NOT_FOUND_TOKEN in prompts.SYSTEM_PROMPT


def test_도메인_지식이_프롬프트에_렌더링된다() -> None:
    assert "[도메인 지식]" in prompts.SYSTEM_PROMPT
    for rule in prompts.DOMAIN_RULES:
        assert rule in prompts.SYSTEM_PROMPT


def test_도메인_지식은_한줄씩_추가할_수_있는_리스트다() -> None:
    assert isinstance(prompts.DOMAIN_RULES, list)
    assert all(isinstance(rule, str) for rule in prompts.DOMAIN_RULES)


def test_도메인_지식을_추가하면_프롬프트에_반영된다() -> None:
    original = list(prompts.DOMAIN_RULES)
    try:
        prompts.DOMAIN_RULES.append("STATE 컬럼의 'H'는 Hold를 의미한다")
        rebuilt = prompts.build_system_prompt()
        assert "STATE 컬럼의 'H'는 Hold를 의미한다" in rebuilt
    finally:
        prompts.DOMAIN_RULES[:] = original


def test_Glass_ID_컬럼이_없다는_사실이_도메인_지식에_있다() -> None:
    # FAIL_ALARM 에 Glass ID 컬럼이 없음이 확인되었다(2026-08-14).
    # Agent 가 Glass ID 로 알람 조회를 시도해 헛되이 반복하지 않도록 프롬프트에 명시한다.
    assert "Glass ID 컬럼이 없다" in prompts.SYSTEM_PROMPT


def test_도메인_지식이_비어도_렌더링이_깨지지_않는다() -> None:
    original = list(prompts.DOMAIN_RULES)
    try:
        prompts.DOMAIN_RULES.clear()
        assert "등록된 도메인 지식이 없습니다" in prompts.render_domain_rules()
    finally:
        prompts.DOMAIN_RULES[:] = original


# ======================================================================================
# 사용자 메시지 렌더링
# ======================================================================================
def test_모든_값이_있으면_그대로_표기된다() -> None:
    request = ExplainRequest(
        fail_code="TRK-1023",
        fail_comment="Lot is on HOLD state.",
        occur_time="2026-08-13T09:21:33",
        lot_id="LOT2026081300123",
        eqp_id="EQP-CVD-01",
        cst_id="CST-00871",
        glass_id="GLS-0099213",
    )
    message = prompts.build_user_message(request)
    for value in [
        "TRK-1023",
        "Lot is on HOLD state.",
        "2026-08-13T09:21:33",
        "LOT2026081300123",
        "EQP-CVD-01",
        "CST-00871",
        "GLS-0099213",
    ]:
        assert value in message


def test_값이_없는_필드는_없음으로_표기된다() -> None:
    request = ExplainRequest(fail_code="TRK-1023", fail_comment="some comment")
    message = prompts.build_user_message(request)
    assert message.count(EMPTY_DISPLAY) >= 5  # occur_time, lot, eqp, cst, glass + 바인드 목록


def test_빈_문자열도_없음으로_정규화된다() -> None:
    request = ExplainRequest(
        fail_code="TRK-1023", fail_comment="some comment", lot_id="", eqp_id="   "
    )
    assert request.lot_id is None
    assert request.eqp_id is None
    assert prompts.build_user_message(request).count(EMPTY_DISPLAY) >= 5


def test_사용할_수_있는_바인드_값만_안내된다() -> None:
    request = ExplainRequest(
        fail_code="TRK-1023", fail_comment="c", lot_id="LOT-1", glass_id="GLS-1"
    )
    message = prompts.build_user_message(request)
    assert "lot_id=LOT-1" in message
    assert "glass_id=GLS-1" in message
    assert "eqp_id=" not in message
    assert "지어내지 마십시오" in message


def test_포맷_교정_재요청문이_JSON만_요구한다() -> None:
    assert "JSON 객체 하나만" in prompts.FORMAT_RETRY
    assert "도구를 추가로 호출하지 말고" in prompts.FORMAT_RETRY
