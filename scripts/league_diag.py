"""투자운영사 진단(장부는 읽기만, 화면 캐시만 갱신)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import time

from sqlalchemy import text

from db.database import get_conn

with get_conn() as c:
    print("== job_runs league_daily ==")
    for r in c.execute(text("SELECT date, status, detail, created_at FROM job_runs WHERE job_name='league_daily' ORDER BY id DESC LIMIT 4")):
        print(" ", tuple(r))
    cfg = json.loads(c.execute(text("SELECT value FROM system_settings WHERE key='league.config'")).scalar() or "{}")
    print("== 설정 ==", {k: cfg.get(k) for k in ("version", "n_twins", "twin_window_from")}, cfg.get("graduation"))
    print("  개정:", cfg.get("amendments"))
    for k in ("llm.credit", "league.run.flags", "league.grad.track"):
        print(f"== {k} ==", c.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": k}).scalar())
    nxt = c.execute(text("SELECT max(date) FROM ai_inv_decisions")).scalar()
    print("== 다음 주문일", nxt)
    print("  주문 기록 수(전체/새 쌍둥이 r10~):",
          c.execute(text("SELECT count(*) FROM ai_inv_decisions WHERE date=:d"), {"d": nxt}).scalar(),
          c.execute(text("SELECT count(*) FROM ai_inv_decisions WHERE date=:d AND portfolio LIKE '%~r%' "
                         "AND portfolio NOT LIKE '%~rule' AND CAST(substr(portfolio, length(portfolio)-1, 2) AS INTEGER) >= 10"), {"d": nxt}).scalar())
    print("  모델:", c.execute(text("SELECT model, count(*) FROM ai_inv_decisions WHERE date=:d GROUP BY model"), {"d": nxt}).fetchall())
    print("  본 투자자 상태:", c.execute(text("SELECT portfolio, status, substr(orders_json,1,120) FROM ai_inv_decisions "
                                       "WHERE date=:d AND portfolio NOT LIKE '%~%' ORDER BY portfolio"), {"d": nxt}).fetchall())
    print("  국면:", c.execute(text("SELECT date, regime FROM ai_inv_benchmarks ORDER BY date DESC LIMIT 3")).fetchall())
    print("  체결 날짜별:", c.execute(text("SELECT date, count(*) FROM ai_inv_trades GROUP BY date ORDER BY date")).fetchall())

from clients.naver_client import stock_day_bar
print("네이버 일봉 시험(005930, 12/23):", stock_day_bar("005930", "2026-12-23"))
import yfinance as yf
for code in ("033240", "295310", "494120"):
    nb = stock_day_bar(code, "2026-12-23")
    yb = None
    for suf in (".KS", ".KQ"):
        h = yf.Ticker(code + suf).history(start="2026-12-22", end="2026-12-25", auto_adjust=False)
        if len(h):
            yb = {k: round(float(h[k].iloc[-1]), 1) for k in ("Open", "High", "Low", "Close")} | {"date": str(h.index[-1])[:10], "suf": suf}
            break
    print("보류 종목", code, "네이버", nb, "야후", yb)
with get_conn() as c:
    print("  보류 종목 보유/주문:", c.execute(text("SELECT portfolio, positions_json FROM ai_inv_nav WHERE date='2026-12-23' AND portfolio NOT LIKE '%~%' "
                                          "AND (positions_json LIKE '%033240%' OR positions_json LIKE '%295310%' OR positions_json LIKE '%494120%')")).fetchall())

from services.league.report import cached_snapshot, refresh_cache
t = time.time(); refresh_cache(); print(f"화면 캐시 갱신: {time.time()-t:.1f}s")
t = time.time(); s = cached_snapshot()
print(f"캐시 조회: {time.time()-t:.2f}s, 크기 {len(json.dumps(s, ensure_ascii=False))/1024:.0f}KB, day={s.get('day')}, 경고={s.get('warnings')}")
