"""
services/league/report.py — AI 투자운영사 성적표 (전부 코드 계산, LLM 없음, 2026-12-17)

수익률 라벨 규칙(CLAUDE.md): 모든 금액·수익률은 "가상 투자자의 모의 장부 기준, 비용 차감 후"다.
"""
from __future__ import annotations

import json
import math
import logging
from datetime import date as _date

from sqlalchemy import text

from services.league.strategies import STRATEGIES

logger = logging.getLogger(__name__)


def _conn():
    from db.database import get_conn
    return get_conn()


_SERIES_CACHE: dict | None = None   # 화면용 일괄 조회 캐시 {portfolio: [(date, nav)]} — 포트폴리오별 쿼리 수백 번 방지


def _load_all_series(until: str | None) -> dict:
    q = "SELECT portfolio, date, nav FROM ai_inv_nav" + (" WHERE date <= :u" if until else "") + " ORDER BY date"
    out: dict[str, list] = {}
    with _conn() as conn:
        for pf, d, n in conn.execute(text(q), {"u": until}).fetchall():
            out.setdefault(pf, []).append((d, float(n)))
    return out


def series(pf: str, until: str | None = None) -> list[tuple[str, float]]:
    if _SERIES_CACHE is not None:
        return [(d, n) for d, n in _SERIES_CACHE.get(pf, []) if until is None or d <= until]
    q = "SELECT date, nav FROM ai_inv_nav WHERE portfolio=:p" + (" AND date <= :u" if until else "") + " ORDER BY date"
    with _conn() as conn:
        return [(d, float(n)) for d, n in conn.execute(text(q), {"p": pf, "u": until}).fetchall()]


def stats(navs: list[float], capital: float, rf_annual_pct: float = 0.0) -> dict:
    """누적수익률·최대낙폭·연환산 변동성·샤프."""
    if not navs:
        return {}
    s = [capital] + navs
    rets = [s[i] / s[i - 1] - 1 for i in range(1, len(s))]
    peak, mdd = s[0], 0.0
    for v in s:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    out = {"return_pct": (navs[-1] / capital - 1) * 100, "mdd_pct": mdd * 100, "sharpe": None, "vol_pct": None}
    if len(rets) >= 2:
        m = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
        out["vol_pct"] = sd * math.sqrt(252) * 100
        out["sharpe"] = (m - rf_annual_pct / 100 / 252) / sd * math.sqrt(252) if sd > 0 else None
    return out


def rate_return_pct(start: str, end: str, rates: list[tuple[str, float]], start_rate: float | None) -> float | None:
    """기준금리 일할 누적(달력일/365)."""
    if start_rate is None and not rates:
        return None
    g, cur, prev = 1.0, start_rate if start_rate is not None else rates[0][1], _date.fromisoformat(start)
    for d, r in rates:
        dd = _date.fromisoformat(d)
        if dd > prev:
            g *= 1 + (cur or 0) / 100 * (dd - prev).days / 365
            prev = dd
        cur = r if r is not None else cur
    e = _date.fromisoformat(end)
    if e > prev:
        g *= 1 + (cur or 0) / 100 * (e - prev).days / 365
    return (g - 1) * 100


def _nav_before(s: list[tuple[str, float]], cutoff: str, capital: float) -> float:
    prev = [n for d, n in s if d < cutoff]
    return prev[-1] if prev else capital


def execution_stats(pf: str, until: str | None = None) -> dict:
    """청산 거래 기반 실행력 지표."""
    q = "SELECT side, qty, price, fee, tax, pnl, reason, ref_price, hold_days FROM ai_inv_trades WHERE portfolio=:p"
    q += " AND date <= :u" if until else ""
    with _conn() as conn:
        rows = conn.execute(text(q), {"p": pf, "u": until}).fetchall()
    sells = [r for r in rows if r[0] == "sell" and r[5] is not None]
    wins = [r[5] for r in sells if r[5] > 0]
    losses = [r[5] for r in sells if r[5] <= 0]
    stops = [r for r in sells if r[6] and "손절" in r[6]]
    gaps = [(r[2] / r[7] - 1) * 100 for r in stops if r[7]]
    holds = [r[8] for r in sells if r[8] is not None]
    return {
        "buys": sum(1 for r in rows if r[0] == "buy"), "closed": len(sells),
        "win_rate": len(wins) / len(sells) * 100 if sells else None,
        "avg_win": sum(wins) / len(wins) if wins else None, "avg_loss": sum(losses) / len(losses) if losses else None,
        "payoff": (sum(wins) / len(wins)) / abs(sum(losses) / len(losses)) if wins and losses and sum(losses) else None,
        "realized": sum(r[5] for r in sells),
        "stops": len(stops), "stop_gap_avg": sum(gaps) / len(gaps) if gaps else None,
        "targets": sum(1 for r in sells if r[6] and "익절" in r[6]),
        "time_exits": sum(1 for r in sells if r[6] and "보유기간" in r[6]),
        "rule_exits": sum(1 for r in sells if r[6] and ("이탈" in r[6] or "복귀" in r[6])),
        "rebal_exits": sum(1 for r in sells if r[6] and ("리밸런싱" in r[6] or "비중" in r[6])),
        "avg_hold": sum(holds) / len(holds) if holds else None,
        "costs": sum((r[3] or 0) + (r[4] or 0) for r in rows),
        "traded": sum(r[1] * r[2] for r in rows),
    }


def investor_summary(sid: str, cfg: dict, day: str, bench: list) -> dict | None:
    cap = float(cfg["capital"])
    sc = (cfg.get("strategies") or {}).get(sid)
    if not sc:                      # 이 리그 설정에 없는 투자자(버전 전환 직후 등) — 화면 전체가 깨지지 않게 건너뛴다
        return None
    s = series(sid, day)
    if not s:
        return None
    rf = next((r for _, _, r in reversed(bench) if r is not None), cfg.get("base_rate")) or 0.0
    navs = [n for _, n in s]
    st = stats(navs, cap, rf)
    d = _date.fromisoformat(day)
    week_start = _date.fromordinal(d.toordinal() - d.weekday()).isoformat()
    month_start = day[:8] + "01"
    nav = navs[-1]
    month_base = _nav_before(s, month_start, cap)
    tdays = len(s)
    months = tdays / 21
    tgt = sc["monthly_target_pct"]
    target_cum = ((1 + tgt / 100) ** months - 1) * 100 if months > 0 else 0
    milestones = []
    for m in (tgt, 5.0, 10.0, 20.0):
        hit = next(((dd, k + 1) for k, (dd, n) in enumerate(s) if (n / cap - 1) * 100 >= m), None)
        milestones.append((m, hit))
    tw, my_cmp, window = twin_compare(sid, cfg, day, s)
    beat = sum(1 for r in tw if my_cmp > r)
    ex = execution_stats(sid, day)
    fail_days = judgment_fail_days(sid)
    out = {"id": sid, "name": sc["name"], "sc": sc, "nav": nav, "days": tdays, "stats": st,
           "cum_amt": nav - cap, "today_amt": nav - (navs[-2] if len(navs) > 1 else cap),
           "week_amt": nav - _nav_before(s, week_start, cap), "month_amt": nav - month_base,
           "month_pct": (nav / month_base - 1) * 100, "monthly_target_pct": tgt,
           "target_cum_pct": target_cum, "milestones": milestones,
           "twins": tw, "twin_beat_pct": beat / len(tw) * 100 if tw else None,
           "twin_median": tw[len(tw) // 2] if tw else None, "twin_window": window, "twin_n": len(tw), "ex": ex,
           "fail_days": fail_days, "fail_pct": fail_days / tdays * 100 if tdays else 0.0,
           "regimes": regime_returns(s, cap, day),
           "positions": json.loads(_last_positions(sid, day) or "{}")}
    out["unrealized"] = out["cum_amt"] - ex["realized"]
    out["dates"] = [d for d, _ in s]
    return out


def _window_return(s: list[tuple[str, float]], start: str, cap: float) -> float | None:
    inside = [n for d, n in s if d >= start]
    if not inside:
        return None
    return (inside[-1] / _nav_before(s, start, cap) - 1) * 100


def twin_compare(sid: str, cfg: dict, day: str, s: list) -> tuple[list[float], float, str]:
    """(쌍둥이 수익률들, 비교할 본인 수익률, 구간 라벨). 2026-12-23 쌍둥이를 10→100명으로 늘리며 기존 장부는 유지했으므로
    새 쌍둥이가 생긴 날(twin_window_from)부터 같은 구간끼리만 비교한다. 그 전까지는 처음 10명과 전체 기간 비교."""
    from services.league.engine import LEGACY_TWINS
    cap = float(cfg["capital"])
    w = cfg.get("twin_window_from")
    if w and w <= day:
        mine = _window_return(s, w, cap)
        if mine is not None:
            tw = sorted(r for r in (_window_return(series(f"{sid}~r{j:02d}", day), w, cap)
                                    for j in range(cfg.get("n_twins", LEGACY_TWINS))) if r is not None)
            return tw, mine, f"{w}부터"
    n = LEGACY_TWINS if w else cfg.get("n_twins", LEGACY_TWINS)
    tw = sorted(t["return_pct"] for t in (stats([x for _, x in series(f"{sid}~r{j:02d}", day)], cap) for j in range(n)) if t)
    return tw, (s[-1][1] / cap - 1) * 100 if s else 0.0, "전체 기간"


def judgment_fail_days(pf: str) -> int:
    """AI 판단 불가(호출 실패·응답 해석 실패)로 기록된 날 수 — 관망과 구분해 성적표에 표시(2026-12-23)."""
    try:
        with _conn() as conn:
            return int(conn.execute(text("SELECT count(*) FROM ai_inv_decisions WHERE portfolio=:p "
                                         "AND status IN ('llm_fail','parse_fail')"), {"p": pf}).scalar() or 0)
    except Exception:
        return 0


_REGIME_CACHE: dict | None = None


def _regimes(day: str) -> dict[str, str]:
    global _REGIME_CACHE
    if _REGIME_CACHE is not None:
        return _REGIME_CACHE
    try:
        with _conn() as conn:
            rows = conn.execute(text("SELECT date, regime FROM ai_inv_benchmarks WHERE date<=:d AND regime IS NOT NULL"),
                                {"d": day}).fetchall()
        return {d: g for d, g in rows}
    except Exception:
        return {}


def regime_returns(s: list[tuple[str, float]], cap: float, day: str) -> list[dict]:
    """시장 국면(상승·횡보·하락)별 운용일 수와 그 날들만 이어 붙인 수익률(2026-12-23)."""
    rg = _regimes(day)
    acc: dict[str, list] = {}
    prev = cap
    for d, n in s:
        g = rg.get(d)
        if g:
            a = acc.setdefault(g, [0, 1.0])
            a[0] += 1
            a[1] *= n / prev if prev else 1.0
        prev = n
    order = {"상승": 0, "횡보": 1, "하락": 2}
    return [{"regime": g, "days": a[0], "return_pct": (a[1] - 1) * 100}
            for g, a in sorted(acc.items(), key=lambda kv: order.get(kv[0], 9))]


def _last_positions(pf: str, day: str) -> str | None:
    with _conn() as conn:
        return conn.execute(text("SELECT positions_json FROM ai_inv_nav WHERE portfolio=:p AND date<=:d "
                                 "ORDER BY date DESC LIMIT 1"), {"p": pf, "d": day}).scalar()


GRAD_TRACK_KEY = "league.grad.track"


def _grad_track() -> dict:
    try:
        with _conn() as conn:
            raw = conn.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": GRAD_TRACK_KEY}).scalar()
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


def graduation(inv: dict, cfg: dict, kospi_pct, rate_pct, etf: dict | None = None,
               track: dict | None = None) -> tuple[str, list[str]]:
    """(판정, 근거). 판정: 표본 부족 | 미달 | 재확인 중 | 통과. etf = KOSPI200 ETF 단순보유 stats.
    track이 주어지면 1차 통과 뒤 confirm_days 동안 계속 통과해야 '통과'(2026-12-23)."""
    verdict, why = _graduation_base(inv, cfg, kospi_pct, rate_pct, etf)
    need = cfg["graduation"].get("confirm_days")
    if verdict != "통과" or track is None or not need:
        return verdict, why
    first = track.get(inv["id"])
    done = sum(1 for d in inv.get("dates", []) if first and d > first)
    if not first or done < need:
        return "재확인 중", [f"1차 통과 {first or '오늘'} — 재확인 {done}/{need}거래일 (이 기간에도 계속 통과해야 졸업)"]
    return "통과", [f"1차 통과 {first} 이후 {done}거래일 계속 통과"]


def update_graduation_tracking(day: str) -> dict:
    """정산 직후 호출: 1차 통과일을 기록하고, 기준에서 떨어지면 지운다(재확인 기간 처음부터 다시)."""
    from services.profile_service import set_setting_raw
    cfg, bench = _load(day)
    if not cfg:
        return {}
    kospi, rate, _ = _bench_pcts(cfg, bench, day)
    etf = _etf_stats(cfg, day)
    track = _grad_track()
    for st in STRATEGIES:
        inv = investor_summary(st.id, cfg, day, bench)
        if not inv:
            continue
        ok = _graduation_base(inv, cfg, kospi, rate, etf)[0] == "통과"
        if ok and not track.get(st.id):
            track[st.id] = day
        elif not ok:
            track.pop(st.id, None)
    set_setting_raw(GRAD_TRACK_KEY, json.dumps(track))
    return track


def _graduation_base(inv: dict, cfg: dict, kospi_pct, rate_pct, etf: dict | None = None) -> tuple[str, list[str]]:
    g = cfg["graduation"]
    why = []
    monthly = inv["sc"]["mode"] == "monthly"
    if g.get("min_months_all") and inv["days"] < g["min_months_all"] * 21:
        return "표본 부족", [f"운용 {inv['days']}거래일 < 최소 {g['min_months_all']}개월"]
    if monthly and inv["days"] < g["min_months_monthly"] * 21:
        return "표본 부족", [f"운용 {inv['days']}거래일 < {g['min_months_monthly']}개월"]
    if not monthly and inv["ex"]["closed"] < g["min_closed_trades"]:
        return "표본 부족", [f"청산 {inv['ex']['closed']}건 < {g['min_closed_trades']}건"]
    ok = True
    r = inv["stats"]["return_pct"]
    if inv["twin_beat_pct"] is None or inv["twin_beat_pct"] < g["beat_twins_share"]:
        ok = False
        why.append(f"무작위 대조군 {inv['twin_beat_pct'] or 0:.0f}% 앞섬(기준 {g['beat_twins_share']}%)")
    if inv["stats"]["mdd_pct"] < g["max_mdd_pct"]:
        ok = False
        why.append(f"최대낙폭 {inv['stats']['mdd_pct']:.1f}% (한도 {g['max_mdd_pct']}%)")
    if g["beat_kospi_and_rate"]:
        if kospi_pct is None or r <= kospi_pct:
            ok = False
            why.append("KOSPI 미달")
        if rate_pct is None or r <= rate_pct:
            ok = False
            why.append("기준금리 누적 미달")
    if g.get("beat_etf") and (not etf or r <= etf.get("return_pct", float("inf"))):
        ok = False
        why.append("KOSPI200 ETF 단순보유 미달")
    if g.get("mdd_not_worse_than_etf") and etf and inv["stats"]["mdd_pct"] < etf.get("mdd_pct", 0):
        ok = False
        why.append(f"최대낙폭이 ETF({etf['mdd_pct']:.1f}%)보다 큼")
    if g.get("min_regimes"):
        seen = [r["regime"] for r in inv.get("regimes", []) if r["days"] >= g.get("regime_min_days", 20)]
        if len(seen) < g["min_regimes"]:
            ok = False
            why.append(f"겪은 시장 국면 {len(seen)}가지({', '.join(seen) or '없음'}) < {g['min_regimes']}가지")
    if g.get("max_judgment_fail_pct") is not None and inv.get("fail_pct", 0) > g["max_judgment_fail_pct"]:
        ok = False
        why.append(f"AI 판단 불가일 {inv['fail_pct']:.1f}% (한도 {g['max_judgment_fail_pct']}%)")
    return ("통과" if ok else "미달"), why


def _etf_stats(cfg: dict, day: str) -> dict:
    return stats([n for _, n in series("etf", day)], float(cfg["capital"]))


def _won(v: float) -> str:
    sign = "+" if v >= 0 else "-"
    v = abs(v)
    return f"{sign}{v / 10_000:,.1f}만원" if v >= 10_000 else f"{sign}{v:,.0f}원"


def _pct(v, nd=1):
    return "N/A" if v is None else f"{v:+.{nd}f}%"


def _names(codes) -> dict[str, str]:
    codes = list(set(codes))
    if not codes:
        return {}
    with _conn() as conn:
        rows = conn.execute(text("SELECT code, name FROM universe_screen_daily WHERE date=(SELECT max(date) FROM universe_screen_daily)")).fetchall()
    m = {c: n for c, n in rows}
    m["069500"] = "KODEX 200"
    return {c: m.get(c, c) for c in codes}


def _load(day: str):
    from services.league.engine import load_config
    cfg = load_config()
    with _conn() as conn:
        bench = conn.execute(text("SELECT date, kospi, base_rate FROM ai_inv_benchmarks WHERE date<=:d ORDER BY date"),
                             {"d": day}).fetchall()
    return cfg, bench


def _bench_pcts(cfg, bench, day):
    k_last = next((k for _, k, _ in reversed(bench) if k), None)
    kospi = (k_last / cfg["base_kospi"] - 1) * 100 if k_last and cfg.get("base_kospi") else None
    rate = rate_return_pct(cfg["start_date"], day, [(d, r) for d, _, r in bench], cfg.get("base_rate"))
    etf = series("etf", day)
    etf_pct = (etf[-1][1] / cfg["capital"] - 1) * 100 if etf else None
    return kospi, rate, etf_pct


def perf_line(sid: str) -> str:
    cfg, bench = _load("9999-12-31")
    if not cfg:
        return "운용 첫날"
    s = series(sid)
    if not s:
        return "운용 첫날"
    kospi, _, _ = _bench_pcts(cfg, bench, s[-1][0])
    r = (s[-1][1] / cfg["capital"] - 1) * 100
    return f"{len(s)}거래일 누적 {r:+.2f}% (같은 기간 KOSPI {_pct(kospi, 2)})"


def daily_report(day: str) -> str:
    cfg, bench = _load(day)
    if not cfg:
        return "AI 투자운영사가 아직 시작되지 않았습니다."
    kospi, rate, etf_pct = _bench_pcts(cfg, bench, day)
    invs = [i for i in (investor_summary(s.id, cfg, day, bench) for s in STRATEGIES) if i]
    if not invs:
        return f"AI 투자운영사 {cfg['start_date']} 시작 — 첫 체결은 다음 거래일입니다."
    invs.sort(key=lambda i: -i["stats"]["return_pct"])
    days = invs[0]["days"]
    L = [f"🏢 AI 투자운영사 {day} ({days}거래일째, 각 1,000만원 모의장부·비용 차감 후)",
         f"비교: KOSPI {_pct(kospi)} · KOSPI200 ETF {_pct(etf_pct)} · 기준금리 누적 {_pct(rate, 2)}", ""]
    for k, i in enumerate(invs, 1):
        tw = "" if i["twin_beat_pct"] is None else f" · 무작위 {i['twin_beat_pct']:.0f}% 앞섬"
        L.append(f"{k}. {i['name']} {_pct(i['stats']['return_pct'], 2)} ({_won(i['cum_amt'])})")
        L.append(f"   오늘 {_won(i['today_amt'])} · 이번주 {_won(i['week_amt'])} · 이번달 {_won(i['month_amt'])}"
                 f" ({_pct(i['month_pct'])}/목표 {i['monthly_target_pct']:.1f}%){tw}")
        L.append(f"   실현 {_won(i['ex']['realized'])} · 평가 {_won(i['unrealized'])} · 보유 {len(i['positions'])}종목"
                 f" · 최대낙폭 {_pct(i['stats']['mdd_pct'])}")
    with _conn() as conn:
        trades = conn.execute(text("SELECT portfolio, code, side, qty, price, pnl, reason, ref_price, hold_days "
                                   "FROM ai_inv_trades WHERE date=:d AND portfolio NOT LIKE '%~%' AND portfolio<>'etf' "
                                   "ORDER BY portfolio, side DESC"), {"d": day}).fetchall()
        plans = conn.execute(text("SELECT portfolio, orders_json, rationale, status FROM ai_inv_decisions WHERE date>:d "
                                  "AND portfolio NOT LIKE '%~%' AND portfolio<>'etf' ORDER BY date, portfolio"),
                             {"d": day}).fetchall()
    sname = {s.id: s.name for s in STRATEGIES}
    nm = _names([t[1] for t in trades] + [o["code"] for p in plans for o in json.loads(p[1] or "[]")])
    L += ["", "📒 오늘 체결 (시가 체결·손절/익절은 정해진 가격선에서 자동 집행)"]
    if not trades:
        L.append("• 없음")
    for pf, code, side, qty, px, pnl, reason, ref, hold in trades:
        if side == "buy":
            L.append(f"• [{sname.get(pf, pf)}] 매수 {nm[code]} {qty}주 @{px:,.0f} — {reason}")
        else:
            gap = f", 기준선 {ref:,.0f}" if ref and reason and ("손절" in reason or "익절" in reason) else ""
            L.append(f"• [{sname.get(pf, pf)}] {reason} {nm[code]} {qty}주 @{px:,.0f}{gap} → {_won(pnl or 0)}"
                     f" (보유 {hold or 0}일)")
    L += ["", "🗓 다음 거래일 예약 주문"]
    any_plan = False
    for pf, oj, note, status in plans:
        orders = json.loads(oj or "[]")
        if status in ("parse_fail", "llm_fail"):
            L.append(f"• [{sname.get(pf, pf)}] AI 판단 불가 → 매매 없음")
            any_plan = True
            continue
        if not orders:
            continue
        any_plan = True
        buys = [nm[o["code"]] for o in orders if o["side"] == "buy"]
        sells = [f"{nm[o['code']]}({o.get('reason', '')})" for o in orders if o["side"] == "sell"]
        parts = ([f"매수 {', '.join(buys)}"] if buys else []) + ([f"매도 {', '.join(sells)}"] if sells else [])
        L.append(f"• [{sname.get(pf, pf)}] " + " / ".join(parts))
    if not any_plan:
        L.append("• 없음 (조건에 맞는 종목 없음 — 관망)")
    if _date.fromisoformat(day).weekday() == 4:
        L += ["", weekly_detail(day, cfg, bench, invs, kospi, rate)]
    if days < 60:
        L += ["", f"⚠️ {days}거래일 — 아직 실력과 운을 가를 표본이 부족합니다. 따라 하기 판단은 '졸업' 판정 이후에."]
    return "\n".join(L)


def weekly_detail(day, cfg, bench, invs, kospi, rate) -> str:
    L = ["🔍 주간 실행력·졸업 판정 (금요일)"]
    for i in invs:
        ex, sc = i["ex"], i["sc"]
        verdict, why = graduation(i, cfg, kospi, rate, _etf_stats(cfg, day))
        L.append(f"■ {i['name']} — {sc['holding']} · {sc['selection']} · {sc['trading']}")
        rules = []
        if sc.get("stop_pct"):
            rules.append(f"손절 -{sc['stop_pct']:g}%")
        if sc.get("target_pct"):
            rules.append(f"익절 +{sc['target_pct']:g}%")
        if sc.get("trail_pct"):
            rules.append(f"고점 대비 -{sc['trail_pct']:g}% 트레일링")
        if sc.get("max_hold"):
            rules.append(f"최대 {sc['max_hold']}거래일")
        L.append(f"  규칙: {', '.join(rules) or '월초 리밸런싱'} · 최대 {sc['max_pos']}종목 × {sc['weight_pct']:g}%")
        wr = "N/A" if ex["win_rate"] is None else f"{ex['win_rate']:.0f}%"
        po = "N/A" if ex["payoff"] is None else f"{ex['payoff']:.2f}"
        hold = "N/A" if ex["avg_hold"] is None else f"{ex['avg_hold']:.1f}일"
        L.append(f"  청산 {ex['closed']}건 · 승률 {wr} · 손익비 {po} · 평균 보유 {hold}")
        gap = "" if ex["stop_gap_avg"] is None else f"(손절선 대비 평균 {ex['stop_gap_avg']:+.2f}% 체결)"
        L.append(f"  청산 사유: 손절 {ex['stops']}{gap} · 익절 {ex['targets']} · 기간만료 {ex['time_exits']}"
                 f" · 규칙청산 {ex['rule_exits']} · 리밸런싱 {ex['rebal_exits']}")
        L.append(f"  누적 비용(수수료+세금) {_won(-ex['costs'])} · 회전율 {ex['traded'] / cfg['capital']:.1f}배"
                 f" · 샤프 {'N/A' if i['stats']['sharpe'] is None else round(i['stats']['sharpe'], 2)}")
        prog = (i["stats"]["return_pct"] / i["target_cum_pct"] * 100) if i["target_cum_pct"] > 0 else None
        ms = ", ".join(f"+{m:g}% {'도달 ' + str(h[1]) + '거래일' if h else '미도달'}" for m, h in i["milestones"])
        if i["days"] < 21:
            L.append(f"  목표 진도: 운용 1개월 미만(진도율은 한 달 뒤부터) · {ms}")
        else:
            L.append(f"  목표 진도: 경과 기간 목표 {i['target_cum_pct']:+.1f}% 대비 "
                     f"{'N/A' if prog is None else f'{prog:.0f}%'} · {ms}")
        L.append(f"  🎓 졸업 판정: {verdict}" + (f" ({'; '.join(why)})" if why else ""))
    return "\n".join(L)


# ── 웹 화면용 데이터 (/league) ───────────────────────────────────

def _committee_view(c: dict | None, nm: dict) -> dict | None:
    """가장 최근 하우스 판단(위원회 심사 또는 AI 판단 요지)을 화면용으로."""
    if not c:
        return None
    if not c.get("committee"):
        return {"date": c.get("date"), "view": c.get("view"), "approve": [], "reject": [], "exit": [], "extra": ""}
    return {"date": c.get("date"), "view": c.get("view"), "extra": c.get("extra", ""),
            "approve": [nm.get(x, x) for x in c.get("approve", [])],
            "reject": [{"name": nm.get(x, x), "reason": r} for x, r in c.get("reject", [])],
            "exit": [{"name": nm.get(x, x), "reason": r} for x, r in c.get("exit", [])]}

def _latest_day() -> str | None:
    with _conn() as conn:
        return conn.execute(text("SELECT max(date) FROM ai_inv_nav WHERE portfolio NOT LIKE '%~%'")).scalar()


def last_run() -> dict | None:
    """가장 최근 league_daily 실행 기록 — 웹 상단 배너용(텔레그램 경보 대신)."""
    try:
        with _conn() as conn:
            r = conn.execute(text("SELECT date, status, detail, created_at FROM job_runs WHERE job_name='league_daily' "
                                  "ORDER BY id DESC LIMIT 1")).fetchone()
    except Exception:
        return None
    if not r:
        return None
    return {"date": r[0], "status": r[1], "detail": (r[2] or "")[:200], "time": str(r[3] or "")[11:16]}


def snapshot(day: str | None = None) -> dict:
    """투자운영사 현황 전체(JSON). 숫자는 전부 코드 계산값, 금액은 모의 장부 기준·비용 차감 후."""
    global _SERIES_CACHE
    from services.league.engine import LEAGUE_VERSION, load_config
    cfg = load_config()
    if cfg and cfg.get("version") != LEAGUE_VERSION:
        return {"started": False, "run": last_run(), "restarting": True}
    day = day or _latest_day()
    if not cfg or not day:
        return {"started": False, "run": last_run()}
    _SERIES_CACHE = _load_all_series(day)
    try:
        return _snapshot(cfg, day)
    finally:
        _SERIES_CACHE = None


def _snapshot(cfg: dict, day: str) -> dict:
    cfg, bench = _load(day)
    kospi, rate, etf_pct = _bench_pcts(cfg, bench, day)
    with _conn() as conn:
        trades = conn.execute(text(
            "SELECT date, portfolio, code, side, qty, price, pnl, reason, ref_price, hold_days FROM ai_inv_trades "
            "WHERE portfolio NOT LIKE '%~%' AND portfolio<>'etf' AND date<=:d ORDER BY date DESC, id DESC LIMIT 400"),
            {"d": day}).fetchall()
        plans = conn.execute(text(
            "SELECT date, portfolio, orders_json, rationale, status FROM ai_inv_decisions WHERE date>:d "
            "AND portfolio NOT LIKE '%~%' AND portfolio<>'etf'"), {"d": day}).fetchall()
        notes = conn.execute(text(
            "SELECT portfolio, rationale, date FROM ai_inv_decisions WHERE portfolio NOT LIKE '%~%' AND portfolio<>'etf' "
            "AND rationale<>'' ORDER BY date DESC LIMIT 60")).fetchall()
    codes = [t[2] for t in trades] + [o["code"] for p in plans for o in json.loads(p[2] or "[]")]
    committee = {}
    for pf, note, nd in notes:
        if pf in committee:
            continue
        try:
            obj = json.loads(note)
        except Exception:
            obj = None
        if isinstance(obj, dict) and obj.get("committee"):
            committee[pf] = dict(obj, date=nd)
            codes += list(obj.get("approve", [])) + [c for c, _ in obj.get("reject", [])] + [c for c, _ in obj.get("exit", [])]
        else:
            committee[pf] = {"committee": False, "view": note, "date": nd}
    invs = []
    for s in STRATEGIES:
        i = investor_summary(s.id, cfg, day, bench)
        if i:
            invs.append(i)
            codes += list(i["positions"])
    nm = _names(codes)
    k_base = cfg.get("base_kospi")
    kospi_line = {d: (k / k_base - 1) * 100 for d, k, _ in bench if k and k_base}
    out_invs = []
    etf_st = _etf_stats(cfg, day)
    track = _grad_track()
    for i in sorted(invs, key=lambda x: -x["stats"]["return_pct"]):
        verdict, why = graduation(i, cfg, kospi, rate, etf_st, track)
        nav = i["nav"]
        holdings = []
        for c, p in sorted(i["positions"].items(), key=lambda kv: -kv[1]["qty"] * (kv[1].get("last") or 0)):
            last = p.get("last") or p["avg"]
            stop = p.get("stop")
            if p.get("trail") and p.get("peak"):
                stop = max(stop or 0, p["peak"] * (1 - p["trail"] / 100))
            holdings.append({
                "code": c, "name": nm.get(c, c), "qty": p["qty"], "avg": round(p["avg"]), "last": round(last),
                "value": round(p["qty"] * last), "weight_pct": p["qty"] * last / nav * 100 if nav else None,
                "pnl_amt": round(p["qty"] * (last - p["avg"])), "pnl_pct": (last / p["avg"] - 1) * 100,
                "stop": round(stop) if stop else None, "target": round(p["target"]) if p.get("target") else None,
                "days": p.get("days", 0), "max_hold": p.get("max_hold"), "entry_date": p.get("entry_date"),
                "reason": p.get("reason", "")})
        s = series(i["id"], day)
        twin_series = [series(f"{i['id']}~r{j:02d}", day) for j in range(cfg.get("n_twins", 10))]
        twin_series = [ts for ts in twin_series if ts and ts[0][0] <= s[0][0]] or twin_series   # 처음부터 있던 쌍둥이로 중앙값선
        rule_s = dict(series(f"{i['id']}~rule", day))
        twin_med = []
        for k, (d, _) in enumerate(s):
            vals = sorted(ts[k][1] for ts in twin_series if len(ts) > k)
            twin_med.append((vals[len(vals) // 2] / cfg["capital"] - 1) * 100 if vals else None)
        out_invs.append({
            "id": i["id"], "name": i["name"], "style": i["sc"], "nav": round(nav), "days": i["days"],
            "return_pct": i["stats"]["return_pct"], "cum_amt": round(i["cum_amt"]), "today_amt": round(i["today_amt"]),
            "week_amt": round(i["week_amt"]), "month_amt": round(i["month_amt"]), "month_pct": i["month_pct"],
            "monthly_target_pct": i["monthly_target_pct"], "target_cum_pct": i["target_cum_pct"],
            "realized": round(i["ex"]["realized"]), "unrealized": round(i["unrealized"]),
            "cash": round(nav - sum(h["value"] for h in holdings)),
            "mdd_pct": i["stats"]["mdd_pct"], "sharpe": i["stats"]["sharpe"],
            "twin_beat_pct": i["twin_beat_pct"], "twin_median": i["twin_median"],
            "twin_window": i["twin_window"], "twin_n": i["twin_n"],
            "fail_days": i["fail_days"], "fail_pct": i["fail_pct"], "regimes": i["regimes"],
            "milestones": [{"pct": m, "date": h[0] if h else None, "days": h[1] if h else None} for m, h in i["milestones"]],
            "exec": {k: v for k, v in i["ex"].items()}, "graduation": verdict, "graduation_why": why,
            "holdings": holdings,
            "chart": {"dates": [d for d, _ in s], "ret": [(n / cfg["capital"] - 1) * 100 for _, n in s],
                      "twin_median": twin_med, "kospi": [kospi_line.get(d) for d, _ in s],
                      "rule": [(rule_s[d] / cfg["capital"] - 1) * 100 if d in rule_s else None for d, _ in s]},
            "rule_return_pct": ((rule_s[s[-1][0]] / cfg["capital"] - 1) * 100) if s and s[-1][0] in rule_s else None,
            "trades": [{"date": d, "code": c, "name": nm.get(c, c), "side": sd, "qty": q, "price": round(px),
                        "pnl": round(pnl) if pnl is not None else None, "reason": r,
                        "ref_price": round(ref) if ref else None, "hold_days": h}
                       for d, pf, c, sd, q, px, pnl, r, ref, h in trades if pf == i["id"]][:100],
            "next_orders": [{"date": d, "status": st, "note": note,
                             "orders": [{"code": o["code"], "name": nm.get(o["code"], o["code"]), "side": o["side"],
                                         "qty": o["qty"], "reason": o.get("reason") or (o.get("meta") or {}).get("reason", "")}
                                        for o in json.loads(oj or "[]")]}
                            for d, pf, oj, note, st in plans if pf == i["id"]],
            "committee": _committee_view(committee.get(i["id"]), nm),
        })
    group = group_exposure(out_invs)
    return {"started": True, "run": last_run(), "day": day, "start_date": cfg["start_date"], "capital": cfg["capital"],
            "costs": cfg["costs"], "graduation_rule": cfg["graduation"],
            "bench": {"kospi_pct": kospi, "rate_pct": rate, "etf_pct": etf_pct},
            "regime_today": _regimes(day).get(day), "amendments": cfg.get("amendments", []),
            "group": group, "review": review_items(out_invs, group, cfg),
            "investors": out_invs}


def group_exposure(invs: list[dict]) -> dict:
    """자회사 8곳 보유를 합친 그룹 전체 종목·업종 비중(2026-12-23). 여러 방식을 함께 따라 할 때의 쏠림 확인용."""
    total = sum(i["nav"] for i in invs) or 1
    by: dict[str, dict] = {}
    for i in invs:
        for h in i["holdings"]:
            b = by.setdefault(h["code"], {"code": h["code"], "name": h["name"], "value": 0, "holders": []})
            b["value"] += h["value"]
            b["holders"].append(i["name"])
    inds = _industries(list(by))
    ind_sum: dict[str, float] = {}
    for c, b in by.items():
        ind_sum[inds.get(c) or "업종 미상"] = ind_sum.get(inds.get(c) or "업종 미상", 0) + b["value"]
    invested = sum(b["value"] for b in by.values())
    stocks = sorted(by.values(), key=lambda b: -b["value"])
    return {"invested_pct": invested / total * 100,
            "stocks": [{"name": b["name"], "pct": b["value"] / total * 100, "holders": b["holders"]} for b in stocks[:8]],
            "industries": [{"name": k, "pct": v / total * 100} for k, v in sorted(ind_sum.items(), key=lambda kv: -kv[1])[:6]]}


def _industries(codes: list[str]) -> dict[str, str]:
    if not codes:
        return {}
    try:
        with _conn() as conn:
            rows = conn.execute(text("SELECT code, industry FROM universe_screen_daily "
                                     "WHERE date=(SELECT max(date) FROM universe_screen_daily)")).fetchall()
            names = {str(a): str(b or "") for a, b in conn.execute(text("SELECT DISTINCT ind_no, name FROM industry_daily")).fetchall()}
        m = {c: names.get(str(ind), "") for c, ind in rows if ind}
        return {c: m.get(c, "") for c in codes}
    except Exception:
        return {}


def review_items(invs: list[dict], group: dict, cfg: dict) -> list[dict]:
    """월간 점검표(2026-12-23): 회장이 매월 첫 주에 볼 항목. 조치는 자동이 아니라 사용자 판단."""
    out = []
    g = cfg["graduation"]
    for i in invs:
        if i["mdd_pct"] <= g.get("max_mdd_pct", -20):
            out.append({"level": "red", "who": i["name"], "text": f"퇴출 기준 도달 — 최대낙폭 {i['mdd_pct']:.1f}%"})
        if i["days"] >= 63 and i["twin_beat_pct"] is not None and i["twin_beat_pct"] < 20:
            out.append({"level": "amber", "who": i["name"],
                        "text": f"퇴출 후보 — 3개월 넘게 무작위 쌍둥이의 {i['twin_beat_pct']:.0f}%만 앞섬"})
        if i["fail_pct"] > g.get("max_judgment_fail_pct", 5):
            out.append({"level": "amber", "who": i["name"], "text": f"AI 판단 불가 잦음 — {i['fail_days']}일({i['fail_pct']:.0f}%)"})
        if i["graduation"] in ("재확인 중", "통과"):
            out.append({"level": "green", "who": i["name"], "text": f"졸업 {i['graduation']} — " + "; ".join(i["graduation_why"])})
    for st in group["stocks"]:
        if st["pct"] >= 15:
            out.append({"level": "amber", "who": "그룹 전체", "text": f"{st['name']} 쏠림 {st['pct']:.0f}% ({len(st['holders'])}곳 보유)"})
    for ind in group["industries"]:
        if ind["pct"] >= 35 and ind["name"] != "업종 미상":
            out.append({"level": "amber", "who": "그룹 전체", "text": f"{ind['name']} 업종 쏠림 {ind['pct']:.0f}%"})
    return out


# ── 화면 캐시 (2026-12-21) ─────────────────────────────────────
# snapshot()은 포트폴리오·체결·주문을 모두 다시 읽어 운영 DB 기준 약 20초 걸린다.
# 장부는 하루 한 번(18:05 정산)만 바뀌므로, 정산 직후 계산해 system_settings에 저장해 두고 그대로 내려준다.
CACHE_KEY = "league.snapshot.cache"


def refresh_cache() -> dict:
    from services.league.engine import load_config
    from services.profile_service import set_setting_raw
    data = snapshot()
    cfg = load_config() or {}
    if data.get("started"):
        set_setting_raw(CACHE_KEY, json.dumps({"version": cfg.get("version"), "data": data}, ensure_ascii=False, default=str))
    return data


def warnings() -> list[str]:
    """앱 상단 경고(매번 새로 읽음): AI 크레딧 부족, 오늘 AI 판단 불가, 체결가 불일치 보류."""
    out = []
    try:
        with _conn() as conn:
            rows = dict(conn.execute(text("SELECT key, value FROM system_settings WHERE key IN ('llm.credit','league.run.flags')")).fetchall())
        cr = json.loads(rows.get("llm.credit") or "null")
        if cr and cr.get("remaining") is not None and cr["remaining"] < 3:
            out.append(f"AI 크레딧({cr.get('provider')}) 잔액 ${cr['remaining']:.2f} — 충전이 필요합니다. 소진되면 그날 자회사 판단이 '판단 불가'로 기록됩니다.")
        fl = json.loads(rows.get("league.run.flags") or "null")
        if fl and fl.get("llm_fail"):
            out.append(f"{fl['date']} AI 판단 불가 {fl['llm_fail']}곳 — 성적표에서 관망과 구분해 집계합니다.")
        if fl and fl.get("price_blocked"):
            nm = _names(fl["price_blocked"])
            out.append(f"{fl['date']} 체결가 불일치로 보류: " + ", ".join(nm.get(c, c) for c in fl["price_blocked"][:6]))
    except Exception:
        pass
    return out


def cached_snapshot() -> dict:
    """저장된 화면 데이터가 최신(같은 버전·같은 정산일)이면 그대로, 아니면 새로 계산해 저장한다."""
    from services.league.engine import LEAGUE_VERSION
    try:
        with _conn() as conn:
            raw = conn.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": CACHE_KEY}).scalar()
        obj = json.loads(raw) if raw else None
        if obj and obj.get("version") == LEAGUE_VERSION and obj["data"].get("day") == _latest_day():
            data = obj["data"]
            data["run"] = last_run()          # 실행 상태 배너는 항상 최신으로
            data["warnings"] = warnings()
            return data
    except Exception as e:
        logger.warning("[투자운영사] 화면 캐시 읽기 실패(재계산): %s", e)
    data = refresh_cache()
    data["warnings"] = warnings()
    return data


# ── 모회사 화면 (2026-12-21: 텔레그램 정기 브리핑 발송을 끈 대신 앱에서 확인) ──────────────
_RUN_LABEL = {"pre_market": "장전 브리핑", "close_market": "주간 마감 브리핑"}
_PARENT_JOBS = (("weekly_picks", "주간 추천"), ("discovery_weekly", "종목 발굴"), ("daily_digest", "발굴·공시 요약"),
                ("universe_screen", "전 종목 스크리닝"), ("dart_events", "공시 수집"))


def parent_view() -> dict:
    """모회사(투자자문 에이전트)가 만든 최신 결과물과 생성 상태. 가볍게(쿼리 몇 개) 매번 새로 읽는다."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo
    from services.league.parent import recommendations
    today = _dt.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
    out: dict = {"today": today, "briefing": None, "recs": [], "jobs": [], "muted": None}
    try:
        from services.notify_policy import briefings_muted
        out["muted"] = briefings_muted()
    except Exception:
        pass
    with _conn() as conn:
        r = conn.execute(text("SELECT date, run_type, market_direction, ceo_report FROM reports "
                              "WHERE ceo_report IS NOT NULL AND ceo_report<>'' ORDER BY date DESC, id DESC LIMIT 1")).fetchone()
        if r:
            out["briefing"] = {"date": r[0], "run_type": r[1], "label": _RUN_LABEL.get(r[1], r[1]),
                               "direction": r[2], "text": str(r[3] or "")[:8000]}
        for name, label in _PARENT_JOBS:
            j = conn.execute(text("SELECT date, status, detail FROM job_runs WHERE job_name=:n ORDER BY id DESC LIMIT 1"),
                             {"n": name}).fetchone()
            if j:
                out["jobs"].append({"label": label, "date": j[0], "status": j[1], "detail": (j[2] or "")[:120]})
    out["recs"] = [{k: v for k, v in x.items() if k != "rationale"} | {"rationale": (x.get("rationale") or "")[:200]}
                   for x in recommendations(today, days=30)[:20]]
    return out
