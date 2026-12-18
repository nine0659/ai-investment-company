"""
services/paper_ledger.py — 가상 투자자 리그의 자체 장부 (2026-12-16, LLM 없음)

성과의 공식 기록은 여기서 코드로 계산한다(절대원칙 2: 수치 계산은 코드가).
- 계획 주문: 판단일 다음 거래일 **시가** 체결 + 슬리피지 (매수는 비싸게, 매도는 싸게)
- 손절·익절·트레일링: 진입 시 정한 가격선을 그날 일봉(시가·고가·저가)으로 판정
    · 시가가 이미 손절선 아래 → 시가 체결(갭 손실, '손절(갭)')
    · 장중 저가가 손절선 도달 → 손절선 체결
    · 손절과 익절이 같은 날 모두 닿으면 손절로 본다(일봉으로는 순서를 모르므로 보수적으로)
    · 트레일링 손절선은 '전날까지의' 최고가로 계산(오늘 고가·저가 순서를 모르므로)
- 비용: 위탁수수료(양방향) + 증권거래세(매도, 2026년 코스피·코스닥 합계 0.20%)
- 매도 먼저, 그 다음 매수. 현금이 모자라면 매수 수량을 줄인다(레버리지 없음).
- 종가 조회 실패 종목은 직전가로 평가하고 stale 개수를 남긴다(0원 평가로 NAV 붕괴 방지).

state: {"cash": float, "positions": {code: {qty, avg, last, entry_date, stop, target, trail,
         peak, max_hold, days, reason}}}
"""
from __future__ import annotations

import json
import logging
import math

from sqlalchemy import text

logger = logging.getLogger(__name__)

COMMISSION_RATE = 0.00015   # 위탁수수료 0.015% (매수·매도 각각) — 증권사별 상이, 보수적 대표값
SELL_TAX_RATE = 0.0020      # 증권거래세 2026년~ 코스피 0.05%+농특세 0.15%, 코스닥 0.20% → 둘 다 0.20%
SLIPPAGE_RATE = 0.0005      # 시가·손절선 대비 체결 불리 0.05%


def new_state(capital: float) -> dict:
    return {"cash": float(capital), "positions": {}}


def nav_of(state: dict, prices: dict[str, float] | None = None) -> tuple[float, int]:
    """(평가액, 직전가로 대체한 종목 수)."""
    prices = prices or {}
    total, stale = float(state["cash"]), 0
    for code, p in state["positions"].items():
        px = prices.get(code)
        if not px or px <= 0:
            px = p.get("last") or p.get("avg") or 0.0
            stale += 1
        total += p["qty"] * px
    return total, stale


def mark(state: dict, closes: dict[str, float]) -> None:
    for code, p in state["positions"].items():
        px = closes.get(code)
        if px and px > 0:
            p["last"] = float(px)


def _sell(state: dict, code: str, qty: int, raw_px: float, reason: str, ref: float | None = None) -> dict | None:
    pos = state["positions"].get(code)
    if not pos or qty <= 0:
        return None
    qty = min(qty, pos["qty"])
    px = raw_px * (1 - SLIPPAGE_RATE)
    gross = qty * px
    fee, tax = gross * COMMISSION_RATE, gross * SELL_TAX_RATE
    pnl = gross - fee - tax - qty * pos["avg"]
    state["cash"] += gross - fee - tax
    pos["qty"] -= qty
    hold = pos.get("days", 0)
    if pos["qty"] <= 0:
        del state["positions"][code]
    return {"code": code, "side": "sell", "qty": qty, "price": px, "fee": fee, "tax": tax, "pnl": pnl,
            "reason": reason, "ref_price": ref, "hold_days": hold}


def _buy(state: dict, code: str, qty: int, raw_px: float, day: str, meta: dict | None) -> dict | None:
    px = raw_px * (1 + SLIPPAGE_RATE)
    qty = min(int(qty), math.floor(state["cash"] / (px * (1 + COMMISSION_RATE))))
    if qty <= 0:
        return None
    gross = qty * px
    fee = gross * COMMISSION_RATE
    state["cash"] -= gross + fee
    pos = state["positions"].get(code)
    meta = meta or {}
    if pos:
        total = pos["avg"] * pos["qty"] + gross + fee
        pos["qty"] += qty
        pos["avg"] = total / pos["qty"]
    else:
        stop_pct, target_pct = meta.get("stop_pct"), meta.get("target_pct")
        # 절대가격(stop_price/target_price)이 오면 그대로 — 모회사 추천의 손절가·목표가를 그대로 따를 때
        stop = meta.get("stop_price") or (raw_px * (1 - stop_pct / 100) if stop_pct else None)
        target = meta.get("target_price") or (raw_px * (1 + target_pct / 100) if target_pct else None)
        state["positions"][code] = {
            "qty": qty, "avg": (gross + fee) / qty, "last": raw_px, "entry_date": day, "days": 0,
            "stop": stop, "target": target,
            "trail": meta.get("trail_pct"), "peak": raw_px, "max_hold": meta.get("max_hold"),
            "reason": str(meta.get("reason", ""))[:120],
        }
    return {"code": code, "side": "buy", "qty": qty, "price": px, "fee": fee, "tax": 0.0, "pnl": None,
            "reason": str(meta.get("reason", "매수"))[:120], "ref_price": raw_px, "hold_days": None}


def apply_orders(state: dict, orders: list[dict], opens: dict[str, float], day: str) -> list[dict]:
    """계획 주문을 시가로 체결(매도 먼저). 시가 없는 종목은 미체결."""
    fills = []
    for o in [o for o in orders if o["side"] == "sell"] + [o for o in orders if o["side"] == "buy"]:
        px = opens.get(o["code"])
        if not px or px <= 0:
            continue
        if o["side"] == "sell":
            f = _sell(state, o["code"], int(o["qty"]), px, o.get("reason", "매도"), px)
        else:
            f = _buy(state, o["code"], int(o["qty"]), px, day, o.get("meta") or {"reason": o.get("reason", "매수")})
        if f:
            fills.append(f)
    return fills


def check_exits(state: dict, bars: dict[str, dict]) -> list[dict]:
    """보유 종목의 손절·익절·트레일링을 오늘 일봉으로 판정·체결. bars: {code: {open, high, low, close}}."""
    fills = []
    for code in list(state["positions"]):
        p, b = state["positions"][code], bars.get(code)
        if not b or not b.get("low"):
            continue
        stop = p.get("stop")
        if p.get("trail") and p.get("peak"):
            trail_stop = p["peak"] * (1 - p["trail"] / 100)
            stop = max(stop or 0, trail_stop)
        target = p.get("target")
        label = "트레일링 손절" if (p.get("trail") and stop and stop != p.get("stop")) else "손절"
        f = None
        if stop and b["open"] <= stop:
            f = _sell(state, code, p["qty"], b["open"], f"{label}(갭)", stop)
        elif stop and b["low"] <= stop:
            f = _sell(state, code, p["qty"], stop, label, stop)
        elif target and b["open"] >= target:
            f = _sell(state, code, p["qty"], b["open"], "익절(갭)", target)
        elif target and b["high"] >= target:
            f = _sell(state, code, p["qty"], target, "익절", target)
        if f:
            fills.append(f)
        else:
            p["peak"] = max(p.get("peak") or 0, b["high"])
    return fills


def plan_target_orders(state: dict, targets: dict[str, float], ref_prices: dict[str, float],
                       metas: dict[str, dict] | None = None, min_trade_pct: float = 1.0) -> list[dict]:
    """목표 비중(%) → 주문 목록(목표 포트폴리오형 투자자용). 차이 1% 미만은 거래하지 않는다."""
    nav, _ = nav_of(state, ref_prices)
    if nav <= 0:
        return []
    metas = metas or {}
    sells, buys = [], []
    for code in sorted(set(state["positions"]) | set(targets)):
        px = ref_prices.get(code) or state["positions"].get(code, {}).get("last")
        if not px or px <= 0:
            continue
        cur = state["positions"].get(code, {}).get("qty", 0)
        if code not in targets:
            if cur > 0:
                sells.append({"code": code, "side": "sell", "qty": cur, "reason": "편입 제외(리밸런싱)"})
            continue
        diff = math.floor(nav * targets[code] / 100.0 / px) - cur
        if diff == 0 or abs(diff) * px < nav * min_trade_pct / 100.0:
            continue
        if diff > 0:
            buys.append({"code": code, "side": "buy", "qty": diff,
                         "meta": metas.get(code, {"reason": "비중 확대" if cur else "신규 편입"})})
        else:
            sells.append({"code": code, "side": "sell", "qty": -diff, "reason": "비중 축소"})
    return sells + buys


# ── 저장·불러오기 ───────────────────────────────────────────────

def load_state(portfolio: str, before_date: str) -> dict | None:
    from db.database import get_conn
    with get_conn() as conn:
        row = conn.execute(text("SELECT cash, positions_json FROM ai_inv_nav WHERE portfolio=:p AND date < :d "
                                "ORDER BY date DESC LIMIT 1"), {"p": portfolio, "d": before_date}).fetchone()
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
            conn.execute(text(
                "INSERT INTO ai_inv_trades (date, portfolio, code, side, qty, price, fee, tax, pnl, reason, ref_price, hold_days) "
                "VALUES (:d, :p, :c, :s, :q, :px, :f, :t, :pnl, :r, :ref, :h)"),
                {"d": date, "p": portfolio, "c": f["code"], "s": f["side"], "q": f["qty"], "px": f["price"],
                 "f": f["fee"], "t": f["tax"], "pnl": f["pnl"], "r": f.get("reason"), "ref": f.get("ref_price"),
                 "h": f.get("hold_days")})
