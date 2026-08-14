"""사내 LLM 용 LangChain ChatModel 래퍼 (SPEC.md §12).

사내 LLM 은 **OpenAI 호환 규격이 아니다.** 따라서 ``ChatOpenAI`` 를 쓸 수 없고,
``BaseChatModel`` 을 상속해 직접 구현한다.

확인된 규격 (SPEC §12.2)
    - 요청: ``{"messages": [{"role": "user", "content": "..."}], ...}``
    - 응답: 결과가 ``result`` 필드에 담김
    - Tool Use: 지원함 (Function Calling 가능)

.. warning::
    **Tool Calling 의 정확한 요청/응답 JSON 형태는 미확정이다 (SPEC §17 T1).**
    필드명은 전부 환경변수(``LLM_MESSAGES_KEY``, ``LLM_RESULT_KEY``, ``LLM_TOOLS_KEY``,
    ``LLM_TOOL_CALLS_KEY``)로 뺐고, 응답 파싱은 여러 형태를 폭넓게 받아들이도록 구현했다.
    **사내에 이미 LangChain 에이전트 운영 사례가 있다면 그 래퍼 코드를 우선 재사용하는 것이
    가장 안전하다.** 스키마 자체가 다르면 :func:`format_tools_for_inhouse` 와
    :func:`parse_tool_calls` 두 함수만 고치면 된다.

API 키는 로그·예외 메시지에 절대 노출되지 않는다. 모든 예외 메시지는 마스킹을 거친다.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence

import httpx
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models import LanguageModelInput
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field

from app.config import settings
from app.errors import LlmError
from app.utils.trace_logger import mask_text

#: 응답에서 본문 텍스트가 담길 수 있는 필드명 후보 (규격 미확정 대비)
TEXT_FIELD_CANDIDATES: tuple[str, ...] = ("content", "text", "answer", "output", "message")

#: 응답에서 tool 호출 인자가 담길 수 있는 필드명 후보
TOOL_ARGS_CANDIDATES: tuple[str, ...] = ("arguments", "args", "parameters", "input")

#: 응답에서 tool 이름이 담길 수 있는 필드명 후보
TOOL_NAME_CANDIDATES: tuple[str, ...] = ("name", "tool_name", "function_name")


# ======================================================================================
# 메시지 / 스키마 변환
# ======================================================================================
def to_inhouse_role(message: BaseMessage) -> str:
    """LangChain 메시지 타입을 사내 규격 role 문자열로 바꾼다."""
    if isinstance(message, SystemMessage):
        return "system"
    if isinstance(message, HumanMessage):
        return "user"
    if isinstance(message, AIMessage):
        return "assistant"
    if isinstance(message, ToolMessage):
        return "tool"
    return "user"


def _content_to_text(content: Any) -> str:
    """LangChain 메시지 content(문자열 또는 블록 리스트)를 평문으로 만든다."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)


def convert_messages(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """LangChain ``BaseMessage[]`` 를 사내 규격 ``messages[]`` 로 변환한다 (SPEC §12.3).

    - ``AIMessage`` 가 tool 호출을 담고 있으면 ``LLM_TOOL_CALLS_KEY`` 필드로 함께 실어 보낸다.
    - ``ToolMessage`` 는 role ``tool`` 로 보내고 ``tool_call_id`` 를 유지한다.
      (모델이 어떤 호출에 대한 결과인지 짝지을 수 있어야 한다)

    :param messages: LangChain 메시지 목록
    :return: 사내 규격 메시지 딕셔너리 목록
    """
    converted: list[dict[str, Any]] = []
    for message in messages:
        payload: dict[str, Any] = {
            "role": to_inhouse_role(message),
            "content": _content_to_text(message.content),
        }

        if isinstance(message, AIMessage) and message.tool_calls:
            payload[settings.LLM_TOOL_CALLS_KEY] = [
                {
                    "id": call.get("id") or str(uuid.uuid4()),
                    "type": "function",
                    "function": {
                        "name": call.get("name", ""),
                        "arguments": json.dumps(call.get("args", {}), ensure_ascii=False),
                    },
                }
                for call in message.tool_calls
            ]

        if isinstance(message, ToolMessage):
            payload["tool_call_id"] = message.tool_call_id
            if message.name:
                payload["name"] = message.name

        converted.append(payload)
    return converted


def format_tools_for_inhouse(tools: Sequence[Any]) -> list[dict[str, Any]]:
    """LangChain Tool 스키마를 사내 규격 tools 배열로 변환한다.

    현재는 OpenAI 함수 호출 스키마
    (``{"type": "function", "function": {"name", "description", "parameters"}}``)를
    그대로 전달한다고 **가정**한다 (SPEC §17 T1).
    사내 규격이 다르면 **이 함수 하나만** 고치면 된다.

    :param tools: LangChain Tool / Pydantic 모델 / 함수 / dict
    :return: 사내 규격 tools 배열
    """
    return [convert_to_openai_tool(tool) for tool in tools]


# ======================================================================================
# 응답 파싱
# ======================================================================================
def _dig(payload: Any, keys: Sequence[str]) -> Any:
    """매핑에서 후보 키 중 처음 발견되는 값을 돌려준다."""
    if not isinstance(payload, Mapping):
        return None
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return None


def extract_text(payload: Mapping[str, Any]) -> str:
    """응답 body 에서 최종 텍스트를 꺼낸다.

    ``LLM_RESULT_KEY`` 필드가 문자열이면 그대로 쓰고, 딕셔너리면
    ``content``/``text``/``message.content`` 순으로 파고든다.

    :param payload: 응답 JSON
    :return: 추출된 텍스트. 없으면 빈 문자열
    """
    result = payload.get(settings.LLM_RESULT_KEY, None)
    if result is None:
        result = _dig(payload, TEXT_FIELD_CANDIDATES)

    if isinstance(result, str):
        return result
    if isinstance(result, Mapping):
        nested = _dig(result, TEXT_FIELD_CANDIDATES)
        if isinstance(nested, str):
            return nested
        if isinstance(nested, Mapping):
            inner = _dig(nested, TEXT_FIELD_CANDIDATES)
            if isinstance(inner, str):
                return inner
        return ""
    if isinstance(result, Sequence) and not isinstance(result, (str, bytes)):
        parts: list[str] = []
        for item in result:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                nested = _dig(item, TEXT_FIELD_CANDIDATES)
                if isinstance(nested, str):
                    parts.append(nested)
        return "".join(parts)
    return "" if result is None else str(result)


def _parse_arguments(raw: Any) -> dict[str, Any]:
    """tool 호출 인자를 딕셔너리로 정규화한다.

    JSON 문자열로 오는 경우와 이미 객체로 오는 경우를 모두 받아들인다.
    """
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            # 인자를 해석하지 못하면 원문을 그대로 넘겨 Agent 가 판단하게 한다.
            return {"_raw": text}
        return parsed if isinstance(parsed, dict) else {"_raw": text}
    return {}


def parse_tool_calls(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """응답에서 tool 호출 목록을 꺼내 LangChain 형식으로 매핑한다 (SPEC §12.3).

    다음 위치를 순서대로 뒤진다 (규격 미확정 대비 — SPEC §17 T1).

    1. ``payload[LLM_TOOL_CALLS_KEY]``
    2. ``payload[LLM_RESULT_KEY][LLM_TOOL_CALLS_KEY]``
    3. ``payload[LLM_RESULT_KEY]["message"][LLM_TOOL_CALLS_KEY]``

    :param payload: 응답 JSON
    :return: ``[{"name", "args", "id"}, ...]`` 형태의 LangChain tool_calls
    """
    key = settings.LLM_TOOL_CALLS_KEY
    raw_calls = payload.get(key)

    if raw_calls is None:
        result = payload.get(settings.LLM_RESULT_KEY)
        if isinstance(result, Mapping):
            raw_calls = result.get(key)
            if raw_calls is None:
                message = result.get("message")
                if isinstance(message, Mapping):
                    raw_calls = message.get(key)

    if not raw_calls or not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        return []

    calls: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        # OpenAI 형태: {"id", "function": {"name", "arguments"}}
        function = item.get("function")
        if isinstance(function, Mapping):
            name = _dig(function, TOOL_NAME_CANDIDATES)
            arguments = _dig(function, TOOL_ARGS_CANDIDATES)
        else:
            name = _dig(item, TOOL_NAME_CANDIDATES)
            arguments = _dig(item, TOOL_ARGS_CANDIDATES)

        if not name:
            continue
        calls.append(
            {
                "name": str(name),
                "args": _parse_arguments(arguments),
                "id": str(item.get("id") or uuid.uuid4()),
                "type": "tool_call",
            }
        )
    return calls


# ======================================================================================
# ChatModel
# ======================================================================================
class InhouseChatModel(BaseChatModel):
    """사내 LLM 을 LangChain 에서 사용할 수 있게 감싸는 ChatModel.

    ``bind_tools()`` 를 구현하지 않으면 Agent 가 아예 동작하지 않으므로 반드시 제공한다.
    """

    model_name: str = Field(default_factory=lambda: settings.LLM_MODEL)
    temperature: float = Field(default_factory=lambda: settings.LLM_TEMPERATURE)
    max_tokens: int = Field(default_factory=lambda: settings.LLM_MAX_TOKENS)
    timeout_sec: int = Field(default_factory=lambda: settings.LLM_TIMEOUT_SEC)

    @property
    def _llm_type(self) -> str:
        """LangChain 이 로깅/직렬화에 쓰는 모델 종류 식별자."""
        return "inhouse-chat"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        """모델 식별 파라미터. **API 키나 URL 을 포함하지 않는다.**"""
        return {
            "model_name": self.model_name,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }

    # ---------------------------------------------------------------- 요청 조립
    def _build_headers(self) -> dict[str, str]:
        """인증 헤더를 조립한다. **이 결과는 로그에 남기지 않는다.**"""
        return {
            "Content-Type": "application/json",
            settings.LLM_AUTH_HEADER: settings.llm_auth_header_value,
        }

    def _build_payload(
        self,
        messages: Sequence[BaseMessage],
        stop: list[str] | None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """사내 규격 요청 body 를 조립한다.

        :param messages: LangChain 메시지 목록
        :param stop: 정지 문자열 목록
        :param kwargs: ``bind_tools`` 로 바인딩된 ``tools`` 등 추가 인자
        :return: 요청 body 딕셔너리
        """
        payload: dict[str, Any] = {
            settings.LLM_MESSAGES_KEY: convert_messages(messages),
            "model": self.model_name,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if stop:
            payload["stop"] = stop

        tools = kwargs.get("tools")
        if tools:
            payload[settings.LLM_TOOLS_KEY] = tools
        tool_choice = kwargs.get("tool_choice")
        if tool_choice:
            payload["tool_choice"] = tool_choice
        return payload

    # ---------------------------------------------------------------- 응답 처리
    @staticmethod
    def _check_response(response: httpx.Response) -> Mapping[str, Any]:
        """HTTP 응답을 검사하고 JSON 을 돌려준다.

        :raises LlmError: 상태 코드가 오류이거나 JSON 파싱에 실패한 경우
        """
        if response.status_code >= 400:
            # 응답 본문에 요청 헤더가 되비쳐 오는 경우가 있으므로 마스킹 후 사용한다.
            body = mask_text(response.text[:500])
            raise LlmError(
                "사내 LLM 호출이 실패했습니다",
                detail=f"HTTP {response.status_code}, 응답={body}",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise LlmError(
                "사내 LLM 응답을 JSON 으로 해석하지 못했습니다",
                detail=f"응답 앞부분={mask_text(response.text[:200])}",
            ) from exc
        if not isinstance(payload, Mapping):
            raise LlmError(
                "사내 LLM 응답 형식이 예상과 다릅니다",
                detail=f"type={type(payload).__name__}",
            )
        return payload

    @staticmethod
    def _to_chat_result(payload: Mapping[str, Any]) -> ChatResult:
        """응답 JSON 을 LangChain ``ChatResult`` 로 변환한다."""
        text = extract_text(payload)
        tool_calls = parse_tool_calls(payload)

        if not text and not tool_calls:
            raise LlmError(
                "사내 LLM 응답에서 결과를 찾지 못했습니다. "
                f"LLM_RESULT_KEY({settings.LLM_RESULT_KEY}) 설정 확인 필요",
                detail=f"응답 키 목록={list(payload.keys())}",
            )

        message = AIMessage(content=text, tool_calls=tool_calls)
        return ChatResult(generations=[ChatGeneration(message=message)])

    # ---------------------------------------------------------------- 호출
    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """동기 호출. 진단 스크립트에서 주로 사용한다."""
        payload = self._build_payload(messages, stop, **kwargs)
        try:
            with httpx.Client(
                timeout=httpx.Timeout(self.timeout_sec),
                verify=settings.LLM_VERIFY_SSL,
            ) as client:
                response = client.post(settings.LLM_URL, json=payload, headers=self._build_headers())
        except httpx.TimeoutException as exc:
            raise LlmError(
                "사내 LLM 응답 시간이 초과되었습니다",
                detail=f"timeout={self.timeout_sec}초",
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                "사내 LLM 연결에 실패했습니다",
                detail=f"원인={mask_text(str(exc))}",
            ) from exc
        return self._to_chat_result(self._check_response(response))

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """비동기 호출. Agent 실행 경로가 사용한다."""
        payload = self._build_payload(messages, stop, **kwargs)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_sec),
                verify=settings.LLM_VERIFY_SSL,
            ) as client:
                response = await client.post(
                    settings.LLM_URL, json=payload, headers=self._build_headers()
                )
        except httpx.TimeoutException as exc:
            raise LlmError(
                "사내 LLM 응답 시간이 초과되었습니다",
                detail=f"timeout={self.timeout_sec}초",
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmError(
                "사내 LLM 연결에 실패했습니다",
                detail=f"원인={mask_text(str(exc))}",
            ) from exc
        return self._to_chat_result(self._check_response(response))

    # ---------------------------------------------------------------- Tool 바인딩
    def bind_tools(
        self,
        tools: Sequence[dict[str, Any] | type | Callable[..., Any] | BaseTool],
        *,
        tool_choice: str | Literal["auto", "none"] | None = None,
        **kwargs: Any,
    ) -> Runnable[LanguageModelInput, BaseMessage]:
        """Tool 스키마를 모델에 바인딩한다 (SPEC §12.3).

        **이 메서드가 없으면 Agent 가 동작하지 않는다.**

        :param tools: 바인딩할 Tool 목록
        :param tool_choice: 사내 규격이 지원하는 경우 전달할 tool 선택 힌트
        :return: tools 가 바인딩된 Runnable
        """
        formatted = format_tools_for_inhouse(tools)
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        return self.bind(tools=formatted, **kwargs)

    def _stream(self, *args: Any, **kwargs: Any) -> Iterator[ChatGeneration]:
        """스트리밍은 사용하지 않는다. 사내 규격이 확인되지 않아 구현하지 않는다."""
        raise NotImplementedError("사내 LLM 스트리밍 규격이 확인되지 않아 지원하지 않습니다")


def build_chat_model() -> InhouseChatModel:
    """설정을 반영한 ChatModel 인스턴스를 만든다."""
    return InhouseChatModel()


__all__ = [
    "InhouseChatModel",
    "build_chat_model",
    "convert_messages",
    "format_tools_for_inhouse",
    "extract_text",
    "parse_tool_calls",
]
