"""투자운영사용 시장 데이터: 유동성 유니버스(전종목 스크리닝 스냅샷) + 일봉 일괄 수집 → 지표.

- 유니버스: 판단일(D) 이하 마지막 universe_screen_daily 스냅샷 중 시총 3,000억+ (거래 가능한 유동성 하한).
- 일봉: yfinance 일괄 다운로드(종목별 호출 금지 규칙), 100종목 묶음, 묶음마다 메모리 해제·가드.
- 신선도: 마지막 봉 날짜가 D가 아니면 그 종목은 stale — 그날 체결·신규 진입에 쓰지 않는다.
"""
from __future__ import annotations

import gc
import logging
from datetime import date as _date, timedelta

from sqlalchemy import text

from services.league import indicators as I

logger = logging.getLogger(__name__)

MIN_MCAP_EOK = 3000
_FUND_COLS = ("code", "name", "market", "close", "mcap_eok", "per", "pbr", "cns_per", "eps", "cns_eps",
              "industry", "score", "signals", "ret_3m")


def load_universe(day: str) -> tuple[str | None, dict[str, dict]]:
    """(스냅샷 날짜, {code: 펀더멘털 dict}). 금융업 여부(is_fin)를 업종 이름으로 표시."""
    from db.database import get_conn
    from services.universe_screener import FIN_KEYWORDS
    with get_conn() as conn:
        snap = conn.execute(text("SELECT max(date) FROM universe_screen_daily WHERE date <= :d"), {"d": day}).scalar()
        if not snap:
            return None, {}
        rows = conn.execute(text(f"SELECT {', '.join(_FUND_COLS)} FROM universe_screen_daily "
                                 "WHERE date=:d AND mcap_eok >= :m"), {"d": snap, "m": MIN_MCAP_EOK}).fetchall()
        ind_names = {str(r[0]): str(r[1] or "") for r in conn.execute(text(
            "SELECT DISTINCT ind_no, name FROM industry_daily")).fetchall()}
    fin = {k for k, v in ind_names.items() if any(w in v for w in FIN_KEYWORDS)}
    out = {}
    for r in rows:
        d = dict(zip(_FUND_COLS, r))
        d["is_fin"] = (str(d.get("industry")) in fin) if d.get("industry") else None
        d["industry_name"] = ind_names.get(str(d.get("industry")), "") if d.get("industry") else ""
        out[d["code"]] = d
    return snap, out


def _suffix(market: str | None) -> str:
    return ".KQ" if str(market or "").upper().startswith("KOSDAQ") else ".KS"


def fetch_indicators(codes: dict[str, str], day: str, chunk: int = 100) -> tuple[dict[str, dict], list[str]]:
    """codes: {code: market}. 반환 ({code: 지표}, stale 코드 목록). D 봉이 없는 종목은 stale."""
    import yfinance as yf
    from services import memory_watch
    tmap = {c + _suffix(m): c for c, m in codes.items()}
    items = list(tmap)
    out: dict[str, dict] = {}
    # end를 D+1로 주면 자정 이후 실행에서 D 봉이 빠지는 현상이 있었다(2026-12-18 시험 실행: 642종목 모두 D-1까지만).
    # 넉넉히 D+3까지 받고 D 이후 봉은 잘라낸다 — 미래 봉이 판단에 섞이지 않게.
    end = (_date.fromisoformat(day) + timedelta(days=3)).isoformat()
    start = (_date.fromisoformat(day) - timedelta(days=400)).isoformat()
    for i in range(0, len(items), chunk):
        memory_watch.guard("투자운영사 일봉 수집")
        part = items[i:i + chunk]
        dl = part + ["005930.KS"] if len(part) < 2 else part
        try:
            df = yf.download(dl, start=start, end=end, interval="1d", group_by="ticker", progress=False,
                             threads=False, auto_adjust=False, actions=True)
        except Exception as e:
            logger.warning("[투자운영사] 일봉 다운로드 실패: %s", e)
            continue
        for tk in part:
            try:
                sub = df[tk].dropna(subset=["Close"])
                sub = sub[[d.strftime("%Y-%m-%d") <= day for d in sub.index]]
                if sub.empty:
                    continue
                dates = [d.strftime("%Y-%m-%d") for d in sub.index]
                bars = {"date": dates, "open": [float(x) for x in sub["Open"]], "high": [float(x) for x in sub["High"]],
                        "low": [float(x) for x in sub["Low"]], "close": [float(x) for x in sub["Close"]],
                        "volume": [float(x) for x in sub["Volume"]]}
                div = 0.0
                if "Dividends" in sub:
                    cutoff = (_date.fromisoformat(day) - timedelta(days=365)).isoformat()
                    div = float(sum(v for d, v in zip(dates, sub["Dividends"]) if d > cutoff and v == v))
                ind = I.compute(bars, div)
                if ind:
                    out[tmap[tk]] = ind
            except Exception:
                continue
        del df
        gc.collect()
    stale = [c for c in codes if c not in out or out[c]["date"] != day]
    return out, stale


def fetch_kospi_close(day: str) -> float | None:
    try:
        from clients.market_data_client import fetch_naver_index_bars
        bars = [b for b in fetch_naver_index_bars("KOSPI", n=5) if str(b["date"])[:10] <= day]
        if bars:
            return float(bars[-1]["close"])
    except Exception:
        pass
    try:
        import yfinance as yf
        h = yf.Ticker("^KS11").history(period="10d")
        h = h[h.index.strftime("%Y-%m-%d") <= day]
        if len(h):
            return float(h["Close"].iloc[-1])
    except Exception as e:
        logger.warning("[투자운영사] KOSPI 종가 실패: %s", e)
    return None


def kospi_regime(day: str) -> str | None:
    """D 기준 시장 국면(코드 규칙, 2026-12-23): 상승 = KOSPI가 60일선 위 + 60거래일 수익률 +5% 이상,
    하락 = 60일선 아래 + 60거래일 수익률 -5% 이하, 그 밖은 횡보. 실패하면 None(성적표에서 '국면 미상')."""
    try:
        import yfinance as yf
        h = yf.Ticker("^KS11").history(period="1y")
        h = h[h.index.strftime("%Y-%m-%d") <= day]["Close"].dropna()
        if len(h) < 61:
            return None
        last, ma60, base = float(h.iloc[-1]), float(h.iloc[-60:].mean()), float(h.iloc[-61])
        r60 = (last / base - 1) * 100
        if last > ma60 and r60 >= 5:
            return "상승"
        if last < ma60 and r60 <= -5:
            return "하락"
        return "횡보"
    except Exception as e:
        logger.warning("[투자운영사] 시장 국면 계산 실패: %s", e)
        return None


def fetch_base_rate() -> float | None:
    try:
        from clients.official_stats_client import fetch_bis_policy_rates, fetch_ecos
        pts = fetch_ecos().get("base_rate") or fetch_bis_policy_rates(areas=("KR",)).get("KR")
        if pts:
            return float(pts[-1][1])
    except Exception as e:
        logger.warning("[투자운영사] 기준금리 실패: %s", e)
    return None
