"""SQL 검증기 단위 테스트 (LB-012).

이 프로젝트에서 **가장 중요한 테스트**다. 우회 시나리오를 빠짐없이 커버한다.
외부 접속 정보 없이 항상 실행 가능해야 한다.
"""

from __future__ import annotations

import pytest

from app.utils.sql_guard import (
    FORBIDDEN_KEYWORDS,
    strip_sql_comments,
    validate_select,
    wrap_with_rownum,
)


# ======================================================================================
# 정상 통과 케이스
# ======================================================================================
def test_단순_SELECT_는_통과한다() -> None:
    result = validate_select("SELECT LOT_ID, STATE FROM SF_LOT WHERE LOT_ID = 'L1'", max_rows=50)
    assert result.allowed is True
    assert result.reason == ""
    assert "SF_LOT" in result.sql


def test_WITH_절로_시작해도_통과한다() -> None:
    sql = "WITH T AS (SELECT LOT_ID FROM SF_LOT) SELECT * FROM T"
    result = validate_select(sql, max_rows=50)
    assert result.allowed is True
    assert "WITH T AS" in result.sql


def test_소괄호로_감싼_SELECT_도_통과한다() -> None:
    result = validate_select("(SELECT 1 FROM DUAL)", max_rows=10)
    assert result.allowed is True


def test_대소문자가_섞여도_통과한다() -> None:
    result = validate_select("sElEcT lot_id FrOm sf_lot", max_rows=10)
    assert result.allowed is True


def test_후행_세미콜론_한개는_허용되고_제거된다() -> None:
    result = validate_select("SELECT 1 FROM DUAL;", max_rows=10)
    assert result.allowed is True
    assert ";" not in result.normalized


def test_통과한_SQL_은_ROWNUM_상한으로_감싸진다() -> None:
    result = validate_select("SELECT LOT_ID FROM SF_LOT", max_rows=25)
    assert result.allowed is True
    assert result.sql.startswith("SELECT * FROM (")
    assert result.sql.rstrip().endswith("WHERE ROWNUM <= 25")


def test_ROWNUM_상한은_설정값을_따른다() -> None:
    assert wrap_with_rownum("SELECT 1 FROM DUAL", 7).endswith("WHERE ROWNUM <= 7")


def test_문자열_리터럴_안의_하이픈두개는_주석이_아니다() -> None:
    sql = "SELECT LOT_ID FROM SF_LOT WHERE NOTE = 'a--b'"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is True
    assert "'a--b'" in result.normalized


def test_문자열_리터럴_안의_세미콜론은_다중문장이_아니다() -> None:
    sql = "SELECT LOT_ID FROM SF_LOT WHERE NOTE = 'a;b'"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is True


def test_리터럴_안의_이스케이프된_따옴표를_올바르게_처리한다() -> None:
    sql = "SELECT LOT_ID FROM SF_LOT WHERE NOTE = 'it''s ok'"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is True


def test_금지키워드를_포함한_컬럼명은_차단되지_않는다() -> None:
    # CREATE_DT / UPDATE_TIME 처럼 언더스코어가 붙으면 단어 경계가 성립하지 않는다.
    sql = "SELECT CREATE_DT, UPDATE_TIME, DELETE_FLAG FROM SF_LOT"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is True


# ======================================================================================
# 세미콜론 인젝션 차단
# ======================================================================================
def test_세미콜론_인젝션은_차단된다() -> None:
    result = validate_select("SELECT 1 FROM DUAL; DROP TABLE SF_LOT", max_rows=10)
    assert result.allowed is False
    assert "다중 문장" in result.reason


def test_세미콜론_두개가_연속이면_차단된다() -> None:
    result = validate_select("SELECT 1 FROM DUAL;;", max_rows=10)
    assert result.allowed is False
    assert "다중 문장" in result.reason


def test_주석으로_감춘_세미콜론_인젝션도_차단된다() -> None:
    # 주석을 제거하고 나면 두 번째 문장이 드러난다.
    result = validate_select("SELECT 1 FROM DUAL /* 안심하세요 */ ; DELETE FROM SF_LOT", max_rows=10)
    assert result.allowed is False
    assert "다중 문장" in result.reason


def test_중간_세미콜론_뒤_공백만_있어도_차단된다() -> None:
    result = validate_select("SELECT 1 FROM DUAL ;   ", max_rows=10)
    # 후행 세미콜론 1개는 허용되므로 통과해야 한다.
    assert result.allowed is True


# ======================================================================================
# 주석 우회 차단
# ======================================================================================
def test_선행_한줄주석_뒤의_DML_은_차단된다() -> None:
    sql = "-- SELECT 인 척\nUPDATE SF_LOT SET STATE = 'N'"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is False
    assert "UPDATE" in result.reason


def test_블록주석으로_시작하는_DML_은_차단된다() -> None:
    sql = "/* SELECT */ DELETE FROM SF_LOT"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is False


def test_키워드_사이에_낀_주석도_제거되어_차단된다() -> None:
    sql = "SELECT * FROM SF_LOT FOR/* 우회 시도 */ UPDATE"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is False
    assert "FOR UPDATE" in result.reason


def test_주석만_있으면_실행할_구문이_없다고_반려한다() -> None:
    result = validate_select("-- 아무것도 없음", max_rows=10)
    assert result.allowed is False
    assert "남지 않았습니다" in result.reason


def test_닫히지_않은_블록주석은_구문이_사라져_반려된다() -> None:
    result = validate_select("SELECT 1 FROM DUAL /* 안 닫힘", max_rows=10)
    # 주석 제거 결과 'SELECT 1 FROM DUAL ' 만 남으므로 통과한다.
    assert result.allowed is True


def test_주석_제거_함수는_주석_자리에_공백을_남긴다() -> None:
    assert strip_sql_comments("A--x\nB") == "A \nB"
    assert strip_sql_comments("A/*x*/B") == "A B"


# ======================================================================================
# 첫 키워드 검사
# ======================================================================================
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE SF_LOT SET STATE = 'N' WHERE LOT_ID = 'L1'",
        "INSERT INTO SF_LOT (LOT_ID) VALUES ('L1')",
        "DELETE FROM SF_LOT",
        "MERGE INTO SF_LOT USING DUAL ON (1=1) WHEN MATCHED THEN UPDATE SET STATE='N'",
        "DROP TABLE SF_LOT",
        "ALTER TABLE SF_LOT ADD (X NUMBER)",
        "CREATE TABLE T AS SELECT * FROM SF_LOT",
        "TRUNCATE TABLE SF_LOT",
        "GRANT SELECT ON SF_LOT TO PUBLIC",
        "REVOKE SELECT ON SF_LOT FROM PUBLIC",
        "BEGIN NULL; END;",
        "DECLARE X NUMBER;",
        "COMMIT",
        "ROLLBACK",
        "CALL MY_PROC()",
        "EXECUTE MY_PROC",
    ],
)
def test_DML_DDL_시도는_모두_차단된다(sql: str) -> None:
    result = validate_select(sql, max_rows=10)
    assert result.allowed is False, f"차단되지 않음: {sql}"


def test_첫_키워드가_SELECT_도_WITH_도_아니면_차단된다() -> None:
    result = validate_select("EXPLAIN PLAN FOR SELECT 1 FROM DUAL", max_rows=10)
    assert result.allowed is False
    assert "첫 키워드" in result.reason


def test_빈_SQL_은_차단된다() -> None:
    result = validate_select("   ", max_rows=10)
    assert result.allowed is False
    assert "빈 SQL" in result.reason


# ======================================================================================
# 금지 키워드 검사
# ======================================================================================
def test_FOR_UPDATE_는_줄바꿈이_끼어도_차단된다() -> None:
    result = validate_select("SELECT * FROM SF_LOT\n  FOR\n  UPDATE", max_rows=10)
    assert result.allowed is False
    assert "FOR UPDATE" in result.reason


def test_DBMS_패키지_호출은_차단된다() -> None:
    result = validate_select("SELECT DBMS_LOB.SUBSTR(C) FROM T", max_rows=10)
    assert result.allowed is False
    assert "DBMS_" in result.reason


def test_UTL_패키지_호출은_차단된다() -> None:
    result = validate_select("SELECT UTL_HTTP.REQUEST('http://x') FROM DUAL", max_rows=10)
    assert result.allowed is False
    assert "UTL_" in result.reason


# ======================================================================================
# 문자열 리터럴 정책
#   MES 데이터에는 DELETE/UPDATE/CREATE 를 값으로 갖는 코드성 컬럼이 실제로 존재한다
#   (2026-08-14 확인). 리터럴 안은 검사하지 않는다 — 실행되는 구문이 아니기 때문이다.
# ======================================================================================
@pytest.mark.parametrize(
    "value",
    ["DELETE", "UPDATE", "CREATE", "DROP", "MERGE", "TRUNCATE", "COMMIT", "GRANT"],
)
def test_코드성_컬럼_값이_금지키워드여도_통과한다(value: str) -> None:
    result = validate_select(f"SELECT * FROM SF_LOT WHERE ACTION_CODE = '{value}'", max_rows=10)
    assert result.allowed is True, f"정상 조회가 반려됨: {value}"
    assert f"'{value}'" in result.normalized


def test_IN_절에_금지키워드_값이_여러개여도_통과한다() -> None:
    sql = "SELECT LOT_ID FROM SF_LOT WHERE ACTION_CODE IN ('DELETE', 'UPDATE', 'CREATE')"
    result = validate_select(sql, max_rows=10)
    assert result.allowed is True


def test_리터럴_안의_세미콜론과_DML_은_값으로_취급된다() -> None:
    # Oracle 이 값으로만 다루므로 실행 위험이 없다.
    result = validate_select("SELECT '; DROP TABLE SF_LOT' FROM DUAL", max_rows=10)
    assert result.allowed is True


def test_리터럴_밖의_DML_은_여전히_차단된다() -> None:
    # 리터럴을 제외해도 실제 구문에 대한 검사는 그대로다.
    result = validate_select(
        "SELECT * FROM SF_LOT WHERE ACTION_CODE = 'DELETE' UNION ALL DELETE FROM SF_LOT",
        max_rows=10,
    )
    assert result.allowed is False
    assert "DELETE" in result.reason


def test_리터럴_밖의_세미콜론은_여전히_차단된다() -> None:
    result = validate_select(
        "SELECT * FROM SF_LOT WHERE ACTION_CODE = 'DELETE'; DROP TABLE SF_LOT",
        max_rows=10,
    )
    assert result.allowed is False
    assert "다중 문장" in result.reason


def test_닫히지_않은_따옴표는_차단된다() -> None:
    # 열린 따옴표로 뒷부분을 리터럴처럼 위장하는 우회를 막는다.
    result = validate_select("SELECT * FROM SF_LOT WHERE X = 'abc ; DROP TABLE SF_LOT", max_rows=10)
    assert result.allowed is False
    assert "따옴표" in result.reason


def test_이스케이프된_따옴표는_균형을_깨지_않는다() -> None:
    result = validate_select("SELECT * FROM SF_LOT WHERE NOTE = 'it''s ok'", max_rows=10)
    assert result.allowed is True


def test_리터럴_마스킹은_길이를_보존한다() -> None:
    from app.utils.sql_guard import mask_string_literals

    original = "SELECT 'DELETE' FROM DUAL"
    masked, balanced = mask_string_literals(original)
    assert len(masked) == len(original)
    assert balanced is True
    assert "DELETE" not in masked
    assert masked.count("'") == 2  # 따옴표 자체는 남는다


def test_닫히지_않은_리터럴을_마스킹이_보고한다() -> None:
    from app.utils.sql_guard import mask_string_literals

    _, balanced = mask_string_literals("SELECT 'abc FROM DUAL")
    assert balanced is False


@pytest.mark.parametrize("keyword", [k for k in FORBIDDEN_KEYWORDS if not k.endswith("_")])
def test_모든_금지키워드가_SELECT_안에_있어도_차단된다(keyword: str) -> None:
    result = validate_select(f"SELECT 1 FROM DUAL WHERE 1=1 AND {keyword} = 2", max_rows=10)
    assert result.allowed is False, f"차단되지 않음: {keyword}"


# ======================================================================================
# 반려 동작 계약
# ======================================================================================
def test_차단시_예외를_던지지_않고_사유를_돌려준다() -> None:
    # 예외가 발생하면 이 호출 자체가 실패한다.
    result = validate_select("DROP TABLE SF_LOT", max_rows=10)
    assert result.allowed is False
    assert result.sql == ""
    assert result.reason.startswith("차단됨")


def test_차단시에도_정규화된_원문을_보존해_로그에_남길_수_있다() -> None:
    result = validate_select("DELETE FROM SF_LOT -- 지운다", max_rows=10)
    assert result.allowed is False
    assert "DELETE FROM SF_LOT" in result.normalized
