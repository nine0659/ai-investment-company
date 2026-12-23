"""AI 투자운영사 (2026-12-17) — 지표·장부 체결 규칙·전략 선정·LLM 환각 차단·전 과정 회귀 테스트."""
import json

import pytest
from sqlalchemy import text

from services import paper_ledger as L
from services.league import indicators as I


# ── 지표 ────────────────────────────────────────────────────────

def test_indicators_basic():
    assert I.sma([1, 2, 3, 4], 2) == 3.5
    assert I.sma([1, 2, 3, 4], 2, offset=1) == 2.5
    assert I.rsi([float(x) for x in range(1, 40)]) == 100.0
    short = {k: [1.0] * 30 for k in ("open", "high", "low", "close", "volume")}
    short["date"] = ["d"] * 30
    assert I.compute(short) is None                       # 60봉 미만은 추세 판단 불가


def test_indicators_breakout_fields_exclude_today():
    n = 70
    bars = {"date": [f"d{i}" for i in range(n)], "open": [100.0] * n, "close": [100.0] * n,
            "high": [101.0] * (n - 1) + [120.0], "low": [99.0] * n, "volume": [10.0] * (n - 1) + [30.0]}
    ind = I.compute(bars, div_ttm=5.0)
    assert ind["hh20_prev"] == 101.0                      # 오늘 고가는 '이전 20일 고점'에 포함되지 않는다
    assert ind["vol_ratio"] == pytest.approx(3.0)
    assert ind["div_yield"] == pytest.approx(5.0)


# ── 장부: 손절·익절 집행 ─────────────────────────────────────────

def _pos(**kw):
    p = {"qty": 10, "avg": 10_000, "last": 10_000, "stop": 9_500, "target": 11_000, "trail": None,
         "peak": 10_000, "days": 3}
    p.update(kw)
    return {"cash": 0.0, "positions": {"A": p}}


def test_stop_hit_intraday_fills_at_stop():
    st = _pos()
    f = L.check_exits(st, {"A": {"open": 9_900, "high": 9_950, "low": 9_400, "close": 9_600}})
    assert f[0]["reason"] == "손절" and f[0]["ref_price"] == 9_500
    assert f[0]["price"] == pytest.approx(9_500 * (1 - L.SLIPPAGE_RATE))
    assert f[0]["hold_days"] == 3


def test_gap_down_fills_at_open_not_stop():
    st = _pos()
    f = L.check_exits(st, {"A": {"open": 9_000, "high": 9_100, "low": 8_900, "close": 9_000}})
    assert f[0]["reason"] == "손절(갭)" and f[0]["price"] == pytest.approx(9_000 * (1 - L.SLIPPAGE_RATE))


def test_both_stop_and_target_same_day_is_treated_as_stop():
    st = _pos()
    f = L.check_exits(st, {"A": {"open": 10_000, "high": 11_500, "low": 9_400, "close": 10_000}})
    assert f[0]["reason"] == "손절"


def test_target_hit():
    st = _pos()
    f = L.check_exits(st, {"A": {"open": 10_500, "high": 11_200, "low": 10_400, "close": 11_100}})
    assert f[0]["reason"] == "익절" and f[0]["pnl"] > 0


def test_trailing_stop_uses_prior_peak():
    st = _pos(stop=9_300, target=None, trail=10, peak=12_000)
    f = L.check_exits(st, {"A": {"open": 11_000, "high": 11_000, "low": 10_700, "close": 10_900}})
    assert f[0]["reason"] == "트레일링 손절" and f[0]["ref_price"] == pytest.approx(10_800)


def test_no_exit_updates_peak():
    st = _pos(target=None, trail=10)
    assert L.check_exits(st, {"A": {"open": 10_100, "high": 10_600, "low": 10_000, "close": 10_500}}) == []
    assert st["positions"]["A"]["peak"] == 10_600


def test_buy_sets_stop_target_from_fill_and_is_cash_capped():
    st = L.new_state(55_000)
    meta = {"stop_pct": 5, "target_pct": 10, "trail_pct": None, "max_hold": 15, "reason": "테스트"}
    f = L.apply_orders(st, [{"code": "A", "side": "buy", "qty": 100, "meta": meta}], {"A": 10_000}, "2026-12-14")
    assert f[0]["qty"] == 5 and st["cash"] >= 0
    p = st["positions"]["A"]
    assert p["stop"] == pytest.approx(9_500) and p["target"] == pytest.approx(11_000) and p["max_hold"] == 15


def test_round_trip_charges_tax_and_fees():
    st = L.new_state(1_000_000)
    L.apply_orders(st, [{"code": "A", "side": "buy", "qty": 10, "meta": {"reason": "x"}}], {"A": 10_000}, "d")
    f = L.apply_orders(st, [{"code": "A", "side": "sell", "qty": 10, "reason": "y"}], {"A": 10_000}, "d")
    assert f[0]["tax"] == pytest.approx(10 * 10_000 * (1 - L.SLIPPAGE_RATE) * L.SELL_TAX_RATE)
    assert f[0]["pnl"] < 0


# ── 전략 선정 규칙 ─────────────────────────────────────────────

def _ind(day, p=10_000.0, **kw):
    d = {"date": day, "open": p, "high": p * 1.02, "low": p * 0.98, "close": p, "volume": 1e6, "ma5": p, "ma20": p,
         "ma60": p * 0.9, "ma120": p * 0.85, "ma20_prev5": p * 0.98, "rsi14": 50.0, "atr14": p * 0.02,
         "hh20_prev": p * 1.1, "high20": p * 1.1, "vol_avg20_prev": 1e6, "vol_ratio": 1.0, "ret_5d": 1.0,
         "ret_1m": 2.0, "ret_3m": 5.0, "hi52": p * 1.2, "div_yield": 1.0}
    d.update(kw)
    return d


def _fund(code, **kw):
    f = {"code": code, "name": f"N{code}", "market": "KOSPI", "close": 10_000, "mcap_eok": 5000, "per": 20.0,
         "pbr": 2.0, "cns_per": None, "eps": 1000, "cns_eps": 1050, "industry": "1", "score": 0, "signals": "",
         "ret_3m": 5.0, "is_fin": False}
    f.update(kw)
    return f


def test_strategy_selectors():
    from services.league import strategies as S
    day = "2026-12-14"
    ind = {"PB": _ind(day), "BO": _ind(day, hh20_prev=9_500, vol_ratio=2.0, high20=10_000),
           "MR": _ind(day, rsi14=25, ma20=11_500, ret_5d=-8, high20=10_000),
           "STALE": _ind("2026-12-11")}
    fund = {c: _fund(c) for c in ind}
    ctx = {"day": day, "ind": ind, "fund": fund}
    assert [c for c, _ in S.sel_pullback(ctx)] == ["PB"]
    assert [c for c, _ in S.sel_breakout(ctx)] == ["BO"]
    assert [c for c, _ in S.sel_reversion(ctx)] == ["MR"]
    assert S.exit_reversion({}, _ind(day, ma20=9_000)) is not None


def test_value_selector_excludes_financials_and_unknown_industry():
    from services.league import strategies as S
    day = "2026-12-14"
    ind = {c: _ind(day) for c in ("V1", "V2", "FIN", "UNK")}
    fund = {"V1": _fund("V1", per=5, pbr=0.5), "V2": _fund("V2", per=8, pbr=0.9),
            "FIN": _fund("FIN", per=3, pbr=0.3, is_fin=True), "UNK": _fund("UNK", per=3, pbr=0.3, is_fin=None)}
    assert [c for c, _ in S.sel_value({"day": day, "ind": ind, "fund": fund})] == ["V1", "V2"]


# ── LLM 환각 차단 ──────────────────────────────────────────────

def test_parse_ai_clamps_and_drops():
    from agents.league_agents import AI_MAX_WEIGHT, AI_STOP_MAX, parse_ai
    raw = '{"targets":[{"code":"A","weight":40,"stop_pct":50},{"code":"ZZ","weight":10},{"code":"B","weight":"10%","stop_pct":"-7%"}]}'
    p = parse_ai(raw, {"A", "B"})
    assert p["targets"] == {"A": AI_MAX_WEIGHT, "B": 10.0}
    assert p["stops"] == {"A": AI_STOP_MAX, "B": 7.0}
    assert parse_ai("관망", {"A"}) is None


def test_theme_pick_rejects_codes_outside_candidates():
    from agents.league_agents import pick_theme
    day = "2026-12-14"
    ind = {"S1": _ind(day, vol_ratio=3.0, ret_5d=4.0), "S2": _ind(day)}
    ctx = {"day": day, "ind": ind, "fund": {c: _fund(c) for c in ind}, "events": [],
           "llm": lambda s, u, max_tokens=0: '{"picks":[{"code":"S2","reason":"x"},{"code":"S1","reason":"수급"}],"view":"v"}'}
    assert [c for c, _ in pick_theme(ctx)] == ["S1"]


# ── 전 과정 ────────────────────────────────────────────────────

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]   # 월~금
CODES = [f"{i:06d}" for i in range(200, 240)]


CALLS = []


def _fake_llm(system, user, max_tokens=0):
    CALLS.append((system, user))
    codes = [ln.split(" | ")[0] for ln in user.splitlines() if ln[:6].isdigit() and " | " in ln]
    if "투자위원회 위원" in system:
        return json.dumps({"approve": [{"code": c, "why_now": "w", "breaks_if": "b", "reason": "승인"} for c in codes],
                           "reject": [], "exit": [], "view": "위원회 테스트"})
    if "테마·이슈 스윙 트레이더" in system:
        return json.dumps({"picks": [{"code": c, "reason": "테스트 테마"} for c in codes[:1]], "view": "테마 테스트"})
    return json.dumps({"view": "중립", "targets": [{"code": CODES[0], "weight": 20, "stop_pct": 8, "reason": "r"},
                                                  {"code": CODES[1], "weight": 15, "reason": "r"}], "summary": "s"})


def _fetcher(mult_by_day):
    def f(codes, day):
        m = mult_by_day.get(day, 1.0)
        out = {}
        for k, c in enumerate(sorted(codes)):
            p = 10_000.0 * m
            kw = {"div_yield": 4.0}
            if k % 7 == 0:
                kw.update(hh20_prev=p * 0.95, vol_ratio=2.5, high20=p, ret_5d=3.0)      # 돌파·테마 후보
            out[c] = _ind(day, p, **kw)
        return out, []
    return f


@pytest.fixture
def league_db(monkeypatch):
    from db.database import get_conn, init_db
    from services.league import engine as E, market as M
    init_db()
    tables = ["ai_inv_decisions", "ai_inv_trades", "ai_inv_nav", "ai_inv_benchmarks"]

    def clean():
        with get_conn() as conn:
            for t in tables:
                conn.execute(text(f"DELETE FROM {t}"))
            conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": E.CONFIG_KEY})
            conn.execute(text("DELETE FROM system_settings WHERE key LIKE 'league.%' OR key='llm.credit'"))
            conn.execute(text("DELETE FROM universe_screen_daily WHERE date='2026-12-14'"))
            conn.execute(text("DELETE FROM industry_daily WHERE date='2026-12-14'"))
    clean()
    with get_conn() as conn:
        conn.execute(text("INSERT INTO industry_daily (date, ind_no, name) VALUES ('2026-12-14', '1', '반도체')"))
        for i, c in enumerate(CODES):
            conn.execute(text("INSERT INTO universe_screen_daily (date, code, name, market, close, mcap_eok, per, pbr, "
                              "eps, cns_eps, industry, score) VALUES ('2026-12-14', :c, :n, 'KOSPI', 10000, :m, :per, 0.8, "
                              "1000, 1300, '1', :s)"),
                         {"c": c, "n": f"종목{i}", "m": 5000 + i * 100, "per": 5 + i % 10, "s": i % 4})
    monkeypatch.setattr(M, "fetch_kospi_close", lambda day: 2500.0 if day == DAYS[0] else 2525.0)
    monkeypatch.setattr(M, "fetch_base_rate", lambda: 2.5)
    monkeypatch.setattr(M, "kospi_regime", lambda day: "횡보")
    monkeypatch.setattr(E, "_check_credit", lambda: None)
    monkeypatch.setattr("clients.naver_client.stock_day_bar", lambda code, day: None)
    yield E
    clean()


def test_full_week(league_db):
    E = league_db
    from db.database import get_conn
    from services.league.report import daily_report
    mult = {DAYS[0]: 1.0, DAYS[1]: 1.0, DAYS[2]: 1.06, DAYS[3]: 1.12, DAYS[4]: 1.05}
    fetch = _fetcher(mult)
    r = E.run_daily(DAYS[0], fetcher=fetch, llm=_fake_llm)
    assert r["status"] == "success" and r["next_day"] == DAYS[1]
    with get_conn() as conn:
        plans = {p: json.loads(o) for p, o in conn.execute(text(
            "SELECT portfolio, orders_json FROM ai_inv_decisions WHERE date=:d"), {"d": DAYS[1]}).fetchall()}
    assert len(plans) == len(E.all_portfolios())
    assert plans["value"] and plans["growth"] and plans["ai"]              # 첫날: 월간형은 바로 편입, AI도 편입
    assert len([o for o in plans["pullback"] if o["side"] == "buy"]) == 2      # 하루 신규 진입 상한 2
    assert len([o for o in plans["pullback~r00"] if o["side"] == "buy"]) == 2  # 쌍둥이도 같은 수

    for d in DAYS[1:]:
        assert E.run_daily(d, fetcher=fetch, llm=_fake_llm)["status"] == "success"
    with get_conn() as conn:
        n_nav = conn.execute(text("SELECT count(*) FROM ai_inv_nav WHERE date=:d"), {"d": DAYS[4]}).scalar()
        reasons = {r[0] for r in conn.execute(text("SELECT reason FROM ai_inv_trades WHERE portfolio='pullback' AND side='sell'"))}
        n_tr = conn.execute(text("SELECT count(*) FROM ai_inv_trades WHERE date=:d"), {"d": DAYS[4]}).scalar()
    assert n_nav == len(E.all_portfolios())
    assert "익절" in reasons or "익절(갭)" in reasons                         # +12% 날 +10% 익절 집행

    E.run_daily(DAYS[4], fetcher=fetch, llm=_fake_llm)                       # 재실행해도 체결 중복 없음
    with get_conn() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_inv_trades WHERE date=:d"), {"d": DAYS[4]}).scalar() == n_tr

    rep = daily_report(DAYS[4])
    for s in ("AI 투자운영사", "오늘 체결", "예약 주문", "주간 실행력", "졸업 판정", "표본"):
        assert s in rep

    from services.league.report import snapshot
    from services.league.strategies import STRATEGIES
    snap = snapshot()
    assert snap["started"] and snap["day"] == DAYS[4]
    assert {v["id"] for v in snap["investors"]} == {s.id for s in STRATEGIES}
    pb = next(v for v in snap["investors"] if v["id"] == "pullback")
    h = pb["holdings"][0]
    assert h["name"].startswith("종목") and h["qty"] > 0 and h["stop"] and h["reason"]   # 보유 종목이 이름·손절선·근거와 함께 보인다
    assert pb["trades"] and pb["chart"]["dates"][-1] == DAYS[4]
    assert pb["rule_return_pct"] is not None and pb["committee"]["approve"]      # 규칙만 대비·위원회 판단이 화면에
    json.dumps(snap)                                                         # 웹 응답으로 직렬화 가능


def test_dividend_strategy_removed():
    from services.league.strategies import BY_ID
    assert "dividend" not in BY_ID and len(BY_ID) == 8          # 7명 + 모회사 추천 추종(2026-12-18)


def test_league_web_requires_password(monkeypatch):
    import base64
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("WEB_PASSWORD", "secret")
    import web.app as web_app
    importlib.reload(web_app)
    client = TestClient(web_app.app)
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:secret").decode()}
    assert client.get("/league").status_code == 401
    assert client.get("/api/league").status_code == 401
    assert client.get("/league", headers=auth).status_code == 200
    assert client.get("/api/league", headers=auth).status_code == 200


def test_stale_data_day_does_nothing(league_db):
    E = league_db
    r = E.run_daily(DAYS[0], fetcher=lambda codes, day: ({}, list(codes)), llm=_fake_llm)
    assert r["status"] == "fail"
    assert E.load_config() is None                        # 설정도 고정하지 않는다(시작일 오염 방지)


def test_ai_parse_failure_means_no_trades(league_db):
    E = league_db
    from db.database import get_conn
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=lambda s, u, max_tokens=0: "모르겠습니다")
    with get_conn() as conn:
        st, o = conn.execute(text("SELECT status, orders_json FROM ai_inv_decisions WHERE date=:d AND portfolio='ai'"),
                             {"d": DAYS[1]}).fetchone()
    assert st == "parse_fail" and json.loads(o) == []


def test_holiday_skipped(league_db):
    assert league_db.run_daily("2026-12-25")["status"] == "skipped"


def test_check_is_read_only_and_reports(league_db):
    E = league_db
    from db.database import get_conn
    out = E.run_check(DAYS[0], fetcher=_fetcher({}), llm=_fake_llm)
    assert "눌림목 스윙: ✅" in out and "AI 종합 재량: ✅ 유효 2종목" in out and "40/41" not in out
    with get_conn() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_inv_decisions")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM ai_inv_nav")).scalar() == 0
    assert E.load_config() is None


def test_last_complete_day_and_intraday_guard():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from services.league.engine import last_complete_day
    kst = ZoneInfo("Asia/Seoul")
    assert last_complete_day(datetime(2026, 12, 17, 10, 0, tzinfo=kst)) == "2026-12-16"   # 장중 → 전 거래일
    assert last_complete_day(datetime(2026, 12, 17, 18, 0, tzinfo=kst)) == "2026-12-17"
    assert last_complete_day(datetime(2026, 12, 21, 9, 0, tzinfo=kst)) == "2026-12-18"    # 월요일 아침 → 금요일


def test_league_failures_not_sent_to_telegram_health(monkeypatch):
    """사용자 요청(2026-12-17): 리그 실패는 텔레그램 헬스체크 경보에서 빼고 웹 배너로만 보인다."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from db.database import get_conn, init_db
    from services import job_ledger as J
    init_db()
    y = (datetime.now(ZoneInfo("Asia/Seoul")) - timedelta(days=1)).strftime("%Y-%m-%d")
    with get_conn() as conn:
        conn.execute(text("DELETE FROM job_runs WHERE date=:d AND job_name LIKE '%league%'"), {"d": y})
        conn.execute(text("INSERT INTO job_runs (date, job_name, status, detail) VALUES (:d, 'league_daily', 'fail', 'x')"), {"d": y})
    try:
        assert not any("league" in p for p in J.get_yesterday_problems())
        assert "league_daily" in J._EXPECTED_BY_WEEKDAY[0]          # 흔적 점검 대상에는 그대로 남는다
    finally:
        with get_conn() as conn:
            conn.execute(text("DELETE FROM job_runs WHERE date=:d AND job_name LIKE '%league%'"), {"d": y})


def test_app_install_assets_are_public_but_data_is_not(monkeypatch):
    import base64
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("WEB_PASSWORD", "secret")
    import web.app as web_app
    importlib.reload(web_app)
    c = TestClient(web_app.app)
    m = c.get("/static/league/manifest.webmanifest")
    assert m.status_code == 200 and json.loads(m.text)["start_url"] == "/league"
    assert c.get("/static/league/icon-192.png").status_code == 200
    assert c.get("/league-sw.js").status_code == 200
    assert c.get("/api/league").status_code == 401
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:secret").decode()}
    page = c.get("/league", headers=auth).text
    assert 'rel="manifest"' in page and "apple-touch-icon" in page


def test_every_llm_investor_carries_house_philosophy(league_db):
    """사용자 요구(2026-12-18): 모든 투자자가 기존 투자 에이전트의 철학·판단 기준을 갖추고 판단한다."""
    E = league_db
    CALLS.clear()
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=_fake_llm)
    assert len(CALLS) >= 6                                        # 규칙형 5명 위원회 + 테마 + AI
    for system, user in CALLS:
        assert "Howard Marks" in system and "하우스 투자 철학" in system   # CIO 헌장
        assert "스타일 계약" in system                                     # 스타일 규칙과의 우선순위
        assert "하우스 검증 신호" in user                                  # 공용 판단 자료


def test_committee_failure_means_no_new_entries_but_rule_shadow_trades(league_db):
    E = league_db
    from db.database import get_conn

    def llm(system, user, max_tokens=0):
        return "판단 불가" if "투자위원회 위원" in system else _fake_llm(system, user)
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=llm)
    with get_conn() as conn:
        rows = {p: (st, json.loads(o)) for p, st, o in conn.execute(text(
            "SELECT portfolio, status, orders_json FROM ai_inv_decisions WHERE date=:d"), {"d": DAYS[1]}).fetchall()}
    assert rows["pullback"][0] == "parse_fail" and not [o for o in rows["pullback"][1] if o["side"] == "buy"]
    assert [o for o in rows["pullback~rule"][1] if o["side"] == "buy"]       # 규칙만 그림자는 그대로 매수
    assert not [o for o in rows["pullback~r00"][1] if o["side"] == "buy"]    # 쌍둥이도 같은 수(0) 진입


def test_old_version_league_is_restarted(league_db):
    E = league_db
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": E.CONFIG_KEY, "v": json.dumps({"start_date": "2026-12-11", "capital": 1})})
        conn.execute(text("INSERT INTO ai_inv_nav (date, portfolio, nav, cash) VALUES ('2026-12-11', 'pullback', 1, 1)"))
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=_fake_llm)
    cfg = E.load_config()
    assert cfg["version"] == E.LEAGUE_VERSION and cfg["start_date"] == DAYS[0]
    with get_conn() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_inv_nav WHERE date='2026-12-11'")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM system_settings WHERE key LIKE 'league.config.archive.%'")).scalar() >= 1
        conn.execute(text("DELETE FROM system_settings WHERE key LIKE 'league.config.archive.%'"))


def test_fetch_indicators_cuts_bars_after_day(monkeypatch):
    """D+1 이후 봉이 와도 잘라내고, D 봉을 확인한다(자정 이후 실행 시 D 봉 누락 사고 대응)."""
    import pandas as pd
    import yfinance as yf
    from services import memory_watch
    from services.league import market as M
    idx = pd.date_range("2026-08-01", "2026-12-21", freq="B")
    n = len(idx)
    cols = pd.MultiIndex.from_product([["005930.KS", "000660.KS"], ["Open", "High", "Low", "Close", "Volume", "Dividends"]])
    df = pd.DataFrame(1.0, index=idx, columns=cols)
    for t in ("005930.KS", "000660.KS"):
        df[(t, "Close")] = [100.0 + k for k in range(n)]
        df[(t, "Dividends")] = 0.0
    monkeypatch.setattr(yf, "download", lambda *a, **k: df)
    monkeypatch.setattr(memory_watch, "guard", lambda *a, **k: None)
    ind, stale = M.fetch_indicators({"005930": "KOSPI", "000660": "KOSPI"}, "2026-12-17")
    assert stale == [] and ind["005930"]["date"] == "2026-12-17"
    assert ind["005930"]["close"] == 100.0 + list(idx.strftime("%Y-%m-%d")).index("2026-12-17")


def test_parent_follower_buys_parent_recommendations_at_open(league_db):
    """모회사 추천(장전 발행)을 그날 시가에, 모회사가 제시한 손절가·목표가 그대로 따른다. 쌍둥이는 같은 수 무작위."""
    E = league_db
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM stock_recommendations WHERE date=:d"), {"d": DAYS[1]})
        conn.execute(text("INSERT INTO stock_recommendations (date, code, name, entry_price, stop_price, target_price, rationale) "
                          "VALUES (:d, :c, 'A', 10000, 9000, 12000, '모회사 근거'), "
                          "(:d, :c2, 'B', 10000, 10500, 13000, '시가가 손절가 아래라 따르지 않음')"),
                     {"d": DAYS[1], "c": CODES[3], "c2": CODES[4]})
    try:
        E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=_fake_llm)
        CALLS.clear()
        E.run_daily(DAYS[1], fetcher=_fetcher({}), llm=_fake_llm)
        with get_conn() as conn:
            pos = json.loads(conn.execute(text("SELECT positions_json FROM ai_inv_nav WHERE date=:d AND portfolio='parent'"),
                                          {"d": DAYS[1]}).scalar())
            twin = json.loads(conn.execute(text("SELECT positions_json FROM ai_inv_nav WHERE date=:d AND portfolio='parent~r00'"),
                                           {"d": DAYS[1]}).scalar())
        assert list(pos) == [CODES[3]]
        assert pos[CODES[3]]["stop"] == 9000 and pos[CODES[3]]["target"] == 12000
        assert "모회사 추천" in pos[CODES[3]]["reason"]
        assert len(twin) == 1
        assert any("모회사 추천" in u for _, u in CALLS)      # 다른 자회사들도 모회사 판단을 받는다
        assert any("모회사(투자자문 에이전트) 일일 리서치 패키지" in u for _, u in CALLS)
    finally:
        with get_conn() as conn:
            conn.execute(text("DELETE FROM stock_recommendations WHERE date=:d"), {"d": DAYS[1]})


def test_snapshot_survives_old_config_and_uses_one_query(league_db, monkeypatch):
    """2026-12-18 사고: v1 설정(모회사 추종 없음)이 남은 상태에서 화면이 '불러오는 중'에 멈춤 — 깨지지 않아야 한다."""
    E = league_db
    from db.database import get_conn
    from services.league import report as R
    with get_conn() as conn:
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"),
                     {"k": E.CONFIG_KEY, "v": json.dumps({"start_date": DAYS[0], "capital": 10_000_000, "strategies": {}})})
        conn.execute(text("INSERT INTO ai_inv_nav (date, portfolio, nav, cash) VALUES (:d, 'pullback', 1, 1)"), {"d": DAYS[0]})
    snap = R.snapshot()
    assert snap["started"] is False and snap.get("restarting") is True
    with get_conn() as conn:
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": E.CONFIG_KEY})
        conn.execute(text("DELETE FROM ai_inv_nav"))
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=_fake_llm)
    E.run_daily(DAYS[1], fetcher=_fetcher({}), llm=_fake_llm)
    per_pf = []
    real = R.series
    monkeypatch.setattr(R, "series", lambda pf, until=None: (per_pf.append(R._SERIES_CACHE is None), real(pf, until))[1])
    snap = R.snapshot()
    assert snap["started"] and len(snap["investors"]) == 8
    assert per_pf and not any(per_pf)              # 화면 조회 중에는 전부 일괄 캐시에서 읽는다(포트폴리오별 쿼리 없음)
    assert R._SERIES_CACHE is None


def test_league_page_has_no_external_cdn(monkeypatch):
    """2026-12-18 사고: 외부 CDN 의존으로 화면이 '불러오는 중'에 멈춤 — 화면 구성요소는 자체 서버에서만."""
    import base64
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("WEB_PASSWORD", "secret")
    import web.app as web_app
    importlib.reload(web_app)
    c = TestClient(web_app.app)
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:secret").decode()}
    r = c.get("/league", headers=auth)
    assert r.headers.get("cache-control") == "no-store"
    for bad in ("unpkg.com", "cdn.tailwindcss.com", "cdn.jsdelivr.net"):
        assert bad not in r.text
    for path in ("/static/league/league.css", "/static/league/alpine-3.17.6.min.js", "/static/league/chart-4.6.3.umd.js"):
        assert c.get(path).status_code == 200            # 인증 없이도 받아진다(데이터 아님)


def test_auth_cookie_keeps_login(monkeypatch):
    """2026-12-21: 한 번 로그인하면 쿠키로 유지(앱 열 때마다 로그인 창 방지). 쿠키 없이·틀린 쿠키는 여전히 차단."""
    import base64
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("WEB_PASSWORD", "secret")
    import web.app as web_app
    importlib.reload(web_app)
    c = TestClient(web_app.app)
    assert c.get("/league").status_code == 401
    r = c.get("/league", headers={"Authorization": "Basic " + base64.b64encode(b"u:secret").decode()})
    assert r.status_code == 200 and "inv_auth" in r.cookies
    assert c.get("/league").status_code == 200                       # 같은 기기: 다시 안 묻는다
    c2 = TestClient(web_app.app)
    c2.cookies.set("inv_auth", "forged")
    assert c2.get("/league").status_code == 401


def test_cached_snapshot_reuses_until_new_day(monkeypatch):
    """정산일이 같으면 저장된 화면 데이터를 그대로(재계산 없음), 새 정산일이면 재계산."""
    import json as _j
    from services.league import report as R
    store = {}
    calls = []

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k):
            class _R:
                def scalar(_s): return store.get("v")
            return _R()
    monkeypatch.setattr(R, "_conn", lambda: _Conn())
    monkeypatch.setattr(R, "last_run", lambda: {"status": "success"})
    day = {"v": "2026-12-18"}
    monkeypatch.setattr(R, "_latest_day", lambda: day["v"])
    from services.league.engine import LEAGUE_VERSION

    def _refresh():
        calls.append(day["v"])
        data = {"started": True, "day": day["v"], "investors": []}
        store["v"] = _j.dumps({"version": LEAGUE_VERSION, "data": data})
        return data
    monkeypatch.setattr(R, "refresh_cache", _refresh)
    R.cached_snapshot(); R.cached_snapshot()
    assert calls == ["2026-12-18"]
    day["v"] = "2026-12-21"
    assert R.cached_snapshot()["day"] == "2026-12-21" and len(calls) == 2


def test_parent_view_endpoint(monkeypatch):
    """모회사 화면 API — 빈 DB에서도 깨지지 않고 구조를 돌려준다."""
    import base64
    import importlib
    from fastapi.testclient import TestClient
    monkeypatch.setenv("WEB_PASSWORD", "secret")
    import web.app as web_app
    importlib.reload(web_app)
    from db.database import init_db
    init_db()
    c = TestClient(web_app.app)
    r = c.get("/api/league/parent", headers={"Authorization": "Basic " + base64.b64encode(b"u:secret").decode()})
    assert r.status_code == 200, r.text
    j = r.json()
    assert {"briefing", "recs", "jobs", "muted"} <= set(j)



# ── 2026-12-23 그룹 보완 8가지 ──────────────────────────────────

def test_amend_config_keeps_books_and_moves_twin_window(league_db):
    """기록을 지우지 않고 설정만 개정: 쌍둥이 100명·95%·재확인·국면, 개정 전 설정 보관, 비교 구간 시작일 기록."""
    E = league_db
    from db.database import get_conn
    old = {"version": E.LEAGUE_VERSION, "start_date": "2026-12-18", "capital": E.CAPITAL, "n_twins": 10,
           "graduation": {"beat_twins_share": 90, "max_mdd_pct": -20}}
    with get_conn() as conn:
        conn.execute(text("INSERT INTO system_settings (key, value) VALUES (:k, :v)"), {"k": E.CONFIG_KEY, "v": json.dumps(old)})
        conn.execute(text("INSERT INTO ai_inv_nav (date, portfolio, nav, cash, positions_json) "
                          "VALUES ('2026-12-21','pullback',10100000,0,'{}')"))
    new = E.amend_config(old, "2026-12-23", "2026-12-24")
    assert new["n_twins"] == 100 and new["twin_window_from"] == "2026-12-24"
    assert new["graduation"]["beat_twins_share"] == 95 and new["graduation"]["confirm_days"] == 63
    assert new["graduation"]["max_mdd_pct"] == -20 and new["amendments"][-1]["why"]
    with get_conn() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_inv_nav WHERE portfolio='pullback'")).scalar() == 1   # 장부 유지
        assert json.loads(conn.execute(text("SELECT value FROM system_settings WHERE key='league.config.before.2026-12-23'")).scalar())["n_twins"] == 10
    assert E.amend_config(E.load_config(), "2026-12-24", "2026-12-28")["twin_window_from"] == "2026-12-24"   # 한 번만


def test_twin_compare_uses_same_window(monkeypatch):
    from services.league import report as R
    data = {"x": [("2026-12-21", 11_000_000.0), ("2026-12-24", 11_000_000.0), ("2026-12-28", 11_550_000.0)]}
    for j in range(100):
        data[f"x~r{j:02d}"] = ([("2026-12-21", 10_000_000.0)] if j < 10 else []) + \
            [("2026-12-24", 10_000_000.0), ("2026-12-28", 10_000_000.0 * (1 + j / 1000))]
    monkeypatch.setattr(R, "series", lambda pf, until=None: data.get(pf, []))
    cfg = {"capital": 10_000_000, "n_twins": 100, "twin_window_from": "2026-12-24"}
    tw, mine, label = R.twin_compare("x", cfg, "2026-12-28", data["x"])
    assert len(tw) == 100 and label.startswith("2026-12-24")
    assert abs(mine - 5.0) < 1e-6            # 12/21부터의 +10%가 아니라 구간 수익률 +5%로 비교


def test_graduation_needs_confirmation_and_regimes():
    from services.league import report as R
    cfg = {"graduation": {"min_closed_trades": 1, "min_months_monthly": 0, "min_months_all": 0, "beat_twins_share": 95,
                          "max_mdd_pct": -20, "beat_kospi_and_rate": True, "beat_etf": True, "mdd_not_worse_than_etf": True,
                          "confirm_days": 3, "min_regimes": 2, "regime_min_days": 2, "max_judgment_fail_pct": 5}}
    inv = {"id": "x", "sc": {"mode": "slot"}, "days": 200, "ex": {"closed": 40}, "twin_beat_pct": 97,
           "stats": {"return_pct": 20, "mdd_pct": -5}, "fail_pct": 0,
           "regimes": [{"regime": "상승", "days": 5, "return_pct": 9}], "dates": ["d1", "d2", "d3", "d4", "d5"]}
    etf = {"return_pct": 5, "mdd_pct": -10}
    v, why = R.graduation(inv, cfg, 3, 2, etf, {})
    assert v == "미달" and any("국면" in w for w in why)          # 한 국면만 겪음
    inv["regimes"].append({"regime": "하락", "days": 3, "return_pct": 1})
    assert R.graduation(inv, cfg, 3, 2, etf, {})[0] == "재확인 중"
    assert R.graduation(inv, cfg, 3, 2, etf, {"x": "d2"})[0] == "통과"         # d3·d4·d5 = 3거래일 계속 통과
    inv["fail_pct"] = 8
    assert R.graduation(inv, cfg, 3, 2, etf, {"x": "d2"})[0] == "미달"


def test_regime_returns():
    from services.league import report as R
    R._REGIME_CACHE = {"a": "상승", "b": "상승", "c": "하락"}
    try:
        out = R.regime_returns([("a", 10_100_000.0), ("b", 10_201_000.0), ("c", 9_690_950.0)], 10_000_000, "c")
    finally:
        R._REGIME_CACHE = None
    up = next(r for r in out if r["regime"] == "상승")
    dn = next(r for r in out if r["regime"] == "하락")
    assert up["days"] == 2 and abs(up["return_pct"] - 2.01) < 1e-6 and abs(dn["return_pct"] + 5.0) < 1e-6


def test_llm_failure_is_judgment_fail_not_hold(league_db):
    """AI 호출이 실패한 날은 '관망'이 아니라 llm_fail(판단 불가)로 기록된다."""
    E = league_db
    from db.database import get_conn

    def boom(s, u, max_tokens=0):
        raise RuntimeError("크레딧 소진")
    E.run_daily(DAYS[0], fetcher=_fetcher({}), llm=boom)
    with get_conn() as conn:
        st = dict(conn.execute(text("SELECT portfolio, status FROM ai_inv_decisions WHERE date=:d AND portfolio IN ('ai','pullback','theme')"),
                               {"d": DAYS[1]}).fetchall())
    assert st["ai"] == "llm_fail" and st["pullback"] == "llm_fail" and st["theme"] == "llm_fail"
    from services.league.report import judgment_fail_days
    assert judgment_fail_days("ai") == 1


def test_pinned_model_never_falls_back(monkeypatch):
    import clients.openai_client as C
    calls = []

    class _Cli:
        def __init__(self, name):
            self.chat = type("x", (), {"completions": type("y", (), {"create": staticmethod(
                lambda **k: calls.append((name, k["model"])) or (_ for _ in ()).throw(RuntimeError("down")))})})
    monkeypatch.setattr(C, "get_client", lambda: _Cli("openai"))
    monkeypatch.setattr(C, "get_fallback_client", lambda: _Cli("openrouter"))
    import pytest
    with pytest.raises(RuntimeError):
        C.chat_pinned("s", "u", "openai/gpt-4.1-mini")
    assert calls == [("openrouter", "openai/gpt-4.1-mini")]          # 한 곳만, 다른 모델로 안 넘어감


def test_price_cross_check_uses_naver_on_mismatch(monkeypatch):
    from services.league import engine as E
    bars = {"A": {"open": 100, "close": 101}, "B": {"open": 100, "close": 101}, "C": {"open": 50, "close": 50}}
    naver = {"A": {"open": 100.5, "high": 102, "low": 99, "close": 101}, "B": {"open": 110, "high": 112, "low": 99, "close": 101}}
    monkeypatch.setattr("clients.naver_client.stock_day_bar", lambda c, d: naver.get(c))
    states = {"pullback": {"positions": {"A": {}}}, "pullback~r00": {"positions": {"C": {}}}}
    fixed, unverified = E._cross_check_prices(bars, states, {"pullback": [{"code": "B"}]}, "d")
    assert list(fixed) == ["B"] and fixed["B"]["open"] == 110 and unverified == 0   # 네이버 값으로 정정, 쌍둥이 보유(C)는 대조 안 함


def test_recommendation_saves_parent_version():
    from db.database import get_conn, init_db
    from services.recommendation_service import save_recommendations
    from config.settings import PARENT_VERSION
    init_db()
    save_recommendations("2026-12-23", [{"code": "000270", "name": "기아", "entry_price": 1, "stop_price": 1,
                                         "target_price": 2, "rationale": "x"}])
    with get_conn() as conn:
        v = conn.execute(text("SELECT parent_version FROM stock_recommendations WHERE date='2026-12-23' AND code='000270'")).scalar()
        conn.execute(text("DELETE FROM stock_recommendations WHERE date='2026-12-23'"))
    assert v == PARENT_VERSION


def test_group_exposure_and_review(monkeypatch):
    from services.league import report as R
    monkeypatch.setattr(R, "_industries", lambda codes: {"A": "자동차", "B": "은행"})
    invs = [{"name": "갑", "nav": 10_000_000, "holdings": [{"code": "A", "name": "기아", "value": 4_000_000}],
             "mdd_pct": -22, "days": 10, "twin_beat_pct": 50, "fail_pct": 0, "fail_days": 0, "graduation": "표본 부족", "graduation_why": []},
            {"name": "을", "nav": 10_000_000, "holdings": [{"code": "A", "name": "기아", "value": 1_000_000},
                                                          {"code": "B", "name": "KB금융", "value": 1_000_000}],
             "mdd_pct": -3, "days": 10, "twin_beat_pct": 50, "fail_pct": 0, "fail_days": 0, "graduation": "표본 부족", "graduation_why": []}]
    g = R.group_exposure(invs)
    assert g["stocks"][0]["name"] == "기아" and abs(g["stocks"][0]["pct"] - 25) < 1e-9 and len(g["stocks"][0]["holders"]) == 2
    rv = R.review_items(invs, g, {"graduation": {"max_mdd_pct": -20, "max_judgment_fail_pct": 5}})
    texts = " ".join(r["text"] for r in rv)
    assert "퇴출 기준 도달" in texts and "쏠림" not in texts          # 그룹 합산 비중은 경고하지 않는다(자회사 판단 존중)
