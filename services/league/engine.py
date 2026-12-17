"""
services/league/engine.py — 가상 투자자 리그 일일 실행 (평일 장 마감 후 1회, 2026-12-17)

하루 흐름 (판단일 D, 장 마감 후):
  1) D 일봉 수집(유동성 유니버스 + 보유 종목) — D 봉이 절반 이상 없으면 fail(아무것도 처리 안 함, 재실행 가능)
  2) 투자자마다: 전날 기록해 둔 D 주문을 D 시가로 체결 → 보유 종목 손절·익절·트레일링 판정 → D 종가 평가·기록
  3) 투자자마다: 청산 규칙(보유기간 만료·추세 이탈 등)과 신규 진입 후보로 '다음 거래일 주문'을 사전 기록
     (기록 시각이 다음 날 개장 전 → 미래 정보를 쓸 수 없음이 기록으로 남는다)
  4) 무작위 쌍둥이(전략마다 10개): 같은 날 같은 수만큼 무작위 종목으로 진입, 같은 손절·익절·보유기간 규칙
     → "종목 고르는 실력"만 떼어 비교
  5) KOSPI 종가·기준금리 기록, 성적표 텍스트 생성(발송은 scheduler에서 claim 가드와 함께)

재실행 안전: D 체결·평가는 D 이전 상태에서 다시 계산하고 D 거래 기록을 지운 뒤 다시 쓴다.
"""
from __future__ import annotations

import json
import logging
import random
from datetime import date as _date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from services import paper_ledger as L
from services.league import market as M
from services.league.strategies import BY_ID, STRATEGIES

logger = logging.getLogger(__name__)
_KST = ZoneInfo("Asia/Seoul")

CONFIG_KEY = "league.config"
CAPITAL = 10_000_000
N_TWINS = 10
ETF_CODE = "069500"
MIN_FRESH_RATIO = 0.5

GRADUATION = {   # 따라 해볼 만한지 판정 기준 — 실험 시작 시 고정(사후 변경 금지)
    "min_closed_trades": 30,          # 스윙형: 청산 30건 이상
    "min_months_monthly": 6,          # 월 리밸런싱형: 6개월 이상 운용
    "beat_twins_share": 90,           # 무작위 쌍둥이의 90% 이상을 앞설 것
    "max_mdd_pct": -20,               # 최대낙폭이 -20%보다 나쁘면 탈락
    "beat_kospi_and_rate": True,      # 비용 차감 후 KOSPI와 기준금리 누적을 모두 앞설 것
}


def twin_ids(sid: str) -> list[str]:
    return [f"{sid}~r{j:02d}" for j in range(N_TWINS)]


def all_portfolios() -> list[str]:
    out = []
    for s in STRATEGIES:
        out += [s.id] + twin_ids(s.id)
    return out + ["etf"]


def next_trading_day(day: str) -> str:
    from utils.market_calendar import is_krx_trading_day
    d = _date.fromisoformat(day) + timedelta(days=1)
    while not is_krx_trading_day(d):
        d += timedelta(days=1)
    return d.isoformat()


# ── 설정 ───────────────────────────────────────────────────────

def load_config() -> dict | None:
    from db.database import get_conn
    with get_conn() as conn:
        row = conn.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": CONFIG_KEY}).fetchone()
    return json.loads(row[0]) if row else None


def start_league(day: str, base_kospi: float | None, base_rate: float | None) -> dict:
    cfg = load_config()
    if cfg:
        return cfg
    cfg = {"start_date": day, "capital": CAPITAL, "n_twins": N_TWINS, "base_kospi": base_kospi, "base_rate": base_rate,
           "costs": {"commission": L.COMMISSION_RATE, "sell_tax": L.SELL_TAX_RATE, "slippage": L.SLIPPAGE_RATE},
           "graduation": GRADUATION,
           "strategies": {s.id: {"name": s.name, "holding": s.holding, "selection": s.selection, "trading": s.trading,
                                 "monthly_target_pct": s.monthly_target_pct, "stop_pct": s.stop_pct,
                                 "target_pct": s.target_pct, "trail_pct": s.trail_pct, "max_hold": s.max_hold,
                                 "max_pos": s.max_pos, "weight_pct": s.weight_pct, "mode": s.mode}
                          for s in STRATEGIES},
           "created_at": datetime.now(_KST).isoformat(timespec="seconds")}
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": CONFIG_KEY, "v": json.dumps(cfg, ensure_ascii=False)})
    return cfg


# ── DB 보조 ────────────────────────────────────────────────────

def _decisions(day: str) -> dict[str, list[dict]]:
    from db.database import get_conn
    with get_conn() as conn:
        rows = conn.execute(text("SELECT portfolio, orders_json FROM ai_inv_decisions WHERE date=:d"), {"d": day}).fetchall()
    return {pf: json.loads(oj or "[]") for pf, oj in rows}


def _save_plan(day: str, pf: str, orders: list[dict], note: str = "", raw: str = "", status: str | None = None):
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_decisions WHERE date=:d AND portfolio=:p"), {"d": day, "p": pf})
        conn.execute(text("INSERT INTO ai_inv_decisions (date, portfolio, status, targets_json, orders_json, rationale, raw, model) "
                          "VALUES (:d, :p, :s, '{}', :o, :r, :raw, :m)"),
                     {"d": day, "p": pf, "s": status or ("planned" if orders else "hold"),
                      "o": json.dumps(orders, ensure_ascii=False), "r": note[:500], "raw": raw[:8000], "m": _model()})


def _model() -> str:
    try:
        from config.settings import OPENAI_MODEL
        return OPENAI_MODEL
    except Exception:
        return ""


def _has_history(pf: str, before: str) -> bool:
    """before일 이전에 평가 기록이 있는지(=이미 운용 중인지). 오늘 기록은 방금 쓴 것이라 제외."""
    from db.database import get_conn
    with get_conn() as conn:
        return bool(conn.execute(text("SELECT 1 FROM ai_inv_nav WHERE portfolio=:p AND date < :d LIMIT 1"),
                                 {"p": pf, "d": before}).fetchone())


def _recent_events(day: str) -> list[dict]:
    from db.database import get_conn
    since = (_date.fromisoformat(day) - timedelta(days=7)).isoformat()
    try:
        with get_conn() as conn:
            rows = conn.execute(text("SELECT date, stock_code, event_type, summary FROM dart_events "
                                     "WHERE date > :s AND date <= :d AND polarity='호재' ORDER BY date DESC"),
                                {"s": since, "d": day}).fetchall()
        return [dict(zip(("date", "stock_code", "event_type", "summary"), r)) for r in rows]
    except Exception:
        return []


# ── 다음 날 주문 계획 ───────────────────────────────────────────

def _rule_exits(strat, state: dict, ind: dict, day: str) -> list[dict]:
    """종가 기준 청산 규칙 → 다음 날 시가 매도 주문."""
    out = []
    for code, p in state["positions"].items():
        i = ind.get(code) if (ind.get(code) or {}).get("date") == day else None
        reason = None
        if strat.max_hold and p.get("days", 0) >= strat.max_hold:
            reason = f"보유기간 만료({p.get('days')}거래일)"
        elif strat.exit_rule:
            reason = strat.exit_rule(p, i)
        if reason:
            out.append({"code": code, "side": "sell", "qty": p["qty"], "reason": reason})
    return out


def _size(nav: float, weight_pct: float, px: float) -> int:
    return int(nav * weight_pct / 100 // px) if px > 0 else 0


def plan_slot(strat, state: dict, ctx: dict, candidates: list[tuple[str, str]], reason_prefix: str = "") -> tuple[list[dict], int]:
    """(주문, 신규 진입 수). 빈자리만큼(하루 상한 내) 후보 상위부터 매수."""
    ind, day = ctx["ind"], ctx["day"]
    exits = _rule_exits(strat, state, ind, day)
    closes = {c: i["close"] for c, i in ind.items() if i.get("date") == day}
    nav, _ = L.nav_of(state, closes)
    remaining = len(state["positions"]) - len(exits)
    free = min(strat.max_pos - remaining, strat.max_new_per_day)
    buys = []
    for code, why in candidates:
        if len(buys) >= max(free, 0):
            break
        if code in state["positions"] or code not in closes:
            continue
        qty = _size(nav, strat.weight_pct, closes[code])
        if qty > 0:
            buys.append({"code": code, "side": "buy", "qty": qty, "meta": strat.meta(reason_prefix + why)})
    return exits + buys, len(buys)


def plan_monthly(strat, state: dict, ctx: dict, picks: list[tuple[str, str]]) -> list[dict]:
    """월초 리밸런싱: 상위 max_pos 종목 동일 비중. 남는 종목은 손절선 유지, 빠지는 종목은 매도."""
    ind, day = ctx["ind"], ctx["day"]
    closes = {c: i["close"] for c, i in ind.items() if i.get("date") == day}
    chosen = [(c, r) for c, r in picks if c in closes][:strat.max_pos]
    targets = {c: strat.weight_pct for c, _ in chosen}
    metas = {c: strat.meta(r) for c, r in chosen}
    return L.plan_target_orders(state, targets, closes, metas)


def _is_rebalance_day(day: str, pf: str) -> bool:
    return next_trading_day(day)[:7] != day[:7] or not _has_history(pf, day)


def _random_picks(rng: random.Random, ctx: dict, exclude: set[str], k: int) -> list[tuple[str, str]]:
    pool = sorted(c for c, i in ctx["ind"].items() if c in ctx["fund"] and i.get("date") == ctx["day"] and c not in exclude)
    rng.shuffle(pool)
    return [(c, "무작위 진입(대조군)") for c in pool[:k]]


# ── 메인 ───────────────────────────────────────────────────────

def run_daily(day: str | None = None, fetcher=None, llm=None) -> dict:
    """반환 {"status", "detail", "day", "next_day"}. 발송은 하지 않는다."""
    from services.job_ledger import record_job
    from utils.market_calendar import is_krx_trading_day
    if day is None:
        now = datetime.now(_KST)
        day = now.strftime("%Y-%m-%d")
        if is_krx_trading_day(now.date()) and (now.hour, now.minute) < (16, 30):
            # 장중 일봉은 미확정 — 이걸 종가로 쓰면 체결·판단이 오염된다
            return {"status": "skipped", "detail": "장 마감(16:30) 전에는 실행하지 않음", "day": day}
    if not is_krx_trading_day(_date.fromisoformat(day)):
        return {"status": "skipped", "detail": "휴장일", "day": day}
    fetcher = fetcher or M.fetch_indicators

    snap, fund = M.load_universe(day)
    if not fund:
        record_job("league_daily", "fail", "유니버스 스냅샷 없음(universe_screen_daily)")
        return {"status": "fail", "detail": "유니버스 없음", "day": day}

    cfg = load_config()
    pfs = all_portfolios()
    states = {pf: (L.load_state(pf, day) or L.new_state(CAPITAL)) for pf in pfs}
    todays = _decisions(day)

    held = set()
    for st in states.values():
        held |= set(st["positions"])
    for orders in todays.values():
        held |= {o["code"] for o in orders}
    mk = {c: f["market"] for c, f in fund.items()}
    codes = {**{c: mk.get(c, "") for c in held}, **mk, ETF_CODE: "KOSPI"}
    ind, stale = fetcher(codes, day)
    fresh = len(codes) - len(stale)
    if fresh < len(codes) * MIN_FRESH_RATIO:
        record_job("league_daily", "fail", f"{day} 일봉 미갱신 {fresh}/{len(codes)} — 처리 안 함(재실행 필요)")
        return {"status": "fail", "detail": f"일봉 미갱신 {fresh}/{len(codes)}", "day": day}

    if not cfg:
        cfg = start_league(day, M.fetch_kospi_close(day), M.fetch_base_rate())
    today_bars = {c: i for c, i in ind.items() if i.get("date") == day}
    opens = {c: i["open"] for c, i in today_bars.items()}
    closes = {c: i["close"] for c, i in today_bars.items()}

    # 1) 오늘 체결·손절익절·평가
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_trades WHERE date=:d"), {"d": day})
    stale_total = 0
    for pf, st in states.items():
        orders = todays.get(pf, [])
        if pf == "etf" and orders:
            orders = [{"code": ETF_CODE, "side": "buy", "qty": 10**9, "meta": {"reason": "KOSPI200 ETF 단순보유 시작"}}]
        fills = L.apply_orders(st, orders, opens, day)
        for p in st["positions"].values():
            p["days"] = p.get("days", 0) + 1
        fills += L.check_exits(st, today_bars)
        L.mark(st, closes)
        nav, s = L.nav_of(st, closes)
        stale_total += s
        L.save_trades(day, pf, fills)
        L.save_nav(day, pf, st, nav, s)
    with get_conn() as conn:
        conn.execute(text("UPDATE ai_inv_decisions SET status='filled' WHERE date=:d AND status='planned'"), {"d": day})

    # 2) 다음 거래일 주문 사전 기록
    nxt = next_trading_day(day)
    ctx = {"day": day, "ind": ind, "fund": fund, "llm": llm, "events": _recent_events(day)}
    notes = {}
    for strat in STRATEGIES:
        notes[strat.id] = _plan_strategy(strat, states, ctx, nxt)
    if not states["etf"]["positions"]:
        _save_plan(nxt, "etf", [{"code": ETF_CODE, "side": "buy", "qty": 1}], "ETF 단순보유 매수")
    else:
        _save_plan(nxt, "etf", [])

    # 3) 벤치마크
    kospi, rate = M.fetch_kospi_close(day), M.fetch_base_rate()
    with get_conn() as conn:
        if rate is None:
            rate = conn.execute(text("SELECT base_rate FROM ai_inv_benchmarks WHERE base_rate IS NOT NULL "
                                     "ORDER BY date DESC LIMIT 1")).scalar() or cfg.get("base_rate")
        conn.execute(text("DELETE FROM ai_inv_benchmarks WHERE date=:d"), {"d": day})
        conn.execute(text("INSERT INTO ai_inv_benchmarks (date, kospi, base_rate) VALUES (:d, :k, :r)"),
                     {"d": day, "k": kospi, "r": rate})

    status = "fail" if kospi is None else "success"
    detail = (f"스냅샷 {snap}, 일봉 {fresh}/{len(codes)}, 직전가 대체 {stale_total}, KOSPI {kospi}, "
              f"LLM: {notes.get('theme', '')[:40]} / {notes.get('ai', '')[:40]}")
    record_job("league_daily", status, detail)
    return {"status": status, "detail": detail, "day": day, "next_day": nxt}


def _plan_strategy(strat, states: dict, ctx: dict, nxt: str) -> str:
    """전략 1개 + 쌍둥이 10개의 다음 날 주문 기록. 반환: 메모(LLM 상태 등)."""
    st = states[strat.id]
    note = ""
    n_new = 0
    if strat.mode == "slot":
        sub = dict(ctx, free_slots=strat.max_pos - len(st["positions"]))
        cands = strat.select(sub) or []
        note = sub.get("llm_note", "")
        orders, n_new = plan_slot(strat, st, ctx, cands)
        _save_plan(nxt, strat.id, orders, note)
        for j, tw in enumerate(twin_ids(strat.id)):
            rng = random.Random(f"{nxt}:{tw}")
            tst = states[tw]
            picks = _random_picks(rng, ctx, set(tst["positions"]), 20)
            o, _ = plan_slot(_capped(strat, n_new), tst, ctx, picks)
            _save_plan(nxt, tw, o)
    elif strat.mode == "monthly":
        if _is_rebalance_day(ctx["day"], strat.id):
            # 리밸런싱 날은 청산 규칙에 걸리는 종목을 후보에서 빼고, 목표 밖 보유는 리밸런싱이 매도한다
            picks = _passes_exit(strat, ctx, strat.select(ctx) or [])
            orders = plan_monthly(strat, st, ctx, picks)
            note = f"월간 리밸런싱 — 후보 {len(picks)}개 중 상위 {strat.max_pos}"
            _save_plan(nxt, strat.id, orders, note)
            k = min(len(picks), strat.max_pos)
            for tw in twin_ids(strat.id):
                rng = random.Random(f"{nxt}:{tw}")
                rp = _passes_exit(strat, ctx, _random_picks(rng, ctx, set(), 60))[:k]
                _save_plan(nxt, tw, plan_monthly(strat, states[tw], ctx, rp))
        else:
            _save_plan(nxt, strat.id, _rule_exits(strat, st, ctx["ind"], ctx["day"]))
            for tw in twin_ids(strat.id):
                _save_plan(nxt, tw, _rule_exits(strat, states[tw], ctx["ind"], ctx["day"]))
    else:   # target (AI 종합 재량)
        note = _plan_ai(strat, states, ctx, nxt)
    return note


def _capped(strat, n_new: int):
    """쌍둥이용 복제: 하루 신규 진입 수를 본 전략과 같게."""
    from dataclasses import replace
    return replace(strat, max_new_per_day=n_new)


def _passes_exit(strat, ctx: dict, picks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """청산 규칙에 이미 걸리는 종목은 신규 편입 후보에서 제외(사자마자 파는 모순 방지)."""
    if not strat.exit_rule:
        return picks
    return [(c, r) for c, r in picks if not strat.exit_rule({}, ctx["ind"].get(c))]


def _plan_ai(strat, states: dict, ctx: dict, nxt: str) -> str:
    from agents.league_agents import AI_STOP_DEFAULT, decide_ai
    from services.league.report import perf_line
    st = states[strat.id]
    closes = {c: i["close"] for c, i in ctx["ind"].items() if i.get("date") == ctx["day"]}
    nav, _ = L.nav_of(st, closes)
    d = decide_ai(ctx, st, nav, perf_line(strat.id))
    if d is None:
        _save_plan(nxt, strat.id, [], "AI 응답 파싱 실패 — 매매 없음", status="parse_fail")
        for tw in twin_ids(strat.id):
            _save_plan(nxt, tw, [])
        return "파싱 실패"
    metas = {c: strat.meta(d["reasons"].get(c, ""), d["stops"].get(c, AI_STOP_DEFAULT)) for c in d["targets"]}
    orders = L.plan_target_orders(st, d["targets"], closes, metas)
    _save_plan(nxt, strat.id, orders, d["summary"], d.get("raw", ""))
    prev, new = set(st["positions"]), set(d["targets"])
    total = sum(d["targets"].values())
    for tw in twin_ids(strat.id):
        tst = states[tw]
        if new == prev and tst["positions"]:
            _save_plan(nxt, tw, [])
            continue
        rng = random.Random(f"{nxt}:{tw}")
        keep = sorted(tst["positions"])
        rng.shuffle(keep)
        keep = keep[min(len(prev - new), len(keep)):]
        add = [c for c, _ in _random_picks(rng, ctx, set(keep), len(new))]
        names = (keep + add)[:len(new)]
        tg = {c: total / len(names) for c in names} if names else {}
        o = L.plan_target_orders(tst, tg, closes, {c: strat.meta("무작위(대조군)", AI_STOP_DEFAULT) for c in names})
        _save_plan(nxt, tw, o)
    return d["summary"]


# ── 시험 실행(읽기 전용) ─────────────────────────────────────────

def last_complete_day(now: datetime | None = None) -> str:
    """장 마감 데이터가 확정된 가장 최근 거래일. 오늘이 거래일이어도 16:30 전이면 전 거래일."""
    from utils.market_calendar import is_krx_trading_day
    now = now or datetime.now(_KST)
    d = now.date()
    if not (is_krx_trading_day(d) and (now.hour, now.minute) >= (16, 30)):
        d -= timedelta(days=1)
        while not is_krx_trading_day(d):
            d -= timedelta(days=1)
    return d.isoformat()


def run_check(day: str | None = None, fetcher=None, llm=None) -> str:
    """실데이터·실모델로 리그 하루치를 '판단까지만' 돌려 본다. DB에 아무것도 쓰지 않는다(리그 시작일도 고정 안 함).

    확인 항목: 유니버스 스냅샷, 일봉 신선도, 전략별 후보 수, LLM 투자자 2명의 응답 해석(유효 건수 > 0), 소요 시간·메모리.
    """
    import resource
    import time
    from agents.league_agents import decide_ai
    t0 = time.time()
    day = day or last_complete_day()
    lines = [f"[리그 시험 실행] 기준일 {day} (읽기 전용 — DB 기록 없음)"]
    snap, fund = M.load_universe(day)
    lines.append(f"- 유니버스: 스냅샷 {snap}, 시총 {M.MIN_MCAP_EOK}억+ {len(fund)}종목, 금융업 판별 "
                 f"{sum(1 for f in fund.values() if f.get('is_fin') is not None)}/{len(fund)}")
    if not fund:
        return "\n".join(lines + ["❌ 유니버스 없음 — universe_screen_daily 확인 필요"])
    codes = {c: f["market"] for c, f in fund.items()}
    codes[ETF_CODE] = "KOSPI"
    t1 = time.time()
    ind, stale = (fetcher or M.fetch_indicators)(codes, day)
    fresh = len(codes) - len(stale)
    lines.append(f"- 일봉: {fresh}/{len(codes)} 종목이 {day} 봉 확인 ({time.time() - t1:.0f}초)"
                 + (" ✅" if fresh >= len(codes) * MIN_FRESH_RATIO else " ❌ 신선도 미달(이 상태면 실제 실행은 처리 안 함)"))
    if stale[:5]:
        lines.append(f"  · 미갱신 예: {', '.join(stale[:5])}")
    sample = ind.get("005930") or next(iter(ind.values()), None)
    if sample:
        lines.append(f"  · 지표 표본({'005930' if '005930' in ind else '첫 종목'}): 종가 {sample['close']:,.0f}, "
                     f"20일선 {sample['ma20'] or 0:,.0f}, RSI {sample['rsi14'] or 0:.0f}, 거래량배수 {sample['vol_ratio'] or 0:.2f}")
    ctx = {"day": day, "ind": ind, "fund": fund, "llm": llm, "events": _recent_events(day), "free_slots": 5}
    lines.append(f"- 최근 7일 호재 공시: {len(ctx['events'])}건")
    for s in STRATEGIES:
        try:
            if s.mode == "target":
                d = decide_ai(ctx, L.new_state(CAPITAL), CAPITAL, "운용 첫날")
                if d is None:
                    lines.append(f"- {s.name}: ❌ AI 응답 해석 실패")
                else:
                    tg = ", ".join(f"{fund[c]['name']} {w:.0f}%(손절 -{d['stops'][c]:.0f}%)" for c, w in d["targets"].items())
                    lines.append(f"- {s.name}: ✅ 유효 {len(d['targets'])}종목 — {tg or '현금 유지'}"
                                 + (f" / 폐기 {len(d['dropped'])}" if d["dropped"] else ""))
                    lines.append(f"  · 판단 요지: {d['summary'][:160]}")
            else:
                sub = dict(ctx)
                picks = s.select(sub) or []
                top = ", ".join(f"{fund[c]['name']}" for c, _ in picks[:5])
                mark = "✅" if picks else "⚪(오늘 조건 맞는 종목 없음)"
                lines.append(f"- {s.name}: {mark} 후보 {len(picks)}개" + (f" — 상위: {top}" if top else ""))
                if picks:
                    lines.append(f"  · 1순위 근거: {picks[0][1][:120]}")
                if s.uses_llm:
                    lines.append(f"  · AI 메모: {sub.get('llm_note', '')[:120]}")
        except Exception as e:
            lines.append(f"- {s.name}: ❌ 오류 {type(e).__name__}: {str(e)[:150]}")
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    lines.append(f"- 소요 {time.time() - t0:.0f}초 · 최대 메모리 약 {peak:.0f}MB")
    return "\n".join(lines)
