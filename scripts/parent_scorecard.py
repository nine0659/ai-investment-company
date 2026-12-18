"""모회사(투자자문 에이전트) 지난 추천 성적표 — 읽기 전용 (2026-12-18).

stock_recommendations의 모든 추천을 투자운영사와 같은 규칙으로 재현해 채점한다:
  - 진입: 추천일(장전 발행) 시가, 주말 발행이면 다음 거래일 시가
  - 청산: 추천의 손절가·목표가를 일봉으로 판정(시가 갭은 시가, 같은 날 둘 다 닿으면 손절), 최대 45거래일
  - 비용: 왕복 0.23%(거래세 0.20% + 수수료·슬리피지)
비교 대상(같은 진입일·같은 청산 규칙):
  ① 무작위 종목 50개(같은 손절·목표 거리 %) — 운으로 얻을 수 있는 결과 분포
  ② KOSPI200 ETF(069500) 같은 기간 보유
  ③ 대형 유동주 300종목 같은 기간 보유 중앙값
결과는 표준 출력. --save 옵션이면 요약을 system_settings('parent.scorecard')에 저장해
자회사들이 모회사 자료를 얼마나 믿을지 판단하는 근거로 쓴다(services/league/parent.py).
"""
import math
import random
import statistics as st
import sys
from datetime import date as _date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

COST = 0.0023
MAX_HOLD = 45
N_RANDOM = 50


def load():
    from db.database import get_conn
    with get_conn() as conn:
        recs = conn.execute(text("SELECT date, code, name, entry_price, stop_price, target_price, conviction "
                                 "FROM stock_recommendations ORDER BY date, id")).fetchall()
        snap = conn.execute(text("SELECT min(date) FROM universe_screen_daily")).scalar()
        uni = conn.execute(text("SELECT code, market FROM universe_screen_daily WHERE date=:d "
                                "ORDER BY mcap_eok DESC LIMIT 300"), {"d": snap}).fetchall() if snap else []
        mk = dict(conn.execute(text("SELECT code, market FROM universe_screen_daily WHERE date=(SELECT max(date) "
                                    "FROM universe_screen_daily)")).fetchall())
    return recs, uni, mk, snap


def bars(codes_mk: dict, start: str):
    import yfinance as yf
    tick = {c + (".KQ" if str(m or "").upper().startswith("KOSDAQ") else ".KS"): c for c, m in codes_mk.items()}
    out = {}
    items = list(tick)
    for i in range(0, len(items), 100):
        part = items[i:i + 100]
        df = yf.download(part + (["005930.KS"] if len(part) < 2 else []), start=start, group_by="ticker",
                         progress=False, threads=False, auto_adjust=False)
        for t in part:
            try:
                s = df[t].dropna(subset=["Open", "Close"])
                out[tick[t]] = [(d.strftime("%Y-%m-%d"), float(r["Open"]), float(r["High"]), float(r["Low"]), float(r["Close"]))
                                for d, r in s.iterrows() if r["Open"] > 0]
            except Exception:
                continue
    return out


def simulate(b, entry_day, stop_pct, target_pct):
    """(수익률, 보유일, 청산사유) — stop/target은 진입가 대비 %."""
    idx = next((k for k, x in enumerate(b) if x[0] >= entry_day), None)
    if idx is None:
        return None
    o = b[idx][1]
    stop = o * (1 - stop_pct / 100) if stop_pct else None
    tgt = o * (1 + target_pct / 100) if target_pct else None
    for k in range(idx, min(idx + MAX_HOLD, len(b))):
        d, op, hi, lo, cl = b[k]
        if k > idx and stop and op <= stop:
            return op / o - 1 - COST, k - idx + 1, "손절(갭)"
        if stop and lo <= stop:
            return stop / o - 1 - COST, k - idx + 1, "손절"
        if tgt and (op >= tgt if k > idx else False):
            return op / o - 1 - COST, k - idx + 1, "익절(갭)"
        if tgt and hi >= tgt:
            return tgt / o - 1 - COST, k - idx + 1, "익절"
    last = min(idx + MAX_HOLD, len(b)) - 1
    done = idx + MAX_HOLD <= len(b)
    return b[last][4] / o - 1 - COST, last - idx + 1, ("기간만료" if done else "보유중")


def hold(b, entry_day, n_days):
    idx = next((k for k, x in enumerate(b) if x[0] >= entry_day), None)
    if idx is None:
        return None
    last = min(idx + n_days, len(b)) - 1
    return b[last][4] / b[idx][1] - 1 - COST


def main():
    from db.database import init_db
    init_db()
    recs, uni, mk, snap = load()
    if not recs:
        print("모회사 추천 기록 없음")
        return
    print(f"[모회사 추천 성적표] 추천 {len(recs)}건 ({recs[0][0]} ~ {recs[-1][0]}), 비교 유니버스 {len(uni)}종목(스냅샷 {snap})")
    codes = {r[1]: mk.get(r[1], "") for r in recs}
    codes.update({c: m for c, m in uni})
    codes["069500"] = "KOSPI"
    start = (_date.fromisoformat(recs[0][0]) - timedelta(days=5)).isoformat()
    B = bars(codes, start)
    uni_codes = [c for c, _ in uni if c in B]
    rows = []
    for d, code, name, entry, stop, tgt, conv in recs:
        b = B.get(code)
        if not b:
            continue
        idx = next((k for k, x in enumerate(b) if x[0] >= d), None)
        if idx is None:
            continue
        o = b[idx][1]
        sp = (1 - stop / o) * 100 if stop and stop < o else None
        tp = (tgt / o - 1) * 100 if tgt and tgt > o else None
        if stop and o <= stop:
            continue                                  # 시가가 이미 손절가 아래 — 추종 불가
        res = simulate(b, d, sp or 15, tp)
        if not res:
            continue
        ret, held, why = res
        etf = hold(B.get("069500", []), d, held)
        med = st.median([x for x in (hold(B[c], d, held) for c in uni_codes) if x is not None] or [0])
        rng = random.Random(f"{d}:{code}")
        rnd = []
        for c in rng.sample(uni_codes, min(N_RANDOM, len(uni_codes))):
            r2 = simulate(B[c], d, sp or 15, tp)
            if r2:
                rnd.append(r2[0])
        pctile = sum(1 for x in rnd if ret > x) / len(rnd) * 100 if rnd else None
        rows.append({"d": d, "name": name, "conv": conv or "-", "ret": ret * 100, "held": held, "why": why,
                     "etf": (etf or 0) * 100, "med": med * 100, "rnd_med": st.median(rnd) * 100 if rnd else None,
                     "pctile": pctile})
    if not rows:
        print("시세가 있는 추천 없음")
        return
    n = len(rows)
    closed = [r for r in rows if r["why"] != "보유중"]
    ex_rnd = [r["ret"] - r["rnd_med"] for r in rows if r["rnd_med"] is not None]

    def tstat(xs):
        if len(xs) < 3:
            return None
        sd = st.stdev(xs)
        return st.mean(xs) / (sd / math.sqrt(len(xs))) if sd > 0 else None

    print(f"- 채점 {n}건(청산 {len(closed)} · 보유중 {n - len(closed)}), 왕복 비용 {COST * 100:.2f}% 차감")
    print(f"- 승률 {sum(1 for r in rows if r['ret'] > 0) / n * 100:.0f}% · 평균 {st.mean(r['ret'] for r in rows):+.2f}% · "
          f"중앙값 {st.median(r['ret'] for r in rows):+.2f}% · 평균 보유 {st.mean(r['held'] for r in rows):.1f}일")
    print(f"- 청산 사유: " + ", ".join(f"{k} {sum(1 for r in rows if r['why'] == k)}" for k in
                                     ("익절", "익절(갭)", "손절", "손절(갭)", "기간만료", "보유중")))
    print(f"- 같은 기간 KOSPI200 ETF 대비 평균 {st.mean(r['ret'] - r['etf'] for r in rows):+.2f}%p "
          f"(이긴 비율 {sum(1 for r in rows if r['ret'] > r['etf']) / n * 100:.0f}%)")
    print(f"- 같은 기간 대형주 300 중앙값 대비 평균 {st.mean(r['ret'] - r['med'] for r in rows):+.2f}%p "
          f"(이긴 비율 {sum(1 for r in rows if r['ret'] > r['med']) / n * 100:.0f}%)")
    pc = [r["pctile"] for r in rows if r["pctile"] is not None]
    t = tstat(ex_rnd)
    print(f"- 같은 규칙 무작위 종목 대비: 평균 백분위 {st.mean(pc):.0f}(50이 운 수준) · 무작위 중앙값 대비 평균 "
          f"{st.mean(ex_rnd):+.2f}%p · t값 {'N/A' if t is None else f'{t:.2f}'} (|t|≥2면 우연이 아닐 가능성↑, 기간 겹침으로 과대평가될 수 있음)")
    for cv in sorted({r["conv"] for r in rows}):
        sub = [r for r in rows if r["conv"] == cv]
        print(f"  · 확신도 {cv}: {len(sub)}건 평균 {st.mean(r['ret'] for r in sub):+.2f}% · 무작위 대비 백분위 "
              f"{st.mean([r['pctile'] for r in sub if r['pctile'] is not None] or [0]):.0f}")
    print("- 건별: 추천일 | 종목 | 확신도 | 수익률 | 보유 | 사유 | ETF | 무작위 백분위")
    for r in rows:
        print(f"  {r['d']} | {r['name']} | {r['conv']} | {r['ret']:+.1f}% | {r['held']}일 | {r['why']} | {r['etf']:+.1f}% | "
              f"{'-' if r['pctile'] is None else f'{r['pctile']:.0f}'}")
    if n < 30:
        print(f"⚠️ 표본 {n}건 — 결론이 아니라 방향 확인용입니다(30건 이상 권장).")
    if "--save" in sys.argv:
        import json
        from datetime import datetime
        from db.database import get_conn
        summary = (f"모회사 추천 {n}건({rows[0]['d']}~{rows[-1]['d']}, 청산 {len(closed)}) 같은 규칙 재현: 승률 "
                   f"{sum(1 for r in rows if r['ret'] > 0) / n * 100:.0f}%, 평균 {st.mean(r['ret'] for r in rows):+.1f}%, "
                   f"손절 {sum(1 for r in rows if '손절' in r['why'])}·익절 {sum(1 for r in rows if '익절' in r['why'])}, "
                   f"ETF 대비 {st.mean(r['ret'] - r['etf'] for r in rows):+.1f}%p, 같은 규칙 무작위 종목 대비 평균 백분위 "
                   f"{st.mean(pc):.0f}(50=운 수준){' — 표본 부족, 방향 참고만' if n < 30 else ''}")
        with get_conn() as conn:
            conn.execute(text("DELETE FROM system_settings WHERE key='parent.scorecard'"))
            conn.execute(text("INSERT INTO system_settings (key, value) VALUES ('parent.scorecard', :v)"),
                         {"v": json.dumps({"as_of": datetime.now().strftime("%Y-%m-%d"), "summary": summary,
                                           "n": n, "avg_pctile": st.mean(pc)}, ensure_ascii=False)})
        print("[저장] system_settings parent.scorecard")


if __name__ == "__main__":
    main()
