"""테이블 사전 로더 테스트 (LB-022, LB-029).

JSON 의 실제 키/필드 구조는 미확정이므로(SPEC §17 T8), 추정한 세 가지 형태를 모두
받아들이는지와 **파일이 없거나 깨져도 기동을 막지 않는지**를 확인한다.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.clients.table_dict_client import TableDictClient
from app.config import settings
from app.tools.dict_tool import NO_DESCRIPTION, format_table_meaning

_SHAPE_KEYED = {
    "SF_LOT": {
        "description": "Lot 마스터 테이블",
        "columns": {
            "STATE": {"description": "Lot 상태", "values": {"H": "Hold", "N": "Normal"}},
            "HOLD_CODE": {"description": "Hold 사유 코드"},
        },
    }
}

_SHAPE_WRAPPED = {
    "tables": [
        {
            "name": "SF_LOT",
            "description": "Lot 마스터 테이블",
            "columns": [
                {
                    "name": "STATE",
                    "description": "Lot 상태",
                    "values": [
                        {"code": "H", "description": "Hold"},
                        {"code": "N", "description": "Normal"},
                    ],
                }
            ],
        }
    ]
}

_SHAPE_LIST = [
    {
        "table_name": "SF_LOT",
        "comment": "Lot 마스터 테이블",
        "cols": [{"column_name": "STATE", "comment": "Lot 상태", "codes": {"H": "Hold"}}],
    }
]


def _client_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: object) -> TableDictClient:
    """주어진 문서를 파일로 쓰고 그 파일을 읽는 클라이언트를 만든다."""
    path = tmp_path / "table_dict.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", str(path))
    client = TableDictClient()
    client.load()
    return client


# ======================================================================================
# 추정 스키마 세 가지
# ======================================================================================
@pytest.mark.parametrize("document", [_SHAPE_KEYED, _SHAPE_WRAPPED, _SHAPE_LIST])
def test_세_가지_JSON_형태를_모두_받아들인다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, document: object
) -> None:
    client = _client_for(tmp_path, monkeypatch, document)
    meaning = client.lookup("SF_LOT")
    assert meaning.found is True
    assert meaning.table_description == "Lot 마스터 테이블"
    assert meaning.columns[0].name == "STATE"
    assert meaning.columns[0].value_meanings["H"] == "Hold"


def test_테이블명은_대소문자를_구분하지_않는다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client_for(tmp_path, monkeypatch, _SHAPE_KEYED)
    assert client.lookup("sf_lot").found is True


def test_스키마_접두가_붙어도_찾는다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client_for(tmp_path, monkeypatch, _SHAPE_KEYED)
    assert client.lookup("MESUSER.SF_LOT").found is True


def test_특정_컬럼만_좁혀_조회할_수_있다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client_for(tmp_path, monkeypatch, _SHAPE_KEYED)
    meaning = client.lookup("SF_LOT", ["STATE"])
    assert [column.name for column in meaning.columns] == ["STATE"]


# ======================================================================================
# 실패 내성 (SPEC §16.5 D1)
# ======================================================================================
def test_경로가_비어도_예외없이_빈_사전으로_시작한다(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", "")
    client = TableDictClient()
    assert client.load() == 0
    assert client.lookup("SF_LOT").found is False


def test_파일이_없어도_예외없이_빈_사전으로_시작한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", str(tmp_path / "없는파일.json"))
    client = TableDictClient()
    assert client.load() == 0


def test_JSON이_깨져도_예외없이_빈_사전으로_시작한다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{ 이건 JSON 이 아닙니다", encoding="utf-8")
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", str(path))
    client = TableDictClient()
    assert client.load() == 0
    assert client.lookup("SF_LOT").found is False


def test_cp949_인코딩_파일도_읽는다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "cp949.json"
    path.write_bytes(
        json.dumps({"SF_LOT": {"description": "한글 설명"}}, ensure_ascii=False).encode("cp949")
    )
    monkeypatch.setattr(settings, "TABLE_DICT_PATH", str(path))
    client = TableDictClient()
    client.load()
    assert client.lookup("SF_LOT").table_description == "한글 설명"


# ======================================================================================
# Tool 출력 포맷
# ======================================================================================
def test_사전에_없는_테이블은_설명_없음을_돌려준다(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client_for(tmp_path, monkeypatch, _SHAPE_KEYED)
    text = format_table_meaning(client.lookup("NOT_EXISTS"))
    assert NO_DESCRIPTION in text
    assert "분석은 계속 진행하십시오" in text


def test_값별_의미가_출력에_포함된다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client_for(tmp_path, monkeypatch, _SHAPE_KEYED)
    text = format_table_meaning(client.lookup("SF_LOT"))
    assert "H = Hold" in text
    assert "N = Normal" in text
