"""진단 스크립트 공통 유틸.

세 진단 스크립트(``check_oracle.py`` / ``check_github.py`` / ``check_llm.py``)가 공유하는
출력 형식과 경로 설정을 모아 둔다.

출력 규칙
    - 성공/실패를 **한국어로 명확히** 출력한다.
    - 실패 시 **어떤 환경변수를 확인해야 하는지** 함께 안내한다.
    - 토큰·비밀번호·DSN 전문을 절대 출력하지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

# 스크립트를 프로젝트 루트 밖에서 실행해도 app 패키지를 찾을 수 있게 한다.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def print_header(title: str) -> None:
    """진단 항목 제목을 출력한다."""
    print("=" * 70)
    print(f"  {title}")
    print("=" * 70)


def print_ok(message: str) -> None:
    """성공 메시지를 출력한다."""
    print(f"[성공] {message}")


def print_fail(message: str) -> None:
    """실패 메시지를 출력한다."""
    print(f"[실패] {message}")


def print_warn(message: str) -> None:
    """경고 메시지를 출력한다."""
    print(f"[주의] {message}")


def print_info(message: str) -> None:
    """참고 정보를 출력한다."""
    print(f"       {message}")


def print_hint(keys: list[str]) -> None:
    """확인이 필요한 환경변수 키를 안내한다.

    :param keys: ``.env`` 에서 확인해야 할 키 목록
    """
    if not keys:
        return
    print()
    print("       → .env 에서 다음 항목을 확인하십시오:")
    for key in keys:
        print(f"         - {key}")


def print_missing_required(missing: list[str]) -> None:
    """비어 있는 필수 환경변수를 안내한다."""
    print_fail("필수 환경변수가 비어 있습니다.")
    print_hint(missing)
    print()
    print("       .env.example 을 .env 로 복사한 뒤 '★ 필수 입력' 항목을 채워 주십시오.")


__all__ = [
    "print_header",
    "print_ok",
    "print_fail",
    "print_warn",
    "print_info",
    "print_hint",
    "print_missing_required",
]
