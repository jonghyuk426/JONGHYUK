"""Agent 생성·실행·타임아웃 제어·응답 파싱 (SPEC.md §15, §16.3).

책임
    1. 사내 LLM 래퍼에 Tool 5종을 bind 해 LangGraph ReAct Agent 를 만든다 (LB-032)
    2. 전체 실행을 ``AGENT_TIMEOUT_SEC`` 로 감싸고, 중단되어도 로그를 flush 한다 (LB-033)
    3. LLM 최종 응답을 JSON 으로 파싱하고, 실패하면 **정확히 1회만** 포맷 교정을
       재요청한다 (LB-034)

지켜야 할 것
    - 반복 상한은 ``settings.AGENT_MAX_ITERATIONS`` 에서 가져온다. 초과 시 ``E502_MAX_ITERATION``.
    - 재요청은 1회만. 무한 재시도 금지. 최종 실패는 ``E460_LLM_ERROR``.
    - 타임아웃·예외로 중단되어도 ``try/finally`` 로 로그를 반드시 남긴다 (CLAUDE.md R9).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Sequence

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool
from langgraph.errors import GraphRecursionError
from langgraph.prebuilt import create_react_agent

from app.agent.prompts import (
    FORMAT_RETRY,
    SOURCE_NOT_FOUND_TOKEN,
    SYSTEM_PROMPT,
    build_user_message,
)
from app.config import settings
from app.errors import (
    AgentTimeoutError,
    AppError,
    LlmError,
    MaxIterationError,
    SourceNotFoundError,
)
from app.llm.inhouse_chat import build_chat_model
from app.schemas import AgentAnswer, ExplainRequest
from app.tools.alarm_tool import lookup_fail_location
from app.tools.dict_tool import lookup_table_dictionary
from app.tools.query_tool import run_select
from app.tools.source_tool import find_source_file, read_source
from app.utils.trace_logger import TraceLogger

#: Agent 에 등록하는 Tool 5종 (SPEC §10)
AGENT_TOOLS: tuple[BaseTool, ...] = (
    lookup_fail_location,
    find_source_file,
    read_source,
    run_select,
    lookup_table_dictionary,
)

#: 코드펜스 제거용 정규식. ```json ... ``` 형태를 벗겨낸다 (SPEC §16.3 A2)
_CODE_FENCE_PATTERN = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)

#: 산문 속에서 JSON 객체만 골라내기 위한 정규식 (가장 바깥 중괄호 쌍)
_JSON_OBJECT_PATTERN = re.compile(r"\{.*\}", re.DOTALL)


def build_agent() -> Any:
    """Tool 5종이 등록된 LangGraph ReAct Agent 를 만든다.

    ``create_react_agent`` 가 내부적으로 ``model.bind_tools(tools)`` 를 호출하므로,
    사내 LLM 래퍼의 ``bind_tools`` 구현이 반드시 있어야 한다 (SPEC §12.3).

    .. note::
        ``langgraph.prebuilt.create_react_agent`` 는 LangGraph 2.0 에서 제거될 예정이며
        ``langchain.agents.create_agent`` 로 이관된다. 현재는 ``langgraph<2.0`` 으로
        상한을 걸어 두었다. 상한을 올릴 때 이 함수만 바꾸면 된다.

    :return: 컴파일된 Agent 그래프
    """
    model = build_chat_model()
    return create_react_agent(model, list(AGENT_TOOLS), prompt=SYSTEM_PROMPT)


def recursion_limit() -> int:
    """``AGENT_MAX_ITERATIONS`` 를 LangGraph 의 recursion_limit 으로 환산한다.

    ReAct 그래프는 Tool 을 1회 사용할 때마다 ``agent`` 와 ``tools`` 두 노드를 거친다.
    따라서 ``2 * 반복 상한 + 1``(마지막 응답 생성분)을 상한으로 잡는다.

    :return: LangGraph 에 넘길 recursion_limit
    """
    return max(2, settings.AGENT_MAX_ITERATIONS) * 2 + 1


# ======================================================================================
# 응답 파싱
# ======================================================================================
def strip_code_fence(text: str) -> str:
    """응답을 감싼 코드펜스를 제거한다 (SPEC §16.3 A2).

    :param text: LLM 원문 응답
    :return: 코드펜스가 제거된 문자열
    """
    match = _CODE_FENCE_PATTERN.match(text.strip())
    return match.group(1).strip() if match else text.strip()


def parse_answer(text: str) -> AgentAnswer | None:
    """LLM 응답 문자열을 :class:`~app.schemas.AgentAnswer` 로 파싱한다.

    ① 코드펜스 제거 → ② JSON 파싱 → ③ 실패하면 문자열 안의 가장 바깥 중괄호 쌍만
    골라 다시 파싱 → ④ ``summary``/``detail`` 키 존재와 비어 있지 않음을 검증한다.

    :param text: LLM 원문 응답
    :return: 파싱·검증에 성공하면 :class:`AgentAnswer`, 실패하면 ``None``
    """
    if not text or not text.strip():
        return None

    candidates: list[str] = []
    stripped = strip_code_fence(text)
    candidates.append(stripped)

    embedded = _JSON_OBJECT_PATTERN.search(stripped)
    if embedded and embedded.group(0) != stripped:
        candidates.append(embedded.group(0))

    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        try:
            return AgentAnswer(**payload)
        except Exception:
            # 키가 없거나 값이 비어 있는 경우. 다음 후보로 넘어간다.
            continue
    return None


def _final_text(messages: Sequence[BaseMessage]) -> str:
    """Agent 실행 결과에서 마지막 AI 응답 텍스트를 꺼낸다."""
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            content = message.content
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    block if isinstance(block, str) else str(block.get("text", ""))
                    for block in content
                )
    return ""


def _is_source_not_found(text: str) -> bool:
    """Agent 가 '소스를 찾지 못했다'는 표식만 돌려줬는지 확인한다.

    프롬프트가 지시한 표식(:data:`SOURCE_NOT_FOUND_TOKEN`)이 짧은 응답 전체를
    차지할 때만 인정한다. 설명문 안에 우연히 섞인 경우를 실패로 오인하지 않기 위함이다.
    """
    normalized = strip_code_fence(text).strip().strip('"').strip()
    return normalized.upper() == SOURCE_NOT_FOUND_TOKEN


# ======================================================================================
# 실행
# ======================================================================================
async def _retry_format(
    messages: Sequence[BaseMessage],
    trace: TraceLogger,
) -> AgentAnswer:
    """포맷 교정을 **1회만** 재요청한다 (SPEC §16.3 A1).

    Tool 을 bind 하지 않은 원본 모델을 직접 호출한다. 재요청 과정에서 도구가 추가로
    호출되어 반복 상한과 타임아웃을 잠식하는 것을 막기 위함이다.

    :param messages: 지금까지의 대화 이력
    :param trace: 요청 추적 로거
    :return: 파싱에 성공한 :class:`AgentAnswer`
    :raises LlmError: 재요청 후에도 파싱에 실패한 경우 (``E460_LLM_ERROR``)
    """
    trace.log_note("재요청", "LLM 응답을 JSON 으로 해석하지 못해 포맷 교정을 1회 재요청합니다")

    model = build_chat_model()
    retry_messages = list(messages) + [HumanMessage(content=FORMAT_RETRY)]
    response = await model.ainvoke(retry_messages)
    text = response.content if isinstance(response.content, str) else str(response.content)

    answer = parse_answer(text)
    if answer is None:
        trace.log_llm_raw("JSON 파싱 실패 — 재요청 응답 원문", text)
        raise LlmError(
            "LLM 응답을 JSON 으로 파싱하지 못했습니다 (포맷 교정 재요청 후에도 실패)",
            detail=f"응답 앞부분={text[:200]}",
        )
    return answer


async def _run_agent(request: ExplainRequest, trace: TraceLogger) -> AgentAnswer:
    """Agent 를 실행하고 최종 응답을 파싱한다. (타임아웃 래핑 안쪽에서 동작)

    :param request: 설명 생성 요청
    :param trace: 요청 추적 로거
    :return: 파싱된 :class:`AgentAnswer`
    """
    agent = build_agent()
    initial: list[BaseMessage] = [HumanMessage(content=build_user_message(request))]

    try:
        state = await agent.ainvoke(
            {"messages": initial},
            config={"recursion_limit": recursion_limit()},
        )
    except GraphRecursionError as exc:
        raise MaxIterationError(
            f"Tool 호출이 상한({settings.AGENT_MAX_ITERATIONS}회)을 초과했습니다",
            detail=f"도구 호출 {trace.tool_call_count}회 기록됨",
        ) from exc

    messages: list[BaseMessage] = list(state.get("messages", []))
    text = _final_text(messages)

    if _is_source_not_found(text):
        raise SourceNotFoundError(
            "Agent 가 관련 소스를 찾지 못했다고 응답했습니다",
            detail="클래스명 탐색과 keyword grep 모두 매칭 실패",
        )

    answer = parse_answer(text)
    if answer is None:
        trace.log_llm_raw("JSON 파싱 실패 — 원문", text)
        # 시스템 프롬프트를 유지한 채 대화 이력을 넘겨 재요청한다.
        answer = await _retry_format([SystemMessage(content=SYSTEM_PROMPT), *messages], trace)

    trace.log_llm_answer(answer.summary, answer.detail)
    return answer


async def run_explain(request: ExplainRequest, trace: TraceLogger) -> AgentAnswer:
    """설명 생성 전체 과정을 실행한다.

    실행 전체를 ``asyncio.wait_for`` 로 감싸 ``AGENT_TIMEOUT_SEC`` 를 강제한다.
    하위 타임아웃(LLM 30초, GitHub 20초, Oracle 10초)의 합이 이 값을 넘을 수 있으나,
    상위에서 강제 중단하므로 안전하다 (SPEC §15).

    :param request: 설명 생성 요청
    :param trace: 요청 추적 로거
    :return: 파싱된 :class:`AgentAnswer`
    :raises AgentTimeoutError: 전체 타임아웃 초과 (``E501_TIMEOUT``)
    :raises AppError: 하위 계층에서 올라온 도메인 예외
    """
    try:
        return await asyncio.wait_for(
            _run_agent(request, trace),
            timeout=settings.AGENT_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError as exc:
        raise AgentTimeoutError(
            f"분석이 전체 타임아웃({settings.AGENT_TIMEOUT_SEC}초)을 초과했습니다",
            detail=f"도구 호출 {trace.tool_call_count}회 진행 후 중단",
        ) from exc
    except AppError:
        # 이미 분류된 도메인 예외는 그대로 올려 보낸다 (routes 에서 에러 코드로 매핑).
        raise
    finally:
        # 타임아웃이든 예외든, 그때까지 쌓인 추적 로그를 반드시 파일에 남긴다.
        # 로그가 유실되는 상황이 곧 추적이 가장 필요한 상황이다.
        trace.flush()


__all__ = [
    "AGENT_TOOLS",
    "build_agent",
    "recursion_limit",
    "strip_code_fence",
    "parse_answer",
    "run_explain",
]
