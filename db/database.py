"""
db/database.py — 중앙 데이터베이스 레이어

DATABASE_URL 환경변수:
  설정 시  → Neon PostgreSQL (운영)
  미설정 시 → SQLite 로컬 (개발)

사용법:
  from db.database import get_conn
  from sqlalchemy import text

  with get_conn() as conn:
      rows = conn.execute(text("SELECT ..."), {"param": value}).fetchall()
"""
import contextlib
import logging
import os
from pathlib import Path

from sqlalchemy import (
    Column, Float, Integer, MetaData, String, Table, Text, UniqueConstraint,
    create_engine, text,
)

logger = logging.getLogger(__name__)

# ── 엔진 ──────────────────────────────────────────────────────────

def _load_project_env(env_path: Path = None) -> None:
    """프로젝트 루트 .env를 DB 레이어가 직접 로드한다 (이미 설정된 환경변수 우선).

    진입점(main.py 등)의 load_dotenv()에 의존하면 ad-hoc 스크립트·다른 CWD에서
    실행 시 DATABASE_URL을 못 읽고 조용히 SQLite로 폴백한다 — 2026-07-03,
    2026-07-06 포트폴리오 데이터 유실의 근본 원인. 여기서 자체 로드해 차단한다.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_path = env_path or Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)


_load_project_env()
_DATABASE_URL = os.getenv("DATABASE_URL", "")


def _make_sqlite() -> "Engine":
    db_path = Path(__file__).parent.parent / "data" / "database.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    logger.info("[DB] SQLite 로컬: %s", db_path)
    # StaticPool은 커넥션 풀 전체가 sqlite3 커넥션 객체 단 하나를 공유한다 —
    # :memory: DB의 상태를 여러 논리 커넥션 간에 유지하려는 용도인데, 여기는
    # 파일 기반 DB라 애초에 불필요했다. 게다가 LangGraph 병렬 브랜치처럼 여러
    # 스레드가 진짜로 동시에(같은 순간) 그 하나의 커넥션에 쓰기를 시도하면
    # "sqlite3.InterfaceError: bad parameter or other API misuse"가 난다
    # (2026-08 발견 — job_runs 브랜치 기록 테스트에서 재현). 기본 풀을 쓰면
    # 스레드마다 파일에 대한 독립된 커넥션을 받아 이 경합이 사라진다.
    return create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )


def _make_engine(database_url: str = None) -> "Engine":
    url = _DATABASE_URL if database_url is None else database_url

    # 테스트·오프라인 개발용 명시적 SQLite (조용한 폴백과 달리 의도된 선택)
    if os.getenv("DB_FORCE_SQLITE") == "1":
        logger.info("[DB] DB_FORCE_SQLITE=1 — 의도적 SQLite 사용 (테스트/오프라인)")
        return _make_sqlite()

    if url:
        # Neon / Heroku: postgres:// → postgresql://
        url = url.replace("postgres://", "postgresql://", 1)
        # 드라이버 스킴 정규화: Neon 콘솔이 psycopg(v3, "+psycopg") 연결문자열을 줄 때가
        # 있는데 requirements.txt엔 psycopg2-binary(v2)만 있어 즉시 "No module named
        # 'psycopg'"로 SQLite 폴백 → 보유종목 0건 오판 (2026-09-29 사고). 항상 설치돼
        # 있는 psycopg2로 강제한다. ⚠️ 순수 "postgresql://"로 두면 안 된다:
        # SQLAlchemy 2.1부터 기본 드라이버가 psycopg(v3)로 바뀌어(requirements가
        # sqlalchemy>=2.0.0이라 GH Actions·Render 재빌드 시 2.1.x가 깔림) 같은 오류가
        # 재발한다 (2026-09-29 밤 GH 백업 실행에서 확인). 드라이버를 명시한다.
        scheme, _, rest = url.partition("://")
        if scheme.startswith("postgresql"):
            url = f"postgresql+psycopg2://{rest}"
        logger.info("[DB] PostgreSQL 연결 시도: %s", url[:40] + "...")
        try:
            engine = create_engine(
                url,
                pool_pre_ping=True,
                pool_size=3,
                max_overflow=7,
                connect_args={"connect_timeout": 10},
            )
            # 실제 연결 테스트
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("[DB] PostgreSQL 연결 성공")
            return engine
        except Exception as e:
            # 조용한 폴백 금지 — 운영에서 SQLite로 넘어가면 재시작마다 데이터가 증발한다.
            # (포트폴리오·투자관·성과 추적 전부 소실) 반드시 크게 알리고 넘어간다.
            logger.critical(
                "[DB] ⚠️ PostgreSQL 연결 실패 → 임시 SQLite로 전환. "
                "저장 데이터는 재시작 시 소실됩니다. DATABASE_URL 즉시 점검 필요: %s", e
            )
            _alert_db_fallback(f"PostgreSQL 연결 실패: {str(e)[:200]}")
            return _make_sqlite()

    # DATABASE_URL 자체가 없는 경우 — 과거엔 무경고 폴백이라 유실을 아무도 몰랐다.
    # (.env 자동 로드 후에도 없다면 배포 환경의 시크릿 주입 누락 가능성이 크다)
    logger.critical(
        "[DB] ⚠️ DATABASE_URL 미설정 → SQLite 폴백. 운영 경로라면 데이터가 유실된다. "
        "테스트/오프라인 개발은 DB_FORCE_SQLITE=1로 명시하라."
    )
    _alert_db_fallback("DATABASE_URL 미설정 (환경변수·시크릿 주입 누락 가능성)")
    return _make_sqlite()


def _alert_db_fallback(detail: str) -> None:
    """PostgreSQL 폴백 발생을 텔레그램으로 즉시 통보 (실패해도 부팅은 계속)."""
    try:
        import requests
        token   = os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        if not token or not chat_id:
            return
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": (
                    "🚨 [시스템] 운영 DB(PostgreSQL) 미연결 — 임시 SQLite로 동작 중\n\n"
                    "포트폴리오·투자관·성과 기록이 재시작 시 소실됩니다.\n"
                    "Neon 프로젝트 상태와 Render/GitHub Actions의 DATABASE_URL을 즉시 확인하세요.\n\n"
                    f"원인: {detail}"
                ),
            },
            timeout=10,
        )
    except Exception:
        pass  # 알림 실패가 부팅을 막으면 안 됨


engine = _make_engine()
metadata = MetaData()


def is_postgres() -> bool:
    """현재 엔진이 운영 PostgreSQL인지. 수동 반영 스크립트는 쓰기 전 이걸로 확인하라."""
    return engine.dialect.name == "postgresql"

# ── 테이블 정의 ────────────────────────────────────────────────────

reports = Table("reports", metadata,
    Column("id",               Integer, primary_key=True, autoincrement=True),
    Column("date",             Text,    nullable=False),
    Column("run_type",         Text,    nullable=False),
    Column("ceo_report",       Text),
    Column("candidates",       Text),
    Column("sector_scores",    Text),
    Column("market_direction", Text),
    Column("created_at",       Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# 브리핑 파이프라인 중복 실행 방지용 원자적 선점 테이블.
# 스케줄러 cron · 웹 대시보드 수동실행 · 재시작 복구 스레드 등 여러 경로가
# 같은 (date, run_type) 브리핑을 동시에 시작하려 할 때, UNIQUE 제약으로
# 단 하나만 통과시킨다 (reports 테이블 INSERT는 파이프라인 끝에서야 일어나
# 그 전까지는 중복 트리거를 막지 못했음 — 2026-06-24 중복발송 원인).
report_claims = Table("report_claims", metadata,
    Column("date",       Text, nullable=False),
    Column("run_type",   Text, nullable=False),
    Column("claimed_at", Text, server_default=text("CURRENT_TIMESTAMP")),
    UniqueConstraint("date", "run_type", name="uq_report_claims_date_run_type"),
)

# 메인 텔레그램 브리핑은 짧은 결론(헤드라인+액션)만 담는다 — 글로벌 시장 서사,
# 전문가·텔레그램 채널 시각, 종목별 기술적·수급 분석처럼 압축 과정에서 잘려나가는
# 내용은 여기에 보존해 /insight 명령어·대시보드에서 조회한다 (2026-06-24).
deep_reports = Table("deep_reports", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("run_type",   Text,    nullable=False),
    Column("content",    Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

reviews = Table("reviews", metadata,
    Column("id",             Integer, primary_key=True, autoincrement=True),
    Column("date",           Text,    nullable=False),
    Column("review_content", Text),
    Column("created_at",     Text,    server_default=text("CURRENT_TIMESTAMP")),
)

midterm_reports = Table("midterm_reports", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("report",     Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

longterm_reports = Table("longterm_reports", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("report",     Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

stock_recommendations = Table("stock_recommendations", metadata,
    Column("id",           Integer, primary_key=True, autoincrement=True),
    Column("date",         Text,    nullable=False),
    Column("code",         Text,    nullable=False),
    Column("name",         Text,    nullable=False),
    Column("entry_price",  Float),
    Column("stop_price",   Float),
    Column("target_price", Float),
    Column("rationale",    Text),
    Column("close_price",  Float),
    Column("return_pct",   Float),
    Column("result",       Text),
    Column("conviction",   Text),   # CEO 확신도(high/medium/low) — 확신도 보정용 (2026-10-13)
    Column("parent_version", Text), # 추천을 낸 모회사 로직 버전(settings.PARENT_VERSION, 2026-12-23)
    Column("created_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
)

foreign_buy_history = Table("foreign_buy_history", metadata,
    Column("date",   Text,  primary_key=True),
    Column("code",   Text,  primary_key=True),
    Column("name",   Text),
    Column("amount", Float),
)

portfolio_positions = Table("portfolio_positions", metadata,
    Column("id",           Integer, primary_key=True, autoincrement=True),
    Column("code",         Text,    nullable=False),
    Column("name",         Text,    nullable=False),
    Column("quantity",     Integer, nullable=False, default=0),
    Column("avg_price",    Float,   nullable=False),
    Column("entry_date",   Text),
    Column("timeframe",    Text,    default="short"),
    Column("sector",       Text),
    Column("target_price", Float),
    Column("stop_price",   Float),
    Column("memo",         Text),
    Column("status",       Text,    default="holding"),
    Column("created_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
    Column("updated_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
)

portfolio_history = Table("portfolio_history", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("code",       Text,    nullable=False),
    Column("name",       Text,    nullable=False),
    Column("quantity",   Integer),
    Column("avg_price",  Float),
    Column("exit_price", Float),
    Column("exit_date",  Text),
    Column("return_pct", Float),
    Column("timeframe",  Text),
    Column("memo",       Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

watchlist_items = Table("watchlist_items", metadata,
    Column("id",            Integer, primary_key=True, autoincrement=True),
    Column("code",          Text,    nullable=False, unique=True),
    Column("name",          Text,    nullable=False),
    Column("target_entry",  Float),
    Column("timeframe",     Text,    default="short"),
    Column("reason",        Text),
    Column("trigger_type",  Text,    default="price_below"),
    Column("trigger_value", Float),
    Column("priority",      Text,    default="normal"),
    Column("status",        Text,    default="active"),
    Column("added_date",    Text),
    Column("created_at",    Text,    server_default=text("CURRENT_TIMESTAMP")),
)

dart_sent_alerts = Table("dart_sent_alerts", metadata,
    Column("rcept_no",  Text, primary_key=True),
    Column("corp_name", Text),
    Column("report_nm", Text),
    Column("date",      Text),
    Column("sent_at",   Text, server_default=text("CURRENT_TIMESTAMP")),
)

bigfigure_alert_log = Table("bigfigure_alert_log", metadata,
    Column("date",    Text, primary_key=True),
    Column("sent_at", Text, server_default=text("CURRENT_TIMESTAMP")),
)

price_alert_log = Table("price_alert_log", metadata,
    Column("date",    Text, primary_key=True),
    Column("code",    Text, primary_key=True),
    Column("type",    Text, primary_key=True),
    Column("sent_at", Text, server_default=text("CURRENT_TIMESTAMP")),
)

# 장중 KOSPI 등락률 변동 추적 — 급반전(트렌드 역전) 감지용 (긴급모니터 5분마다 갱신)
intraday_extremes = Table("intraday_extremes", metadata,
    Column("date",             Text,    primary_key=True),
    Column("min_kospi_chg",    Float),
    Column("max_kospi_chg",    Float),
    Column("reversal_alerted", Integer, default=0),
    Column("updated_at",       Text,    server_default=text("CURRENT_TIMESTAMP")),
)

alert_notifications = Table("alert_notifications", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("alert_type", Text,    nullable=False),  # entry / stop / target / volume / golden_cross
    Column("code",       Text,    nullable=False),
    Column("name",       Text),
    Column("message",    Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

us_invest_recommendations = Table("us_invest_recommendations", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("category",   Text,    nullable=False),
    Column("ticker",     Text,    nullable=False),
    Column("name",       Text),
    Column("price",      Float),
    Column("change_1w",  Float),
    Column("change_1m",  Float),
    Column("score",      Float),
    Column("rationale",  Text),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# ── 데이터 축적 테이블 ──────────────────────────────────────────────

market_snapshots = Table("market_snapshots", metadata,
    Column("id",          Integer, primary_key=True, autoincrement=True),
    Column("date",        Text,    nullable=False),
    Column("run_type",    Text,    nullable=False),
    Column("kospi",       Float),
    Column("kospi_chg",   Float),
    Column("kosdaq",      Float),
    Column("kosdaq_chg",  Float),
    Column("usd_krw",     Float),
    Column("vix",         Float),
    Column("oil_wti",     Float),
    Column("gold",        Float),
    Column("us10y",       Float),
    Column("sp500_fut",   Float),
    Column("sp500_chg",   Float),
    Column("nasdaq_fut",  Float),
    Column("nasdaq_chg",  Float),
    Column("created_at",  Text,    server_default=text("CURRENT_TIMESTAMP")),
)

investment_thesis = Table("investment_thesis", metadata,
    Column("id",              Integer, primary_key=True, autoincrement=True),
    Column("date",            Text,    nullable=False),   # YYYY-MM-DD
    Column("cycle_stage",     Text),   # 경기 사이클: 초기확장/중기확장/후기확장/수축
    Column("macro_regime",    Text),   # RISK-ON / RISK-OFF / NEUTRAL
    Column("outlook_6m",      Text),   # 6개월 전망 요약
    Column("outlook_12m",     Text),   # 12개월 전망 요약
    Column("sector_overweight",  Text),  # 비중 확대 섹터 (JSON 리스트)
    Column("sector_underweight", Text),  # 비중 축소 섹터 (JSON 리스트)
    Column("conviction_ideas",   Text),  # 핵심 확신 아이디어 (JSON)
    Column("bull_scenario",   Text),   # 강세 시나리오 + 확률
    Column("base_scenario",   Text),   # 기본 시나리오 + 확률
    Column("bear_scenario",   Text),   # 약세 시나리오 + 확률
    Column("invalidation",    Text),   # 투자 근거 무효 조건
    Column("full_report",     Text),   # 전체 리포트 원문
    Column("ceo_summary",     Text),   # CEO 일일 주입용 압축 요약 (~600자)
    Column("created_at",      Text,    server_default=text("CURRENT_TIMESTAMP")),
)

strategy_reports = Table("strategy_reports", metadata,
    Column("id",           Integer, primary_key=True, autoincrement=True),
    Column("date",         Text,    nullable=False),   # 실행 날짜 (YYYY-MM-DD)
    Column("report_type",  Text,    default="weekly"), # weekly / longterm
    Column("report",       Text),                      # 전체 전략 리포트
    Column("ceo_summary",  Text),                      # CEO 일일 브리핑 주입용 압축 요약 (~500자)
    Column("created_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
)

intelligence_archive = Table("intelligence_archive", metadata,
    Column("id",          Integer, primary_key=True, autoincrement=True),
    Column("date",        Text,    nullable=False),
    Column("run_type",    Text,    nullable=False),
    Column("source_type", Text),   # blog / telegram / global / securities
    Column("summary",     Text),   # 핵심 인사이트 요약 텍스트
    Column("sentiment",   Text),   # 강세 / 약세 / 중립
    Column("key_themes",  Text),   # 쉼표 구분 키워드
    Column("created_at",  Text,    server_default=text("CURRENT_TIMESTAMP")),
)

attribution_log = Table("attribution_log", metadata,
    Column("id",            Integer, primary_key=True, autoincrement=True),
    Column("week_end",      Text,    nullable=False),  # 분석 기준 주 마지막날 (YYYY-MM-DD)
    Column("macro_score",   Float),  # 매크로 판단 정확도 점수 (0~10)
    Column("sector_score",  Float),  # 섹터 선택 점수
    Column("stock_score",   Float),  # 종목 선택 점수
    Column("timing_score",  Float),  # 타이밍 점수
    Column("thesis_score",  Float),  # 투자관 부합도 점수
    Column("total_score",   Float),  # 종합 점수
    Column("key_learnings", Text),   # 핵심 교훈 (다음 투자에 반영할 내용)
    Column("full_report",   Text),   # 전체 귀인 분석 리포트
    Column("created_at",    Text,    server_default=text("CURRENT_TIMESTAMP")),
)

portfolio_nav = Table("portfolio_nav", metadata,
    Column("id",            Integer, primary_key=True, autoincrement=True),
    Column("date",          Text,    nullable=False, unique=True),  # YYYY-MM-DD
    Column("total_value",   Float),   # 포트폴리오 총 평가금액 (원)
    Column("total_cost",    Float),   # 포트폴리오 총 매입금액 (원)
    Column("total_pnl",     Float),   # 총 손익금액 (원)
    Column("total_pnl_pct", Float),   # 총 손익률 (%)
    Column("kospi_close",   Float),   # 당일 KOSPI 종가
    Column("kospi_pct_ytd", Float),   # KOSPI 연초 대비 등락률 (%)
    Column("nav_pct_ytd",   Float),   # 포트폴리오 연초 대비 등락률 (%)
    Column("alpha_ytd",     Float),   # 초과수익률 = nav_pct_ytd - kospi_pct_ytd
    Column("position_count",Integer), # 보유 종목 수
    Column("created_at",    Text,     server_default=text("CURRENT_TIMESTAMP")),
)

order_history = Table("order_history", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
    Column("code",       Text,    nullable=False),
    Column("name",       Text),
    Column("side",       Text,    nullable=False),   # buy | sell
    Column("qty",        Integer, nullable=False),
    Column("price",      Integer, nullable=False),
    Column("amount",     Integer),                   # qty * price
    Column("order_no",   Text),                      # KIS 주문번호
    Column("mode",       Text),                      # 실계좌 | 모의계좌
    Column("success",    Integer, default=0),        # 1=성공, 0=실패
    Column("message",    Text),
    Column("memo",       Text),
    Column("rec_id",     Integer),                   # stock_recommendations.id 참조 (자동실행 추적)
)

# 스케줄 잡 실행 대장 — "조용한 실패"(잡이 아예 안 돌았는데 아무도 모름) 감지용.
# 매일 아침 헬스체크가 전날 예정 잡의 기록 유무를 대조해 누락·실패를 경보한다.
job_runs = Table("job_runs", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),   # YYYY-MM-DD (KST)
    Column("job_name",   Text,    nullable=False),   # daily_nav, weekly_strategy ...
    Column("status",     Text,    nullable=False),   # success | fail | skipped | empty(실행됐으나 산출 0건)
    Column("detail",     Text),                      # 실패 사유·스킵 사유
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# ── 시스템 설정 (DB 기반, 프로세스 간 공유) ───────────────────────
system_settings = Table("system_settings", metadata,
    Column("key",        Text, primary_key=True),   # 설정 키
    Column("value",      Text, nullable=False),     # 설정 값
    Column("updated_at", Text, server_default=text("CURRENT_TIMESTAMP")),
)

# ── 자동 실행 일시 중단 플래그 ─────────────────────────────────────
auto_execute_pause = Table("auto_execute_pause", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("reason",     Text),
    Column("pause_until",Text),   # YYYY-MM-DD HH:MM:SS
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# ── AI 성과 추적 테이블 ────────────────────────────────────────────

recommendation_tracking = Table("recommendation_tracking", metadata,
    Column("id",           Integer, primary_key=True, autoincrement=True),
    Column("rec_id",       Integer, nullable=False),   # stock_recommendations.id 참조
    Column("date",         Text,    nullable=False),   # 추적 날짜 (YYYY-MM-DD)
    Column("code",         Text,    nullable=False),
    Column("name",         Text),
    Column("rec_date",     Text,    nullable=False),   # 최초 추천 날짜
    Column("entry_price",  Float),                     # 추천 당시 진입가
    Column("stop_price",   Float),                     # 손절가
    Column("target_price", Float),                     # 목표가
    Column("current_price",Float),                     # 당일 종가
    Column("return_pct",   Float),                     # 추천일 대비 수익률 (%)
    Column("max_return",   Float),                     # 추적 기간 최고 수익률
    Column("min_return",   Float),                     # 추적 기간 최저 수익률
    Column("days_held",    Integer),                   # 추천일로부터 경과 영업일
    Column("status",       Text,    default="tracking"),  # tracking / target_hit / stop_hit / expired
    Column("created_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
)

market_predictions = Table("market_predictions", metadata,
    Column("id",              Integer, primary_key=True, autoincrement=True),
    Column("date",            Text,    nullable=False),   # 예측 날짜 (YYYY-MM-DD)
    Column("run_type",        Text,    nullable=False),   # pre_market / close_market
    Column("predicted_dir",   Text),                      # 상승 / 하락 / 중립 (CEO 예측)
    Column("predicted_prob",  Float),                     # 예측 확률 (%) — "상승 75%"에서 파싱
    Column("actual_kospi",    Float),                     # 실제 KOSPI 등락률 (%)
    Column("actual_dir",      Text),                      # 실제 방향 (상승/하락/중립)
    Column("correct",         Integer),                   # 1=적중, 0=실패, NULL=미검증
    Column("sector_pred",     Text),                      # 예측 주도 섹터
    Column("created_at",      Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# 학습 고리: 복기에서 얻은 교훈 저장소 (2026-10-13). 유효기간(expires_at) 지나면 주입 안 됨.
# ── 사용자 결정 로그 (2026-10-14) — AI 제안을 내가 따랐는지/무시했는지와 그 이유.
# "AI가 맞았나"뿐 아니라 "내가 AI를 따랐을 때/무시했을 때 성과"를 재기 위한 기록.
user_decisions = Table("user_decisions", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),   # 결정일 YYYY-MM-DD (KST)
    Column("code",       Text,    nullable=False),
    Column("name",       Text),
    Column("followed",   Text,    nullable=False),   # followed | ignored | partial
    Column("advice",     Text),                      # 당시 AI 제안 요약(있으면)
    Column("reason",     Text),                      # 내 이유
    Column("price_at",   Float),                     # 결정 시점 가격
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

learning_lessons = Table("learning_lessons", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("kind",       Text),                     # market | stock
    Column("lesson",     Text,    nullable=False),  # 다음엔 이렇게 한다(행동)
    Column("evidence",   Text),                     # 근거 요약
    Column("expires_at", Text),
    Column("active",     Integer, server_default=text("1")),
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
    # 교훈의 효과 검증(순환의 '발전' 고리): 교훈 생성 전/후 예측 적중 비교
    Column("status",     Text,    server_default=text("'new'")),   # new | pending | confirmed | neutral | retired
    Column("n_before",   Integer),
    Column("hit_before", Float),
    Column("n_after",    Integer),
    Column("hit_after",  Float),
)

# 구조화 예측 일지: 채점 가능한 형태(방향·확률·범위·틀리는 조건)로 기록하고 다음 날 코드가 채점·반성한다.
forecast_log = Table("forecast_log", metadata,
    Column("id",          Integer, primary_key=True, autoincrement=True),
    Column("date",        Text,    nullable=False),
    Column("run_type",    Text,    nullable=False),
    Column("direction",   Text),                    # 상승 | 하락 | 횡보
    Column("prob",        Float),                   # 방향이 맞을 확률(%)
    Column("low_pct",     Float),                   # 예상 등락률 범위 하단(%)
    Column("high_pct",    Float),
    Column("reason",      Text),
    Column("wrong_if",    Text),                    # 이 예측이 틀리는 조건(반증)
    Column("model",       Text),
    Column("prev_chg",    Float),                   # 예측 시점 전일 KOSPI 등락률(기준선 계산용)
    Column("lessons_used", Text),                   # 입력에 들어간 교훈 id들
    Column("actual_chg",  Float),
    Column("dir_hit",     Integer),
    Column("range_hit",   Integer),
    Column("brier",       Float),
    Column("reflection",  Text),                    # 코드가 만든 즉시 반성 한 줄
    Column("created_at",  Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# 한국 전 종목 일별 스크리닝 스냅샷: 쌓아야 '새로 켜진 신호'·연속 일수·며칠 추세를 코드가 계산한다.
universe_screen_daily = Table("universe_screen_daily", metadata,
    Column("id",        Integer, primary_key=True, autoincrement=True),
    Column("date",      Text,    nullable=False),
    Column("code",      Text,    nullable=False),
    Column("name",      Text),
    Column("market",    Text),
    Column("close",     Float),
    Column("chg_pct",   Float),
    Column("mcap_eok",  Float),
    Column("per",       Float),
    Column("pbr",       Float),
    Column("cns_per",   Float),
    Column("eps",       Float),
    Column("target",    Float),
    Column("high52",    Float),
    Column("score",     Integer),                   # 신호 묶음 수 (0이면 신호 없음)
    Column("signals",   Text),                      # 신호 키들(쉼표 구분)
    Column("created_at", Text,   server_default=text("CURRENT_TIMESTAMP")),
    # 2026-10-22 추가 — 추정치 '시계열'을 쌓아 이익 리비전(추정EPS 변화) 등 앞으로 검증할 신호의 재료로 쓴다 (_SCREEN_EXTRA_COLS)
    Column("cns_eps",   Float),                     # 컨센서스 추정 EPS
    Column("recomm",    Float),                     # 투자의견 평균(1~5, 높을수록 매수)
    Column("bps",       Float),
    Column("foreign_rate", Float),                  # 외국인 소진율(%)
    Column("ret_1m",    Float),                     # 1개월 수익률(%) — 일봉 이력 기준
    Column("ret_3m",    Float),
    Column("industry",  Text),                      # 네이버 업종 코드 — 업종 전망의 사후 채점(업종 구성원 수익률)에 쓴다
)

# 시장 전체 DART 공시 사건(분류·세부수치 포함): 쌓아야 '최근 N일 사건'을 스크리너·발굴·브리핑이 코드로 조회한다.
dart_events = Table("dart_events", metadata,
    Column("id",          Integer, primary_key=True, autoincrement=True),
    Column("rcept_no",    Text,    nullable=False, unique=True),
    Column("date",        Text,    nullable=False),     # 접수일 YYYY-MM-DD
    Column("stock_code",  Text,    nullable=False),
    Column("corp_name",   Text),
    Column("market",      Text),                         # KOSPI | KOSDAQ
    Column("report_nm",   Text),
    Column("event_type",  Text),                         # 자사주취득 | 공급계약 | 잠정실적 | 유상증자 | ...
    Column("polarity",    Text),                         # 호재 | 악재 | 중립
    Column("summary",     Text),                         # 코드가 본문에서 뽑아 계산한 한 줄 (없으면 제목만)
    Column("metric",      Float),                        # 핵심 수치(공급계약=매출액대비%, 잠정실적=영업이익 전년동기대비%)
    Column("created_at",  Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# 한국 업종 온도계 일별 스냅샷: 업종별 상대강도·추세 폭·이익 기대·외국인 매수 비율을 코드가 계산해 쌓는다(전망의 근거 시계열).
industry_daily = Table("industry_daily", metadata,
    Column("id",              Integer, primary_key=True, autoincrement=True),
    Column("date",            Text,    nullable=False),
    Column("ind_no",          Text,    nullable=False),
    Column("name",            Text),
    Column("n",               Integer),                 # 우리 유니버스에 속한 종목 수
    Column("change_rate",     Float),                   # 네이버 업종 그룹 당일 등락률(%)
    Column("med_ret_1m",      Float),
    Column("med_ret_3m",      Float),
    Column("pct_above_ma50",  Float),                   # 50일선 위 종목 비율(%)
    Column("pct_above_ma200", Float),
    Column("med_cns_per",     Float),
    Column("med_growth",      Float),                   # 추정EPS/현재EPS-1 중앙값(%)
    Column("foreign_buy_pct", Float),                   # 최근 3일 중 2일+ 외국인 순매수 종목 비율(%)
    Column("regime",          Text),                    # 강세 | 회복초입 | 약세 | 중립
    Column("created_at",      Text,    server_default=text("CURRENT_TIMESTAMP")),
)

# 업종 전망 일지: 독립 예측가가 업종별 '시장 대비 우호/중립/비우호' 시나리오·확률·틀리는 조건을 내고, 코드가 N거래일 뒤 채점한다.
sector_outlook = Table("sector_outlook", metadata,
    Column("id",        Integer, primary_key=True, autoincrement=True),
    Column("date",      Text,    nullable=False),
    Column("ind_no",    Text,    nullable=False),
    Column("name",      Text),
    Column("view",      Text),                      # 우호 | 중립 | 비우호  (시장 전체 대비)
    Column("prob",      Float),                     # 이 판단이 맞을 확률(%)
    Column("horizon",   Integer),                   # 채점까지 거래일(스냅샷) 수
    Column("reason",    Text),
    Column("wrong_if",  Text),
    Column("evidence",  Text),                      # 예측 시점에 LLM에 준 코드 계산 근거(감사용)
    Column("model",     Text),
    Column("actual_rel", Float),                    # 사후: 업종 구성원 수익률 중앙값 - 전 종목 중앙값 (%p)
    Column("hit",       Integer),
    Column("scored_on", Text),
    Column("created_at", Text,  server_default=text("CURRENT_TIMESTAMP")),
)

# 후보 행동안 일지: 매일 내 계좌 기준 행동안(분할 매수/관찰만)을 기록하고 N거래일 뒤 전 종목 중앙값 대비 수익률로 채점한다.
candidate_log = Table("candidate_log", metadata,
    Column("id",        Integer, primary_key=True, autoincrement=True),
    Column("date",      Text,    nullable=False),    # 후보 스냅샷 날짜
    Column("code",      Text,    nullable=False),
    Column("name",      Text),
    Column("action",    Text),                       # buy | watch
    Column("pct",       Float),                      # 제안 비중(계좌 투자금 대비 %)
    Column("close",     Float),
    Column("reasons",   Text),                       # watch 사유
    Column("rel_ret",   Float),                      # 사후: 종목 수익률 - 전 종목 중앙값 (%p)
    Column("scored_on", Text),
    Column("created_at", Text,  server_default=text("CURRENT_TIMESTAMP")),
)

# 미국 전 종목 일별 스크리닝 스냅샷 (한국 universe_screen_daily와 같은 목적)
us_screen_daily = Table("us_screen_daily", metadata,
    Column("id",        Integer, primary_key=True, autoincrement=True),
    Column("date",      Text,    nullable=False),
    Column("code",      Text,    nullable=False),
    Column("name",      Text),
    Column("sector",    Text),
    Column("close",     Float),
    Column("chg_pct",   Float),
    Column("mcap_usd",  Float),
    Column("fwd_pe",    Float),
    Column("roe",       Float),
    Column("target",    Float),
    Column("high52",    Float),
    Column("score",     Integer),
    Column("signals",   Text),
    Column("created_at", Text,   server_default=text("CURRENT_TIMESTAMP")),
    # 2026-10-22 추가 — 추정치 시계열 (_SCREEN_EXTRA_COLS)
    Column("eps",       Float),                     # 최근 연간 희석 EPS (SEC)
    Column("fwd_eps",   Float),                     # 다음 결산 컨센서스 EPS
    Column("buy_ratio", Float),                     # 애널리스트 매수 의견 비율(0~1)
    Column("analysts",  Float),
    Column("ret_3m",    Float),
)

# 증권사 리포트 보관: 하루치 제목만으로는 '의견 흐름'을 못 본다 → 쌓아서 테마별 언급 추이를 코드가 계산.
broker_reports = Table("broker_reports", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("source",     Text,    nullable=False),            # naver 등 수집처
    Column("link",       Text,    nullable=False),            # 중복 방지 키
    Column("rtype",      Text),                               # 경제분석|투자전략|산업분석|종목분석
    Column("firm",       Text),
    Column("title",      Text),
    Column("stock",      Text),
    Column("report_date", Text),
    Column("themes",     Text),                               # 쉼표 구분 테마 태그(코드 분류)
    Column("tone",       Text),                               # 경계|긍정|혼재|중립 (제목 키워드 기반)
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
    UniqueConstraint("source", "link", name="uq_broker_reports_source_link"),
)

# 리포트/공식문서 본문 분석 결과 캐시: 같은 문서를 매번 다시 읽지 않고(비용), 쌓인 분석으로 합의·엇갈림을 코드가 집계한다.
# analysis_json은 코드가 원문 대조로 검증한 주장·수치만 담는다(검증 실패분은 버림).
report_analysis = Table("report_analysis", metadata,
    Column("id",              Integer, primary_key=True, autoincrement=True),
    Column("source",          Text,    nullable=False),         # naver | official
    Column("link",            Text,    nullable=False),
    Column("rtype",           Text),                            # 경제분석|투자전략|산업분석|종목분석|공식문서
    Column("firm",            Text),
    Column("title",           Text),
    Column("code",            Text),                            # 종목코드(종목분석)
    Column("stock",           Text),
    Column("report_date",     Text),
    Column("opinion",         Text),                            # 종목분석 투자의견(원문)
    Column("goal_price",      Integer),
    Column("price_at_write",  Integer),                         # 리포트 작성일 주가(목표 괴리 계산용)
    Column("stance",          Text),                            # 강세|중립|약세|판단불가
    Column("analysis_json",   Text),
    Column("text_chars",      Integer),
    Column("analyzed_at",     Text,    server_default=text("CURRENT_TIMESTAMP")),
    UniqueConstraint("source", "link", name="uq_report_analysis_source_link"),
)

# ── 가상 투자자 리그 (2026-12-16 시작, 12-17 스타일별 리그로 확장) ──────────
# portfolio: 전략 id(예 "pullback") | 무작위 쌍둥이 "<id>~r03" | "etf"(KOSPI200 ETF 단순보유)
# 다음 거래일 주문(decisions)은 장 마감 후·다음 날 개장 전에 기록돼 '사전 기록'이 된다(date=체결 예정일).
ai_inv_decisions = Table("ai_inv_decisions", metadata,
    Column("id",           Integer, primary_key=True, autoincrement=True),
    Column("date",         Text,    nullable=False),
    Column("portfolio",    Text,    nullable=False),
    Column("status",       Text,    nullable=False),    # planned | filled | hold | parse_fail
    Column("targets_json", Text),                       # {code: weight%}
    Column("orders_json",  Text),                       # [{code, side, qty}]
    Column("rationale",    Text),                       # AI 판단 요지(서술)
    Column("raw",          Text),                       # LLM 원문(감사 추적용)
    Column("model",        Text),
    Column("created_at",   Text,    server_default=text("CURRENT_TIMESTAMP")),
    UniqueConstraint("date", "portfolio", name="uq_ai_inv_decisions_date_pf"),
)

ai_inv_trades = Table("ai_inv_trades", metadata,
    Column("id",         Integer, primary_key=True, autoincrement=True),
    Column("date",       Text,    nullable=False),
    Column("portfolio",  Text,    nullable=False),
    Column("code",       Text,    nullable=False),
    Column("side",       Text,    nullable=False),
    Column("qty",        Integer, nullable=False),
    Column("price",      Float,   nullable=False),      # 슬리피지 반영 체결가
    Column("fee",        Float),
    Column("tax",        Float),
    Column("pnl",        Float),                        # 매도 시 실현손익(비용 차감)
    Column("reason",     Text),                         # 신규 진입 근거 | 손절 | 손절(갭) | 트레일링 손절 | 익절 | 보유기간 만료 | 리밸런싱 ...
    Column("ref_price",  Float),                        # 기준가(손절선·익절선·시가) — 갭 손실 측정용
    Column("hold_days",  Integer),                      # 매도 시 보유 거래일 수
    Column("created_at", Text,    server_default=text("CURRENT_TIMESTAMP")),
)

ai_inv_nav = Table("ai_inv_nav", metadata,
    Column("id",             Integer, primary_key=True, autoincrement=True),
    Column("date",           Text,    nullable=False),
    Column("portfolio",      Text,    nullable=False),
    Column("nav",            Float,   nullable=False),
    Column("cash",           Float,   nullable=False),
    Column("positions_json", Text),
    Column("stale_prices",   Integer),                  # 종가 조회 실패로 직전가를 쓴 종목 수
    Column("created_at",     Text,    server_default=text("CURRENT_TIMESTAMP")),
    UniqueConstraint("date", "portfolio", name="uq_ai_inv_nav_date_pf"),
)

ai_inv_benchmarks = Table("ai_inv_benchmarks", metadata,
    Column("date",       Text,  primary_key=True),
    Column("kospi",      Float),                        # KOSPI 종가
    Column("base_rate",  Float),                        # 한국은행 기준금리(연 %)
    Column("regime",     Text),                         # 시장 국면 상승/횡보/하락 (2026-12-23, market.kospi_regime)
    Column("created_at", Text,  server_default=text("CURRENT_TIMESTAMP")),
)

ai_inv_broker_check = Table("ai_inv_broker_check", metadata,
    Column("date",        Text,  primary_key=True),
    Column("ledger_nav",  Float),
    Column("broker_nav",  Float),
    Column("diff_pct",    Float),
    Column("detail",      Text),
    Column("created_at",  Text,  server_default=text("CURRENT_TIMESTAMP")),
)

# ── 초기화 ─────────────────────────────────────────────────────────

def init_db():
    """모든 테이블 생성 (존재하면 스킵). 애플리케이션 시작 시 한 번 호출."""
    metadata.create_all(engine, checkfirst=True)
    _migrate_order_history()
    _migrate_stock_recommendations()
    _migrate_learning_lessons()
    _migrate_screen_tables()
    try:
        from services.position_lifecycle_service import migrate_portfolio_positions
        migrate_portfolio_positions()
    except Exception as _me:
        logger.warning("[DB] 포지션 생애주기 마이그레이션 실패: %s", _me)
    try:
        from services.prediction_service import migrate_market_predictions
        migrate_market_predictions()
    except Exception as _me2:
        logger.warning("[DB] 예측 테이블 마이그레이션 실패: %s", _me2)
    logger.info("[DB] 테이블 초기화 완료")


# 스냅샷 테이블에 나중에 추가된 컬럼 — 이미 만들어진 운영 DB에는 create_all이 컬럼을 더하지 못하므로 ALTER로 보강한다.
_SCREEN_EXTRA_COLS = {
    "universe_screen_daily": (("cns_eps", "REAL"), ("recomm", "REAL"), ("bps", "REAL"), ("foreign_rate", "REAL"),
                              ("ret_1m", "REAL"), ("ret_3m", "REAL"), ("industry", "TEXT")),
    "us_screen_daily": (("eps", "REAL"), ("fwd_eps", "REAL"), ("buy_ratio", "REAL"), ("analysts", "REAL"), ("ret_3m", "REAL")),
    "ai_inv_trades": (("reason", "TEXT"), ("ref_price", "REAL"), ("hold_days", "INTEGER")),   # 2026-12-17 리그 확장(개발 DB 보강)
    "ai_inv_benchmarks": (("regime", "TEXT"),),                     # 2026-12-23 시장 국면
    "stock_recommendations": (("parent_version", "TEXT"),),         # 2026-12-23 모회사 버전
}


def _migrate_screen_tables():
    """universe_screen_daily / us_screen_daily에 추정치 시계열 컬럼이 없으면 ALTER TABLE로 추가 (2026-10-22, 추가만)."""
    from sqlalchemy import inspect as sa_inspect
    for table, cols_to_add in _SCREEN_EXTRA_COLS.items():
        try:
            have = {c["name"] for c in sa_inspect(engine).get_columns(table)}
        except Exception as e:
            logger.warning("[DB] %s 컬럼 조회 실패: %s", table, e)
            continue
        for col, typ in cols_to_add:
            if col in have:
                continue
            try:                                              # 컬럼 단위로 독립 처리: 하나가 실패해도(이미 있음 등) 나머지는 계속 추가
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {typ}"))
                logger.info("[DB] %s.%s 컬럼 추가 완료", table, col)
            except Exception as e:
                msg = str(e).lower()
                if "duplicate column" in msg or "already exists" in msg:
                    logger.debug("[DB] %s.%s 이미 있음 — 건너뜀", table, col)
                else:
                    logger.warning("[DB] %s.%s 컬럼 추가 실패: %s", table, col, e)


def _migrate_learning_lessons():
    """learning_lessons에 효과 검증 컬럼이 없으면 ALTER TABLE로 추가 (2026-10-13)."""
    try:
        from sqlalchemy import inspect as sa_inspect
        cols = [c["name"] for c in sa_inspect(engine).get_columns("learning_lessons")]
        for col, typ in (("status", "TEXT"), ("n_before", "INTEGER"), ("hit_before", "REAL"),
                         ("n_after", "INTEGER"), ("hit_after", "REAL")):
            if col not in cols:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE learning_lessons ADD COLUMN {col} {typ}"))
                logger.info("[DB] learning_lessons.%s 컬럼 추가 완료", col)
    except Exception as e:
        logger.warning("[DB] learning_lessons 마이그레이션 실패: %s", e)


def _migrate_order_history():
    """order_history 테이블에 rec_id 컬럼이 없으면 ALTER TABLE로 추가."""
    try:
        # inspector를 engine.begin() 밖에서 생성해야 SQLite에서 올바르게 작동
        from sqlalchemy import inspect as sa_inspect
        inspector = sa_inspect(engine)
        cols = [c["name"] for c in inspector.get_columns("order_history")]
        if "rec_id" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE order_history ADD COLUMN rec_id INTEGER"))
            logger.info("[DB] order_history.rec_id 컬럼 추가 완료")
        else:
            logger.debug("[DB] order_history.rec_id 이미 존재 — 스킵")
    except Exception as e:
        logger.warning("[DB] order_history 마이그레이션 실패: %s", e)


def _migrate_stock_recommendations():
    """stock_recommendations 테이블에 user_action 컬럼이 없으면 ALTER TABLE로 추가.

    승인 큐(2026-09-09)가 사용자의 승인/기각/보류 반응을 기록하는 컬럼.
    """
    try:
        from sqlalchemy import inspect as sa_inspect
        inspector = sa_inspect(engine)
        cols = [c["name"] for c in inspector.get_columns("stock_recommendations")]
        if "user_action" not in cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE stock_recommendations ADD COLUMN user_action TEXT"))
            logger.info("[DB] stock_recommendations.user_action 컬럼 추가 완료")
        else:
            logger.debug("[DB] stock_recommendations.user_action 이미 존재 — 스킵")
        # 2026-10-02: 추천→내 실제 체결 연결. 채택한 추천은 이 체결가를 기준으로 추적한다.
        for col, typ in (("fill_price", "REAL"), ("fill_qty", "INTEGER"), ("fill_date", "TEXT"),
                         ("conviction", "TEXT")):
            if col not in cols:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE stock_recommendations ADD COLUMN {col} {typ}"))
                logger.info("[DB] stock_recommendations.%s 컬럼 추가 완료", col)
    except Exception as e:
        logger.warning("[DB] stock_recommendations 마이그레이션 실패: %s", e)


# ── 연결 컨텍스트 매니저 ───────────────────────────────────────────

@contextlib.contextmanager
def get_conn():
    """트랜잭션 컨텍스트 매니저.

    사용:
        from db.database import get_conn
        from sqlalchemy import text

        with get_conn() as conn:
            conn.execute(text("INSERT INTO ..."), {"col": val})
            rows = conn.execute(text("SELECT ...")).fetchall()
        # with 블록 종료 시 자동 commit, 예외 시 rollback
    """
    with engine.begin() as conn:
        yield conn
