"""
services/league/engine.py — AI 투자운영사 일일 실행 (평일 장 마감 후 1회, 2026-12-17)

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
LEAGUE_VERSION = 2   # v2(2026-12-18): 스타일 규칙 + 하우스 철학 투자위원회 심사. 버전이 바뀌면 리그를 새로 시작한다.
CAPITAL = 10_000_000
N_TWINS = 100       # 2026-12-23: 10 → 100 (10명이면 운으로 '90% 앞섬'을 넘을 확률이 전략당 약 18%, 8곳 중 하나는 약 80%)
LEGACY_TWINS = 10   # v2 시작(2026-12-18) 때의 쌍둥이 수 — 기존 장부는 지우지 않고 90명을 더해 비교 구간을 새로 잡는다
ETF_CODE = "069500"
MIN_FRESH_RATIO = 0.5

GRADUATION = {   # 따라 해볼 만한지 판정 기준 — 실험 시작 시 고정(사후 변경 금지)
    "min_closed_trades": 30,          # 스윙형: 청산 30건 이상
    "min_months_monthly": 6,          # 월 리밸런싱형: 6개월 이상 운용
    "min_months_all": 6,              # 모든 자회사: 최소 6개월(한 국면만 보고 판정하지 않도록, 2026-12-18)
    "beat_etf": True,                 # 비용 차감 후 KOSPI200 ETF 단순보유보다 높을 것(실전 대안이 ETF이므로)
    "mdd_not_worse_than_etf": True,   # 최대낙폭이 ETF보다 나쁘지 않을 것
    "beat_twins_share": 95,           # 무작위 쌍둥이 100명의 95% 이상을 앞설 것(2026-12-23 강화)
    "confirm_days": 63,               # 1차 통과 후 약 3개월(63거래일) 계속 통과해야 최종 졸업(2026-12-23)
    "min_regimes": 2,                 # 시장 국면(상승·횡보·하락) 2가지 이상을 각 20거래일 이상 겪을 것(2026-12-23)
    "regime_min_days": 20,
    "max_judgment_fail_pct": 5,       # AI 판단 불가일(호출 실패·응답 해석 실패)이 운용일의 5% 이하(2026-12-23)
    "max_mdd_pct": -20,               # 최대낙폭이 -20%보다 나쁘면 탈락
    "beat_kospi_and_rate": True,      # 비용 차감 후 KOSPI와 기준금리 누적을 모두 앞설 것
}


def twin_ids(sid: str) -> list[str]:
    return [f"{sid}~r{j:02d}" for j in range(N_TWINS)]


def rule_id(sid: str) -> str:
    """'규칙만' 그림자 투자자 — 같은 스타일 규칙 상위 후보를 위원회 심사 없이 산다(하우스 철학의 부가가치 측정용)."""
    return f"{sid}~rule"


def has_rule_shadow(strat) -> bool:
    return strat.mode not in ("target", "parent")


def all_portfolios() -> list[str]:
    out = []
    for s in STRATEGIES:
        out += [s.id] + twin_ids(s.id) + ([rule_id(s.id)] if has_rule_shadow(s) else [])
    return out + ["etf"]


def prev_trading_day(day: str) -> str:
    from utils.market_calendar import is_krx_trading_day
    d = _date.fromisoformat(day) - timedelta(days=1)
    while not is_krx_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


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
    cfg = {"version": LEAGUE_VERSION, "start_date": day, "capital": CAPITAL,
           "house": ["CIO 헌장(철학·3질문·운용·손익비·독립판단)", "고객 프로필", "월간 투자관", "시장 국면·플레이북",
                     "업종 전망", "학습 교훈", "검증 신호(자사주 취득·비금융 저PER/PBR)"], "n_twins": N_TWINS, "base_kospi": base_kospi, "base_rate": base_rate,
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


def amend_config(cfg: dict, day: str, twin_from: str) -> dict:
    """기록을 지우지 않는 설정 개정(2026-12-23 사용자 결정: 첫 체결 이틀 만이라 장부는 유지).
    결과를 보기 전의 개정이라 '사후 끼워 맞추기'가 아니다 — 개정 전 설정은 그대로 보관하고 이력을 남긴다.
    쌍둥이 비교는 새 쌍둥이가 처음 존재하는 날(twin_from)부터 같은 구간으로만 한다."""
    if cfg.get("n_twins", LEGACY_TWINS) >= N_TWINS and cfg.get("graduation", {}).get("beat_twins_share") == GRADUATION["beat_twins_share"]:
        return cfg
    from db.database import get_conn
    key = f"league.config.before.{day}"
    new = dict(cfg)
    new["graduation"] = {**cfg.get("graduation", {}), **GRADUATION}
    new["n_twins"] = N_TWINS
    new["twin_window_from"] = twin_from
    new.setdefault("amendments", []).append({
        "date": day, "what": "쌍둥이 10→100명(비교 구간 " + twin_from + "부터), 무작위 대비 95%, 졸업 후 63거래일 재확인, "
                             "시장 국면 2가지 이상, AI 판단 불가일 5% 이하",
        "why": "10명 기준으로는 운만으로 졸업할 확률이 높음(전략당 약 18%, 8곳 중 하나 약 80%). 첫 체결 3거래일째, 결과를 보기 전 개정"})
    with get_conn() as conn:
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": key})
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": key, "v": json.dumps(cfg, ensure_ascii=False)})
        conn.execute(text("UPDATE system_settings SET value=:v WHERE key=:k"),
                     {"k": CONFIG_KEY, "v": json.dumps(new, ensure_ascii=False)})
    logger.warning("[투자운영사] 설정 개정(장부 유지): %s", new["amendments"][-1]["what"])
    return new


def reset_for_new_version(cfg: dict) -> None:
    """규칙이 바뀐 새 버전으로 투자운영사를 다시 시작(CLAUDE.md: 전략 규칙을 바꾸면 새 리그).
    옛 설정은 system_settings에 보관하고 리그 장부(ai_inv_*)는 비운다."""
    from db.database import get_conn
    key = f"league.config.archive.{cfg.get('start_date')}.v{cfg.get('version', 1)}"
    with get_conn() as conn:
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": key})
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": key, "v": json.dumps(cfg, ensure_ascii=False)})
        for t in ("ai_inv_decisions", "ai_inv_trades", "ai_inv_nav", "ai_inv_benchmarks"):
            conn.execute(text(f"DELETE FROM {t}"))
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": CONFIG_KEY})
    logger.warning("[투자운영사] v%s → v%s 새로 시작(옛 설정 보관: %s)", cfg.get("version", 1), LEAGUE_VERSION, key)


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
    from agents.league_agents import league_model
    return league_model()


def _fail_status() -> str:
    """AI 판단을 못 한 날의 상태: 호출 자체 실패면 'llm_fail', 응답은 왔으나 해석 실패면 'parse_fail'.
    둘 다 '판단 불가'로 성적표에서 구분한다(관망으로 보이지 않게)."""
    from agents.league_agents import FAILURES
    return "llm_fail" if FAILURES else "parse_fail"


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
    if cfg and cfg.get("version") != LEAGUE_VERSION:
        reset_for_new_version(cfg)
        cfg = None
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
    cfg = amend_config(cfg, day, next_trading_day(day))
    today_bars = {c: i for c, i in ind.items() if i.get("date") == day}
    fixed, unverified = _cross_check_prices(today_bars, states, todays, day)
    for c, nb in fixed.items():                 # 두 출처가 다르면 네이버(거래소 집계) 일봉으로 바로잡는다
        today_bars[c] = {**today_bars[c], **nb}
        ind[c] = {**ind[c], **nb}
    blocked = list(fixed)
    opens = {c: i["open"] for c, i in today_bars.items()}
    closes = {c: i["close"] for c, i in today_bars.items()}

    # 1) 오늘 체결·손절익절·평가
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_trades WHERE date=:d"), {"d": day})
    stale_total = 0
    parent_orders = _parent_follow_orders(day, states, today_bars, fund)
    for pf, st in states.items():
        orders = todays.get(pf, []) + parent_orders.get(pf, [])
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
    from services.league import parent as P
    pkg = P.build(day)
    ctx = {"day": day, "ind": ind, "fund": fund, "llm": llm, "events": _recent_events(day), "parent": pkg}
    notes = {}
    from agents import league_agents as _LA
    n_fail = 0
    for strat in STRATEGIES:
        _LA.FAILURES.clear()
        notes[strat.id] = _plan_strategy(strat, states, ctx, nxt)
        n_fail += bool(_LA.FAILURES)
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
    regime = M.kospi_regime(day)
    if regime:
        try:
            with get_conn() as conn:
                conn.execute(text("UPDATE ai_inv_benchmarks SET regime=:g WHERE date=:d"), {"g": regime, "d": day})
        except Exception as e:
            logger.warning("[투자운영사] 국면 기록 실패: %s", e)
    _check_credit()

    status = "fail" if kospi is None else "success"
    detail = (f"스냅샷 {snap}, 일봉 {fresh}/{len(codes)}, 직전가 대체 {stale_total}, KOSPI {kospi}, "
              f"모회사 자료 {'있음' if pkg['available'] else '없음'}(추천 {len(pkg['recs'])}건), "
              f"모회사 추종 신규 {len(parent_orders.get('parent', []))}건, 국면 {regime or 'N/A'}, "
              f"AI 판단 불가 {n_fail}곳, 일봉 교차확인 네이버로 정정 {len(blocked)}·미확인 {unverified}")
    _save_run_flags(day, blocked, n_fail)
    try:
        from services.league.report import update_graduation_tracking
        update_graduation_tracking(day)
    except Exception as e:
        logger.warning("[투자운영사] 졸업 재확인 기록 실패: %s", e)
    record_job("league_daily", status, detail)
    try:                                   # 화면(앱)용 데이터를 미리 계산해 둔다 — 열 때마다 20초 계산하던 문제(2026-12-21)
        from services.league.report import refresh_cache
        refresh_cache()
    except Exception as e:
        logger.warning("[투자운영사] 화면 캐시 갱신 실패(다음 조회 때 재계산): %s", e)
    return {"status": status, "detail": detail, "day": day, "next_day": nxt}


PRICE_TOL_PCT = 2.0    # 야후·네이버 시가/종가가 이보다 다르면 그날 그 종목 체결·손익절 판정을 보류
PRICE_CHECK_MAX = 150


def _cross_check_prices(bars: dict, states: dict, todays: dict, day: str) -> tuple[dict[str, dict], int]:
    """({바로잡을 종목: 네이버 일봉}, 확인 못 한 수). 본 투자자·규칙만 그림자의 주문·보유 종목만 네이버와 대조한다
    (쌍둥이 800명의 종목까지 대조하면 호출이 수천 건 — 바로잡은 일봉은 쌍둥이도 같이 쓰므로 조건이 같아진다).
    2026-12-23 첫 운영: 불일치 3건 모두 야후 쪽이 틀림(시가=고가로 찍힌 미완성 봉, 전날 봉) → 보류 대신 네이버 값 사용."""
    from clients.naver_client import stock_day_bar
    codes = set()
    for pf, st in states.items():
        if "~r" in pf:
            continue
        codes |= set(st["positions"])
        codes |= {o["code"] for o in todays.get(pf, [])}
    codes = sorted(c for c in codes if c in bars and c != ETF_CODE)[:PRICE_CHECK_MAX]
    fixed, unverified = {}, 0
    for c in codes:
        nb = stock_day_bar(c, day)
        if not nb or not all(nb.get(k) for k in ("open", "high", "low", "close")):
            unverified += 1
            continue
        yb = bars[c]
        for k in ("open", "close"):
            if yb.get(k) and abs(yb[k] / nb[k] - 1) * 100 > PRICE_TOL_PCT:
                fixed[c] = {k2: nb[k2] for k2 in ("open", "high", "low", "close")}
                logger.warning("[투자운영사] 일봉 불일치 %s %s: 야후 %s vs 네이버 %s — 네이버 값 사용", c, k, yb[k], nb[k])
                break
    return fixed, unverified


def _save_run_flags(day: str, blocked: list[str], n_fail: int) -> None:
    from services.profile_service import set_setting_raw
    try:
        set_setting_raw("league.run.flags", json.dumps({"date": day, "price_blocked": blocked, "llm_fail": n_fail},
                                                       ensure_ascii=False))
    except Exception as e:
        logger.warning("[투자운영사] 실행 표시 저장 실패: %s", e)


def _check_credit() -> None:
    """자회사 판단용 AI 크레딧(OpenRouter) 잔액을 기록 — 앱 상단 경고용. 실패해도 실행에는 영향 없음."""
    try:
        import requests
        from config.settings import OPENROUTER_API_KEY
        from services.profile_service import set_setting_raw
        if not OPENROUTER_API_KEY:
            return
        r = requests.get("https://openrouter.ai/api/v1/credits",
                         headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}"}, timeout=10)
        d = (r.json() or {}).get("data") or {}
        total, used = d.get("total_credits"), d.get("total_usage")
        if total is None or used is None:
            return
        set_setting_raw("llm.credit", json.dumps({"provider": "OpenRouter", "remaining": round(float(total) - float(used), 2),
                                                  "at": datetime.now(_KST).isoformat(timespec="minutes")}))
    except Exception as e:
        logger.info("[투자운영사] 크레딧 조회 실패(무시): %s", e)


REVIEW_POOL = 12          # 스윙형: 규칙 상위 후보 중 위원회에 올리는 수
REVIEW_POOL_MONTHLY = 25  # 월간형


def _committee_note(view: str, approve, reject, exits, extra: str = "") -> str:
    return json.dumps({"committee": True, "view": view, "extra": extra,
                       "approve": [c for c, _ in approve], "reject": reject[:12], "exit": exits}, ensure_ascii=False)


def _exit_orders(state: dict, exits: list[tuple[str, str]], already: set[str]) -> list[dict]:
    return [{"code": c, "side": "sell", "qty": state["positions"][c]["qty"], "reason": r}
            for c, r in exits if c in state["positions"] and c not in already]


def _plan_strategy(strat, states: dict, ctx: dict, nxt: str) -> str:
    """전략 1명(하우스 철학 심사) + 규칙만 그림자 1명 + 무작위 쌍둥이 10명의 다음 날 주문 기록."""
    from agents.league_agents import review_candidates
    st = states[strat.id]
    sub = dict(ctx, strategy=strat, free_slots=strat.max_pos - len(st["positions"]))
    note = ""
    n_new = 0
    if strat.mode == "slot":
        cands = strat.select(sub) or []
        if strat.uses_llm:                      # 테마: 선정 자체가 하우스 철학을 갖춘 LLM 판단
            from agents.league_agents import FAILURES
            note = sub.get("llm_note", "")
            orders, n_new = plan_slot(strat, st, ctx, cands)
            bad = FAILURES or note.startswith("파싱 실패")
            _save_plan(nxt, strat.id, orders, note, status=_fail_status() if bad else None)
            from agents.league_agents import theme_candidates
            rule_cands = theme_candidates(ctx)
        else:
            rule_cands = cands
            exits = _rule_exits(strat, st, ctx["ind"], ctx["day"])
            free = min(strat.max_pos - (len(st["positions"]) - len(exits)), strat.max_new_per_day)
            pool = cands[:REVIEW_POOL]
            if pool or st["positions"]:
                rv = review_candidates(strat, sub, st, pool, max(free, 0))
            else:
                rv = {"approve": [], "reject": [], "exit": [], "view": "규칙 후보 없음 — 관망", "raw": ""}
            if rv is None:
                orders = exits
                note = _committee_note("", [], [], [], "위원회 응답 해석 실패 — 신규 진입 없음(규칙 청산만 집행)")
                _save_plan(nxt, strat.id, orders, note, status=_fail_status())
            else:
                o, n_new = plan_slot(strat, st, ctx, rv["approve"])
                sold = {x["code"] for x in o if x["side"] == "sell"}
                orders = o + _exit_orders(st, rv["exit"], sold)
                note = _committee_note(rv["view"], rv["approve"], rv["reject"], rv["exit"],
                                       f"규칙 후보 {len(cands)}개 중 {len(pool)}개 심사")
                _save_plan(nxt, strat.id, orders, note, rv.get("raw", ""))
        ro, _ = plan_slot(strat, states[rule_id(strat.id)], ctx, rule_cands)
        _save_plan(nxt, rule_id(strat.id), ro, "규칙만(위원회 심사 없음)")
        for tw in twin_ids(strat.id):
            rng = random.Random(f"{nxt}:{tw}")
            tst = states[tw]
            picks = _random_picks(rng, ctx, set(tst["positions"]), 20)
            o, _ = plan_slot(_capped(strat, n_new), tst, ctx, picks)
            _save_plan(nxt, tw, o)
    elif strat.mode == "monthly":
        if _is_rebalance_day(ctx["day"], strat.id):
            # 리밸런싱 날은 청산 규칙에 걸리는 종목을 후보에서 빼고, 목표 밖 보유는 리밸런싱이 매도한다
            picks = _passes_exit(strat, ctx, strat.select(sub) or [])
            pool = picks[:REVIEW_POOL_MONTHLY]
            rv = review_candidates(strat, sub, st, pool, strat.max_pos) if pool else \
                {"approve": [], "reject": [], "exit": [], "view": "규칙 후보 없음", "raw": ""}
            if rv is None:
                orders = _rule_exits(strat, st, ctx["ind"], ctx["day"])
                note = _committee_note("", [], [], [], "위원회 응답 해석 실패 — 리밸런싱 보류(규칙 청산만 집행)")
                _save_plan(nxt, strat.id, orders, note, status=_fail_status())
                k = 0
            else:
                orders = plan_monthly(strat, st, ctx, rv["approve"])
                note = _committee_note(rv["view"], rv["approve"], rv["reject"], rv["exit"],
                                       f"월간 리밸런싱 — 규칙 후보 {len(picks)}개 중 {len(pool)}개 심사")
                _save_plan(nxt, strat.id, orders, note, rv.get("raw", ""))
                k = len(rv["approve"])
            _save_plan(nxt, rule_id(strat.id), plan_monthly(strat, states[rule_id(strat.id)], ctx, picks),
                       "규칙만(위원회 심사 없음)")
            for tw in twin_ids(strat.id):
                if rv is None:
                    _save_plan(nxt, tw, _rule_exits(strat, states[tw], ctx["ind"], ctx["day"]))
                    continue
                rng = random.Random(f"{nxt}:{tw}")
                rp = _passes_exit(strat, ctx, _random_picks(rng, ctx, set(), 60))[:k]
                _save_plan(nxt, tw, plan_monthly(strat, states[tw], ctx, rp))
        else:
            for pf in [strat.id, rule_id(strat.id)] + twin_ids(strat.id):
                _save_plan(nxt, pf, _rule_exits(strat, states[pf], ctx["ind"], ctx["day"]))
    elif strat.mode == "parent":
        # 모회사 추종: 신규 진입은 다음 날 정산 때 그날 발행된 추천으로 시가 체결(_parent_follow_orders).
        # 여기서는 보유기간 만료 청산만 예약한다.
        for pf in [strat.id] + twin_ids(strat.id):
            _save_plan(nxt, pf, _rule_exits(strat, states[pf], ctx["ind"], ctx["day"]))
    else:   # target (AI 종합 재량)
        note = _plan_ai(strat, states, dict(ctx, strategy=strat), nxt)
    return note


def _parent_follow_orders(day: str, states: dict, bars: dict, fund: dict) -> dict[str, list[dict]]:
    """모회사 직접 추종 자회사 + 쌍둥이의 오늘(D) 시가 매수 주문.

    (직전 거래일, D]에 발행된 모회사 추천(장전 08:20·주말 발행 = D 시가 이전 공개)을 D 시가에 산다.
    손절가·목표가는 모회사가 제시한 가격 그대로. 시가가 이미 손절가 이하이거나 목표가 이상이면 따르지 않는다.
    쌍둥이: 같은 날 같은 수, 무작위 종목, 같은 손절·목표 거리(%).
    """
    from services.league import parent as P
    strat = BY_ID.get("parent")
    if not strat or "parent" not in states:
        return {}
    try:
        recs = P.new_recs_for(day, prev_trading_day(day))
    except Exception as e:
        logger.warning("[투자운영사] 모회사 추천 조회 실패: %s", e)
        return {}
    st = states["parent"]
    closes_prev = {c: p.get("last") for c, p in st["positions"].items()}
    nav, _ = L.nav_of(st, closes_prev)
    out, dists = [], []
    seen = set(st["positions"])
    for r in recs:
        c, b = r["code"], bars.get(r["code"])
        if c in seen or not b or len(st["positions"]) + len(out) >= strat.max_pos:
            continue
        o = b["open"]
        stop, target = r.get("stop"), r.get("target")
        if (stop and o <= stop) or (target and o >= target):
            continue
        seen.add(c)
        qty = int(nav * strat.weight_pct / 100 // o)
        if qty <= 0:
            continue
        ver = f" {r['parent_version']}" if r.get("parent_version") else ""
        reason = f"[모회사{ver} 추천 {r['date']}] {str(r.get('rationale') or '')[:100]}"
        out.append({"code": c, "side": "buy", "qty": qty,
                    "meta": {"stop_price": stop, "target_price": target, "max_hold": strat.max_hold,
                             "stop_pct": None if stop else 15, "reason": reason}})
        dists.append(((1 - stop / o) * 100 if stop else 15, (target / o - 1) * 100 if target else None))
    result = {"parent": out}
    usable = sorted(c for c in bars if c in fund)
    for tw in twin_ids("parent"):
        tst = states[tw]
        rng = random.Random(f"{day}:{tw}")
        pool = [c for c in usable if c not in tst["positions"]]
        rng.shuffle(pool)
        tnav, _ = L.nav_of(tst, {c: p.get("last") for c, p in tst["positions"].items()})
        room = strat.max_pos - len(tst["positions"])
        orders = []
        for c, (sp, tp) in zip(pool, dists[:max(room, 0)]):
            o = bars[c]["open"]
            qty = int(tnav * strat.weight_pct / 100 // o) if o else 0
            if qty > 0:
                orders.append({"code": c, "side": "buy", "qty": qty,
                               "meta": {"stop_pct": sp, "target_pct": tp, "max_hold": strat.max_hold,
                                        "reason": "무작위 진입(대조군)"}})
        result[tw] = orders
    return result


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
        _save_plan(nxt, strat.id, [], "AI 판단 불가 — 매매 없음", status=_fail_status())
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
    """실데이터·실모델로 투자운영사 하루치를 '판단까지만' 돌려 본다. DB에 아무것도 쓰지 않는다(리그 시작일도 고정 안 함).

    확인 항목: 유니버스 스냅샷, 일봉 신선도, 전략별 후보 수, LLM 투자자 2명의 응답 해석(유효 건수 > 0), 소요 시간·메모리.
    """
    import resource
    import time
    from agents.league_agents import decide_ai
    t0 = time.time()
    day = day or last_complete_day()
    lines = [f"[투자운영사 시험 실행] 기준일 {day} (읽기 전용 — DB 기록 없음)"]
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
        from collections import Counter
        last_dates = Counter(i.get("date") for i in ind.values()).most_common(3)
        lines.append(f"  · 미갱신 예: {', '.join(stale[:5])} / 받은 마지막 봉 날짜 분포: {last_dates}")
    sample = ind.get("005930") or next(iter(ind.values()), None)
    if sample:
        lines.append(f"  · 지표 표본({'005930' if '005930' in ind else '첫 종목'}): 종가 {sample['close']:,.0f}, "
                     f"20일선 {sample['ma20'] or 0:,.0f}, RSI {sample['rsi14'] or 0:.0f}, 거래량배수 {sample['vol_ratio'] or 0:.2f}")
    ctx = {"day": day, "ind": ind, "fund": fund, "llm": llm, "events": _recent_events(day), "free_slots": 5}
    lines.append(f"- 최근 7일 호재 공시: {len(ctx['events'])}건")
    from services.league import parent as P
    pkg = P.build(day)
    ctx["parent"] = pkg
    lines.append(f"- 모회사 리서치 패키지: {'✅' if pkg['available'] else '❌ 없음'} {len(pkg['text'])}자, 추천 {len(pkg['recs'])}건, "
                 f"모회사 판단 태그 종목 {len(pkg['tags'])}개, 오늘 추종 대상 신규 추천 "
                 f"{len(P.new_recs_for(day, prev_trading_day(day)))}건")
    from services.league.house import context as _hctx, charter_digest
    hc = _hctx(day, ind)
    lines.append(f"- 하우스 DNA: 헌장 {len(charter_digest())}자, 공용 판단 자료 {len(hc)}자 — "
                 + ", ".join(t for t, k in (("고객 프로필", "고객 프로필"), ("월간 투자관", "투자관"), ("국면", "국면"),
                                            ("업종 전망", "업종"), ("학습 교훈", "교훈")) if k in hc))
    for s in STRATEGIES:
        try:
            if s.mode == "parent":
                continue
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
                from agents.league_agents import review_candidates
                sub = dict(ctx, strategy=s)
                picks = s.select(sub) or []
                top = ", ".join(f"{fund[c]['name']}" for c, _ in picks[:5])
                mark = "✅" if picks else "⚪(오늘 조건 맞는 종목 없음)"
                lines.append(f"- {s.name}: {mark} 규칙 후보 {len(picks)}개" + (f" — 상위: {top}" if top else ""))
                if s.uses_llm:
                    lines.append(f"  · AI 메모: {sub.get('llm_note', '')[:120]}")
                elif picks:
                    n = REVIEW_POOL_MONTHLY if s.mode == "monthly" else REVIEW_POOL
                    mx = s.max_pos if s.mode == "monthly" else s.max_new_per_day
                    rv = review_candidates(s, sub, L.new_state(CAPITAL), picks[:n], mx)
                    if rv is None:
                        lines.append("  · 위원회 심사: ❌ 응답 해석 실패")
                    else:
                        ap = ", ".join(fund[c]["name"] for c, _ in rv["approve"]) or "없음(관망)"
                        lines.append(f"  · 위원회 심사: ✅ 승인 {len(rv['approve'])} / 거절 {len(rv['reject'])} — 승인: {ap}")
                        if rv["approve"]:
                            lines.append(f"    {rv['approve'][0][1][:160]}")
                        if rv["reject"]:
                            c0, r0 = rv["reject"][0]
                            lines.append(f"    거절 예: {fund.get(c0, {}).get('name', c0)} — {r0[:120]}")
        except Exception as e:
            lines.append(f"- {s.name}: ❌ 오류 {type(e).__name__}: {str(e)[:150]}")
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    lines.append(f"- 소요 {time.time() - t0:.0f}초 · 최대 메모리 약 {peak:.0f}MB")
    return "\n".join(lines)
