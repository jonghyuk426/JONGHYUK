"""사내 LLM 연결 진단 스크립트 (LB-040).

확인 항목
    1. 필수 환경변수가 채워졌는지
    2. 기본 대화 호출이 되는지 (``LLM_RESULT_KEY`` 로 결과가 파싱되는지)
    3. **Tool Calling 규격이 예상대로 동작하는지** (SPEC §17 T1 — 가장 불확실한 항목)

Tool Calling 응답이 예상과 다르면 **응답 원문을 그대로 보여준다.**
어떤 환경변수(``LLM_TOOLS_KEY`` / ``LLM_TOOL_CALLS_KEY``)를 고쳐야 하는지 판단할 수 있어야 하기
때문이다. 단, 원문은 마스킹을 거쳐 출력하며 API 키는 절대 노출하지 않는다.

사용법::

    python scripts/check_llm.py
"""

from __future__ import annotations

import json
import sys

import httpx
from _common import (  # noqa: E402
    print_fail,
    print_header,
    print_hint,
    print_info,
    print_missing_required,
    print_ok,
    print_warn,
)
from langchain_core.messages import HumanMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from app.config import settings  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.llm.inhouse_chat import build_chat_model, format_tools_for_inhouse  # noqa: E402
from app.utils.trace_logger import mask_text  # noqa: E402

#: 응답 원문을 보여줄 최대 길이
_RAW_PREVIEW_CHARS: int = 2000


@tool("echo_probe")
def echo_probe(message: str) -> str:
    """진단용 도구. 전달받은 message 를 그대로 돌려준다."""
    return message


def _post_raw(payload: dict) -> httpx.Response:
    """원문 확인용으로 사내 LLM 에 직접 POST 한다."""
    headers = {
        "Content-Type": "application/json",
        settings.LLM_AUTH_HEADER: settings.llm_auth_header_value,
    }
    with httpx.Client(
        timeout=httpx.Timeout(settings.LLM_TIMEOUT_SEC),
        verify=settings.LLM_VERIFY_SSL,
    ) as client:
        return client.post(settings.LLM_URL, json=payload, headers=headers)


def _print_raw(response: httpx.Response) -> None:
    """응답 원문을 마스킹해 출력한다."""
    print_info("---- 응답 원문 (마스킹 적용) ----")
    text = mask_text(response.text[:_RAW_PREVIEW_CHARS])
    for line in text.splitlines() or [""]:
        print(f"       {line}")
    if len(response.text) > _RAW_PREVIEW_CHARS:
        print("       ... (이하 생략)")
    print_info("--------------------------------")


def run() -> int:
    """진단을 수행하고 종료 코드를 돌려준다.

    :return: 성공이면 0, 실패면 1
    """
    print_header("사내 LLM 연결 진단")

    missing = settings.missing_required("llm")
    if missing:
        print_missing_required(missing)
        return 1
    print_ok(f"필수 환경변수 확인 (URL: {settings.LLM_URL}, 모델: {settings.LLM_MODEL})")
    print_info(
        f"인증 헤더: {settings.LLM_AUTH_HEADER} / 메시지 필드: {settings.LLM_MESSAGES_KEY} / "
        f"결과 필드: {settings.LLM_RESULT_KEY}"
    )

    model = build_chat_model()

    # --- 1. 기본 대화 호출 --------------------------------------------------------
    try:
        answer = model.invoke([HumanMessage(content="'연결 확인'이라고만 답해 주세요.")])
    except AppError as exc:
        print_fail(f"기본 호출 실패 — {exc.message}")
        print_info(exc.detail or "")
        print_hint(
            [
                "LLM_URL (엔드포인트 전체 경로가 맞는지)",
                "LLM_API_KEY / LLM_AUTH_HEADER / LLM_AUTH_PREFIX",
                "LLM_RESULT_KEY (응답의 결과 필드명이 맞는지)",
                "LLM_VERIFY_SSL / LLM_TIMEOUT_SEC",
            ]
        )
        return 1
    except Exception as exc:  # 예상 밖 예외도 삼키지 않고 원인을 보여준다
        print_fail(f"기본 호출 중 예상하지 못한 오류 — {mask_text(str(exc))}")
        return 1

    print_ok(f"기본 호출 성공 (응답 {len(str(answer.content))}자)")
    print_info(f"응답 내용: {mask_text(str(answer.content))[:200]}")

    # --- 2. Tool Calling 규격 -----------------------------------------------------
    print()
    print_info("Tool Calling 규격을 확인합니다 (SPEC §17 T1 — 사내 규격 미확정 항목)")
    formatted = format_tools_for_inhouse([echo_probe])
    print_info(f"요청에 실을 tools 필드명: {settings.LLM_TOOLS_KEY}")
    print_info(f"전달할 tool 스키마: {json.dumps(formatted, ensure_ascii=False)}")

    payload = {
        settings.LLM_MESSAGES_KEY: [
            {
                "role": "user",
                "content": "echo_probe 도구를 message='hello' 인자로 반드시 호출해 주세요.",
            }
        ],
        "model": settings.LLM_MODEL,
        "temperature": settings.LLM_TEMPERATURE,
        "max_tokens": settings.LLM_MAX_TOKENS,
        settings.LLM_TOOLS_KEY: formatted,
    }

    try:
        response = _post_raw(payload)
    except httpx.HTTPError as exc:
        print_fail(f"Tool Calling 호출 실패 — {mask_text(str(exc))}")
        print_hint(["LLM_URL", "LLM_TIMEOUT_SEC", "LLM_VERIFY_SSL"])
        return 1

    if response.status_code >= 400:
        print_fail(f"Tool Calling 호출이 HTTP {response.status_code} 로 거부되었습니다.")
        _print_raw(response)
        print_hint(
            [
                f"LLM_TOOLS_KEY (현재 값: {settings.LLM_TOOLS_KEY}) — 사내 규격의 필드명이 다를 수 있습니다",
                "tool 스키마 형태가 다르면 app/llm/inhouse_chat.py 의 "
                "format_tools_for_inhouse() 를 수정하십시오",
            ]
        )
        return 1

    try:
        body = response.json()
    except ValueError:
        print_fail("Tool Calling 응답을 JSON 으로 해석하지 못했습니다.")
        _print_raw(response)
        return 1

    from app.llm.inhouse_chat import parse_tool_calls  # noqa: PLC0415 — 진단 목적 지연 import

    calls = parse_tool_calls(body)
    if calls:
        print_ok(f"Tool Calling 규격 확인 (감지된 호출 {len(calls)}건: {calls[0]['name']})")
        print_info(f"파싱된 인자: {json.dumps(calls[0]['args'], ensure_ascii=False)}")
        return 0

    print_warn("응답에서 tool 호출을 찾지 못했습니다.")
    print_info(f"현재 LLM_TOOL_CALLS_KEY = {settings.LLM_TOOL_CALLS_KEY}")
    print_info(f"응답 최상위 키 목록: {list(body.keys()) if isinstance(body, dict) else type(body).__name__}")
    _print_raw(response)
    print_hint(
        [
            "LLM_TOOL_CALLS_KEY — 위 응답 원문에서 tool 호출이 담긴 실제 필드명으로 바꾸십시오",
            "LLM_TOOLS_KEY — 요청 필드명이 맞는지 확인하십시오",
            "구조 자체가 다르면 app/llm/inhouse_chat.py 의 parse_tool_calls() 를 수정하십시오",
        ]
    )
    print()
    print_warn("모델이 단순히 도구를 호출하지 않기로 판단했을 수도 있습니다. 원문을 함께 확인하십시오.")
    return 1


def main() -> None:
    """스크립트 진입점."""
    try:
        code = run()
    except KeyboardInterrupt:
        print_fail("사용자가 중단했습니다.")
        code = 1
    print()
    print("진단 결과: " + ("정상" if code == 0 else "문제 있음 또는 확인 필요"))
    sys.exit(code)


if __name__ == "__main__":
    main()
