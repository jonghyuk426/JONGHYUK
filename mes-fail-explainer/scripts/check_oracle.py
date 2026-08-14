"""Oracle 연결 진단 스크립트 (LB-038).

확인 항목
    1. 필수 환경변수(``ORACLE_USER`` / ``ORACLE_PASSWORD`` / ``ORACLE_DSN``)가 채워졌는지
    2. 커넥션 풀을 만들 수 있는지 (thin mode)
    3. 간단한 SELECT 가 도는지
    4. ``FAIL_ALARM`` 에 접근할 수 있는지 (컬럼 매핑 환경변수까지 함께 검증)

사용법::

    python scripts/check_oracle.py

비밀번호와 DSN 전문은 출력하지 않는다.
"""

from __future__ import annotations

import asyncio
import sys

from _common import (  # noqa: E402 — sys.path 설정을 위해 먼저 import 해야 한다
    print_fail,
    print_header,
    print_hint,
    print_info,
    print_missing_required,
    print_ok,
    print_warn,
)

from app.clients.oracle_client import close_pool, execute_select, init_pool  # noqa: E402
from app.config import settings  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.utils.trace_logger import mask_dsn  # noqa: E402


def _oracle_failure_hints(detail: str) -> list[str]:
    """접속/조회 실패 상세 문구를 보고 확인해야 할 환경변수를 골라 준다.

    thin mode 커넥션 풀은 생성 시점에 접속하지 않으므로, 호스트 오류·인증 오류가
    모두 첫 조회 단계에서 드러난다. 원인별로 안내가 달라야 한다.

    :param detail: 예외의 detail 문자열
    :return: 확인할 환경변수 안내 목록
    """
    lowered = detail.lower()
    if "getaddrinfo" in lowered or "dpy-6005" in lowered or "host" in lowered:
        return [
            "ORACLE_DSN — 호스트명/포트/서비스명이 맞는지 (형식: <호스트>:<포트>/<서비스명>)",
            "서버에서 해당 호스트로 네트워크가 열려 있는지 (방화벽·DNS)",
        ]
    if "orA-01017".lower() in lowered or "invalid username" in lowered or "dpy-4001" in lowered:
        return ["ORACLE_USER", "ORACLE_PASSWORD"]
    if "ora-12514" in lowered or "service" in lowered:
        return ["ORACLE_DSN 의 서비스명 부분 (리스너에 등록된 이름과 일치해야 합니다)"]
    if "timeout" in lowered or "dpy-4011" in lowered:
        return ["ORACLE_CALL_TIMEOUT_SEC", "네트워크 지연 또는 DB 부하 상태"]
    return ["ORACLE_DSN", "ORACLE_USER", "ORACLE_PASSWORD", "ORACLE_CALL_TIMEOUT_SEC"]


async def run() -> int:
    """진단을 수행하고 종료 코드를 돌려준다.

    :return: 성공이면 0, 실패면 1
    """
    print_header("Oracle 연결 진단")

    missing = settings.missing_required("oracle")
    if missing:
        print_missing_required(missing)
        return 1
    print_ok(f"필수 환경변수 확인 (계정: {settings.ORACLE_USER}, DSN: {mask_dsn(settings.ORACLE_DSN)})")

    # --- 커넥션 풀 ---------------------------------------------------------------
    try:
        await init_pool()
    except AppError as exc:
        print_fail(f"커넥션 풀 생성 실패 — {exc.message}")
        print_info(exc.detail or "")
        print_hint(["ORACLE_USER", "ORACLE_PASSWORD", "ORACLE_DSN", "ORACLE_POOL_MIN", "ORACLE_POOL_MAX"])
        return 1
    print_ok(f"커넥션 풀 생성 (min={settings.ORACLE_POOL_MIN}, max={settings.ORACLE_POOL_MAX})")
    print_info("thin mode 풀은 이 시점에 접속하지 않습니다. 실제 접속은 다음 단계에서 확인됩니다.")

    try:
        # --- 기본 조회 -----------------------------------------------------------
        # 실제 네트워크 접속과 인증이 여기서 처음 일어난다.
        try:
            result = await execute_select("SELECT 1 FROM DUAL")
        except AppError as exc:
            print_fail(f"접속 또는 기본 조회 실패 — {exc.message}")
            print_info(exc.detail or "")
            print_hint(_oracle_failure_hints(exc.detail or ""))
            return 1
        print_ok(f"기본 조회 확인 (SELECT 1 FROM DUAL → {result.row_count}건)")

        # --- FAIL_ALARM 접근 ----------------------------------------------------
        alarm_missing = settings.missing_required("alarm")
        if alarm_missing:
            print_warn("FAIL_ALARM 컬럼 매핑 환경변수가 비어 있어 테이블 접근 검증을 건너뜁니다.")
            print_hint(alarm_missing)
            return 0

        columns = ", ".join(
            [
                settings.ALARM_COL_OWNER,
                settings.ALARM_COL_CLASS,
                settings.ALARM_COL_FUNCTION,
                settings.ALARM_COL_FAIL_CODE,
                settings.ALARM_COL_OCCUR_TIME,
            ]
        )
        probe = f"SELECT {columns} FROM {settings.ALARM_TABLE} WHERE ROWNUM <= 1"
        try:
            alarm_result = await execute_select(probe)
        except AppError as exc:
            print_fail(f"{settings.ALARM_TABLE} 접근 실패 — {exc.message}")
            print_info(exc.detail or "")
            print_hint(
                [
                    "ALARM_TABLE (스키마 접두가 필요할 수 있습니다)",
                    "ALARM_COL_OWNER / ALARM_COL_CLASS / ALARM_COL_FUNCTION",
                    "ALARM_COL_FAIL_CODE / ALARM_COL_OCCUR_TIME",
                    'ALARM_COL_FUNCTION 은 큰따옴표를 포함해야 합니다 → \'"FUNCTION"\'',
                ]
            )
            return 1
        print_ok(
            f"{settings.ALARM_TABLE} 접근 가능 (컬럼 {len(alarm_result.columns)}개, "
            f"샘플 {alarm_result.row_count}건)"
        )
        print_info(f"확인된 컬럼: {', '.join(alarm_result.columns)}")
        return 0
    finally:
        await close_pool()


def main() -> None:
    """스크립트 진입점."""
    try:
        code = asyncio.run(run())
    except KeyboardInterrupt:
        print_fail("사용자가 중단했습니다.")
        code = 1
    print()
    print("진단 결과: " + ("정상" if code == 0 else "문제 있음"))
    sys.exit(code)


if __name__ == "__main__":
    main()
