"""단위 테스트 공통 설정.

단위 테스트는 **외부 접속 정보 없이 항상 실행 가능**해야 한다 (CLAUDE.md §8).
따라서 실제 ``.env`` 대신 더미 값을 프로세스 환경변수로 주입한다.
실제 토큰 형태를 쓰지 않고 명백한 더미 값만 사용한다.

로그는 프로젝트의 ``logs/`` 한 곳에 모은다(``LOG_DIR`` 을 지정하지 않아 기본값이 적용된다).
운영은 별도 서버에서 자체 ``LOG_DIR`` 로 돌아가므로, 로컬에서까지 경로를 나눌 이유가 없다.

.. warning::
    로그 검증 테스트(``test_log_mask.py``, ``test_end_to_end.py``)는 각 테스트 시작 시
    **로그 파일을 삭제**한다. 직전에 로컬에서 서버를 띄워 남긴 기록이 있다면 함께 지워진다.
    보존이 필요하면 테스트 전에 파일을 복사해 두거나 ``LOG_DIR`` 을 따로 지정해 실행한다.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 테스트가 프로젝트 루트를 import 경로로 인식하도록 한다.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# app.config 를 import 하기 전에 더미 환경을 구성한다.
# 존재하지 않는 경로를 가리켜 개발자의 실제 .env 가 섞여 들어오는 것을 막는다.
os.environ["MES_FAIL_ENV_FILE"] = str(_PROJECT_ROOT / ".env.test-nonexistent")

_DUMMY_ENV: dict[str, str] = {
    "LLM_URL": "http://llm.invalid/dummy",
    "LLM_API_KEY": "DUMMY-LLM-KEY-0000",
    "GITHUB_API_BASE": "http://ghes.invalid/api/v3",
    "GITHUB_TOKEN": "DUMMY-GITHUB-TOKEN-0000",
    "GITHUB_ORG": "dummy-org",
    "GITHUB_REPO_PREFIX": "dummy-",
    "ORACLE_USER": "dummy_user",
    "ORACLE_PASSWORD": "DUMMY-PASSWORD-0000",
    "ORACLE_DSN": "dummy-host:1521/DUMMYPDB",
    "ALARM_COL_FAIL_CODE": "FAIL_CODE",
    "ALARM_COL_FAIL_COMMENT": "FAIL_COMMENT",
    "ALARM_COL_LOT_ID": "LOT_ID",
    "ALARM_COL_CST_ID": "CST_ID",
    "ALARM_COL_EQP_ID": "EQP_ID",
    "ALARM_COL_OCCUR_TIME": "OCCUR_TIME",
    # LOG_DIR 은 일부러 지정하지 않는다. Settings 기본값(./logs)이 적용되어
    # 테스트 로그도 프로젝트의 logs/ 한 곳에 모인다.
    # 운영 환경은 별도 서버에서 자체 LOG_DIR 로 운영하므로 여기서 분리할 이유가 없다.
    "LOG_CONSOLE_ENABLED": "false",
}
for _key, _value in _DUMMY_ENV.items():
    os.environ.setdefault(_key, _value)
