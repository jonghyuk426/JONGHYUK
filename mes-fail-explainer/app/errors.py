"""에러 코드 정의와 커스텀 예외 계층 (SPEC.md §9.5).

원칙
    - 다른 모듈은 ``"E430_GITHUB_ERROR"`` 같은 **문자열 리터럴을 쓰지 않는다.**
      반드시 :class:`ErrorCode` Enum 을 통해 참조한다.
    - 사용자에게 노출되는 문구는 이 파일의 :attr:`ErrorCode.user_message` 하나로 통일한다.
      스택 트레이스나 내부 경로는 절대 사용자에게 내려보내지 않는다.
    - 각 에러 코드에 대응하는 예외 클래스가 1:1로 존재하며,
      ``routes.py`` 가 한 곳에서 예외 → 에러 코드로 매핑한다.
"""

from __future__ import annotations

from enum import Enum


class ErrorCode(str, Enum):
    """SPEC §9.5 에 정의된 10개 에러 코드.

    Enum 값은 화면 응답의 ``error_code`` 로 그대로 내려간다(영문 원문 유지).
    """

    E400_INVALID_REQUEST = "E400_INVALID_REQUEST"
    E410_ALARM_NOT_FOUND = "E410_ALARM_NOT_FOUND"
    E420_SOURCE_NOT_FOUND = "E420_SOURCE_NOT_FOUND"
    E430_GITHUB_ERROR = "E430_GITHUB_ERROR"
    E440_DB_ERROR = "E440_DB_ERROR"
    E450_SQL_BLOCKED = "E450_SQL_BLOCKED"
    E460_LLM_ERROR = "E460_LLM_ERROR"
    E501_TIMEOUT = "E501_TIMEOUT"
    E502_MAX_ITERATION = "E502_MAX_ITERATION"
    E599_UNKNOWN = "E599_UNKNOWN"

    @property
    def user_message(self) -> str:
        """화면에 표시할 한국어 안내 문구를 돌려준다.

        요청번호는 여기에 포함하지 않는다. ``routes.py`` 가
        :func:`format_user_message` 로 ``(요청번호: xxxxxx)`` 를 덧붙인다.
        """
        return _USER_MESSAGES[self]

    @property
    def http_status(self) -> int:
        """에러 코드에 대응하는 HTTP 상태 코드를 돌려준다."""
        return _HTTP_STATUS.get(self, 500)


#: 에러 코드별 화면 표시 문구 (SPEC §9.5 표와 일치)
_USER_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.E400_INVALID_REQUEST: "요청 정보가 올바르지 않습니다.",
    ErrorCode.E410_ALARM_NOT_FOUND: "Fail 정보를 찾을 수 없습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E420_SOURCE_NOT_FOUND: "관련 소스를 찾지 못했습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E430_GITHUB_ERROR: "소스 조회에 실패했습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E440_DB_ERROR: "데이터 조회에 실패했습니다. 담당 엔지니어에게 문의해 주세요.",
    # E450 은 Agent 에게 반려 메시지를 돌려주는 내부 처리이며, 원칙적으로 화면에 노출되지 않는다.
    ErrorCode.E450_SQL_BLOCKED: "허용되지 않은 조회가 차단되었습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E460_LLM_ERROR: "AI 응답 생성에 실패했습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E501_TIMEOUT: "분석 시간이 초과되었습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E502_MAX_ITERATION: "원인 분석에 실패했습니다. 담당 엔지니어에게 문의해 주세요.",
    ErrorCode.E599_UNKNOWN: "알 수 없는 오류가 발생했습니다. 담당 엔지니어에게 문의해 주세요.",
}

#: 에러 코드별 HTTP 상태 코드
_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.E400_INVALID_REQUEST: 400,
    ErrorCode.E410_ALARM_NOT_FOUND: 404,
    ErrorCode.E420_SOURCE_NOT_FOUND: 404,
    ErrorCode.E430_GITHUB_ERROR: 502,
    ErrorCode.E440_DB_ERROR: 502,
    ErrorCode.E450_SQL_BLOCKED: 400,
    ErrorCode.E460_LLM_ERROR: 502,
    ErrorCode.E501_TIMEOUT: 504,
    ErrorCode.E502_MAX_ITERATION: 500,
    ErrorCode.E599_UNKNOWN: 500,
}


def format_user_message(code: ErrorCode, request_id: str) -> str:
    """화면 표시 문구 끝에 ``(요청번호: xxxxxx)`` 를 붙여 돌려준다 (SPEC §9.5).

    :param code: 에러 코드
    :param request_id: 추적용 요청번호
    :return: 사용자에게 그대로 보여줄 한국어 문구
    """
    return f"{code.user_message} (요청번호: {request_id})"


# ======================================================================================
# 예외 계층
# ======================================================================================
class AppError(Exception):
    """이 애플리케이션이 발생시키는 모든 예외의 최상위 클래스.

    :param message: 내부 로그용 상세 메시지(한국어). **사용자에게 노출하지 않는다.**
    :param detail: 원인 추적에 도움이 되는 부가 정보(HTTP 상태, 응답 본문 등)
    """

    #: 이 예외가 매핑되는 에러 코드. 하위 클래스가 반드시 재정의한다.
    code: ErrorCode = ErrorCode.E599_UNKNOWN

    def __init__(self, message: str = "", detail: str | None = None) -> None:
        self.message = message or self.code.user_message
        self.detail = detail
        super().__init__(self.message)

    @property
    def log_line(self) -> str:
        """로그의 '실패 사유' 줄에 기록할 문자열을 돌려준다."""
        if self.detail:
            return f"{self.message} / {self.detail}"
        return self.message


class InvalidRequestError(AppError):
    """필수 필드 누락 또는 형식 오류 (``E400_INVALID_REQUEST``)."""

    code = ErrorCode.E400_INVALID_REQUEST


class AlarmNotFoundError(AppError):
    """FAIL_ALARM 조회 결과가 0건 (``E410_ALARM_NOT_FOUND``)."""

    code = ErrorCode.E410_ALARM_NOT_FOUND


class SourceNotFoundError(AppError):
    """클래스명·키워드 모두 매칭 실패 (``E420_SOURCE_NOT_FOUND``)."""

    code = ErrorCode.E420_SOURCE_NOT_FOUND


class GithubError(AppError):
    """GHES API 통신/인증 오류 (``E430_GITHUB_ERROR``)."""

    code = ErrorCode.E430_GITHUB_ERROR


class DbError(AppError):
    """Oracle 연결/실행 오류 (``E440_DB_ERROR``).

    주의: DSN 에 계정 정보가 포함될 수 있으므로 메시지를 만들 때 마스킹을 거친다.
    """

    code = ErrorCode.E440_DB_ERROR


class SqlBlockedError(AppError):
    """SELECT 외 구문 시도가 차단됨 (``E450_SQL_BLOCKED``).

    이 예외는 **요청 실패가 아니다.** ``run_select`` Tool 은 예외를 던지지 않고
    반려 메시지 문자열을 Agent 에게 돌려주며, 이 클래스는 진단 스크립트나
    가드 우회 시도를 명시적으로 표현해야 할 때만 사용한다.
    """

    code = ErrorCode.E450_SQL_BLOCKED


class LlmError(AppError):
    """LLM 호출 실패 또는 응답 파싱 실패 (``E460_LLM_ERROR``)."""

    code = ErrorCode.E460_LLM_ERROR


class AgentTimeoutError(AppError):
    """전체 요청 타임아웃 초과 (``E501_TIMEOUT``)."""

    code = ErrorCode.E501_TIMEOUT


class MaxIterationError(AppError):
    """Tool 호출 반복 상한 초과 (``E502_MAX_ITERATION``)."""

    code = ErrorCode.E502_MAX_ITERATION


class UnknownError(AppError):
    """분류되지 않은 오류 (``E599_UNKNOWN``)."""

    code = ErrorCode.E599_UNKNOWN


__all__ = [
    "ErrorCode",
    "format_user_message",
    "AppError",
    "InvalidRequestError",
    "AlarmNotFoundError",
    "SourceNotFoundError",
    "GithubError",
    "DbError",
    "SqlBlockedError",
    "LlmError",
    "AgentTimeoutError",
    "MaxIterationError",
    "UnknownError",
]
