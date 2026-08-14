"""SELECT 전용 SQL 검증기 (SPEC.md §11.2, CLAUDE.md §4.3).

Agent 가 생성한 SQL 을 실행하기 전에 반드시 거쳐야 하는 1차 방어선이다.
2차 방어선은 DB 계정 권한(SELECT 전용)이며, 1차를 우회해도 DB 가 거부한다.

**검증 순서를 바꾸지 않는다.** 순서가 바뀌면 우회가 가능해진다.

1. 주석 제거 (``-- ...`` 줄 끝까지, ``/* ... */`` 블록)
2. 앞뒤 공백/개행 정규화, 후행 세미콜론 1개까지만 허용하고 제거
3. 다중 문장 금지 — 제거 후에도 세미콜론이 남아 있으면 거부
4. 첫 키워드가 ``SELECT`` 또는 ``WITH`` 인지 확인
5. 금지 키워드 검사 (단어 경계 기준)
6. 통과 시 ROWNUM 상한 래핑

설계 메모 — 문자열 리터럴 처리
    **모든 검사가 작은따옴표 문자열 리터럴을 인식**한다. 주석 제거, 세미콜론 탐지,
    금지 키워드 검사 모두 리터럴 **바깥**만 대상으로 한다.

    이유: MES 데이터에는 ``DELETE`` / ``UPDATE`` / ``CREATE`` 같은 문자열을 **값으로 갖는
    코드성 컬럼이 실제로 존재한다**(2026-08-14 확인). 리터럴 안까지 검사하면
    ``WHERE STATE = 'DELETE'`` 같은 정상 조회가 반려되어, Agent 가 우회 표현을 찾느라
    반복 상한만 소모하고 결국 필요한 데이터를 못 본다.

    리터럴을 제외해도 안전한 이유:
      - ``SELECT '; DROP TABLE T' FROM DUAL`` 의 리터럴은 Oracle 이 **값으로만** 취급한다.
        실행되는 구문이 아니다.
      - 리터럴 **밖**의 세미콜론·금지 키워드·첫 키워드 검사는 그대로 유지된다.
      - 따옴표가 닫히지 않은 SQL 은 스캐너가 감지해 **거부**한다. 이것이 없으면
        ``SELECT 'abc ; DROP ...`` 처럼 열린 따옴표로 뒷부분을 리터럴로 위장할 수 있다.
      - 2차 방어선(SELECT 전용 계정)은 그대로다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.config import settings

#: 허용되는 첫 키워드
ALLOWED_FIRST_KEYWORDS: tuple[str, ...] = ("SELECT", "WITH")

#: 금지 키워드 (SPEC §11.2 5번)
FORBIDDEN_KEYWORDS: tuple[str, ...] = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "MERGE",
    "DROP",
    "ALTER",
    "CREATE",
    "TRUNCATE",
    "GRANT",
    "REVOKE",
    "EXECUTE",
    "CALL",
    "BEGIN",
    "DECLARE",
    "COMMIT",
    "ROLLBACK",
    "FOR UPDATE",
    "DBMS_",
    "UTL_",
)


def _forbidden_pattern(keyword: str) -> re.Pattern[str]:
    """금지 키워드 1개에 대한 탐지 정규식을 만든다.

    - ``DBMS_`` / ``UTL_`` 는 **접두어**이므로 뒤쪽 단어 경계를 요구하지 않는다.
    - ``FOR UPDATE`` 는 사이 공백이 여러 개이거나 개행일 수 있다.
    - 그 외는 앞뒤 단어 경계를 요구한다.
    """
    if keyword.endswith("_"):
        return re.compile(rf"\b{re.escape(keyword)}", re.IGNORECASE)
    if " " in keyword:
        parts = [re.escape(part) for part in keyword.split(" ")]
        return re.compile(r"\b" + r"\s+".join(parts) + r"\b", re.IGNORECASE)
    return re.compile(rf"\b{re.escape(keyword)}\b", re.IGNORECASE)


#: 키워드별 컴파일된 정규식 (모듈 로드 시 1회 생성).
#: ``FOR UPDATE`` 처럼 여러 단어로 된 키워드를 먼저 검사해야 반려 사유가 정확해진다.
#: (``FOR UPDATE`` 를 ``UPDATE`` 로 보고하면 로그를 읽는 사람이 원인을 오해한다)
_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (keyword, _forbidden_pattern(keyword))
    for keyword in sorted(FORBIDDEN_KEYWORDS, key=lambda k: k.count(" "), reverse=True)
)

#: 첫 키워드 추출용 정규식
_FIRST_WORD_PATTERN = re.compile(r"^\s*\(*\s*([A-Za-z_][A-Za-z0-9_]*)")


@dataclass(frozen=True)
class SqlGuardResult:
    """SQL 검증 결과.

    :param allowed: 실행 허용 여부
    :param sql: 실행할 최종 SQL (허용 시 ROWNUM 래핑까지 끝난 문장)
    :param reason: 반려 사유(한국어). 허용 시 빈 문자열
    :param normalized: 주석 제거·세미콜론 정리를 마친 원본 SQL (로그·디버깅용)
    """

    allowed: bool
    sql: str
    reason: str
    normalized: str


def strip_sql_comments(sql: str) -> str:
    """SQL 에서 주석을 제거한다 (1단계).

    작은따옴표 문자열 리터럴 안의 ``--`` / ``/*`` 는 주석으로 보지 않는다.
    Oracle 의 ``''`` 이스케이프도 인식한다.

    :param sql: 원본 SQL
    :return: 주석이 제거된 SQL. 주석 자리에는 공백 하나를 남겨 토큰이 붙지 않게 한다
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    in_literal = False

    while index < length:
        char = sql[index]

        if in_literal:
            out.append(char)
            if char == "'":
                # '' 는 리터럴 안의 이스케이프된 따옴표다.
                if index + 1 < length and sql[index + 1] == "'":
                    out.append("'")
                    index += 2
                    continue
                in_literal = False
            index += 1
            continue

        if char == "'":
            in_literal = True
            out.append(char)
            index += 1
            continue

        # 한 줄 주석: -- 부터 줄 끝까지
        if char == "-" and index + 1 < length and sql[index + 1] == "-":
            newline = sql.find("\n", index)
            if newline == -1:
                out.append(" ")
                break
            out.append(" ")
            index = newline
            continue

        # 블록 주석: /* ... */
        if char == "/" and index + 1 < length and sql[index + 1] == "*":
            end = sql.find("*/", index + 2)
            out.append(" ")
            if end == -1:
                # 닫히지 않은 블록 주석. 이후 전부 주석으로 간주해 버린다.
                break
            index = end + 2
            continue

        out.append(char)
        index += 1

    return "".join(out)


def mask_string_literals(sql: str) -> tuple[str, bool]:
    """문자열 리터럴 **내용**을 공백으로 치환한 문자열을 돌려준다.

    따옴표 자체는 남기고 안쪽 내용만 지우며, **오프셋을 보존**한다.
    금지 키워드와 세미콜론 검사를 리터럴 바깥에만 적용하기 위한 전처리다.

    Oracle 의 ``''`` 이스케이프를 인식한다.

    :param sql: 주석이 제거된 SQL
    :return: ``(리터럴이 비워진 SQL, 따옴표가 정상적으로 닫혔는지)``
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    in_literal = False

    while index < length:
        char = sql[index]

        if in_literal:
            if char == "'":
                # '' 는 리터럴 안의 이스케이프된 따옴표다.
                if index + 1 < length and sql[index + 1] == "'":
                    out.append("  ")
                    index += 2
                    continue
                in_literal = False
                out.append("'")
            else:
                # 줄 구조는 보존해 두어야 오류 위치를 읽기 쉽다.
                out.append("\n" if char == "\n" else " ")
            index += 1
            continue

        if char == "'":
            in_literal = True
            out.append("'")
            index += 1
            continue

        out.append(char)
        index += 1

    # 리터럴이 열린 채로 끝났다면 따옴표가 닫히지 않은 것이다.
    return "".join(out), not in_literal


def _has_statement_separator(sql_without_literals: str) -> bool:
    """문자열 리터럴 밖에 세미콜론이 존재하는지 검사한다 (3단계).

    :param sql_without_literals: :func:`mask_string_literals` 를 거친 SQL
    """
    return ";" in sql_without_literals


def _strip_trailing_semicolon(sql: str) -> str:
    """후행 세미콜론 **1개까지만** 허용하고 제거한다 (2단계).

    두 개 이상 붙어 있으면 제거하지 않고 그대로 둔다.
    다음 단계(3단계)에서 다중 문장으로 판정되어 거부되어야 하기 때문이다.
    """
    trimmed = sql.strip()
    if trimmed.endswith(";") and not trimmed.endswith(";;"):
        return trimmed[:-1].strip()
    return trimmed


def _first_keyword(sql: str) -> str:
    """SQL 의 첫 키워드를 대문자로 돌려준다. 없으면 빈 문자열."""
    match = _FIRST_WORD_PATTERN.match(sql)
    return match.group(1).upper() if match else ""


def _find_forbidden(sql: str) -> str | None:
    """금지 키워드가 있으면 그 키워드를, 없으면 ``None`` 을 돌려준다 (5단계).

    ``FOR UPDATE`` 처럼 두 단어짜리 키워드를 먼저 잡아내기 위해
    선언 순서대로 검사한다.
    """
    for keyword, pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(sql):
            return keyword
    return None


def wrap_with_rownum(sql: str, max_rows: int) -> str:
    """통과한 SQL 을 ROWNUM 상한으로 감싼다 (6단계).

    :param sql: 검증을 통과한 SELECT/WITH 문
    :param max_rows: 행 수 상한
    :return: ``SELECT * FROM ( <원본> ) WHERE ROWNUM <= N``
    """
    return f"SELECT * FROM (\n{sql}\n) WHERE ROWNUM <= {max_rows}"


def validate_select(sql: str, max_rows: int | None = None) -> SqlGuardResult:
    """SQL 이 안전한 SELECT 인지 검증하고, 통과하면 실행용 SQL 을 돌려준다.

    **예외를 던지지 않는다.** 차단 시에는 사유가 담긴 결과 객체를 돌려주어
    Agent 가 다른 시도를 할 수 있게 한다 (SPEC §9.5, §10.4).

    :param sql: Agent 가 생성한 SQL 원문
    :param max_rows: 행 수 상한. 생략하면 ``settings.ORACLE_MAX_ROWS``
    :return: :class:`SqlGuardResult`
    """
    limit = settings.ORACLE_MAX_ROWS if max_rows is None else max_rows
    raw = sql or ""

    if not raw.strip():
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason="차단됨 — 빈 SQL 입니다. 실행할 SELECT 문을 작성해 주세요",
            normalized="",
        )

    # 1단계 — 주석 제거
    without_comments = strip_sql_comments(raw)

    # 2단계 — 공백 정규화 + 후행 세미콜론 1개 제거
    normalized = _strip_trailing_semicolon(without_comments)

    if not normalized:
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason="차단됨 — 주석을 제거하고 나니 실행할 구문이 남지 않았습니다",
            normalized="",
        )

    # 이후 검사는 문자열 리터럴 **바깥**만 대상으로 한다.
    # (코드성 컬럼 값에 DELETE/UPDATE/CREATE 같은 문자열이 실제로 들어 있기 때문)
    without_literals, quotes_balanced = mask_string_literals(normalized)

    if not quotes_balanced:
        # 열린 따옴표로 뒷부분을 리터럴처럼 위장하는 우회를 막는다.
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason="차단됨 — 작은따옴표가 닫히지 않았습니다. SQL 문자열을 확인해 주세요",
            normalized=normalized,
        )

    # 3단계 — 다중 문장 금지
    if _has_statement_separator(without_literals):
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason=(
                "차단됨 — 세미콜론으로 구분된 다중 문장은 실행할 수 없습니다. "
                "SELECT 문 하나만 작성해 주세요"
            ),
            normalized=normalized,
        )

    # 4단계 — 첫 키워드 검사
    first = _first_keyword(normalized)
    if first not in ALLOWED_FIRST_KEYWORDS:
        shown = first or "(식별 불가)"
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason=(
                f"차단됨 — 첫 키워드가 {shown} 입니다. "
                "SELECT 또는 WITH 로 시작하는 조회 구문만 실행 가능합니다"
            ),
            normalized=normalized,
        )

    # 5단계 — 금지 키워드 검사 (리터럴 바깥만)
    forbidden = _find_forbidden(without_literals)
    if forbidden is not None:
        return SqlGuardResult(
            allowed=False,
            sql="",
            reason=(
                f"차단됨 — 금지 키워드 감지 ({forbidden}). SELECT 구문만 실행 가능합니다"
            ),
            normalized=normalized,
        )

    # 6단계 — ROWNUM 상한 래핑
    return SqlGuardResult(
        allowed=True,
        sql=wrap_with_rownum(normalized, limit),
        reason="",
        normalized=normalized,
    )


__all__ = [
    "ALLOWED_FIRST_KEYWORDS",
    "FORBIDDEN_KEYWORDS",
    "SqlGuardResult",
    "strip_sql_comments",
    "mask_string_literals",
    "wrap_with_rownum",
    "validate_select",
]
