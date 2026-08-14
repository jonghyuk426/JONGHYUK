"""테이블 사전 JSON 로더 + 메모리 캐시 (SPEC.md §6.4, §16.5).

사내에는 소스코드와 DB 스키마를 참고해 **테이블/컬럼/값의 의미를 미리 정리해둔 JSON**이
별도 프로그램에 의해 관리되고 있다. 이 모듈은 그 파일을 서버 기동 시 1회 읽어
메모리에 캐시하고, ``lookup_table_dictionary`` Tool 이 조회할 수 있게 한다.

원칙
    - 파일이 없거나 파싱에 실패해도 **서버 기동을 막지 않는다.** 경고만 남기고 빈 사전으로 시작한다.
      이 정보는 보강용이며 CLAUDE.md R4(부분 정보 실패 원칙)의 명시적 예외다.
    - 인코딩은 ``utf-8`` → 실패 시 ``cp949`` 순으로 폴백한다.
    - ``TABLE_DICT_CACHE_TTL_SEC`` 이 0 이면 재로드하지 않고, 양수면 그 초마다 재로드한다.

.. warning::
    **JSON 의 실제 키/필드 구조는 미확정이다 (SPEC §17 T8).**
    아래 :data:`TABLE_KEY_ALIASES` 등은 합리적으로 추정한 스키마이며,
    실제 파일을 확인한 뒤 이 모듈의 alias 목록만 수정하면 대응할 수 있도록 설계했다.
    구조가 크게 다르면 :func:`_parse_document` 만 고치면 된다.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.config import settings
from app.schemas import ColumnMeaning, TableMeaning
from app.utils.trace_logger import log_system

#: 파일 디코딩 시도 순서 (github_client 의 G4 와 동일한 패턴)
DECODE_ENCODINGS: tuple[str, ...] = ("utf-8", "cp949")

# --------------------------------------------------------------------------------------
# 추정 스키마 — 실제 파일 확인 후 이 목록만 조정하면 된다 (SPEC §17 T8)
# --------------------------------------------------------------------------------------
#: 문서 최상위에서 테이블 목록이 담길 수 있는 키
ROOT_TABLES_ALIASES: tuple[str, ...] = ("tables", "table_list", "TABLES", "테이블")

#: 테이블 객체에서 테이블명을 담는 키
TABLE_KEY_ALIASES: tuple[str, ...] = ("name", "table_name", "table", "TABLE_NAME", "테이블명")

#: 설명을 담는 키 (테이블/컬럼 공통)
DESCRIPTION_ALIASES: tuple[str, ...] = (
    "description",
    "desc",
    "comment",
    "comments",
    "remark",
    "설명",
    "테이블설명",
    "컬럼설명",
)

#: 컬럼 목록을 담는 키
COLUMNS_ALIASES: tuple[str, ...] = ("columns", "column_list", "cols", "COLUMNS", "컬럼")

#: 컬럼 객체에서 컬럼명을 담는 키
COLUMN_KEY_ALIASES: tuple[str, ...] = ("name", "column_name", "column", "COLUMN_NAME", "컬럼명")

#: 코드성 값의 의미를 담는 키
VALUE_MEANING_ALIASES: tuple[str, ...] = (
    "value_meanings",
    "values",
    "codes",
    "code_values",
    "value_desc",
    "코드값",
    "값의미",
)


def _pick(source: Mapping[str, Any], aliases: Sequence[str]) -> Any:
    """여러 후보 키 중 처음 발견되는 값을 돌려준다. 없으면 ``None``."""
    for alias in aliases:
        if alias in source:
            return source[alias]
    return None


def _to_text(value: Any) -> str | None:
    """설명 필드를 문자열로 정규화한다. 빈 값은 ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_value_meanings(raw: Any) -> dict[str, str]:
    """코드성 값 의미를 ``{코드: 의미}`` 형태로 정규화한다.

    딕셔너리 형태(``{"H": "Hold"}``)와 배열 형태
    (``[{"code": "H", "description": "Hold"}]``)를 모두 받아들인다.
    """
    if not raw:
        return {}
    if isinstance(raw, Mapping):
        return {str(key): str(value) for key, value in raw.items()}
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        parsed: dict[str, str] = {}
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            code = _pick(item, ("code", "value", "key", "코드"))
            meaning = _pick(item, DESCRIPTION_ALIASES) or _pick(item, ("meaning", "의미"))
            if code is not None:
                parsed[str(code)] = str(meaning or "")
        return parsed
    return {}


def _parse_columns(raw: Any) -> list[ColumnMeaning]:
    """컬럼 목록을 :class:`~app.schemas.ColumnMeaning` 리스트로 정규화한다.

    딕셔너리 형태(``{"STATE": {...}}``)와 배열 형태
    (``[{"name": "STATE", ...}]``)를 모두 받아들인다.
    """
    columns: list[ColumnMeaning] = []
    if not raw:
        return columns

    if isinstance(raw, Mapping):
        for name, body in raw.items():
            if isinstance(body, Mapping):
                columns.append(
                    ColumnMeaning(
                        name=str(name),
                        description=_to_text(_pick(body, DESCRIPTION_ALIASES)),
                        value_meanings=_parse_value_meanings(_pick(body, VALUE_MEANING_ALIASES)),
                    )
                )
            else:
                # {"STATE": "상태 코드"} 처럼 값이 설명 문자열인 단순 형태
                columns.append(ColumnMeaning(name=str(name), description=_to_text(body)))
        return columns

    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            name = _pick(item, COLUMN_KEY_ALIASES)
            if name is None:
                continue
            columns.append(
                ColumnMeaning(
                    name=str(name),
                    description=_to_text(_pick(item, DESCRIPTION_ALIASES)),
                    value_meanings=_parse_value_meanings(_pick(item, VALUE_MEANING_ALIASES)),
                )
            )
    return columns


def _parse_table(name: str, body: Any) -> TableMeaning:
    """테이블 1건을 :class:`~app.schemas.TableMeaning` 으로 정규화한다."""
    if not isinstance(body, Mapping):
        return TableMeaning(table_name=name, table_description=_to_text(body), found=True)
    return TableMeaning(
        table_name=name,
        table_description=_to_text(_pick(body, DESCRIPTION_ALIASES)),
        columns=_parse_columns(_pick(body, COLUMNS_ALIASES)),
        found=True,
    )


def _parse_document(document: Any) -> dict[str, TableMeaning]:
    """JSON 문서 전체를 ``{대문자 테이블명: TableMeaning}`` 으로 정규화한다.

    지원하는 최상위 형태 (추정 — SPEC §17 T8)

    1. ``{"SF_LOT": {...}, "FAIL_ALARM": {...}}`` — 테이블명이 키
    2. ``{"tables": [{"name": "SF_LOT", ...}]}`` — 테이블 배열을 감싼 형태
    3. ``[{"name": "SF_LOT", ...}]`` — 최상위가 배열

    :param document: ``json.loads`` 결과
    :return: 테이블명(대문자)을 키로 하는 사전
    """
    parsed: dict[str, TableMeaning] = {}

    # 형태 3 — 최상위가 배열
    if isinstance(document, list):
        for item in document:
            if not isinstance(item, Mapping):
                continue
            name = _pick(item, TABLE_KEY_ALIASES)
            if name is None:
                continue
            parsed[str(name).upper()] = _parse_table(str(name), item)
        return parsed

    if not isinstance(document, Mapping):
        return parsed

    # 형태 2 — 배열을 감싼 형태
    wrapped = _pick(document, ROOT_TABLES_ALIASES)
    if isinstance(wrapped, list):
        for item in wrapped:
            if not isinstance(item, Mapping):
                continue
            name = _pick(item, TABLE_KEY_ALIASES)
            if name is None:
                continue
            parsed[str(name).upper()] = _parse_table(str(name), item)
        return parsed
    if isinstance(wrapped, Mapping):
        for name, body in wrapped.items():
            parsed[str(name).upper()] = _parse_table(str(name), body)
        return parsed

    # 형태 1 — 테이블명이 최상위 키
    for name, body in document.items():
        parsed[str(name).upper()] = _parse_table(str(name), body)
    return parsed


def _read_text(path: Path) -> str:
    """파일을 ``utf-8`` → ``cp949`` 순으로 디코딩해 읽는다."""
    raw = path.read_bytes()
    for encoding in DECODE_ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    log_system(
        "테이블 사전 디코딩 실패 — utf-8/cp949 모두 실패하여 치환 모드로 처리",
        level=logging.WARNING,
    )
    return raw.decode("utf-8", errors="replace")


class TableDictClient:
    """테이블 사전 JSON 을 메모리에 캐시하고 조회를 제공한다.

    ``TABLE_DICT_CACHE_TTL_SEC`` 이 양수이면 TTL 만료 시 자동으로 재로드한다.
    0 이면 기동 시 로드한 내용을 재기동 전까지 유지한다.
    """

    def __init__(self) -> None:
        self._tables: dict[str, TableMeaning] = {}
        self._loaded_at: float = 0.0
        self._lock = threading.Lock()
        self._loaded: bool = False

    # ---------------------------------------------------------------- 로드
    def load(self, force: bool = False) -> int:
        """사전 파일을 읽어 메모리에 적재한다.

        실패해도 예외를 던지지 않는다. 경고 로그만 남기고 빈 사전을 유지한다.

        :param force: TTL 과 무관하게 강제로 다시 읽는다
        :return: 적재된 테이블 수
        """
        started = time.perf_counter()
        path_text = (settings.TABLE_DICT_PATH or "").strip()

        if not path_text:
            log_system(
                "TABLE_DICT_PATH 가 비어 있어 테이블 사전 없이 시작합니다. "
                "코드와 DB 데이터만으로 분석은 계속 진행됩니다",
                level=logging.WARNING,
            )
            with self._lock:
                self._tables = {}
                self._loaded = True
                self._loaded_at = time.monotonic()
            return 0

        path = Path(path_text)
        if not path.is_file():
            log_system(
                f"테이블 사전 파일을 찾을 수 없어 빈 사전으로 시작합니다 (경로: {path})",
                level=logging.WARNING,
            )
            with self._lock:
                self._tables = {}
                self._loaded = True
                self._loaded_at = time.monotonic()
            return 0

        try:
            document = json.loads(_read_text(path))
            tables = _parse_document(document)
        except json.JSONDecodeError as exc:
            log_system(
                f"테이블 사전 JSON 파싱에 실패해 빈 사전으로 시작합니다 "
                f"(경로: {path}, 위치: {exc.lineno}행 {exc.colno}열)",
                level=logging.WARNING,
            )
            tables = {}
        except OSError as exc:
            log_system(
                f"테이블 사전 파일을 읽지 못해 빈 사전으로 시작합니다 (경로: {path}, 원인: {exc})",
                level=logging.WARNING,
            )
            tables = {}

        with self._lock:
            self._tables = tables
            self._loaded = True
            self._loaded_at = time.monotonic()

        elapsed = time.perf_counter() - started
        log_system(f"테이블 사전 로드 완료 — 테이블 {len(tables)}건, 소요 {elapsed:.2f}초")
        return len(tables)

    def _ensure_loaded(self) -> None:
        """아직 로드되지 않았거나 TTL 이 만료되었으면 다시 읽는다."""
        ttl = settings.TABLE_DICT_CACHE_TTL_SEC
        with self._lock:
            loaded = self._loaded
            expired = ttl > 0 and (time.monotonic() - self._loaded_at) >= ttl
        if not loaded or expired:
            self.load(force=True)

    # ---------------------------------------------------------------- 조회
    def lookup(self, table_name: str, column_names: Sequence[str] | None = None) -> TableMeaning:
        """테이블명으로 사전을 조회한다.

        사전에 없으면 **예외를 던지지 않고** ``found=False`` 인 결과를 돌려준다.
        이 Tool 의 실패는 요청 실패가 아니다 (SPEC §10.5).

        :param table_name: 조회할 테이블명. 대소문자와 스키마 접두는 무시한다
        :param column_names: 특정 컬럼만 좁혀서 볼 때 지정
        :return: :class:`~app.schemas.TableMeaning`
        """
        self._ensure_loaded()
        key = (table_name or "").strip().upper()
        # SCHEMA.TABLE 형태로 물어봐도 찾을 수 있게 한다.
        candidates = [key, key.rsplit(".", 1)[-1]]

        with self._lock:
            found: TableMeaning | None = None
            for candidate in candidates:
                if candidate in self._tables:
                    found = self._tables[candidate]
                    break

        if found is None:
            return TableMeaning(table_name=table_name, table_description=None, columns=[], found=False)

        if not column_names:
            return found

        wanted = {name.strip().upper() for name in column_names if name and name.strip()}
        filtered = [column for column in found.columns if column.name.upper() in wanted]
        return TableMeaning(
            table_name=found.table_name,
            table_description=found.table_description,
            columns=filtered,
            found=True,
        )

    @property
    def table_count(self) -> int:
        """적재된 테이블 수."""
        with self._lock:
            return len(self._tables)


#: 전역 사전 클라이언트. lifespan 에서 :meth:`TableDictClient.load` 를 1회 호출한다.
table_dict_client = TableDictClient()


__all__ = ["TableDictClient", "table_dict_client", "DECODE_ENCODINGS"]
