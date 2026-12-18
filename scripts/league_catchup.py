"""AI 투자운영사 자동 재시도 (GH Actions league-catchup.yml, 평일 19:20·21:20 KST).

Render의 18:05 league_daily가 실패했거나(일봉 미갱신·오류) 아예 돌지 않은 날만 같은 날 다시 실행한다.
정상이면 아무것도 하지 않는다. 사용자는 리그 관련 텔레그램 알림을 원하지 않으므로 발송하지 않고,
결과는 job_runs → 웹 /league 상단 배너로만 보인다. 워크플로가 '실패'로 끝나 GitHub 메일이 가지 않도록
항상 종료 코드 0으로 끝낸다(결과는 로그·DB에 남는다).
"""
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402


def main() -> None:
    from db.database import get_conn, init_db
    from services.league.engine import run_daily
    from utils.market_calendar import is_krx_trading_day
    init_db()
    now = datetime.now(ZoneInfo("Asia/Seoul"))
    day = now.strftime("%Y-%m-%d")
    if not is_krx_trading_day(now.date()) or (now.hour, now.minute) < (16, 30):
        print(f"[투자운영사 재시도] {day} 대상 아님(휴장 또는 장 마감 전)")
        return
    with get_conn() as conn:
        ok = conn.execute(text("SELECT 1 FROM job_runs WHERE date=:d AND job_name='league_daily' AND status='success' "
                               "LIMIT 1"), {"d": day}).fetchone()
    if ok:
        print(f"[투자운영사 재시도] {day} 이미 정상 처리됨 — 스킵")
        return
    try:
        res = run_daily(day)
        print(f"[투자운영사 재시도] {day} → {res['status']}: {res['detail']}")
    except Exception as e:
        from services.job_ledger import record_job
        record_job("league_daily", "fail", f"재시도 오류: {e}"[:300])
        print(f"[투자운영사 재시도] {day} 오류: {e}")


if __name__ == "__main__":
    main()
