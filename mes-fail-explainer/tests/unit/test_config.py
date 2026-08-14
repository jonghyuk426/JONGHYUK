"""설정 로드 단위 테스트 (LB-016).

필수 환경변수가 비었을 때 **한국어로 명확한 에러**가 나는지, 기본값이 SPEC §8 과
일치하는지 확인한다. 실제 접속 정보는 쓰지 않는다.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from app.config import ConfigError, Settings, settings


@contextmanager
def _isolated_env() -> Iterator[None]:
    """설정 관련 프로세스 환경변수를 모두 제거한 상태를 만든다.

    ``_env_file=None`` 만으로는 부족하다. pydantic-settings 는 ``.env`` 와 무관하게
    프로세스 환경변수를 읽으므로, conftest 가 심어둔 더미 값이 섞여 들어온다.
    """
    monkeypatch = pytest.MonkeyPatch()
    for key in Settings.model_fields:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("MES_FAIL_ENV_FILE", raising=False)
    try:
        yield
    finally:
        monkeypatch.undo()


def _blank_settings(**overrides: str) -> Settings:
    """모든 필수 키가 비어 있는 Settings 를 만든다.

    ``.env`` 파일과 프로세스 환경변수를 모두 차단해, 코드에 선언된 기본값만 남긴다.
    """
    with _isolated_env():
        return Settings(_env_file=None, **overrides)


# ======================================================================================
# 필수 값 검증
# ======================================================================================
def test_필수_환경변수가_비면_누락_키를_알려준다() -> None:
    blank = _blank_settings()
    missing = blank.missing_required()
    assert "LLM_URL" in missing
    assert "GITHUB_TOKEN" in missing
    assert "ORACLE_DSN" in missing
    assert "ALARM_COL_FAIL_CODE" in missing


def test_필수_환경변수가_비면_한국어_에러가_발생한다() -> None:
    blank = _blank_settings()
    with pytest.raises(ConfigError) as excinfo:
        blank.ensure_required()
    message = str(excinfo.value)
    assert "필수 환경변수가 비어 있어 기동할 수 없습니다" in message
    assert "LLM_URL" in message
    assert ".env.example" in message


def test_그룹별로_필수값을_검사할_수_있다() -> None:
    blank = _blank_settings(ORACLE_USER="u", ORACLE_PASSWORD="p", ORACLE_DSN="h:1521/S")
    assert blank.missing_required("oracle") == []
    assert blank.missing_required("github")
    blank.ensure_required("oracle")  # 예외가 나지 않아야 한다


def test_공백만_채운_값은_비어있는_것으로_본다() -> None:
    blank = _blank_settings(ORACLE_USER="   ")
    assert "ORACLE_USER" in blank.missing_required("oracle")


def test_모든_필수값이_차면_예외가_나지_않는다() -> None:
    # conftest 가 더미 값을 넣어 두었으므로 전역 settings 는 통과해야 한다.
    settings.ensure_required()


def test_테이블_사전_경로는_권장_항목이라_기동을_막지_않는다() -> None:
    blank = _blank_settings()
    assert "TABLE_DICT_PATH" not in blank.missing_required()
    assert "TABLE_DICT_PATH" in blank.missing_recommended()


# ======================================================================================
# 기본값 (SPEC §8 과 일치해야 한다)
# ======================================================================================
@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("APP_HOST", "0.0.0.0"),
        ("APP_PORT", 8000),
        ("API_ROOT_PATH", "/mes-fail"),
        ("API_EXPLAIN_PATH", "/explain"),
        ("LOG_LEVEL", "INFO"),
        ("LOG_FILE_NAME", "mes-fail-explainer.log"),
        ("LOG_ROTATE_WHEN", "midnight"),
        ("LOG_RETENTION_DAYS", 7),
        ("LOG_ENCODING", "utf-8"),
        ("LOG_TRACE_ENABLED", True),
        ("LOG_MAX_FIELD_CHARS", 5000),
        ("LOG_CONSOLE_ENABLED", False),
        ("LLM_AUTH_HEADER", "Authorization"),
        ("LLM_MODEL", "qwen3"),
        ("LLM_MESSAGES_KEY", "messages"),
        ("LLM_RESULT_KEY", "result"),
        ("LLM_TOOLS_KEY", "tools"),
        ("LLM_TOOL_CALLS_KEY", "tool_calls"),
        ("LLM_TEMPERATURE", 0.1),
        ("LLM_MAX_TOKENS", 2048),
        ("LLM_TIMEOUT_SEC", 30),
        ("LLM_VERIFY_SSL", True),
        ("GITHUB_BRANCH", "main"),
        ("GITHUB_TIMEOUT_SEC", 20),
        ("GITHUB_VERIFY_SSL", True),
        ("GITHUB_TREE_CACHE_TTL_SEC", 300),
        ("GITHUB_MAX_GREP_FILES", 2000),
        ("ORACLE_POOL_MIN", 1),
        ("ORACLE_POOL_MAX", 4),
        ("ORACLE_CALL_TIMEOUT_SEC", 10),
        ("ORACLE_MAX_ROWS", 50),
        ("ORACLE_MAX_CELL_CHARS", 500),
        ("ALARM_TABLE", "FAIL_ALARM"),
        ("ALARM_COL_OWNER", "OWNER"),
        ("ALARM_COL_CLASS", "CLASS"),
        ("ALARM_LOOKUP_WINDOW_MIN", 60),
        ("TABLE_DICT_CACHE_TTL_SEC", 0),
        ("AGENT_MAX_ITERATIONS", 10),
        ("AGENT_TIMEOUT_SEC", 60),
        ("CODE_CONTEXT_LINES_BEFORE", 200),
        ("CODE_CONTEXT_LINES_AFTER", 100),
        ("CODE_MAX_CHARS", 20000),
    ],
)
def test_기본값이_SPEC과_일치한다(key: str, expected: object) -> None:
    assert getattr(_blank_settings(), key) == expected


def test_FUNCTION_컬럼_기본값은_큰따옴표를_포함한다() -> None:
    # Oracle 예약어 충돌을 피하기 위한 것이며, 코드에서 임의로 벗기면 안 된다.
    assert _blank_settings().ALARM_COL_FUNCTION == '"FUNCTION"'


# ======================================================================================
# 파생 속성
# ======================================================================================
def test_CORS_기본값은_전체_허용이다() -> None:
    assert _blank_settings().cors_allow_origins_list == ["*"]


def test_CORS_는_쉼표로_구분해_리스트가_된다() -> None:
    parsed = _blank_settings(CORS_ALLOW_ORIGINS="http://a.local, http://b.local").cors_allow_origins_list
    assert parsed == ["http://a.local", "http://b.local"]


def test_마스킹_키는_소문자_리스트로_변환된다() -> None:
    keys = _blank_settings(LOG_MASK_KEYS="Token, PASSWORD ,api_key").log_mask_keys_list
    assert keys == ["token", "password", "api_key"]


def test_상대경로_로그디렉터리는_프로젝트_루트_기준_절대경로가_된다() -> None:
    path = _blank_settings(LOG_DIR="./logs").log_dir_path
    assert path.is_absolute()
    assert path.name == "logs"


def test_저장소명은_prefix_와_OWNER_로_조합된다() -> None:
    assert _blank_settings(GITHUB_REPO_PREFIX="mes-").build_repo_name("TRACK") == "mes-TRACK"
    assert _blank_settings(GITHUB_REPO_PREFIX="mes-").build_repo_name("  TRACK  ") == "mes-TRACK"


def test_인증헤더_값은_접두어_뒤_공백이_보정된다() -> None:
    built = _blank_settings(LLM_AUTH_PREFIX="Bearer", LLM_API_KEY="DUMMY-KEY").llm_auth_header_value
    assert built == "Bearer DUMMY-KEY"


def test_접두어가_비면_키만_사용한다() -> None:
    built = _blank_settings(LLM_AUTH_PREFIX="", LLM_API_KEY="DUMMY-KEY").llm_auth_header_value
    assert built == "DUMMY-KEY"


def test_엔드포인트_경로는_항상_슬래시로_시작한다() -> None:
    assert _blank_settings(API_EXPLAIN_PATH="explain").explain_endpoint_path == "/explain"
