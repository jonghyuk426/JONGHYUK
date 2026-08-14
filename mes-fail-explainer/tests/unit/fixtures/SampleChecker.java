package com.example.mes.tracking;

import java.util.List;

/**
 * 테스트용 샘플 클래스.
 * 사내 실제 소스가 아니라 단위 테스트를 위해 작성한 가상의 코드다.
 */
public class SampleChecker {

    /** 상태 코드 상수. 주석은 절대 제거되지 않아야 한다. */
    private static final String STATE_HOLD = "H";

    // 문자열 안에 중괄호가 들어가도 짝 맞추기가 깨지면 안 된다.
    private static final String TRICKY = "if (a) { return; } // 가짜 주석";

    /**
     * Lot 이 다음 공정으로 이동 가능한지 확인한다.
     *
     * @param lotId 검사 대상 Lot ID
     * @return 이동 가능하면 true
     */
    public boolean checkMovable(String lotId) throws IllegalStateException {
        // 이 주석은 LLM 추론에 중요한 근거가 된다.
        String sql = "SELECT LOT_ID, STATE, HOLD_CODE FROM SF_LOT WHERE LOT_ID = ?";
        if (lotId == null) {
            return false;
        }
        String state = queryState(sql, lotId);
        if (STATE_HOLD.equals(state)) {
            // Lot is on HOLD state. cannot move to next step.
            throw new IllegalStateException("Lot is on HOLD state. cannot move to next step.");
        }
        return true;
    }

    private String queryState(String sql, String lotId) {
        return "N";
    }

    /** 인터페이스처럼 본문 없는 선언은 메서드 탐색 대상이 아니다. */
    public abstract static class AbstractPart {
        public abstract void noBodyHere(String value);
    }

    public List<String> collect() {
        // checkMovable 를 호출하는 위치. 선언이 아니라 호출이므로 탐색에서 걸리면 안 된다.
        this.checkMovable("L1");
        return List.of();
    }
}
