"""Java 추출기 단위 테스트 (LB-015).

메서드 추출 / 클래스 추출 / 절단 발생 / 절단 마커 삽입 네 가지를 모두 검증한다.
테스트용 Java 샘플은 ``fixtures/SampleChecker.java`` 에 두었고, 사내 실제 소스는 넣지 않는다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.utils.java_extract import (
    OMISSION_MARKER,
    build_code_only,
    extract_code,
    find_class_span,
    find_method_span,
    search_keyword,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "SampleChecker.java"


@pytest.fixture(scope="module")
def sample_source() -> str:
    """샘플 Java 소스를 utf-8 로 읽어 돌려준다."""
    return _FIXTURE.read_text(encoding="utf-8")


# ======================================================================================
# 메서드 추출
# ======================================================================================
def test_메서드_본문을_추출한다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="checkMovable")
    assert result.strategy == "method"
    assert "public boolean checkMovable(String lotId)" in result.code
    assert "throw new IllegalStateException" in result.code
    assert result.truncated is False


def test_메서드_추출시_상단_Javadoc_이_함께_포함된다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="checkMovable")
    assert "@param lotId 검사 대상 Lot ID" in result.code


def test_메서드_추출시_주석이_제거되지_않는다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="checkMovable")
    assert "// 이 주석은 LLM 추론에 중요한 근거가 된다." in result.code


def test_메서드_추출은_다음_메서드를_침범하지_않는다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="checkMovable")
    assert "private String queryState" not in result.code


def test_행번호가_1부터_시작하는_실제_위치와_일치한다(sample_source: str) -> None:
    span = find_method_span(sample_source, "checkMovable")
    assert span is not None
    start_line, end_line = span
    lines = sample_source.splitlines()
    assert "checkMovable" in "\n".join(lines[start_line - 1 : end_line])
    assert lines[end_line - 1].strip() == "}"


def test_메서드_호출부는_선언으로_오인되지_않는다(sample_source: str) -> None:
    # collect() 안의 this.checkMovable("L1") 은 선언이 아니다.
    span = find_method_span(sample_source, "checkMovable")
    assert span is not None
    start_line, _ = span
    collect_line = next(
        index for index, line in enumerate(sample_source.splitlines(), 1) if "public List<String> collect" in line
    )
    assert start_line < collect_line


def test_본문_없는_추상메서드는_추출되지_않는다(sample_source: str) -> None:
    assert find_method_span(sample_source, "noBodyHere") is None


def test_없는_메서드명이면_클래스_추출로_폴백한다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="doesNotExist")
    assert result.strategy == "class"


# ======================================================================================
# 클래스 추출
# ======================================================================================
def test_클래스_전체를_추출한다(sample_source: str) -> None:
    result = extract_code(sample_source)
    assert result.strategy == "class"
    assert "public class SampleChecker" in result.code
    assert "private String queryState" in result.code


def test_클래스명을_지정해_추출할_수_있다(sample_source: str) -> None:
    span = find_class_span(sample_source, "SampleChecker")
    assert span is not None
    start_line, end_line = span
    assert start_line >= 1 and end_line > start_line


def test_클래스_선언이_없으면_파일_전체를_돌려준다() -> None:
    source = "// 선언이 하나도 없는 파일\nint x = 1;\n"
    result = extract_code(source)
    assert result.strategy == "file"
    assert result.start_line == 1
    assert result.end_line == 2


def test_문자열_리터럴_안의_중괄호에_속지_않는다(sample_source: str) -> None:
    # TRICKY 상수의 "{ return; }" 때문에 짝 맞추기가 깨지면 클래스 끝을 잘못 잡는다.
    span = find_class_span(sample_source, "SampleChecker")
    assert span is not None
    _, end_line = span
    assert end_line == len(sample_source.splitlines())


def test_코드마스크는_길이를_보존한다(sample_source: str) -> None:
    masked = build_code_only(sample_source)
    assert len(masked) == len(sample_source)
    assert "IllegalStateException" in masked  # 코드는 남고
    assert "LLM 추론에 중요한" not in masked  # 주석은 지워진다


# ======================================================================================
# 절단 처리
# ======================================================================================
def _long_source(line_count: int = 600) -> str:
    """긴 메서드를 가진 소스를 생성한다."""
    body = "\n".join(f"        int value{index} = {index}; // 라인 {index}" for index in range(line_count))
    return "public class Big {\n    public void bigMethod() {\n" + body + "\n    }\n}\n"


def test_길이_초과시_절단된다() -> None:
    source = _long_source()
    result = extract_code(source, function_name="bigMethod", max_chars=500)
    assert result.truncated is True
    assert len(result.code) <= 500 + len(OMISSION_MARKER) + 2


def test_절단시_중략_마커가_삽입된다() -> None:
    source = _long_source()
    result = extract_code(
        source,
        function_name="bigMethod",
        center_line=300,
        max_chars=2000,
        lines_before=5,
        lines_after=3,
    )
    assert result.truncated is True
    assert OMISSION_MARKER in result.code


def test_절단_기준행_앞뒤_라인수가_설정대로_적용된다() -> None:
    source = _long_source()
    result = extract_code(
        source,
        function_name="bigMethod",
        center_line=300,
        max_chars=100,
        lines_before=10,
        lines_after=5,
    )
    assert result.truncated is True
    assert result.start_line == 290
    assert result.end_line == 305


def test_절단되지_않으면_마커가_없다(sample_source: str) -> None:
    result = extract_code(sample_source, function_name="checkMovable", max_chars=100000)
    assert result.truncated is False
    assert OMISSION_MARKER not in result.code


def test_기준행이_범위_밖이면_시작행_기준으로_절단한다() -> None:
    source = _long_source()
    result = extract_code(
        source,
        function_name="bigMethod",
        center_line=99999,
        max_chars=200,
        lines_before=3,
        lines_after=3,
    )
    assert result.truncated is True
    assert result.start_line == 2


# ======================================================================================
# 키워드 검색
# ======================================================================================
def test_키워드가_포함된_줄을_전부_찾는다(sample_source: str) -> None:
    matches = search_keyword(sample_source, "Lot is on HOLD state")
    assert len(matches) == 2  # 주석 1줄 + throw 문 1줄
    assert all(isinstance(line_no, int) and line_no > 0 for line_no, _ in matches)


def test_키워드_검색은_대소문자를_구분하지_않는다(sample_source: str) -> None:
    assert search_keyword(sample_source, "lot is on hold state")


def test_빈_키워드는_빈_결과를_돌려준다(sample_source: str) -> None:
    assert search_keyword(sample_source, "") == []
