"""투자운영사 진단(장부는 읽기만, 화면 캐시만 갱신): 예약 주문·실행 기록·화면 데이터 계산 시간·운영 서버 응답 시간."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import time
import urllib.request

from sqlalchemy import text

from db.database import get_conn

with get_conn() as c:
    print("== 예약/체결 주문(ai_inv_decisions, 12/17 이후, 쌍둥이 제외) ==")
    for r in c.execute(text("SELECT date, portfolio, status, substr(orders_json,1,160) FROM ai_inv_decisions "
                            "WHERE date>='2026-12-17' AND portfolio NOT LIKE '%~%' ORDER BY date, portfolio")):
        print(" ", tuple(r))
    print("== 체결(ai_inv_trades) 날짜별 건수 ==")
    for r in c.execute(text("SELECT date, count(*) FROM ai_inv_trades GROUP BY date ORDER BY date")):
        print(" ", tuple(r))
    print("== job_runs league_daily ==")
    for r in c.execute(text("SELECT * FROM job_runs WHERE job_name='league_daily' ORDER BY 1 DESC LIMIT 6")):
        print(" ", tuple(r)[:6])
    print("== NAV 마지막 날짜 ==")
    print(" ", c.execute(text("SELECT max(date), count(distinct portfolio) FROM ai_inv_nav")).fetchone())

from services.league.report import cached_snapshot, refresh_cache
t = time.time(); refresh_cache(); print(f"화면 캐시 갱신(전체 계산): {time.time()-t:.1f}s")
t = time.time(); s = cached_snapshot()
print(f"캐시 조회: {time.time()-t:.2f}s, 크기 {len(json.dumps(s, ensure_ascii=False))/1024:.0f}KB, day={s.get('day')}")

for path in ("/health", "/health", "/api/status"):
    t = time.time()
    try:
        urllib.request.urlopen("https://ai-investment-company.onrender.com" + path, timeout=120).read()
        print(f"운영 {path}: {time.time()-t:.1f}s")
    except Exception as e:
        print(f"운영 {path}: 실패 {e} ({time.time()-t:.1f}s)")
