"""요청/응답 Pydantic 모델 (SPEC.md §9.2, §9.3, §9.4).

계층 간에 ``dict`` 를 그대로 주고받지 않기 위한 계약 정의다.
선택 필드는 **빈 문자열과 ``None`` 을 모두 '값 없음'으로 정규화**한다.
값이 없는 항목은 FAIL_ALARM 조회 조건에서도, 프롬프트 렌더링에서도 제외되어야 하므로
정규화 지점을 한 곳(이 파일)으로 모은다.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.errors import ErrorCode

#: 값이 없는 입력 필드를 로그·프롬프트에 표기할 때 쓰는 문구 (SPEC §14.2, §14.3)
EMPTY_DISPLAY: str = "(없음)"


def _normalize_optional(value: str | None) -> str | None:
    """선택 입력값을 정규화한다.

    앞뒤 공백을 제거하고, 결과가 빈 문자열이면 ``None`` 으로 바꾼다.
    이렇게 해야 ``""`` 와 ``None`` 이 동일하게 '값 없음'으로 취급된다.

    :param value: 원본 입력값
    :return: 공백이 제거된 문자열 또는 ``None``
    """
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed or None


class ExplainRequest(BaseModel):
    """설명 생성 요청 (SPEC §9.2).

    ``fail_code`` 와 ``fail_comment`` 만 필수이며, 나머지는 값이 있는 것만
    FAIL_ALARM 조회 조건과 SQL 바인드 값으로 사용된다.
    """

    fail_code: str = Field(..., description="Fail 코드", min_length=1)
    fail_comment: str = Field(..., description="Fail comment 영문 원문", min_length=1)
    occur_time: str | None = Field(
        default=None,
        description="발생 시각(ISO8601). 없으면 최신건을 조회한다",
    )
    lot_id: str | None = Field(default=None, description="Lot ID")
    eqp_id: str | None = Field(default=None, description="설비 ID")
    cst_id: str | None = Field(default=None, description="CST ID")
    glass_id: str | None = Field(default=None, description="Glass ID")

    @field_validator("fail_code", "fail_comment")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        """필수 필드가 공백만으로 채워지는 것을 막는다."""
        trimmed = (value or "").strip()
        if not trimmed:
            raise ValueError("필수 값이 비어 있습니다")
        return trimmed

    @field_validator("occur_time", "lot_id", "eqp_id", "cst_id", "glass_id")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        """선택 필드의 빈 문자열을 ``None`` 으로 정규화한다."""
        return _normalize_optional(value)

    def identifiers(self) -> dict[str, str]:
        """값이 채워진 식별자만 담은 딕셔너리를 돌려준다.

        FAIL_ALARM 조회 WHERE 절 구성과 프롬프트 렌더링에서 공통으로 사용한다.

        :return: ``{"lot_id": "...", "eqp_id": "..."}`` 처럼 값이 있는 항목만 담긴 딕셔너리
        """
        candidates = {
            "lot_id": self.lot_id,
            "eqp_id": self.eqp_id,
            "cst_id": self.cst_id,
            "glass_id": self.glass_id,
        }
        return {key: value for key, value in candidates.items() if value}

    def display_value(self, field_name: str) -> str:
        """로그·프롬프트에 표기할 값을 돌려준다. 값이 없으면 ``(없음)``."""
        value = getattr(self, field_name, None)
        return value if value else EMPTY_DISPLAY


class ExplainResponse(BaseModel):
    """설명 생성 응답 (SPEC §9.3, §9.4).

    성공 시 ``summary``/``detail`` 이 채워지고 ``error_*`` 는 ``None``,
    실패 시 그 반대가 된다. 부분 정보로 섞인 응답은 만들지 않는다(CLAUDE.md R4).
    """

    request_id: str = Field(..., description="추적용 요청번호")
    status: str = Field(..., description="처리 결과. success 또는 fail")
    summary: str | None = Field(default=None, description="1~2줄 요약 설명")
    detail: str | None = Field(default=None, description="원인과 근거를 풀어 쓴 상세 설명")
    error_code: ErrorCode | None = Field(default=None, description="실패 시 에러 코드")
    error_message: str | None = Field(
        default=None,
        description="실패 시 화면 표시 문구. 끝에 (요청번호: xxxxxx) 가 붙는다",
    )

    @classmethod
    def success(cls, request_id: str, summary: str, detail: str) -> "ExplainResponse":
        """성공 응답을 생성한다."""
        return cls(
            request_id=request_id,
            status="success",
            summary=summary,
            detail=detail,
            error_code=None,
            error_message=None,
        )

    @classmethod
    def failure(
        cls,
        request_id: str,
        error_code: ErrorCode,
        error_message: str,
    ) -> "ExplainResponse":
        """실패 응답을 생성한다. ``summary``/``detail`` 은 반드시 비운다."""
        return cls(
            request_id=request_id,
            status="fail",
            summary=None,
            detail=None,
            error_code=error_code,
            error_message=error_message,
        )


class AgentAnswer(BaseModel):
    """Agent 가 최종적으로 생성한 JSON 응답 (``{"summary": ..., "detail": ...}``).

    ``runner.py`` 가 LLM 출력 문자열을 파싱해 이 모델로 검증한다.
    두 키가 모두 존재하고 비어 있지 않아야 성공으로 간주한다.
    """

    summary: str = Field(..., description="1~2줄 요약", min_length=1)
    detail: str = Field(..., description="상세 설명", min_length=1)

    @field_validator("summary", "detail")
    @classmethod
    def _require_non_blank(cls, value: Any) -> str:
        """공백만 있는 값을 거부한다."""
        text = str(value or "").strip()
        if not text:
            raise ValueError("응답 필드가 비어 있습니다")
        return text


# ======================================================================================
# Tool 결과 모델
#   Tool 은 Agent 에게 문자열을 돌려주지만, 서버 내부에서는 아래 모델로 구조를 유지한다.
# ======================================================================================
class AlarmLocation(BaseModel):
    """``lookup_fail_location`` 결과 (SPEC §10.1)."""

    owner: str | None = Field(default=None, description="FAIL_ALARM 의 OWNER 값")
    repo: str | None = Field(default=None, description="GITHUB_REPO_PREFIX + OWNER")
    class_name: str | None = Field(default=None, description="클래스명(패키지 미포함)")
    function_name: str | None = Field(default=None, description="메서드명")
    occur_time: str | None = Field(default=None, description="알람 발생 시각(문자열 정규화됨)")
    matched_row_count: int = Field(default=0, description="조회 조건에 매칭된 행 수")


class MatchedLine(BaseModel):
    """keyword grep 으로 매칭된 한 줄."""

    line_no: int = Field(..., description="1부터 시작하는 행 번호")
    text: str = Field(..., description="매칭된 줄의 원문")


class SourceFileMatch(BaseModel):
    """``find_source_file`` 결과 1건 (SPEC §10.2)."""

    path: str = Field(..., description="저장소 기준 파일 경로 (구분자는 항상 /)")
    matched_lines: list[MatchedLine] = Field(
        default_factory=list,
        description="keyword 매칭 줄 목록. 파일명 매칭인 경우 비어 있다",
    )
    match_type: str = Field(
        default="class_name",
        description="매칭 방식. class_name 또는 keyword",
    )


class SourceSnippet(BaseModel):
    """``read_source`` 결과 (SPEC §10.3)."""

    path: str = Field(..., description="저장소 기준 파일 경로")
    start_line: int = Field(..., description="본문 시작 행 번호")
    end_line: int = Field(..., description="본문 끝 행 번호")
    truncated: bool = Field(default=False, description="길이 초과로 절단되었는지 여부")
    code: str = Field(..., description="소스 본문. 주석을 포함한 원문")


class QueryResult(BaseModel):
    """``run_select`` 결과 (SPEC §10.4)."""

    columns: list[str] = Field(default_factory=list, description="컬럼명 목록(원문 유지)")
    rows: list[list[str]] = Field(default_factory=list, description="문자열로 정규화된 행 데이터")
    row_count: int = Field(default=0, description="반환된 행 수")
    truncated: bool = Field(default=False, description="행 수 또는 셀 길이가 잘렸는지 여부")


class ColumnMeaning(BaseModel):
    """테이블 사전의 컬럼 1건 (SPEC §10.5)."""

    name: str = Field(..., description="컬럼명(원문 유지)")
    description: str | None = Field(default=None, description="컬럼 설명")
    value_meanings: dict[str, str] = Field(
        default_factory=dict,
        description="코드성 값의 의미. 예: {'H': 'Hold', 'N': 'Normal'}",
    )


class TableMeaning(BaseModel):
    """``lookup_table_dictionary`` 결과 (SPEC §10.5)."""

    table_name: str = Field(..., description="조회한 테이블명")
    table_description: str | None = Field(default=None, description="테이블 설명")
    columns: list[ColumnMeaning] = Field(default_factory=list, description="컬럼 설명 목록")
    found: bool = Field(default=False, description="사전에서 찾았는지 여부")


__all__ = [
    "EMPTY_DISPLAY",
    "ExplainRequest",
    "ExplainResponse",
    "AgentAnswer",
    "AlarmLocation",
    "MatchedLine",
    "SourceFileMatch",
    "SourceSnippet",
    "QueryResult",
    "ColumnMeaning",
    "TableMeaning",
]
