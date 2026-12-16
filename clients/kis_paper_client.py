"""
clients/kis_paper_client.py — AI 투자자 실험 전용 KIS **모의투자(VTS)** 클라이언트 (2026-12-16)

왜 기존 KISClient를 쓰지 않나:
  KISClient는 전역 KIS_APP_KEY·KIS_ACCOUNT_NO(시세 조회용 실계좌 키)를 쓰고,
  주문은 ENABLE_KIS_TRADING 하나로 켜고 끈다. 그 스위치를 켜면 auto_execute 등
  기존 실계좌 자동매매 경로까지 함께 살아난다. 실험용 모의주문은 그것과 완전히
  분리해야 하므로:
    - 키·계좌는 별도 환경변수(KIS_PAPER_*)만 쓴다. 실계좌 키는 절대 읽지 않는다.
    - 접속 주소는 모의투자 서버로 **고정**한다. 실전 서버 주소로는 요청 자체를 거부한다.
    - 주문 스위치도 별도(AI_INVESTOR_PAPER_ORDERS). ENABLE_KIS_TRADING과 무관.

모의투자 서버 체결은 '교차 검증용'이다. 성과의 공식 기록은 services/paper_ledger.py의
자체 장부(시가 체결 + 수수료·세금·슬리피지 반영)가 맡는다.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
_KST = ZoneInfo("Asia/Seoul")

PAPER_BASE_URL = "https://openapivts.koreainvestment.com:29443"


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def paper_configured() -> bool:
    """모의투자 키·계좌가 모두 설정됐는지."""
    return all(_env(k) for k in ("KIS_PAPER_APP_KEY", "KIS_PAPER_APP_SECRET", "KIS_PAPER_ACCOUNT_NO"))


def paper_orders_enabled() -> bool:
    """모의 주문 전송 스위치. 기본 꺼짐 — 키가 있어도 명시적으로 켜야 주문을 보낸다."""
    return os.getenv("AI_INVESTOR_PAPER_ORDERS", "false").lower() == "true" and paper_configured()


class PaperKISClient:
    """모의투자 서버 전용. 실전 서버로는 어떤 요청도 보내지 않는다."""

    def __init__(self, base_url: str = PAPER_BASE_URL):
        if "openapivts" not in base_url:
            raise ValueError("PaperKISClient는 모의투자(openapivts) 서버만 허용합니다.")
        self.base_url = base_url
        self.app_key = _env("KIS_PAPER_APP_KEY")
        self.app_secret = _env("KIS_PAPER_APP_SECRET")
        raw = _env("KIS_PAPER_ACCOUNT_NO").replace("-", "")
        self.cano = raw[:8]
        self.prod = raw[8:10] if len(raw) >= 10 else "01"
        self.tr_buy = _env("KIS_PAPER_TR_BUY") or "VTTC0802U"
        self.tr_sell = _env("KIS_PAPER_TR_SELL") or "VTTC0801U"
        self._token: str | None = None
        self._token_expires: datetime | None = None

    # ── 인증 ─────────────────────────────────────────────
    def _get_token(self) -> str:
        now = datetime.now(_KST)
        if self._token and self._token_expires and now < self._token_expires - timedelta(minutes=15):
            return self._token
        r = requests.post(f"{self.base_url}/oauth2/tokenP",
                          json={"grant_type": "client_credentials",
                                "appkey": self.app_key, "appsecret": self.app_secret},
                          timeout=15)
        r.raise_for_status()
        data = r.json()
        self._token = data["access_token"]
        self._token_expires = now + timedelta(seconds=max(int(data.get("expires_in", 86400)), 3600))
        return self._token

    def _headers(self, tr_id: str) -> dict:
        return {
            "content-type": "application/json; charset=UTF-8",
            "authorization": f"Bearer {self._get_token()}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    # ── 주문 ─────────────────────────────────────────────
    def place_market_order(self, code: str, side: str, qty: int) -> dict:
        """시장가 주문. 반환 {success, order_no, message}. 스위치가 꺼져 있으면 보내지 않는다."""
        if not paper_orders_enabled():
            return {"success": False, "order_no": "", "message": "모의 주문 비활성화(AI_INVESTOR_PAPER_ORDERS)"}
        if side not in ("buy", "sell") or qty <= 0:
            return {"success": False, "order_no": "", "message": f"잘못된 주문 {side} {qty}"}
        body = {"CANO": self.cano, "ACNT_PRDT_CD": self.prod, "PDNO": code,
                "ORD_DVSN": "01", "ORD_QTY": str(int(qty)), "ORD_UNPR": "0"}
        try:
            r = requests.post(f"{self.base_url}/uapi/domestic-stock/v1/trading/order-cash",
                              headers=self._headers(self.tr_buy if side == "buy" else self.tr_sell),
                              json=body, timeout=15)
            r.raise_for_status()
            data = r.json()
            ok = data.get("rt_cd") == "0"
            return {"success": ok, "order_no": (data.get("output") or {}).get("ODNO", ""),
                    "message": data.get("msg1", "")}
        except Exception as e:
            logger.warning("[AI투자자·모의주문] %s %s %d주 실패: %s", side, code, qty, e)
            return {"success": False, "order_no": "", "message": str(e)[:200]}

    # ── 잔고 ─────────────────────────────────────────────
    def get_balance(self) -> dict | None:
        """{'cash', 'total_eval', 'holdings':[{code, qty, avg_price}]} — 실패 시 None(0으로 오인 방지)."""
        params = {"CANO": self.cano, "ACNT_PRDT_CD": self.prod, "AFHR_FLPR_YN": "N", "OFL_YN": "",
                  "INQR_DVSN": "02", "UNPR_DVSN": "01", "FUND_STTL_ICLD_YN": "N",
                  "FNCG_AMT_AUTO_RDPT_YN": "N", "PRCS_DVSN": "01",
                  "CTX_AREA_FK100": "", "CTX_AREA_NK100": ""}
        try:
            r = requests.get(f"{self.base_url}/uapi/domestic-stock/v1/trading/inquire-balance",
                             headers=self._headers("VTTC8434R"), params=params, timeout=15)
            r.raise_for_status()
            data = r.json()
            if data.get("rt_cd") not in (None, "0"):
                logger.warning("[AI투자자·모의잔고] 오류 응답: %s", data.get("msg1"))
                return None
            out2 = data.get("output2") or {}
            summary = out2[0] if isinstance(out2, list) and out2 else out2
            holdings = []
            for s in data.get("output1") or []:
                qty = int(float(s.get("hldg_qty") or 0))
                if qty > 0:
                    holdings.append({"code": s.get("pdno", ""), "qty": qty,
                                     "avg_price": float(s.get("pchs_avg_pric") or 0)})
            return {"cash": int(float(summary.get("dnca_tot_amt") or 0)),
                    "total_eval": int(float(summary.get("tot_evlu_amt") or 0)),
                    "holdings": holdings}
        except Exception as e:
            logger.warning("[AI투자자·모의잔고] 조회 실패: %s", e)
            return None
