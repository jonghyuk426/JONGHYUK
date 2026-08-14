"""애플리케이션 설정 로더.

이 파일은 프로젝트에서 ``os.getenv`` / ``os.environ`` 직접 접근이 허용되는 **유일한 지점**이다
(CLAUDE.md R2). 다른 모든 모듈은 ``from app.config import settings`` 후 ``settings.XXX`` 로 접근한다.

새 환경변수가 필요하면 반드시 두 가지를 함께 한다.
  1) 아래 ``Settings`` 클래스에 필드 추가
  2) ``.env.example`` 에 키와 기본값 추가

설계 메모 — "필수 값" 처리 방식:
    pydantic 의 필수 필드(기본값 없음)로 두면 ``.env`` 가 채워지지 않은 상태에서
    모듈 import 자체가 터져 단위 테스트조차 실행할 수 없다.
    그래서 "채워야 함" 항목은 **빈 문자열 기본값**으로 두고,
    서버 기동(lifespan)과 진단 스크립트에서 :func:`Settings.ensure_required` 를 호출해
    **한국어로 어떤 키가 비었는지 명확히 알려주며 중단**한다.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# --------------------------------------------------------------------------------------
# .env 파일 위치
# --------------------------------------------------------------------------------------
# 프로젝트 루트(= 이 파일의 상위의 상위)에 있는 .env 를 기본으로 읽는다.
# 배포 환경에서 다른 경로를 쓰고 싶으면 프로세스 환경변수 MES_FAIL_ENV_FILE 로 덮어쓴다.
_PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
_ENV_FILE: str = os.getenv("MES_FAIL_ENV_FILE", str(_PROJECT_ROOT / ".env"))


class ConfigError(RuntimeError):
    """필수 환경변수가 비어 있을 때 발생하는 설정 오류.

    사용자에게 노출되는 메시지는 한국어이며, 어떤 키를 ``.env`` 에 채워야 하는지 나열한다.
    """


class Settings(BaseSettings):
    """SPEC.md §8 의 모든 환경변수를 그대로 반영한 설정 객체.

    주의: 이 객체를 **통째로 로그에 찍지 않는다**(CLAUDE.md R8).
    토큰·비밀번호·DSN 이 평문으로 남는다.
    """

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # ==================================================================================
    # §8.1 서버
    # ==================================================================================
    APP_HOST: str = Field(default="0.0.0.0", description="바인드 주소")
    APP_PORT: int = Field(default=8000, description="바인드 포트")
    API_ROOT_PATH: str = Field(
        default="/mes-fail",
        description="루트 경로. Nginx location 과 반드시 일치시킬 것 (불일치 시 404)",
    )
    API_EXPLAIN_PATH: str = Field(default="/explain", description="설명 생성 엔드포인트 경로")
    CORS_ALLOW_ORIGINS: str = Field(
        default="*",
        description="허용 Origin 목록(쉼표 구분). '*' 이면 전체 허용",
    )

    # ==================================================================================
    # §8.2 로깅
    # ==================================================================================
    LOG_LEVEL: str = Field(default="INFO", description="로그 레벨. DEBUG 면 내부 상세까지 출력")
    LOG_DIR: str = Field(default="./logs", description="로그 디렉터리. 없으면 자동 생성")
    LOG_FILE_NAME: str = Field(
        default="mes-fail-explainer.log",
        description="로그 파일명. rotate 시 날짜 suffix 가 붙는다",
    )
    LOG_ROTATE_WHEN: str = Field(default="midnight", description="TimedRotatingFileHandler 회전 주기")
    LOG_RETENTION_DAYS: int = Field(default=7, description="로그 보관 일수. 초과분 자동 삭제")
    LOG_ENCODING: str = Field(
        default="utf-8",
        description="로그 파일 인코딩. Windows 기본 cp949 로 열리면 한글이 전부 깨진다",
    )
    LOG_TRACE_ENABLED: bool = Field(
        default=True,
        description="상세 추적 로그 on/off. false 면 요약만 기록",
    )
    LOG_MAX_FIELD_CHARS: int = Field(
        default=5000,
        description="단일 필드(코드/데이터/응답) 최대 기록 길이",
    )
    LOG_MASK_KEYS: str = Field(
        default="token,password,api_key,authorization,secret,pwd",
        description="마스킹 대상 키 목록(쉼표 구분)",
    )
    LOG_CONSOLE_ENABLED: bool = Field(default=False, description="콘솔 동시 출력 여부")

    # ==================================================================================
    # §8.3 사내 LLM
    # ==================================================================================
    LLM_URL: str = Field(default="", description="★ 사내 LLM 엔드포인트 전체 URL")
    LLM_API_KEY: str = Field(default="", description="★ 사내 LLM 인증 키")
    LLM_AUTH_HEADER: str = Field(default="Authorization", description="인증 헤더명")
    LLM_AUTH_PREFIX: str = Field(default="Bearer ", description="키 앞에 붙일 접두어. 없으면 빈 값")
    LLM_MODEL: str = Field(default="qwen3", description="모델 식별자 (요청 body 에 포함될 경우)")
    LLM_MESSAGES_KEY: str = Field(default="messages", description="요청 body 의 메시지 필드명")
    LLM_RESULT_KEY: str = Field(default="result", description="응답 body 의 결과 필드명")
    LLM_TOOLS_KEY: str = Field(
        default="tools",
        description="⚠️ Tool 스키마 전달 필드명. 사내 규격 확인 필요 (SPEC §17 T1)",
    )
    LLM_TOOL_CALLS_KEY: str = Field(
        default="tool_calls",
        description="⚠️ 응답 내 tool 호출 필드명. 사내 규격 확인 필요 (SPEC §17 T1)",
    )
    LLM_TEMPERATURE: float = Field(default=0.1, description="사실 기반 설명이므로 낮게 유지")
    LLM_MAX_TOKENS: int = Field(default=2048, description="응답 최대 토큰")
    LLM_TIMEOUT_SEC: int = Field(default=30, description="단일 LLM 호출 타임아웃(전체 60초보다 짧게)")
    LLM_VERIFY_SSL: bool = Field(default=True, description="사내 사설 인증서면 false")

    # ==================================================================================
    # §8.4 GitHub Enterprise Server
    # ==================================================================================
    GITHUB_API_BASE: str = Field(default="", description="★ GHES API base (예: https://<host>/api/v3)")
    GITHUB_TOKEN: str = Field(default="", description="★ PAT (repo read 권한)")
    GITHUB_ORG: str = Field(default="", description="★ 저장소 소유 조직/계정명")
    GITHUB_REPO_PREFIX: str = Field(default="", description="★ prefix + OWNER = repo 명")
    GITHUB_BRANCH: str = Field(default="main", description="조회 브랜치. 모든 호출에 ref 로 명시된다")
    GITHUB_TIMEOUT_SEC: int = Field(default=20, description="GHES 단일 호출 타임아웃")
    GITHUB_VERIFY_SSL: bool = Field(default=True, description="사내 인증서 이슈 시 false")
    GITHUB_TREE_CACHE_TTL_SEC: int = Field(
        default=300,
        description="파일 목록 in-memory 캐시 TTL(초). 0 이면 캐시 비활성",
    )
    GITHUB_MAX_GREP_FILES: int = Field(
        default=2000,
        description="keyword grep 시 조회할 최대 파일 수 (API 폭주 방지)",
    )

    # ==================================================================================
    # §8.5 Oracle
    # ==================================================================================
    ORACLE_USER: str = Field(default="", description="★ SELECT 전용 계정")
    ORACLE_PASSWORD: str = Field(default="", description="★ 계정 비밀번호")
    ORACLE_DSN: str = Field(default="", description="★ DSN (예: host:port/service)")
    ORACLE_POOL_MIN: int = Field(default=1, description="커넥션 풀 최소 크기")
    ORACLE_POOL_MAX: int = Field(default=4, description="커넥션 풀 최대 크기 (동시 2~3명 기준)")
    ORACLE_CALL_TIMEOUT_SEC: int = Field(default=10, description="단일 쿼리 타임아웃")
    ORACLE_MAX_ROWS: int = Field(default=50, description="결과 행 수 상한 (컨텍스트 폭주 방지)")
    ORACLE_MAX_CELL_CHARS: int = Field(default=500, description="셀 값 길이 상한")

    # ==================================================================================
    # §8.6 FAIL_ALARM 매핑
    # ==================================================================================
    ALARM_TABLE: str = Field(default="FAIL_ALARM", description="알람 테이블명(필요 시 SCHEMA. 접두)")
    ALARM_COL_OWNER: str = Field(default="OWNER", description="repo 조합용 소유 모듈 컬럼")
    ALARM_COL_CLASS: str = Field(default="CLASS", description="클래스명 컬럼(패키지 미포함)")
    ALARM_COL_FUNCTION: str = Field(
        default='"FUNCTION"',
        description=(
            "⚠️ 메서드명 컬럼. FUNCTION 은 Oracle 예약어와 충돌하므로 큰따옴표를 포함한다. "
            "코드에서 이 따옴표를 임의로 벗기지 않는다"
        ),
    )
    ALARM_COL_FAIL_CODE: str = Field(default="", description="★ Fail 코드 컬럼명 (실제 스키마 확인 필요)")
    ALARM_COL_FAIL_COMMENT: str = Field(default="", description="★ Fail comment 컬럼명 (확인 필요)")
    ALARM_COL_LOT_ID: str = Field(default="", description="★ Lot ID 컬럼명 (확인 필요)")
    ALARM_COL_CST_ID: str = Field(default="", description="★ CST ID 컬럼명 (확인 필요)")
    ALARM_COL_EQP_ID: str = Field(default="", description="★ 설비 ID 컬럼명 (확인 필요)")
    ALARM_COL_OCCUR_TIME: str = Field(default="", description="★ 발생시각 컬럼명 (최신건 정렬용)")
    ALARM_LOOKUP_WINDOW_MIN: int = Field(
        default=60,
        description="occur_time ± N분 범위로 후보를 제한한다",
    )

    # ==================================================================================
    # §8.7 테이블 사전
    # ==================================================================================
    TABLE_DICT_PATH: str = Field(
        default="",
        description="★ 테이블/컬럼/값 설명 JSON 파일 경로. 없어도 서버는 기동된다(보강 정보)",
    )
    TABLE_DICT_CACHE_TTL_SEC: int = Field(
        default=0,
        description="0 이면 기동 시 1회만 로드. 양수면 해당 초마다 재로드",
    )

    # ==================================================================================
    # §8.8 Agent
    # ==================================================================================
    AGENT_MAX_ITERATIONS: int = Field(default=10, description="Tool 호출 최대 반복 횟수")
    AGENT_TIMEOUT_SEC: int = Field(default=60, description="전체 요청 타임아웃(초)")
    CODE_CONTEXT_LINES_BEFORE: int = Field(default=200, description="코드 절단 시 기준 행 앞 라인 수")
    CODE_CONTEXT_LINES_AFTER: int = Field(default=100, description="코드 절단 시 기준 행 뒤 라인 수")
    CODE_MAX_CHARS: int = Field(default=20000, description="코드 1건 최대 전달 길이(문자)")

    # ==================================================================================
    # 파생 속성 (쉼표 구분 문자열 → 리스트)
    # ==================================================================================
    @property
    def cors_allow_origins_list(self) -> list[str]:
        """CORS 허용 Origin 목록을 리스트로 변환해 돌려준다."""
        raw = (self.CORS_ALLOW_ORIGINS or "").strip()
        if not raw or raw == "*":
            return ["*"]
        return [item.strip() for item in raw.split(",") if item.strip()]

    @property
    def log_mask_keys_list(self) -> list[str]:
        """마스킹 대상 키 목록을 소문자 리스트로 변환해 돌려준다."""
        raw = (self.LOG_MASK_KEYS or "").strip()
        if not raw:
            return []
        return [item.strip().lower() for item in raw.split(",") if item.strip()]

    @property
    def log_dir_path(self) -> Path:
        """로그 디렉터리를 절대 경로 :class:`~pathlib.Path` 로 돌려준다.

        상대 경로(기본값 ``./logs``)는 프로젝트 루트 기준으로 해석한다.
        작업 디렉터리에 따라 로그 위치가 달라지는 사고를 막기 위함이다.
        """
        raw = Path(self.LOG_DIR)
        return raw if raw.is_absolute() else (_PROJECT_ROOT / raw).resolve()

    @property
    def explain_endpoint_path(self) -> str:
        """FastAPI 라우터에 등록할 엔드포인트 경로.

        ``root_path`` 는 FastAPI 앱 수준에서 처리하므로 라우트 경로에는 포함하지 않는다.
        """
        path = self.API_EXPLAIN_PATH or "/explain"
        return path if path.startswith("/") else f"/{path}"

    @property
    def llm_auth_header_value(self) -> str:
        """사내 LLM 인증 헤더의 값(접두어 + API 키)을 조합해 돌려준다.

        ``.env`` 파서가 값 끝의 공백을 잘라내는 경우가 있어, 접두어가 공백으로 끝나지 않으면
        공백 하나를 보충한다. 접두어가 빈 값이면 키만 그대로 사용한다.

        주의: 이 값은 **로그에 절대 남기지 않는다**.
        """
        prefix = self.LLM_AUTH_PREFIX or ""
        if prefix and not prefix.endswith(" "):
            prefix = f"{prefix} "
        return f"{prefix}{self.LLM_API_KEY}"

    def build_repo_name(self, owner: str) -> str:
        """FAIL_ALARM 의 OWNER 값으로 GHES 저장소명을 조합한다 (SPEC §6.1).

        :param owner: 알람 테이블에서 얻은 소유 모듈명
        :return: ``GITHUB_REPO_PREFIX + OWNER`` 형태의 저장소명
        """
        return f"{self.GITHUB_REPO_PREFIX}{(owner or '').strip()}"

    # ==================================================================================
    # 필수 값 검증
    # ==================================================================================
    #: 기능 그룹별 필수 환경변수. 비어 있으면 해당 기능이 동작하지 않는다.
    REQUIRED_KEYS_BY_GROUP: ClassVar[dict[str, tuple[str, ...]]] = {
        "llm": ("LLM_URL", "LLM_API_KEY"),
        "github": ("GITHUB_API_BASE", "GITHUB_TOKEN", "GITHUB_ORG", "GITHUB_REPO_PREFIX"),
        "oracle": ("ORACLE_USER", "ORACLE_PASSWORD", "ORACLE_DSN"),
        "alarm": (
            "ALARM_COL_FAIL_CODE",
            "ALARM_COL_FAIL_COMMENT",
            "ALARM_COL_LOT_ID",
            "ALARM_COL_CST_ID",
            "ALARM_COL_EQP_ID",
            "ALARM_COL_OCCUR_TIME",
        ),
    }

    #: 비어 있어도 기동은 되지만, 기능이 축소되는 항목 (경고만 남긴다).
    RECOMMENDED_KEYS: ClassVar[tuple[str, ...]] = ("TABLE_DICT_PATH",)

    def missing_required(self, *groups: str) -> list[str]:
        """비어 있는 필수 환경변수 키 목록을 돌려준다.

        :param groups: 검사할 그룹명. 생략하면 전체 그룹을 검사한다.
        :return: 값이 비어 있는 키 이름 목록 (``.env`` 에 채워야 할 키)
        """
        targets = groups or tuple(self.REQUIRED_KEYS_BY_GROUP.keys())
        missing: list[str] = []
        for group in targets:
            for key in self.REQUIRED_KEYS_BY_GROUP.get(group, ()):
                if not str(getattr(self, key, "") or "").strip():
                    missing.append(key)
        return missing

    def missing_recommended(self) -> list[str]:
        """비어 있는 권장 환경변수 키 목록을 돌려준다."""
        return [
            key
            for key in self.RECOMMENDED_KEYS
            if not str(getattr(self, key, "") or "").strip()
        ]

    def ensure_required(self, *groups: str) -> None:
        """필수 환경변수가 비어 있으면 한국어 안내와 함께 :class:`ConfigError` 를 발생시킨다.

        :param groups: 검사할 그룹명. 생략하면 전체 그룹을 검사한다.
        :raises ConfigError: 비어 있는 필수 키가 하나라도 있을 때
        """
        missing = self.missing_required(*groups)
        if not missing:
            return
        keys = ", ".join(missing)
        raise ConfigError(
            "필수 환경변수가 비어 있어 기동할 수 없습니다. "
            f".env 파일에서 다음 키에 실제 값을 채워 주세요: {keys} "
            "(.env.example 의 '★ 필수 입력' 항목 참고)"
        )


#: 애플리케이션 전역 설정 인스턴스. 다른 모듈은 이 객체만 import 한다.
settings = Settings()


def get_settings() -> Settings:
    """전역 :class:`Settings` 인스턴스를 돌려준다.

    FastAPI 의존성 주입이나 테스트에서 설정 접근 지점을 한 곳으로 모으기 위한 헬퍼다.
    """
    return settings
