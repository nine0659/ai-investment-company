"""
agents/league_agents.py — AI 투자운영사의 LLM 투자자 2명 (2026-12-17)

- 테마·이슈 투자자(theme): 코드가 만든 후보(최근 호재 공시·거래량 급증 종목) 중 테마 지속성이 있는 종목을 고른다.
- AI 종합 재량 투자자(ai): 코드가 계산한 지표 표를 보고 목표 포트폴리오(비중·손절폭)를 정한다.

역할 분담(절대원칙 2): LLM은 '고르기와 이유'만. 지표·수량·손익은 코드가 계산한다.
환각 차단: 후보 밖 코드 폐기, 비중·손절폭은 코드가 범위로 자르고, JSON 파싱 실패 시 '판단 없음'(매매 없음).
입력 데이터는 data_guard를 통과(이상치 제거), 프롬프트에 "없는 수치를 만들지 마라" 포함(절대원칙 3).
"""
from __future__ import annotations

import json
import logging

from services.llm_json import extract_json

logger = logging.getLogger(__name__)

AI_MAX_NAMES, AI_MAX_WEIGHT = 10, 20.0
AI_STOP_MIN, AI_STOP_MAX, AI_STOP_DEFAULT = 3.0, 20.0, 10.0


def _f(v, nd=1):
    if v is None:
        return "N/A"
    return f"{v:,.{nd}f}" if isinstance(v, (int, float)) else str(v)


def _guarded(code: str, f: dict, i: dict) -> dict:
    from services.data_guard import sanitize_stock_data
    g = {"code": code, "name": f.get("name"), "price": i.get("close"), "per": f.get("per"), "pbr": f.get("pbr"),
         "52w_high": i.get("hi52"), "market_cap_억": f.get("mcap_eok")}
    sanitize_stock_data(g)
    return g


def _signals(code: str, f: dict, events_by_code: dict | None, parent_tags: dict | None = None) -> str:
    """하우스 검증 신호(✔)·모회사 판단·최근 공시를 코드가 표시 — LLM이 신호를 지어내지 않게."""
    tags = list((parent_tags or {}).get(code, []))[:3]
    evs = (events_by_code or {}).get(code, [])
    if any("자사주" in (e.get("event_type") or "") and "취득" in (e.get("event_type") or "") + (e.get("summary") or "")
           for e in evs):
        tags.append("✔자사주취득")
    if f.get("is_fin") is False and f.get("per") and 0 < f["per"] <= 10 and f.get("pbr") and 0 < f["pbr"] <= 1:
        tags.append("✔저PER·저PBR")
    for e in evs[:2]:
        tags.append(f"공시 {e['date'][5:]} {e.get('event_type', '')}")
    return ", ".join(tags)


def _row(code: str, f: dict, i: dict, events_by_code: dict | None = None, parent_tags: dict | None = None) -> str:
    g = _guarded(code, f, i)
    ma20, ma60 = i.get("ma20"), i.get("ma60")
    pos20 = (i["close"] / ma20 - 1) * 100 if ma20 else None
    pos60 = (i["close"] / ma60 - 1) * 100 if ma60 else None
    eps, ceps = f.get("eps"), f.get("cns_eps")
    eg = (ceps / eps - 1) * 100 if eps and eps > 0 and ceps else None
    return " | ".join([code, f.get("name") or "", f.get("industry_name") or "", _f(i.get("close"), 0),
                       _f(g["market_cap_억"], 0), _f(g["per"]), _f(g["pbr"], 2), _f(eg, 0), _f(pos20), _f(pos60),
                       _f(i.get("rsi14"), 0), _f(i.get("vol_ratio")), _f(i.get("ret_5d")), _f(i.get("ret_1m")),
                       _f(i.get("ret_3m")), _f(i.get("div_yield")), _signals(code, f, events_by_code, parent_tags)])


def _ptags(ctx) -> dict:
    return (ctx.get("parent") or {}).get("tags") or {}


def events_by_code(ctx) -> dict:
    out: dict[str, list] = {}
    for e in ctx.get("events", []):
        out.setdefault(e["stock_code"], []).append(e)
    return out


def _house(ctx) -> str:
    """하우스 컨텍스트(철학·투자관·국면·업종 전망·교훈) + 모회사 일일 리서치 패키지."""
    out = ""
    try:
        from services.league.house import context
        out = context(ctx["day"], ctx.get("ind"))
    except Exception as e:
        logger.warning("[투자운영사·LLM] 하우스 컨텍스트 실패: %s", e)
    pkg = ctx.get("parent")
    if pkg and pkg.get("text"):
        out = pkg["text"] + "\n\n" + out
    return out


def _charter() -> str:
    try:
        from services.league.house import charter_digest
        return charter_digest()
    except Exception:
        return ""


_HEADER = ("코드 | 종목명 | 업종 | 종가 | 시총(억) | PER | PBR | 예상EPS증가% | 20일선대비% | 60일선대비% | RSI14 | "
           "거래량배수 | 5일% | 1개월% | 3개월% | 배당수익률% | 모회사 판단·하우스 신호·최근 공시")
_RULE = ("주어진 데이터에 없는 수치를 만들지 마십시오. 표에 없는 종목코드는 무효 처리됩니다. "
         "회사의 사업 내용·제품·업종을 표의 '업종' 칸이나 주어진 자료에 없는 것으로 지어내지 마십시오(모르면 쓰지 않는다).")


FAILURES: list[str] = []   # 이번 판단 중 AI 호출 실패 기록 — 엔진이 전략마다 비우고 '판단 불가'를 구분한다


def league_model() -> str:
    from config.settings import LEAGUE_MODEL
    return LEAGUE_MODEL


def _pinned(system: str, user: str, max_tokens: int = 1500) -> str:
    from clients.openai_client import chat_pinned
    return chat_pinned(system, user, league_model(), max_tokens=max_tokens)


def _call(llm, system: str, user: str):
    """자회사 판단은 고정 모델 하나로만(2026-12-23). 실패하면 다른 모델로 넘기지 않고 빈 응답 + FAILURES 기록."""
    if llm is None:
        llm = _pinned
    try:
        out = llm(system, user, max_tokens=1500)
        if not out:
            FAILURES.append("빈 응답")
        return out
    except Exception as e:
        FAILURES.append(f"{type(e).__name__}: {str(e)[:120]}")
        logger.warning("[투자운영사·LLM] 호출 실패(판단 불가로 기록): %s", e)
        return ""


# ── 테마·이슈 투자자 ────────────────────────────────────────────

THEME_SYSTEM = f"""당신은 한국 주식 테마·이슈 스윙 트레이더입니다(보유 며칠~3주, 손절 -7%·익절 +15%는 시스템이 자동 집행).
후보 표는 최근 호재 공시가 있었거나 거래량이 급증한 종목입니다. 일회성 재료가 아니라 며칠~몇 주 이어질
테마·수급 흐름이 있는 종목만 고르십시오. 마땅한 종목이 없으면 빈 목록이 정답입니다.
{_RULE}
JSON 하나만 출력: {{"picks": [{{"code": "000000", "reason": "테마와 근거 1문장"}}], "view": "오늘 테마 흐름 1문장"}}"""


def theme_candidates(ctx, limit: int = 40) -> list[tuple[str, str]]:
    """(code, 후보 사유). 최근 5일 호재 공시 + 거래량 급증·상승 종목."""
    usable = {c: i for c, i in ctx["ind"].items() if c in ctx["fund"] and i.get("date") == ctx["day"]}
    out, seen = [], set()
    for ev in ctx.get("events", []):
        c = ev["stock_code"]
        if c in usable and c not in seen:
            seen.add(c)
            out.append((c, f"공시 {ev['date']} {ev['event_type']}: {ev.get('summary') or ''}"[:120]))
    surge = sorted([(i["vol_ratio"], c) for c, i in usable.items()
                    if i.get("vol_ratio") and i["vol_ratio"] >= 2 and (i.get("ret_5d") or 0) > 0], reverse=True)
    for vr, c in surge:
        if c not in seen:
            seen.add(c)
            out.append((c, f"거래량 평소의 {vr:.1f}배 급증"))
    return out[:limit]


def pick_theme(ctx) -> list[tuple[str, str]]:
    cands = theme_candidates(ctx)
    if not cands:
        ctx["llm_note"] = "후보 없음"
        return []
    evc = events_by_code(ctx)
    lines = [_house(ctx), "", f"판단일 {ctx['day']} 장 마감 기준. 빈자리 {ctx.get('free_slots', 0)}개.", "",
             "[후보 표] " + _HEADER + " | 후보 사유"]
    for c, why in cands:
        lines.append(_row(c, ctx["fund"][c], ctx["ind"][c], evc, _ptags(ctx)) + " | " + why)
    raw = _call(ctx.get("llm"), _with_charter(THEME_SYSTEM, ctx.get("strategy")), "\n".join(lines))
    obj = extract_json(raw or "", dict)
    if not obj or not isinstance(obj.get("picks"), list):
        ctx["llm_note"] = "파싱 실패(판단 없음)"
        return []
    allowed = {c for c, _ in cands}
    picks = []
    for p in obj["picks"]:
        code = str((p or {}).get("code", "")).strip()
        code = code.zfill(6) if code.isdigit() else code
        if code in allowed and code not in {c for c, _ in picks}:
            picks.append((code, "[AI 테마] " + str(p.get("reason", ""))[:110]))
    ctx["llm_note"] = str(obj.get("view", ""))[:200]
    return picks


# ── AI 종합 재량 투자자 ─────────────────────────────────────────

AI_SYSTEM = f"""당신은 1,000만원 모의계좌를 운용하는 독립적인 한국 주식 투자자입니다. 가치·성장·기술적 분석을
종합해 스스로 판단합니다. 성과는 같은 조건의 무작위 매매 대조군과 비교되므로 근거 있는 선택만 하십시오.
규칙: 최대 {AI_MAX_NAMES}종목, 종목당 비중 {AI_MAX_WEIGHT:.0f}% 이하, 합계 100% 이하(나머지 현금), 매수만 가능.
손절폭 stop_pct는 {AI_STOP_MIN:.0f}~{AI_STOP_MAX:.0f}% 사이로 정하면 시스템이 자동 집행합니다.
매도 시 거래세 0.20%와 수수료가 들므로 잦은 교체는 손해입니다. 바꿀 이유가 없으면 그대로 두십시오.
{_RULE}
JSON 하나만 출력: {{"view": "시장 판단 1문장", "targets": [{{"code": "005930", "weight": 15, "stop_pct": 10,
"reason": "편입·유지 이유 1문장"}}], "summary": "오늘 결정 요지 1문장"}}"""


def ai_pool(ctx, held: set[str]) -> list[str]:
    usable = [(c, f) for c, f in ctx["fund"].items() if c in ctx["ind"] and ctx["ind"][c].get("date") == ctx["day"]]
    by_sig = [c for c, _ in sorted(usable, key=lambda x: (-(x[1].get("score") or 0), -(x[1].get("mcap_eok") or 0)))[:40]]
    by_cap = [c for c, _ in sorted(usable, key=lambda x: -(x[1].get("mcap_eok") or 0))[:30]]
    by_parent = [c for c in _ptags(ctx) if c in ctx["fund"]]
    pool = []
    for c in by_parent[:20] + by_sig + by_cap + sorted(held):
        if c not in pool and c in ctx["ind"] and c in ctx["fund"]:
            pool.append(c)
    return pool


def parse_ai(raw: str, allowed: set[str]) -> dict | None:
    obj = extract_json(raw or "", dict)
    if not obj or not isinstance(obj.get("targets"), list):
        return None
    targets, stops, reasons, dropped = {}, {}, {}, []
    for t in obj["targets"]:
        if not isinstance(t, dict):
            continue
        code = str(t.get("code", "")).strip()
        code = code.zfill(6) if code.isdigit() else code
        try:
            w = float(str(t.get("weight", "")).replace("%", ""))
        except ValueError:
            dropped.append(f"{code}: 비중 해석 불가")
            continue
        if code not in allowed:
            dropped.append(f"{code}: 후보 밖")
            continue
        if not 0 < w <= 100:
            dropped.append(f"{code}: 비중 {w} 무효")
            continue
        targets[code] = min(targets.get(code, 0) + w, AI_MAX_WEIGHT)
        try:
            s = float(str(t.get("stop_pct", AI_STOP_DEFAULT)).replace("%", "").replace("-", ""))
        except ValueError:
            s = AI_STOP_DEFAULT
        stops[code] = min(max(s, AI_STOP_MIN), AI_STOP_MAX)
        reasons[code] = str(t.get("reason", ""))[:110]
    if len(targets) > AI_MAX_NAMES:
        keep = sorted(targets, key=lambda c: -targets[c])[:AI_MAX_NAMES]
        dropped += [f"{c}: 종목 수 상한 초과" for c in targets if c not in keep]
        targets = {c: targets[c] for c in keep}
    total = sum(targets.values())
    if total > 100:
        targets = {c: w * 100 / total for c, w in targets.items()}
    return {"targets": targets, "stops": stops, "reasons": reasons, "dropped": dropped,
            "summary": f"{str(obj.get('view', ''))[:150]} / {str(obj.get('summary', ''))[:150]}"}


def decide_ai(ctx, state: dict, nav: float, perf_line: str) -> dict | None:
    pool = ai_pool(ctx, set(state["positions"]))
    lines = [_house(ctx), "", f"판단일 {ctx['day']} 장 마감 기준(주문은 다음 거래일 시가 체결).",
             f"[내 계좌] 평가액 {nav:,.0f}원 · 현금 {state['cash']:,.0f}원 · {perf_line}"]
    if state["positions"]:
        lines.append("[보유] 코드 | 평단 | 종가 | 손익% | 보유일 | 손절선")
        for c, p in state["positions"].items():
            last = p.get("last") or p["avg"]
            lines.append(f"{c} | {p['avg']:,.0f} | {last:,.0f} | {(last / p['avg'] - 1) * 100:+.1f}% | "
                         f"{p.get('days', 0)} | {_f(p.get('stop'), 0)}")
    else:
        lines.append("[보유] 없음")
    lines += ["", "[후보 표] " + _HEADER]
    evc = events_by_code(ctx)
    lines += [_row(c, ctx["fund"][c], ctx["ind"][c], evc, _ptags(ctx)) for c in pool]
    raw = _call(ctx.get("llm"), _with_charter(AI_SYSTEM, ctx.get("strategy")), "\n".join(lines))
    parsed = parse_ai(raw, set(pool) | set(state["positions"]))
    if parsed is not None:
        parsed["raw"] = raw
    return parsed


# ── 하우스 철학 결합 ───────────────────────────────────────────

def _with_charter(system: str, strat=None) -> str:
    """스타일 지시 앞에 사용자 투자 에이전트의 헌장(철학·판단 원칙)을 붙인다."""
    from services.league.house import mandate
    parts = []
    ch = _charter()
    if ch:
        parts.append("[하우스 투자 철학 — 당신이 속한 투자 조직의 판단 기준. 반드시 이 기준으로 사고하라]\n" + ch)
    if strat is not None:
        parts.append(mandate(strat))
    parts.append(system)
    return "\n\n".join(parts)


# ── 투자위원회 심사 (규칙형 스타일 투자자 공통, 2026-12-18) ─────────

REVIEW_SYSTEM = f"""당신은 위 하우스의 투자위원회 위원이며, 이 스타일 투자자의 최종 매수 결정권자입니다.
스타일 규칙(코드)이 1차로 고른 후보를 하우스 철학으로 심사합니다. 규칙에 맞는다는 사실만으로는 매수 근거가 아닙니다.
각 승인 종목은 하우스의 3가지 질문에 답해야 합니다:
 ① 왜 지금인가(시장이 무엇을 놓치고 있나, 이 스타일의 보유 기간 안에서) ② 무엇이 이 판단을 무너뜨리나(측정 가능한 조건)
 ③ 손익비가 이 스타일의 손절·익절 규칙 대비 충분한가.
하우스 국면 플레이북·업종 전망·학습 교훈·월간 투자관과 어긋나는 후보는 거절하고 이유를 쓰십시오.
보유 종목 중 투자 근거가 훼손된 것(가격 하락만으로는 안 됨)이 있으면 exit로 제안할 수 있습니다.
마땅한 후보가 없으면 approve를 비워 두는 것이 정답입니다(현금도 결정이다).
{_RULE}
JSON 하나만 출력:
{{"approve": [{{"code": "000000", "why_now": "1문장", "breaks_if": "측정 가능한 조건", "reason": "승인 요지 1문장"}}],
 "reject": [{{"code": "000000", "reason": "거절 이유 1문장"}}],
 "exit": [{{"code": "000000", "reason": "근거 훼손 사유 1문장"}}],
 "view": "오늘 이 스타일 관점의 시장 판단 1문장"}}
approve는 선호 순서대로 최대 {{max_n}}개."""


def parse_review(raw: str, cand_codes: set[str], held: set[str], max_n: int) -> dict | None:
    obj = extract_json(raw or "", dict)
    if not obj or not isinstance(obj.get("approve"), list):
        return None

    def norm(x):
        c = str((x or {}).get("code", "")).strip()
        return c.zfill(6) if c.isdigit() else c

    approve, seen = [], set()
    for a in obj["approve"]:
        c = norm(a)
        if c in cand_codes and c not in seen and len(approve) < max_n:
            seen.add(c)
            why = str(a.get("why_now", ""))[:90]
            brk = str(a.get("breaks_if", ""))[:70]
            approve.append((c, f"[위원회 승인] {str(a.get('reason', ''))[:90]} · 지금: {why} · 무너지는 조건: {brk}"))
    reject = [(norm(r), str(r.get("reason", ""))[:110]) for r in (obj.get("reject") or [])
              if isinstance(r, dict) and norm(r) in cand_codes and norm(r) not in seen]
    exits = [(norm(e), "근거 훼손(위원회): " + str(e.get("reason", ""))[:100]) for e in (obj.get("exit") or [])
             if isinstance(e, dict) and norm(e) in held]
    return {"approve": approve, "reject": reject, "exit": exits, "view": str(obj.get("view", ""))[:200]}


def review_candidates(strat, ctx, state: dict, cands: list[tuple[str, str]], max_n: int) -> dict | None:
    """규칙 후보 → 하우스 철학 심사. 실패(호출·해석)면 None = '판단 없음'(신규 진입 없음)."""
    evc = events_by_code(ctx)
    cands = [(c, r) for c, r in cands if c in ctx["fund"] and c in ctx["ind"]]
    lines = [_house(ctx), "", f"판단일 {ctx['day']} 장 마감 기준(주문은 다음 거래일 시가 체결). 승인 가능 최대 {max_n}개."]
    if state["positions"]:
        lines.append("[이 투자자의 보유] 코드 | 종목명 | 평단 | 종가 | 손익% | 보유일 | 편입 근거")
        for c, p in state["positions"].items():
            last = p.get("last") or p["avg"]
            nm = (ctx["fund"].get(c) or {}).get("name", "")
            lines.append(f"{c} | {nm} | {p['avg']:,.0f} | {last:,.0f} | {(last / p['avg'] - 1) * 100:+.1f}% | "
                         f"{p.get('days', 0)} | {str(p.get('reason', ''))[:80]}")
    else:
        lines.append("[이 투자자의 보유] 없음")
    lines += ["", "[스타일 규칙 1차 후보] " + _HEADER + " | 규칙 근거"]
    lines += [_row(c, ctx["fund"][c], ctx["ind"][c], evc, _ptags(ctx)) + " | " + r[:100] for c, r in cands]
    system = _with_charter(REVIEW_SYSTEM.replace("{max_n}", str(max_n)), strat)
    raw = _call(ctx.get("llm"), system, "\n".join(lines))
    out = parse_review(raw, {c for c, _ in cands}, set(state["positions"]), max_n)
    if out is not None:
        out["raw"] = raw
    return out


def summary_json(d: dict) -> str:
    return json.dumps(d, ensure_ascii=False)
