"""GitHub Enterprise Server REST 클라이언트 (SPEC.md §11.1, §16.1).

담당 범위
    - Git **Trees API** (``recursive=1``) 로 저장소의 ``.java`` 파일 목록 조회 + TTL 메모리 캐시
    - **Contents API** 로 파일 본문 조회, 1MB 초과 시 **Blobs API** 폴백
    - base64 디코딩과 ``utf-8`` → ``cp949`` 인코딩 폴백
    - keyword grep (파일 수 상한 준수)

지켜야 할 것 (CLAUDE.md §4.1)
    - ``requests`` 가 아니라 ``httpx`` 를 쓴다.
    - ``verify=False`` 를 하드코딩하지 않는다. ``GITHUB_VERIFY_SSL`` 로 제어한다.
    - 모든 호출에 ``ref={GITHUB_BRANCH}`` 를 명시한다. 기본 브랜치에 의존하지 않는다.
    - Trees 응답의 ``truncated: true`` 를 반드시 확인한다. 무시하면 "파일이 없다"는
      잘못된 결론이 난다.
    - **요청 헤더를 로그에 찍지 않는다.** PAT 가 그대로 남는다.
    - 캐시는 프로세스 메모리에만 둔다. 파일/DB 에 영속화하지 않는다(사전 색인 금지 원칙).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field

import httpx

from app.config import settings
from app.errors import GithubError
from app.utils.java_extract import search_keyword
from app.utils.trace_logger import log_system, mask_text

#: GHES REST API 표준 Accept 헤더
ACCEPT_HEADER: str = "application/vnd.github+json"

#: grep 시 동시에 열 파일 수. 사내망 GHES 부하를 고려한 보수적인 값이다.
GREP_CONCURRENCY: int = 8

#: 디코딩 시도 순서. 레거시 Java 소스가 EUC-KR(cp949)일 수 있다.
DECODE_ENCODINGS: tuple[str, ...] = ("utf-8", "cp949")


@dataclass(frozen=True)
class TreeEntry:
    """Trees API 가 돌려준 파일 1건.

    :param path: 저장소 기준 경로. 구분자는 항상 ``/``
    :param sha: blob SHA. Contents API 가 본문을 못 줄 때 Blobs 폴백에 쓰인다
    :param size: 파일 크기(바이트). Trees 응답에 없으면 0
    """

    path: str
    sha: str
    size: int = 0

    @property
    def file_name(self) -> str:
        """경로에서 파일명만 떼어 돌려준다."""
        return self.path.rsplit("/", 1)[-1]


@dataclass
class _CacheEntry:
    """Trees 목록 캐시 1건."""

    entries: list[TreeEntry]
    stored_at: float = field(default_factory=time.monotonic)

    def is_fresh(self, ttl_sec: int) -> bool:
        """TTL 안쪽이면 ``True``. ``ttl_sec`` 이 0 이하이면 항상 ``False``."""
        if ttl_sec <= 0:
            return False
        return (time.monotonic() - self.stored_at) < ttl_sec


class GithubClient:
    """GHES REST 호출을 담당하는 비동기 클라이언트.

    ``httpx.AsyncClient`` 를 재사용해 커넥션을 유지한다.
    lifespan 에서 :meth:`aclose` 를 호출해 정리한다.
    """

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._tree_cache: dict[str, _CacheEntry] = {}
        self._lock = asyncio.Lock()

    # ---------------------------------------------------------------- 수명 주기
    async def _ensure_client(self) -> httpx.AsyncClient:
        """``httpx.AsyncClient`` 를 지연 생성해 돌려준다."""
        if self._client is not None and not self._client.is_closed:
            return self._client
        async with self._lock:
            if self._client is None or self._client.is_closed:
                self._client = httpx.AsyncClient(
                    base_url=settings.GITHUB_API_BASE.rstrip("/"),
                    timeout=httpx.Timeout(settings.GITHUB_TIMEOUT_SEC),
                    verify=settings.GITHUB_VERIFY_SSL,
                    headers={
                        "Accept": ACCEPT_HEADER,
                        "X-GitHub-Api-Version": "2022-11-28",
                        # ★ 이 헤더는 어떤 경우에도 로그에 남기지 않는다.
                        "Authorization": f"Bearer {settings.GITHUB_TOKEN}",
                    },
                    follow_redirects=True,
                )
        return self._client

    async def aclose(self) -> None:
        """HTTP 커넥션을 정리한다. 애플리케이션 종료 시 호출한다."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def clear_cache(self) -> None:
        """Trees 목록 캐시를 비운다."""
        self._tree_cache.clear()

    # ---------------------------------------------------------------- 저수준 호출
    async def _get_json(self, path: str, params: dict[str, str] | None = None) -> dict:
        """GHES 에 GET 요청을 보내고 JSON 을 돌려준다.

        실패 시 :class:`~app.errors.GithubError` 를 던진다. 예외 메시지에는
        **URL 과 상태 코드만** 담고 헤더/토큰은 절대 담지 않는다.

        :param path: ``/repos/...`` 형태의 API 경로
        :param params: 쿼리 파라미터
        :return: 파싱된 JSON 딕셔너리
        """
        client = await self._ensure_client()
        try:
            response = await client.get(path, params=params or {})
        except httpx.TimeoutException as exc:
            raise GithubError(
                "GHES 응답 시간이 초과되었습니다",
                detail=f"path={path}, timeout={settings.GITHUB_TIMEOUT_SEC}초",
            ) from exc
        except httpx.HTTPError as exc:
            raise GithubError(
                "GHES 연결에 실패했습니다",
                detail=f"path={path}, 원인={mask_text(str(exc))}",
            ) from exc

        if response.status_code == 401:
            raise GithubError(
                "GHES 인증에 실패했습니다. GITHUB_TOKEN 확인 필요",
                detail=f"path={path}, HTTP 401 Unauthorized",
            )
        if response.status_code == 403:
            raise GithubError(
                "GHES 접근 권한이 없습니다. PAT 의 repo read 권한 확인 필요",
                detail=f"path={path}, HTTP 403 Forbidden",
            )
        if response.status_code == 404:
            raise GithubError(
                "GHES 에서 대상을 찾지 못했습니다. GITHUB_ORG / GITHUB_REPO_PREFIX / 브랜치명 확인 필요",
                detail=f"path={path}, HTTP 404 Not Found",
            )
        if response.status_code >= 400:
            raise GithubError(
                "GHES API 호출이 실패했습니다",
                detail=f"path={path}, HTTP {response.status_code}",
            )

        try:
            payload = response.json()
        except ValueError as exc:
            raise GithubError(
                "GHES 응답을 JSON 으로 해석하지 못했습니다",
                detail=f"path={path}",
            ) from exc

        if not isinstance(payload, dict):
            raise GithubError(
                "GHES 응답 형식이 예상과 다릅니다",
                detail=f"path={path}, type={type(payload).__name__}",
            )
        return payload

    # ---------------------------------------------------------------- Trees API
    async def list_java_files(self, repo: str, use_cache: bool = True) -> list[TreeEntry]:
        """저장소의 ``.java`` 파일 목록을 돌려준다 (Trees API, ``recursive=1``).

        ``truncated: true`` 응답은 파일 목록이 잘렸다는 뜻이다. 그대로 진행하면
        "파일이 없다"는 잘못된 결론이 나므로 **명시적으로 실패 처리**한다.

        :param repo: 저장소명 (org 제외)
        :param use_cache: TTL 캐시 사용 여부
        :return: ``.java`` 파일 목록
        :raises GithubError: 통신 실패 또는 목록이 잘린 경우
        """
        cache_key = f"{settings.GITHUB_ORG}/{repo}@{settings.GITHUB_BRANCH}"
        cached = self._tree_cache.get(cache_key)
        if use_cache and cached is not None and cached.is_fresh(settings.GITHUB_TREE_CACHE_TTL_SEC):
            return cached.entries

        payload = await self._get_json(
            f"/repos/{settings.GITHUB_ORG}/{repo}/git/trees/{settings.GITHUB_BRANCH}",
            params={"recursive": "1"},
        )

        if payload.get("truncated") is True:
            raise GithubError(
                "GHES 파일 목록이 잘렸습니다(truncated). 저장소가 너무 커서 전체 목록을 받을 수 없습니다",
                detail=f"repo={repo}, branch={settings.GITHUB_BRANCH}",
            )

        entries: list[TreeEntry] = []
        for node in payload.get("tree", []):
            if node.get("type") != "blob":
                continue
            path = str(node.get("path", ""))
            if not path.endswith(".java"):
                continue
            entries.append(
                TreeEntry(
                    path=path,
                    sha=str(node.get("sha", "")),
                    size=int(node.get("size") or 0),
                )
            )

        if settings.GITHUB_TREE_CACHE_TTL_SEC > 0:
            self._tree_cache[cache_key] = _CacheEntry(entries=entries)
        return entries

    # ---------------------------------------------------------------- Contents / Blobs
    @staticmethod
    def decode_content(raw: bytes) -> str:
        """바이트 본문을 문자열로 디코딩한다.

        ``utf-8`` → ``cp949`` 순으로 시도한다. ``errors="replace"`` 로 뭉개지 않는 이유는,
        깨진 글자가 그대로 LLM 컨텍스트에 들어가면 추론 품질이 떨어지기 때문이다.
        두 인코딩 모두 실패하면 마지막 수단으로 ``utf-8`` + 치환을 쓴다.

        :param raw: 디코딩할 바이트열
        :return: 디코딩된 문자열
        """
        for encoding in DECODE_ENCODINGS:
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        log_system("소스 디코딩 실패 — utf-8/cp949 모두 실패하여 치환 모드로 처리", level=logging.WARNING)
        return raw.decode("utf-8", errors="replace")

    async def _fetch_blob(self, repo: str, sha: str) -> str:
        """Blobs API 로 본문을 받아 디코딩한다 (1MB 초과 파일 폴백).

        :param repo: 저장소명
        :param sha: blob SHA
        :return: 디코딩된 본문
        """
        payload = await self._get_json(f"/repos/{settings.GITHUB_ORG}/{repo}/git/blobs/{sha}")
        content = payload.get("content") or ""
        if not content:
            raise GithubError(
                "Blobs API 가 파일 본문을 돌려주지 않았습니다",
                detail=f"repo={repo}, sha={sha}",
            )
        return self.decode_content(base64.b64decode(content))

    async def get_file_content(self, repo: str, path: str, sha: str | None = None) -> str:
        """파일 본문을 문자열로 돌려준다.

        Contents API 는 **1MB 초과 파일의 ``content`` 를 돌려주지 않는다.**
        그 경우 Trees 에서 얻은 ``sha`` 로 Blobs API 폴백을 탄다.
        이 폴백을 빼먹으면 큰 레거시 파일에서 조용히 실패한다.

        :param repo: 저장소명
        :param path: 저장소 기준 파일 경로 (구분자는 ``/``)
        :param sha: Trees 에서 얻은 blob SHA. 없으면 Contents 응답의 sha 를 쓴다
        :return: 디코딩된 파일 본문
        :raises GithubError: 통신 실패 또는 본문을 끝내 얻지 못한 경우
        """
        payload = await self._get_json(
            f"/repos/{settings.GITHUB_ORG}/{repo}/contents/{path}",
            params={"ref": settings.GITHUB_BRANCH},  # ★ 브랜치 명시 (기본 브랜치 의존 금지)
        )

        encoding = str(payload.get("encoding") or "")
        content = payload.get("content") or ""

        if content and encoding == "base64":
            return self.decode_content(base64.b64decode(content))

        # 1MB 초과 → content 가 비어 있거나 encoding 이 "none" 으로 온다.
        blob_sha = sha or str(payload.get("sha") or "")
        if not blob_sha:
            raise GithubError(
                "파일 본문을 받지 못했고 Blobs 폴백에 필요한 sha 도 없습니다",
                detail=f"repo={repo}, path={path}",
            )
        return await self._fetch_blob(repo, blob_sha)

    # ---------------------------------------------------------------- 파일 탐색
    async def find_by_class_name(self, repo: str, class_name: str) -> list[TreeEntry]:
        """``{class_name}.java`` 와 파일명이 완전일치하는 항목을 모두 돌려준다.

        여러 건이어도 **서버가 임의로 좁히지 않는다.** 판단은 Agent 몫이다 (SPEC §6.1).

        :param repo: 저장소명
        :param class_name: 클래스명 (패키지 미포함)
        :return: 매칭된 파일 목록
        """
        target = f"{class_name}.java".lower()
        entries = await self.list_java_files(repo)
        return [entry for entry in entries if entry.file_name.lower() == target]

    async def grep(
        self,
        repo: str,
        keyword: str,
        max_files: int | None = None,
    ) -> tuple[list[tuple[TreeEntry, list[tuple[int, str]]]], bool]:
        """저장소의 ``.java`` 파일 본문에서 키워드를 검색한다 (SPEC §6.1 2차 fallback).

        파일 수 상한(``GITHUB_MAX_GREP_FILES``)을 넘으면 **중단하고 그때까지의 결과를
        반환**한다. 상한 도달 사실은 두 번째 반환값으로 알린다.

        :param repo: 저장소명
        :param keyword: 검색할 고정 문자열
        :param max_files: 조회할 최대 파일 수. 생략하면 설정값
        :return: ``([(파일, [(행번호, 줄원문), ...]), ...], 상한도달여부)``
        """
        limit = settings.GITHUB_MAX_GREP_FILES if max_files is None else max_files
        entries = await self.list_java_files(repo)
        capped = len(entries) > limit
        targets = entries[:limit]

        semaphore = asyncio.Semaphore(GREP_CONCURRENCY)
        results: list[tuple[TreeEntry, list[tuple[int, str]]]] = []

        async def scan(entry: TreeEntry) -> None:
            """파일 1건을 받아 키워드를 검색한다."""
            async with semaphore:
                try:
                    source = await self.get_file_content(repo, entry.path, entry.sha)
                except GithubError as exc:
                    # 개별 파일 실패로 grep 전체를 실패시키지 않는다. 사유는 로그에 남긴다.
                    log_system(f"grep 중 파일 조회 실패 — {entry.path}: {exc.log_line}", level=logging.WARNING)
                    return
            matched = search_keyword(source, keyword)
            if matched:
                results.append((entry, matched))

        await asyncio.gather(*(scan(entry) for entry in targets))
        results.sort(key=lambda item: item[0].path)
        return results, capped

    # ---------------------------------------------------------------- 진단용
    async def check_connection(self, repo: str | None = None) -> dict[str, str]:
        """연결 진단 스크립트가 사용하는 확인 루틴.

        :param repo: 확인할 저장소명. 생략하면 인증 확인까지만 수행한다
        :return: 확인 결과 요약 딕셔너리 (한국어 값)
        """
        result: dict[str, str] = {}
        payload = await self._get_json("/user")
        result["인증"] = f"성공 (계정: {payload.get('login', '알 수 없음')})"
        if repo:
            entries = await self.list_java_files(repo, use_cache=False)
            result["저장소"] = f"성공 (repo={repo}, .java 파일 {len(entries)}건)"
        return result


#: 전역 클라이언트 인스턴스. lifespan 에서 :meth:`GithubClient.aclose` 로 정리한다.
github_client = GithubClient()


__all__ = ["TreeEntry", "GithubClient", "github_client", "ACCEPT_HEADER", "DECODE_ENCODINGS"]
