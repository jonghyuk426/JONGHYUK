"""Java 소스에서 클래스/메서드 본문을 추출하고 길이를 제한한다 (SPEC.md §6.2).

추출 규칙
    1. ``function_name`` 이 있으면 → 해당 **메서드 본문 전체**
    2. 없으면 → **클래스 전체** (클래스 선언을 못 찾으면 파일 전체)
    3. 결과가 ``CODE_MAX_CHARS`` 를 넘으면 → 기준 행 앞
       ``CODE_CONTEXT_LINES_BEFORE`` 줄 / 뒤 ``CODE_CONTEXT_LINES_AFTER`` 줄로 절단
    4. 절단 시 ``... (중략) ...`` 마커를 삽입해 Agent 가 잘렸음을 인지하게 한다

**주석은 절대 제거하지 않는다.** 레거시 코드의 주석이 LLM 추론 품질에 핵심적으로 기여하는
자료이기 때문이다. 오히려 메서드/클래스 바로 위에 붙은 Javadoc·어노테이션은
의도적으로 **함께 포함**한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.config import settings

#: 코드가 잘렸음을 알리는 마커 (SPEC §6.2)
OMISSION_MARKER: str = "... (중략) ..."

#: 클래스/인터페이스/열거형/레코드 선언 키워드
TYPE_KEYWORDS: tuple[str, ...] = ("class", "interface", "enum", "record")

#: 선언 바로 위에 붙어 있으면 함께 포함할 줄 (어노테이션·주석)
_ATTACHED_LINE_PATTERN = re.compile(r"^\s*(@\w|//|/\*|\*)")


@dataclass(frozen=True)
class ExtractResult:
    """소스 추출 결과.

    :param code: 추출된 소스 본문 (주석 포함, 원문 그대로)
    :param start_line: 본문 시작 행 번호 (1부터 시작, 파일 기준)
    :param end_line: 본문 끝 행 번호 (1부터 시작, 파일 기준)
    :param truncated: 길이 초과로 절단되었는지 여부
    :param strategy: 추출 방식. ``method`` / ``class`` / ``file`` 중 하나
    """

    code: str
    start_line: int
    end_line: int
    truncated: bool
    strategy: str


# ======================================================================================
# 코드 마스크 — 주석과 문자열 리터럴 안의 문자는 구문 분석 대상에서 제외한다
# ======================================================================================
def build_code_only(source: str) -> str:
    """주석·문자열 리터럴 내부를 공백으로 치환한 문자열을 돌려준다.

    **오프셋을 보존**하므로 이 문자열에서 찾은 위치를 원본에 그대로 적용할 수 있다.
    중괄호 짝 맞추기와 선언부 탐색이 주석/문자열에 속지 않게 하는 것이 목적이다.

    :param source: 원본 Java 소스
    :return: 원본과 길이가 같고, 주석·리터럴 자리가 공백인 문자열
    """
    out: list[str] = []
    index = 0
    length = len(source)

    while index < length:
        char = source[index]

        # 한 줄 주석
        if char == "/" and index + 1 < length and source[index + 1] == "/":
            while index < length and source[index] != "\n":
                out.append(" ")
                index += 1
            continue

        # 블록 주석 (Javadoc 포함)
        if char == "/" and index + 1 < length and source[index + 1] == "*":
            end = source.find("*/", index + 2)
            end = length if end == -1 else end + 2
            for pos in range(index, end):
                out.append("\n" if source[pos] == "\n" else " ")
            index = end
            continue

        # 문자열 / 문자 리터럴
        if char in ('"', "'"):
            quote = char
            out.append(" ")
            index += 1
            while index < length:
                current = source[index]
                if current == "\\" and index + 1 < length:
                    out.append("  ")
                    index += 2
                    continue
                out.append("\n" if current == "\n" else " ")
                index += 1
                if current == quote:
                    break
            continue

        out.append(char)
        index += 1

    return "".join(out)


def _match_brace(code_only: str, open_index: int) -> int | None:
    """``{`` 위치에서 시작해 짝이 맞는 ``}`` 의 인덱스를 돌려준다.

    :param code_only: :func:`build_code_only` 결과
    :param open_index: 여는 중괄호의 인덱스
    :return: 닫는 중괄호 인덱스. 짝을 못 찾으면 ``None``
    """
    depth = 0
    for index in range(open_index, len(code_only)):
        char = code_only[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _line_of(source: str, index: int) -> int:
    """문자 인덱스가 속한 행 번호(1부터 시작)를 돌려준다."""
    return source.count("\n", 0, index) + 1


def _expand_to_attached_comments(lines: list[str], start_line: int) -> int:
    """선언 바로 위의 어노테이션·주석 줄까지 시작 행을 확장한다.

    Javadoc 은 레거시 코드에서 가장 정보량이 많은 부분이므로 반드시 함께 전달한다.

    :param lines: 파일 전체 줄 목록
    :param start_line: 선언이 시작되는 행 번호(1부터)
    :return: 확장된 시작 행 번호(1부터)
    """
    cursor = start_line
    while cursor > 1:
        previous = lines[cursor - 2]
        stripped = previous.strip()
        if not stripped:
            break
        if _ATTACHED_LINE_PATTERN.match(previous) or stripped.endswith("*/"):
            cursor -= 1
            continue
        break
    return cursor


# ======================================================================================
# 메서드 / 클래스 탐색
# ======================================================================================
def find_method_span(source: str, method_name: str) -> tuple[int, int] | None:
    """메서드 선언부터 본문 끝까지의 행 범위를 찾는다.

    호출부(``obj.method(...)``)와 선언부를 구분하기 위해 다음을 확인한다.

    - 이름 바로 앞이 ``.`` 이면 호출이므로 건너뛴다
    - 괄호를 닫은 뒤(``throws`` 절이 있으면 그 뒤) ``{`` 가 와야 선언으로 인정한다
      (``;`` 로 끝나는 추상 메서드/인터페이스 선언은 본문이 없으므로 제외)

    :param source: 원본 Java 소스
    :param method_name: 찾을 메서드명
    :return: ``(시작 행, 끝 행)`` 1부터 시작. 못 찾으면 ``None``
    """
    if not method_name:
        return None

    code_only = build_code_only(source)
    lines = source.splitlines()
    pattern = re.compile(rf"\b{re.escape(method_name)}\s*\(")

    for match in pattern.finditer(code_only):
        name_start = match.start()
        # 앞 문자가 '.' 이면 메서드 호출이다.
        prefix = code_only[:name_start].rstrip()
        if prefix.endswith("."):
            continue

        # 인자 괄호의 짝을 찾는다.
        paren_open = code_only.index("(", match.end() - 1)
        depth = 0
        paren_close = -1
        for index in range(paren_open, len(code_only)):
            if code_only[index] == "(":
                depth += 1
            elif code_only[index] == ")":
                depth -= 1
                if depth == 0:
                    paren_close = index
                    break
        if paren_close == -1:
            continue

        # 괄호 뒤에서 첫 유효 문자를 확인한다. '{' 여야 본문이 있는 선언이다.
        cursor = paren_close + 1
        while cursor < len(code_only) and (code_only[cursor].isspace()):
            cursor += 1
        # throws 절 건너뛰기
        tail = code_only[cursor : cursor + 200]
        throws_match = re.match(r"throws\b[^{;]*", tail)
        if throws_match:
            cursor += throws_match.end()
            while cursor < len(code_only) and code_only[cursor].isspace():
                cursor += 1
        if cursor >= len(code_only) or code_only[cursor] != "{":
            continue

        brace_close = _match_brace(code_only, cursor)
        if brace_close is None:
            continue

        # 선언이 시작되는 행 = 이름이 있는 행에서 접근제어자까지 포함하도록 행 단위로 잡는다.
        start_line = _line_of(source, name_start)
        start_line = _expand_to_attached_comments(lines, start_line)
        end_line = _line_of(source, brace_close)
        return start_line, end_line

    return None


def find_class_span(source: str, class_name: str | None = None) -> tuple[int, int] | None:
    """클래스(또는 인터페이스/열거형/레코드) 선언의 행 범위를 찾는다.

    :param source: 원본 Java 소스
    :param class_name: 찾을 타입명. ``None`` 이면 파일에서 처음 만나는 타입 선언
    :return: ``(시작 행, 끝 행)`` 1부터 시작. 못 찾으면 ``None``
    """
    code_only = build_code_only(source)
    lines = source.splitlines()
    keywords = "|".join(TYPE_KEYWORDS)
    if class_name:
        pattern = re.compile(rf"\b({keywords})\s+{re.escape(class_name)}\b")
    else:
        pattern = re.compile(rf"\b({keywords})\s+\w+\b")

    for match in pattern.finditer(code_only):
        brace_open = code_only.find("{", match.end())
        if brace_open == -1:
            continue
        brace_close = _match_brace(code_only, brace_open)
        if brace_close is None:
            continue
        start_line = _expand_to_attached_comments(lines, _line_of(source, match.start()))
        end_line = _line_of(source, brace_close)
        return start_line, end_line

    return None


# ======================================================================================
# 길이 제한 (LB-014)
# ======================================================================================
def apply_line_window(
    lines: list[str],
    start_line: int,
    end_line: int,
    center_line: int,
    lines_before: int,
    lines_after: int,
) -> tuple[str, int, int]:
    """기준 행 앞뒤로 라인 범위를 좁혀 잘라낸다.

    잘려나간 쪽에는 ``... (중략) ...`` 마커를 붙여 Agent 가 절단을 인지하게 한다.

    :param lines: 파일 전체 줄 목록
    :param start_line: 원래 범위의 시작 행(1부터)
    :param end_line: 원래 범위의 끝 행(1부터)
    :param center_line: 절단 기준 행(1부터)
    :param lines_before: 기준 행 앞으로 남길 줄 수
    :param lines_after: 기준 행 뒤로 남길 줄 수
    :return: ``(잘린 본문, 새 시작 행, 새 끝 행)``
    """
    window_start = max(start_line, center_line - lines_before)
    window_end = min(end_line, center_line + lines_after)
    if window_start > window_end:
        window_start, window_end = start_line, end_line

    body = "\n".join(lines[window_start - 1 : window_end])
    pieces: list[str] = []
    if window_start > start_line:
        pieces.append(OMISSION_MARKER)
    pieces.append(body)
    if window_end < end_line:
        pieces.append(OMISSION_MARKER)
    return "\n".join(pieces), window_start, window_end


def _hard_truncate(text: str, max_chars: int) -> str:
    """문자 수 상한을 마지막까지 지키기 위한 강제 절단.

    라인 윈도우를 적용하고도 상한을 넘는 경우(한 줄이 매우 긴 레거시 코드)에 대비한다.
    """
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n{OMISSION_MARKER}"


# ======================================================================================
# 공개 API
# ======================================================================================
def extract_code(
    source: str,
    *,
    function_name: str | None = None,
    class_name: str | None = None,
    center_line: int | None = None,
    max_chars: int | None = None,
    lines_before: int | None = None,
    lines_after: int | None = None,
) -> ExtractResult:
    """SPEC §6.2 규칙에 따라 소스 본문을 추출하고 필요 시 절단한다.

    :param source: 원본 Java 소스 전문
    :param function_name: 추출할 메서드명. 있으면 우선 적용된다
    :param class_name: 추출할 클래스명. 메서드를 못 찾았을 때 사용된다
    :param center_line: 절단 기준 행. 생략하면 추출 범위의 시작 행을 기준으로 삼는다
    :param max_chars: 최대 길이. 생략하면 ``settings.CODE_MAX_CHARS``
    :param lines_before: 절단 시 앞 라인 수. 생략하면 ``settings.CODE_CONTEXT_LINES_BEFORE``
    :param lines_after: 절단 시 뒤 라인 수. 생략하면 ``settings.CODE_CONTEXT_LINES_AFTER``
    :return: :class:`ExtractResult`
    """
    cap = settings.CODE_MAX_CHARS if max_chars is None else max_chars
    before = settings.CODE_CONTEXT_LINES_BEFORE if lines_before is None else lines_before
    after = settings.CODE_CONTEXT_LINES_AFTER if lines_after is None else lines_after

    lines = source.splitlines()
    total_lines = len(lines)

    span: tuple[int, int] | None = None
    strategy = "file"

    if function_name:
        span = find_method_span(source, function_name)
        if span is not None:
            strategy = "method"

    if span is None:
        span = find_class_span(source, class_name)
        if span is not None:
            strategy = "class"

    if span is None:
        span = (1, max(total_lines, 1))
        strategy = "file"

    start_line, end_line = span
    body = "\n".join(lines[start_line - 1 : end_line])
    truncated = False

    if cap > 0 and len(body) > cap:
        pivot = center_line if center_line and start_line <= center_line <= end_line else start_line
        body, start_line, end_line = apply_line_window(
            lines, start_line, end_line, pivot, before, after
        )
        truncated = True
        if len(body) > cap:
            body = _hard_truncate(body, cap)

    return ExtractResult(
        code=body,
        start_line=start_line,
        end_line=end_line,
        truncated=truncated,
        strategy=strategy,
    )


def search_keyword(source: str, keyword: str) -> list[tuple[int, str]]:
    """소스 전문에서 키워드를 포함하는 줄을 모두 찾는다 (SPEC §6.1 2차 fallback).

    대소문자를 구분하지 않는다. Fail comment 는 개발자가 임의로 작성한 문자열이라
    코드상의 대소문자와 정확히 일치하지 않을 수 있기 때문이다.

    :param source: 파일 본문
    :param keyword: 검색 문자열
    :return: ``(행 번호, 줄 원문)`` 목록. 행 번호는 1부터 시작
    """
    if not keyword:
        return []
    needle = keyword.lower()
    matches: list[tuple[int, str]] = []
    for index, line in enumerate(source.splitlines(), start=1):
        if needle in line.lower():
            matches.append((index, line))
    return matches


__all__ = [
    "OMISSION_MARKER",
    "ExtractResult",
    "build_code_only",
    "find_method_span",
    "find_class_span",
    "apply_line_window",
    "extract_code",
    "search_keyword",
]
