"""텔레그램 정기 브리핑 발송 스위치 (2026-12-21 사용자 요청).

분석·생성·DB 저장은 그대로 돌리고 '보내기'만 끈다 — AI 투자운영사 자회사들이 모회사 결과물을 매일 입력으로
쓰므로 생성까지 멈추면 자회사가 재료를 잃는다. 사용자는 결과를 앱(/league 모회사 화면)에서 필요할 때 본다.

끄는 것: 장전·마감 브리핑(+비중 점검·시장 배경 요약·발송 보류 알림), 주간 추천, 신규편입 승인 카드,
종목 발굴(+워치리스트 승인 카드), 일일 발굴·공시 요약, 반등 스크리너(정기), 주간 복기, 월간 투자관.
남기는 것: 보유 종목 공시 즉시 알림, 장중 이상 신호(실시간·긴급 모니터), 08:05 시스템 장애 경보,
봇 명령에 대한 응답(사용자가 직접 요청한 것).

기본값은 '끔'. 텔레그램 `/briefing on`으로 다시 켠다(`/briefing off`로 끔).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

KEY = "notify.briefings"


def briefings_muted() -> bool:
    import os
    env = os.getenv("NOTIFY_BRIEFINGS", "").strip().lower()   # 환경변수가 있으면 우선(테스트·비상용)
    if env in ("on", "off"):
        return env == "off"
    try:
        from sqlalchemy import text
        from db.database import get_conn
        with get_conn() as conn:
            v = conn.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": KEY}).scalar()
        return (v or "off").strip().lower() != "on"
    except Exception as e:                # 설정을 못 읽으면 사용자 요청대로 '끔'
        logger.warning("[발송정책] 설정 조회 실패 — 정기 브리핑 발송 안 함: %s", e)
        return True


def set_briefings(on: bool) -> bool:
    from services.profile_service import set_setting_raw
    return set_setting_raw(KEY, "on" if on else "off")


def skip(what: str) -> bool:
    """정기 브리핑 발송을 건너뛸지. 건너뛰면 로그를 남긴다(생성·저장은 이미 끝난 뒤)."""
    if briefings_muted():
        logger.info("[발송정책] 정기 브리핑 발송 꺼짐 — '%s' 생성·저장만 하고 발송 안 함", what)
        return True
    return False
