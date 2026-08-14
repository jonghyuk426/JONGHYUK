"""추적 로거 마스킹·절단·인코딩 단위 테스트 (LB-016).

완료 기준(CLAUDE.md §11)에 포함된 필수 테스트다.
실제 토큰 형태를 쓰지 않고 명백한 더미 값만 사용한다.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import settings
from app.schemas import ExplainRequest
from app.utils import trace_logger as tl


#: 각 테스트가 시작될 때의 로그 파일 크기(바이트).
#: :func:`_read_log` 는 이 위치 이후만 읽어 **그 테스트가 새로 남긴 내용만** 검증한다.
_log_offset = 0


@pytest.fixture(autouse=True)
def _clean_logging():
    """로그 파일은 **지우지 않고**, 이 테스트가 새로 기록할 시작 위치만 기억한다.

    로그는 운영과 동일하게 한 파일에 계속 누적되며 자정마다 회전한다.
    앞 테스트가 남긴 내용에 검증이 오염되지 않도록, 읽기 시점에 offset 이후만 읽는다.
    """
    global _log_offset

    tl.shutdown_logging()
    log_path = settings.log_dir_path / settings.LOG_FILE_NAME
    _log_offset = log_path.stat().st_size if log_path.exists() else 0
    tl.init_logging()
    yield
    tl.shutdown_logging()


def _read_log() -> str:
    """이 테스트가 새로 기록한 로그만 읽는다 (offset 이후).

    바이트 단위로 seek 해야 하므로 바이너리로 열고 직접 디코딩한다.
    """
    path: Path = settings.log_dir_path / settings.LOG_FILE_NAME
    if not path.exists():
        return ""
    with path.open("rb") as handle:
        handle.seek(_log_offset)
        return handle.read().decode(settings.LOG_ENCODING)


# ======================================================================================
# 마스킹 — 문자열
# ======================================================================================
@pytest.mark.parametrize(
    "text",
    [
        "token=DUMMY-VALUE-1234",
        "password: DUMMY-VALUE-1234",
        'api_key="DUMMY-VALUE-1234"',
        "Authorization: Bearer DUMMY-VALUE-1234",
        "{'secret': 'DUMMY-VALUE-1234'}",
        "pwd=DUMMY-VALUE-1234;",
    ],
)
def test_마스킹_키가_들어간_문자열은_값이_가려진다(text: str) -> None:
    masked = tl.mask_text(text)
    assert "DUMMY-VALUE-1234" not in masked
    assert tl.MASK_TOKEN in masked


def test_마스킹_대상이_아닌_값은_그대로_남는다() -> None:
    text = "lot_id=LOT2026081300123, state=H"
    assert tl.mask_text(text) == text


def test_HTTP_헤더_덤프에서_Authorization_이_가려진다() -> None:
    dump = "{'Accept': 'application/vnd.github+json', 'Authorization': 'token ghp_DUMMYDUMMY'}"
    masked = tl.mask_text(dump)
    assert "ghp_DUMMYDUMMY" not in masked
    assert "application/vnd.github+json" in masked  # 무해한 헤더는 남는다


def test_예외_스택트레이스에_섞인_DSN_이_가려진다() -> None:
    trace = (
        "Traceback (most recent call last):\n"
        '  File "app/clients/oracle_client.py", line 10, in connect\n'
        f"oracledb.DatabaseError: DPY-6005: cannot connect to {settings.ORACLE_DSN}\n"
    )
    masked = tl.mask_text(trace)
    assert settings.ORACLE_DSN not in masked
    assert tl.MASK_TOKEN in masked


def test_설정에_담긴_실제_시크릿_값은_어디에_있든_가려진다() -> None:
    text = f"요청 실패. 사용한 토큰은 {settings.GITHUB_TOKEN} 이고 키는 {settings.LLM_API_KEY} 입니다."
    masked = tl.mask_text(text)
    assert settings.GITHUB_TOKEN not in masked
    assert settings.LLM_API_KEY not in masked


def test_시크릿_목록에_설정된_키가_모두_들어간다(monkeypatch: pytest.MonkeyPatch) -> None:
    # 새 시크릿 설정을 추가할 때 이 목록에 넣는 것을 잊지 않도록 고정한다.
    secrets_list = tl._collect_literal_secrets()
    for value in [settings.GITHUB_TOKEN, settings.LLM_API_KEY, settings.ORACLE_PASSWORD]:
        assert value in secrets_list


def test_URL_에_포함된_계정정보가_가려진다() -> None:
    masked = tl.mask_text("oracle://svc_user:S3cretPass@db-host:1521/PDB")
    assert "S3cretPass" not in masked


# ======================================================================================
# 마스킹 — 딕셔너리
# ======================================================================================
def test_딕셔너리의_마스킹_키는_값이_통째로_가려진다() -> None:
    masked = tl.mask_mapping({"token": "DUMMY-VALUE-1234", "repo": "dummy-TRACK"})
    assert masked["token"] == tl.MASK_TOKEN
    assert masked["repo"] == "dummy-TRACK"


def test_중첩_딕셔너리도_재귀적으로_마스킹된다() -> None:
    payload = {"headers": {"Authorization": "Bearer DUMMY-VALUE-1234"}, "body": {"lot_id": "L1"}}
    masked = tl.masker.mask_any(payload)
    assert masked["headers"]["Authorization"] == tl.MASK_TOKEN
    assert masked["body"]["lot_id"] == "L1"


def test_리스트_안의_문자열도_마스킹된다() -> None:
    masked = tl.masker.mask_any(["token=DUMMY-VALUE-1234", "정상 값"])
    assert "DUMMY-VALUE-1234" not in masked[0]
    assert masked[1] == "정상 값"


def test_settings_에서_뽑아_만든_딕셔너리도_마스킹된다() -> None:
    # settings 객체를 통째로 로깅하는 코드는 작성하지 않지만(R8),
    # 실수로 일부 값을 담아 넘기더라도 마스킹이 걸려야 한다.
    payload = {
        "GITHUB_TOKEN": settings.GITHUB_TOKEN,
        "ORACLE_PASSWORD": settings.ORACLE_PASSWORD,
        "GITHUB_BRANCH": settings.GITHUB_BRANCH,
    }
    masked = tl.mask_mapping(payload)
    assert masked["GITHUB_TOKEN"] == tl.MASK_TOKEN
    assert masked["ORACLE_PASSWORD"] == tl.MASK_TOKEN
    assert masked["GITHUB_BRANCH"] == settings.GITHUB_BRANCH


def test_DSN_축약은_계정정보를_남기지_않는다() -> None:
    assert tl.mask_dsn("svc/pw@db-host:1521/PDB") == f"{tl.MASK_TOKEN}@db-host:1521/PDB"
    assert tl.mask_dsn("") == tl.EMPTY_MARK


# ======================================================================================
# 필드 절단
# ======================================================================================
def test_긴_본문은_절단되고_마커가_남는다() -> None:
    trace = tl.TraceLogger(request_id="test01")
    long_body = "가" * (settings.LOG_MAX_FIELD_CHARS + 500)
    trace.log_tool_call(
        seq=1,
        tool_name="read_source",
        korean_desc="소스 본문 조회",
        args={"path": "a/b/C.java"},
        result="1~10행 (절단 없음)",
        elapsed_sec=0.1,
        body=long_body,
        body_label=("---- 소스 시작 ----", "---- 소스 끝 ----"),
    )
    trace.flush()
    content = _read_log()
    assert tl.TRUNCATE_MARKER in content
    assert len(content) < len(long_body) + 5000


def test_절단_상한_이하이면_마커가_없다() -> None:
    trace = tl.TraceLogger(request_id="test02")
    trace.log_tool_call(
        seq=1,
        tool_name="read_source",
        korean_desc="소스 본문 조회",
        args={"path": "a/b/C.java"},
        result="1~3행 (절단 없음)",
        elapsed_sec=0.1,
        body="짧은 본문",
    )
    trace.flush()
    assert tl.TRUNCATE_MARKER not in _read_log()


# ======================================================================================
# 요청 단위 포맷 / 한글 인코딩
# ======================================================================================
def test_요청_시작과_종료가_모두_기록된다() -> None:
    request = ExplainRequest(
        fail_code="TRK-1023",
        fail_comment="Lot is on HOLD state.",
        lot_id="LOT-TEST-001",
    )
    trace = tl.TraceLogger(request_id="abc123")
    trace.log_request_start(request)
    trace.log_request_end(success=True, elapsed_sec=1.23)
    content = _read_log()
    assert "요청 시작 | 요청번호: abc123" in content
    assert "요청 종료 | 요청번호: abc123 | 결과: 성공" in content


def test_실패시에도_종료_줄과_사유가_남는다() -> None:
    from app.errors import ErrorCode

    trace = tl.TraceLogger(request_id="fail01")
    trace.log_request_end(
        success=False,
        elapsed_sec=3.4,
        error_code=ErrorCode.E430_GITHUB_ERROR,
        reason="GHES 인증 실패. GITHUB_TOKEN 확인 필요",
    )
    content = _read_log()
    assert "결과: 실패" in content
    assert "오류코드: E430_GITHUB_ERROR" in content  # 에러 코드는 영문 원문 유지
    assert "실패 사유 : GHES 인증 실패" in content


def test_종료_줄은_중복_기록되지_않는다() -> None:
    trace = tl.TraceLogger(request_id="dup001")
    trace.log_request_end(success=True, elapsed_sec=1.0)
    trace.log_request_end(success=True, elapsed_sec=1.0)
    assert _read_log().count("요청 종료 | 요청번호: dup001") == 1


def test_한글_라벨이_깨지지_않고_기록된다() -> None:
    request = ExplainRequest(fail_code="TRK-1", fail_comment="test comment")
    trace = tl.TraceLogger(request_id="kor001")
    trace.log_request_start(request)
    trace.flush()
    content = _read_log()
    for label in ["[입력 정보]", "Fail 코드", "발생 시각", "설비 ID", "Glass ID"]:
        assert label in content


def test_값이_없는_입력필드는_없음으로_표기된다() -> None:
    request = ExplainRequest(fail_code="TRK-1", fail_comment="test", lot_id="")
    trace = tl.TraceLogger(request_id="none01")
    trace.log_request_start(request)
    trace.flush()
    assert tl.EMPTY_MARK in _read_log()


def test_인자_로그에_시크릿이_남지_않는다() -> None:
    trace = tl.TraceLogger(request_id="sec001")
    trace.log_tool_call(
        seq=1,
        tool_name="find_source_file",
        korean_desc="소스 파일 탐색",
        args={"repo": "dummy-TRACK", "token": settings.GITHUB_TOKEN},
        result="1건 매칭",
        elapsed_sec=0.5,
    )
    trace.flush()
    content = _read_log()
    assert settings.GITHUB_TOKEN not in content
    assert "repo=dummy-TRACK" in content


def test_차단된_SQL_은_원문_그대로_기록된다() -> None:
    trace = tl.TraceLogger(request_id="blk001")
    blocked_sql = "UPDATE SF_LOT SET STATE='N' WHERE LOT_ID='L1'"
    trace.log_sql_call(
        seq=1,
        purpose="Lot 상태 갱신",
        sql=blocked_sql,
        result="차단됨 — 금지 키워드 감지 (UPDATE). SELECT 구문만 실행 가능합니다",
        elapsed_sec=0.0,
    )
    trace.flush()
    content = _read_log()
    assert blocked_sql in content  # SQL 은 원문 그대로 (변형 금지)
    assert "차단됨" in content


def test_조회_결과가_표로_렌더링된다() -> None:
    table = tl.render_result_table(
        ["LOT_ID", "STATE", "HOLD_CODE"],
        [["LOT2026081300123", "H", "QA-HOLD"]],
    )
    assert "LOT_ID" in table
    assert "-+-" in table
    assert "QA-HOLD" in table


def test_요청번호는_매번_다르게_발급된다() -> None:
    ids = {tl.new_request_id() for _ in range(50)}
    assert len(ids) > 45
    assert all(len(value) == 6 for value in ids)


def test_컨텍스트에_설정한_추적로거를_가져올_수_있다() -> None:
    trace = tl.TraceLogger(request_id="ctx001")
    token = tl.set_current_trace(trace)
    try:
        assert tl.get_current_trace() is trace
    finally:
        tl.reset_current_trace(token)
    assert tl.get_current_trace() is not trace


def test_로그_디렉터리가_없으면_자동_생성된다(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "nested" / "logs"
    monkeypatch.setattr(settings, "LOG_DIR", str(target))
    tl.shutdown_logging()
    tl.init_logging()
    assert target.exists()
    tl.shutdown_logging()
