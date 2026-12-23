"""
services/league/parent.py — 모회사(투자자문 에이전트) 일일 리서치 패키지 (2026-12-18 사용자 구상)

조직 구조: 투자자문 에이전트 = 모회사(리서치 본부), 리그 투자자 = 자회사(스타일별 운용 매니저).
자회사는 모회사가 이미 발행한 결과물을 받아 자기 스타일로 집행한다. 모회사를 새로 돌리지 않고 DB에 쌓인 것을 읽는다.

담는 것(전부 판단일 D 이하에 발행된 것만 — 미래 정보 차단):
  - 최신 CEO 브리핑의 시장 방향·핵심 판단 (reports)
  - 모회사 추천 종목: 진입가·목표가·손절가·확신도·근거 (stock_recommendations, 최근 30일)
  - 발굴 후보 행동안 buy/watch (candidate_log, 최신 스냅샷)
  - 증권사 리포트 분석: 종목 의견·목표가·강세/약세 (report_analysis, 최근 7일)
  - 독립 예측가의 KOSPI 전망·반증 조건 (forecast_log 최신)

모회사 자료가 비어 있는 날은 '모회사 자료 없음'으로 표시하고 자회사는 나머지 자료로 판단한다.
"""
from __future__ import annotations

import json
import logging
from datetime import date as _date, timedelta

from sqlalchemy import text

logger = logging.getLogger(__name__)


def _q(sql: str, params: dict) -> list:
    from db.database import get_conn
    try:
        with get_conn() as conn:
            return conn.execute(text(sql), params).fetchall()
    except Exception as e:
        logger.warning("[투자운영사·모회사] 조회 실패(건너뜀): %s", e)
        return []


def recommendations(day: str, days: int = 30) -> list[dict]:
    since = (_date.fromisoformat(day) - timedelta(days=days)).isoformat()
    sql = ("SELECT date, code, name, entry_price, stop_price, target_price, rationale, result, conviction{v} "
           "FROM stock_recommendations WHERE date > :s AND date <= :d ORDER BY date DESC, id DESC")
    keys = ("date", "code", "name", "entry", "stop", "target", "rationale", "result", "conviction", "parent_version")
    try:                                     # parent_version 컬럼(2026-12-23)이 아직 없으면 없이 읽는다
        from db.database import get_conn
        with get_conn() as conn:
            rows = conn.execute(text(sql.format(v=", parent_version")), {"s": since, "d": day}).fetchall()
    except Exception:
        rows = _q(sql.format(v=""), {"s": since, "d": day})
    return [dict(zip(keys, r)) for r in rows]


def build(day: str) -> dict:
    """{"text": LLM용 블록, "tags": {code: [태그]}, "recs": [...], "available": bool}"""
    tags: dict[str, list[str]] = {}
    parts = []

    rep = _q("SELECT date, run_type, market_direction, ceo_report FROM reports WHERE date <= :d "
             "AND ceo_report IS NOT NULL ORDER BY date DESC, id DESC LIMIT 1", {"d": day})
    if rep:
        d, rt, mdir, body = rep[0]
        body = " ".join(str(body or "").split())[:1400]
        parts.append(f"[모회사 최신 CEO 브리핑 — {d} {rt}] 시장 방향: {mdir or 'N/A'}\n"
                     "(주의: 이 브리핑의 매수·매도·비중 조언은 고객 실계좌 기준이다. 당신 장부의 보유·현금과 무관하니 "
                     "시장 판단·업종·종목 견해만 참고하라)\n" + body)

    recs = recommendations(day)
    if recs:
        lines = ["[모회사 추천 종목(최근 30일) — 날짜 | 종목 | 진입가 | 목표가 | 손절가 | 확신도 | 추적 상태 | 근거]"]
        for r in recs[:12]:
            lines.append(f"{r['date']} | {r['name']}({r['code']}) | {r['entry'] or 'N/A'} | {r['target'] or 'N/A'} | "
                         f"{r['stop'] or 'N/A'} | {r['conviction'] or '-'} | {r['result'] or '진행'} | "
                         f"{str(r['rationale'] or '')[:80]}")
            tags.setdefault(r["code"], []).append(f"모회사 추천 {r['date'][5:]}(목표 {r['target'] or '-'})")
        parts.append("\n".join(lines))

    snap = _q("SELECT max(date) FROM candidate_log WHERE date <= :d", {"d": day})
    if snap and snap[0][0]:
        rows = _q("SELECT code, name, action, pct, reasons FROM candidate_log WHERE date=:d ORDER BY action, pct DESC",
                  {"d": snap[0][0]})
        if rows:
            lines = [f"[모회사 발굴 후보 행동안 — {snap[0][0]}] 종목 | 행동 | 제안 비중% | 메모"]
            for c, n, a, p, why in rows[:12]:
                lines.append(f"{n}({c}) | {a} | {p if p is not None else '-'} | {str(why or '')[:60]}")
                tags.setdefault(c, []).append(f"모회사 후보:{a}")
            parts.append("\n".join(lines))

    since = (_date.fromisoformat(day) - timedelta(days=7)).isoformat()
    rows = _q("SELECT report_date, firm, code, stock, opinion, goal_price, stance, title, rtype FROM report_analysis "
              "WHERE report_date > :s AND report_date <= :d ORDER BY report_date DESC LIMIT 40", {"s": since, "d": day})
    if rows:
        lines = ["[모회사 증권사 리포트 분석(최근 7일) — 날짜 | 증권사 | 종목/분야 | 의견 | 목표가 | 논조 | 제목]"]
        for rd, firm, c, stock, op, gp, st, title, rt in rows[:15]:
            lines.append(f"{rd} | {firm} | {stock or rt or ''} | {op or '-'} | {gp or '-'} | {st or '-'} | {str(title or '')[:50]}")
            if c:
                tags.setdefault(c, []).append(f"리포트 {st or op or ''}")
        parts.append("\n".join(lines))

    fc = _q("SELECT date, direction, prob, low_pct, high_pct, reason, wrong_if FROM forecast_log WHERE date <= :d "
            "ORDER BY date DESC, id DESC LIMIT 1", {"d": day})
    if fc:
        d, dr, pr, lo, hi, why, wrong = fc[0]
        parts.append(f"[모회사 KOSPI 전망 — {d}] {dr} (확률 {pr if pr is not None else 'N/A'}%, 예상 범위 "
                     f"{lo if lo is not None else '?'}~{hi if hi is not None else '?'}%) · 근거: {str(why or '')[:120]} · "
                     f"틀리는 조건: {str(wrong or '')[:80]}")

    sc = _q("SELECT value FROM system_settings WHERE key='parent.scorecard'", {})
    if sc:
        try:
            obj = json.loads(sc[0][0])
            parts.append(f"[모회사 추천의 과거 성적 — 코드 계산, {obj.get('as_of')} 기준] {obj.get('summary')}\n"
                         "→ 모회사 판단을 그대로 믿지 말고, 이 성적만큼만 가중하라.")
        except Exception:
            pass

    available = bool(parts)
    head = ("[모회사(투자자문 에이전트) 일일 리서치 패키지 — 당신은 이 회사의 자회사 운용역이다. 모회사의 판단을 "
            "기본 전제로 활용하되, 당신 스타일의 계약 안에서 무엇을 쓸지 스스로 판단한다]")
    text_block = head + "\n" + ("\n\n".join(parts) if parts else "모회사 자료 없음(오늘은 하우스 공통 자료로만 판단)")
    return {"text": text_block, "tags": {c: list(dict.fromkeys(v)) for c, v in tags.items()},
            "recs": recs, "available": available}


def new_recs_for(day: str, prev_day: str) -> list[dict]:
    """모회사 직접 추종 자회사가 오늘(D) 시가에 따를 추천 — (직전 거래일, D] 에 발행된 것.
    모회사 추천은 장전(08:20) 또는 주말(일 20:00)에 발행되므로 D 시가보다 먼저 공개된 판단이다."""
    return [r for r in recommendations(day, days=10) if prev_day < r["date"] <= day]


def to_json(pkg: dict) -> str:
    return json.dumps({"available": pkg["available"], "n_recs": len(pkg["recs"])}, ensure_ascii=False)
