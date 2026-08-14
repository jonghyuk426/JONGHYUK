"""소스 탐색/조회 Tool 2종 — ``find_source_file`` / ``read_source`` (SPEC.md §10.2, §10.3).

설계 원칙 (SPEC §6.1)
    서버는 **후보를 찾아주는 역할**만 한다. 매칭이 여러 건이어도 임의로 좁히지 않고
    **전부 Agent 에게 전달**한다. 어느 것이 유력한지는 Agent 가 발생 시각·모듈·문맥으로 판단한다.
    서버 코드에 휴리스틱 필터를 넣지 않는다.
"""

from __future__ import annotations

import time

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.clients.github_client import TreeEntry, github_client
from app.config import settings
from app.schemas import MatchedLine, SourceFileMatch, SourceSnippet
from app.utils.java_extract import extract_code
from app.utils.trace_logger import get_current_trace

#: 한 파일에서 Agent 에게 보여줄 최대 매칭 줄 수.
#: 파일 자체는 전부 돌려주되, 줄 목록만 앞부분으로 제한해 컨텍스트 폭주를 막는다.
MAX_MATCHED_LINES_PER_FILE: int = 20


class FindSourceFileArgs(BaseModel):
    """``find_source_file`` 입력 스키마."""

    repo: str = Field(..., description="조회할 저장소명. lookup_fail_location 의 repo 값을 그대로 쓴다")
    class_name: str | None = Field(default=None, description="찾을 클래스명(패키지 미포함)")
    keyword: str | None = Field(
        default=None,
        description="소스 본문에서 찾을 고정 문자열. ID·숫자·날짜 등 가변 부분은 제외한다",
    )


class ReadSourceArgs(BaseModel):
    """``read_source`` 입력 스키마."""

    repo: str = Field(..., description="조회할 저장소명")
    path: str = Field(..., description="find_source_file 이 돌려준 파일 경로")
    function_name: str | None = Field(default=None, description="본문을 볼 메서드명")
    center_line: int | None = Field(
        default=None,
        description="코드가 길어 절단될 때 기준이 될 행 번호. 보통 키워드가 매칭된 행을 준다",
    )


async def _find_tree_entry(repo: str, path: str) -> TreeEntry | None:
    """저장소 파일 목록에서 경로가 일치하는 항목을 찾는다.

    Blobs API 폴백에 필요한 ``sha`` 를 얻기 위한 조회다.

    :param repo: 저장소명
    :param path: 저장소 기준 경로
    :return: 일치하는 :class:`~app.clients.github_client.TreeEntry` 또는 ``None``
    """
    normalized = path.strip().lstrip("/")
    for entry in await github_client.list_java_files(repo):
        if entry.path == normalized:
            return entry
    return None


async def find_source_file_impl(args: FindSourceFileArgs) -> tuple[list[SourceFileMatch], bool]:
    """클래스명/키워드로 소스 파일 후보를 찾는다.

    :param args: 조회 조건
    :return: ``(매칭 목록, grep 파일 수 상한 도달 여부)``
    """
    matches: list[SourceFileMatch] = []
    capped = False

    if args.class_name:
        for entry in await github_client.find_by_class_name(args.repo, args.class_name):
            matches.append(SourceFileMatch(path=entry.path, matched_lines=[], match_type="class_name"))

    if args.keyword:
        found, capped = await github_client.grep(args.repo, args.keyword)
        for entry, lines in found:
            matches.append(
                SourceFileMatch(
                    path=entry.path,
                    matched_lines=[
                        MatchedLine(line_no=line_no, text=text.strip())
                        for line_no, text in lines[:MAX_MATCHED_LINES_PER_FILE]
                    ],
                    match_type="keyword",
                )
            )

    return matches, capped


@tool("find_source_file", args_schema=FindSourceFileArgs)
async def find_source_file(
    repo: str,
    class_name: str | None = None,
    keyword: str | None = None,
) -> str:
    """저장소 안에서 대상 소스 파일의 경로를 찾는다.

    두 가지 방식을 지원하며, 둘 다 지정하면 두 결과를 모두 돌려준다.

    - class_name 을 주면 파일명이 ``{class_name}.java`` 인 파일을 찾는다.
      lookup_fail_location 이 class_name 을 돌려줬다면 이 방식을 먼저 쓴다.
    - keyword 를 주면 저장소의 모든 .java 파일 본문에서 그 문자열을 검색해
      매칭된 파일 경로와 행 번호를 돌려준다.
      class 정보가 없을 때 fail_comment 에서 **코드에 하드코딩되어 있을 법한 고정 문자열**만
      뽑아 keyword 로 넘긴다. Lot ID·설비 ID·숫자·날짜 같은 가변 부분은 반드시 제외한다.

    매칭이 여러 건이어도 서버는 임의로 좁히지 않고 전부 돌려준다.
    어느 것이 실제 발생 위치인지는 발생 시각·모듈명·문맥을 보고 직접 판단한다.
    매칭이 0건이면 다른 키워드로 다시 시도해 볼 수 있다.
    """
    trace = get_current_trace()
    seq = trace.next_tool_seq()
    started = time.perf_counter()
    args = FindSourceFileArgs(repo=repo, class_name=class_name, keyword=keyword)

    try:
        matches, capped = await find_source_file_impl(args)
    except Exception as exc:
        trace.log_tool_call(
            seq=seq,
            tool_name="find_source_file",
            korean_desc="소스 파일 탐색",
            args=args.model_dump(exclude_none=True),
            result=f"실패 — {getattr(exc, 'log_line', str(exc))}",
            elapsed_sec=time.perf_counter() - started,
        )
        raise

    elapsed = time.perf_counter() - started
    if not matches:
        trace.log_tool_call(
            seq=seq,
            tool_name="find_source_file",
            korean_desc="소스 파일 탐색",
            args=args.model_dump(exclude_none=True),
            result="0건 매칭",
            elapsed_sec=elapsed,
        )
        return (
            "0건 매칭 — 조건에 맞는 파일을 찾지 못했습니다.\n"
            "다른 고정 문자열을 keyword 로 다시 시도해 보십시오."
        )

    paths = ", ".join(match.path for match in matches[:5])
    trace.log_tool_call(
        seq=seq,
        tool_name="find_source_file",
        korean_desc="소스 파일 탐색",
        args=args.model_dump(exclude_none=True),
        result=f"{len(matches)}건 매칭 — {paths}" + (" 외" if len(matches) > 5 else ""),
        elapsed_sec=elapsed,
    )

    lines: list[str] = [f"총 {len(matches)}건 매칭"]
    if capped:
        lines.append(
            f"주의: 저장소 파일 수가 상한({settings.GITHUB_MAX_GREP_FILES}건)을 넘어 "
            "앞부분만 검색했습니다. 결과가 없으면 class_name 으로 다시 시도하십시오."
        )
    for index, match in enumerate(matches, start=1):
        lines.append(f"[{index}] path: {match.path} (매칭 방식: {match.match_type})")
        for matched in match.matched_lines:
            lines.append(f"    {matched.line_no}행: {matched.text}")
    return "\n".join(lines)


async def read_source_impl(args: ReadSourceArgs) -> SourceSnippet:
    """파일 본문을 받아 함수/클래스 범위로 잘라 돌려준다.

    :param args: 조회 조건
    :return: :class:`~app.schemas.SourceSnippet`
    """
    entry = await _find_tree_entry(args.repo, args.path)
    source = await github_client.get_file_content(
        args.repo,
        args.path.strip().lstrip("/"),
        entry.sha if entry else None,
    )
    # 파일명에서 클래스명을 유추해 두면, 메서드를 못 찾았을 때 클래스 추출로 자연스럽게 폴백된다.
    class_name = args.path.rsplit("/", 1)[-1].removesuffix(".java")
    extracted = extract_code(
        source,
        function_name=args.function_name,
        class_name=class_name,
        center_line=args.center_line,
    )
    return SourceSnippet(
        path=args.path,
        start_line=extracted.start_line,
        end_line=extracted.end_line,
        truncated=extracted.truncated,
        code=extracted.code,
    )


@tool("read_source", args_schema=ReadSourceArgs)
async def read_source(
    repo: str,
    path: str,
    function_name: str | None = None,
    center_line: int | None = None,
) -> str:
    """소스 파일의 특정 범위 본문을 읽는다.

    function_name 을 주면 그 메서드 본문 전체를, 주지 않으면 클래스 전체를 돌려준다.
    본문이 너무 길면 center_line 을 기준으로 앞뒤 일부만 남기고 잘라내며,
    잘린 자리에는 ``... (중략) ...`` 마커가 들어간다. 마커가 보이면 코드 일부만 본 것이므로
    필요하면 center_line 을 바꿔 다시 호출한다.

    **주석은 그대로 보존되어 전달된다.** 레거시 코드의 주석에 실패 조건과 의도가
    적혀 있는 경우가 많으므로 반드시 함께 읽는다.

    코드 안에 SQL 문자열이 하드코딩되어 있으면, 그 SQL 의 바인드 변수를
    입력받은 실제 값으로 채워 run_select 로 실제 데이터를 확인한다.
    """
    trace = get_current_trace()
    seq = trace.next_tool_seq()
    started = time.perf_counter()
    args = ReadSourceArgs(
        repo=repo, path=path, function_name=function_name, center_line=center_line
    )

    try:
        snippet = await read_source_impl(args)
    except Exception as exc:
        trace.log_tool_call(
            seq=seq,
            tool_name="read_source",
            korean_desc="소스 본문 조회",
            args=args.model_dump(exclude_none=True),
            result=f"실패 — {getattr(exc, 'log_line', str(exc))}",
            elapsed_sec=time.perf_counter() - started,
        )
        raise

    truncation_text = "절단됨" if snippet.truncated else "절단 없음"
    trace.log_tool_call(
        seq=seq,
        tool_name="read_source",
        korean_desc="소스 본문 조회",
        args=args.model_dump(exclude_none=True),
        result=f"{snippet.start_line}~{snippet.end_line}행 ({truncation_text}, {len(snippet.code):,}자)",
        elapsed_sec=time.perf_counter() - started,
        body=snippet.code,
        body_label=("---- 소스 시작 ----", "---- 소스 끝 ----"),
    )

    return (
        f"path: {snippet.path}\n"
        f"start_line: {snippet.start_line}\n"
        f"end_line: {snippet.end_line}\n"
        f"truncated: {'true' if snippet.truncated else 'false'}\n"
        f"---- 소스 시작 ----\n{snippet.code}\n---- 소스 끝 ----"
    )


__all__ = [
    "FindSourceFileArgs",
    "ReadSourceArgs",
    "find_source_file",
    "read_source",
    "find_source_file_impl",
    "read_source_impl",
]
