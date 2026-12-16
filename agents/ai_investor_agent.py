"""
agents/ai_investor_agent.py — AI 투자자: 매일 장 시작 전 목표 포트폴리오를 결정 (2026-12-16)

역할 분담(절대원칙 2): LLM은 '어떤 종목을 몇 % 담을지'와 그 이유만 정한다.
수량·체결·수익률·비용 계산은 전부 코드(services/paper_ledger.py)가 한다.

환각 차단: 후보 풀(코드가 만든 목록)에 없는 종목코드는 폐기, 비중은 코드가 상한으로 자르고,
JSON 파싱 실패 시 '판단 없음(parse_fail)'으로 기록하고 기존 포트폴리오를 그대로 둔다(추정 매매 금지).
"""
from __future__ import annotations

import json
import logging

from services.llm_json import extract_json

logger = logging.getLogger(__name__)

MAX_NAMES = 10          # 최대 보유 종목 수
MAX_WEIGHT = 20.0       # 종목당 최대 비중(%)

SYSTEM_PROMPT = f"""당신은 1,000만원 모의투자 계좌를 6개월간 운용하는 독립적인 한국 주식 투자자입니다.
목표는 KOSPI 지수와 기준금리를 이기는 위험조정 수익률입니다. 성과는 매일 무작위로 종목을 고른
대조군과 비교되므로, 근거 있는 선택만 하십시오.

규칙:
- 아래 '후보 풀'에 있는 종목코드만 사용합니다. 목록에 없는 종목은 무효 처리됩니다.
- 최대 {MAX_NAMES}종목, 종목당 비중 {MAX_WEIGHT:.0f}% 이하, 비중 합계 100% 이하(나머지는 현금).
- 매수만 가능(공매도·레버리지 불가). 매도 시 증권거래세 0.20%와 수수료가 들므로 잦은 교체는 손해입니다.
- 주어진 데이터에 없는 수치를 만들지 마십시오. 수익률·비용 계산은 시스템이 합니다.
- 바꿀 이유가 없으면 현재 포트폴리오를 그대로 유지해도 됩니다.

반드시 아래 JSON 하나만 출력하십시오:
{{"market_view": "오늘 시장 판단 1~2문장",
  "targets": [{{"code": "005930", "weight": 15, "reason": "편입·유지 이유 1문장"}}],
  "summary": "오늘 결정 요지 1~2문장"}}
"""


def _fmt(v, nd=1):
    return "N/A" if v is None else (f"{v:,.{nd}f}" if isinstance(v, float) else str(v))


def build_user_prompt(date: str, pool: list[dict], state: dict, nav: float, perf_line: str,
                      recent_summaries: list[str]) -> str:
    lines = [f"판단일: {date} (장 시작 전, 아래 데이터는 직전 거래일 종가 기준)", ""]
    lines.append(f"[내 계좌] 평가액 {nav:,.0f}원 · 현금 {state['cash']:,.0f}원 ({state['cash'] / nav * 100:.1f}%)")
    lines.append(f"[지금까지 성과] {perf_line}")
    if state["positions"]:
        lines.append("[보유 종목] 코드 | 수량 | 평단 | 직전가 | 평가손익%")
        for code, p in state["positions"].items():
            last = p.get("last") or p["avg"]
            lines.append(f"{code} | {p['qty']} | {p['avg']:,.0f} | {last:,.0f} | {(last / p['avg'] - 1) * 100:+.1f}%")
    else:
        lines.append("[보유 종목] 없음")
    if recent_summaries:
        lines.append("[최근 내 판단 요지]")
        lines += [f"- {s}" for s in recent_summaries]
    lines += ["", "[후보 풀] 코드 | 종목명 | 시장 | 종가 | 등락% | 시총(억) | PER | PBR | 예상PER | 목표가 | 52주고가 | 1개월% | 3개월% | 신호수 | 신호"]
    for r in pool:
        lines.append(" | ".join([
            r["code"], r.get("name") or "", r.get("market") or "", _fmt(r.get("close"), 0), _fmt(r.get("chg_pct")),
            _fmt(r.get("mcap_eok"), 0), _fmt(r.get("per")), _fmt(r.get("pbr"), 2), _fmt(r.get("cns_per")),
            _fmt(r.get("target"), 0), _fmt(r.get("high52"), 0), _fmt(r.get("ret_1m")), _fmt(r.get("ret_3m")),
            _fmt(r.get("score")), r.get("signals") or "",
        ]))
    return "\n".join(lines)


def parse_decision(raw: str, allowed_codes: set[str]) -> dict | None:
    """LLM 응답 → {"targets": {code: weight}, "reasons": {code: str}, "market_view", "summary", "dropped"}.

    JSON이 없으면 None(=판단 없음). 풀 밖 코드·비정상 비중은 폐기하고 dropped에 남긴다.
    """
    obj = extract_json(raw or "", dict)
    if not obj or not isinstance(obj.get("targets"), list):
        return None
    targets, reasons, dropped = {}, {}, []
    for t in obj["targets"]:
        if not isinstance(t, dict):
            continue
        code = str(t.get("code", "")).strip().zfill(6) if str(t.get("code", "")).strip().isdigit() else str(t.get("code", "")).strip()
        try:
            w = float(str(t.get("weight", "")).replace("%", ""))
        except ValueError:
            dropped.append(f"{code}: 비중 해석 불가")
            continue
        if code not in allowed_codes:
            dropped.append(f"{code}: 후보 풀 밖")
            continue
        if not (0 < w <= 100):
            dropped.append(f"{code}: 비중 {w} 무효")
            continue
        targets[code] = targets.get(code, 0) + min(w, MAX_WEIGHT)
        targets[code] = min(targets[code], MAX_WEIGHT)
        reasons[code] = str(t.get("reason", ""))[:200]
    if len(targets) > MAX_NAMES:                                   # 비중 큰 순으로 상한까지만
        keep = sorted(targets, key=lambda c: -targets[c])[:MAX_NAMES]
        dropped += [f"{c}: 종목 수 상한 초과" for c in targets if c not in keep]
        targets = {c: targets[c] for c in keep}
    total = sum(targets.values())
    if total > 100:                                                # 합계 초과는 비례 축소
        targets = {c: w * 100 / total for c, w in targets.items()}
    return {"targets": targets, "reasons": reasons, "dropped": dropped,
            "market_view": str(obj.get("market_view", ""))[:300],
            "summary": str(obj.get("summary", ""))[:300]}


def decide(date: str, pool: list[dict], state: dict, nav: float, perf_line: str,
           recent_summaries: list[str], llm=None) -> tuple[dict | None, str, str]:
    """(파싱 결과 또는 None, LLM 원문, 모델명)."""
    if llm is None:
        from clients.openai_client import chat as llm
    allowed = {r["code"] for r in pool} | set(state["positions"])
    prompt = build_user_prompt(date, pool, state, nav, perf_line, recent_summaries)
    try:
        raw = llm(SYSTEM_PROMPT, prompt, max_tokens=1500)
    except Exception as e:
        logger.warning("[AI투자자] LLM 호출 실패: %s", e)
        return None, f"LLM 호출 실패: {e}", ""
    model = ""
    try:
        from config.settings import OPENAI_MODEL
        model = OPENAI_MODEL
    except Exception:
        pass
    return parse_decision(raw, allowed), raw, model


def summary_line(parsed: dict) -> str:
    return json.dumps({"view": parsed.get("market_view"), "summary": parsed.get("summary")}, ensure_ascii=False)
