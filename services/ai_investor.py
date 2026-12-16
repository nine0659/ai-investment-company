"""
services/ai_investor.py — AI 투자자 6개월 모의투자 실험 오케스트레이터 (2026-12-16)

목적: "AI가 실제로 투자를 잘하는가"를 운과 구분해 검증한다.

실험 설계(시작 시 system_settings에 고정 기록 — 사후 변경 금지):
  - 초기자금 1,000만원, 기간 6개월, 매 거래일 1회 판단.
  - 08:30 decide : 직전 거래일 종가 데이터만으로 판단 → 판단·주문을 DB에 '사전 기록'
                   (created_at이 장 시작 전 → 미래 정보 사용 불가를 기록으로 증명).
                   모의투자 서버(KIS VTS)에도 시장가 주문(스위치 켜진 경우만, 교차 검증용).
  - 16:30 settle : 당일 시가로 자체 장부 체결(슬리피지·수수료·거래세 반영) → 종가 평가 → NAV 기록.
                   KOSPI 종가·기준금리 기록, 모의계좌 평가액과 자체 장부 차이 기록.
  - 비교군 : 무작위 대조군 20개(같은 후보 풀·같은 종목 수·같은 교체 수, 날짜별 고정 시드),
             KOSPI200 ETF(069500) 단순보유, KOSPI 지수, 기준금리 일할 누적.
  - 성과지표(코드 계산): 누적수익률, 최대낙폭, 변동성, 샤프, KOSPI 대비 초과수익,
             무작위 대조군 중 순위(=운이 아닌 실력인지).

이 모듈은 텔레그램을 보내지 않는다(리포트 텍스트만 만든다). 발송·스케줄 등록은 사용자 승인 후 별도.
"""
from __future__ import annotations

import json
import logging
import math
import random
from datetime import date as _date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from services import paper_ledger as L

logger = logging.getLogger(__name__)
_KST = ZoneInfo("Asia/Seoul")

CONFIG_KEY = "ai_investor.config"
DEFAULT_CAPITAL = 10_000_000
DEFAULT_MONTHS = 6
N_RANDOM = 20
ETF_CODE = "069500"           # KODEX 200
POOL_MIN_MCAP_EOK = 3000      # 유동성 하한(시총 3,000억)
POOL_SIGNAL_N = 40            # 스크리너 신호 상위
POOL_LARGECAP_N = 40          # 시총 상위


def portfolios(cfg: dict) -> list[str]:
    return ["ai"] + [f"rand_{i:02d}" for i in range(cfg.get("n_random", N_RANDOM))] + ["etf"]


# ── 실험 설정 ───────────────────────────────────────────────────

def load_config() -> dict | None:
    from db.database import get_conn
    with get_conn() as conn:
        row = conn.execute(text("SELECT value FROM system_settings WHERE key=:k"), {"k": CONFIG_KEY}).fetchone()
    return json.loads(row[0]) if row else None


def start_experiment(start_date: str, base_kospi: float | None, base_rate: float | None,
                     capital: int = DEFAULT_CAPITAL, months: int = DEFAULT_MONTHS) -> dict:
    """설정을 한 번만 기록. 이미 있으면 그대로 반환(덮어쓰기 금지)."""
    existing = load_config()
    if existing:
        return existing
    d = _date.fromisoformat(start_date)
    end_month = d.month - 1 + months
    end = _date(d.year + end_month // 12, end_month % 12 + 1, min(d.day, 28))
    cfg = {"start_date": start_date, "end_date": end.isoformat(), "capital": capital,
           "n_random": N_RANDOM, "base_kospi": base_kospi, "base_rate": base_rate,
           "pool_rule": f"시총 {POOL_MIN_MCAP_EOK}억+ 중 신호 상위 {POOL_SIGNAL_N} + 시총 상위 {POOL_LARGECAP_N} + 보유",
           "costs": {"commission": L.COMMISSION_RATE, "sell_tax": L.SELL_TAX_RATE, "slippage": L.SLIPPAGE_RATE},
           "created_at": datetime.now(_KST).isoformat(timespec="seconds")}
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": CONFIG_KEY, "v": json.dumps(cfg, ensure_ascii=False)})
    return cfg


# ── 후보 풀 ────────────────────────────────────────────────────

_POOL_COLS = ("code", "name", "market", "close", "chg_pct", "mcap_eok", "per", "pbr", "cns_per", "target",
              "high52", "score", "signals", "ret_1m", "ret_3m")


def build_pool(before_date: str, held: set[str]) -> tuple[str | None, list[dict]]:
    """판단일 이전 마지막 스크리닝 스냅샷으로 후보 풀 구성. (스냅샷 날짜, 풀)."""
    from db.database import get_conn
    from services.data_guard import sanitize_stock_data
    with get_conn() as conn:
        snap = conn.execute(text("SELECT max(date) FROM universe_screen_daily WHERE date < :d"),
                            {"d": before_date}).scalar()
        if not snap:
            return None, []
        rows = conn.execute(text(f"SELECT {', '.join(_POOL_COLS)} FROM universe_screen_daily WHERE date=:d"),
                            {"d": snap}).fetchall()
    allrows = [dict(zip(_POOL_COLS, r)) for r in rows]
    liquid = [r for r in allrows if (r["mcap_eok"] or 0) >= POOL_MIN_MCAP_EOK and (r["close"] or 0) > 0]
    by_signal = sorted(liquid, key=lambda r: (-(r["score"] or 0), -(r["mcap_eok"] or 0)))[:POOL_SIGNAL_N]
    by_mcap = sorted(liquid, key=lambda r: -(r["mcap_eok"] or 0))[:POOL_LARGECAP_N]
    pool, seen = [], set()
    for r in by_signal + by_mcap + [r for r in allrows if r["code"] in held]:
        if r["code"] in seen or r["code"] == ETF_CODE:
            continue
        seen.add(r["code"])
        g = {"price": r["close"], "per": r["per"], "pbr": r["pbr"], "52w_high": r["high52"],
             "market_cap_억": r["mcap_eok"], "name": r["name"], "code": r["code"]}
        sanitize_stock_data(g)                                    # 이상치는 제거(N/A) — 수정하지 않는다
        r.update({"per": g["per"], "pbr": g["pbr"], "high52": g["52w_high"]})
        pool.append(r)
    return snap, pool


# ── 시세 ───────────────────────────────────────────────────────

def _market_of(codes: list[str]) -> dict[str, str]:
    from db.database import get_conn
    if not codes:
        return {}
    with get_conn() as conn:
        rows = conn.execute(text(
            "SELECT code, market FROM universe_screen_daily WHERE date=(SELECT max(date) FROM universe_screen_daily)")).fetchall()
    m = {c: (mk or "") for c, mk in rows}
    return {c: m.get(c, "") for c in codes}


def fetch_open_close(codes: list[str], day: str) -> dict[str, dict]:
    """{code: {"open", "close"}} — yfinance 일괄(주) → KIS 현재가(종가만, 폴백). 없는 종목은 빠진다."""
    out: dict[str, dict] = {}
    if not codes:
        return out
    mk = _market_of(codes)
    try:
        import yfinance as yf
        tmap = {}
        for c in codes:
            suffix = ".KQ" if mk.get(c, "").upper().startswith("KOSDAQ") else ".KS"
            tmap[c + suffix] = c
        start = _date.fromisoformat(day)
        df = yf.download(list(tmap), start=start.isoformat(), end=(start + timedelta(days=1)).isoformat(),
                         interval="1d", group_by="ticker", progress=False, auto_adjust=False, threads=True)
        for t, c in tmap.items():
            try:
                lvl0 = set(df.columns.get_level_values(0)) if getattr(df.columns, "nlevels", 1) > 1 else set()
                sub = df[t] if t in lvl0 else df
                row = sub.dropna(how="all").iloc[-1]
                o, cl = float(row["Open"]), float(row["Close"])
                if o > 0 and cl > 0 and not (math.isnan(o) or math.isnan(cl)):
                    out[c] = {"open": o, "close": cl}
            except Exception:
                continue
    except Exception as e:
        logger.warning("[AI투자자] yfinance 시세 실패: %s", e)
    missing = [c for c in codes if c not in out]
    if missing:
        try:
            from clients.kis_client import KISClient
            kis = KISClient()
            for c in missing:
                p = kis.get_stock_price_with_fallback(c).get("price")
                if p:
                    out[c] = {"open": None, "close": float(p)}
        except Exception as e:
            logger.warning("[AI투자자] KIS 폴백 실패: %s", e)
    return out


def fetch_kospi_close(day: str | None = None) -> float | None:
    try:
        from clients.market_data_client import fetch_naver_index_bars
        bars = fetch_naver_index_bars("KOSPI", n=5)
        if day:
            bars = [b for b in bars if str(b["date"])[:10] <= day]
        if bars:
            return float(bars[-1]["close"])
    except Exception:
        pass
    try:
        import yfinance as yf
        h = yf.Ticker("^KS11").history(period="7d")
        if day:
            h = h[h.index.strftime("%Y-%m-%d") <= day]
        if len(h):
            return float(h["Close"].iloc[-1])
    except Exception as e:
        logger.warning("[AI투자자] KOSPI 종가 조회 실패: %s", e)
    return None


def fetch_base_rate() -> float | None:
    try:
        from clients.official_stats_client import fetch_bis_policy_rates, fetch_ecos
        pts = fetch_ecos().get("base_rate") or fetch_bis_policy_rates(areas=("KR",)).get("KR")
        if pts:
            return float(pts[-1][1])
    except Exception as e:
        logger.warning("[AI투자자] 기준금리 조회 실패: %s", e)
    return None


# ── 무작위 대조군 ──────────────────────────────────────────────

def random_targets(day: str, pf: str, held: list[str], pool_codes: list[str], ai_prev: set[str],
                   ai_new: dict[str, float]) -> dict[str, float] | None:
    """AI와 같은 종목 수·같은 교체 수를 무작위로 흉내. AI 종목 구성이 안 바뀐 날은 None(거래 없음)."""
    ai_names = set(ai_new)
    if ai_names == ai_prev and held:
        return None
    rng = random.Random(f"{day}:{pf}")                                   # 날짜·대조군별 고정 시드(재현 가능)
    n_out, n_in = len(ai_prev - ai_names), len(ai_names - ai_prev)
    keep = sorted(held)
    rng.shuffle(keep)
    keep = keep[min(n_out, len(keep)):]
    choices = sorted(set(pool_codes) - set(keep))
    rng.shuffle(choices)
    names = keep + choices[:n_in]
    k = len(ai_names)
    if len(names) > k:
        names = names[:k]
    elif len(names) < k:
        names += [c for c in choices[n_in:] if c not in names][:k - len(names)]
    if not names:
        return {}
    total = sum(ai_new.values())
    return {c: total / len(names) for c in names}


# ── 08:30 판단 ─────────────────────────────────────────────────

def _save_decision(day, pf, status, targets, orders, rationale="", raw="", model=""):
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_decisions WHERE date=:d AND portfolio=:p"), {"d": day, "p": pf})
        conn.execute(text("INSERT INTO ai_inv_decisions (date, portfolio, status, targets_json, orders_json, "
                          "rationale, raw, model) VALUES (:d, :p, :s, :t, :o, :r, :raw, :m)"),
                     {"d": day, "p": pf, "s": status, "t": json.dumps(targets, ensure_ascii=False),
                      "o": json.dumps(orders, ensure_ascii=False), "r": rationale, "raw": raw[:8000], "m": model})


def _decision_exists(day: str) -> bool:
    from db.database import get_conn
    with get_conn() as conn:
        return bool(conn.execute(text("SELECT 1 FROM ai_inv_decisions WHERE date=:d AND portfolio='ai'"),
                                 {"d": day}).fetchone())


def _recent_summaries(n: int = 3) -> list[str]:
    from db.database import get_conn
    with get_conn() as conn:
        rows = conn.execute(text("SELECT date, rationale FROM ai_inv_decisions WHERE portfolio='ai' "
                                 "AND rationale<>'' ORDER BY date DESC LIMIT :n"), {"n": n}).fetchall()
    return [f"{d}: {r}" for d, r in reversed(rows)]


def run_decide(day: str | None = None, llm=None, send_paper_orders: bool = True) -> dict:
    """장 시작 전 판단. 반환 {"status", "detail"}. 같은 날 두 번 돌면 스킵(사전 기록 보존)."""
    from services.job_ledger import record_job
    from utils.market_calendar import is_krx_trading_day
    day = day or datetime.now(_KST).strftime("%Y-%m-%d")
    if not is_krx_trading_day(_date.fromisoformat(day)):
        return {"status": "skipped", "detail": "휴장일"}
    cfg = load_config()
    if cfg and day > cfg["end_date"]:
        return {"status": "skipped", "detail": f"실험 종료({cfg['end_date']})"}
    if _decision_exists(day):
        return {"status": "skipped", "detail": "오늘 판단 이미 기록됨"}

    if not cfg:
        cfg = start_experiment(day, fetch_kospi_close(), fetch_base_rate())
    states = {pf: (L.load_state(pf, before_date=day) or L.new_state(cfg["capital"])) for pf in portfolios(cfg)}

    ai = states["ai"]
    snap, pool = build_pool(day, set(ai["positions"]))
    if not pool:
        record_job("ai_investor_decide", "fail", "후보 풀 없음(universe_screen_daily 스냅샷 부재)")
        return {"status": "fail", "detail": "후보 풀 없음"}
    ref = {r["code"]: float(r["close"]) for r in pool if r.get("close")}
    nav, _ = L.nav_of(ai, ref)

    from agents.ai_investor_agent import decide, summary_line
    perf = performance_line()
    parsed, raw, model = decide(day, pool, ai, nav, perf, _recent_summaries(), llm=llm)
    if parsed is None:
        _save_decision(day, "ai", "parse_fail", {}, [], "", raw, model)
        record_job("ai_investor_decide", "fail", "AI 응답 파싱 실패 — 오늘은 매매 없음")
        return {"status": "fail", "detail": "파싱 실패(매매 없음)"}

    targets = parsed["targets"]
    orders = L.plan_orders(ai, targets, ref)
    rationale = summary_line(parsed)
    _save_decision(day, "ai", "planned" if orders else "hold", targets, orders, rationale, raw, model)

    # 무작위 대조군 — AI와 같은 풀·같은 교체 규모
    pool_codes = [r["code"] for r in pool]
    for pf in portfolios(cfg):
        if not pf.startswith("rand_"):
            continue
        st = states[pf]
        tg = random_targets(day, pf, list(st["positions"]), pool_codes, set(ai["positions"]), targets)
        if tg is None:
            _save_decision(day, pf, "hold", {}, [])
            continue
        ref_r = {**{c: p.get("last") for c, p in st["positions"].items()}, **ref}
        o = L.plan_orders(st, tg, ref_r)
        _save_decision(day, pf, "planned" if o else "hold", tg, o)

    # ETF 단순보유 — 첫날만 전액 매수
    etf = states["etf"]
    if not etf["positions"]:
        _save_decision(day, "etf", "planned", {ETF_CODE: 100}, [{"code": ETF_CODE, "side": "buy", "qty": 10**9}])
    else:
        _save_decision(day, "etf", "hold", {}, [])

    sent = _send_paper_orders(orders) if send_paper_orders else "미전송"
    detail = f"스냅샷 {snap}, 풀 {len(pool)}, 목표 {len(targets)}종목, 주문 {len(orders)}건, 모의주문 {sent}"
    if parsed["dropped"]:
        detail += f", 폐기 {len(parsed['dropped'])}"
    record_job("ai_investor_decide", "success" if orders else "empty", detail)
    return {"status": "success", "detail": detail, "targets": targets, "orders": orders}


def _send_paper_orders(orders: list[dict]) -> str:
    from clients.kis_paper_client import PaperKISClient, paper_orders_enabled
    if not orders or not paper_orders_enabled():
        return "비활성"
    kis = PaperKISClient()
    ok = sum(kis.place_market_order(o["code"], o["side"], o["qty"])["success"] for o in orders)
    return f"{ok}/{len(orders)} 접수"


# ── 16:30 정산 ─────────────────────────────────────────────────

def run_settle(day: str | None = None, price_fetcher=None) -> dict:
    """당일 시가 체결 → 종가 평가 → NAV·벤치마크 기록."""
    from db.database import get_conn
    from services.job_ledger import record_job
    from utils.market_calendar import is_krx_trading_day
    day = day or datetime.now(_KST).strftime("%Y-%m-%d")
    if not is_krx_trading_day(_date.fromisoformat(day)):
        return {"status": "skipped", "detail": "휴장일"}
    cfg = load_config()
    if not cfg or day < cfg["start_date"]:
        return {"status": "skipped", "detail": "실험 시작 전"}
    price_fetcher = price_fetcher or fetch_open_close

    with get_conn() as conn:
        rows = conn.execute(text("SELECT portfolio, status, orders_json FROM ai_inv_decisions WHERE date=:d"),
                            {"d": day}).fetchall()
    decisions = {pf: (st, json.loads(oj or "[]")) for pf, st, oj in rows}

    states = {pf: (L.load_state(pf, before_date=day) or L.new_state(cfg["capital"])) for pf in portfolios(cfg)}
    codes = set()
    for pf, st in states.items():
        codes |= set(st["positions"])
        codes |= {o["code"] for o in decisions.get(pf, ("", []))[1]}
    px = price_fetcher(sorted(codes), day)
    opens = {c: (v["open"] or v["close"]) for c, v in px.items()}       # 시가 없으면 종가 체결(판단은 장전이라 미래정보 아님)
    closes = {c: v["close"] for c, v in px.items()}

    with get_conn() as conn:                                              # 재실행 시 체결 중복 방지
        conn.execute(text("DELETE FROM ai_inv_trades WHERE date=:d"), {"d": day})
    total_stale = 0
    for pf, st in states.items():
        status, orders = decisions.get(pf, ("hold", []))
        if pf == "etf" and orders and orders[0]["qty"] >= 10**9 and opens.get(ETF_CODE):
            unit = opens[ETF_CODE] * (1 + L.SLIPPAGE_RATE) * (1 + L.COMMISSION_RATE)
            orders = [{"code": ETF_CODE, "side": "buy", "qty": math.floor(st["cash"] / unit)}]
        fills = L.apply_fills(st, orders, opens) if status in ("planned", "filled") else []
        L.mark(st, closes)
        nav, stale = L.nav_of(st, closes)
        total_stale += stale
        L.save_trades(day, pf, fills)
        L.save_nav(day, pf, st, nav, stale)
        if status == "planned":
            with get_conn() as conn:
                conn.execute(text("UPDATE ai_inv_decisions SET status='filled' WHERE date=:d AND portfolio=:p"),
                             {"d": day, "p": pf})

    kospi, rate = fetch_kospi_close(day), fetch_base_rate()
    with get_conn() as conn:
        if rate is None:
            rate = conn.execute(text("SELECT base_rate FROM ai_inv_benchmarks WHERE base_rate IS NOT NULL "
                                     "ORDER BY date DESC LIMIT 1")).scalar() or cfg.get("base_rate")
        conn.execute(text("DELETE FROM ai_inv_benchmarks WHERE date=:d"), {"d": day})
        conn.execute(text("INSERT INTO ai_inv_benchmarks (date, kospi, base_rate) VALUES (:d, :k, :r)"),
                     {"d": day, "k": kospi, "r": rate})

    check = _broker_check(day, states["ai"], closes)
    status = "fail" if kospi is None or total_stale else "success"
    detail = f"시세 {len(px)}/{len(codes)}, 직전가 대체 {total_stale}, KOSPI {kospi}, 모의계좌 {check}"
    record_job("ai_investor_settle", status, detail)
    return {"status": status, "detail": detail}


def _broker_check(day: str, ai_state: dict, closes: dict) -> str:
    from clients.kis_paper_client import PaperKISClient, paper_configured
    if not paper_configured():
        return "미설정"
    bal = PaperKISClient().get_balance()
    if bal is None:
        return "조회 실패"
    ledger_nav, _ = L.nav_of(ai_state, closes)
    diff = (bal["total_eval"] / ledger_nav - 1) * 100 if ledger_nav else None
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_broker_check WHERE date=:d"), {"d": day})
        conn.execute(text("INSERT INTO ai_inv_broker_check (date, ledger_nav, broker_nav, diff_pct, detail) "
                          "VALUES (:d, :l, :b, :p, :t)"),
                     {"d": day, "l": ledger_nav, "b": bal["total_eval"], "p": diff,
                      "t": json.dumps(bal["holdings"], ensure_ascii=False)})
    return f"차이 {diff:+.2f}%" if diff is not None else "비교 불가"


# ── 성과 지표 (전부 코드 계산) ──────────────────────────────────

def _series(pf: str) -> list[tuple[str, float]]:
    from db.database import get_conn
    with get_conn() as conn:
        return [(d, float(n)) for d, n in conn.execute(
            text("SELECT date, nav FROM ai_inv_nav WHERE portfolio=:p ORDER BY date"), {"p": pf}).fetchall()]


def stats(navs: list[float], capital: float, rf_annual_pct: float = 0.0) -> dict:
    """누적수익률·최대낙폭·연환산 변동성·샤프. navs는 일별 평가액(시작 전 capital 제외)."""
    if not navs:
        return {}
    series = [capital] + navs
    rets = [series[i] / series[i - 1] - 1 for i in range(1, len(series))]
    peak, mdd = series[0], 0.0
    for v in series:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    out = {"days": len(navs), "return_pct": (navs[-1] / capital - 1) * 100, "mdd_pct": mdd * 100}
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1))
        out["vol_pct"] = sd * math.sqrt(252) * 100
        out["sharpe"] = ((mean - rf_annual_pct / 100 / 252) / sd * math.sqrt(252)) if sd > 0 else None
    return out


def rate_return_pct(start: str, end: str, rates: list[tuple[str, float]], start_rate: float | None) -> float | None:
    """기준금리 일할 누적(달력일/365). rates: [(date, 연%)] 오름차순."""
    if start_rate is None and not rates:
        return None
    growth, cur_rate, prev = 1.0, start_rate if start_rate is not None else rates[0][1], _date.fromisoformat(start)
    for d, r in rates:
        dd = _date.fromisoformat(d)
        if dd <= prev:
            cur_rate = r if r is not None else cur_rate
            continue
        growth *= 1 + (cur_rate or 0) / 100 * (dd - prev).days / 365
        prev, cur_rate = dd, (r if r is not None else cur_rate)
    end_d = _date.fromisoformat(end)
    if end_d > prev:
        growth *= 1 + (cur_rate or 0) / 100 * (end_d - prev).days / 365
    return (growth - 1) * 100


def summarize() -> dict | None:
    cfg = load_config()
    if not cfg:
        return None
    from db.database import get_conn
    cap = float(cfg["capital"])
    with get_conn() as conn:
        bench = conn.execute(text("SELECT date, kospi, base_rate FROM ai_inv_benchmarks ORDER BY date")).fetchall()
        trades = conn.execute(text("SELECT pnl FROM ai_inv_trades WHERE portfolio='ai' AND side='sell'")).fetchall()
        turnover = conn.execute(text("SELECT COALESCE(SUM(qty*price),0) FROM ai_inv_trades WHERE portfolio='ai'")).scalar()
    rf = (bench[-1][2] if bench and bench[-1][2] is not None else cfg.get("base_rate")) or 0.0
    ai = _series("ai")
    if not ai:
        return {"cfg": cfg, "days": 0}
    out = {"cfg": cfg, "days": len(ai), "last_date": ai[-1][0],
           "ai": stats([n for _, n in ai], cap, rf), "etf": stats([n for _, n in _series("etf")], cap, rf)}
    kospi_last = next((k for _, k, _ in reversed(bench) if k), None)
    out["kospi_pct"] = (kospi_last / cfg["base_kospi"] - 1) * 100 if kospi_last and cfg.get("base_kospi") else None
    out["rate_pct"] = rate_return_pct(cfg["start_date"], ai[-1][0], [(d, r) for d, _, r in bench], cfg.get("base_rate"))
    rand = [stats([n for _, n in _series(f"rand_{i:02d}")], cap, rf) for i in range(cfg.get("n_random", N_RANDOM))]
    rand = [r for r in rand if r]
    out["random"] = sorted(r["return_pct"] for r in rand)
    if out["random"]:
        beaten = sum(1 for r in out["random"] if out["ai"]["return_pct"] > r)
        out["ai_rank"] = len(out["random"]) - beaten + 1
        out["ai_beat_share"] = beaten / len(out["random"]) * 100
        out["random_median"] = out["random"][len(out["random"]) // 2]
    pnls = [p for (p,) in trades if p is not None]
    out["closed_trades"] = len(pnls)
    out["win_rate"] = sum(1 for p in pnls if p > 0) / len(pnls) * 100 if pnls else None
    out["turnover_x"] = float(turnover or 0) / cap
    return out


def performance_line() -> str:
    s = summarize()
    if not s or not s.get("days"):
        return "실험 첫날(성과 없음)"
    k = s.get("kospi_pct")
    return (f"{s['days']}거래일 누적 {s['ai']['return_pct']:+.2f}% (KOSPI {k:+.2f}%)" if k is not None
            else f"{s['days']}거래일 누적 {s['ai']['return_pct']:+.2f}%")


def _pct(v, nd=2):
    return "N/A" if v is None else f"{v:+.{nd}f}%"


def build_report() -> str:
    """사람이 읽을 성과 리포트(텍스트). 숫자는 전부 summarize()의 코드 계산값."""
    s = summarize()
    if not s:
        return "AI 투자자 실험이 아직 시작되지 않았습니다."
    cfg = s["cfg"]
    if not s.get("days"):
        return f"AI 투자자 실험 {cfg['start_date']} 시작 — 아직 정산된 거래일이 없습니다."
    ai, etf = s["ai"], s.get("etf") or {}
    lines = [f"🤖 AI 투자자 모의투자 성적표 ({cfg['start_date']} ~ {s['last_date']}, {s['days']}거래일 / 종료 예정 {cfg['end_date']})",
             f"초기자금 {cfg['capital']:,}원 · 비용 반영(수수료 {cfg['costs']['commission']*100:.3f}%, "
             f"거래세 {cfg['costs']['sell_tax']*100:.2f}%, 슬리피지 {cfg['costs']['slippage']*100:.2f}%)", "",
             "📊 누적 수익률",
             f"• AI 투자자: {_pct(ai['return_pct'])}  (최대낙폭 {_pct(ai['mdd_pct'])})",
             f"• KOSPI 지수: {_pct(s.get('kospi_pct'))}",
             f"• KOSPI200 ETF 단순보유: {_pct(etf.get('return_pct'))}",
             f"• 기준금리 누적: {_pct(s.get('rate_pct'))}"]
    if s.get("random"):
        lines.append(f"• 무작위 대조군 {len(s['random'])}개 중앙값: {_pct(s['random_median'])} "
                     f"(범위 {_pct(s['random'][0])} ~ {_pct(s['random'][-1])})")
    lines += ["", "🎯 실력 판정 재료"]
    if s.get("kospi_pct") is not None:
        lines.append(f"• KOSPI 대비 초과수익: {_pct(ai['return_pct'] - s['kospi_pct'])}")
    if s.get("rate_pct") is not None:
        lines.append(f"• 기준금리 대비: {_pct(ai['return_pct'] - s['rate_pct'])}")
    if s.get("random"):
        lines.append(f"• 무작위 대조군 {len(s['random'])}개 중 {s['ai_rank']}등 (대조군의 {s['ai_beat_share']:.0f}%를 앞섬)")
    if ai.get("sharpe") is not None:
        etf_sh = "N/A" if etf.get("sharpe") is None else f"{etf['sharpe']:.2f}"
        lines.append(f"• 샤프지수 AI {ai['sharpe']:.2f} / ETF {etf_sh}")
    if s["win_rate"] is not None:
        lines.append(f"• 청산 거래 {s['closed_trades']}건 승률 {s['win_rate']:.0f}% · 누적 회전율 {s['turnover_x']:.1f}배")
    if s["days"] < 60:
        lines += ["", f"⚠️ 아직 {s['days']}거래일 — 표본이 짧아 실력과 운을 구분하기 어렵습니다(최소 3개월 이상 권장)."]
    return "\n".join(lines)
