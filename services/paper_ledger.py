"""
services/paper_ledger.py — AI 투자자 실험의 자체 가상 장부 (2026-12-16, LLM 없음)

성과의 '공식 기록'은 여기서 코드로 계산한다(절대원칙 2: 수치 계산은 코드가).
- 체결: 판단일 당일 **시가** 기준 + 슬리피지 (매수는 비싸게, 매도는 싸게)
- 비용: 위탁수수료(양방향) + 증권거래세(매도, 2026년 코스피·코스닥 합계 0.20%)
- 주문은 매도 먼저, 그 다음 매수. 현금이 모자라면 매수 수량을 줄인다(레버리지 없음).
- 종가 조회 실패 종목은 직전가로 평가하고 stale 개수를 남긴다(0원 평가로 NAV 붕괴 방지).

state 형식: {"cash": float, "positions": {code: {"qty": int, "avg": float, "last": float}}}
"""
from __future__ import annotations

import json
import logging
import math

from sqlalchemy import text

logger = logging.getLogger(__name__)

COMMISSION_RATE = 0.00015   # 위탁수수료 0.015% (매수·매도 각각) — 증권사별 상이, 보수적 대표값
SELL_TAX_RATE = 0.0020      # 증권거래세 2026년~ 코스피 0.05%+농특세 0.15%, 코스닥 0.20% → 둘 다 0.20%
SLIPPAGE_RATE = 0.0005      # 시가 대비 체결 불리 0.05%


def new_state(capital: float) -> dict:
    return {"cash": float(capital), "positions": {}}


def copy_state(state: dict) -> dict:
    return {"cash": float(state["cash"]),
            "positions": {c: dict(p) for c, p in state.get("positions", {}).items()}}


def nav_of(state: dict, prices: dict[str, float] | None = None) -> tuple[float, int]:
    """(평가액, 직전가로 대체한 종목 수). prices에 없는 종목은 position['last']로 평가."""
    prices = prices or {}
    total, stale = float(state["cash"]), 0
    for code, p in state["positions"].items():
        px = prices.get(code)
        if not px or px <= 0:
            px = p.get("last") or p.get("avg") or 0.0
            stale += 1
        total += p["qty"] * px
    return total, stale


def mark(state: dict, prices: dict[str, float]) -> None:
    """종가로 last 갱신(제자리)."""
    for code, p in state["positions"].items():
        px = prices.get(code)
        if px and px > 0:
            p["last"] = float(px)


def plan_orders(state: dict, targets: dict[str, float], ref_prices: dict[str, float],
                min_trade_pct: float = 1.0) -> list[dict]:
    """목표 비중(%) → 주문 목록. ref_prices는 판단 시점에 알 수 있는 가격(전일 종가).

    - targets에 없는 보유 종목은 전량 매도.
    - 목표와 현재 차이가 평가액의 min_trade_pct% 미만이면 거래하지 않는다(잔매매 비용 방지).
    - 가격이 없는 종목은 주문하지 않는다(추정 가격으로 주문 금지).
    """
    nav, _ = nav_of(state, ref_prices)
    if nav <= 0:
        return []
    sells, buys = [], []
    codes = set(state["positions"]) | set(targets)
    for code in sorted(codes):
        px = ref_prices.get(code) or (state["positions"].get(code, {}).get("last"))
        if not px or px <= 0:
            continue
        cur_qty = state["positions"].get(code, {}).get("qty", 0)
        if code not in targets:
            if cur_qty > 0:
                sells.append({"code": code, "side": "sell", "qty": cur_qty})
            continue
        tgt_qty = math.floor(nav * targets[code] / 100.0 / px)
        diff = tgt_qty - cur_qty
        if diff == 0 or abs(diff) * px < nav * min_trade_pct / 100.0:
            continue
        (buys if diff > 0 else sells).append({"code": code, "side": "buy" if diff > 0 else "sell", "qty": abs(diff)})
    return sells + buys


def apply_fills(state: dict, orders: list[dict], open_prices: dict[str, float]) -> list[dict]:
    """주문을 시가로 체결(제자리 수정). 체결 내역 리스트 반환. 시가 없는 주문은 미체결."""
    fills: list[dict] = []
    ordered = [o for o in orders if o["side"] == "sell"] + [o for o in orders if o["side"] == "buy"]
    for o in ordered:
        code, qty = o["code"], int(o["qty"])
        px_open = open_prices.get(code)
        if not px_open or px_open <= 0 or qty <= 0:
            continue
        pos = state["positions"].get(code)
        if o["side"] == "sell":
            if not pos:
                continue
            qty = min(qty, pos["qty"])
            px = px_open * (1 - SLIPPAGE_RATE)
            gross = qty * px
            fee, tax = gross * COMMISSION_RATE, gross * SELL_TAX_RATE
            pnl = gross - fee - tax - qty * pos["avg"]
            state["cash"] += gross - fee - tax
            pos["qty"] -= qty
            if pos["qty"] <= 0:
                del state["positions"][code]
            fills.append({"code": code, "side": "sell", "qty": qty, "price": px, "fee": fee, "tax": tax, "pnl": pnl})
        else:
            px = px_open * (1 + SLIPPAGE_RATE)
            unit = px * (1 + COMMISSION_RATE)
            qty = min(qty, math.floor(state["cash"] / unit))
            if qty <= 0:
                continue
            gross = qty * px
            fee = gross * COMMISSION_RATE
            state["cash"] -= gross + fee
            if pos:
                total_cost = pos["avg"] * pos["qty"] + gross + fee
                pos["qty"] += qty
                pos["avg"] = total_cost / pos["qty"]
            else:
                state["positions"][code] = {"qty": qty, "avg": (gross + fee) / qty, "last": px_open}
            fills.append({"code": code, "side": "buy", "qty": qty, "price": px, "fee": fee, "tax": 0.0, "pnl": None})
    return fills


# ── 저장·불러오기 ───────────────────────────────────────────────

def load_state(portfolio: str, before_date: str | None = None) -> dict | None:
    """가장 최근 NAV 행의 상태(before_date 미포함). 없으면 None."""
    from db.database import get_conn
    q = "SELECT cash, positions_json FROM ai_inv_nav WHERE portfolio=:p"
    params = {"p": portfolio}
    if before_date:
        q += " AND date < :d"
        params["d"] = before_date
    q += " ORDER BY date DESC LIMIT 1"
    with get_conn() as conn:
        row = conn.execute(text(q), params).fetchone()
    if not row:
        return None
    return {"cash": float(row[0]), "positions": json.loads(row[1] or "{}")}


def save_nav(date: str, portfolio: str, state: dict, nav: float, stale: int) -> None:
    from db.database import get_conn
    with get_conn() as conn:
        conn.execute(text("DELETE FROM ai_inv_nav WHERE date=:d AND portfolio=:p"), {"d": date, "p": portfolio})
        conn.execute(text("INSERT INTO ai_inv_nav (date, portfolio, nav, cash, positions_json, stale_prices) "
                          "VALUES (:d, :p, :n, :c, :j, :s)"),
                     {"d": date, "p": portfolio, "n": nav, "c": state["cash"],
                      "j": json.dumps(state["positions"], ensure_ascii=False), "s": stale})


def save_trades(date: str, portfolio: str, fills: list[dict]) -> None:
    if not fills:
        return
    from db.database import get_conn
    with get_conn() as conn:
        for f in fills:
            conn.execute(text("INSERT INTO ai_inv_trades (date, portfolio, code, side, qty, price, fee, tax, pnl) "
                              "VALUES (:d, :p, :c, :s, :q, :px, :f, :t, :pnl)"),
                         {"d": date, "p": portfolio, "c": f["code"], "s": f["side"], "q": f["qty"],
                          "px": f["price"], "f": f["fee"], "t": f["tax"], "pnl": f["pnl"]})
