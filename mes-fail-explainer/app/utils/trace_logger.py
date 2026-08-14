"""요청 단위 추적 로거 + 시크릿 마스킹 (SPEC.md §14).

목표
    응답이 이상하게 나왔을 때 **"무엇을 보고 어떤 판단을 했는지"를 로그만으로 재구성**할 수 있어야 한다.
    이 로그가 프롬프트 룰을 보완하는 유일한 근거 자료다.

핵심 규칙
    - 파일 핸들러에 ``encoding`` 을 **반드시 명시**한다. Windows 기본값 cp949 로 열리면 한글이 깨진다.
    - 라벨·상태값은 한국어, Tool 이름·에러 코드·SQL·소스코드·컬럼명은 **영문 원문**을 유지한다.
    - 동시 요청이 뒤섞이지 않도록 요청 단위로 버퍼에 모았다가 종료 시 **일괄 기록**한다.
    - 토큰·비밀번호·DSN 은 어떤 경로로 들어와도 ``***`` 로 치환한다 (CLAUDE.md R8).
    - 예외/타임아웃이 나도 "요청 종료" 줄이 반드시 남는다 (CLAUDE.md R9).
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
from contextvars import ContextVar
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from typing import Any, Iterable, Mapping, Sequence

from app.config import settings

# ======================================================================================
# 상수
# ======================================================================================
#: 로그 블록 구분선
LINE_DOUBLE: str = "=" * 80
LINE_SINGLE: str = "-" * 80

#: 필드가 잘렸음을 알리는 마커 (SPEC §14.2)
TRUNCATE_MARKER: str = "... (로그 절단) ..."

#: 마스킹 치환 문자열
MASK_TOKEN: str = "***"

#: 값이 없는 항목 표기
EMPTY_MARK: str = "(없음)"

#: 추적 로거 이름. 표준 logging 계층에서 이 이름 하나만 사용한다.
LOGGER_NAME: str = "mes_fail_explainer"

_init_lock = threading.Lock()
_initialized: bool = False


# ======================================================================================
# 시크릿 마스킹
# ======================================================================================
class SecretMasker:
    """로그 문자열/딕셔너리에서 시크릿을 ``***`` 로 치환한다 (SPEC §14.4).

    두 가지 방식을 함께 쓴다.

    1. **키 기반** — ``LOG_MASK_KEYS`` 에 지정된 키가 ``key=value`` / ``"key": "value"`` /
       ``Key: value`` 형태로 나타나면 값 부분을 가린다.
       (HTTP 헤더 덤프, 요청 body 덤프가 여기에 걸린다)
    2. **리터럴 기반** — 설정에 담긴 실제 시크릿 값(토큰, 비밀번호, DSN)이 문자열 어디에
       나타나든 통째로 가린다.
       (예외 스택 트레이스에 DSN 이 섞여 나오는 경우가 여기에 걸린다)

    :param mask_keys: 마스킹 대상 키 목록(소문자)
    :param literals: 문자열 어디에 나타나든 가려야 할 실제 시크릿 값 목록
    """

    #: 리터럴 마스킹 대상으로 삼기에 너무 짧은 값은 오탐이 크므로 제외한다.
    MIN_LITERAL_LEN: int = 4

    def __init__(self, mask_keys: Sequence[str], literals: Sequence[str]) -> None:
        self._mask_keys: list[str] = [key for key in mask_keys if key]
        # 긴 값부터 치환해야 부분 문자열이 먼저 지워지는 사고를 막을 수 있다.
        self._literals: list[str] = sorted(
            {value for value in literals if value and len(value) >= self.MIN_LITERAL_LEN},
            key=len,
            reverse=True,
        )
        self._key_patterns: list[re.Pattern[str]] = self._build_key_patterns(self._mask_keys)
        # user:password@host 형태의 접속 문자열
        self._url_credential_pattern = re.compile(r"(?<=://)([^/\s:@]+):([^/\s@]+)(?=@)")

    @staticmethod
    def _build_key_patterns(keys: Iterable[str]) -> list[re.Pattern[str]]:
        """마스킹 키별 정규식을 미리 컴파일해 둔다."""
        patterns: list[re.Pattern[str]] = []
        for key in keys:
            escaped = re.escape(key)
            # "key": "value"  /  'key': 'value'
            patterns.append(
                re.compile(
                    rf"([\"']?{escaped}[\"']?\s*[:=]\s*)([\"'])(?:(?!\2).)*\2",
                    re.IGNORECASE,
                )
            )
            # key=value / key: value (따옴표 없음)
            # ``Authorization: Bearer <값>`` 처럼 인증 스킴이 앞에 붙는 경우가 있으므로
            # 스킴 토큰까지 함께 소비해야 실제 값이 그대로 남는 사고를 막을 수 있다.
            patterns.append(
                re.compile(
                    rf"([\"']?{escaped}[\"']?\s*[:=]\s*)"
                    r"(?:(?:bearer|basic|token|apikey)\s+)?"
                    r"([^\s,;)\}\]\"']+)",
                    re.IGNORECASE,
                )
            )
        return patterns

    def mask(self, text: str) -> str:
        """문자열에서 시크릿을 치환해 돌려준다.

        :param text: 원본 문자열
        :return: 시크릿이 ``***`` 로 치환된 문자열
        """
        if not text:
            return text
        masked = text
        for literal in self._literals:
            if literal in masked:
                masked = masked.replace(literal, MASK_TOKEN)
        for pattern in self._key_patterns:
            masked = pattern.sub(lambda m: f"{m.group(1)}{MASK_TOKEN}", masked)
        masked = self._url_credential_pattern.sub(rf"\1:{MASK_TOKEN}", masked)
        return masked

    def mask_key_value(self, key: str, value: Any) -> Any:
        """키 이름이 마스킹 대상이면 값을 통째로 가린다.

        :param key: 필드명
        :param value: 필드값
        :return: 마스킹된 값 또는 원본 값
        """
        lowered = str(key).lower()
        if any(mask_key in lowered for mask_key in self._mask_keys):
            return MASK_TOKEN
        return self.mask_any(value)

    def mask_any(self, value: Any) -> Any:
        """문자열/딕셔너리/리스트를 재귀적으로 순회하며 마스킹한다."""
        if isinstance(value, str):
            return self.mask(value)
        if isinstance(value, Mapping):
            return {key: self.mask_key_value(key, item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.mask_any(item) for item in value]
        return value


def _collect_literal_secrets() -> list[str]:
    """설정에 담긴 실제 시크릿 값을 모아 돌려준다.

    ``settings`` 객체를 통째로 로그에 찍는 일은 절대 없어야 하지만(CLAUDE.md R8),
    예외 메시지나 URL 조립 과정에서 값이 새어 나올 수 있다.
    여기서 모은 값은 마스커가 문자열 전체를 훑어 지우는 데 사용한다.
    """
    return [
        settings.GITHUB_TOKEN,
        settings.LLM_API_KEY,
        settings.ORACLE_PASSWORD,
        settings.ORACLE_DSN,
    ]


#: 전역 마스커. 설정이 바뀌지 않으므로 모듈 로드 시 1회만 만든다.
masker = SecretMasker(settings.log_mask_keys_list, _collect_literal_secrets())


def mask_text(text: str) -> str:
    """모듈 수준 편의 함수. 문자열의 시크릿을 마스킹한다."""
    return masker.mask(text)


def mask_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """모듈 수준 편의 함수. 딕셔너리의 시크릿을 마스킹한다."""
    return {key: masker.mask_key_value(key, value) for key, value in mapping.items()}


def mask_dsn(dsn: str) -> str:
    """DSN 을 로그에 표기할 수 있는 형태로 축약한다.

    호스트/포트/서비스명은 장애 원인 파악에 필요하므로 남기되,
    계정 정보가 포함된 형태(``user/password@host``)면 계정 부분을 가린다.

    :param dsn: 원본 DSN 문자열
    :return: 마스킹된 DSN
    """
    if not dsn:
        return EMPTY_MARK
    if "@" in dsn:
        _, _, tail = dsn.rpartition("@")
        return f"{MASK_TOKEN}@{tail}"
    return dsn


# ======================================================================================
# 로깅 초기화
# ======================================================================================
def init_logging() -> logging.Logger:
    """파일 핸들러(일별 회전)와 선택적 콘솔 핸들러를 설정한다.

    - ``LOG_DIR`` 이 없으면 자동 생성한다.
    - ``TimedRotatingFileHandler`` 로 ``LOG_ROTATE_WHEN`` 주기마다 회전하고
      ``LOG_RETENTION_DAYS`` 일치만 남긴다.
    - 파일 핸들러에 ``encoding=settings.LOG_ENCODING`` 을 **반드시** 지정한다.
      빠뜨리면 Windows 에서 cp949 로 열려 한글 로그가 전부 깨진다.

    여러 번 호출해도 핸들러가 중복 등록되지 않는다.

    :return: 설정이 끝난 추적 로거
    """
    global _initialized

    logger = logging.getLogger(LOGGER_NAME)
    with _init_lock:
        if _initialized:
            return logger

        log_dir = settings.log_dir_path
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / settings.LOG_FILE_NAME

        level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
        logger.setLevel(level)
        # 루트 로거로 전파하면 uvicorn 콘솔에 블록이 중복 출력된다.
        logger.propagate = False

        # 포맷: 블록 자체가 이미 사람이 읽는 형태이므로 메시지만 그대로 쓴다.
        formatter = logging.Formatter("%(message)s")

        file_handler = TimedRotatingFileHandler(
            filename=str(log_path),
            when=settings.LOG_ROTATE_WHEN,
            interval=1,
            backupCount=settings.LOG_RETENTION_DAYS,
            encoding=settings.LOG_ENCODING,  # ★ 생략 금지 (한글 깨짐 방지)
            delay=False,
            utc=False,
        )
        file_handler.suffix = "%Y-%m-%d"
        file_handler.setFormatter(formatter)
        file_handler.setLevel(level)
        logger.addHandler(file_handler)

        if settings.LOG_CONSOLE_ENABLED:
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(formatter)
            console_handler.setLevel(level)
            logger.addHandler(console_handler)

        _initialized = True

    return logger


def shutdown_logging() -> None:
    """핸들러를 flush 하고 닫는다. 애플리케이션 종료 시 호출한다."""
    global _initialized

    logger = logging.getLogger(LOGGER_NAME)
    with _init_lock:
        for handler in list(logger.handlers):
            try:
                handler.flush()
                handler.close()
            except Exception as exc:  # 종료 경로에서 예외를 삼키지 않고 표준 에러로 알린다
                logging.getLogger(__name__).warning("로그 핸들러 종료 실패: %s", exc)
            finally:
                logger.removeHandler(handler)
        _initialized = False


def _logger() -> logging.Logger:
    """초기화 여부와 무관하게 사용할 수 있는 추적 로거를 돌려준다."""
    logger = logging.getLogger(LOGGER_NAME)
    if not logger.handlers:
        return init_logging()
    return logger


def log_system(message: str, level: int = logging.INFO) -> None:
    """요청과 무관한 시스템 이벤트(기동/종료/경고)를 한 줄로 기록한다.

    :param message: 한국어 메시지
    :param level: ``logging`` 레벨
    """
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    _logger().log(level, f"[시스템] {timestamp} | {mask_text(message)}")


# ======================================================================================
# 포맷 헬퍼
# ======================================================================================
def _truncate(text: str, limit: int | None = None) -> str:
    """단일 필드를 ``LOG_MAX_FIELD_CHARS`` 로 절단하고 마커를 남긴다.

    :param text: 원본 문자열
    :param limit: 상한. 생략하면 ``settings.LOG_MAX_FIELD_CHARS``
    :return: 필요 시 절단된 문자열
    """
    cap = settings.LOG_MAX_FIELD_CHARS if limit is None else limit
    if cap <= 0 or len(text) <= cap:
        return text
    return f"{text[:cap]}\n{TRUNCATE_MARKER}"


def _indent(text: str, prefix: str = "  ") -> list[str]:
    """여러 줄 문자열을 들여쓴 줄 목록으로 바꾼다."""
    return [f"{prefix}{line}" for line in text.splitlines()] or [f"{prefix}"]


def _format_args(args: Mapping[str, Any] | str | None) -> str:
    """Tool 인자를 ``key=value, key=value`` 형태의 한 줄로 만든다.

    값이 ``None`` 이거나 빈 문자열인 인자는 생략한다. 값 있는 것만 넘겼음을
    로그에서 바로 확인할 수 있어야 하기 때문이다.
    """
    if args is None:
        return EMPTY_MARK
    if isinstance(args, str):
        return mask_text(args) or EMPTY_MARK
    parts: list[str] = []
    for key, value in args.items():
        if value is None or value == "":
            continue
        masked = masker.mask_key_value(key, value)
        parts.append(f"{key}={masked}")
    return ", ".join(parts) if parts else EMPTY_MARK


def render_result_table(columns: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """조회 결과를 SPEC §14.2 형태의 표로 렌더링한다.

    컬럼명과 값은 **원문 그대로** 유지한다(변형 금지).

    :param columns: 컬럼명 목록
    :param rows: 문자열로 정규화된 행 목록
    :return: 여러 줄 문자열. 컬럼이 없으면 빈 문자열
    """
    if not columns:
        return ""
    widths = [len(str(col)) for col in columns]
    for row in rows:
        for index, cell in enumerate(row[: len(columns)]):
            widths[index] = max(widths[index], len(str(cell)))

    header = " | ".join(str(col).ljust(widths[i]) for i, col in enumerate(columns))
    divider = "-+-".join("-" * width for width in widths)
    lines = [header, divider]
    for row in rows:
        cells = list(row[: len(columns)]) + [""] * max(0, len(columns) - len(row))
        lines.append(" | ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(cells)))
    return "\n".join(lines)


def new_request_id() -> str:
    """짧은 요청번호를 발급한다 (6자리 16진수).

    사용자가 엔지니어에게 문의할 때 이 값을 전달하면 로그에서 즉시 해당 요청을 찾을 수 있다.
    """
    return secrets.token_hex(3)


# ======================================================================================
# 요청 단위 추적 로거
# ======================================================================================
class TraceLogger:
    """요청 1건의 전 과정을 버퍼에 모았다가 일괄 기록하는 로거.

    동시 요청의 줄이 뒤섞이지 않도록 요청이 끝날 때 한 번에 flush 한다 (SPEC §16.4 L3).
    예외나 타임아웃으로 중단되어도 ``finally`` 에서 :meth:`flush` 가 호출되어
    그때까지의 내용이 남는다 (CLAUDE.md R9).

    :param request_id: 요청번호. 생략하면 새로 발급한다
    :param autoflush: ``True`` 면 줄이 추가될 때마다 즉시 기록한다
        (진단 스크립트처럼 요청 경계가 없는 상황에서 사용)
    """

    def __init__(self, request_id: str | None = None, autoflush: bool = False) -> None:
        self.request_id: str = request_id or new_request_id()
        self.autoflush: bool = autoflush
        self.tool_call_count: int = 0
        self._buffer: list[str] = []
        self._lock = threading.Lock()
        self._started_at: datetime | None = None
        self._closed: bool = False

    # ---------------------------------------------------------------- 내부 버퍼 조작
    def _append(self, *lines: str) -> None:
        """버퍼에 줄을 추가한다. ``autoflush`` 면 즉시 기록한다."""
        with self._lock:
            self._buffer.extend(lines)
            should_flush = self.autoflush
        if should_flush:
            self.flush()

    def flush(self) -> None:
        """버퍼에 쌓인 내용을 로그 파일에 기록하고 버퍼를 비운다.

        여러 번 호출해도 안전하다. 이미 비어 있으면 아무 일도 하지 않는다.
        """
        with self._lock:
            if not self._buffer:
                return
            block = "\n".join(self._buffer)
            self._buffer.clear()
        _logger().info(block)
        for handler in _logger().handlers:
            handler.flush()

    # ---------------------------------------------------------------- 요청 시작/종료
    def log_request_start(self, request: Any) -> None:
        """요청 헤더와 ``[입력 정보]`` 블록을 기록한다.

        :param request: :class:`app.schemas.ExplainRequest` 인스턴스
        """
        self._started_at = datetime.now()
        timestamp = self._started_at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        self._append(
            "",
            LINE_DOUBLE,
            f"요청 시작 | 요청번호: {self.request_id} | {timestamp}",
            LINE_DOUBLE,
            "[입력 정보]",
            f"  Fail 코드    : {self._display(getattr(request, 'fail_code', None))}",
            f"  Fail 내용    : {self._display(getattr(request, 'fail_comment', None))}",
            f"  발생 시각    : {self._display(getattr(request, 'occur_time', None))}",
            f"  Lot ID       : {self._display(getattr(request, 'lot_id', None))}",
            f"  설비 ID      : {self._display(getattr(request, 'eqp_id', None))}",
            f"  CST ID       : {self._display(getattr(request, 'cst_id', None))}",
            f"  Glass ID     : {self._display(getattr(request, 'glass_id', None))}",
        )

    def log_request_end(
        self,
        *,
        success: bool,
        elapsed_sec: float,
        error_code: Any | None = None,
        reason: str | None = None,
    ) -> None:
        """요청 종료 줄을 기록하고 버퍼를 flush 한다.

        성공이든 실패든 타임아웃이든 **반드시** 호출되어야 한다 (CLAUDE.md R9).
        중복 호출은 무시한다.

        :param success: 성공 여부
        :param elapsed_sec: 총 소요 시간(초)
        :param error_code: 실패 시 :class:`app.errors.ErrorCode`
        :param reason: 실패 사유(한국어 내부 메시지)
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True

        if success:
            tail = (
                f"요청 종료 | 요청번호: {self.request_id} | 결과: 성공 | "
                f"총 소요: {elapsed_sec:.1f}초 | 도구 호출: {self.tool_call_count}회"
            )
            self._append("", LINE_SINGLE, tail, LINE_DOUBLE, "")
        else:
            code_text = getattr(error_code, "value", error_code) or "E599_UNKNOWN"
            tail = (
                f"요청 종료 | 요청번호: {self.request_id} | 결과: 실패 | "
                f"오류코드: {code_text} | 총 소요: {elapsed_sec:.1f}초 | "
                f"도구 호출: {self.tool_call_count}회"
            )
            lines = ["", LINE_SINGLE, tail]
            if reason:
                lines.append(f"  실패 사유 : {mask_text(reason)}")
            lines.extend([LINE_DOUBLE, ""])
            self._append(*lines)

        self.flush()

    # ---------------------------------------------------------------- 도구 호출
    def next_tool_seq(self) -> int:
        """도구 호출 순번을 하나 증가시키고 돌려준다."""
        with self._lock:
            self.tool_call_count += 1
            return self.tool_call_count

    def log_tool_call(
        self,
        *,
        seq: int,
        tool_name: str,
        korean_desc: str,
        args: Mapping[str, Any] | str | None,
        result: str,
        elapsed_sec: float,
        body: str | None = None,
        body_label: tuple[str, str] | None = None,
    ) -> None:
        """일반 Tool 호출 1건을 기록한다 (SPEC §14.2).

        :param seq: 도구 호출 순번
        :param tool_name: Tool 이름. **영문 원문 유지**
        :param korean_desc: Tool 의 한국어 설명. 이름 뒤에 ``— 설명`` 으로 병기한다
        :param args: 호출 인자
        :param result: 결과 요약 줄(한국어)
        :param elapsed_sec: 소요 시간(초)
        :param body: 소스 본문처럼 통째로 남겨야 하는 본문
        :param body_label: 본문 시작/끝 마커. 예: ``("---- 소스 시작 ----", "---- 소스 끝 ----")``
        """
        lines = ["", f"[도구 호출 #{seq}] {tool_name} — {korean_desc}"]
        if settings.LOG_TRACE_ENABLED:
            lines.append(f"  인자   : {_format_args(args)}")
        lines.append(f"  결과   : {mask_text(result)}")
        if body and settings.LOG_TRACE_ENABLED:
            start_marker, end_marker = body_label or ("---- 본문 시작 ----", "---- 본문 끝 ----")
            lines.append(f"  {start_marker}")
            lines.extend(_indent(_truncate(mask_text(body))))
            lines.append(f"  {end_marker}")
        lines.append(f"  소요   : {elapsed_sec:.2f}초")
        self._append(*lines)

    def log_sql_call(
        self,
        *,
        seq: int,
        purpose: str,
        sql: str,
        result: str,
        elapsed_sec: float,
        columns: Sequence[str] | None = None,
        rows: Sequence[Sequence[str]] | None = None,
    ) -> None:
        """``run_select`` 호출 1건을 기록한다 (SPEC §14.2).

        SQL 은 **원문 그대로** 남긴다. 차단된 SQL 도 예외 없이 원문을 기록해야
        Agent 오작동이나 공격 시도를 추적할 수 있다 (SPEC §11.2).

        :param seq: 도구 호출 순번
        :param purpose: 조회 의도(한국어)
        :param sql: 실행 시도한 SQL 원문
        :param result: 결과 요약 줄 (예: ``1건``, ``차단됨 — 금지 키워드 감지 (UPDATE)...``)
        :param elapsed_sec: 소요 시간(초)
        :param columns: 조회 결과 컬럼명
        :param rows: 조회 결과 행
        """
        lines = ["", f"[도구 호출 #{seq}] run_select — DB 조회"]
        lines.append(f"  조회 목적 : {mask_text(purpose) if purpose else EMPTY_MARK}")
        # 차단 여부 추적을 위해 SQL 원문은 LOG_TRACE_ENABLED 와 무관하게 남긴다.
        lines.append(f"  실행 SQL  : {_truncate(mask_text(sql))}")
        lines.append(f"  결과      : {mask_text(result)}")
        if columns and settings.LOG_TRACE_ENABLED:
            table = render_result_table(columns, rows or [])
            if table:
                lines.extend(_indent(_truncate(mask_text(table)), prefix="    "))
        lines.append(f"  소요      : {elapsed_sec:.2f}초")
        self._append(*lines)

    # ---------------------------------------------------------------- LLM 응답
    def log_llm_answer(self, summary: str, detail: str) -> None:
        """LLM 최종 응답을 기록한다. 상세는 **전문**을 남긴다 (SPEC §14.1)."""
        lines = ["", "[LLM 최종 응답]", f"  요약 : {mask_text(summary)}"]
        if settings.LOG_TRACE_ENABLED:
            lines.append("  상세 :")
            lines.extend(_indent(_truncate(mask_text(detail)), prefix="    "))
        self._append(*lines)

    def log_llm_raw(self, label: str, text: str) -> None:
        """LLM 원문 응답을 기록한다. JSON 파싱 실패 원인 추적용이다.

        :param label: 한국어 라벨 (예: ``JSON 파싱 실패 — 원문``)
        :param text: LLM 이 돌려준 원문
        """
        if not settings.LOG_TRACE_ENABLED:
            return
        lines = ["", f"[{label}]"]
        lines.extend(_indent(_truncate(mask_text(text))))
        self._append(*lines)

    def log_note(self, label: str, message: str) -> None:
        """진행 중 특기사항 한 줄을 기록한다.

        :param label: 한국어 라벨 (예: ``재요청``)
        :param message: 한국어 메시지
        """
        self._append("", f"[{label}] {mask_text(message)}")

    # ---------------------------------------------------------------- 유틸
    @staticmethod
    def _display(value: Any) -> str:
        """값이 없으면 ``(없음)``, 있으면 마스킹된 문자열을 돌려준다."""
        if value is None or value == "":
            return EMPTY_MARK
        return mask_text(str(value))


#: 요청 경계 밖(진단 스크립트 등)에서 호출될 때 사용하는 로거. 줄 단위로 즉시 기록한다.
_detached_trace = TraceLogger(request_id="직접실행", autoflush=True)

#: 현재 요청의 추적 로거. Tool 계층이 인자 전달 없이 접근할 수 있게 한다.
_current_trace: ContextVar[TraceLogger | None] = ContextVar("current_trace", default=None)


def set_current_trace(trace: TraceLogger | None) -> Any:
    """현재 요청의 추적 로거를 컨텍스트에 설정하고 복원용 토큰을 돌려준다."""
    return _current_trace.set(trace)


def reset_current_trace(token: Any) -> None:
    """:func:`set_current_trace` 가 돌려준 토큰으로 이전 상태를 복원한다."""
    _current_trace.reset(token)


def get_current_trace() -> TraceLogger:
    """현재 요청의 추적 로거를 돌려준다.

    요청 경계 밖에서 호출되면 즉시 기록하는 detached 로거를 돌려주므로,
    호출부에서 ``None`` 검사를 할 필요가 없다.
    """
    return _current_trace.get() or _detached_trace


__all__ = [
    "LINE_DOUBLE",
    "LINE_SINGLE",
    "TRUNCATE_MARKER",
    "MASK_TOKEN",
    "EMPTY_MARK",
    "SecretMasker",
    "masker",
    "mask_text",
    "mask_mapping",
    "mask_dsn",
    "init_logging",
    "shutdown_logging",
    "log_system",
    "render_result_table",
    "new_request_id",
    "TraceLogger",
    "set_current_trace",
    "reset_current_trace",
    "get_current_trace",
]
