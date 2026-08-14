"""GHES 연결 진단 스크립트 (LB-039).

확인 항목
    1. 필수 환경변수가 채워졌는지
    2. PAT 인증이 되는지 (HTTP 401 → 토큰 문제)
    3. 저장소에 접근되는지 (HTTP 404 → ORG / REPO_PREFIX / 브랜치 문제)
    4. Trees API 로 ``.java`` 파일 목록을 받을 수 있는지 (``truncated`` 여부 포함)
    5. Contents/Blobs API 로 파일 본문을 받아 디코딩할 수 있는지

사용법::

    python scripts/check_github.py            # OWNER 없이 인증만 확인
    python scripts/check_github.py TRACK      # OWNER=TRACK 으로 저장소까지 확인

토큰 값은 어떤 경우에도 출력하지 않는다.
"""

from __future__ import annotations

import asyncio
import sys

from _common import (  # noqa: E402
    print_fail,
    print_header,
    print_hint,
    print_info,
    print_missing_required,
    print_ok,
    print_warn,
)

from app.clients.github_client import github_client  # noqa: E402
from app.config import settings  # noqa: E402
from app.errors import AppError  # noqa: E402


async def run(owner: str | None) -> int:
    """진단을 수행하고 종료 코드를 돌려준다.

    :param owner: FAIL_ALARM 의 OWNER 값. 주면 저장소 접근까지 확인한다
    :return: 성공이면 0, 실패면 1
    """
    print_header("GHES 연결 진단")

    missing = settings.missing_required("github")
    if missing:
        print_missing_required(missing)
        return 1
    print_ok(f"필수 환경변수 확인 (API base: {settings.GITHUB_API_BASE}, org: {settings.GITHUB_ORG})")
    print_info(f"브랜치: {settings.GITHUB_BRANCH} / SSL 검증: {settings.GITHUB_VERIFY_SSL}")

    try:
        # --- 인증 -----------------------------------------------------------------
        try:
            payload = await github_client._get_json("/user")  # noqa: SLF001 — 진단 목적
        except AppError as exc:
            print_fail(f"인증 실패 — {exc.message}")
            print_info(exc.detail or "")
            if "401" in (exc.detail or ""):
                print_hint(["GITHUB_TOKEN (만료 또는 오타 여부)"])
            elif "403" in (exc.detail or ""):
                print_hint(["GITHUB_TOKEN 의 repo read 권한"])
            else:
                print_hint(["GITHUB_API_BASE (끝에 /api/v3 가 붙어 있는지)", "GITHUB_VERIFY_SSL"])
            return 1
        print_ok(f"PAT 인증 성공 (계정: {payload.get('login', '알 수 없음')})")

        if not owner:
            print_warn("OWNER 인자를 주지 않아 저장소 접근 검증을 건너뜁니다.")
            print_info("예: python scripts/check_github.py TRACK")
            return 0

        # --- 저장소 접근 -----------------------------------------------------------
        repo = settings.build_repo_name(owner)
        print_info(f"확인할 저장소: {settings.GITHUB_ORG}/{repo} (= REPO_PREFIX + '{owner}')")

        try:
            entries = await github_client.list_java_files(repo, use_cache=False)
        except AppError as exc:
            print_fail(f"저장소 파일 목록 조회 실패 — {exc.message}")
            print_info(exc.detail or "")
            if "404" in (exc.detail or ""):
                print_hint(
                    [
                        "GITHUB_ORG (조직/계정명)",
                        f"GITHUB_REPO_PREFIX (현재 조합 결과: {repo})",
                        "GITHUB_BRANCH (해당 브랜치가 실제로 있는지)",
                    ]
                )
            elif "truncated" in exc.message:
                print_hint(["저장소가 너무 커서 Trees API 로 전체 목록을 받을 수 없습니다"])
            else:
                print_hint(["GITHUB_TIMEOUT_SEC", "GITHUB_VERIFY_SSL"])
            return 1
        print_ok(f"저장소 접근 성공 (.java 파일 {len(entries)}건)")

        if len(entries) > settings.GITHUB_MAX_GREP_FILES:
            print_warn(
                f"파일 수가 GITHUB_MAX_GREP_FILES({settings.GITHUB_MAX_GREP_FILES})를 넘습니다. "
                "keyword 검색 시 앞부분만 검사됩니다."
            )

        if not entries:
            print_warn(".java 파일이 0건입니다. 브랜치 또는 저장소를 다시 확인하십시오.")
            return 0

        # --- 파일 본문 조회 --------------------------------------------------------
        sample = entries[0]
        try:
            source = await github_client.get_file_content(repo, sample.path, sample.sha)
        except AppError as exc:
            print_fail(f"파일 본문 조회 실패 — {exc.message}")
            print_info(exc.detail or "")
            print_hint(["GITHUB_TOKEN 의 contents 읽기 권한", "GITHUB_BRANCH"])
            return 1
        print_ok(f"파일 본문 조회 성공 ({sample.path}, {len(source):,}자)")
        return 0
    finally:
        await github_client.aclose()


def main() -> None:
    """스크립트 진입점."""
    owner = sys.argv[1] if len(sys.argv) > 1 else None
    try:
        code = asyncio.run(run(owner))
    except KeyboardInterrupt:
        print_fail("사용자가 중단했습니다.")
        code = 1
    print()
    print("진단 결과: " + ("정상" if code == 0 else "문제 있음"))
    sys.exit(code)


if __name__ == "__main__":
    main()
