"""
텔레그램 대화형 봇 — long-polling 기반
사용자가 텔레그램에서 명령을 입력하면 실시간으로 응답한다.

지원 명령어:
  /research [종목코드 또는 회사명]  — 기업 종합 투자 분석
  /search [검색어]                  — 회사명 검색 (코드 모를 때)
  /price [종목코드]                 — 현재가·밸류에이션 조회
  /balance                          — 계좌 잔고·보유종목 조회
  /holdings                         — 보유 종목 현황
  /holdings add CODE QTY AVG_PRICE [회사명] — 기존 보유종목 수동 등록 (매수 주문 아님)
  /holdings remove CODE             — 등록된 보유종목 제거
  /holdings confirm                 — 보유 원장이 실보유와 일치함을 확인(월요일 넛지 리셋)
  /portfolio                        — 포트폴리오 손익 현황
  /watchlist                        — 관심종목 목록
  /watchlist add CODE 회사명 [목표가] — 관심종목 추가
  /watchlist remove CODE            — 관심종목 제거
  /buy CODE QTY [PRICE]             — 비활성: 직접 실행 후 기록 안내
  /sell CODE QTY [PRICE]            — 비활성: 직접 실행 후 기록 안내
  /orders                           — KIS 미체결 조회
  /cancel ORDER_NO CODE SIDE QTY    — 비활성: 직접 처리 안내
  /history                          — 최근 주문 이력
  /thesis                           — 현재 월간 투자관
  /strategy                         — 현재 주간 전략
  /tracker                          — AI 추천 성과 추적 + 예측 적중률
  /auto                             — 자동 실행 현재 상태 + 오늘 자동 실행 내역
  /auto on/off                      — 자동 실행 전체 활성화/비활성화
  /auto stop_on/stop_off            — 자동 손절만 제어
  /auto buy_on/buy_off              — 자동 진입만 제어
  /exposure                         — 오늘 포지션 노출도 + 드로다운 현황
  /pause [일수]                     — 자동 실행 N일 일시 중단
  /briefing on|off                  — 정기 브리핑 발송 켜기/끄기
  /help                             — 명령어 안내
  [자유 텍스트]                     — AI 투자 어드바이저 대화
"""
import logging
import os
import time
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from config.settings import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

logger = logging.getLogger(__name__)

_BASE    = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
_KST     = ZoneInfo("Asia/Seoul")
_RUNNING = threading.Event()

# 웹 대시보드 — 보유종목 수정(매도가·부분매도 등)을 명령어 대신 폼으로 처리.
# /api/portfolio/close가 exit_price·partial_qty를 이미 지원하는데 /holdings remove
# 명령어는 못 받아 부분매도를 텔레그램에서 아예 기록할 수 없었다(2026-09-21 발견).
# 새 명령어 문법을 만드는 대신 이미 있는 웹 폼으로 보내는 버튼을 붙인다.
_WEB_BASE_URL = os.getenv("WEB_BASE_URL", "https://ai-investment-company.onrender.com")


def _web_dashboard_buttons() -> list[list[dict]]:
    return [[{"text": "📊 웹에서 보유종목 관리", "url": _WEB_BASE_URL}]]


def _send_with_web_button(chat_id: str, text: str) -> None:
    from clients.telegram_client import send_message_with_buttons
    if not send_message_with_buttons(text, _web_dashboard_buttons(), chat_id):
        _send(chat_id, text)  # 버튼 전송 실패 시 텍스트만이라도 전달

# 허용된 chat_id (설정된 TELEGRAM_CHAT_ID만 수신)
_ALLOWED = {TELEGRAM_CHAT_ID} if TELEGRAM_CHAT_ID else set()

# CIO 신규편입 승인 큐 — "승인" 버튼 누른 뒤 체결가 입력을 기다리는 상태 (인메모리,
# Render 재시작 시 유실되면 사용자가 승인 버튼을 다시 누르면 됨 — draft가 그대로라 멱등).
_PENDING_FILL: dict[str, dict] = {}


# ── 메시지 발송 ────────────────────────────────────────────────

def _send(chat_id: str, text: str) -> None:
    url = f"{_BASE}/sendMessage"
    max_len = 4096
    # 개행 기준 분할 → 마크다운 포맷 보존
    chunks: list[str] = []
    while text:
        if len(text) <= max_len:
            chunks.append(text)
            break
        split_at = text.rfind('\n', 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip('\n')
    for chunk in chunks:
        for attempt in range(3):
            try:
                r = requests.post(
                    url,
                    json={"chat_id": chat_id, "text": chunk, "parse_mode": "Markdown"},
                    timeout=15,
                )
                if r.ok:
                    break
                if r.status_code == 400:
                    # Markdown 파싱 오류 → plain text 재시도
                    requests.post(url, json={"chat_id": chat_id, "text": chunk}, timeout=15)
                    break
                time.sleep(2 ** attempt)
            except Exception as e:
                logger.warning("[Bot] 발송 실패 (시도 %d): %s", attempt + 1, e)
                time.sleep(1)


def _typing(chat_id: str) -> None:
    """입력 중 표시."""
    try:
        requests.post(
            f"{_BASE}/sendChatAction",
            json={"chat_id": chat_id, "action": "typing"},
            timeout=5,
        )
    except Exception:
        pass


# ── 명령 핸들러 ────────────────────────────────────────────────

def _cmd_menu(chat_id: str, _args: str) -> None:
    """하단 한글 버튼 키보드를 띄운다(버튼을 누르면 해당 한글 명령이 전송됨)."""
    from clients.telegram_aliases import MENU_KEYBOARD
    try:
        requests.post(f"{_BASE}/sendMessage", json={
            "chat_id": chat_id,
            "text": "한글 메뉴를 열었습니다. 버튼을 누르거나 `위험`, `일정`처럼 한글로 입력하세요.\n"
                    "(주문 계열은 `/매수`처럼 슬래시를 붙여야 인식됩니다)",
            "parse_mode": "Markdown",
            "reply_markup": {"keyboard": [[{"text": b} for b in row] for row in MENU_KEYBOARD],
                             "resize_keyboard": True, "is_persistent": True},
        }, timeout=15)
    except Exception as e:
        logger.warning("[Bot] 메뉴 전송 실패: %s", e)
        _send(chat_id, "메뉴를 열지 못했습니다. `위험`, `일정`처럼 한글로 직접 입력해도 됩니다.")


def _register_command_menu() -> None:
    """텔레그램 '/' 메뉴에 명령과 한글 설명 등록(메시지 발송 없음, 멱등)."""
    try:
        from clients.telegram_aliases import COMMAND_MENU
        requests.post(f"{_BASE}/setMyCommands", json={
            "commands": [{"command": c, "description": d[:256]} for c, d in COMMAND_MENU]}, timeout=10)
    except Exception as e:
        logger.debug("[Bot] 명령 메뉴 등록 실패(무시): %s", e)


def _cmd_start(chat_id: str, _args: str) -> None:
    _send(
        chat_id,
        "👋 *AI 투자 분석 어시스턴트에 오신 것을 환영합니다*\n\n"
        "저는 한국 주식 시장을 분석하고 중장기 투자 방향을 제시하는 AI 투자 분석 시스템입니다.\n\n"
        "📌 *이용 안내*\n"
        "• 이 봇은 시장 분석·투자 참고 정보 제공 목적입니다\n"
        "• KIS API는 조회용이며, 실제 매수·매도는 미래에셋증권 계좌에서 직접 실행합니다\n"
        "• 실행 결과는 `/holdings add` 등으로 기록해 학습 데이터로 쌓습니다\n"
        "• 제공되는 분석은 투자 참고용이며, 최종 투자 결정은 본인 책임입니다\n\n"
        "아래 명령어 또는 자유롭게 질문해보세요:\n"
        "• `삼성전자 중장기 전망이 어때?`\n"
        "• `오늘 반도체 섹터 흐름은?`\n"
        "• `/research 005930`\n\n"
        "`/help` — 전체 명령어 보기",
    )


def _cmd_help(chat_id: str, _args: str) -> None:
    msg = (
        "🤖 *AI 투자 어시스턴트 명령어*\n"
        "💡 한글로도 됩니다: `위험`, `일정`, `보유`, `더보기` … (`메뉴`를 입력하면 한글 버튼이 뜹니다. "
        "주문 계열은 `/매수`처럼 슬래시 필요)\n\n"
        "📊 *시장·종목 조회*\n"
        "`/research [코드 또는 회사명]` — 기업 종합 투자 분석\n"
        "`/search [검색어]` — 종목코드 검색\n"
        "`/price [종목코드]` — 현재가·PER·PBR\n\n"
        "💼 *계좌·포트폴리오*\n"
        "`/balance` — 예수금 + 보유종목\n"
        "`/holdings` — 보유종목 수익률\n"
        "`/holdings add CODE QTY AVG_PRICE [회사명]` — 기존 보유종목 수동 등록 (매수 주문 아님)\n"
        "  예: `/holdings add 005930 91 233138 삼성전자`\n"
        "`/holdings remove CODE` — 등록된 보유종목 제거\n"
        "`/holdings unlink CODE` — 잘못 연결된 AI 추천↔내 매수 연결 해제\n"
        "`/portfolio` — 포트폴리오 손익 현황\n"
        "`/profile` — 투자자 프로필 (목표·기간·리스크 감내) 조회/수정\n\n"
        "📝 *수동 실행 기록*\n"
        "`/holdings add CODE QTY AVG_PRICE [회사명]` — 미래에셋에서 직접 매수한 결과 기록\n"
        "`/holdings remove CODE` — 직접 매도/정리한 결과 기록\n"
        "`/history` — 시스템에 기록된 과거 주문/실행 이력\n\n"
        "🔍 *심층 분석*\n"
        "`/discover` — 탑다운 종목 발굴 (시장 흐름→주도 산업→종목, 워치리스트 자동 등록)\n"
        "`/rebound` — 기술적·추세적 반등 스크리너 (하락률 상위 종목군 차트 분석, LLM 미사용)\n"
        "`/insight` — 글로벌 시장 서사·전문가/텔레그램 채널 시각·종목 기술/수급 분석 전문\n"
        "  (장전/마감 브리핑 뒤엔 3~5줄 핵심요약만 자동 발송 — 전문은 이 명령으로 조회)\n\n"
        "📜 *전략·투자관*\n"
        "`/thesis` — 현재 월간 투자관\n"
        "`/strategy` — 현재 주간 전략\n"
        "`/nav` — 포트폴리오 NAV + Alpha 현황\n"
        "`/report` — 이번 주 성과 요약\n"
        "`/tracker` — AI 추천 성과 추적 + 예측 적중률\n\n"
        "👀 *관심종목*\n"
        "`/watchlist` — 관심종목 목록\n"
        "`/watchlist add CODE 회사명 [목표가]` — 추가\n"
        "`/watchlist remove CODE` — 제거\n\n"
        "🧭 *판단 보조*\n"
        "`/risk` — 내 계좌 위험(쏠림·변동성·시나리오 손실)\n"
        "`/perf` — 내 평단 기준 성과 vs 지수\n"
        "`/whatif 종목명 매도%` — 파는 경우/안 파는 경우 비교 (예: `/whatif SK하이닉스 20`)\n"
        "`/calendar` — 앞으로 2주 일정(FOMC·옵션만기·실적)\n"
        "`/playbook` — 국면별 행동 규칙 보기/수정\n"
        "`/did 코드 따름|무시|일부 [이유]` — AI 제안에 대한 내 결정 기록\n"
        "`/ledger 체결문자` — 체결 문자로 보유 원장 갱신안 (확인 후 반영)\n"
        "📷 체결내역 *캡처 이미지*를 그냥 보내도 읽어서 갱신안을 만듭니다 (파일로 보내면 더 정확)\n"
        "`/more` — 가장 최근 브리핑의 반론·사전부검·근거 상세\n\n"
        "🔭 *시장 전체 (한국·미국 전 종목 스크리닝)*\n"
        "`/ideas` — 오늘의 상위 후보 + 최근 공시 하이라이트\n"
        "`/sector` — 업종 온도계 (강세·회복 초입·약세 업종)\n"
        "`/why 종목명|코드|티커` — 그 종목이 후보인 이유 (예: `/why 삼성전자`, `/why NVDA`)\n\n"
        "🛡 *리스크 확인*\n"
        "`/auto` — 자동매매 비활성 상태 확인\n"
        "`/exposure` — 오늘 노출도 + 드로다운 현황\n\n"
        "💬 *AI 대화*\n"
        "명령어 없이 자유롭게 질문하세요!\n"
        "예: '삼성전자 지금 살만해?', '오늘 시장 어때?'"
    )
    _send(chat_id, msg)


def _cmd_research(chat_id: str, args: str) -> None:
    if not args:
        _send(chat_id, "❌ 종목코드 또는 회사명을 입력하세요.\n예: `/research 005930` 또는 `/research 삼성전자`")
        return

    _send(chat_id, f"🔍 *{args}* 리서치 시작... (30~60초 소요)")
    _typing(chat_id)

    try:
        from services.research_service import research_company
        report = research_company(args)
        _send(chat_id, report)
    except Exception as e:
        logger.error("[Bot] /research 오류: %s", e)
        _send(chat_id, f"❌ 분석 중 오류가 발생했습니다: {e}")


def _cmd_search(chat_id: str, args: str) -> None:
    if not args:
        _send(chat_id, "❌ 검색어를 입력하세요.\n예: `/search 삼성`")
        return

    try:
        from services.research_service import search_companies
        results = search_companies(args)
        if not results:
            _send(chat_id, f"❌ '{args}'와 일치하는 종목이 없습니다.")
            return
        lines = [f"🔍 *'{args}' 검색 결과*\n"]
        for r in results:
            lines.append(f"• `{r['code']}` {r['name']}")
        lines.append("\n종목코드로 분석: `/research 005930`")
        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /search 오류: %s", e)
        _send(chat_id, f"❌ 검색 오류: {e}")


def _cmd_price(chat_id: str, args: str) -> None:
    code = args.strip().zfill(6) if args.strip().isdigit() else args.strip()
    if not code:
        _send(chat_id, "❌ 종목코드를 입력하세요.\n예: `/price 005930`")
        return

    try:
        from clients.kis_client import KISClient
        from services.research_service import resolve_code
        _typing(chat_id)

        # 이름 해석
        if not code.isdigit():
            resolved_code, name = resolve_code(code)
            if not resolved_code:
                _send(chat_id, f"❌ '{code}' 종목을 찾지 못했습니다.")
                return
            code, corp_name = resolved_code, name
        else:
            _, corp_name = resolve_code(code)

        kis  = KISClient()
        data = kis.get_stock_price(code, market=None)
        if not data:
            _send(chat_id, f"❌ {code} 가격 조회 실패 (장 마감 또는 API 오류)")
            return

        price  = data.get("price", 0)
        chg    = data.get("change_pct", 0)
        per    = data.get("per", 0)
        pbr    = data.get("pbr", 0)
        eps    = data.get("eps", 0)
        cap    = data.get("market_cap_억", 0)
        h52    = data.get("52w_high", 0)
        l52    = data.get("52w_low", 0)

        msg = (
            f"💰 *{corp_name}({code}) 현재가*\n\n"
            f"현재가: `{price:,}원`  ({chg:+.2f}%)\n"
            f"PER: `{per:.1f}배`  |  PBR: `{pbr:.1f}배`\n"
            f"EPS: `{eps:,}원`\n"
            f"시가총액: `{cap:,}억원`\n"
            f"52주 고: `{h52:,}원`  |  저: `{l52:,}원`\n"
            f"\n분석 리포트: `/research {code}`"
        )
        _send(chat_id, msg)
    except Exception as e:
        logger.error("[Bot] /price 오류: %s", e)
        _send(chat_id, f"❌ 가격 조회 오류: {e}")


def _cmd_balance(chat_id: str, _args: str) -> None:
    try:
        from clients.kis_client import KISClient
        from config.settings import KIS_IS_REAL
        _typing(chat_id)

        kis  = KISClient()
        data = kis.get_account_balance()
        mode = "실계좌" if KIS_IS_REAL else "모의계좌"

        cash     = data.get("cash", 0)
        total    = data.get("total_eval", 0)
        purchase = data.get("purchase_amt", 0)
        holdings = data.get("holdings", [])

        lines = [
            f"💼 *계좌 잔고 현황* ({mode})\n",
            f"예수금: `{cash:,}원`",
            f"보유 평가액: `{total:,}원`",
            f"매입 금액: `{purchase:,}원`",
        ]

        if holdings:
            lines.append(f"\n📊 *보유 종목 ({len(holdings)}개)*")
            for h in holdings:
                pnl_icon = "📈" if h.get("pnl_pct", 0) >= 0 else "📉"
                lines.append(
                    f"{pnl_icon} {h['name']}({h['code']})\n"
                    f"   {h['qty']:,}주 | 평균 {h['avg_price']:,}원 | "
                    f"현재 {h['eval_price']:,}원 | {h['pnl_pct']:+.2f}%"
                )
        else:
            lines.append("\n보유 종목 없음")

        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /balance 오류: %s", e)
        _send(chat_id, f"❌ 잔고 조회 오류: {e}\nKIS API 연결을 확인해 주세요.")


def _cmd_holdings(chat_id: str, args: str) -> None:
    parts = args.strip().split()
    sub = parts[0].lower() if parts else ""

    # ── /holdings add CODE QTY AVG_PRICE [회사명] ──────────────────
    # 이미 보유 중인 종목을 시스템 DB(portfolio_positions)에 수동 등록.
    # KIS 계좌 API와 무관 — 신규 매수 주문을 내지 않는다 (/buy 와 다름).
    if sub == "add":
        if len(parts) < 4:
            _send_with_web_button(chat_id,
                "❌ 사용법: `/holdings add CODE QTY AVG_PRICE [회사명]`\n"
                "예: `/holdings add 005930 91 233138 삼성전자`\n\n"
                "숫자 입력이 번거로우면 아래 버튼으로 폼에서 등록할 수도 있습니다.")
            return
        code = parts[1].zfill(6)
        try:
            qty = int(parts[2])
            avg_price = float(parts[3].replace(",", ""))
        except ValueError:
            _send(chat_id, "❌ 수량·평균단가는 숫자로 입력하세요.")
            return
        name = parts[4] if len(parts) > 4 else code
        habit_note = ""
        try:
            from services.portfolio_service import get_portfolio as _gp
            from services.behavior_check import check_buy as _cb
            _cur = next((h for h in _gp() if h["code"] == code), None)
            _pos = {"name": _cur["name"], "qty": _cur["quantity"], "avg": _cur["avg_price"]} if _cur else None
            _notes = _cb(_pos, avg_price, qty)
            from services.concentration_rule import warn_if_adding as _wa
            _w = _wa(code)
            if _w:
                _notes = list(_notes) + [_w]
            habit_note = ("\n\n" + "\n".join(_notes)) if _notes else ""
        except Exception as _he:
            logger.debug("[Bot] 습관 점검 실패: %s", _he)
        try:
            from services.portfolio_service import add_position
            add_position(code, name, qty, avg_price, timeframe="mid")
            from services.profile_service import confirm_holdings
            confirm_holdings()  # 사용자가 원장을 직접 손봤다 = 확인한 것
            link_note = ""
            try:
                # 2026-10-02: 내 매수를 최근 AI 추천과 연결 → 이후 내 체결가 기준 추적
                from services.portfolio_service import link_recommendation_fill
                linked = link_recommendation_fill(code, avg_price, qty)
                if linked:
                    link_note = (
                        f"\n🔗 {linked['rec_date']} AI 추천과 연결 — 이 체결가({avg_price:,.0f}원) 기준으로 "
                        f"추적합니다.\n(추천과 무관한 기존 보유라면 `/holdings unlink {code}`)"
                    )
            except Exception as _le:
                logger.warning("[Bot] 추천 연결 실패(등록은 정상): %s", _le)
            _send_with_web_button(chat_id,
                f"✅ 보유종목 등록: *{name}*({code})\n"
                f"{qty:,}주 | 평균단가 {avg_price:,.0f}원 | 매입금액 {qty * avg_price:,.0f}원" + link_note + habit_note)
        except Exception as e:
            logger.error("[Bot] /holdings add 오류: %s", e)
            _send(chat_id, f"❌ 등록 실패: {e}")
        return

    # ── /holdings date CODE YYYY-MM-DD — 실제 매수일 보정(지수 비교·성과 계산 정확도) ──
    if sub == "date":
        import re as _re
        if len(parts) < 3 or not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[2]):
            _send(chat_id, "❌ 사용법: `/holdings date CODE YYYY-MM-DD`\n예: `/holdings date 000660 2026-06-20`")
            return
        code = parts[1].zfill(6) if parts[1].isdigit() else parts[1].upper()
        try:
            from db.database import get_conn as _gc
            from sqlalchemy import text as _t
            with _gc() as _c:
                r = _c.execute(_t("UPDATE portfolio_positions SET entry_date=:d WHERE code=:c AND status='holding'"),
                               {"d": parts[2], "c": code})
            _send(chat_id, f"✅ `{code}` 매수일을 {parts[2]}로 고쳤습니다. `계좌성과`에서 지수 비교가 이 날짜부터 계산됩니다."
                  if r.rowcount else f"❌ 보유 중인 `{code}`를 찾지 못했습니다.")
        except Exception as e:
            logger.error("[Bot] /holdings date 오류: %s", e)
            _send(chat_id, f"❌ 수정 실패: {e}")
        return

    # ── /holdings unlink CODE — 잘못 연결된 추천↔체결 해제 ────────────────
    if sub == "unlink":
        if len(parts) < 2:
            _send(chat_id, "❌ 사용법: `/holdings unlink CODE`")
            return
        code = parts[1].zfill(6)
        try:
            from services.portfolio_service import unlink_recommendation_fill
            ok = unlink_recommendation_fill(code)
            _send(chat_id, f"✅ `{code}` 추천 연결 해제 — 다시 추천가 기준 가상 추적으로 돌아갑니다."
                  if ok else f"연결된 추천이 없습니다: `{code}`")
        except Exception as e:
            logger.error("[Bot] /holdings unlink 오류: %s", e)
            _send(chat_id, f"❌ 해제 실패: {e}")
        return

    # ── /holdings remove CODE ───────────────────────────────────────
    # 이 명령어는 전량매도·평단가 기준(0% 수익률)으로만 기록한다 — 실제 매도가나
    # 부분매도가 필요하면 웹 폼(/api/portfolio/close가 이미 지원)을 쓸 것.
    if sub == "remove":
        if len(parts) < 2:
            _send_with_web_button(chat_id,
                "❌ 사용법: `/holdings remove CODE`\n예: `/holdings remove 005930`\n\n"
                "⚠️ 이 명령어는 전량매도·평단가 기준으로만 기록됩니다(실현손익 0%).\n"
                "실제 매도가나 부분매도를 정확히 남기려면 아래 버튼으로 웹에서 처리하세요.")
            return
        code = parts[1].zfill(6)
        try:
            from services.portfolio_service import close_position
            result = close_position(code)
            if result:
                from services.profile_service import confirm_holdings
                confirm_holdings()
            _send_with_web_button(
                chat_id,
                f"{'✅ 보유종목 제거 완료' if result else '❌ 해당 종목 없음'}: `{code}`\n"
                + ("(전량매도·평단가 기준으로 기록 — 실제 매도가를 남기려면 웹에서 수정)"
                   if result else "")
            )
        except Exception as e:
            logger.error("[Bot] /holdings remove 오류: %s", e)
            _send(chat_id, f"❌ 제거 실패: {e}")
        return

    # ── /holdings confirm ───────────────────────────────────────────
    # 등록된 보유 원장이 미래에셋 실보유와 일치함을 확인 — 신선도 넛지(daily_health)를 리셋.
    if sub == "confirm":
        from services.profile_service import confirm_holdings
        ok = confirm_holdings()
        _send(chat_id, "✅ 보유 원장 확인 기록 완료" if ok else "❌ 확인 기록 실패 (DB 점검 필요)")
        return

    # ── 기본: 잔고 조회 ──────────────────────────────────────────
    _cmd_balance(chat_id, "")  # 잔고에 보유종목 포함


def _cmd_watchlist(chat_id: str, args: str) -> None:
    parts = args.strip().split()
    sub = parts[0].lower() if parts else ""

    # ── /watchlist add CODE 회사명 [목표가] ─────────────────────
    if sub == "add":
        if len(parts) < 3:
            _send(chat_id,
                "❌ 사용법: `/watchlist add CODE 회사명 [목표가]`\n"
                "예: `/watchlist add 005930 삼성전자 75000`")
            return
        code = parts[1].zfill(6)
        name = parts[2]
        price = None
        if len(parts) > 3:
            try:
                price = float(parts[3].replace(",", ""))
            except ValueError:
                pass
        try:
            from services.watchlist_service import add_to_watchlist
            add_to_watchlist(code, name, target_entry=price)
            msg = f"✅ 관심종목 추가: *{name}* ({code})"
            if price:
                msg += f"\n목표진입가: {price:,.0f}원"
            _send(chat_id, msg)
        except Exception as e:
            logger.error("[Bot] /watchlist add 오류: %s", e)
            _send(chat_id, f"❌ 추가 실패: {e}")
        return

    # ── /watchlist remove CODE ───────────────────────────────────
    if sub == "remove":
        if len(parts) < 2:
            _send(chat_id, "❌ 사용법: `/watchlist remove CODE`\n예: `/watchlist remove 005930`")
            return
        code = parts[1].zfill(6)
        try:
            from services.watchlist_service import remove_from_watchlist
            ok = remove_from_watchlist(code)
            _send(chat_id, f"{'✅ 관심종목 제거 완료' if ok else '❌ 해당 종목 없음'}: `{code}`")
        except Exception as e:
            logger.error("[Bot] /watchlist remove 오류: %s", e)
            _send(chat_id, f"❌ 제거 실패: {e}")
        return

    # ── 기본: 목록 조회 ──────────────────────────────────────────
    try:
        from services.watchlist_service import get_watchlist
        items = get_watchlist()
        if not items:
            _send(chat_id,
                "📋 관심종목이 없습니다.\n"
                "`/watchlist add CODE 회사명 [목표가]`으로 추가하세요.")
            return
        lines = ["📋 *관심종목*\n"]
        for w in items:
            target_str = f" → 목표 {w['target_entry']:,.0f}원" if w.get("target_entry") else ""
            lines.append(
                f"• {w['name']}({w['code']}){target_str}\n"
                f"  _{w.get('reason', '')}_ ({w.get('timeframe', '')})"
            )
        lines.append("\n`/watchlist add CODE 회사명` | `/watchlist remove CODE`")
        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /watchlist 오류: %s", e)
        _send(chat_id, f"❌ 관심종목 조회 오류: {e}")


def _cmd_portfolio(chat_id: str, _args: str) -> None:
    try:
        from services.portfolio_service import format_portfolio_for_briefing
        _typing(chat_id)
        try:
            from clients.kis_client import KISClient
            kis = KISClient()
        except Exception:
            kis = None
        text = format_portfolio_for_briefing(kis)
        _send_with_web_button(chat_id, text or "📋 포트폴리오 없음")
    except Exception as e:
        logger.error("[Bot] /portfolio 오류: %s", e)
        _send(chat_id, f"❌ 포트폴리오 조회 오류: {e}")


def _cmd_buy(chat_id: str, args: str) -> None:
    """
    /buy CODE QTY [PRICE] [timeframe] [memo...]
    예: /buy 005930 10 80000
        /buy 005930 10 (시장가)
        /buy 005930 10 80000 mid 반도체 반등 기대
    """
    _send(
        chat_id,
        "⛔ *실주문 기능은 비활성화되어 있습니다.*\n\n"
        "현재 운영 방식은 KIS API로 시세·잔고 정보를 참고하고, 실제 매수는 "
        "미래에셋증권 계좌에서 직접 실행하는 방식입니다.\n"
        "체결 후 `/holdings add CODE QTY AVG_PRICE [회사명]`으로 기록해주세요."
    )
    return

    parts = args.split()
    if len(parts) < 2:
        _send(chat_id,
              "❌ 사용법: `/buy CODE QTY [PRICE]`\n"
              "예: `/buy 005930 10 80000` 또는 `/buy 005930 10` (시장가)")
        return

    code = parts[0].strip().zfill(6)
    try:
        qty = int(parts[1])
    except ValueError:
        _send(chat_id, "❌ 수량은 정수여야 합니다.")
        return

    price = 0
    idx = 2
    if len(parts) > 2:
        try:
            price = int(parts[2].replace(",", ""))
            idx = 3
        except ValueError:
            pass

    tf_map = {"short": "short", "mid": "mid", "long": "long",
              "단기": "short", "중기": "mid", "장기": "long"}
    timeframe = "short"
    if len(parts) > idx and parts[idx] in tf_map:
        timeframe = tf_map[parts[idx]]
        idx += 1

    memo = " ".join(parts[idx:]) if len(parts) > idx else ""

    _typing(chat_id)
    price_label = f"{price:,}원 지정가" if price > 0 else "시장가"
    _send(chat_id, f"📤 매수 주문 처리 중...\n{code} {qty:,}주 @{price_label}")

    try:
        from services.trading_service import execute_buy, TradingError
        result = execute_buy(code=code, qty=qty, price=price,
                             memo=memo, timeframe=timeframe)
        if result["success"]:
            _send(chat_id,
                  f"✅ *매수 완료*\n{result['name']}({code}) {qty:,}주\n"
                  f"주문번호: {result['order_no'] or '없음'}")
        else:
            _send(chat_id, f"❌ *매수 실패*\n{result['message']}")
    except Exception as e:
        logger.error("[Bot] /buy 오류: %s", e)
        _send(chat_id, f"❌ 매수 오류: {e}")


def _cmd_sell(chat_id: str, args: str) -> None:
    """
    /sell CODE QTY [PRICE] [memo...]
    QTY=0 이면 전량 매도
    예: /sell 005930 5 82000
        /sell 005930 0 (전량 시장가)
    """
    _send(
        chat_id,
        "⛔ *실주문 기능은 비활성화되어 있습니다.*\n\n"
        "실제 매도는 미래에셋증권 계좌에서 직접 실행하고, 이후 "
        "`/holdings remove CODE` 또는 포트폴리오 기록 기능으로 반영해주세요."
    )
    return

    parts = args.split()
    if len(parts) < 2:
        _send(chat_id,
              "❌ 사용법: `/sell CODE QTY [PRICE]`\n"
              "예: `/sell 005930 5 82000` 또는 `/sell 005930 0` (전량 시장가)")
        return

    code = parts[0].strip().zfill(6)
    try:
        qty = int(parts[1])
    except ValueError:
        _send(chat_id, "❌ 수량은 정수여야 합니다. 전량 매도는 0을 입력하세요.")
        return

    price = 0
    idx = 2
    if len(parts) > 2:
        try:
            price = int(parts[2].replace(",", ""))
            idx = 3
        except ValueError:
            pass

    memo = " ".join(parts[idx:]) if len(parts) > idx else ""

    _typing(chat_id)
    qty_label = "전량" if qty == 0 else f"{qty:,}주"
    price_label = f"{price:,}원 지정가" if price > 0 else "시장가"
    _send(chat_id, f"📤 매도 주문 처리 중...\n{code} {qty_label} @{price_label}")

    try:
        from services.trading_service import execute_sell, TradingError
        result = execute_sell(code=code, qty=qty, price=price, memo=memo)
        if result["success"]:
            _send(chat_id,
                  f"✅ *매도 완료*\n{result['name']}({code}) {qty_label}\n"
                  f"주문번호: {result['order_no'] or '없음'}")
        else:
            _send(chat_id, f"❌ *매도 실패*\n{result['message']}")
    except Exception as e:
        logger.error("[Bot] /sell 오류: %s", e)
        _send(chat_id, f"❌ 매도 오류: {e}")


def _cmd_orders(chat_id: str, _args: str) -> None:
    """미체결 주문 조회."""
    _typing(chat_id)
    try:
        from services.trading_service import get_pending_orders
        orders = get_pending_orders()
        if not orders:
            _send(chat_id, "📋 미체결 주문 없음")
            return
        lines = [f"📋 *미체결 주문 ({len(orders)}건)*\n"]
        for o in orders:
            side_icon = "🟢 매수" if o["side"] == "buy" else "🔴 매도"
            lines.append(
                f"{side_icon} {o['name']}({o['code']})\n"
                f"  {o['qty']:,}주 @{o['price']:,}원\n"
                f"  주문번호: `{o['order_no']}`"
            )
        lines.append("\n취소: `/cancel ORDER_NO CODE SIDE QTY`")
        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /orders 오류: %s", e)
        _send(chat_id, f"❌ 미체결 주문 조회 오류: {e}")


def _cmd_cancel(chat_id: str, args: str) -> None:
    """
    /cancel ORDER_NO CODE SIDE QTY [PRICE]
    예: /cancel 0012345 005930 buy 10
    """
    _send(chat_id, "⛔ KIS 주문/취소 기능은 비활성화되어 있습니다. 실제 주문 관리는 미래에셋증권에서 직접 처리해주세요.")
    return

    parts = args.split()
    if len(parts) < 4:
        _send(chat_id,
              "❌ 사용법: `/cancel ORDER_NO CODE SIDE QTY`\n"
              "예: `/cancel 0012345 005930 buy 10`\n"
              "`/orders` 로 주문번호 확인")
        return
    order_no = parts[0]
    code = parts[1].zfill(6)
    side = parts[2].lower()
    try:
        qty = int(parts[3])
    except ValueError:
        _send(chat_id, "❌ 수량은 정수여야 합니다.")
        return
    price = int(parts[4].replace(",", "")) if len(parts) > 4 else 0

    _typing(chat_id)
    try:
        from services.trading_service import cancel_order
        result = cancel_order(order_no, code, side, qty, price)
        if result.get("success"):
            _send(chat_id, f"✅ 주문 취소 완료\n주문번호: {order_no}")
        else:
            _send(chat_id, f"❌ 취소 실패: {result.get('message', '')}")
    except Exception as e:
        logger.error("[Bot] /cancel 오류: %s", e)
        _send(chat_id, f"❌ 취소 오류: {e}")


def _cmd_history(chat_id: str, _args: str) -> None:
    """최근 주문 이력."""
    try:
        from services.trading_service import format_order_history
        text = format_order_history(limit=10)
        _send(chat_id, text)
    except Exception as e:
        logger.error("[Bot] /history 오류: %s", e)
        _send(chat_id, f"❌ 주문 이력 조회 오류: {e}")


def _cmd_insight(chat_id: str, _args: str) -> None:
    """메인 브리핑에서 압축돼 잘려나간 분석 원문(글로벌 시장 서사·전문가/텔레그램
    채널 시각·빅피겨 발언·종목별 기술적·수급 분석) 조회."""
    _typing(chat_id)
    try:
        from services.report_service import get_latest_deep_report
        report = get_latest_deep_report()
        if not report or not report.get("content"):
            _send(chat_id, "🔍 아직 생성된 심층 리포트가 없습니다 — 다음 브리핑 이후 확인해주세요.")
            return
        header = f"🔍 *심층 분석* ({report['date']} {report['run_type']})\n\n"
        _send(chat_id, header + report["content"])
    except Exception as e:
        logger.error("[Bot] /insight 오류: %s", e)
        _send(chat_id, f"❌ 심층 리포트 조회 오류: {e}")


def _cmd_thesis(chat_id: str, _args: str) -> None:
    """현재 월간 투자관 조회."""
    try:
        from services.thesis_service import get_active_thesis
        thesis = get_active_thesis()
        if not thesis:
            _send(chat_id,
                  "📜 저장된 투자관가 없습니다.\n"
                  "`python main.py --type thesis` 로 생성하세요.")
            return
        date = thesis.get("date", "?")
        cycle = thesis.get("cycle_stage", "")
        body = thesis.get("ceo_summary") or thesis.get("full_report", "")
        header = f"📜 *월간 투자관* ({date})\n경기 사이클: {cycle}\n\n"
        _send(chat_id, header + body[:3000])
    except Exception as e:
        logger.error("[Bot] /thesis 오류: %s", e)
        _send(chat_id, f"❌ 투자관 조회 오류: {e}")


def _cmd_strategy(chat_id: str, _args: str) -> None:
    """현재 주간 전략 조회."""
    try:
        from services.strategy_service import get_latest_strategy_report
        report = get_latest_strategy_report(report_type="weekly", max_days=10)
        if not report:
            _send(chat_id,
                  "🗓 저장된 주간 전략이 없습니다.\n"
                  "`python main.py --type strategy` 로 생성하세요.")
            return
        _send(chat_id, f"🗓 *주간 종합 전략*\n\n{report[:3500]}")
    except Exception as e:
        logger.error("[Bot] /strategy 오류: %s", e)
        _send(chat_id, f"❌ 주간 전략 조회 오류: {e}")


def _cmd_nav(chat_id: str, _args: str) -> None:
    """포트폴리오 NAV + Alpha 현황 조회."""
    _typing(chat_id)
    try:
        from services.nav_service import get_latest_nav, get_nav_history, generate_nav_report
        latest = get_latest_nav()
        if not latest:
            _send(chat_id,
                  "📈 NAV 기록이 없습니다.\n"
                  "장마감 후 16:10에 자동 기록되거나,\n"
                  "`python main.py --type close` 실행 후 확인하세요.")
            return
        report = generate_nav_report(days=7)
        _send(chat_id, f"📈 *포트폴리오 NAV 현황*\n\n{report}")
    except Exception as e:
        logger.error("[Bot] /nav 오류: %s", e)
        _send(chat_id, f"❌ NAV 조회 오류: {e}")


def _cmd_report(chat_id: str, _args: str) -> None:
    """이번 주 성과 요약 리포트."""
    _typing(chat_id)
    try:
        from services.recommendation_service import get_performance_stats, get_recent_recommendations
        from agents.attribution_agent import _get_kospi_weekly

        perf = get_performance_stats(days=7)
        kospi = _get_kospi_weekly()
        recs = get_recent_recommendations(days=7)

        lines = [
            "📊 *이번 주 성과 요약*\n",
            f"📅 기간: 최근 7일",
            f"📉 KOSPI 주간: `{kospi:+.2f}%`\n",
            f"🎯 *추천 성과*",
            f"  총 {perf.get('total', 0)}건 | 성공 {perf.get('win', 0)} | 실패 {perf.get('loss', 0)}",
            f"  승률: `{perf.get('win_rate', 0):.1f}%`",
            f"  평균 수익률: `{perf.get('avg_return', 0):+.2f}%`",
        ]

        if recs:
            lines.append(f"\n📋 *상세 추천 ({min(len(recs),5)}건)*")
            for r in recs[:5]:
                ret = r.get("return_pct")
                ret_str = f"`{ret:+.1f}%`" if ret is not None else "집계중"
                result_icon = "✅" if r.get("result") == "성공" else ("❌" if r.get("result") == "실패" else "⏳")
                lines.append(f"  {result_icon} {r.get('name','?')}({r.get('code','?')}) {ret_str}")

        # 귀인 분석 최신 교훈
        try:
            from agents.attribution_agent import get_recent_learnings
            learnings = get_recent_learnings(weeks=1)
            if learnings:
                lines.append(f"\n💡 *지난주 교훈*\n{learnings[:300]}")
        except Exception:
            pass

        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /report 오류: %s", e)
        _send(chat_id, f"❌ 리포트 조회 오류: {e}")


def _cmd_tracker(chat_id: str, _args: str) -> None:
    """AI 추천 종목 성과 추적 + 시장 방향 예측 적중률 요약."""
    _typing(chat_id)
    try:
        from services.recommendation_tracker_service import format_tracker_report
        from services.market_prediction_service import format_prediction_report
        tracker_msg = format_tracker_report()
        pred_msg    = format_prediction_report(days=30)
        _send(chat_id, tracker_msg)
        _send(chat_id, pred_msg)
    except Exception as e:
        logger.error("[Bot] /tracker 오류: %s", e)
        _send(chat_id, f"❌ 성과 추적 조회 오류: {e}")


# ── 자동 실행 명령어 (P6-1) ──────────────────────────────────────

def _cmd_auto(chat_id: str, args: str) -> None:
    """
    /auto                   — 자동 실행 현재 상태 + 오늘 자동 실행 내역
    /auto on                — 비활성 운영 안내
    /auto off               — 모두 비활성화
    /auto stop_on/stop_off  — stop_on은 차단, stop_off는 설정 정리
    /auto buy_on/buy_off    — buy_on은 차단, buy_off는 설정 정리
    """
    import os
    sub = args.strip().lower()

    if sub in ("on", "stop_on", "buy_on"):
        _send(
            chat_id,
            "⛔ 자동매매는 이 프로젝트의 현재 운영 범위가 아닙니다.\n"
            "에이전트는 매수·매도 사인과 기록/추적을 제공하고, 실제 실행은 사용자가 직접 합니다."
        )
        return

    # ── 상태 토글 (DB에 저장 → 모든 프로세스에서 즉시 반영) ──────
    from config.settings import set_auto_setting

    if sub in ("on", "off"):
        active = (sub == "on")
        set_auto_setting("AUTO_EXECUTE_BUY",         active)
        set_auto_setting("AUTO_EXECUTE_STOP",        active)
        set_auto_setting("AUTO_EXECUTE_TARGET_HALF", active)
        icon = "✅" if active else "⏸️"
        state = "ON" if active else "OFF"
        _send(chat_id, f"{icon} 자동 실행 전체 {'활성화' if active else '비활성화'} 완료\n"
              f"  매수: {state}  |  손절: {state}  |  목표익절: {state}\n"
              f"  _(재시작 없이 스케줄러에 즉시 반영됩니다)_")
        return

    if sub == "stop_off":
        set_auto_setting("AUTO_EXECUTE_STOP", False)
        _send(chat_id, "⏸️ 자동 손절 비활성화 (DB 저장 완료)")
        return
    if sub == "buy_off":
        set_auto_setting("AUTO_EXECUTE_BUY", False)
        _send(chat_id, "⏸️ 자동 매수 진입 비활성화 (DB 저장 완료)")
        return

    # ── 현재 상태 + 오늘 내역 (DB에서 실시간 조회) ──────────────
    _typing(chat_id)
    try:
        from config.settings import get_auto_setting
        import config.settings as _s
        buy_on  = get_auto_setting("AUTO_EXECUTE_BUY")
        stop_on = get_auto_setting("AUTO_EXECUTE_STOP")
        half_on = get_auto_setting("AUTO_EXECUTE_TARGET_HALF")
        max_exp = getattr(_s, "AUTO_MAX_DAILY_EXPOSURE", 0.10)
    except Exception:
        buy_on = stop_on = half_on = False
        max_exp = 0.10

    # 오늘 자동 실행 내역
    today_lines = []
    try:
        from db.database import get_conn
        from sqlalchemy import text
        from datetime import datetime
        today = datetime.now(_KST).strftime("%Y-%m-%d")
        with get_conn() as conn:
            rows = conn.execute(text("""
                SELECT side, name, code, qty, price, success, memo
                FROM order_history
                WHERE rec_id IS NOT NULL AND created_at >= :today
                ORDER BY id DESC LIMIT 10
            """), {"today": today + " 00:00:00"}).fetchall()
        for r in rows:
            icon = "✅" if r[5] else "❌"
            side_str = "매수" if r[0] == "buy" else "매도"
            today_lines.append(f"  {icon} {side_str} {r[1]}({r[2]}) {r[3]:,}주 @{r[4]:,}원")
    except Exception as _e:
        logger.debug("[Bot] /auto 내역 조회 실패: %s", _e)

    lines = [
        "🤖 *자동 실행 현황*\n",
        f"📥 자동 매수 진입: {'✅ ON' if buy_on else '⏸️ OFF'}",
        f"🛑 자동 손절:      {'✅ ON' if stop_on else '⏸️ OFF'}",
        f"💰 목표 절반 익절: {'✅ ON' if half_on else '⏸️ OFF'}",
        f"📊 일일 최대 노출: {max_exp*100:.0f}%",
    ]
    if today_lines:
        lines.append(f"\n📋 오늘 자동 실행 ({len(today_lines)}건):")
        lines.extend(today_lines)
    else:
        lines.append("\n📋 오늘 자동 실행 내역 없음")

    lines.append("\n자동매매는 비활성 운영입니다. 실제 매수·매도는 직접 실행 후 기록해주세요.")
    _send(chat_id, "\n".join(lines))


def _cmd_exposure(chat_id: str, _args: str) -> None:
    """오늘 포지션 노출도 + 드로다운 현황."""
    _typing(chat_id)
    try:
        from services.auto_execute_service import get_daily_exposure, get_consecutive_loss_days
        from services.nav_service import check_drawdown_defense, get_latest_nav

        nav = get_latest_nav()
        total_assets = int(nav.get("total_value", 0)) if nav else 0
        daily_exp = get_daily_exposure()
        consec_loss = get_consecutive_loss_days()
        dd_info = check_drawdown_defense()

        dd_action = dd_info.get("action", "none")
        dd_msg = dd_info.get("message", "정상")
        dd_icon = "✅" if dd_action == "none" else ("⚠️" if dd_action == "half" else "🚨")

        lines = [
            "📊 *노출도 & 드로다운 현황*\n",
            f"💼 총 자산: {total_assets:,}원" if total_assets else "💼 총 자산: NAV 없음",
            f"📥 오늘 신규 노출: {daily_exp*100:.1f}%",
            f"📉 연속 손실일: {consec_loss}일",
            f"\n{dd_icon} 드로다운 상태: {dd_msg}",
        ]
        if dd_action != "none":
            lines.append(f"⚠️ 조치 필요: {dd_action.upper()}")
        _send(chat_id, "\n".join(lines))
    except Exception as e:
        logger.error("[Bot] /exposure 오류: %s", e)
        _send(chat_id, f"❌ 노출도 조회 오류: {e}")


def _cmd_briefing(chat_id: str, args: str) -> None:
    """/briefing on|off — 정기 브리핑 텔레그램 발송 켜기/끄기(분석·저장은 항상 계속)."""
    from services.notify_policy import briefings_muted, set_briefings
    a = args.strip().lower()
    if a in ("on", "켜기", "켜"):
        set_briefings(True)
    elif a in ("off", "끄기", "꺼"):
        set_briefings(False)
    state = "꺼짐" if briefings_muted() else "켜짐"
    _send(chat_id, f"📮 정기 브리핑 발송: *{state}*\n"
                   "분석·생성은 항상 계속되고, 결과는 AI 투자운영사 앱의 '모회사' 화면에서 볼 수 있습니다.\n"
                   "보유 종목 공시·장중 이상 신호·시스템 장애 알림은 계속 옵니다.\n"
                   "`/briefing on` 켜기 · `/briefing off` 끄기")


def _cmd_pause(chat_id: str, args: str) -> None:
    """/pause [일수] — 자동 실행 N일 일시 중단."""
    try:
        days = int(args.strip()) if args.strip().isdigit() else 1
    except ValueError:
        days = 1
    try:
        from services.auto_execute_service import pause_auto_execute
        pause_auto_execute(f"봇 명령 일시중단 ({days}일)", days=days)
        _send(chat_id, f"⏸️ 자동 실행 {days}일 일시 중단 완료\n`/auto on` 으로 재개 가능")
    except Exception as e:
        logger.error("[Bot] /pause 오류: %s", e)
        _send(chat_id, f"❌ 일시중단 오류: {e}")


# ── CIO 신규편입 승인 큐 (2026-09-09) ─────────────────────────────

def _handle_fill_reply(chat_id: str, text: str) -> None:
    """승인 버튼을 누른 뒤 기다리던 "수량 가격" 답장을 처리."""
    pending = _PENDING_FILL.get(chat_id)
    if not pending:
        return
    parts = text.replace(",", "").split()
    if len(parts) < 2:
        _send(chat_id, "❌ `수량 가격` 형식으로 답장해주세요 (예: `10 71500`)")
        return
    try:
        qty = int(parts[0])
        fill_price = float(parts[1])
        if qty <= 0 or fill_price <= 0:
            raise ValueError
    except ValueError:
        _send(chat_id, "❌ 수량·가격은 양수 숫자로 입력해주세요 (예: `10 71500`)")
        return

    code = pending["code"]
    date = pending["date"]
    try:
        from services.portfolio_service import approve_draft_position
        result = approve_draft_position(
            code=code, date=date, qty=qty, fill_price=fill_price,
            target_price=pending.get("target_price", 0),
            stop_price=pending.get("stop_price", 0),
        )
        if result:
            _send(chat_id, f"✅ 승인 완료: *{result['name']}*({code}) "
                            f"{qty:,}주 @{fill_price:,.0f}원 — 보유종목에 반영됨")
        else:
            _send(chat_id, f"❌ 이미 처리된 판단입니다 ({code})")
    except Exception as e:
        logger.error("[Bot] 승인 체결 처리 오류 (%s): %s", code, e)
        _send(chat_id, f"❌ 처리 중 오류: {e}")
    finally:
        _PENDING_FILL.pop(chat_id, None)


# ── 콜백 쿼리 핸들러 (인라인 버튼 클릭) ─────────────────────────

def _handle_callback(chat_id: str, data: str, callback_query_id: str = "") -> None:
    """인라인 버튼 callback_data 처리.

    data 형식:
      "buy:CODE:QTY:PRICE"       — 즉시 매수
      "sell:CODE:QTY:PRICE"      — 즉시 매도
      "sell_half:CODE"           — 절반 매도 (보유량 // 2)
      "ignore:CODE"              — 무시 (알림만 닫기)
      "auto_on"                  — 자동 실행 ON
      "auto_off"                 — 자동 실행 OFF
      "napp:CODE:DATE"           — 신규편입(PRE/주간추천) 승인 → 체결가 입력 대기
      "nrej:CODE:DATE"           — 신규편입 기각
      "ndef:CODE:DATE"           — 신규편입 보류
      "wapp:CODE"                — 종목발굴 후보 승인 → 워치리스트 active 전환
      "wrej:CODE"                — 종목발굴 후보 기각
      "wdef:CODE"                — 종목발굴 후보 보류 (DB 변경 없음)
    """
    from clients.telegram_client import answer_callback_query
    if callback_query_id:
        answer_callback_query(callback_query_id, "처리 중...")

    try:
        parts = data.split(":")
        action = parts[0].lower()

        if action == "ignore":
            code = parts[1] if len(parts) > 1 else ""
            _send(chat_id, f"⏭️ {code} 알림 무시됨")
            return

        if action in ("auto_on", "auto_off"):
            _cmd_auto(chat_id, "on" if action == "auto_on" else "off")
            return

        if action == "buy":
            _send(chat_id, "⛔ 실주문 버튼은 비활성화되어 있습니다. 미래에셋증권에서 직접 실행 후 기록해주세요.")
            return

        if action == "sell":
            _send(chat_id, "⛔ 실주문 버튼은 비활성화되어 있습니다. 미래에셋증권에서 직접 실행 후 기록해주세요.")
            return

        if action == "sell_half":
            _send(chat_id, "⛔ 실주문 버튼은 비활성화되어 있습니다. 미래에셋증권에서 직접 실행 후 기록해주세요.")
            return

        if action == "napp":
            if len(parts) < 3:
                _send(chat_id, "❌ napp 콜백 데이터 오류")
                return
            code, date = parts[1].zfill(6), parts[2]

            # _PENDING_FILL은 chat_id당 슬롯이 하나뿐이라, 다른 종목의 체결가
            # 입력을 기다리는 중에 또 승인을 누르면 그 슬롯을 조용히 덮어써
            # 먼저 누른 종목의 승인이 유실된다(2026-09-10 발견 — 답장을 보내면
            # 엉뚱한 종목에 체결가가 적용됨). 같은 종목 재클릭(새로고침)은 그대로
            # 허용하고, 다른 종목이 대기 중일 때만 막는다.
            existing = _PENDING_FILL.get(chat_id)
            if existing and existing.get("code") != code:
                _send(chat_id,
                      f"⚠️ 이미 *{existing['code']}* 체결가 입력을 기다리고 있습니다.\n"
                      f"먼저 `수량 가격`으로 답장해 완료하거나, {existing['code']} 카드를 무시한 뒤"
                      f" 다시 이 버튼을 눌러주세요.")
                return

            target_price = stop_price = 0
            try:
                from db.database import get_conn
                from sqlalchemy import text as _text
                with get_conn() as conn:
                    row = conn.execute(
                        _text("SELECT target_price, stop_price FROM stock_recommendations "
                              "WHERE date=:d AND code=:c"),
                        {"d": date, "c": code},
                    ).fetchone()
                if row:
                    target_price, stop_price = row[0] or 0, row[1] or 0
            except Exception as e:
                logger.warning("[Bot] napp 목표/손절가 조회 실패 (%s): %s", code, e)
            _PENDING_FILL[chat_id] = {
                "code": code, "date": date,
                "target_price": target_price, "stop_price": stop_price,
            }
            _send(chat_id, "✅ 승인 처리 중... 실제 체결 수량과 가격을 "
                            "`수량 가격` 형식으로 답장해주세요 (예: `10 71500`)")
            return

        if action == "nrej":
            if len(parts) < 3:
                _send(chat_id, "❌ nrej 콜백 데이터 오류")
                return
            code, date = parts[1].zfill(6), parts[2]
            from services.portfolio_service import reject_new_position
            ok = reject_new_position(code, date)
            _send(chat_id, f"❌ 기각 처리됨: {code}" if ok else f"❌ 이미 처리된 판단입니다 ({code})")
            return

        if action == "ndef":
            if len(parts) < 3:
                _send(chat_id, "❌ ndef 콜백 데이터 오류")
                return
            code, date = parts[1].zfill(6), parts[2]
            from services.portfolio_service import defer_new_position
            defer_new_position(code, date)
            _send(chat_id, f"⏸ 보류 처리됨: {code} — 필요 시 `/holdings add`로 직접 등록 가능")
            return

        if action == "wapp":
            if len(parts) < 2:
                _send(chat_id, "❌ wapp 콜백 데이터 오류")
                return
            code = parts[1].zfill(6)
            from services.watchlist_service import approve_watchlist_candidate
            ok = approve_watchlist_candidate(code)
            _send(chat_id, f"✅ 워치리스트 등록 완료: {code}" if ok else f"❌ 이미 처리된 후보입니다 ({code})")
            return

        if action == "wrej":
            if len(parts) < 2:
                _send(chat_id, "❌ wrej 콜백 데이터 오류")
                return
            code = parts[1].zfill(6)
            from services.watchlist_service import reject_watchlist_candidate
            ok = reject_watchlist_candidate(code)
            _send(chat_id, f"❌ 워치리스트 기각됨: {code}" if ok else f"❌ 이미 처리된 후보입니다 ({code})")
            return

        if action == "wdef":
            if len(parts) < 2:
                _send(chat_id, "❌ wdef 콜백 데이터 오류")
                return
            code = parts[1].zfill(6)
            _send(chat_id, f"⏸ 후보 목록에 남겨둠: {code} — 필요할 때 다시 승인/기각할 수 있어요")
            return

        _send(chat_id, f"❓ 알 수 없는 콜백: {data}")
    except Exception as e:
        logger.error("[Bot] 콜백 처리 오류 (%s): %s", data, e)
        _send(chat_id, f"❌ 버튼 처리 오류: {e}")


def _cmd_discover(chat_id: str, _args: str) -> None:
    """탑다운 종목 발굴 — 시장 흐름 → 주도 산업 → 종목 발굴 → 워치리스트 등록."""
    _send(chat_id, "🔭 종목 발굴 시작... 시장 흐름·수급·컨센서스 검증 중 (1~2분 소요)")
    _typing(chat_id)
    try:
        from agents.discovery_agent import run_discovery
        report = run_discovery(send=False)
        _send(chat_id, report)
    except Exception as e:
        logger.error("[Bot] /discover 오류: %s", e)
        _send(chat_id, f"❌ 발굴 중 오류: {e}")


def _cmd_rebound(chat_id: str, _args: str) -> None:
    """기술적·추세적 반등 스크리너 — 하락률 상위 종목군에서 차트 반등 신호 탐지 (LLM 미사용)."""
    _send(chat_id, "📈 반등 스크리닝 시작... 하락률 상위 종목 차트 분석 중 (약 1분 소요)")
    _typing(chat_id)
    try:
        from agents.rebound_screener_agent import run_rebound_screen
        report = run_rebound_screen(send=False)
        _send(chat_id, report)
    except Exception as e:
        logger.error("[Bot] /rebound 오류: %s", e)
        _send(chat_id, f"❌ 반등 스크리닝 중 오류: {e}")


def _cmd_profile(chat_id: str, args: str) -> None:
    """고객 투자자 프로필 조회/수정 — 모든 자문의 대상 정의."""
    from services.profile_service import PROFILE_FIELDS, get_profile, set_profile_field

    parts = args.strip().split(maxsplit=2)
    sub = parts[0].lower() if parts else ""

    # ── /profile set FIELD VALUE ─────────────────────────────────
    if sub == "set":
        if len(parts) < 3:
            field_list = "\n".join(f"  `{k}` — {label}" for k, label, _ in PROFILE_FIELDS)
            _send(chat_id,
                "❌ 사용법: `/profile set 필드 값`\n\n사용 가능한 필드:\n" + field_list +
                "\n\n예: `/profile set risk 원금의 20%까지 감내 가능`")
            return
        field, value = parts[1], parts[2]
        if set_profile_field(field, value):
            _send(chat_id, f"✅ 프로필 갱신: *{field}*\n→ {value}")
        else:
            _send(chat_id, f"❌ 알 수 없는 필드: `{field}`\n`/profile set` 으로 필드 목록 확인")
        return

    # ── 기본: 프로필 조회 ────────────────────────────────────────
    profile = get_profile()
    lines = ["👤 *투자자 프로필* — 모든 조언이 이 기준으로 맞춰집니다\n"]
    for key, label, _ in PROFILE_FIELDS:
        v = profile.get(key, "")
        mark = "⚠️ " if "미설정" in v else ""
        lines.append(f"• *{label}*: {mark}{v}")
    lines.append("\n수정: `/profile set 필드 값`  (필드 목록: `/profile set`)")
    _send(chat_id, "\n".join(lines))


def _cmd_ai_chat(chat_id: str, text: str) -> None:
    """자유형식 텍스트 → 고객을 아는 전속 투자 자문가 응답."""
    _typing(chat_id)

    context_parts = []

    # 1. 고객 프로필 + 실보유 포트폴리오 (실시간 평가) — 자문의 대상
    try:
        from services.profile_service import get_profile_context
        from clients.kis_client import KISClient
        try:
            kis = KISClient()
        except Exception:
            kis = None
        pctx = get_profile_context(kis)
        if pctx:
            context_parts.append(pctx)
    except Exception as e:
        logger.debug("[Bot] 프로필 컨텍스트 실패: %s", e)

    # 2. 시장 스냅샷 — 실시간 수치 (환각 방지)
    try:
        from clients.market_data_client import fetch_global_market_data
        mkt = fetch_global_market_data()
        rows = []
        for label, key in [("KOSPI", "kospi"), ("S&P500", "sp500"), ("NASDAQ", "nasdaq"),
                           ("미국반도체(SOX)", "sox"), ("원/달러", "usd_krw"), ("VIX", "vix")]:
            d = mkt.get(key, {})
            if d:
                rows.append(f"  {label}: {d.get('close', 'N/A')} ({d.get('change_pct', 0):+.2f}%)")
        if rows:
            context_parts.append("[시장 실시간 수치 — 이 수치만 인용, 임의 수치 생성 금지]\n" + "\n".join(rows))
    except Exception as e:
        logger.debug("[Bot] 시장 스냅샷 실패: %s", e)

    # 2.5 코드 계산 판단 근거 (계좌 위험·수급 금액·일정·플레이북·가치 위치) — 질문에 숫자로 답하게
    try:
        from services.advisor_context import build as _adv
        from clients.market_data_client import fetch_kr_index_realtime
        _a = _adv(locals().get("mkt") or {}, fetch_kr_index_realtime(), "bot")
        context_parts.extend(_a.get("blocks", []))
        context_parts.append("[질문이 '팔면/사면 어떻게 되나'류면 /whatif 종목 매도% 명령으로 시나리오 숫자를 직접 볼 수 있다고 안내]")
    except Exception as e:
        logger.debug("[Bot] 자문 근거 블록 실패: %s", e)

    # 3. 현재 투자관·주간 전략
    try:
        from services.thesis_service import get_thesis_ceo_summary
        thesis = get_thesis_ceo_summary()
        if thesis:
            context_parts.append(f"[현재 월간 투자관]\n{thesis}")
    except Exception:
        pass

    try:
        from services.strategy_service import get_latest_strategy
        s = get_latest_strategy()
        if s:
            body = (s.get("summary") or s.get("full_text", ""))[:500]
            context_parts.append(f"[현재 주간 전략 요약]\n{body}")
    except Exception:
        pass

    context = "\n\n".join(context_parts)

    system = (
        "당신은 한 명의 고객을 전담하는 전속 투자 자문가입니다.\n"
        "Howard Marks(사이클·제2수준 사고), Warren Buffett(해자·가치), Charlie Munger(역발상), "
        "Ray Dalio(매크로), Seth Klarman(안전마진)의 철학으로 중장기 가치 투자를 조언합니다.\n\n"
        "[원칙]\n"
        "- 아래 [고객 프로필]과 [고객 실보유 포트폴리오]의 주인이 지금 질문한 사람이다.\n"
        "  일반론 금지 — 답변을 반드시 고객의 실제 보유·목표에 연결할 것.\n"
        "- 수치는 컨텍스트에 제공된 실시간 값만 인용. 없는 수치를 지어내지 말 것.\n"
        "- 모르는 것은 모른다고 말하고, 확인 방법을 제시할 것.\n"
        "- 결론 먼저, 근거는 짧게. 불필요하게 길게 쓰지 말 것.\n"
        "- '상황을 지켜보자'류 금지 — 조건부라도 방향을 제시할 것.\n"
        "- 한국어, 전문용어는 풀어서."
    )

    if context:
        system += f"\n\n{context}"

    try:
        from clients.openai_client import chat
        reply = chat(system, text, max_tokens=800)
        _send(chat_id, f"🤖 {reply}")
    except Exception as e:
        logger.error("[Bot] AI 대화 오류: %s", e)
        _send(chat_id, "❌ AI 응답 오류가 발생했습니다. 잠시 후 다시 시도해주세요.")


# ── 라우터 ──────────────────────────────────────────────────────

_HANDLERS: dict = {
    "/start":     _cmd_start,
    "/help":      _cmd_help,
    "/research":  _cmd_research,
    "/search":    _cmd_search,
    "/price":     _cmd_price,
    "/balance":   _cmd_balance,
    "/holdings":  _cmd_holdings,
    "/portfolio": _cmd_portfolio,
    "/profile":   _cmd_profile,
    "/discover":  _cmd_discover,
    "/rebound":   _cmd_rebound,
    "/watchlist": _cmd_watchlist,
    "/buy":       _cmd_buy,
    "/sell":      _cmd_sell,
    "/orders":    _cmd_orders,
    "/cancel":    _cmd_cancel,
    "/history":   _cmd_history,
    "/insight":   _cmd_insight,
    "/thesis":    _cmd_thesis,
    "/strategy":  _cmd_strategy,
    "/nav":       _cmd_nav,
    "/report":    _cmd_report,
    "/tracker":   _cmd_tracker,
    "/auto":      _cmd_auto,
    "/exposure":  _cmd_exposure,
    "/pause":     _cmd_pause,
    "/briefing":  _cmd_briefing,
    "/risk":      lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_risk(c, a, _send),
    "/perf":      lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_perf(c, a, _send),
    "/whatif":    lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_whatif(c, a, _send),
    "/calendar":  lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_calendar(c, a, _send),
    "/playbook":  lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_playbook(c, a, _send),
    "/did":       lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_did(c, a, _send),
    "/ledger":    lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_ledger(c, a, _send),
    "/more":      lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_more(c, a, _send),
    "/ideas":     lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_ideas(c, a, _send),
    "/sector":    lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_sector(c, a, _send),
    "/why":       lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_why(c, a, _send),
    "/menu":      lambda c, a: _cmd_menu(c, a),
    "/limit":     lambda c, a: __import__("clients.telegram_advisor_cmds", fromlist=["x"]).cmd_limit(c, a, _send),
}


def _dispatch(chat_id: str, text: str) -> None:
    """메시지를 파싱해 적절한 핸들러로 라우팅. 슬래시 명령이 아니면 AI 대화."""
    text = text.strip()
    if not text:
        return
    try:
        from clients.telegram_aliases import resolve
        text = resolve(text)       # "/위험", "위험" → "/risk"
    except Exception as _ae:
        logger.debug("[Bot] 별칭 해석 실패(원문 사용): %s", _ae)

    if chat_id in _PENDING_FILL and not text.startswith("/"):
        _handle_fill_reply(chat_id, text)
        return

    if text.startswith("/"):
        parts   = text.split(None, 1)
        cmd_raw = parts[0].lower()
        args    = parts[1].strip() if len(parts) > 1 else ""
        cmd     = cmd_raw.split("@")[0]  # "@botname" 접미사 제거

        handler = _HANDLERS.get(cmd)
        if handler:
            try:
                handler(chat_id, args)
            except Exception as e:
                logger.error("[Bot] 핸들러 오류 (%s): %s", cmd, e)
                _send(chat_id, f"❌ 명령 처리 중 오류: {e}")
        else:
            _send(chat_id, f"❓ 알 수 없는 명령어: `{cmd}`\n`/help`로 명령어를 확인하세요.")
    else:
        # 증권사 체결 문자로 보이면 원장 갱신안 제시 (자동 반영 없음)
        if "체결" in text:
            try:
                from clients.telegram_advisor_cmds import propose_ledger
                if propose_ledger(chat_id, text, _send):
                    return
            except Exception as e:
                logger.warning("[Bot] 체결 문자 처리 실패 (AI 대화로 전달): %s", e)
        # 자유형식 텍스트 → AI 투자 어드바이저
        try:
            _cmd_ai_chat(chat_id, text)
        except Exception as e:
            logger.error("[Bot] AI 대화 오류: %s", e)
            _send(chat_id, f"❌ 오류: {e}")


def _download_tg_file(file_id: str) -> tuple[bytes, str]:
    """텔레그램 파일 내려받기. (바이트, mime). 실패 시 (b'', '')."""
    try:
        r = requests.get(f"{_BASE}/getFile", params={"file_id": file_id}, timeout=15)
        path = r.json().get("result", {}).get("file_path", "")
        if not path:
            return b"", ""
        f = requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{path}", timeout=30)
        if not f.ok:
            return b"", ""
        low = path.lower()
        mime = "image/png" if low.endswith(".png") else "image/webp" if low.endswith(".webp") else "image/jpeg"
        return f.content, mime
    except Exception as e:
        logger.warning("[Bot] 파일 다운로드 실패: %s", type(e).__name__)
        return b"", ""


def _handle_photo(chat_id: str, file_id: str) -> None:
    """체결내역 캡처 → 원장 갱신안. 이미지는 저장하지 않는다."""
    _send(chat_id, "🔍 캡처를 읽는 중입니다…")
    data, mime = _download_tg_file(file_id)
    if not data:
        _send(chat_id, "❌ 이미지를 받지 못했습니다. 다시 보내주세요.")
        return
    try:
        from clients.telegram_advisor_cmds import propose_from_image
        propose_from_image(chat_id, data, mime, _send)
    except Exception as e:
        logger.error("[Bot] 캡처 처리 오류: %s", e)
        _send(chat_id, f"❌ 캡처 처리 중 오류: {e}")


# ── Long-polling 루프 ──────────────────────────────────────────

def run_bot(allowed_chats: set[str] | None = None) -> None:
    """텔레그램 봇 long-polling 루프. 블로킹 함수."""
    allowed = allowed_chats or _ALLOWED
    offset  = 0
    logger.info("[Bot] 텔레그램 봇 시작 (허용 채팅: %s)", allowed or "전체")
    _register_command_menu()
    _RUNNING.set()

    # 시작 알림
    for cid in allowed:
        _send(cid,
              "🤖 *AI 투자 어시스턴트 봇 시작*\n"
              "`/help` 로 명령어를 확인하세요.")

    while _RUNNING.is_set():
        try:
            r = requests.get(
                f"{_BASE}/getUpdates",
                params={
                    "offset": offset, "timeout": 30,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=35,
            )
            if not r.ok:
                logger.warning("[Bot] getUpdates 실패: %s", r.status_code)
                time.sleep(5)
                continue

            updates = r.json().get("result", [])
            for upd in updates:
                offset = upd["update_id"] + 1

                # ── 일반 메시지 처리 ─────────────────────────────────
                msg = upd.get("message", {})
                if msg:
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    # 체결내역 캡처(사진 또는 이미지 파일)
                    _fid = ""
                    if msg.get("photo"):
                        _fid = msg["photo"][-1].get("file_id", "")
                    elif (msg.get("document") or {}).get("mime_type", "").startswith("image/"):
                        _fid = msg["document"].get("file_id", "")
                    if chat_id and _fid:
                        if not allowed or chat_id in allowed:
                            threading.Thread(target=_handle_photo, args=(chat_id, _fid), daemon=True).start()
                        continue
                    text    = msg.get("text", "")
                    if chat_id and text:
                        if allowed and chat_id not in allowed:
                            logger.debug("[Bot] 차단된 채팅 무시: %s", chat_id)
                        else:
                            now_str = datetime.now(_KST).strftime("%H:%M")
                            logger.info("[Bot] [%s] %s → %s", now_str, chat_id, text[:60])
                            t = threading.Thread(
                                target=_dispatch,
                                args=(chat_id, text),
                                daemon=True,
                            )
                            t.start()
                    continue

                # ── 인라인 버튼 콜백 처리 ────────────────────────────
                cbq = upd.get("callback_query", {})
                if cbq:
                    cbq_id  = cbq.get("id", "")
                    cdata   = cbq.get("data", "")
                    from_ch = cbq.get("message", {}).get("chat", {})
                    chat_id = str(from_ch.get("id", "") or cbq.get("from", {}).get("id", ""))
                    if chat_id and cdata:
                        if allowed and chat_id not in allowed:
                            logger.debug("[Bot] 차단된 콜백 무시: %s", chat_id)
                        else:
                            now_str = datetime.now(_KST).strftime("%H:%M")
                            logger.info("[Bot] [콜백] [%s] %s → %s", now_str, chat_id, cdata[:60])
                            t = threading.Thread(
                                target=_handle_callback,
                                args=(chat_id, cdata, cbq_id),
                                daemon=True,
                            )
                            t.start()

        except requests.exceptions.Timeout:
            pass  # long-polling timeout — 정상
        except Exception as e:
            logger.error("[Bot] 루프 오류: %s", e)
            time.sleep(5)


def stop_bot() -> None:
    """봇 루프 종료 신호."""
    _RUNNING.clear()
    logger.info("[Bot] 봇 종료 신호 전송")
