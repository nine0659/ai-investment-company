"""일봉 시계열 → 기술 지표 (LLM 없음, 순수 함수).

입력은 오래된 → 최신 순 리스트. 마지막 원소가 '판단일(D)'의 확정 봉이다.
값이 계산 불가하면 None (0으로 채우지 않는다 — 0은 '실제로 0'과 구분 불가).
"""
from __future__ import annotations


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def sma(c: list[float], n: int, offset: int = 0) -> float | None:
    """offset봉 전 시점 기준 n일 단순이동평균."""
    end = len(c) - offset
    if end < n or n <= 0:
        return None
    return _mean(c[end - n:end])


def rsi(c: list[float], n: int = 14) -> float | None:
    """Wilder RSI."""
    if len(c) < n + 1:
        return None
    gains = [max(c[i] - c[i - 1], 0) for i in range(1, len(c))]
    losses = [max(c[i - 1] - c[i], 0) for i in range(1, len(c))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100 - 100 / (1 + ag / al)


def atr(h: list[float], l: list[float], c: list[float], n: int = 14) -> float | None:
    if len(c) < n + 1:
        return None
    trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(len(c) - n, len(c))]
    return sum(trs) / n


def compute(bars: dict, div_ttm: float = 0.0) -> dict | None:
    """bars: {"date":[...], "open":[...], "high":[...], "low":[...], "close":[...], "volume":[...]}.
    60봉 미만이면 None(추세 판단 불가)."""
    c, h, l, o, v = bars["close"], bars["high"], bars["low"], bars["open"], bars["volume"]
    n = len(c)
    if n < 60 or not c[-1] or c[-1] <= 0:
        return None
    last = c[-1]

    def ret(k):
        return (last / c[-1 - k] - 1) * 100 if n > k and c[-1 - k] else None

    hh20_prev = max(h[-21:-1]) if n >= 21 else None
    vol_avg20_prev = _mean(v[-21:-1]) if n >= 21 else None
    return {
        "date": bars["date"][-1], "open": o[-1], "high": h[-1], "low": l[-1], "close": last, "volume": v[-1],
        "ma5": sma(c, 5), "ma20": sma(c, 20), "ma60": sma(c, 60), "ma120": sma(c, 120),
        "ma20_prev5": sma(c, 20, offset=5),
        "rsi14": rsi(c, 14), "atr14": atr(h, l, c, 14),
        "hh20_prev": hh20_prev, "high20": max(h[-20:]),
        "vol_avg20_prev": vol_avg20_prev,
        "vol_ratio": (v[-1] / vol_avg20_prev) if vol_avg20_prev else None,
        "ret_1d": ret(1), "ret_5d": ret(5), "ret_1m": ret(21), "ret_3m": ret(63),
        "hi52": max(h[-250:]), "div_yield": (div_ttm / last * 100) if div_ttm else 0.0,
    }
