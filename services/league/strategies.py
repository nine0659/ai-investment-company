"""투자 스타일별 가상 투자자 정의 — 진입 후보 선정 규칙, 청산 규칙, 월 목표 (2026-12-17).

원칙
- 차트·수치 판정은 전부 코드(이 파일). LLM은 테마 해석(theme)과 종합 재량(ai) 두 투자자에서만,
  그것도 '코드가 만든 후보 목록 안에서 고르기'만 한다.
- 각 선정 함수는 판단일(D) 확정 봉까지만 본다. 주문은 다음 거래일 시가에 체결된다.
- 손절·익절·트레일링·최대 보유일은 진입 시 고정되어 장부가 기계적으로 집행한다(실행력 측정 대상).
- 월 목표(monthly_target_pct)는 비용 차감 후 기준의 '제안값'이며 실험 시작 시 설정에 고정된다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Strategy:
    id: str
    name: str
    holding: str            # 보유 기간 분류
    selection: str          # 종목 선정 기준 분류
    trading: str            # 매매 방식 분류
    mode: str               # slot(매일 빈자리 채움) | monthly(월초 리밸런싱) | target(목표 포트폴리오, AI)
    max_pos: int
    weight_pct: float       # 종목당 비중(% of NAV)
    stop_pct: float | None
    target_pct: float | None
    trail_pct: float | None
    max_hold: int | None    # 최대 보유 거래일
    monthly_target_pct: float
    select: Callable = field(repr=False, default=None)
    exit_rule: Callable | None = field(repr=False, default=None)
    uses_llm: bool = False
    max_new_per_day: int = 2   # 하루 신규 진입 상한(한 날에 몰빵 방지)

    def meta(self, reason: str, stop_pct: float | None = None) -> dict:
        return {"stop_pct": stop_pct if stop_pct is not None else self.stop_pct, "target_pct": self.target_pct,
                "trail_pct": self.trail_pct, "max_hold": self.max_hold, "reason": reason}


def _usable(ctx) -> list[tuple[str, dict, dict]]:
    """(code, 지표, 펀더멘털) — D 봉이 확정된 유동성 종목만."""
    return [(c, i, ctx["fund"][c]) for c, i in ctx["ind"].items()
            if c in ctx["fund"] and i.get("date") == ctx["day"]]


def _has(i, *keys):
    return all(i.get(k) is not None for k in keys)


# ── 선정 규칙 ───────────────────────────────────────────────────

def sel_pullback(ctx):
    out = []
    for c, i, f in _usable(ctx):
        if not _has(i, "ma20", "ma60", "ma20_prev5", "rsi14", "high20", "ret_3m"):
            continue
        dd = (i["high20"] / i["close"] - 1) * 100
        if (i["close"] > i["ma60"] and i["ma20"] > i["ma60"] and i["ma20"] > i["ma20_prev5"]
                and dd >= 5 and i["ma20"] * 0.98 <= i["close"] <= i["ma20"] * 1.03 and 38 <= i["rsi14"] <= 55):
            out.append((i["ret_3m"], c, f"상승추세(20일선>60일선) 중 20일 고점 대비 -{dd:.1f}% 조정, "
                                        f"20일선 부근 지지, RSI {i['rsi14']:.0f}"))
    return [(c, r) for _, c, r in sorted(out, reverse=True)]


def sel_breakout(ctx):
    out = []
    for c, i, f in _usable(ctx):
        if not _has(i, "hh20_prev", "vol_ratio", "ma60", "ret_3m"):
            continue
        if i["close"] > i["hh20_prev"] and i["vol_ratio"] >= 1.5 and i["close"] > i["ma60"] and i["ret_3m"] > 0:
            out.append((i["ret_3m"], c, f"20일 고점 {i['hh20_prev']:,.0f} 돌파, 거래량 평소의 {i['vol_ratio']:.1f}배, "
                                        f"3개월 {i['ret_3m']:+.1f}%"))
    return [(c, r) for _, c, r in sorted(out, reverse=True)]


def exit_breakout(pos, i):
    return "추세 이탈(종가 20일선 아래)" if i and _has(i, "ma20") and i["close"] < i["ma20"] else None


def sel_reversion(ctx):
    out = []
    for c, i, f in _usable(ctx):
        if not _has(i, "rsi14", "ma20", "ma120", "ret_5d"):
            continue
        if i["rsi14"] < 30 and i["close"] < i["ma20"] * 0.92 and i["close"] > i["ma120"] * 0.75 and i["ret_5d"] < -5:
            gap = (i["close"] / i["ma20"] - 1) * 100
            out.append((i["rsi14"], c, f"과매도 RSI {i['rsi14']:.0f}, 20일선 대비 {gap:.1f}%, 5일 {i['ret_5d']:+.1f}%"))
    return [(c, r) for _, c, r in sorted(out)]


def exit_reversion(pos, i):
    return "평균 복귀(종가 20일선 도달)" if i and _has(i, "ma20") and i["close"] >= i["ma20"] else None


def sel_value(ctx):
    rows = [(c, i, f) for c, i, f in _usable(ctx)
            if f.get("is_fin") is False and f.get("per") and 0 < f["per"] <= 15 and f.get("pbr") and 0 < f["pbr"] <= 1.5]
    by_per = {c: k for k, (c, _, _) in enumerate(sorted(rows, key=lambda x: x[2]["per"]))}
    by_pbr = {c: k for k, (c, _, _) in enumerate(sorted(rows, key=lambda x: x[2]["pbr"]))}
    ranked = sorted(rows, key=lambda x: by_per[x[0]] + by_pbr[x[0]])
    return [(c, f"PER {f['per']:.1f}배·PBR {f['pbr']:.2f}배 (비금융 저평가 상위)") for c, _, f in ranked]


def sel_growth(ctx):
    out = []
    for c, i, f in _usable(ctx):
        eps, ceps = f.get("eps"), f.get("cns_eps")
        if not (eps and eps > 0 and ceps) or not _has(i, "ma60", "ret_3m"):
            continue
        g = (ceps / eps - 1) * 100
        if g >= 20 and i["close"] > i["ma60"] and i["ret_3m"] > 0:
            out.append((g, c, f"추정 EPS가 현재 대비 {g:+.0f}% 성장, 주가 60일선 위·3개월 {i['ret_3m']:+.1f}%"))
    return [(c, r) for _, c, r in sorted(out, reverse=True)]


def exit_growth(pos, i):
    return "장기 추세 이탈(종가 120일선 아래)" if i and _has(i, "ma120") and i["close"] < i["ma120"] else None


def sel_dividend(ctx):
    out = []
    for c, i, f in _usable(ctx):
        if (i.get("div_yield") or 0) >= 3.5 and _has(i, "ma120") and i["close"] > i["ma120"] * 0.9:
            out.append((i["div_yield"], c, f"최근 1년 배당수익률 {i['div_yield']:.1f}%, 주가 120일선 부근 이상"))
    return [(c, r) for _, c, r in sorted(out, reverse=True)]


def sel_theme(ctx):
    from agents.league_agents import pick_theme
    return pick_theme(ctx)


STRATEGIES: list[Strategy] = [
    Strategy("pullback", "눌림목 스윙", "스윙(며칠~3주)", "기술적 분석", "눌림목", "slot",
             5, 19, 5, 10, None, 15, 2.0, sel_pullback),
    Strategy("momentum", "모멘텀·돌파 추세추종", "스윙(1~8주)", "기술적 분석·모멘텀", "돌파·추세추종", "slot",
             5, 19, 7, None, 10, 40, 2.0, sel_breakout, exit_breakout),
    Strategy("reversion", "역추세 반등", "스윙(며칠~2주)", "기술적 분석", "역추세(평균회귀)", "slot",
             5, 19, 8, None, None, 10, 1.5, sel_reversion, exit_reversion),
    Strategy("value", "퀀트 가치", "포지션(월 1회 교체)", "퀀트·가치투자", "규칙 기반 리밸런싱", "monthly",
             10, 9.5, None, None, None, None, 1.0, sel_value),
    Strategy("growth", "성장주 중기", "포지션(수개월)", "성장주", "추세 확인 후 보유", "monthly",
             8, 12, 15, None, None, None, 1.5, sel_growth, exit_growth),
    Strategy("dividend", "배당", "포지션(수개월)", "배당투자", "고배당 보유", "monthly",
             10, 9.5, 20, None, None, None, 0.8, sel_dividend),
    Strategy("theme", "테마·이슈 스윙(AI 해석)", "스윙(며칠~3주)", "테마·이슈", "공시·수급 모멘텀", "slot",
             5, 19, 7, 15, None, 15, 2.0, sel_theme, None, uses_llm=True),
    Strategy("ai", "AI 종합 재량", "자유(매일 판단)", "종합(가치·성장·기술적)", "재량", "target",
             10, 20, 10, None, None, None, 1.5, None, None, uses_llm=True),
]

BY_ID = {s.id: s for s in STRATEGIES}
