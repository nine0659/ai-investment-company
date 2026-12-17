"""
scheduler.py
APScheduler 기반 자동 스케줄 실행

실행:
  python scheduler.py

정기 스케줄 (2026-07-06 축소 후 — 사용자에게 가는 메시지는 주 5통 + 예외 경보만):
  월·수·금 08:20 → 장전 브리핑 (주 3회)
  금     16:30 → 주간 마감 브리핑 (주 1회)
  일     20:00 → 주간 추천 브리핑 (국내 중기 + 미국 통합 1통)
  장중 15분    → 시장 모니터 (이상 신호 시에만 발송)
  매일 08:05   → 헬스체크 (문제 있을 때만 경보)
  매월 첫째 월 19:00 → 월간 투자관 (브리핑 근거 주입용)
  평일 16:10/16:20  → NAV 기록·성과 추적 (무발송 데이터 수집)

일시 중단 (데이터 축적 전 공허한 리포트 방지, 수동 실행은 main.py로 가능):
  귀인분석·적중률통계·주간전략·종목발굴·장기분석(월간)

* GLOBAL(새벽 시황)은 PRE로 통합됨 (2026-06-22).
* INTRA1·INTRA2(장중)는 자동 스케줄에서 제외됨 (2026-06-23).
* 실시간·긴급 모니터는 단일 15분 주기로 통합됨 (2026-06-23).
* PRE 주 5회→3회(월·수·금), CLOSE 주 5회→1회(금) 로 축소 (2026-06-26).
* 일요일 5통 → 추천 1통 통합, 저가치 잡 중단 (2026-07-06).
"""
import logging
import os
import signal
import sys
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from rich.console import Console
from rich.logging import RichHandler

from config.settings import (
    TIMEZONE_STR,
    SCHEDULE_PRE_MARKET, SCHEDULE_CLOSE,
    RUN_TYPE_PRE, RUN_TYPE_CLOSE,
    validate_env,
)
from clients.telegram_client import send_error_alert
from utils.market_calendar import is_krx_trading_day, get_holiday_name

_KST = ZoneInfo(TIMEZONE_STR)

# 브리핑 파이프라인 동시 실행 방지 (비싼 데이터 수집·LLM 호출 중복 방지)
_PIPELINE_LOCK = threading.Lock()
# 모니터 잡 동시 실행 방지
_MONITOR_LOCK = threading.Lock()

# 각 run_type별 허용 실행 시간 윈도우 (KST 기준, 시작~종료 분)
# 스케줄 시간 ±30분 이내에만 실제 브리핑 발송
_TIME_WINDOWS: dict[str, tuple[int, int]] = {
    RUN_TYPE_PRE:    (7 * 60 + 50,  9 * 60 + 30),   # 07:50 ~ 09:30
    RUN_TYPE_CLOSE:  (16 * 60,      18 * 60),        # 16:00 ~ 18:00  (수급 집계 완료 후)
}

_LOG_DIR = os.path.join(os.path.dirname(__file__), "data", "logs")
os.makedirs(_LOG_DIR, exist_ok=True)
_LOG_FILE = os.path.join(_LOG_DIR, "scheduler.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RichHandler(show_time=False),
        logging.FileHandler(_LOG_FILE, encoding="utf-8"),
    ],
)
# 민감정보 로그 차단
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.INFO)

logger = logging.getLogger(__name__)
console = Console()

scheduler = BlockingScheduler(timezone=TIMEZONE_STR)


_STARTED_AT = datetime.now(ZoneInfo("Asia/Seoul"))

# 1회성 배포 후 사후 점검 — 이 날짜 09:00(브리핑 종료 후)에 서버가 스스로 점검해 텔레그램 발송.
# 반복 잡이 아니므로 job_ledger 기대 목록에는 넣지 않는다(넣으면 다음 주부터 누락 오탐).
POST_DEPLOY_CHECK_DATE = "2026-10-14"


def job_post_deploy_check():
    """1회성: 장전 브리핑 실행·품질·메모리·재시작을 코드로 점검해 텔레그램으로 보고."""
    from services.post_deploy_check import run
    today = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
    if today != POST_DEPLOY_CHECK_DATE:
        return
    try:
        run(today, _STARTED_AT)
    except Exception as e:
        logger.error("사후 점검 실패: %s", e)


POST_DEPLOY_RESULT_BRIEFING_DATE = "2026-10-14"   # 결과를 점검할 브리핑 날
POST_DEPLOY_RESULT_DATE = "2026-10-15"            # 점검 실행일(브리핑 다음 날 09:00 — 종가가 확정된 뒤)


def job_post_deploy_result():
    """1회성 2단계: 수요일 브리핑 예측의 채점·반성과 스탠스 대조를 코드로 점검해 텔레그램 보고."""
    from services.post_deploy_check import run_result
    today = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
    if today != POST_DEPLOY_RESULT_DATE:
        return
    try:
        run_result(POST_DEPLOY_RESULT_BRIEFING_DATE, today, _STARTED_AT)
    except Exception as e:
        logger.error("결과 점검 실패: %s", e)


def _on_job_finished(event) -> None:
    """모든 잡 종료(성공·예외 모두) 직후 메모리 측정+정리 — 무료 플랜 512MB 초과 재시작 대응(2026-10-13)."""
    try:
        from services.memory_watch import after_job
        after_job(str(getattr(event, "job_id", "?")))
    except Exception:
        pass


from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR  # noqa: E402
scheduler.add_listener(_on_job_finished, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)


def _in_time_window(run_type: str) -> bool:
    """현재 KST 시각이 run_type의 허용 시간 윈도우 안에 있는지 확인."""
    window = _TIME_WINDOWS.get(run_type)
    if not window:
        return True  # 윈도우 미정의 run_type은 허용
    now = datetime.now(_KST)
    cur_min = now.hour * 60 + now.minute
    return window[0] <= cur_min <= window[1]


def _already_sent_today(run_type: str) -> bool:
    """오늘 해당 run_type 브리핑이 이미 성공적으로 발송됐는지 확인."""
    try:
        from services.report_service import already_ran_today
        from datetime import datetime
        today = datetime.now(_KST).strftime("%Y-%m-%d")
        return already_ran_today(today, run_type)
    except Exception:
        return False


def _run_safe(run_type: str):
    """에러 처리 + 중복 방지 + 시간 윈도우 검증 포함 파이프라인 실행"""
    from graph.investment_graph import run_pipeline

    # ① 공휴일·비거래일 체크 — KRX 휴장일에는 브리핑 전혀 발송하지 않음
    if not is_krx_trading_day():
        holiday = get_holiday_name()
        label = f" ({holiday})" if holiday else ""
        logger.info("📅 [공휴일 스킵] 오늘은 KRX 비거래일%s — %s 브리핑 발송 차단", label, run_type)
        # 헬스체크가 '누락'으로 오인하지 않도록 스킵 사유를 대장에 남긴다
        try:
            from services.job_ledger import record_job
            record_job(run_type, "skipped", f"KRX 비거래일{label}")
        except Exception:
            pass
        return

    # ② 시간 윈도우 검증 — 예상 시간대가 아니면 경고만 하고 중단
    if not _in_time_window(run_type):
        now_str = datetime.now(_KST).strftime("%H:%M KST")
        logger.warning(
            "⏰ [시간 윈도우 초과] %s 는 %s 에 실행할 수 없습니다 — 발송 차단",
            run_type, now_str,
        )
        return

    # ② 당일 중복 방지 — 같은 run_type이 오늘 이미 완료됐으면 스킵
    if _already_sent_today(run_type):
        logger.info("⏭️ [중복 스킵] %s 브리핑이 오늘 이미 발송됐습니다", run_type)
        return

    if not _PIPELINE_LOCK.acquire(blocking=False):
        logger.warning("⏳ [파이프라인 잠금] 다른 브리핑이 실행 중 — %s 스킵", run_type)
        return

    try:
        logger.info("스케줄 실행 시작: %s", run_type)
        run_pipeline(run_type)
        logger.info("스케줄 실행 완료: %s", run_type)
    except Exception as e:
        logger.error("스케줄 실행 실패 (%s): %s", run_type, e)
        try:
            send_error_alert(f"스케줄 실행 실패 ({run_type}): {str(e)[:200]}")
        except Exception:
            pass
    finally:
        _PIPELINE_LOCK.release()


def job_pre_market():
    _run_safe(RUN_TYPE_PRE)

def job_close():
    _run_safe(RUN_TYPE_CLOSE)

def job_market_monitor():
    """15분마다 실행 — 실시간 모니터(워치리스트·포지션·추적종목) + 긴급모니터
    (KOSPI 급락·VIX 급등·환율 급등·지정학 뉴스)를 한 번에 체크.

    과거엔 15분/5분 두 잡이 따로 돌며 보유종목 급락·워치리스트 변동을
    중복 체크해 같은 사건에 메시지가 2건씩 나갔다 — 단일 잡으로 통합 (2026-06-23).
    """
    if not is_krx_trading_day():
        return
    if not _MONITOR_LOCK.acquire(blocking=False):
        logger.debug("⏳ [모니터 잠금] 모니터 실행 중 — 이번 회차 스킵")
        return
    try:
        from agents.realtime_monitor_agent import run as realtime_run
        try:
            realtime_run()
        except Exception as e:
            logger.error("실시간 모니터 실패: %s", e)

        from agents.emergency_monitor_agent import run as emergency_run
        try:
            emergency_run()
        except Exception as e:
            logger.error("긴급 모니터 실패: %s", e)
    finally:
        _MONITOR_LOCK.release()


def job_monthly_thesis():
    """매월 첫째 주 월요일 19:00 — 월간 투자관 수립 (모든 일일 판단의 헌법).
    APScheduler는 첫째 월요일을 직접 표현하기 어려우므로 내부에서 날짜 확인.
    """
    today = datetime.now(_KST)
    if not (1 <= today.day <= 7 and today.weekday() == 0):
        logger.debug("월간 투자관 스킵 — 첫째 주 월요일 아님 (%s)", today.strftime("%Y-%m-%d"))
        return
    from agents.thesis_agent import run_thesis
    try:
        logger.info("월간 투자관 수립 시작")
        run_thesis()
        logger.info("월간 투자관 수립 완료")
    except Exception as e:
        logger.error("월간 투자관 실패: %s", e)
        try:
            send_error_alert(f"월간 투자관 실패: {str(e)[:200]}")
        except Exception:
            pass


# ── 일시 중단된 잡 (2026-07-06 축소 결정) ────────────────────────────
# 귀인분석·적중률통계·주간전략·장기분석(월간)은 추천/거래 데이터가 충분히
# 쌓일 때까지 자동 스케줄에서 제외한다 — "추천 데이터 없음" 리포트가
# 반복 발송된 것이 중단 근거. 수동 실행은 계속 가능:
#   python main.py --type attribution / weekly / strategy / longterm
# 재개 시 이 파일에 잡을 다시 등록하고 job_ledger의 기대 목록도 갱신할 것.
#
# 종목발굴(discovery_agent)은 2026-08-07 사용자 승인으로 조건부 재개했다
# (job_discovery_weekly 참조) — 원래 재개 기준(추천 8건+)은 아직 미달이지만,
# "완전 자동 발송"이 아니라 "후보 있을 때만 발송"으로 공허한 리포트 반복
# 문제를 구조적으로 차단했기 때문에 예외로 허용됨.


def job_weekly_picks():
    """매주 일요일 20:00 — 주간 추천 브리핑 1통 (국내 중기 + 미국 통합).

    과거 일요일 저녁에 귀인·적중률·중기·장기·미국 5통이 쏟아지던 것을
    한 통으로 통합 (2026-07-06). 각 에이전트는 send=False로 리포트만
    생성하고, 여기서 합쳐 한 번에 발송한다. 내부 claim 가드 덕에 GH
    Actions 백업이 늦게 돌아도 중복 발송되지 않는다.
    """
    from services.job_ledger import record_job
    from clients.telegram_client import send_message

    now = datetime.now(_KST)
    parts: list[str] = []

    try:
        from agents.midterm_agent import run_analysis as midterm_run
        kr = midterm_run(send=False)
        if kr:
            parts.append("🇰🇷 *국내 추천* (1~6개월 관점)\n\n" + kr)
    except Exception as e:
        logger.error("주간 추천 — 국내 분석 실패: %s", e)

    try:
        from agents.us_invest_agent import run as us_run
        us = us_run(send=False)
        if us:
            parts.append("🇺🇸 *미국 추천*\n\n" + us)
    except Exception as e:
        logger.error("주간 추천 — 미국 분석 실패: %s", e)

    if not parts:
        record_job("weekly_picks", "fail", "국내·미국 모두 생성 실패 또는 중복 스킵")
        try:
            send_error_alert("주간 추천 브리핑 실패: 국내·미국 리포트 모두 생성되지 않음")
        except Exception:
            pass
        return

    header = f"📮 *주간 추천 브리핑* ({now.strftime('%Y.%m.%d')})\n\n"
    divider = "\n\n" + "━" * 20 + "\n\n"
    send_message(header + divider.join(parts))
    record_job("weekly_picks", "success", f"섹션 {len(parts)}개")
    logger.info("주간 추천 브리핑 발송 완료 (%d개 섹션)", len(parts))


_kis_client_cache: object | None = None


def _get_kis() -> object | None:
    """KISClient 캐시 반환 — 장마감 후 잡들이 토큰을 공유해 재발급 최소화."""
    global _kis_client_cache
    try:
        from clients.kis_client import KISClient
        if _kis_client_cache is None:
            _kis_client_cache = KISClient()
        return _kis_client_cache
    except Exception as e:
        logger.warning("KIS 클라이언트 생성 실패: %s", e)
        return None


def job_daily_nav():
    """평일 16:10 — 장마감 후 포트폴리오 NAV 자동 기록 + 드로다운 방어 체크."""
    from services.job_ledger import record_job
    if not is_krx_trading_day():
        record_job("daily_nav", "skipped", "KRX 비거래일")
        return

    # KIS 실계좌 기준 보유종목 동기화는 영구 비활성화 (2026-09-21).
    # 이 사용자의 실거래는 KIS가 아니라 미래에셋증권을 통해 이뤄지며 KIS 잔고는
    # 항상 0원이 정상이다(2026-07-02 확립). "KIS에 없으면 실계좌에서 매도됨"이라는
    # 그 동기화 로직의 전제 자체가 이 사용자에게는 구조적으로 성립하지 않아, 2026-08-14
    # daily_nav 실행에서 실보유 4종목(현대차·삼성전자·삼성전기·SK하이닉스)을 전부
    # status='sold'로 오판·자동종료했다 — 5주 넘게 시스템이 실보유를 모르는 채로
    # 브리핑을 내보낸 사고. 드로다운 자동매도 금지와 같은 계열의 교훈: 신뢰할 수
    # 없는 신호로 실보유 데이터를 자동으로 파괴하지 않는다. 함수 자체는
    # services/portfolio_service.py에 남아있지만 여기서 호출하지 않는다
    # (tests/test_drawdown_policy.py와 같은 방식으로 tests/test_portfolio_kis_sync.py가
    # 재배선을 막는다). 재도입은 사용자 승인 필수.

    try:
        from services.nav_service import record_nav
        nav = record_nav(_get_kis())
        if nav:
            logger.info("NAV 기록 완료: 총자산 %s원", f"{nav.get('total_value', 0):,}")
            record_job("daily_nav", "success")
        else:
            # record_nav는 보유 0개·데이터가드·예외 모두 None을 돌려준다. 예전엔 이 경우도
            # "success"로 찍혀 5주간 NAV 공백을 daily_health가 못 잡았다(2026-09-21).
            record_job("daily_nav", "empty", "NAV 기록 0건 (보유 0개/데이터가드/오류)")
    except Exception as e:
        logger.warning("NAV 기록 실패 (무시): %s", e)
        record_job("daily_nav", "fail", str(e))

    # P4-2: 드로다운 체크 — 경보만 발송, 자동매도 금지 (2026-07-09 정책 변경)
    # 2026-07-08 사고: KIS 시세 부분 누락으로 NAV -40% 왜곡 → 드로다운 -44.4% 오판
    # → 실계좌 전량 청산 시도 (보유목록이 우연히 빈 값으로 와서 주문 0건에 그침).
    # 매도 결정은 사용자 몫이다 — 시스템은 감지·경보까지만. 자동매도 재도입 금지
    # (tests/test_drawdown_policy.py가 강제).
    try:
        from services.nav_service import check_drawdown_defense, should_send_drawdown_alert
        dd = check_drawdown_defense()
        action = dd.get("action", "none")
        # dedup 상태 갱신은 매번 호출 (action="none" 복귀 시 이력 정리 포함)
        do_alert = should_send_drawdown_alert(action)
        if action in ("half", "all") and do_alert:
            logger.warning("드로다운 경보: %s", dd.get("message", ""))
            send_error_alert(
                f"[드로다운 경보] {dd.get('message', '')}\n"
                f"자동매도는 실행하지 않습니다. 데이터 오류 가능성부터 확인하세요\n"
                f"(portfolio_nav 이력 vs 증권사 앱 실잔고 대조)."
            )
        elif action in ("half", "all"):
            logger.info("드로다운 유지 (재발송 억제, %d일 간격): %s", 3, dd.get("message", ""))
        else:
            logger.info("드로다운 정상: %s", dd.get("message", ""))
    except Exception as e:
        logger.warning("드로다운 체크 실패 (무시): %s", e)


def job_daily_tracker():
    """평일 16:20 — AI 추천 종목 일별 성과 추적 + 시장 예측 검증."""
    from services.job_ledger import record_job
    if not is_krx_trading_day():
        record_job("daily_tracker", "skipped", "KRX 비거래일")
        return
    try:
        from services.recommendation_tracker_service import run_daily_tracker
        from services.market_prediction_service import run_daily_verify
        stats    = run_daily_tracker(_get_kis())
        verified = run_daily_verify()
        try:
            from services.learning_loop import backfill_market_outcomes
            verified += backfill_market_outcomes()   # 월·수 예측처럼 마감 스냅샷이 없는 날도 소급 채점
            from services.forecast_loop import score_forecasts
            score_forecasts()                        # 독립 예측가 예측 채점 + 즉시 반성 한 줄
        except Exception as _be:
            logger.debug("소급 채점 실패 (무시): %s", _be)
        logger.info(
            "성과 추적 완료: 처리 %d건 (목표 %d/손절 %d/만료 %d) | 예측 검증 %d건",
            stats.get("processed", 0), stats.get("target_hit", 0),
            stats.get("stop_hit", 0), stats.get("expired", 0), verified,
        )
        if stats.get("processed", 0) > 0:
            record_job("daily_tracker", "success", f"처리 {stats.get('processed', 0)}건")
        else:
            # 추적 대상 0건/조회 실패도 예전엔 "success"로 찍혀 학습 루프 정지를 못 잡았다.
            record_job("daily_tracker", "empty", "추적 처리 0건")
    except Exception as e:
        logger.warning("성과 추적 실패 (무시): %s", e)
        record_job("daily_tracker", "fail", str(e))


def job_dart_events():
    """평일 16:50 — 시장 전체 DART 공시(주요사항·거래소공시) 사건 수집·분류 (무발송, LLM 없음).

    17:00 전 종목 스크리너가 이 결과를 신호·경고로 쓴다. 최근 3일치를 매번 훑어 늦은 접수분도 메운다.
    """
    from services.job_ledger import record_job
    if not is_krx_trading_day():
        record_job("dart_events", "skipped", "KRX 비거래일")
        return
    try:
        from services.disclosure_events import run_daily_job
        status, detail = run_daily_job()
        record_job("dart_events", status, detail)
    except Exception as e:
        logger.warning("공시 사건 수집 실패 (무시): %s", e)
        record_job("dart_events", "fail", str(e))


def job_holdings_disclosure():
    """평일 장중 30분마다 — 보유 종목에 새 DART 공시가 뜨면 즉시 알림 (해당 없으면 무발송).

    market_monitor와 같은 장중 반복 잡이라 정상 실행은 job_runs에 남기지 않고 실패만 기록한다
    (절대원칙 5의 의도적 예외 — 기대 목록에 넣으면 매일 수십 건이 쌓여 헬스체크 의미가 사라진다).
    17:40 일일 요약의 '내 보유 종목 공시' 섹션이 이 잡이 놓친 건의 백업이다.
    """
    from services.job_ledger import record_job
    if not is_krx_trading_day():
        return
    try:
        from services.holdings_alert import run_once
        res = run_once()
        if not res["ok"]:
            record_job("holdings_disclosure", "fail", f"DART 조회 실패 {res.get('errors', [])[:2]}")
    except Exception as e:
        logger.warning("보유 종목 공시 알림 실패 (무시): %s", e)
        record_job("holdings_disclosure", "fail", str(e))


def job_daily_digest():
    """평일 17:40 — 오늘의 발굴·공시 요약 1통 (코드만으로 생성, LLM 없음). 보낼 내용이 없으면 무발송.

    2026-10-22 사용자 승인으로 추가(주 6통 → 11통). 전 종목 스크리너(17:00·17:10)와 공시 수집(16:50)이 쌓은 결과를 보낸다.
    """
    from services.job_ledger import record_job
    from services.report_service import claim_report_slot, release_report_slot
    if not is_krx_trading_day():
        record_job("daily_digest", "skipped", "KRX 비거래일")
        return
    date_str = datetime.now(_KST).strftime("%Y-%m-%d")
    if not claim_report_slot(date_str, "daily_digest"):
        logger.info("일일 요약 — 이미 다른 트리거가 선점함, 스킵")
        return
    try:
        from services.daily_digest import run_daily_job
        status, detail, sent = run_daily_job(wait=True)        # 스크리너가 느린 날엔 최대 10분 기다린다
        record_job("daily_digest", status, detail)
        if status == "fail" or sent is None:
            release_report_slot(date_str, "daily_digest")      # 무발송/실패면 수동 재실행이 가능하도록 슬롯을 돌려준다
    except Exception as e:
        logger.error("일일 요약 실패: %s", e)
        record_job("daily_digest", "fail", str(e))
        release_report_slot(date_str, "daily_digest")


def job_league_daily():
    """평일 18:05 — 가상 투자자 리그(스타일별 모의투자 8명 + 무작위 대조군) 일일 정산·다음 날 주문 기록 + 성적표 1통.

    2026-12-17 사용자 요청으로 추가. 스크리닝(17:00~17:30)·일일 요약(17:40) 이후에 돈다.
    엔진이 job_runs('league_daily')를 직접 기록하고, 발송은 claim 가드로 하루 1통만 나간다.
    """
    from services.job_ledger import record_job
    from services.report_service import claim_report_slot, release_report_slot
    if not is_krx_trading_day():
        record_job("league_daily", "skipped", "KRX 비거래일")
        return
    try:
        from services.league.engine import run_daily
        res = run_daily()
    except Exception as e:
        logger.error("가상 투자자 리그 실패: %s", e)
        record_job("league_daily", "fail", str(e))
        return
    if res.get("status") not in ("success",):
        return
    date_str = res["day"]
    if not claim_report_slot(date_str, "league_daily"):
        logger.info("리그 성적표 — 이미 발송됨, 스킵")
        return
    try:
        from clients.telegram_client import send_message
        from services.league.report import daily_report
        if not send_message(daily_report(date_str)):
            raise RuntimeError("텔레그램 발송 실패")
    except Exception as e:
        logger.error("리그 성적표 발송 실패: %s", e)
        record_job("branch:league_send", "fail", str(e))
        release_report_slot(date_str, "league_daily")


def job_universe_screen():
    """평일 17:00 — 코스피·코스닥 전 종목 스크리닝 스냅샷 기록 (무발송, LLM 없음).

    종목 발굴(discovery_agent)이 후보 풀로 쓰고, 쌓인 기록으로 '새로 켜진 신호'를 본다.
    """
    from services.job_ledger import record_job
    if not is_krx_trading_day():
        record_job("universe_screen", "skipped", "KRX 비거래일")
        return
    try:
        from services.universe_screener import run_daily_job
        status, detail = run_daily_job()
        record_job("universe_screen", status, detail)
    except Exception as e:
        logger.warning("전 종목 스크리닝 실패 (무시): %s", e)
        record_job("universe_screen", "fail", str(e))


def job_us_universe_screen():
    """평일 17:15 — 미국 전 종목 스크리닝 스냅샷 기록 (무발송, LLM 없음).

    17:15 KST는 미국장 마감 후라 직전 미국 거래일 종가 기준이다(미국 휴장일엔 같은 데이터가 반복될 뿐 해는 없다).
    """
    from services.job_ledger import record_job
    try:
        from services.us_universe_screener import run_daily_job
        status, detail = run_daily_job()
        record_job("us_universe_screen", status, detail)
    except Exception as e:
        logger.warning("미국 전 종목 스크리닝 실패 (무시): %s", e)
        record_job("us_universe_screen", "fail", str(e))


def job_daily_health():
    """매일 08:05 — 어제 예정 잡의 누락·실패 점검. 문제 있을 때만 경보."""
    from services.job_ledger import run_daily_health_check
    try:
        run_daily_health_check()
    except Exception as e:
        logger.error("헬스체크 실패: %s", e)


def job_rebound_screener():
    """매주 금요일 15:00 — 기술적·추세적 반등 스크리너 자동 발송.

    LLM을 쓰지 않아 비용은 0원이지만(2026-08-07 KIS TR_ID 버그 수정 후 정상화),
    매일 자동 발송하면 2026-07-06에 의도적으로 줄인 메시지 볼륨이 다시 늘어나므로
    사용자 선택으로 주 1회만 자동화(그 외엔 /rebound 온디맨드 계속 사용 가능).
    장중(09:00~15:30) 안에서 안정적인 15:00을 골라 장마감 직전 데이터 공백을 피한다.
    """
    from services.job_ledger import record_job
    from services.report_service import claim_report_slot, release_report_slot

    if not is_krx_trading_day():
        record_job("rebound_screener", "skipped", "KRX 비거래일")
        return

    date_str = datetime.now(_KST).strftime("%Y-%m-%d")
    if not claim_report_slot(date_str, "rebound_screener"):
        logger.info("반등 스크리너 — 이미 다른 트리거가 선점함, 스킵")
        return
    try:
        from agents.rebound_screener_agent import run_rebound_screen
        report = run_rebound_screen(send=True)
        from agents.rebound_screener_agent import DATA_FAIL_MARK
        if isinstance(report, str) and DATA_FAIL_MARK in report:
            # 사용자에겐 경고가 갔지만 대장엔 success로 남던 사각지대 — 데이터 수집 실패는 fail로 기록
            record_job("rebound_screener", "fail", "KIS 하락률 상위 데이터 수집 실패(빈 후보 풀)")
        else:
            record_job("rebound_screener", "success")
    except Exception as e:
        logger.error("반등 스크리너 실패: %s", e)
        record_job("rebound_screener", "fail", str(e))
        release_report_slot(date_str, "rebound_screener")


def job_discovery_weekly():
    """매주 화요일 19:00 — 탑다운 종목 발굴, 진짜 후보가 있을 때만 발송.

    discovery_agent(종목발굴)는 2026-07-06 신뢰성 회복 계획으로 자동 스케줄에서
    빠졌고, 재개 기준(stock_recommendations 8건+, 추적 4주+)이 CLAUDE.md에
    명문화돼 있다. 2026-08-07 기준 3건으로 그 기준은 아직 미달이지만, 사용자가
    트레이드오프를 인지한 상태에서 "완전 자동화는 아니고, 조건부(진짜 좋은
    종목일 때만) 발송이면 지금 재개해도 된다"고 명시적으로 승인 — 그래서
    무조건 매주 발송이 아니라 silent_if_empty=True로 빈 리포트는 억제한다.
    (원래 있던 실패 패턴 — 공허한 리포트 반복 발송 — 을 구조적으로 차단.)
    """
    from services.job_ledger import record_job
    from services.report_service import claim_report_slot, release_report_slot

    if not is_krx_trading_day():
        record_job("discovery_weekly", "skipped", "KRX 비거래일")
        return

    date_str = datetime.now(_KST).strftime("%Y-%m-%d")
    if not claim_report_slot(date_str, "discovery_weekly"):
        logger.info("종목 발굴(주간) — 이미 다른 트리거가 선점함, 스킵")
        return
    try:
        from agents.discovery_agent import run_discovery
        run_discovery(send=True, silent_if_empty=True)
        record_job("discovery_weekly", "success")
    except Exception as e:
        logger.error("종목 발굴(주간) 실패: %s", e)
        record_job("discovery_weekly", "fail", str(e))
        release_report_slot(date_str, "discovery_weekly")


def job_backtest_snapshot():
    """일요일 20:30 — 추천/실매매 백테스트 성과 스냅샷 기록 (무발송, 텔레그램·LLM 없음).

    StockBench식 정기 벤치마킹의 최소 버전. stock_recommendations이 아직 소량
    (2026-08 기준 3건, 전부 7/12)이라 지금 당장 통계적으로 유의미하진 않지만,
    데이터가 쌓일 때를 대비해 지금부터 시계열을 시작해두는 것 자체가 목적이다
    — [[project_value_reassessment_checkpoints]] 2차 체크포인트(2026-09-15)의
    "종료된 추천 5건+" 판정에 쓸 근거 데이터가 된다. 계산만 하고 job_runs.detail에
    남기므로 실패해도 브리핑에 영향 없다(무사고 원칙과 충돌 없음).
    """
    from services.job_ledger import record_job
    try:
        from services.backtest_service import get_recommendation_backtest, get_portfolio_performance
        rec = get_recommendation_backtest(days=20)
        perf = get_portfolio_performance()
        r_stats, p_stats = rec.get("stats", {}), perf.get("stats", {})
        detail = (
            f"추천백테스트 n={r_stats.get('valid', 0)}/{r_stats.get('total', 0)} "
            f"승률={r_stats.get('win_rate', 0)}% 평균수익={r_stats.get('avg_return', 0)}% | "
            f"실매매 n={p_stats.get('total_trades', 0)} 승률={p_stats.get('win_rate', 0)}%"
        )
        try:
            from services.decision_outcome_service import summarize_for_snapshot
            detail += " | " + summarize_for_snapshot()
        except Exception as _oe:
            logger.debug("결과채점 요약 실패 (무시): %s", _oe)
        try:
            from services.learning_loop import run_weekly
            detail += " | " + run_weekly()
        except Exception as _le:
            logger.warning("학습 고리 실패 (무시): %s", _le)
            detail += f" | 학습고리 실패: {str(_le)[:80]}"
        logger.info("[백테스트 스냅샷] %s", detail)
        record_job("backtest_snapshot", "success", detail)
    except Exception as e:
        logger.warning("백테스트 스냅샷 실패 (무시): %s", e)
        record_job("backtest_snapshot", "fail", str(e))


def _parse_time(time_str: str) -> tuple[int, int]:
    h, m = time_str.split(":")
    return int(h), int(m)


def setup_jobs():
    """정기 브리핑 스케줄 등록.

    PRE:   월·수·금 08:20 (주 3회)
    CLOSE: 금      16:30 (주 1회 — 주간 마감 랩업)

    장기 투자자에게 매일 브리핑은 정보 과잉이다. 화·목 장전과 월~목 장마감은
    자동 발송하지 않는다. 이상 신호는 15분 모니터(조건부)가 처리한다.
    """
    pre_h, pre_m = _parse_time(SCHEDULE_PRE_MARKET)
    scheduler.add_job(
        job_pre_market,
        CronTrigger(day_of_week="mon,wed,fri", hour=pre_h, minute=pre_m, timezone=TIMEZONE_STR),
        id=RUN_TYPE_PRE,
        name=f"[{SCHEDULE_PRE_MARKET} 월·수·금] {RUN_TYPE_PRE}",
        misfire_grace_time=300,
        coalesce=True,
    )
    console.print(f"  [cyan]⏰ {SCHEDULE_PRE_MARKET} 월·수·금[/cyan] {RUN_TYPE_PRE}")

    close_h, close_m = _parse_time(SCHEDULE_CLOSE)
    scheduler.add_job(
        job_close,
        CronTrigger(day_of_week="fri", hour=close_h, minute=close_m, timezone=TIMEZONE_STR),
        id=RUN_TYPE_CLOSE,
        name=f"[{SCHEDULE_CLOSE} 금] {RUN_TYPE_CLOSE}",
        misfire_grace_time=300,
        coalesce=True,
    )
    console.print(f"  [cyan]⏰ {SCHEDULE_CLOSE} 금[/cyan] {RUN_TYPE_CLOSE}")

    # 시장 모니터(실시간+긴급 통합): 장중 9:00-15:30, 15분마다
    # 워치리스트·포지션·추적종목 + KOSPI급락·VIX·환율·지정학 뉴스를 한 번에 체크
    scheduler.add_job(
        job_market_monitor,
        CronTrigger(
            day_of_week="mon-fri",
            hour="9-15",
            minute="*/15",
            timezone=TIMEZONE_STR,
        ),
        id="market_monitor",
        name="[15분] 시장 모니터 (실시간+긴급 통합 — 수급·지수·포지션·섹터 이상 감지)",
        misfire_grace_time=120,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 09:00-15:30 매 15분[/cyan] 시장 모니터 (실시간+긴급 통합)")

    # 월간 투자관: 매월 첫째 주 월요일 19:00 (job 내부에서 날짜 재확인)
    scheduler.add_job(
        job_monthly_thesis,
        CronTrigger(day_of_week="mon", hour=19, minute=0, timezone=TIMEZONE_STR),
        id="monthly_thesis",
        name="[월1월 19:00] 월간 투자관 수립",
        misfire_grace_time=3600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 매월 첫째 월요일 19:00[/cyan] 월간 투자관 수립")

    # 주간 추천 브리핑: 매주 일요일 20:00 — 국내 중기 + 미국 통합 1통
    # (귀인·적중률·전략·발굴·장기분석은 데이터 축적 전까지 일시 중단 — 상단 주석 참조)
    scheduler.add_job(
        job_weekly_picks,
        CronTrigger(day_of_week="sun", hour=20, minute=0, timezone=TIMEZONE_STR),
        id="weekly_picks",
        name="[일 20:00] 주간 추천 브리핑 (국내 중기 + 미국 통합)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 매주 일요일 20:00[/cyan] 주간 추천 브리핑 (국내+미국 1통)")

    # NAV 기록: 평일 16:10 (장마감 후 10분)
    scheduler.add_job(
        job_daily_nav,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=10, timezone=TIMEZONE_STR),
        id="daily_nav",
        name="[16:10] 포트폴리오 NAV 자동 기록",
        misfire_grace_time=600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 16:10[/cyan] 포트폴리오 NAV 자동 기록")

    # 성과 추적: 평일 16:20 (NAV 기록 후)
    scheduler.add_job(
        job_daily_tracker,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=20, timezone=TIMEZONE_STR),
        id="daily_tracker",
        name="[16:20] AI 추천 종목 성과 추적 + 시장 예측 검증",
        misfire_grace_time=600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 16:20[/cyan] AI 추천 성과 추적 + 예측 검증")

    # DART 공시 사건: 평일 16:50 — 전 종목 스크리너(17:00)의 입력
    scheduler.add_job(
        job_dart_events,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=50, timezone=TIMEZONE_STR),
        id="dart_events",
        name="[16:50] 시장 전체 DART 공시 사건 수집 (무발송)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 16:50[/cyan] DART 공시 사건 수집 (무발송)")

    # 전 종목 스크리닝: 평일 17:00 — 무발송 스냅샷 기록 (종목 발굴의 후보 풀 + 신호 추세용)
    scheduler.add_job(
        job_universe_screen,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone=TIMEZONE_STR),
        id="universe_screen",
        name="[17:00] 한국 전 종목 스크리닝 스냅샷 (무발송)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 17:00[/cyan] 전 종목 스크리닝 스냅샷 (무발송)")

    scheduler.add_job(
        job_us_universe_screen,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=15, timezone=TIMEZONE_STR),
        id="us_universe_screen",
        name="[17:15] 미국 전 종목 스크리닝 스냅샷 (무발송, 약 14분 소요)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 17:15[/cyan] 미국 전 종목 스크리닝 스냅샷 (무발송)")

    scheduler.add_job(
        job_holdings_disclosure,
        CronTrigger(day_of_week="mon-fri", hour="9-18", minute="5,35", timezone=TIMEZONE_STR),
        id="holdings_disclosure",
        name="[장중 30분] 보유 종목 새 공시 즉시 알림 (해당 없으면 무발송)",
        misfire_grace_time=600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 09~18시 30분마다[/cyan] 보유 종목 공시 즉시 알림")

    scheduler.add_job(
        job_daily_digest,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=40, timezone=TIMEZONE_STR),
        id="daily_digest",
        name="[17:40] 오늘의 발굴·공시 요약 (코드 생성, 내용 없으면 무발송)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 17:40[/cyan] 오늘의 발굴·공시 요약 (LLM 없음)")

    scheduler.add_job(
        job_league_daily,
        CronTrigger(day_of_week="mon-fri", hour=18, minute=5, timezone=TIMEZONE_STR),
        id="league_daily",
        name="[18:05] 가상 투자자 리그 정산·성적표",
        misfire_grace_time=3600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 평일 18:05[/cyan] 가상 투자자 리그 정산·성적표 (모의 장부)")

    # 일일 헬스체크: 매일 08:05 — 어제 예정 잡 누락·실패 감지 (문제 있을 때만 경보)
    scheduler.add_job(
        job_daily_health,
        CronTrigger(hour=8, minute=5, timezone=TIMEZONE_STR),
        id="daily_health",
        name="[08:05] 일일 헬스체크 — 어제 잡 누락·실패 감지",
        misfire_grace_time=3600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 매일 08:05[/cyan] 일일 헬스체크 (조용한 실패 감지)")

    # 반등 스크리너: 금요일 15:00 — 주 1회 자동 발송 (LLM 미사용, 그 외엔 /rebound 온디맨드)
    scheduler.add_job(
        job_rebound_screener,
        CronTrigger(day_of_week="fri", hour=15, minute=0, timezone=TIMEZONE_STR),
        id="rebound_screener",
        name="[금 15:00] 반등 스크리너 자동 발송 (LLM 미사용)",
        misfire_grace_time=600,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 금 15:00[/cyan] 반등 스크리너 (기술적/추세적, 주 1회 자동)")

    # 종목 발굴: 화요일 19:00 — 주 1회 자동 실행, 진짜 후보 있을 때만 발송
    # (2026-08-07 사용자 승인 하 조건부 재개 — job_discovery_weekly 문서 참조)
    scheduler.add_job(
        job_discovery_weekly,
        CronTrigger(day_of_week="tue", hour=19, minute=0, timezone=TIMEZONE_STR),
        id="discovery_weekly",
        name="[화 19:00] 종목 발굴 (조건부 발송 — 후보 있을 때만)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 화 19:00[/cyan] 종목 발굴 (조건부 발송, 후보 있을 때만)")

    # 백테스트 스냅샷: 일요일 20:30 — 주간 추천 발송(20:00) 후, 추천/실매매 성과
    # 시계열을 무발송으로 기록 (StockBench식 정기 백테스트, B그룹 항목)
    scheduler.add_job(
        job_backtest_snapshot,
        CronTrigger(day_of_week="sun", hour=20, minute=30, timezone=TIMEZONE_STR),
        id="backtest_snapshot",
        name="[일 20:30] 백테스트 스냅샷 기록 (무발송, 데이터 축적)",
        misfire_grace_time=1800,
        coalesce=True,
    )
    console.print("  [cyan]⏰ 매주 일요일 20:30[/cyan] 백테스트 스냅샷 기록 (무발송)")

    # 1회성 배포 후 사후 점검 (날짜 지정). 재시작으로 지나간 시각이어도 6시간 안이면 즉시 실행(misfire).
    try:
        from datetime import datetime as _dt
        _run_at = _dt.strptime(POST_DEPLOY_CHECK_DATE + " 09:00", "%Y-%m-%d %H:%M").replace(
            tzinfo=ZoneInfo("Asia/Seoul"))
        if _dt.now(ZoneInfo("Asia/Seoul")) < _run_at.replace(hour=15):
            scheduler.add_job(
                job_post_deploy_check, "date", run_date=_run_at,
                id="post_deploy_check", name="[1회] 배포 후 사후 점검 리포트",
                misfire_grace_time=6 * 3600, coalesce=True,
            )
            console.print(f"  [cyan]⏰ {POST_DEPLOY_CHECK_DATE} 09:00[/cyan] 배포 후 사후 점검 (1회성)")
        _run2 = _dt.strptime(POST_DEPLOY_RESULT_DATE + " 09:00", "%Y-%m-%d %H:%M").replace(
            tzinfo=ZoneInfo("Asia/Seoul"))
        if _dt.now(ZoneInfo("Asia/Seoul")) < _run2.replace(hour=15):
            scheduler.add_job(
                job_post_deploy_result, "date", run_date=_run2,
                id="post_deploy_result", name="[1회] 수요일 결과 점검 리포트",
                misfire_grace_time=6 * 3600, coalesce=True,
            )
            console.print(f"  [cyan]⏰ {POST_DEPLOY_RESULT_DATE} 09:00[/cyan] 수요일 결과 점검 (1회성)")
    except Exception as e:
        logger.warning("사후 점검 등록 실패 (무시): %s", e)


def shutdown(signum, frame):
    console.print("\n[yellow]스케줄러 종료 중...[/yellow]")
    scheduler.shutdown(wait=False)
    sys.exit(0)


def _recover_missed_briefings():
    """스케줄러 재시작 후 당일 미발송 브리핑 복구.

    정상 시간 윈도우보다 넓은 복구 윈도우를 사용하여
    컨테이너 재시작으로 인한 누락을 자동으로 보정.
    """
    if not is_krx_trading_day():
        return

    now = datetime.now(_KST)
    cur_min = now.hour * 60 + now.minute

    weekday = now.weekday()  # 0=Mon … 4=Fri

    # (run_type, 예약분, 복구마감분, 허용요일집합)
    _RECOVERY: list[tuple[str, int, int, set[int]]] = [
        (RUN_TYPE_PRE,   8 * 60 + 20, 11 * 60, {0, 2, 4}),  # 월·수·금 08:20 → 마감 11:00
        (RUN_TYPE_CLOSE, 16 * 60 + 30, 20 * 60, {4}),        # 금      16:30 → 마감 20:00
    ]

    for run_type, sched_min, deadline_min, allowed_days in _RECOVERY:
        if weekday not in allowed_days:
            continue  # 오늘은 이 run_type 발송일 아님
        if cur_min < sched_min:
            continue  # 아직 예약 시간 전
        if cur_min > deadline_min:
            continue  # 복구 마감 초과
        if _already_sent_today(run_type):
            continue  # 이미 발송됨

        logger.warning(
            "🔄 [복구] %s 브리핑 누락 감지 — 지금 바로 실행 (예약 %02d:%02d, 현재 %02d:%02d)",
            run_type, sched_min // 60, sched_min % 60, now.hour, now.minute,
        )
        threading.Thread(
            target=_run_safe, args=(run_type,), name=f"recover-{run_type}", daemon=True
        ).start()


def _recover_missed_daily_health(now: datetime = None) -> None:
    """스케줄러 재시작이 08:05 헬스체크 시각을 덮치면 즉시 대신 실행.

    daily_health는 _recover_missed_briefings()의 복구 대상(pre_market/close_market)에
    없어 컨테이너 재시작이 그 시각과 겹치면 조용히 증발했다 — 정작 "조용한 실패"를
    잡으려고 만든 헬스체크 자신이 조용히 실패한 사례 (2026-08-07 발견, 2026-07-25~
    08-06 2주간 미실행). 장 개장 여부와 무관하게 매일 돌아야 하므로 거래일 체크 없음.
    """
    now = now or datetime.now(_KST)
    if now.hour * 60 + now.minute < 8 * 60 + 5:
        return  # 아직 예정 시각 전
    from services.job_ledger import has_trace_today
    if has_trace_today("daily_health"):
        return
    logger.warning("🔄 [복구] daily_health 헬스체크 누락 감지 — 지금 바로 실행")
    threading.Thread(target=job_daily_health, name="recover-daily_health", daemon=True).start()


def main():
    # 환경변수 검증
    missing = validate_env()
    if missing:
        console.print(f"[red]❌ 누락된 환경변수: {', '.join(missing)}[/red]")
        sys.exit(1)

    # DB 초기화
    try:
        from db.database import init_db
        init_db()
    except Exception as e:
        logger.warning("DB 초기화 경고: %s", e)

    console.print("[bold cyan]📅 AI Investment Research Scheduler 시작[/bold cyan]")
    console.print(f"[cyan]타임존: {TIMEZONE_STR}[/cyan]")
    console.print("\n등록된 스케줄 (평일 Mon-Fri):")

    setup_jobs()

    # 재시작으로 인한 당일 미발송 브리핑 복구
    try:
        _recover_missed_briefings()
    except Exception as e:
        logger.warning("복구 실행 오류 (무시): %s", e)

    # 재시작으로 인한 당일 미실행 헬스체크 복구
    try:
        _recover_missed_daily_health()
    except Exception as e:
        logger.warning("헬스체크 복구 실행 오류 (무시): %s", e)

    # 텔레그램 봇을 백그라운드 스레드로 함께 시작
    try:
        from clients.telegram_bot import run_bot
        bot_thread = threading.Thread(target=run_bot, name="telegram-bot", daemon=True)
        bot_thread.start()
        console.print("[green]✅ 텔레그램 봇 시작 (백그라운드)[/green]")
    except Exception as e:
        logger.warning("텔레그램 봇 시작 실패 (스케줄러는 계속 실행): %s", e)

    # Graceful shutdown
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    console.print("\n[green]✅ 스케줄러 실행 중... (Ctrl+C로 종료)[/green]")
    scheduler.start()


if __name__ == "__main__":
    main()
