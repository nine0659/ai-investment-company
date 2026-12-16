"""AI 투자자 모의투자 실험 (2026-12-16) — 장부 계산·환각 차단·대조군·전 과정 회귀 테스트."""
import json

import pytest
from sqlalchemy import text

from agents import ai_investor_agent as A
from services import paper_ledger as L


# ── 장부 계산 ───────────────────────────────────────────────────

def test_buy_then_sell_costs_are_charged():
    st = L.new_state(1_000_000)
    fills = L.apply_fills(st, [{"code": "000001", "side": "buy", "qty": 10}], {"000001": 10_000})
    px = 10_000 * (1 + L.SLIPPAGE_RATE)
    assert fills[0]["price"] == pytest.approx(px)
    assert st["cash"] == pytest.approx(1_000_000 - 10 * px * (1 + L.COMMISSION_RATE))
    fills = L.apply_fills(st, [{"code": "000001", "side": "sell", "qty": 10}], {"000001": 10_000})
    sell_px = 10_000 * (1 - L.SLIPPAGE_RATE)
    assert fills[0]["tax"] == pytest.approx(10 * sell_px * L.SELL_TAX_RATE)
    assert fills[0]["pnl"] < 0                         # 같은 가격 왕복은 비용만큼 손실
    assert "000001" not in st["positions"]


def test_buy_is_capped_by_cash_no_leverage():
    st = L.new_state(50_000)
    fills = L.apply_fills(st, [{"code": "000001", "side": "buy", "qty": 100}], {"000001": 10_000})
    assert fills[0]["qty"] == 4
    assert st["cash"] >= 0


def test_sells_execute_before_buys():
    st = {"cash": 0.0, "positions": {"000001": {"qty": 10, "avg": 10_000, "last": 10_000}}}
    orders = [{"code": "000002", "side": "buy", "qty": 5}, {"code": "000001", "side": "sell", "qty": 10}]
    fills = L.apply_fills(st, orders, {"000001": 10_000, "000002": 10_000})
    assert [f["side"] for f in fills] == ["sell", "buy"]


def test_missing_open_price_means_no_fill():
    st = L.new_state(1_000_000)
    assert L.apply_fills(st, [{"code": "000001", "side": "buy", "qty": 1}], {}) == []


def test_plan_orders_sells_non_targets_and_skips_tiny_trades():
    st = {"cash": 500_000.0, "positions": {"000001": {"qty": 50, "avg": 10_000, "last": 10_000},
                                            "000002": {"qty": 10, "avg": 10_000, "last": 10_000}}}
    orders = L.plan_orders(st, {"000001": 46.0}, {"000001": 10_000, "000002": 10_000})
    assert {"code": "000002", "side": "sell", "qty": 10} in orders
    assert not any(o["code"] == "000001" for o in orders)   # 목표와 차이 1% 미만 → 거래 안 함


def test_stale_price_uses_last_not_zero():
    st = {"cash": 0.0, "positions": {"000001": {"qty": 10, "avg": 9_000, "last": 10_000}}}
    nav, stale = L.nav_of(st, {})
    assert nav == 100_000 and stale == 1


# ── LLM 출력 환각 차단 ──────────────────────────────────────────

def test_parse_drops_codes_outside_pool_and_caps_weight():
    raw = '설명 {"market_view":"v","targets":[{"code":"005930","weight":45},{"code":"999999","weight":10},' \
          '{"code":"000660","weight":"15%"}],"summary":"s"} 끝'
    p = A.parse_decision(raw, {"005930", "000660"})
    assert p["targets"] == {"005930": A.MAX_WEIGHT, "000660": 15.0}
    assert any("999999" in d for d in p["dropped"])


def test_parse_failure_returns_none():
    assert A.parse_decision("오늘은 관망합니다", {"005930"}) is None


def test_parse_limits_number_of_names_and_total():
    codes = [f"{i:06d}" for i in range(1, 13)]
    raw = json.dumps({"targets": [{"code": c, "weight": 10 + i} for i, c in enumerate(codes)]})
    p = A.parse_decision(raw, set(codes))
    assert len(p["targets"]) == A.MAX_NAMES
    assert sum(p["targets"].values()) <= 100.0001


# ── 모의투자 클라이언트 격리 ─────────────────────────────────────

def test_paper_client_refuses_real_server():
    from clients.kis_paper_client import PaperKISClient
    with pytest.raises(ValueError):
        PaperKISClient(base_url="https://openapi.koreainvestment.com:9443")


def test_paper_orders_off_by_default_and_ignore_real_keys(monkeypatch):
    from clients import kis_paper_client as P
    monkeypatch.setenv("KIS_APP_KEY", "REAL")
    monkeypatch.delenv("KIS_PAPER_APP_KEY", raising=False)
    monkeypatch.setenv("AI_INVESTOR_PAPER_ORDERS", "true")
    assert P.paper_orders_enabled() is False                # 모의 키 없으면 실계좌 키로 대체하지 않음
    assert P.PaperKISClient().app_key == ""
    assert P.PaperKISClient().place_market_order("005930", "buy", 1)["success"] is False


# ── 무작위 대조군 ───────────────────────────────────────────────

def test_random_control_is_reproducible_and_matches_ai_shape():
    from services.ai_investor import random_targets
    pool = [f"{i:06d}" for i in range(1, 41)]
    ai_new = {"000001": 20, "000002": 20, "000003": 20}
    a = random_targets("2026-12-14", "rand_00", [], pool, set(), ai_new)
    b = random_targets("2026-12-14", "rand_00", [], pool, set(), ai_new)
    assert a == b and len(a) == 3 and sum(a.values()) == pytest.approx(60)
    assert random_targets("2026-12-14", "rand_01", [], pool, set(), ai_new) != a
    # AI 구성이 그대로면 대조군도 거래하지 않는다
    assert random_targets("2026-12-15", "rand_00", list(a), pool, set(ai_new), ai_new) is None


# ── 지표 ────────────────────────────────────────────────────────

def test_stats_return_and_drawdown():
    from services.ai_investor import stats
    s = stats([110, 99, 121], 100)
    assert s["return_pct"] == pytest.approx(21)
    assert s["mdd_pct"] == pytest.approx(-10)


def test_rate_return_accrues_by_calendar_days():
    from services.ai_investor import rate_return_pct
    r = rate_return_pct("2026-01-01", "2027-01-01", [], 3.65)
    assert r == pytest.approx(3.65, rel=1e-6)


# ── 전 과정 (판단 → 정산 → 리포트) ──────────────────────────────

D1, D2 = "2026-12-14", "2026-12-15"   # 월·화 (거래일)
CODES = [f"{i:06d}" for i in range(100, 130)]


@pytest.fixture
def exp_db(monkeypatch):
    from db.database import get_conn, init_db
    from services import ai_investor as S
    init_db()
    tables = ["ai_inv_decisions", "ai_inv_trades", "ai_inv_nav", "ai_inv_benchmarks", "ai_inv_broker_check"]
    with get_conn() as conn:
        for t in tables:
            conn.execute(text(f"DELETE FROM {t}"))
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": S.CONFIG_KEY})
        conn.execute(text("DELETE FROM universe_screen_daily WHERE date='2026-12-11'"))
        for i, c in enumerate(CODES):
            conn.execute(text("INSERT INTO universe_screen_daily (date, code, name, market, close, mcap_eok, per, pbr, score) "
                              "VALUES ('2026-12-11', :c, :n, 'KOSPI', 10000, :m, 10, 1, :s)"),
                         {"c": c, "n": f"종목{i}", "m": 5000 + i * 100, "s": i % 5})
    monkeypatch.setattr(S, "fetch_kospi_close", lambda day=None: 2500.0 if day is None else 2550.0)
    monkeypatch.setattr(S, "fetch_base_rate", lambda: 2.5)
    monkeypatch.delenv("KIS_PAPER_APP_KEY", raising=False)
    yield S
    with get_conn() as conn:
        for t in tables:
            conn.execute(text(f"DELETE FROM {t}"))
        conn.execute(text("DELETE FROM system_settings WHERE key=:k"), {"k": S.CONFIG_KEY})
        conn.execute(text("DELETE FROM universe_screen_daily WHERE date='2026-12-11'"))


def _llm(targets):
    return lambda system, user, max_tokens=0: json.dumps(
        {"market_view": "중립", "targets": [{"code": c, "weight": w, "reason": "r"} for c, w in targets.items()],
         "summary": "테스트"})


def _prices(mult=1.0):
    return lambda codes, day: {c: {"open": 10_000.0, "close": 10_000.0 * mult} for c in codes}


def test_full_cycle_decide_settle_report(exp_db):
    S = exp_db
    res = S.run_decide(D1, llm=_llm({CODES[0]: 20, CODES[1]: 20, "999999": 20}), send_paper_orders=False)
    assert res["status"] == "success" and set(res["targets"]) == {CODES[0], CODES[1]}
    assert S.run_decide(D1, llm=_llm({}), send_paper_orders=False)["status"] == "skipped"   # 사전 기록 보존

    assert S.run_settle(D1, price_fetcher=_prices(1.10))["status"] == "success"
    from db.database import get_conn
    with get_conn() as conn:
        pfs = {r[0] for r in conn.execute(text("SELECT portfolio FROM ai_inv_nav WHERE date=:d"), {"d": D1})}
        n_trades = conn.execute(text("SELECT count(*) FROM ai_inv_trades WHERE date=:d"), {"d": D1}).scalar()
    assert {"ai", "etf", "rand_00", "rand_19"} <= pfs
    S.run_settle(D1, price_fetcher=_prices(1.10))                                            # 재실행해도
    with get_conn() as conn:
        assert conn.execute(text("SELECT count(*) FROM ai_inv_trades WHERE date=:d"), {"d": D1}).scalar() == n_trades

    s = S.summarize()
    assert s["ai"]["return_pct"] == pytest.approx(s["ai"]["return_pct"])
    assert 3.5 < s["ai"]["return_pct"] < 4.0          # 40% 투자 × 10% 상승 − 비용
    assert s["kospi_pct"] == pytest.approx(2.0)
    assert len(s["random"]) == 20
    rep = S.build_report()
    assert "AI 투자자" in rep and "무작위 대조군" in rep and "표본이 짧아" in rep


def test_parse_fail_day_records_no_trades(exp_db):
    S = exp_db
    res = S.run_decide(D1, llm=lambda s, u, max_tokens=0: "모르겠습니다", send_paper_orders=False)
    assert res["status"] == "fail"
    from db.database import get_conn
    with get_conn() as conn:
        st = conn.execute(text("SELECT status FROM ai_inv_decisions WHERE date=:d AND portfolio='ai'"), {"d": D1}).scalar()
    assert st == "parse_fail"


def test_holiday_is_skipped(exp_db):
    assert exp_db.run_decide("2026-12-25", llm=_llm({}))["status"] == "skipped"
