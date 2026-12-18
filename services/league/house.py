"""
services/league/house.py — 리그 투자자 전원이 공유하는 '하우스 DNA' (2026-12-18 사용자 요청)

사용자 요구: 가상 투자자들은 스타일 기술만 적용된 기계가 아니라, 사용자가 만들어 온 투자 에이전트의
철학·역량·판단 논리·업무 스타일을 갖춘 채로 움직여야 한다.

그래서 기존 자문 시스템이 CEO 브리핑에 쓰는 재료를 **그대로 재사용**한다(새로 지어내지 않는다):
  ① 투자 철학 — CIO 헌장(agents/ceo_agent._CIO_CHARTER)의 철학·아이디어 3질문·운용·손익비·독립판단 원칙
  ② 고객 프로필 — profile_service (실보유는 제외: 리그는 모의 장부)
  ③ 월간 투자관 — thesis_service
  ④ 시장 국면 기저율 + 국면 플레이북 — market_regime, playbook
  ⑤ 업종 전망 — sector_outlook (독립 예측가, 채점 중)
  ⑥ 학습 교훈·예측 성적표 — learning_loop (복기에서 나온 행동 교훈)
  ⑦ 검증된 신호 — CLAUDE.md 기준 ✔ 자사주 취득 공시·비금융 저PER/저PBR (후보 표에 표시)

각 블록은 독립 try/except — 하나가 없어도 나머지로 판단한다(전부-아니면-전무 금지).
모든 수치는 코드·기존 서비스가 계산한 값이며, LLM은 이를 근거로 '고르고 이유를 말하기'만 한다.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_CACHE: dict[str, str] = {}


def charter_digest() -> str:
    """CIO 헌장에서 '판단 기준' 부분만 발췌(정체성·철학·3질문·운용·손익비·독립판단). 출력 형식 규칙은 제외."""
    try:
        from agents.ceo_agent import _CIO_CHARTER as C
    except Exception as e:
        logger.warning("[투자운영사·하우스] 헌장 로드 실패: %s", e)
        return ""
    start = C.find("[정체성")
    cut = C.find("[출력 원칙]")
    body = C[start:cut] if start >= 0 and cut > start else C
    # 고객 실보유에 연결하라는 조항은 모의 장부인 리그에는 맞지 않으므로 뺀다
    a, b = body.find("[고객 — 누구를 위한 조언인가]"), body.find("[투자 철학")
    if a >= 0 and b > a:
        body = body[:a] + body[b:]
    return body.strip().strip("━").strip()


def _safe(name: str, fn) -> str:
    try:
        return (fn() or "").strip()
    except Exception as e:
        logger.warning("[투자운영사·하우스] %s 실패(건너뜀): %s", name, e)
        return ""


def _kospi_chg(ind: dict) -> float | None:
    """국면 분류용 당일 등락 — KOSPI200 ETF(069500)의 1일 수익률로 근사."""
    return ((ind or {}).get("069500") or {}).get("ret_1d")


def context(day: str, ind: dict | None = None) -> str:
    """하루 1회 조립(프로세스 캐시). 투자운영사 자회사 전원이 같은 하우스 판단 재료를 받는다."""
    if day in _CACHE:
        return _CACHE[day]
    parts = []
    prof = _safe("고객 프로필", lambda: __import__("services.profile_service", fromlist=["x"])
                 .get_profile_context(include_holdings=False))
    if prof:
        parts.append(prof.replace("이 조언의 대상", "이 투자운영사가 '따라 할 투자자'를 찾아주려는 대상"))
    th = _safe("월간 투자관", lambda: __import__("services.thesis_service", fromlist=["x"]).get_thesis_ceo_summary())
    if th:
        parts.append("[하우스 월간 투자관 — 매크로·사이클 판단의 기준]\n" + th)
    rg = _safe("시장 국면", lambda: __import__("services.market_regime", fromlist=["x"]).build_context())
    if rg:
        parts.append(rg)
    pb = _safe("국면 플레이북", lambda: __import__("services.playbook", fromlist=["x"]).context_block(_kospi_chg(ind)))
    if pb:
        parts.append(pb)
    so = _safe("업종 전망", lambda: __import__("services.sector_outlook", fromlist=["x"]).context_block())
    if so:
        parts.append(so)
    ls = _safe("학습 교훈", lambda: __import__("services.learning_loop", fromlist=["x"]).format_for_prompt())
    if ls:
        parts.append("[하우스 학습 교훈 — 과거 판단 복기에서 나온 행동 규칙]\n" + ls)
    parts.append("[하우스 검증 신호] ✔ 한국 자사주 취득 공시, ✔ 비금융 업종 대비 저PER·저PBR 는 과거 검증을 통과했다. "
                 "상대강도·추세·낙폭·잠정실적 호조·배당·소각은 검증을 통과하지 못했다(참고만).")
    out = "\n\n".join(parts)
    _CACHE.clear()
    _CACHE[day] = out
    return out


def mandate(strat) -> str:
    """스타일 계약 — 하우스 철학과 스타일 규칙이 부딪힐 때의 우선순위."""
    rules = []
    if strat.stop_pct:
        rules.append(f"손절 -{strat.stop_pct:g}%")
    if strat.target_pct:
        rules.append(f"익절 +{strat.target_pct:g}%")
    if strat.trail_pct:
        rules.append(f"고점 대비 -{strat.trail_pct:g}% 트레일링")
    if strat.max_hold:
        rules.append(f"최대 {strat.max_hold}거래일 보유")
    return (f"[스타일 계약 — {strat.name}] 보유 기간: {strat.holding} · 선정 기준: {strat.selection} · 매매 방식: {strat.trading}\n"
            f"집행 규칙(시스템이 기계적으로 집행, 당신이 바꿀 수 없음): {', '.join(rules) or '월초 리밸런싱'}"
            f" · 최대 {strat.max_pos}종목 × {strat.weight_pct:g}%\n"
            "하우스 철학은 '무엇을 사고 무엇을 피할지'를 고르는 판단 기준으로 적용한다. 보유 기간·손절 같은 집행 규칙은 "
            "이 스타일의 계약이므로 철학의 장기 보유 원칙보다 우선한다. 단, 투자 근거가 훼손된 보유 종목은 규칙과 별개로 "
            "청산을 제안할 수 있다(하우스 원칙: 가격 하락이 아니라 근거 훼손이 청산 사유).")
