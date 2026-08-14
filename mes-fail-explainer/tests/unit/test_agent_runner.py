"""Agent 응답 파싱과 반복 상한 환산 테스트 (LB-032, LB-034)."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.agent import runner
from app.agent.prompts import SOURCE_NOT_FOUND_TOKEN
from app.config import settings


# ======================================================================================
# 코드펜스 제거
# ======================================================================================
@pytest.mark.parametrize(
    "raw",
    [
        '{"summary": "요약", "detail": "상세"}',
        '```\n{"summary": "요약", "detail": "상세"}\n```',
        '```json\n{"summary": "요약", "detail": "상세"}\n```',
        '  ```JSON\n{"summary": "요약", "detail": "상세"}\n```  ',
    ],
)
def test_코드펜스가_있어도_파싱된다(raw: str) -> None:
    answer = runner.parse_answer(raw)
    assert answer is not None
    assert answer.summary == "요약"
    assert answer.detail == "상세"


def test_산문에_섞인_JSON도_찾아낸다() -> None:
    raw = '분석 결과입니다.\n{"summary": "요약", "detail": "상세"}\n감사합니다.'
    answer = runner.parse_answer(raw)
    assert answer is not None
    assert answer.summary == "요약"


# ======================================================================================
# 파싱 실패 케이스
# ======================================================================================
@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "이건 그냥 산문 응답입니다.",
        '{"summary": "요약"}',  # detail 누락
        '{"detail": "상세"}',  # summary 누락
        '{"summary": "", "detail": "상세"}',  # 빈 값
        '{"summary": "요약", "detail": "   "}',  # 공백만
        "[1, 2, 3]",  # 객체가 아님
    ],
)
def test_형식이_어긋나면_None을_돌려준다(raw: str) -> None:
    assert runner.parse_answer(raw) is None


def test_summary와_detail_키_존재를_검증한다() -> None:
    answer = runner.parse_answer('{"summary": "a", "detail": "b", "extra": "무시됨"}')
    assert answer is not None
    assert answer.summary == "a"


# ======================================================================================
# 소스 미발견 표식
# ======================================================================================
def test_소스_미발견_표식을_인식한다() -> None:
    assert runner._is_source_not_found(SOURCE_NOT_FOUND_TOKEN)
    assert runner._is_source_not_found(f"```\n{SOURCE_NOT_FOUND_TOKEN}\n```")
    assert runner._is_source_not_found(f'"{SOURCE_NOT_FOUND_TOKEN}"')


def test_설명문에_섞인_표식은_실패로_보지_않는다() -> None:
    text = f"소스를 찾았습니다. 참고로 {SOURCE_NOT_FOUND_TOKEN} 은 실패 표식입니다."
    assert runner._is_source_not_found(text) is False


# ======================================================================================
# 최종 메시지 추출 / 반복 상한
# ======================================================================================
def test_마지막_AI_응답을_꺼낸다() -> None:
    messages = [
        HumanMessage(content="질문"),
        AIMessage(content="중간 응답"),
        HumanMessage(content="도구 결과"),
        AIMessage(content="최종 응답"),
    ]
    assert runner._final_text(messages) == "최종 응답"


def test_AI_응답이_없으면_빈_문자열이다() -> None:
    assert runner._final_text([HumanMessage(content="질문")]) == ""


def test_반복_상한이_설정값에서_환산된다(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AGENT_MAX_ITERATIONS", 10)
    assert runner.recursion_limit() == 21
    monkeypatch.setattr(settings, "AGENT_MAX_ITERATIONS", 3)
    assert runner.recursion_limit() == 7


def test_등록된_도구가_5종이다() -> None:
    names = [tool.name for tool in runner.AGENT_TOOLS]
    assert names == [
        "lookup_fail_location",
        "find_source_file",
        "read_source",
        "run_select",
        "lookup_table_dictionary",
    ]


def test_모든_도구에_한국어_설명이_있다() -> None:
    for tool in runner.AGENT_TOOLS:
        assert tool.description.strip(), f"{tool.name} 설명 없음"
        # 한글이 한 글자라도 포함되어야 한다.
        assert any("가" <= char <= "힣" for char in tool.description), tool.name
