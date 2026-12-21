import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from langgraph.graph import StateGraph, END

from graph.state import InvestmentState
from config.settings import TZ, RUN_TYPE_GLOBAL, RUN_TYPE_PRE, RUN_TYPE_CLOSE, RUN_TYPE_INTRA1, RUN_TYPE_INTRA2

import agents.futures_market_team       as futures_market_team
import agents.us_global_team            as us_global_team        # 통합: us_market + us_impact + global
import agents.korea_flow_team           as korea_flow_team        # 통합: korea_spot + sector + money_flow
import agents.news_analysis_team        as news_analysis_team
import agents.bigfigure_agent           as bigfigure_agent
import agents.macro_team                as macro_team
import agents.event_risk_team           as event_risk_team
import agents.market_intelligence_team  as market_intelligence_team
import agents.risk_management_team      as risk_management_team
import agents.issue_stock_agent         as issue_stock_agent
import agents.review_feedback_team      as review_feedback_team
import agents.investment_committee      as investment_committee
import agents.portfolio_manager_agent   as portfolio_manager_agent
import agents.midterm_stock_agent       as midterm_stock_agent
import agents.bull_bear_debate_team     as bull_bear_debate_team
import agents.ceo_agent                 as ceo_agent

from clients.kis_client          import KISClient
from clients.langfuse_client     import get_langfuse_callbacks
from clients.market_data_client  import fetch_global_market_data, fetch_kr_index_realtime, check_data_freshness
from clients.news_client         import fetch_all_news
from clients.telegram_client     import send_message, send_error_alert
from clients.us_stock_client     import fetch_us_top_movers
from clients.us_market_client    import fetch_us_sectors, fetch_us_52w_highs
from clients.bigfigure_client    import fetch_bigfigure_news
from services.report_service     import save_report, format_report_for_db

logger = logging.getLogger(__name__)

kis = KISClient()


# ── 데이터 수집 노드 ────────────────────────────────────────────

def _guard_market_data(raw: dict) -> dict:
    """글로벌 시장 스냅샷의 명백한 오염 항목 제거 + 광범위하면 경보 (data_guard)."""
    try:
        from services.data_guard import sanitize_market_snapshot, alert_if_widespread
        cleaned, warns = sanitize_market_snapshot(raw)
        alert_if_widespread(warns, "글로벌 시장 스냅샷", threshold=3)
        try:
            from services.cross_validate import validate_fx
            for w in validate_fx(cleaned):
                logger.warning("[교차검증] %s", w)
        except Exception as _fxe:
            logger.debug("[교차검증] 환율 검증 실패 (무시): %s", _fxe)
        return cleaned
    except Exception as e:
        logger.warning("[데이터가드] 시장 스냅샷 검사 실패 (원본 사용): %s", e)
        return raw


def collect_raw_data(state: InvestmentState) -> InvestmentState:
    logger.info("[데이터수집] 시작")
    # state["errors"]는 operator.add 채널의 실제 백업 리스트 그 자체라 직접
    # append하면 채널의 "이전 값"까지 오염돼 매 노드 hop마다 정확히 2배씩
    # 불어난다(2026-08 재현 확인, project_langgraph_parallel_state_wipe_bug
    # 메모리 참조). 반드시 별도 로컬 리스트에 모아 마지막에 델타로 교체할 것.
    _new_errors: list[str] = []

    try:
        state["raw_market_data"] = _guard_market_data(fetch_global_market_data())
        freshness = check_data_freshness(state["raw_market_data"])
        state["data_freshness"] = freshness
        if freshness["warning"]:
            logger.warning("[데이터수집] %s", freshness["warning"])
            _new_errors.append(f"data_stale: {freshness['warning']}")
        else:
            logger.info("[데이터수집] 글로벌 시장 완료 — 데이터 기준: %s", freshness["label"])
    except Exception as e:
        logger.error("[데이터수집] 글로벌 실패: %s", e)
        state["raw_market_data"] = {}
        state["data_freshness"] = {}
        _new_errors.append(f"collect_global: {e}")

    try:
        state["us_hot_stocks"] = fetch_us_top_movers(n=5)
        logger.info("[데이터수집] 미국 상위 종목 완료: %d개", len(state["us_hot_stocks"]))
    except Exception as e:
        logger.error("[데이터수집] 미국 상위 종목 실패: %s", e)
        state["us_hot_stocks"] = []
        _new_errors.append(f"collect_us_hot: {e}")

    try:
        state["us_sector_data"] = fetch_us_sectors()
        logger.info("[데이터수집] 미국 섹터 ETF 완료: %d개", len(state["us_sector_data"]))
    except Exception as e:
        logger.error("[데이터수집] 미국 섹터 실패: %s", e)
        state["us_sector_data"] = {}
        _new_errors.append(f"collect_us_sectors: {e}")

    try:
        state["us_52w_highs"] = fetch_us_52w_highs()
        logger.info("[데이터수집] 미국 52주 신고가 완료: %d개", len(state["us_52w_highs"]))
    except Exception as e:
        logger.error("[데이터수집] 미국 52w 실패: %s", e)
        state["us_52w_highs"] = []
        _new_errors.append(f"collect_us_52w: {e}")

    try:
        state["bigfigure_news"] = fetch_bigfigure_news(max_per_figure=3)
        logger.info("[데이터수집] 빅피겨 뉴스 완료: %d명", len(state["bigfigure_news"]))
    except Exception as e:
        logger.error("[데이터수집] 빅피겨 뉴스 실패: %s", e)
        state["bigfigure_news"] = []
        _new_errors.append(f"collect_bigfigure: {e}")

    try:
        kis_data: dict = {}
        for market, code in [("kospi", "J"), ("kosdaq", "Q")]:
            for fn, suffix in [
                (kis.get_volume_rank,         "volume_rank"),
                (kis.get_amount_rank,         "amount_rank"),
                (kis.get_foreign_buy_rank,    "foreign_rank"),
                (kis.get_institution_buy_rank,"institution_rank"),
            ]:
                try:
                    kis_data[f"{market}_{suffix}"] = fn(code)
                except Exception as e:
                    logger.warning("[데이터수집] KIS %s_%s 실패: %s", market, suffix, e)
            try:
                kis_data[f"{market}_rise_rank"] = kis.get_fluctuation_rank(code, rise=True)
            except Exception as e:
                logger.warning("[데이터수집] KIS %s_rise_rank 실패: %s", market, e)
        state["raw_kis_data"] = kis_data
        logger.info("[데이터수집] KIS 완료")
    except Exception as e:
        logger.error("[데이터수집] KIS 전체 실패: %s", e)
        state["raw_kis_data"] = {}
        _new_errors.append(f"collect_kis: {e}")

    try:
        state["raw_news_data"] = fetch_all_news(
            max_per_category=8,
            market_data=state.get("raw_market_data", {}),
        )
        logger.info("[데이터수집] 뉴스 완료 (동적 검색어 포함)")
    except Exception as e:
        logger.error("[데이터수집] 뉴스 실패: %s", e)
        state["raw_news_data"] = {}
        _new_errors.append(f"collect_news: {e}")

    try:
        from agents.dart_alert_agent import fetch_for_briefing
        state["dart_disclosures"] = fetch_for_briefing()
        logger.info("[데이터수집] DART 공시 완료: %d건", len(state["dart_disclosures"]))
    except Exception as e:
        logger.warning("[데이터수집] DART 공시 실패: %s", e)
        state["dart_disclosures"] = []

    try:
        state["kr_index_realtime"] = fetch_kr_index_realtime()
        logger.info("[데이터수집] 한국 지수 실시간 완료: %s", list(state["kr_index_realtime"].keys()))
    except Exception as e:
        logger.warning("[데이터수집] 한국 지수 실시간 실패: %s", e)
        state["kr_index_realtime"] = {}

    try:
        from services.thesis_service import get_thesis_ceo_summary
        state["investment_thesis"] = get_thesis_ceo_summary()
        if state["investment_thesis"]:
            logger.info("[데이터수집] 투자관 로드 완료")
    except Exception as e:
        logger.debug("[데이터수집] 투자관 로드 실패 (무시): %s", e)
        state["investment_thesis"] = ""

    try:
        from services.strategy_service import get_latest_strategy_summary
        state["weekly_strategy_summary"] = get_latest_strategy_summary(max_days=7)
        if state["weekly_strategy_summary"]:
            logger.info("[데이터수집] 주간 전략 요약 로드 완료")
    except Exception as e:
        logger.debug("[데이터수집] 주간 전략 로드 실패 (무시): %s", e)
        state["weekly_strategy_summary"] = ""

    try:
        from clients.consensus_client import fetch_consensus_batch
        from agents.ceo_agent import _BLUECHIP_ALWAYS_FETCH

        bluechip_codes = [s["code"] for s in _BLUECHIP_ALWAYS_FETCH]
        name_map  = {s["code"]: s["name"]   for s in _BLUECHIP_ALWAYS_FETCH}
        market_map= {s["code"]: s["market"] for s in _BLUECHIP_ALWAYS_FETCH}
        consensus_raw = fetch_consensus_batch(bluechip_codes, delay=0.3, market_map=market_map)
        state["consensus_data"] = {"_raw": consensus_raw, "_name_map": name_map}
        logger.info("[데이터수집] 컨센서스 목표주가 완료: %d종목", len(consensus_raw))
    except Exception as e:
        logger.warning("[데이터수집] 컨센서스 수집 실패 (무시): %s", e)
        state["consensus_data"] = {}

    state["errors"] = _new_errors  # 델타만 반환 — 원본 리스트는 절대 참조하지 않음
    return state


# ── 에이전트 노드 ───────────────────────────────────────────────

def _parallel(run_fn, name: str):
    """병렬(L2/L3) 브랜치용 안전 래퍼 — 이 브랜치가 실제로 바꾼 필드만 반환.

    병렬 노드들이 각자 `state[k]=v; return state`로 전체 state를 반환하면,
    LangGraph의 _last 리듀서가 "가장 나중에 병합된 브랜치"의 (그 브랜치
    입장에서는 안 바뀐, 즉 자기 브랜치 시작 시점의 옛) 값으로 형제 브랜치가
    막 써넣은 변경사항을 덮어써버린다. 2026-08-07 발견 — 2026-06-12 병렬
    L2/L3 도입 이후 매크로·빅피겨·뉴스·글로벌인텔리전스·이벤트리스크·
    이슈종목 분석이 거의 매번 서로를 지워 심층 리포트·CEO 브리핑 어디에도
    도달하지 못하고 있었다(계산은 되지만 결과가 반영되기 직전에 증발).

    errors(list, operator.add 리듀서)는 병렬 구간에서 아예 손대지 않는다 — 브랜치별로
    "새로 늘어난 만큼만" 반환해도, 실측 결과 L2/L3처럼 여러 병렬 브랜치가 동시에
    같은 리듀서 채널에 값을 반환하면 병합 과정에서 지수적으로 중복된다(브랜치 1개가
    오류 1건만 냈는데 최종 512건까지 불어남 — 정확한 내부 메커니즘 미상, 재현은 확인함).
    안전한 값을 못 찾아서, 병렬 브랜치의 오류는 리듀서에 넘기지 않고 로그로만 남긴다.
    실패해도 각 에이전트가 자기 리포트 필드에 "OO 실패" 문구를 남기므로(위 델타 로직으로
    이제 정상 전달됨) 사용자에게 보이는 정보 손실은 없다 — 사라지는 건 텔레그램
    "데이터 수집 오류 N건" 진단 카운트 중 병렬 구간 몫뿐(순차 구간은 그대로 집계됨).
    """
    def wrapper(state):
        local = dict(state)
        local["errors"] = []
        result = run_fn(local)
        before = state
        changed = {k: v for k, v in result.items() if k != "errors" and before.get(k) != v}
        own_errors = result.get("errors", [])
        if own_errors:
            logger.warning("[병렬브랜치 오류] %s", own_errors)

        # 브랜치 단위 실행 기록 — job 전체는 성공해도 특정 브랜치만 계속
        # 실패/무반영이면 job 단위 daily_health로는 못 잡는다(2026-08 발견).
        # 기록 자체가 실패해도 브리핑엔 영향 없어야 하므로 예외를 삼킨다.
        try:
            from services.job_ledger import record_job
            branch_job = f"branch:{name}"
            if own_errors:
                record_job(branch_job, "fail", "; ".join(str(e) for e in own_errors)[:280])
            elif not changed:
                record_job(branch_job, "fail", "state 변경 없음 — 결과 미반영")
            else:
                record_job(branch_job, "success", f"{len(changed)}개 필드 갱신")
        except Exception:
            pass

        return changed
    return wrapper


node_futures      = _parallel(lambda state: futures_market_team.run(state), "futures_market_team")
node_us_global     = _parallel(lambda state: us_global_team.run(state), "us_global_team")
node_korea_flow    = _parallel(lambda state: korea_flow_team.run(state), "korea_flow_team")
node_news          = _parallel(lambda state: news_analysis_team.run(state), "news_analysis_team")
node_bigfigure     = _parallel(lambda state: bigfigure_agent.run(state), "bigfigure_agent")
node_macro         = _parallel(lambda state: macro_team.run(state), "macro_team")
node_event_risk    = _parallel(lambda state: event_risk_team.run(state), "event_risk_team")

# market_intelligence_team/issue_stock_agent는 2026-09-10부터 병렬이 아니라 순차 노드다.
# 전자는 같은 L2 형제인 bigfigure_agent/macro_team의 결과를, 후자는 같은 L3 형제인
# korea_flow_team의 sector_report를 프롬프트에 참조하도록 설계돼 있는데, 병렬 형제끼리는
# barrier를 통과하기 전엔 서로의 결과를 절대 볼 수 없어 항상 빈 값이었다(발견: 2026-09-10,
# _parallel_state_wipe_bug와는 다른 함정 — state 상호소거가 아니라 애초에 데이터가 아직
# 안 들어온 것). 순차로 옮긴 이상 다른 순차 노드처럼 _new_errors 델타 규약을 각 파일이
# 직접 지켜야 한다(더 이상 _parallel()이 errors를 걸러주지 않음 — 각 파일 주석 참조).


def _track_sequential(run_fn, name: str, field: str):
    """순차 노드용 '조용한 무변화' 감지 래퍼 (2026-09-11 추가).

    market_intelligence_team/issue_stock_agent를 병렬→순차로 옮기면서, _parallel()이
    자동으로 해주던 "이 브랜치가 실제로 state를 바꿨는가" 기록(branch:{name} job_ledger
    엔트리)을 잃었다 — 예외 없이 그냥 빈 리포트를 반환해도 잡아낼 방법이 없어진 사각지대였다
    (2026-09-11 현황 점검에서 발견, 코드 자체는 아직 사고를 낸 적 없음 — 예방적 보강).
    순차 노드는 이미 전체 state를 정상 반환하므로 _parallel()의 델타/리듀서 트릭은
    필요 없다 — "실행 전후로 필드가 그대로거나 비어있는지"만 확인해 같은
    branch:{name} 규약으로 기록한다. daily_health의 get_yesterday_branch_problems()가
    이미 이 규약을 읽고 있어 job_ledger.py는 손대지 않고 바로 기존 경보에 편입된다.
    예외 자체는 여기서 삼키지 않고 그대로 전파한다(그래프가 처리) — record_job 실패만 삼킨다.
    """
    def wrapper(state):
        before = state.get(field, "")
        result = run_fn(state)
        after = (result or {}).get(field) if isinstance(result, dict) else None
        try:
            from services.job_ledger import record_job
            if not after or after == before:
                record_job(f"branch:{name}", "fail", "state 변경 없음 — 결과 미반영")
            else:
                record_job(f"branch:{name}", "success", f"{field} 갱신")
        except Exception:
            pass
        return result
    return wrapper


node_intelligence = _track_sequential(
    lambda state: market_intelligence_team.run(state),
    "market_intelligence_team", "market_intelligence_report",
)
node_issue_stocks = _track_sequential(
    lambda state: issue_stock_agent.run(state),
    "issue_stock_agent", "issue_stocks_report",
)

def node_risk(state):         return risk_management_team.run(state)

def node_midterm_stocks(state):
    if state.get("run_type") in (RUN_TYPE_INTRA1, RUN_TYPE_INTRA2):
        return {}
    return midterm_stock_agent.run(state)

def node_bull_case(state):
    # PRE/CLOSE에서만 실행 — 장중 등 나머지 run_type은 비용 절감을 위해 스킵
    # (node_midterm_stocks의 조기 반환 패턴과 동일).
    if state.get("run_type") not in (RUN_TYPE_PRE, RUN_TYPE_CLOSE):
        return {}
    return bull_bear_debate_team.run_bull(state)

def node_bear_case(state):
    if state.get("run_type") not in (RUN_TYPE_PRE, RUN_TYPE_CLOSE):
        return {}
    return bull_bear_debate_team.run_bear(state)

def node_debate_judge(state):
    if state.get("run_type") not in (RUN_TYPE_PRE, RUN_TYPE_CLOSE):
        return {}
    return bull_bear_debate_team.run_judge(state)

def node_ceo(state):               return ceo_agent.run(state)
def node_portfolio_manager(state): return portfolio_manager_agent.run(state)
def node_committee(state):         return investment_committee.run(state)

def node_review(state):
    if state.get("run_type") == RUN_TYPE_CLOSE:
        return review_feedback_team.run(state)
    return {}

# 병렬 팬-인 배리어 (변경 없음 — state는 LangGraph가 자동 유지)
def node_l2_barrier(state): return {}
def node_l3_barrier(state): return {}


# ── 저장 / 발송 노드 ────────────────────────────────────────────

def node_save_report(state: InvestmentState) -> InvestmentState:
    # state["errors"]를 직접 mutate하지 않는다 — 이유는 collect_raw_data 참조.
    _new_errors: list[str] = []
    try:
        save_report(
            date=state["date"],
            run_type=state["run_type"],
            ceo_report=state.get("ceo_report", ""),
            candidates=state.get("candidates", []),
            sector_scores=state.get("sector_scores", []),
            market_direction=state.get("market_direction", ""),
        )
        logger.info("[리포트저장] 완료")
    except Exception as e:
        logger.error("[리포트저장] 실패: %s", e)
        _new_errors.append(f"save_report: {e}")

    ceo_report = state.get("ceo_report", "")

    # CIO 의사결정 아카이브 저장 (신규 구조화 출력)
    decisions = state.get("ceo_decisions", {})
    if decisions and (decisions.get("new_positions") or decisions.get("position_changes")):
        try:
            import json
            from db.database import get_conn
            from sqlalchemy import text as _text
            with get_conn() as conn:
                conn.execute(_text("""
                    CREATE TABLE IF NOT EXISTS cio_decisions_log (
                        id           SERIAL PRIMARY KEY,
                        date         TEXT NOT NULL,
                        run_type     TEXT NOT NULL,
                        macro_stance TEXT,
                        cash_target_pct INTEGER,
                        thesis_status   TEXT,
                        committee_alignment TEXT,
                        decisions_json TEXT,
                        created_at   TIMESTAMP DEFAULT NOW(),
                        UNIQUE (date, run_type)
                    )
                """))
                conn.execute(_text("""
                    INSERT INTO cio_decisions_log
                    (date, run_type, macro_stance, cash_target_pct, thesis_status,
                     committee_alignment, decisions_json)
                    VALUES (:date, :run_type, :stance, :cash, :thesis, :align, :json)
                    ON CONFLICT (date, run_type) DO UPDATE
                    SET macro_stance=EXCLUDED.macro_stance,
                        cash_target_pct=EXCLUDED.cash_target_pct,
                        thesis_status=EXCLUDED.thesis_status,
                        committee_alignment=EXCLUDED.committee_alignment,
                        decisions_json=EXCLUDED.decisions_json
                """), {
                    "date":     state["date"],
                    "run_type": state["run_type"],
                    "stance":   decisions.get("macro_stance", "neutral"),
                    "cash":     decisions.get("cash_target_pct", 30),
                    "thesis":   decisions.get("thesis_status", "intact"),
                    "align":    decisions.get("committee_alignment", "agree"),
                    "json":     json.dumps(decisions, ensure_ascii=False),
                })
            logger.info("[CIO결정저장] %s %s — 신규:%d건 조정:%d건",
                        state["date"], state["run_type"],
                        len(decisions.get("new_positions", [])),
                        len(decisions.get("position_changes", [])))
        except Exception as e:
            logger.debug("[CIO결정저장] 실패 (테이블 없을 수 있음): %s", e)

    # 2026-09-10 제거: services.market_prediction_service.save_prediction()은
    # ceo_report 전문을 "상승/하락/중립" 키워드로 재파싱해 market_predictions에
    # DELETE+INSERT했는데, 실제 CEO 출력형식(_build_prompt_pre 등)은 "시장 분위기:
    # 좋음/나쁨/보통"이지 그 단어들이 없다 — 본문 아무 문장에서나("~ 상승 여력"
    # 등) 우연히 먼저 걸리는 값을 저장했다. 이 노드는 ceo_agent가 자기 안에서
    # PRE/GLOBAL에 대해 이미 호출한 services.prediction_service.save_cio_prediction()
    # (ceo_decisions["macro_stance"] 기반 — 구조화 데이터라 신뢰 가능) 바로 뒤에
    # 실행돼, 그 정확한 예측 행을 매번 덮어써 지워버리고 있었다. 이 값은 CEO
    # 마감 브리핑의 "Phase C: 예측 적중률 주입(자기학습)"·자기점검 컨텍스트로
    # 그대로 들어가므로 자기학습 루프 자체가 매일 오염되고 있었다. CLOSE·장중
    # run_type에 대한 "예측" 저장은 이미 지난 결과를 사후에 예측이라 부르는
    # 셈이라 애초에 의미가 없어 제거해도 손실이 없다. market_prediction_service.py의
    # 나머지 조회/검증 함수(verify_predictions·get_prediction_stats 등, scheduler.py
    # 일일검증·web 대시보드·텔레그램 /predict 등에서 여전히 사용됨)는 그대로
    # 두면 이제 prediction_service가 쓴 깨끗한 행을 채점하게 된다.

    try:
        from services.market_archive_service import save_market_snapshot, save_intelligence_summary
        save_market_snapshot(
            date=state["date"],
            run_type=state["run_type"],
            market_data=state.get("raw_market_data", {}),
        )
        intel_report = state.get("market_intelligence_report", "")
        if intel_report:
            sentiment = "강세" if "강세" in intel_report else ("약세" if "약세" in intel_report else "중립")
            themes = ",".join(
                kw for kw in ["AI", "반도체", "금리", "환율", "중국", "미국", "수급", "실적"]
                if kw in intel_report
            )
            save_intelligence_summary(
                date=state["date"],
                run_type=state["run_type"],
                source_type="market_intelligence",
                summary=intel_report[:800],
                sentiment=sentiment,
                key_themes=themes,
            )
        logger.info("[아카이브] 저장 완료")
    except Exception as e:
        logger.warning("[아카이브] 저장 실패: %s", e)

    state["errors"] = _new_errors  # 델타만 반환 — 원본 리스트는 절대 참조하지 않음
    return state


def node_deep_report(state: InvestmentState) -> InvestmentState:
    """메인 브리핑에서 압축돼 잘려나간 분석(글로벌 서사·전문가시각·종목 기술/수급)을
    보존 — /insight 명령어·대시보드에서 조회."""
    try:
        from services.deep_report_service import build_deep_report, summarize_deep_report
        from services.report_service import save_deep_report
        content = build_deep_report(state)
        save_deep_report(state["date"], state["run_type"], content)
        state["deep_report_content"] = content
        state["deep_report_summary"] = summarize_deep_report(content)
    except Exception as e:
        logger.warning("[심층리포트] 생성 실패 (무시): %s", e)
    # 이 노드는 errors에 새로 추가하는 게 없다 — 빈 델타로 반환해야 한다.
    # state["errors"]를 그대로 반환하면(무수정이어도) 채널 백업 리스트를
    # 참조로 다시 제출하는 셈이라 이 노드를 지날 때마다 2배씩 불어난다.
    state["errors"] = []
    return state


def node_record_nav(state: InvestmentState) -> InvestmentState:
    # 이 노드도 errors를 새로 추가하지 않는다 — 이유는 node_deep_report 참조.
    # 조기 반환(run_type != CLOSE) 경로도 동일하게 빈 델타여야 하므로 맨 앞에서 처리.
    state["errors"] = []
    if state.get("run_type") != RUN_TYPE_CLOSE:
        return state
    try:
        from services.nav_service import record_nav
        nav = record_nav()
        if nav:
            state["nav_recorded"] = nav
            logger.info("[NAV기록] 완료: 총손익 %+.2f%% / Alpha %+.2f%%",
                        nav.get("total_pnl_pct", 0), nav.get("alpha_ytd", 0))
    except Exception as e:
        logger.debug("[NAV기록] 실패 (무시): %s", e)
    return state


def node_send_telegram(state: InvestmentState) -> InvestmentState:
    # 이 노드는 진단 로그에 쓰려고 지금까지 누적된 errors를 "읽어야" 하므로
    # (아래 filtered 계산), 채널 백업 리스트를 건드리기 전에 내용을 스냅샷으로
    # 떠 둔다 — 이후 모든 return 경로에서 state["errors"]는 빈 델타로 나간다.
    _errors_snapshot = list(state.get("errors", []))
    state["errors"] = []

    report = state.get("ceo_report", "")
    if not report:
        logger.warning("[텔레그램] 발송할 리포트 없음")
        return state

    # 판단 재료 품질 기록 — 상류 리포트가 대거 비어도 잡은 success로 끝나던 사각지대(발송과 무관, 기록만)
    try:
        from services.briefing_quality import record as _record_quality
        _record_quality(state, state.get("run_type", ""))
    except Exception as e:
        logger.debug("[브리핑품질] 평가 실패 (무시): %s", e)

    from services.decision_guard import gate_high_conviction_actions
    gate = gate_high_conviction_actions(
        state.get("ceo_decisions", {}),
        state.get("raw_market_data", {}),
        state.get("kr_index_realtime", {}),
    )
    if gate["blocked"]:
        # 일시적 수집 불일치로 브리핑이 통째로 사라지지 않게, 보류 전에 시장 데이터를 한 번 다시 받아 재판정(2026-10-29)
        from services.decision_guard import recheck_blocked_gate
        first_reason = gate["reason"]
        again = recheck_blocked_gate(
            state.get("ceo_decisions", {}),
            lambda: _guard_market_data(fetch_global_market_data()),
            fetch_kr_index_realtime,
        )
        if again.get("rechecked"):
            if again["blocked"]:
                gate = again   # 재수집 값 기준의 사유로 갱신
            else:
                logger.warning("[교차검증] 재수집 후 불일치 해소 — 발송 진행 (최초 사유: %s)", first_reason)
                try:
                    from services.job_ledger import record_job
                    record_job("branch:send_gate", "success", f"보류 후보였으나 재수집으로 해소: {first_reason}"[:200])
                except Exception:
                    pass
                gate = again
    try:
        from services.notify_policy import skip as _skip_send
        _muted = _skip_send(f"{state.get('run_type', '')} 브리핑")
    except Exception:
        _muted = False
    if gate["blocked"]:
        logger.error("[교차검증] 발송 보류: %s", gate["reason"])
        try:  # 보류는 텔레그램 경보 1통뿐이라 놓치면 브리핑이 안 간 걸 아무도 모른다 — 대장에도 남긴다
            from services.job_ledger import record_job
            record_job("branch:send_gate", "fail", f"{state.get('run_type','')} 발송 보류: {gate['reason']}"[:200])
        except Exception as e:
            logger.warning("[교차검증] 보류 기록 실패: %s", e)
        try:
            from services.report_service import release_report_slot
            release_report_slot(state.get("date", ""), state.get("run_type", ""))
        except Exception as e:
            logger.warning("[교차검증] 슬롯 해제 실패: %s", e)
        try:
            if not _muted:   # 정기 브리핑 발송이 꺼져 있으면 보류 알림도 보내지 않는다(대장 기록은 남음)
                send_error_alert(
                    f"[발송 보류] {state.get('run_type','')} 브리핑에 고신뢰도 액션과 "
                    f"시장 데이터 불일치가 함께 발견돼 자동발송을 보류했습니다.\n{gate['reason']}\n"
                    f"데이터 확인 후 수동 재실행하세요: python main.py --type <해당타입>"
                )
        except Exception:
            pass
        return state

    if _muted:
        return state

    try:
        send_message(report)
        logger.info("[텔레그램] 발송 완료")

        # CEO가 스스로 정한 확신도별 비중 밴드를 스스로 어겼는지 결정론적으로 검사.
        # 발송을 막지 않는다 — decision_guard와 달리 데이터 문제가 아니라 판단의
        # 문제라 CEO 나름의 근거가 있을 수 있음(2026-09-03 사용자 확인). 위반 없으면
        # 평소처럼 침묵 — daily_health·market_monitor와 같은 패턴.
        try:
            from services.risk_gate import check_position_sizing
            violations = check_position_sizing(state.get("ceo_decisions", {}))
            from services.risk_gate import check_portfolio_rules
            from agents.ceo_agent import _load_holdings
            rule_warns, blocked = check_portfolio_rules(
                state.get("ceo_decisions", {}), {c for c, _n in _load_holdings()})
            violations = violations + rule_warns
            try:
                from services.concentration_rule import check_decisions as _cd
                violations = violations + _cd(state.get("ceo_decisions", {}), state.get("concentration_alerts", []))
            except Exception as _cde:
                logger.debug("[텔레그램] 집중도 결정 점검 실패 (무시): %s", _cde)
            if blocked:
                violations.append(f"→ 위 사유로 매수 승인 버튼은 만들지 않았습니다:{', '.join(sorted(blocked))}")
            if violations:
                send_message("⚠️ *비중 점검* — 오늘 제안에서 확인할 점\n\n" + "\n".join(violations))
                logger.info("[텔레그램] 리스크 게이트 경고 발송 완료")
        except Exception as e:
            logger.warning("[텔레그램] 리스크 게이트 검사 실패 (무시): %s", e)

        # 브리핑 속 숫자가 분석 입력에 실제 있었는지 대조한 결과 — 많이 어긋날 때만 경고.
        try:
            from services.output_fact_check import format_warning
            _fc = state.get("ceo_fact_check") or {}
            if _fc.get("warn"):
                # 시스템 검증 내용이라 브리핑 채팅엔 보내지 않고 로그로만 남긴다 (투자 정보만 발송)
                logger.warning("[수치검증] %s", format_warning(_fc))
        except Exception as e:
            logger.warning("[텔레그램] 수치 검증 경고 실패 (무시): %s", e)

        errors = _errors_snapshot
        if errors:
            _SKIP_PATTERNS = ("psycopg2", "OperationalError", "supabase", "connection to server")
            filtered = [e for e in errors if not any(p in e for p in _SKIP_PATTERNS)]
            if filtered:
                logger.warning("[텔레그램] 데이터 수집 오류 %d건 (로그 확인): %s", len(filtered), filtered[:3])
            db_errs = len(errors) - len(filtered)
            if db_errs:
                logger.warning("[텔레그램] DB 연결 오류 %d건 — 로그 확인 요망", db_errs)
    except Exception as e:
        logger.error("[텔레그램] 발송 실패: %s", e)
        return state

    # 메인 브리핑은 압축된 결론만 담는다 — 압축 과정에서 잘려나가는 원본 분석
    # (매크로·글로벌서사·이슈종목·수급·종목별 실측 기술지표)의 핵심만 뒤이어 보낸다.
    # 2026-07-23: /insight 온디맨드 조회 → 자동 첨부로 전환했으나 전문 그대로 보내
    # 브리핑 1회당 5~7통으로 쪼개져 오는 부작용 발생. 2026-09-03: 3~5줄 요약만
    # 자동 발송하고 전문은 다시 /insight 온디맨드로 되돌림(전문은 여전히 DB에 저장됨).
    summary = state.get("deep_report_summary", "")
    if summary:
        try:
            send_message("🔍 *시장 배경 요약* (자세히: /insight)\n\n" + summary)
            logger.info("[텔레그램] 심층 분석 요약 발송 완료")
        except Exception as e:
            logger.warning("[텔레그램] 심층 분석 요약 발송 실패 (메인 브리핑은 정상 발송됨): %s", e)

    return state


# ── 글로벌 시황 전용 데이터 수집 (KIS·DART 제외) ─────────────────

def collect_raw_data_global(state: InvestmentState) -> InvestmentState:
    logger.info("[글로벌수집] 시작 (KIS 제외)")
    # state["errors"]를 직접 mutate하지 않는다 — 이유는 collect_raw_data 참조.
    _new_errors: list[str] = []

    for key, fn, label, default in [
        ("raw_market_data", fetch_global_market_data,          "글로벌 시장",      {}),
        ("us_sector_data",  fetch_us_sectors,                  "미국 섹터 ETF",    {}),
        ("us_52w_highs",    fetch_us_52w_highs,                "미국 52주 신고가", []),
    ]:
        try:
            state[key] = fn()
            if key == "raw_market_data":
                state[key] = _guard_market_data(state[key])
            logger.info("[글로벌수집] %s 완료", label)
        except Exception as e:
            logger.error("[글로벌수집] %s 실패: %s", label, e)
            state[key] = default
            _new_errors.append(f"global_{key}: {e}")

    try:
        freshness = check_data_freshness(state["raw_market_data"])
        state["data_freshness"] = freshness
        if freshness.get("warning"):
            logger.warning("[글로벌수집] %s", freshness["warning"])
    except Exception:
        state["data_freshness"] = {}

    try:
        state["us_hot_stocks"] = fetch_us_top_movers(n=10)
        logger.info("[글로벌수집] 미국 상위 종목 %d개", len(state["us_hot_stocks"]))
    except Exception as e:
        logger.error("[글로벌수집] 미국 상위 종목 실패: %s", e)
        state["us_hot_stocks"] = []
        _new_errors.append(f"global_us_hot: {e}")

    try:
        state["bigfigure_news"] = fetch_bigfigure_news(max_per_figure=3)
        logger.info("[글로벌수집] 빅피겨 뉴스 %d명", len(state["bigfigure_news"]))
    except Exception as e:
        logger.error("[글로벌수집] 빅피겨 뉴스 실패: %s", e)
        state["bigfigure_news"] = []

    try:
        state["raw_news_data"] = fetch_all_news(
            max_per_category=6,
            market_data=state.get("raw_market_data", {}),
        )
        logger.info("[글로벌수집] 뉴스 완료")
    except Exception as e:
        logger.error("[글로벌수집] 뉴스 실패: %s", e)
        state["raw_news_data"] = {}

    state["raw_kis_data"]     = {}
    state["dart_disclosures"] = []
    state["consensus_data"]   = {}
    state["kr_index_realtime"]= {}

    try:
        from services.thesis_service import get_thesis_ceo_summary
        state["investment_thesis"] = get_thesis_ceo_summary()
    except Exception:
        state["investment_thesis"] = ""

    try:
        from services.strategy_service import get_latest_strategy_summary
        state["weekly_strategy_summary"] = get_latest_strategy_summary(max_days=7)
    except Exception:
        state["weekly_strategy_summary"] = ""

    state["errors"] = _new_errors  # 델타만 반환 — 원본 리스트는 절대 참조하지 않음
    return state


# ── 그래프 빌드 ────────────────────────────────────────────────
#
# 병렬 실행 구조:
#   Layer 1: collect_raw_data (sequential)
#   Layer 2: futures | us_global | news | bigfigure | macro | event_risk (parallel)
#   [l2_barrier: fan-in]
#   market_intelligence_team (sequential — bigfigure/macro 참조, 2026-09-10 이동)
#   Layer 3: korea_flow (parallel — 형제 issue_stock_agent 분리 이후 사실상 단일 브랜치)
#   [l3_barrier: fan-in]
#   issue_stock_agent (sequential — korea_flow의 sector_report 참조, 2026-09-10 이동)
#   Layer 4: risk → review → committee → portfolio → midterm → bull/bear → ceo (sequential)
#   Layer 5: save → deep_report → nav → telegram → END (sequential)

_L2_NODES = [
    "futures_market_team",
    "us_global_team",
    "news_analysis_team",
    "bigfigure_agent",
    "macro_team",
    "event_risk_team",
]

_L3_NODES = [
    "korea_flow_team",
]


def build_graph() -> StateGraph:
    g = StateGraph(InvestmentState)

    # ── 노드 등록
    g.add_node("collect_raw_data",         collect_raw_data)
    g.add_node("futures_market_team",      node_futures)
    g.add_node("us_global_team",           node_us_global)
    g.add_node("news_analysis_team",       node_news)
    g.add_node("bigfigure_agent",          node_bigfigure)
    g.add_node("macro_team",               node_macro)
    g.add_node("event_risk_team",          node_event_risk)
    g.add_node("market_intelligence_team", node_intelligence)
    g.add_node("l2_barrier",               node_l2_barrier)
    g.add_node("korea_flow_team",          node_korea_flow)
    g.add_node("issue_stock_agent",        node_issue_stocks)
    g.add_node("l3_barrier",               node_l3_barrier)
    g.add_node("risk_management_team",     node_risk)
    g.add_node("review_feedback_team",     node_review)
    g.add_node("investment_committee",     node_committee)
    g.add_node("portfolio_manager_agent",  node_portfolio_manager)
    g.add_node("midterm_stock_agent",      node_midterm_stocks)
    g.add_node("bull_case",               node_bull_case)
    g.add_node("bear_case",               node_bear_case)
    g.add_node("debate_judge",            node_debate_judge)
    g.add_node("ceo_agent",               node_ceo)
    g.add_node("save_report",             node_save_report)
    g.add_node("deep_report",             node_deep_report)
    g.add_node("record_nav",              node_record_nav)
    g.add_node("send_telegram",           node_send_telegram)

    # ── 엣지
    g.set_entry_point("collect_raw_data")

    # Layer 1 → Layer 2 (fan-out)
    for n in _L2_NODES:
        g.add_edge("collect_raw_data", n)

    # Layer 2 → l2_barrier (fan-in)
    for n in _L2_NODES:
        g.add_edge(n, "l2_barrier")

    # l2_barrier → market_intelligence_team (순차 — L2 형제 bigfigure/macro 결과가 필요해
    # 더 이상 L2 병렬 브랜치일 수 없다. 2026-09-10)
    g.add_edge("l2_barrier", "market_intelligence_team")

    # market_intelligence_team → Layer 3 (fan-out)
    for n in _L3_NODES:
        g.add_edge("market_intelligence_team", n)

    # Layer 3 → l3_barrier (fan-in)
    for n in _L3_NODES:
        g.add_edge(n, "l3_barrier")

    # l3_barrier → issue_stock_agent (순차 — L3 형제 korea_flow_team의 sector_report가
    # 필요해 더 이상 L3 병렬 브랜치일 수 없다. 2026-09-10)
    g.add_edge("l3_barrier", "issue_stock_agent")

    # Sequential tail
    for src, dst in [
        ("issue_stock_agent",    "risk_management_team"),
        ("risk_management_team", "review_feedback_team"),
        ("review_feedback_team", "investment_committee"),
        ("investment_committee", "portfolio_manager_agent"),
        ("portfolio_manager_agent", "midterm_stock_agent"),
        ("midterm_stock_agent",  "bull_case"),
        ("bull_case",            "bear_case"),
        ("bear_case",            "debate_judge"),
        ("debate_judge",         "ceo_agent"),
        ("ceo_agent",            "save_report"),
        ("save_report",          "deep_report"),
        ("deep_report",          "record_nav"),
        ("record_nav",           "send_telegram"),
    ]:
        g.add_edge(src, dst)
    g.add_edge("send_telegram", END)

    return g.compile()


def build_global_graph() -> StateGraph:
    """글로벌 시황 브리핑 전용 경량 그래프 (KIS 제외, 미국·글로벌 데이터만).

    Layer 1: collect_raw_data_global
    Layer 2: futures | us_global | news | bigfigure | macro (parallel)
    [gl2_barrier: fan-in]
    market_intelligence_team (sequential — bigfigure/macro 참조, 2026-09-10 이동:
      예전엔 L2 형제라 항상 빈 값을 참조했다)
    Layer 3: midterm → committee → ceo → save → telegram
    """
    _GL2 = [
        "futures_market_team",
        "us_global_team",
        "news_analysis_team",
        "bigfigure_agent",
        "macro_team",
    ]

    g = StateGraph(InvestmentState)

    g.add_node("collect_raw_data_global",  collect_raw_data_global)
    g.add_node("futures_market_team",      node_futures)
    g.add_node("us_global_team",           node_us_global)
    g.add_node("news_analysis_team",       node_news)
    g.add_node("bigfigure_agent",          node_bigfigure)
    g.add_node("macro_team",               node_macro)
    g.add_node("market_intelligence_team", node_intelligence)
    g.add_node("gl2_barrier",              node_l2_barrier)
    g.add_node("midterm_stock_agent",      node_midterm_stocks)
    g.add_node("investment_committee",     node_committee)
    g.add_node("ceo_agent",               node_ceo)
    g.add_node("save_report",             node_save_report)
    g.add_node("deep_report",             node_deep_report)
    g.add_node("send_telegram",           node_send_telegram)

    g.set_entry_point("collect_raw_data_global")
    for n in _GL2:
        g.add_edge("collect_raw_data_global", n)
    for n in _GL2:
        g.add_edge(n, "gl2_barrier")
    g.add_edge("gl2_barrier", "market_intelligence_team")

    for src, dst in [
        ("market_intelligence_team", "midterm_stock_agent"),
        ("midterm_stock_agent", "investment_committee"),
        ("investment_committee","ceo_agent"),
        ("ceo_agent",           "save_report"),
        ("save_report",         "deep_report"),
        ("deep_report",         "send_telegram"),
    ]:
        g.add_edge(src, dst)
    g.add_edge("send_telegram", END)

    return g.compile()


# ── 실행 진입점 ────────────────────────────────────────────────

def run_pipeline(run_type: str) -> InvestmentState:
    if run_type == RUN_TYPE_GLOBAL:
        return _run_global(run_type)

    now = datetime.now(TZ)

    try:
        from utils.market_calendar import is_krx_trading_day, get_holiday_name
        if not is_krx_trading_day(now.date()):
            holiday = get_holiday_name(now.date())
            label = f" ({holiday})" if holiday else ""
            logger.info(
                "[파이프라인] 오늘은 KRX 비거래일%s — %s 실행 차단 (텔레그램 발송 없음)",
                label, run_type,
            )
            return {}
    except Exception as e:
        logger.debug("[파이프라인] 공휴일 체크 실패 (무시): %s", e)

    from services.report_service import claim_report_slot, release_report_slot
    date_str = now.strftime("%Y-%m-%d")
    if not claim_report_slot(date_str, run_type):
        logger.warning(
            "[중복방지] %s/%s 이미 다른 트리거가 선점함 — 중복 발송 방지를 위해 스킵",
            run_type, date_str,
        )
        return {}

    initial: InvestmentState = {
        "run_type": run_type,
        "timestamp": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "raw_market_data": {},
        "data_freshness": {},
        "raw_kis_data": {},
        "raw_news_data": {},
        "us_hot_stocks": [],
        "us_sector_data": {},
        "us_52w_highs": [],
        "bigfigure_news": [],
        "dart_disclosures": [],
        "kr_index_realtime": {},
        "consensus_data": {},
        "weekly_strategy_summary": "",
        "investment_thesis": "",
        "futures_report": "",
        "us_market_report": "",
        "us_impact_report": "",
        "korea_spot_report": "",
        "global_market_report": "",
        "news_report": "",
        "bigfigure_report": "",
        "dart_report": "",
        "macro_report": "",
        "event_risk_report": "",
        "event_risk_level": "중간",
        "market_intelligence_report": "",
        "sector_report": "",
        "issue_stocks_report": "",
        "midterm_stock_report": "",
        "money_flow_report": "",
        "risk_report": "",
        "committee_report": "",
        "portfolio_report": "",
        "ceo_report": "",
        "candidates": [],
        "sector_scores": [],
        "risks": [],
        "risk_level": "중간",
        "market_direction": "",
        "review_report": "",
        "errors": [],
        "nav_recorded": {},
        "ceo_decisions": {},
        "deep_report_content": "",
        "deep_report_summary": "",
        "bull_case_report": "",
        "bear_case_report": "",
        "debate_verdict": "",
    }

    graph = build_graph()
    logger.info("파이프라인 시작: %s (%s)", run_type, now.strftime("%Y-%m-%d %H:%M"))
    try:
        final = graph.invoke(initial, config={"callbacks": get_langfuse_callbacks()})
        logger.info("파이프라인 완료: %s", run_type)
        return final
    except Exception as e:
        logger.error("파이프라인 실패: %s", e)
        release_report_slot(date_str, run_type)  # 실패 시 선점 해제 — 재시도 가능하도록
        send_error_alert(f"파이프라인 실패 ({run_type}): {e}")
        raise


def _run_global(run_type: str) -> InvestmentState:
    now = datetime.now(TZ)

    from services.report_service import claim_report_slot, release_report_slot
    date_str = now.strftime("%Y-%m-%d")
    if not claim_report_slot(date_str, run_type):
        logger.info("[글로벌] 이미 다른 트리거가 선점함 — 스킵")
        return {}

    initial: InvestmentState = {
        "run_type": run_type,
        "timestamp": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "raw_market_data": {}, "data_freshness": {},
        "raw_kis_data": {}, "raw_news_data": {},
        "us_hot_stocks": [], "us_sector_data": {}, "us_52w_highs": [],
        "bigfigure_news": [], "dart_disclosures": [],
        "kr_index_realtime": {}, "consensus_data": {},
        "weekly_strategy_summary": "", "investment_thesis": "",
        "futures_report": "", "us_market_report": "", "us_impact_report": "",
        "korea_spot_report": "", "global_market_report": "", "news_report": "",
        "bigfigure_report": "", "dart_report": "", "macro_report": "",
        "event_risk_report": "", "event_risk_level": "중간",
        "market_intelligence_report": "", "sector_report": "",
        "issue_stocks_report": "", "midterm_stock_report": "",
        "money_flow_report": "", "risk_report": "", "committee_report": "",
        "portfolio_report": "", "ceo_report": "",
        "candidates": [], "sector_scores": [], "risks": [],
        "risk_level": "중간", "market_direction": "",
        "review_report": "", "errors": [], "nav_recorded": {},
        "ceo_decisions": {},
        "deep_report_content": "",
        "deep_report_summary": "",
        "bull_case_report": "",
        "bear_case_report": "",
        "debate_verdict": "",
    }

    graph = build_global_graph()
    logger.info("[글로벌] 파이프라인 시작 (%s)", now.strftime("%Y-%m-%d %H:%M"))
    try:
        final = graph.invoke(initial, config={"callbacks": get_langfuse_callbacks()})
        logger.info("[글로벌] 파이프라인 완료")
        return final
    except Exception as e:
        logger.error("[글로벌] 파이프라인 실패: %s", e)
        release_report_slot(date_str, run_type)  # 실패 시 선점 해제 — 재시도 가능하도록
        send_error_alert(f"글로벌 시황 파이프라인 실패: {e}")
        raise
