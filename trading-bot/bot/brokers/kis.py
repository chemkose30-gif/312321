"""한국투자증권(KIS) Open API - 해외주식(미국).

엔드포인트/TR ID 는 공식 저장소 koreainvestment/open-trading-api 의
examples_user/overseas_stock/overseas_stock_functions.py 를 기준으로 했다.
- 미국 주문은 지정가만 가능(모의투자는 지정가 00 만 허용)하므로 현재가 ±0.5% 지정가로 낸다.
- API 주문은 정수 주만 가능 -> fractional = False.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from .base import Broker, OrderResult
from ..strategy import EXCHANGE

REAL_URL = "https://openapi.koreainvestment.com:9443"
DEMO_URL = "https://openapivts.koreainvestment.com:29443"
PRICE_EXCD = {"NASD": "NAS", "NYSE": "NYS", "AMEX": "AMS"}


class KISBroker(Broker):
    name = "kis"
    fractional = False
    LIMIT_SLIP = 0.005  # 지정가 여유폭

    def __init__(self, cfg):
        self.real = cfg.live
        self.base = REAL_URL if self.real else DEMO_URL
        self.appkey, self.appsecret = cfg.kis_appkey, cfg.kis_appsecret
        if not (self.appkey and self.appsecret and cfg.kis_account):
            raise RuntimeError("KIS_APPKEY / KIS_APPSECRET / KIS_ACCOUNT 를 .env 에 설정하세요.")
        acct = cfg.kis_account.replace("-", "")
        self.cano, self.prdt = acct[:8], acct[8:10] or "01"
        self.token_file = Path(cfg.state_dir) / f"kis_token_{'real' if self.real else 'demo'}.json"
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self._token = None

    # ---- 공통 ----
    def _tr(self, tr_id: str) -> str:
        return tr_id if self.real else "V" + tr_id[1:]

    def token(self) -> str:
        if self._token:
            return self._token
        if self.token_file.exists():
            t = json.loads(self.token_file.read_text())
            if datetime.fromisoformat(t["expires"]) > datetime.now() + timedelta(minutes=10):
                self._token = t["access_token"]
                return self._token
        r = requests.post(f"{self.base}/oauth2/tokenP", timeout=10, json={
            "grant_type": "client_credentials", "appkey": self.appkey, "appsecret": self.appsecret})
        r.raise_for_status()
        d = r.json()
        exp = datetime.now() + timedelta(seconds=int(d.get("expires_in", 86400)))
        self.token_file.write_text(json.dumps({"access_token": d["access_token"], "expires": exp.isoformat()}))
        self.token_file.chmod(0o600)
        self._token = d["access_token"]
        return self._token

    def _call(self, method: str, path: str, tr_id: str, params: dict) -> dict:
        headers = {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self.token()}",
            "appkey": self.appkey, "appsecret": self.appsecret,
            "tr_id": tr_id, "custtype": "P", "tr_cont": "",
        }
        for attempt in range(3):
            if method == "GET":
                r = requests.get(self.base + path, headers=headers, params=params, timeout=10)
            else:
                r = requests.post(self.base + path, headers=headers, data=json.dumps(params), timeout=10)
            d = r.json() if r.content else {}
            # 초당 호출 제한(모의투자는 특히 낮음) -> 잠깐 쉬고 재시도
            if d.get("msg_cd") == "EGW00201" and attempt < 2:
                time.sleep(1.1)
                continue
            time.sleep(0.6 if not self.real else 0.1)
            return d
        return d

    # ---- 조회 ----
    def price(self, symbol):
        d = self._call("GET", "/uapi/overseas-price/v1/quotations/price", "HHDFS00000300",
                       {"AUTH": "", "EXCD": PRICE_EXCD[EXCHANGE.get(symbol, "NASD")], "SYMB": symbol})
        last = (d.get("output") or {}).get("last") or "0"
        px = float(last)
        if px <= 0:
            from ..data import last_price  # 장 시작 전 등 시세가 비면 야후 시세로 대체
            px = last_price(symbol)
        return px

    def positions(self):
        out: dict[str, float] = {}
        for excg in ("NASD", "NYSE", "AMEX"):
            d = self._call("GET", "/uapi/overseas-stock/v1/trading/inquire-balance", self._tr("TTTS3012R"), {
                "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "OVRS_EXCG_CD": excg,
                "TR_CRCY_CD": "USD", "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""})
            if d.get("rt_cd") not in ("0", None):
                raise RuntimeError(f"잔고조회 실패: {d.get('msg1')}")
            for row in d.get("output1") or []:
                q = float(row.get("ovrs_cblc_qty") or 0)
                if q > 0:
                    out[row["ovrs_pdno"]] = q
        return out

    def cash(self):
        d = self._call("GET", "/uapi/overseas-stock/v1/trading/inquire-psamount", self._tr("TTTS3007R"), {
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt, "OVRS_EXCG_CD": "AMEX",
            "OVRS_ORD_UNPR": f"{self.price('SGOV'):.2f}", "ITEM_CD": "SGOV"})
        o = d.get("output") or {}
        if d.get("rt_cd") not in ("0", None):
            raise RuntimeError(f"주문가능금액 조회 실패: {d.get('msg1')}")
        return float(o.get("ovrs_ord_psbl_amt") or o.get("ord_psbl_frcr_amt") or 0)

    # ---- 주문 ----
    def order(self, symbol, side, qty, ref_price):
        qty = int(math.floor(qty))
        if qty <= 0:
            return OrderResult(symbol, side, 0, ref_price, False, "수량 0")
        limit = ref_price * (1 + self.LIMIT_SLIP if side == "buy" else 1 - self.LIMIT_SLIP)
        tr = "TTTT1002U" if side == "buy" else ("TTTT1006U" if self.real else "VTTT1001U")
        if side == "buy":
            tr = self._tr(tr)
        d = self._call("POST", "/uapi/overseas-stock/v1/trading/order", tr, {
            "CANO": self.cano, "ACNT_PRDT_CD": self.prdt,
            "OVRS_EXCG_CD": EXCHANGE.get(symbol, "NASD"), "PDNO": symbol,
            "ORD_QTY": str(qty), "OVRS_ORD_UNPR": f"{limit:.2f}",
            "CTAC_TLNO": "", "MGCO_APTM_ODNO": "", "SLL_TYPE": "" if side == "buy" else "00",
            "ORD_SVR_DVSN_CD": "0", "ORD_DVSN": "00"})
        ok = d.get("rt_cd") == "0"
        odno = (d.get("output") or {}).get("ODNO", "")
        return OrderResult(symbol, side, qty, limit, ok, f"{d.get('msg1', '').strip()} {odno}".strip())

    def wait_settled(self):
        time.sleep(15)  # 지정가가 현재가보다 유리하게 걸려 있어 보통 즉시 체결됨
